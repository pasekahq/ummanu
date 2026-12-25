"""`tasks.task_type` becomes nullable: a card that names no type is stored as NULL, not as `code`.

The CHECK is restated to admit NULL; the vocabulary stays closed (§3.12).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_task_type_optional"
down_revision = "0002_board_gaps"
branch_labels = None
depends_on = None

#: PostgreSQL's own name for `0001`'s unnamed `CHECK` on this column; the replacement is named.
GENERATED_NAME = "tasks_task_type_check"

NAMED_CHECK = "task_type_is_a_known_type_or_nothing"
CHECK = "task_type IS NULL OR task_type IN ('code','research')"


def upgrade() -> None:
    op.alter_column("tasks", "task_type", existing_type=sa.Text(), nullable=True)
    op.drop_constraint(GENERATED_NAME, "tasks", type_="check")
    op.create_check_constraint(NAMED_CHECK, "tasks", CHECK)


def downgrade() -> None:
    """There is none (§7.4): a failed revision rolls back whole, so fix it and run it again."""
    raise NotImplementedError(
        "the board store has no down migration: a failed revision rolls back whole (§7.4), and "
        "unwinding this one would restore a NOT NULL that a card on the board cannot satisfy"
    )
