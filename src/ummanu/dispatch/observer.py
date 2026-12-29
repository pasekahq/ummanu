"""Observer lifecycle: one head per open sprint, reconciled each production tick.

Observers never claim cards. The launch intent is persisted before the host is called, and lifecycle events
are staged before their effects. Refused stops and failed post-pane launches stay addressable, and an
unreadable heartbeat is never read as death.

A sent delivery has an acknowledgement deadline. Admitted provider evidence wins over pane idleness; without
it a turn ceiling bounds how long a busy head may hold a batch.
"""

from __future__ import annotations

import time
from typing import Any

from ummanu.board.tick_snapshot import select_sprints
from ummanu.dispatch.observer_audit import reconcile_outcome
from ummanu.dispatch.observer_bringup import (
    _adopt_launch_intent,
    _launch_observer,
)
from ummanu.dispatch.observer_events import _observer_event_state
from ummanu.dispatch.observer_head import (
    _head_may_be_running,
    _persist_quietly,
    _set_observer_state,
    observer_alive,
    observer_head_end,
    observer_head_is_dead,
    observer_head_status,
)
from ummanu.dispatch.observer_ingress import _poll_codex_provider_ingress
from ummanu.dispatch.observer_launch import (
    DRAIN_DEFERRED_REASON,
    _abandon_launch_intent,
    _defer,
    _hold_dead_head_bringup,
    _observer_head_or_blank,
    observer_decision,
)
from ummanu.dispatch.observer_nudge import (
    _replace_observer_for_provider_failure,
    _wake_for_event,
)
from ummanu.dispatch.observer_state import (
    DeliveryStage,
    ObserverRecord,
    QuietStopJudgement,
    load_observers,
    put_observers,
)
from ummanu.dispatch.observer_stop import (
    PENDING_STOP_STATES,
    STATE_STOPPED_BY_PAUSE,
    _stop_observer,
)
from ummanu.dispatch.observer_view import _idle_reason_at
from ummanu.dispatch.observer_wake import _observer_provider_failure
from ummanu.dispatch.types import HostError
from ummanu.kernel.errors import TaskError
from ummanu.sprint_observer import (
    KIND_NONE,
    ObserverMetadataError,
)


def reconcile_observers(
    runtime: Any, payload: dict[str, Any], *, pause_mode: str = ""
) -> list[dict[str, Any]]:
    """Reconcile observer heads with open sprints; nothing tracked and nothing open is a no-op.

    Fenced sprints stay in reconciliation: their card fence cannot clear until their observer is adopted.
    """
    observers = load_observers(payload)
    try:
        open_sprints = {
            str(sprint.get("ref") or ""): sprint
            for sprint in select_sprints(runtime.sprints, statuses={"open"})
            if str(sprint.get("ref") or "")
        }
    except (TaskError, HostError) as exc:
        if not observers:
            return []
        # An unreachable sprint board must not read as a closed sprint and take a live head down with it.
        return [
            reconcile_outcome(
                "degraded", None, "sprint-board-unavailable", reason=getattr(exc, "message", str(exc))
            )
        ]
    if not open_sprints and not observers:
        return []

    outcomes: list[dict[str, Any]] = []
    try:
        for ref in sorted(set(observers) - set(open_sprints)):
            outcomes.append(
                _stop_observer(runtime, payload, observers, ref, reason="sprint is no longer open")
            )
        for ref in sorted(open_sprints):
            outcomes.append(
                _reconcile_open_sprint(
                    runtime,
                    payload,
                    observers,
                    ref,
                    pause_mode=pause_mode,
                    sprint=open_sprints[ref],
                )
            )
    finally:
        # Heads started or stopped before a failure are real: a lost record means an unattended terminal and a
        # second head on the same sprint next tick.
        put_observers(payload, observers)
    return outcomes


