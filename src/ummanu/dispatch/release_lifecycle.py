"""Final release, merge, completion-evidence and Done lifecycle."""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import time
from pathlib import Path
from typing import Any

from ummanu.board.completion_evidence import (
    RESEARCH_REPORT_DIR,
    RESEARCH_REPORT_FILE,
    RESEARCH_TRANSFER_FILE_CAP_BYTES,
    RESEARCH_TRANSFER_SUFFIXES,
    RESEARCH_TRANSFER_TOTAL_CAP_BYTES,
    has_candidate,
    missing_completion_evidence,
    render_research_completion_link,
    research_report_path,
    research_report_refusal,
    review_required,
)
from ummanu.board.models import CardState
from ummanu.board.terminal_taxonomy import BlockedReason
from ummanu.dispatch import attempt_accounting, e2e_stage, post_merge, release_activation
from ummanu.dispatch.decision_pointer import decision_pointer
from ummanu.dispatch.gate import GateResult, validation_ci
from ummanu.dispatch.gate_receipt import (
    AcceptedGreenGate,
    InvalidAttestation,
    ReconcileRefusal,
    ReviewOutcome,
)
from ummanu.dispatch.gate_types import GATE_TRANSPORT_MAX_ATTEMPTS, _fingerprint
from ummanu.dispatch.helpers import scrub_host_output
from ummanu.dispatch.launch import stop_card_heads
from ummanu.dispatch.production_checkout import ProductionActivationRefused
from ummanu.dispatch.state import DispatcherRecord, attempt_request_id as _attempt_request_id
from ummanu.dispatch.targeted_review import open_targeted_review
from ummanu.dispatch.tick_telemetry import tick_stage
from ummanu.dispatch.types import (
    GateTransportError,
    HostError,
    MergeLanding,
    MergeNotLanded,
    ReleaseLandedError,
)
from ummanu.knowledge_write import (
    KnowledgeError,
    KnowledgeValidationError,
    knowledge_directory_holds,
    write_knowledge_directory,
)
from ummanu.state_repo import StateRepoError


def released_verdict(task: dict[str, Any], record: DispatcherRecord) -> str:
    """The verdict a decided release carries: `missing` when no reviewer ran, else `green`."""
    return (
        "missing"
        if not review_required(task) or record.worker_continuation.verdict_outcome == "missing"
        else "green"
    )


BASE_ONLY_REFUSALS = ("paths_changed:", "merge_not_clean:")
"""Refusals whose history since the reviewed SHA has no non-merge commit outside the base."""


def review_outcome(
    runtime: Any, task: dict[str, Any], record: DispatcherRecord, attestation: object
) -> ReviewOutcome | None:
    """The post-review outcome, from the reviewed SHA, HEAD and `origin/<base>` read now.

    None before any review pinned a commit. `attestation` is the green gate evidence for HEAD.
    """
    reviewed = record.review_commit
    if not reviewed:
        return None
    host = runtime.host
    head = host.head_commit(record)
    if head == reviewed:
        return ReviewOutcome("unchanged", reviewed, head, "", "")
    base = host.base_commit(task, record)

    def rework(cause: str) -> ReviewOutcome:
        return ReviewOutcome("rework", reviewed, head, base, cause)

    if not head:
        return rework("HEAD is unreadable")
    gate = AcceptedGreenGate.accept(
        attestation,
        current_sha=head,
        reviewed_sha=reviewed,
        gate_mode=validation_ci(host, task),
        noop=host.mode == "noop",
    )
    if isinstance(gate.evidence, InvalidAttestation):
        return rework(f"InvalidAttestation: {gate.evidence.reason}")
    facts = host.reconcile_reviewed_base_move(task, record, reviewed, head)
    if not isinstance(facts, ReconcileRefusal):
        return ReviewOutcome("targeted_review", reviewed, head, str(facts["base_sha"]), "")
    if facts.unanswered:
        return ReviewOutcome("unanswered", reviewed, head, base, facts.text())
    if facts.code.startswith(BASE_ONLY_REFUSALS):
        return ReviewOutcome("targeted_review", reviewed, head, base, facts.text(), facts.code)
    return rework(facts.text())


