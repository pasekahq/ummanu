"""Worker bring-up and headless-worker recovery for the production dispatcher."""

from __future__ import annotations

import time
from typing import Any

from ummanu.board.models import CardState
from ummanu.dispatch import attempt_accounting
from ummanu.dispatch.helpers import (
    _spent_report_generations,
    _task_doc_report_generation,
    scrub_host_output,
)
from ummanu.dispatch.host import (
    LaunchedHead,
    _delivery_evidence_json,
    _record_worker_delivery_evidence,
)
from ummanu.dispatch.launch import (
    STAGE_CLAIM,
    STAGE_RESPAWN,
    WORKER_ROLE,
    bring_up_blocked_action as _bring_up_blocked_action,
    bring_up_blocked_reason as _bring_up_blocked_reason,
    bring_up_terminal_reason as _bring_up_terminal_reason,
    classify_bring_up_failure as _classify_bring_up_failure,
    clear_launch_intent as _clear_launch_intent,
    confirm_launch_intent as _confirm_launch_intent,
    launch_aborted as _launch_aborted,
    launch_delivery_receipt as _launch_delivery_receipt,
    launch_intent_unwritable as _launch_intent_unwritable,
    launch_left_a_head as _launch_left_a_head,
    launch_pid_file as _launch_pid_file,
    mark_launch_aborted as _mark_launch_aborted,
    write_launch_intent as _write_launch_intent,
)
from ummanu.dispatch.state import (
    DispatcherRecord,
    HeadlessRecoveryEpisode,
    PersistedHeadlessRecoveryEpisode,
    attempt_request_id as _attempt_request_id,
    claim_actual as _claim_actual,
    claim_mismatch as _claim_mismatch,
    record_divergence as _record_divergence,
)
from ummanu.dispatch.types import HeadLaunchAborted, HostError, OwnershipChanged, WorkerBaseSyncRefused
from ummanu.dispatch.watchdog import (
    head_process_status as _head_process_status,
    reset_idle as _reset_idle,
    reset_wait as _reset_wait,
)

#: Why a card in an active state without a live worker was refused a replacement launch. The key is the
#: durable recovery error on the record, in the tick outcome and in the card's comment.
HEADLESS_RECOVERY_REASONS: dict[str, str] = {
    "workspace_missing": "the retained worker checkout is gone, so no candidate can be bound",
    "workspace_unbindable": (
        "the retained checkout is not this card's registered worktree on its own branch"
    ),
    "workspace_unreadable": "the retained checkout could not be read",
    "candidate_unknown": "the retained checkout names no candidate commit",
    "round_already_answered": (
        "the retained candidate's round already has an accepted worker report, so an active "
        "execution state owes no worker work; the continuation is a dispatcher-owned exact-SHA "
        "validation, which this path does not perform"
    ),
}
#: The blocked-reason taxonomy each recovery error is charged to.
_HEADLESS_RECOVERY_BLOCKED_REASON: dict[str, str] = {
    "round_already_answered": "operator",
}


def _tree_state_label(dirty: Any) -> str:
    """Say `unknown` for a tree nothing read, rather than calling it clean."""
    if dirty is None:
        return "unknown"
    return "dirty" if dirty else "clean"


def _headless_episode_token(record: DispatcherRecord) -> str:
    """The id discriminator of one headless episode: stable through its retries, distinct between episodes."""
    episode = record.worker_headless.episode
    since = episode.since if episode is not None else 0.0
    comments = episode.comment_baseline if episode is not None else 0
    return f"episode-{since:.6f}-c{comments}" if since else "episode-unstamped"


def _headless_worker(record: DispatcherRecord) -> bool:
    """Whether this card owes a worker that nothing on the record can name or reach.

    A missing worker identity is not a temporarily unhealthy head.
    """
    continuation = record.worker_continuation
    return not (
        # Covers a HeadRun left by a stop that already forgot the pane and the heartbeat: a head
        # nobody can reach that still has to be settled before a replacement opens.
        record.owns_head(WORKER_ROLE)
        or record.launch_intent
        or record.paused_worker_at
        or continuation.delivery_pending
        or continuation.delivery_confirmed
        or continuation.red_transition_pending
    )


