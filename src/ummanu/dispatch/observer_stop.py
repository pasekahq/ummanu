"""Stopping observers: a closed sprint, a freeze and its resume, and retries of a refused stop."""

from __future__ import annotations

import time
from typing import Any

from ummanu.dispatch.observer_audit import (
    _with_audit,
    commit_event,
    discard_event,
    observer_request_id,
    reconcile_outcome,
    stage_event,
)
from ummanu.dispatch.observer_head import (
    EVENT_STOPPED,
    _head_may_be_running,
    _needs_teardown,
    _persist_quietly,
    stop_observer_head,
)
from ummanu.dispatch.observer_state import (
    ObserverRecord,
    load_observers,
    put_observers,
)

# A refused stop preserves the record until the terminal is confirmed gone.
STATE_STOP_PENDING = "stop-pending"
STATE_PAUSE_STOP_PENDING = "pause-stop-pending"
STATE_STOPPED_BY_PAUSE = "stopped-by-pause"
PENDING_STOP_STATES = (STATE_STOP_PENDING, STATE_PAUSE_STOP_PENDING)


def _stage_stop(
    runtime: Any, ref: str, record: ObserverRecord, request_id: str, reason: str
) -> dict[str, Any] | None:
    return stage_event(
        runtime,
        EVENT_STOPPED,
        ref,
        request_id,
        {"head": record.head, "reason": reason, "launches": record.launches},
    )


def _stop_observer(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    *,
    reason: str,
) -> dict[str, Any]:
    record = observers[ref]
    request_id = observer_request_id("stop", ref, record.generation, record.launches)
    try:
        event = _stage_stop(runtime, ref, record, request_id, reason)
    except OSError as exc:
        # The event has to be on disk before the terminal is gone, so an unwritable audit parks
        # the stop rather than performing an unrecordable one. The head stays up and is retried.
        _mark_stop_pending(record, STATE_STOP_PENDING, reason)
        return reconcile_outcome(
            "degraded",
            ref,
            "observer-stop-failed",
            head=record.head,
            reason=f"{reason}, and the stop could not be staged in the audit log: {exc}",
        )
    if not stop_observer_head(runtime, record):
        discard_event(runtime, request_id)
        _mark_stop_pending(record, STATE_STOP_PENDING, reason)
        return reconcile_outcome(
            "degraded",
            ref,
            "observer-stop-failed",
            head=record.head,
            reason=f"{reason}, and the observer terminal could not be stopped",
        )
    observers.pop(ref)
    outcome = reconcile_outcome("ok", ref, "observer-stopped", head=record.head, reason=reason)
    _persist_quietly(runtime, payload, observers)
    return _with_audit(outcome, commit_event(runtime, event))


def _mark_stop_pending(record: ObserverRecord, state: str, reason: str) -> None:
    """Keep the head on the books after a refused stop, handle included, so the retry can find it."""
    now = time.time()
    record.state = state
    record.state_reason = reason
    record.stopped_reason = reason
    record.last_action = "stop-failed"
    record.last_action_at = now
    if state == STATE_PAUSE_STOP_PENDING:
        record.paused_at = now


def freeze_observers(runtime: Any, payload: dict[str, Any], *, reason: str) -> dict[str, list[str]]:
    """Stop every observer head and say in the record why it is gone.

    Returns the sprints whose head is down under `stopped` and those whose stop the host refused
    under `failed`. A refused stop keeps its handle and is retried by the frozen tick.
    """
    observers = load_observers(payload)
    if not observers:
        return {"stopped": [], "failed": []}
    stopped: list[str] = []
    failed: list[str] = []
    try:
        for ref, record in sorted(observers.items()):
            if not _head_may_be_running(record):
                continue
            if _stop_for_pause(runtime, ref, record, reason):
                stopped.append(ref)
            else:
                failed.append(ref)
    finally:
        put_observers(payload, observers)
    return {"stopped": stopped, "failed": failed}


