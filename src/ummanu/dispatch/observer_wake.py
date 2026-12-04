"""Observer wakes.

Delivering one event, provider-progress liveness, turn ceilings and replacing a head that made no
progress.
"""

from __future__ import annotations

import time
from typing import Any

from ummanu.codex_provider_events import CodexProviderSourceError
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
    OBSERVER_ROLE,
    _persist_quietly,
    _set_observer_state,
    observer_ack_deadline_seconds,
    observer_turn_ceiling_seconds,
    observer_unproven_turn_ceiling_seconds,
    observer_wake_max_attempts,
)
from ummanu.dispatch.observer_launch import _bind_codex_provider_ingress, _launch_observer
from ummanu.dispatch.observer_state import (
    DeliveryStage,
    ObserverDelivery,
    ObserverRecord,
    ObserverWakeLiveness,
)
from ummanu.dispatch.tui import READINESS_BUSY, delivery_readiness_state
from ummanu.dispatch.types import HostError
from ummanu.dispatch.worker_lifecycle import (
    CONTINUATION_NO_PROGRESS_BUSY_ATTEMPTS,
    ContinuationLivenessState,
    head_run_binding,
    residual_composer_class,
)
from ummanu.runtime import head as head_ops
from ummanu.runtime.codex_preflight import CodexFanoutRecordingError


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


def _observer_provider_source(
    record: ObserverRecord,
) -> tuple[head_ops.HeadRun | None, dict[str, Any], bool]:
    """Return this run's persisted provider source, never one found from the workspace."""
    stored = record.head_run if isinstance(record.head_run, dict) else {}
    try:
        run = head_ops.HeadRun.from_json(stored)
    except (head_ops.HeadRunError, head_ops.TaskRefError, TypeError, ValueError):
        return None, {}, False
    source_key = (
        "provider_source"
        if run.spec.adapter == "codex"
        else "provider_progress_source"
        if run.spec.adapter == "claude"
        else ""
    )
    if not source_key:
        return run, {}, False
    raw_source = run.fanout_policy.get(source_key)
    return run, dict(raw_source) if isinstance(raw_source, dict) else {}, source_key in run.fanout_policy


def _observer_has_provider_liveness_contract(record: ObserverRecord) -> bool:
    """Whether this wake must use run-bound provider progress.

Current bound runs retain this contract even when their telemetry breaks;
never fall back to screen liveness after losing a previously bound source.
Legacy runs without a provider binding take the separate unbound path.
    """
    _run, _source, source_present = _observer_provider_source(record)
    if source_present:
        return True
    return False


def _precontract_unbound_observer_source(record: ObserverRecord) -> bool:
    """Recognise, but never repair, the pre-rollout unbound Codex source shape.

    A current preflight source carries the run descriptor and the exact pre-pane baseline that makes
    later binding safe. Accepting a journal from the workspace now would be a retroactive identity
    claim.
    """
    run, source, _source_present = _observer_provider_source(record)
    if run is None or not source or source.get("state") != "unbound":
        return False
    run_id, fingerprint = head_run_binding(record.head_run)
    return not (
        run_id
        and str(source.get("run_id") or "") == run_id
        and str(source.get("head_run_fingerprint") or "") == fingerprint
        and str(source.get("workspace") or "") == run.workspace
        and str(source.get("role") or "") == OBSERVER_ROLE
        and source.get("task_ref") == run.task_ref.to_json()
        and str(source.get("root") or "")
        and isinstance(source.get("baseline"), list)
    )


def _begin_observer_wake_liveness(record: ObserverRecord) -> None:
    """Open one episode only at a new event-delivery boundary.

    An old terminal episode is replaced only after a later acknowledged batch opens a new delivery
    on the new HeadRun, never on an observation from an arbitrary same-workspace source.
    """
    if not _observer_has_provider_liveness_contract(record):
        return
    run_id, _ = head_run_binding(record.head_run)
    if not run_id:
        return
    if record.wake_liveness.bound or record.wake_liveness.terminal:
        record.wake_liveness = ObserverWakeLiveness.begin(record.head_run)
        return
    if (
        record.wake_liveness.state == ContinuationLivenessState.UNKNOWN
        and record.wake_liveness.reason == "missing"
    ):
        record.wake_liveness = ObserverWakeLiveness.begin(record.head_run)


