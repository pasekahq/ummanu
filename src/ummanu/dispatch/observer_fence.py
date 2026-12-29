"""The pre-advance observer fence: a sprint's cards stop before they move, not after.

It runs before records are reconciled or cards advanced. It launches no head and mutates no card; it writes
only its own state in the payload and its raise and clear events in the audit.

A fence covers the sprint's linked cards and every card in a project it reserves. A sprint that declares
`none` passes. An unreadable sprint board is not a healthy sprint: the fence falls back to the reservations
each open sprint had at the last readable pass.

A declared observer clears the fence only when its record names exactly that profile and the pid on disk is
alive. The launch grace window decides whether to relaunch a head, never whether to release cards.
"""

from __future__ import annotations

import hashlib
from typing import Any

from ummanu.board.tick_snapshot import select_cards, select_sprints
from ummanu.dispatch.observer_audit import commit_event, stage_event
from ummanu.dispatch.observer_delivery import observer_unreachable
from ummanu.dispatch.observer_head import observer_alive, observer_head_end, observer_head_status
from ummanu.dispatch.observer_launch import DRAIN_DEFERRED_REASON, observer_decision
from ummanu.dispatch.observer_state import ObserverRecord, load_observers
from ummanu.dispatch.state import now_rfc3339
from ummanu.dispatch.types import HostError
from ummanu.kernel.errors import TaskError
from ummanu.sprint_observer import KIND_NONE, ObserverMetadataError

EVENT_FENCED = "observer_fence_raised"
EVENT_CLEARED = "observer_fence_cleared"

FENCE_STATE = "observer_fence"
# Each open sprint's reserved projects at the last readable sprint board; a blind pass fences from it.
FENCE_SNAPSHOT = "observer_fence_snapshot"
# Fence episodes per sprint: the identity of the current one in its audit request id. It advances only with
# the durable state, so a tick that dies after committing the event and before saving mints the same id on the
# retry and is deduped. No clock reading may enter the id: it would differ on that retry, and two real
# episodes may share a second.
FENCE_EPISODES = "observer_fence_episodes"

# Why a declared head cannot observe its sprint right now. Corrupt metadata carries its own reason
# (`ObserverMetadataError`).
REASON_NO_RECORD = "observer_not_launched"
# No pid written yet, so nothing has confirmed the head came up. Unlike a dead pid, the repair is to wait a
# tick.
REASON_NOT_ADOPTED = "observer_not_adopted"
REASON_DEAD = "observer_head_dead"
REASON_MISMATCH = "observer_head_mismatch"
REASON_DEFERRED = "observer_launch_deferred"
REASON_ABANDONED = "observer_handle_abandoned"
REASON_UNREACHABLE = "observer_unreachable"
REASON_BOARD_UNAVAILABLE = "sprint_board_unavailable"

# A launch nobody has attempted fences as `deferred`, not `critical`: under these pause modes it waits for the
# resume, otherwise this tick's observer pass makes it. A launch that was due and failed is critical.
PAUSED_LAUNCH_MODES = frozenset({"drain", "freeze"})
STATUS_DEFERRED = "deferred"


def observer_fence(runtime: Any, payload: dict[str, Any], *, pause_mode: str = "") -> dict[str, Any]:
    """Decide which sprints are fenced this tick, before any card is touched.

    Returns the fenced sprint refs, the projects they hold, the card refs to leave alone and the outcomes to
    report. An unreadable sprint board fences what the last readable pass saw (`_blind_fence`).
    """
    try:
        open_sprints = _open_sprints(runtime)
    except (TaskError, HostError) as exc:
        return _blind_fence(runtime, payload, _snapshot(payload), getattr(exc, "message", str(exc)))
    observers = load_observers(payload)
    state = payload.get(FENCE_STATE)
    state = dict(state) if isinstance(state, dict) else {}

    fenced: dict[str, dict[str, Any]] = {}
    outcomes: list[dict[str, Any]] = []
    for ref in sorted(open_sprints):
        verdict = _sprint_verdict(runtime, open_sprints[ref], observers.get(ref), pause_mode=pause_mode)
        if verdict is None:
            outcomes.extend(_clear(runtime, state, ref))
            continue
        fenced[ref] = verdict
        outcomes.append(_raise(runtime, payload, state, open_sprints[ref], verdict))

    for ref in sorted(set(state) - set(fenced)):
        # A sprint that closed or vanished while fenced: the fence has nothing left to hold.
        outcomes.extend(_clear(runtime, state, ref))

    if state:
        payload[FENCE_STATE] = state
    else:
        payload.pop(FENCE_STATE, None)

    # What the next pass that cannot read the board falls back on.
    _put_snapshot(payload, open_sprints)

    return {**_fence_scope(runtime, [open_sprints[ref] for ref in fenced]), "outcomes": outcomes}


