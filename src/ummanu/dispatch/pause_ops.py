"""Pause, resume and pause-status for the production dispatcher.

Pause and resume are operator commands that run between ticks and take the production tick lock: a
tick in flight finishes before a freeze stops its heads, and the next tick sees a settled flag.

What a command did is decided under that lock and carried out of it. Flag reads before and after the
command cannot establish it, because another operator command fits between them.

The state is rendered afterwards, outside the lock because it walks every record. A render that
refuses must not erase the decision, so `_with_status` raises it on `PauseCommandCompleted`.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any

from ummanu._fsutil import file_lock
from ummanu.board.head_changes import CAUSE_OPERATOR_STOP
from ummanu.board.models import CardState
from ummanu.dispatch.head_changes import record_head_stop, role_run
from ummanu.dispatch.helpers import WORKER_REPORT_MARKERS, _last_marker, scrub_host_output
from ummanu.dispatch.launch import (
    REVIEW_ROLE,
    WORKER_ROLE,
    clear_launch_intent,
    confirm_launch_intent,
    forget_role_head,
    keep_reserved_round,
    launch_intent,
    launch_left_a_head,
    mark_launch_aborted,
    stop_launch_intent,
    write_launch_intent,
)
from ummanu.dispatch.observer_stop import freeze_observers, resume_observers
from ummanu.dispatch.observer_view import observer_snapshot
from ummanu.dispatch.pause import (
    PAUSE_MODES,
    PauseMode,
    auto_resume_status,
    clear_legacy_mirror,
    normalize_pause_mode,
    on_resume_text,
    pause_payload,
    pause_timestamp,
    write_legacy_mirror,
)
from ummanu.dispatch.review import end_review_pane, start_review
from ummanu.dispatch.state import DispatcherRecord, now_rfc3339
from ummanu.dispatch.types import (
    STOPPED_BY_OPERATOR,
    DispatcherError,
    HeadLaunchAborted,
    HostError,
)
from ummanu.kernel.errors import TaskError

REVIEW_MARKERS = {"review:green", "review:red"}


class PauseCommandCompleted(DispatcherError):
    """A completed pause command whose rendering of the state afterwards refused.

    `decision` is what the command did under the tick lock (`step`, `action` including `noop`, and the
    mode a resume lifted); `cause` is the render's failure. Code, message and exit status are the
    cause's own, so a caller that ignores `decision` sees a plain `DispatcherError`.
    """

    def __init__(self, decision: dict[str, Any], cause: BaseException, *, warnings: list[str]) -> None:
        super().__init__(
            str(getattr(cause, "code", "") or "pause_status_unavailable"),
            str(getattr(cause, "message", "") or f"{type(cause).__name__}: {cause}"),
            int(getattr(cause, "exit_code", 1)),
        )
        self.decision = dict(decision)
        self.cause = cause
        #: What the command itself wanted the operator to hear.
        self.warnings = list(warnings)


def _with_status(
    runtime: Any,
    decision: dict[str, Any],
    *,
    warnings: list[str],
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The command's decision over the state as `pause_status` reads it afterwards.

    The status covers every dispatcher record and can refuse for reasons unrelated to the command; the
    decision then leaves on :class:`PauseCommandCompleted`.
    """
    try:
        status = pause_status(runtime)
    except Exception as exc:  # any refusal of the render, over a command that took
        raise PauseCommandCompleted(decision, exc, warnings=warnings) from exc
    status["warnings"] = [*status.get("warnings", []), *warnings]
    return {**status, **(extra or {}), **decision}


