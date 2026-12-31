"""The current wait of a card the PO executes: whether it still lasts, and the event that started it."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ummanu.board.models import CardState
from ummanu.board.owner_handover import OWNER_ANSWER, attention_record, po_episode


def po_card_ended(runtime: Any, task: dict[str, Any]) -> bool:
    """Whether the card is closed, superseded or out of In progress, so nobody owes it an answer."""
    superseded = getattr(runtime.writer, "_card_superseded", None)
    return bool(
        task.get("closed")
        or task.get("state") != CardState.IN_PROGRESS
        or (superseded is not None and superseded(task["ref"]))
    )


def current_episode(runtime: Any, task: dict[str, Any]) -> Mapping[str, Any] | None:
    """The event that started the card's current wait: its recorded owner answer, else its latest claim."""
    answer = attention_record(task, OWNER_ANSWER)
    if answer:
        return {"event_id": answer["event_id"], "occurred_at": answer["at"]}
    return po_episode(runtime.audit.events(task["ref"]))


__all__ = ["current_episode", "po_card_ended"]