def preview_observer_fence(runtime: Any, payload: dict[str, Any], *, pause_mode: str = "") -> dict[str, Any]:
    """The fence the next tick would hold; no episode, audit event or state is written.

    `outcomes` names only an unreadable sprint board.
    """
    try:
        open_sprints = _open_sprints(runtime)
    except (TaskError, HostError) as exc:
        return _blind_fence(runtime, payload, _snapshot(payload), getattr(exc, "message", str(exc)))
    observers = load_observers(payload)
    fenced = [
        sprint
        for ref, sprint in open_sprints.items()
        if _sprint_verdict(runtime, sprint, observers.get(ref), pause_mode=pause_mode) is not None
    ]
    return {**_fence_scope(runtime, fenced), "outcomes": []}


def _open_sprints(runtime: Any) -> dict[str, dict[str, Any]]:
    return {
        str(sprint.get("ref") or ""): sprint
        for sprint in select_sprints(runtime.sprints, statuses={"open"})
        if str(sprint.get("ref") or "")
    }


def _fence_scope(runtime: Any, fenced: list[dict[str, Any]]) -> dict[str, set[str]]:
    """What the fenced sprints hold: their refs, their projects and their cards."""
    sprints = {str(sprint["ref"]) for sprint in fenced}
    projects = {project for sprint in fenced for project in _sprint_projects(sprint)}
    return {
        "sprints": sprints,
        "projects": projects,
        "refs": _fenced_card_refs(runtime, sprints, projects),
    }


def _blind_fence(
    runtime: Any,
    payload: dict[str, Any],
    snapshot: dict[str, list[str]],
    reason: str,
) -> dict[str, Any]:
    """Fence every open sprint the last readable pass saw, plus every sprint-linked card.

    The snapshot names the reservations; the live card links catch a sprint opened since. A card with neither
    a sprint nor a held project keeps running.
    """
    sprints = set(snapshot)
    projects = {project for projects in snapshot.values() for project in projects}
    refs = _fenced_card_refs(runtime, sprints, projects)
    linked = _sprint_linked_cards(runtime)
    # The fenced sets are keyed by sprint, so what joins them is each card's sprint, not its own ref.
    fenced_sprints = sprints | set(linked.values())
    return {
        "sprints": fenced_sprints,
        "projects": projects,
        "refs": refs | set(linked),
        # One tick's read failure, so no audit event: one per tick of a board outage would bury the fences
        # that are about an actual observer.
        "outcomes": [
            {
                "status": "critical",
                "step": "observer-fence",
                "action": REASON_BOARD_UNAVAILABLE,
                "reason": (
                    "the sprint board could not be read, so no declared observer could be checked; "
                    f"every sprint-held project is fenced this tick: {reason}"
                ),
                "sprints": sorted(fenced_sprints),
                "projects": sorted(projects),
            }
        ],
    }


def _sprint_linked_cards(runtime: Any) -> dict[str, str]:
    """Every Pipeline card that names a sprint, as card ref to sprint ref.

    Raises rather than answering `{}`: to the blind path an empty answer would read as "no card belongs to a
    sprint".
    """
    cards = select_cards(runtime.reader)
    return {
        str(card.get("ref") or ""): str(card.get("sprint") or "")
        for card in cards
        if str(card.get("ref") or "") and str(card.get("sprint") or "")
    }


def _snapshot(payload: dict[str, Any]) -> dict[str, list[str]]:
    raw = payload.get(FENCE_SNAPSHOT)
    if not isinstance(raw, dict):
        return {}
    return {
        str(ref): [str(project) for project in projects if str(project)]
        for ref, projects in raw.items()
        if str(ref) and isinstance(projects, list)
    }


def _put_snapshot(payload: dict[str, Any], open_sprints: dict[str, dict[str, Any]]) -> None:
    snapshot = {ref: sorted(_sprint_projects(sprint)) for ref, sprint in sorted(open_sprints.items())}
    if snapshot:
        payload[FENCE_SNAPSHOT] = snapshot
    else:
        payload.pop(FENCE_SNAPSHOT, None)


