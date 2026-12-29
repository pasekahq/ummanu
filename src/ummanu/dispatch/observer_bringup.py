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
    """Adopt the live head of an interrupted launch, or hold while its first heartbeat may still come.

    None when the intent has no live head, or one that was never given its launch prompt and would idle
    for good. The caller then abandons the intent; such a live head is marked as an abandoned terminal,
    so it is stopped before a replacement is launched.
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
        # Left as it is, intent and all, until the grace window yields a pid or runs out.
        return reconcile_outcome(
            "skipped",
            ref,
            "observer-launch-pending",
            head=record.head,
            reason="a launch intent is still within its grace window and has written no pid yet",
            launches=record.launches,
        )
    if runtime.host.observer_prompt_unsent(record):
        record.abandoned_handle = True
        return None
    attempt = record.pending_launch or record.launches or 1
    now = time.time()
    record.launches = max(record.launches, attempt)
    record.pending_launch = 0
    record.head_possible = True
    record.abandoned_handle = False
    record.delivery.attempts = 0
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
    """Launch the sprint's declared observer, first stopping any head its record may still have.

    A rotation stops conditionally on the captured judgement, so new work defers the replacement; an emergency
    replacement stops unconditionally. A conditional stop without its judgement is a programming error.
    """
    if conditional_stop and judgement is None:
        raise TypeError("a conditional stop is made on the judgement that asked for it")
    record = record or ObserverRecord(sprint=ref)
    relaunch = record.launches > 0
    if not head:
        # An emergency replacement comes without a head. The declaration is resolved again, never
        # `record.head`: a re-pointed sprint must move its head at the replacement.
        try:
            head = _declared_head(runtime, ref)
        except ObserverMetadataError as exc:
            return _defer(runtime, payload, observers, ref, record, head="", reason=exc.message)
        except HostError as exc:
            return _defer(runtime, payload, observers, ref, record, head="", reason=str(exc))
    # A red resource walks the declared profile's fallback chain. `head` stays the declared profile on the
    # record, which the fence compares against; `launch_head` is what actually runs.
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
    # Without the skill file a head would improvise the sprint from the entity alone, so the launch waits and
    # the record names the missing file.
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
        # The old exact-run episode is closed durably before its process is touched. The launch intent below
        # archives it and opens the replacement's in one write.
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
        # A dead pid can leave its pane up, so close that pane first. One that refuses to close parks the
        # relaunch: two heads on one sprint is worse than none.
        #
        # A rotation's stop is conditional: a delivery that reached the head after it was judged finished
        # would be typed into a pane about to go. An emergency stop is not: a stuck head is exactly what a
        # conditional stop refuses.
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
        # Read live, never from a copy taken when the sprint was created: goal, DoD, repositories and current
        # card all move.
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
        # The launch is also this event's only permitted observer turn. `_write_launch_intent` saves the
        # delivery intent before `prepare_observer` reaches the host.
        delivery_event_id = _prepare_launch_delivery(record, pending_event)
    try:
        # Staged before the host call, so a head that comes up while this process dies still has its event for
        # the stale-staged settlement.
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
        # No durable intent, no head: a launch nobody can record is how a sprint ends up with two.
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
            reason=intent,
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
            # Read off the record: the generation tells this lifecycle of the sprint from the previous one,
            # and nothing in between can hand the head another sprint's name.
            identity=observer_binding(record.sprint or ref, record.generation),
            heartbeat_run_id=str(record.head_run.get("run_id") or ""),
            # The path the intent above fixed on disk: a record that already names one keeps it.
            recorded_workspace=record.workspace,
        )
    except ObserverLaunchAborted as exc:
        # No observer was launched, so the staged event is dropped. A returned handle is kept, so the next
        # tick closes that terminal before it opens the replacement.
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
            # No batch was owed, so there is no retry state to write, but the lost launch prompt is still the
            # sprint's evidence.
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
        # Nothing came up and nothing is left to close: a host that opened a terminal raises
        # `ObserverLaunchAborted`.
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
        # Some hosts return the full HeadRun only after launch: bind the pending delivery before this result
        # is persisted or probed.
        record.wake_liveness = ObserverWakeLiveness.begin(record.head_run)
    # Put the pane identity on the durable intent before the commit below: a crash in between then adopts this
    # exact pane.
    observers[ref] = record
    _persist_quietly(runtime, payload, observers)
    record.abandoned_handle = False
    record.launches = attempt
    record.pending_launch = 0
    record.bound = True
    record.head_possible = True
    record.workspace_live = True
    record.delivery.attempts = 0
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
        # Every launch prompt counts, batch or no batch: a sprint that lost its first prompt has to be able to
        # say so at closeout.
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
    # A failure here is not a lost head: the intent on disk still names this launch, and the next tick adopts
    # its head instead of opening a second one.
    if not _persist_quietly(runtime, payload, observers):
        outcome["state"] = "pending"
        outcome["status"] = "degraded"
    return _with_audit(outcome, commit_event(runtime, event))
