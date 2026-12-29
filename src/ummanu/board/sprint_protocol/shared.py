"""The SQL operation boundary and the lifecycle's event kinds and derived request ids."""

from __future__ import annotations

import functools
import hashlib
from collections.abc import Callable
from typing import Any

from ummanu.board.audit_contract import FOREIGN_CLAIM
from ummanu.kernel.errors import TaskError

SPRINT_REOPENED = "reopened"
SPRINT_CLOSED = "closed"
#: A committed event under the derived request id proves the knowledge closeout was written.
SPRINT_CLOSEOUT = "closeout_written"
#: Processes of different releases exclude each other only through this number.
_SPRINT_LOCK_KEY = 1_600


class SprintCloseLocks(Exception):
    """The cards and issues a close must lock before its transaction; it has written nothing yet."""

    def __init__(self, cards: frozenset[str], issues: frozenset[str]) -> None:
        super().__init__("the sprint close needs the locks of its cards and issues first")
        self.cards = cards
        self.issues = issues

    def missing(self, held: SprintCloseLocks | None) -> bool:
        return not (self.cards <= (held.cards if held else set())) or not (
            self.issues <= (held.issues if held else set())
        )


def lock_sprint_operations(client: Any) -> None:
    """Take the transaction-scoped lock shared by admission, request claims and reservations."""
    client._execute("SELECT pg_advisory_xact_lock(%s)", (_SPRINT_LOCK_KEY,))


def _sql_atomic(method: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Put one complete Sprint protocol operation in the SQL client's transaction."""

    @functools.wraps(method)
    def wrapped(self: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        request_id = kwargs.get("request_id")
        try:
            # `_depth` is this thread's own, so the check needs no lock.
            if self.client._depth:
                return method(self, *args, **kwargs)
            with self.client.transaction():
                lock_sprint_operations(self.client)
                return method(self, *args, **kwargs)
        except SprintCloseLocks:
            raise
        except TaskError as exc:
            # A foreign claim leaves the staged record to the operation that owns the request id.
            if isinstance(request_id, str) and exc.message != FOREIGN_CLAIM:
                try:
                    self.transactions.drop(request_id)
                except TaskError:
                    pass
            if exc.code == "audit_pending":
                raise TaskError("backend_error", "PostgreSQL Sprint transaction rolled back", 1) from None
            raise
        except Exception as exc:  # noqa: BLE001 - the rollback is the public fact.
            if isinstance(request_id, str):
                try:
                    self.transactions.drop(request_id)
                except TaskError:
                    pass
            raise TaskError("backend_error", f"PostgreSQL Sprint transaction rolled back: {exc}", 1) from None

    return wrapped


def _close_archive_request_id(request_id: str, reference: str) -> str:
    digest = hashlib.sha256(reference.encode("utf-8")).hexdigest()
    return f"{request_id}:sprint-close-archive:{digest}"


def _close_step_request_id(request_id: str, step: str, reference: str) -> str:
    """One derived id per step of a close, so a retry replays it instead of repeating it."""
    digest = hashlib.sha256(reference.encode("utf-8")).hexdigest()
    return f"{request_id}:sprint-close-{step}:{digest}"