def launch_worker_after_claim(
    runtime: Any,
    claimed: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    *,
    require_existing_workspace: bool = False,
) -> dict[str, Any]:
    ref = claimed["ref"]
    attempt_accounting.persist_outcome_round_context(runtime, claimed, record, phase="worker")
    mismatch = _claim_mismatch(claimed, record.worker, record.head, record.review_head)
    if mismatch:
        divergence = _record_divergence(
            payload,
            record.attempt_id,
            ref,
            "claim",
            "claim_live_mismatch",
            expected={
                "state": CardState.IN_PROGRESS.value,
                "worker": record.worker,
                "resolved_head": record.head,
                "resolved_review_head": record.review_head,
            },
            actual=_claim_actual(claimed),
            details=mismatch,
        )
        return {
            "status": "blocked",
            "step": "claim",
            "pilot_ref": ref,
            "attempt_id": record.attempt_id,
            "reason": "claim live board mismatch",
            "divergence_id": divergence["id"],
        }
    live_head = _head_process_status(_launch_pid_file(WORKER_ROLE, ref))
    if live_head.get("known") and live_head.get("alive"):
        # The record of a claim being opened has no HeadRun proving this heartbeat is its own, and
        # absent ownership is no permission to stop it: keep the claim and report the ambiguity.
        return {
            "status": "degraded",
            "step": "claim",
            "action": "orphan-worker-heartbeat-unbound",
            "pilot_ref": ref,
            "attempt_id": record.attempt_id,
            "reason": "a live worker heartbeat has no durable HeadRun binding for this claim",
        }
    # The workspace is asked of the host up front: with it and the pid file the next tick can stop a
    # head whose handle a tick dying mid-launch never recorded.
    intent_failure = _write_launch_intent(
        runtime,
        payload,
        records,
        ref,
        record,
        role=WORKER_ROLE,
        action="claim",
        head=record.head,
        workspace=runtime.host.restore_workspace(claimed, record.worker),
        task=claimed,
    )
    if intent_failure is not None:
        if intent_failure.startswith("codex-fanout-policy:"):
            # No terminal was created, and the same schema stays prohibited on every later tick.
            attempt_accounting.terminal_effect(
                runtime,
                claimed,
                record,
                target=CardState.BLOCKED,
                reason=f"Codex provider fan-out policy refused worker preflight: {intent_failure}",
                request_id=_attempt_request_id(record.attempt_id, "codex-fanout-blocked", ref),
                terminal_state="blocked",
                disposition="blocked",
                blocked_reason="provider",
            )
            records.pop(ref, None)
            runtime.save_records(payload, records)
            return {
                "status": "blocked",
                "step": "claim",
                "pilot_ref": ref,
                "attempt_id": record.attempt_id,
                "policy_evidence": {"kind": "codex_provider_fanout", "state": "unknown"},
                "reason": intent_failure,
            }
        return _launch_intent_unwritable(
            step="claim",
            ref=ref,
            attempt_id=record.attempt_id,
            role=WORKER_ROLE,
            reason=intent_failure,
        )
    # Bind the intent's preflight HeadRun to its provider source before `prepare_worker` can create a
    # pane, not after TASK.md has been delivered.
    runtime.bind_codex_provider_ingress(
        record,
        records,
        payload,
        role=WORKER_ROLE,
        reference=ref,
    )
    try:
        snapshot_kwargs = (
            {"local_run_snapshot": record.worker_local_run_snapshot}
            if callable(getattr(runtime.host, "local_run_snapshot_for_round", None))
            else {}
        )
        prepared = runtime.host.prepare_worker(
            claimed,
            record.worker,
            record.head,
            attempt_id=record.attempt_id,
            require_existing_workspace=require_existing_workspace,
            generation=record.report_generation,
            record=record,
            failover=bool(record.preferred_head),
            heartbeat_run_id=str(dict(record.launch_intent).get("run_id") or ""),
            **snapshot_kwargs,
        )
    except (HeadLaunchAborted, HostError) as exc:
        aborted = _worker_launch_failure(
            runtime, payload, records, ref, record, exc, step="claim", attempt_id=record.attempt_id
        )
        if aborted is not None:
            return aborted
        _clear_launch_intent(record)
        # An infrastructure outcome blocks for a person; it is not a new attempt.
        failure = _classify_bring_up_failure(
            exc, record, WORKER_ROLE, stage=STAGE_CLAIM, attempt_id=record.attempt_id
        )
        reason = _bring_up_blocked_reason("dispatcher bring-up failed", exc, failure=failure)
        attempt_accounting.terminal_effect(
            runtime,
            claimed,
            record,
            target=CardState.BLOCKED,
            reason=reason,
            request_id=_attempt_request_id(
                record.attempt_id, _bring_up_blocked_action("bringup-blocked", failure), ref
            ),
            terminal_state="blocked",
            disposition="blocked",
            blocked_reason=_bring_up_terminal_reason(failure),
        )
        records.pop(ref, None)
        runtime.save_records(payload, records)
        return {
            "status": "blocked",
            "step": "claim",
            "pilot_ref": ref,
            "reason": "host bring-up failed",
            **failure.outcome_fields(reason),
            **({"base_sync": exc.base_sync} if isinstance(exc, WorkerBaseSyncRefused) else {}),
        }
    record.workspace = prepared["workspace"]
    _record_worker_delivery_evidence(record, prepared.get("delivery_evidence"))
    # From here every failure is over a worker already running, so its pane, launch snapshot, run and
    # delivery receipt go into the intent first: recovery must tell a worker that received its TASK
    # pointer from one whose composer swallowed it.
    _confirm_launch_intent(
        runtime,
        payload,
        records,
        ref,
        record,
        handle=str(prepared.get("handle") or ""),
        leaf=str(prepared.get("leaf") or ""),
        run=prepared.get("run"),
        head_run=dict(prepared.get("head_run") or {}),
        delivery=_launch_delivery_receipt(prepared.get("delivery_evidence")),
    )
    try:
        _settle_worker_pane(
            runtime,
            ref,
            record,
            str(prepared.get("handle") or ""),
            str(prepared.get("leaf") or ""),
        )
    except HeadLaunchAborted as exc:
        return _worker_launch_aborted(
            runtime, payload, records, ref, record, exc, step="claim", attempt_id=record.attempt_id
        )
    record.worker_started_at = record.worker_progress_at = time.time()
    record.state = "claimed"
    records[ref] = record
    runtime.save_records(payload, records)
    # Routing records the launcher's own snapshot and opens a round from the journal when the claim has
    # none. The intent is spent only after it lands: a refusal leaves the head adoptable.
    runtime.record_worker_routing(claimed, record, prepared.get("run"))
    _clear_launch_intent(record)
    runtime.save_records(payload, records)
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=(
            f"Production dispatcher claimed {ref}, attempt {record.attempt_id}, "
            f"worker {record.worker}, workspace {prepared['workspace']}."
        ),
        request_id=_attempt_request_id(record.attempt_id, "claimed-comment", ref),
    )
    outcome = {
        "status": "ok",
        "step": "claim",
        "pilot_ref": ref,
        "attempt_id": record.attempt_id,
        "worker": record.worker,
        "workspace": prepared["workspace"],
        "head": record.head,
        "review_head": record.review_head,
        **({"base_sync": prepared["base_sync"]} if prepared["base_sync"] else {}),
    }
    if record.preferred_head or record.preferred_review_head:
        # Name the substitution in the claim line, so an operator need not open the card to see it.
        outcome["preferred_head"] = record.preferred_head
        outcome["preferred_review_head"] = record.preferred_review_head
    return outcome


