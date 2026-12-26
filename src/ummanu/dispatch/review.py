"""Reviewer launch, delivery retry and recovery, and head liveness for the dispatcher."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

from ummanu.board.models import CardState
from ummanu.dispatch import attempt_accounting
from ummanu.dispatch.handoff_liveness import (
    LAUNCH_LIVENESS_KEY,
    LAUNCH_UNPROVEN_KEY,
    PENDING_UNPROVABLE,
    UnprovenSchedule,
    durable_view,
    no_progress_exhausted,
    observe_pending_handoff,
    provider_evidence,
)
from ummanu.dispatch.head_vitality_episode import VitalityVerdict
from ummanu.dispatch.helpers import _last_marker, scrub_host_output
from ummanu.dispatch.launch import (
    LAUNCH_DELIVERY_MAX_ATTEMPTS,
    REVIEW_ROLE,
    STAGE_REVIEW,
    WORKER_ROLE,
    BringUpFailure,
    bring_up_blocked_action,
    bring_up_blocked_reason,
    bring_up_terminal_reason,
    busy_launch_delivery,
    classify_bring_up_failure,
    clear_launch_intent,
    confirm_launch_intent,
    defer_busy_launch_delivery,
    defer_launch_delivery,
    defer_pending_launch_delivery,
    forget_role_head,
    launch_aborted,
    launch_intent,
    launch_intent_unwritable,
    launch_left_a_head,
    mark_launch_aborted,
    pane_state_label,
    stop_card_heads,
    stop_undeliverable_launch,
    undelivered_launch_delivery,
    write_launch_intent,
)
from ummanu.dispatch.state import DispatcherRecord, attempt_request_id as _attempt_request_id
from ummanu.dispatch.targeted_review import close_unreviewable_round
from ummanu.dispatch.tui import (
    DELIVERY_RECEIPT_REFUSED,
    READINESS_BLOCKED,
    READINESS_BUSY,
    delivery_readiness_state,
)
from ummanu.dispatch.types import (
    STOPPED_BY_DISPATCHER,
    HeadLaunchAborted,
    HostError,
    OwnershipChanged,
)
from ummanu.dispatch.watchdog import (
    head_run_process_status as _head_run_process_status,
    heartbeat_is_dead as _heartbeat_is_dead,
    heartbeat_is_live_match as _heartbeat_is_live_match,
    heartbeat_is_mismatch as _heartbeat_is_mismatch,
    initial_output_stall_seconds as _initial_output_stall_seconds,
    pid_file_path as _pid_file_path,
    reset_idle as _reset_idle,
    review_infra_retry_attempts as _review_infra_retry_attempts,
    review_launch_abort_stuck_ticks as _review_launch_abort_stuck_ticks,
    wait_cycle_token as _wait_cycle_token,
)
from ummanu.dispatch.worker_lifecycle import WorkerContinuationLiveness, head_run_binding
from ummanu.runtime.head import HeadRun, HeadRunError
from ummanu.runtime.head.handoff import handoff_pending_stage
from ummanu.runtime.head_runtime_backends import head_runtime_name
from ummanu.runtime.head_runtimes import LOCAL_PTY_RUNTIME


def prompt_review_verdict(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    trigger: str,
) -> tuple[dict[str, Any] | None, str]:
    """Spend this review head's one verdict reminder on a quiet reviewer, or decline to.

    A `None` outcome hands the trigger back to the watchdog. The run is marked spent before the send, so a
    tick that dies mid-send never types the reminder twice.
    """
    ref = task["ref"]
    run_id = str(record.review_head_run.get("run_id") or "")
    if not run_id or record.review_verdict_prompted_run == run_id:
        return None, trigger
    if not runtime.host.review_addressable(record):
        return None, trigger
    record.review_verdict_prompted_run = run_id
    records[ref] = record
    runtime.save_records(payload, records)
    try:
        runtime.bind_codex_provider_ingress(record, records, payload, role=REVIEW_ROLE, reference=ref)
        runtime.host.prompt_review_verdict(task, record)
    except HostError as exc:
        records[ref] = record
        runtime.save_records(payload, records)
        return None, f"{trigger}, and the verdict prompt was refused: {scrub_host_output(str(exc))}"
    # The reminded head gets a fresh quiet clock: the episode that caused the reminder must not confirm a
    # stall before the head could answer.
    _reset_idle(record, "review")
    now = time.time()
    episode = record.review_vitality_episode
    if episode is not None:
        record.review_vitality_episode = replace(
            episode,
            verdict=VitalityVerdict.HEALTHY_QUIET,
            suspected_since=0.0,
            confirmed_since=0.0,
            started_at=now,
            quiet_since=now,
            updated_at=now,
            reason="verdict prompt delivered; the quiet clock restarts here",
        )
    records[ref] = record
    runtime.save_records(payload, records)
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=(
            f"Dispatcher wait watchdog: {trigger}. The review head was asked once to write its "
            "verdict body and run the green or red verdict command. Another quiet turn with no "
            "verdict respawns the head."
        ),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            "review-verdict-prompt",
            ref,
            run_id,
        ),
    )
    return {
        # Degraded, not ok: a review whose head had to be reminded is not moving on its own.
        "status": "degraded",
        "step": "review",
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": "review-verdict-prompted",
        "reason": trigger,
    }, trigger


def candidate_sha(record: DispatcherRecord) -> str:
    """The checkout SHA the green gate's receipt validated, or "" without one."""
    receipt = record.gate_attestation.receipt
    return receipt.validated_sha if receipt is not None else ""