def pause(
    runtime: Any,
    *,
    mode: str,
    actor: str,
    reason: str,
    exclude_workspaces: list[str] | None = None,
) -> dict[str, Any]:
    """Set the pipeline-wide pause; a freeze also stops the live heads of every tracked card.

    Idempotent in the same mode. The other mode is refused while paused, since a drain upgraded to a
    freeze would stop heads the caller still expects to ride their cycle. `exclude_workspaces` exempts
    a caller that is itself a head: it is neither stopped nor relaunched.
    """
    resolved = normalize_pause_mode(mode)
    if not resolved:
        raise DispatcherError(
            "validation", f"unknown pause mode {mode!r} (one of {', '.join(PAUSE_MODES)})", 2
        )
    actor = (actor or "").strip()
    reason = (reason or "").strip()
    if not actor:
        raise DispatcherError("validation", "pause requires a non-empty actor", 2)
    if not reason:
        raise DispatcherError("validation", "pause requires a non-empty reason", 2)

    warnings: list[str] = []
    with file_lock(runtime.production_state.tick_lock):
        current = runtime.pause.load()
        current_mode = normalize_pause_mode(current.get("mode"))
        if current_mode == resolved:
            # Only the flag as read under this lock tells a repeat from a pause that wrote it.
            action = "noop"
        elif current_mode:
            raise DispatcherError(
                "pause_conflict",
                f"pipeline is already paused ({current_mode}), resume before pausing {resolved}",
                3,
            )
        else:
            action = "paused"
            since = now_rfc3339()
            stops = _FreezeStops()
            stopped_observer: list[str] = []
            if resolved == "freeze":
                payload = runtime.production_state.load()
                if _state_unreadable(payload):
                    # No head can be identified, and saving would replace an unreadable file with an
                    # empty one. The flag is still set, so the next tick advances nothing.
                    warnings.append("production state is unreadable: the flag is set but no head was stopped")
                else:
                    records = runtime.production_state.records(payload)
                    stops = _freeze_records(
                        runtime, payload, records, records, _excluded_paths(exclude_workspaces)
                    )
                    if stops.refused:
                        warnings.append(
                            "card heads could not be stopped and are retried by the next tick: "
                            + ", ".join(f"{ref} ({reason})" for ref, reason in sorted(stops.refused.items()))
                        )
                    # Observer heads record the freeze's own reason; the tick after a resume brings
                    # them back.
                    observer_stops = freeze_observers(
                        runtime, payload, reason=f"pipeline freeze by {actor}: {reason}"
                    )
                    stopped_observer = observer_stops["stopped"]
                    if observer_stops["failed"]:
                        # Still alive and recorded as a pending stop, which the frozen tick retries.
                        warnings.append(
                            "observer heads could not be stopped and are retried by the next tick: "
                            + ", ".join(observer_stops["failed"])
                        )
                    runtime.production_state.put_records(payload, records)
                    runtime.production_state.save(payload)
            mirror = write_legacy_mirror(mode=resolved, actor=actor, reason=reason, since=since)
            flag = pause_payload(
                mode=resolved,
                actor=actor,
                reason=reason,
                since=since,
                stopped_worker=stops.worker,
                stopped_reviewer=stops.reviewer,
                stopped_observer=stopped_observer,
                excluded_worker=stops.excluded,
                pending_stops=list(stops.refused),
                legacy_mirror=mirror,
            )
            try:
                runtime.pause.save(flag)
            except BaseException:
                # Without the flag no resume knows the mirror is this pause's own, and the background
                # roles would stay paused.
                clear_legacy_mirror(flag)
                raise
            warnings.extend(
                _record_operator_stops(runtime, stops.journal, f"pipeline freeze by {actor}: {reason}")
            )
    return _with_status(runtime, {"step": "pause", "action": action}, warnings=warnings)


