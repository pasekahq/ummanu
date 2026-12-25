"""Worker report acceptance, stale-result handling and one-shot report prompting.

The runtime is a collaborator, as in worker_launch: this module never imports the dispatcher facade.
"""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

from ummanu.board.completion_evidence import (
    has_candidate,
    infra_report_fields,
    render_infra_completion_record,
)
from ummanu.board.models import CardState
from ummanu.dispatch import attempt_accounting
from ummanu.dispatch.assessment_park import begin_park as _begin_park, complete_park as _complete_park
from ummanu.dispatch.candidate_ledger import rejected_candidate
from ummanu.dispatch.gate import reset_gate_observation as _reset_gate_observation
from ummanu.dispatch.head_vitality_episode import VitalityVerdict
from ummanu.dispatch.helpers import (
    WORKER_REPORT_MARKERS,
    _last_marker_body,
    _round_blocked_report_classification,
    _round_done_report_body,
    _round_report_ids,
    _round_report_marker,
    scrub_host_output,
)
from ummanu.dispatch.host_runtime.contracts import _record_worker_delivery_evidence
from ummanu.dispatch.launch import (
    STAGE_REWORK,
    WORKER_ROLE,
    clear_launch_intent as _clear_launch_intent,
    launch_intent_unwritable as _launch_intent_unwritable,
)
from ummanu.dispatch.state import (
    DispatcherRecord,
    OutcomeTerminalPath,
    attempt_request_id as _attempt_request_id,
)
from ummanu.dispatch.tui import READINESS_BUSY, delivery_readiness_state
from ummanu.dispatch.types import HostError
from ummanu.dispatch.watchdog import reset_idle as _reset_idle, reset_wait as _reset_wait
from ummanu.dispatch.worker_comments import task_doc_comment_keys as _task_doc_comment_keys
from ummanu.dispatch.worker_launch import (
    base_sync_fields as _base_sync_fields,
    bring_up_worker_head as _bring_up_worker_head,
    write_worker_relaunch_intent as _write_worker_relaunch_intent,
)
from ummanu.dispatch.worker_lifecycle import WorkerContinuationStage

#: The reason of the dispatcher's move into Blocked on a worker's own block; the worker's
#: `report:blocked` comment carries the real one.
BLOCKED_RELAY = "worker report:blocked"


def _advanced(ref: str, attempt_id: str, status: str, **fields: Any) -> dict[str, Any]:
    """This tick's `advance` outcome for one card."""
    return {"status": status, "step": "advance", "pilot_ref": ref, "attempt_id": attempt_id, **fields}


def _validation_state(task: dict[str, Any]) -> str:
    """Where an accepted report takes the card: CI with a candidate, Validate without one."""
    return CardState.CI.value if has_candidate(task) else CardState.VALIDATE.value


def _hold_worker(runtime: Any, record: DispatcherRecord, ref: str, attempt_id: str) -> dict[str, Any] | None:
    """Suspend the reporting worker, or hand back the outcome of a stop that was not confirmed.

    A worker with no reusable conversation is made safe by that stop instead.
    """
    try:
        runtime.host.retain_worker(record)
        record.worker_continuation.begin_retention(time.time())
    except HostError:
        return runtime._stop_worker_confirmed(record, ref, step="advance", attempt_id=attempt_id)
    return None


def _move_reported_done(
    runtime: Any, task: dict[str, Any], record: DispatcherRecord, ref: str, attempt_id: str
) -> None:
    """Move the card on an accepted done report, under one id for the move and its replay.

    The id is keyed on the generation the report closes, whatever the comment count has done since.
    """
    runtime.writer.move(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        target=_validation_state(task),
        reason="worker report:done",
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id, "worker-done", ref, str(record.report_generation)
        ),
    )


