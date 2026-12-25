"""The mechanical gate's effect on a card: green, red, pending, unanswered and infrastructure outcomes.

Terminal blocking belongs to dispatch.release_lifecycle, head vitality to dispatch.wait_vitality.
"""

from __future__ import annotations

import json
import time
from typing import Any

from ummanu.board.models import CardState
from ummanu.dispatch import attempt_accounting, gate_attestation, release_lifecycle
from ummanu.dispatch.gate import (
    GATE_INFRASTRUCTURE_RERUN_MAX_ATTEMPTS,
    GATE_PENDING_STALL_SECONDS,
    GATE_TRANSPORT_MAX_ATTEMPTS,
    LOCAL_GATE_DEFERRED,
    GateResult,
    reset_infrastructure_reruns as _reset_infrastructure_reruns,
    validation_ci as _validation_ci,
)
from ummanu.dispatch.gate_receipt import AcceptedGreenGate, InvalidAttestation, ReviewOutcome
from ummanu.dispatch.gate_types import GATE_RATE_LIMIT_CEILING_SECONDS, _fingerprint as _gate_fingerprint
from ummanu.dispatch.github_ci import rate_limited
from ummanu.dispatch.head_vitality import status_has_vitality_observation
from ummanu.dispatch.head_vitality_episode import VitalityVerdict
from ummanu.dispatch.helpers import _gate_red_repeat_count, scrub_host_output
from ummanu.dispatch.launch import stop_card_heads
from ummanu.dispatch.state import (
    DispatcherRecord,
    PersistedGateReceipt,
    attempt_request_id as _attempt_request_id,
)
from ummanu.dispatch.types import (
    STOPPED_BY_REPLACEMENT,
    GateTransportError,
    HostError,
    ProjectGitAccessError,
)
from ummanu.dispatch.wait_vitality import (
    execute_recovery_intent as _execute_recovery_intent,
    recovery_policy_outcome as _recovery_policy_outcome,
    reduce_and_store_vitality_episode as _reduce_and_store_vitality_episode,
)
from ummanu.dispatch.worker_continuation import begin_red_transition as _begin_red_transition
from ummanu.kernel.errors import TaskError


def current_green_gate(runtime: Any, task: dict[str, Any], record: DispatcherRecord) -> AcceptedGreenGate:
    """Accept the saved gate only under the current checkout and declared gate policy."""
    if record.gate_state != "green":
        return AcceptedGreenGate(InvalidAttestation("no green gate is recorded"))
    return AcceptedGreenGate.accept(
        record.gate_attestation.to_json(),
        current_sha=runtime.host.head_commit(record),
        reviewed_sha=record.review_commit,
        gate_mode=_validation_ci(runtime.host, task),
        noop=runtime.host.mode == "noop",
    )


def run_gate(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
) -> dict[str, Any] | None:
    """Run the mechanical gate before the reviewer.

    None means green: the same tick falls through to review. Any other answer is the tick's outcome.
    """
    ref = task["ref"]
    if record.worker_continuation.validation_move_pending:
        # The move committed but the checkpoint did not; close it before a red gate acts.
        record.worker_continuation.confirm_validation_move()
        records[ref] = record
        runtime.save_records(payload, records)
    try:
        result = runtime.host.gate_check(task, record)
    except GateTransportError as exc:
        return gate_unanswered(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            exc,
            step="gate",
            action="gate-transport-blocked",
        )
    except HostError as exc:
        unconfirmed = stop_card_heads(runtime, record, ref, step="gate", attempt_id=attempt_id)
        if unconfirmed is not None:
            return unconfirmed
        attempt_accounting.terminal_effect(
            runtime,
            task,
            record,
            target=CardState.BLOCKED,
            reason=f"validation gate failed: {scrub_host_output(str(exc))}",
            request_id=_attempt_request_id(record.attempt_id or attempt_id, "gate-blocked", ref),
            terminal_state="blocked",
            disposition="blocked",
            blocked_reason="gate",
        )
        records.pop(ref, None)
        runtime.save_records(payload, records)
        outcome: dict[str, Any] = {
            "status": "blocked",
            "step": "gate",
            "pilot_ref": ref,
            "reason": "validation gate failed",
        }
        if isinstance(exc, ProjectGitAccessError):
            # A refused credential is its own determinate class, never the transport retry.
            outcome["git_access_refusal"] = {"project": exc.project, "code": exc.code}
        return outcome
    gate_answered(runtime, ref, record, records, payload)
    release_lifecycle.comment_pr_text_failure(runtime, task, record, result, attempt_id)
    if result.status == "green":
        return accept_green_gate(
            runtime, task, record, records, payload, attempt_id, result, stage="initial", review_outcome=None
        )
    if result.status == "pending":
        return gate_pending(runtime, task, record, records, payload, attempt_id, result)
    return gate_red_to_worker(runtime, task, record, records, payload, attempt_id, result, phase="gate")


