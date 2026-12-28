"""The row and time helpers the SQL board modules share, importing nothing heavier than the stdlib.

Written time is RFC 3339 UTC with a `Z`, to the second (`rfc3339`), or to the microsecond where the
stored order depends on it. Stored text also holds `+00:00` and fractional seconds, so every reader
goes through `parse_rfc3339`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any


def now() -> datetime:
    """The current moment, aware and in UTC, for a `timestamptz` column."""
    return datetime.now(UTC)


def rfc3339(value: datetime | None, *, microseconds: bool = False) -> str:
    """`value` as RFC 3339 UTC with a `Z`: to the second, or to the microsecond when asked.

    The empty string stands for no value, as the board vocabulary spells it.
    """
    if value is None:
        return ""
    moment = value.astimezone(UTC)
    if not microseconds:
        moment = moment.replace(microsecond=0)
    return moment.isoformat().replace("+00:00", "Z")


def parse_rfc3339(value: Any) -> datetime | None:
    """A written time in any stored form, or None for no value or not a time.

    A time that names no zone comes back naive; whether that is UTC or a refusal is the caller's rule.
    """
    text = "" if value is None else str(value).strip()
    if not text:
        return None
    if text[-1] in "zZ":
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def timestamp(value: Any) -> datetime | None:
    """A written time as an aware UTC moment; one that names no zone is read as UTC."""
    parsed = parse_rfc3339(value)
    if parsed is None:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def exported_moment(value: Any) -> datetime | None:
    """A time a board export carries, as whole seconds since the epoch or RFC 3339; None if unusable."""
    text = "" if value is None else str(value).strip()
    if not text.isdecimal():
        return timestamp(text)
    try:
        return datetime.fromtimestamp(int(text), UTC) if int(text) else None
    except (OverflowError, OSError, ValueError):
        return None


def epoch(value: datetime | None) -> str:
    """Whole seconds since the epoch as the board's `date_*` fields spell them, or ""."""
    return "" if value is None else str(int(value.timestamp()))


def grouped(rows: Iterable[tuple[Any, ...]]) -> dict[Any, list[Any]]:
    """Rows keyed by their first column, each group in the order the statement returned it.

    A group holds the bare second column when a row has two columns, else the remaining tuple.
    """
    groups: dict[Any, list[Any]] = {}
    for owner, *rest in rows:
        groups.setdefault(owner, []).append(rest[0] if len(rest) == 1 else tuple(rest))
    return groups


def board_row(
    *,
    id: Any,
    reference: Any,
    title: Any,
    description: Any,
    column_id: Any,
    position: Any,
    swimlane_id: Any,
    created: datetime | None,
    updated: datetime | None,
    is_active: Any,
    moved: datetime | None = None,
) -> dict[str, Any]:
    """The board shape, with identity, coercions and state already chosen by the adapter.

    An undated column move has no key: a creation-time substitute would give retention an episode
    nobody observed.
    """
    row = {
        "id": id,
        "reference": reference,
        "title": title,
        "description": description,
        "column_id": column_id,
        "position": position,
        "swimlane_id": swimlane_id,
        "date_creation": epoch(created),
        "date_modification": epoch(updated),
    }
    if moved is not None:
        row["date_moved"] = epoch(moved)
    row["is_active"] = is_active
    return row


def text(value: Any) -> str:
    return "" if value is None else str(value)


def comment_row(identifier: Any, body: Any, created: datetime | None) -> dict[str, Any]:
    """A comment in board order, retaining the supplied id and body."""
    return {"id": identifier, "date_creation": epoch(created), "comment": body}


def comment_marker(content: str) -> str | None:
    """The bracketed first line, which may be empty, with its original whitespace."""
    first = content.splitlines()[0] if content else ""
    return first[1:-1] if first.startswith("[") and first.endswith("]") else None


def json_document(value: Any) -> Any:
    """The document itself when already decoded, else the decoded stored JSON, empty for no value."""
    return value if isinstance(value, dict) else json.loads(value or "{}")


__all__ = [
    "board_row",
    "comment_marker",
    "comment_row",
    "epoch",
    "grouped",
    "json_document",
    "now",
    "parse_rfc3339",
    "rfc3339",
    "text",
    "timestamp",
]