def review_infrastructure_retry(
    runtime: Any,
    task: dict[str, Any],
    records: dict[str, DispatcherRecord],
    record: DispatcherRecord,
    attempt_id: str,
    *,
    payload: dict[str, Any],
    reason: str,
) -> dict[str, Any] | None:
    """Hold a green candidate over a reviewer that could not be started.

    None without a green gate or past the retry ceiling: the caller then blocks the card. A failed launch
    says nothing about the candidate, so gate, report and held worker stay, and `review_starting` relaunches
    only the reviewer.
    """
    ref = task["ref"]
    if record.gate_state != "green":
        return None
    attempts = record.review_infra_failures + 1
    limit = _review_infra_retry_attempts()
    record.review_infra_failures = attempts
    record.review_infra_error = reason
    record.state = "review_starting"
    records[ref] = record
    runtime.save_records(payload, records)
    if attempts >= limit:
        return None
    sha = candidate_sha(record)
    return {
        "status": "degraded",
        "step": "review",
        "pilot_ref": ref,
        "attempt_id": record.attempt_id or attempt_id,
        "action": "review-infrastructure-retry",
        "attempts": attempts,
        "candidate_sha": sha,
        "report_generation": record.report_generation,
        "reason": (
            f"the reviewer could not be started over the green candidate "
            f"{sha[:12] or '(sha unavailable)'}; this is a review-stage infrastructure failure, "
            f"not a verdict, so the gate receipt, the worker report and the held worker session "
            f"stay and retry {attempts} of {limit} launches the reviewer again: {reason}"
        ),
    }


def review_infrastructure_blocked_reason(
    record: DispatcherRecord, reason: str, failure: BringUpFailure
) -> str:
    """What the operator reads when a reviewer bring-up will not be retried.

    Over a green candidate it says that the receipt still stands and only the reviewer is relaunched. Class,
    cause and evidence come from the shared classifier, as in this tick's outcome.
    """
    if not failure.infrastructure:
        return f"review bring-up failed: {reason}\n{failure.clause()}"
    sha = candidate_sha(record)
    return (
        f"reviewer infrastructure failed on {record.review_infra_failures} consecutive launch "
        f"attempts over a green candidate; the card was never reworked and its gate receipt for "
        f"{sha or '(sha unavailable)'} still stands, so relaunch the reviewer rather than the "
        f"worker: {reason}\n{failure.clause()}"
    )


def review_infrastructure_failure(
    runtime: Any,
    task: dict[str, Any],
    records: dict[str, DispatcherRecord],
    record: DispatcherRecord,
    attempt_id: str,
    *,
    payload: dict[str, Any],
    reason: str,
    outcome_reason: str,
    exc: BaseException | None = None,
) -> dict[str, Any]:
    """Hold or block a reviewer bring-up failure that provably left no head.

    `exc` is the host's failure; a preflight refusal has none and passes `reason` as evidence. Only an
    infrastructure failure is held for another launch: relaunching a reviewer cannot repair a card's own
    broken bring-up contract.
    """
    ref = task["ref"]
    failure = classify_bring_up_failure(
        exc,
        record,
        REVIEW_ROLE,
        stage=STAGE_REVIEW,
        attempt_id=record.attempt_id or attempt_id,
        detail=reason,
    )
    if failure.infrastructure:
        held = review_infrastructure_retry(
            runtime, task, records, record, attempt_id, payload=payload, reason=reason
        )
        if held is not None:
            return dict(held, **failure.outcome_fields(held["reason"]))
    blocked_reason = review_infrastructure_blocked_reason(record, reason, failure)
    attempt_accounting.terminal_effect(
        runtime,
        task,
        record,
        target=CardState.BLOCKED,
        reason=blocked_reason,
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            bring_up_blocked_action("review-blocked", failure),
            ref,
            _wait_cycle_token(record),
        ),
        terminal_state="blocked",
        disposition="blocked",
        blocked_reason=bring_up_terminal_reason(failure),
    )
    records[ref] = record
    runtime.save_records(payload, records)
    return {
        "status": "blocked",
        "step": "review",
        "pilot_ref": ref,
        "reason": outcome_reason,
        **failure.outcome_fields(blocked_reason),
    }


def command_terminal_status(
    host: Any, task: dict[str, Any], record: DispatcherRecord, *, kind: str
) -> dict[str, Any]:
    """One role's liveness, from its pid heartbeat and the evidence channels of its exact run.

    No pane is ever read, for a legacy Orca record either. `pid` names a proved process and
    `missing-terminal` one the heartbeat does not prove, whatever the runtime.
    """
    if host.mode == "noop":
        return {"known": True, "live": True, "reason": "noop"}
    if not record.workspace:
        raise HostError(f"{kind} workspace is unavailable")
    run = record.role_head_run(kind)
    leaf = record.role_head_leaf(kind)
    pid_status = _head_run_process_status(
        _pid_file_path(kind, task["ref"]),
        run=run,
        role=kind,
        task=f"card:{task['ref']}",
        leaf=leaf,
    )
    if _heartbeat_is_mismatch(pid_status):
        return {
            "known": True,
            "live": True,
            "reason": "heartbeat-identity-mismatch",
            "identity_mismatch": True,
            "pid_confirmed": False,
        }
    if _heartbeat_is_live_match(pid_status):
        # The pid status rides along so a suspended head is seen as Suspended, never aged as
        # Unverifiable.
        status = {
            "known": True,
            "live": True,
            "reason": "pid",
            "pid_confirmed": True,
            "pid_status": dict(pid_status),
        }
        if _supervised(run):
            # Without the provider cursor and the journal a working head would age on its pid alone. A
            # legacy record has neither.
            status["provider_progress"] = _provider_progress_for_status(host, task, record, kind)
            # The supervisor journal answers whether a turn is open and since when the head sits idle.
            journal = _supervisor_journal_for_status(host, task, record, kind, run)
            if journal is not None:
                status["supervisor_journal"] = journal
        child_activity = _head_child_activity(host, pid_status)
        if child_activity is not None:
            status["child_activity"] = child_activity
        return status
    if _heartbeat_is_dead(pid_status):
        # The pid status rides along so the reduction sees Dead on evidence.
        death = {
            "known": True,
            "live": False,
            "reason": "missing-terminal",
            "pid_status": dict(pid_status),
        }
        if _supervised(run):
            loss_reader = getattr(host, "head_loss_reason", None)
            if callable(loss_reader):
                try:
                    loss_reason = loss_reader(run)
                except Exception:  # noqa: BLE001 - a journal read cannot override the heartbeat
                    loss_reason = None
                if loss_reason == "memory_limit":
                    death["head_loss_reason"] = loss_reason
        return death
    if not pid_status.get("known"):
        # The pid file is cleared before every launch and written by the new head as it starts, so a
        # missing heartbeat within the launch grace is a head just (re)launched, not a dead one.
        started_at = record.review_started_at if kind == "review" else record.worker_started_at
        if started_at and time.time() - started_at <= _initial_output_stall_seconds():
            return {"known": True, "live": True, "reason": "pid-not-written-yet", "pid_confirmed": False}
    # An unproven heartbeat is an observation failure, not death.
    return {
        "known": True,
        "live": bool(pid_status.get("alive")) if pid_status.get("known") else False,
        "reason": "missing-terminal",
        "pid_status": dict(pid_status),
    }


