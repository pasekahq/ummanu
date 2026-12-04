"""Observer lifecycle: one head per open sprint, reconciled each production tick.

Open sprints launch or retain their observer; confirmed-dead heads may be replaced,
and closed sprints are stopped. Observers never claim cards.

Persist launch intent before calling the host, and stage lifecycle events before
their effects. Keep ambiguous or refused stops and failed post-pane launches
addressable; do not equate an unreadable heartbeat with death.

Sent deliveries use an acknowledgement deadline. Bound provider evidence wins
over pane idleness; the legacy turn ceiling applies only without attested source.
"""

from __future__ import annotations

import time
from typing import Any

from ummanu.board.tick_snapshot import select_sprints
from ummanu.dispatch.observer_audit import (
    _OBSERVER_SLICE_ATTEMPTS as _OBSERVER_SLICE_ATTEMPTS,
    _cursor_refs as _cursor_refs,
    _event_age_seconds as _event_age_seconds,
    _event_id as _event_id,
    _event_index as _event_index,
    _linked_refs as _linked_refs,
    _timestamp as _timestamp,
    _with_audit as _with_audit,
    commit_event as commit_event,
    commit_staged_event as commit_staged_event,
    discard_event as discard_event,
    observer_request_id as observer_request_id,
    record_event as record_event,
    stage_event as stage_event,
)
from ummanu.dispatch.observer_delivery import (
    _acknowledge_delivery_from_resume,
    _reset_delivery_to_idle,
    observer_unreachable as observer_unreachable,
)
from ummanu.dispatch.observer_head import (
    EVENT_DEFERRED as EVENT_DEFERRED,
    EVENT_LAUNCHED as EVENT_LAUNCHED,
    EVENT_RELAUNCHED as EVENT_RELAUNCHED,
    EVENT_STOPPED,
    OBSERVER_ROLE as OBSERVER_ROLE,
    ObserverLaunchAborted as ObserverLaunchAborted,
    _head_may_be_running,
    _needs_teardown,
    _persist_quietly,
    _set_observer_state,
    observer_ack_deadline_seconds as observer_ack_deadline_seconds,
    observer_alive,
    observer_head_status,
    observer_pid_file as observer_pid_file,
    observer_wake_max_attempts as observer_wake_max_attempts,
    stop_observer_head,
)
from ummanu.dispatch.observer_launch import (
    _abandon_launch_intent,
    _bind_codex_provider_ingress as _bind_codex_provider_ingress,
    _bring_up_request_id,
    _defer,
    _hold_dead_head_bringup,
    _launch_observer,
    _observer_head_or_blank,
    _write_launch_intent as _write_launch_intent,
    observer_decision,
)
from ummanu.dispatch.observer_prompt import (
    OBSERVER_PROMPT_FILE as OBSERVER_PROMPT_FILE,
    _executor_lines as _executor_lines,
    _observer_comments,
    _observer_sprint_context as _observer_sprint_context,
    _production_lines as _production_lines,
    observer_launch_prompt as observer_launch_prompt,
    render_observer_prompt,
)
from ummanu.dispatch.observer_state import (
    DeliveryStage,
    ObserverDelivery,
    ObserverRecord,
    ObserverWakeLiveness as ObserverWakeLiveness,
    QuietStopJudgement,
    _float as _float,
    _int as _int,
    delivery_evidence_summary as delivery_evidence_summary,
    load_observers,
    put_observers,
)
from ummanu.dispatch.observer_wake import (
    _observer_no_progress_evidence as _observer_no_progress_evidence,
    _observer_provider_failure,
    _poll_codex_provider_ingress,
    _replace_observer_for_provider_failure,
    _wake_for_event,
)
from ummanu.dispatch.post_merge import render_fact, wake_facts
from ummanu.dispatch.stale_round import render_stale_fact, wake_facts as stale_wake_facts
from ummanu.dispatch.types import HostError
from ummanu.dispatch.watchdog import (
    heartbeat_is_dead,
)
from ummanu.kernel.errors import TaskError
from ummanu.runtime.local_pty_head import RunEnd
from ummanu.sprint_observer import (
    KIND_NONE,
    ObserverMetadataError,
)
from ummanu.tasks import is_significant_observer_event

# A refused stop preserves the record until the terminal is confirmed gone.
STATE_STOP_PENDING = "stop-pending"
STATE_PAUSE_STOP_PENDING = "pause-stop-pending"
STATE_STOPPED_BY_PAUSE = "stopped-by-pause"
PENDING_STOP_STATES = (STATE_STOP_PENDING, STATE_PAUSE_STOP_PENDING)
# The deferral a drain writes on an open sprint's record. Nothing failed: the launch waits for the
# resume, and the fence reads exactly this reason to tell that apart from a failed bring-up.
DRAIN_DEFERRED_REASON = "pipeline is draining"


def observer_head_end(runtime: Any, record: ObserverRecord, status: dict[str, Any]) -> RunEnd | None:
    """This observer run's proven end, or None, from its journal and launch boot."""
    return runtime.host.head_run_end(
        record.head_run,
        heartbeat_state=str(status.get("state") or ""),
        launched_boot=record.launched_boot,
    )


def observer_head_is_dead(status: dict[str, Any], end: RunEnd | None) -> bool:
    """Whether the observer's recorded process is positively dead.

A readable identity naming a pid gone or unreaped on this boot, or a proven run end.
Anything else is inconclusive.
    """
    return heartbeat_is_dead(status) or end is not None