def worker_report_marker(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
) -> str | None:
    """Find this round's report and durably bind its terminal path before recovery."""
    ref = task["ref"]
    # The round the dispatcher holds, not the card's last report marker: the audit attributes a marker to
    # a round through the request id its command carried.
    marker = _round_report_marker(
        runtime.audit,
        ref,
        _round_report_ids(record.workspace, record.attempt_id or attempt_id, ref, record.report_generation),
    )
    if marker in WORKER_REPORT_MARKERS:
        # Persisted before the source handoff is looked up: a failed lookup must not make every later
        # effect claim that no report was consumed.
        record.outcome_terminal_path = OutcomeTerminalPath.FOLLOWS_ACCEPTED_REPORT
        records[ref] = record
        runtime.save_records(payload, records)
        attempt_accounting.capture_outcome_source(
            runtime, task, record, phase="report", kind="card.reported", marker=marker
        )
    return marker


def handle_worker_report(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    marker: str | None,
) -> dict[str, Any] | None:
    """Consume a done, blocked or partial report after continuation recovery, or leave the wait open."""
    ref = task["ref"]
    continuation = record.worker_continuation
    if marker == "report:done":
        try:
            runtime.host.verify_worker_result(task, record)
        except HostError as exc:
            unconfirmed = runtime._stop_worker_confirmed(record, ref, step="advance", attempt_id=attempt_id)
            if unconfirmed is not None:
                return unconfirmed
            attempt_accounting.terminal_effect(
                runtime,
                task,
                record,
                target=CardState.BLOCKED,
                reason=f"worker result is not durable: {scrub_host_output(str(exc))}",
                request_id=_attempt_request_id(record.attempt_id or attempt_id, "worker-result-blocked", ref),
                terminal_state="blocked",
                disposition="blocked",
                blocked_reason="implementation",
            )
            records.pop(ref, None)
            return _advanced(ref, attempt_id, "blocked", reason="worker result is not durable")
        if continuation.validation_move_pending:
            # Frozen and recorded before a tick died mid-move; the replay never wakes the worker. It also
            # finishes the usage occurrence of the phase this report closed.
            attempt_accounting.record_attempt_usage(
                runtime, ref, record, role=WORKER_ROLE, attempt_id=attempt_id
            )
            _move_reported_done(runtime, task, record, ref, attempt_id)
            record.state = _validation_state(task)
            runtime.save_records(payload, records)
            return _advanced(ref, attempt_id, "ok", to=record.state)
        if has_candidate(task):
            current_sha = runtime.host.head_commit(record)
            # The card's ledger outlives this record: a verdict of any attempt refuses its candidate.
            rejection = rejected_candidate(runtime.audit, ref, current_sha)
            if rejection is not None:
                return _reject_stale_done(
                    runtime, task, record, records, payload, attempt_id, current_sha, rejection.named()
                )
            if current_sha and current_sha == record.rejected_sha:
                if record.rejected_failure_class == "infrastructure":
                    return _accept_stale_infrastructure_done(
                        runtime,
                        task,
                        record,
                        records,
                        payload,
                        attempt_id,
                        current_sha,
                    )
                return _reject_stale_done(
                    runtime,
                    task,
                    record,
                    records,
                    payload,
                    attempt_id,
                    current_sha,
                    "the mechanical gate or by a red review",
                )
        else:
            # No candidate: an unchanged HEAD is not a stale result, and every done report of a
            # new round is a fresh one. An infra report leaves its completion record here.
            recorded = _record_infra_completion(runtime, task, record, records, payload, attempt_id)
            if recorded is not None:
                return recorded
        record.rejected_done_reports = 0
        # The report is accepted: whatever the head owed, it has answered.
        record.worker_answer_owed_since = 0.0
        # Account the phase this report closes while its head is still on the record with its bound
        # provider session.
        attempt_accounting.record_attempt_usage(runtime, ref, record, role=WORKER_ROLE, attempt_id=attempt_id)
        record.review_baseline = len(task.get("comments") or [])
        # Freeze before moving the board, so a completed worker never writes while CI or a reviewer owns
        # this checkout. A later tick may finish the idempotent move.
        unconfirmed = _hold_worker(runtime, record, ref, attempt_id)
        if unconfirmed is not None:
            return unconfirmed
        # Fresh code state: the mechanical gate must re-run before this report reaches review.
        _reset_gate_observation(record)
        _reset_wait(record, "worker")
        _reset_wait(record, "review")
        records[ref] = record
        runtime.save_records(payload, records)
        _move_reported_done(runtime, task, record, ref, attempt_id)
        if continuation.validation_move_pending:
            continuation.confirm_validation_move()
        record.state = _validation_state(task)
        runtime.save_records(payload, records)
        return _advanced(ref, attempt_id, "ok", to=record.state)
    if marker == "report:blocked":
        # Before the stop, so the phase is accounted while its head is still described here.
        attempt_accounting.record_attempt_usage(runtime, ref, record, role=WORKER_ROLE, attempt_id=attempt_id)
        unconfirmed = runtime._stop_worker_confirmed(record, ref, step="advance", attempt_id=attempt_id)
        if unconfirmed is not None:
            return unconfirmed
        attempt_accounting.terminal_effect(
            runtime,
            task,
            record,
            target=CardState.BLOCKED,
            reason=BLOCKED_RELAY,
            request_id=_attempt_request_id(record.attempt_id or attempt_id, "worker-blocked", ref),
            terminal_state="blocked",
            disposition="blocked",
            verdict="blocked",
            blocked_reason=(
                _round_blocked_report_classification(
                    runtime.audit,
                    ref,
                    _round_report_ids(
                        record.workspace,
                        record.attempt_id or attempt_id,
                        ref,
                        record.report_generation,
                    ),
                )
                or "other"
            ),
        )
        records.pop(ref, None)
        return _advanced(ref, attempt_id, "ok", to=CardState.BLOCKED.value)
    if marker == "report:partial":
        return _park_partial_report(runtime, task, record, records, payload, attempt_id)
    return None


