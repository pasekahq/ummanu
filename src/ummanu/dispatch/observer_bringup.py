"""Observer bring-up: launching the declared head, or adopting one an interrupted launch started."""

from __future__ import annotations

import time
from typing import Any

from ummanu.dispatch.observer_audit import (
    _with_audit,
    commit_event,
    commit_staged_event,
    discard_event,
    reconcile_outcome,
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
    EVENT_LAUNCHED,
    EVENT_RELAUNCHED,
    ObserverLaunchAborted,
    _first_path,
    _head_may_be_running,
    _persist_quietly,
    observer_ack_deadline_seconds,
    observer_alive,
    observer_head_end,
    observer_head_status,
    observer_pid_file,
    stop_observer_head,
)
from ummanu.dispatch.observer_ingress import _bind_codex_provider_ingress
from ummanu.dispatch.observer_launch import (
    _bring_up_request_id,
    _clear_launch_intent,
    _declared_head,
    _defer,
    _write_launch_intent,
    observer_skill_delivery,
)
from ummanu.dispatch.observer_prompt import (
    _observer_comments,
    render_observer_prompt,
)
from ummanu.dispatch.observer_state import (
    DeliveryStage,
    ObserverRecord,
    ObserverWakeLiveness,
    QuietStopJudgement,
)
from ummanu.dispatch.types import HostError
from ummanu.kernel.errors import TaskError
from ummanu.runtime.role_env import observer_binding
from ummanu.sprint_observer import ObserverMetadataError


def _adopt_launch_intent(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    record: ObserverRecord,
) -> dict[str, Any] | None:
    """Recover an interrupted observer launch.

    Adopt a readable live pid with the reserved attempt. Wait through the initial
    heartbeat grace period; otherwise clean up intent residue before relaunch.
    """
    status = observer_head_status(record)
    liveness = observer_alive(record, end=observer_head_end(runtime, record, status), status=status)
    if liveness.get("identity_mismatch"):
        return reconcile_outcome(
            "degraded",
            ref,
            "observer-heartbeat-identity-mismatch",
            head=record.head,
            reason="observer heartbeat names a live process with a mismatching launch identity",
        )
    if not liveness["alive"]:
        return None
    if not liveness["pid_known"]:
        # Left exactly as it is, intent and all: the next tick resolves it once the grace window
        # has either produced a pid or run out.
        return reconcile_outcome(
            "skipped",
            ref,
            "observer-launch-pending",
            head=record.head,
            reason="a launch intent is still within its grace window and has written no pid yet",
            launches=record.launches,
        )
    attempt = record.pending_launch or record.launches or 1
    now = time.time()
    record.launches = max(record.launches, attempt)
    record.pending_launch = 0
    record.head_possible = True
    record.abandoned_handle = False
    record.state = "running"
    record.state_reason = ""
    record.last_action = "adopted"
    record.last_action_at = now
    record.deferred_reason = ""
    observers[ref] = record
    audited = commit_staged_event(runtime, _bring_up_request_id(ref, record.generation, attempt))
    _persist_quietly(runtime, payload, observers)
    return _with_audit(
        reconcile_outcome(
            "ok",
            ref,
            "observer-adopted",
            reason="a launch intent was left by a tick that did not finish; its head is alive",
            head=record.head,
            launches=record.launches,
        ),
        audited,
    )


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
            return reconcile_outcome(
                "degraded",
                ref,
                "observer-wake-liveness-persist-failed",
                head=record.head,
                reason="retiring observer wake-liveness outcome could not be persisted",
            )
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
    outcome = reconcile_outcome(
        "ok",
        ref,
        "observer-relaunched" if relaunch else "observer-launched",
        head=head,
        workspace=record.workspace,
        launches=record.launches,
    )
    if delivery_event_id:
        outcome["delivery_id"] = record.delivery.delivery_id
        outcome["event_id"] = delivery_event_id
    # A failure here is not a lost head: the intent on disk still names this launch, and the next
    # tick adopts the head it started instead of opening a second one.
    if not _persist_quietly(runtime, payload, observers):
        outcome["state"] = "pending"
        outcome["status"] = "degraded"
    return _with_audit(outcome, commit_event(runtime, event))
