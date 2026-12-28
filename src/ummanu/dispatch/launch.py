"""Durable launch intents for dispatcher worker and reviewer heads.

Persist the intent before the host starts a process and settle it before advancing the card:
adopt a confirmed live head, wait out heartbeat grace, or clean up before retrying. A failed intent
write prevents launch, a post-pane failure keeps the intent, and a refused stop is never complete.
"""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ummanu.board.models import CardState
from ummanu.dispatch import attempt_accounting
from ummanu.dispatch.card_roles import REVIEW_ROLE, WORKER_ROLE, card_kind, head_role
from ummanu.dispatch.head_run_merge import _merge_launch_head_runs
from ummanu.dispatch.heartbeat import intent_heartbeat_identity
from ummanu.dispatch.helpers import scrub_host_output
from ummanu.dispatch.state import DispatcherRecord, LaunchIntent, attempt_request_id
from ummanu.dispatch.tui import (
    DELIVERY_RECEIPT_ACCEPTED,
    DELIVERY_RECEIPT_REFUSED,
    DELIVERY_RECEIPT_UNOBSERVED,
    PRE_DELIVERY_STARTING,
    PRE_DELIVERY_UNKNOWN_DIALOG,
    PRE_DELIVERY_UPDATE_MODAL,
    READINESS_BLOCKED,
    READINESS_BUSY,
    delivery_readiness_state,
    delivery_receipt_state,
)
from ummanu.dispatch.types import (
    STOPPED_BY_LAUNCH_RECOVERY,
    HeadLaunchAborted,
    HostError,
    LegacyDispatcherRecord,
)
from ummanu.dispatch.watchdog import (
    bind_head_heartbeat,
    head_process_status,
    initial_output_stall_seconds,
    pid_file_path,
    wait_cycle_token,
)
from ummanu.runtime.head import operations as head_ops
from ummanu.runtime.head.identity import current_boot_id

PANE_STATE_LABELS = {
    READINESS_BUSY: "busy",
    READINESS_BLOCKED: "held in a dialog",
    PRE_DELIVERY_UPDATE_MODAL: "holding its own update modal",
    PRE_DELIVERY_STARTING: "still starting",
    PRE_DELIVERY_UNKNOWN_DIALOG: "holding a dialog nothing here recognises",
    DELIVERY_RECEIPT_REFUSED: "not accepting the pointer",
}

# A busy review nudge retries through its exact existing run on a bounded schedule.
REVIEW_BUSY_RETRY_INITIAL_SECONDS = 30
REVIEW_BUSY_RETRY_MAX_SECONDS = 5 * 60

# The delivery state of a launch whose pointer the composer took.
LAUNCH_DELIVERY_CONFIRMED = "confirmed"
# The production handoff (`runtime.head.handoff`) is still in progress: neither refused nor busy, so it
# spends no attempt and waits for no backoff. Its own bounds end it in a refusal this ladder counts.
LAUNCH_DELIVERY_HANDOFF_PENDING = "handoff_pending"
# Set once the worker was confirmed shut down before its reviewer was given anything
# (`CommandHostRuntime._fence_worker_for_reviewer`); a retained worker is confirmed anew.
LAUNCH_DELIVERY_WORKER_FENCED = "worker_fenced"
# Ticks a launch may hold its card with an unaccepted pointer before its head is stopped and relaunched.
LAUNCH_DELIVERY_MAX_ATTEMPTS = int(os.environ.get("UMMANU_LAUNCH_DELIVERY_MAX_ATTEMPTS", "5") or 5)

# The delivery attempts above start over on each new head. Bound replacements separately.
MAX_UNDELIVERABLE_LAUNCHES = 3

# Catch only storage failures: other errors must not masquerade as unwritable state.
STORAGE_ERRORS = (OSError, ValueError, TypeError, UnicodeError)


def launch_pid_file(role: str, reference: str) -> str:
    """The heartbeat file the head of this role writes, known before the head exists."""
    return pid_file_path(card_kind(role), reference)


def launch_intent(record: DispatcherRecord) -> dict[str, Any]:
    intent = getattr(record, "launch_intent", None)
    return intent if isinstance(intent, dict) and intent.get("role") else {}


def launch_delivery(intent: dict[str, Any]) -> dict[str, Any]:
    """The delivery record this intent carries."""
    delivery = intent.get("delivery") if isinstance(intent, dict) else None
    return dict(delivery) if isinstance(delivery, dict) else {}


def busy_launch_delivery(intent: dict[str, Any]) -> dict[str, Any]:
    """Return a durable, still-undelivered busy launch nudge, if this intent has one."""
    delivery = launch_delivery(intent)
    if delivery.get("state") != READINESS_BUSY:
        return {}
    return delivery


def launch_delivery_state(evidence: Any) -> str:
    """The delivery state an intent keeps for one boundary receipt.

    Busy and blocked panes keep their state because the retry schedule reads it.
    """
    receipt = delivery_receipt_state(evidence)
    if receipt == DELIVERY_RECEIPT_ACCEPTED:
        return LAUNCH_DELIVERY_CONFIRMED
    readiness = delivery_readiness_state(evidence)
    if readiness in {READINESS_BUSY, READINESS_BLOCKED}:
        return readiness
    return receipt


def launch_delivery_receipt(evidence: Any) -> dict[str, Any] | None:
    """Durable delivery evidence, or None when delivery was not observed (which proves nothing)."""
    if delivery_receipt_state(evidence) == DELIVERY_RECEIPT_UNOBSERVED:
        return None
    return {
        "state": launch_delivery_state(evidence),
        "receipt": delivery_receipt_state(evidence),
        "evidence": dict(evidence),
    }


