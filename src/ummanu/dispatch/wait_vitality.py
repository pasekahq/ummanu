"""Shared dispatcher wait, watchdog and head-vitality policy for the worker and the reviewer.

Owns vitality reduction, recovery-policy rungs, guarded respawn and escalation, suspension recovery and
bounded unobservable-head escalation. Gate, review, Assessment and merge decisions stay outside.
"""

from __future__ import annotations

import os
import signal
import time
from collections.abc import Callable
from typing import Any

from ummanu.board.head_changes import CAUSE_HEAD_EXIT, CAUSE_STALL
from ummanu.board.models import CardState
from ummanu.dispatch import attempt_accounting
from ummanu.dispatch.head_changes import owe_head_change, record_head_stop, role_run
from ummanu.dispatch.head_vitality import (
    snapshots_from_status as _snapshots_from_status,
    status_has_vitality_observation,
)
from ummanu.dispatch.head_vitality_episode import (
    DEFAULT_VITALITY_THRESHOLDS as _DEFAULT_VITALITY_THRESHOLDS,
    VitalityVerdict,
    interrupted_command_note as _interrupted_command_note,
    previous_snapshot_cursors,
    reduce_vitality as _reduce_vitality,
)
from ummanu.dispatch.head_vitality_guard import (
    assert_destructive_allowed as _assert_destructive_allowed,
)
from ummanu.dispatch.head_vitality_policy import (
    DEFAULT_RECOVERY_THRESHOLDS as _DEFAULT_RECOVERY_THRESHOLDS,
    RUNG_ESCALATED as _RUNG_ESCALATED,
    RecoveryIntent as _RecoveryIntent,
    RecoveryThresholds as _RecoveryThresholds,
    apply_rung_state as _apply_rung_state,
    decide_recovery as _decide_recovery,
)
from ummanu.dispatch.helpers import scrub_host_output
from ummanu.dispatch.host import DESTRUCTIVE_VERDICTS
from ummanu.dispatch.launch import (
    STAGE_RESPAWN,
    WORKER_ROLE,
    clear_launch_intent as _clear_launch_intent,
    launch_intent_unwritable as _launch_intent_unwritable,
)
from ummanu.dispatch.provider_failure import provider_failure_outcome as _provider_failure_outcome
from ummanu.dispatch.review import (
    prompt_review_verdict as _prompt_review_verdict,
    start_review as _start_review,
)
from ummanu.dispatch.stale_round import record_stale_round as _record_stale_round
from ummanu.dispatch.state import (
    DispatcherRecord,
    attempt_request_id as _attempt_request_id,
    request_token as _request_token,
)
from ummanu.dispatch.tick_telemetry import tick_stage
from ummanu.dispatch.types import STOPPED_BY_WATCHDOG, HostError
from ummanu.dispatch.watchdog import (
    HeadRunIdentityMismatch as _HeadRunIdentityMismatch,
    guard_head_run_identity as _guard_head_run_identity,
    heartbeat_is_live_match as _heartbeat_is_live_match,
    initial_output_stall_seconds as _initial_output_stall_seconds,
    reset_idle as _reset_idle,
    stall_seconds as _stall_seconds,
    suspension_response_window_seconds as _suspension_response_window_seconds,
    wait_cycle_token as _wait_cycle_token,
)
from ummanu.dispatch.worker_launch import (
    base_sync_fields as _base_sync_fields,
    bring_up_worker_head as _bring_up_worker_head,
    write_worker_relaunch_intent as _write_worker_relaunch_intent,
)
from ummanu.dispatch.worker_report import prompt_worker_report as _prompt_worker_report
from ummanu.runtime.head import HeadRun as _HeadRun
from ummanu.runtime.local_pty_head import RunEnd


