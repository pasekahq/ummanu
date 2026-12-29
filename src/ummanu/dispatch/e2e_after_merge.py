"""The e2e stage after the merge: one run on `main` for every card merged since the last.

For projects that declare `placement: after_merge`. A card whose merge commit has green post-merge CI
joins its project's pending set; one run at a time covers the newest pending merge SHA and its pending
ancestors, on a branch the dispatcher owns, since `main` may have moved past that SHA. The newest covered
card, the carrier, holds the run record. The queues live in the dispatcher's production state, but the
board's marks and run records are authoritative and rebuild them.

The intent and its charge commit before anything reaches GitHub, and a dispatch is never repeated. Queue
shape, budget, recovery and outcomes are in docs/protocols/e2e.md, "After merge".
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Any

from ummanu.board import (
    e2e_budget,
    e2e_disposition,
    e2e_record,
    owner_decisions,
    po_execution,
    po_origin as origin_field,
    wait_card,
)
from ummanu.board.e2e_record import (
    AFTER_MERGE,
    AM_BLOCKED,
    AM_BUDGET_WAIT,
    AM_COVERED,
    AM_DECLINED,
    AM_GREEN,
    AM_PENDING,
    AM_RED,
    AM_REQUEUED,
    FAILURE,
    REF_UNANSWERED,
    REFUSED,
    SENT,
    SUCCESS,
    AfterMergeMark,
    E2eRun,
    E2eState,
)
from ummanu.board.models import CardState
from ummanu.board.terminal_taxonomy import normalize_terminal_taxonomy
from ummanu.board.tick_snapshot import current_snapshot, select_cards
from ummanu.dispatch.e2e import (
    AFTER_MERGE_REF_PREFIX,
    E2E_REF_RETRY_SECONDS,
    DispatchRefused,
    E2eDeclaration,
    create_ref,
    declared_e2e,
    delete_ref,
    dispatch_workflow,
    is_ancestor,
)
from ummanu.dispatch.e2e_stage import (
    IDENTIFIED_BY_ANSWER,
    _decision_card,
    _red_evidence,
    _standing_refusal,
    create_run_wait,
    identify_run,
    join_decision,
    past_deadline,
    stage_request_id,
    store_failed,
    utcnow,
)
from ummanu.dispatch.github_ci import name_with_owner as _name_with_owner
from ummanu.dispatch.helpers import safe_one_line, scrub_host_output
from ummanu.dispatch.state import request_token
from ummanu.dispatch.types import GateTransportError, HostError
from ummanu.kernel.errors import TaskError

#: The dispatcher production-state key of every project's after-merge queue.
AFTER_MERGE_KEY = "e2e_after_merge"
#: The production-state key of the runs whose settled disposition every covered card was told.
TOLD_KEY = "e2e_after_merge_told"
STEP = "e2e-after-merge"
#: The dispatch-id infix of an after-merge run: `<carrier>-e2e-am-<n>-<random>`.
DISPATCH_INFIX = e2e_budget.AFTER_MERGE_DISPATCH_INFIX
#: The Blocked reason of a hotfix card nobody owns.
UNOWNED_HOTFIX_REASON = "after-merge e2e red, no sprint or origin owns it"
#: How much of the red run's evidence a hotfix card carries at most.
_EVIDENCE_LIMIT = 12000


# --- the queue ------------------------------------------------------------------------------------


def queues(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Every project's after-merge queue in the dispatcher production state, created on first use."""
    raw = payload.get(AFTER_MERGE_KEY)
    if not isinstance(raw, dict):
        raw = {}
        payload[AFTER_MERGE_KEY] = raw
    return raw


def _queue(payload: dict[str, Any], project: str) -> dict[str, Any]:
    queue = queues(payload).setdefault(project, {})
    queue.setdefault("pending", [])
    queue.setdefault("run", None)
    queue.setdefault("budget_waits", [])
    queue.setdefault("cleanup", [])
    return queue


def _outcome(
    project: str, action: str, *, ref: str = "", status: str = "ok", **fields: Any
) -> dict[str, Any]:
    return {"status": status, "step": STEP, "action": action, "project": project, "pilot_ref": ref, **fields}


@dataclass(frozen=True)
class Enqueued:
    """What :func:`enqueue` made of a resolved post-merge watch.

    `settled` allows dropping the watch: its card is queued or owes no after-merge run. When that could not
    be established the watch is kept with its published CI fact and the next pass asks again. `outcome` is
    what the tick reports, if anything.
    """

    settled: bool
    outcome: dict[str, Any] | None = None


def enqueue(runtime: Any, payload: dict[str, Any], watch: dict[str, Any]) -> Enqueued:
    """Queue the card of a green post-merge watch when its project declares `placement: after_merge`.

    Idempotent per card and merge SHA, across pending, the run in flight and the board's mark, so a replay
    after a save that kept both the queued card and the watch queues it once.
    """
    result = watch.get("result") if isinstance(watch.get("result"), dict) else {}
    if result.get("result") != "green":
        return Enqueued(True)
    project = str(watch.get("project") or "")
    ref = str(watch.get("ref") or "")
    merge_sha = str(result.get("merge_sha") or watch.get("merge_sha") or "")
    try:
        declaration = declared_e2e(runtime.host, project)
    except HostError as exc:
        return Enqueued(
            False,
            _outcome(
                project,
                "e2e-after-merge-not-queued",
                ref=ref,
                status="degraded",
                reason=(
                    f"the e2e declaration cannot be read: {scrub_host_output(str(exc))}; the post-merge watch is "
                    "kept and the card is queued once it can be"
                ),
            ),
        )
    if declaration is None or not declaration.after_merge or not ref or not merge_sha:
        return Enqueued(True)
    queue = _queue(payload, project)
    run = queue.get("run") or {}
    known = {(str(entry.get("ref")), str(entry.get("merge_sha"))) for entry in queue["pending"]} | {
        (str(entry.get("ref")), str(entry.get("merge_sha"))) for entry in run.get("entries") or []
    }
    if (ref, merge_sha) in known:
        return Enqueued(True)
    try:
        task = runtime.reader.show(ref)
        if not e2e_disposition.source_obligation(task, superseded=runtime.writer._card_superseded(ref)):
            return Enqueued(True)
        mark = e2e_record.e2e_state(task).after_merge
        if mark is not None and mark.merge_sha == merge_sha:
            return Enqueued(True)
        proposed = AfterMergeMark(
            merge_sha=merge_sha, state=AM_PENDING, charged=list(mark.charged) if mark else []
        )
        if (
            runtime.writer.record_after_merge_projection(
                role="dispatcher",
                actor=runtime.owner,
                reference=ref,
                expected=mark,
                proposed=proposed,
                published_merge=True,
            )
            is None
        ):
            return Enqueued(
                False,
                _outcome(
                    project,
                    "e2e-after-merge-not-queued",
                    ref=ref,
                    status="degraded",
                    reason="Merge ownership changed during pending admission; keep the watch",
                ),
            )
    except TaskError as exc:
        return Enqueued(
            False,
            _outcome(
                project,
                "e2e-after-merge-not-queued",
                ref=ref,
                status="degraded",
                reason=f"the card cannot be read: {exc.code}: {exc.message}; the post-merge watch is kept",
            ),
        )
    queue["pending"] = [entry for entry in queue["pending"] if entry["ref"] != ref]
    queue["pending"].append(
        {
            "ref": ref,
            "merge_sha": merge_sha,
            "sprint": str(watch.get("sprint") or ""),
            "merged_at": float(watch.get("started_at") or time.time()),
            "repo": str(watch.get("repo") or ""),
            "base": str(watch.get("base") or ""),
            "marked": True,
        }
    )
    return Enqueued(True, _outcome(project, "e2e-after-merge-queued", ref=ref, merge_sha=merge_sha))


