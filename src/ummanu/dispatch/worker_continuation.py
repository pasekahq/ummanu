"""Retained/red worker continuation and its bounded delivery recovery.

Owns the durable red intent, the board transition, continuation delivery and the confirmed-stop replacement
handoff. Models live in worker_lifecycle and launches in worker_launch; the runtime is a collaborator, as in
worker_report.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from ummanu.board.models import CardState
from ummanu.dispatch import attempt_accounting
from ummanu.dispatch.candidate_ledger import ledger_entry
from ummanu.dispatch.gate import reset_gate_observation as _reset_gate_observation
from ummanu.dispatch.handoff_liveness import (
    PENDING_ATTEMPT,
    PENDING_UNPROVABLE,
    durable_view,
    no_progress_exhausted,
    observe_pending_handoff,
    provider_evidence,
)
from ummanu.dispatch.helpers import WORKER_REPORT_MARKERS, scrub_host_output
from ummanu.dispatch.host_runtime.contracts import _record_worker_delivery_evidence
from ummanu.dispatch.launch import (
    STAGE_REWORK,
    WORKER_ROLE,
    clear_launch_intent as _clear_launch_intent,
    launch_intent_unwritable as _launch_intent_unwritable,
)
from ummanu.dispatch.state import (
    DispatcherRecord,
    PersistedDeliveryEvidence,
    PersistedGateReceipt,
    attempt_request_id as _attempt_request_id,
    now_rfc3339,
)
from ummanu.dispatch.tui import (
    READINESS_BUSY,
    delivery_readiness_state as _delivery_readiness_state,
)
from ummanu.dispatch.types import HostError
from ummanu.dispatch.watchdog import reset_wait as _reset_wait
from ummanu.dispatch.worker_launch import (
    base_sync_fields as _base_sync_fields,
    bring_up_worker_head as _bring_up_worker_head,
    write_worker_relaunch_intent as _write_worker_relaunch_intent,
)
from ummanu.dispatch.worker_lifecycle import (
    BUSY_RETRY_INITIAL_SECONDS,
    BUSY_RETRY_MAX_SECONDS,
    CONTINUATION_NO_PROGRESS_BUSY_ATTEMPTS,
    ContinuationLivenessState,
    ContinuationProviderCondition,
    ContinuationRecoveryRung,
    WorkerContinuationLiveness,
    residual_composer_class,
)
from ummanu.runtime.head.handoff import (
    HANDOFF_DEFERRED,
    HANDOFF_NOT_STARTED,
    HANDOFF_SETTLE,
    active_budget,
    handoff_pending_stage,
)


def recover_worker_continuation(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    marker: str | None,
) -> dict[str, Any] | None:
    """Recover delivery after the report lookup, before report consumption or shared wait policy.

    A terminal marker can prove delivery. Red-transition replay is a separate entry point: it must run
    before a report of the newly reserved generation is looked up.
    """
    ref = task["ref"]
    continuation = record.worker_continuation
    if continuation.delivery_pending:
        if marker in WORKER_REPORT_MARKERS:
            # A report after the resume phase opened proves the continuation arrived: never rewrite TASK.md
            # or replay the prompt over a completed turn.
            continuation.confirm_delivery()
            records[ref] = record
            runtime.save_records(payload, records)
            return _finish_retained_worker_resume(
                runtime,
                task,
                record,
                records,
                payload,
                attempt_id,
                phase=continuation.phase or "gate",
            )
        if _production_authority(runtime, record) and continuation.retained:
            # A production pass owns this delivery as a resumable handoff, whatever its stage.
            return _production_continuation(
                runtime, task, record, records, payload, attempt_id, phase=continuation.phase or "gate"
            )
        # Sample progress before reading the persisted backoff: a new provider cursor beats a busy pane and
        # resets only that ladder, never the HeadRun.
        now = time.time()
        provider_observation = _observe_retained_continuation_progress(runtime, task, record, now=now)
        blocked = _block_unadmitted_continuation_liveness(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            phase=continuation.phase or "gate",
            observation=provider_observation,
        )
        if blocked is not None:
            return blocked
        fresh_provider_progress = provider_observation == "progressed"
        pending = _continuation_recovery_window(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            phase=continuation.phase or "gate",
            fresh_provider_progress=fresh_provider_progress,
            now=now,
        )
        if pending is not None:
            return pending
        records[ref] = record
        runtime.save_records(payload, records)
        if (
            fresh_provider_progress
            and record.worker_continuation_liveness.recovery_rung
            != ContinuationRecoveryRung.SAFE_RECOVERY_RESUME_ONCE
        ):
            continuation.busy_next_at = now + BUSY_RETRY_INITIAL_SECONDS
            return _retained_worker_busy_deferred(
                ref,
                record,
                attempt_id,
                continuation.phase or "gate",
                delay=BUSY_RETRY_INITIAL_SECONDS,
            )
        if not continuation.busy_retry_due(time.time()):
            return _retained_worker_busy_deferred(ref, record, attempt_id, continuation.phase or "gate")
        # Nothing is woken from here: re-entering the transition asks the heartbeat again before reopening.
        return _deliver_red_continuation(
            runtime, task, record, records, payload, attempt_id, phase=continuation.phase or "gate"
        )
    if continuation.delivery_confirmed:
        # The tick died before the round this delivery opened was recorded: finishing again keeps the
        # rework off the round the verdict closed.
        return _finish_retained_worker_resume(
            runtime, task, record, records, payload, attempt_id, phase=continuation.phase or "gate"
        )
    return None


def begin_red_transition(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    phase: str,
    move_reason: str,
    verdict_outcome: str,
    decision: str = "",
    decision_body: str = "",
    decision_protocol_prerequisites: tuple[str, ...] = (),
) -> dict[str, Any]:
    """The only way a card goes back to In progress for rework.

    The order is fixed: the intent is on disk with its phase, report baseline and move reason; the board
    moves; only then is it decided whether the held session or a replacement takes the continuation.
    Holding a session is not a precondition.
    """
    ref = task["ref"]
    baseline = len(task.get("comments") or [])
    if not decision:
        record.report_decision_id = ""
    # Reserved with the intent, before the move: a completion that computed its generation would, when
    # re-entered, hand one rework round two. The observer's instruction is frozen in the same write, so a
    # newer decision comment cannot replace it.
    record.worker_continuation.begin_red_transition(
        phase,
        baseline,
        move_reason,
        verdict_outcome,
        decision,
        reserved_generation=record.report_generation + 1,
        decision_body=decision_body,
        decision_protocol_prerequisites=decision_protocol_prerequisites,
    )
    records[ref] = record
    runtime.save_records(payload, records)
    return complete_red_transition(runtime, task, record, records, payload, attempt_id, ref=ref)


def complete_red_transition(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    ref: str,
) -> dict[str, Any]:
    """Finish the open red transition from the board as it is now.

    The move is keyed on the baseline the intent was opened against, so a replay after a crash moves the
    card once. The verdict is not re-read: the transition carries its own reason.
    """
    continuation = record.worker_continuation
    phase = continuation.phase or "gate"
    baseline = continuation.report_baseline
    if not continuation.decision:
        # A decision's verdict was already recorded at the park; recording it again would overwrite it.
        runtime._record_verdict_routing(ref, record, continuation.verdict_outcome)
    attempt_accounting.terminal_effect(
        runtime,
        task,
        record,
        target=CardState.IN_PROGRESS,
        reason=continuation.move_reason,
        # The board takes a card out of Assessment only with a decision; a red gate has and needs none.
        decision=continuation.decision,
        request_id=_attempt_request_id(record.attempt_id or attempt_id, f"{phase}-red", ref, str(baseline)),
        terminal_state="in_progress",
        disposition="rework",
        verdict=(
            "red"
            if continuation.verdict_outcome.endswith("_red")
            else continuation.verdict_outcome
            if continuation.verdict_outcome in {"green", "red"}
            else "missing"
        ),
        # A decision's rework round acts on a rejection already ledgered when the card parked.
        rejected_candidate=None if continuation.decision else ledger_entry(runtime, ref, record),
    )
    moved = runtime.reader.show(ref)
    # The previous round's report stays behind this baseline, so no tick reads it as this one's.
    record.comment_baseline = max(len(moved.get("comments") or []), baseline)
    # Where the next verdict is scanned from, so the one just acted on is not read again.
    record.review_baseline = record.comment_baseline
    # Assigned from the reservation, never advanced; only a legacy transition without one advances.
    previous_generation = record.report_generation
    record.report_generation = continuation.reserved_generation or record.report_generation + 1
    if continuation.retained:
        successor = getattr(runtime.host, "retained_local_run_snapshot_successor", None)
        if callable(successor):
            record.worker_local_run_snapshot = successor(
                moved,
                previous_generation,
                record.report_generation,
                record.worker_local_run_snapshot,
            )
    # Always assigned with the round: a red gate has no decision, and an inherited one would hand the
    # worker an adjudication of findings its code has already answered.
    record.report_decision = continuation.decision_body
    record.report_protocol_prerequisites = continuation.decision_protocol_prerequisites
    record.gate_attestation = PersistedGateReceipt()
    _reset_gate_observation(record)
    # The judged round ends here: a stale review pin would refuse the rework's merge.
    record.review_commit = ""
    _reset_wait(record, "review")
    _reset_wait(record, "worker")
    records[ref] = record
    runtime.save_records(payload, records)
    return _deliver_red_continuation(runtime, moved, record, records, payload, attempt_id, phase=phase)


def _deliver_red_continuation(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    phase: str,
) -> dict[str, Any]:
    """Hand a red verdict back to the session that wrote the code, or to one replacement.

    The suspension is re-confirmed at the moment of use, the delivery boundary is durable before the worker
    is woken, and every way out that cannot reuse the session goes through a confirmed stop first.
    """
    ref = task["ref"]
    continuation = record.worker_continuation
    if _production_authority(runtime, record) and continuation.retained:
        return _production_continuation(runtime, task, record, records, payload, attempt_id, phase=phase)
    step = "review" if phase == "review" else "gate"
    opening_delivery = not continuation.delivery_pending
    fresh_provider_progress = False
    if continuation.delivery_pending:
        now = time.time()
        provider_observation = _observe_retained_continuation_progress(runtime, task, record, now=now)
        blocked = _block_unadmitted_continuation_liveness(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            phase=phase,
            observation=provider_observation,
        )
        if blocked is not None:
            return blocked
        fresh_provider_progress = provider_observation == "progressed"
        pending = _continuation_recovery_window(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            phase=phase,
            fresh_provider_progress=fresh_provider_progress,
            now=now,
        )
        if pending is not None:
            return pending
        if (
            record.worker_continuation_liveness.recovery_rung
            == ContinuationRecoveryRung.SAFE_RECOVERY_RESUME_ONCE
        ):
            if not record.worker_continuation_liveness.allow_safe_recovery_resume_once():
                record.worker_continuation_liveness.terminalize(
                    "replacement", "safe recovery resume was already spent"
                )
                records[ref] = record
                runtime.save_records(payload, records)
                return _restart_red_worker(
                    runtime,
                    task,
                    record,
                    records,
                    payload,
                    attempt_id,
                    continuation_reason="safe recovery resume was already spent",
                    phase=phase,
                )
            # A once-only capability: persist spending it before delivery touches the pane.
            records[ref] = record
            runtime.save_records(payload, records)
    if continuation.retained:
        try:
            # A SIGCONT since the suspension was confirmed would make this a second writer: ask the
            # heartbeat again.
            runtime.host.confirm_worker_retained(record)
        except HostError as exc:
            reason = scrub_host_output(str(exc))
            unconfirmed = runtime._stop_worker_confirmed(record, ref, step=step, attempt_id=attempt_id)
            if unconfirmed is not None:
                return unconfirmed
            return _restart_red_worker(
                runtime,
                task,
                record,
                records,
                payload,
                attempt_id,
                continuation_reason=reason,
                phase=phase,
                worker_stopped=True,
            )
        if opening_delivery:
            # Durable before the worker is woken: a tick that died after delivery would otherwise replay
            # with the old done marker read as the new round's completion.
            continuation.begin_delivery(phase, time.time())
            record.worker_continuation_liveness = WorkerContinuationLiveness.begin(record.worker_head_run)
            # Establish the provider cursor before SIGCONT: the first observation is a baseline.
            provider_observation = _observe_retained_continuation_progress(
                runtime, task, record, now=time.time()
            )
            blocked = _block_unadmitted_continuation_liveness(
                runtime,
                task,
                record,
                records,
                payload,
                attempt_id,
                phase=phase,
                observation=provider_observation,
            )
            if blocked is not None:
                return blocked
            fresh_provider_progress = provider_observation == "progressed"
            records[ref] = record
            runtime.save_records(payload, records)
            pending = _continuation_recovery_window(
                runtime,
                task,
                record,
                records,
                payload,
                attempt_id,
                phase=phase,
                fresh_provider_progress=fresh_provider_progress,
                now=time.time(),
            )
            if pending is not None:
                return pending
        else:
            # An already-open boundary: recreating liveness would make no-progress unbounded.
            records[ref] = record
            runtime.save_records(payload, records)
        try:
            # A restarted dispatcher has no process-local ingress: install it from the durable run, with the
            # runtime's usual persist/stop/block callbacks, before this delivery.
            runtime.bind_codex_provider_ingress(record, records, payload, role="worker", reference=ref)
            runtime.host.resume_worker(task, record)
        except HostError as exc:
            if _delivery_readiness_state(exc) == READINESS_BUSY:
                # The owned pane was working before anything was sent: neither acknowledgement nor a
                # dead-head vote, so keep the continuation and retry.
                _record_worker_delivery_evidence(record, exc)
                liveness = record.worker_continuation_liveness
                # Fresh provider progress outranks a busy pane: it keeps this HeadRun and only restarts the
                # no-progress ladder.
                if fresh_provider_progress:
                    continuation.busy_attempts = liveness.busy_attempts
                    continuation.busy_next_at = time.time() + BUSY_RETRY_INITIAL_SECONDS
                    records[ref] = record
                    runtime.save_records(payload, records)
                    return _retained_worker_busy_deferred(
                        ref,
                        record,
                        attempt_id,
                        phase,
                        delay=BUSY_RETRY_INITIAL_SECONDS,
                    )
                if liveness.state != ContinuationLivenessState.STALLED:
                    # The first exact-source cursor is a baseline, not a stall: retry later and spend no
                    # no-progress attempt.
                    continuation.busy_next_at = time.time() + BUSY_RETRY_INITIAL_SECONDS
                    records[ref] = record
                    runtime.save_records(payload, records)
                    return _retained_worker_busy_deferred(
                        ref,
                        record,
                        attempt_id,
                        phase,
                        delay=BUSY_RETRY_INITIAL_SECONDS,
                    )
                liveness.no_progress_evidence = _continuation_no_progress_evidence(record, liveness.state)
                liveness.note_busy(time.time())
                continuation.busy_attempts = max(0, liveness.busy_attempts - 1)
                delay = continuation.defer_busy(time.time())
                # `defer_busy` owns the persisted retry deadline, liveness the bounded episode count.
                continuation.busy_attempts = liveness.busy_attempts
                records[ref] = record
                runtime.save_records(payload, records)
                bounded = _advance_no_progress_continuation(
                    runtime,
                    task,
                    record,
                    records,
                    payload,
                    attempt_id,
                    phase=phase,
                )
                if bounded is not None:
                    return bounded
                return _retained_worker_busy_deferred(ref, record, attempt_id, phase, delay=delay)
            _record_worker_delivery_evidence(record, exc, failure=True)
            records[ref] = record
            runtime.save_records(payload, records)
            return _restart_red_worker(
                runtime,
                task,
                record,
                records,
                payload,
                attempt_id,
                continuation_reason=scrub_host_output(str(exc)),
                phase=phase,
            )
        continuation.confirm_delivery()
        records[ref] = record
        runtime.save_records(payload, records)
        return _finish_retained_worker_resume(
            runtime, task, record, records, payload, attempt_id, phase=phase
        )
    # The restart fixes the rework round on disk with its launch intent, so adoption resumes that round
    # and not the one the verdict closed.
    return _restart_red_worker(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        continuation_reason="no retained worker session was available",
        phase=phase,
    )


def _production_authority(runtime: Any, record: DispatcherRecord) -> bool:
    """Whether this continuation is a production handoff: inside a production pass, to a worker whose head
    takes handoffs (`CommandHostRuntime.worker_handoffs`)."""
    if active_budget() is None:
        return False
    handoffs = getattr(runtime.host, "worker_handoffs", None)
    return callable(handoffs) and handoffs(record) is True


def _production_continuation(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    phase: str,
) -> dict[str, Any]:
    """The retained continuation inside a production pass: one resumable handoff (`runtime.head.handoff`).

    Opening confirms the suspension, then makes the delivery boundary, the liveness episode with its
    provider baseline and the handoff's journal floor durable before anything is woken or typed. Without a
    floor nothing is woken and the delivery stays pending.

    A pending pass settles liveness first (`_production_liveness_step`). A handoff that has written nothing
    to the worker needs its suspension confirmed again; one that has is continued from the worker's own
    journal, repeating nothing. Running out of the allowance is pending, neither busy nor a failure, and
    spends nothing.

    The record is written only when something durable changed, always before the effect that follows it.
    """
    ref = task["ref"]
    continuation = record.worker_continuation
    written = [durable_view(record)]

    def persist() -> None:
        current = durable_view(record)
        if current != written[0]:
            records[ref] = record
            runtime.save_records(payload, records)
            written[0] = current

    if not continuation.delivery_pending:
        try:
            # A SIGCONT since the suspension was confirmed would make this a second writer: ask the
            # heartbeat again.
            runtime.host.confirm_worker_retained(record)
        except HostError as exc:
            return _stop_and_restart(runtime, task, record, records, payload, attempt_id, phase, exc)
        # Durable before the worker is woken: a tick that died after delivery would otherwise replay with
        # the old done marker read as the new round's completion.
        continuation.begin_delivery(phase, time.time())
        record.worker_continuation_liveness = WorkerContinuationLiveness.begin(record.worker_head_run)
        # Establish the provider cursor before SIGCONT: the first observation is a baseline.
        observation = _observe_retained_continuation_progress(runtime, task, record, now=time.time())
        blocked = _block_unadmitted_continuation_liveness(
            runtime, task, record, records, payload, attempt_id, phase=phase, observation=observation
        )
        if blocked is not None:
            return blocked
        _open_continuation_handoff(runtime, record)
        persist()
        started = HANDOFF_NOT_STARTED
    else:
        outcome = _production_liveness_step(
            runtime, task, record, records, payload, attempt_id, phase=phase, persist=persist
        )
        if outcome is not None:
            return outcome
        if not continuation.busy_retry_due(time.time()):
            # The backoff of a busy refusal; a pending handoff never sets it.
            persist()
            return _retained_worker_busy_deferred(ref, record, attempt_id, phase)
        started = (
            runtime.host.worker_handoff_started(record)
            if continuation.handoff is not None
            else HANDOFF_NOT_STARTED
        )
        if started == HANDOFF_DEFERRED:
            persist()
            return _production_pending(
                record,
                ref,
                attempt_id,
                phase,
                HANDOFF_SETTLE,
                "the worker's supervisor did not answer within this pass's allowance",
            )
        liveness = record.worker_continuation_liveness
        if (
            liveness.recovery_rung == ContinuationRecoveryRung.SAFE_RECOVERY_RESUME_ONCE
            and not liveness.recovery_resume_used
        ):
            # The recovery's one return to delivery is spent, durably (`persist` below), before the
            # delivery. The handoff it allowed continues, and the next exhaustion ends the episode instead
            # of minting another safe recovery.
            liveness.allow_safe_recovery_resume_once()
        if started == HANDOFF_NOT_STARTED:
            try:
                # Nothing of this delivery is on the worker: it must still be the suspended head the verdict
                # left, or this would be a second writer.
                runtime.host.confirm_worker_retained(record)
            except HostError as exc:
                persist()
                return _stop_and_restart(runtime, task, record, records, payload, attempt_id, phase, exc)
            # A delivery stored without a handoff (no floor on an earlier pass, or an older dispatcher)
            # opens it here, still before anything is woken or typed.
            _open_continuation_handoff(runtime, record)
    if continuation.handoff is None:
        persist()
        return _production_pending(
            record,
            ref,
            attempt_id,
            phase,
            HANDOFF_SETTLE,
            "the worker's supervisor gave no journal floor this pass; nothing was woken or typed",
        )
    persist()
    try:
        # A restarted dispatcher has no process-local ingress: install it from the durable run, with the
        # runtime's usual persist/stop/block callbacks, before this delivery.
        runtime.bind_codex_provider_ingress(record, records, payload, role="worker", reference=ref)
        runtime.host.resume_worker(task, record, handoff_started=started)
    except HostError as exc:
        stage = handoff_pending_stage(exc)
        if stage:
            evidence = getattr(exc, "evidence", None)
            if isinstance(evidence, dict) and evidence:
                record.worker_delivery_evidence = PersistedDeliveryEvidence(evidence)
            persist()
            return _production_pending(record, ref, attempt_id, phase, stage, scrub_host_output(str(exc)))
        if _delivery_readiness_state(exc) == READINESS_BUSY:
            return _production_busy(
                runtime, task, record, records, payload, attempt_id, phase=phase, exc=exc, persist=persist
            )
        _record_worker_delivery_evidence(record, exc, failure=True)
        persist()
        return _restart_red_worker(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            continuation_reason=scrub_host_output(str(exc)),
            phase=phase,
        )
    continuation.confirm_delivery()
    records[ref] = record
    runtime.save_records(payload, records)
    return _finish_retained_worker_resume(runtime, task, record, records, payload, attempt_id, phase=phase)


def _production_liveness_step(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    phase: str,
    persist: Callable[[], None],
) -> dict[str, Any] | None:
    """Decide a pending production pass from its persisted recovery episode; None lets the handoff go on.

    Runs after a new report, which wins, and before the busy backoff and any delivery. In order:

    1. Recorded recovery debt is paid before any observation, which could not clear it.
    2. The shared pending-handoff rule reads the exact-source cursor. An unavailable or mismatched source
       takes the terminal outcome at once; progress resets only a count or exhaustion not yet acted on.
    3. The response window is honored from its persisted deadline.
    4. Exhaustion, counted now or by a pass that died before acting on it, enters the ladder.
    """
    owed = _recorded_recovery_debt(
        runtime, task, record, records, payload, attempt_id, phase=phase, persist=persist
    )
    if owed is not None:
        return owed
    now = time.time()
    liveness = record.worker_continuation_liveness
    seen = observe_pending_handoff(
        liveness, _retained_provider_evidence(runtime, task, record), now=now, head_run=record.worker_head_run
    )
    if liveness.admitted:
        record.worker_continuation.busy_attempts = liveness.busy_attempts
    if seen.progressed:
        record.worker_continuation.busy_next_at = 0.0
    if seen.verdict == PENDING_UNPROVABLE:
        return _block_unadmitted_continuation_liveness(
            runtime, task, record, records, payload, attempt_id, phase=phase, observation=seen.observation
        )
    window = _continuation_recovery_window(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        phase=phase,
        fresh_provider_progress=seen.progressed,
        now=now,
        persist=persist,
    )
    if window is not None:
        return window
    if seen.verdict == PENDING_ATTEMPT:
        liveness.no_progress_evidence = _continuation_no_progress_evidence(record, liveness.state)
        record.worker_continuation.busy_attempts = liveness.busy_attempts
        persist()
    if no_progress_exhausted(liveness) and liveness.recovery_rung in {
        ContinuationRecoveryRung.NONE,
        ContinuationRecoveryRung.SAFE_RECOVERY_RESUME_ONCE,
    }:
        return _advance_no_progress_continuation(
            runtime, task, record, records, payload, attempt_id, phase=phase
        )
    return None


def _recorded_recovery_debt(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    phase: str,
    persist: Callable[[], None],
) -> dict[str, Any] | None:
    """Pay what the persisted episode already owes, before any observation; None when it owes nothing.

    A terminal outcome or an unavailable safe recovery takes the replacement route: a confirmed stop, then
    one replacement. An unconfirmed stop keeps the debt for the next pass, and neither progress nor a
    pending handoff resumes delivery behind it. An unanswered `SAFE_RECOVERY_PENDING` owes the same: the
    capability may have acted, so it is never called again.
    """
    liveness = record.worker_continuation_liveness
    rung = liveness.recovery_rung
    if rung == ContinuationRecoveryRung.SAFE_RECOVERY_PENDING and not liveness.terminal:
        liveness.terminalize(
            "replacement", "safe recovery response was unconfirmed after dispatcher recovery"
        )
    elif rung == ContinuationRecoveryRung.SAFE_RECOVERY_UNAVAILABLE and not liveness.terminal:
        liveness.terminalize("replacement", liveness.reason or "safe recovery was unavailable")
    if not liveness.terminal:
        return None
    persist()
    reason = (
        "continuation liveness HeadRun identity is fenced"
        if liveness.terminal_outcome == "identity_fenced"
        else liveness.reason or "the continuation's recovery reached its terminal outcome"
    )
    return _restart_red_worker(
        runtime, task, record, records, payload, attempt_id, continuation_reason=reason, phase=phase
    )


def _production_busy(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    phase: str,
    exc: HostError,
    persist: Callable[[], None],
) -> dict[str, Any]:
    """Schedule the busy retry for a pane the delivery found working.

    Neither acknowledgement nor a dead-head vote. `_production_liveness_step` alone spends no-progress
    attempts, so a refusal here never counts one twice.
    """
    _record_worker_delivery_evidence(record, exc)
    continuation = record.worker_continuation
    continuation.busy_next_at = time.time() + min(
        BUSY_RETRY_INITIAL_SECONDS
        * 2 ** min(max(record.worker_continuation_liveness.busy_attempts - 1, 0), 4),
        BUSY_RETRY_MAX_SECONDS,
    )
    persist()
    return _retained_worker_busy_deferred(
        task["ref"], record, attempt_id, phase, delay=int(continuation.busy_next_at - time.time())
    )


def _stop_and_restart(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    phase: str,
    exc: HostError,
) -> dict[str, Any]:
    """A retained worker that is not the suspended head it should be: confirmed stop, then one replacement."""
    reason = scrub_host_output(str(exc))
    unconfirmed = runtime._stop_worker_confirmed(
        record, task["ref"], step="review" if phase == "review" else "gate", attempt_id=attempt_id
    )
    if unconfirmed is not None:
        return unconfirmed
    return _restart_red_worker(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        continuation_reason=reason,
        phase=phase,
        worker_stopped=True,
    )


def _open_continuation_handoff(runtime: Any, record: DispatcherRecord) -> None:
    """Fix this delivery's handoff, once, at the worker journal's current sequence.

    A supervisor that does not answer within the allowance gives no floor, and the caller acts on nothing
    until a later pass gets one.
    """
    continuation = record.worker_continuation
    if continuation.handoff is not None:
        return
    floor_of = getattr(runtime.host, "worker_handoff_floor", None)
    floor = floor_of(record) if callable(floor_of) else None
    if isinstance(floor, int) and not isinstance(floor, bool) and floor >= 0:
        continuation.open_handoff(floor, time.time())


def _production_pending(
    record: DispatcherRecord, ref: str, attempt_id: str, phase: str, stage: str, reason: str
) -> dict[str, Any]:
    """A continuation handoff this pass did not finish: the same HeadRun keeps it, nothing is spent."""
    return {
        "status": "ok",
        "step": "review" if phase == "review" else "gate",
        "pilot_ref": ref,
        "attempt_id": record.attempt_id or attempt_id,
        "action": f"{phase}-red-worker-handoff-pending",
        "handoff_stage": stage,
        "reason": reason,
    }


def _observe_retained_continuation_progress(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    *,
    now: float,
) -> str:
    """Record provider progress before a continuation interprets `tui-idle`; the caller saves the record."""
    evidence = _retained_provider_evidence(runtime, task, record)
    liveness = record.worker_continuation_liveness
    if not liveness.bound and record.worker_continuation.busy_attempts:
        # An old busy count is audit data, never an exact-source observation for the ladder.
        liveness.legacy_busy_attempts = max(
            liveness.legacy_busy_attempts,
            record.worker_continuation.busy_attempts,
        )
    observation = liveness.observe_provider(evidence, now, head_run=record.worker_head_run)
    if liveness.admitted:
        record.worker_continuation.busy_attempts = liveness.busy_attempts
    if observation == "progressed":
        record.worker_continuation.busy_next_at = 0.0
    return observation


def _retained_provider_evidence(runtime: Any, task: dict[str, Any], record: DispatcherRecord) -> Any:
    """The exact-source provider answer for the retained worker's HeadRun; a refusal is evidence too."""
    return provider_evidence(runtime, task, record, "worker")