def _park_partial_report(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
) -> dict[str, Any]:
    """Park a partial report in Assessment, holding its worker for a rework or reslice decision.

    The report body on the card is the Assessment evidence; the move is keyed like a verdict park,
    so a replay after a crash between the intent and the move moves the card once.
    """
    ref = task["ref"]
    continuation = record.worker_continuation
    # Accounted on the first pass and on a replay alike, as for done: the round owns one occurrence.
    attempt_accounting.record_attempt_usage(runtime, ref, record, role=WORKER_ROLE, attempt_id=attempt_id)
    if continuation.parked:
        return _complete_park(runtime, record, records, payload, attempt_id, ref=ref)
    record.worker_answer_owed_since = 0.0
    unconfirmed = _hold_worker(runtime, record, ref, attempt_id)
    if unconfirmed is not None:
        return unconfirmed
    _reset_wait(record, "worker")
    return _begin_park(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        phase="worker",
        verdict_outcome="partial",
        move_reason=(
            "worker report:partial. The card is parked in Assessment: the worker of this round is "
            "held, waiting for a rework or reslice decision."
        ),
    )


def _record_infra_completion(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
) -> dict[str, Any] | None:
    """Copy an accepted infra done report into the card's completion record.

    The report writer refuses a body without both sections, so a malformed one here got past it (a replayed
    legacy record, a hand-written marker): the card is Blocked with that refusal, never validated.
    """
    if task.get("type") != "infra":
        return None
    ref = task["ref"]
    round_ids = _round_report_ids(
        record.workspace, record.attempt_id or attempt_id, ref, record.report_generation
    )
    body = (
        _round_done_report_body(runtime.audit, ref, round_ids) or _last_marker_body(task, "report:done") or ""
    )
    fields, refusal = infra_report_fields(body)
    if refusal:
        unconfirmed = runtime._stop_worker_confirmed(record, ref, step="advance", attempt_id=attempt_id)
        if unconfirmed is not None:
            return unconfirmed
        attempt_accounting.terminal_effect(
            runtime,
            task,
            record,
            target=CardState.BLOCKED,
            reason=f"infra report rejected: {refusal}",
            request_id=_attempt_request_id(
                record.attempt_id or attempt_id,
                "infra-report-rejected",
                ref,
                str(record.report_generation),
            ),
            terminal_state="blocked",
            disposition="blocked",
            blocked_reason="implementation",
        )
        records.pop(ref, None)
        runtime.save_records(payload, records)
        return _advanced(ref, attempt_id, "blocked", reason="infra report lacks its completion sections")
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=render_infra_completion_record(fields),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id, "completion-infra", ref, str(record.report_generation)
        ),
    )
    return None


