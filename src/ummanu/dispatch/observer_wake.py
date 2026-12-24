"""Observer wake liveness.

Provider-progress sources, turn ceilings and no-progress evidence. Delivering a wake and replacing a
head stay in `ummanu.dispatch.observer`.
"""

from __future__ import annotations

from typing import Any

from ummanu.dispatch.observer_head import (
    OBSERVER_ROLE,
    observer_turn_ceiling_seconds,
    observer_unproven_turn_ceiling_seconds,
)
from ummanu.dispatch.observer_state import (
    DeliveryStage,
    ObserverDelivery,
    ObserverRecord,
    ObserverWakeLiveness,
)
from ummanu.dispatch.worker_lifecycle import (
    ContinuationLivenessState,
    head_run_binding,
    residual_composer_class,
)
from ummanu.runtime import head as head_ops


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
