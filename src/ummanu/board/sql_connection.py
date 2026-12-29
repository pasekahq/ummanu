"""One board-store connection per thread: the driver's refusals, the bounded pool, deadlines and transactions.

`docs/BOARD_STORE.md` §5.6 states the pool's contract and §7.1 the transaction's.
"""

from __future__ import annotations

import contextlib
import select
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

from ummanu.board import schema_gate
from ummanu.dispatch.ownership import LockWaitExpired, board_transaction
from ummanu.kernel.errors import TaskError

#: The most connections one client holds open at once (§5.6). The web serves each request on its own
#: thread; the dispatcher and a CLI process use one.
POOL_SIZE = 4

#: How long a call waits for a free connection before it fails as `backend_unavailable`.
POOL_WAIT_SECONDS = 10.0


class SqlCardError(TaskError):
    """The store cannot answer this board question without guessing.

    A `TaskError`, which every command renders as a named refusal; any other exception would reach the
    CLI as a traceback.
    """

    def __init__(self, message: str) -> None:
        super().__init__("backend_error", message, 1)


class CardSchemaOwed(schema_gate.SchemaOwed, TaskError):
    """The store owes migrations this build's code reads through (`board.schema_gate`).

    Raised when a connection opens, before any statement that depends on the schema.
    """

    def __init__(self, assessment: schema_gate.SchemaAssessment) -> None:
        self.assessment = assessment
        TaskError.__init__(self, schema_gate.SCHEMA_OWED, assessment.describe(), 1)


def _driver_error(action: str, exc: BaseException) -> TaskError:
    """One driver failure, in the refusal vocabulary the CLI prints.

    A missing driver and a server that will not accept or keep a connection are `backend_unavailable`,
    which callers read as "the effect may or may not have landed"; everything else is `backend_error`.
    PostgreSQL's own text is safe to pass on: psycopg's diagnostics hold no connection string.
    """
    if isinstance(exc, ModuleNotFoundError):
        return TaskError("backend_unavailable", f"the board store driver is not installed: {exc}", 1)
    import psycopg

    if isinstance(exc, psycopg.OperationalError):
        return TaskError(
            "backend_unavailable", f"the board store is unreachable while it must {action}: {exc}", 1
        )
    return TaskError("backend_error", f"the board store refused to {action}: {exc}", 1)


@contextlib.contextmanager
def _translated(action: str) -> Iterator[None]:
    """`_driver_error`, applied to everything the driver raises inside the block."""
    try:
        import psycopg
    except ModuleNotFoundError as exc:
        raise _driver_error(action, exc) from None
    try:
        yield
    except psycopg.Error as exc:
        raise _driver_error(action, exc) from None


def _unusable(connection: Any) -> bool:
    """psycopg's own verdict that a connection can carry no further statement.

    Compared with `True` so a stand-in without the attributes reads as alive.
    """
    return getattr(connection, "closed", False) is True or getattr(connection, "broken", False) is True


def _hung_up(connection: Any) -> bool:
    """Whether the server ended an idle connection, which psycopg learns only from a failed statement.

    An idle connection has nothing to read, so a readable socket is a dead one. A stand-in without
    `fileno` reads as alive.
    """
    fileno = getattr(connection, "fileno", None)
    if fileno is None:
        return False
    try:
        poller = select.poll()
        poller.register(fileno(), select.POLLIN | select.POLLERR | select.POLLHUP)
        return bool(poller.poll(0))
    except Exception:  # noqa: BLE001 - a socket that cannot be asked cannot be trusted either.
        return True


def _transaction_state(connection: Any) -> str | None:
    """psycopg's local name for where the connection's transaction stands, or None for a stand-in."""
    return getattr(getattr(getattr(connection, "info", None), "transaction_status", None), "name", None)


