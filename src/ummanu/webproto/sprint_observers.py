"""A sprint's observer as its documents state it: declared, launched, and what its delivery carried.

Delivery is a batch fact read from the dispatcher's cursors, and never acceptance (:data:`ACCEPTANCE_ISSUE`).
"""

from __future__ import annotations

from typing import Any

from ummanu.dispatch.observer_state import DeliveryStage, ObserverDelivery, delivery_evidence_summary
from ummanu.sprints import SPRINT_TERMINAL_STATUSES

#: A sprint observer's state. `stopped` (raised, now gone) and `not_declared` (`--observer none`)
#: are never folded into `not_started`.
OBSERVER_NOT_STARTED = "not_started"
OBSERVER_RUNNING = "running"
OBSERVER_UNAVAILABLE = "unavailable"
OBSERVER_STOPPED = "stopped"
OBSERVER_NOT_DECLARED = "not_declared"
#: A closed or stopped sprint: the tick stops its observer and drops the record, so no record means
#: gone, not coming.
OBSERVER_ENDED = "ended"

OBSERVER_LAUNCH_STATES = (
    OBSERVER_NOT_STARTED,
    OBSERVER_RUNNING,
    OBSERVER_UNAVAILABLE,
    OBSERVER_STOPPED,
    OBSERVER_NOT_DECLARED,
    OBSERVER_ENDED,
)

#: How a sprint row declares its observer; `malformed` is never read as `absent`.
OBSERVER_DECLARED = "declared"
OBSERVER_ABSENT = "absent"
OBSERVER_MALFORMED = "malformed"
#: The sprint board was unreadable. Not `absent`: the dispatcher state cannot prove a sprint
#: declared no observer.
OBSERVER_UNKNOWN = "unknown"

OBSERVER_DECLARATION_STATES = (
    OBSERVER_DECLARED,
    OBSERVER_ABSENT,
    OBSERVER_MALFORMED,
    OBSERVER_UNKNOWN,
)

#: Whether the journal holds one sprint comment; `absent` and `unknown` (unreadable) stay distinct.
COMMENT_SAVED = "saved"
COMMENT_ABSENT = "absent"
COMMENT_UNKNOWN = "unknown"

COMMENT_STATES = (COMMENT_SAVED, COMMENT_ABSENT, COMMENT_UNKNOWN)

#: Where a saved comment stands in the observer's technical delivery. Delivery is a batch fact:
#: at or before `acknowledged_through` the batch was acknowledged; after it the comment is in the
#: current or a later batch at that batch's stage. None of these states means acceptance
#: (:data:`ACCEPTANCE_ISSUE`, :data:`ACCEPTANCE_NOTICE`).
DELIVERY_SAVED = "saved"
DELIVERY_WAITING = "waiting"
DELIVERY_HANDED_OVER = "handed_over"
DELIVERY_ERROR = "error"
#: No readable production state, no observer record for the sprint, or a cursor the audit cannot
#: place. Never folded into the other states.
DELIVERY_UNKNOWN = "unknown"
#: A comment on a closed or stopped sprint: its observer is stopped and its record dropped, so no
#: batch will ever carry it.
DELIVERY_NOT_DELIVERABLE = "not_deliverable"

DELIVERY_STATES = (
    DELIVERY_SAVED,
    DELIVERY_WAITING,
    DELIVERY_HANDED_OVER,
    DELIVERY_ERROR,
    DELIVERY_NOT_DELIVERABLE,
    DELIVERY_UNKNOWN,
)

#: Stages of a fixed batch (sent or being retried); `idle` and `waiting_for_idle` have no
#: `through_event`.
_ACTIVE_STAGES = (DeliveryStage.DELIVERY_INTENT, DeliveryStage.AWAITING_ACK, DeliveryStage.RETRY_DEFERRED)