def _wait_outcome(
    *,
    status: str,
    kind: str,
    pilot_ref: str,
    attempt_id: str,
    step: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Assemble an already-decided wait outcome, preserving caller field order."""
    return {
        "status": status,
        "step": step if step is not None else {"worker": "advance", "review": "review"}[kind],
        "pilot_ref": pilot_ref,
        "attempt_id": attempt_id,
        **fields,
    }


def wait_watchdog(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    kind: str,
) -> dict[str, Any] | None:
    """Decide one tick of an open-ended wait; an unavailable runtime is never evidence of a dead head."""
    if getattr(record, f"paused_{'reviewer' if kind == 'review' else 'worker'}_at"):
        return _wait_outcome(
            status="ok",
            kind=kind,
            pilot_ref=task["ref"],
            attempt_id=attempt_id,
            action=f"{kind}-paused",
        )
    runtime_reason = ""
    try:
        with tick_stage("observation"):
            status = (
                runtime.host.review_status(task, record)
                if kind == "review"
                else runtime.host.worker_status(task, record)
            )
    except Exception as exc:  # noqa: BLE001 - provider status has no narrower exception contract.
        # An unavailable runtime proves neither death nor progress: keep the head and the wait ceiling.
        status = {"known": False, "live": True, "reason": "runtime-unavailable"}
        runtime_reason = scrub_host_output(str(exc))
    end = None
    mismatch = status.get("identity_mismatch")
    if kind == "worker" or mismatch:
        pid_status = status.get("pid_status")
        with tick_stage("observation"):
            end = runtime.host.head_run_end(
                record.role_head_run(kind),
                heartbeat_state=str(pid_status.get("state") or "") if isinstance(pid_status, dict) else "",
                launched_boot=record.worker_launch_boot if kind == "worker" else "",
            )
        if end is not None:
            status = {**status, "run_end": end}
    if mismatch:
        # The journal belongs to our run. The live process does not, even if our run has ended.
        reason = "the heartbeat names a live process with a mismatching launch identity"
        now = time.time()
        if end is not None:
            reduce_and_store_vitality_episode(
                runtime, task, record, records, payload, {"run_end": end}, kind=kind, now=now,
            )
            reason += f"; the head's run has ended ({end.describe()})"
        else:
            escalation = _escalate_unobservable_wait(
                runtime, task, record, records, payload, attempt_id,
                kind=kind, now=now, ceiling=_stall_seconds(kind), runtime_reason=reason,
            )
            if escalation is not None:
                return escalation
        return _wait_outcome(
            status="degraded",
            kind=kind,
            pilot_ref=task["ref"],
            attempt_id=attempt_id,
            action=f"{kind}-heartbeat-identity-mismatch",
            reason=reason,
        )
    # A turn that ended on a provider error outranks every stall reading: the head was refused, it is not
    # late. The answer is the next head of its chain, not a nudge, a respawn into the same provider or
    # Blocked.
    with tick_stage("provider"):
        provider_outcome = _provider_failure_outcome(
            runtime, task, record, records, payload, attempt_id, kind=kind
        )
    if provider_outcome is not None:
        return provider_outcome
    activity = status.get("last_activity")
    progress_at = float(getattr(record, f"{kind}_progress_at") or 0.0)
    if activity:
        updated = max(progress_at, float(activity))
        if updated != progress_at:
            progress_at = updated
            setattr(record, f"{kind}_progress_at", progress_at)
            runtime.save_records(payload, records)
    now = time.time()
    with tick_stage("vitality"):
        episode = reduce_and_store_vitality_episode(
            runtime,
            task,
            record,
            records,
            payload,
            status,
            kind=kind,
            now=now,
            answer_owed_since=answer_owed_since_for_wait(record, kind),
        )
    if kind == "worker":
        with tick_stage("observation"):
            _record_stale_round(
                runtime,
                task,
                record,
                records,
                payload,
                episode.verdict if episode is not None else None,
                now=now,
            )
    # The verdict reduced from this tick's observations decides between waiting, nudging and recovering:
    # a terminal missing from the inventory never reclaims a head by itself.
    with tick_stage("lifecycle"):
        decided = _decide_wait_by_verdict(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            kind=kind,
            status=status,
            episode=episode,
            now=now,
            runtime_reason=runtime_reason,
            activity=activity,
            progress_at=progress_at,
        )
    return decided


def _decide_wait_by_verdict(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    kind: str,
    status: dict[str, Any],
    episode: Any,
    now: float,
    runtime_reason: str,
    activity: Any,
    progress_at: float,
) -> dict[str, Any] | None:
    """Turn this tick's vitality verdict into the wait tick's one decision.

    - Healthy: wait and renew the wait clock. Retained: the same, and nothing is signalled, not even
      SIGCONT, because this dispatcher holds the process stopped itself.
    - Suspended: one SIGCONT, a bounded response window, then the operator (`execute_recovery_intent`).
    - SuspectedStall: one idempotent nudge per worker round or reviewer run; a suspicion never destroys.
    - ConfirmedStall: the same nudge if unspent, then recovery. Dead: recovery at once. Every destructive
      step of `_trigger_wait_watchdog` re-checks the guard.
    - Unverifiable or no episode: wait until the ceiling, then escalate to the operator. A run nobody
      could observe is one nobody can prove dead, so the guard never lets it be replaced.
    """
    ref = task["ref"]
    expectation = _wait_expectation(kind)
    if kind == "worker":
        expectation = f"{expectation} for generation {record.report_generation}"
    verdict = episode.verdict if episode is not None else None

    def plain_wait() -> dict[str, Any] | None:
        if runtime_reason:
            return _wait_outcome(
                status="degraded",
                kind=kind,
                pilot_ref=ref,
                attempt_id=attempt_id,
                action=f"{kind}-runtime-unavailable",
                reason=runtime_reason,
            )
        return None

    if verdict is VitalityVerdict.DEAD:
        loss_reason = status.get("head_loss_reason")
        run_end = status.get("run_end")
        return _trigger_wait_watchdog(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            kind=kind,
            cause=CAUSE_HEAD_EXIT,
            trigger=(
                "memory_limit: the supervisor recorded a head memory-limit kill"
                if loss_reason == "memory_limit"
                else f"the head's run has ended ({run_end.describe()})"
                if isinstance(run_end, RunEnd)
                else "the pid heartbeat names a gone or unreaped process"
            ),
        )
    if verdict is VitalityVerdict.CONFIRMED_STALL:
        reason = (
            f"the {kind} head's vitality episode confirms a stall "
            f"({episode.reason or 'strong quiet past both thresholds'})"
            f" with no {expectation}"
        )
        if kind == "worker":
            # Ask once for the report before anything destructive.
            prompted, reason = _prompt_worker_report(
                runtime, task, record, records, payload, attempt_id, trigger=reason
            )
            if prompted is not None:
                return prompted
        else:
            prompted, reason = _prompt_review_verdict(
                runtime, task, record, records, payload, attempt_id, trigger=reason
            )
            if prompted is not None:
                return prompted
        # Degraded, not ok: healthy telemetry would hide the one signal seen before Blocked.
        return _trigger_wait_watchdog(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            kind=kind,
            cause=CAUSE_STALL,
            trigger=reason,
            degraded=True,
        )
    if verdict is VitalityVerdict.SUSPECTED_STALL:
        # One idempotent nudge, then wait: a single lost turn recovers without destruction.
        suspicion_basis = episode.reason or "strong quiet past the suspect threshold"
        if kind == "worker":
            prompted, trigger = _prompt_worker_report(
                runtime,
                task,
                record,
                records,
                payload,
                attempt_id,
                trigger=(
                    f"the {kind} head's vitality episode suspects a stall "
                    f"({suspicion_basis}) with no {expectation}"
                ),
            )
            if prompted is not None:
                return prompted
            # The prompt was already spent or the head cannot take one: show the suspicion, escalate nothing.
            return _wait_outcome(
                status="degraded",
                kind=kind,
                pilot_ref=ref,
                attempt_id=attempt_id,
                action=f"{kind}-stall-suspected",
                reason=trigger,
            )
        prompted, trigger = _prompt_review_verdict(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            trigger=(
                f"the review head's vitality episode suspects a stall "
                f"({suspicion_basis}) with no {expectation}"
            ),
        )
        if prompted is not None:
            return prompted
        return _wait_outcome(
            status="degraded",
            kind=kind,
            pilot_ref=ref,
            attempt_id=attempt_id,
            action=f"{kind}-stall-suspected",
            reason=trigger,
        )
    if verdict is VitalityVerdict.RETAINED:
        # Only the dispatcher's own retention ends this stop, so nothing is signalled, nudged or escalated.
        # The policy clears a rung left by a past suspension, and the wait clock is renewed because a
        # retained head is not late.
        _run_recovery_policy(
            runtime,
            task,
            record,
            records,
            payload,
            episode=episode,
            kind=kind,
            now=now,
        )
        setattr(record, f"{kind}_waiting_since", now)
        runtime.save_records(payload, records)
        if runtime_reason:
            return plain_wait()
        return _wait_outcome(
            status="ok",
            kind=kind,
            pilot_ref=ref,
            attempt_id=attempt_id,
            action=f"{kind}-retained",
            reason="the head is held suspended by this card's confirmed retention",
        )
    if verdict is VitalityVerdict.SUSPENDED:
        # One identity-fenced SIGCONT per suspension span, a bounded response window, then operator
        # escalation; never a stop.
        return execute_recovery_intent(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            episode=episode,
            kind=kind,
            now=now,
        )
    if verdict in (VitalityVerdict.HEALTHY_ACTIVE, VitalityVerdict.HEALTHY_QUIET):
        # Evidence of life renews the wait clock, and no clock here may act against it. The policy resets
        # the rung of a recovered suspension; a deterministic terminal refusal it finds is reported, never
        # silently persisted as an escalated rung.
        policy_outcome = recovery_policy_outcome(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            episode=episode,
            kind=kind,
            now=now,
        )
        setattr(record, f"{kind}_waiting_since", now)
        runtime.save_records(payload, records)
        if policy_outcome is not None:
            return policy_outcome
        return plain_wait()
    # Unverifiable, or no episode at all: nobody knows, so the wait is bounded by operator escalation and
    # the guard refuses to destroy on this evidence. The two output branches below act only on what a
    # source actually said.
    #
    # The policy goes first: an authoritative deterministic refusal escalates after N identical sightings
    # instead of waiting out any ceiling.
    policy_outcome = recovery_policy_outcome(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        episode=episode,
        kind=kind,
        now=now,
    )
    if policy_outcome is not None:
        return policy_outcome
    stall = _stall_seconds(kind)
    started_at = float(getattr(record, f"{kind}_started_at") or 0.0)
    pid_confirmed = bool(status.get("pid_confirmed"))
    if (
        not pid_confirmed
        and activity
        and started_at
        and float(activity) <= started_at
        and now - started_at > _initial_output_stall_seconds()
    ):
        return _trigger_wait_watchdog(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            kind=kind,
            cause=CAUSE_STALL,
            trigger=f"no terminal output since launch for {int(now - started_at)}s",
        )
    if activity and progress_at and now - progress_at > stall:
        return _trigger_wait_watchdog(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            kind=kind,
            cause=CAUSE_STALL,
            trigger=f"no terminal output for {int(now - progress_at)}s",
        )
    return _escalate_unobservable_wait(
        runtime, task, record, records, payload, attempt_id,
        kind=kind, now=now, ceiling=stall, runtime_reason=runtime_reason,
    ) or plain_wait()


def _escalate_unobservable_wait(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    kind: str,
    now: float,
    ceiling: int,
    runtime_reason: str,
) -> dict[str, Any] | None:
    """After the role's wait ceiling, escalate once per cycle without touching the head."""
    waiting_since = float(getattr(record, f"{kind}_waiting_since") or 0.0)
    if not waiting_since:
        setattr(record, f"{kind}_waiting_since", now)
        runtime.save_records(payload, records)
        return None
    if now - waiting_since < ceiling:
        return None
    # The request id names the wait cycle. Changing measurements belong only in the tick outcome.
    seconds = int(now - waiting_since)
    ref = task["ref"]
    detail = f"; {runtime_reason}" if runtime_reason else ""
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=(
            f"Dispatcher wait watchdog ({kind}): nothing could observe this head "
            f"within the outer ceiling {ceiling}s. The head was NOT stopped or replaced: no "
            "evidence earned that. Escalating to the operator; the card keeps "
            "waiting until someone looks or the head becomes observable again."
        ),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            f"{kind}-unobserved-wait",
            ref,
            _wait_cycle_token(record),
        ),
    )
    return _wait_outcome(
        status="degraded",
        kind=kind,
        pilot_ref=ref,
        attempt_id=attempt_id,
        action=f"{kind}-unobserved-wait-escalated",
        reason=(
            f"nothing could observe the head for {seconds}s "
            f"(ceiling {ceiling}s); escalated to the operator, head untouched{detail}"
        ),
    )