def _block_unadmitted_continuation_liveness(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    phase: str,
    observation: str,
) -> dict[str, Any] | None:
    """Take the safe outcome when provider liveness is unprovable; None when it is proven.

    A legacy-unbound source takes the replacement route; anything else blocks the card and keeps the exact
    HeadRun.
    """
    if observation in {"baseline", "stalled", "progressed"} and record.worker_continuation_liveness.admitted:
        return None
    if observation == ContinuationProviderCondition.LEGACY_UNBOUND_V1.value:
        return _restart_red_worker(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            continuation_reason="Codex provider source remained legacy-unbound for v1 progress",
            phase=phase,
        )
    ref = task["ref"]
    reason = record.worker_continuation_liveness.reason or "provider source was not admitted"
    attempt_accounting.terminal_effect(
        runtime,
        task,
        record,
        target=CardState.BLOCKED,
        reason=(
            "retained continuation liveness is unprovable; preserving the exact HeadRun "
            f"without recovery: {reason}"
        ),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            "continuation-liveness-unavailable",
            ref,
            phase,
        ),
        terminal_state="blocked",
        disposition="blocked",
        blocked_reason="provider",
    )
    records[ref] = record
    runtime.save_records(payload, records)
    return {
        "status": "blocked",
        "step": "review" if phase == "review" else "gate",
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": f"{phase}-red-continuation-liveness-unavailable",
    }