def undelivered_launch_delivery(intent: dict[str, Any]) -> dict[str, Any]:
    """Evidence of an unaccepted launch delivery, or an empty mapping.

    A live pid or writable pane never overrides a refused or unconfirmed prompt.
    """
    delivery = launch_delivery(intent)
    if not delivery:
        return {}
    if str(delivery.get("state") or "") == LAUNCH_DELIVERY_CONFIRMED:
        return {}
    if delivery_receipt_state(delivery.get("evidence")) == DELIVERY_RECEIPT_ACCEPTED:
        return {}
    return delivery


def remember_launch_delivery(intent: dict[str, Any], evidence: Any) -> None:
    """Put a delivery boundary receipt onto an intent, keeping any retry schedule already on it."""
    receipt = launch_delivery_receipt(evidence)
    if receipt is None:
        return
    intent["delivery"] = {**launch_delivery(intent), **receipt}


def defer_launch_delivery(
    record: DispatcherRecord | None,
    evidence: dict[str, Any],
    *,
    state: str = READINESS_BUSY,
    now: float | None = None,
) -> int:
    """Persist the next capped retry for a launch whose pointer the composer has not accepted."""
    intent = dict(launch_intent(record))
    if not intent:
        return 0
    previous = launch_delivery(intent)
    attempts = int(previous.get("attempts") or 0) + 1
    delay = min(
        REVIEW_BUSY_RETRY_INITIAL_SECONDS * (2 ** min(attempts - 1, 4)),
        REVIEW_BUSY_RETRY_MAX_SECONDS,
    )
    intent["delivery"] = {
        "state": state,
        "attempts": attempts,
        "next_at": (time.time() if now is None else now) + delay,
        "evidence": dict(evidence),
    }
    record.launch_intent = intent
    return delay


def defer_pending_launch_delivery(
    record: DispatcherRecord | None, evidence: dict[str, Any], *, worker_fenced: bool = False
) -> bool:
    """Keep a pending production handoff for the next tick, counting neither an attempt nor a backoff.

    A persisted worker_fenced value stays set. Returns whether the intent changed.
    """
    intent = dict(launch_intent(record))
    if not intent:
        return False
    previous = launch_delivery(intent)
    delivery = {
        **previous,
        "state": LAUNCH_DELIVERY_HANDOFF_PENDING,
        "attempts": int(previous.get("attempts") or 0),
        "next_at": 0.0,
        "evidence": dict(evidence),
        # Survives confirmation, so adoption can tell this launch continues `start_review`.
        "handoff": True,
        **(
            {LAUNCH_DELIVERY_WORKER_FENCED: True}
            if worker_fenced or previous.get(LAUNCH_DELIVERY_WORKER_FENCED)
            else {}
        ),
    }
    if delivery == previous:
        return False
    intent["delivery"] = delivery
    record.launch_intent = intent
    return True


def defer_busy_launch_delivery(
    record: DispatcherRecord | None,
    evidence: dict[str, Any],
    *,
    now: float | None = None,
) -> int:
    """Persist the next capped retry for a pre-send reviewer document nudge."""
    return defer_launch_delivery(record, evidence, state=READINESS_BUSY, now=now)


def write_launch_intent(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, DispatcherRecord],
    ref: str,
    record: DispatcherRecord,
    *,
    role: str,
    action: str,
    head: str,
    workspace: str,
    document: str = "",
    round_number: int | None = None,
    task: dict[str, Any] | None = None,
) -> str | None:
    """Persist a launch intent before invoking the host; return the refusal that prevents launch.

    A failed write restores the record. The new round is reserved here so an interrupted rework
    cannot resume in its rejected round.
    """
    role = card_kind(role)
    previous = dict(getattr(record, "launch_intent", None) or {})
    previous_workspace_settled = record.workspace_settled
    waiting_field = f"{role}_waiting_since"
    previous_waiting_since = getattr(record, waiting_field)
    snapshot_field = "review_local_run_snapshot" if role == REVIEW_ROLE else "worker_local_run_snapshot"
    previous_snapshot = dict(getattr(record, snapshot_field, {}) or {})
    reserved = record.attempt_round if round_number is None else round_number
    run_id = uuid.uuid4().hex
    preflight_run: head_ops.HeadRun | None = None
    attest = getattr(getattr(runtime, "host", None), "preflight_codex_run", None)
    if callable(attest):
        document_name = "REVIEW.md" if role == REVIEW_ROLE else "TASK.md"
        task_document = document or str(Path(workspace) / document_name)
        try:
            candidate = attest(
                head,
                role=head_role(role),
                workspace=workspace,
                task_ref=head_ops.TaskRef.card(ref, document=task_document),
                pid_file=launch_pid_file(role, ref),
                run_id=run_id,
            )
        except Exception as exc:  # noqa: BLE001 — report any host preflight refusal
            return f"codex-fanout-policy: {type(exc).__name__}: {exc}"
        preflight_run = candidate
    snapshot_for_round = getattr(getattr(runtime, "host", None), "local_run_snapshot_for_round", None)
    if task is not None and callable(snapshot_for_round):
        policy_round = record.review_baseline if role == REVIEW_ROLE else record.report_generation
        setattr(record, snapshot_field, snapshot_for_round(task, role, policy_round, previous_snapshot))
    record.workspace_settled = False
    # An open wait restarts with the new head, also when a later tick has to finish this launch.
    if previous_waiting_since:
        setattr(record, waiting_field, time.time())
    boot_field = "review_launch_boot" if role == REVIEW_ROLE else "worker_launch_boot"
    previous_launch_boot = getattr(record, boot_field)
    setattr(record, boot_field, current_boot_id())
    record.launch_intent = LaunchIntent(
        role=role,
        action=action,
        head=head,
        workspace=workspace,
        pid_file=launch_pid_file(role, ref),
        # Fix run id before host interaction to fence crash-era heartbeat recovery.
        run_id=run_id,
        task=f"card:{ref}",
        attempt_id=record.attempt_id,
        round_number=reserved,
        opens_round=bool(reserved) and reserved != record.attempt_round,
        respawns=int(getattr(record, f"{role}_respawns", 0) or 0),
        at=time.time(),
        head_run=preflight_run,
    )
    if preflight_run is not None:
        _remember_head_run(record, role, preflight_run.to_json())
    records[ref] = record
    try:
        runtime.save_records(payload, records)
    except STORAGE_ERRORS as exc:
        record.launch_intent = previous
        record.workspace_settled = previous_workspace_settled
        setattr(record, waiting_field, previous_waiting_since)
        setattr(record, boot_field, previous_launch_boot)
        setattr(record, snapshot_field, previous_snapshot)
        return f"{type(exc).__name__}: {exc}"
    return None