def reconcile_after_merge(
    runtime: Any, payload: dict[str, Any], records: dict[str, Any]
) -> list[dict[str, Any]]:
    """Advance every project's after-merge queue once: a project never waits on another."""
    outcomes: list[dict[str, Any]] = []
    # The board is authoritative even for drained queues. Each carrier is isolated: one unreadable run must
    # not starve another's disposition.
    try:
        snapshot = current_snapshot(runtime.reader)
        if snapshot is not None and snapshot.archive_error is not None:
            raise snapshot.archive_error
        cards = (
            select_cards(runtime.reader, include_archived=True)
            if snapshot is not None
            else (runtime.reader.list() + runtime.reader.archived_after_merge_cards())
        )
    except (TaskError, ValueError, TypeError, KeyError) as exc:
        cards = []
        outcomes.append(_outcome("", "e2e-after-merge-route-unread", status="degraded", reason=str(exc)))
        try:
            cards = select_cards(runtime.reader)
        except (TaskError, ValueError, TypeError, KeyError) as active_exc:
            outcomes.append(
                _outcome("", "e2e-after-merge-route-unread", status="degraded", reason=str(active_exc))
            )
    states = {card["ref"]: e2e_record.e2e_state(card) for card in cards}
    settled_runs = {
        run.dispatch_id: (run.disposition_result or {}).get("status") == "settled"
        for state in states.values()
        for run in state.after_merge_runs
    }
    known = payload.get(TOLD_KEY) or []
    # The board decides: after a restore from an older checkpoint a run can be unsettled again, and then
    # its cards are told again.
    kept = [dispatch_id for dispatch_id in known if settled_runs.get(dispatch_id, True)]
    if kept != known:
        payload[TOLD_KEY] = kept
        runtime.save_records(payload, records)
    told = {dispatch_id for dispatch_id in kept if dispatch_id in settled_runs}
    unowned = {
        card["ref"]
        for card in cards
        if card.get("type") == "code"
        and card.get("state") == CardState.BLOCKED
        and not card.get("sprint")
        and not origin_field.po_origin(card)
    }
    carriers = {
        ref
        for ref, state in states.items()
        if any(not _finished(run, ref, states, unowned, told) for run in state.after_merge_runs)
    }
    # A hotfix create can name a carrier outside the active listing, or a run that does not name it yet.
    routed: set[str] = set()
    for hotfix in cards:
        if hotfix["ref"] not in unowned:
            continue
        try:
            for event in runtime.audit.events(hotfix["ref"], kind="created"):
                request = str(event.get("request_id") or "")
                if not request.startswith(e2e_record.AFTER_MERGE_HOTFIX_REQUEST_PREFIX):
                    continue
                dispatch_id = request.removeprefix(e2e_record.AFTER_MERGE_HOTFIX_REQUEST_PREFIX)
                if dispatch_id not in told:
                    routed.add(dispatch_id)
                    carriers.add(dispatch_id.split(DISPATCH_INFIX, 1)[0])
        except (TaskError, ValueError, TypeError, KeyError) as exc:
            outcomes.append(
                _outcome(
                    str(hotfix.get("project") or ""),
                    "e2e-after-merge-route-unread",
                    ref=hotfix["ref"],
                    status="degraded",
                    reason=str(exc),
                )
            )
    # A disposition settled below can return its covered marks to pending in this same pass.
    settled: set[str] = set()
    for carrier_ref in sorted(carriers):
        try:
            carrier = runtime.reader.show(carrier_ref)
            current = e2e_record.e2e_state(carrier)
            runs = [
                run
                for run in current.after_merge_runs
                if run.dispatch_id in routed
                or not _finished(run, carrier_ref, {**states, carrier_ref: current}, unowned, told)
            ]
            run_ids = [run.dispatch_id for run in runs]
            settled.update(item["ref"] for run in runs for item in run.covered)
        except (TaskError, ValueError, TypeError, KeyError) as exc:
            outcomes.append(
                _outcome(
                    "", "e2e-after-merge-route-unread", ref=carrier_ref, status="degraded", reason=str(exc)
                )
            )
            continue
        for dispatch_id in run_ids:
            try:
                outcome = _reconcile_disposition(runtime, payload, records, carrier_ref, dispatch_id)
                if outcome:
                    outcomes.append(outcome)
            except (TaskError, HostError, OSError, ValueError, TypeError, KeyError) as exc:
                outcomes.append(
                    _outcome(
                        str(carrier["project"]),
                        "e2e-after-merge-disposition-unread",
                        ref=carrier_ref,
                        status="degraded",
                        reason=str(exc),
                    )
                )
    outcomes += _recover_pending(runtime, payload, records, cards, settled)
    for project in sorted(queues(payload)):
        try:
            outcomes += _advance(runtime, payload, records, project)
        except (TaskError, HostError, OSError, ValueError, TypeError, KeyError) as exc:
            outcomes.append(
                _outcome(
                    project,
                    "e2e-after-merge-failed",
                    status="degraded",
                    reason=f"{type(exc).__name__}: {exc}",
                )
            )
        queue = queues(payload).get(project)
        if isinstance(queue, dict) and not any(
            queue.get(key) for key in ("pending", "run", "budget_waits", "cleanup")
        ):
            del queues(payload)[project]
            runtime.save_records(payload, records)
    return outcomes


def _finished(
    run: E2eRun, carrier: str, states: dict[str, E2eState], unowned: set[str], told: set[str]
) -> bool:
    """Whether nothing is left to do for the run, judged from this pass's listing alone.

    True only for a run acted on whose branch is gone. A covered card the listing does not have counts as
    owed, and so does a hotfix among the `unowned` Blocked ones.
    """
    if not run.acted or (run.git_ref and run.git_ref_state != "deleted"):
        return False
    if run.disposition:
        return run.dispatch_id in told
    if run.hotfix in unowned:
        return False
    red = run.resolution == AM_RED and bool(run.hotfix)
    if not red and (run.resolution not in {AM_REQUEUED, AM_BLOCKED} or _safe_retry(run)):
        return True
    for item in run.covered:
        state = states.get(item["ref"])
        if state is None:
            return False
        mark = state.after_merge
        if red and mark is not None and mark.state == AM_RED and mark.hotfix == run.hotfix:
            continue
        # A mark that a later merge or run took over is not this run's any more.
        if e2e_disposition.owns_mark(
            mark, run=run, carrier=carrier, covered=item, runs=states[carrier].after_merge_runs
        ):
            return False
    return True


def _advance(
    runtime: Any, payload: dict[str, Any], records: dict[str, Any], project: str
) -> list[dict[str, Any]]:
    queue = _queue(payload, project)
    outcomes = _progress(runtime, payload, records, project, queue)
    # Last, so a branch whose run was acted on this tick is included.
    return outcomes + _cleanup_refs(runtime, payload, records, project, queue)


def _progress(
    runtime: Any, payload: dict[str, Any], records: dict[str, Any], project: str, queue: dict[str, Any]
) -> list[dict[str, Any]]:
    outcomes: list[dict[str, Any]] = []
    _mark_queued(runtime, payload, records, queue)
    if queue["run"]:
        settled, done = _settle(runtime, payload, records, project, queue)
        if settled is not None:
            outcomes.append(settled)
        if not done:
            return outcomes
        _mark_queued(runtime, payload, records, queue)
    declined = _standing_declines(runtime, payload, records, project, queue)
    if declined is not None:
        outcomes.append(declined)
    if queue["budget_waits"]:
        held = _budget_recheck(runtime, payload, records, project, queue)
        if held is not None:
            return [*outcomes, held]
    if queue["pending"]:
        started = _start(runtime, payload, records, project, queue)
        if started is not None:
            outcomes.append(started)
    return outcomes


def _mark_queued(
    runtime: Any, payload: dict[str, Any], records: dict[str, Any], queue: dict[str, Any]
) -> None:
    """Mark every newly queued card pending on the board; one without a live obligation leaves the queue."""
    changed = False
    for entry in list(queue["pending"]):
        task = runtime.reader.show(str(entry["ref"]))
        superseded = runtime.writer._card_superseded(task["ref"])
        if entry.get("marked"):
            if (
                e2e_disposition.source_obligation(task, superseded=superseded)
                and e2e_record.e2e_state(task).after_merge is None
            ):
                raise TaskError("backend_error", "Queued obligation has no readable committed mark", 1)
            if not e2e_disposition.pending_mark(task, superseded=superseded, merge_sha=entry["merge_sha"]):
                queue["pending"].remove(entry)
                changed = True
            continue
        state = e2e_record.e2e_state(task)
        previous = state.after_merge
        # A new merge is bound by its post-merge CI event, reread under the writer's locks: a queue alone
        # cannot replace a current merge.
        if previous and previous.merge_sha == entry["merge_sha"]:
            admitted = e2e_disposition.pending_mark(task, superseded=superseded, merge_sha=entry["merge_sha"])
        else:
            proposed = AfterMergeMark(
                merge_sha=str(entry["merge_sha"]),
                state=AM_PENDING,
                charged=list(previous.charged) if previous else [],
            )
            admitted = (
                runtime.writer.record_after_merge_projection(
                    role="dispatcher",
                    actor=runtime.owner,
                    reference=task["ref"],
                    expected=previous,
                    proposed=proposed,
                    published_merge=True,
                )
                is not None
            )
        if admitted:
            entry["marked"] = True
        else:
            queue["pending"].remove(entry)
        changed = True
    if changed:
        runtime.save_records(payload, records)