def _recovery_thresholds() -> Any:
    """This installation's recovery thresholds; the response window is read per call from its env knob."""
    return _RecoveryThresholds(
        response_window_seconds=float(_suspension_response_window_seconds()),
        deterministic_refusal_limit=_DEFAULT_RECOVERY_THRESHOLDS.deterministic_refusal_limit,
    )


def _recovery_policy_decision(
    episode: Any,
    *,
    now: float,
) -> tuple[Any, Any] | None:
    """The policy's decision for this tick and the episode with its rung state; None without an episode.

    Nothing is saved here: callers store the returned episode, which is the same object when unchanged.
    """
    if episode is None:
        return None
    decision = _decide_recovery(episode, episode, now, _recovery_thresholds())
    # An observe with unchanged state is not worth a save: persisting every tick would churn the record.
    if decision.intent is _RecoveryIntent.OBSERVE and (
        episode.recovery_rung == decision.rung and episode.deterministic_refusals == decision.refusals
    ):
        return decision, episode
    updated = _apply_rung_state(episode, decision)
    return decision, updated


def _store_recovery_episode(
    runtime: Any,
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    ref: str,
    *,
    kind: str,
    episode: Any,
) -> None:
    field_name = f"{kind}_vitality_episode"
    setattr(record, field_name, episode)
    records[ref] = record
    runtime.save_records(payload, records)


