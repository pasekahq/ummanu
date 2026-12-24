"""A sprint's current card becomes a set: one `sprint_current_tasks` row per current card.

Each row is scoped to a card of its own sprint by the same composite key `sprints.current_task_ref`
carries. Every sprint's stored `current_task_ref` is copied in as its one row. The column stays and
keeps naming the set's first ref, so the previous release reads it unchanged. The downgrade drops
the table, and refuses while a sprint holds more than one ref.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from ummanu.board.schema import APP_ROLE, READ_ROLE

revision = "0039_sprint_current_task_set"
down_revision = "0038_card_post_merge_ci"
branch_labels = None
depends_on = None
release_safety = "additive"


def upgrade() -> None:
    op.create_table(
        "sprint_current_tasks",
        sa.Column(
            "sprint_ref", sa.Text(), sa.ForeignKey("sprints.ref", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("task_ref", sa.Text(), primary_key=True),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["task_ref", "sprint_ref"],
            ["tasks.task_ref", "tasks.sprint_ref"],
            name="sprint_current_task_set_is_in_this_sprint",
            deferrable=True,
            initially="DEFERRED",
        ),
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON sprint_current_tasks TO {APP_ROLE}")
    op.execute(f"GRANT SELECT ON sprint_current_tasks TO {READ_ROLE}")
    op.execute(
        "INSERT INTO sprint_current_tasks (sprint_ref, task_ref, ordinal) "
        "SELECT ref, current_task_ref, 0 FROM sprints WHERE current_task_ref IS NOT NULL"
    )


def downgrade() -> None:
    if (
        op.get_bind()
        .exec_driver_sql("SELECT 1 FROM sprint_current_tasks GROUP BY sprint_ref HAVING count(*) > 1 LIMIT 1")
        .first()
    ):
        raise RuntimeError("a sprint holds more than one current card; 0039 cannot be downgraded")
    op.drop_table("sprint_current_tasks")
