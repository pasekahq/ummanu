"""The card reader's and writer's implementation: the PostgreSQL board store.

Consumers reach cards through `TaskReader` and `TaskWriter`; `SqlCardClient` sits underneath them and
the board host and serves the board vocabulary (one `_rpc_<method>` each, `docs/BOARD_STORE.md` §2.2).
The pool, deadlines and transactions are `board/sql_connection.py`; the card metadata mapping is
`board/sql_card_metadata.py`. The mappings:

* **state ↔ column.** Each `tasks.state` has a stable virtual column id and title.
* **metadata bag ↔ columns.** Keys the model names are columns; every other key is kept readable in
  `tasks.extensions.extra` (§8.2).
* **swimlane.** A lane presents the product a card belongs to. The observed name is kept in
  `extensions.extra.swimlane`; the lane table is virtual, derived from those names and the products.

A card's integer client identity is `tasks.board_key`, immutable and globally unique;
`tasks.task_number` is the per-project number parsed from the reference.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from ummanu.board.backend import card_transport_key, record_key_kind
from ummanu.board.extension_bag import EXTENSION_BAG
from ummanu.board.sql_card_metadata import CardMetadataMixin
from ummanu.board.sql_connection import (
    POOL_SIZE,
    POOL_WAIT_SECONDS,
    SqlCardError,
    SqlConnectionMixin,
    _ThreadState,
)
from ummanu.board.sql_product_issues import ProductIssueRecords
from ummanu.board.sql_rows import (
    board_row,
    comment_marker,
    comment_row,
    epoch as _epoch,  # noqa: F401 - the independent bulk-read oracle imports this name
    grouped as _grouped,
    json_document,
    now as _now,
    text as _text,
    timestamp as _timestamp,
)
from ummanu.board.sql_sprints import SqlSprintRecords
from ummanu.board.store import BoardStoreCredentials

#: The columns of the Pipeline board, in board order. The ids are this module's own: outside the
#: client only the title may be depended on.
BOARD_COLUMNS = (
    (1, "Issues"),
    (2, "Ready"),
    (3, "In progress"),
    (4, "Validate"),
    (8, "CI"),
    (9, "Review"),
    (5, "Assessment"),
    (10, "Post-merge CI"),
    (6, "Blocked"),
    (7, "Done"),
)

#: The reverse mapping, so a store row can name its column.
_COLUMN_ID_BY_STATE = {
    "issues": 1,
    "ready": 2,
    "in_progress": 3,
    "validate": 4,
    "ci": 8,
    "review": 9,
    "assessment": 5,
    "post_merge_ci": 10,
    "blocked": 6,
    "done": 7,
}
_STATE_BY_COLUMN_ID = {identifier: state for state, identifier in _COLUMN_ID_BY_STATE.items()}


def _column_state(column_id: Any) -> str:
    """The store state a board column id names, refused by name for a column the board lacks."""
    try:
        return _STATE_BY_COLUMN_ID[int(column_id)]
    except (KeyError, TypeError, ValueError):
        raise SqlCardError(
            f"the Pipeline board has no column {column_id!r}; its columns are "
            + ", ".join(f"{identifier} ({title})" for identifier, title in BOARD_COLUMNS)
        ) from None


def _state_column(ref: str, state: Any) -> int:
    """The board column of a stored state, refused by name for a state no column shows."""
    try:
        return _COLUMN_ID_BY_STATE[state]
    except (KeyError, TypeError):
        raise SqlCardError(
            f"card {ref} is in state {state!r}, which no Pipeline board column shows"
        ) from None


#: The virtual board of cards, Products and Issues. A name that is neither this nor the sprint board's
#: is not found.
BOARD_NAME = "Pipeline"
BOARD_ID = 1
SPRINT_BOARD_NAME = "Ummanu sprints"
SPRINT_BOARD_ID = 2

#: The per-record reads `call_batch` answers set-based rather than call by call.
_BULK_READS = ("getTaskMetadata", "getAllComments")


def _batch_key(task_id: Any) -> Any:
    """The identity a batch answer is filed under: the integer key, or the raw value if none."""
    try:
        return int(task_id)
    except (TypeError, ValueError):
        return task_id


def _task_number_of(ref: str) -> int:
    match = re.search(r"(\d+)$", ref)
    if match is None:
        raise SqlCardError(f"a card reference must end in a number: {ref!r}")
    return int(match.group(1))


class SqlCardClient(SqlConnectionMixin, CardMetadataMixin):
    """The board vocabulary of §2.2, answered from PostgreSQL.

    One bounded, lazily opened pool of connections (§5.6). A thread pins one per session (a board call
    or a `transaction()`), so threads read at once and never share a transaction. A mutation outside
    `transaction()` commits on its own (§7.1).
    """

    def __init__(
        self,
        credentials: BoardStoreCredentials,
        instance_dir: Path | str,
        *,
        pool_size: int = POOL_SIZE,
        pool_wait_seconds: float = POOL_WAIT_SECONDS,
    ) -> None:
        self.credentials = credentials
        self.instance_dir = Path(instance_dir)
        self.pool_size = pool_size
        self.pool_wait_seconds = pool_wait_seconds
        # The pool: idle connections, newest last, and how many are open, idle or pinned.
        self._pool = threading.Condition()
        self._idle: list[Any] = []
        self._open = 0
        self._local = _ThreadState()
        # Transactions of different threads take turns.
        self._transaction_lock = threading.RLock()
        # The virtual lane table as committed. A transaction's own additions stay in its thread's state
        # until it commits (`_add_lane`).
        self._lanes: list[str] | None = None
        self._lanes_lock = threading.Lock()
        # The Product/Issue and Sprint parts of the same vocabulary, over the same pool.
        self.records = ProductIssueRecords(self)
        self.sprints = SqlSprintRecords(self)

    # --- the board vocabulary --------------------------------------------------------

    def call(self, method: str, **params: Any) -> Any:
        handler = getattr(self, f"_rpc_{method}", None)
        if handler is None:
            raise SqlCardError(f"the board store does not serve {method}")
        # One call is one session: its statements and its commit share a connection.
        try:
            with self._session():
                return handler(**params)
        finally:
            if not method.startswith("get"):
                from ummanu.board.tick_snapshot import board_write

                board_write(self, params)

    def call_batch(self, calls: Iterable[tuple[str, dict[str, Any]]]) -> list[Any]:
        """Run the calls and answer in call order.

        A batch made only of per-record reads (`_BULK_READS`) takes a bounded number of statements
        whatever its size. Any other batch runs call by call, which keeps its writes in order.
        """
        prepared = [(method, dict(arguments)) for method, arguments in calls]
        if not all(method in _BULK_READS for method, _ in prepared):
            with self._session():
                return [self.call(method, **arguments) for method, arguments in prepared]
        wanted: dict[str, list[Any]] = {method: [] for method in _BULK_READS}
        for method, arguments in prepared:
            wanted[method].append(arguments["task_id"])
        with self._session():
            answers = {
                "getTaskMetadata": self._metadata_of(wanted["getTaskMetadata"]),
                "getAllComments": self._comments_of(wanted["getAllComments"]),
            }
        return [answers[method][_batch_key(arguments["task_id"])] for method, arguments in prepared]

    def _metadata_of(self, task_ids: list[Any]) -> dict[Any, dict[str, str]]:
        """`getTaskMetadata` for every id, keyed by `_batch_key`, in bounded statements."""
        return self._by_kind(
            task_ids,
            card=self._card_metadata,
            sprint=self.sprints.metadata_of,
            record=self.records.metadata_of,
        )

    def _comments_of(self, task_ids: list[Any]) -> dict[Any, list[dict[str, Any]]]:
        """`getAllComments` for every id, keyed by `_batch_key`, in bounded statements."""
        return self._by_kind(
            task_ids,
            card=self._card_comments,
            sprint=self.sprints.comments_of,
            record=self.records.comments_of,
        )

    @staticmethod
    def _by_kind(task_ids: list[Any], *, card: Any, sprint: Any, record: Any) -> dict[Any, Any]:
        """Route each id to the table family its key names, one set-based read per family."""
        groups: dict[str, list[int]] = {"card": [], "sprint": [], "record": []}
        seen: set[Any] = set()
        for task_id in task_ids:
            key = _batch_key(task_id)
            if key in seen:
                continue
            seen.add(key)
            kind = record_key_kind(task_id)
            if kind == "sprint":
                groups["sprint"].append(int(task_id))
            elif kind is not None:
                groups["record"].append(int(task_id))
            else:
                groups["card"].append(task_id)
        answers: dict[Any, Any] = {}
        for family, read in (("card", card), ("sprint", sprint), ("record", record)):
            if groups[family]:
                answers.update(read(groups[family]))
        return answers

    def card_count(self) -> int:
        """Stored Card rows, archived included; Product, Issue and Sprint rows are not cards."""
        return int(self._query("SELECT count(*) FROM tasks")[0][0])

    def restore_card_rows(self) -> list[dict[str, Any]]:
        """Stored Card rows only: the restore's emptiness check ignores Products and Issues."""
        return self._rows()

    def restore_moved_at(self, moments: dict[str, datetime | None]) -> None:
        """Give each restored card the time of its last move; None records that it is not known.

        Products and Issues have no such time, and their references match no card row.
        """
        self._execute(
            "UPDATE tasks SET date_moved = given.moved "
            "FROM unnest(%s::text[], %s::timestamptz[]) AS given(task_ref, moved) "
            "WHERE tasks.task_ref = given.task_ref",
            (list(moments), list(moments.values())),
        )
        self._commit_unless_nested()

    def board_cards(
        self,
        *,
        done_since: datetime,
        blocking_markers: Iterable[str],
        report_marker: str,
        project: str | None,
        sprint: str | None,
        no_sprint: bool,
    ) -> list[dict[str, Any]]:
        """The typed cards of the web board in one statement: every live card outside Done, and every
        Done card, archived too, moved since `done_since` or linked to an open sprint.

        `project`, `sprint` and `no_sprint` narrow it. A Blocked card carries the body of the comment its
        move into Blocked wrote: the earliest under one of `blocking_markers` since it entered Blocked
        (the latest when that moment is unknown), and the latest `report_marker` comment up to it.
        """
        # Read as an epoch: an out-of-range `date_moved` would fail the whole statement in the driver.
        rows = self._query(
            "SELECT t.task_ref, t.title, t.state, t.task_type, t.project_id, t.sprint_ref, "
            "extract(epoch FROM t.date_moved), t.head_override, t.resolved_worker_head, "
            "t.review_head_override, t.resolved_review_head, t.review, t.extensions, blocking.body, report.body "
            "FROM tasks t LEFT JOIN sprints s ON s.ref = t.sprint_ref "
            "LEFT JOIN LATERAL (SELECT c.body, c.created_at FROM task_comments c WHERE t.state = 'blocked' "
            "AND c.task_ref = t.task_ref AND c.marker = ANY(%s::text[]) "
            "AND (t.date_moved IS NULL OR c.created_at >= t.date_moved) "
            # A known moment orders ascending on the first two keys; an unknown one ties there and
            # falls through to the descending pair.
            "ORDER BY CASE WHEN t.date_moved IS NULL THEN NULL ELSE c.created_at END, "
            "CASE WHEN t.date_moved IS NULL THEN NULL ELSE c.comment_id END, "
            "c.created_at DESC, c.comment_id DESC LIMIT 1) blocking ON true "
            "LEFT JOIN LATERAL (SELECT r.body FROM task_comments r WHERE r.task_ref = t.task_ref "
            "AND r.marker = %s AND r.created_at <= blocking.created_at "
            "ORDER BY r.created_at DESC, r.comment_id DESC LIMIT 1) report ON true "
            "WHERE t.task_type IS NOT NULL "
            "AND ((t.state <> 'done' AND NOT t.archived) "
            "OR (t.state = 'done' AND (t.date_moved >= %s OR s.status = 'open'))) "
            "AND (%s::text IS NULL OR t.project_id = %s) "
            "AND (%s::text IS NULL OR t.sprint_ref = %s) "
            "AND (NOT %s::boolean OR t.sprint_ref IS NULL) "
            "ORDER BY t.task_ref",
            (list(blocking_markers), report_marker, done_since, project, project, sprint, sprint, no_sprint),
        )
        names = (
            "ref",
            "title",
            "state",
            "type",
            "project",
            "sprint",
            "moved",
            "head_override",
            "worker_head",
            "review_head_override",
            "review_head",
            "review",
            "extensions",
            "blocking_comment",
            "worker_report",
        )
        return [dict(zip(names, values, strict=True)) for values in rows]

    def open_sprint_refs(self) -> list[str]:
        """The references of the open sprints, newest first."""
        return [
            str(ref)
            for (ref,) in self._query(
                "SELECT ref FROM sprints WHERE status = 'open' ORDER BY sprint_number DESC NULLS LAST, ref"
            )
        ]

    # --- board shape -----------------------------------------------------------------

    def _rpc_getProjectByName(self, *, name: str) -> dict[str, Any] | None:
        if name == BOARD_NAME:
            return {"id": BOARD_ID, "name": BOARD_NAME}
        if name == SPRINT_BOARD_NAME:
            return {"id": SPRINT_BOARD_ID, "name": SPRINT_BOARD_NAME}
        return None

    def _rpc_createProject(self, *, name: str) -> Any:
        return SPRINT_BOARD_ID if name == SPRINT_BOARD_NAME else False

    def _rpc_getColumns(self, *, project_id: int) -> list[dict[str, Any]]:
        if int(project_id) == SPRINT_BOARD_ID:
            return [{"id": 1, "title": "Sprints"}]
        return [{"id": identifier, "title": title} for identifier, title in BOARD_COLUMNS]

    def _lane_names(self) -> list[str]:
        """The lane table as this thread sees it: the committed one plus its transaction's own."""
        committed = self._lanes
        if committed is None:
            named = {
                row[0]
                for row in self._query(
                    f"SELECT DISTINCT extensions->'{EXTENSION_BAG}'->>'swimlane' FROM tasks "
                    f"WHERE extensions->'{EXTENSION_BAG}'->>'swimlane' IS NOT NULL"
                )
            }
            named |= {row[0] for row in self._query("SELECT product_id FROM products")}
            with self._lanes_lock:
                if self._lanes is None:
                    self._lanes = sorted(named)
                committed = self._lanes
        added = self._local.lanes_added if self._depth else None
        # Without additions of its own, the thread gets the shared table itself.
        return sorted({*committed, *added}) if added else committed

    def _add_lane(self, name: str) -> None:
        """A lane from now on: this thread's transaction's until it commits, else everyone's."""
        if self._depth:
            if self._local.lanes_added is None:
                self._local.lanes_added = []
            self._local.lanes_added.append(name)
        else:
            self._add_shared_lane(name)

    def _add_shared_lane(self, name: str) -> None:
        with self._lanes_lock:
            # Not loaded yet: the next load reads the committed rows, which name it already.
            if self._lanes is not None and name not in self._lanes:
                self._lanes = sorted([*self._lanes, name])

    def _rpc_getActiveSwimlanes(self, *, project_id: int) -> list[dict[str, Any]]:
        return [
            {"id": index, "name": name, "position": index}
            for index, name in enumerate(self._lane_names(), start=1)
        ]

    def _rpc_addSwimlane(self, *, project_id: int, name: str) -> Any:
        lanes = self._lane_names()
        if name in lanes:
            return False  # A duplicate name answers false, not the existing id.
        self._add_lane(name)
        return sorted([*lanes, name]).index(name) + 1

    def _lane_added(self, name: str) -> None:
        """A product this transaction created is a lane from now on."""
        if name not in self._lane_names():
            self._add_lane(name)

    def _lane_id(self, name: str | None) -> int:
        if not name:
            return 0
        lanes = self._lane_names()
        return lanes.index(name) + 1 if name in lanes else 0

    def _lane_name(self, identifier: Any) -> str | None:
        lanes = self._lane_names()
        try:
            index = int(identifier)
        except (TypeError, ValueError):
            return None
        return lanes[index - 1] if 1 <= index <= len(lanes) else None

    # --- cards -----------------------------------------------------------------------

    _CARD_COLUMNS = (
        "task_ref, board_key, title, description, state, archived, position, "
        "extensions, created_at, updated_at, date_moved"
    )

    def _row(self, values: tuple[Any, ...]) -> dict[str, Any]:
        (
            ref,
            board_key,
            title,
            description,
            state,
            archived,
            position,
            extensions,
            created,
            updated,
            moved,
        ) = values
        bag = json_document(extensions)
        lane = (bag.get(EXTENSION_BAG) or {}).get("swimlane")
        transport_key = card_transport_key(board_key)
        if transport_key is None:
            raise SqlCardError(f"card {ref} carries malformed transport key {board_key!r}")
        return board_row(
            id=transport_key,
            reference=ref,
            title=_text(title),
            description=_text(description),
            column_id=_state_column(ref, state),
            position=position,
            swimlane_id=self._lane_id(lane),
            created=created,
            updated=updated,
            moved=moved,
            is_active=0 if archived else 1,
        )

    def _rows(self, where: str = "", params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        clause = f" WHERE {where}" if where else ""
        rows = [
            self._row(values)
            for values in self._query(
                f"SELECT {self._CARD_COLUMNS} FROM tasks{clause} ORDER BY task_ref", params
            )
        ]
        seen: dict[int, str] = {}
        for row in rows:
            previous = seen.get(row["id"])
            if previous is not None:
                raise SqlCardError(
                    f"two cards carry transport key {row['id']}: {previous} and {row['reference']}"
                )
            seen[row["id"]] = row["reference"]
        return rows

    def _rpc_getAllTasks(self, *, project_id: int, status_id: int = 1) -> list[dict[str, Any]]:
        """Every row of the board: cards, Products and Issues, which `ProductIssueStore` reads through here.

        An archived Product and a closed Issue are inactive, as an archived card is.
        """
        if int(project_id) == SPRINT_BOARD_ID:
            return self.sprints.rows() if status_id == 1 else []
        if status_id not in {0, 1}:
            return []
        rows = self._rows("archived = %s", (status_id == 0,))
        active = status_id == 1
        rows += [row for row in self.records.rows() if bool(row["is_active"]) is active]
        return rows

    def _rpc_getTaskByReference(self, *, project_id: int, reference: str) -> dict[str, Any] | None:
        if int(project_id) == SPRINT_BOARD_ID:
            return self.sprints.row_by_reference(reference)
        if self.records.kind_of_reference(reference) is not None:
            return self.records.row_by_reference(reference)
        rows = self._rows("task_ref = %s", (reference,))
        return rows[0] if rows else None

    def _rpc_getBoardRows(self, *, project_id: int) -> list[dict[str, Any]]:
        """One complete enumeration for checkpoint exports, including archived records."""
        if int(project_id) == SPRINT_BOARD_ID:
            return self.sprints.rows()
        return self._rows() + self.records.rows()

    def _rpc_getTaskById(self, *, project_id: int, task_id: int) -> dict[str, Any] | None:
        """An exact Card transport key, including an archived Card during recovery."""
        if int(project_id) != BOARD_ID or card_transport_key(task_id) is None:
            return None
        rows = self._rows("board_key = %s", (task_id,))
        return rows[0] if rows else None

    def _rpc_getArchivedAfterMergeTasks(self, *, project_id: int) -> list[dict[str, Any]]:
        if int(project_id) != BOARD_ID:
            return []
        # e2e is JSON text in the extension bag. Match its after_merge keys without
        # casting: a malformed record must reach the normal per-carrier error path.
        return self._rows(
            f"archived AND extensions->'{EXTENSION_BAG}'->>'e2e' LIKE %s",
            ('%"after_merge%',),
        )

    def _rpc_getSprintCards(self, *, references: list[str]) -> list[dict[str, Any]]:
        """Every card linked to one of these sprints, archived included; no Product or Issue row."""
        return self._rows("sprint_ref = ANY(%s::text[])", (references,))

    def _rpc_getCapacityReferences(self) -> list[str]:
        """Fresh references of active cards, including those another process activated.

        `TaskWriter` revalidates each peer while it holds its capacity admission lock.
        """
        from ummanu.board.task_routing import ACTIVE_STATES

        return [
            row[0]
            for row in self._query(
                "SELECT task_ref FROM tasks WHERE NOT archived AND state = ANY(%s) ORDER BY task_ref",
                (list(ACTIVE_STATES),),
            )
        ]

    def _rpc_lockOwnershipReference(self, *, reference: str, observer: bool = False) -> bool:
        """Fence state and claim updates in the caller's cleanup or launch transaction.

        NO KEY UPDATE still permits a head's comment foreign-key check. Acquire this before
        cleanup.lock, so a contended SQL row never holds the flock.
        """
        table, key = ("sprints", "ref") if observer else ("tasks", "task_ref")
        return bool(self._query(f"SELECT {key} FROM {table} WHERE {key}=%s FOR NO KEY UPDATE", (reference,)))

    def _rpc_getNextTaskReference(self, *, project: str) -> str:
        # The numeric high-water mark, archives included. The literal prefix is the membership test: a
        # punctuation range is unsafe under locale-dependent collations. The caller holds the
        # allocation lock and checks the live key.
        prefix = project + "-"
        rows = self._query(
            "SELECT coalesce(max(substring(task_ref FROM %s)::numeric), 0) FROM tasks "
            "WHERE starts_with(task_ref, %s) AND substring(task_ref FROM %s) ~ '^[0-9]+$'",
            (len(prefix) + 1, prefix, len(prefix) + 1),
        )
        return prefix + str(int(rows[0][0]) + 1)

    def _ref_of(self, task_id: Any) -> str:
        key = card_transport_key(task_id)
        if key is None:
            raise SqlCardError(f"no Card transport key is {task_id!r}")
        rows = self._query("SELECT task_ref FROM tasks WHERE board_key = %s", (key,))
        if not rows:
            raise SqlCardError(f"no card carries transport key {key}")
        if len(rows) > 1:
            raise SqlCardError(f"two cards carry transport key {key}")
        return rows[0][0]

    @staticmethod
    def _card_keys(task_ids: list[Any]) -> list[int]:
        keys = []
        for task_id in task_ids:
            key = card_transport_key(task_id)
            if key is None:
                raise SqlCardError(f"no Card transport key is {task_id!r}")
            keys.append(key)
        return keys

    @staticmethod
    def _missing_card(keys: list[int], found: dict[int, Any]) -> None:
        for key in keys:
            if key not in found:
                raise SqlCardError(f"no card carries transport key {key}")

    def _rpc_createTask(
        self,
        *,
        project_id: int,
        title: str,
        description: str = "",
        column_id: int = 1,
        swimlane_id: int = 0,
        reference: str = "",
    ) -> Any:
        if int(project_id) == SPRINT_BOARD_ID:
            return self.sprints.create(title=title, description=description, reference=reference)
        if not reference:
            raise SqlCardError("the board store identifies a card by its reference (§9)")
        if self.records.kind_of_reference(reference) is not None:
            return self.records.create(title=title, description=description, reference=reference)
        number = _task_number_of(reference)
        state = _column_state(column_id)
        lane = self._lane_name(swimlane_id)
        extensions: dict[str, Any] = {EXTENSION_BAG: {"swimlane": lane}} if lane else {}
        now = _now()
        rows = self._query(
            "INSERT INTO tasks (task_ref, task_number, title, description, state, archived, "
            "position, extensions, created_at, updated_at, date_moved) "
            "VALUES (%s, %s, %s, %s, %s, false, %s, %s::jsonb, %s, %s, %s) RETURNING board_key",
            (
                reference,
                number,
                title,
                description or "",
                state,
                self._next_position(state),
                json.dumps(extensions),
                now,
                now,
                now,
            ),
        )
        self._commit_unless_nested()
        return int(rows[0][0])

    def _next_position(self, state: str) -> int:
        rows = self._query("SELECT coalesce(max(position), 0) + 1 FROM tasks WHERE state = %s", (state,))
        return int(rows[0][0])

    def _rpc_updateTask(self, *, id: int, **fields: Any) -> bool:
        kind = record_key_kind(id)
        if kind == "sprint":
            result = self.sprints.update(int(id), fields)
            self._commit_unless_nested()
            return result
        if kind is not None:
            result = self.records.update(int(id), fields)
            self._commit_unless_nested()
            return result
        ref = self._ref_of(id)
        assignments = []
        params: list[Any] = []
        for name in ("reference", "title", "description"):
            if name in fields:
                assignments.append(f"{'task_ref' if name == 'reference' else name} = %s")
                params.append(fields[name])
        if not assignments:
            return True
        if "reference" in fields:
            assignments.append("task_number = %s")
            params.append(_task_number_of(str(fields["reference"])))
        assignments.append("updated_at = %s")
        params.append(_now())
        params.append(ref)
        self._execute(f"UPDATE tasks SET {', '.join(assignments)} WHERE task_ref = %s", tuple(params))
        self._commit_unless_nested()
        return True

    def _rpc_moveTaskPosition(
        self, *, project_id: int, task_id: int, column_id: int, position: int, swimlane_id: int = 0
    ) -> bool:
        if record_key_kind(task_id) is not None:
            raise SqlCardError("a Sprint, Product or Issue has no Pipeline card column to move to")
        state = _column_state(column_id)
        ref = self._ref_of(task_id)
        lane = self._lane_name(swimlane_id)
        self._execute(
            "UPDATE tasks SET state = %s, position = %s, updated_at = %s, date_moved = %s, "
            "extensions = CASE WHEN %s::text IS NULL THEN extensions "
            f"ELSE jsonb_set(coalesce(extensions, '{{}}'::jsonb), '{{{EXTENSION_BAG},swimlane}}', "
            "to_jsonb(%s::text), true) END "
            "WHERE task_ref = %s",
            (state, max(1, int(position)), _now(), _now(), lane, lane, ref),
        )
        self._commit_unless_nested()
        return True

    def _rpc_closeTask(self, *, task_id: int) -> bool:
        kind = record_key_kind(task_id)
        if kind == "sprint":
            # Sprint terminal state is a typed column, not archive state.
            return True
        if kind is not None:
            result = self.records.close(int(task_id))
            self._commit_unless_nested()
            return result
        ref = self._ref_of(task_id)
        self._execute("UPDATE tasks SET archived = true, updated_at = %s WHERE task_ref = %s", (_now(), ref))
        self._commit_unless_nested()
        return True

    # --- metadata --------------------------------------------------------------------

    def _rpc_getTaskMetadata(self, *, task_id: int) -> dict[str, str]:
        return self._metadata_of([task_id])[_batch_key(task_id)]

    # --- the sprint e2e run budget ----------------------------------------------------

    def _rpc_getSprintE2eBudget(self, *, sprint_ref: str) -> dict[str, Any] | None:
        return self.sprints.e2e_budget(sprint_ref)

    def _rpc_chargeSprintE2e(
        self, *, sprint_ref: str, task_ref: str, dispatch_id: str, at: str
    ) -> dict[str, Any]:
        return self.sprints.charge_e2e(sprint_ref, task_ref=task_ref, dispatch_id=dispatch_id, at=at)

    # --- comments --------------------------------------------------------------------

    def _rpc_getAllComments(self, *, task_id: int) -> list[dict[str, Any]]:
        return self._comments_of([task_id])[_batch_key(task_id)]

    def _card_comments(self, task_ids: list[Any]) -> dict[int, list[dict[str, Any]]]:
        """Card comments for every transport key, in one read after the key resolution."""
        keys = self._card_keys(task_ids)
        refs = {
            int(key): str(ref)
            for key, ref in self._query(
                "SELECT board_key, task_ref FROM tasks WHERE board_key = ANY(%s::bigint[])", (keys,)
            )
        }
        self._missing_card(keys, refs)
        comments = _grouped(
            self._query(
                "SELECT task_ref, comment_id, body, created_at FROM task_comments "
                "WHERE task_ref = ANY(%s::text[]) ORDER BY task_ref, created_at, comment_id",
                ([refs[key] for key in keys],),
            )
        )
        return {
            key: [
                comment_row(identifier, body, created)
                for identifier, body, created in comments.get(refs[key], [])
            ]
            for key in keys
        }

    @staticmethod
    def _comment_moment(owner: Any, created_at: Any) -> datetime:
        """When a comment was written: the recorded time a restore passes, else now."""
        written = _timestamp(created_at) if created_at else _now()
        if written is None:
            raise SqlCardError(f"a comment on {owner} names created_at {created_at!r}, which is not a time")
        return written

    def _rpc_createComment(
        self, *, task_id: int, content: str, user_id: int = 0, created_at: Any = None
    ) -> Any:
        kind = record_key_kind(task_id)
        if kind == "sprint":
            comment_id = self.sprints.create_comment(int(task_id), content, created_at=created_at)
            self._commit_unless_nested()
            return comment_id
        if kind is not None:
            comment_id = self.records.create_comment(
                int(task_id), content, created_at=self._comment_moment(task_id, created_at)
            )
            self._commit_unless_nested()
            return comment_id
        ref = self._ref_of(task_id)
        written = self._comment_moment(ref, created_at)
        marker = comment_marker(content)
        rows = self._query(
            "INSERT INTO task_comments (task_ref, marker, body, created_at) "
            "VALUES (%s, %s, %s, %s) RETURNING comment_id",
            (ref, marker, content, written),
        )
        self._commit_unless_nested()
        return int(rows[0][0])

    def _rpc_removeTask(self, *, task_id: int) -> bool:
        """Drop a Sprint row; the store removes nothing else (a card is closed, not removed)."""
        kind = record_key_kind(task_id) or ("card" if card_transport_key(task_id) is not None else None)
        if kind != "sprint":
            named = f"{kind} key {task_id!r}" if kind else f"{task_id!r}, which is no transport key"
            raise SqlCardError(f"removeTask removes only a Sprint, not {named}")
        result = self.sprints.remove(int(task_id))
        self._commit_unless_nested()
        return result


__all__ = ["BOARD_COLUMNS", "BOARD_ID", "BOARD_NAME", "SqlCardClient"]
