"""A sprint resume may carry the PO request it waits on; existing resumes get none.

The same release writes `hotfix_route` receipts into the cards' `e2e` field, which needs no column. The
downgrade refuses while a PO request or such a receipt exists.
"""

import json

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0029_po_channel"
down_revision = "0028_owner_turns"
branch_labels = None
depends_on = None
release_safety = "additive"


def upgrade() -> None:
    op.add_column("sprint_resumes", sa.Column("po_request", JSONB(), nullable=True))
    op.create_check_constraint(
        "sprint_resume_po_request_is_object",
        "sprint_resumes",
        "po_request IS NULL OR jsonb_typeof(po_request) = 'object'",
    )


def downgrade() -> None:
    if (
        op.get_bind()
        .exec_driver_sql("SELECT 1 FROM sprint_resumes WHERE po_request IS NOT NULL LIMIT 1")
        .first()
    ):
        raise RuntimeError("PO wait records exist; downgrade would lose their owning card")
    for (raw,) in op.get_bind().exec_driver_sql(
        "SELECT extensions->'extra'->>'e2e' FROM tasks WHERE extensions->'extra' ? 'e2e'"
    ):
        try:
            value = json.loads(raw or "null")
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict) and value.get("hotfix_route") is not None:
            raise RuntimeError("Hotfix route receipts exist; downgrade would lose their disposition")
    op.drop_constraint("sprint_resume_po_request_is_object", "sprint_resumes", type_="check")
    op.drop_column("sprint_resumes", "po_request")
