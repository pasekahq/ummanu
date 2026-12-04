"""Observer bring-up.

Head choice, launch intents, the launch itself, Codex provider ingress binding and launch deferral.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from ummanu.dispatch.launch import merge_launch_head_run
from ummanu.dispatch.observer_audit import (
    _with_audit,
    commit_event,
    discard_event,
    observer_request_id,
    record_event,
    stage_event,
)
from ummanu.dispatch.observer_delivery import (
    _count_delivery_attempt,
    _count_delivery_failure,
    _defer_delivery,
    _evidence_of,
    _prepare_launch_delivery,
)
from ummanu.dispatch.observer_head import (
    EVENT_DEFERRED,
    EVENT_LAUNCHED,
    EVENT_PROVIDER_FANOUT_BLOCKED,
    EVENT_RELAUNCHED,
    OBSERVER_ROLE,
    ObserverLaunchAborted,
    _first_path,
    _head_may_be_running,
    _observer_launch_backoff,
    _persist_quietly,
    observer_ack_deadline_seconds,
    observer_pid_file,
    stop_observer_head,
)
from ummanu.dispatch.observer_prompt import OBSERVER_SKILL, _observer_comments, render_observer_prompt
from ummanu.dispatch.observer_state import (
    DeliveryStage,
    ObserverDelivery,
    ObserverRecord,
    ObserverWakeLiveness,
    QuietStopJudgement,
    put_observers,
)
from ummanu.dispatch.types import HostError
from ummanu.kernel.errors import TaskError
from ummanu.role_skills import skill_delivery
from ummanu.runtime import head as head_ops
from ummanu.runtime.head.identity import current_boot_id
from ummanu.runtime.role_env import observer_binding
from ummanu.sprint_observer import (
    KIND_HEAD,
    KIND_NONE,
    REASON_UNKNOWN_PROFILE,
    ObserverMetadataError,
    executable_observer,
)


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


def _launch_observer(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    record: ObserverRecord | None,
    *,
    conditional_stop: bool,
    judgement: QuietStopJudgement | None = None,
    pending_event: dict[str, Any] | None = None,
    head: str = "",
) -> dict[str, Any]:
    """Launch the sprint's declared observer profile.

