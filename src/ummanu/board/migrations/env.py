"""Alembic's environment for the board store.

The only connection accepted is the one `ummanu.board.migrate` passes in
`config.attributes["connection"]`: that session holds the migration advisory lock, and a second
connection would hold nothing.
"""

from __future__ import annotations

from alembic import context

from ummanu.board.schema import metadata as target_metadata

config = context.config

NO_CONNECTION = (
    "the board store's migrations run only through ummanu.board.migrate, which opens the "
    "ummanu_owner connection from board-store.env (§5.4) and holds the migration advisory "
    "lock on it (§7.4); this invocation supplied no connection"
)


def run_migrations() -> None:
    if context.is_offline_mode():
        raise RuntimeError(
            "the board store's migrations are never rendered offline: §5.5's roles and grants "
            "take generated passwords that must not be written into a SQL script"
        )
    connection = config.attributes.get("connection")
    if connection is None:
        raise RuntimeError(NO_CONNECTION)
    _run(connection)


def _run(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        transaction_per_migration=True,
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


run_migrations()