def confirm_launch_intent(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, DispatcherRecord],
    ref: str,
    record: DispatcherRecord,
    *,
    handle: str = "",
    leaf: str = "",
    run: dict[str, Any] | None = None,
    head_run: dict[str, Any] | None = None,
    delivery: dict[str, Any] | None = None,
) -> None:
    """Persist the pane, actual launch snapshot and HeadRun after host bring-up.

    Identity goes into both intent and record so recovery adopts exactly the running head; the
    pre-launch intent suffices if this write fails.
    """
    intent = dict(launch_intent(record))
    if not intent:
        return
    if handle:
        intent["handle"] = handle
    if leaf:
        intent["leaf"] = leaf
    if run:
        intent["run"] = dict(run)
    if head_run is not None:
        if head_run:
            # Preserve provider source binding against stale launcher results.
            canonical = _canonical_launch_head_run(record, str(intent.get("role") or ""), intent, head_run)
            intent["head_run"] = canonical
            # Intent, HeadRun, and heartbeat share the pre-pane run identity.
            intent["run_id"] = str(canonical.get("run_id") or intent.get("run_id") or "")
            head_run = canonical
        _remember_head_run(record, str(intent.get("role") or ""), head_run)
    if delivery is not None:
        # Persist delivery confirmation with its run; recovery never infers it from a heartbeat.
        intent["delivery"] = dict(delivery)
    if not undelivered_launch_delivery(intent):
        record.undeliverable_launches = 0
    intent["launched"] = True
    record.launch_intent = intent
    records[ref] = record
    _persist_quietly(runtime, payload, records)


def _remember_head_run(record: DispatcherRecord, role: str, head_run: dict[str, Any] | None) -> None:
    """Put one role's head run on the record; the caller's save makes it durable."""
    if head_run is None or not role:
        return
    setattr(record, role_field(role, "head_run"), dict(head_run))


def _canonical_launch_head_run(
    record: DispatcherRecord,
    role: str,
    intent: dict[str, Any],
    reported: dict[str, Any],
) -> dict[str, Any]:
    """The one post-delivery HeadRun a launch intent may write.

    Every stored and reported copy must describe the same launch identity; a foreign or damaged
    persistent copy raises and is never reconstructed.
    """
    values: list[dict[str, Any]] = []
    stored = intent.get("head_run")
    if isinstance(stored, dict) and stored.get("run_id"):
        values.append(stored)
    record_run = getattr(record, role_field(role, "head_run"), {}) if role else {}
    if isinstance(record_run, dict) and record_run.get("run_id"):
        values.append(record_run)
    values.append(reported)
    # Apply canonical merge only to source-bearing Codex runs.
    if not any(_has_provider_source(value) for value in values):
        return dict(reported)
    try:
        current = head_ops.HeadRun.from_json(values[0])
        for value in values[1:]:
            current = _merge_launch_head_runs(current, head_ops.HeadRun.from_json(value))
    except HostError:
        raise
    except (TypeError, ValueError) as exc:
        raise HostError(f"launch HeadRun handoff is unreadable or identity-mismatched: {exc}") from None
    return current.to_json()


def _has_provider_source(value: dict[str, Any]) -> bool:
    policy = value.get("fanout_policy") if isinstance(value, dict) else None
    return isinstance(policy, dict) and isinstance(policy.get("provider_source"), dict)


def launch_left_a_head(record: DispatcherRecord) -> bool:
    """Whether the heartbeat proves this launch's head runs, even when the host reported failure."""
    intent = launch_intent(record)
    if not intent:
        return False
    status = head_process_status(
        str(intent.get("pid_file") or ""), expected=intent_heartbeat_identity(intent)
    )
    return bool(status.get("match"))


def role_field(role: str, suffix: str) -> str:
    return f"{card_kind(role)}_{suffix}"


def clear_launch_intent(record: DispatcherRecord) -> None:
    """Take back an intent whose host call has answered; the caller's save persists it.

    The heartbeat stays on the record as the role's identity: later stops fall back on it when the
    pane handle is missing, as it can be for an adopted head.
    """
    intent = launch_intent(record)
    typed = record.launch_intent.intent
    role = typed.role if typed is not None else str(intent.get("role") or "")
    pid_file = typed.pid_file if typed is not None else str(intent.get("pid_file") or "")
    if role and pid_file:
        setattr(record, role_field(role, "pid_file"), pid_file)
    record.launch_intent = {}


def forget_role_head(record: DispatcherRecord, role: str) -> None:
    """Drop every pointer to one role's head, once it is confirmed gone."""
    role = card_kind(role)
    if role == REVIEW_ROLE:
        record.review_handle = ""
        record.review_leaf = ""
        record.review_pid_file = ""
        return
    record.handle = ""
    record.worker_leaf = ""
    record.worker_pid_file = ""
    record.worker_continuation.drop_session()