def reconcile_retry(task: dict[str, Any], attempt_id: str, facts: str, *, step: str) -> dict[str, Any]:
    """The tick outcome of an `unanswered` post-review outcome: the card is untouched."""
    return {
        "status": "degraded",
        "step": step,
        "pilot_ref": task["ref"],
        "attempt_id": attempt_id,
        "action": "review-reconciliation-retry",
        "reason": (
            f"git did not answer the post-review reconciliation ({facts}); the card and its "
            "verdict are unchanged and the reconciliation is asked again on the next tick"
        ),
    }


def rework_reason(outcome: ReviewOutcome) -> str:
    return (
        f"The review was given for commit `{outcome.reviewed_sha[:12]}` while the working copy is "
        f"now on `{outcome.head_sha[:12] or 'an unreadable HEAD'}`: the verdict describes a "
        f"different state of the code ({outcome.facts()}). The verdict is not reused: the card "
        "needs rework and a fresh review."
    )


def comment_pr_text_failure(
    runtime: Any, task: dict[str, Any], record: DispatcherRecord, result: GateResult, attempt_id: str
) -> None:
    """Name on the card, once per distinct failure, a pull request text the gate could not refresh."""
    if not result.pr_text_failure:
        return
    failure = scrub_host_output(result.pr_text_failure)
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=task["ref"],
        body=(
            f"The pull request text was not brought up to date: {failure}. It may describe an earlier "
            "candidate; the gate's verdict does not depend on it."
        ),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id, "gate-pr-text", task["ref"], _fingerprint(failure)
        ),
    )


def merge_readiness(
    runtime: Any, task: dict[str, Any], record: DispatcherRecord
) -> tuple[str, GateResult | None, str]:
    """Everything that must hold before this checkout may be merged, read once.

    Asked before a green verdict is parked and again right before the merge. "drift", "targeted" and
    "unanswered" are the post-review outcomes, read after the gate's base refresh. "transport" and
    "unanswered" say nothing about the checkout, so the caller retries instead of deciding on silence;
    "failed", "pending", "red" and "green" are the gate's.
    """
    try:
        result = runtime.host.gate_check(task, record)
    except GateTransportError as exc:
        return "transport", None, str(exc)
    except HostError as exc:
        return "failed", None, scrub_host_output(str(exc))
    comment_pr_text_failure(runtime, task, record, result, "")
    if result.status == "green":
        outcome = review_outcome(runtime, task, record, result.attestation)
        if outcome is not None and outcome.kind == "rework":
            return "drift", None, rework_reason(outcome)
        if outcome is not None and outcome.kind == "targeted_review":
            return "targeted", None, outcome.label()
        if outcome is not None and outcome.kind == "unanswered":
            return "unanswered", None, outcome.facts()
        return "green", result, ""
    if result.status == "pending":
        return "pending", result, ""
    return "red", result, ""