def _worker_launch_aborted(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, DispatcherRecord],
    ref: str,
    record: DispatcherRecord,
    exc: HeadLaunchAborted,
    *,
    step: str,
    attempt_id: str,
) -> dict[str, Any]:
    """A worker bring-up that failed with its terminal already open."""
    _mark_launch_aborted(runtime, payload, records, ref, record, exc)
    return _launch_aborted(
        step=step,
        ref=ref,
        attempt_id=record.attempt_id or attempt_id,
        role=WORKER_ROLE,
        reason=scrub_host_output(str(exc)),
    )


def _worker_launch_failure(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, DispatcherRecord],
    ref: str,
    record: DispatcherRecord,
    exc: Exception,
    *,
    step: str,
    attempt_id: str,
) -> dict[str, Any] | None:
    """The aborted-launch outcome when this failure may have left a worker running, else None."""
    if isinstance(exc, OwnershipChanged):
        # The write-ahead intent stays for reconciliation; a preparation refusal cannot block the
        # card its new owner just moved.
        return {"status": "skipped", "step": step, "pilot_ref": ref, "reason": str(exc)}
    _record_worker_delivery_evidence(record, exc, failure=True)
    if not isinstance(exc, HeadLaunchAborted):
        if not _launch_left_a_head(record):
            return None
        exc = HeadLaunchAborted(
            str(exc),
            workspace=record.workspace,
            pid_file=_launch_pid_file(WORKER_ROLE, ref),
            evidence=_delivery_evidence_json(exc, "worker-launch"),
        )
    return _worker_launch_aborted(
        runtime, payload, records, ref, record, exc, step=step, attempt_id=attempt_id
    )


