"""Observer event delivery.

Delivery intents, attempt and failure counting, deferral, busy waits and the unreachable hold.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from ummanu.dispatch.observer_audit import _event_id, reconcile_outcome
from ummanu.dispatch.observer_head import (
    OBSERVER_MAX_REPLACEMENTS,
    OBSERVER_ROLE,
    OBSERVER_WAKE_RETRY_INITIAL_SECONDS,
    OBSERVER_WAKE_RETRY_MAX_SECONDS,
    _set_observer_state,
    observer_ack_deadline_seconds,
    observer_wake_max_attempts,
)
from ummanu.dispatch.observer_state import DeliveryStage, ObserverDelivery, ObserverRecord


def _reset_delivery_to_idle(
    delivery: ObserverDelivery,
    *,
    acknowledged_through: str,
    acknowledged_delivery_id: str,
    acknowledged_resume_id: str,
) -> None:
    delivery.stage = DeliveryStage.IDLE
    delivery.acknowledged_through = acknowledged_through
    delivery.acknowledged_delivery_id = acknowledged_delivery_id
    delivery.acknowledged_resume_id = acknowledged_resume_id
    delivery.pending_from = ""
    delivery.delivery_id = ""
    delivery.method = ""
    delivery.through_event = ""
    delivery.resume_cursor = ""
    delivery.resume_cursor_known = True
    delivery.sent_at = 0.0
    delivery.held_since = 0.0
    delivery.deadline = 0.0
    delivery.attempts = 0
    delivery.replacements = 0
    delivery.replaced_run_id = ""
    delivery.next_at = 0.0
    delivery.reason = ""


def _acknowledge_delivery_from_resume(delivery: ObserverDelivery, resumes: list[dict[str, Any]]) -> None:
    """Advance only when the active batch's marker was written by its observer.

    A refused delivery counts here too: the marker only exists in a prompt that reached the head, so
    a resume naming it is proof of the turn whatever the dispatcher observed of the send.
    """

    # A waiting batch may already be with the head, when only its repeat found the head busy.
    if delivery.stage not in {
        DeliveryStage.WAITING_FOR_IDLE,
        DeliveryStage.DELIVERY_INTENT,
        DeliveryStage.AWAITING_ACK,
        DeliveryStage.RETRY_DEFERRED,
    }:
        return
    if not delivery.delivery_id or not delivery.through_event:
        return
    for resume in reversed(resumes):
        payload = resume.get("payload")
        actor = resume.get("actor")
        if not isinstance(payload, dict) or not isinstance(actor, dict):
            continue
        if str(actor.get("role") or "") != OBSERVER_ROLE:
            continue
        if (
            str(payload.get("delivery_id") or "") != delivery.delivery_id
            or str(payload.get("through_event") or "") != delivery.through_event
        ):
            continue
        resume_id = _event_id(resume)
        if not resume_id:
            continue
        _reset_delivery_to_idle(
            delivery,
            acknowledged_through=delivery.through_event,
            acknowledged_delivery_id=delivery.delivery_id,
            acknowledged_resume_id=resume_id,
        )
        return


def _new_delivery_intent(
    delivery: ObserverDelivery,
    *,
    method: str,
    through_event: str,
    resume_cursor: str,
    now: float,
    delivery_id: str = "",
) -> None:
    """Fix a high-water mark before an external observer action."""

    delivery.stage = DeliveryStage.DELIVERY_INTENT
    delivery.pending_from = ""
    delivery.delivery_id = delivery_id or "delivery-" + uuid.uuid4().hex
    delivery.method = method
    delivery.through_event = through_event
    delivery.resume_cursor = resume_cursor
    delivery.resume_cursor_known = True
    delivery.sent_at = now
    # A fresh send is a fresh turn, so the turn ceiling starts over too.
    delivery.held_since = now
    delivery.deadline = now + observer_ack_deadline_seconds()
    delivery.next_at = delivery.deadline
    delivery.reason = f"{method} delivery intent is persisted before external action"


def _prepare_launch_delivery(record: ObserverRecord, event: dict[str, Any]) -> str:
    """Put a replacement launch through the same state machine as a terminal nudge."""

    delivery = record.delivery
    now = time.time()
    active = delivery.stage in {DeliveryStage.DELIVERY_INTENT, DeliveryStage.AWAITING_ACK}
    retrying = delivery.stage == DeliveryStage.RETRY_DEFERRED
    _new_delivery_intent(
        delivery,
        method="launch",
        through_event=(delivery.through_event if active or retrying else str(event["event_id"])),
        resume_cursor=str(event.get("latest_resume_id") or ""),
        now=now,
        delivery_id=delivery.delivery_id if active or retrying else "",
    )
    return delivery.through_event


def _set_delivery_waiting(delivery: ObserverDelivery, event: dict[str, Any], *, reason: str) -> None:
    if delivery.stage == DeliveryStage.IDLE:
        delivery.stage = DeliveryStage.WAITING_FOR_IDLE
        delivery.pending_from = str(event.get("pending_from") or event.get("event_id") or "")
        # The turn ceiling runs from here even though no prompt has been delivered yet.
        delivery.held_since = time.time()
    delivery.reason = reason


def _evidence_of(carrier: Any) -> dict[str, Any]:
    """The bounded delivery evidence a host answer or failure carries, or nothing."""
    evidence = getattr(carrier, "evidence", None)
    if hasattr(evidence, "to_json"):
        evidence = evidence.to_json()
    return dict(evidence) if isinstance(evidence, dict) else {}


def _delivery_subject(method: str) -> str:
    """The name sprint evidence keeps a delivery under.

    A wake is a prompt sent into a head already up; a launch delivery is the prompt a replacement head is
    brought up with. `progress` is no delivery: a held head was looked at and stood still.
    """
    return {"launch": "observer-launch", "progress": "observer-progress"}.get(method, "observer-wake")


def _count_delivery_attempt(delivery: ObserverDelivery, method: str) -> None:
    """Count one attempt to put a batch in front of the observer, however it ends."""
    if method == "launch":
        delivery.launch_delivery_attempts += 1
    else:
        delivery.wake_attempts += 1


def _count_delivery_failure(
    delivery: ObserverDelivery,
    method: str,
    reason: str,
    evidence: dict[str, Any] | None = None,
) -> None:
    """Record one delivery that did not reach the head, as sprint evidence rather than as state.

    An attempt is counted with it, even when the pane was never touched: the observer was owed that turn.
    """
    _count_delivery_attempt(delivery, method)
    if method == "launch":
        delivery.launch_delivery_failures += 1
    else:
        delivery.wake_failures += 1
    _note_delivery_failure(delivery, method, reason, evidence)


def _note_delivery_failure(
    delivery: ObserverDelivery, method: str, reason: str, evidence: dict[str, Any] | None = None
) -> None:
    """Keep the last failure's reason, time, method and evidence, without counting an attempt."""
    delivery.last_failure_reason = reason
    delivery.last_failure_at = time.time()
    delivery.last_failure_method = _delivery_subject(method)
    if evidence:
        delivery.last_evidence = dict(evidence)


