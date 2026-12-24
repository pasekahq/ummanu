"""Observer event delivery.

Delivery intents, attempt and failure counting, deferral, busy waits and the unreachable hold.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from ummanu.dispatch.observer_audit import _event_id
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
    delivery.next_at = 0.0
    delivery.reason = ""


def _acknowledge_delivery_from_resume(delivery: ObserverDelivery, resumes: list[dict[str, Any]]) -> None:
    """Advance only when the active batch's marker was written by its observer.

    A refused delivery counts here too: the marker only exists in a prompt that reached the head, so
    a resume naming it is proof of the turn whatever the dispatcher observed of the send.
    """

    if delivery.stage not in {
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
    # A fresh send is a fresh turn: the head is being asked again, so the ceiling on how long it
    # may hold this batch without going idle starts over here too.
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
        # A batch waiting for a busy head is held by it, so the turn ceiling runs from here even
        # though no prompt has been delivered yet.
        delivery.held_since = time.time()
    delivery.reason = reason


def _evidence_of(carrier: Any) -> dict[str, Any]:
    """The bounded delivery evidence a host answer or failure carries, or nothing."""
    evidence = getattr(carrier, "evidence", None)
    if hasattr(evidence, "to_json"):
        evidence = evidence.to_json()
    return dict(evidence) if isinstance(evidence, dict) else {}


def _delivery_subject(method: str) -> str:
    """Which delivery this is, in the words the sprint's evidence keeps it under.

    A wake is a prompt sent into an observer head already up; a launch delivery is the prompt a
    replacement head is brought up with. Neither is a reviewer bring-up, which belongs to a card.
    """
    return "observer-launch" if method == "launch" else "observer-wake"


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

    An attempt is counted with it: a delivery that failed before the pane was touched at all was
    still a turn the observer was owed and did not get.
    """
    _count_delivery_attempt(delivery, method)
    if method == "launch":
        delivery.launch_delivery_failures += 1
    else:
        delivery.wake_failures += 1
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
    """Persist bounded external-delivery retry state without creating a busy loop."""

    delivery = record.delivery
    _count_delivery_failure(delivery, method or delivery.method or "nudge", reason, evidence)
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
    return {
        "status": "degraded",
        "step": "observer-reconcile",
        "sprint": ref,
        "action": "observer-wake-deferred",
        "head": record.head,
        "delivery_id": delivery.delivery_id,
        "event_id": delivery.through_event,
        "reason": delivery.reason,
        "wake_failures": delivery.wake_failures,
        "launch_delivery_failures": delivery.launch_delivery_failures,
    }


def _wait_for_busy_delivery(
    record: ObserverRecord,
    ref: str,
    reason: str,
    *,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Keep an observed-working observer and its exact undelivered batch intact.

    The intent was already durable before the nudge. A `tui-idle` timeout with a busy body says the
    prompt was not sent, so it must not consume a failed-wake retry or arm an acknowledgement
    deadline; `WAITING_FOR_IDLE` puts it under the turn ceiling instead.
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
    return {
        "status": "degraded",
        "step": "observer-reconcile",
        "sprint": ref,
        "action": "observer-wake-busy",
        "head": record.head,
        "delivery_id": delivery.delivery_id,
        "event_id": delivery.through_event,
        "reason": reason,
    }


def observer_unreachable(record: ObserverRecord) -> bool:
    """Whether the last head one unacknowledged batch may replace has refused its wakes too."""
    delivery = record.delivery
    return (
        delivery.stage != DeliveryStage.IDLE
        and delivery.replacements >= OBSERVER_MAX_REPLACEMENTS
        and delivery.attempts >= observer_wake_max_attempts()
    )


def _hold_unreachable_observer(
    runtime: Any, ref: str, record: ObserverRecord, outcome: dict[str, Any]
) -> dict[str, Any]:
    """Keep the head and the fence instead of another replacement.

    The wakes keep retrying on their capped backoff, so a head that takes the batch after all is
    acknowledged and released the ordinary way.
    """
    delivery = record.delivery
    evidence = (
        f"{delivery.replacements} replaced heads refused the wakes of batch {delivery.delivery_id} "
        f"(through {delivery.through_event}); {delivery.wake_failures} wakes failed in total, "
        f"the last at {delivery.last_failure_method}: {delivery.last_failure_reason}"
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
    return {
        "status": "ok",
        "step": "observer-reconcile",
        "sprint": ref,
        "action": "observer-wake-pending",
        "head": record.head,
        "delivery_id": record.delivery.delivery_id,
        "event_id": record.delivery.through_event,
    }


def _redelivery_reason(status: dict[str, Any], delivery: ObserverDelivery, *, now: float) -> str:
    """Return the reason to redeliver, or empty text while awaiting acknowledgement.

    An observed idle head with readable activity may receive a known-sent batch
    again immediately. A pending DELIVERY_INTENT may never have reached the pane;
    its deadline, not idle state alone, controls retry.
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