def recovery_policy_outcome(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    episode: Any,
    kind: str,
    now: float,
) -> dict[str, Any] | None:
    """Store the policy's rung state and return its operator escalation, or None to carry on."""
    asked = _recovery_policy_decision(episode=episode, now=now)
    if asked is None:
        return None
    decision, updated = asked
    if updated is not episode:
        _store_recovery_episode(
            runtime,
            record,
            records,
            payload,
            task["ref"],
            kind=kind,
            episode=updated,
        )
    if decision.intent is not _RecoveryIntent.ESCALATE_OPERATOR:
        return None
    return _escalate_recovery_to_operator(
        runtime,
        task,
        record,
        attempt_id,
        kind=kind,
        decision=decision,
    )


def _run_recovery_policy(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    *,
    episode: Any,
    kind: str,
    now: float,
) -> None:
    """Let the policy clear the rungs of a resolved suspension, so a later span climbs the ladder afresh.

    The reset goes back to the same role's episode slot: in the other role's it would be a foreign run the
    guard refuses, and the real subject's rung would never reset.
    """
    asked = _recovery_policy_decision(episode=episode, now=now)
    if asked is None:
        return
    _, updated = asked
    if updated is not episode:
        _store_recovery_episode(
            runtime,
            record,
            records,
            payload,
            task["ref"],
            kind=kind,
            episode=updated,
        )