def _reconcile_disposition(
    runtime: Any, payload: dict[str, Any], records: dict[str, Any], carrier_ref: str, dispatch_id: str
) -> dict[str, Any] | None:
    """Rebuild a run's queue and cleanup entries, then apply its PO disposition; None when nothing changed."""
    carrier = runtime.reader.show(carrier_ref)
    project = str(carrier["project"])
    state = e2e_record.e2e_state(carrier)
    run = state.after_merge_run(dispatch_id)
    if run is None:
        return None
    if not run.acted:
        queue = _queue(payload, project)
        if not queue["run"]:
            queue["run"] = {
                "carrier": carrier_ref,
                "dispatch_id": dispatch_id,
                "sha": run.sha,
                "entries": [
                    {
                        **item,
                        "repo": run.repo,
                        "sprint": str(carrier.get("sprint") or ""),
                        "merged_at": 0,
                        "marked": True,
                    }
                    for item in run.covered
                ],
            }
            runtime.save_records(payload, records)
    elif run.git_ref and run.git_ref_state != "deleted":
        queue = _queue(payload, project)
        if not any(item["dispatch_id"] == dispatch_id for item in queue["cleanup"]):
            queue["cleanup"].append(
                {"carrier": carrier_ref, "dispatch_id": dispatch_id, "repo": run.repo, "ref": run.git_ref}
            )
            runtime.save_records(payload, records)
    if not run.disposition:
        if run.resolution == AM_RED and run.hotfix and not _red_marked(runtime, run):
            _red(runtime, project, carrier_ref, state, run)
        elif (
            (run.acted or run.closing or run.result)
            and run.resolution in {AM_REQUEUED, AM_BLOCKED}
            and not _safe_retry(run)
        ):
            run.disposition = _disposition(
                runtime,
                project,
                carrier_ref,
                run,
                "Resolve the unconfirmed after-merge result before any further paid run. "
                "Investigate the prior effect and record retry, decline or concrete planned follow-up.",
            )
            _persist_run(runtime, carrier_ref, state, run)
    if not run.disposition:
        return None
    effect = runtime.writer.reconcile_after_merge_disposition(
        role="dispatcher", actor=runtime.owner, carrier=carrier_ref, dispatch_id=dispatch_id
    )
    changed = effect.pop("changed")
    # The board receipt and marks commit first: a lost save or queue recovers from the same pending marks
    # next pass, without a second completion or charge.
    publication = {key: value for key, value in effect.items() if key != "covered"}
    for item in run.covered:
        ref = item["ref"]
        runtime.writer.comment(
            role="dispatcher",
            actor=runtime.owner,
            reference=ref,
            body=(
                f"PO operation {run.disposition} for after-merge run {dispatch_id}: {effect['status']}; {effect['reason']}. "
                + (
                    f"Live holder: {effect['holder']}."
                    if effect["holder"]
                    else "No wait on the completed operation."
                )
                + " Retry, if explicitly selected, still requires normal standing/budget admission."
            ),
            request_id=stage_request_id(
                "e2e-am-disposition-" + ref + "-" + effect["status"],
                dispatch_id
                + "-"
                + hashlib.sha256(json.dumps(publication, sort_keys=True).encode()).hexdigest()[:16],
            ),
        )
    told = payload.get(TOLD_KEY) or []
    if effect["status"] == "settled" and dispatch_id not in told:
        # The receipt never changes again, and a pass cut short before this line repeats the comments.
        payload[TOLD_KEY] = [*told, dispatch_id]
        runtime.save_records(payload, records)
    if not changed:
        return None
    return _outcome(
        project,
        "e2e-after-merge-disposition-" + effect["status"],
        ref=carrier_ref,
        status="degraded" if effect["status"] == "neutral" else "ok",
        disposition_action=effect["action"],
        disposition_status=effect["status"],
        **{key: value for key, value in effect.items() if key not in {"action", "status"}},
    )


def _recover_pending(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, Any],
    cards: list[dict[str, Any]],
    settled: set[str] | frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Requeue cards whose pending marks outlived a lost queue or an unsaved transition."""
    changed = False
    outcomes = []
    for card in cards:
        # Only a pending or budget-waiting mark, or a card a disposition of this pass covers, earns the
        # per-card reads. A mark that turns pending after the snapshot is picked up next tick.
        listed = e2e_record.e2e_state(card).after_merge
        if card["ref"] not in settled and (
            listed is None or listed.state not in {AM_PENDING, AM_BUDGET_WAIT}
        ):
            continue
        try:
            task = runtime.reader.show(card["ref"])
            mark = e2e_record.e2e_state(task).after_merge
            if not e2e_disposition.pending_mark(
                task, superseded=runtime.writer._card_superseded(task["ref"])
            ):
                continue
            project = str(task["project"])
            queue = _queue(payload, project)
            if mark.state == AM_BUDGET_WAIT:
                wait = next(
                    (wait for wait in queue["budget_waits"] if wait["decision"] == mark.decision), None
                )
                if wait is None:
                    wait = _recover_budget_wait(runtime, task, mark)
                    queue["budget_waits"].append(wait)
                    changed = True
                if task["ref"] not in wait["cards"]:
                    wait["cards"].append(task["ref"])
                    changed = True
            existing = [*queue["pending"], *((queue.get("run") or {}).get("entries") or [])]
            if any(
                entry["ref"] == task["ref"] and entry["merge_sha"] == mark.merge_sha for entry in existing
            ):
                continue
            carried = (
                e2e_record.e2e_state(runtime.reader.show(mark.carrier)).after_merge_run(mark.dispatch_id)
                if mark.carrier and mark.dispatch_id
                else None
            )
            queue["pending"].append(
                {
                    "ref": task["ref"],
                    "merge_sha": mark.merge_sha,
                    "sprint": str(task.get("sprint") or ""),
                    "merged_at": time.time(),
                    "repo": carried.repo if carried else "",
                    "base": "main",
                    "marked": True,
                }
            )
            changed = True
        except TaskError as exc:
            outcomes.append(
                _outcome(
                    str(card.get("project") or ""),
                    "e2e-after-merge-pending-unread",
                    ref=card["ref"],
                    status="degraded",
                    reason=f"{exc.code}: {exc.message}",
                )
            )
    if changed:
        runtime.save_records(payload, records)
    return outcomes


def _recover_budget_wait(runtime: Any, task: dict[str, Any], mark: AfterMergeMark) -> dict[str, Any]:
    """Rebuild a budget wait and its generation from the decision card's own create request id."""
    decision = runtime.reader.show(mark.decision)
    for event in runtime.audit.events(mark.decision, kind="created"):
        if (event.get("actor") or {}).get("role") != "dispatcher":
            continue
        request = str(event.get("request_id") or "")
        spent = e2e_budget.batch_decision_cards(request)
        if spent:
            return {
                "decision": mark.decision,
                "generation": int(request.split("-")[3]),
                "scope": "cards",
                "scope_ref": task["ref"],
                "request_id": request,
                "spent": spent,
                "cards": [],
            }
        sprint = str(decision.get("sprint") or "")
        if sprint and request.startswith(e2e_budget.decision_prefix(sprint)):
            return {
                "decision": mark.decision,
                "generation": int(request.removeprefix(e2e_budget.decision_prefix(sprint))),
                "scope": "sprint",
                "scope_ref": sprint,
                "cards": [],
            }
    raise TaskError("backend_error", "after-merge budget holder has no supported committed budget create", 1)


def _persist(runtime: Any, ref: str, state: E2eState) -> None:
    runtime.writer.record_e2e_state(role="dispatcher", actor=runtime.owner, reference=ref, state=state.text())


def _persist_run(runtime: Any, ref: str, state: E2eState, run: E2eRun) -> None:
    current = runtime.writer.record_after_merge_run(
        role="dispatcher", actor=runtime.owner, reference=ref, run=run
    )
    state.after_merge = current.after_merge


def _remark(
    runtime: Any,
    ref: str,
    carrier_ref: str,
    carrier_state: E2eState,
    *,
    run: E2eRun | None = None,
    **changes: Any,
) -> None:
    """Rewrite one covered card's mark; the carrier's goes into the state that also holds the run."""
    if run is not None:
        current = runtime.writer.record_after_merge_mark(
            role="dispatcher",
            actor=runtime.owner,
            reference=ref,
            carrier=carrier_ref,
            run=run,
            changes=changes,
        )
        if ref == carrier_ref:
            carrier_state.after_merge = current.after_merge
        return
    if ref == carrier_ref:
        state = carrier_state
    else:
        state = e2e_record.e2e_state(runtime.reader.show(ref))
    expected = state.after_merge
    mark = (
        AfterMergeMark(**asdict(expected))
        if expected
        else AfterMergeMark(merge_sha=str(changes.get("merge_sha") or ""))
    )
    for name, value in changes.items():
        setattr(mark, name, value)
    current = runtime.writer.record_after_merge_projection(
        role="dispatcher", actor=runtime.owner, reference=ref, expected=expected, proposed=mark
    )
    if current is not None:
        state.after_merge = current.after_merge


def _sprint_open(runtime: Any, sprint: str) -> bool:
    if not sprint:
        return False
    try:
        return str(runtime.sprints.show(sprint, include_cards=False).get("status") or "") == "open"
    except TaskError as exc:
        if exc.code == "not_found":
            return False
        raise


def _repo(runtime: Any, project: str, entries: list[dict[str, Any]]) -> str:
    for entry in entries:
        if entry.get("repo"):
            return str(entry["repo"])
    from ummanu.dispatch.post_merge import _repo_dir

    repo_dir = _repo_dir(runtime, project)
    if repo_dir is None:
        raise HostError(f"project {project} has no registered checkout to name its repository from")
    return _name_with_owner(runtime.host, str(repo_dir))


# --- starting a run ---------------------------------------------------------------------------------