def _continuation_recovery_window(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    phase: str,
    fresh_provider_progress: bool,
    now: float,
    persist: Callable[[], None] | None = None,
) -> dict[str, Any] | None:
    """Honor the recorded safe-recovery response window before another pane interaction.

    `persist` writes the record only when it changed; without it the wait saves unconditionally.
    """
    liveness = record.worker_continuation_liveness
    ref = task["ref"]
    if liveness.terminal_outcome == "identity_fenced":
        # Only the stop path may resolve this: it confirms the old HeadRun stopped and launches one
        # replacement, or refuses.
        return _restart_red_worker(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            continuation_reason="continuation liveness HeadRun identity is fenced",
            phase=phase,
        )
    if liveness.recovery_rung != ContinuationRecoveryRung.SAFE_RECOVERY_RESPONSE_WINDOW:
        return None
    if now < liveness.recovery_response_deadline:
        if persist is not None:
            persist()
        else:
            records[ref] = record
            runtime.save_records(payload, records)
        return _retained_worker_recovery_window(
            ref,
            record,
            attempt_id,
            phase,
            remaining=max(0, int(liveness.recovery_response_deadline - now)),
        )
    if fresh_provider_progress:
        liveness.recovery_rung = ContinuationRecoveryRung.SAFE_RECOVERY_RESUME_ONCE
        records[ref] = record
        runtime.save_records(payload, records)
        return None
    liveness.terminalize("replacement", "safe recovery response window showed no provider progress")
    records[ref] = record
    runtime.save_records(payload, records)
    return _restart_red_worker(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        continuation_reason="safe recovery response window showed no provider progress",
        phase=phase,
    )