def _sprint_verdict(
    runtime: Any,
    sprint: dict[str, Any],
    record: ObserverRecord | None,
    *,
    pause_mode: str = "",
) -> dict[str, Any] | None:
    """Why this sprint is fenced, or None when it is free to run.

    `critical: False` marks a launch nobody has attempted yet: no record, or the deferral the drain itself
    wrote. Every failed launch leaves a record, so it stays critical.
    """
    try:
        decision = observer_decision(runtime, sprint)
    except ObserverMetadataError as exc:
        return {"reason": exc.reason, "message": exc.message, "head": ""}
    if decision["kind"] == KIND_NONE:
        return None
    head = str(decision["head"])
    paused = pause_mode in PAUSED_LAUNCH_MODES
    if record is None:
        if paused:
            return {
                "reason": REASON_NO_RECORD,
                "message": (
                    f"declared observer {head} has not been launched: the pipeline is paused "
                    f"({pause_mode}), so its launch waits for the resume"
                ),
                "head": head,
                "critical": False,
            }
        return {
            "reason": REASON_NO_RECORD,
            "message": f"declared observer {head} has not been launched: its first launch is due this tick",
            "head": head,
            "critical": False,
        }
    if record.head != head:
        # A blank head is a mismatch too: the record must name this profile, not merely not contradict it.
        return {
            "reason": REASON_MISMATCH,
            "message": (
                f"declared observer {head} is not the running head {record.head or '(none recorded)'}"
            ),
            "head": head,
        }
    if record.abandoned_handle:
        return {
            "reason": REASON_ABANDONED,
            "message": f"declared observer {head} has an abandoned terminal from a failed bring-up",
            "head": head,
        }
    if observer_unreachable(record):
        return {
            "reason": REASON_UNREACHABLE,
            "message": (
                f"declared observer {head} did not take its events through every replacement it may get "
                f"and waits for the owner ({record.delivery.last_failure_reason})"
            ),
            "head": head,
        }
    if record.state == "deferred" and paused and record.deferred_reason == DRAIN_DEFERRED_REASON:
        return {
            "reason": REASON_DEFERRED,
            "message": (
                f"declared observer {head} is not up: {record.deferred_reason}, so its launch waits "
                "for the resume"
            ),
            "head": head,
            "critical": False,
        }
    if record.state in {"deferred", "pending", "launching"}:
        return {
            "reason": REASON_DEFERRED,
            "message": (f"declared observer {head} is not up: {record.deferred_reason or record.state}"),
            "head": head,
        }
    status = observer_head_status(record)
    liveness = observer_alive(record, end=observer_head_end(runtime, record, status), status=status)
    if not liveness["pid_known"]:
        # The grace window reads an unwritten pid as alive, which is right only for deciding a relaunch. This
        # check releases cards, and the head may have died before it reached its prompt, so the fence holds
        # until the pid is on disk.
        return {
            "reason": REASON_NOT_ADOPTED,
            "message": (
                f"declared observer {head} has not written its pid yet, so its adoption is "
                f"unconfirmed ({liveness['reason']})"
            ),
            "head": head,
        }
    if not liveness["alive"]:
        return {
            "reason": REASON_DEAD,
            "message": f"declared observer {head} is not running ({liveness['reason']})",
            "head": head,
        }
    return None


def _raise(
    runtime: Any,
    payload: dict[str, Any],
    state: dict[str, Any],
    sprint: dict[str, Any],
    verdict: dict[str, Any],
) -> dict[str, Any]:
    """Open or keep the fence on one sprint, writing one audit event per reason.

    A launch not yet attempted is `deferred` instead of `critical`; its cards are fenced all the same.
    """
    ref = str(sprint.get("ref") or "")
    status = "critical" if verdict.get("critical", True) else STATUS_DEFERRED
    previous = state.get(ref)
    previous = previous if isinstance(previous, dict) else None
    if previous is not None and previous.get("reason") == verdict["reason"]:
        return {
            "status": status,
            "step": "observer-fence",
            "sprint": ref,
            "action": "observer-fenced",
            "observer_reason": verdict["reason"],
            "reason": verdict["message"],
            "since": previous.get("since"),
            "projects": sorted(_sprint_projects(sprint)),
        }
    since = now_rfc3339()
    episode = _next_episode(payload, ref)
    request_id = _fence_request_id(ref, str(verdict["reason"]), _episode_stamp(since, episode))
    # Staged before the cards are held back: the log carries why a sprint stopped even if this tick does not
    # live to save its state.
    event = stage_event(
        runtime,
        EVENT_FENCED,
        ref,
        request_id,
        {
            "observer_reason": verdict["reason"],
            "head": verdict.get("head") or "",
            "projects": sorted(_sprint_projects(sprint)),
            "message": verdict["message"],
        },
        outcome=status,
    )
    audited = commit_event(runtime, event)
    state[ref] = {
        "reason": verdict["reason"],
        "since": since,
        "episode": episode,
        "head": verdict.get("head") or "",
        "request_id": request_id,
    }
    outcome = {
        "status": status,
        "step": "observer-fence",
        "sprint": ref,
        "action": "observer-fenced",
        "observer_reason": verdict["reason"],
        "reason": verdict["message"],
        "since": since,
        "projects": sorted(_sprint_projects(sprint)),
    }
    if not audited:
        outcome["audit"] = "pending"
    return outcome