def _accept_stale_infrastructure_done(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    sha: str,
) -> dict[str, Any]:
    """Let an infra-red SHA retry the gate without opening a no-op worker round.

    A red review or a substantive gate goes to `_reject_stale_done`. The class was persisted from the gate
    result, so this neither parses a card comment nor trusts a manual flag.
    """
    ref = task["ref"]
    if record.rejected_done_reports:
        return _block_repeated_infrastructure_done(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            sha,
        )
    # The round owns one usage occurrence: a repeated report returns it, never a second one.
    attempt_accounting.record_attempt_usage(runtime, ref, record, role=WORKER_ROLE, attempt_id=attempt_id)
    unconfirmed = _hold_worker(runtime, record, ref, attempt_id)
    if unconfirmed is not None:
        return unconfirmed
    # One repeated report returns the SHA to the gate rerun path. Another identical one has no new evidence
    # and must not reuse this request id as a silent no-op tick.
    record.rejected_done_reports = 1
    _reset_gate_observation(record)
    _reset_wait(record, "worker")
    _reset_wait(record, "review")
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=(
            f"The repeated done report for HEAD {sha} was accepted for automatic mechanical "
            f"gate retry: the previous red was classified from its CI step as infrastructure "
            f"({record.rejected_failure_reason or 'enumerated infrastructure signature'}). "
            "No worker rework round was opened."
        ),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            "stale-done-infrastructure-retry",
            ref,
            str(record.report_generation),
        ),
    )
    record.comment_baseline = len(runtime.reader.show(ref).get("comments") or [])
    record.review_baseline = record.comment_baseline
    records[ref] = record
    runtime.save_records(payload, records)
    runtime.writer.move(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        target=_validation_state(task),
        reason=("worker report:done retries an infrastructure-classified mechanical gate on the same SHA"),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            "stale-done-infrastructure-validate",
            ref,
            str(record.report_generation),
        ),
    )
    record.state = _validation_state(task)
    runtime.save_records(payload, records)
    return _advanced(ref, attempt_id, "ok", to=record.state, action="stale-done-infrastructure-retry")


def _block_repeated_infrastructure_done(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    sha: str,
) -> dict[str, Any]:
    """A second stale infra report cannot add evidence after the accepted gate retry."""
    ref = task["ref"]
    unconfirmed = runtime._stop_worker_confirmed(record, ref, step="advance", attempt_id=attempt_id)
    if unconfirmed is not None:
        return unconfirmed
    reports = record.rejected_done_reports + 1
    attempt_accounting.terminal_effect(
        runtime,
        task,
        record,
        target=CardState.BLOCKED,
        reason=(
            f"The worker reported done {reports} times on unchanged infrastructure-classified "
            f"HEAD {sha} ({record.rejected_failure_reason or 'enumerated CI-service signature'}). "
            "One report already returned the SHA to the bounded Actions rerun path; a further "
            "identical report has no new gate evidence."
        ),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            "stale-done-infrastructure-blocked",
            ref,
            str(reports),
        ),
        terminal_state="blocked",
        disposition="blocked",
        blocked_reason="infrastructure",
    )
    records.pop(ref, None)
    runtime.save_records(payload, records)
    return _advanced(ref, attempt_id, "blocked", action="stale-done-infrastructure-blocked")