def execute_recovery_intent(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    episode: Any,
    kind: str,
    now: float,
) -> dict[str, Any]:
    """Act on one recovery-policy intent for a suspended head, after persisting its rung state.

    `sigcont` sends one identity-fenced SIGCONT and one comment per suspension span, `observe` touches
    nothing, `escalate_operator` writes one comment per span. Nothing here stops or replaces the head.
    """
    ref = task["ref"]
    asked = _recovery_policy_decision(episode=episode, now=now)
    if asked is None:
        return _wait_outcome(
            status="degraded",
            kind=kind,
            pilot_ref=ref,
            attempt_id=attempt_id,
            action=f"{kind}-suspension-observed",
            reason="no vitality episode on file",
        )
    decision, updated = asked
    _store_recovery_episode(runtime, record, records, payload, ref, kind=kind, episode=updated)
    if decision.intent is _RecoveryIntent.SIGCONT:
        sent = _sigcont_head(runtime, task, record, kind=kind)
        body = (
            f"Vitality ({kind}): the head's process is parked on a stop signal "
            f"(suspended since {time.strftime('%H:%M:%S', time.gmtime(decision.detail['span_started_at']))}). "
            + (
                f"Sent one identity-fenced SIGCONT; holding a "
                f"{int(decision.detail['response_window_seconds'])}s response window before escalating."
                if sent
                else "Could NOT verify the process identity, so nothing was signalled; "
                "holding the response window and watching."
            )
            + " The head was not stopped."
        )
        runtime.writer.comment(
            role="dispatcher",
            actor=runtime.owner,
            reference=ref,
            body=body,
            request_id=_attempt_request_id(
                record.attempt_id or attempt_id,
                f"{kind}-vitality-sigcont",
                ref,
                suffix=_request_token(f"sigcont@{decision.detail['span_started_at']:.0f}"),
            ),
        )
        return _wait_outcome(
            status="degraded",
            kind=kind,
            pilot_ref=ref,
            attempt_id=attempt_id,
            action=f"{kind}-sigcont-sent" if sent else f"{kind}-sigcont-fenced",
            reason=decision.reason,
            recovery=decision.to_json(),
        )
    if decision.intent is _RecoveryIntent.ESCALATE_OPERATOR:
        _escalate_suspended_head(
            runtime,
            task,
            record,
            attempt_id,
            kind=kind,
            decision=decision,
        )
        return _wait_outcome(
            status="degraded",
            kind=kind,
            pilot_ref=ref,
            attempt_id=attempt_id,
            action=f"{kind}-suspension-escalated",
            reason=decision.reason,
            recovery=decision.to_json(),
        )
    # Observe: inside the response window (or already escalated and holding).
    return _wait_outcome(
        status="ok" if decision.rung < _RUNG_ESCALATED else "degraded",
        kind=kind,
        pilot_ref=ref,
        attempt_id=attempt_id,
        action=f"{kind}-suspension-observed",
        reason=decision.reason,
        recovery=decision.to_json(),
    )


def _sigcont_head(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    *,
    kind: str,
) -> bool:
    """Send SIGCONT, the only signal this path may send, to this role's head; return whether it was sent.

    The heartbeat must prove at send time that the live process is still this exact HeadRun. A mismatched,
    unreadable or vanished identity sends nothing: resuming a foreign process group is the worse error.
    """
    if getattr(runtime.host, "mode", "real") == "noop":
        return False
    pid_file = record.role_head_pid_file(kind)
    if not pid_file:
        return False
    run = record.role_head_run(kind)
    leaf = record.role_head_leaf(kind)
    try:
        status = _guard_head_run_identity(
            pid_file,
            run=run,
            role=kind,
            task=f"card:{task['ref']}",
            leaf=leaf,
        )
    except _HeadRunIdentityMismatch:
        return False
    if not _heartbeat_is_live_match(status):
        return False
    pid = int(status["pid"])
    try:
        # An interactive head has its own process group, so the signal reaches its helpers too. A head
        # sharing our group is signalled alone: a group signal would reach the dispatcher itself.
        group = os.getpgid(pid)
        if group != os.getpgrp():
            os.killpg(group, signal.SIGCONT)
        else:
            os.kill(pid, signal.SIGCONT)
    except ProcessLookupError:
        return False
    except OSError as exc:
        raise HostError(f"head process {pid} could not be resumed: {exc}") from None
    return True


def _escalate_suspended_head(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    attempt_id: str,
    *,
    kind: str,
    decision: Any,
) -> None:
    """One durable comment per suspension span: the response window expired."""
    detail = decision.detail or {}
    suspended_for = int(detail.get("suspended_for_seconds") or 0)
    window = int(detail.get("span_started_at") or 0)
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=task["ref"],
        body=(
            f"Dispatcher recovery policy ({kind}): the head stayed suspended for "
            f"{suspended_for}s -- past the response window even after SIGCONT. The "
            "process was NOT stopped or replaced: a suspended process is alive by "
            "the kernel's own word. Escalating to the operator; please look at the "
            f"head (pane handle {record.review_handle if kind == 'review' else record.handle}"
            f", heartbeat {record.review_pid_file if kind == 'review' else record.worker_pid_file})."
        ),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            f"{kind}-suspension-window-expired",
            task["ref"],
            suffix=_request_token(f"suspended@{window:.0f}"),
        ),
    )


def _escalate_recovery_to_operator(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    attempt_id: str,
    *,
    kind: str,
    decision: Any,
) -> dict[str, Any]:
    """Escalate a repeated authoritative refusal to the operator, touching nothing.

    Retrying cannot change it, so the ladder is skipped: one comment per refusal count and a degraded
    outcome.
    """
    detail = decision.detail or {}
    ref = task["ref"]
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=(
            f"Dispatcher recovery policy ({kind}): the same authoritative refusal "
            f"({detail.get('deterministic_class', 'deterministic')}) arrived "
            f"{detail.get('identical_refusals', '?')}x. Retrying cannot change it: the "
            "reason names a property of this launch (configuration, executable, "
            "credentials, quota), not a transient outage. Escalating to the operator "
            "instead of re-sending; nothing was stopped or replaced."
        ),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            f"{kind}-deterministic-refusal",
            ref,
            str(detail.get("identical_refusals") or 0),
        ),
    )
    return _wait_outcome(
        status="degraded",
        kind=kind,
        pilot_ref=ref,
        attempt_id=attempt_id,
        action=f"{kind}-deterministic-refusal-escalated",
        reason=decision.reason,
        recovery=decision.to_json(),
    )