def mark_launch_aborted(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, DispatcherRecord],
    ref: str,
    record: DispatcherRecord,
    exc: HeadLaunchAborted,
) -> None:
    """Keep the intent and its pane, run and delivery evidence when bring-up fails after opening a pane.

    A live, writable head may still have received no prompt, so the next tick reads that evidence.
    """
    intent = dict(launch_intent(record))
    if not intent:
        return
    remember_launch_delivery(intent, getattr(exc, "evidence", None))
    if exc.handle:
        intent["handle"] = exc.handle
    if exc.leaf:
        intent["leaf"] = exc.leaf
    if exc.head_run:
        # Preserve the live spawned run for adoption rather than reconstructing it.
        intent["head_run"] = dict(exc.head_run)
        _remember_head_run(record, str(intent.get("role") or ""), exc.head_run)
    intent["aborted"] = True
    record.launch_intent = intent
    records[ref] = record
    _persist_quietly(runtime, payload, records)


def launch_aborted(*, step: str, ref: str, attempt_id: str, role: str, reason: str) -> dict[str, Any]:
    """The outcome of a bring-up that may have left a head running and could not confirm it."""
    return {
        "status": "degraded",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": f"{role}-launch-aborted",
        "reason": f"launch may have left a head running: {reason}",
    }


def role_label(role: str) -> str:
    """The operator-facing name of this role's head."""
    return head_role(card_kind(role))


def pane_state_label(readiness: str) -> str:
    return PANE_STATE_LABELS.get(readiness, readiness or "not ready")


# Classify shared worker/reviewer bring-up failures as infrastructure unless the card contract failed.
FAILURE_CLASS_INFRASTRUCTURE = "infrastructure"
FAILURE_CLASS_TASK = "task"
# Refused before any bring-up: no host failed and no attempt ran.
FAILURE_CLASS_ADMISSION = "admission"

CAUSE_LAUNCH_ABORTED = "launch_aborted"
CAUSE_HOST_UNAVAILABLE = "host_unavailable"
CAUSE_WORKSPACE_CONTRACT = "workspace_contract"
# The card names an integration base this project cannot integrate into: a card contract no host repairs.
CAUSE_BASE_BRANCH_CONTRACT = "base_branch_contract"
# The card names a project the instance does not enable for workloads.
CAUSE_PROJECT_NOT_ENABLED = "project_not_enabled"
CAUSE_ADMISSION_REFUSED = "admission_refused"
BRING_UP_CAUSE_CLASSES = {
    CAUSE_LAUNCH_ABORTED: FAILURE_CLASS_INFRASTRUCTURE,
    CAUSE_HOST_UNAVAILABLE: FAILURE_CLASS_INFRASTRUCTURE,
    CAUSE_WORKSPACE_CONTRACT: FAILURE_CLASS_TASK,
    CAUSE_BASE_BRANCH_CONTRACT: FAILURE_CLASS_TASK,
    CAUSE_PROJECT_NOT_ENABLED: FAILURE_CLASS_TASK,
    CAUSE_ADMISSION_REFUSED: FAILURE_CLASS_ADMISSION,
}
STAGE_CLAIM = "claim"
STAGE_RESPAWN = "respawn"
STAGE_REWORK = "rework"
STAGE_REVIEW = "review"
BRING_UP_STAGES = (STAGE_CLAIM, STAGE_RESPAWN, STAGE_REWORK, STAGE_REVIEW)

# Durable action tokens retain task-class spelling and mark infrastructure failures.
INFRASTRUCTURE_ACTION_TOKEN = "infrastructure"


def infrastructure_action(action: str) -> str:
    """`review-blocked` -> `review-infrastructure-blocked`. Idempotent."""
    if f"-{INFRASTRUCTURE_ACTION_TOKEN}-" in f"-{action}-":
        return action
    suffix = "-blocked"
    if action.endswith(suffix):
        return f"{action[: -len(suffix)]}-{INFRASTRUCTURE_ACTION_TOKEN}{suffix}"
    return f"{action}-{INFRASTRUCTURE_ACTION_TOKEN}"


def bring_up_blocked_action(action: str, failure: BringUpFailure) -> str:
    """The transition action token of a blocked bring-up, per its class."""
    return infrastructure_action(action) if failure.infrastructure else action


def bring_up_terminal_reason(failure: BringUpFailure) -> str:
    """The forward taxonomy reason for a classified bring-up failure."""
    return "infrastructure" if failure.infrastructure else "task_contract"


def bring_up_failure_class(request_id: str) -> str:
    """The class of a blocked bring-up, read back from its transition's request id."""
    return (
        FAILURE_CLASS_INFRASTRUCTURE
        if f"-{INFRASTRUCTURE_ACTION_TOKEN}-blocked" in request_id
        else FAILURE_CLASS_TASK
    )


@dataclass(frozen=True)
class BringUpFailure:
    """The typed description of one bring-up that produced no head."""

    failure_class: str
    cause: str
    stage: str
    role: str
    attempt_id: str
    detail: str

    @property
    def infrastructure(self) -> bool:
        return self.failure_class == FAILURE_CLASS_INFRASTRUCTURE

    def evidence(self) -> dict[str, Any]:
        """What did not come up, at which step, under which attempt."""
        evidence: dict[str, Any] = {
            "failure_class": self.failure_class,
            "cause": self.cause,
            "stage": self.stage,
            "head": role_label(self.role),
            "attempt_id": self.attempt_id,
            "detail": self.detail,
        }
        return evidence

    def clause(self) -> str:
        """The sentence that names the class, identical on the card and in the tick."""
        if self.failure_class == FAILURE_CLASS_ADMISSION:
            return (
                f"[admission outcome: class={self.failure_class}, cause={self.cause}, "
                f"stage={self.stage}, head={role_label(self.role)}] no head was started, "
                "so this is not a host failure."
            )
        verdict = (
            f"the {role_label(self.role)} head never came up, so this is not a verdict about the card"
            if self.infrastructure
            else f"this card's own {role_label(self.role)} bring-up contract is what failed"
        )
        return (
            f"[bring-up outcome: class={self.failure_class}, cause={self.cause}, "
            f"stage={self.stage}, head={role_label(self.role)}, "
            f"attempt={self.attempt_id or '(unknown)'}] {verdict}."
        )

    def outcome_fields(self, reason: str) -> dict[str, Any]:
        """The tick outcome's fields, carrying the card's exact reason string."""
        return {
            "failure_class": self.failure_class,
            "failure_cause": self.cause,
            "failure_reason": reason,
            "bring_up": self.evidence(),
        }