def _reject_stale_done(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    sha: str,
    rejected_by: str,
) -> dict[str, Any]:
    """Bounce one repeated rejected result, then leave the diagnosis to a human."""
    ref = task["ref"]
    rejected = record.rejected_done_reports + 1
    if rejected >= 2:
        unconfirmed = runtime._stop_worker_confirmed(record, ref, step="advance", attempt_id=attempt_id)
        if unconfirmed is not None:
            return unconfirmed
        record.rejected_done_reports = rejected
        attempt_accounting.terminal_effect(
            runtime,
            task,
            record,
            target=CardState.BLOCKED,
            reason=(
                f"The worker reported done twice with no new work: HEAD {sha} was already "
                f"rejected by {rejected_by}. A human needs to look at this."
            ),
            request_id=_attempt_request_id(
                record.attempt_id or attempt_id,
                "stale-done-blocked",
                ref,
                str(record.rejected_done_reports),
            ),
            terminal_state="blocked",
            disposition="blocked",
            blocked_reason="implementation",
        )
        records.pop(ref, None)
        runtime.save_records(payload, records)
        return _advanced(ref, attempt_id, "blocked", reason="worker repeatedly reported rejected SHA")

    # The rework worker opens in this same checkout, so the reporting head must be confirmed gone before
    # the comment and the relaunch.
    unconfirmed = runtime._stop_worker_confirmed(record, ref, step="advance", attempt_id=attempt_id)
    if unconfirmed is not None:
        return unconfirmed
    # Counted only once the bounce happens; a tick stopped at the refusal rejected nothing.
    record.rejected_done_reports = rejected
    # The worker now owes an answer: a turn that ends without one is an explicit stall signal to the
    # vitality reduction.
    record.worker_answer_owed_since = time.time()
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=(
            f"The done report was rejected: HEAD {sha} was already rejected by {rejected_by}. "
            "Do and commit new work, then report again. If the cause "
            "is a test or the gate itself and the code should not change, use "
            "report --kind blocked; another done on this SHA moves the card to Blocked."
        ),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id, "stale-done-rework", ref, str(record.rejected_done_reports)
        ),
    )
    record.comment_baseline = len(runtime.reader.show(ref).get("comments") or [])
    record.review_baseline = record.comment_baseline
    # The bounce is a new report round: without a new generation the next done report would be deduped
    # against the one just rejected. The routing round does not move, so this cannot be `attempt_round`.
    record.report_generation += 1
    # The bounce opened this round, not an observer: an inherited decision would name a review it is not
    # about.
    record.report_decision = ""
    record.report_decision_id = ""
    record.report_protocol_prerequisites = ()
    _reset_wait(record, "worker")
    _reset_wait(record, "review")
    moved = runtime.reader.show(ref)
    failure = _write_worker_relaunch_intent(
        runtime, payload, records, ref, record, action="stale-done-rework", task=moved
    )
    if failure is not None:
        return _launch_intent_unwritable(
            step="advance",
            ref=ref,
            attempt_id=record.attempt_id or attempt_id,
            role=WORKER_ROLE,
            reason=failure,
        )
    launched, failed = _bring_up_worker_head(
        runtime,
        moved,
        record,
        records,
        payload,
        attempt_id,
        step="advance",
        stage=STAGE_REWORK,
        blocked_reason="stale-result rework bring-up failed",
        blocked_action="stale-done-rework-blocked",
    )
    if launched is None:
        assert failed is not None
        return failed
    _record_worker_delivery_evidence(record, launched.delivery_evidence)
    record.state = "claimed"
    # A rejected done report earns no verdict, so this stays the same round.
    runtime.record_worker_routing(moved, record, launched.run)
    _clear_launch_intent(record)
    record.worker_started_at = record.worker_progress_at = time.time()
    records[ref] = record
    runtime.save_records(payload, records)
    return _advanced(ref, attempt_id, "ok", action="stale-done-rework", **_base_sync_fields(launched))


