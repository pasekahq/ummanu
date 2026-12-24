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
from ummanu.dispatch.observer_audit import reconcile_outcome
from ummanu.dispatch.observer_bringup import (
    _adopt_launch_intent,
    _launch_observer,
)
from ummanu.dispatch.observer_events import _observer_event_state
from ummanu.dispatch.observer_head import (
    _head_may_be_running,
    _persist_quietly,
    _set_observer_state,
    observer_alive,
    observer_head_end,
    observer_head_is_dead,
    observer_head_status,
)
from ummanu.dispatch.observer_ingress import _poll_codex_provider_ingress
from ummanu.dispatch.observer_launch import (
    DRAIN_DEFERRED_REASON,
    _abandon_launch_intent,
    _defer,
    _hold_dead_head_bringup,
    _observer_head_or_blank,
    observer_decision,
)
from ummanu.dispatch.observer_nudge import (
    _replace_observer_for_provider_failure,
    _wake_for_event,
)
from ummanu.dispatch.observer_state import (
    DeliveryStage,
    ObserverRecord,
    QuietStopJudgement,
    load_observers,
    put_observers,
)
from ummanu.dispatch.observer_stop import (
    PENDING_STOP_STATES,
    STATE_STOPPED_BY_PAUSE,
    _stop_observer,
)
from ummanu.dispatch.observer_view import _idle_reason_at
from ummanu.dispatch.observer_wake import _observer_provider_failure
from ummanu.dispatch.types import HostError
from ummanu.kernel.errors import TaskError
from ummanu.sprint_observer import (
    KIND_NONE,
    ObserverMetadataError,
)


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
            reconcile_outcome(
                "degraded", None, "sprint-board-unavailable", reason=getattr(exc, "message", str(exc))
            )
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
        return reconcile_outcome(
            "degraded", ref, "observer-declaration-invalid", reason=exc.message, observer_reason=exc.reason
        )
    if decision["kind"] == KIND_NONE:
        # A sprint that declares no observer gets no head and no probe.  A record left from an
        # earlier declaration is stopped, or the sprint would keep paying for a head it no longer
        # declares.
        if record is not None:
            return _stop_observer(runtime, payload, observers, ref, reason="sprint declares no observer")
        return reconcile_outcome("ok", ref, "observer-none", reason="sprint declares no observer")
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
        return reconcile_outcome(
            "blocked",
            ref,
            "codex-fanout-policy-blocked",
            head=record.head,
            policy_evidence={"kind": "codex_provider_fanout", "state": "unknown"},
            reason=record.deferred_reason,
        )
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
            return _cursor_unavailable(ref, record, event_state["reason"])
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
            return _cursor_unavailable(ref, record, event["reason"])
        if event["pending"]:
            return _wake_for_event(runtime, payload, observers, ref, record, event)
        # A first launch carries no batch, so a head refused from its start (held on its login
        # screen) is never woken; it is replaced here with nothing pending.
        refused = _observer_provider_failure(runtime, record)
        if refused is not None:
            return _replace_observer_for_provider_failure(
                runtime, payload, observers, ref, record, None, refused
            )
        work = _observer_work_state(runtime, ref, record)
        if work["state"] == "idle" and not head_liveness["pid_known"]:
            # The fence holds this sprint until the head writes its launch identity: not idle yet.
            return reconcile_outcome(
                "skipped",
                ref,
                "observer-launch-pending",
                head=record.head,
                launches=record.launches,
                reason="the head is within its launch grace and has written no launch identity yet",
            )
        if work["state"] == "idle":
            _mark_idle_grace(record, since=work["since"], reason=work["reason"])
            return reconcile_outcome(
                "ok",
                ref,
                "observer-idle",
                head=record.head,
                launches=record.launches,
                reason=_idle_reason_at(record, time.time()),
            )
        if work["state"] == "waiting":
            _set_observer_state(record, "waiting", reason=work["reason"])
            return reconcile_outcome(
                "ok", ref, "observer-waiting", head=record.head, launches=record.launches
            )
        if record.state in {"waiting", "idle-grace"}:
            _set_observer_state(record, "running")
        return reconcile_outcome("ok", ref, "observer-live", head=record.head, launches=record.launches)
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
            return _cursor_unavailable(ref, record, event["reason"])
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
            return reconcile_outcome(
                "degraded",
                ref,
                "observer-unconfirmed",
                head=record.head,
                launches=record.launches,
                reason=reason,
            )
        elif not head_is_dead:
            _set_observer_state(record, "idle", reason="no unacknowledged significant card event")
            return reconcile_outcome(
                "ok", ref, "observer-idle", head=record.head, launches=record.launches, reason=event["reason"]
            )
        elif time.time() < record.launch_next_at:
            # A dead head with nothing owed to it, replaced recently enough that the cooldown that
            # replacement left has not run out. It is what keeps a head that dies the moment it
            # comes up to one attempt per backoff window instead of one per tick.
            return reconcile_outcome(
                "degraded",
                ref,
                "observer-launch-deferred",
                head=record.head,
                reason=record.deferred_reason
                or "the replacement of this dead observer head is waiting out its backoff",
            )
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
        return reconcile_outcome(
            "degraded", ref, "observer-launch-deferred", head=record.head, reason=record.deferred_reason
        )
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


def _cursor_unavailable(ref: str, record: ObserverRecord, reason: str) -> dict[str, Any]:
    """Hold an observer whose event cursor cannot be placed in the audit: no wake and no launch."""
    _set_observer_state(record, "degraded", reason=reason)
    return reconcile_outcome("degraded", ref, "observer-cursor-unavailable", head=record.head, reason=reason)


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


def _observer_activity_epoch(runtime: Any, record: ObserverRecord) -> int:
    """Read the runtime's activity epoch for a conditional stop.

    Use zero if unavailable, making the conditional stop fail closed rather than
    turning it into an unconditional stop.
    """
    try:
        return int(runtime.host.observer_activity_epoch(record))
    except (HostError, AttributeError, TypeError, ValueError):
        return 0