def classify_bring_up_failure(
    exc: BaseException | None,
    record: DispatcherRecord | None,
    role: str,
    *,
    stage: str,
    attempt_id: str,
    detail: str = "",
) -> BringUpFailure:
    """Classify a bring-up failure from its exception or an explicit preflight refusal.

    An unrecognized `bring_up_cause` is not proof of a card fault: it reads as host unavailable.
    """
    cause = ""
    if isinstance(exc, HeadLaunchAborted):
        cause = CAUSE_LAUNCH_ABORTED
    else:
        declared = str(getattr(exc, "bring_up_cause", "") or "")
        cause = declared if declared in BRING_UP_CAUSE_CLASSES else CAUSE_HOST_UNAVAILABLE
    text = detail or (scrub_host_output(str(exc)) if exc is not None else "")
    return BringUpFailure(
        failure_class=BRING_UP_CAUSE_CLASSES[cause],
        cause=cause,
        stage=stage if stage in BRING_UP_STAGES else STAGE_CLAIM,
        role=role,
        attempt_id=attempt_id,
        detail=text,
    )


def bring_up_blocked_reason(
    default: str,
    exc: Exception,
    *,
    failure: BringUpFailure,
) -> str:
    """The card's Blocked reason for a bring-up that will not be retried.

    `failure` is required so the card, the tick outcome and the request id name one class.
    """
    return f"{default}: {scrub_host_output(str(exc))}\n{failure.clause()}"


def head_stop_unconfirmed(*, step: str, ref: str, attempt_id: str, role: str, reason: str) -> dict[str, Any]:
    """The outcome of a tick that refused to launch because the previous head's stop was not confirmed."""
    return {
        "status": "degraded",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": f"{role}-stop-unconfirmed",
        "reason": f"the previous head could not be confirmed stopped: {reason}",
    }


def stop_card_heads(
    runtime: Any, record: DispatcherRecord, ref: str, *, step: str, attempt_id: str
) -> dict[str, Any] | None:
    """Stop both heads of a card about to go Blocked, or answer with the refusal.

    Drop the record only after None. A legacy record's heads cannot be stopped here or by a retry,
    so its card still goes to Blocked.
    """
    try:
        runtime.host.stop_workspace(record)
    except LegacyDispatcherRecord:
        return None
    except HostError as exc:
        return head_stop_unconfirmed(
            step=step,
            ref=ref,
            attempt_id=record.attempt_id or attempt_id,
            role="head",
            reason=scrub_host_output(str(exc)),
        )
    return None


def launch_intent_unwritable(
    *, step: str, ref: str, attempt_id: str, role: str, reason: str
) -> dict[str, Any]:
    """The outcome of a tick that refused to launch because it could not record the launch."""
    return {
        "status": "degraded",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": attempt_id,
        "action": f"{role}-launch-intent-unwritable",
        "reason": f"launch intent could not be persisted: {reason}",
    }