def _settle_worker_pane(runtime: Any, ref: str, record: DispatcherRecord, handle: str, leaf: str) -> None:
    """Put the pane identity of a running worker head onto its record."""
    record.handle = handle
    record.worker_leaf = leaf


def bring_up_worker_head(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    step: str,
    stage: str,
    blocked_reason: str,
    blocked_action: str,
    blocked_request_suffix: str = "",
) -> tuple[LaunchedHead | None, dict[str, Any] | None]:
    """Relaunch this card's worker in its own workspace, under the intent already on disk."""
    ref = task["ref"]
    try:
        runtime._require_head_ready(record.head)
        runtime.bind_codex_provider_ingress(
            record,
            records,
            payload,
            role=WORKER_ROLE,
            reference=ref,
        )
        launched = runtime.host.restart_worker(
            task, record, heartbeat_run_id=str(dict(record.launch_intent).get("run_id") or "")
        )
    except Exception as exc:  # noqa: BLE001 — classified by what it left running, not by type
        aborted = _worker_launch_failure(
            runtime, payload, records, ref, record, exc, step=step, attempt_id=attempt_id
        )
        if aborted is not None:
            return None, aborted
        _clear_launch_intent(record)
        return None, runtime._block_failed_worker_restart(
            ref=ref,
            record=record,
            records=records,
            payload=payload,
            attempt_id=attempt_id,
            step=step,
            stage=stage,
            reason=blocked_reason,
            action=blocked_action,
            request_suffix=blocked_request_suffix,
            error=exc,
        )
    # Pane, launch configuration and run go into the intent first, so an adoption continues the run
    # that launched rather than a fresh identity.
    _confirm_launch_intent(
        runtime,
        payload,
        records,
        ref,
        record,
        handle=launched.handle,
        leaf=launched.leaf,
        run=launched.run,
        head_run=dict(launched.head_run),
        delivery=_launch_delivery_receipt(launched.delivery_evidence),
    )
    _record_worker_delivery_evidence(record, launched.delivery_evidence)
    try:
        _settle_worker_pane(runtime, ref, record, launched.handle, launched.leaf)
    except HeadLaunchAborted as exc:
        return None, _worker_launch_aborted(
            runtime, payload, records, ref, record, exc, step=step, attempt_id=attempt_id
        )
    return launched, None


def base_sync_fields(launched: LaunchedHead) -> dict[str, Any]:
    """The relaunch outcome's account of the worker branch's lag behind its integration base."""
    return {"base_sync": launched.base_sync} if launched.base_sync else {}


def write_worker_relaunch_intent(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, DispatcherRecord],
    ref: str,
    record: DispatcherRecord,
    *,
    action: str,
    round_number: int | None = None,
    task: dict[str, Any] | None = None,
) -> str | None:
    """Fix a rework or respawn bring-up on disk before `restart_worker` is called."""
    return _write_launch_intent(
        runtime,
        payload,
        records,
        ref,
        record,
        role=WORKER_ROLE,
        action=action,
        head=record.head,
        workspace=record.workspace,
        round_number=round_number,
        task=task,
    )