def _advance_no_progress_continuation(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    phase: str,
) -> dict[str, Any] | None:
    """Spend the sole safe-recovery rung, then take one identity-fenced terminal outcome."""
    liveness = record.worker_continuation_liveness
    if not liveness.admitted or liveness.state != ContinuationLivenessState.STALLED:
        return _block_unadmitted_continuation_liveness(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            phase=phase,
            observation=liveness.state.value,
        )
    if liveness.busy_attempts < CONTINUATION_NO_PROGRESS_BUSY_ATTEMPTS:
        return None
    if liveness.recovery_rung == ContinuationRecoveryRung.SAFE_RECOVERY_RESPONSE_WINDOW:
        return None
    if liveness.recovery_rung == ContinuationRecoveryRung.SAFE_RECOVERY_RESUME_ONCE:
        # The recovery's one authorised return to ordinary delivery has already been spent.
        if liveness.recovery_resume_used:
            liveness.terminalize("replacement", "safe recovery resume was already spent")
        else:
            return None
    if liveness.recovery_rung == ContinuationRecoveryRung.SAFE_RECOVERY_PENDING:
        # The intent is durable before the capability is called, so after a crash the provider may have
        # acted: spend the rung rather than retry it.
        liveness.terminalize(
            "replacement", "safe recovery response was unconfirmed after dispatcher recovery"
        )
        records[task["ref"]] = record
        runtime.save_records(payload, records)
    if not liveness.terminal:
        # Intent first: a death inside the capability must not make the next process retry it.
        liveness.begin_safe_recovery(time.time())
        records[task["ref"]] = record
        runtime.save_records(payload, records)
        try:
            result = getattr(
                runtime.host,
                "safe_recover_worker_continuation",
                lambda *_args: {
                    "state": "unavailable",
                    "reason": "host has no provider/terminal-safe recovery capability",
                },
            )(task, record, liveness.to_json())
        except Exception as exc:  # noqa: BLE001 - evidence must retain any host refusal.
            result = {"state": "unavailable", "reason": scrub_host_output(str(exc))}
        valid_recovery = (
            isinstance(result, dict)
            and str(result.get("state") or "") == "recovered"
            and bool(result.get("safe"))
            and str(result.get("head_run_id") or "") == liveness.head_run_id
        )
        if valid_recovery:
            # The only extension point for a provider API: its response is recorded before waiting, and it
            # must not tunnel a raw interrupt through a terminal command.
            liveness.safe_recovery_response_window(time.time(), 30.0)
            records[task["ref"]] = record
            runtime.save_records(payload, records)
            return _retained_worker_recovery_window(
                task["ref"],
                record,
                attempt_id,
                phase,
                remaining=30,
            )
        reason = (
            str(result.get("reason") or "safe recovery capability is unavailable")
            if isinstance(result, dict)
            else "safe recovery capability returned an invalid shape"
        )
        liveness.recovery_rung = ContinuationRecoveryRung.SAFE_RECOVERY_UNAVAILABLE
        liveness.terminalize("replacement", f"safe recovery unavailable: {reason}")
        records[task["ref"]] = record
        runtime.save_records(payload, records)
    return _restart_red_worker(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        continuation_reason=(
            "provider progress remained absent after bounded continuation recovery: "
            f"{record.worker_continuation_liveness.reason}"
        ),
        phase=phase,
    )