class _ThreadState(threading.local):
    """What one thread holds of a client: connection, open sessions, transaction, uncommitted staging."""

    connection: Any = None
    sessions = 0
    depth = 0
    #: Staged creates by kind ("records", "sprints"), or None outside a transaction.
    staged: dict[str, dict[int, dict[str, Any]]] | None = None
    #: Lanes this thread's open transaction added, merged into the shared table on commit.
    lanes_added: list[str] | None = None
    #: What to run once this thread's open transaction has committed, or None outside one.
    on_commit: list[Callable[[], None]] | None = None
    #: A caller's deadline (`within`): seconds left of it, and the refusal raised once none is left.
    remaining: Callable[[], float] | None = None
    refuse: Callable[[str], BaseException] | None = None


class SqlConnectionMixin:
    """The pool, session and transaction half of `SqlCardClient`, whose `__init__` creates its state."""

    @property
    def _depth(self) -> int:
        """This thread's `transaction()` nesting; another thread's transaction is not this one's."""
        return self._local.depth

    @_depth.setter
    def _depth(self, value: int) -> None:
        self._local.depth = value

    @property
    def _connection(self) -> Any:
        """The connection this thread has pinned, or None."""
        return self._local.connection

    def _staged(self, kind: str) -> dict[int, dict[str, Any]]:
        """This thread's staged Product/Issue (`"records"`) or Sprint (`"sprints"`) creates (§5.6).

        No other thread reads them. The end of a transaction drops them, and a commit refuses while any
        is unfinished. Outside a transaction a create stays staged until the thread's own
        `saveTaskMetadata` inserts it.
        """
        local = self._local
        if local.staged is None:
            local.staged = {"records": {}, "sprints": {}}
        return local.staged[kind]

    @property
    def connection(self) -> Any:
        """This thread's pinned connection, replaced first when it is dead and no transaction holds it (§5.6).

        Inside `transaction()` a dead connection is kept, so the statement and its transaction fail: a
        reconnect would run the rest on a connection that never saw the first half. Outside every
        session it is the connection this thread would use next, borrowed and returned at once.
        """
        local = self._local
        if not local.sessions:
            with self._session():
                return self.connection
        if local.connection is not None and not local.depth and _unusable(local.connection):
            self._discard()
        if local.connection is None:
            local.connection = self._borrow()
        return local.connection

    def close(self) -> None:
        """Close the idle connections and this thread's own; one in use elsewhere returns first."""
        with self._pool:
            closing, self._idle = self._idle, []
            pinned, self._local.connection = self._local.connection, None
            if pinned is not None:
                closing.append(pinned)
            self._open -= len(closing)
            self._pool.notify_all()
        for connection in closing:
            with _translated("close its connection"):
                connection.close()

    def _borrow(self) -> Any:
        """An idle live connection, a new one while fewer than `pool_size` are open, or a wait.

        A dead idle connection is closed, never handed out. The wait is bounded by `pool_wait_seconds`
        and fails as `backend_unavailable`.
        """
        left = self._left("borrowing a board store connection")
        deadline = time.monotonic() + (
            self.pool_wait_seconds if left is None else min(self.pool_wait_seconds, left)
        )
        with self._pool:
            while True:
                while self._idle:
                    candidate = self._idle.pop()
                    if not (_unusable(candidate) or _hung_up(candidate)):
                        return candidate
                    self._open -= 1
                    with contextlib.suppress(Exception):
                        candidate.close()
                if self._open < self.pool_size:
                    self._open += 1
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._left("borrowing a board store connection")
                    raise TaskError(
                        "backend_unavailable",
                        f"all {self.pool_size} board store connections of this process stayed in use "
                        f"for {self.pool_wait_seconds:g} s",
                        1,
                    )
                self._pool.wait(remaining)
        try:
            connection = self._open_connection()
            self._admit(connection)
            return connection
        except BaseException:
            self._give_back(None)
            raise

    def _open_connection(self) -> Any:
        """A new driver connection whose every exchange waits only within this thread's deadline.

        With a deadline, each attempt the driver would make (`conninfo_attempts`) is made in turn with
        what is left as its `connect_timeout`: whole seconds and at least 2, as libpq counts them, so
        none starts with less than 2 s left.
        """
        import psycopg

        if self._local.remaining is None:
            with _translated("open a connection"):
                connection = psycopg.connect(self.credentials.conninfo(), autocommit=False)
        else:
            from psycopg.conninfo import conninfo_attempts, conninfo_to_dict, make_conninfo

            with _translated("resolve the board store address"):
                attempts = conninfo_attempts(conninfo_to_dict(self.credentials.conninfo()))
            failures: list[BaseException] = []
            connection = None
            for attempt in attempts:
                left = self._left("opening a board store connection")
                if left is None or left < 2:
                    self._left_refuse("opening a board store connection")
                try:
                    connection = psycopg.connect(
                        make_conninfo("", **attempt), autocommit=False, connect_timeout=int(left)
                    )
                    break
                except psycopg.Error as exc:
                    failures.append(exc)
            if connection is None:
                with _translated("open a connection"):
                    raise failures[-1] if failures else psycopg.OperationalError("no board store address")
        self._bound_waits(connection)
        return connection

    def _bound_waits(self, connection: Any) -> None:
        """Make the driver's own wait, behind every exchange, honour the using thread's deadline.

        When the deadline is spent before or during an exchange its outcome is unknown, a COMMIT's
        included: the connection is closed, never reused, and the caller's refusal raised.
        """
        native = getattr(connection, "wait", None)
        if not callable(native):
            return
        local = self._local
        refusal = self._refusal

        def wait(gen: Any, interval: float = 0.1, timeout: float | None = None) -> Any:
            remaining = local.remaining
            if remaining is None:
                return native(gen, interval, timeout)
            left = remaining()
            if left > 0:
                try:
                    return native(gen, interval, left if timeout is None else min(timeout, left))
                except Exception as exc:
                    import psycopg

                    if not isinstance(exc, getattr(psycopg.errors, "_WaitTimeout", ())):
                        raise
            with contextlib.suppress(Exception):
                connection.pgconn.finish()
            raise refusal("a board store exchange (its connection was closed; its outcome is unknown)")

        connection.wait = wait

    def _refusal(self, what: str) -> BaseException:
        """The refusal raised once this thread's deadline is spent, marked as such."""
        refuse = self._local.refuse
        error = (
            refuse(what)
            if refuse is not None
            else TaskError("backend_unavailable", f"the caller's deadline passed before {what}", 1)
        )
        error.deadline_refusal = True  # type: ignore[attr-defined]
        return error

    def _left_refuse(self, what: str) -> None:
        raise self._refusal(what)

    def _admit(self, connection: Any) -> None:
        """The schema gate, once per new connection.

        A refused connection is closed, not pooled, so the next borrow reads again. The read's
        transaction is ended here, so an admitted connection enters the pool idle.
        """
        try:
            with _translated("read its schema revision"):
                if self._local.remaining is not None:
                    with connection.cursor() as cursor:
                        self._bound(cursor, "reading the board store schema revision")
                schema_gate.require(connection, CardSchemaOwed)
                if _transaction_state(connection) not in (None, "IDLE"):
                    connection.rollback()
        except BaseException:
            with contextlib.suppress(Exception):
                connection.close()
            raise

    def _give_back(self, connection: Any) -> None:
        """Return a live connection to the pool, or with None free the slot of a dead one."""
        with self._pool:
            if connection is None:
                self._open -= 1
            else:
                self._idle.append(connection)
            self._pool.notify()

    def _discard(self) -> None:
        """Drop this thread's pinned connection, so the next statement borrows another."""
        connection, self._local.connection = self._local.connection, None
        if connection is not None:
            with contextlib.suppress(Exception):
                connection.close()
            self._give_back(None)

    @contextlib.contextmanager
    def within(
        self, remaining: Callable[[], float], refuse: Callable[[str], BaseException] | None = None
    ) -> Iterator[None]:
        """Bound every wait this thread's calls make by what is left of one caller's deadline.

        That covers the pool wait, a new connection and its schema gate, the turn of `transaction()` and
        every statement, whose `LOCAL` timeouts are set again before each one. Once nothing is left
        `refuse(what)` is raised, or `backend_unavailable` without one. The bound ends with the block, so
        pooled connections and other callers keep their own policy.
        """
        local = self._local
        outer = local.remaining, local.refuse
        local.remaining, local.refuse = remaining, refuse
        try:
            yield
        finally:
            local.remaining, local.refuse = outer

    def _left(self, what: str) -> float | None:
        """What is left of this thread's deadline (None without one); a refusal once none is."""
        remaining = self._local.remaining
        if remaining is None:
            return None
        left = remaining()
        if left <= 0:
            raise self._refusal(what)
        return left

    def _bound(self, cursor: Any, what: str) -> None:
        """Cut the next statement's own and lock waits to what is left (inside its transaction)."""
        left = self._left(what)
        if left is not None:
            bound = f"{max(1, int(left * 1000))}ms"
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true)",
                (bound, bound),
            )

    @contextlib.contextmanager
    def _session(self) -> Iterator[None]:
        """Pin one pooled connection to this thread for the block, borrowed on first use; re-entrant.

        The outermost exit commits what is open, or rolls it back when the block failed or a statement
        left it aborted, and returns the connection or discards a dead one: an idle pooled connection
        never holds a transaction.
        """
        local = self._local
        local.sessions += 1
        failed = True
        try:
            yield
            failed = False
        finally:
            local.sessions -= 1
            if not local.sessions:
                self._unpin(failed=failed)

    def _unpin(self, *, failed: bool) -> None:
        connection, self._local.connection = self._local.connection, None
        if connection is None:
            return
        state = _transaction_state(connection)
        committing = False
        try:
            if state == "INERROR":
                # A session-level advisory lock may have outlived its own unlock: that statement fails
                # too in an aborted transaction.
                connection.rollback()
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_unlock_all()")
                connection.rollback()
            elif state == "INTRANS" and failed:
                connection.rollback()
            elif state == "INTRANS":
                committing = True
                connection.commit()
        except Exception as exc:  # a connection that cannot end its work is not reused
            self._local.connection = connection
            self._discard()
            if committing:
                if getattr(exc, "deadline_refusal", False):
                    raise  # the deadline ended the COMMIT: its outcome is unknown, not refused
                raise _driver_error("commit", exc) from None
            return
        if _unusable(connection):
            self._local.connection = connection
            self._discard()
        else:
            self._give_back(connection)

    @contextlib.contextmanager
    def _statement(self, action: str) -> Iterator[None]:
        """`_translated`, plus: a statement outside a transaction discards the connection it left dead.

        This call still fails as `backend_unavailable`; the next one reconnects.
        """
        try:
            with _translated(action):
                yield
        except TaskError:
            if not self._depth and self._connection is not None and _unusable(self._connection):
                self._discard()
            raise

    @contextlib.contextmanager
    def read_snapshot(self) -> Iterator[None]:
        """Pin all checkpoint rows, metadata, comments and audit to one read-only cut."""
        if self._depth:
            raise SqlCardError("a read snapshot must start outside a mutation transaction")
        with self.transaction():
            # The first statement of its transaction: nothing, not even a bound, may precede it.
            self._execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY", bounded=False)
            yield

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        """One transaction on this thread's pinned connection; other threads' ones wait their turn.

        The connection is borrowed before the turn is awaited, so the thread holding the turn never
        waits for the pool.
        """
        with self._session():
            if not self._depth:
                self.connection  # noqa: B018 - borrowed here, before the lock.
            left = self._left("the board store transaction's turn")
            if left is None:
                self._transaction_lock.acquire()
            elif not self._transaction_lock.acquire(timeout=left):
                self._left("the board store transaction's turn")
                self._left_refuse("the board store transaction's turn")
            try:
                with self._transaction():
                    yield
            except LockWaitExpired as exc:
                if self._depth:
                    raise  # the outermost transaction rolls back and answers.
                raise TaskError("backend_unavailable", str(exc), 1) from None
            finally:
                self._transaction_lock.release()

    def after_commit(self, work: Callable[[], None]) -> None:
        """Run `work` once this thread's open transaction has committed, at once without one.

        A rollback drops it.
        """
        if self._local.on_commit is None:
            work()
        else:
            self._local.on_commit.append(work)

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[None]:
        """One transaction per protocol mutation (§7.1), re-entrant for nested effects.

        The writer opens it around the request claim, the effect and the event, so a failure anywhere
        rolls all of them back.
        """
        if self._depth:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        # Checked before the depth is raised: a transaction may start on a new connection, never
        # continue on one (§5.6).
        if self._connection is not None and _unusable(self._connection):
            self._discard()
        self._depth = 1
        # Ends before the after-commit work, whose waits can no longer roll anything back.
        marked = contextlib.ExitStack()
        marked.enter_context(board_transaction())
        self._local.on_commit = []
        suspect = False
        try:
            yield
        except BaseException as failure:
            # A rollback that itself fails must not hide what it was rolling back: the original failure
            # stays the cause. The server ends the transaction of a connection a deadline closed.
            try:
                if not _unusable(self.connection):
                    self.connection.rollback()
            except Exception as exc:  # noqa: BLE001 - every driver failure becomes one refusal.
                suspect = True
                if getattr(exc, "deadline_refusal", False) or getattr(failure, "deadline_refusal", False):
                    raise failure from None
                raise _driver_error("roll back", exc) from failure
            finally:
                # The staged creates and the virtual lane table derive from rows just rolled back.
                self._local.staged = self._local.lanes_added = None
                self._lanes = None
            raise
        else:
            if self.records.staged or self.sprints.staged:
                pending = ", ".join(
                    sorted(
                        [row["reference"] for row in self.records.staged.values()]
                        + [row["reference"] for row in self.sprints.staged.values()]
                    )
                )
                self._local.staged = self._local.lanes_added = None
                self._lanes = None
                self.connection.rollback()
                raise SqlCardError(
                    f"a Product/Issue create was never finished and cannot commit: {pending}. "
                    "The row's own table needs the values `saveTaskMetadata` carries (§3.2)"
                )
            with _translated("commit"):
                self.connection.commit()
            # Committed: this transaction's lanes are everyone's now.
            for name in self._local.lanes_added or ():
                self._add_shared_lane(name)
        finally:
            self._depth = 0
            marked.close()
            committed_work, self._local.on_commit = self._local.on_commit, None
            self._local.staged = self._local.lanes_added = None
            # Nothing may reuse a connection that died or whose rollback failed (§5.6).
            if self._connection is not None and (suspect or _unusable(self._connection)):
                self._discard()
        for work in committed_work:
            work()

    def _commit_unless_nested(self) -> None:
        if not self._depth:
            with self._session(), self._statement("commit"):
                self.connection.commit()

    def _query(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with self._session(), self._statement("answer a read"), self.connection.cursor() as cursor:
            self._bound(cursor, "a board store read")
            cursor.execute(sql, params)
            return cursor.fetchall()

    def _execute(self, sql: str, params: tuple[Any, ...] = (), *, bounded: bool = True) -> int:
        with self._session(), self._statement("apply a write"), self.connection.cursor() as cursor:
            if bounded:
                self._bound(cursor, "a board store write")
            cursor.execute(sql, params)
            return cursor.rowcount