def _start(
    runtime: Any, payload: dict[str, Any], records: dict[str, Any], project: str, queue: dict[str, Any]
) -> dict[str, Any] | None:
    """Pick the target and the covered cards, charge and write the intent, then dispatch once."""
    try:
        declaration = declared_e2e(runtime.host, project)
    except HostError as exc:
        return _outcome(
            project,
            "e2e-after-merge-declaration-unreadable",
            status="degraded",
            reason=scrub_host_output(str(exc)),
        )
    if declaration is None or not declaration.after_merge:
        return _decline_all(
            runtime,
            payload,
            records,
            project,
            queue,
            "the project's adapter no longer declares an after-merge e2e stage, so no run covers it",
        )
    pending = sorted(queue["pending"], key=lambda entry: float(entry.get("merged_at") or 0))
    target = pending[-1]
    try:
        repo = _repo(runtime, project, pending)
        # Rebuilt queues may lack merge timestamps, so the newest descendant is chosen by ancestry.
        for candidate in pending:
            if is_ancestor(runtime.host, repo, str(target["merge_sha"]), str(candidate["merge_sha"])):
                target = candidate
        covered = [
            entry
            for entry in pending
            if is_ancestor(runtime.host, repo, str(entry["merge_sha"]), str(target["merge_sha"]))
        ]
        # The target is also the budget and question carrier, so it goes last.
        covered = [entry for entry in covered if entry is not target] + [target]
    except HostError as exc:
        # Nothing is written or dispatched yet: the next tick asks again.
        return _outcome(
            project,
            "e2e-after-merge-picking",
            status="degraded",
            reason=f"the target could not be chosen: {scrub_host_output(str(exc))}",
        )
    carrier_ref = str(target["ref"])
    tasks = {str(entry["ref"]): runtime.reader.show(str(entry["ref"])) for entry in covered}
    states = {ref: e2e_record.e2e_state(task) for ref, task in tasks.items()}
    expected = {ref: state.after_merge for ref, state in states.items()}
    carrier_state = states[carrier_ref]
    sprint = str(tasks[carrier_ref].get("sprint") or "")
    sprint = sprint if _sprint_open(runtime, sprint) else ""
    sha = str(target["merge_sha"])
    dispatch_id = (
        f"{carrier_ref}{DISPATCH_INFIX}{len(carrier_state.after_merge_runs) + 1}-{secrets.token_hex(4)}"
    )
    git_ref = AFTER_MERGE_REF_PREFIX + dispatch_id
    run = E2eRun(
        dispatch_id=dispatch_id,
        sha=sha,
        repo=repo,
        branch=git_ref,
        workflow=declaration.workflow,
        intent_at=wait_card.utc_text(utcnow()),
        deadline=declaration.deadline,
        placement=AFTER_MERGE,
        covered=[{"ref": str(entry["ref"]), "merge_sha": str(entry["merge_sha"])} for entry in covered],
        git_ref=git_ref,
        charged_to=sprint or "cards",
    )
    for entry in covered:
        ref = str(entry["ref"])
        previous = states[ref].after_merge
        charged = list(previous.charged) if previous is not None else []
        states[ref].after_merge = AfterMergeMark(
            merge_sha=str(entry["merge_sha"]),
            state=AM_COVERED,
            dispatch_id=dispatch_id,
            carrier=carrier_ref,
            charged=charged if sprint else [*charged, dispatch_id],
        )
    carrier_state.after_merge_runs.append(run)
    # The board's intent and charge are authoritative: a lost queue save is recovered from the carrier's
    # run, and a queue alone never makes a paid run.
    charged = runtime.writer.record_after_merge_intent(
        role="dispatcher",
        actor=runtime.owner,
        states={ref: state.text() for ref, state in states.items()},
        expected=expected,
        sprint=sprint,
        dispatch_id=dispatch_id,
        carrier=carrier_ref,
    )
    if not charged.get("charged"):
        if charged.get("stale"):
            _mark_queued(runtime, payload, records, queue)
            return _outcome(
                project,
                "e2e-after-merge-admission-changed",
                status="degraded",
                reason="Covered marks changed before atomic intent; no run was charged or dispatched",
            )
        return _budget_spent(runtime, payload, records, project, queue, tasks, covered, sprint, charged)
    queue["run"] = {"carrier": carrier_ref, "dispatch_id": dispatch_id, "sha": sha, "entries": covered}
    queue["pending"] = [entry for entry in queue["pending"] if entry not in covered]
    runtime.save_records(payload, records)
    _push_and_dispatch(runtime, carrier_ref, carrier_state, run, declaration)
    if run.git_ref_state == REF_UNANSWERED:
        return _ref_retry_outcome(project, carrier_ref, run, run.dispatch_detail)
    settled, _done = _settle(runtime, payload, records, project, queue)
    return settled or _outcome(project, "e2e-after-merge-dispatching", ref=carrier_ref, sha=sha)


def _push_and_dispatch(
    runtime: Any, carrier_ref: str, state: E2eState, run: E2eRun, declaration: E2eDeclaration
) -> None:
    """Point the dispatcher-owned branch at the target, then dispatch on it once.

    A create that got no answer leaves the run `REF_UNANSWERED` for :func:`_retry_ref`. `created` is
    recorded before the dispatch, so a run without it was never dispatched.
    """
    try:
        create_ref(runtime.host, run.repo, run.git_ref, run.sha)
    except HostError as exc:
        run.dispatch_detail = safe_one_line(scrub_host_output(str(exc)), limit=1000)
        if isinstance(exc, GateTransportError) and not _ref_retry_over(run):
            run.git_ref_state = REF_UNANSWERED
            _persist_run(runtime, carrier_ref, state, run)
            return
        run.dispatch = REFUSED
        _close(
            run,
            f"The branch `{run.git_ref}` could not be pointed at `{run.sha[:12]}`: {run.dispatch_detail}. "
            "Nothing was dispatched.",
        )
        _persist_run(runtime, carrier_ref, state, run)
        return
    run.git_ref_state = "created"
    run.git_ref_at = wait_card.utc_text(utcnow())
    run.dispatch_detail = ""
    _persist_run(runtime, carrier_ref, state, run)
    try:
        dispatched = dispatch_workflow(
            runtime.host, run.repo, declaration, branch=run.git_ref, dispatch_id=run.dispatch_id, sha=run.sha
        )
    except DispatchRefused as exc:
        run.dispatch = REFUSED
        run.dispatch_detail = safe_one_line(scrub_host_output(str(exc)), limit=1000)
        _close(
            run,
            f"The e2e workflow `{run.workflow}` could not be dispatched on `{run.git_ref}` @ `{run.sha[:12]}`: "
            f"{run.dispatch_detail}. No run started.",
        )
    except HostError as exc:
        # No answer, or a rate limit: the run is looked up from here on and never dispatched again.
        run.dispatch_detail = f"unconfirmed: {safe_one_line(scrub_host_output(str(exc)), limit=500)}"
    else:
        run.dispatch = SENT
        if dispatched.run_id:
            run.run_id = dispatched.run_id
            run.run_url = f"https://github.com/{run.repo}/actions/runs/{dispatched.run_id}"
            run.identified_by = IDENTIFIED_BY_ANSWER
    _persist_run(runtime, carrier_ref, state, run)


def _ref_retry_over(run: E2eRun) -> bool:
    intent = wait_card.parse_utc(run.intent_at, "intent_at")
    return utcnow() >= intent + timedelta(seconds=E2E_REF_RETRY_SECONDS)


def _ref_retry_outcome(project: str, carrier_ref: str, run: E2eRun, reason: str) -> dict[str, Any]:
    return _outcome(
        project,
        "e2e-after-merge-ref-retry",
        ref=carrier_ref,
        status="degraded",
        sha=run.sha,
        dispatch_id=run.dispatch_id,
        reason=f"branch {run.git_ref} not created yet, nothing dispatched: {reason}",
    )


def _retry_ref(
    runtime: Any, project: str, carrier_ref: str, state: E2eState, run: E2eRun
) -> dict[str, Any] | None:
    """Repeat an unanswered branch create and dispatch on it.

    The tick's outcome while it stays unanswered, None once the run was dispatched or closed.
    """
    refusal = _standing_refusal(runtime, run.charged_to if run.charged_to != "cards" else "")
    try:
        declaration = declared_e2e(runtime.host, project)
    except HostError as exc:
        reason = safe_one_line(scrub_host_output(str(exc)), limit=1000)
        if not _ref_retry_over(run):
            return _ref_retry_outcome(project, carrier_ref, run, reason)
        stop = f"the project's e2e declaration cannot be read: {reason}"
    else:
        if refusal is not None:
            stop = owner_decisions.refusal_text(run.charged_to, refusal)
        elif declaration is None or not declaration.after_merge or declaration.workflow != run.workflow:
            stop = f"the project's adapter no longer declares `{run.workflow}` as its after-merge e2e"
        else:
            _push_and_dispatch(runtime, carrier_ref, state, run, declaration)
            if run.git_ref_state == REF_UNANSWERED and not run.closing:
                return _ref_retry_outcome(project, carrier_ref, run, run.dispatch_detail)
            return None
    _close(run, f"The branch `{run.git_ref}` was not created and nothing was dispatched: {stop}")
    _persist_run(runtime, carrier_ref, state, run)
    return None


def _close(run: E2eRun, reason: str) -> None:
    """End the run without a result for its covered cards; a PO disposition decides what follows."""
    run.closing = stage_request_id("e2e-am-closed", run.dispatch_id)
    run.closing_reason = reason


# --- a run in flight --------------------------------------------------------------------------------