def _observe_observer_wake_progress(record: ObserverRecord, runtime: Any, *, now: float) -> str:
    """Record one exact-run provider observation before any TUI readiness interpretation."""
    if not _observer_has_provider_liveness_contract(record):
        return "disabled"
    liveness = record.wake_liveness
    if not liveness.bound:
        # A malformed or historical episode cannot acquire a source halfway through a delivery.
        return "unknown"
    try:
        probe = getattr(runtime.host, "observer_provider_progress", None)
        evidence = (
            probe(record)
            if callable(probe)
            else {"state": "unavailable", "reason": "host has no observer provider-progress probe"}
        )
    except Exception as exc:  # noqa: BLE001 - observer bookkeeping never fails the tick
        evidence = {"state": "unavailable", "reason": f"provider-progress probe failed: {exc}"}
    return liveness.observe_provider(evidence, now, head_run=record.head_run)


def _observer_no_progress_evidence(record: ObserverRecord, status: dict[str, Any]) -> str:
    """Classify a stale exact cursor without making screen text liveness authority."""
    evidence = record.delivery.last_evidence if isinstance(record.delivery.last_evidence, dict) else {}
    evidence = (
        {**evidence, **(status.get("delivery_evidence") or {})}
        if isinstance(status.get("delivery_evidence"), dict)
        else evidence
    )
    if str(evidence.get("reason") or "") == "payload-left-in-composer":
        return "completed_turn_residual_composer"
    return residual_composer_class(evidence)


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
        return {
            "status": "degraded",
            "step": "observer-reconcile",
            "sprint": ref,
            "action": "observer-wake-liveness-persist-failed",
            "head": record.head,
            "reason": "observer provider-progress terminal outcome could not be persisted",
        }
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


def _observer_provider_failure(runtime: Any, record: ObserverRecord) -> dict[str, Any] | None:
    """The host's reading of this observer's own provider refusal, or None when it shows none."""
    probe = getattr(runtime.host, "observer_provider_failure", None)
    if not callable(probe) or not record.head_run.get("run_id"):
        return None
    try:
        reading = probe(record)
    except Exception:  # noqa: BLE001 - an unreadable source is no verdict; the wake decides
        return None
    if not isinstance(reading, dict) or reading.get("state") != "failed":
        return None
    if str(reading.get("run_id") or record.head_run.get("run_id")) != str(record.head_run.get("run_id")):
        return None
    return reading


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
    until = failure_until(kind, float(error.get("reset_at") or 0.0), now)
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
            return {
                "status": "degraded",
                "step": "observer-reconcile",
                "sprint": ref,
                "action": "observer-provider-failure-unrecorded",
                "head": record.head,
                "reason": f"resource health could not be written ({type(exc).__name__}); retried next tick",
            }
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


def _observer_wake_ceiling_seconds(record: ObserverRecord) -> int:
    """Allowed hold time for a head never observed ready for input.

An admitted provider cursor uses the bounded no-progress policy instead.
Other heads use the appropriate clock for unavailable or unbound telemetry.
    """
    if record.wake_liveness.admitted:
        return 0
    if _observer_has_provider_liveness_contract(record):
        return observer_unproven_turn_ceiling_seconds()
    return observer_turn_ceiling_seconds()