def retry_pending_head_stops(runtime: Any, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Stop again the card heads this freeze could not, one classified row per card.

    A head stopped now joins the freeze's lists, so the resume brings it back. The flag is saved before
    the caller saves the records: the resume leaves alone a listed head its record still names, but
    would never relaunch a stopped head missing from the lists.
    """
    state = runtime.pause.load()
    pending = state.get("pending_stops") or []
    if not pending:
        return []
    records = runtime.production_state.records(payload)
    owed = {ref: records[ref] for ref in pending if ref in records}
    stops = _freeze_records(runtime, payload, records, owed, set())
    runtime.production_state.put_records(payload, records)
    state["stopped_worker"] = sorted({*(state.get("stopped_worker") or []), *stops.worker})
    state["stopped_reviewer"] = sorted({*(state.get("stopped_reviewer") or []), *stops.reviewer})
    state["pending_stops"] = sorted(stops.refused)
    runtime.pause.save(state)
    reason = f"pipeline freeze by {state.get('actor') or ''}: {state.get('reason') or ''}"
    unwritten = _record_operator_stops(runtime, stops.journal, reason)
    rows = []
    for ref in sorted(owed):
        refusal = stops.refused.get(ref)
        rows.append(
            {
                "status": "ok" if refusal is None else "degraded",
                "step": "card-stop-retry",
                "ref": ref,
                "action": "head-stopped-by-pause" if refusal is None else "head-stop-failed",
                "reason": reason if refusal is None else refusal,
            }
        )
    if unwritten:
        rows.append(
            {
                "status": "degraded",
                "step": "card-stop-retry",
                "action": "head-stop-history-unwritten",
                "reason": "; ".join(unwritten),
            }
        )
    return rows


def _heads_before(records: dict[str, DispatcherRecord]) -> list[tuple[str, str, dict[str, Any]]]:
    """The run of each role a freeze stops directly; a launch intent's role is settled apart."""
    heads: list[tuple[str, str, dict[str, Any]]] = []
    for ref, record in sorted(records.items()):
        intent = launch_intent(record)
        intent_role = str(intent.get("role") or WORKER_ROLE) if intent else ""
        heads.extend(
            (ref, kind, role_run(record, kind)) for kind in (REVIEW_ROLE, WORKER_ROLE) if kind != intent_role
        )
    return heads


def _record_operator_stops(
    runtime: Any, stops: list[tuple[str, DispatcherRecord, str, dict[str, Any]]], reason: str
) -> list[str]:
    """Journal each head the freeze confirmed stopped; a refused write is the operator's warning."""
    warnings: list[str] = []
    for ref, record, kind, run in stops:
        try:
            record_head_stop(
                runtime, ref, record, kind=kind, cause=CAUSE_OPERATOR_STOP, reason=reason, before=run
            )
        except TaskError as exc:
            warnings.append(f"the {kind} stop of {ref} was not written to its history: {exc.message}")
    return warnings


def resume(runtime: Any, *, actor: str) -> dict[str, Any]:
    """Clear the pause and put back what a freeze stopped.

    A freeze relaunches stopped heads in their existing workspaces and restarts every wait clock. A
    card whose head reported while frozen gets no new head; the next tick moves it.
    """
    with file_lock(runtime.production_state.tick_lock):
        decision, report, warnings = _resume_under_lock(runtime, actor=actor)
    # Outside the lock: the render walks every record and may refuse, but the decision is made.
    return _with_status(runtime, decision, warnings=warnings, extra=report)


def auto_resume_expired_freeze(runtime: Any, *, source: str) -> dict[str, Any] | None:
    """Lift an automation-owned freeze that outlived its TTL. None when there is nothing to lift.

    The calling tick already holds the tick lock, so this takes none.
    """
    decision = auto_resume_status(runtime.pause.load())
    if not decision.get("eligible"):
        return None
    outcome = {**decision, "source": source}
    try:
        result = resume_locked(runtime, actor="auto-resume")
    except Exception as exc:  # noqa: BLE001 — a failed recovery is reported, it does not kill the tick
        # This caller names a failure by its class, so report the render's own error, not the wrapper.
        surfaced = exc.cause if isinstance(exc, PauseCommandCompleted) else exc
        return {**outcome, "resumed": False, "error": f"{type(surfaced).__name__}: {surfaced}"}
    return {
        **outcome,
        "resumed": True,
        "relaunched": result.get("relaunched", []),
        "parked": result.get("parked", []),
        "skipped": result.get("skipped", []),
    }


def resume_locked(runtime: Any, *, actor: str) -> dict[str, Any]:
    """`resume` without taking the tick lock, for callers that already hold it."""
    decision, report, warnings = _resume_under_lock(runtime, actor=actor)
    return _with_status(runtime, decision, warnings=warnings, extra=report)


def _resume_under_lock(runtime: Any, *, actor: str) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Do the resume and return its decision, report and warnings; the caller holds the tick lock.

    The decision survives a render that refuses, on :class:`PauseCommandCompleted`; the report (the
    relaunch lists and the cleared mirror) does not.
    """
    state = runtime.pause.load()
    mode = normalize_pause_mode(state.get("mode"))
    payload = runtime.production_state.load()
    if not mode:
        if not _marks_stored(payload):
            runtime.pause.clear()
            return {"step": "resume", "action": "noop"}, {}, []
        # A freeze that died before it wrote the flag still stopped these heads.
        mode = PauseMode.FREEZE
    buckets: dict[str, list[str]] = {"relaunched": [], "parked": [], "skipped": []}
    warnings: list[str] = []
    if _state_unreadable(payload):
        warnings.append("production state is unreadable: the pause is lifted but no head was relaunched")
    else:
        if mode == "freeze":
            records = runtime.production_state.records(payload)
            frozen_at = pause_timestamp(state.get("since")) or _first_mark(records)
            buckets = _resume_heads(runtime, state, records, payload)
            # Clearing their freeze marks hands observers back to the tick's reconciliation, the one
            # bring-up path, which already tells a dead head from a live one.
            buckets["observers_resumed"] = resume_observers(payload)
            _refresh_watchdog_windows(records, frozen_at)
            runtime.production_state.put_records(payload, records)
        payload["resumed_at"] = now_rfc3339()
        payload["resumed_by"] = actor or runtime.owner
        runtime.production_state.save(payload)
    mirror = clear_legacy_mirror(state)
    runtime.pause.clear()
    return (
        {"step": "resume", "action": "resumed", "resumed_mode": mode},
        {"legacy_mirror": mirror, **buckets},
        warnings,
    )


def settle_interrupted_freeze(
    runtime: Any, ref: str, records: dict[str, DispatcherRecord], payload: dict[str, Any]
) -> dict[str, Any] | None:
    """Bring back the heads of one card that a freeze stopped with no pause left to resume them.

    A freeze marks a record as its head goes down and writes the pause flag last, so one that died in
    between leaves marks that exempt the card from the wait watchdog for good. Only an unfrozen tick asks,
    so a mark it finds is such a mark. None when the card has nothing to bring back and goes on.
    """
    record = records.get(ref)
    if record is None or not _marked_records({ref: record}):
        return None
    marked = {ref: record}
    frozen_at = _first_mark(marked)
    marks = (record.paused_worker_at, record.paused_reviewer_at)
    if record.worker_continuation.red_transition_pending:
        # The tick finishes this transition itself and launches the next round's worker.
        buckets: dict[str, list[str]] = {"relaunched": [], "parked": [], "skipped": []}
        record.paused_worker_at = record.paused_reviewer_at = 0.0
    else:
        try:
            buckets = _resume_heads(runtime, {}, records, payload, marked=marked)
        except Exception:
            # The next tick tries again; a head that came up after all is then found and parked.
            record.paused_worker_at, record.paused_reviewer_at = marks
            raise
    _refresh_watchdog_windows(marked, frozen_at)
    runtime.save_records(payload, records)
    if not buckets["relaunched"] and not buckets["skipped"]:
        return None
    return {
        "status": "degraded" if buckets["skipped"] else "ok",
        "step": "interrupted-freeze",
        "pilot_ref": ref,
        "attempt_id": record.attempt_id,
        "action": "heads-restored",
        "reason": "a freeze stopped this card's heads and no pause is in effect",
        **buckets,
    }


def _marks_stored(payload: dict[str, Any]) -> bool:
    """Whether any stored record carries a freeze mark, read without converting the records.

    A resume with nothing to lift must not refuse over a record this release cannot read.
    """
    stored = payload.get("records")
    return isinstance(stored, dict) and any(
        isinstance(record, dict) and (record.get("paused_worker_at") or record.get("paused_reviewer_at"))
        for record in stored.values()
    )


def _marked_records(records: dict[str, DispatcherRecord]) -> dict[str, DispatcherRecord]:
    """The records on which a freeze marked a head as stopped."""
    return {
        ref: record for ref, record in records.items() if record.paused_worker_at or record.paused_reviewer_at
    }


def _first_mark(records: dict[str, DispatcherRecord]) -> float | None:
    """When the earliest marked head of these records was stopped."""
    marks = [at for record in records.values() for at in (record.paused_worker_at, record.paused_reviewer_at)]
    return min((at for at in marks if at), default=None)


def pause_status(runtime: Any) -> dict[str, Any]:
    """Pause state of the running dispatcher, with per-card head lines.

    The lines tell a head a freeze stopped from one that is not up yet.
    """
    state = runtime.pause.load()
    mode = normalize_pause_mode(state.get("mode"))
    payload = runtime.production_state.load()
    records = runtime.production_state.records(payload)
    stopped_worker = list(state.get("stopped_worker") or [])
    stopped_reviewer = list(state.get("stopped_reviewer") or [])
    excluded_worker = list(state.get("excluded_worker") or [])
    warnings: list[str] = []
    if state.get("corrupt"):
        warnings.append(f"pause file is unreadable and read as frozen: {runtime.pause.path}")
    out: dict[str, Any] = {
        "status": "ok",
        "step": "pause-status",
        "paused": bool(mode),
        "mode": mode,
        "pause_file": str(runtime.pause.path),
        "dispatcher": {
            "kind": "production",
            "phase": str(payload.get("phase") or "new"),
            "owner": str(payload.get("owner") or ""),
            "state_file": str(runtime.production_state.path),
        },
        "since": str(state.get("since") or ""),
        "actor": str(state.get("actor") or ""),
        "reason": str(state.get("reason") or ""),
        "stopped_worker": stopped_worker,
        "stopped_reviewer": stopped_reviewer,
        "stopped_observer": list(state.get("stopped_observer") or []),
        "excluded_worker": excluded_worker,
        "on_resume": on_resume_text(mode, stopped_worker, stopped_reviewer),
        # Answers "will this lift itself?": an automation freeze expires, a person's is held.
        "auto_resume": auto_resume_status(state),
        "legacy_mirror": state.get("legacy_mirror") if isinstance(state.get("legacy_mirror"), dict) else {},
        "heads": head_lines(records),
        "observers": observer_snapshot(payload),
        "warnings": warnings,
    }
    return out


def head_lines(records: dict[str, DispatcherRecord]) -> list[dict[str, Any]]:
    """One line per tracked card, in reference order: the one rule for what a missing head means.

    :mod:`ummanu.webproto.pause_reads` uses it too, so both surfaces give one answer.
    """
    return [_head_line(ref, record) for ref, record in sorted(records.items())]


def _head_line(ref: str, record: DispatcherRecord) -> dict[str, Any]:
    return {
        "ref": ref,
        "state": record.state,
        "worker": _head_state(record.handle or record.worker_leaf, record.paused_worker_at),
        "reviewer": _head_state(record.review_handle or record.review_leaf, record.paused_reviewer_at),
        "workspace": record.workspace,
    }


def _head_state(handle: str, paused_at: float) -> str:
    if handle:
        return "running"
    return "stopped-by-pause" if paused_at else "not-running"


def _state_unreadable(payload: dict[str, Any]) -> bool:
    return str(payload.get("phase") or "") == "unavailable"


def _excluded_paths(exclude_workspaces: list[str] | None) -> set[str]:
    return {os.path.abspath(os.path.expanduser(path)) for path in (exclude_workspaces or []) if path}


def _freeze_state_committing(runtime: Any, payload: dict[str, Any], records: dict[str, DispatcherRecord]):
    """Lend the host a flush of the freeze's records for the span it holds them."""

    def flush() -> None:
        runtime.production_state.put_records(payload, records)
        runtime.production_state.save(payload)

    return runtime.host.committing(flush)


@dataclass
class _FreezeStops:
    """What one freeze pass did to the card heads, by card reference."""

    worker: list[str] = field(default_factory=list)
    reviewer: list[str] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)
    #: Each card with a head the host would not confirm stopped, and what it answered per role.
    refused: dict[str, str] = field(default_factory=dict)
    #: The confirmed stops the head-change history is owed.
    journal: list[tuple[str, DispatcherRecord, str, dict[str, Any]]] = field(default_factory=list)