def _settle(
    runtime: Any, payload: dict[str, Any], records: dict[str, Any], project: str, queue: dict[str, Any]
) -> tuple[dict[str, Any] | None, bool]:
    """Take the run in flight as far as it goes this tick: `(outcome, done)`.

    `done` once it is acted on and the project may start its next run.
    """
    inflight = queue["run"]
    carrier_ref = str(inflight["carrier"])
    entries = list(inflight.get("entries") or [])
    state = e2e_record.e2e_state(runtime.reader.show(carrier_ref))
    run = state.after_merge_run(str(inflight["dispatch_id"]))
    if run is None:
        # The intent never reached the board, so nothing was charged or dispatched.
        queue["pending"] = [*entries, *queue["pending"]]
        queue["run"] = None
        runtime.save_records(payload, records)
        return None, True
    if not run.acted:
        if run.git_ref_state == REF_UNANSWERED and not run.closing:
            pending = _retry_ref(runtime, project, carrier_ref, state, run)
            if pending is not None:
                return pending, False
        if not run.closing and run.result is None:
            if not run.run_id or not run.head_sha:
                pending = _identify(runtime, project, carrier_ref, state, run)
                if pending is not None:
                    return pending, False
            if not run.closing and not run.wait_ref:
                try:
                    _create_wait(runtime, project, carrier_ref, state, run)
                except TaskError as exc:
                    if store_failed(exc) and not past_deadline(run):
                        raise
                    _close(
                        run,
                        f"The run {run.run_url} was dispatched, but its wait card could not be created: "
                        f"{exc.code}: {exc.message}",
                    )
                    _persist_run(runtime, carrier_ref, state, run)
            if not run.closing:
                try:
                    wait = runtime.reader.show(run.wait_ref)
                except TaskError as exc:
                    if exc.code != "not_found":
                        raise
                    _close(run, f"The wait card {run.wait_ref} of the run {run.run_url} no longer exists.")
                    _persist_run(runtime, carrier_ref, state, run)
                else:
                    result = wait_card.wait_state(wait).result
                    if result is None:
                        view = wait_card.wait_view(wait) or {}
                        return (
                            _outcome(
                                project,
                                "e2e-after-merge-waiting",
                                ref=carrier_ref,
                                sha=run.sha,
                                run=run.run_url,
                                wait_card=run.wait_ref,
                                deadline=view.get("deadline"),
                                covered=[item["ref"] for item in run.covered],
                            ),
                            False,
                        )
                    fact = result.get("fact") if isinstance(result.get("fact"), dict) else {}
                    run.result = {
                        "outcome": str(result.get("outcome") or ""),
                        "conclusion": str(fact.get("conclusion") or ""),
                        "summary": str(result.get("summary") or ""),
                        "evidence": str(result.get("evidence") or run.run_url),
                        "key": str(result.get("key") or ""),
                    }
                    _persist_run(runtime, carrier_ref, state, run)
        acted = _act(runtime, project, carrier_ref, state, run, entries, queue)
    else:
        # Acted on before a crash lost the queue's save: a requeue puts its cards back once more.
        if run.resolution in {AM_REQUEUED, AM_BLOCKED} and not run.disposition:
            known = {str(entry.get("ref")) for entry in queue["pending"]}
            queue["pending"] = [
                *({**entry, "marked": True} for entry in entries if str(entry.get("ref")) not in known),
                *queue["pending"],
            ]
        acted = _outcome(
            project, "e2e-after-merge-" + (run.resolution or "acted"), ref=carrier_ref, sha=run.sha
        )
    if run.git_ref_state != "deleted" and not any(
        item.get("dispatch_id") == run.dispatch_id for item in queue["cleanup"]
    ):
        queue["cleanup"].append(
            {"repo": run.repo, "ref": run.git_ref, "dispatch_id": run.dispatch_id, "carrier": carrier_ref}
        )
    queue["run"] = None
    runtime.save_records(payload, records)
    return acted, True


def _identify(
    runtime: Any, project: str, carrier_ref: str, state: E2eState, run: E2eRun
) -> dict[str, Any] | None:
    """:func:`identify_run` on the dispatcher's own branch, counted from that branch's creation.

    A confirmed run is named on every covered card.
    """
    dispatched_at = run.git_ref_at or run.intent_at

    def titled() -> bool:
        declaration = declared_e2e(runtime.host, project)
        return bool(declaration is not None and declaration.dispatch_id_input)

    def confirmed() -> None:
        for item in run.covered:
            _remark(runtime, item["ref"], carrier_ref, state, run=run, run_url=run.run_url)

    return identify_run(
        runtime,
        run,
        ref=carrier_ref,
        branch=run.git_ref,
        dispatched_at=dispatched_at,
        titled=titled,
        noun="after-merge e2e run",
        opening="After-merge e2e run",
        recovered_action="e2e-am-recovered",
        ambiguous=lambda count, listed: (
            f"The after-merge e2e run dispatched at {dispatched_at} on `{run.git_ref}` cannot "
            f"be told apart: {count} `{run.workflow}` workflow_dispatch runs at `{run.sha[:12]}` were "
            f"created since: {listed}. None is taken as its result, and nothing is dispatched again."
        ),
        moved=lambda head_sha: (
            f"The after-merge e2e run {run.run_url} ran on `{head_sha[:12]}`, not on the target `{run.sha[:12]}`: "
            f"`{run.git_ref}` moved between the dispatch and the run. It is not attached to the covered cards."
        ),
        identifying=lambda **fields: _outcome(
            project, "e2e-after-merge-identifying", ref=carrier_ref, sha=run.sha, **fields
        ),
        close=lambda reason: _close(run, reason),
        persist=lambda: _persist_run(runtime, carrier_ref, state, run),
        confirmed=confirmed,
    )


def _create_wait(runtime: Any, project: str, carrier_ref: str, state: E2eState, run: E2eRun) -> None:
    """:func:`create_run_wait` in the sprint the run is charged to, while that sprint is open."""
    sprint = run.charged_to if run.charged_to != "cards" and _sprint_open(runtime, run.charged_to) else ""
    covered = ", ".join(item["ref"] for item in run.covered)
    carrier = runtime.reader.show(carrier_ref)
    create_run_wait(
        runtime,
        run,
        ref=carrier_ref,
        project=project,
        title=f"E2E after merge: {run.workflow} on {project} @ {run.sha[:12]}",
        description=(
            f"The dispatcher waits here for the after-merge `{run.workflow}` run it dispatched on "
            f"`{run.git_ref}` @ `{run.sha}` (dispatch id `{run.dispatch_id}`), covering {covered}. Its result "
            f"returns to {carrier_ref}, the newest covered card, whose e2e record names this card."
        ),
        sprint=sprint,
        # The item names a DoD line of the carrier's own sprint only.
        dod_item=carrier.get("dod_item") if sprint and carrier.get("sprint") == sprint else None,
        persist=lambda: _persist_run(runtime, carrier_ref, state, run),
    )


# --- outcomes -----------------------------------------------------------------------------------------


def _covered_lines(run: E2eRun) -> list[str]:
    return [f"- {item['ref']}: merged as `{item['merge_sha']}`" for item in run.covered]


def _act(
    runtime: Any,
    project: str,
    carrier_ref: str,
    state: E2eState,
    run: E2eRun,
    entries: list[dict[str, Any]],
    queue: dict[str, Any],
) -> dict[str, Any]:
    """Apply the run's end to the covered cards.

    The resolution is recorded before any effect, and every effect is idempotent, so a replay after a crash
    repeats them under the same ids.
    """
    result = run.result or {}
    if not run.resolution:
        if run.closing:
            run.resolution = AM_BLOCKED
        elif result.get("outcome") == wait_card.TARGET_REACHED and run.conclusion == SUCCESS:
            run.resolution = AM_GREEN
        elif result.get("outcome") == wait_card.TARGET_REACHED and run.conclusion == FAILURE:
            summary, log, _fingerprint = _red_evidence(runtime, run)
            # The evidence is frozen on the run, so a replayed create carries the same words.
            if run.infrastructure_failure:
                run.resolution = AM_REQUEUED
                run.closing_reason = f"{summary}.\n\n```\n{log}\n```"
            else:
                run.resolution = AM_RED
                run.closing_reason = _hotfix_description(run, summary, log)
        else:
            run.resolution = AM_REQUEUED
        _persist_run(runtime, carrier_ref, state, run)
    if run.resolution == AM_GREEN:
        _green(runtime, carrier_ref, state, run)
    elif run.resolution == AM_RED:
        _red(runtime, project, carrier_ref, state, run)
    else:
        _requeue(runtime, carrier_ref, state, run, entries, queue)
    run.acted = True
    _persist_run(runtime, carrier_ref, state, run)
    return _outcome(
        project,
        "e2e-after-merge-" + run.resolution,
        ref=carrier_ref,
        sha=run.sha,
        run=run.run_url,
        covered=[item["ref"] for item in run.covered],
        **({"hotfix": run.hotfix} if run.hotfix else {}),
    )


def _green(runtime: Any, carrier_ref: str, state: E2eState, run: E2eRun) -> None:
    covered = ", ".join(item["ref"] for item in run.covered)
    for item in run.covered:
        runtime.writer.comment(
            role="dispatcher",
            actor=runtime.owner,
            reference=item["ref"],
            body="\n".join(
                [
                    "## E2E after merge — green",
                    "",
                    (
                        f"The e2e workflow `{run.workflow}` run {run.run_url} concluded success on `main` @ "
                        f"`{run.sha}` (dispatched on `{run.git_ref}`, wait card {run.wait_ref}). It covers "
                        f"{covered}; this card merged as `{item['merge_sha']}`."
                    ),
                    "",
                    "Covered cards:",
                    *_covered_lines(run),
                ]
            ),
            request_id=stage_request_id("e2e-am-green-" + item["ref"], run.dispatch_id),
        )
        _remark(
            runtime, item["ref"], carrier_ref, state, run=run, state=AM_GREEN, run_url=run.run_url, note=""
        )


def _hotfix_description(run: E2eRun, summary: str, log: str) -> str:
    text = "\n".join(
        [
            f"The after-merge e2e run of `{run.workflow}` on `main` concluded **{run.conclusion}**: {summary}.",
            "",
            f"- run: {run.run_url}",
            f"- conclusion: {run.conclusion}",
            f"- SHA: `{run.sha}` (dispatched on `{run.git_ref}`, dispatch id `{run.dispatch_id}`)",
            f"- wait card: {run.wait_ref}",
            "",
            "## Covered cards",
            "",
            (
                "Every card merged since the last after-merge run, with its merge commit; the failure is "
                "attributed to all of them:"
            ),
            "",
            *_covered_lines(run),
            "",
            "## Log (`gh run view --log-failed`, bounded)",
            "",
            "```",
            log,
            "```",
            "",
            "## What to do",
            "",
            (
                "Find which covered change broke the e2e run and fix it on `main`. The next after-merge run "
                "covers this hotfix once it merges."
            ),
        ]
    )
    return text if len(text) <= _EVIDENCE_LIMIT else text[: _EVIDENCE_LIMIT - 1] + "…"