def prompt_worker_report(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    trigger: str,
) -> tuple[dict[str, Any] | None, str]:
    """Spend this round's one report prompt on a live, stalled worker, or decline to.

    Returns the tick's outcome and the trigger to carry on with; a `None` outcome leaves the next step to
    the watchdog. The order is the durability contract: intent on disk, the send, the confirmation. A tick
    that dies in between leaves an intent that reads as spent, so a restart never types the prompt twice.
    """
    ref = task["ref"]
    nudge = record.worker_report_nudge
    generation = record.report_generation
    if nudge.spent(generation):
        return None, trigger
    if not runtime.host.worker_addressable(record):
        return None, trigger
    nudge.begin(generation, time.time())
    records[ref] = record
    runtime.save_records(payload, records)
    try:
        runtime.bind_codex_provider_ingress(record, records, payload, role="worker", reference=ref)
        runtime.host.prompt_worker_report(task, record)
    except HostError as exc:
        _record_worker_delivery_evidence(record, exc, failure=True)
        records[ref] = record
        runtime.save_records(payload, records)
        return None, f"{trigger}, and the report prompt was refused: {scrub_host_output(str(exc))}"
    nudge.confirm()
    # The prompted head owns a fresh idle window and stall episode, or the next tick would escalate before
    # it could answer. The reducer measures quiet from the later of the last progress and `quiet_since`, so
    # restarting `started_at` alone would buy no grace. Run identity and progress history stay.
    _reset_idle(record, "worker")
    episode = record.worker_vitality_episode
    if episode is not None:
        record.worker_vitality_episode = replace(
            episode,
            verdict=VitalityVerdict.HEALTHY_QUIET,
            suspected_since=0.0,
            confirmed_since=0.0,
            started_at=time.time(),
            quiet_since=time.time(),
            updated_at=time.time(),
            reason="report prompt delivered; the quiet clock restarts here",
        )
    records[ref] = record
    runtime.save_records(payload, records)
    # Persisted before the comment: a raising writer must not leave the prompt unrecorded.
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=(
            f"Dispatcher wait watchdog: {trigger}. The worker head was asked once to run the "
            f"report command for generation {generation}. The round, its TASK.md and its owner "
            "are unchanged. Another idle episode in this round stops the head instead."
            + (
                f" Provider bound: {bool(record.worker_delivery_evidence.get('provider_bound'))}; "
                f"source state: {record.worker_delivery_evidence.get('provider_source_state')}."
                if record.worker_delivery_evidence.get("provider_source_state")
                else ""
            )
        ),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id, "worker-report-prompt", ref, str(generation)
        ),
    )
    return {
        # Degraded, not ok: a card whose worker had to be reminded is not moving on its own.
        "status": "degraded",
        "step": "advance",
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": "worker-report-prompted",
        "reason": trigger,
    }, trigger


def deliver_worker_comments(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
) -> dict[str, Any] | None:
    """Point a live worker at PO, owner and observer comments that landed during its round.

    A comment is pending when the worker's TASK.md was not rendered with it and the record does not say it
    was pointed at. A worker not running a round right now gets and records nothing: the next round's
    TASK.md carries every comment.

    The keys are on disk before the send, so a tick that dies in between never types a comment twice, and
    TASK.md is rewritten before the pointer goes out.
    """
    if (
        record.state != "claimed"
        or record.paused_worker_at
        or record.worker_continuation.stage
        not in (WorkerContinuationStage.NONE, WorkerContinuationStage.DELIVERY_CONFIRMED)
    ):
        return None
    comments = runtime.host.worker_comments(task)
    if not comments:
        return None
    handed = _task_doc_comment_keys(record.workspace) | set(record.worker_comment_deliveries)
    owed = set(record.worker_comments_owed)
    pending = [comment.key for comment in comments if comment.key in owed or comment.key not in handed]
    if not pending or not runtime.host.worker_takes_comments(record):
        return None
    ref = task["ref"]
    record.worker_comment_deliveries = (
        *record.worker_comment_deliveries,
        *(key for key in pending if key not in record.worker_comment_deliveries),
    )
    record.worker_comments_owed = ()
    records[ref] = record
    runtime.save_records(payload, records)
    try:
        runtime.bind_codex_provider_ingress(record, records, payload, role="worker", reference=ref)
        runtime.host.deliver_worker_comments(task, record)
    except HostError as exc:
        _record_worker_delivery_evidence(record, exc, failure=True)
        busy = delivery_readiness_state(exc) == READINESS_BUSY
        if busy:
            # Nothing reached a head that is mid-turn: the pointer is owed again once the turn ends.
            record.worker_comment_deliveries = tuple(
                key for key in record.worker_comment_deliveries if key not in pending
            )
            record.worker_comments_owed = tuple(pending)
        records[ref] = record
        runtime.save_records(payload, records)
        if busy:
            return _advanced(
                ref,
                attempt_id,
                "ok",
                action="worker-comments-deferred",
                comments=pending,
                reason=scrub_host_output(str(exc)),
            )
        return _advanced(
            ref,
            attempt_id,
            "degraded",
            action="worker-comments-refused",
            comments=pending,
            reason=scrub_host_output(str(exc)),
        )
    records[ref] = record
    runtime.save_records(payload, records)
    return _advanced(ref, attempt_id, "ok", action="worker-comments-delivered", comments=pending)