def _finish_retained_worker_resume(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    phase: str,
) -> dict[str, Any]:
    ref = task["ref"]
    step = "review" if phase == "review" else "gate"
    if record.worker_continuation_liveness.bound:
        record.worker_continuation_liveness.terminalize(
            "reused", "retained continuation delivery was confirmed"
        )
    record.worker_continuation.clear()
    record.state = "claimed"
    rework_round = record.attempt_round + 1
    retained_run = dict(record.worker_run)
    runtime.open_worker_round(record, round_number=rework_round)
    runtime.record_worker_routing(task, record, retained_run)
    attempt_accounting.persist_outcome_round_context(runtime, task, record, phase="worker")
    _record_worker_continuation(runtime, ref, record, "reused", phase, "retained worker resumed")
    record.worker_started_at = record.worker_progress_at = time.time()
    records[ref] = record
    runtime.save_records(payload, records)
    return {
        "status": "ok",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": f"{phase}-red-reused-worker",
    }


def _restart_red_worker(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    continuation_reason: str,
    phase: str,
    worker_stopped: bool = False,
) -> dict[str, Any]:
    """Launch the red-verdict fallback only after its worker was conclusively stopped."""
    ref = task["ref"]
    review = phase == "review"
    step = "review" if review else "gate"
    blocked_kind = "rework-blocked" if review else f"{phase}-red-blocked"
    action = "rework-started" if review else f"{phase}-red-rework"
    continuation = "replacement"
    if record.worker_continuation_liveness.bound and not record.worker_continuation_liveness.terminal:
        record.worker_continuation_liveness.terminalize("replacement", continuation_reason)
    # Unconditional: a record may lack the retained timestamp while its worker lives, and ambiguity is no
    # permission.
    if not worker_stopped:
        unconfirmed = runtime._stop_worker_confirmed(record, ref, step=step, attempt_id=attempt_id)
        if unconfirmed is not None:
            return unconfirmed
    rework_round = record.attempt_round + 1
    # The durable launch intent takes the transition over: it reserves the rework round, and recovery adopts
    # or relaunches exactly one head. Clear the transition in the same write, or both would owe a worker;
    # restore it if the write fails, so In progress never lacks a durable worker debt.
    held_transition = replace(record.worker_continuation)
    record.worker_continuation.clear()
    failure = _write_worker_relaunch_intent(
        runtime,
        payload,
        records,
        ref,
        record,
        action=f"{phase}-red-rework",
        round_number=rework_round,
        task=task,
    )
    if failure is not None:
        record.worker_continuation = held_transition
        return _launch_intent_unwritable(
            step=step,
            ref=ref,
            attempt_id=record.attempt_id or attempt_id,
            role=WORKER_ROLE,
            reason=failure,
        )
    launched, failed = _bring_up_worker_head(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        step=step,
        stage=STAGE_REWORK,
        blocked_reason="rework bring-up failed",
        blocked_action=blocked_kind,
    )
    if launched is None:
        assert failed is not None
        return failed
    record.state = "claimed"
    runtime.open_worker_round(record, round_number=rework_round)
    runtime.record_worker_routing(task, record, launched.run)
    attempt_accounting.persist_outcome_round_context(runtime, task, record, phase="worker")
    _record_worker_continuation(runtime, ref, record, continuation, phase, continuation_reason)
    _clear_launch_intent(record)
    record.worker_started_at = record.worker_progress_at = time.time()
    records[ref] = record
    runtime.save_records(payload, records)
    return {
        "status": "ok",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": action,
        **_base_sync_fields(launched),
    }


