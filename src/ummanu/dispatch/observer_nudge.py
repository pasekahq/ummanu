"""Delivering one event batch to a live observer, or replacing the head that cannot take it."""

from __future__ import annotations

import time
from typing import Any

from ummanu.dispatch.observer_audit import reconcile_outcome
from ummanu.dispatch.observer_bringup import _launch_observer
from ummanu.dispatch.observer_delivery import (
    _count_delivery_attempt,
    _defer_delivery,
    _evidence_of,
    _hold_unreachable_observer,
    _new_delivery_intent,
    _redelivery_reason,
    _set_delivery_waiting,
    _wait_for_busy_delivery,
    _wake_pending,
)
from ummanu.dispatch.observer_head import (
    OBSERVER_MAX_REPLACEMENTS,
    _persist_quietly,
    _set_observer_state,
    observer_ack_deadline_seconds,
    observer_wake_max_attempts,
)
from ummanu.dispatch.observer_state import (
    DeliveryStage,
    ObserverRecord,
    ObserverWakeLiveness,
)
from ummanu.dispatch.observer_wake import (
    _begin_observer_wake_liveness,
    _observe_observer_wake_progress,
    _observer_has_provider_liveness_contract,
    _observer_no_progress_evidence,
    _observer_provider_failure,
    _observer_wake_ceiling_seconds,
    _precontract_unbound_observer_source,
    _turn_ceiling_overrun,
)
from ummanu.dispatch.tui import (
    READINESS_BUSY,
    delivery_readiness_state,
)
from ummanu.dispatch.types import HostError
from ummanu.dispatch.worker_lifecycle import CONTINUATION_NO_PROGRESS_BUSY_ATTEMPTS