For ordinary rotation use the captured activity-epoch/liveness judgement to
conditionally stop the predecessor; any new work defers replacement.
Emergency replacement stops unconditionally. A conditional stop without its
judgement is a programming error.
    """
    if conditional_stop and judgement is None:
        raise TypeError("a conditional stop is made on the judgement that asked for it")
    record = record or ObserverRecord(sprint=ref)
    relaunch = record.launches > 0
    if not head:
        # The replacement path after a batch of refused wakes gets here without one. It resolves
        # the sprint's declaration again rather than reusing `record.head`: a re-pointed sprint
        # must move its head at the replacement, not keep the profile the first launch picked.
        try:
            head = _declared_head(runtime, ref)
        except ObserverMetadataError as exc:
            return _defer(runtime, payload, observers, ref, record, head="", reason=exc.message)
        except HostError as exc:
            return _defer(runtime, payload, observers, ref, record, head="", reason=str(exc))
    # The declared profile is only the first one to try (ummanu-108): a red resource walks the
    # profile's fallback chain to the other family. `head` stays the declared profile on the record
    # (the fence and the declaration compare against it); `launch_head` is what actually runs.
    choice = runtime.resolve_head(head)
    readiness = choice.readiness
    if not choice.resolved:
        return _defer(
            runtime,
            payload,
            observers,
            ref,
            record,
            head=head,
            reason=(
                f"head resource {readiness.resource} is {readiness.status}: {readiness.reason}"
                if len(choice.rejected) < 2
                else choice.reason
            ),
            readiness=readiness.to_json(),
        )
    launch_head = choice.head
    # A head whose shell has no observer skill would come up with a prompt pointing at a file it
    # cannot open, and would improvise a sprint from the entity alone. The launch waits instead,
    # and the record says exactly which file is missing.
    delivery = observer_skill_delivery(runtime, launch_head)
    if not delivery["delivered"]:
        return _defer(
            runtime,
            payload,
            observers,
            ref,
            record,
            head=head,
            reason=f"observer role skill is not available to this head: {delivery['reason']}",
        )
    if pending_event is not None and record.wake_liveness.bound and not record.wake_liveness.terminal:
        # Every replacement closes the old exact-run episode before the old process is touched.
        # The launch intent below will move this terminal value to audit-only storage and open a
        # fresh episode for the replacement HeadRun in the same durable write as that new binding.
        record.wake_liveness.terminalize(
            "replacement", "observer HeadRun was replaced while its event delivery was pending"
        )
        observers[ref] = record
        if not _persist_quietly(runtime, payload, observers):
            return {
                "status": "degraded",
                "step": "observer-reconcile",
                "sprint": ref,
                "action": "observer-wake-liveness-persist-failed",
                "head": record.head,
                "reason": "retiring observer wake-liveness outcome could not be persisted",
            }
    if _head_may_be_running(record):  # noqa: SIM102 - the inner stop is commented on its own
        # The pid is dead but the pane it ran in can still be there, the shell left behind that
        # `with_pid_heartbeat` exists to tell apart from a live head. Close it before opening the
        # next one, or every respawn leaves a ghost pane in the observer's workspace. A pane that
        # refuses to close parks the relaunch: two heads on one sprint is worse than none.
        #
        # Which stop that is belongs to the caller. The rotation's is conditional: the head is
        # being replaced because it was judged finished, and a delivery that reached it after that
        # judgement would be typed into a pane this line is about to take away, so the head runtime
        # compares the judgement's epoch, and — only for a head the judgement found alive — the turn
        # it may still be holding, under its own lock, and a head that is not quiet after all parks
        # the relaunch instead. An emergency replacement's is not: it is here because the head is
        # stuck, which is exactly the state a conditional stop refuses in.
        if not stop_observer_head(
            runtime,
            record,
            judgement=judgement if conditional_stop else None,
        ):
            return _defer(
                runtime,
                payload,
                observers,
                ref,
                record,
                head=head,
                reason=(
                    "the previous observer head was not quiet, or its terminal could not be stopped"
                    if conditional_stop
                    else "the previous observer head's terminal could not be stopped"
                ),
            )
    try:
        # The prompt is rendered from the sprint as it reads right now, never from a copy taken
        # when the sprint was created: goal, DoD, repositories and current card all move.
        sprint = runtime.sprints.show(ref, include_resume_freshness=False)
        _observer_comments(sprint)
    except (HostError, TaskError) as exc:
        return _defer(
            runtime,
            payload,
            observers,
            ref,
            record,
            head=head,
            reason=f"observer bring-up failed: {getattr(exc, 'message', str(exc))}",
        )
    kind = EVENT_RELAUNCHED if relaunch else EVENT_LAUNCHED
    attempt = record.launches + 1
    request_id = _bring_up_request_id(ref, record.generation, attempt)
    delivery_event_id = ""
    if pending_event is not None:
        # The lifecycle launch is also this event's only permitted observer turn. The delivery
        # intent is saved by `_write_launch_intent` before `prepare_observer` reaches the host.
        delivery_event_id = _prepare_launch_delivery(record, pending_event)
    try:
        # Staged before the host is asked for anything, so a head that comes up while the process
        # dies mid-launch still has its event staged for the stale-staged settlement to pick up.
        event = stage_event(
            runtime,
            kind,
            ref,
            request_id,
            {
                "head": head,
                **({"launched_head": launch_head} if launch_head != head else {}),
                "launches": attempt,
                **(
                    {
                        "delivery_id": record.delivery.delivery_id,
                        "delivery_method": record.delivery.method,
                        "through_event": delivery_event_id,
                    }
                    if delivery_event_id
                    else {}
                ),
            },
        )
    except OSError as exc:
        if delivery_event_id:
            _defer_delivery(record, ref, f"observer launch event could not be staged: {exc}")
        return _defer(
            runtime,
            payload,
            observers,
            ref,
            record,
            head=head,
            reason=f"observer lifecycle event could not be staged: {exc}",
        )
    intent = _write_launch_intent(
        runtime, payload, observers, ref, record, head, attempt, launch_head=launch_head
    )
    if intent is not None:
        # State that cannot be written means no head: a launch nobody can record is exactly how a
        # sprint ends up with two of them.
        discard_event(runtime, request_id)
        if delivery_event_id:
            _defer_delivery(record, ref, "observer launch delivery intent could not be persisted")
        return _defer(
            runtime,
            payload,
            observers,
            ref,
            record,
            head=head,
            reason=f"observer launch intent could not be persisted: {intent}",
        )
    _bind_codex_provider_ingress(runtime, payload, observers, ref, record)
    try:
        launched = runtime.host.prepare_observer(
            sprint,
            launch_head,
            prompt=render_observer_prompt(
                sprint,
                skill_path=_first_path(delivery),
                delivery=record.delivery,
            ),
            # The identity of the head being launched, read off its record: the sprint it is the
            # observer of and the generation that tells this lifecycle of that reference from the
            # previous one. Not `ref` and not the sprint document, so nothing between the record
            # and the head can hand it another sprint's name.
            identity=observer_binding(record.sprint or ref, record.generation),
            heartbeat_run_id=str(record.head_run.get("run_id") or ""),
            # The path the intent above fixed on disk: a record that already names one keeps it.
            recorded_workspace=record.workspace,
        )
    except ObserverLaunchAborted as exc:
        # The bring-up failed with its terminal still up. The staged event is dropped, because no
        # observer was launched, but the handle is kept so the next tick closes that terminal
        # first and only then opens the replacement.
        discard_event(runtime, request_id)
        _clear_launch_intent(record, head_possible=bool(exc.handle))
        if delivery_event_id:
            _defer_delivery(
                record,
                ref,
                f"observer replacement launch failed: {exc}",
                method="launch",
                evidence=dict(exc.evidence),
            )
        elif exc.evidence:
            # No batch was owed, so there is no retry state to write — but a prompt was delivered
            # to that head and did not land, and that is the sprint's evidence either way.
            _count_delivery_failure(
                record.delivery,
                "launch",
                f"observer launch prompt failed: {exc}",
                dict(exc.evidence),
            )
        if exc.handle:
            record.handle = exc.handle
            record.leaf = exc.leaf
            record.workspace = exc.workspace or record.workspace
            record.pid_file = exc.pid_file or record.pid_file
            record.run = exc.run or record.run
            record.abandoned_handle = True
        return _defer(
            runtime,
            payload,
            observers,
            ref,
            record,
            head=head,
            reason=f"observer bring-up failed: {exc}",
        )
    except (HostError, TaskError) as exc:
        # Nothing came up, so the staged event describes a launch that never happened. A host that
        # got as far as opening a terminal reports it as `ObserverLaunchAborted` above, so there is
        # nothing left to close here either.
        discard_event(runtime, request_id)
        _clear_launch_intent(record, head_possible=False)
        if delivery_event_id:
            _defer_delivery(
                record,
                ref,
                f"observer replacement launch failed: {getattr(exc, 'message', str(exc))}",
                method="launch",
                evidence=_evidence_of(exc),
            )
        return _defer(
            runtime,
            payload,
            observers,
            ref,
            record,
            head=head,
            reason=f"observer bring-up failed: {getattr(exc, 'message', str(exc))}",
        )
    now = time.time()
    record.head = head
    record.fallback_head = launch_head if launch_head != head else ""
    record.workspace = str(launched.get("workspace") or "")
    record.handle = str(launched.get("handle") or "")
    record.leaf = str(launched.get("leaf") or "")
    record.pid_file = str(launched.get("pid_file") or observer_pid_file(ref))
    record.run = launched.get("run") if isinstance(launched.get("run"), dict) else {}
    record.head_run = (
        dict(launched["head_run"]) if isinstance(launched.get("head_run"), dict) else record.head_run
    )
    if delivery_event_id and not record.wake_liveness.bound:
        # Non-Codex/fake hosts may only return the complete immutable HeadRun after launch.  Bind
        # the pending delivery now, before this result can be persisted or any next-tick probe can
        # run. Production Codex normally did this in the preflight launch intent above.
        record.wake_liveness = ObserverWakeLiveness.begin(record.head_run)
    # The host has answered, so the create-time pane identity belongs on the durable launch intent
    # before the ordinary state commit below.  A crash in the rest of this branch then adopts this
    # exact pane rather than falling back to the create-time handle or another inventory lookup.
    observers[ref] = record
    _persist_quietly(runtime, payload, observers)
    record.abandoned_handle = False
    record.launches = attempt
    record.pending_launch = 0
    record.bound = True
    record.head_possible = True
    record.workspace_live = True
    record.state = "running"
    record.state_reason = ""
    record.launched_at = now
    record.last_action = "relaunched" if relaunch else "launched"
    record.last_action_at = now
    record.deferred_reason = ""
    record.launch_attempts = 0
    record.launch_next_at = 0.0
    record.stopped_reason = ""
    record.paused_at = 0.0
    if launched.get("prompt_delivered"):
        # Every launch prompt is one launch delivery, batch or no batch. The first launch of a
        # sprint carries no pending event and still puts a prompt in front of a head; a sprint
        # that lost that prompt has to be able to say so at closeout.
        _count_delivery_attempt(record.delivery, "launch")
        evidence = launched.get("delivery_evidence")
        if isinstance(evidence, dict) and evidence:
            record.delivery.last_evidence = dict(evidence)
    if delivery_event_id:
        record.delivery.stage = DeliveryStage.AWAITING_ACK
        record.delivery.sent_at = now
        record.delivery.held_since = now
        record.delivery.deadline = now + observer_ack_deadline_seconds()
        record.delivery.next_at = record.delivery.deadline
        record.delivery.reason = "replacement launch is pending confirmation for an unacknowledged card event"
    observers[ref] = record
    if event is not None:
        event["payload"]["workspace"] = record.workspace
    outcome = {
        "status": "ok",
        "step": "observer-reconcile",
        "sprint": ref,
        "action": "observer-relaunched" if relaunch else "observer-launched",
        "head": head,
        "workspace": record.workspace,
        "launches": record.launches,
    }
    if delivery_event_id:
        outcome["delivery_id"] = record.delivery.delivery_id
        outcome["event_id"] = delivery_event_id
    # A failure here is not a lost head: the intent on disk still names this launch, and the next
    # tick adopts the head it started instead of opening a second one.
    if not _persist_quietly(runtime, payload, observers):
        outcome["state"] = "pending"
        outcome["status"] = "degraded"
    return _with_audit(outcome, commit_event(runtime, event))


def _bind_codex_provider_ingress(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    record: ObserverRecord,
) -> None:
    """Bind the observer's persisted HeadRun to the only provider-event ingress."""
    stored = record.head_run if isinstance(record.head_run, dict) else {}
    if not stored.get("run_id"):
        return
    try:
        run = head_ops.HeadRun.from_json(stored)
    except (head_ops.HeadRunError, head_ops.TaskRefError):
        return
    if run.spec.adapter != "codex" or not isinstance(run.fanout_policy.get("provider_source"), dict):
        return

    def persist(updated: head_ops.HeadRun) -> None:
        if not updated.same_run(run):
            raise HostError("observer provider event writer was handed another HeadRun")
        updated_json = updated.to_json()
        existing = record.head_run if isinstance(record.head_run, dict) else {}
        if existing.get("run_id"):
            updated_json = merge_launch_head_run(existing, updated_json)
        record.head_run = updated_json
        record.workspace = updated.workspace or record.workspace
        record.handle = updated.handle or record.handle
        record.leaf = updated.leaf or record.leaf
        record.pid_file = updated.pid_file or record.pid_file
        observers[ref] = record
        if not _persist_quietly(runtime, payload, observers):
            raise OSError("observer provider event state could not be durably saved")

    def stop(updated: head_ops.HeadRun, reason: str) -> None:
        # ``stop_observer_head`` asks the host to identity-fence the run before it signals or
        # removes the worktree.  A foreign heartbeat is kept on the record and never signalled.
        stop_observer_head(runtime, record)

    def block(evidence: dict[str, Any]) -> None:
        record.state = "blocked"
        record.state_reason = ""
        record.deferred_reason = (
            "Codex provider fan-out policy blocked observer: "
            f"{evidence.get('state') or 'unknown'}; {evidence.get('reason') or 'provider event observed'}"
        )
        record.last_action = "codex-provider-fanout-blocked"
        record.last_action_at = time.time()
        observers[ref] = record
        _persist_quietly(runtime, payload, observers)
        record_event(
            runtime,
            EVENT_PROVIDER_FANOUT_BLOCKED,
            ref,
            observer_request_id("codex-provider-event-blocked", ref, record.generation, record.launches),
            {"policy_evidence": dict(evidence), "head": record.head},
        )

    runtime.host.configure_codex_provider_ingress(run, persist=persist, stop=stop, block=block)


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
    outcome = {
        "status": "blocked" if policy_refusal else "skipped",
        "step": "observer-reconcile",
        "sprint": ref,
        "action": action,
        "head": record.head,
        "reason": record.deferred_reason,
    }
    if policy_refusal:
        outcome["policy_evidence"] = {"kind": "codex_provider_fanout", "state": "unknown"}
    if readiness is not None:
        outcome["readiness"] = readiness
    _persist_quietly(runtime, payload, observers)
    return _with_audit(outcome, audited)
