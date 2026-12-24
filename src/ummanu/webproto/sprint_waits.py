"""What a sprint waits for: its standing states, each card's waits, and the line that says one.

Decided from the board's own rows and cards, never from the dispatcher or the journal.
"""

from __future__ import annotations

from typing import Any

from ummanu.board.completion_evidence import is_po_executed
from ummanu.board.e2e_record import AFTER_MERGE, AM_COVERED, AM_PENDING, e2e_state
from ummanu.board.owner_handover import OWNER_ESCALATION, attention_record, waiting_owner
from ummanu.board.wait_card import (
    RESULT_READY as WAIT_RESULT_READY,
    TARGET_CARD,
    TARGET_RUN,
    TARGET_TIME,
    WAITING as WAIT_WAITING,
)
from ummanu.webproto.section import SourceSet
from ummanu.webproto.sprint_sources import SOURCE_CARDS, SOURCE_SPRINTS, _card_of, _subject

#: Where a sprint stands: something is being worked on, something is waited for, something is
#: blocked, the sprint has ended, or the source that would say could not be read.
WAITING_WORKING = "working"
WAITING_WAITING = "waiting"
WAITING_BLOCKED = "blocked"
WAITING_ENDED = "ended"
WAITING_UNKNOWN = "unknown"

WAITING_STATES = (WAITING_WORKING, WAITING_WAITING, WAITING_BLOCKED, WAITING_ENDED, WAITING_UNKNOWN)

#: What a sprint waits for, one entry per waiting card (`work.waiting_on`): a run (wait card, e2e
#: run not answered, after-merge coverage or queue), the owner (handover, e2e budget decision), or
#: the PO (decision/operation card In progress and not handed over).
WAITING_ON_RUN = "run"
WAITING_ON_OWNER = "owner"
WAITING_ON_PO = "po"
WAITING_ON_DEPENDENCY = "dependency"
WAITING_ON_OBSERVER = "observer"
WAITING_ON_KINDS = (
    WAITING_ON_RUN,
    WAITING_ON_OWNER,
    WAITING_ON_PO,
    WAITING_ON_DEPENDENCY,
    WAITING_ON_OBSERVER,
)

#: The e2e run states (`E2eRun.status`) in which the run has not answered yet.
E2E_IN_FLIGHT = frozenset({"dispatching", "identifying", "wait_card_pending", "waiting"})
#: The detail of a merged card queued for its project's next after-merge e2e run (no run covers it yet).
AFTER_MERGE_QUEUED = "queued for the next after-merge run"


#: Current-card board states that settle where a sprint stands on their own: `blocked` (held, with
#: its reason) and columns where nothing runs. Active columns are absent because a column is not
#: evidence a head is behind it (see `degraded_cards`).
_BOARD_SETTLED_STATES = ("blocked", "ready", "issues", "done")


def _board_wait(reference: str, card: dict[str, Any] | None) -> tuple[str, str] | None:
    """Where the Pipeline listing alone puts the sprint, or `None`; independent of the dispatcher."""
    if card is None:
        return None
    state = str(card.get("state") or "")
    if state == "blocked":
        reason = str(card.get("blocked_by") or "") or "no reason recorded on the card"
        return WAITING_BLOCKED, f"{reference} stands in Blocked: {reason}"
    if state in ("ready", "issues"):
        return (
            WAITING_WAITING,
            f"{reference} stands in {state.replace('_', ' ')} and nothing has claimed it yet",
        )
    if state == "done":
        return (
            WAITING_WAITING,
            f"{reference} is done: the sprint is waiting for its observer to cut the next card",
        )
    if state == "post_merge_ci":
        return (
            WAITING_WAITING,
            f"{reference} stands in Post-merge CI: waiting for exact green merge CI completion",
        )
    return None


def _po_card_wait(reference: str | None, card: dict[str, Any] | None) -> tuple[str, str] | None:
    """Where an In progress `decision`/`operation` current card puts its sprint, or `None`.

    Such a card runs no head: the PO completes it or hands it to the owner (`task handover`).
    """
    if card is None or not is_po_executed(card) or str(card.get("state") or "") != "in_progress":
        return None
    kind = str(card.get("type") or "")
    mark = waiting_owner(card)
    if mark is not None:
        return WAITING_WAITING, f"{reference} ({kind}) is handed to the owner: {mark['reason']}"
    if escalation := attention_record(card, OWNER_ESCALATION):
        return (
            WAITING_WAITING,
            f"{reference} ({kind}) has an unresolved owner escalation: {escalation['reason']}",
        )
    return WAITING_WAITING, f"{reference} ({kind}) is with the PO"


def _waiting_on(read: SourceSet) -> list[dict[str, Any]] | None:
    """What the sprint waits for: `{kind, card, detail}` per waiting card, from the Pipeline listing only.

    Not a section (it is a list); its source is the `cards` mark. Null, never `[]`, when the sprint
    board or listing did not answer. A closed sprint waits for nothing.
    """
    if not (read.answered(SOURCE_SPRINTS) and read.answered(SOURCE_CARDS)):
        return None
    sprint = read.value(SOURCE_SPRINTS)
    if sprint[1] is None:
        return None
    reference, status, _current = _subject(sprint)
    if status == "closed":
        return []
    linked = read.value(SOURCE_CARDS)
    found: list[dict[str, Any]] = []
    cards = (linked.get(reference) if isinstance(linked, dict) else None) or []
    superseded = {
        str((card.get("workspace") or {}).get("supersedes") or "") for card in cards if isinstance(card, dict)
    }
    for card in cards:
        if isinstance(card, dict) and card.get("ref") not in superseded:
            found.extend(card_waits(card))
    return found