def observer_snapshot(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Observer state as an operator reads it, without opening a transcript."""
    rows = []
    now = time.time()
    for ref, record in sorted(load_observers(payload).items()):
        liveness = observer_alive(record, now=now)
        idle_reason = _idle_reason_at(record, now)
        rows.append(
            {
                "sprint": ref,
                "head": record.head,
                "state": record.state,
                "state_reason": idle_reason or record.state_reason,
                "workspace": record.workspace,
                "handle": record.handle,
                "leaf": record.leaf,
                "launches": record.launches,
                "alive": liveness["alive"],
                "pid_known": liveness["pid_known"],
                "heartbeat_state": liveness["reason"],
                # A head adopted from a launch intent is watching its sprint, but its terminal handle
                # died with the tick that started it: it is stopped by workspace, not by handle.
                "handle_known": bool(record.handle),
                "abandoned_handle": record.abandoned_handle,
                # Whether the head that is up was launched with its sprint binding. False on a head
                # from before the binding: it is alive and every write of its role is refused, which
                # reads as a watched sprint from every other field.
                "bound": record.bound,
                "last_action": record.last_action,
                "last_action_at": record.last_action_at,
                "deferred_reason": record.deferred_reason,
                "stopped_reason": record.stopped_reason,
                "paused": record.paused_at > 0,
                "idle_since": record.idle_since if idle_reason else 0.0,
                "idle_reason": idle_reason,
                "delivery": record.delivery.to_json(),
                "wake_liveness": record.wake_liveness.to_json(),
                "launch_attempts": record.launch_attempts,
                "launch_next_at": record.launch_next_at,
            }
        )
    return rows


def _idle_reason_at(record: ObserverRecord, now: float) -> str:
    """The idle explanation of a head idle right now, its quiet age read at `now`; empty otherwise."""
    if record.state != "idle-grace":
        return ""
    if not record.idle_since:
        return record.idle_reason
    return f"{record.idle_reason}; its terminal has been quiet for {int(now - record.idle_since)}s"


def reconcile_observers(
    runtime: Any, payload: dict[str, Any], *, pause_mode: str = ""
) -> list[dict[str, Any]]:
    """Reconcile observer heads with open sprints.

Keep fenced sprints in reconciliation: their card fence cannot clear until
their observer has been adopted. No tracked heads and no open sprints is a no-op.
    """
    observers = load_observers(payload)
    try:
        open_sprints = {
            str(sprint.get("ref") or ""): sprint
            for sprint in select_sprints(runtime.sprints, statuses={"open"})
            if str(sprint.get("ref") or "")
        }
    except (TaskError, HostError) as exc:
        if not observers:
            return []
        # The board could not be asked. A record is never dropped on that evidence: an unreachable
        # sprint board must not read as a closed sprint and take a live head down with it.
        return [
            {
                "status": "degraded",
                "step": "observer-reconcile",
                "action": "sprint-board-unavailable",
                "reason": getattr(exc, "message", str(exc)),
            }
        ]
    if not open_sprints and not observers:
        return []

    outcomes: list[dict[str, Any]] = []
    try:
        for ref in sorted(set(observers) - set(open_sprints)):
            outcomes.append(
                _stop_observer(runtime, payload, observers, ref, reason="sprint is no longer open")
            )
        for ref in sorted(open_sprints):
            outcomes.append(
                _reconcile_open_sprint(
                    runtime,
                    payload,
                    observers,
                    ref,
                    pause_mode=pause_mode,
                    sprint=open_sprints[ref],
                )
            )
    finally:
        # Whatever went wrong above, the heads that were started or stopped before it are already
        # real. The records go back into the payload so the caller saves them: a lost record means
        # an unattended terminal and a second head on the same sprint next tick.
        put_observers(payload, observers)
    return outcomes


def _reconcile_open_sprint(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    *,
    pause_mode: str,
    sprint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    record = observers.get(ref)
    sprint = sprint if sprint is not None else {}
    try:
        decision = observer_decision(runtime, sprint)
    except ObserverMetadataError as exc:
        # The fence has already stopped this sprint's cards and said so durably.  Nothing is
        # launched, nothing is probed and no live head is taken down on the strength of a value
        # nobody can read: a corrupt declaration is repaired by an operator, not guessed at here.
        return {
            "status": "degraded",
            "step": "observer-reconcile",
            "sprint": ref,
            "action": "observer-declaration-invalid",
            "reason": exc.message,
            "observer_reason": exc.reason,
        }
    if decision["kind"] == KIND_NONE:
        # A sprint that declares no observer gets no head and no probe.  A record left from an
        # earlier declaration is stopped, or the sprint would keep paying for a head it no longer
        # declares.
        if record is not None:
            return _stop_observer(runtime, payload, observers, ref, reason="sprint declares no observer")
        return {
            "status": "ok",
            "step": "observer-reconcile",
            "sprint": ref,
            "action": "observer-none",
            "reason": "sprint declares no observer",
        }
    declared = str(decision["head"])
    if record is not None and record.head != declared and record.state != "launching":
        # The declaration moved to another profile while this record was kept (a `sprint reopen
        # --observer` over a live record). The fence holds the sprint on `observer_head_mismatch`
        # for as long as the record names the old head, and nothing else retires it, so the sprint
        # stayed fenced for good (issue:c61deb40b2d2b0745f37). The old head is stopped and its
        # record dropped, exactly as a close would; the next tick launches the declared head. A
        # bring-up still in flight is resolved first, by the branch below, and meets this on the
        # tick after.
        return _stop_observer(
            runtime,
            payload,
            observers,
            ref,
            reason=f"sprint declares observer {declared}, not {record.head or '(none recorded)'}",
        )
    if record is not None and record.state == "blocked":
        # A provider-policy refusal has no retry condition inside the dispatcher.  Keep this
        # sprint-visible record and typed evidence until an independently attested launch replaces
        # it; treating it as a normal deferred launch would quietly keep probing forbidden panes.
        return {
            "status": "blocked",
            "step": "observer-reconcile",
            "sprint": ref,
            "action": "codex-fanout-policy-blocked",
            "head": record.head,
            "policy_evidence": {"kind": "codex_provider_fanout", "state": "unknown"},
            "reason": record.deferred_reason,
        }
    if record is not None and _head_may_be_running(record):
        # Recovery has to re-install the exact launch binding before it looks at any new provider
        # event.  The source verifier rejects a missing/mismatched cursor rather than attributing
        # a same-workspace journal to this observer.
        failure = _poll_codex_provider_ingress(runtime, payload, observers, ref, record)
        if failure is not None:
            return failure
    # A record still in `launching` is a bring-up whose tick did not live to record the outcome.
    # It is resolved before anything else, because until it is, neither "a head is running here"
    # nor "this sprint is headless" is known.
    unresolved_intent = record is not None and record.state == "launching"
    if record is not None and unresolved_intent:
        adopted = _adopt_launch_intent(runtime, payload, observers, ref, record)
        if adopted is not None:
            return adopted
        _abandon_launch_intent(runtime, ref, record)
        # Abandoning is a state transition, not a reason for the rest of this tick to keep
        # treating the record as unresolved. In particular, the now-pending dead head must pass
        # the same durable-cursor gate as every other relaunch before the host is touched.
        unresolved_intent = record.state == "launching"
    # A head from before the sprint binding is retired here, whatever its pid says. Its writes are
    # all refused as `observer_identity_unbound`, so it is a live process that cannot work the
    # sprint, and nothing it does can bind it: the binding is in the environment it started with.
    # Stopping it is the changeover — this tick closes the terminal, the next one brings the head
    # back up bound. It comes before the drain check on purpose: a drained pipeline is a reason to
    # start nothing, not a reason to keep a head that can only be refused.
    if (
        record is not None
        and not unresolved_intent
        and not record.bound
        and record.launches > 0
        and _head_may_be_running(record)
    ):
        return _stop_observer(
            runtime,
            payload,
            observers,
            ref,
            reason="observer head predates the sprint binding and cannot authenticate its writes",
        )
    # A terminal left over from an aborted bring-up is skipped here whatever its pid says: that
    # head never received its sprint, and reading it as the live observer would park the sprint
    # forever on a head that is doing nothing.
    pending_event: dict[str, Any] | None = None
    event_state: dict[str, Any] | None = None
    # Whether this tick's launch, if it reaches one, is the replacement of a head that is
    # positively dead with nothing owed to it. Only that launch leaves a cooldown behind.
    dead_head_bringup = False
    # A durable cursor is a prerequisite for every existing head path, including a legacy record
    # left in `pending`. Otherwise a dead/missing head can be relaunched from an unknowable point
    # and replay or skip board work before the normal recovery branch gets a chance to validate it.
    if (
        record is not None
        and not unresolved_intent
        and (
            record.delivery.acknowledged_through
            or (record.delivery.stage != DeliveryStage.IDLE and record.delivery.through_event)
        )
    ):
        event_state = _observer_event_state(runtime, ref, record)
        if not event_state.get("known", True):
            _set_observer_state(record, "degraded", reason=event_state["reason"])
            return {
                "status": "degraded",
                "step": "observer-reconcile",
                "sprint": ref,
                "action": "observer-cursor-unavailable",
                "head": record.head,
                "reason": event_state["reason"],
            }
    # Whether a head of this record may still be up, and whether it is the live observer of this
    # sprint. The two are separated because the answer to the second is the tick's judgement that
    # this head is finished, and everything a rotation further down hands to the conditional stop
    # is that judgement: the head's epoch, and the pid-heartbeat fact read right here.
    head_may_be_running = record is not None and _head_may_be_running(record)
    # The pid-heartbeat answer about this head's process, read once for both readers of it: the
    # liveness judgement here, and the conditional stop further down, which is owed the fact rather
    # than allowed to re-derive it from a pane. `head_is_live` is narrower — an unresolved bring-up
    # intent and an abandoned handle both mean "not the live observer of this sprint" whatever the
    # process is doing — so the two are kept apart instead of one standing in for the other.
    head_status = observer_head_status(record) if head_may_be_running else {}
    head_end = observer_head_end(runtime, record, head_status) if head_may_be_running else None
    head_liveness = observer_alive(record, end=head_end, status=head_status) if head_may_be_running else {}
    head_process_alive = bool(head_liveness.get("alive"))
    # Positive death of this record's launch identity, from the same reading. It is what makes a
    # bring-up over a headless open sprint conditional on the head rather than on the queue: a
    # process that is provably gone cannot be woken and cannot be the second head a launch would
    # put beside a live one.
    head_is_dead = head_may_be_running and observer_head_is_dead(head_status, head_end)
    head_is_live = (
        head_may_be_running and not unresolved_intent and not record.abandoned_handle and head_process_alive
    )
    if head_is_live:
        if record.state in PENDING_STOP_STATES:
            # The sprint is open again and the head that was to be stopped is still the head of
            # this sprint: the pending stop is moot, so the record reads as running once more.
            record.state = "running"
            record.state_reason = ""
            record.stopped_reason = ""
            record.paused_at = 0.0
        if record.launch_next_at and record.state not in {"deferred", "launching", "pending"}:
            # A replacement that stuck: this head was seen alive on a tick after its bring-up, so
            # the cooldown that bring-up left behind has done its job and the next dead head of
            # this sprint starts its own series rather than inheriting this one's. A record whose
            # state says a launch is still owed keeps its deadline: that one is a launch this tick
            # has yet to make, not a bound on the head it is looking at.
            record.launch_attempts = 0
            record.launch_next_at = 0.0
            record.deferred_reason = ""
        event = event_state or _observer_event_state(runtime, ref, record)
        if not event.get("known", True):
            _set_observer_state(record, "degraded", reason=event["reason"])
            return {
                "status": "degraded",
                "step": "observer-reconcile",
                "sprint": ref,
                "action": "observer-cursor-unavailable",
                "head": record.head,
                "reason": event["reason"],
            }
        if event["pending"]:
            return _wake_for_event(runtime, payload, observers, ref, record, event)
        # A first launch carries no batch, so a head refused from its start (held on its login
        # screen) is never woken; it is replaced here with nothing pending.
        refused = _observer_provider_failure(runtime, record)
        if refused is not None:
            return _replace_observer_for_provider_failure(runtime, payload, observers, ref, record, None, refused)
        work = _observer_work_state(runtime, ref, record)
        if work["state"] == "idle" and not head_liveness["pid_known"]:
            # The fence holds this sprint until the head writes its launch identity: not idle yet.
            return {
                "status": "skipped",
                "step": "observer-reconcile",
                "sprint": ref,
                "action": "observer-launch-pending",
                "head": record.head,
                "launches": record.launches,
                "reason": "the head is within its launch grace and has written no launch identity yet",
            }
        if work["state"] == "idle":
            _mark_idle_grace(record, since=work["since"], reason=work["reason"])
            return {
                "status": "ok",
                "step": "observer-reconcile",
                "sprint": ref,
                "action": "observer-idle",
                "head": record.head,
                "launches": record.launches,
                "reason": _idle_reason_at(record, time.time()),
            }
        if work["state"] == "waiting":
            _set_observer_state(record, "waiting", reason=work["reason"])
            return {
                "status": "ok",
                "step": "observer-reconcile",
                "sprint": ref,
                "action": "observer-waiting",
                "head": record.head,
                "launches": record.launches,
            }
        if record.state in {"waiting", "idle-grace"}:
            _set_observer_state(record, "running")
        return {
            "status": "ok",
            "step": "observer-reconcile",
            "sprint": ref,
            "action": "observer-live",
            "head": record.head,
            "launches": record.launches,
        }
    # A process recovery happens for work an observer has not durably acknowledged, and — since
    # secretary-1478 — for a head whose own launch identity says it is dead, queue or no queue.
    # A quiet queue is a reason not to *wake* a head that is there; it is not a reason to leave an
    # open sprint without one. The fence over this sprint's cards asks the same pid heartbeat and
    # holds until a head is adopted, so leaving a positively dead head alone here fenced the sprint
    # until an operator commented on one of its cards (issue:5733409d4a74ad3ce8a8).
    if (
        record is not None
        and not unresolved_intent
        and record.launches > 0
        and record.state != STATE_STOPPED_BY_PAUSE
        and record.state != "pending"
    ):
        event = event_state or _observer_event_state(runtime, ref, record)
        if not event.get("known", True):
            _set_observer_state(record, "degraded", reason=event["reason"])
            return {
                "status": "degraded",
                "step": "observer-reconcile",
                "sprint": ref,
                "action": "observer-cursor-unavailable",
                "head": record.head,
                "reason": event["reason"],
            }
        if event["pending"]:
            pending_event = event
        elif record.state == "deferred":
            # The quiet queue answers only for a record no later branch of this tick still owns.
            # `deferred` is owned below: it is a bring-up this tick owes, held to the backoff its
            # last attempt persisted, and the deferral branch is what decides whether the backoff
            # has run out. Answering `idle` over it dropped that launch and its counter, so a
            # bring-up whose replacement the host refused was never attempted again — this card's
            # own deadlock, reached by another route (secretary-1478 round 3).
            dead_head_bringup = head_is_dead
        elif not head_is_dead and head_liveness and not head_liveness["pid_known"] and not head_process_alive:
            # The fence holds this sprint on the same unread identity, so it is not an idle head.
            reason = (
                "the observer head's launch identity cannot be read "
                f"({head_liveness['reason']}), so it is neither confirmed nor provably dead"
            )
            _set_observer_state(record, "unconfirmed", reason=reason)
            return {
                "status": "degraded",
                "step": "observer-reconcile",
                "sprint": ref,
                "action": "observer-unconfirmed",
                "head": record.head,
                "launches": record.launches,
                "reason": reason,
            }
        elif not head_is_dead:
            _set_observer_state(record, "idle", reason="no unacknowledged significant card event")
            return {
                "status": "ok",
                "step": "observer-reconcile",
                "sprint": ref,
                "action": "observer-idle",
                "head": record.head,
                "launches": record.launches,
                "reason": event["reason"],
            }
        elif time.time() < record.launch_next_at:
            # A dead head with nothing owed to it, replaced recently enough that the cooldown that
            # replacement left has not run out. It is what keeps a head that dies the moment it
            # comes up to one attempt per backoff window instead of one per tick.
            return {
                "status": "degraded",
                "step": "observer-reconcile",
                "sprint": ref,
                "action": "observer-launch-deferred",
                "head": record.head,
                "reason": record.deferred_reason
                or "the replacement of this dead observer head is waiting out its backoff",
            }
        else:
            # The bring-up over a dead head with nothing owed to it. It carries no batch: there is
            # no unacknowledged event to hand the replacement, and inventing one would replay work
            # the previous head already acknowledged. Everything below it is the ordinary launch
            # path — the drain, the deferral backoff, the conditional stop — because a dead head is
            # not a reason to skip any of them.
            dead_head_bringup = True
    if pause_mode == "drain":
        # A drain claims nothing new. A dead observer is a bring-up, so it waits for the resume
        # exactly like a Ready card does. The record is still written: an open sprint has to be
        # readable from outside with its head profile and the reason nothing is running on it,
        # and the resume then relaunches from that same record. Neither the readiness gate nor
        # the host is touched here — only the head profile is resolved, to fill the record.
        return _defer(
            runtime,
            payload,
            observers,
            ref,
            record,
            head=_observer_head_or_blank(runtime, sprint),
            reason=DRAIN_DEFERRED_REASON,
            action="observer-launch-skipped",
            # An intent nobody could resolve stays an intent through the drain: the resume then
            # closes what it may have started instead of opening a head beside it.
            keep_state=unresolved_intent,
            retry=False,
        )
    if (
        record is not None
        and record.state == "deferred"
        and not record.abandoned_handle
        and time.time() < record.launch_next_at
    ):
        return {
            "status": "degraded",
            "step": "observer-reconcile",
            "sprint": ref,
            "action": "observer-launch-deferred",
            "head": record.head,
            "reason": record.deferred_reason,
        }
    if record is None:
        # The first observer launch renders the current sprint board. Card history from before
        # that head existed is therefore its baseline, not a second turn immediately after its
        # own initial queue. Later transitions still enter the delivery machine normally.
        record = ObserverRecord(sprint=ref)
        baseline = _observer_event_state(runtime, ref, record)
        if baseline.get("pending"):
            record.delivery.acknowledged_through = str(baseline.get("event_id") or "")
    # The judgement this tick made about the previous head, assembled where its consumer is rather
    # than at the branch that made it: every path between the two returns without reaching a
    # launch, and none of them touches the head runtime for this run — `_observer_event_state` and
    # `_observer_head_or_blank` read the board and the sprint, not the head. What must not happen
    # is the read sliding *past* here, into the stop itself, where it would already contain
    # whatever the head did in between; everything `_launch_observer` does before the stop —
    # `head_readiness`, `observer_skill_delivery`, the wake-liveness write — happens after it.
    judgement = QuietStopJudgement(
        activity_epoch=(
            _observer_activity_epoch(runtime, record) if head_may_be_running and not head_is_live else 0
        ),
        head_process_alive=head_process_alive,
    )
    attempted = record.launch_attempts
    outcome = _launch_observer(
        runtime,
        payload,
        observers,
        ref,
        record,
        pending_event=pending_event,
        head=str(decision["head"]),
        # The rotation, and the one stop that is conditional: this tick judged the previous head
        # finished, and it hands that judgement down rather than letting the stop re-read it.
        conditional_stop=True,
        judgement=judgement,
    )
    if dead_head_bringup and outcome.get("action") in {"observer-launched", "observer-relaunched"}:
        # A launch that fails is already on the persisted backoff `_defer` keeps, and its counter
        # is the one this attempt continued. A launch that *succeeds* clears that counter, which
        # is right for every other caller and wrong for exactly this one: the head this tick
        # replaced was dead with no work owed to it, so nothing but the passage of time separates
        # this bring-up from the next one over a head that dies the same way. The cooldown is what
        # that time is, and a head seen alive on a later tick clears it again.
        _hold_dead_head_bringup(record, attempts=attempted + 1)
        observers[ref] = record
        _persist_quietly(runtime, payload, observers)
    return outcome


def _observer_event_state(runtime: Any, ref: str, record: ObserverRecord) -> dict[str, Any]:
    """Read semantic sprint work and acknowledge only the active delivery batch.

    A resume acknowledges only when its audit payload carries the active delivery's immutable
    marker, so an older turn cannot credit work it never received.
    """
    try:
        # Observer reconciliation needs cards and the event stream, but not the independently
        # rendered resume-freshness field. The event boundary comes before the entity snapshot:
        # every committed comment event follows its board mutation, so the subsequent snapshot
        # contains everything in this batch. A comment committed after the audit read belongs to
        # the next batch.
        #
        # The read is narrowed to this sprint and its cards (secretary-1658), and nothing under
        # the tick reads the whole stream: the cards are listed once to name the slice before it
        # is read, and a card linked between that listing and the snapshot widens the slice and
        # the read is taken again. Links still moving after that leave this tick's state
        # unestablished, and the next tick reads again. A cursor the slice does not hold is looked
        # up by its own id and its ref joins the slice.
        refs = _linked_refs(runtime.sprints.show(ref, include_resume_freshness=False))
        for _attempt in range(_OBSERVER_SLICE_ATTEMPTS):
            events = runtime.audit.events(references=refs | {ref})
            sprint = runtime.sprints.show(ref, include_resume_freshness=False)
            linked = _linked_refs(sprint)
            if linked <= refs:
                break
            refs |= linked
        else:
            return {"known": False, "pending": False, "reason": "linked cards changed while the audit was read"}
        delivery = record.delivery
        wanted = {delivery.acknowledged_through}
        if delivery.stage != DeliveryStage.IDLE:
            wanted.add(delivery.through_event)
        missing = {event_id for event_id in wanted if event_id} - {_event_id(event) for event in events}
        if missing:
            events = runtime.audit.events(references=refs | {ref} | _cursor_refs(runtime.audit, missing))
        refs = linked
    except (TaskError, HostError, OSError, ValueError, TypeError):
        return {"known": False, "pending": False, "reason": "linked card audit is unavailable"}
    try:
        _observer_comments(sprint)
    except TaskError as exc:
        return {"known": False, "pending": False, "reason": exc.message}
    resumes: list[dict[str, Any]] = []
    for event in events:
        if str(event.get("ref") or "") == ref and str(event.get("kind") or "") == "resume_recorded":
            resumes.append(event)
    _acknowledge_delivery_from_resume(record.delivery, resumes)
    # Cursors written before semantic wakes were narrowed may name claim/report/routing telemetry.
    # Resolve that id in the complete stream first, then filter only later events; filtering first
    # makes the cursor disappear and replays the whole sprint forever.
    cursor = record.delivery.acknowledged_through
    cursor_at = _event_index(events, cursor)
    if cursor and cursor_at < 0:
        return {"known": False, "pending": False, "reason": "acknowledged observer cursor is unavailable"}
    active_legacy_at = -1
    if record.delivery.stage != DeliveryStage.IDLE and record.delivery.through_event:
        active_at = _event_index(events, record.delivery.through_event)
        if active_at < 0:
            return {"known": False, "pending": False, "reason": "active observer cursor is unavailable"}
        if not is_significant_observer_event(events[active_at], linked_refs=refs, sprint_ref=ref):
            active_legacy_at = active_at
    following = events[cursor_at + 1 :] if cursor_at >= 0 else events
    significant = [
        event for event in following if is_significant_observer_event(event, linked_refs=refs, sprint_ref=ref)
    ]
    if active_legacy_at >= 0:
        # Retire the obsolete batch without skipping semantic work which arrived after the prior
        # acknowledged cursor. Only an empty semantic range permits advancing across the noise.
        preserved_cursor = cursor if significant else record.delivery.through_event
        _reset_delivery_to_idle(
            record.delivery,
            acknowledged_through=preserved_cursor,
            acknowledged_delivery_id=record.delivery.delivery_id,
            acknowledged_resume_id="",
        )
    if not significant:
        return {"known": True, "pending": False, "reason": "no significant linked-card event"}
    latest = significant[-1]
    latest_id = _event_id(latest)
    if not latest_id:
        return {"known": False, "pending": False, "reason": "latest card event has no durable id"}
    return {
        "known": True,
        "pending": True,
        "event_id": latest_id,
        "change": "sprint-entity" if str(latest.get("ref") or "") == ref else "linked-card",
        "sprint": sprint,
        # The post-merge CI results in this batch, stated in the wake itself (secretary-1736).
        "post_merge": wake_facts(significant),
        "stale_round": stale_wake_facts(significant),
        "pending_from": _event_id(significant[0]),
        "occurred_at": str(latest.get("occurred_at") or ""),
        "age_seconds": _event_age_seconds(str(latest.get("occurred_at") or "")),
        "latest_resume_id": _event_id(resumes[-1]) if resumes else "",
        "reason": "latest significant linked-card event is not acknowledged",
    }


def _observer_work_state(runtime: Any, ref: str, record: ObserverRecord) -> dict[str, Any]:
    """Classify the live observer without turning an ordinary card wait into a restart.

    A pane Orca reports ready for input means the observer is idle even while a card is in flight:
    the card's next durable transition, not a periodic idle check, provides its next model turn.
    """
    try:
        runtime.sprints.show(ref, include_resume_freshness=False)
    except (HostError, TaskError):
        return {"state": "unknown", "reason": "the sprint could not be read for idle recovery"}
    try:
        status = getattr(runtime.host, "observer_status", lambda _record: {})(record)
    except (HostError, OSError, TypeError, ValueError):
        return {"state": "unknown", "reason": "the observer terminal could not be read for idle recovery"}
    if not isinstance(status, dict) or not status.get("idle"):
        return {"state": "unknown", "reason": "the observer terminal is not ready for a prompt"}
    try:
        last_activity = float(status.get("last_activity"))
    except (TypeError, ValueError):
        return {"state": "unknown", "reason": "the observer terminal has no activity timestamp"}
    return {
        "state": "idle",
        "since": last_activity,
        "reason": "the observer head finished its turn with no unacknowledged significant card event",
    }


def _mark_idle_grace(record: ObserverRecord, *, since: float, reason: str) -> None:
    """Persist a completed queue while it waits for a new linked-card event."""
    if record.state == "idle-grace" and record.idle_since == since and record.idle_reason == reason:
        return
    now = time.time()
    record.state = "idle-grace"
    record.state_reason = reason
    record.idle_since = since
    record.idle_reason = reason
    record.last_action = "idle-grace"
    record.last_action_at = now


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
        return {
            "status": "degraded",
            "step": "observer-reconcile",
            "sprint": ref,
            "action": "observer-heartbeat-identity-mismatch",
            "head": record.head,
            "reason": "observer heartbeat names a live process with a mismatching launch identity",
        }
    if not liveness["alive"]:
        return None
    if not liveness["pid_known"]:
        # Left exactly as it is, intent and all: the next tick resolves it once the grace window
        # has either produced a pid or run out.
        return {
            "status": "skipped",
            "step": "observer-reconcile",
            "sprint": ref,
            "action": "observer-launch-pending",
            "head": record.head,
            "reason": "a launch intent is still within its grace window and has written no pid yet",
            "launches": record.launches,
        }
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
        {
            "status": "ok",
            "step": "observer-reconcile",
            "sprint": ref,
            "action": "observer-adopted",
            "reason": "a launch intent was left by a tick that did not finish; its head is alive",
            "head": record.head,
            "launches": record.launches,
        },
        audited,
    )


def _stop_observer(
    runtime: Any,
    payload: dict[str, Any],
    observers: dict[str, ObserverRecord],
    ref: str,
    *,
    reason: str,
) -> dict[str, Any]:
    record = observers[ref]
    request_id = observer_request_id("stop", ref, record.generation, record.launches)
    try:
        event = stage_event(
            runtime,
            EVENT_STOPPED,
            ref,
            request_id,
            {"head": record.head, "reason": reason, "launches": record.launches},
        )
    except OSError as exc:
        # The event has to be on disk before the terminal is gone, so an unwritable audit parks
        # the stop rather than performing an unrecordable one. The head stays up and is retried.
        _mark_stop_pending(record, STATE_STOP_PENDING, reason)
        return {
            "status": "degraded",
            "step": "observer-reconcile",
            "sprint": ref,
            "action": "observer-stop-failed",
            "head": record.head,
            "reason": f"{reason}, and the stop could not be staged in the audit log: {exc}",
        }
    if not stop_observer_head(runtime, record):
        discard_event(runtime, request_id)
        _mark_stop_pending(record, STATE_STOP_PENDING, reason)
        return {
            "status": "degraded",
            "step": "observer-reconcile",
            "sprint": ref,
            "action": "observer-stop-failed",
            "head": record.head,
            "reason": f"{reason}, and the observer terminal could not be stopped",
        }
    observers.pop(ref)
    outcome = {
        "status": "ok",
        "step": "observer-reconcile",
        "sprint": ref,
        "action": "observer-stopped",
        "head": record.head,
        "reason": reason,
    }
    _persist_quietly(runtime, payload, observers)
    return _with_audit(outcome, commit_event(runtime, event))


def _observer_activity_epoch(runtime: Any, record: ObserverRecord) -> int:
    """Read the runtime's activity epoch for a conditional stop.

Use zero if unavailable, making the conditional stop fail closed rather than
turning it into an unconditional stop.
    """
    try:
        return int(runtime.host.observer_activity_epoch(record))
    except (HostError, AttributeError, TypeError, ValueError):
        return 0


def _mark_stop_pending(record: ObserverRecord, state: str, reason: str) -> None:
    """Keep the head on the books after a refused stop, handle included, so the retry can find it."""
    now = time.time()
    record.state = state
    record.state_reason = reason
    record.stopped_reason = reason
    record.last_action = "stop-failed"
    record.last_action_at = now
    if state == STATE_PAUSE_STOP_PENDING:
        record.paused_at = now


def freeze_observers(runtime: Any, payload: dict[str, Any], *, reason: str) -> dict[str, list[str]]:
    """Stop every observer head and say in the record why it is gone.

    Returns the sprints whose head is down under `stopped` and those whose stop the host refused
    under `failed`. A refused stop keeps its handle and is retried by the frozen tick.
    """
    observers = load_observers(payload)
    if not observers:
        return {"stopped": [], "failed": []}
    stopped: list[str] = []
    failed: list[str] = []
    try:
        for ref, record in sorted(observers.items()):
            if not _head_may_be_running(record):
                continue
            if _stop_for_pause(runtime, ref, record, reason):
                stopped.append(ref)
            else:
                failed.append(ref)
    finally:
        put_observers(payload, observers)
    return {"stopped": stopped, "failed": failed}


def _stop_for_pause(runtime: Any, ref: str, record: ObserverRecord, reason: str) -> bool:
    """Take one head down for a freeze. False leaves it on the books as a pending stop."""
    request_id = observer_request_id("freeze-stop", ref, record.generation, record.launches)
    try:
        event = stage_event(
            runtime,
            EVENT_STOPPED,
            ref,
            request_id,
            {"head": record.head, "reason": reason, "launches": record.launches},
        )
    except OSError:
        _mark_stop_pending(record, STATE_PAUSE_STOP_PENDING, reason)
        return False
    if not stop_observer_head(runtime, record):
        discard_event(runtime, request_id)
        _mark_stop_pending(record, STATE_PAUSE_STOP_PENDING, reason)
        return False
    _mark_stopped_by_pause(record, reason)
    commit_event(runtime, event)
    return True


def _mark_stopped_by_pause(record: ObserverRecord, reason: str) -> None:
    now = time.time()
    record.handle = ""
    record.leaf = ""
    record.abandoned_handle = False
    record.state = STATE_STOPPED_BY_PAUSE
    record.state_reason = reason
    record.stopped_reason = reason
    record.paused_at = now
    record.last_action = "stopped-by-pause"
    record.last_action_at = now


def retry_pending_observer_stops(runtime: Any, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Retry pending observer stops, returning one classified result per attempt.

Run this path even when production reconciliation is frozen. Repeated refusal
must be visible as degraded instead of silently leaving a head running.
    """
    observers = load_observers(payload)
    pending = {
        ref: record
        for ref, record in sorted(observers.items())
        if record.state in PENDING_STOP_STATES and _needs_teardown(record)
    }
    if not pending:
        return []
    rows: list[dict[str, Any]] = []
    try:
        for ref, record in pending.items():
            reason = record.stopped_reason
            if record.state == STATE_PAUSE_STOP_PENDING:
                if _stop_for_pause(runtime, ref, record, reason):
                    rows.append(_retry_row(ref, "observer-stopped-by-pause", reason, ok=True))
                else:
                    rows.append(_retry_row(ref, "observer-stop-failed", reason))
                continue
            request_id = observer_request_id("stop", ref, record.generation, record.launches)
            try:
                event = stage_event(
                    runtime,
                    EVENT_STOPPED,
                    ref,
                    request_id,
                    {"head": record.head, "reason": reason, "launches": record.launches},
                )
            except OSError as exc:
                rows.append(
                    _retry_row(
                        ref,
                        "observer-stop-failed",
                        f"{reason}, and the stop could not be staged in the audit log: {exc}",
                    )
                )
                continue
            if not stop_observer_head(runtime, record):
                discard_event(runtime, request_id)
                rows.append(
                    _retry_row(
                        ref,
                        "observer-stop-failed",
                        f"{reason}, and the observer terminal could not be stopped",
                    )
                )
                continue
            observers.pop(ref)
            commit_event(runtime, event)
            rows.append(_retry_row(ref, "observer-stopped", reason, ok=True))
    finally:
        put_observers(payload, observers)
    return rows


def _retry_row(ref: str, action: str, reason: str, *, ok: bool = False) -> dict[str, Any]:
    return {
        "status": "ok" if ok else "degraded",
        "step": "observer-stop-retry",
        "sprint": ref,
        "action": action,
        "reason": reason,
    }


def resume_observers(payload: dict[str, Any]) -> list[str]:
    """Clear the freeze marks so the next tick brings the observers back.

    Resume launches nothing itself: the tick's own reconciliation is the single bring-up path.
    """
    observers = load_observers(payload)
    if not observers:
        return []
    resumed: list[str] = []
    for ref, record in sorted(observers.items()):
        # A freeze-stop the host refused is cleared too: the sprint is running again, so the head
        # that survived the freeze is the head of this sprint and the tick can find it alive.
        if record.state not in (STATE_STOPPED_BY_PAUSE, STATE_PAUSE_STOP_PENDING):
            continue
        record.state = "pending"
        record.state_reason = ""
        record.paused_at = 0.0
        record.stopped_reason = ""
        resumed.append(ref)
    put_observers(payload, observers)
    return resumed


def render_observer_wake_context(
    sprint: dict[str, Any],
    *,
    change: str,
    delivery: ObserverDelivery | None = None,
    post_merge: list[dict[str, Any]] | None = None,
    stale_round: list[dict[str, Any]] | None = None,
) -> str:
    """Wake text with the same live owner-decision context a replacement launch receives.

    A post-merge CI result in the batch is stated first, as the fact it is: `green`, `red`,
    `absent` or `timeout`, with the run and, for a red one, the failed checks and classification.
    A stale worker round is stated the same way, with its card and round facts.
    """
    changed = "The sprint entity changed." if change == "sprint-entity" else "A linked card changed."
    stale = [render_stale_fact(fact) for fact in stale_round or []]
    if stale:
        changed = (
            "A worker round went stale. Record one `Stale round decision:` comment on its card "
            "(continue, partial or reslice) with a reason:\n\n" + "\n\n".join(stale) + "\n\n" + changed
        )
    results = [fact for fact in post_merge or [] if isinstance(fact, dict)]
    facts = [render_fact(fact) for fact in results]
    facts += [
        f"{fact.get('card')} stays in Post-merge CI until you close this result: `ummanu task dispose-post-merge "
        f"--ref {fact.get('card')} --role observer --result-event {fact.get('event_id')} --action "
        "ignore-flake|issue|hotfix [--follow-up <issue or hotfix ref>] --reason <why> --request-id <id>`."
        for fact in results if fact.get("result") != "green" and fact.get("event_id")
    ]
    if facts:
        changed = (
            "A release's post-merge CI on the integration base has answered. Decide the next step "
            "on this result, not on the card's Done:\n\n" + "\n\n".join(facts) + "\n\n" + changed
        )
    lead = (
        changed + " Read its worker report, reviewer verdict and any valid executed dispatcher-owned "
        "exact-SHA gate receipt first. Suppress a routine broad rerun only when that receipt "
        "exists; none/noop/missing evidence proves no broad suite, so run or request appropriate "
        "validation when the decision needs it. Keep a worker-local broad receipt with the worker. "
        "It does not suppress that rerun. The delivery marker is only the immutable audit batch "
        "boundary; the live sprint context below may be newer. Apply all owner decisions before "
        "taking the next semantic step, then record resume."
    )
    return lead + "\n\n" + render_observer_prompt(sprint, delivery=delivery)