def _vitality_guard_decision(
    record: DispatcherRecord,
    *,
    kind: str,
    action: str,
    current_run_id: str = "",
) -> Any:
    """Ask the vitality guard whether this watchdog-driven step may proceed."""
    field_name = f"{kind}_vitality_episode"
    return _assert_destructive_allowed(
        getattr(record, field_name),
        action,
        time.time(),
        current_run_id=current_run_id or str(record.role_head_run(kind).get("run_id") or ""),
        pid_only_outer_ceiling_seconds=float(_stall_seconds(kind)),
    )


def _guard_or_wait(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    attempt_id: str,
    *,
    kind: str,
    action: str,
    proceed: Callable[[], dict[str, Any]],
    current_run_id: str = "",
) -> dict[str, Any]:
    """Run one watchdog-driven destructive step only if the vitality guard allows it.

    A refusal leaves the head alone and stays visible: a `{kind}-guard-refused` outcome, and one comment
    per wait cycle and refusal class.
    """
    decision = _vitality_guard_decision(
        record,
        kind=kind,
        action=action,
        current_run_id=current_run_id,
    )
    if decision.allowed:
        return proceed()
    request_id = _attempt_request_id(
        record.attempt_id or attempt_id,
        f"{kind}-vitality-guard-refused",
        task["ref"],
        # The board refuses a known request id with a different body, so the key names everything the body
        # depends on: the refusal class beside the cycle token.
        f"{_wait_cycle_token(record)}-{decision.refusal.value}",
    )
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=task["ref"],
        body=(
            f"Dispatcher wait watchdog refused a destructive step ({decision.refusal.value}). "
            "Nothing was stopped or replaced; the card keeps waiting. The refusal's live "
            "measurement -- the quiet, the dark sources and the next deadline -- stays on the "
            "durable vitality episode; read it with `ummanu head-status`."
        ),
        request_id=request_id,
    )
    return _wait_outcome(
        status="degraded",
        kind=kind,
        pilot_ref=task["ref"],
        attempt_id=attempt_id,
        action=f"{kind}-guard-refused",
        reason=f"{decision.refusal.value}: {decision.reason}",
        guard=decision.to_json(),
    )


def answer_owed_since_for_wait(record: DispatcherRecord, kind: str) -> float:
    """When the head this wait tick watches was put the question it has not answered yet.

    That is the bring-up or delivery that opened the phase (`{kind}_started_at`) or, for a worker, a later
    done report bounced back to rework. The gate phase, whose report is accepted, does not come here.
    """
    if kind == "review":
        return float(record.review_started_at or 0.0)
    return max(float(record.worker_started_at or 0.0), float(record.worker_answer_owed_since or 0.0))


def _run_adapter(run_payload: Any) -> str:
    """The run's `HeadRun.spec.adapter` for the idle-turn rule; empty (rule off) for an unreadable run."""
    try:
        return str(_HeadRun.from_json(run_payload).spec.adapter or "")
    except Exception:  # noqa: BLE001 - a damaged run declares nothing; the rule stays off
        return ""