def card_waits(card: dict[str, Any]) -> list[dict[str, Any]]:
    """One card's `work.waiting_on` entries; `[]` when it waits for nothing.

    Tolerates missing, partial or legacy `wait`, `e2e` or handover marks. A done card waits only on
    its after-merge e2e: the covering run (for every covered card), the next run while queued, or a
    budget decision holding the batch. One run is reported once per card.
    """
    reference = str(card.get("ref") or "")
    state = str(card.get("state") or "")
    kind = str(card.get("type") or "")
    if not reference:
        return []
    live = state != "done" and not card.get("closed")
    found: list[dict[str, Any]] = []

    def said(what: str, detail: str) -> None:
        found.append({"kind": what, "card": reference, "detail": detail})

    wait = card.get("wait") if isinstance(card.get("wait"), dict) else {}
    if (
        live
        and state != "blocked"
        and kind == "wait"
        and wait.get("state") in (WAIT_WAITING, WAIT_RESULT_READY)
    ):
        said(WAITING_ON_RUN, wait_line(wait))
    e2e = card.get("e2e") if isinstance(card.get("e2e"), dict) else {}
    runs = [*(_list(e2e.get("runs")) if live else []), *_list(e2e.get("after_merge_runs"))]
    # Keys (run URL, dispatch id) of runs already reported, and of carried runs that answered.
    said_runs: set[str] = set()
    concluded: set[str] = set()
    for run in runs:
        if not isinstance(run, dict):
            continue
        keys = {str(run.get(name) or "") for name in ("run", "dispatch_id")} - {""}
        if run.get("state") not in E2E_IN_FLIGHT:
            concluded |= keys
            continue
        if keys & said_runs:
            continue
        said_runs |= keys
        sha = str(run.get("sha") or "")[:12] or "an unrecorded SHA"
        said(
            WAITING_ON_RUN,
            f"e2e run {run.get('run') or '(not identified yet)'} on {sha}: {str(run.get('state')).replace('_', ' ')}",
        )
    covering = e2e_state(card).after_merge
    if covering is not None and covering.state == AM_COVERED:
        keys = {covering.run_url, covering.dispatch_id} - {""}
        if not keys & (said_runs | concluded):
            said_runs |= keys
            run_text = covering.run_url or f"{covering.dispatch_id or '?'} (not identified yet)"
            said(
                WAITING_ON_RUN,
                f"after-merge e2e run {run_text} carried by {covering.carrier or 'an unrecorded card'}, "
                f"covering merge {covering.merge_sha[:12]}",
            )
    elif covering is not None and covering.state == AM_PENDING:
        said(WAITING_ON_RUN, AFTER_MERGE_QUEUED)
    if e2e.get("mark") and (live or e2e.get("placement") == AFTER_MERGE):
        holder = str(e2e.get("waiting_on") or (covering.decision if covering else "") or "")
        said(WAITING_ON_DEPENDENCY, str(e2e.get("mark")))
        if holder:
            found[-1]["holder"] = holder
    if not live:
        return found
    mark = waiting_owner(card)
    if mark is not None:
        said(
            WAITING_ON_OWNER,
            f"{kind or 'card'} handed to the owner: {mark.get('reason') or 'no reason recorded'}",
        )
    elif escalation := attention_record(card, OWNER_ESCALATION):
        said(WAITING_ON_OWNER, str(escalation["reason"]))
    elif (route := e2e_state(card).hotfix_route) and (
        route.result["status"] == "settled"
        or (route.result["holder"] and route.result["status"] in {"waiting", "follow_up"})
    ):
        if route.result["holder"] and route.result["status"] in {"waiting", "follow_up"}:
            said(WAITING_ON_DEPENDENCY, route.result["reason"])
            found[-1]["holder"] = route.result["holder"]
    elif is_po_executed(card) and state == "in_progress":
        said(WAITING_ON_PO, f"{kind} card with the PO")
    elif state == "blocked" and kind != "wait" and not e2e_state(card).budget_decline:
        said(WAITING_ON_OBSERVER, "Blocked work returns to the sprint observer")
    return found


def wait_line(wait: dict[str, Any]) -> str:
    """A wait block in one line: its target, since when, its deadline, and a result waiting delivery."""
    target = wait.get("target") if isinstance(wait.get("target"), dict) else {}
    what = str(target.get("kind") or "")
    if what == TARGET_RUN:
        subject = str(target.get("link") or target.get("url") or "") or (
            f"GitHub run {target.get('repo') or '?'}#{target.get('run_id') or '?'}"
        )
    elif what == TARGET_CARD:
        states = " or ".join(str(item) for item in _list(target.get("states"))) or "an unrecorded state"
        subject = f"card {target.get('ref') or '?'} reaching {states}"
    elif what == TARGET_TIME:
        subject = f"the time {target.get('at') or '?'}"
    else:
        subject = "an unreadable target"
    line = f"waits for {subject}"
    if wait.get("waiting_since"):
        line += f" since {wait['waiting_since']}"
    if wait.get("deadline"):
        line += f", deadline {wait['deadline']}"
    if wait.get("state") == WAIT_RESULT_READY:
        line += ": result ready, delivery pending"
    return line


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _unsettled_reason(read: SourceSet, refusal: str | None) -> str:
    """Why nothing settled this sprint, naming the card's known column so `unknown` stays narrow."""
    refused = refusal or "the source that would say could not be read"
    if not (read.answered(SOURCE_SPRINTS) and read.answered(SOURCE_CARDS)):
        return refused
    current, card = _card_of(read.value(SOURCE_SPRINTS), read.value(SOURCE_CARDS))
    if card is None:
        return refused
    state = str(card.get("state") or "") or "an unnamed column"
    return (
        f"{current} stands in {state.replace('_', ' ')}, which is not on its own evidence that "
        f"anything is running on it, and {refused}"
    )