def _red(runtime: Any, project: str, carrier_ref: str, state: E2eState, run: E2eRun) -> None:
    """One `code` hotfix card per run, then each covered card names it."""
    with runtime.writer.after_merge_disposition_admission(
        role="dispatcher", actor=runtime.owner, carrier=carrier_ref, run=run
    ) as owned:
        if not owned:
            return
        if not run.hotfix:
            run.hotfix = _hotfix(runtime, project, carrier_ref, run)
            _persist_run(runtime, carrier_ref, state, run)
        if runtime.writer._after_merge_hotfix_obligation(runtime.reader.show(carrier_ref), run):
            run.disposition = _disposition(
                runtime,
                project,
                carrier_ref,
                run,
                f"Assign the return route and disposition of unowned hotfix {run.hotfix}. "
                "Inspect the run evidence, then create planned follow-up work through an appropriate "
                "open sprint or a real PO turn, or document why no correction is needed. "
                "Do not fabricate a PO origin or rewrite a closed sprint.",
            )
            _persist_run(runtime, carrier_ref, state, run)
            if run.disposition:
                runtime.writer.comment(
                    role="dispatcher",
                    actor=runtime.owner,
                    reference=run.hotfix,
                    body=f"PO operation {run.disposition} owns this hotfix's return-route assignment and disposition.",
                    request_id=stage_request_id("e2e-am-hotfix-route", run.dispatch_id),
                )
    for item in run.covered:
        runtime.writer.comment(
            role="dispatcher",
            actor=runtime.owner,
            reference=item["ref"],
            body=(
                f"## E2E after merge — red\n\nThe e2e workflow `{run.workflow}` run {run.run_url} concluded "
                f"{run.conclusion} on `main` @ `{run.sha}`, a run covering this card (merged as "
                f"`{item['merge_sha']}`). The hotfix card is {run.hotfix}.\n\nCovered cards:\n"
                + "\n".join(_covered_lines(run))
            ),
            request_id=stage_request_id("e2e-am-red-" + item["ref"], run.dispatch_id),
        )
        _remark(
            runtime,
            item["ref"],
            carrier_ref,
            state,
            run=run,
            state=AM_RED,
            hotfix=run.hotfix,
            decision=run.disposition,
            run_url=run.run_url,
        )


def _red_marked(runtime: Any, run: E2eRun) -> bool:
    """Whether every covered card already names this run's hotfix with the red mark."""
    for item in run.covered:
        mark = e2e_record.e2e_state(runtime.reader.show(item["ref"])).after_merge
        if mark is None or mark.state != AM_RED or mark.hotfix != run.hotfix:
            return False
    return True


def _hotfix(runtime: Any, project: str, carrier_ref: str, run: E2eRun) -> str:
    """The run's one hotfix card: in the carrier's open sprint, else with its PO origin, else Blocked.

    A committed create is read back.
    """
    request_id = stage_request_id("e2e-am-hotfix", run.dispatch_id)
    known = runtime.audit.committed_event(request_id)
    carrier = runtime.reader.show(carrier_ref)
    sprint = str(carrier.get("sprint") or "")
    if known is not None and known.get("ref"):
        hotfix = str(known["ref"])
        payload = known.get("payload") if isinstance(known.get("payload"), dict) else {}
        owned = bool(payload.get("sprint") or payload.get("po_origin"))
    else:
        sprint = sprint if _sprint_open(runtime, sprint) else ""
        origin = None if sprint else origin_field.po_origin(carrier)
        created = runtime.writer.create(
            role="dispatcher",
            actor=runtime.owner,
            project=project,
            task_type="code",
            title=f"Hotfix: after-merge e2e red on main @ {run.sha[:12]} ({run.workflow})",
            description=run.closing_reason,
            target=CardState.READY,
            sprint=sprint,
            **({"dod_item": carrier["dod_item"]} if sprint and carrier.get("dod_item") else {}),
            budget_event="hotfix" if sprint else "",
            origin=origin,
            request_id=request_id,
        )
        hotfix = str(created["task"]["ref"])
        owned = bool(sprint or origin)
    if not owned:
        text = (
            f"{UNOWNED_HOTFIX_REASON}: the after-merge e2e run {run.run_url} concluded {run.conclusion} on "
            f"`main` @ `{run.sha[:12]}`, covering {', '.join(item['ref'] for item in run.covered)}. The hotfix "
            f"card {hotfix} has no open sprint and no PO session to go to; its return route needs assignment."
        )
        card = runtime.reader.show(hotfix)
        if card.get("state") == CardState.READY and not card.get("closed"):
            runtime.writer.move(
                role="dispatcher",
                actor=runtime.owner,
                reference=hotfix,
                target=CardState.BLOCKED,
                reason=text,
                request_id=stage_request_id("e2e-am-hotfix-blocked", run.dispatch_id),
                terminal_taxonomy=normalize_terminal_taxonomy(
                    disposition="blocked", blocked_reason="other"
                ).to_record(),
            )
    return hotfix


def _disposition(runtime: Any, project: str, carrier_ref: str, run: E2eRun, action: str) -> str:
    """The run's one PO operation, linked under the ownership lock; "" when ownership was replaced."""
    with runtime.writer.after_merge_disposition_admission(
        role="dispatcher", actor=runtime.owner, carrier=carrier_ref, run=run
    ) as owned:
        if not owned:
            return ""
        run.disposition = _create_disposition(runtime, project, carrier_ref, run, action)
        runtime.writer.record_after_merge_run(
            role="dispatcher", actor=runtime.owner, reference=carrier_ref, run=run
        )
        return run.disposition


def _create_disposition(runtime: Any, project: str, carrier_ref: str, run: E2eRun, action: str) -> str:
    """Create or read back the PO operation; call only while `_disposition` holds the ownership lock."""
    request_id = stage_request_id("e2e-am-disposition", run.dispatch_id)
    known = runtime.audit.committed_event(request_id)
    if known is not None and known.get("ref"):
        return str(known["ref"])
    carrier = runtime.reader.show(carrier_ref)
    sprint = str(carrier.get("sprint") or "")
    sprint = sprint if _sprint_open(runtime, sprint) else ""
    origin = (
        None
        if sprint
        else next(
            (
                found
                for ref in [carrier_ref, *(item["ref"] for item in run.covered)]
                if (found := origin_field.po_origin(runtime.reader.show(ref))) is not None
            ),
            None,
        )
    )
    created = runtime.writer.create(
        role="dispatcher",
        actor=runtime.owner,
        project=project,
        task_type="operation",
        title=f"PO disposition: after-merge e2e {run.dispatch_id}",
        description="\n".join(
            [
                action,
                "",
                "## Evidence",
                "",
                f"Run: {run.run_url or run.dispatch_id}",
                f"Target SHA: {run.sha}; wait card: {run.wait_ref or 'none'}; hotfix: {run.hotfix or 'none'}",
                *_covered_lines(run),
                "",
                run.closing_reason or str(run.result or {}),
                "",
                "## Completion",
                "",
                (
                    "Use native task complete with What was done and How to verify. Add a plain JSON object "
                    "under ## E2E disposition: operation (this card ref), carrier, run, covered (the exact ref/merge_sha "
                    "objects below), action (retry, decline, follow_up), evidence (investigation and verification). "
                    "Retry additionally needs prior_effect: not_started or finished, attesting investigation resolved the "
                    "prior uncertain effect. Follow_up additionally needs holder: an actual planned card in an open sprint "
                    "or from a genuine PO turn; its Done settles this disposition. Other fields are refused by the consumer. "
                    "Bare Done/free prose does not retry. A missing/malformed disposition needs PO reopening and corrected "
                    "native completion of this same operation. "
                    "Apply effective standing decisions before spending. This assignment grants no monetary or "
                    "production authority. Use task handover --to owner only for a new uncovered owner decision."
                ),
                "",
                "Bound identity (fill operation with this card's actual ref):",
                "",
                json.dumps(
                    {
                        "operation": "<this operation>",
                        "carrier": carrier_ref,
                        "run": run.dispatch_id,
                        "covered": run.covered,
                    },
                    sort_keys=True,
                ),
            ]
        ),
        target=CardState.READY,
        sprint=sprint,
        origin=origin,
        touches_production="none",
        **({"dod_item": carrier["dod_item"]} if sprint and carrier.get("dod_item") else {}),
        **(
            {
                "po_execution": po_execution.create_assignment(
                    request_id, "e2e_disposition", [item["ref"] for item in run.covered]
                )
            }
            if not sprint and origin is None
            else {}
        ),
        request_id=request_id,
    )
    return str(created["task"]["ref"])