def reduce_and_store_vitality_episode(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    status: Any,
    *,
    kind: str,
    now: float,
    answer_owed_since: float | None = None,
) -> Any:
    """Reduce and persist this role's vitality episode; return it, or None when nothing was reduced.

    None means no run identity (a stale episode is dropped), no observation, or a failed reduction, which
    leaves the stored episode and a comment. The caller then decides as without an episode.

    Makes no host call: the sources are `pid_status`, `provider_progress`, `idle` (advisory),
    `child_activity` and `supervisor_journal` of the given status, the cursored ones compared with the
    previous episode. An absent source stays Unavailable, never rebuilt from a derived boolean.
    `answer_owed_since=None` is a caller that waits on no answer: only a bounced report counts.
    """
    field_name = f"{kind}_vitality_episode"
    previous = getattr(record, field_name)
    run_payload = record.role_head_run(kind)
    run_id = str(run_payload.get("run_id") or "")
    if not run_id:
        # An episode may bind only to a durable run identity: drop a stale one, never misattribute it.
        if previous is not None:
            setattr(record, field_name, None)
        return None
    if not status_has_vitality_observation(status):
        # Nothing was observed (the noop host, a runtime-unavailable tick): an episode would claim an
        # observation nobody made and rewrite the state file every such tick. The guard still reads the
        # verdict the record already carries.
        return None
    snapshots = _snapshots_from_status(
        status,
        run_id=run_id,
        **previous_snapshot_cursors(previous, run_id),
        observed_at=now,
    )
    # The one fact the reduction cannot observe: this dispatcher holds the process stopped itself, recorded
    # only after `host.retain_worker` confirmed it. It reduces to `Retained`, not `Suspended`, so no
    # recovery rung is earned over it. The review head has no retention.
    retained = kind == "worker" and bool(record.worker_continuation.retained)
    # The wait tick passes this for both roles; any other caller gets the bounced-report stamp alone,
    # which the gate phase has cleared.
    if answer_owed_since is None:
        answer_owed_since = float(record.worker_answer_owed_since or 0.0) if kind == "worker" else 0.0
    try:
        episode = _reduce_vitality(
            previous,
            snapshots,
            now,
            _DEFAULT_VITALITY_THRESHOLDS,
            retained=retained,
            answer_owed_since=answer_owed_since,
            adapter=_run_adapter(run_payload),
        )
    except Exception as exc:  # noqa: BLE001 - a failed reduction must never break the hosting tick
        runtime.writer.comment(
            role="dispatcher",
            actor=runtime.owner,
            reference=task["ref"],
            body=f"Vitality shadow reduction failed and was skipped: {scrub_host_output(str(exc))[:160]}",
            request_id=_attempt_request_id(
                record.attempt_id or "",
                f"{kind}-vitality-error",
                task["ref"],
                suffix=_request_token(str(now)),
            ),
        )
        return None
    changed = previous is None or previous.verdict is not episode.verdict
    setattr(record, field_name, episode)
    records[task["ref"]] = record
    runtime.save_records(payload, records)
    if not changed:
        return episode
    # The request id names only the verdict transition, so a flapping verdict cannot mint a key per tick.
    # The body must be a function of exactly what that key names: the board refuses a known id with a
    # different body, which would fail this card's whole tick. The live measurement stays in the episode's
    # `basis` (`ummanu head-status`); anything added to the body has to enter the suffix too.
    request_id = _attempt_request_id(
        record.attempt_id or "",
        f"{kind}-vitality-verdict",
        task["ref"],
        suffix=_request_token(f"{previous.verdict.value if previous else 'none'}->{episode.verdict.value}"),
    )
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=task["ref"],
        body=(
            f"Vitality ({kind}): {episode.verdict.value}"
            + (f" (was {previous.verdict.value})" if previous is not None else " (first observation)")
            + ". The basis and the live measurement behind this verdict stay on the"
            + " durable vitality episode; read them with `ummanu head-status`."
            + (
                ""
                if episode.verdict in DESTRUCTIVE_VERDICTS
                else " Recorded only - does not authorise destruction."
            )
        ),
        request_id=request_id,
    )
    return episode


def _trigger_wait_watchdog(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    kind: str,
    cause: str,
    trigger: str,
    stall: int | None = None,
    degraded: bool = False,
) -> dict[str, Any]:
    """Respawn the head once, then escalate to Blocked, each step only if the vitality guard allows it.

    Reached from a `Dead` or `ConfirmedStall` verdict and from the two stale-output branches. A missing or
    foreign episode, or any other verdict on record, becomes a visible wait instead of a stop.
    """
    action = f"{kind}-escalate" if int(getattr(record, f"{kind}_respawns") or 0) >= 1 else f"{kind}-respawn"
    return _guard_or_wait(
        runtime,
        task,
        record,
        attempt_id,
        kind=kind,
        action=action,
        proceed=lambda: (
            _respawn_wait(
                runtime,
                task,
                record,
                records,
                payload,
                attempt_id,
                kind=kind,
                now=time.time(),
                cause=cause,
                trigger=trigger,
                degraded=degraded,
            )
            if action == f"{kind}-respawn"
            else _escalate_wait(
                runtime,
                task,
                record,
                records,
                payload,
                attempt_id,
                kind=kind,
                stall=_stall_seconds(kind) if stall is None else stall,
                cause=cause,
                trigger=trigger,
            )
        ),
    )


def _respawn_wait(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    kind: str,
    now: float,
    cause: str,
    trigger: str,
    degraded: bool = False,
) -> dict[str, Any]:
    # The successor is told which command its predecessor was stopped in: read before the bring-up
    # replaces that run, and never persisted.
    record.respawn_interrupted_command = _interrupted_command_note(
        getattr(record, f"{kind}_vitality_episode"),
        str(record.role_head_run(kind).get("run_id") or ""),
    )
    try:
        return _respawn_wait_bring_up(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            kind=kind,
            now=now,
            cause=cause,
            trigger=trigger,
            degraded=degraded,
        )
    finally:
        record.respawn_interrupted_command = ""