#: Stated in the answer itself so `handed_over` is not read as acceptance.
ACCEPTANCE_ISSUE = "issue:cf5c9f03ee0f92d3d347"
ACCEPTANCE_NOTICE = (
    "Delivery is not acceptance. Nothing in this document says the sprint's observer read this "
    "comment, agreed with it, or took it into account: what is established here is that the comment "
    "is saved and where the dispatcher's own delivery machinery has got it to. A semantic "
    f"acknowledgement is deferred by the owner and tracked as {ACCEPTANCE_ISSUE}."
)


def _comment_event(events: list[dict[str, Any]], reference: str, comment_id: str) -> dict[str, Any] | None:
    """The committed `commented` event of this sprint under this identifier, or nothing.

    Event id, ref and kind must all match, so one sprint is never answered with another's write.
    """
    if not comment_id:
        return None
    for event in events:
        if (
            str(event.get("event_id") or "") == comment_id
            and str(event.get("ref") or "") == reference
            and str(event.get("kind") or "") == "commented"
        ):
            return event
    return None


def _event_position(events: list[dict[str, Any]], event_id: str) -> int:
    """An event's index in the committed stream, or `-1`.

    The events must hold the ones the cursors name: a cursor is an installation-wide event id and may
    name an event of another sprint's card (`SprintReadLayer._journal`).
    """
    if not event_id:
        return -1
    for index, event in enumerate(events):
        if str(event.get("event_id") or "") == event_id:
            return index
    return -1


def _delivery_state(
    events: list[dict[str, Any]],
    comment_at: int,
    delivery: ObserverDelivery | None,
    *,
    reference: str,
) -> tuple[str, str]:
    """One comment's technical delivery, from the dispatcher's existing cursors:

    * no observer record, or a cursor the audit cannot place: `unknown`;
    * `acknowledged_through` at or after the comment: `handed_over` (delivery, not acceptance);
    * `waiting_for_idle`: `waiting` (the owed batch carries every event after the acknowledged one);
    * `delivery_intent` / `awaiting_ack` with `through_event` at or after the comment: `waiting`;
    * `retry_deferred` over the same range: `error`, with the recorded failure;
    * otherwise (`idle`, or a batch fixed before the comment): `saved`.
    """
    if delivery is None:
        return DELIVERY_UNKNOWN, (
            f"the dispatcher's production state holds no observer record for {reference}, so nothing "
            "here says whether a delivery batch has carried this comment"
        )
    acknowledged = delivery.acknowledged_through
    if acknowledged:
        at = _event_position(events, acknowledged)
        if at < 0:
            return DELIVERY_UNKNOWN, (
                f"the acknowledged delivery cursor {acknowledged} names an event the committed audit "
                "does not hold, so this comment cannot be placed against it"
            )
        if at >= comment_at:
            return DELIVERY_HANDED_OVER, (
                f"the observer of {reference} acknowledged a delivery batch through {acknowledged}, "
                "which is this comment's event or a later one; that is technical delivery of the "
                "batch and not a statement that the comment was read, accepted or taken into account"
            )
    if delivery.stage == DeliveryStage.WAITING_FOR_IDLE:
        return DELIVERY_WAITING, (
            f"a delivery batch for {reference} is held until its observer head is idle: "
            f"{delivery.reason or 'no reason recorded'}"
        )
    if delivery.stage in _ACTIVE_STAGES and delivery.through_event:
        at = _event_position(events, delivery.through_event)
        if at < 0:
            return DELIVERY_UNKNOWN, (
                f"the active delivery cursor {delivery.through_event} names an event the committed "
                "audit does not hold, so this comment cannot be placed against it"
            )
        if at >= comment_at:
            if delivery.stage == DeliveryStage.RETRY_DEFERRED:
                return DELIVERY_ERROR, (
                    "the delivery batch carrying this comment failed and is deferred for retry: "
                    + (delivery.last_failure_reason or "no reason recorded")
                    + "; the dispatcher owns the redelivery"
                )
            return DELIVERY_WAITING, (
                f"the delivery batch carrying this comment is {delivery.stage.value} and has not "
                "been acknowledged"
            )
    return (
        DELIVERY_SAVED,
        f"this comment is saved and no delivery batch of {reference}'s observer carries it yet",
    )