def _record_worker_continuation(
    runtime: Any, ref: str, record: DispatcherRecord, mode: str, phase: str, reason: str
) -> None:
    """Leave the red-verdict ownership decision on the card with its frozen launch snapshot."""
    run = record.worker_run
    evidence = record.worker_delivery_evidence
    source_state = str(evidence.get("provider_source_state") or "")
    provider_note = (
        f"provider bound: {bool(evidence.get('provider_bound'))}; source state: {source_state}; "
        if mode == "reused" and source_state
        else ""
    )
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=(
            f"Dispatcher {phase} red continuation: {mode}; worker profile {run.get('head') or record.head}, "
            f"model {run.get('model') or 'unknown'}, effort {run.get('effort') or 'default'}; "
            f"reason: {reason}; {provider_note}timestamp: {now_rfc3339()}."
        ),
        request_id=_attempt_request_id(
            record.attempt_id, f"{phase}-red-continuation", ref, str(record.attempt_round)
        ),
    )


def _retained_worker_busy_deferred(
    reference: str,
    record: DispatcherRecord,
    attempt_id: str,
    phase: str,
    *,
    delay: int | None = None,
) -> dict[str, Any]:
    """Report a retained continuation held by its own busy pane without changing ownership."""
    continuation = record.worker_continuation
    remaining = max(0, int(continuation.busy_next_at - time.time()))
    wait = delay if delay is not None else remaining
    return {
        "status": "degraded",
        "step": "review" if phase == "review" else "gate",
        "pilot_ref": reference,
        "attempt_id": record.attempt_id or attempt_id,
        "action": f"{phase}-red-worker-busy",
        "attempts": continuation.busy_attempts,
        "reason": (
            "the retained worker pane is busy before its continuation was delivered; its exact "
            f"HeadRun remains owned and the pending delivery retries in {wait}s"
        ),
    }


