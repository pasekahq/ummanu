"""The sources of a sprint document, and how a section finds its sprint and current card in them."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ummanu.board.sprint_read import public_current_task
from ummanu.dispatch.post_merge import WATCHES_KEY
from ummanu.webproto.section import SourceSet

#: The sprint document's sources, in the order a refusal is attributed.
SOURCE_INSTALLATION = "installation"
SOURCE_SPRINTS = "sprints"
SOURCE_CARDS = "cards"
SOURCE_JOURNAL = "journal"
SOURCE_LIVENESS = "liveness"
#: The reserved-project index, `sprints/active-repositories.json`: its own source because it fails
#: on its own, and it alone says whether the installation still holds a sprint's projects.
SOURCE_RESERVATIONS = "reservations"
#: The closed linked cards of each sprint, which `SOURCE_CARDS` leaves out.
SOURCE_CLOSED_CARDS = "closed_cards"

#: The catalogue's sources.
SOURCE_CATALOGUE = "catalogue"
SOURCE_REGISTRY = "registry"
SOURCE_HEADS = "heads"


@dataclass(frozen=True, slots=True)
class _Production:
    """The dispatcher's production state, read once and classified once for the whole document."""

    payload: dict[str, Any]
    #: `observer_snapshot`'s rows keyed by sprint, computed once rather than once per sprint.
    observers: dict[str, dict[str, Any]]

    def record(self, card: str) -> dict[str, Any] | None:
        """The dispatcher's record for one card, or `None` when it holds none for it."""
        records = self.payload.get("records")
        record = records.get(card) if isinstance(records, dict) else None
        return record if isinstance(record, dict) else None

    def observer_run_id(self, sprint: str) -> str | None:
        """The run id of the observer head the dispatcher holds for one sprint, or `None`."""
        observers = self.payload.get("observers")
        record = observers.get(sprint) if isinstance(observers, dict) else None
        head_run = record.get("head_run") if isinstance(record, dict) else None
        if not isinstance(head_run, dict):
            return None
        return str(head_run.get("run_id") or "") or None

    def post_merge_watch(self, card: str) -> dict[str, Any] | None:
        """The dispatcher's post-merge CI watch for one card while CI has not answered, else `None`."""
        live = self.payload.get(WATCHES_KEY)
        watch = live.get(card) if isinstance(live, dict) else None
        return watch if isinstance(watch, dict) and not watch.get("result") else None


#: One sprint's board row and status view, or `(None, None)` when the sprint board did not answer.
_Sprint = tuple[dict[str, Any] | None, dict[str, Any] | None]


def _subject(sprint: _Sprint) -> tuple[str, str, str | None]:
    """Which sprint a section is about: ref, status, and the `public_current_task` (none if closed)."""
    row, view = sprint
    held = view or row or {}
    status = str(held.get("status") or "")
    return (
        str(held.get("ref") or ""),
        status,
        public_current_task(status, str(held.get("current_task") or "") or None),
    )


def _current_of(read: SourceSet) -> str | None:
    """The current card of the sprint in front of these sources, when the board answered at all."""
    if not read.answered(SOURCE_SPRINTS):
        return None
    return _subject(read.value(SOURCE_SPRINTS))[2]


def _card_of(
    sprint: _Sprint, linked: dict[str, list[dict[str, Any]]]
) -> tuple[str | None, dict[str, Any] | None]:
    """The sprint's current card as the Pipeline listing has it, or `None` when it holds none."""
    reference, _status, current = _subject(sprint)
    if sprint[1] is None or current is None:
        return current, None
    return current, next(
        (
            entry
            for entry in linked.get(reference) or []
            if isinstance(entry, dict) and str(entry.get("ref") or "") == current
        ),
        None,
    )