def _turn_ceiling_overrun(delivery: ObserverDelivery, ceiling: int, *, now: float) -> str:
    """Return why an unready head has held a batch too long, or empty text.

This ceiling covers a busy-looking head; it is longer than the acknowledgement
deadline for a head standing at its prompt.
    """
    if delivery.stage == DeliveryStage.IDLE:
        return ""
    if not delivery.held_since:
        # A record written before this ceiling existed. It runs from the first tick that sees the
        # head busy, never retroactively over a hold nobody was measuring.
        delivery.held_since = now
        return ""
    held = now - delivery.held_since
    if held < ceiling:
        return ""
    return (
        f"the observer head held this delivery for {int(held)}s without ever being ready for "
        f"input, past the {ceiling}s turn ceiling"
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
            return {
                "status": "degraded",
                "step": "observer-reconcile",
                "sprint": ref,
                "action": "observer-wake-liveness-persist-failed",
                "head": record.head,
                "reason": "observer provider-progress evidence could not be persisted",
            }
        if provider_observation == "progressed":
            return {
                "status": "ok",
                "step": "observer-reconcile",
                "sprint": ref,
                "action": "observer-wake-progressing",
                "head": record.head,
                "event_id": delivery.through_event or event_id,
                "reason": "an admitted exact-HeadRun provider cursor advanced",
            }
        # Every other observation — a baseline, a stall, an unbound, rejected or unreadable
        # source — carries on to the pane read.  An observation which cannot prove progress is
        # not a verdict about the head: it decides which of the two bounded no-progress ladders
        # below ends the wait, never whether the wait ends at all.
    # A last turn that ended on a provider refusal is not a busy or quiet head (ummanu-108): the
    # resource goes red until its reset and the observer is replaced on the next head of its chain,
    # with the same pending batch, before any nudge or ceiling reads the silence.
    refused = _observer_provider_failure(runtime, record)
    if refused is not None:
        return _replace_observer_for_provider_failure(runtime, payload, observers, ref, record, event, refused)
    if delivery.stage == DeliveryStage.RETRY_DEFERRED and now < delivery.next_at:
        return {
            "status": "degraded",
            "step": "observer-reconcile",
            "sprint": ref,
            "action": "observer-wake-deferred",
            "head": record.head,
            "delivery_id": delivery.delivery_id,
            "event_id": delivery.through_event,
            "reason": delivery.reason,
        }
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
            return {
                "status": "ok",
                "step": "observer-reconcile",
                "sprint": ref,
                "action": "observer-wake-no-progress",
                "head": record.head,
                "event_id": delivery.through_event or event_id,
                "attempts": attempts,
                "reason": delivery.reason,
            }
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
        return {
            "status": "ok",
            "step": "observer-reconcile",
            "sprint": ref,
            "action": "observer-wake-waiting",
            "head": record.head,
            "event_id": delivery.through_event or event_id,
            # What the provider source answered for this wait, so a head held by unprovable
            # telemetry is not read back as an ordinary busy observer.
            "admission": provider_observation,
            "reason": delivery.reason,
        }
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
    elif delivery.stage == DeliveryStage.RETRY_DEFERRED:
        _new_delivery_intent(
            delivery,
            method="nudge",
            through_event=delivery.through_event or event_id,
            resume_cursor=str(event.get("latest_resume_id") or ""),
            now=now,
            delivery_id=delivery.delivery_id,
        )
    elif delivery.stage == DeliveryStage.WAITING_FOR_IDLE and delivery.delivery_id:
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
    outcome = {
        "status": "ok",
        "step": "observer-reconcile",
        "sprint": ref,
        "action": "observer-redelivered" if redelivery else "observer-nudged",
        "head": record.head,
        "delivery_id": delivery.delivery_id,
        "event_id": delivery.through_event,
    }
    if redelivery:
        outcome["reason"] = redelivery
    return outcome


def _poll_codex_provider_ingress(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    record: ObserverRecord,
) -> dict[str, Any] | None:
    if _precontract_unbound_observer_source(record):
        # This record predates the descriptor/baseline contract.  In particular, do not install
        # an ingress which would scan the workspace and bind a journal retroactively; the pending
        # event path replaces this exact old HeadRun under its normal identity fence.
        return None
    _bind_codex_provider_ingress(runtime, payload, observers, ref, record)
    if not isinstance(record.head_run, dict) or not record.head_run.get("run_id"):
        # A record from before runtime HeadRuns cannot be identified as Codex from this field.
        # It is not promoted to an allowed policy state, but it remains on its established
        # non-provider lifecycle path rather than being misclassified as a Codex source failure.
        return None
    try:
        run = head_ops.HeadRun.from_json(record.head_run)
    except (head_ops.HeadRunError, head_ops.TaskRefError):
        # Older launch intents had a run id before the full HeadRun was returned by the host.
        # They cannot be identified as an attested Codex source, so leave their existing launch
        # recovery path intact.  Current Codex preflight records a complete source-bearing run.
        return None
    if run.spec.adapter != "codex" or not isinstance(run.fanout_policy.get("provider_source"), dict):
        return None
    try:
        runtime.host.poll_codex_provider_ingress(run)
    except (CodexProviderSourceError, CodexFanoutRecordingError) as exc:
        return {
            "status": "blocked",
            "step": "observer-reconcile",
            "sprint": ref,
            "action": "codex-provider-fanout-blocked",
            "policy_evidence": {"kind": "codex_provider_fanout", "state": "unknown"},
            "reason": str(exc),
        }
    return None