def _head_child_activity(host: Any, pid_status: Any) -> dict[str, Any] | None:
    """The head's child processes, only for a pid the heartbeat proved is this run.

    An unanswered read is None: the children are extra evidence of work, and their absence changes no other
    channel.
    """
    if not isinstance(pid_status, dict) or not _heartbeat_is_live_match(pid_status):
        return None
    probe = getattr(host, "head_children", None)
    if probe is None:
        return None
    try:
        evidence = probe(int(pid_status.get("pid") or 0))
    except Exception:  # noqa: BLE001 - an observation failure is not evidence about the head
        return None
    if not isinstance(evidence, dict) or str(evidence.get("state") or "") != "observed":
        return None
    return evidence


def _provider_progress_for_status(
    host: Any, task: dict[str, Any], record: DispatcherRecord, kind: str
) -> dict[str, Any]:
    """This role's exact-run provider cursor off the host, inside the status admission fence."""
    try:
        provider_progress = getattr(
            host, "provider_progress", lambda _task, _record, _kind: {"state": "unavailable"}
        )(task, record, kind)
    except Exception:  # noqa: BLE001 — status probes can fail through any provider adapter
        provider_progress = {"state": "unavailable", "reason": "provider-progress probe failed"}
    return _admitted_provider_progress_for_status(
        provider_progress,
        record.role_head_run(kind),
    )


def _supervisor_journal_for_status(
    host: Any, task: dict[str, Any], record: DispatcherRecord, kind: str, run: Any
) -> dict[str, Any] | None:
    """This role's supervisor journal reading, or None from a host without one.

    A failed probe, or a reading that names another run, is unavailable and never an answer.
    """
    probe = getattr(host, "supervisor_journal", None)
    if probe is None:
        return None
    try:
        reading = probe(task, record, kind)
    except Exception:  # noqa: BLE001 - an observation failure is not evidence about the head
        return {"state": "unavailable", "reason": "supervisor journal probe failed"}
    if not isinstance(reading, dict):
        return {"state": "unavailable", "reason": "invalid supervisor journal reading shape"}
    run_id = str((run or {}).get("run_id") or "") if isinstance(run, dict) else ""
    if str(reading.get("state") or "") == "observed" and str(reading.get("run_id") or "") != run_id:
        return {"state": "unavailable", "reason": "supervisor journal reading names another HeadRun"}
    return reading


def _supervised(run: Any) -> bool:
    """Whether the persisted HeadRun is held by a local-pty supervisor rather than a pane."""
    try:
        return head_runtime_name(HeadRun.from_json(run)) == LOCAL_PTY_RUNTIME
    except (HeadRunError, AttributeError, KeyError, TypeError, ValueError):
        return False


def _admitted_provider_progress_for_status(value: Any, run: Any) -> dict[str, Any]:
    """Admit a provider-progress reading only when it names the persisted HeadRun.

    The host's response is untrusted data: its binding is checked before its cursor may renew a watchdog.
    """
    if not isinstance(value, dict):
        return {"state": "unavailable", "reason": "invalid provider-progress shape"}
    result: dict[str, Any] = {
        "state": str(value.get("state") or "unavailable")[:40],
        "reason": scrub_host_output(str(value.get("reason") or ""))[:240],
    }
    for name, limit in (
        ("admission", 40),
        ("source", 80),
        ("source_fingerprint", 64),
        ("cursor", 240),
        ("head_run_id", 120),
        ("head_run_fingerprint", 64),
    ):
        if name in value:
            result[name] = str(value.get(name) or "")[:limit]
    if "observed_at" in value:
        result["observed_at"] = str(value.get("observed_at") or "")[:64]
    if result["state"] != "observed" or result.get("admission") != "accepted":
        return result
    run_id, fingerprint = head_run_binding(run)
    if not run_id:
        return {
            "state": "unavailable",
            "reason": "persisted HeadRun is unavailable for provider-progress admission",
        }
    if result.get("head_run_id") != run_id or result.get("head_run_fingerprint") != fingerprint:
        return {
            "state": "identity_mismatch",
            "reason": "provider-progress observation does not name the persisted HeadRun",
        }
    source_fingerprint = str(result.get("source_fingerprint") or "")
    if (
        not result.get("source")
        or not result.get("cursor")
        or len(source_fingerprint) != 32
        or any(character not in "0123456789abcdef" for character in source_fingerprint.lower())
    ):
        return {
            "state": "unavailable",
            "reason": "provider-progress source admission is incomplete",
        }
    return result