def _respawn_wait_bring_up(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    kind: str,
    now: float,
    cause: str,
    trigger: str,
    degraded: bool = False,
) -> dict[str, Any]:
    ref = task["ref"]
    stopped = role_run(record, kind)
    relaunch: dict[str, Any] = {}
    if kind == "review":
        step = "review"
        # Only the reviewer is stalled, so the workspace stays. A stall is not a death: an unconfirmed stop
        # ends the tick rather than adding a second reviewer.
        unconfirmed = runtime._end_review_pane_confirmed(
            record,
            records,
            payload,
            ref,
            step=step,
            attempt_id=attempt_id,
            initiator=STOPPED_BY_WATCHDOG,
        )
        if unconfirmed is not None:
            return unconfirmed
        owe_head_change(
            record, ref, kind=kind, cause=cause, reason=trigger, before=stopped, attempt_id=attempt_id
        )
        outcome = _start_review(
            runtime, task, records, record, attempt_id, action="review-respawned", payload=payload
        )
        if outcome.get("status") != "ok":
            runtime.save_records(payload, records)
            return outcome
    else:
        step = "advance"
        # Same as the reviewer above: a silent worker is not a dead one.
        unconfirmed = runtime._stop_worker_confirmed(record, ref, step=step, attempt_id=attempt_id)
        if unconfirmed is not None:
            return unconfirmed
        owe_head_change(
            record, ref, kind=kind, cause=cause, reason=trigger, before=stopped, attempt_id=attempt_id
        )
        failure = _write_worker_relaunch_intent(
            runtime, payload, records, ref, record, action="worker-respawn", task=task
        )
        if failure is not None:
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
            stage=STAGE_RESPAWN,
            blocked_reason="worker respawn failed",
            blocked_action="worker-respawn-blocked",
            blocked_request_suffix=_wait_cycle_token(record),
        )
        if launched is None:
            assert failed is not None
            return failed
        record.state = "claimed"
        # The replacement head never saw the bounced report, so it owes no answer for it.
        record.worker_answer_owed_since = 0.0
        # A respawn is a real bring-up: a repinned profile lands a different configuration.
        runtime.record_worker_routing(task, record, launched.run)
        _clear_launch_intent(record)
        record.worker_started_at = record.worker_progress_at = now
        relaunch = _base_sync_fields(launched)
    if kind == "review":
        record.review_started_at = record.review_progress_at = now
    # Persist the restart before commenting: a raising comment would escape with the head respawned and
    # respawns still 0, and the escalation would never come.
    setattr(record, f"{kind}_waiting_since", now)
    # The replacement head owns its own readiness; it is not charged with what it replaces.
    _reset_idle(record, kind)
    respawns = int(getattr(record, f"{kind}_respawns") or 0) + 1
    setattr(record, f"{kind}_respawns", respawns)
    records[ref] = record
    runtime.save_records(payload, records)
    # Leave a trace, or the operator cannot tell a first stall from an already-restarted head.
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=(
            f"Dispatcher wait watchdog: {trigger}, "
            f"respawned the {kind} head (respawn {respawns})."
            + (
                " The report round did not move: the same TASK.md is back in the checkout, "
                f"with the report commands for generation {record.report_generation}."
                if kind == "worker"
                else ""
            )
            + " Another stall escalates to Blocked."
        ),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            f"{kind}-respawn",
            ref,
            f"{_wait_cycle_token(record)}-{respawns}",
        ),
    )
    # `degraded` puts a live, idle head that delivered nothing into the telemetry an operator reads.
    return _wait_outcome(
        status="degraded" if degraded else "ok",
        kind=kind,
        pilot_ref=ref,
        attempt_id=attempt_id,
        step=step,
        action=f"{kind}-respawned",
        **({"reason": trigger} if degraded else {}),
        **relaunch,
    )


def _escalate_wait(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    kind: str,
    stall: int,
    cause: str,
    trigger: str,
) -> dict[str, Any]:
    ref = task["ref"]
    stopped = role_run(record, kind)
    if kind == "review":
        step = "review"
        # The reviewer may still hold the checkout: end it through the same confirmed boundary. A refused
        # stop leaves the record for the retry.
        unconfirmed = runtime._end_review_pane_confirmed(
            record,
            records,
            payload,
            ref,
            step=step,
            attempt_id=attempt_id,
            initiator=STOPPED_BY_WATCHDOG,
        )
        if unconfirmed is not None:
            return unconfirmed
        # Review starts over a retained worker: settle that role before dropping the record.
        unconfirmed = runtime._stop_worker_confirmed(record, ref, step=step, attempt_id=attempt_id)
    else:
        step = "advance"
        unconfirmed = runtime._stop_worker_confirmed(record, ref, step=step, attempt_id=attempt_id)
    if unconfirmed is not None:
        return unconfirmed
    record_head_stop(
        runtime,
        ref,
        record,
        kind=kind,
        cause=cause,
        reason=f"{trigger} after respawn",
        before=stopped,
        attempt_id=attempt_id,
    )
    request_id = _attempt_request_id(
        record.attempt_id or attempt_id, f"{kind}-wait-stall", ref, _wait_cycle_token(record)
    )
    attempt_accounting.terminal_effect(
        runtime,
        task,
        record,
        target=CardState.BLOCKED,
        reason=(f"wait watchdog: {trigger} after respawn (ceiling {stall}s), blocked for the operator"),
        request_id=request_id,
        terminal_state="blocked",
        disposition="blocked",
        blocked_reason="operator",
    )
    records.pop(ref, None)
    runtime.save_records(payload, records)
    return _wait_outcome(
        status="ok",
        kind=kind,
        pilot_ref=ref,
        attempt_id=attempt_id,
        step=step,
        to=CardState.BLOCKED.value,
    )


def _wait_expectation(kind: str) -> str:
    return "review verdict" if kind == "review" else "worker report"