def launch_intent_liveness(intent: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    """Whether the head this intent was written for is running, and on what evidence.

    `pid_known: False` means an unreadable heartbeat, which reads as alive until grace has passed.
    """
    now = time.time() if now is None else now
    typed = LaunchIntent.from_json(intent)
    pid_file = typed.pid_file if typed is not None else str(intent.get("pid_file") or "")
    expected = intent_heartbeat_identity(intent)
    status = head_process_status(pid_file, expected=expected)
    # Heal only empty-leaf pre-bind heartbeats; never overwrite a foreign leaf.
    record = status.get("record") if isinstance(status.get("record"), dict) else {}
    leaf = str(expected.get("leaf") or "")
    if status.get("state") == "identity-mismatch" and leaf and not str(record.get("leaf") or ""):
        base_expected = {name: str(expected.get(name) or "") for name in ("run_id", "role", "task")}
        bind_head_heartbeat(pid_file, expected=base_expected, leaf=leaf)
        status = head_process_status(pid_file, expected=expected)
    if status.get("state") == "identity-mismatch":
        return {"alive": False, "pid_known": True, "identity_mismatch": True}
    if status.get("known"):
        return {"alive": bool(status.get("match")), "pid_known": True}
    started_at = typed.at if typed is not None else float(intent.get("at") or 0.0)
    if started_at and now - started_at <= initial_output_stall_seconds():
        return {"alive": True, "pid_known": False}
    return {"alive": False, "pid_known": False}


def resolve_launch_intent(
    runtime: Any,
    task: dict[str, Any],
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
) -> dict[str, Any] | None:
    """Settle an unresolved bring-up before the tick acts on this card.

    None means nothing is pending or the launch left nothing running, so the ordinary path proceeds.
    """
    ref = task["ref"]
    record = records.get(ref)
    if record is None:
        return None
    intent = launch_intent(record)
    if not intent:
        return None
    role = str(intent.get("role"))
    step = "review" if role == REVIEW_ROLE else "advance"
    liveness = launch_intent_liveness(intent)
    if liveness.get("identity_mismatch"):
        # A live process that is not this launch can be neither signalled nor attributed to this
        # HeadRun, and a replacement over the still-owned pane would be as unsafe.
        return {
            "status": "degraded",
            "step": step,
            "pilot_ref": ref,
            "attempt_id": record.attempt_id,
            "action": f"{role}-heartbeat-identity-mismatch",
            "head": str(intent.get("head") or ""),
            "reason": "launch heartbeat names a live process with a mismatching launch identity",
        }
    if role == REVIEW_ROLE and liveness["alive"]:
        # Shared reviewer liveness comes before grace, backoff, pending receipt and adoption, any of
        # which would return in its place. Delayed import avoids the review launch-intent cycle.
        from ummanu.dispatch.review import reviewer_pending_liveness

        settled = reviewer_pending_liveness(runtime, task, records, payload, record, intent, step)
        if settled is not None:
            return settled
        intent = launch_intent(record)
    if liveness["alive"] and not liveness["pid_known"]:
        # Leave a starting head alone until its heartbeat grace resolves.
        return {
            "status": "skipped",
            "step": step,
            "pilot_ref": ref,
            "attempt_id": record.attempt_id,
            "action": f"{role}-launch-pending",
            "head": str(intent.get("head") or ""),
            "reason": "a launch intent is still within its grace window and has written no pid yet",
        }
    if not liveness["alive"]:
        failure = stop_launch_intent(runtime, record, intent, role)
        if failure is None:
            keep_reserved_round(runtime, record, intent)
        _persist_quietly(runtime, payload, records)
        if failure is not None:
            return head_stop_unconfirmed(
                step=step,
                ref=ref,
                attempt_id=record.attempt_id,
                role=role,
                reason=failure,
            )
        return None
    if role == REVIEW_ROLE and undelivered_launch_delivery(intent):
        # Delayed import avoids the review launch-intent cycle.
        from ummanu.dispatch.review import retry_busy_reviewer_launch_delivery

        deferred = retry_busy_reviewer_launch_delivery(runtime, task, records, payload, record, intent, step)
        if deferred is not None:
            return deferred
        intent = launch_intent(record)
    return _adopt_launch_intent(runtime, task, records, payload, record, intent, role, step)


def _retained_worker_kept_for_review(runtime: Any, record: DispatcherRecord, intent: dict[str, Any]) -> bool:
    """Whether an adopted reviewer keeps its previously retained worker.

    Requires a completed production handoff and a worker confirmed stopped or still suspended;
    the caller stops the worker otherwise.
    """
    if not launch_delivery(intent).get("handoff") or not record.worker_continuation.retained:
        return False
    try:
        if not runtime.host.worker_retained_vanished(record):
            runtime.host.confirm_worker_retained(record)
    except HostError:
        return False
    return True


def keep_reserved_round(runtime: Any, record: DispatcherRecord, intent: dict[str, Any]) -> None:
    """Consume the round an abandoned rework launch reserved, so rework never resumes in its red round."""
    if str(intent.get("role") or "") == REVIEW_ROLE:
        return
    reserved = int(intent.get("round") or 0)
    if not intent.get("opens_round") or not reserved or record.attempt_round == reserved:
        return
    runtime.open_worker_round(record, round_number=reserved)
    # The state the rework bring-up would have written: the wait watchdog relaunches in this round.
    record.state = "claimed"


def stop_launch_intent(
    runtime: Any, record: DispatcherRecord, intent: dict[str, Any], role: str
) -> str | None:
    """Stop a launch's residual head and remove its intent if confirmed, else return the reason.

    Identity survives a refused stop, so no second process opens in the same workspace.
    """
    _remember_launch_identity(record, intent, role)
    handle = getattr(record, "review_handle" if role == REVIEW_ROLE else "handle", "")
    leaf = getattr(record, "review_leaf" if role == REVIEW_ROLE else "worker_leaf", "")
    pid_file = getattr(record, role_field(role, "pid_file"), "")
    # Workspace alone proves no head; a readable heartbeat is required.
    status = head_process_status(pid_file, expected=intent_heartbeat_identity(intent))
    if status.get("state") == "identity-mismatch":
        return "launch heartbeat names a live process with a mismatching launch identity"
    named = bool(handle or leaf) or bool(status.get("known"))
    try:
        if role == REVIEW_ROLE and named:
            # `dispatch.review` imports this module, so a top-level import would be a cycle.
            from ummanu.dispatch.review import end_review_pane

            end_review_pane(runtime.host, record, STOPPED_BY_LAUNCH_RECOVERY)
        elif named:
            runtime.host.stop_head(record, WORKER_ROLE, STOPPED_BY_LAUNCH_RECOVERY)
            forget_role_head(record, WORKER_ROLE)
        else:
            # A launch with neither pane nor heartbeat can only be settled by its workspace.
            runtime.host.stop_workspace(record)
            forget_role_head(record, WORKER_ROLE)
            forget_role_head(record, REVIEW_ROLE)
    except HostError as exc:
        return f"{type(exc).__name__}: {exc}"
    record.launch_intent = {}
    return None


def _remember_launch_identity(record: DispatcherRecord, intent: dict[str, Any], role: str) -> None:
    """Put the launch's own identity on the record, so the stop paths can reach its head."""
    pid_file = str(intent.get("pid_file") or "")
    handle = str(intent.get("handle") or "")
    leaf = str(intent.get("leaf") or "")
    # A first claim writes its intent before the record knows its workspace, which the stop needs.
    record.workspace = record.workspace or str(intent.get("workspace") or "")
    if pid_file:
        setattr(record, role_field(role, "pid_file"), pid_file)
    if role == REVIEW_ROLE:
        record.review_handle = record.review_handle or handle
        record.review_leaf = record.review_leaf or leaf
    else:
        record.handle = record.handle or handle
        record.worker_leaf = record.worker_leaf or leaf
    stored_run = intent.get("head_run")
    if not isinstance(stored_run, dict) or not stored_run.get("run_id"):
        # Rebuild the intent's exact HeadRun before a fenced recovery stop.
        run_id = str(intent.get("run_id") or "")
        task = str(intent.get("task") or "")
        task_kind, separator, task_ref = task.partition(":")
        if run_id and separator and task_kind == "card" and task_ref:
            stored_run = head_ops.HeadRun(
                run_id=run_id,
                spec=head_ops.HeadSpec(profile_id=str(intent.get("head") or "unknown"), adapter="unknown"),
                workspace=record.workspace,
                task_ref=head_ops.TaskRef.card(task_ref),
                handle=handle,
                leaf=leaf,
                pid_file=pid_file,
            ).to_json()
    _remember_head_run(record, role, stored_run if isinstance(stored_run, dict) else None)


def _adopt_launch_intent(
    runtime: Any,
    task: dict[str, Any],
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    record: DispatcherRecord,
    intent: dict[str, Any],
    role: str,
    step: str,
) -> dict[str, Any]:
    """Adopt an interrupted launch as this card's head for its role.

    The durable HeadRun is restored first. A reviewer is adopted only after its worker is retained or
    confirmed stopped, and the intent is kept until routing is recorded.
    """
    ref = task["ref"]
    undelivered = undelivered_launch_delivery(intent)
    if undelivered:
        return refuse_undelivered_launch(
            runtime, payload, records, task, record, intent, role, step, undelivered
        )
    record.undeliverable_launches = 0
    launched_at = float(intent.get("at") or 0.0) or time.time()
    record.workspace = record.workspace or str(intent.get("workspace") or "")
    handle = str(intent.get("handle") or "")
    leaf = str(intent.get("leaf") or "")
    stored_run = intent.get("head_run")
    if not isinstance(stored_run, dict) or not stored_run.get("run_id"):
        # Recover a pre-pane failure with its intent's fixed run identity.
        run_id = str(intent.get("run_id") or "")
        if run_id:
            stored_run = head_ops.HeadRun(
                run_id=run_id,
                spec=head_ops.HeadSpec(profile_id=str(intent.get("head") or "unknown"), adapter="unknown"),
                workspace=record.workspace,
                task_ref=head_ops.TaskRef.card(ref),
                handle=handle,
                leaf=leaf,
                pid_file=str(intent.get("pid_file") or ""),
            ).to_json()
    _remember_head_run(record, role, stored_run if isinstance(stored_run, dict) else None)
    if role == REVIEW_ROLE:
        # Stop the worker before reviewer adoption; refusal preserves the intent.
        record.review_handle = handle
        record.review_leaf = leaf
        record.review_pid_file = str(intent.get("pid_file") or "")
        # A handoff finished over several ticks ends as `start_review` does: a worker confirmed
        # suspended stays so for the red verdict to continue. Anything less certain is stopped.
        kept = _retained_worker_kept_for_review(runtime, record, intent)
        if not kept:
            try:
                runtime.host.freeze_worker(record)
            except HostError as exc:
                _persist_quietly(runtime, payload, records)
                return head_stop_unconfirmed(
                    step=step,
                    ref=ref,
                    attempt_id=record.attempt_id,
                    role=WORKER_ROLE,
                    reason=f"{type(exc).__name__}: {exc}",
                )
            forget_role_head(record, WORKER_ROLE)
        record.state = "reviewing"
        record.review_infra_failures = 0
        record.review_infra_error = ""
        record.review_started_at = record.review_progress_at = launched_at
        if not record.review_commit:
            # The worker is down and the reviewer writes no commits, so HEAD is still the sha the
            # launch pinned, which the merge gate needs to accept the verdict.
            record.review_commit = runtime.host.head_commit(record)
        deferred = _record_adopted_routing(runtime, task, records, payload, record, intent, role, step)
        if deferred is not None:
            return deferred
        if role == WORKER_ROLE:
            attempt_accounting.persist_outcome_round_context(runtime, task, record, phase="worker")
        clear_launch_intent(record)
    else:
        record.state = "claimed"
        reserved = int(intent.get("round") or 0)
        if intent.get("opens_round") and reserved:
            # The adopted head belongs to the round its rework reserved. Opening it keeps its routing
            # and verdict apart from the round the red result closed.
            runtime.open_worker_round(record, round_number=reserved)
        # Often empty: the tick can die before the host answers. Later stops then address this head by
        # the heartbeat `clear_launch_intent` keeps.
        record.handle = handle
        record.worker_leaf = leaf
        record.worker_started_at = record.worker_progress_at = launched_at
        deferred = _record_adopted_routing(runtime, task, records, payload, record, intent, role, step)
        if deferred is not None:
            return deferred
        if role == WORKER_ROLE:
            attempt_accounting.persist_outcome_round_context(runtime, task, record, phase="worker")
        clear_launch_intent(record)
    records[ref] = record
    _persist_quietly(runtime, payload, records)
    return {
        "status": "ok",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": record.attempt_id,
        "action": f"{role}-launch-adopted",
        "head": str(intent.get("head") or ""),
        "reason": "a launch intent was left by a tick that did not finish; its head is alive",
    }


def stop_undeliverable_launch(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, DispatcherRecord],
    task: dict[str, Any],
    record: DispatcherRecord,
    intent: dict[str, Any],
    role: str,
    step: str,
    *,
    readiness: str,
    attempts: int,
    reason: str,
) -> dict[str, Any]:
    """Stop a head that never accepted its pointer and charge the launch against its retry limit.

    Only a confirmed stop releases the intent; otherwise no second head may open beside the first.
    """
    ref = task["ref"]
    failure = stop_launch_intent(runtime, record, intent, role)
    records[ref] = record
    if failure is not None:
        _persist_quietly(runtime, payload, records)
        return head_stop_unconfirmed(
            step=step, ref=ref, attempt_id=record.attempt_id, role=role, reason=failure
        )
    keep_reserved_round(runtime, record, intent)
    if role == REVIEW_ROLE and record.gate_state == "green":
        # Only a confirmed stop qualifies for the same hold as a reviewer that never started.
        from ummanu.dispatch.review import review_infrastructure_failure

        outcome = review_infrastructure_failure(
            runtime,
            task,
            records,
            record,
            record.attempt_id,
            payload=payload,
            reason=reason,
            outcome_reason=reason,
        )
        if outcome["status"] == "blocked":
            return outcome
    else:
        record.undeliverable_launches += 1
        if record.undeliverable_launches >= MAX_UNDELIVERABLE_LAUNCHES:
            reason = (
                f"{role_label(role)} infrastructure failed on {record.undeliverable_launches} "
                f"consecutive launches: {reason}"
            )
            attempt_accounting.terminal_effect(
                runtime,
                task,
                record,
                target=CardState.BLOCKED,
                reason=reason,
                request_id=attempt_request_id(
                    record.attempt_id,
                    infrastructure_action(f"{role}-launch-blocked"),
                    ref,
                    wait_cycle_token(record),
                ),
                terminal_state="blocked",
                disposition="blocked",
                blocked_reason="infrastructure",
            )
            runtime.save_records(payload, records)
            return {"status": "blocked", "step": step, "pilot_ref": ref, "reason": reason}
        _persist_quietly(runtime, payload, records)
    return {
        "status": "degraded",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": record.attempt_id,
        "action": f"{role}-launch-undeliverable",
        "head": str(intent.get("head") or ""),
        "readiness": readiness,
        "attempts": attempts,
        "reason": f"{reason}; it has been stopped and the launch is made again",
    }