def _freeze_records(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, DispatcherRecord],
    selected: dict[str, DispatcherRecord],
    excluded_paths: set[str],
) -> _FreezeStops:
    """Stop the heads of `selected`, a part of `records`, each stop durable before its head is touched.

    An interrupted freeze leaves every stop it began on the record with the operator as initiator, so
    no later tick opens a second stop of a head nothing can identify.
    """
    before = _heads_before(selected)
    with _freeze_state_committing(runtime, payload, records):
        stops = _freeze_heads(runtime, selected, excluded_paths)
    stops.journal = [
        (ref, selected[ref], kind, run)
        for ref, kind, run in before
        if ref in (stops.reviewer if kind == REVIEW_ROLE else stops.worker)
    ]
    return stops


def _freeze_heads(
    runtime: Any, records: dict[str, DispatcherRecord], excluded_paths: set[str]
) -> _FreezeStops:
    """Stop the live heads a freeze must stop, and mark why they are gone.

    `stop` only, never `teardown`: uncommitted work stays as the head left it. Anything that names a
    head counts, the pid heartbeat included. A stop the host will not confirm keeps the identity and
    leaves `paused_*` unset, so resume cannot launch a second head beside it.

    An unresolved launch intent is stopped first, because until the record is saved it alone names
    that head.
    """
    stops = _FreezeStops()
    now = time.time()
    for ref, record in sorted(records.items()):
        if record.workspace and os.path.abspath(record.workspace) in excluded_paths:
            stops.excluded.append(ref)
            continue
        refusals: list[str] = []
        intent = launch_intent(record)
        unresolved_role = ""
        if intent:
            role = str(intent.get("role") or WORKER_ROLE)
            failure = stop_launch_intent(runtime, record, intent, role)
            if failure is not None:
                # An unconfirmed launch still owns its head: never mark that role stopped or stop it
                # again by a weaker identity. The other role must still be stopped.
                unresolved_role = role
                refusals.append(f"{role}: {scrub_host_output(failure)}")
            else:
                # A rework's reserved round survives the head that never started.
                keep_reserved_round(runtime, record, intent)
                if role == REVIEW_ROLE:
                    record.paused_reviewer_at = now
                    stops.reviewer.append(ref)
                else:
                    record.paused_worker_at = now
                    stops.worker.append(ref)
        if unresolved_role != REVIEW_ROLE and (
            record.review_handle or record.review_leaf or record.review_pid_file
        ):
            try:
                end_review_pane(runtime.host, record, STOPPED_BY_OPERATOR)
            except HostError as exc:
                # Keep the reviewer's identity and pause stamp untouched; the worker stop is still owed.
                refusals.append(f"{REVIEW_ROLE}: {scrub_host_output(str(exc))}")
            else:
                record.paused_reviewer_at = now
                if ref not in stops.reviewer:
                    stops.reviewer.append(ref)
        if unresolved_role != WORKER_ROLE and (record.handle or record.worker_leaf or record.worker_pid_file):
            try:
                runtime.host.stop_head(record, WORKER_ROLE, STOPPED_BY_OPERATOR)
            except HostError as exc:
                # Keep the worker's identity so resume cannot launch beside it.
                refusals.append(f"{WORKER_ROLE}: {scrub_host_output(str(exc))}")
            else:
                forget_role_head(record, WORKER_ROLE)
                record.paused_worker_at = now
                if ref not in stops.worker:
                    stops.worker.append(ref)
        if refusals:
            stops.refused[ref] = "; ".join(refusals)
    return stops


