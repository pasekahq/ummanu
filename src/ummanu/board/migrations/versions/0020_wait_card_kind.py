"""Card kind `wait`: a durable, headless wait the dispatcher advances.

Its spec and state are extension-bag fields, so there is no column. The downgrade refuses while a `wait`
card exists.
"""

from __future__ import annotations

from alembic import op

revision = "0020_wait_card_kind"
down_revision = "0019_po_session_title"
branch_labels = None
depends_on = None

TASK_TYPE_CHECK = "task_type_is_a_known_type_or_nothing"


def upgrade() -> None:
    # Spelled here, not imported: a shipped revision is frozen.
    op.drop_constraint(TASK_TYPE_CHECK, "tasks", type_="check")
    op.create_check_constraint(
        TASK_TYPE_CHECK,
        "tasks",
        "task_type IS NULL OR task_type IN ('code','research','infra','decision','operation','wait')",
    )


def downgrade() -> None:
    op.drop_constraint(TASK_TYPE_CHECK, "tasks", type_="check")
    op.create_check_constraint(
        TASK_TYPE_CHECK,
        "tasks",
        "task_type IS NULL OR task_type IN ('code','research','infra','decision','operation')",
    )