def refuse_undelivered_launch(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, DispatcherRecord],
    task: dict[str, Any],
    record: DispatcherRecord,
    intent: dict[str, Any],
    role: str,
    step: str,
    undelivered: dict[str, Any],
) -> dict[str, Any]:
    """Do not adopt a head whose prompt delivery was refused or unconfirmed.

    Until acceptance nothing is routed, frozen, transitioned or consumed. After
    LAUNCH_DELIVERY_MAX_ATTEMPTS the head is stopped through its intent.
    """
    ref = task["ref"]
    attempts = int(undelivered.get("attempts") or 0)
    state = str(undelivered.get("state") or "")
    head = str(intent.get("head") or "")
    now = time.time()
    if attempts >= LAUNCH_DELIVERY_MAX_ATTEMPTS:
        return stop_undeliverable_launch(
            runtime,
            payload,
            records,
            task,
            record,
            intent,
            role,
            step,
            readiness=state,
            attempts=attempts,
            reason=(
                f"the {role_label(role)} head never accepted its pointer in {attempts} attempts "
                f"({pane_state_label(state)})"
            ),
        )
    next_at = float(undelivered.get("next_at") or 0.0)
    if next_at and now < next_at:
        return {
            "status": "degraded",
            "step": step,
            "pilot_ref": ref,
            "attempt_id": record.attempt_id,
            "action": f"{role}-launch-undelivered",
            "head": head,
            "readiness": state,
            "attempts": attempts,
            "reason": (
                f"the {role_label(role)} launch is alive but its pointer was never accepted "
                f"({pane_state_label(state)}); the next attempt is due in "
                f"{max(0, int(next_at - now))}s"
            ),
        }
    evidence = undelivered.get("evidence")
    delay = defer_launch_delivery(
        record,
        dict(evidence) if isinstance(evidence, dict) else {},
        state=state or READINESS_BLOCKED,
        now=now,
    )
    records[ref] = record
    _persist_quietly(runtime, payload, records)
    return {
        "status": "degraded",
        "step": step,
        "pilot_ref": ref,
        "attempt_id": record.attempt_id,
        "action": f"{role}-launch-undelivered",
        "head": head,
        "readiness": state,
        "attempts": attempts + 1,
        "reason": (
            f"a live {role_label(role)} head is not a delivered pointer: the composer never "
            f"accepted it ({pane_state_label(state)}), so the launch is not adopted as a claim; "
            f"attempt {attempts + 1} of {LAUNCH_DELIVERY_MAX_ATTEMPTS} waits {delay}s"
        ),
    }