def block_merge_path(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    action: str,
    blocked_reason: BlockedReason,
    reason: str,
    step: str,
    outcome: str,
    decision: str = "",
    request_id: str = "",
    rejected_candidate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Block a card whose merge path cannot finish, once its heads are confirmed down."""
    ref = task["ref"]
    with tick_stage("release_teardown"):
        unconfirmed = stop_card_heads(runtime, record, ref, step=step, attempt_id=attempt_id)
    if unconfirmed is not None:
        return unconfirmed
    with tick_stage("release_terminal"):
        attempt_accounting.terminal_effect(
            runtime,
            task,
            record,
            target=CardState.BLOCKED,
            reason=reason,
            decision=decision,
            request_id=request_id or _attempt_request_id(record.attempt_id or attempt_id, action, ref),
            terminal_state="blocked",
            disposition="blocked",
            verdict=record.worker_continuation.verdict_outcome
            if record.worker_continuation.verdict_outcome in {"green", "red", "blocked"}
            else "missing",
            blocked_reason=blocked_reason,
            rejected_candidate=rejected_candidate,
        )
        records.pop(ref, None)
        runtime.save_records(payload, records)
    return {"status": "blocked", "step": step, "pilot_ref": ref, "reason": outcome}


def transfer_research_report(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    step: str,
) -> dict[str, Any] | None:
    """Move a research card's report directory into knowledge and link it; None when done or not research.

    The link comment follows the write and is keyed on the report generation, so a replayed tick adds no
    second link. A refused or failed transfer Blocks the card with its cause, keeps the workspace and
    writes no link.
    """
    if task.get("type") != "research":
        return None
    with tick_stage("release_evidence"):
        return _transfer_research_report(runtime, task, record, records, payload, attempt_id, step=step)


def _transfer_research_report(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    step: str,
) -> dict[str, Any] | None:
    ref = task["ref"]
    generation = str(record.report_generation)
    source = Path(record.workspace) / RESEARCH_REPORT_DIR
    refusal, message = "", ""
    if research_report_refusal(Path(record.workspace)):
        refusal = "report_missing"
        message = f"the workspace holds no non-empty {RESEARCH_REPORT_DIR}/report.md"
    else:
        try:
            with tempfile.TemporaryDirectory(prefix="ummanu-research-") as staging:
                _stage_research_report(source, Path(staging))
                write_knowledge_directory(
                    Path(runtime.catalog.instance_dir),
                    directory=research_report_path(ref),
                    actor="dispatcher",
                    source_dir=Path(staging),
                )
        except KnowledgeValidationError as exc:
            refusal, message = exc.reason or "refused", str(exc)
        except (KnowledgeError, StateRepoError, OSError) as exc:
            refusal, message = "write_failed", str(exc)
    if refusal:
        outcome = block_merge_path(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            blocked_reason="implementation",
            action="research-report-transfer-refused",
            reason=(
                f"research report transfer refused ({refusal}): {scrub_host_output(message)}. "
                f"Nothing was linked and the card cannot be Done; the workspace and its "
                f'`{RESEARCH_REPORT_DIR}/` are kept. See docs/protocols/tasks.md, "Card kinds, live impact '
                'and the review choice".'
            ),
            step=step,
            outcome="research report transfer refused",
        )
        outcome["transfer_refusal"] = refusal
        return outcome
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=render_research_completion_link(ref),
        request_id=_attempt_request_id(
            record.attempt_id or attempt_id, "completion-research", ref, generation
        ),
    )
    return None


def _stage_research_report(source: Path, staging: Path) -> list[str]:
    """Copy the report and its small text attachments into `staging`; return the files left behind.

    `report.md` always goes; another regular file goes when its suffix is a text one and it fits the
    per-file and total caps. What stays is listed at the end of the staged `report.md`.
    """
    report = source / RESEARCH_REPORT_FILE
    shutil.copyfile(report, staging / RESEARCH_REPORT_FILE)
    budget = RESEARCH_TRANSFER_TOTAL_CAP_BYTES
    kept: list[str] = []
    for root, dirnames, filenames in os.walk(source):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(root) / name
            relative = path.relative_to(source)
            if relative == Path(RESEARCH_REPORT_FILE):
                continue
            entry = path.lstat()
            if not stat.S_ISREG(entry.st_mode) or path.suffix.lower() not in RESEARCH_TRANSFER_SUFFIXES:
                kept.append(f"- `{relative}`: not a text attachment")
            elif entry.st_size > RESEARCH_TRANSFER_FILE_CAP_BYTES:
                kept.append(f"- `{relative}`: {entry.st_size} bytes, over the per-file cap")
            elif entry.st_size > budget:
                kept.append(f"- `{relative}`: {entry.st_size} bytes, over what the total cap leaves")
            else:
                budget -= entry.st_size
                (staging / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, staging / relative)
    if kept:
        with (staging / RESEARCH_REPORT_FILE).open(
            "a", encoding="utf-8", errors="backslashreplace"
        ) as handle:
            handle.write(
                "\n\n## Not transferred\n\n"
                f"These files were not copied to knowledge and are kept at `{source}`:\n\n"
                + "\n".join(kept)
                + "\n"
            )
    return kept


def research_report_archived(instance_dir: Path, ref: str, workspace: Path) -> bool:
    """Whether `<workspace>/.ummanu-report/` stages, whole, to exactly what its knowledge directory holds.

    A report the transfer would refuse, cannot read or would leave any file of is not archived.
    """
    with tempfile.TemporaryDirectory(prefix="ummanu-research-") as staging:
        try:
            if _stage_research_report(workspace / RESEARCH_REPORT_DIR, Path(staging)):
                return False
            return knowledge_directory_holds(
                instance_dir,
                directory=research_report_path(ref),
                actor="dispatcher",
                source_dir=Path(staging),
            )
        except (KnowledgeError, OSError):
            return False


def release_parked(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    automatic: bool = False,
) -> dict[str, Any]:
    """Perform an accept decision: re-check the mechanical state, then merge."""
    from ummanu.dispatch import gate_lifecycle

    ref = task["ref"]
    if not has_candidate(task):
        # Nothing to re-check or merge. A research card parked by a red verdict has made no transfer yet;
        # for one parked green the transfer repeats as a no-op.
        refused = transfer_research_report(
            runtime, task, record, records, payload, attempt_id, step="assessment"
        )
        if refused is not None:
            return refused
        return release_effect(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            step="assessment",
            move_reason=(
                "green code completion without observer"
                if automatic
                else decision_pointer(runtime, task, "accept")
            ),
            decision="" if automatic else "accept",
            verdict=released_verdict(task, record),
        )
    try:
        # The gate would refresh the base under a merge that already landed and judge another HEAD.
        landed = ref in post_merge.watches(payload) or record.activation_recovery is not None
        if not landed and record.release_merge_intent:
            with tick_stage("release_gate"):
                landed = runtime.host.release_landed(task, record)
    except MergeNotLanded as exc:
        # An answer, so the next silence starts a new transport budget.
        gate_lifecycle.gate_answered(runtime, ref, record, records, payload)
        return _await_accepted_merge(
            runtime, task, record, records, payload, attempt_id, exc, step="assessment"
        )
    except GateTransportError as exc:
        return _release_gate_unanswered(runtime, task, record, records, payload, attempt_id, exc)
    if not landed:
        stopped = _admit_release_gate(runtime, task, record, records, payload, attempt_id)
        if stopped is not None:
            return stopped
    return release_effect(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        step="assessment",
        move_reason=(
            "green code completion without observer"
            if automatic
            else decision_pointer(runtime, task, "accept")
        ),
        decision="" if automatic else "accept",
        verdict=released_verdict(task, record),
    )


def _admit_release_gate(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
) -> dict[str, Any] | None:
    """The release's own e2e stage, gate read and post-review outcome; None once the merge is admitted."""
    from ummanu.dispatch import gate_lifecycle

    # The e2e stage reads the gate itself and binds to the SHA it validated; the result it read is accepted
    # below, once.
    def gate() -> tuple[dict[str, Any] | None, GateResult | None]:
        with tick_stage("release_gate"):
            return read_release_gate(runtime, task, record, records, payload, attempt_id)

    with tick_stage("release_e2e"):
        e2e = e2e_stage.run_stage(
            runtime, task, record, records, payload, attempt_id, step="assessment", gate=gate
        )
    if isinstance(e2e, dict):
        return e2e
    if e2e is None:
        outcome, result = gate()
        if outcome is not None:
            return outcome
        reconciliation = None
    else:
        result, reconciliation = e2e.result, e2e.reconciliation
    assert result is not None
    with tick_stage("release_gate"):
        post_review = review_outcome(runtime, task, record, result.attestation)
        if post_review is not None and post_review.kind == "rework":
            return _block_release_drift(
                runtime, task, record, records, payload, attempt_id, rework_reason(post_review)
            )
        if post_review is not None and post_review.kind == "targeted_review":
            return open_targeted_review(
                runtime,
                task,
                record,
                records,
                payload,
                attempt_id,
                label=post_review.label(),
                step="assessment",
            )
        if post_review is not None and post_review.kind == "unanswered":
            return reconcile_retry(task, attempt_id, post_review.facts(), step="assessment")
        return gate_lifecycle.accept_green_gate(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            result,
            stage="release",
            review_outcome=post_review,
            e2e_reconciliation=reconciliation,
        )


def _await_accepted_merge(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    exc: MergeNotLanded,
    *,
    step: str,
) -> dict[str, Any]:
    """Wait for a merge GitHub accepted but has not made, as long as a post-merge watch waits; then Blocked."""
    ceiling = post_merge.ceiling_seconds()
    if time.time() - record.release_merge_intent["accepted_at"] < ceiling:
        return {
            "status": "pending",
            "step": step,
            "pilot_ref": task["ref"],
            "attempt_id": attempt_id,
            "action": "release-merge-accepted",
            "reason": f"{exc}; the next tick asks again",
        }
    return block_merge_path(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        blocked_reason="gate",
        action="merge-not-landed-blocked",
        reason=(
            f"{exc} within {ceiling // 60} min. A merge queue may still hold the pull request or have "
            "dropped it: read its state on GitHub before anything else"
        ),
        step=step,
        outcome="merge not landed",
    )


def _release_gate_unanswered(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    exc: GateTransportError,
) -> dict[str, Any]:
    """A release that could not ask GitHub was not refused: retried up to the ceiling, then Blocked."""
    from ummanu.dispatch import gate_lifecycle

    return gate_lifecycle.gate_unanswered(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        exc,
        step="assessment",
        action="release-gate-transport-blocked",
        prefix="Observer decision: accept. ",
    )


def read_release_gate(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
) -> tuple[dict[str, Any] | None, GateResult | None]:
    """The release's merge gate read: `(outcome, None)` for anything but green, `(None, result)` on green.

    Nothing is accepted or attested here; the release accepts the green result once.
    """
    from ummanu.dispatch import gate_lifecycle

    ref = task["ref"]
    kind, result, detail = merge_readiness(runtime, task, record)
    if kind == "transport":
        return _release_gate_unanswered(
            runtime, task, record, records, payload, attempt_id, GateTransportError(detail)
        ), None
    if kind != "drift":
        # Any answer but drift, which ends this path, restarts the transport retry budget.
        gate_lifecycle.gate_answered(runtime, ref, record, records, payload)
    if kind == "pending":
        if result is None:
            return block_merge_path(
                runtime,
                task,
                record,
                records,
                payload,
                attempt_id,
                blocked_reason="gate",
                action="release-gate-result-blocked",
                reason="merge gate returned pending without a result payload",
                step="assessment",
                outcome="merge gate result unavailable",
            ), None
        return gate_lifecycle.gate_pending(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            result,
            step="assessment",
            action="merge-gate-pending",
        ), None
    if kind == "drift":
        return _block_release_drift(runtime, task, record, records, payload, attempt_id, detail), None
    if kind == "targeted":
        return open_targeted_review(
            runtime, task, record, records, payload, attempt_id, label=detail, step="assessment"
        ), None
    if kind == "unanswered":
        return reconcile_retry(task, attempt_id, detail, step="assessment"), None
    if kind == "red" and result is not None and result.failure_class == "infrastructure":
        return gate_lifecycle.retry_infrastructure_gate(
            runtime, task, record, records, payload, attempt_id, result, phase="release"
        ), None
    if kind != "green":
        summary = (
            f"the merge gate could not be read: {detail}"
            if kind == "failed"
            else "the mechanical gate is no longer green for the checkout this release was decided on"
        )
        return block_merge_path(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            blocked_reason="gate",
            action=f"release-{kind}-blocked",
            reason=f"Observer decision: accept. {summary}",
            step="assessment",
            outcome=f"release {kind}",
        ), None
    if result is None:
        return block_merge_path(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            blocked_reason="gate",
            action="release-gate-result-blocked",
            reason="merge gate returned green without a result payload",
            step="assessment",
            outcome="merge gate result unavailable",
        ), None
    return None, result


def _block_release_drift(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    detail: str,
) -> dict[str, Any]:
    """Outcome `rework` at the release seam: no rework round is open there, so the card is Blocked."""
    return block_merge_path(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        blocked_reason="implementation",
        action="release-drift-blocked",
        reason=f"Observer decision: accept. the release cannot land: {detail}",
        step="assessment",
        outcome="release drift",
    )


def release_effect(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    step: str,
    move_reason: str,
    decision: str = "",
    verdict: str = "green",
) -> dict[str, Any]:
    """Release the admitted candidate and tear down its round.

    A landed merge enters Post-merge CI with a durable watch; other releases finish Done.
    """
    ref = task["ref"]
    if record.activation_recovery is not None:
        with tick_stage("release_terminal"):
            return release_activation.resume_refused_activation(
                runtime, task, record, records, payload, attempt_id
            )
    from ummanu.dispatch.gate_lifecycle import current_green_gate

    automatic_release = None
    if task.get("type") == "code" and not decision:
        automatic_release = current_green_gate(runtime, task, record)
    runtime.writer.admit_release(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        decision=decision,
        automatic_release=automatic_release,
    )
    release_merge: dict[str, Any] | None = None
    watch = post_merge.watches(payload).get(ref)
    release = {
        "attempt_id": record.attempt_id,
        "attempt_round": record.attempt_round,
        "report_generation": record.report_generation,
    }
    if watch is not None and (not record.attempt_id or watch.get("release") != release):
        return block_merge_path(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            blocked_reason="implementation",
            action="post-merge-watch-release-mismatch",
            reason="post-merge watch release identity does not match this candidate round; old merge cannot authorize release",
            step=step,
            outcome="post-merge watch release identity mismatch",
        )
    if has_candidate(task) and watch is None:
        post_review = review_outcome(runtime, task, record, record.gate_attestation.to_json())
        if post_review is not None and post_review.kind == "rework":
            return _block_release_drift(
                runtime, task, record, records, payload, attempt_id, rework_reason(post_review)
            )
        if post_review is not None and post_review.kind == "targeted_review":
            return open_targeted_review(
                runtime,
                task,
                record,
                records,
                payload,
                attempt_id,
                label=post_review.label(),
                step=step,
            )
        if post_review is not None and post_review.kind == "unanswered":
            return reconcile_retry(task, attempt_id, post_review.facts(), step=step)
    landed_refusal = ""
    if has_candidate(task):
        try:
            # Its runtime fence, delivery, refresh and landed-commit read are each their own stage.
            landing = None if watch is not None else runtime.host.complete_green(task, record)
        except ProductionActivationRefused as exc:
            # Delivered to the remote, not activated on production: the PO gets one operation to run. The
            # merge is watched all the same; the block's first save keeps the watch with its obligation.
            if exc.landing is not None:
                with tick_stage("release_landed"):
                    post_merge.open_result_watch(
                        task, payload, exc.landing, workspace=record.workspace, release=release
                    )
            with tick_stage("release_terminal"):
                return release_activation.block_refused_activation(
                    runtime, task, record, records, payload, attempt_id, exc, step=step
                )
        except ReleaseLandedError as exc:
            landing, landed_refusal = exc.landing, scrub_host_output(str(exc))
        except MergeNotLanded as exc:
            return _await_accepted_merge(runtime, task, record, records, payload, attempt_id, exc, step=step)
        except GateTransportError as exc:
            attempts = int(record.release_merge_intent["attempts"])
            detail = scrub_host_output(str(exc))
            if attempts < GATE_TRANSPORT_MAX_ATTEMPTS:
                return {
                    "status": "degraded",
                    "step": step,
                    "pilot_ref": ref,
                    "attempt_id": attempt_id,
                    "action": "release-merge-unanswered",
                    "reason": (
                        f"the remote did not answer a step of the merge (attempt {attempts}/{GATE_TRANSPORT_MAX_ATTEMPTS}): "
                        f"{detail}; the next tick asks whether it landed before anything else"
                    ),
                }
            return block_merge_path(
                runtime,
                task,
                record,
                records,
                payload,
                attempt_id,
                blocked_reason="gate",
                action="merge-unanswered-blocked",
                reason=f"the remote did not answer the merge steps in {attempts} attempts: {detail}",
                step=step,
                outcome="merge unanswered",
            )
        except HostError as exc:
            # An escaping error would leave the verdict standing and retry the merge every tick.
            return block_merge_path(
                runtime,
                task,
                record,
                records,
                payload,
                attempt_id,
                blocked_reason="implementation",
                action="merge-blocked",
                reason=f"merge failed: {scrub_host_output(str(exc))}",
                step=step,
                outcome="merge failed",
            )
        if isinstance(landing, MergeLanding):
            with tick_stage("release_landed"):
                watch = post_merge.open_watch(
                    task, payload, landing, workspace=record.workspace, release=release
                )
                runtime.save_records(payload, records)
        if landed_refusal:
            return {
                "status": "degraded",
                "step": step,
                "pilot_ref": ref,
                "attempt_id": attempt_id,
                "action": "release-runtime-refused",
                "reason": f"the merge landed and is watched; its release goes on next tick: {landed_refusal}",
            }
        if watch is not None:
            if not watch.get("merge_sha"):
                watch["merge_sha"] = runtime.host.landed_merge_commit(
                    record, path=watch["merge_path"], branch=watch["branch"]
                )
                runtime.save_records(payload, records)
            if not watch.get("merge_sha"):
                return {
                    "status": "pending",
                    "step": step,
                    "pilot_ref": ref,
                    "reason": "landed merge commit is not readable yet",
                }
            release_merge = post_merge.release_merge_marker(watch)
    blocked = require_completion_evidence(runtime, task, record, records, payload, attempt_id, step=step)
    if blocked is not None:
        return blocked
    try:
        with tick_stage("release_teardown"):
            cleanup_receipt = runtime.host.teardown(record)
    except HostError as exc:
        # Cleanup is a provenance boundary, not best effort: a mismatch keeps the checkout and prevents
        # Done. The move carries no decision, because the board refuses an accept that moves to Blocked and
        # the card would stay in Assessment.
        return block_merge_path(
            runtime,
            task,
            record,
            records,
            payload,
            attempt_id,
            blocked_reason="implementation",
            action="cleanup-provenance-blocked",
            reason=f"release cleanup refused: {scrub_host_output(str(exc))}",
            step=step,
            outcome="release cleanup refused",
        )
    with tick_stage("release_terminal"):
        target = CardState.POST_MERGE_CI.value if release_merge is not None else CardState.DONE.value
        attempt_accounting.terminal_effect(
            runtime,
            task,
            record,
            target=target,
            reason=move_reason,
            decision=decision,
            request_id=_attempt_request_id(record.attempt_id or attempt_id, "review-green", ref),
            terminal_state="done",
            disposition="accept",
            verdict=verdict,
            release_merge=release_merge,
            automatic_release=automatic_release,
        )
        records.pop(ref, None)
        runtime.save_records(payload, records)
    return {
        "status": "ok",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "to": target,
        **({"cleanup": cleanup_receipt} if isinstance(cleanup_receipt, dict) else {}),
    }


def require_completion_evidence(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    step: str,
) -> dict[str, Any] | None:
    """The one completion evidence check between a release and Done, per card kind.

    A code card's evidence is the merge just made. A research or infra card is read fresh, because its
    marked comment may be newer than the tick's snapshot; without it the card is Blocked and not torn down.
    """
    if has_candidate(task):
        return None
    with tick_stage("release_evidence"):
        return _require_completion_evidence(runtime, task, record, records, payload, attempt_id, step=step)


def _require_completion_evidence(
    runtime: Any,
    task: dict[str, Any],
    record: DispatcherRecord,
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    attempt_id: str,
    *,
    step: str,
) -> dict[str, Any] | None:
    missing = missing_completion_evidence(runtime.reader.show(task["ref"]))
    if not missing:
        return None
    outcome = block_merge_path(
        runtime,
        task,
        record,
        records,
        payload,
        attempt_id,
        blocked_reason="implementation",
        action="completion-evidence-missing",
        reason=(
            f"completion evidence missing: this {task.get('type')} card has no `[{missing}]` "
            "record, so it cannot be Done. The workspace is kept; see docs/protocols/tasks.md, "
            '"Card kinds, live impact and the review choice".'
        ),
        step=step,
        outcome="completion evidence missing",
    )
    outcome["missing_evidence"] = missing
    return outcome