def resolve_headless_worker(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
) -> dict[str, Any] | None:
    """Settle a card in an active execution state with no worker at all.

    Request ids are reused within an episode, so transitions are not duplicated; no report is synthesized.
    """
    ref = task["ref"]
    if not _headless_worker(record):
        if record.worker_headless:
            record.worker_headless = PersistedHeadlessRecoveryEpisode()
            records[ref] = record
            runtime.save_records(payload, records)
        return None
    # A living heartbeat this record cannot prove is its own is ambiguity, not permission: never
    # relaunch beside it and never signal it.
    live = _head_process_status(_launch_pid_file(WORKER_ROLE, ref))
    state = runtime.host.retained_workspace_state(task, record)
    prior_headless = record.worker_headless.episode
    record.worker_headless = PersistedHeadlessRecoveryEpisode(
        HeadlessRecoveryEpisode(
            since=(prior_headless.since if prior_headless is not None else 0.0) or time.time(),
            # Read once when the episode opens and carried, so it discriminates the episode rather
            # than following the board on later ticks.
            comment_baseline=(
                prior_headless.comment_baseline
                if prior_headless is not None and prior_headless.comment_baseline
                else len(task.get("comments") or [])
            ),
            record_state=record.state,
            handle_known=False,
            heartbeat=str(live.get("state") or "") or "absent",
            workspace=str(state.get("workspace") or ""),
            branch=str(state.get("branch") or ""),
            expected_branch=str(state.get("expected_branch") or ""),
            dirty=state.get("dirty") if isinstance(state.get("dirty"), bool) else None,
            candidate_sha=str(state.get("sha") or ""),
            report_generation=record.report_generation,
            recovery_error="",
        )
    )
    if live.get("known") and live.get("alive"):
        record.worker_headless["recovery_error"] = "orphan_heartbeat_unbound"
        records[ref] = record
        runtime.save_records(payload, records)
        return {
            "status": "degraded",
            "step": "advance",
            "pilot_ref": ref,
            "attempt_id": record.attempt_id or attempt_id,
            "action": "orphan-worker-heartbeat-unbound",
            "recovery_error": "orphan_heartbeat_unbound",
            "reason": "a live worker heartbeat has no durable HeadRun binding for this card",
        }
    refusal = _headless_recovery_refusal(runtime, task, record, state)
    record.worker_headless["recovery_error"] = refusal
    records[ref] = record
    runtime.save_records(payload, records)
    if refusal:
        return _refuse_headless_worker(runtime, task, record, records, payload, attempt_id, refusal)
    return _relaunch_headless_worker(runtime, task, record, records, payload, attempt_id, state)


def _headless_recovery_refusal(
    runtime: Any, task: dict[str, Any], record: DispatcherRecord, state: dict[str, Any]
) -> str:
    """The recovery error that forbids a replacement launch here, or "" when one is owed."""
    if not state.get("bound"):
        return str(state.get("reason") or "workspace_unbindable")
    if record.state != "adopted":
        # Only a record rebuilt from the board has to read its round off the checkout and markers.
        return ""
    document_generation = _task_doc_report_generation(str(state.get("workspace") or ""))
    if document_generation and document_generation <= _spent_report_generations(task):
        # The board already consumed this round's report. What remains is dispatcher-owned
        # exact-SHA validation, so opening a worker round here would invent work.
        return "round_already_answered"
    return ""