def _clear(runtime: Any, state: dict[str, Any], ref: str) -> list[dict[str, Any]]:
    """Drop the fence of a sprint that is observed again, no longer open or declares no observer.

    Nothing when it was never up.
    """
    previous = state.pop(ref, None)
    if not isinstance(previous, dict):
        return []
    request_id = _fence_request_id(
        ref,
        "cleared",
        _episode_stamp(str(previous.get("since") or ""), previous.get("episode")),
    )
    event = stage_event(
        runtime,
        EVENT_CLEARED,
        ref,
        request_id,
        {"observer_reason": previous.get("reason"), "since": previous.get("since")},
    )
    audited = commit_event(runtime, event)
    outcome = {
        "status": "ok",
        "step": "observer-fence",
        "sprint": ref,
        "action": "observer-fence-cleared",
        "observer_reason": previous.get("reason"),
        "since": previous.get("since"),
    }
    if not audited:
        outcome["audit"] = "pending"
    return [outcome]


def _next_episode(payload: dict[str, Any], ref: str) -> int:
    """The number of this sprint's new fence episode, advanced in the state the tick saves."""
    counters = payload.get(FENCE_EPISODES)
    counters = dict(counters) if isinstance(counters, dict) else {}
    try:
        current = int(counters.get(ref) or 0)
    except (TypeError, ValueError):
        current = 0
    counters[ref] = current + 1
    payload[FENCE_EPISODES] = counters
    return current + 1


def _episode_stamp(since: str, episode: Any) -> str:
    """Identity of one fence episode, for the raise and its matching clear.

    The durable counter alone (see `FENCE_EPISODES`); a state recorded without one falls back to its `since`.
    """
    try:
        number = int(episode)
    except (TypeError, ValueError):
        return since
    return f"#{number}" if number else since


def _fence_request_id(ref: str, reason: str, stamp: str) -> str:
    """The audit id of one raise or clear; `stamp` comes from `_episode_stamp`, never a new clock reading."""
    digest = hashlib.sha256(f"{ref}\n{reason}\n{stamp}".encode()).hexdigest()[:32]
    return f"dispatcher-observer-fence-{digest}"


def _sprint_projects(sprint: dict[str, Any]) -> set[str]:
    return {str(project) for project in sprint.get("reservations") or [] if str(project)}


def _fenced_card_refs(runtime: Any, sprints: set[str], projects: set[str]) -> set[str]:
    """Every card the fenced sprints hold, by their link and by their reserved projects.

    The set must be complete: reconciliation would settle the heads of a card missing here. A failed read
    therefore raises and the tick ends fail-closed.
    """
    if not sprints and not projects:
        return set()
    cards = select_cards(runtime.reader)
    return {
        str(card.get("ref") or "")
        for card in cards
        if str(card.get("ref") or "")
        and (
            str(card.get("sprint") or "") in sprints
            or (str(card.get("project") or "") and str(card.get("project") or "") in projects)
        )
    }


def fenced_task(fence: dict[str, Any], task: dict[str, Any]) -> bool:
    """Whether one card is fenced: by its ref, its sprint or a project that sprint reserved."""
    if not fence.get("sprints"):
        return False
    if str(task.get("ref") or "") in fence.get("refs", set()):
        return True
    if str(task.get("sprint") or "") in fence.get("sprints", set()):
        return True
    project = str(task.get("project") or "")
    return bool(project) and project in fence.get("projects", set())