def accept_green_gate(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    result: GateResult,
    *,
    stage: str,
    review_outcome: ReviewOutcome | None,
    e2e_reconciliation: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Validate and persist every green gate through one exact-SHA policy boundary; None once accepted.

    `review_outcome` is the caller's fresh post-review outcome, `unchanged`, and None before review.
    `e2e_reconciliation` is the base-only move that carries a green e2e run to this SHA, for the attestation.
    """
    ref = task["ref"]
    accepted = AcceptedGreenGate.accept(
        result.attestation,
        current_sha=runtime.host.head_commit(record),
        reviewed_sha=review_outcome.reviewed_sha if review_outcome is not None else "",
        gate_mode=_validation_ci(runtime.host, task),
        noop=getattr(runtime.host, "mode", "real") == "noop",
    )
    if not accepted.policy_valid:
        if stage == "initial":
            return _block_missing_gate_receipt(runtime, task, record, records, payload, attempt_id)
        step = "assessment" if stage == "release" else "review"
        return release_lifecycle.block_merge_path(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            blocked_reason="gate",
            action=f"{stage}-gate-receipt-blocked",
            reason=f"{stage} gate reported green without a valid exact-SHA receipt",
            step=step,
            outcome=f"{stage} gate receipt unavailable",
        )
    record.gate_state = "green"
    record.gate_pending_since = 0.0
    _reset_infrastructure_reruns(record)
    record.gate_attestation = PersistedGateReceipt(accepted.receipt)
    records[ref] = record
    runtime.save_records(payload, records)
    if accepted.receipt is not None and stage in {"assessment", "release"}:
        context = gate_attestation.delivery_context(
            record,
            ref=ref,
            owner=runtime.owner,
            attempt_id=attempt_id,
            stage=stage,
            e2e_reconciliation=e2e_reconciliation,
        )
        try:
            identity, effect = gate_attestation.select_effect(runtime, record, accepted.receipt, context)
            record.gate_attestation_effects[identity] = effect
            # Persisted before the comment, legacy adoption included: a crash after the commit can only
            # replay these bytes.
            runtime.save_records(payload, records)
            try:
                runtime.writer.comment(
                    role="dispatcher",
                    actor=runtime.owner,
                    reference=ref,
                    body=effect["body"],
                    request_id=effect["request_id"],
                )
            except TaskError as exc:
                committed = gate_attestation.read_committed(runtime, effect["request_id"])
                raise gate_attestation.AttestationRefusal(
                    effect["request_id"],
                    f"strict attestation writer refused ({exc.code}); inspect request ownership and supported audit recovery",
                    committed,
                ) from None
        except gate_attestation.AttestationRefusal as exc:
            return _attestation_failed(runtime, record, records, payload, attempt_id, ref, stage, exc)
        if record.gate_attestation_failure:
            record.gate_attestation_failure = {}
            runtime.save_records(payload, records)
    return None


def _attestation_failed(
    runtime: Any,
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    ref: str,
    stage: str,
    refusal: gate_attestation.AttestationRefusal,
) -> dict[str, Any]:
    """Persist an attestation refusal and escalate once, keeping heads and board as they are.

    Identical refusals up to the limit earn one idempotent operator comment. A payload conflict authorizes
    no blocked move, stop, resume or replacement.
    """
    detail = {
        "ref": ref,
        "stage": f"gate-attestation-{stage}",
        "request_id": refusal.request_id,
        "committed": refusal.committed,
        "operator_action": refusal.reason,
    }
    token = gate_attestation.digest(json.dumps(detail, sort_keys=True))
    old = record.gate_attestation_failure
    count = min(
        gate_attestation.ATTESTATION_FAILURE_LIMIT,
        int(old.get("count", 0)) + 1 if old.get("identity") == token else 1,
    )
    record.gate_attestation_failure = {"identity": token, "count": count, **detail}
    records[ref] = record
    runtime.save_records(payload, records)
    escalated = count >= gate_attestation.ATTESTATION_FAILURE_LIMIT
    message = (
        f"ref {ref}; stage {detail['stage']}; request {refusal.request_id}; "
        f"committed kind {refusal.committed['kind']}; ref {refusal.committed['ref']}; "
        f"event {refusal.committed['event_id']}. Operator action: {refusal.reason}"
    )
    if escalated:
        runtime.writer.comment(
            role="dispatcher",
            actor=runtime.owner,
            reference=ref,
            body=(
                f"Attestation delivery stalled after {gate_attestation.ATTESTATION_FAILURE_LIMIT} "
                f"identical refusals: {message}. "
                "The card and retained heads await supported recovery."
            ),
            request_id=_attempt_request_id(
                record.attempt_id or attempt_id, "gate-attestation-stuck", ref, token
            ),
        )
    return {
        "status": "degraded",
        "step": "assessment" if stage == "release" else "review",
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": "gate-attestation-stalled" if escalated else "gate-attestation-refused",
        "reason": message,
        "attestation_failure": record.gate_attestation_failure,
    }


def _block_missing_gate_receipt(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
) -> dict[str, Any]:
    """Block a local or github gate that turned green without a valid exact-SHA receipt.

    Unlike `ci: none`, these modes promised a check, so a missing receipt fails closed.
    """
    ref = task["ref"]
    unconfirmed = stop_card_heads(runtime, record, ref, step="gate", attempt_id=attempt_id)
    if unconfirmed is not None:
        return unconfirmed
    attempt_accounting.terminal_effect(
        runtime,
        task,
        record,
        target=CardState.BLOCKED,
        reason=(
            "validation gate reported green but did not provide a valid exact-SHA receipt "
            "(SHA, base SHA and terminal checks); blocked rather than treating it as attested"
        ),
        request_id=_attempt_request_id(record.attempt_id or attempt_id, "gate-receipt-blocked", ref),
        terminal_state="blocked",
        disposition="blocked",
        blocked_reason="gate",
    )
    records.pop(ref, None)
    runtime.save_records(payload, records)
    return {"status": "blocked", "step": "gate", "pilot_ref": ref, "reason": "gate receipt unavailable"}


def gate_red_to_worker(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    result: GateResult,
    *,
    phase: str,
) -> dict[str, Any]:
    """Return a red gate's card to the worker, unless its cause is topology or infrastructure.

    `phase` tells the pre-review gate from the pre-merge re-check in the request id and the outcome.
    """
    ref = task["ref"]
    if result.failure_class == "topology":
        # No check could run and no rework changes that: the PR's base or the project's triggers are
        # wrong, so a human gets the card with the cause named.
        return release_lifecycle.block_merge_path(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            blocked_reason="gate",
            action=f"{phase}-gate-topology-blocked",
            reason=(
                "the mechanical validation gate cannot produce this project's required CI for "
                f"this card: {scrub_host_output(result.summary)}. No check ran and no rework "
                "changes that; the card's integration base or the project's workflow triggers "
                "have to be repaired."
            ),
            step="gate",
            outcome="gate ci topology",
        )
    if result.failure_class == "infrastructure":
        return retry_infrastructure_gate(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            result,
            phase=phase,
        )
    record.rejected_sha = runtime.host.head_commit(record)
    # `publication` is kept apart from `substantive`: the candidate was never offered to CI.
    record.rejected_failure_class = "publication" if result.failure_class == "publication" else "substantive"
    record.rejected_failure_reason = result.failure_reason
    record.rejected_gate_evidence = [dict(entry) for entry in result.suite_evidence]
    record.rejected_done_reports = 0
    detail = scrub_host_output(result.summary)
    log = scrub_host_output(result.log).strip()
    # Without a fingerprint of its own (the review-freeze drift check) the result still needs a
    # SHA-independent identity for repeat detection.
    fingerprint = result.fingerprint or _gate_fingerprint("fallback", log or detail)
    repeat = _gate_red_repeat_count(task, fingerprint)
    prefix = f"Repeat return (round {repeat + 1}, the reason has not changed). " if repeat else ""
    if result.failure_class == "publication":
        # Nothing was validated, so the card must not read as a red CI run that a rerun could fix.
        body = (
            f"{prefix}The mechanical validation gate never reached CI: the candidate branch "
            f"could not be published — {detail}. No check ran. The card is back in In progress; "
            "the branch has to be reconciled before another report can publish it."
        )
    else:
        body = (
            f"{prefix}The mechanical validation gate is red: {detail}. The card is back in "
            f"In progress for rework."
        )
    if log:
        label = "Failed suite evidence" if result.suite_evidence else "Tail"
        body += f"\n{label}:\n```\n{log}\n```"
    body += f"\n<!-- gate-fingerprint: {fingerprint} -->"
    if result.suite_evidence:
        # Where the evidence came from, so a later reader can fetch the same artifacts.
        reference = json.dumps(result.suite_evidence, separators=(",", ":"))
        body += f"\n<!-- gate-suite-evidence: {reference} -->"
    # The reviewer must be gone before a retained worker resumes; the worker stays suspended until the
    # continuation is delivered or falls back to a replacement.
    unconfirmed = runtime._end_review_pane_confirmed(
        record,
        records,
        payload,
        ref,
        step="gate",
        attempt_id=attempt_id,
        initiator=STOPPED_BY_REPLACEMENT,
    )
    if unconfirmed is not None:
        return unconfirmed
    # The round has no reviewer verdict, so the outcome names the gate.
    return _begin_red_transition(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        phase=phase,
        move_reason=body,
        verdict_outcome=f"{phase}_red",
    )


def retry_infrastructure_gate(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    result: GateResult,
    *,
    phase: str,
) -> dict[str, Any]:
    """Rerun an enumerated CI-service outage without opening a worker rework round.

    The card keeps its column: a move to In progress would open a round with no code action and charge the
    sprint. A local gate reruns by running again on a later tick.
    """
    ref = task["ref"]
    sha = runtime.host.head_commit(record)
    local = _validation_ci(runtime.host, task) == "local"
    if record.gate_infrastructure_reruns_sha != sha:
        _reset_infrastructure_reruns(record)
        record.gate_infrastructure_reruns_sha = sha
    spent = record.gate_infrastructure_reruns
    if spent >= GATE_INFRASTRUCTURE_RERUN_MAX_ATTEMPTS:
        return _block_infrastructure_reruns_exhausted(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            result,
            phase=phase,
            local=local,
        )
    try:
        if not local:
            runtime.host.rerun_failed_ci(task, record, result)
    except GateTransportError as exc:
        retry = _gate_rerun_transport_retry(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            exc,
            step=phase,
        )
        if retry is not None:
            return retry
        exhausted = GateTransportError(
            "failed Actions rerun stayed unreachable for "
            f"{record.gate_rerun_transport_failures} consecutive attempts: "
            f"{record.gate_rerun_transport_error}"
        )
        return _block_infrastructure_rerun_unavailable(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            result,
            exhausted,
            phase=phase,
        )
    except HostError as exc:
        return _block_infrastructure_rerun_unavailable(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            result,
            exc,
            phase=phase,
        )
    record.rejected_sha = sha
    record.rejected_failure_class = "infrastructure"
    record.rejected_failure_reason = result.failure_reason
    record.rejected_gate_evidence = []
    # `rejected_done_reports` is kept: it guards against a later duplicate of an accepted stale report
    # even when the rerun is red again. Fresh reports and substantive reds reset it.
    record.gate_infrastructure_reruns += 1
    record.gate_infrastructure_rerun_run_id = result.failed_run_id
    record.gate_infrastructure_rerun_reason = result.failure_reason
    record.gate_rerun_transport_failures = 0
    record.gate_rerun_transport_error = ""
    record.gate_pending_since = time.time()
    detail = scrub_host_output(result.summary)
    log = scrub_host_output(result.log).strip()
    fingerprint = result.fingerprint or _gate_fingerprint("infrastructure", log or detail)
    if local:
        rerun = f"The local gate runs again on a later tick ({record.gate_infrastructure_reruns}/"
    else:
        rerun = f"Actions run {result.failed_run_id or 'unavailable'} was rerun ({record.gate_infrastructure_reruns}/"
    body = (
        "The mechanical validation gate is red from an infrastructure failure "
        f"({result.failure_reason or 'enumerated CI-service signature'}): {detail}. "
        f"{rerun}{GATE_INFRASTRUCTURE_RERUN_MAX_ATTEMPTS}) and the exact SHA keeps its column until its "
        "new terminal result; no worker rework round or red_ci budget event was opened."
    )
    if log:
        label = "Failed suite evidence" if result.suite_evidence else "Tail"
        body += f"\n{label}:\n```\n{log}\n```"
    body += f"\n<!-- gate-fingerprint: {fingerprint} -->"
    if result.suite_evidence:
        # Where the evidence came from, so a later reader can fetch the same artifacts.
        reference = json.dumps(result.suite_evidence, separators=(",", ":"))
        body += f"\n<!-- gate-suite-evidence: {reference} -->"
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=body,
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            "gate-infrastructure-rerun",
            ref,
            f"{sha}:{record.gate_infrastructure_reruns}:{fingerprint}",
        ),
    )
    records[ref] = record
    runtime.save_records(payload, records)
    return {
        "status": "ok",
        "step": "gate",
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": "gate-infrastructure-rerun",
        "reason": result.failure_reason,
    }


def _block_infrastructure_reruns_exhausted(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    result: GateResult,
    *,
    phase: str,
    local: bool,
) -> dict[str, Any]:
    ref = task["ref"]
    unconfirmed = stop_card_heads(runtime, record, ref, step=phase, attempt_id=attempt_id)
    if unconfirmed is not None:
        return unconfirmed
    reruns = "local gate rerun(s)" if local else "Actions rerun(s)"
    reason = (
        "Mechanical gate remains red from infrastructure failure "
        f"({result.failure_reason or 'enumerated CI-service signature'}) after "
        f"{record.gate_infrastructure_reruns} {reruns} for HEAD "
        f"{record.gate_infrastructure_reruns_sha or runtime.host.head_commit(record)}; "
        "the bounded automatic recovery is exhausted."
    )
    attempt_accounting.terminal_effect(
        runtime,
        task,
        record,
        target=CardState.BLOCKED,
        reason=reason,
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id,
            f"{phase}-infrastructure-reruns-exhausted",
            ref,
            str(record.gate_infrastructure_reruns),
        ),
        terminal_state="blocked",
        disposition="blocked",
        # For Actions the failed run is the terminal cause and the outage explains only the reruns. A
        # local gate that kept timing out on a worker-green tree judged no code.
        blocked_reason="infrastructure" if local else "gate",
    )
    records.pop(ref, None)
    runtime.save_records(payload, records)
    return {
        "status": "blocked",
        "step": phase,
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": "gate-infrastructure-reruns-exhausted",
        "reason": result.failure_reason,
    }


def _block_infrastructure_rerun_unavailable(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    result: GateResult,
    exc: Exception,
    *,
    phase: str,
) -> dict[str, Any]:
    ref = task["ref"]
    unconfirmed = stop_card_heads(runtime, record, ref, step=phase, attempt_id=attempt_id)
    if unconfirmed is not None:
        return unconfirmed
    reason = (
        "Mechanical gate is red from infrastructure failure "
        f"({result.failure_reason or 'enumerated CI-service signature'}), but its failed Actions "
        f"run could not be rerun: {scrub_host_output(str(exc))}. Blocked rather than rereading "
        "the same terminal result."
    )
    attempt_accounting.terminal_effect(
        runtime,
        task,
        record,
        target=CardState.BLOCKED,
        reason=reason,
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id, f"{phase}-infrastructure-rerun-blocked", ref
        ),
        terminal_state="blocked",
        disposition="blocked",
        # A rerun that cannot be requested leaves a gate obligation, not a head bring-up failure.
        blocked_reason="gate",
    )
    records.pop(ref, None)
    runtime.save_records(payload, records)
    return {
        "status": "blocked",
        "step": phase,
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": "gate-infrastructure-rerun-blocked",
        "reason": result.failure_reason,
    }


def gate_answered(
    runtime: Any,
    ref: str,
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
) -> None:
    """The backend answered, so the transport retry budget starts over."""
    if not record.gate_transport_failures and not record.gate_transport_error:
        return
    record.gate_transport_failures = 0
    record.gate_transport_error = ""
    record.gate_rate_limited_since = 0.0
    records[ref] = record
    runtime.save_records(payload, records)


def gate_unanswered(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    exc: GateTransportError,
    *,
    step: str,
    action: str,
    prefix: str = "",
) -> dict[str, Any]:
    """Ask an unanswered gate question again until its retry budget is spent, then Block under `action`."""
    retry = gate_transport_retry(runtime, task, record, records, payload, attempt_id, exc, step=step)
    if retry is not None:
        return retry
    return block_gate_transport(
        runtime, task, record, records, payload, attempt_id, step=step, action=action, prefix=prefix
    )


def gate_transport_retry(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    exc: GateTransportError,
    *,
    step: str,
) -> dict[str, Any] | None:
    """Count one unanswered gate question; None once the budget is spent and the caller must block.

    The card stays as it is: no board move, no head stopped, no verdict or decision spent. A rate limit is
    bounded by its duration instead of the count.
    """
    ref = task["ref"]
    if rate_limited(str(exc)):
        return _gate_rate_limit_wait(runtime, ref, record, records, payload, attempt_id, exc, step=step)
    record.gate_transport_failures += 1
    record.gate_transport_error = scrub_host_output(str(exc))
    attempts = record.gate_transport_failures
    records[ref] = record
    runtime.save_records(payload, records)
    if attempts >= GATE_TRANSPORT_MAX_ATTEMPTS:
        return None
    return {
        "status": "degraded",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": "gate-transport-retry",
        "attempts": attempts,
        "max_attempts": GATE_TRANSPORT_MAX_ATTEMPTS,
        "reason": (
            f"the mechanical gate could not reach its backend "
            f"(attempt {attempts}/{GATE_TRANSPORT_MAX_ATTEMPTS}): "
            f"{record.gate_transport_error}; the card is unchanged and the gate is asked "
            f"again on the next tick"
        ),
    }


def _gate_rate_limit_wait(
    runtime: Any,
    ref: str,
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    exc: GateTransportError,
    *,
    step: str,
) -> dict[str, Any] | None:
    """Keep the card as it is while GitHub rate limits the gate; None once the ceiling has passed."""
    now = time.time()
    record.gate_rate_limited_since = record.gate_rate_limited_since or now
    record.gate_transport_error = scrub_host_output(str(exc))
    waited = max(0, int(now - record.gate_rate_limited_since))
    records[ref] = record
    runtime.save_records(payload, records)
    if waited >= GATE_RATE_LIMIT_CEILING_SECONDS:
        return None
    return {
        "status": "degraded",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": "gate-rate-limited",
        "waited_seconds": waited,
        "ceiling_seconds": GATE_RATE_LIMIT_CEILING_SECONDS,
        "reason": (
            f"GitHub is rate limiting the mechanical gate ({waited}s of at most "
            f"{GATE_RATE_LIMIT_CEILING_SECONDS}s): {record.gate_transport_error}; the card is unchanged "
            "and the gate is asked again on the next tick"
        ),
    }


def _gate_rerun_transport_retry(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    exc: GateTransportError,
    *,
    step: str,
) -> dict[str, Any] | None:
    """Count one unanswered rerun request under the gate transport ceiling; None once it is spent.

    Its counter is separate from the gate read's, which the next answered red would reset.
    """
    ref = task["ref"]
    record.gate_rerun_transport_failures += 1
    record.gate_rerun_transport_error = scrub_host_output(str(exc))
    attempts = record.gate_rerun_transport_failures
    records[ref] = record
    runtime.save_records(payload, records)
    if attempts >= GATE_TRANSPORT_MAX_ATTEMPTS:
        return None
    return {
        "status": "degraded",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": "gate-rerun-transport-retry",
        "attempts": attempts,
        "max_attempts": GATE_TRANSPORT_MAX_ATTEMPTS,
        "reason": (
            f"the failed Actions rerun could not reach its backend "
            f"(attempt {attempts}/{GATE_TRANSPORT_MAX_ATTEMPTS}): "
            f"{record.gate_rerun_transport_error}; the card is unchanged and the rerun is "
            "asked again on the next tick"
        ),
    }


def block_gate_transport(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    step: str,
    action: str,
    prefix: str = "",
) -> dict[str, Any]:
    """Block a card whose gate backend stayed unreachable for the whole retry budget."""
    attempts = record.gate_transport_failures or GATE_TRANSPORT_MAX_ATTEMPTS
    last = record.gate_transport_error or "(no error text)"
    spent = f"could not reach its backend on {attempts} consecutive attempts"
    if record.gate_rate_limited_since and record.gate_transport_failures < GATE_TRANSPORT_MAX_ATTEMPTS:
        spent = f"was rate limited by GitHub for {int(time.time() - record.gate_rate_limited_since)}s"
    reason = (
        f"the mechanical gate {spent}, "
        f"so it never returned a verdict; this is a transport failure, not a red gate. "
        f"Last transport error: {last}"
    )
    return release_lifecycle.block_merge_path(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        blocked_reason="gate",
        action=action,
        reason=f"{prefix}{reason}" if prefix else reason,
        step=step,
        outcome="gate transport unavailable",
    )


def gate_pending(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    result: GateResult,
    *,
    step: str = "gate",
    action: str = "gate-pending",
) -> dict[str, Any]:
    """Wait on a non-terminal CI rollup, and Block the card once past GATE_PENDING_STALL_SECONDS.

    The worker head is watched meanwhile as in the report wait, so a head stopped by anyone else is
    recovered within a tick. A worker this card retained on `report:done` is stopped on purpose and left
    alone until the gate's verdict. The ceiling bounds only the CI rollup.
    """
    ref = task["ref"]
    now = time.time()
    waiting = {"status": "ok", "step": step, "pilot_ref": ref, "attempt_id": attempt_id, "action": action}
    if result.failure_reason == LOCAL_GATE_DEFERRED:
        _comment_gate_deferred(runtime, task, record, attempt_id, step)
        waiting["reason"] = scrub_host_output(result.summary)
    if not record.gate_pending_since:
        record.gate_pending_since = now
        runtime.save_records(payload, records)
        return waiting
    # An unobservable head reads as None and is not touched on a maybe; the ceiling below still applies.
    vitality = _worker_vitality_for_gate(runtime, task, record, records, payload)
    if vitality is not None:
        episode = vitality
        if episode.verdict is VitalityVerdict.RETAINED:
            # Stopped by this card on `report:done` until the gate's verdict. Waking it here would
            # cost the continuation its session: a running head falls back to `replacement`.
            pass
        elif episode.verdict is VitalityVerdict.SUSPENDED:
            return _execute_recovery_intent(
                runtime,
                task,
                record,
                records,
                payload,
                attempt_id,
                episode=episode,
                kind="worker",
                now=now,
            )
        else:
            # A deterministic refusal on file escalates fast even mid-gate, and a recovered
            # suspension resets its rung.
            outcome = _recovery_policy_outcome(
                runtime,
                task,
                record,
                records,
                payload,
                attempt_id,
                episode=episode,
                kind="worker",
                now=now,
            )
            if outcome is not None:
                return outcome
    if now - record.gate_pending_since <= GATE_PENDING_STALL_SECONDS:
        return waiting
    unconfirmed = stop_card_heads(runtime, record, ref, step=step, attempt_id=attempt_id)
    if unconfirmed is not None:
        return unconfirmed
    attempt_accounting.terminal_effect(
        runtime,
        task,
        record,
        target=CardState.BLOCKED,
        reason=(
            f"Mechanical gate: {scrub_host_output(result.summary)}. CI has been hanging with "
            f"no terminal result for longer than the threshold "
            f"({GATE_PENDING_STALL_SECONDS}s). Card moved to Blocked for a human."
        ),
        request_id=_attempt_request_id(record.attempt_id or attempt_id, f"{action}-stall", ref),
        terminal_state="blocked",
        disposition="blocked",
        blocked_reason="gate",
    )
    records.pop(ref, None)
    runtime.save_records(payload, records)
    return {
        "status": "ok",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "to": CardState.BLOCKED.value,
    }


def _comment_gate_deferred(
    runtime: Any, task: dict[str, Any], record: DispatcherRecord, attempt_id: str, step: str
) -> None:
    """Say once per step and SHA that the local gate waits for the host's heavy-check slot."""
    ref = task["ref"]
    sha = runtime.host.head_commit(record)
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=(
            f"The local mechanical gate for HEAD {sha} is deferred: another heavy local check holds "
            "the host's heavy-check slot. The card keeps its column and the gate runs once the slot "
            "is free; the wait is not a failure and does not count against the gate's time limit."
        ),
        request_id=_attempt_request_id(record.attempt_id or attempt_id, f"{step}-gate-deferred", ref, sha),
    )


def _worker_vitality_for_gate(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
) -> Any:
    """This tick's persisted vitality episode of the worker head, or None when it was not observed.

    Any probe or reduction failure is None: an unobservable head must never break the gate tick.
    """
    if getattr(runtime.host, "mode", "real") == "noop":
        return None
    try:
        status = runtime.host.worker_status(task, record)
    except Exception:  # noqa: BLE001 - a blind probe must never break the gate tick
        return None
    if not status_has_vitality_observation(status):
        # A previous episode may describe an old run, so it is never fed back as fresh evidence.
        return None
    try:
        return _reduce_and_store_vitality_episode(
            runtime,
            task,
            record,
            records,
            payload,
            status,
            kind="worker",
            now=time.time(),
        )
    except Exception:  # noqa: BLE001 - shadow-mode failure degrades to no episode
        return None