def _retained_worker_recovery_window(
    reference: str,
    record: DispatcherRecord,
    attempt_id: str,
    phase: str,
    *,
    remaining: int,
) -> dict[str, Any]:
    """Expose a persisted provider-safe recovery wait without pretending it is a busy retry."""
    liveness = record.worker_continuation_liveness
    return {
        "status": "degraded",
        "step": "review" if phase == "review" else "gate",
        "pilot_ref": reference,
        "attempt_id": record.attempt_id or attempt_id,
        "action": f"{phase}-red-worker-recovery-window",
        "attempts": liveness.busy_attempts,
        "reason": (
            "a provider/terminal-safe continuation recovery is awaiting its recorded response "
            f"window for the exact retained HeadRun ({max(0, remaining)}s remaining)"
        ),
    }


def _continuation_no_progress_evidence(
    record: DispatcherRecord,
    state: ContinuationLivenessState,
) -> str:
    """Classify unchanged provider evidence without retaining or interpreting pane text."""
    if state == ContinuationLivenessState.UNAVAILABLE:
        return "provider_unavailable"
    if state == ContinuationLivenessState.UNKNOWN:
        return "provider_or_identity_unknown"
    evidence = record.worker_delivery_evidence if isinstance(record.worker_delivery_evidence, dict) else {}
    return residual_composer_class(evidence)