def _record_adopted_routing(
    runtime: Any,
    task: dict[str, Any],
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    record: DispatcherRecord,
    intent: dict[str, Any],
    role: str,
    step: str,
) -> dict[str, Any] | None:
    """Record an adopted head's durable routing identity, returning an outcome on failure."""
    ref = task["ref"]
    run = intent.get("run") if isinstance(intent.get("run"), dict) else None
    try:
        if role == REVIEW_ROLE:
            runtime.record_review_routing(task, record, run)
        else:
            runtime.record_worker_routing(task, record, run)
    except Exception as exc:  # noqa: BLE001 — any journal refusal, whatever the plane called it
        records[ref] = record
        _persist_quietly(runtime, payload, records)
        return {
            "status": "degraded",
            "step": step,
            "pilot_ref": ref,
            "attempt_id": record.attempt_id,
            "action": f"{role}-launch-adopt-deferred",
            "head": str(intent.get("head") or ""),
            "reason": f"the adopted head could not be recorded in the routing journal: {exc}",
        }
    return None


def _persist_quietly(runtime: Any, payload: dict[str, Any], records: dict[str, DispatcherRecord]) -> bool:
    """Flush records without raising, since a head already runs; the tick's final save stays responsible."""
    try:
        runtime.save_records(payload, records)
    except STORAGE_ERRORS:
        return False
    return True