def _relaunch_headless_worker(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    state: dict[str, Any],
) -> dict[str, Any]:
    """Put a replacement worker on the retained checkout, on its branch and exact SHA."""
    ref = task["ref"]
    episode_token = _headless_episode_token(record)
    # The verified checkout is passed through rather than re-derived, so a replacement never lands in
    # a different worktree than the candidate it was decided on.
    record.workspace = str(state.get("workspace") or record.workspace)
    failure = write_worker_relaunch_intent(
        runtime, payload, records, ref, record, action="headless-worker-recovery", task=task
    )
    if failure is not None:
        return _launch_intent_unwritable(
            step="advance",
            ref=ref,
            attempt_id=record.attempt_id or attempt_id,
            role=WORKER_ROLE,
            reason=failure,
        )
    launched, failed = bring_up_worker_head(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        step="advance",
        stage=STAGE_RESPAWN,
        blocked_reason="headless worker recovery bring-up failed",
        blocked_action="headless-worker-recovery-blocked",
    )
    if launched is None:
        assert failed is not None
        return failed
    now = time.time()
    record.state = "claimed"
    # The replacement never saw what the stopped head was asked, so it owes no answer.
    record.worker_answer_owed_since = 0.0
    record.worker_started_at = record.worker_progress_at = now
    _reset_wait(record, "worker")
    _reset_idle(record, "worker")
    runtime.record_worker_routing(task, record, launched.run)
    _clear_launch_intent(record)
    headless = dict(record.worker_headless)
    record.worker_headless = PersistedHeadlessRecoveryEpisode()
    records[ref] = record
    runtime.save_records(payload, records)
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=(
            f"Dispatcher headless recovery: {ref} stood in an active state with no worker "
            f"identity. Relaunched on the retained checkout {record.workspace} "
            f"(branch {state.get('branch') or '(unknown)'}, candidate "
            f"{state.get('sha') or '(unknown)'}, "
            f"tree {_tree_state_label(state.get('dirty'))}) for report generation "
            f"{record.report_generation}. Nothing was recreated, reset or re-seeded."
        ),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            "headless-worker-recovery",
            ref,
            # Two episodes can share a generation, and an adopted record's attempt id is constant, so
            # the generation alone would suppress the second comment.
            f"{record.report_generation}-{episode_token}",
        ),
    )
    return {
        "status": "ok",
        "step": "advance",
        "pilot_ref": ref,
        "attempt_id": record.attempt_id or attempt_id,
        "action": "headless-worker-replacement-launched",
        "workspace": record.workspace,
        "branch": state.get("branch") or "",
        "candidate_sha": state.get("sha") or "",
        "dirty": state.get("dirty"),
        "headless_since": headless.get("since"),
        **base_sync_fields(launched),
    }


def _refuse_headless_worker(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    recovery_error: str,
) -> dict[str, Any]:
    """Refuse the active-state transition and put the card back in Blocked, saying why."""
    ref = task["ref"]
    headless = dict(record.worker_headless)
    explanation = HEADLESS_RECOVERY_REASONS.get(recovery_error, recovery_error)
    unconfirmed = runtime._stop_worker_confirmed(record, ref, step="advance", attempt_id=attempt_id)
    if unconfirmed is not None:
        records[ref] = record
        runtime.save_records(payload, records)
        return unconfirmed
    detail = ""
    if headless.get("workspace"):
        detail = (
            f" Retained checkout {headless['workspace']}"
            f" (branch {headless.get('branch') or '(unbound)'},"
            f" candidate {headless.get('candidate_sha') or '(unreadable)'})."
        )
    attempt_accounting.terminal_effect(
        runtime,
        task,
        record,
        target=CardState.BLOCKED,
        reason=(
            f"headless worker recovery refused ({recovery_error}): {explanation}.{detail}"
            " The card is returned to Blocked rather than left in an active state with no"
            " worker."
        ),
        # Episode-scoped, or a card returned twice would replay the first refusal's committed event:
        # no board move and no comment under a tick still reporting `blocked`.
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            f"headless-recovery-{recovery_error}",
            ref,
            _headless_episode_token(record),
        ),
        terminal_state="blocked",
        disposition="blocked",
        blocked_reason=_HEADLESS_RECOVERY_BLOCKED_REASON.get(recovery_error, "infrastructure"),
    )
    records.pop(ref, None)
    runtime.save_records(payload, records)
    return {
        "status": "blocked",
        "step": "advance",
        "pilot_ref": ref,
        "attempt_id": record.attempt_id or attempt_id,
        "action": "headless-worker-recovery-refused",
        "recovery_error": recovery_error,
        "reason": explanation,
        "workspace": headless.get("workspace") or "",
        "candidate_sha": headless.get("candidate_sha") or "",
        "to": CardState.BLOCKED.value,
    }