def _resume_heads(
    runtime: Any,
    state: dict[str, Any],
    records: dict[str, DispatcherRecord],
    payload: dict[str, Any],
    *,
    marked: dict[str, DispatcherRecord] | None = None,
) -> dict[str, list[str]]:
    """Relaunch the heads this pause lists and those a freeze marked on the records.

    A freeze that died before it wrote its lists leaves only the marks. `marked` narrows them to some of
    the records; every visited mark is cleared.
    """
    marked = _marked_records(records) if marked is None else marked
    reviewers = {ref for ref, record in marked.items() if record.paused_reviewer_at}
    workers = {ref for ref, record in marked.items() if record.paused_worker_at}
    relaunched: list[str] = []
    parked: list[str] = []
    skipped: list[str] = []

    for ref in sorted({*(state.get("stopped_reviewer") or []), *reviewers}):
        record = records.get(ref)
        if record is None:
            skipped.append(f"{ref}:reviewer")
            continue
        if record.review_handle or record.review_leaf or record.review_pid_file or launch_intent(record):
            # An adopted head may be known by its heartbeat alone. A failed resume is retried by the next
            # tick's TTL check, and relaunching a head that is back would double it. An unresolved intent is
            # the tick's own recovery to settle.
            record.paused_reviewer_at = 0.0
            parked.append(f"{ref}:reviewer")
            continue
        record.paused_reviewer_at = 0.0
        task = _load_task(runtime, ref)
        if task is None or task.get("state") not in {CardState.VALIDATE, CardState.REVIEW}:
            skipped.append(f"{ref}:reviewer")
            continue
        if _last_marker(task, record.review_baseline, REVIEW_MARKERS):
            # The verdict was posted before the freeze; the next tick acts on it without a new reviewer.
            parked.append(f"{ref}:reviewer")
            continue
        outcome = start_review(
            runtime,
            task,
            records,
            record,
            record.attempt_id,
            action="review-resumed",
            payload=payload,
        )
        (relaunched if outcome.get("status") == "ok" else skipped).append(f"{ref}:reviewer")

    for ref in sorted({*(state.get("stopped_worker") or []), *workers}):
        record = records.get(ref)
        if record is None:
            skipped.append(f"{ref}:worker")
            continue
        if record.handle or record.worker_leaf or record.worker_pid_file or launch_intent(record):
            record.paused_worker_at = 0.0
            parked.append(f"{ref}:worker")
            continue
        record.paused_worker_at = 0.0
        task = _load_task(runtime, ref)
        if task is None or task.get("state") != CardState.IN_PROGRESS or not record.workspace:
            # The card no longer wants a worker head, so the tick owns it from here.
            parked.append(f"{ref}:worker")
            continue
        if _last_marker(task, record.comment_baseline, WORKER_REPORT_MARKERS):
            parked.append(f"{ref}:worker")
            continue
        # The intent is on disk before the head exists, so a resume that dies mid-relaunch is adopted
        # rather than doubled.
        failure = write_launch_intent(
            runtime,
            payload,
            records,
            ref,
            record,
            role=WORKER_ROLE,
            action="worker-resume",
            head=record.head,
            workspace=record.workspace,
            task=task,
        )
        if failure is not None:
            skipped.append(f"{ref}:worker")
            continue
        try:
            launched = runtime.host.restart_worker(
                task,
                record,
                heartbeat_run_id=str((record.launch_intent or {}).get("run_id") or ""),
            )
        except Exception as exc:  # noqa: BLE001 — one failed relaunch must not strand the others
            if isinstance(exc, HeadLaunchAborted) or launch_left_a_head(record):
                # A head may be running whatever the failure claimed. Its intent stays on disk so the
                # next tick can adopt or stop it.
                aborted = (
                    exc
                    if isinstance(exc, HeadLaunchAborted)
                    else HeadLaunchAborted(str(exc), workspace=record.workspace)
                )
                mark_launch_aborted(runtime, payload, records, ref, record, aborted)
                skipped.append(f"{ref}:worker")
                continue
            # The card stays In progress under the ordinary wait watchdog, which respawns it once and
            # then escalates to Blocked.
            clear_launch_intent(record)
            record.handle = ""
            record.worker_leaf = ""
            skipped.append(f"{ref}:worker")
            continue
        # Everything left can fail over a worker that already runs, so its pane and launch snapshot
        # are fixed on disk first.
        confirm_launch_intent(
            runtime,
            payload,
            records,
            ref,
            record,
            handle=launched.handle,
            leaf=launched.leaf,
            run=launched.run,
            head_run=dict(launched.head_run),
        )
        record.handle = launched.handle
        record.worker_leaf = launched.leaf
        clear_launch_intent(record)
        record.state = "claimed"
        # A resume is a real bring-up: a registry repin during the freeze can configure the head
        # differently, so the round records the one that came back.
        runtime.record_worker_routing(task, record, launched.run)
        record.worker_started_at = record.worker_progress_at = time.time()
        relaunched.append(f"{ref}:worker")

    return {"relaunched": relaunched, "parked": parked, "skipped": skipped}


def _refresh_watchdog_windows(records: dict[str, DispatcherRecord], frozen_at: float | None) -> None:
    """Restart every open wait clock at resume, or the first tick would read the freeze as silence."""
    now = time.time()
    for record in records.values():
        marker = record.worker_stale_round
        if marker.started_at and not marker.fact:
            # A retry after saving the records but before clearing the pause must not shift twice.
            if frozen_at is not None:
                marker.started_at += max(0.0, now - max(frozen_at, marker.resumed_at, marker.started_at))
            marker.resumed_at = now
        if record.worker_waiting_since:
            record.worker_waiting_since = now
            record.worker_progress_at = now
            record.worker_idle_since = 0.0
        if record.review_waiting_since:
            record.review_waiting_since = now
            record.review_progress_at = now
            record.review_idle_since = 0.0
        if record.gate_pending_since:
            record.gate_pending_since = now


def _load_task(runtime: Any, ref: str) -> dict[str, Any] | None:
    try:
        return runtime.reader.show(ref)
    except TaskError:
        return None
