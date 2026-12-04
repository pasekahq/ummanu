"""Sprint row field names and value helpers shared by the sprint writer and its capability mixins."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

from ummanu.board import sprint_dod
from ummanu.board.backend import entity_number
from ummanu.board.sprint_write import SprintWriteSnapshot
from ummanu.kernel.errors import TaskError

#: The two fields a sprint records at create for the PO channel (0016): the PO session that opened
#: it, and the registered projects whose production its operations may touch.
PO_SESSION_FIELD = "sprint_po_session"
ALLOWED_PRODUCTIONS_FIELD = "sprint_allowed_productions"
#: A DoD write: the stored items (None when free text) and who writes it when, to the new items.
_DodChange = Callable[[list[dict[str, Any]] | None, dict[str, str]], list[dict[str, Any]]]
_DodFacts = Callable[[list[dict[str, Any]] | None], dict[str, Any]]


def _sprint_number(sprint: SprintWriteSnapshot | dict[str, Any] | None) -> int:
    """The sprint's number, read through the same parser a card's number is read through."""
    entity = sprint.entity_id if isinstance(sprint, SprintWriteSnapshot) else (sprint or {}).get("id")
    number = entity_number("sprint", entity)
    if number is None:
        raise TaskError("backend_error", "board store returned an invalid sprint", 1)
    return number


def _required(text: str, refusal: str) -> str:
    """The stripped text of a required option, or the validation refusal naming it."""
    if not str(text or "").strip():
        raise TaskError("validation", refusal, 2)
    return str(text).strip()


def _structured(items: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if items is None:
        raise ValueError(f"{sprint_dod.UNSTRUCTURED}; the PO adds items with `sprint dod add`")
    return items


def _timestamp(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None


def _budget_json(budget: dict[str, Any]) -> str:
    """The `sprint_budget` field's value. The uncharged counts have their own field and stay out."""
    return json.dumps(
        {key: value for key, value in budget.items() if key != "uncharged"}, separators=(",", ":")
    )
