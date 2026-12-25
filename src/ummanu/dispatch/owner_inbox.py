"""Push owner events to the secretary's owner inbox through the configured transport command.

The transport runs the inbox relay (docs/operations/owner-events.md, "The owner inbox relay on the secretary's host"):
one JSON object `{kind, id, payload, source_ts}` on stdin, one JSON line and an exit code back. A durable
cursor in the production state walks `owner_events` in id order; an outcome worth a retry keeps it in
place, so the next tick resends the same bytes, and every other answer moves it on.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ummanu.board import owner_events
from ummanu.board.owner_events import OwnerEvent
from ummanu.board.sql_rows import parse_rfc3339, rfc3339

STEP = "owner-inbox"
#: The production-state key of the publisher's cursor and its last outcomes.
STATE_KEY = "owner_inbox"
DEFAULT_KINDS = (
    owner_events.SPRINT_CLOSED,
    owner_events.SPRINT_STOPPED,
    owner_events.SPRINT_STALLED,
    owner_events.CARD_HANDED_TO_OWNER,
    owner_events.PO_CARD_ESCALATED,
    owner_events.PO_SESSION_MOVED_ACCOUNT,
    owner_events.STEWARD_NEEDS_HUMAN,
    owner_events.PROVIDER_RED,
)
RESULT_KIND = "task_result"
BLOCKED_KIND = "task_blocked"
ID_MAX = 96
ID_PREFIX = "ummanu:"
PAYLOAD_MAX_BYTES = 65536
#: Bounds one tick: a reachable relay answers within its own 5 s socket timeout plus the ssh handshake.
SEND_TIMEOUT_SECONDS = 20.0
SENDS_PER_TICK = 10
READ_PAGE = 100
HELD_KEPT = 20
#: Doctor raises a finding for a retry older than this.
RETRY_FINDING_SECONDS = 600

PUBLISHED = "published"
UNAVAILABLE = "unavailable"
REFUSED = "refused"
TIMEOUT = "timeout"
TRANSPORT_ERROR = "transport_error"
UNKNOWN_EXIT = "unknown_exit"
#: The relay's exit codes; 255 is ssh's own failure to connect.
EXIT_OUTCOMES = {
    0: PUBLISHED,
    3: "conflict",
    4: REFUSED,
    65: "invalid",
    75: UNAVAILABLE,
    78: "config",
    255: UNAVAILABLE,
}
#: A `refused` code that may clear on its own.
TEMPORARY_REFUSALS = frozenset({"internal"})


@dataclass(frozen=True)
class OwnerInboxConfig:
    transport: tuple[str, ...]
    kinds: tuple[str, ...]


@dataclass(frozen=True)
class Delivery:
    """One relay answer: `outcome` names it, `retry` says whether the same event goes again."""

    outcome: str
    retry: bool
    message: str
    line: str


def owner_inbox_config(instance: Mapping[str, Any] | None) -> OwnerInboxConfig | None:
    """The schema-validated `owner_inbox` section, or None when the instance has none."""
    section = (instance or {}).get("owner_inbox")
    if section is None:
        return None
    return OwnerInboxConfig(tuple(section["transport"]), tuple(section.get("kinds", DEFAULT_KINDS)))


def inbox_id(dedup_key: str) -> str:
    """The C1 id of an owner event: its dedup key under `ummanu:`, hashed when longer than 96."""
    candidate = ID_PREFIX + re.sub(r"[^a-zA-Z0-9:_-]", "_", dedup_key)
    if len(candidate) <= ID_MAX:
        return candidate
    digest = hashlib.sha256(dedup_key.encode("utf-8")).hexdigest()[:32]
    return f"{candidate[: ID_MAX - len(digest) - 1]}:{digest}"


def inbox_message(event: OwnerEvent) -> dict[str, Any]:
    subject = f" {event.subject_ref}" if event.subject_ref else ""
    return {
        "kind": RESULT_KIND if event.kind == owner_events.SPRINT_CLOSED else BLOCKED_KIND,
        "id": inbox_id(event.dedup_key),
        "payload": _capped(f"ummanu {event.kind}{subject}\n{event.text}"),
        "source_ts": event.created_at.timestamp(),
    }


def probe_message(now: float) -> dict[str, Any]:
    seconds = int(now)
    return {
        "kind": RESULT_KIND,
        "id": f"{ID_PREFIX}test:{seconds}",
        "payload": "ummanu owner inbox test: the transport and the relay work; nothing to do",
        "source_ts": seconds,
    }


def message_bytes(message: Mapping[str, Any]) -> bytes:
    return json.dumps(message, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def deliver(transport: Sequence[str], data: bytes, *, timeout: float = SEND_TIMEOUT_SECONDS) -> Delivery:
    """Run the transport once with `data` on stdin and read the relay's answer."""
    try:
        done = subprocess.run(list(transport), input=data, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return Delivery(TIMEOUT, True, f"no answer within {timeout:g} s", "")
    except OSError as exc:
        return Delivery(TRANSPORT_ERROR, True, f"{transport[0]}: {exc.strerror or exc}", "")
    lines = done.stdout.decode("utf-8", "replace").strip().splitlines()
    line = lines[-1] if lines else ""
    try:
        answer = json.loads(line)
    except ValueError:
        answer = None
    answer = answer if isinstance(answer, dict) else {}
    errors = done.stderr.decode("utf-8", "replace").strip().splitlines()
    detail = str(answer.get("message") or answer.get("reason") or (errors[-1] if errors else ""))
    outcome = EXIT_OUTCOMES.get(done.returncode)
    if outcome is None:
        return Delivery(UNKNOWN_EXIT, True, f"exit {done.returncode}: {detail}".rstrip(": "), line)
    if outcome == REFUSED:
        code = str(answer.get("code") or "")
        return Delivery(REFUSED, code in TEMPORARY_REFUSALS, f"{code}: {detail}".strip(": "), line)
    return Delivery(outcome, outcome == UNAVAILABLE, detail, line)


def publish_owner_events(runtime: Any, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Send each new event of a forwarded kind past the cursor; nothing when the inbox is not configured.

    A failure of the step itself is one degraded outcome naming it; the cursor keeps what was sent.
    """
    config = runtime.owner_inbox
    if config is None:
        return []
    try:
        return _publish(config, owner_events.store_of(runtime.reader.client), payload, time.time())
    except Exception as exc:  # noqa: BLE001 - one step's failure is recorded, never ends the tick
        return [{"status": "degraded", "step": STEP, "reason": f"{type(exc).__name__}: {exc}"}]


def _publish(
    config: OwnerInboxConfig, store: Any, payload: dict[str, Any], now: float
) -> list[dict[str, Any]]:
    state = payload.setdefault(STATE_KEY, {})
    at = _iso(now)
    if "cursor" not in state:
        state.update({"cursor": store.newest_id(), "pending": 0, "checked_at": at})
        return [{"status": "ok", "step": STEP, "action": "started", "cursor": state["cursor"]}]
    outcomes: list[dict[str, Any]] = []
    for event in store.after(state["cursor"], READ_PAGE):
        if event.kind not in config.kinds:
            state["cursor"] = event.id
            continue
        if len(outcomes) == SENDS_PER_TICK:
            break
        message = inbox_message(event)
        delivery = deliver(config.transport, message_bytes(message), timeout=SEND_TIMEOUT_SECONDS)
        outcomes.append(_settle(state, event, message["id"], delivery, at))
        if delivery.retry:
            break
    state["pending"] = store.count_after(state["cursor"], config.kinds)
    state["checked_at"] = at
    return outcomes


def _settle(
    state: dict[str, Any], event: OwnerEvent, message_id: str, delivery: Delivery, at: str
) -> dict[str, Any]:
    fact = {"event_id": event.id, "id": message_id, "kind": event.kind}
    outcome = {"step": STEP, **fact, "outcome": delivery.outcome}
    if delivery.outcome == PUBLISHED:
        state["cursor"] = event.id
        state["retry"] = None
        state["last_success"] = {**fact, "at": at}
        return {"status": "ok", "action": "published", **outcome}
    failure = {**fact, "outcome": delivery.outcome, "message": delivery.message, "at": at}
    state["last_failure"] = failure
    if delivery.retry:
        prior = state.get("retry") or {}
        same = prior.get("event_id") == event.id
        state["retry"] = {
            **failure,
            "since": prior["since"] if same else at,
            "attempts": prior["attempts"] + 1 if same else 1,
        }
        return {"status": "waiting", "action": "retry", **outcome, "message": delivery.message}
    state["cursor"] = event.id
    state["retry"] = None
    state["held"] = [*(state.get("held") or []), failure][-HELD_KEPT:]
    return {"status": "held", "action": "held", **outcome, "message": delivery.message}


def inbox_status(instance: Mapping[str, Any] | None, production: Mapping[str, Any]) -> dict[str, Any]:
    """The publisher's state for `ummanu status` and doctor; `line` is the sentence both print."""
    config = owner_inbox_config(instance)
    state = production.get(STATE_KEY) if config is not None else None
    state = state if isinstance(state, Mapping) else {}
    retry, held = state.get("retry"), list(state.get("held") or [])
    if config is None:
        name, line = "not configured", "owner inbox: not configured"
    elif "cursor" not in state:
        name, line = "not started", "owner inbox: configured, no tick has run it yet"
    elif retry:
        name = "retrying"
        line = (
            f"owner inbox: event {retry['event_id']} waits for a retry since {retry['since']} "
            f"({retry['outcome']}: {retry['message']})"
        )
    else:
        name, line = "ok", f"owner inbox: cursor {state['cursor']}, {state['pending']} pending"
    if held:
        line += f"; {len(held)} held"
    return {
        "configured": config is not None,
        "state": name,
        "kinds": list(config.kinds) if config is not None else [],
        "cursor": state.get("cursor"),
        "pending": state.get("pending"),
        "checked_at": state.get("checked_at"),
        "last_success_at": (state.get("last_success") or {}).get("at"),
        "last_failure": state.get("last_failure"),
        "retry": retry,
        "held": held,
        "line": line,
    }


def inbox_findings(status: Mapping[str, Any], now: float) -> list[dict[str, Any]]:
    """Doctor's findings: a retry pending past the threshold, and every held failure."""
    findings: list[dict[str, Any]] = []
    retry = status["retry"]
    since = parse_rfc3339(retry["since"]) if retry else None
    if retry and since is not None and now - since.timestamp() > RETRY_FINDING_SECONDS:
        findings.append(
            {
                "code": "owner_inbox_retry_pending",
                "event_id": retry["event_id"],
                "outcome": retry["outcome"],
                "message": (
                    f"owner event {retry['event_id']} ({retry['id']}) has waited for the inbox since "
                    f"{retry['since']}: {retry['outcome']}: {retry['message']}"
                ),
            }
        )
    findings.extend(
        {
            "code": "owner_inbox_held",
            "event_id": held["event_id"],
            "outcome": held["outcome"],
            "message": f"owner event {held['event_id']} ({held['id']}) was not delivered: "
            f"{held['outcome']}: {held['message']}",
        }
        for held in status["held"]
    )
    return findings


def _capped(text: str) -> str:
    data = text.encode("utf-8")
    return text if len(data) <= PAYLOAD_MAX_BYTES else data[:PAYLOAD_MAX_BYTES].decode("utf-8", "ignore")


def _iso(now: float) -> str:
    return rfc3339(datetime.fromtimestamp(now, UTC))
