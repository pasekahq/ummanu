"""Observer bring-up support.

Head choice, launch intents and launch deferral. The launch itself is in `observer_bringup`.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from ummanu.dispatch.observer_audit import (
    _with_audit,
    observer_request_id,
    reconcile_outcome,
    record_event,
)
from ummanu.dispatch.observer_head import (
    EVENT_DEFERRED,
    OBSERVER_ROLE,
    _observer_launch_backoff,
    _persist_quietly,
)
from ummanu.dispatch.observer_prompt import OBSERVER_SKILL
from ummanu.dispatch.observer_state import (
    DeliveryStage,
    ObserverDelivery,
    ObserverRecord,
    ObserverWakeLiveness,
    put_observers,
)
from ummanu.dispatch.types import HostError
from ummanu.kernel.errors import TaskError
from ummanu.role_skills import skill_delivery
from ummanu.runtime import head as head_ops
from ummanu.runtime.head.identity import current_boot_id
from ummanu.sprint_observer import (
    KIND_HEAD,
    KIND_NONE,
    REASON_UNKNOWN_PROFILE,
    ObserverMetadataError,
    executable_observer,
)

# The deferral a drain writes on an open sprint's record. Nothing failed: the launch waits for the
# resume, and the fence reads exactly this reason to tell that apart from a failed bring-up.
DRAIN_DEFERRED_REASON = "pipeline is draining"


def _bring_up_request_id(ref: str, generation: str, attempt: int) -> str:
    """The id `_launch_observer` gave attempt number `attempt`. The first one is a launch."""
    return observer_request_id("relaunch" if attempt > 1 else "launch", ref, generation, attempt)


def _abandon_launch_intent(runtime: Any, ref: str, record: ObserverRecord) -> None:
    """Settle an intent whose head cannot be found alive.

    An already committed attempt is spent; a pending-only attempt retries under
    its original identity. Close possible workspace residue before relaunch.
    """
    attempt = record.pending_launch
    record.state = "pending"
    record.state_reason = ""
    record.pending_launch = 0
    if not attempt:
        return
    request_id = _bring_up_request_id(ref, record.generation, attempt)
    audit = getattr(runtime, "audit", None)
    if audit is None:
        return
    try:
        committed = audit.committed_event(request_id) is not None
    except Exception:  # noqa: BLE001 - observer bookkeeping never fails the tick
        committed = False
    if committed:
        record.launches = max(record.launches, attempt)


def observer_decision(runtime: Any, sprint: dict[str, Any]) -> dict[str, Any]:
    """Resolve the observer profile declared by this sprint.

    Accept an existing registered head or an explicit 'none'. Never fall back to
    role defaults; reject absent, unreadable, provenance-only or unknown metadata.
    """
    value = executable_observer(sprint)
    if value["kind"] == KIND_NONE:
        return {"kind": KIND_NONE, "head": "", "value": value}
    head = str(value["profile"])
    try:
        runtime.catalog.observer_profile(head)
    except (HostError, TaskError) as exc:
        raise ObserverMetadataError(
            REASON_UNKNOWN_PROFILE,
            f"sprint {sprint.get('ref') or '?'} declares observer head {head!r}, which this "
            f"installation cannot resolve: {getattr(exc, 'message', str(exc))}",
        ) from None
    return {"kind": KIND_HEAD, "head": head, "value": value}


def _role_default_observer_head(runtime: Any) -> str:
    """The registry's observer default, for a record filled in without a sprint to read.

    Empty when the registry cannot answer; the launch path reports the same failure properly.
    """
    try:
        return runtime.catalog.observer_head()
    except HostError:
        return ""


def _observer_head_or_blank(runtime: Any, sprint: dict[str, Any] | None = None) -> str:
    """The head to fill a record with, without deciding anything the launch has to decide again.

    Corruption is not reported here: the fence and the launch path are where an unusable observer
    is answered for.
    """
    if sprint is not None:
        try:
            decision = observer_decision(runtime, sprint)
        except ObserverMetadataError:
            return ""
        return str(decision.get("head") or "")
    return _role_default_observer_head(runtime)


def observer_skill_delivery(runtime: Any, head: str) -> dict[str, Any]:
    """Whether the observer skill is in the shell this head runs in.

    The shell is the head's own adapter, read from the same registry the launch command is rendered
    from. A registry that cannot name the adapter reads as undelivered — a head brought up without
    its instructions is worse than a sprint that waits for the next tick.
    """
    try:
        shell = str(runtime.catalog.observer_run(head).adapter or "")
    except (HostError, TaskError) as exc:
        return {
            "delivered": False,
            "paths": [],
            "reason": f"the shell of head {head!r} could not be resolved: "
            f"{getattr(exc, 'message', str(exc))}",
        }
    if not shell:
        return {
            "delivered": False,
            "paths": [],
            "reason": f"head {head!r} names no adapter, so its shell is unknown",
        }
    return skill_delivery(OBSERVER_ROLE, OBSERVER_SKILL, shell)


def _declared_head(runtime: Any, ref: str) -> str:
    """The profile one open sprint declares, read live. Raises rather than substituting one."""
    sprint = runtime.sprints.show(ref, include_cards=False, include_resume_freshness=False)
    decision = observer_decision(runtime, sprint)
    if decision["kind"] == KIND_NONE:
        raise ObserverMetadataError(
            "observer_none", f"sprint {ref} declares no observer, so there is no head to launch"
        )
    head = str(decision.get("head") or "")
    if not head:
        raise HostError(f"no observer head could be resolved for sprint {ref}")
    return head


def _write_launch_intent(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    record: ObserverRecord,
    head: str,
    attempt: int,
    *,
    launch_head: str = "",
) -> str | None:
    """Persist the observer launch intent before calling the host.

    Keep the declared profile and the actual fallback launch profile separate.
    Bind the provider episode to the profile that will run; compute workspace/pid
    identity before the host responds so interrupted launches remain recoverable.
    """
    previous = record.to_json()
    now = time.time()
    try:
        workspace = record.workspace or str(runtime.host.observer_workspace(ref))
        pid_file = record.pid_file or str(runtime.host.observer_pid_file(ref))
    except Exception as exc:  # noqa: BLE001 - observer bookkeeping never fails the tick
        # Without the workspace the head could not be found again, and without the pid file its
        # liveness could not be read: an intent that names neither is not worth launching against.
        return f"{type(exc).__name__}: {exc}"
    run_id = uuid.uuid4().hex
    preflight_run: dict[str, Any] | None = None
    attest = getattr(runtime.host, "preflight_codex_run", None)
    if callable(attest):
        try:
            candidate = attest(
                launch_head or head,
                role=OBSERVER_ROLE,
                workspace=workspace,
                task_ref=head_ops.TaskRef.sprint(ref),
                pid_file=pid_file,
                run_id=run_id,
            )
        except Exception as exc:  # noqa: BLE001 - observer bookkeeping never fails the tick
            return f"codex-fanout-policy: {type(exc).__name__}: {exc}"
        preflight_run = candidate.to_json()
    record.head = head
    record.fallback_head = launch_head if launch_head and launch_head != head else ""
    record.workspace = workspace
    record.pid_file = pid_file
    record.head_run = preflight_run or {"run_id": run_id}
    if record.delivery.stage != DeliveryStage.IDLE and record.wake_liveness.terminal:
        # The old episode remains readable as evidence, but never participates in decisions for
        # the replacement.  Opening the new episode in this launch-intent write means a crash
        # cannot expose the new HeadRun with the retired run's baseline or recovery ladder.
        record.retired_wake_liveness = record.wake_liveness.to_json()
        record.wake_liveness = ObserverWakeLiveness.begin(record.head_run)
    record.pending_launch = attempt
    record.head_possible = True
    record.workspace_live = True
    # The identity is rendered into the command this intent is written for, so a head adopted from
    # the intent is a bound head: the flag belongs to the launch, not to its confirmation.
    record.bound = True
    record.state = "launching"
    record.state_reason = ""
    record.launched_at = now
    record.launched_boot = current_boot_id()
    record.last_action = "launching"
    record.last_action_at = now
    record.deferred_reason = ""
    record.stopped_reason = ""
    record.paused_at = 0.0
    observers[ref] = record
    try:
        put_observers(payload, observers)
        runtime.production_state.save(payload)
    except Exception as exc:  # noqa: BLE001 - observer bookkeeping never fails the tick
        for name, value in previous.items():
            if name == "delivery":
                record.delivery = ObserverDelivery.from_json(value)
            elif name == "wake_liveness":
                record.wake_liveness = ObserverWakeLiveness.from_json(value)
            else:
                setattr(record, name, value)
        # Written only when set, so a previous record without it had none.
        record.fallback_head = str(previous.get("fallback_head") or "")
        return f"{type(exc).__name__}: {exc}"
    return None


def _clear_launch_intent(record: ObserverRecord, *, head_possible: bool) -> None:
    """Take back a launch intent whose host call answered. `head_possible` is what it answered."""
    record.pending_launch = 0
    record.head_possible = head_possible
    record.state = "pending"
    record.state_reason = ""


def _hold_dead_head_bringup(record: ObserverRecord, *, attempts: int) -> None:
    """Stamp the cooldown a successful replacement of a dead head leaves on its record.

    The same two fields every other deferral uses, so there is one bound and one clock, but the
    state is left alone: this head *is* up, and calling it deferred would fence its own sprint's
    cards behind `REASON_DEFERRED` for as long as the cooldown lasts.
    """
    delay = _observer_launch_backoff(attempts)
    record.launch_attempts = attempts
    record.launch_next_at = time.time() + delay
    record.deferred_reason = (
        "the observer head was replaced after its launch identity said it had died; "
        f"another replacement no sooner than {delay}s"
    )


def _defer(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    record: ObserverRecord | None,
    *,
    head: str,
    reason: str,
    action: str = "observer-launch-deferred",
    readiness: dict[str, Any] | None = None,
    keep_state: bool = False,
    retry: bool = True,
) -> dict[str, Any]:
    """Defer launch while preserving the current sprint and intent.

    Change only deferral fields (or preserve state entirely with keep_state).
    Failed launches back off exponentially; deliberate drains retry after drain.
    """
    record = record or ObserverRecord(sprint=ref)
    policy_refusal = reason.startswith("codex-fanout-policy:")
    record.head = record.head or head
    if policy_refusal:
        record.state = "blocked"
        record.state_reason = ""
        retry = False
        action = "codex-fanout-policy-blocked"
    elif not keep_state:
        record.state = "deferred"
        record.state_reason = ""
    if retry:
        record.launch_attempts += 1
        delay = _observer_launch_backoff(record.launch_attempts)
        record.launch_next_at = time.time() + delay
        record.deferred_reason = f"{reason}; retry in {delay}s"
    else:
        record.launch_attempts = 0
        record.launch_next_at = 0.0
        record.deferred_reason = reason
    record.last_action = "launch-deferred"
    record.last_action_at = time.time()
    observers[ref] = record
    audited = record_event(
        runtime,
        EVENT_DEFERRED,
        ref,
        observer_request_id("deferred", ref, record.generation, record.launches),
        {"head": record.head, "reason": record.deferred_reason, "launches": record.launches},
    )
    outcome = reconcile_outcome(
        "blocked" if policy_refusal else "skipped",
        ref,
        action,
        head=record.head,
        reason=record.deferred_reason,
    )
    if policy_refusal:
        outcome["policy_evidence"] = {"kind": "codex_provider_fanout", "state": "unknown"}
    if readiness is not None:
        outcome["readiness"] = readiness
    _persist_quietly(runtime, payload, observers)
    return _with_audit(outcome, audited)
