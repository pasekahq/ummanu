"""Applying the board store's Alembic migrations (docs/BOARD_STORE.md §7.4).

`apply` runs them under an advisory lock held on the migrating session, so racing upgrades serialize.
The connection comes only from ``board-store.env``, through `board_store.resolve` and its export
exclusion check. A release passes its target commit's script directory and an ``admit`` hook
(`board.release_migrations`).

``sqlalchemy`` and ``alembic`` are imported inside functions, because the upgrade that installs them
starts on a venv without them.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ummanu.board import store as board_store
from ummanu.board.store import BoardStoreError

#: Alembic's script directory, shipped inside the package.
SCRIPT_LOCATION = Path(__file__).resolve().parent / "migrations"

#: Schema gates compare the packaged head without importing Alembic.
EXPECTED_SCHEMA_REVISION = "0042_po_question_waiting"

#: An arbitrary key that must never change: every runner of every checkout contends on this lock.
ADVISORY_LOCK_KEY = 0x2C5B1F4A6E9D0713


class MigrationFailed(BoardStoreError):
    """One revision failed and rolled back; the store stays at the last revision in `applied`, if any.

    `cause` is the first line of the server's error, which is also the ``__cause__``.
    """

    def __init__(
        self, revision: str, applied: tuple[str, ...], cause: BaseException, owed: tuple[str, ...] = ()
    ) -> None:
        self.revision = revision
        self.applied = applied
        self.owed = owed
        self.cause = _first_line(cause)
        super().__init__(
            f"the board store did not accept the migration run: revision {revision} failed: {self.cause}"
        )


class MigrationRefused(BoardStoreError):
    """An ``admit`` hook refused a pending revision; nothing was applied."""

    def __init__(self, revision: str, reason: str, message: str, owed: tuple[str, ...] = ()) -> None:
        self.revision = revision
        self.reason = reason
        self.owed = owed
        super().__init__(message)


class SchemaAhead(BoardStoreError):
    """The store's revision is outside this release's lineage: a later release migrated it, nothing is owed."""

    def __init__(self, revision: str, head: str) -> None:
        self.revision = revision
        super().__init__(
            f"the board store is at schema revision {revision}, which this release (head {head}) does not "
            "contain: a later release migrated it, and no migration was applied"
        )


def _first_line(exc: BaseException) -> str:
    """The first line of an exception's text: psycopg appends context lines after it."""
    text = str(getattr(exc, "orig", None) or exc).strip()
    return (text.splitlines() or [type(exc).__name__])[0]


def sqlalchemy_url(credentials: Any) -> Any:
    """A SQLAlchemy URL for one role over `psycopg`; ``URL.create`` escapes the generated password."""
    from sqlalchemy.engine import URL

    return URL.create(
        "postgresql+psycopg",
        username=credentials.user,
        password=credentials.password,
        host=credentials.host,
        port=credentials.port,
        database=credentials.dbname,
    )


def alembic_config(
    *,
    connection: Any = None,
    passwords: dict[str, str] | None = None,
    reuse_existing_roles: bool = False,
    script_location: Path | str | None = None,
) -> Any:
    """Alembic's `Config`; the connection and the two generated passwords travel in ``attributes``.

    There is no ``alembic.ini``: ``board-store.env`` stays the only place that names a connection.
    `script_location` defaults to the package's own migrations.
    """
    from alembic.config import Config

    config = Config()
    config.set_main_option("script_location", str(script_location or SCRIPT_LOCATION))
    if connection is not None:
        config.attributes["connection"] = connection
    if passwords is not None:
        config.attributes["passwords"] = dict(passwords)
    if reuse_existing_roles:
        config.attributes["reuse_existing_roles"] = True
    return config


def script_directory(script_location: Path | str | None = None) -> Any:
    from alembic.script import ScriptDirectory

    return ScriptDirectory.from_config(alembic_config(script_location=script_location))


def head_revision() -> str:
    """The revision the shipped script directory ends at."""
    head = script_directory().get_current_head()
    if head is None:
        raise BoardStoreError("the board store ships no migrations at all")
    return head


def current_revision(connection: Any) -> str | None:
    """The database's revision, or ``None`` when Alembic has never touched it."""
    from alembic.migration import MigrationContext

    return MigrationContext.configure(connection).get_current_revision()


def pending(connection: Any, script: Any = None) -> tuple[str, ...]:
    """The revisions this database still owes to `script` (the package's own by default), oldest first."""
    script = script if script is not None else script_directory()
    current = current_revision(connection)
    owed = [revision.revision for revision in script.iterate_revisions("heads", current)]
    owed.reverse()
    return tuple(owed)


def lineage(target: str | None = None) -> tuple[str, ...]:
    """Every revision from the base to `target` (the shipped head by default), in application order.

    The graph is linear: a store at one of them owes exactly the later ones.
    """
    script = script_directory()
    walked = [revision.revision for revision in script.iterate_revisions(target or head_revision(), "base")]
    walked.reverse()
    return tuple(walked)