def _requeue(
    runtime: Any,
    carrier_ref: str,
    state: E2eState,
    run: E2eRun,
    entries: list[dict[str, Any]],
    queue: dict[str, Any],
) -> None:
    """End a run that judged no code: a safe retry returns the cards to pending, the rest goes to the PO."""
    result = run.result or {}
    if run.closing:
        what = run.closing_reason
    elif result.get("outcome") == wait_card.TARGET_REACHED:
        what = (
            f"The after-merge e2e run {run.run_url} on `main` @ `{run.sha[:12]}` concluded "
            f"{run.conclusion or 'with no conclusion'}"
            + (" on an e2e infrastructure failure" if run.infrastructure_failure else "")
            + "."
        )
    else:
        what = (
            f"The after-merge e2e run {run.run_url or run.dispatch_id} on `main` @ `{run.sha[:12]}` was not "
            f"waited out: its wait card {run.wait_ref} ended {result.get('outcome')} "
            f"({result.get('summary') or ''})."
        )
    note = safe_one_line(what, limit=500)
    # A cancellation or time limit retries under normal budget admission. Unknown dispatch, SHA or source
    # evidence needs a PO disposition before another paid attempt.
    retry = _safe_retry(run)
    if not retry:
        run.disposition = _disposition(
            runtime,
            str(runtime.reader.show(carrier_ref)["project"]),
            carrier_ref,
            run,
            "Resolve the unconfirmed after-merge result before any further paid run. "
            "Investigate the evidence and record a safe disposition, or create follow-up work.",
        )
        _persist_run(runtime, carrier_ref, state, run)
        if not run.disposition:
            # Ownership was replaced while this paid effect ended: its evidence and cleanup stay, and
            # current obligations are not rewritten.
            return
    for item in run.covered:
        runtime.writer.comment(
            role="dispatcher",
            actor=runtime.owner,
            reference=item["ref"],
            body=(
                f"## E2E after merge — {run.resolution}\n\n{what}\n\nThat is not this change's code: no hotfix "
                "card is cut. "
                + (
                    "The covered cards are pending again; the next run covers them under normal budget admission."
                    if retry
                    else f"PO operation {run.disposition} owns the unresolved disposition; no automatic paid retry."
                )
                + "\n\nCovered cards:\n"
                + "\n".join(_covered_lines(run))
            ),
            request_id=stage_request_id("e2e-am-requeued-" + item["ref"], run.dispatch_id),
        )
        _remark(
            runtime,
            item["ref"],
            carrier_ref,
            state,
            run=run,
            state=AM_PENDING if retry else AM_BLOCKED,
            decision=run.disposition,
            holder=run.disposition or None,
            note=note,
            run_url="",
        )
    if not retry:
        covered = {(item["ref"], item["merge_sha"]) for item in run.covered}
        queue["pending"] = [
            entry for entry in queue["pending"] if (entry["ref"], entry["merge_sha"]) not in covered
        ]
        return
    known = {str(entry.get("ref")) for entry in queue["pending"]}
    queue["pending"] = [
        *({**entry, "marked": True} for entry in entries if str(entry.get("ref")) not in known),
        *queue["pending"],
    ]


def _safe_retry(run: E2eRun) -> bool:
    from ummanu.board.e2e_disposition import safe_retry

    return safe_retry(run)


def _cleanup_refs(
    runtime: Any, payload: dict[str, Any], records: dict[str, Any], project: str, queue: dict[str, Any]
) -> list[dict[str, Any]]:
    """Delete every dispatcher-owned branch whose run is over.

    An entry leaves `cleanup` only once `delete_ref` confirms the branch is gone; any other answer is asked
    again next pass.
    """
    outcomes: list[dict[str, Any]] = []
    for item in list(queue["cleanup"]):
        try:
            delete_ref(runtime.host, str(item["repo"]), str(item["ref"]))
        except HostError as exc:
            outcomes.append(
                _outcome(
                    project,
                    "e2e-after-merge-ref-cleanup",
                    ref=str(item.get("carrier") or ""),
                    status="degraded",
                    reason=f"branch {item['ref']} not deleted yet: {scrub_host_output(str(exc))}",
                )
            )
            continue
        carrier = str(item.get("carrier") or "")
        if carrier:
            state = e2e_record.e2e_state(runtime.reader.show(carrier))
            run = state.after_merge_run(str(item.get("dispatch_id") or ""))
            if run is not None and run.git_ref_state != "deleted":
                run.git_ref_state = "deleted"
                _persist_run(runtime, carrier, state, run)
        queue["cleanup"].remove(item)
        runtime.save_records(payload, records)
    return outcomes


# --- the budget -----------------------------------------------------------------------------------------


def _budget_spent(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, Any],
    project: str,
    queue: dict[str, Any],
    tasks: dict[str, dict[str, Any]],
    covered: list[dict[str, Any]],
    sprint: str,
    charged: dict[str, Any],
) -> dict[str, Any]:
    """Nothing left to charge: every covered card waits on one decision, or a standing refusal declines it."""
    by_ref = {str(entry["ref"]): entry for entry in covered}
    # The last covered card is the target's, the carrier.
    carrier_ref = str(covered[-1]["ref"])
    waiting = [
        (
            ref,
            str(tasks[ref].get("title") or ""),
            f"`{by_ref[ref]['merge_sha']}` (its merge; the after-merge e2e run)",
        )
        for ref in by_ref
    ]
    waits: list[dict[str, Any]] = []
    if sprint:
        refusal = charged.get("refusal")
        if refusal is not None:
            text = owner_decisions.refusal_text(sprint, refusal)
            for ref in by_ref:
                _decline(runtime, queue, ref, text, decision=f"{sprint}/{refusal['id']}")
            runtime.save_records(payload, records)
            return _outcome(project, "e2e-after-merge-declined", covered=list(by_ref), reason=text)
        budget = int(charged.get("budget") or 0)
        decision = _decision_card(
            runtime,
            tasks[carrier_ref],
            e2e_record.e2e_state(tasks[carrier_ref]),
            str(by_ref[carrier_ref]["merge_sha"]),
            scope="sprint",
            scope_ref=sprint,
            generation=budget,
            spent_line=f"The e2e run budget of {sprint} is spent: {int(charged.get('used') or 0)} of {budget} runs.",
            charges=[item for item in charged.get("charges") or [] if isinstance(item, dict)],
            origin=None,
            waiting=waiting,
        )
        waits.append(
            {
                "decision": decision,
                "generation": budget,
                "scope": "sprint",
                "scope_ref": sprint,
                "cards": list(by_ref),
            }
        )
    else:
        spent = [str(item) for item in charged.get("spent") or []]
        origin = next(
            (
                found
                for ref in [*reversed(spent), *reversed(list(by_ref))]
                if (found := origin_field.po_origin(tasks[ref])) is not None
            ),
            None,
        )
        generation = sum(e2e_budget.card_cap(tasks[ref]) for ref in spent)
        request_id = e2e_budget.batch_decision_request_id(spent, generation)
        decision = _batch_decision(runtime, project, tasks, by_ref, spent, request_id, origin)
        waits.append(
            {
                "decision": decision,
                "generation": generation,
                "scope": "cards",
                "scope_ref": carrier_ref,
                "request_id": request_id,
                "spent": spent,
                "cards": list(by_ref),
            }
        )
    queue["budget_waits"] = waits
    runtime.save_records(payload, records)
    [wait] = waits
    for ref in by_ref:
        _remark(
            runtime,
            ref,
            "",
            E2eState(),
            state=AM_BUDGET_WAIT,
            decision=wait["decision"],
            holder=wait["decision"],
            dispatch_id="",
            carrier="",
            run_url="",
        )
    return _outcome(
        project,
        "e2e-after-merge-budget-waiting",
        ref=carrier_ref,
        decisions=[wait["decision"]],
        covered=list(by_ref),
    )


def _cap_line(ref: str, task: dict[str, Any], merge_sha: str, spent: list[str]) -> str:
    """One card of an out-of-sprint batch in its decision: where it merged, and its cap."""
    used, cap = e2e_record.e2e_state(task).dispatched, e2e_budget.card_cap(task)
    state = (
        f"cap spent, {used} of {cap} runs: needs a raise"
        if ref in spent
        else f"cap {used} of {cap} runs, not spent"
    )
    return f"- {ref} waits ({task.get('title') or ''}) on `{merge_sha}` (its merge; the after-merge e2e run): {state}"