def _defer_delivery(
    record: ObserverRecord,
    ref: str,
    reason: str,
    *,
    method: str = "",
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Put a failed delivery's batch on a capped exponential backoff.

    It counts as a failed delivery unless `method` is `progress`.
    """

    delivery = record.delivery
    failed = _note_delivery_failure if method == "progress" else _count_delivery_failure
    failed(delivery, method or delivery.method or "nudge", reason, evidence)
    delivery.stage = DeliveryStage.RETRY_DEFERRED
    delivery.attempts += 1
    delay = min(
        OBSERVER_WAKE_RETRY_INITIAL_SECONDS * (2 ** (delivery.attempts - 1)),
        OBSERVER_WAKE_RETRY_MAX_SECONDS,
    )
    delivery.next_at = time.time() + delay
    delivery.deadline = 0.0
    delivery.reason = f"{reason}; retry in {delay}s"
    _set_observer_state(record, "wake-deferred", reason=delivery.reason)
    return reconcile_outcome(
        "degraded",
        ref,
        "observer-wake-deferred",
        head=record.head,
        delivery_id=delivery.delivery_id,
        event_id=delivery.through_event,
        reason=delivery.reason,
        wake_failures=delivery.wake_failures,
        launch_delivery_failures=delivery.launch_delivery_failures,
    )


def _wait_for_busy_delivery(
    record: ObserverRecord,
    ref: str,
    reason: str,
    *,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Keep an observed-working observer and its exact undelivered batch intact.

    The prompt was never sent, so this consumes no failed-wake retry and arms no acknowledgement deadline;
    `WAITING_FOR_IDLE` puts the batch under the turn ceiling instead.
    """
    delivery = record.delivery
    delivery.stage = DeliveryStage.WAITING_FOR_IDLE
    delivery.deadline = 0.0
    delivery.next_at = 0.0
    if not delivery.held_since:
        delivery.held_since = time.time()
    delivery.reason = reason
    if evidence:
        delivery.last_evidence = dict(evidence)
    _set_observer_state(record, "waiting", reason=reason)
    return reconcile_outcome(
        "degraded",
        ref,
        "observer-wake-busy",
        head=record.head,
        delivery_id=delivery.delivery_id,
        event_id=delivery.through_event,
        reason=reason,
    )


def observer_unreachable(record: ObserverRecord) -> bool:
    """Whether the last replacement one unacknowledged batch may cost did not take the batch either."""
    delivery = record.delivery
    return (
        delivery.stage != DeliveryStage.IDLE
        and delivery.replacements >= OBSERVER_MAX_REPLACEMENTS
        and delivery.last_failure_method != "observer-launch"
        and delivery.attempts >= observer_wake_max_attempts()
    )


def _hold_unreachable_observer(
    runtime: Any, ref: str, record: ObserverRecord, outcome: dict[str, Any]
) -> dict[str, Any]:
    """Keep the head and the fence instead of another replacement.

    The wakes keep retrying on their capped backoff, so a head that takes the batch after all is released the
    ordinary way.
    """
    delivery = record.delivery
    evidence = (
        f"{delivery.replacements} replaced heads did not take batch {delivery.delivery_id} "
        f"(through {delivery.through_event}); {delivery.wake_failures} wakes failed in total, "
        f"last failure: {delivery.last_failure_reason}"
    )
    _set_observer_state(record, "unreachable", reason=evidence)
    return {
        **outcome,
        "action": "observer-unreachable",
        "reason": f"{outcome['reason']}; no further replacement: {evidence}",
        "replacements": delivery.replacements,
    }


def _wake_pending(ref: str, record: ObserverRecord) -> dict[str, Any]:
    """A delivery that is on the head and still within its acknowledgement deadline."""
    return reconcile_outcome(
        "ok",
        ref,
        "observer-wake-pending",
        head=record.head,
        delivery_id=record.delivery.delivery_id,
        event_id=record.delivery.through_event,
    )


def _redelivery_reason(status: dict[str, Any], delivery: ObserverDelivery, *, now: float) -> str:
    """Why to redeliver now, or empty text while awaiting acknowledgement.

    An idle head with readable activity gets a known-sent batch again at once. A DELIVERY_INTENT may never
    have reached the pane, so its deadline, not idleness, controls the retry.
    """
    if now >= delivery.deadline:
        return (
            "the acknowledgement deadline expired with this batch unacknowledged after "
            f"{int(now - delivery.sent_at)}s"
        )
    if delivery.stage != DeliveryStage.AWAITING_ACK:
        return ""
    try:
        # Read for its readability alone: the value is not compared against anything.
        float(status.get("last_activity"))
    except (TypeError, ValueError):
        return ""
    return (
        "the observer became idle without acknowledging this batch "
        f"{int(now - delivery.sent_at)}s after it was sent"
    )
