"""PO sessions: the reasoning effort a session was opened with, and the model each turn resolved to."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0015_po_effort_resolved_model"
down_revision = "0014_neutral_extension_bag"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # `default` passes no flag to the CLI, which is how every existing session ran.
    op.add_column(
        "po_sessions", sa.Column("effort", sa.Text(), nullable=False, server_default=sa.text("'default'"))
    )
    # What the CLI reported it ran for one turn; null when it reported nothing.
    op.add_column("po_turns", sa.Column("resolved_model", sa.Text()))


def downgrade() -> None:
    raise NotImplementedError("board-store migrations are forward-only")
