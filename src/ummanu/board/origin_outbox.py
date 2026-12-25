"""The origin-return outbox: the results owed to the PO sessions that delegated cards.

A row is written in the transaction of the card's transition, and delivery marks it once.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from ummanu.board.audit_contract import card_transition_of
from ummanu.board.extension_bag import EXTENSION_BAG
from ummanu.board.sql_rows import rfc3339

TABLE = "origin_returns"
#: The board states a row is owed for.
TERMINAL_STATES = ("done", "blocked")
#: A row's delivery status: the origin session took the input, or it already had the result.
DELIVERED = "delivered"
SKIPPED = "skipped"
STATUSES = (DELIVERED, SKIPPED)
#: The bag key of the origin, a copy of `po_origin.PO_ORIGIN`.
_ORIGIN_KEY = "po_origin"
#: The most rows one tick reads.
PENDING_LIMIT = 500

_COLUMNS = (
    "id, task_ref, event_id, request_id, target_state, created_at, delivered_at, status, notice, "
    "session, po_request_id"
)


@dataclass(frozen=True)
class OutboxRow:
    id: int
    task_ref: str
    event_id: str
    request_id: str
    target_state: str
    created_at: datetime
    delivered_at: datetime | None = None
    status: str | None = None
    notice: str | None = None
    session: str | None = None
    po_request_id: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "state": self.target_state,
            "created_at": _iso(self.created_at),
            "delivered_at": _iso(self.delivered_at),
            "status": self.status,
            "notice": self.notice,
            "session": self.session,
            "request_id": self.po_request_id,
        }


def _iso(value: datetime | None) -> str | None:
    return (
        rfc3339(value, microseconds=True) if isinstance(value, datetime) else (str(value) if value else None)
    )


def owed_target(event: dict[str, Any]) -> str:
    """The terminal state a committed record's transition entered, or `""` when it owes no return."""
    moved = card_transition_of(event)
    if moved is None or moved[1] not in TERMINAL_STATES or not str(event.get("event_id") or ""):
        return ""
    return moved[1]


def enqueue(audit: Any, request_id: str, event: dict[str, Any]) -> bool:
    """Write the outbox row a committed record owes, in the audit's own transaction; True when written.

    Only a transition into Done or Blocked of a card with an origin owes one, and a wait card never does.
    The event id is the key, so a replayed commit writes nothing. A failure refuses the transition too.
    """
    target = owed_target(event)
    ref = str(event.get("ref") or "")
    if not target or not ref:
        return False
    owes = audit._query(
        "SELECT 1 FROM tasks WHERE task_ref = %s AND task_type IS DISTINCT FROM 'wait' "
        f"AND coalesce(extensions -> '{EXTENSION_BAG}' ->> '{_ORIGIN_KEY}', '') <> '' LIMIT 1",
        (ref,),
    )
    if not owes:
        return False
    return bool(
        audit._execute(
            f"INSERT INTO {TABLE} (task_ref, event_id, request_id, target_state, created_at) "
            "VALUES (%s, %s, %s, %s, now()) ON CONFLICT (event_id) DO NOTHING",
            (ref, str(event["event_id"]), request_id, target),
        )
    )


class OriginOutboxStore:
    """`origin_returns` over a card client (`SqlCardClient`): its connection and transactions."""

    def __init__(self, client: Any) -> None:
        self.client = client

    def available(self) -> bool:
        """Whether the store has the table, asked without an error that would abort the transaction."""
        rows = self.client._query(f"SELECT to_regclass('public.{TABLE}') IS NOT NULL")
        return bool(rows and rows[0][0])

    def export(self) -> list[dict[str, Any]]:
        """Every row in delivery order, delivered ones included, on the caller's snapshot."""
        rows = self.client._query(f"SELECT {_COLUMNS} FROM {TABLE} ORDER BY id")
        result = []
        for values in rows:
            row = asdict(OutboxRow(*values))
            row["created_at"] = _iso(row["created_at"])
            row["delivered_at"] = _iso(row["delivered_at"])
            result.append(row)
        return result

    def restore(self, rows: list[dict[str, Any]]) -> None:
        """Insert the rows whose event id is absent and prove parity, in the caller's transaction."""
        from ummanu.board.origin_checkpoint import OriginCheckpointError, require_outbox_parity

        if not self.client._depth:
            raise OriginCheckpointError("origin return restore requires a transaction")
        self.client._execute(f"LOCK TABLE {TABLE} IN SHARE ROW EXCLUSIVE MODE")
        existing = {row["event_id"]: row for row in self.export()}
        fields = tuple(OutboxRow.__dataclass_fields__)[1:]
        for row in rows:
            prior = existing.get(row["event_id"])
            if prior is not None:
                require_outbox_parity([row], [prior])
                continue
            self.client._execute(
                f"INSERT INTO {TABLE} ({', '.join(fields)}) VALUES ({', '.join('%s' for _ in fields)})",
                tuple(row[field] for field in fields),
            )
        require_outbox_parity(rows, self.export())

    def pending(self, *, limit: int = PENDING_LIMIT) -> list[OutboxRow]:
        """The undelivered rows, oldest first; a store without the table owes nothing."""
        if not self.available():
            return []
        rows = self.client._query(
            f"SELECT {_COLUMNS} FROM {TABLE} WHERE delivered_at IS NULL ORDER BY id LIMIT %s", (limit,)
        )
        return [OutboxRow(*row) for row in rows]

    def mark(self, row_id: int, *, status: str, session: str, po_request_id: str) -> bool:
        """Record one row's delivery; False when it was already delivered and stays as it is."""
        if status not in STATUSES:
            raise ValueError(f"an origin return is {' or '.join(STATUSES)}, not {status!r}")
        changed = self.client._execute(
            f"UPDATE {TABLE} SET delivered_at = now(), status = %s, session = %s, "
            "po_request_id = %s WHERE id = %s AND delivered_at IS NULL",
            (status, session or None, po_request_id or None, row_id),
        )
        self.client._commit_unless_nested()
        return bool(changed)

    def rows_for(self, refs: Iterable[str]) -> dict[str, list[OutboxRow]]:
        """Every row of each card, oldest first, in one query."""
        wanted = sorted({str(ref) for ref in refs if ref})
        if not wanted or not self.available():
            return {}
        rows = self.client._query(
            f"SELECT {_COLUMNS} FROM {TABLE} WHERE task_ref = ANY(%s) ORDER BY id", (wanted,)
        )
        found: dict[str, list[OutboxRow]] = {}
        for row in rows:
            record = OutboxRow(*row)
            found.setdefault(record.task_ref, []).append(record)
        return found


def outbox_for(client: Any) -> Any:
    """The outbox of a card client: the one it names, the store of a SQL client, or None."""
    own = getattr(client, "origin_outbox", None)
    if own is not None:
        return own
    if hasattr(client, "_query") and hasattr(client, "_execute"):
        return OriginOutboxStore(client)
    return None


__all__ = [
    "DELIVERED",
    "PENDING_LIMIT",
    "SKIPPED",
    "STATUSES",
    "TABLE",
    "TERMINAL_STATES",
    "OriginOutboxStore",
    "OutboxRow",
    "enqueue",
    "outbox_for",
    "owed_target",
]