def _batch_decision(
    runtime: Any,
    project: str,
    tasks: dict[str, dict[str, Any]],
    by_ref: dict[str, dict[str, Any]],
    spent: list[str],
    request_id: str,
    origin: dict[str, str] | None,
) -> str:
    """The one decision of an out-of-sprint batch with spent caps, cut once under `request_id`.

    It names every covered card with its cap and authorizes a raise of each spent one.
    """
    known = runtime.audit.committed_event(request_id)
    if known is not None and known.get("ref"):
        decision = str(known["ref"])
        shown = runtime.reader.show(decision)
        for ref in by_ref:
            if f"- {ref} waits " not in str(shown.get("description") or ""):
                join_decision(
                    runtime,
                    decision,
                    ref,
                    _cap_line(ref, tasks[ref], str(by_ref[ref]["merge_sha"]), [])
                    + "\n\nIt joins the batch: the same disposition applies to it.",
                )
        return decision
    commands = [
        f"      python3 -P -m ummanu task e2e-budget --ref {ref} --role po --authorized-by <event id>"
        for ref in spent
    ]
    charges: list[str] = []
    for ref in spent:
        state = e2e_record.e2e_state(tasks[ref])
        charges += [f"- {ref}: before-merge run `{run.dispatch_id}` ({run.status()})" for run in state.runs]
        if state.after_merge is not None:
            charges += [
                f"- {ref}: after-merge run `{dispatch_id}`" for dispatch_id in state.after_merge.charged
            ]
    description = "\n".join(
        [
            (
                f"The after-merge e2e run of {project} would cover {len(by_ref)} cards outside every open sprint. "
                "Such a run is charged to every covered card's own e2e cap, all together or none, and "
                f"{', '.join(spent)} {'has' if len(spent) == 1 else 'have'} no run left, so nothing was "
                "dispatched. The PO first decides a safe disposition using actual existing authority. "
                "Complete without raising caps to decline the batch. Only a new uncovered owner "
                "decision calls for explicit `task handover --to owner`. This card grants no money."
            ),
            "",
            "## Waiting for e2e",
            "",
            "Every card of the batch waits on this decision, and the whole batch is run or declined together:",
            "",
            *(_cap_line(ref, tasks[ref], str(by_ref[ref]["merge_sha"]), spent) for ref in by_ref),
            "",
            "Cards queued later while this decision is open join it with a comment.",
            "",
            "## Runs spent",
            "",
            *(charges or ["- (none recorded)"]),
            "",
            "## PO decision",
            "",
            (
                f"Disposition for the spent caps of {', '.join(spent)}: use existing authority or decline. "
                "If a new grant is necessary, hand over the uncovered question explicitly. "
                "Released genuine owner-comment grants remain readable with these answer lines:"
            ),
            "",
            f"    {e2e_budget.ANSWER_RAISE_LINE}",
            f"    {e2e_budget.ANSWER_NO_LINE}",
            "",
            "A comment with neither line, with both, or with two raise lines authorizes nothing.",
            "",
            "## Applying the owner's answer",
            "",
            (
                f"- `{e2e_budget.ANSWER_RAISE_LINE}`: run this for every card whose cap is spent, each with the "
                "event id of that comment; the raise is the owner's N. Then complete this card; the next pass "
                "dispatches one run over the whole batch:"
            ),
            "",
            *commands,
            "",
            (
                f"- `{e2e_budget.ANSWER_NO_LINE}`: complete this card without a raise; every card of the batch is "
                "then declined, with your completion text."
            ),
        ]
    )
    try:
        created = runtime.writer.create(
            role="dispatcher",
            actor=runtime.owner,
            project=project,
            task_type="decision",
            title=f"E2E caps spent: {', '.join(spent)}: PO batch disposition",
            description=description,
            target=CardState.READY,
            sprint="",
            origin=origin,
            **(
                {"po_execution": po_execution.create_assignment(request_id, "e2e_budget", list(by_ref))}
                if origin is None
                else {}
            ),
            request_id=request_id,
        )
    except TaskError:
        known = runtime.audit.committed_event(request_id)
        if known is None or not known.get("ref"):
            raise
        return _batch_decision(runtime, project, tasks, by_ref, spent, request_id, origin)
    return str(created["task"]["ref"])


def _decline(runtime: Any, queue: dict[str, Any], ref: str, text: str, *, decision: str) -> None:
    """Drop the card from the pending set: no after-merge run will cover it."""
    runtime.writer.comment(
        role="dispatcher",
        actor=runtime.owner,
        reference=ref,
        body=f"## E2E after merge — declined\n\n{text}",
        request_id="-".join(
            request_token(part) for part in ("dispatcher", "e2e-am-declined", ref, decision or "cap")
        ),
    )
    _remark(
        runtime,
        ref,
        "",
        E2eState(),
        state=AM_DECLINED,
        decision=decision,
        holder="",
        note=safe_one_line(text, limit=500),
    )
    queue["pending"] = [entry for entry in queue["pending"] if str(entry.get("ref")) != ref]


def _decline_all(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, Any],
    project: str,
    queue: dict[str, Any],
    text: str,
) -> dict[str, Any]:
    refs = [str(entry["ref"]) for entry in queue["pending"]]
    for ref in refs:
        _decline(runtime, queue, ref, text, decision="")
    runtime.save_records(payload, records)
    return _outcome(project, "e2e-after-merge-declined", covered=refs, reason=text)


def _standing_declines(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, Any],
    project: str,
    queue: dict[str, Any],
) -> dict[str, Any] | None:
    """Decline pending cards of sprints with a standing refusal, before any decision or batch is made."""
    budgets: dict[str, Any] = {}
    declined = []
    for entry in list(queue["pending"]):
        ref = str(entry["ref"])
        sprint = str(runtime.reader.show(ref).get("sprint") or "")
        if not sprint:
            continue
        if sprint not in budgets:
            budgets[sprint] = runtime.reader.sprint_e2e_budget(sprint)
        refusal = (budgets[sprint] or {}).get("refusal")
        if refusal is not None:
            _decline(
                runtime,
                queue,
                ref,
                owner_decisions.refusal_text(sprint, refusal),
                decision=f"{sprint}/{refusal['id']}",
            )
            declined.append(ref)
    if not declined:
        return None
    for wait in list(queue["budget_waits"]):
        wait["cards"] = [ref for ref in wait.get("cards") or [] if ref not in declined]
        if not wait["cards"]:
            queue["budget_waits"].remove(wait)
    runtime.save_records(payload, records)
    return _outcome(project, "e2e-after-merge-declined", covered=declined)


def _budget_recheck(
    runtime: Any, payload: dict[str, Any], records: dict[str, Any], project: str, queue: dict[str, Any]
) -> dict[str, Any] | None:
    """Cards waiting on a budget decision: None once every wait is over, else the tick's outcome."""
    for wait in list(queue["budget_waits"]):
        scope_ref = str(wait["scope_ref"])
        generation = int(wait["generation"])
        if wait["scope"] == "sprint":
            current = runtime.reader.sprint_e2e_budget(scope_ref)
            budget = int(current["budget"]) if current else generation
            room = current is None or int(current["used"]) < budget or budget > generation
            what = f"the e2e budget of {scope_ref} ({budget} runs) is spent"
        else:
            # The batch runs again only once every spent cap has room: all together or none.
            spent = {str(ref): runtime.reader.show(str(ref)) for ref in wait.get("spent") or []}
            short = [
                ref
                for ref, task in spent.items()
                if e2e_record.e2e_state(task).dispatched >= e2e_budget.card_cap(task)
            ]
            room = not short
            what = f"the e2e cap of {', '.join(short)} is spent"
        if room:
            queue["budget_waits"].remove(wait)
            runtime.save_records(payload, records)
            continue
        try:
            decision = runtime.reader.show(str(wait["decision"]))
        except TaskError as exc:
            if exc.code != "not_found":
                raise
            decision = None
        if decision is not None and decision.get("state") != CardState.DONE:
            _join(runtime, payload, records, queue, wait)
            continue
        text = (
            f"No after-merge e2e run is dispatched: {what}, and "
            f"the decision {wait['decision']} "
            + ("was completed without a raise" if decision is not None else "no longer exists")
            + ". No additional budget was granted; the exhausted budget/cap prevents another run."
        )
        for ref in [str(ref) for ref in wait.get("cards") or []]:
            if any(str(entry.get("ref")) == ref for entry in queue["pending"]):
                _decline(runtime, queue, ref, text, decision=str(wait["decision"]))
        queue["budget_waits"].remove(wait)
        runtime.save_records(payload, records)
    if not queue["budget_waits"]:
        return None
    return _outcome(
        project,
        "e2e-after-merge-budget-waiting",
        decisions=[str(wait["decision"]) for wait in queue["budget_waits"]],
        covered=[str(entry["ref"]) for entry in queue["pending"]],
    )


def _join(
    runtime: Any,
    payload: dict[str, Any],
    records: dict[str, Any],
    queue: dict[str, Any],
    wait: dict[str, Any],
) -> None:
    """A card queued while a budget decision is open joins it with one comment and shows the mark."""
    cards = list(wait.get("cards") or [])
    for entry in queue["pending"]:
        ref = str(entry["ref"])
        if ref in cards:
            continue
        task = runtime.reader.show(ref)
        if wait["scope"] == "sprint":
            _decision_card(
                runtime,
                task,
                e2e_record.e2e_state(task),
                str(entry["merge_sha"]),
                scope="sprint",
                scope_ref=str(wait["scope_ref"]),
                generation=int(wait["generation"]),
                spent_line="",
                charges=[],
                origin=None,
                waiting=[
                    (
                        ref,
                        str(task.get("title") or ""),
                        f"`{entry['merge_sha']}` (its merge; the after-merge e2e run)",
                    )
                ],
            )
        else:
            join_decision(
                runtime,
                str(wait["decision"]),
                ref,
                _cap_line(ref, task, str(entry["merge_sha"]), [])
                + "\n\nIt merged while this decision is open and joins the batch: the same answer applies to it.",
            )
        _remark(
            runtime,
            ref,
            "",
            E2eState(),
            state=AM_BUDGET_WAIT,
            decision=str(wait["decision"]),
            holder=str(wait["decision"]),
        )
        cards.append(ref)
        wait["cards"] = cards
        runtime.save_records(payload, records)


def after_merge_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """`production observe`'s view of every project's after-merge queue."""
    raw = payload.get(AFTER_MERGE_KEY)
    return {
        project: {
            "pending": [str(entry.get("ref")) for entry in queue.get("pending") or []],
            "in_flight": (queue.get("run") or {}).get("dispatch_id") or None,
            "covered": [str(entry.get("ref")) for entry in (queue.get("run") or {}).get("entries") or []],
            "budget_waits": [str(wait.get("decision")) for wait in queue.get("budget_waits") or []],
            "refs_to_delete": [str(item.get("ref")) for item in queue.get("cleanup") or []],
        }
        for project, queue in sorted((raw if isinstance(raw, dict) else {}).items())
        if isinstance(queue, dict)
    }


__all__ = [
    "AFTER_MERGE_KEY",
    "DISPATCH_INFIX",
    "STEP",
    "UNOWNED_HOTFIX_REASON",
    "Enqueued",
    "after_merge_snapshot",
    "enqueue",
    "queues",
    "reconcile_after_merge",
]
