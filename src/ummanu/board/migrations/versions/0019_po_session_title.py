"""PO session titles; a session that opened a sprint takes that sprint's ref as its title.

A session of several sprints takes the first by creation and then ref, whatever the scan order.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0019_po_session_title"
down_revision = "0018_owner_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Grants on `po_sessions` from 0008 cover the new column.
    op.add_column("po_sessions", sa.Column("title", sa.Text(), nullable=True))
    op.execute(
        "UPDATE po_sessions s SET title = ("
        "SELECT sp.ref FROM sprints sp WHERE sp.po_session = s.session_id "
        "ORDER BY sp.created_at, sp.ref LIMIT 1"
        ") WHERE s.title IS NULL "
        "AND EXISTS (SELECT 1 FROM sprints sp WHERE sp.po_session = s.session_id)"
    )


def downgrade() -> None:
    op.drop_column("po_sessions", "title")