def _reconcile_open_sprint(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    *,
    pause_mode: str,
    sprint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    record = observers.get(ref)
    sprint = sprint if sprint is not None else {}
    try:
        decision = observer_decision(runtime, sprint)
    except ObserverMetadataError as exc:
        # The fence already holds this sprint's cards. A corrupt declaration is repaired by an operator:
        # nothing is launched, probed or stopped on the strength of it.
        return reconcile_outcome(
            "degraded", ref, "observer-declaration-invalid", reason=exc.message, observer_reason=exc.reason
        )
    if decision["kind"] == KIND_NONE:
        # A record left from an earlier declaration is stopped, or its head would stay up undeclared.
        if record is not None:
            return _stop_observer(runtime, payload, observers, ref, reason="sprint declares no observer")
        return reconcile_outcome("ok", ref, "observer-none", reason="sprint declares no observer")
    declared = str(decision["head"])
    if record is not None and record.head != declared and record.state != "launching":
        # The fence holds the sprint on `observer_head_mismatch` while the record names the old head, and
        # nothing else retires that head. The next tick launches the declared one. A bring-up still in flight
        # is resolved first, below.
        return _stop_observer(
            runtime,
            payload,
            observers,
            ref,
            reason=f"sprint declares observer {declared}, not {record.head or '(none recorded)'}",
        )
    if record is not None and record.state == "blocked":
        # A provider-policy refusal is not retried: a retry would keep probing forbidden panes. The record and
        # its typed evidence stay until an independently attested launch replaces them.
        return reconcile_outcome(
            "blocked",
            ref,
            "codex-fanout-policy-blocked",
            head=record.head,
            policy_evidence={"kind": "codex_provider_fanout", "state": "unknown"},
            reason=record.deferred_reason,
        )
    if record is not None and _head_may_be_running(record):
        # The exact launch binding is reinstalled before any new provider event is read, so a same-workspace
        # journal is never attributed to this observer.
        failure = _poll_codex_provider_ingress(runtime, payload, observers, ref, record)
        if failure is not None:
            return failure
    # A bring-up whose outcome was never recorded. It is resolved first: until then neither "a head is running
    # here" nor "this sprint is headless" is known.
    unresolved_intent = record is not None and record.state == "launching"
    if record is not None and unresolved_intent:
        adopted = _adopt_launch_intent(runtime, payload, observers, ref, record)
        if adopted is not None:
            return adopted
        _abandon_launch_intent(runtime, ref, record)
        # Abandoning resolves the record: the now-pending dead head must pass the same durable-cursor gate as
        # every other relaunch.
        unresolved_intent = record.state == "launching"
    # An unbound head's writes are all refused, and nothing can bind a head after its start, so it is stopped
    # whatever its pid says and a later tick launches a bound one. This comes before the drain check on
    # purpose: a drain is a reason to start nothing, not to keep a head that can only be refused.
    if (
        record is not None
        and not unresolved_intent
        and not record.bound
        and record.launches > 0
        and _head_may_be_running(record)
    ):
        return _stop_observer(
            runtime,
            payload,
            observers,
            ref,
            reason="observer head predates the sprint binding and cannot authenticate its writes",
        )
    pending_event: dict[str, Any] | None = None
    event_state: dict[str, Any] | None = None
    # Set when this tick replaces a positively dead head that is owed nothing; only that launch leaves a
    # cooldown.
    dead_head_bringup = False
    # Every existing head path, `pending` included, needs a cursor the audit can place: a relaunch from an
    # unknowable point would replay or skip board work.
    if (
        record is not None
        and not unresolved_intent
        and (
            record.delivery.acknowledged_through
            or (record.delivery.stage != DeliveryStage.IDLE and record.delivery.through_event)
        )
    ):
        event_state = _observer_event_state(runtime, ref, record)
        if not event_state.get("known", True):
            return _cursor_unavailable(ref, record, event_state["reason"])
    head_may_be_running = record is not None and _head_may_be_running(record)
    # Read once, for the liveness judgement here and the conditional stop below, which must not re-derive it
    # from a pane. `head_is_live` is narrower: an unresolved intent or an abandoned terminal, whose head never
    # received the sprint, is not the live observer whatever its process does.
    head_status = observer_head_status(record) if head_may_be_running else {}
    head_end = observer_head_end(runtime, record, head_status) if head_may_be_running else None
    head_liveness = observer_alive(record, end=head_end, status=head_status) if head_may_be_running else {}
    head_process_alive = bool(head_liveness.get("alive"))
    # A provably gone process cannot be woken and cannot be a second head beside its replacement, so its death
    # alone permits a bring-up on a quiet queue.
    head_is_dead = head_may_be_running and observer_head_is_dead(head_status, head_end)
    head_is_live = (
        head_may_be_running and not unresolved_intent and not record.abandoned_handle and head_process_alive
    )
    if head_is_live:
        if record.state in PENDING_STOP_STATES:
            # The sprint is open again and this is still its head, so the pending stop is moot.
            record.state = "running"
            record.state_reason = ""
            record.stopped_reason = ""
            record.paused_at = 0.0
        if record.launch_next_at and record.state not in {"deferred", "launching", "pending"}:
            # Alive on a tick after its bring-up: the replacement held, so the next dead head starts its own
            # backoff series. A record whose state still owes a launch keeps its deadline.
            record.launch_attempts = 0
            record.launch_next_at = 0.0
            record.deferred_reason = ""
        event = event_state or _observer_event_state(runtime, ref, record)
        if not event.get("known", True):
            return _cursor_unavailable(ref, record, event["reason"])
        if event["pending"]:
            return _wake_for_event(runtime, payload, observers, ref, record, event)
        # A first launch carries no batch, so a head refused from its start (held on its login
        # screen) is never woken; it is replaced here with nothing pending.
        refused = _observer_provider_failure(runtime, record)
        if refused is not None:
            return _replace_observer_for_provider_failure(
                runtime, payload, observers, ref, record, None, refused
            )
        work = _observer_work_state(runtime, ref, record)
        if work["state"] == "idle" and not head_liveness["pid_known"]:
            # The fence holds this sprint until the head writes its launch identity: not idle yet.
            return reconcile_outcome(
                "skipped",
                ref,
                "observer-launch-pending",
                head=record.head,
                launches=record.launches,
                reason="the head is within its launch grace and has written no launch identity yet",
            )
        if work["state"] == "idle":
            _mark_idle_grace(record, since=work["since"], reason=work["reason"])
            return reconcile_outcome(
                "ok",
                ref,
                "observer-idle",
                head=record.head,
                launches=record.launches,
                reason=_idle_reason_at(record, time.time()),
            )
        if work["state"] == "waiting":
            _set_observer_state(record, "waiting", reason=work["reason"])
            return reconcile_outcome(
                "ok", ref, "observer-waiting", head=record.head, launches=record.launches
            )
        if record.state in {"waiting", "idle-grace", "unreachable"}:
            _set_observer_state(record, "running")
        return reconcile_outcome("ok", ref, "observer-live", head=record.head, launches=record.launches)
    # Recovery runs for unacknowledged work and for a positively dead head, queue or no queue. The fence asks
    # the same heartbeat, so a dead head left alone on a quiet queue would hold the sprint until an operator
    # commented on a card.
    if (
        record is not None
        and not unresolved_intent
        and record.launches > 0
        and record.state != STATE_STOPPED_BY_PAUSE
        and record.state != "pending"
    ):
        event = event_state or _observer_event_state(runtime, ref, record)
        if not event.get("known", True):
            return _cursor_unavailable(ref, record, event["reason"])
        if event["pending"]:
            pending_event = event
        elif record.state == "deferred" or record.abandoned_handle:
            # `deferred` is a bring-up this tick still owes, held to its persisted backoff by the deferral
            # branch below. Answering `idle` here would drop that launch and its counter. A head that never
            # received the sprint owes one too, whatever state an earlier tick left on its record.
            dead_head_bringup = head_is_dead
        elif not head_is_dead and head_liveness and not head_liveness["pid_known"] and not head_process_alive:
            # The fence holds this sprint on the same unread identity, so it is not an idle head.
            reason = (
                "the observer head's launch identity cannot be read "
                f"({head_liveness['reason']}), so it is neither confirmed nor provably dead"
            )
            _set_observer_state(record, "unconfirmed", reason=reason)
            return reconcile_outcome(
                "degraded",
                ref,
                "observer-unconfirmed",
                head=record.head,
                launches=record.launches,
                reason=reason,
            )
        elif not head_is_dead:
            _set_observer_state(record, "idle", reason="no unacknowledged significant card event")
            return reconcile_outcome(
                "ok", ref, "observer-idle", head=record.head, launches=record.launches, reason=event["reason"]
            )
        elif time.time() < record.launch_next_at:
            # The cooldown of the last replacement: it holds a head that dies as it comes up to one attempt
            # per backoff window instead of one per tick.
            return reconcile_outcome(
                "degraded",
                ref,
                "observer-launch-deferred",
                head=record.head,
                reason=record.deferred_reason
                or "the replacement of this dead observer head is waiting out its backoff",
            )
        else:
            # It carries no batch: inventing one would replay work the previous head acknowledged. The drain,
            # the backoff and the conditional stop below still apply.
            dead_head_bringup = True
    elif record is not None and record.state == "pending" and record.delivery.stage != DeliveryStage.IDLE:
        # A `pending` record is relaunched whatever its queue says. The batch its previous head left open goes
        # with it, or the new head is measured against that head's run and deadline.
        event = event_state or _observer_event_state(runtime, ref, record)
        if not event.get("known", True):
            return _cursor_unavailable(ref, record, event["reason"])
        if event["pending"]:
            pending_event = event
    if pause_mode == "drain":
        # A dead observer is a bring-up, so under a drain it waits for the resume and the host is not touched.
        # The record is still written: outside readers need the head profile and the reason, and the resume
        # relaunches from it.
        return _defer(
            runtime,
            payload,
            observers,
            ref,
            record,
            head=_observer_head_or_blank(runtime, sprint),
            reason=DRAIN_DEFERRED_REASON,
            action="observer-launch-skipped",
            # An unresolved intent stays one through the drain, so the resume closes what it may have started
            # instead of opening a head beside it.
            keep_state=unresolved_intent,
            retry=False,
        )
    if (
        record is not None
        and record.state == "deferred"
        and not record.abandoned_handle
        and time.time() < record.launch_next_at
    ):
        return reconcile_outcome(
            "degraded", ref, "observer-launch-deferred", head=record.head, reason=record.deferred_reason
        )
    if record is None:
        # A first launch renders the current board, so older card history is its baseline, not a second turn
        # right after its initial queue.
        record = ObserverRecord(sprint=ref)
        baseline = _observer_event_state(runtime, ref, record)
        if baseline.get("pending"):
            record.delivery.acknowledged_through = str(baseline.get("event_id") or "")
    # Assembled before `_launch_observer` does anything: read inside the stop, the epoch would already contain
    # whatever the head did in between.
    judgement = QuietStopJudgement(
        activity_epoch=(
            _observer_activity_epoch(runtime, record) if head_may_be_running and not head_is_live else 0
        ),
        head_process_alive=head_process_alive,
    )
    attempted = record.launch_attempts
    outcome = _launch_observer(
        runtime,
        payload,
        observers,
        ref,
        record,
        pending_event=pending_event,
        head=str(decision["head"]),
        # The one conditional stop: this tick judged the previous head finished and hands that judgement down
        # rather than letting the stop re-read it.
        conditional_stop=True,
        judgement=judgement,
    )
    if dead_head_bringup and outcome.get("action") in {"observer-launched", "observer-relaunched"}:
        # A failed launch keeps its backoff in `_defer`, but a successful one clears the counter. Only time
        # separates this bring-up from the next over a head that dies the same way, so it leaves a cooldown,
        # which a head seen alive on a later tick clears.
        _hold_dead_head_bringup(record, attempts=attempted + 1)
        observers[ref] = record
        _persist_quietly(runtime, payload, observers)
    return outcome


def _cursor_unavailable(ref: str, record: ObserverRecord, reason: str) -> dict[str, Any]:
    """Hold an observer whose event cursor cannot be placed in the audit: no wake and no launch."""
    _set_observer_state(record, "degraded", reason=reason)
    return reconcile_outcome("degraded", ref, "observer-cursor-unavailable", head=record.head, reason=reason)


def _observer_work_state(runtime: Any, ref: str, record: ObserverRecord) -> dict[str, Any]:
    """Whether the live observer is idle, without turning an ordinary card wait into a restart.

    A pane ready for input is idle even while a card is in flight: the card's next durable transition, not a
    periodic idle check, provides the next model turn.
    """
    try:
        runtime.sprints.show(ref, include_resume_freshness=False)
    except (HostError, TaskError):
        return {"state": "unknown", "reason": "the sprint could not be read for idle recovery"}
    try:
        status = getattr(runtime.host, "observer_status", lambda _record: {})(record)
    except (HostError, OSError, TypeError, ValueError):
        return {"state": "unknown", "reason": "the observer terminal could not be read for idle recovery"}
    if not isinstance(status, dict) or not status.get("idle"):
        return {"state": "unknown", "reason": "the observer terminal is not ready for a prompt"}
    try:
        last_activity = float(status.get("last_activity"))
    except (TypeError, ValueError):
        return {"state": "unknown", "reason": "the observer terminal has no activity timestamp"}
    return {
        "state": "idle",
        "since": last_activity,
        "reason": "the observer head finished its turn with no unacknowledged significant card event",
    }


def _mark_idle_grace(record: ObserverRecord, *, since: float, reason: str) -> None:
    """Mark a live head that owes nothing as idle until a new linked-card event."""
    if record.state == "idle-grace" and record.idle_since == since and record.idle_reason == reason:
        return
    now = time.time()
    record.state = "idle-grace"
    record.state_reason = reason
    record.idle_since = since
    record.idle_reason = reason
    record.last_action = "idle-grace"
    record.last_action_at = now


def _observer_activity_epoch(runtime: Any, record: ObserverRecord) -> int:
    """The head's activity epoch for a conditional stop.

    Zero when unreadable: the stop still compares it and never becomes unconditional.
    """
    try:
        return int(runtime.host.observer_activity_epoch(record))
    except (HostError, AttributeError, TypeError, ValueError):
        return 0