def apply(
    connection: Any,
    *,
    passwords: dict[str, str],
    dry_run: bool = False,
    reuse_existing_roles: bool = False,
    script_location: Path | str | None = None,
    admit: Callable[[Any, tuple[str, ...]], None] | None = None,
) -> tuple[str, ...]:
    """Upgrade one owner connection to head under the session advisory lock; returns what it applied.

    Owed revisions are read under the lock, so a runner that waited applies nothing twice. A dry run
    returns them without running any. `admit(script, owed)` may refuse (`MigrationRefused`) before the
    first one runs. Each revision commits before the next; a failure raises `MigrationFailed`.
    """
    from alembic.runtime.environment import EnvironmentContext
    from alembic.script import ScriptDirectory

    locked = False
    failed = False
    try:
        connection.exec_driver_sql("SELECT pg_advisory_lock(%s)", (ADVISORY_LOCK_KEY,))
        connection.commit()
        locked = True
        config = alembic_config(
            connection=connection,
            passwords=passwords,
            reuse_existing_roles=reuse_existing_roles,
            script_location=script_location,
        )
        script = ScriptDirectory.from_config(config)
        owed = pending(connection, script)
        connection.commit()
        if dry_run or not owed:
            return owed
        if admit is not None:
            admit(script, owed)
        applied: list[str] = []
        for revision in owed:
            try:
                # `command.upgrade` one revision at a time, so a failure is known by name.
                with EnvironmentContext(
                    config,
                    script,
                    fn=lambda rev, _context, target=revision: script._upgrade_revs(target, rev),
                    destination_rev=revision,
                ):
                    script.run_env()
                connection.commit()
            except Exception as exc:
                raise MigrationFailed(revision, tuple(applied), exc, owed) from exc
            applied.append(revision)
        return owed
    except BaseException:
        failed = True
        raise
    finally:
        _end_run(connection, locked=locked, failed=failed)


def _end_run(connection: Any, *, locked: bool, failed: bool) -> None:
    """Roll back, then unlock (an aborted transaction refuses the unlock); never mask an earlier failure."""
    try:
        connection.rollback()
        if locked:
            connection.exec_driver_sql("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_KEY,))
            connection.commit()
    except Exception:
        if not failed:
            raise
        # Closing the session also ends the lock it could not release.
        with contextlib.suppress(Exception):
            connection.invalidate()


def passwords_for(config: Any) -> dict[str, str]:
    """The two generated role passwords, as the initial revision's parameters."""
    return {"app_password": config.app_password, "read_password": config.read_password}


def migrate_instance(
    instance_dir: Path | str,
    *,
    dry_run: bool = False,
    reuse_existing_roles: bool = False,
) -> tuple[str, ...]:
    """Bring one installation's configured board store to the schema this build ships.

    Returns the revisions applied, or under ``dry_run`` the ones it would apply. A store a later release
    migrated raises `SchemaAhead`. Every failure is a `BoardStoreError` with its reason, so `upgrade.py`
    can report it without importing SQLAlchemy.
    """
    config = board_store.resolve(instance_dir)
    try:
        import sqlalchemy as sa
    except ImportError as exc:
        raise BoardStoreError(
            "the board store is configured but SQLAlchemy is not installed; reinstall the "
            "product dependencies before migrating"
        ) from exc
    try:
        from alembic.script.revision import RevisionError
        from alembic.util import CommandError
    except ImportError as exc:
        raise BoardStoreError(
            "the board store is configured but Alembic is not installed; reinstall the "
            "product dependencies before migrating"
        ) from exc
    engine = sa.create_engine(sqlalchemy_url(config.for_role("owner")))
    try:
        with engine.connect() as connection:
            stored = current_revision(connection)
            connection.commit()
            if stored is not None and stored not in lineage():
                raise SchemaAhead(stored, head_revision())
            return apply(
                connection,
                passwords=passwords_for(config),
                dry_run=dry_run,
                reuse_existing_roles=reuse_existing_roles,
            )
    except (sa.exc.SQLAlchemyError, CommandError, RevisionError) as exc:
        raise BoardStoreError(f"the board store did not accept the migration run: {exc}") from exc
    finally:
        engine.dispose()


__all__ = [
    "ADVISORY_LOCK_KEY",
    "EXPECTED_SCHEMA_REVISION",
    "SCRIPT_LOCATION",
    "MigrationFailed",
    "MigrationRefused",
    "SchemaAhead",
    "alembic_config",
    "apply",
    "current_revision",
    "head_revision",
    "lineage",
    "migrate_instance",
    "passwords_for",
    "pending",
    "script_directory",
    "sqlalchemy_url",
]
