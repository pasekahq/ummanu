"""The storage-free rules every audit record reader and writer shares.

An audit record is a typed board protocol event, or a generic record (``moved``, ``edited``,
``commented`` and the rest) with no ``record_type``. A request id is an ownership claim a replay must match.
"""

from __future__ import annotations

from typing import Any

from ummanu.board.models import Event

#: The ``record_type`` of a typed board protocol event; a generic audit record carries none.
PROTOCOL_EVENT_RECORD_TYPE = Event.RECORD_TYPE

_FOREIGN_CLAIM = "request id belongs to another operation or payload"


def is_protocol_event(record: dict[str, Any]) -> bool:
    """Whether an audit record is a typed board protocol event rather than a generic one."""
    return record.get("record_type") == PROTOCOL_EVENT_RECORD_TYPE


def card_transition_of(event: dict[str, Any]) -> tuple[str, str] | None:
    """The `(source, target)` board-state transition an audit event records, or `None`.

    Reads both shapes: a typed event's `transition`, and a generic `moved` whose outcome is `success`.
    """
    if is_protocol_event(event):
        typed = event.get("transition") if isinstance(event.get("transition"), dict) else {}
        target = str(typed.get("target") or "")
        return (str(typed.get("source") or ""), target) if target else None
    if str(event.get("kind") or "") != "moved" or str(event.get("outcome") or "") != "success":
        return None
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    target = str(payload.get("to") or "")
    return (str(payload.get("from") or ""), target) if target else None


def require_claim(
    existing: dict[str, Any],
    *,
    kind: str,
    reference: str | None,
    identity: dict[str, Any] | None,
) -> None:
    """Refuse a replay whose kind, ref or declared `identity` differs from the recorded operation.

    `identity` must leave out what a retry cannot recompute, the state the write replaced: comparing it
    would turn a retry into a conflict.
    """
    from ummanu.kernel.errors import TaskError

    if str(existing.get("kind") or "") != kind:
        raise TaskError("validation", _FOREIGN_CLAIM, 2)
    if reference is not None and str(existing.get("ref") or "") != reference:
        raise TaskError("validation", _FOREIGN_CLAIM, 2)
    if not identity:
        return
    payload = existing.get("payload")
    if not isinstance(payload, dict):
        raise TaskError("validation", _FOREIGN_CLAIM, 2)
    for key, value in identity.items():
        if payload.get(key) != value:
            raise TaskError("validation", _FOREIGN_CLAIM, 2)