def _fail_delivery(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    record: ObserverRecord,
    event: dict[str, Any],
    reason: str,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Refuse one wake, retry it a bounded number of times, then replace the head.

    Once the retries are spent the delivery takes the replacement path: it stops this head before it
    opens the next one, and carries the same `delivery_id` and `through_event` into the new launch,
    so a resume still acknowledges exactly the batch that was owed.
    """
    outcome = _defer_delivery(record, ref, reason, method="nudge", evidence=evidence)
    if record.delivery.attempts < observer_wake_max_attempts():
        return outcome
    attempts = record.delivery.attempts
    if record.delivery.replacements >= OBSERVER_MAX_REPLACEMENTS:
        return _hold_unreachable_observer(runtime, ref, record, outcome)
    # The replacement opens its own delivery attempt count: the next failing batch gets the same
    # bounded retries before it costs the sprint another head.
    record.delivery.attempts = 0
    record.delivery.replacements += 1
    # An emergency replacement. The head has refused every wake it was given, so it is stuck or
    # gone; a stop that refused because it looked busy would leave the sprint on the head that is
    # not working and park the replacement behind a bounded backoff for as long as it stays stuck.
    replaced = _launch_observer(
        runtime,
        payload,
        observers,
        ref,
        record,
        pending_event=event,
        conditional_stop=False,
    )
    unlaunched = str(replaced.get("reason") or "")
    replaced["reason"] = f"{reason}; the observer head was replaced after {attempts} failed wakes"
    if unlaunched:
        replaced["reason"] += f"; that replacement did not come up: {unlaunched}"
    return replaced


def _replace_observer_for_no_progress(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    record: ObserverRecord,
    event: dict[str, Any] | None,
    *,
    reason: str,
) -> dict[str, Any]:
    """Persist the terminal exact-run outcome before the fenced stop/relaunch path."""
    record.wake_liveness.terminalize("replacement", reason)
    observers[ref] = record
    if not _persist_quietly(runtime, payload, observers):
        return reconcile_outcome(
            "degraded",
            ref,
            "observer-wake-liveness-persist-failed",
            head=record.head,
            reason="observer provider-progress terminal outcome could not be persisted",
        )
    # An emergency replacement too: the head is up and showing no provider progress, so it is
    # being taken down for being stuck rather than for being finished.
    replaced = _launch_observer(
        runtime,
        payload,
        observers,
        ref,
        record,
        pending_event=event,
        conditional_stop=False,
    )
    original = str(replaced.get("reason") or "")
    replaced["reason"] = reason + (f"; {original}" if original else "")
    return replaced


def _replace_observer_for_provider_failure(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    record: ObserverRecord,
    event: dict[str, Any] | None,
    reading: dict[str, Any],
) -> dict[str, Any]:
    """Record the refusing resource red, then replace the observer through the emergency path.

    The replacement walks the declared profile's chain (`_launch_observer`), so it lands on the
    other family while this resource is red, and it carries the same pending batch, if any.
    """
    from ummanu.head_health import failure_status, failure_until, until_text

    error = reading.get("error") if isinstance(reading.get("error"), dict) else {}
    kind = str(error.get("kind") or "")
    summary = " ".join(str(error.get("summary") or kind or "provider error").split())[:200]
    resource = str(reading.get("resource") or "")
    now = time.time()
    until = failure_until(kind, float(error.get("reset_at") or 0.0), now, at=float(error.get("at") or 0.0))
    if resource:
        try:
            runtime.head_health.record(
                resource,
                failure_status(kind),
                f"provider error in a turn of observer head {reading.get('head') or record.head}: {summary}",
                now=now,
                until=until,
            )
        except Exception as exc:  # noqa: BLE001 - the cache writer has no narrower contract
            return reconcile_outcome(
                "degraded",
                ref,
                "observer-provider-failure-unrecorded",
                head=record.head,
                reason=f"resource health could not be written ({type(exc).__name__}); retried next tick",
            )
    replaced = _replace_observer_for_no_progress(
        runtime,
        payload,
        observers,
        ref,
        record,
        event,
        reason=(
            f"provider failure: observer head {reading.get('head') or record.head} was refused by "
            f"{resource or '(unnamed resource)'} ({summary}); the resource is red until {until_text(until)}"
        ),
    )
    replaced["provider_failure"] = {"resource": resource, "error": summary, "until": until}
    if record.fallback_head:
        replaced["switched_to"] = record.fallback_head
    return replaced


def _adopt_precontract_unbound_observer(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    record: ObserverRecord,
    event: dict[str, Any],
    *,
    now: float,
) -> dict[str, Any]:
    """Replace an old unbound Codex observer without treating a workspace journal as its own."""
    if not record.wake_liveness.bound:
        record.wake_liveness = ObserverWakeLiveness.begin(record.head_run)
    record.wake_liveness.observe_provider(
        {
            "state": "unavailable",
            "reason": "pre-contract Codex observer source is unbound and has no exact baseline",
        },
        now,
        head_run=record.head_run,
    )
    _new_delivery_intent(
        record.delivery,
        method="replacement",
        through_event=str(event["event_id"]),
        resume_cursor=str(event.get("latest_resume_id") or ""),
        now=now,
        delivery_id=record.delivery.delivery_id,
    )
    return _replace_observer_for_no_progress(
        runtime,
        payload,
        observers,
        ref,
        record,
        event,
        reason=(
            "pre-contract Codex observer provider source is unbound; it cannot be rebound from "
            "workspace journal discovery and is being identity-fenced for replacement"
        ),
    )


def _wake_for_event(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    record: ObserverRecord,
    event: dict[str, Any],
) -> dict[str, Any]:
    """Deliver an immutable event batch to the observer queue.

    Repeat a sent delivery only when the head is demonstrably idle without an
    acknowledgement or its acknowledgement deadline expired; event age is not a trigger.
    """
    now = time.time()
    delivery = record.delivery
    event_id = str(event["event_id"])
    if delivery.stage == DeliveryStage.IDLE:
        _set_delivery_waiting(delivery, event, reason="observer has unacknowledged significant card work")
        _begin_observer_wake_liveness(record)
    if _precontract_unbound_observer_source(record):
        return _adopt_precontract_unbound_observer(runtime, payload, observers, ref, record, event, now=now)
    provider_observation = _observe_observer_wake_progress(record, runtime, now=now)
    if provider_observation != "disabled":
        # The cursor and its admission are durable before a pane read can cause delivery,
        # replacement or a return that leaves this process.  A fresh cursor is stronger than an
        # idle screen and means this exact observer is already making progress on the same batch.
        observers[ref] = record
        if not _persist_quietly(runtime, payload, observers):
            return reconcile_outcome(
                "degraded",
                ref,
                "observer-wake-liveness-persist-failed",
                head=record.head,
                reason="observer provider-progress evidence could not be persisted",
            )
        if provider_observation == "progressed":
            return reconcile_outcome(
                "ok",
                ref,
                "observer-wake-progressing",
                head=record.head,
                event_id=delivery.through_event or event_id,
                reason="an admitted exact-HeadRun provider cursor advanced",
            )
        # Every other observation — a baseline, a stall, an unbound, rejected or unreadable
        # source — carries on to the pane read.  An observation which cannot prove progress is
        # not a verdict about the head: it decides which of the two bounded no-progress ladders
        # below ends the wait, never whether the wait ends at all.
    # A last turn that ended on a provider refusal is not a busy or quiet head (ummanu-108): the
    # resource goes red until its reset and the observer is replaced on the next head of its chain,
    # with the same pending batch, before any nudge or ceiling reads the silence.
    refused = _observer_provider_failure(runtime, record)
    if refused is not None:
        return _replace_observer_for_provider_failure(
            runtime, payload, observers, ref, record, event, refused
        )
    if delivery.stage == DeliveryStage.RETRY_DEFERRED and now < delivery.next_at:
        return reconcile_outcome(
            "degraded",
            ref,
            "observer-wake-deferred",
            head=record.head,
            delivery_id=delivery.delivery_id,
            event_id=delivery.through_event,
            reason=delivery.reason,
        )
    active = delivery.stage in {DeliveryStage.DELIVERY_INTENT, DeliveryStage.AWAITING_ACK}
    try:
        status = getattr(runtime.host, "observer_status", lambda _record: {})(record)
    except (HostError, OSError, TypeError, ValueError) as exc:
        if active and now < delivery.deadline:
            # A terminal that could not be read says nothing about the head either way, and this
            # delivery's acknowledgement deadline is still running: waiting costs it nothing.
            return _wake_pending(ref, record)
        if delivery.stage == DeliveryStage.WAITING_FOR_IDLE:
            _new_delivery_intent(
                delivery,
                method="nudge",
                through_event=event_id,
                resume_cursor=str(event.get("latest_resume_id") or ""),
                now=now,
            )
        return _fail_delivery(
            runtime,
            payload,
            observers,
            ref,
            record,
            event,
            f"observer terminal could not be read: {exc}",
        )
    if not isinstance(status, dict) or not status.get("idle"):
        if provider_observation == "stalled" and _observer_has_provider_liveness_contract(record):
            liveness = record.wake_liveness
            liveness.no_progress_evidence = _observer_no_progress_evidence(record, status)
            attempts = liveness.note_busy(now)
            if attempts >= CONTINUATION_NO_PROGRESS_BUSY_ATTEMPTS:
                return _replace_observer_for_no_progress(
                    runtime,
                    payload,
                    observers,
                    ref,
                    record,
                    event,
                    reason=(
                        "the exact observer provider cursor remained unchanged through "
                        f"{attempts} bounded no-progress observations "
                        f"({liveness.no_progress_evidence})"
                    ),
                )
            _set_observer_state(
                record,
                "waiting",
                reason=(
                    "observer terminal is not ready and its exact provider cursor has not advanced "
                    f"({attempts}/{CONTINUATION_NO_PROGRESS_BUSY_ATTEMPTS})"
                ),
            )
            return reconcile_outcome(
                "ok",
                ref,
                "observer-wake-no-progress",
                head=record.head,
                event_id=delivery.through_event or event_id,
                attempts=attempts,
                reason=delivery.reason,
            )
        ceiling = _observer_wake_ceiling_seconds(record)
        if ceiling:
            overrun = _turn_ceiling_overrun(delivery, ceiling, now=now)
            if overrun:
                return _fail_delivery(runtime, payload, observers, ref, record, event, overrun)
        if active and now < delivery.deadline:
            return _wake_pending(ref, record)
        if delivery.stage == DeliveryStage.IDLE:
            _set_delivery_waiting(delivery, event, reason="observer terminal is not ready for a prompt")
        elif delivery.stage == DeliveryStage.WAITING_FOR_IDLE:
            delivery.reason = "observer terminal is not ready for a prompt"
        elif active:
            delivery.reason = (
                "the acknowledgement deadline expired and the observer terminal is still not ready "
                "for a prompt"
            )
        _set_observer_state(record, "waiting", reason=delivery.reason)
        return reconcile_outcome(
            "ok",
            ref,
            "observer-wake-waiting",
            head=record.head,
            event_id=delivery.through_event or event_id,
            # What the provider source answered for this wait, so a head held by unprovable
            # telemetry is not read back as an ordinary busy observer.
            admission=provider_observation,
            reason=delivery.reason,
        )
    redelivery = _redelivery_reason(status, delivery, now=now) if active else ""
    if active and not redelivery:
        return _wake_pending(ref, record)
    if active:
        # A repeat keeps the original high-water mark. A newer B may be visible to the observer,
        # but a resume for this turn still acknowledges only the unconfirmed A batch.
        _new_delivery_intent(
            delivery,
            method="nudge",
            through_event=delivery.through_event,
            resume_cursor=str(event.get("latest_resume_id") or ""),
            now=now,
        )
    elif delivery.stage == DeliveryStage.RETRY_DEFERRED or (
        delivery.stage == DeliveryStage.WAITING_FOR_IDLE and delivery.delivery_id
    ):
        # A direct delivery wait saw this same live pane busy before any send. Keep its marker and
        # high-water mark when it eventually becomes idle; a fresh id would make a later resume
        # unable to acknowledge the intent that was already written before that busy observation.
        _new_delivery_intent(
            delivery,
            method="nudge",
            through_event=delivery.through_event or event_id,
            resume_cursor=str(event.get("latest_resume_id") or ""),
            now=now,
            delivery_id=delivery.delivery_id,
        )
    else:
        _new_delivery_intent(
            delivery,
            method="nudge",
            through_event=event_id,
            resume_cursor=str(event.get("latest_resume_id") or ""),
            now=now,
        )
    observers[ref] = record
    if not _persist_quietly(runtime, payload, observers):
        return _defer_delivery(record, ref, "observer wake intent could not be persisted")
    try:
        # Delivery acceptance is a terminal concern. The causal acknowledgement is deliberately
        # out of band: the next normal reconciliation reads the observer's durable resume once,
        # instead of polling the complete audit stream while the prompt-delivery loop runs.
        accepted = runtime.host.nudge_observer(
            record,
            # `_observer_event_state` made this authoritative full read before delivery intent was
            # entered. Carry that exact snapshot to the document boundary: a second board read here
            # could fail after intent persistence and needlessly list the whole Pipeline again.
            sprint=event["sprint"],
            change=str(event.get("change") or "linked-card"),
            post_merge=list(event.get("post_merge") or []),
            stale_round=list(event.get("stale_round") or []),
        )
    except (AttributeError, HostError, OSError, TypeError, ValueError) as exc:
        evidence = _evidence_of(exc)
        if delivery_readiness_state(evidence) == READINESS_BUSY:
            return _wait_for_busy_delivery(
                record,
                ref,
                "observer terminal became busy before its event wake could be delivered",
                evidence=evidence,
            )
        return _fail_delivery(
            runtime,
            payload,
            observers,
            ref,
            record,
            event,
            f"observer wake failed: {exc}",
            evidence=evidence,
        )
    _count_delivery_attempt(delivery, "nudge")
    delivery.last_evidence = _evidence_of(accepted) or delivery.last_evidence
    delivery.stage = DeliveryStage.AWAITING_ACK
    delivery.sent_at = now
    delivery.held_since = now
    delivery.deadline = now + observer_ack_deadline_seconds()
    delivery.next_at = delivery.deadline
    delivery.reason = redelivery or "observer was nudged for an unacknowledged card event"
    _set_observer_state(record, "running")
    outcome = reconcile_outcome(
        "ok",
        ref,
        "observer-redelivered" if redelivery else "observer-nudged",
        head=record.head,
        delivery_id=delivery.delivery_id,
        event_id=delivery.through_event,
    )
    if redelivery:
        outcome["reason"] = redelivery
    return outcome