def end_review_pane(host: Any, record: DispatcherRecord, initiator: str = STOPPED_BY_DISPATCHER) -> None:
    """Stop the reviewer and drop its pane pointers and judged commit; the worker's workspace is untouched.

    `initiator` names who ends it and stays readable on the run. A stop the host will not confirm raises and
    keeps the pointers, because every caller opens something in the same checkout right after.
    """
    host.stop_review(record, initiator)
    record.review_handle = ""
    record.review_leaf = ""
    record.review_pid_file = ""
    record.review_commit = ""


def recover_review_launch(
    runtime: Any,
    task: dict[str, Any],
    records: dict[str, DispatcherRecord],
    record: DispatcherRecord,
    attempt_id: str,
    *,
    payload: dict[str, Any],
) -> dict[str, Any]:
    ref = task["ref"]
    if record.review_provider_hold:
        # A held card has no reviewer whose liveness could be read.
        return start_review(
            runtime, task, records, record, attempt_id, action="review-restarted", payload=payload
        )
    try:
        status = runtime.host.review_status(task, record)
    except Exception as exc:  # noqa: BLE001 — preserve ambiguous launches after any host failure
        # Silence cannot prove the reviewer absent: ask again next tick, never launch beside a
        # possibly live head.
        return {
            "status": "degraded",
            "step": "review",
            "pilot_ref": ref,
            "attempt_id": record.attempt_id or attempt_id,
            "action": "review-inventory-unavailable",
            "reason": scrub_host_output(str(exc)),
        }
    if status.get("identity_mismatch"):
        # A live heartbeat can name a foreign process: neither adopt it nor reset the launch episode.
        return {
            "status": "degraded",
            "step": "review",
            "pilot_ref": ref,
            "attempt_id": record.attempt_id or attempt_id,
            "action": "review-heartbeat-identity-mismatch",
            "reason": "review heartbeat names a live process with a mismatching launch identity",
        }
    if status.get("live"):
        record.state = "reviewing"
        # A reviewer is on the checkout, so the abort ceiling and the infrastructure hold start afresh.
        record.review_launch_aborts = 0
        record.review_infra_failures = 0
        record.review_infra_error = ""
        return {
            "status": "ok",
            "step": "review",
            "pilot_ref": ref,
            "attempt_id": attempt_id,
            "action": "waiting-review-verdict",
        }
    return start_review(
        runtime, task, records, record, attempt_id, action="review-restarted", payload=payload
    )