def _stop_for_pause(runtime: Any, ref: str, record: ObserverRecord, reason: str) -> bool:
    """Take one head down for a freeze. False leaves it on the books as a pending stop."""
    request_id = observer_request_id("freeze-stop", ref, record.generation, record.launches)
    try:
        event = _stage_stop(runtime, ref, record, request_id, reason)
    except OSError:
        _mark_stop_pending(record, STATE_PAUSE_STOP_PENDING, reason)
        return False
    if not stop_observer_head(runtime, record):
        discard_event(runtime, request_id)
        _mark_stop_pending(record, STATE_PAUSE_STOP_PENDING, reason)
        return False
    _mark_stopped_by_pause(record, reason)
    commit_event(runtime, event)
    return True


def _mark_stopped_by_pause(record: ObserverRecord, reason: str) -> None:
    now = time.time()
    record.handle = ""
    record.leaf = ""
    record.abandoned_handle = False
    record.state = STATE_STOPPED_BY_PAUSE
    record.state_reason = reason
    record.stopped_reason = reason
    record.paused_at = now
    record.last_action = "stopped-by-pause"
    record.last_action_at = now


def retry_pending_observer_stops(runtime: Any, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Retry pending observer stops, returning one classified result per attempt.

    Run this path even when production reconciliation is frozen. Repeated refusal
    must be visible as degraded instead of silently leaving a head running.
    """
    observers = load_observers(payload)
    pending = {
        ref: record
        for ref, record in sorted(observers.items())
        if record.state in PENDING_STOP_STATES and _needs_teardown(record)
    }
    if not pending:
        return []
    rows: list[dict[str, Any]] = []
    try:
        for ref, record in pending.items():
            reason = record.stopped_reason
            if record.state == STATE_PAUSE_STOP_PENDING:
                if _stop_for_pause(runtime, ref, record, reason):
                    rows.append(_retry_row(ref, "observer-stopped-by-pause", reason, ok=True))
                else:
                    rows.append(_retry_row(ref, "observer-stop-failed", reason))
                continue
            request_id = observer_request_id("stop", ref, record.generation, record.launches)
            try:
                event = _stage_stop(runtime, ref, record, request_id, reason)
            except OSError as exc:
                rows.append(
                    _retry_row(
                        ref,
                        "observer-stop-failed",
                        f"{reason}, and the stop could not be staged in the audit log: {exc}",
                    )
                )
                continue
            if not stop_observer_head(runtime, record):
                discard_event(runtime, request_id)
                rows.append(
                    _retry_row(
                        ref,
                        "observer-stop-failed",
                        f"{reason}, and the observer terminal could not be stopped",
                    )
                )
                continue
            observers.pop(ref)
            commit_event(runtime, event)
            rows.append(_retry_row(ref, "observer-stopped", reason, ok=True))
    finally:
        put_observers(payload, observers)
    return rows


def _retry_row(ref: str, action: str, reason: str, *, ok: bool = False) -> dict[str, Any]:
    return {
        "status": "ok" if ok else "degraded",
        "step": "observer-stop-retry",
        "sprint": ref,
        "action": action,
        "reason": reason,
    }


def resume_observers(payload: dict[str, Any]) -> list[str]:
    """Clear the freeze marks so the next tick brings the observers back.

    Resume launches nothing itself: the tick's own reconciliation is the single bring-up path.
    """
    observers = load_observers(payload)
    if not observers:
        return []
    resumed: list[str] = []
    for ref, record in sorted(observers.items()):
        # A freeze-stop the host refused is cleared too: the sprint is running again, so the head
        # that survived the freeze is the head of this sprint and the tick can find it alive.
        if record.state not in (STATE_STOPPED_BY_PAUSE, STATE_PAUSE_STOP_PENDING):
            continue
        record.state = "pending"
        record.state_reason = ""
        record.paused_at = 0.0
        record.stopped_reason = ""
        resumed.append(ref)
    put_observers(payload, observers)
    return resumed
