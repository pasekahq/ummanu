"""Ring the bell for an open sprint that has not moved for `STALL_THRESHOLD_SECONDS`.

Movement (:func:`is_movement`) is read over the sprint and its cards, falling back to the sprint's
creation. A paused dispatcher or observer records nothing. Each stall is one `sprint_stalled` event
keyed by the last movement; the next movement, or the sprint leaving `open`, settles it.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from ummanu.board import owner_events
from ummanu.board.audit_contract import is_protocol_event
from ummanu.board.models import CardState
from ummanu.board.roles import Role
from ummanu.board.sql_rows import parse_rfc3339, rfc3339
from ummanu.board.task_protocol.rows import is_significant_observer_event, recorded_card_transition
from ummanu.board.tick_snapshot import select_sprints
from ummanu.dispatch.observer_state import ObserverRecord, load_observers
from ummanu.dispatch.pause import pause_timestamp
from ummanu.dispatch.ready_skips import ready_skip_reasons

#: Longer than a routine gate wait.
STALL_THRESHOLD_SECONDS = 30 * 60
#: The production-state key holding the dedup key of each sprint's open stall event: `{sprint ref: key}`.
STALLS_KEY = "sprint_stalls"
STEP = "sprint-stall"
#: Every event of these roles counts as work on the sprint.
MOVING_ROLES = frozenset({Role.WORKER, Role.REVIEWER, Role.OBSERVER, Role.PO, Role.STEWARD})


def is_movement(event: dict[str, Any], *, linked_refs: set[str], sprint_ref: str) -> bool:
    """Whether a committed audit event on the sprint or its cards restarts the stall clock.

    Any card transition, any successful event of a :data:`MOVING_ROLES` role, and every observer wake.
    """
    if event.get("ref") != sprint_ref and event.get("ref") not in linked_refs:
        return False
    if is_significant_observer_event(event, linked_refs=linked_refs, sprint_ref=sprint_ref):
        return True
    if not is_protocol_event(event) and event.get("outcome") != "success":
        return False
    if recorded_card_transition(event) is not None:
        return True
    actor = event.get("actor") if isinstance(event.get("actor"), dict) else {}
    return actor.get("role") in MOVING_ROLES


def notice_stalled_sprints(runtime: Any, payload: dict[str, Any], *, pause_mode: str) -> list[dict[str, Any]]:
    """Record `sprint_stalled` for each open sprint past the threshold and settle stalls that moved.

    A sprint that cannot be read or judged becomes a degraded outcome naming this step; the others
    are still judged.
    """
    if pause_mode:
        return []
    try:
        refs = [str(sprint["ref"]) for sprint in select_sprints(runtime.sprints, statuses={"open"})]
    except Exception as exc:  # noqa: BLE001 - one step's failure is recorded, never ends the tick
        return [_degraded("", exc)]
    observers = load_observers(payload)
    skips = ready_skip_reasons(payload)
    held: dict[str, str] = dict(payload.get(STALLS_KEY) or {})
    now = time.time()
    resumed_at = pause_timestamp(payload.get("resumed_at")) or 0.0
    outcomes: list[dict[str, Any]] = []
    for ref in refs:
        record = observers.get(ref)
        if record is not None and record.paused_at > 0:
            continue
        try:
            outcome = _judge(runtime, ref, record, skips, held, now, resumed_at)
        except Exception as exc:  # noqa: BLE001 - one sprint's failure never hides another's stall
            outcome = _degraded(ref, exc)
        if outcome is not None:
            outcomes.append(outcome)
    for ref in sorted(set(held) - set(refs)):
        try:
            settled = owner_events.settle_kind(ref, owner_events.SPRINT_STALLED, to=runtime.reader.client)
        except Exception as exc:  # noqa: BLE001 - the key stays held and the next tick settles it
            outcomes.append(_degraded(ref, exc))
            continue
        del held[ref]
        if settled:
            outcomes.append(_settled(ref))
    payload[STALLS_KEY] = held
    return outcomes


def _judge(
    runtime: Any,
    ref: str,
    record: ObserverRecord | None,
    skips: dict[str, dict[str, str]],
    held: dict[str, str],
    now: float,
    resumed_at: float,
) -> dict[str, Any] | None:
    sprint = runtime.sprints.show(ref, include_resume_freshness=False)
    cards = sprint["cards"]
    linked = {str(card["ref"]) for card in cards}
    last = _moment(sprint["audit"]["created_at"])
    for event in runtime.audit.events(references=linked | {ref}):
        if is_movement(event, linked_refs=linked, sprint_ref=ref):
            last = max(last, _moment(event["occurred_at"]))
    moved_at = rfc3339(last)
    key = f"{owner_events.SPRINT_STALLED}:{ref}:{moved_at}"
    settled = 0
    if ref in held and held[ref] != key:
        settled = owner_events.settle_kind(ref, owner_events.SPRINT_STALLED, to=runtime.reader.client)
        del held[ref]
    quiet = now - max(last.timestamp(), resumed_at)
    if quiet < STALL_THRESHOLD_SECONDS:
        return _settled(ref) if settled else None
    minutes = int(quiet // 60)
    text = _stall_text(ref, cards, moved_at, minutes, record, skips)
    recorded = owner_events.record_checked(
        owner_events.SPRINT_STALLED, ref, text, key, to=runtime.reader.client
    )
    held[ref] = key
    if not recorded:
        return None
    return {"status": "ok", "step": STEP, "sprint": ref, "action": "recorded", "minutes": minutes}


def _stall_text(
    ref: str,
    cards: list[dict[str, Any]],
    moved_at: str,
    minutes: int,
    record: ObserverRecord | None,
    skips: dict[str, dict[str, str]],
) -> str:
    waiting = [card for card in cards if card["state"] != CardState.DONE]
    lines = [
        f"{ref} has not moved for {minutes} minutes; its last movement was at {moved_at}.",
        "Cards not in Done: "
        + (", ".join(f"{card['ref']} ({card['state']})" for card in waiting) or "none")
        + ".",
    ]
    blocked = [str(card["ref"]) for card in waiting if card["state"] == CardState.BLOCKED]
    if blocked:
        lines.append("Blocked: " + ", ".join(blocked) + ".")
    skipped = [f"{card['ref']}: {skips[card['ref']]['reason']}" for card in waiting if card["ref"] in skips]
    if skipped:
        lines.append("Ready skips: " + "; ".join(skipped) + ".")
    lines.append(_observer_line(record))
    return "\n".join(lines)


def _observer_line(record: ObserverRecord | None) -> str:
    if record is None:
        return "Observer: the dispatcher holds no launch record."
    idle = (
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.idle_since)) if record.idle_since else "never"
    )
    return (
        f"Observer: launch state {record.state}, idle since {idle}, "
        f"wake attempts {record.delivery.wake_attempts}, wake failures {record.delivery.wake_failures}."
    )


def _moment(value: Any) -> datetime:
    moment = parse_rfc3339(value)
    if moment is None or moment.tzinfo is None:
        raise ValueError(f"not a zoned time: {value!r}")
    return moment


def _settled(ref: str) -> dict[str, Any]:
    return {"status": "ok", "step": STEP, "sprint": ref, "action": "settled"}


def _degraded(ref: str, exc: Exception) -> dict[str, Any]:
    return {"status": "degraded", "step": STEP, "sprint": ref, "reason": f"{type(exc).__name__}: {exc}"}