def _reviewer_launch_aborted(
    runtime: Any,
    task: dict[str, Any],
    records: dict[str, DispatcherRecord],
    ref: str,
    record: DispatcherRecord,
    attempt_id: str,
    exc: HeadLaunchAborted,
    *,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Keep the intent of a reviewer bring-up whose pane is open, since its head cannot be ruled out.

    Dropping the record instead would leave a live reviewer with nothing pointing at it.
    """
    evidence = getattr(exc, "evidence", None)
    if hasattr(evidence, "to_json"):
        evidence = evidence.to_json()
    stage = handoff_pending_stage(exc)
    if stage:
        # Nothing has been typed yet: the intent keeps this exact head and the next tick continues the
        # handoff before anything adopts it.
        mark_launch_aborted(runtime, payload, records, ref, record, exc)
        # The host raises a pending launch only after its writer fence held (`start_review`).
        defer_pending_launch_delivery(
            record, evidence if isinstance(evidence, dict) else {}, worker_fenced=True
        )
        record.state = "review_starting"
        records[ref] = record
        runtime.save_records(payload, records)
        return _review_handoff_pending(record, ref, attempt_id, "review", stage, exc)
    busy = delivery_readiness_state(exc) == READINESS_BUSY
    if busy:
        # Busy before any document nudge: its live heartbeat is not launch confirmation, so the retry is
        # scheduled on the intent before launch recovery can read it.
        defer_busy_launch_delivery(record, evidence if isinstance(evidence, dict) else {})
    mark_launch_aborted(runtime, payload, records, ref, record, exc)
    record.state = "review_starting"
    if busy:
        records[ref] = record
        runtime.save_records(payload, records)
        delivery = busy_launch_delivery(record.launch_intent)
        delay = max(0, int(float(delivery.get("next_at") or 0.0) - time.time()))
        return {
            "status": "degraded",
            "step": "review",
            "pilot_ref": ref,
            "attempt_id": record.attempt_id or attempt_id,
            "action": "review-launch-busy",
            "head": record.review_head,
            "attempts": int(delivery.get("attempts") or 0),
            "reason": (
                "the reviewer pane was busy before its document nudge was sent; its exact launch "
                f"intent is retained and retry is due in {delay}s"
            ),
        }
    # A head may still be running, so repeated aborts never block or drop the card; past the ceiling
    # an operator is asked to look, once.
    record.review_launch_aborts += 1
    _escalate_stuck_review_launch(runtime, task, record, attempt_id)
    records[ref] = record
    runtime.save_records(payload, records)
    return launch_aborted(
        step="review",
        ref=ref,
        attempt_id=record.attempt_id or attempt_id,
        role=REVIEW_ROLE,
        reason=scrub_host_output(str(exc)),
    )


def reviewer_pending_liveness(
    runtime: Any,
    task: dict[str, Any],
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    record: DispatcherRecord,
    intent: dict[str, Any],
    step: str,
) -> dict[str, Any] | None:
    """Settle a reviewer launch whose production handoff is pending; None to go on with recovery.

    `resolve_launch_intent` asks this before heartbeat grace, backoff, a pending receipt or adoption can
    answer in its place. In order:

    1. A verdict this round's reviewer posted confirms the delivery, over any stale pending stage.
    2. The provider cursor of the reviewer's own HeadRun is read on the shared handoff rule. The episode
       lives on the delivery record, so a restart neither resets nor repeats its schedule. An unavailable
       source counts as no progress; one that names another run is unprovable.
    3. Exhausted progress or an unprovable source ends in a confirmed stop and a relaunch. It spends no
       delivery attempt and replays nothing of the handoff.
    """
    delivery = undelivered_launch_delivery(intent)
    if not delivery or not delivery.get("handoff"):
        return None
    ref = task["ref"]
    written = durable_view(record)
    now = time.time()
    if _last_marker(task, record.review_baseline, {"review:green", "review:red"}):
        record.launch_intent = {
            **intent,
            "delivery": {
                **delivery,
                "state": "confirmed",
                "next_at": 0.0,
                "confirmed_at": now,
                "confirmed_by": "verdict",
            },
        }
        records[ref] = record
        runtime.save_records(payload, records)
        return None
    stored = delivery.get(LAUNCH_LIVENESS_KEY)
    episode = (
        WorkerContinuationLiveness.from_json(stored)
        if isinstance(stored, dict)
        else WorkerContinuationLiveness.begin(record.review_head_run)
    )
    unproven = UnprovenSchedule.from_json(delivery.get(LAUNCH_UNPROVEN_KEY))
    seen = observe_pending_handoff(
        episode,
        provider_evidence(runtime, task, record, "review"),
        now=now,
        head_run=record.review_head_run,
        unproven=unproven,
    )
    record.launch_intent = {
        **intent,
        "delivery": {
            **delivery,
            LAUNCH_LIVENESS_KEY: episode.to_json(),
            LAUNCH_UNPROVEN_KEY: unproven.to_json(),
        },
    }
    exhausted = no_progress_exhausted(episode, unproven)
    if seen.verdict == PENDING_UNPROVABLE or exhausted:
        why = (
            f"its provider made no progress in {max(episode.busy_attempts, unproven.attempts)} scheduled looks"
            if exhausted
            else f"its provider source cannot be trusted for this run ({episode.reason or seen.observation})"
        )
        return stop_undeliverable_launch(
            runtime,
            payload,
            records,
            ref,
            record,
            launch_intent(record),
            REVIEW_ROLE,
            step,
            readiness=str(delivery.get("state") or ""),
            attempts=int(delivery.get("attempts") or 0),
            reason=(
                f"the reviewer's handoff stayed pending and {why}; it has been stopped and the "
                "launch is made again"
            ),
        )
    if durable_view(record) != written:
        records[ref] = record
        runtime.save_records(payload, records)
    return None


def retry_busy_reviewer_launch_delivery(
    runtime: Any,
    task: dict[str, Any],
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    record: DispatcherRecord,
    intent: dict[str, Any],
    step: str,
) -> dict[str, Any] | None:
    """Retry an unaccepted reviewer document nudge over its exact live launch, before adoption.

    Whatever kept the document out (busy, dialog, starting, left in the composer), the same pointer goes to
    the same run; nothing is rebuilt. A heartbeat proves only the pane: until the nudge is confirmed the
    worker is not frozen, routing not recorded and the intent not cleared. None once confirmed or when
    launch recovery owns the head.
    """
    delivery = undelivered_launch_delivery(intent)
    if not delivery:
        return None
    if int(delivery.get("attempts") or 0) >= LAUNCH_DELIVERY_MAX_ATTEMPTS:
        # Past the ceiling launch recovery refuses the adoption and replaces the reviewer.
        return None
    ref = task["ref"]
    now = time.time()
    next_at = float(delivery.get("next_at") or 0.0)
    if next_at and now < next_at:
        state = str(delivery.get("state") or "")
        return {
            "status": "degraded",
            "step": step,
            "pilot_ref": ref,
            "attempt_id": record.attempt_id,
            # A working pane and one that never accepted the document are different facts.
            "action": ("review-launch-busy" if state == READINESS_BUSY else "review-launch-undelivered"),
            "head": str(intent.get("head") or record.review_head),
            "readiness": state,
            "attempts": int(delivery.get("attempts") or 0),
            "reason": (
                "the reviewer document nudge is still deferred while its exact pane is "
                f"{pane_state_label(state)}; retry is due in {max(0, int(next_at - now))}s"
            ),
        }
    bind_ingress = getattr(runtime, "bind_codex_provider_ingress", None)
    if callable(bind_ingress):
        bind_ingress(record, records, payload, role=REVIEW_ROLE, reference=ref)
    try:
        retried = runtime.host.nudge_review_delivery(task, record, intent)
    except Exception as exc:  # noqa: BLE001 — evidence is the delivery boundary's contract
        evidence = getattr(exc, "evidence", None)
        if hasattr(evidence, "to_json"):
            evidence = evidence.to_json()
        if not isinstance(evidence, dict):
            evidence = {}
        stage = handoff_pending_stage(exc)
        if stage:
            # An unchanged handoff costs no write. The host raises a pending nudge only behind its
            # writer fence.
            if defer_pending_launch_delivery(record, evidence, worker_fenced=True):
                records[ref] = record
                runtime.save_records(payload, records)
            return _review_handoff_pending(record, ref, record.attempt_id, step, stage, exc)
        _record_review_delivery_failure(record, exc)
        state = delivery_readiness_state(exc)
        if state == READINESS_BUSY:
            delay = defer_busy_launch_delivery(record, evidence, now=now)
            records[ref] = record
            runtime.save_records(payload, records)
            attempts = int(busy_launch_delivery(record.launch_intent).get("attempts") or 0)
            return {
                "status": "degraded",
                "step": step,
                "pilot_ref": ref,
                "attempt_id": record.attempt_id,
                "action": "review-launch-busy",
                "head": str(intent.get("head") or record.review_head),
                "attempts": attempts,
                "reason": (
                    "the reviewer pane remained busy before its document nudge was sent; its "
                    f"exact launch intent is retained and retry {attempts} waits {delay}s"
                ),
            }
        # An unavailable, malformed or stale probe is not busy. The typed evidence stays on the intent for
        # launch recovery, and the attempt is counted and backed off, so an unreachable pane is bounded.
        defer_launch_delivery(record, evidence, state=state or READINESS_BLOCKED, now=now)
        records[ref] = record
        runtime.save_records(payload, records)
        return {
            "status": "degraded",
            "step": step,
            "pilot_ref": ref,
            "attempt_id": record.attempt_id,
            "action": "review-launch-delivery-unavailable",
            "head": str(intent.get("head") or record.review_head),
            "readiness": state,
            "reason": "the retained reviewer launch could not be nudged; its typed delivery "
            "evidence is retained for normal launch recovery",
        }
    if not isinstance(retried, dict):
        raise HostError("reviewer delivery retry returned no durable result")
    evidence = retried.get("delivery_evidence")
    head_run = retried.get("head_run")
    # A started turn with the document still in the composer is a determinate refusal, neither a receipt
    # nor a busy pane.
    if (
        isinstance(evidence, dict)
        and bool(evidence.get("turn_confirmed"))
        and bool(evidence.get("payload_left_in_composer"))
    ):
        record.review_delivery_evidence = dict(evidence)
        delay = defer_launch_delivery(record, evidence, state=DELIVERY_RECEIPT_REFUSED, now=now)
        records[ref] = record
        runtime.save_records(payload, records)
        attempts = int(undelivered_launch_delivery(record.launch_intent).get("attempts") or 0)
        return {
            "status": "degraded",
            "step": step,
            "pilot_ref": ref,
            "attempt_id": record.attempt_id,
            "action": "review-launch-undelivered",
            "head": str(intent.get("head") or record.review_head),
            "attempts": attempts,
            "reason": (
                "the reviewer transport observed a turn but the document remained in the "
                f"composer; its exact launch intent is retained and retry waits {delay}s"
            ),
        }
    if not isinstance(evidence, dict) or not bool(evidence.get("turn_confirmed")):
        raise HostError("reviewer delivery retry returned without confirmation evidence")
    if not isinstance(head_run, dict) or not head_run.get("run_id"):
        raise HostError("reviewer delivery retry returned without the launched head run")
    if evidence:
        record.review_delivery_evidence = dict(evidence)
    # The accepted delivery and its exact run are durable before the reviewer is adopted.
    confirmed = {
        **delivery,
        "state": "confirmed",
        "next_at": 0.0,
        "confirmed_at": now,
        "evidence": dict(evidence),
    }
    confirm_launch_intent(
        runtime,
        payload,
        records,
        ref,
        record,
        handle=str(retried.get("handle") or intent.get("handle") or ""),
        leaf=str(retried.get("leaf") or intent.get("leaf") or ""),
        head_run=dict(head_run),
        delivery=confirmed,
    )
    return None


def _review_handoff_pending(
    record: DispatcherRecord, ref: str, attempt_id: str, step: str, stage: str, exc: Exception
) -> dict[str, Any]:
    """The outcome of a reviewer launch whose production handoff continues next tick."""
    return {
        "status": "ok",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": record.attempt_id or attempt_id,
        "action": "review-launch-handoff-pending",
        "head": record.review_head,
        "handoff_stage": stage,
        "reason": scrub_host_output(str(exc)),
    }


def _record_review_delivery_failure(record: DispatcherRecord, exc: Exception) -> None:
    """Keep a reviewer prompt that did not land as durable card telemetry.

    Only a failure with delivery evidence counts; a pane that would not open is a bring-up failure. The
    count is never reset by a later reviewer, so a card cannot claim that every prompt landed.
    """
    evidence = getattr(exc, "evidence", None)
    if hasattr(evidence, "to_json"):
        evidence = evidence.to_json()
    if not isinstance(evidence, dict) or not evidence:
        return
    if handoff_pending_stage(evidence):
        # A handoff still in progress is no refused prompt; its intent carries it.
        return
    record.review_delivery_evidence = dict(evidence)
    typed = record.review_delivery_evidence.evidence
    # A turn that was confirmed stays a success when a later launch step aborts.
    if typed is not None and not typed.turn_confirmed and delivery_readiness_state(typed) != READINESS_BUSY:
        record.review_delivery_failures += 1


def _escalate_stuck_review_launch(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    attempt_id: str,
) -> None:
    """Leave one operator note per stuck episode once a reviewer launch has aborted past the ceiling.

    The abort keeps the record, so nothing else on the card would show the loop.
    """
    ceiling = _review_launch_abort_stuck_ticks()
    if record.review_launch_aborts < ceiling:
        return
    ref = task["ref"]
    # The body is stable across ticks because the request id is.
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=(
            f"⚠️ Reviewer launch has aborted for at least {ceiling} ticks running and is not "
            "recovering on its own: the reviewer pane came up and the bring-up could not be "
            "finished over it, so the card is stuck before review. An operator should look, and "
            "the dispatcher tick's own reason field carries what each attempt failed on."
        ),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            "review-launch-stuck",
            ref,
            _wait_cycle_token(record),
        ),
    )


def _walk_review_provider_hold(
    runtime: Any,
    task: dict[str, Any],
    records: dict[str, DispatcherRecord],
    record: DispatcherRecord,
    attempt_id: str,
    *,
    payload: dict[str, Any],
) -> dict[str, Any] | None:
    """Resolve a reviewer held for a provider: None releases the hold onto a launchable head.

    While no head of the reviewer's chain can run the card stays in Validate and nothing is counted.
    """
    from ummanu.dispatch.provider_failure import review_hold_choice

    ref = task["ref"]
    choice = review_hold_choice(runtime, task, record)
    if choice is None:
        record.state = "review_starting"
        records[ref] = record
        runtime.save_records(payload, records)
        return {
            "status": "degraded",
            "step": "review",
            "pilot_ref": ref,
            "attempt_id": record.attempt_id or attempt_id,
            "action": "review-provider-unavailable",
            "head": record.review_head,
            "reason": record.review_provider_hold,
        }
    held = record.review_provider_hold
    record.review_head = choice.head
    record.preferred_review_head = choice.preferred if choice.substituted else ""
    record.review_provider_hold = ""
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=(
            f"Provider recovered (reviewer): {choice.head} can be launched ({choice.reason}), so the "
            f"reviewer held since `{held}` is launched on it now."
        ),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            "review-provider-hold-released",
            ref,
            f"{choice.head}-{int(time.time())}",
        ),
    )
    return None


def _review_chain_switch(
    runtime: Any, task: dict[str, Any], record: DispatcherRecord, attempt_id: str, readiness: Any
) -> Any:
    """Move the reviewer onto the head its role's chain resolves to; returns the readiness to launch on.

    The walk starts from the preferred head, so a fallback reviewer returns to the primary once that is
    launchable. With nothing launchable the record stays and the reason names every refused resource.
    """
    from ummanu.dispatch.provider_failure import resolve_role_chain, same_family_review_note

    ref = task["ref"]
    try:
        choice = resolve_role_chain(runtime, task, kind="review")
    except HostError:
        return readiness
    if not choice.resolved:
        return replace(readiness, reason=choice.reason) if len(choice.rejected) > 1 else readiness
    if choice.head == record.review_head:
        return choice.readiness
    previous = record.review_head
    record.review_head = choice.head
    record.preferred_review_head = choice.preferred if choice.substituted else ""
    previous_run = record.review_head_run.get("run_id") or "initial"
    request_id = _attempt_request_id(
        record.attempt_id or attempt_id,
        "review-head-chain",
        ref,
        f"{previous_run}-{previous}-to-{choice.head}-{record.review_baseline}",
    )
    # A replay can see another probe result. Keep the reason recorded before the launch.
    if runtime.audit.committed_event(request_id) is None:
        runtime.writer.comment(
            role="dispatcher",
            actor=runtime.owner,
            reference=ref,
            body=(
                f"Reviewer head: {choice.head} instead of {previous} ({choice.reason})."
                + (same_family_review_note(runtime, record, choice.head) if choice.substituted else "")
            ),
            request_id=request_id,
        )
    return choice.readiness


def start_review(
    runtime: Any,
    task: dict[str, Any],
    records: dict[str, DispatcherRecord],
    record: DispatcherRecord,
    attempt_id: str,
    *,
    action: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    ref = task["ref"]
    close_unreviewable_round(record)
    if record.review_provider_hold:
        held = _walk_review_provider_hold(runtime, task, records, record, attempt_id, payload=payload)
        if held is not None:
            return held
    try:
        readiness = runtime.head_readiness(record.review_head)
    except HostError as exc:
        if record.gate_state != "green":
            raise
        record.state = "review_starting"
        return review_infrastructure_failure(
            runtime,
            task,
            records,
            record,
            attempt_id,
            payload=payload,
            reason=scrub_host_output(str(exc)),
            outcome_reason="review resource check failed",
            exc=exc,
        )
    if not readiness.launch_allowed or record.preferred_review_head:
        # A red resource walks the role's chain, and a substituted reviewer returns to the primary once
        # that is green. Decided per launch, never mid-run.
        readiness = _review_chain_switch(runtime, task, record, attempt_id, readiness)
    if not readiness.launch_allowed:
        record.state = "review_starting"
        if record.gate_state == "green":
            return review_infrastructure_failure(
                runtime,
                task,
                records,
                record,
                attempt_id,
                payload=payload,
                reason=readiness.reason,
                outcome_reason="review resource unavailable",
            )
        return {
            "status": "skipped",
            "step": "head-preflight",
            "action": "review-resource-not-ready",
            "pilot_ref": ref,
            "head": record.review_head,
            "readiness": readiness.to_json(),
            "reason": readiness.reason,
        }
    # The intent is durable before the pane opens, so a crash cannot lead to a second reviewer.
    intent_kwargs: dict[str, Any] = {}
    prompt_document_path = getattr(runtime.host, "_prompt_document_path", None)
    if callable(prompt_document_path):
        # The review packet lives outside the checkout; the intent must carry that same pointer.
        intent_kwargs["document"] = str(prompt_document_path(REVIEW_ROLE, ref, record.review_baseline))
    failure = write_launch_intent(
        runtime,
        payload,
        records,
        ref,
        record,
        role=REVIEW_ROLE,
        action=action,
        head=record.review_head,
        workspace=record.workspace,
        task=task,
        **intent_kwargs,
    )
    if failure is not None:
        if failure.startswith("codex-fanout-policy:"):
            unconfirmed = stop_card_heads(runtime, record, ref, step="review", attempt_id=attempt_id)
            if unconfirmed is not None:
                return unconfirmed
            attempt_accounting.terminal_effect(
                runtime,
                task,
                record,
                target=CardState.BLOCKED,
                reason=f"Codex provider fan-out policy refused reviewer preflight: {failure}",
                request_id=_attempt_request_id(
                    record.attempt_id or attempt_id, "codex-fanout-review-blocked", ref
                ),
                terminal_state="blocked",
                disposition="blocked",
                blocked_reason="provider",
            )
            records.pop(ref, None)
            runtime.save_records(payload, records)
            return {
                "status": "blocked",
                "step": "review",
                "pilot_ref": ref,
                "policy_evidence": {"kind": "codex_provider_fanout", "state": "unknown"},
                "reason": failure,
            }
        record.state = "review_starting"
        if record.gate_state == "green":
            return review_infrastructure_failure(
                runtime,
                task,
                records,
                record,
                attempt_id,
                payload=payload,
                reason=failure,
                outcome_reason="review launch intent unavailable",
            )
        return launch_intent_unwritable(
            step="review",
            ref=ref,
            attempt_id=record.attempt_id or attempt_id,
            role=REVIEW_ROLE,
            reason=failure,
        )
    # The durable intent owns the exact pre-pane HeadRun and provider binding.
    bind_ingress = getattr(runtime, "bind_codex_provider_ingress", None)
    if callable(bind_ingress):
        bind_ingress(record, records, payload, role=REVIEW_ROLE, reference=ref)
    try:
        launch = runtime.host.start_review(task, record)
    except Exception as exc:  # noqa: BLE001 — classify every host launch refusal
        if isinstance(exc, OwnershipChanged):
            return {"status": "skipped", "step": "review", "pilot_ref": ref, "reason": str(exc)}
        # Persist prompt evidence once; a failure without a prompt carries none.
        _record_review_delivery_failure(record, exc)
        if isinstance(exc, HeadLaunchAborted):
            return _reviewer_launch_aborted(
                runtime, task, records, ref, record, attempt_id, exc, payload=payload
            )
        if launch_left_a_head(record):
            # A live exact heartbeat preserves the intent for adoption or a fenced stop.
            mark_launch_aborted(
                runtime,
                payload,
                records,
                ref,
                record,
                HeadLaunchAborted(str(exc), workspace=record.workspace),
            )
            record.state = "review_starting"
            return launch_aborted(
                step="review",
                ref=ref,
                attempt_id=record.attempt_id or attempt_id,
                role=REVIEW_ROLE,
                reason=scrub_host_output(str(exc)),
            )
        clear_launch_intent(record)
        if record.gate_state == "green":
            # Reviewer failures that left no head share one infrastructure transition and counter.
            return review_infrastructure_failure(
                runtime,
                task,
                records,
                record,
                attempt_id,
                payload=payload,
                reason=scrub_host_output(str(exc)),
                outcome_reason="host review failed",
                exc=exc,
            )
        unconfirmed = stop_card_heads(runtime, record, ref, step="review", attempt_id=attempt_id)
        if unconfirmed is not None:
            return unconfirmed
        # No green candidate to hold.
        failure = classify_bring_up_failure(
            exc,
            record,
            REVIEW_ROLE,
            stage=STAGE_REVIEW,
            attempt_id=record.attempt_id or attempt_id,
        )
        blocked_reason = bring_up_blocked_reason("review bring-up failed", exc, failure=failure)
        attempt_accounting.terminal_effect(
            runtime,
            task,
            record,
            target=CardState.BLOCKED,
            reason=blocked_reason,
            request_id=_attempt_request_id(
                record.attempt_id or attempt_id,
                bring_up_blocked_action("review-blocked", failure),
                ref,
                _wait_cycle_token(record),
            ),
            terminal_state="blocked",
            disposition="blocked",
            blocked_reason=bring_up_terminal_reason(failure),
        )
        records.pop(ref, None)
        return {
            "status": "blocked",
            "step": "review",
            "pilot_ref": ref,
            "reason": "host review failed",
            **failure.outcome_fields(blocked_reason),
        }
    # Pane, launch snapshot and HeadRun are durable together before the record adopts them.
    confirm_launch_intent(
        runtime,
        payload,
        records,
        ref,
        record,
        handle=launch.handle,
        leaf=launch.leaf,
        run=launch.run,
        head_run=dict(launch.head_run),
    )
    record.review_handle = launch.handle
    record.review_leaf = launch.leaf
    record.review_commit = launch.commit
    if launch.delivery_evidence:
        # Recovery then sees the actual receipt instead of assuming the pane received the review.
        record.review_delivery_evidence = dict(launch.delivery_evidence)
    # Routing is recorded before the intent is spent: a journal that refuses here leaves the reviewer
    # adoptable, and the adoption writes the routing event.
    runtime.record_review_routing(task, record, launch.run)
    clear_launch_intent(record)
    record.review_started_at = record.review_progress_at = time.time()
    # The reviewer took the checkout, so the abort ceiling and the infrastructure hold start afresh.
    record.review_launch_aborts = 0
    record.review_infra_failures = 0
    record.review_infra_error = ""
    # A retained worker is suspended and keeps its pane and heartbeat for a red verdict to continue.
    # Without retention it was shut down, so the record must stop naming its pane.
    if not record.worker_continuation.retained:
        forget_role_head(record, WORKER_ROLE)
    record.state = "reviewing"
    outcome = {
        "status": "ok",
        "step": "review",
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": action,
    }
    if launch.fallback_reason:
        outcome["reviewer_fallback_reason"] = launch.fallback_reason
    return outcome