def _delivery_batch(delivery: ObserverDelivery) -> dict[str, Any]:
    """The delivery record fields this answer stands on, copied (as `_gate` does) so internals are
    not a contract; `evidence` is the same `delivery_evidence_summary` line the head is given.
    """
    return {
        "stage": delivery.stage.value,
        "delivery_id": delivery.delivery_id or None,
        "through_event": delivery.through_event or None,
        "acknowledged_through": delivery.acknowledged_through or None,
        "acknowledged_delivery_id": delivery.acknowledged_delivery_id or None,
        "wake_attempts": delivery.wake_attempts,
        "wake_failures": delivery.wake_failures,
        "launch_delivery_failures": delivery.launch_delivery_failures,
        "last_failure_reason": delivery.last_failure_reason or None,
        "evidence": delivery_evidence_summary(delivery) or None,
    }


def _declared_observer(sprint: dict[str, Any] | None) -> dict[str, Any]:
    """The observer a sprint row declares, in the three states the row can be in."""
    if sprint is None or "observer" not in sprint:
        return {"state": OBSERVER_ABSENT, "value": None, "profile": None}
    value = sprint.get("observer")
    if not isinstance(value, dict):
        return {"state": OBSERVER_MALFORMED, "value": None, "profile": None}
    return {
        "state": OBSERVER_DECLARED,
        "value": value,
        "profile": str(value.get("profile") or "") or None,
    }


def running_head(row: dict[str, Any]) -> str:
    """The profile the dispatcher's observer row runs: its fallback when one was launched, else its head."""
    return str(row.get("fallback_head") or row.get("head") or "")


def _launch_state(declared: dict[str, Any], row: dict[str, Any] | None, status: str) -> tuple[str, str]:
    """The observer's launch state, from the declaration, the sprint's status and the record.

    With no record, an ended sprint is `ended` (the tick stopped and dropped it), not `not_started`.
    """
    if row is None:
        if status in SPRINT_TERMINAL_STATUSES:
            return (
                OBSERVER_ENDED,
                f"this sprint is {status}: the tick stopped its observer and holds no record for it",
            )
        if declared["state"] == OBSERVER_DECLARED and (declared["value"] or {}).get("kind") == "none":
            return (
                OBSERVER_NOT_DECLARED,
                "this sprint declares no observer, so the tick raises none for it",
            )
        return (
            OBSERVER_NOT_STARTED,
            "the sprint is saved and the production tick holds no observer for it yet",
        )
    if bool(row.get("alive")):
        running = running_head(row) or "an unnamed profile"
        fallback = f", a fallback of {row.get('head')}" if row.get("fallback_head") else ""
        return OBSERVER_RUNNING, f"an observer head is up on {running}{fallback}"
    return (
        OBSERVER_STOPPED,
        "the dispatcher holds an observer record whose head is not alive: "
        + str(row.get("heartbeat_state") or "no heartbeat evidence"),
    )


def _observer_record(row: dict[str, Any]) -> dict[str, Any]:
    """The part of the dispatcher's observer row a watching page reads.

    Keeps `delivery`: the observer skill copies `delivery_id` and `through_event` from it into the
    acknowledging resume. `deferred_reason` and the idle pair explain why a declared observer is not up.
    """
    delivery = row.get("delivery")
    return {
        "head": running_head(row) or None,
        "delivery": delivery if isinstance(delivery, dict) else None,
        "deferred_reason": str(row.get("deferred_reason") or "") or None,
        "idle_since": row.get("idle_since") or None,
        "idle_reason": str(row.get("idle_reason") or "") or None,
        "state": str(row.get("state") or "") or None,
        "alive": bool(row.get("alive")),
        "pid_known": bool(row.get("pid_known")),
        "heartbeat_state": str(row.get("heartbeat_state") or "") or None,
        "bound": bool(row.get("bound")),
        "paused": bool(row.get("paused")),
        "launches": row.get("launches"),
        "last_action": str(row.get("last_action") or "") or None,
        "last_action_at": row.get("last_action_at"),
        "stopped_reason": str(row.get("stopped_reason") or "") or None,
    }
