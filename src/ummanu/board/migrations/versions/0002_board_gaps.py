"""Schema for board records `0001_initial` cannot carry (docs/BOARD_STORE.md).

* `issue_comments`, and `issues.extensions` for an Issue's leftover metadata.
* `sprints.ref` as the primary key, because a custom reference has no number; `sprint_number` becomes
  nullable, and every key that carried it carries the reference.
* A nullable `tasks.project_id`, and a `task_dependencies` reference that is kept even when it names no
  card on the board.

`0001`'s default privileges cover the new table, so no grant is needed.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002_board_gaps"
down_revision = "0001_initial"
branch_labels = None
depends_on = None

ISSUE_REF = sa.Computed("'issue:' || issue_id", persisted=True)

#: The tables whose scoping column changes from `sprint_number` to the sprint's reference, with the primary
#: key to recreate once the old column is gone. `None`: the table keeps its own key.
SPRINT_CHILDREN = (
    ("sprint_repositories", ("sprint_ref", "repository_id")),
    ("sprint_issues", ("sprint_ref", "issue_id")),
    ("sprint_resumes", None),
    ("sprint_projects", ("sprint_ref", "project_id")),
    ("tasks", None),
)

#: The tables with a generated `sprint_ref` (§3.9's claim key), which becomes the stored scoping column.
SPRINT_REF_ALREADY = ("sprint_comments", "sprint_budget_events", "sprint_decisions")


def upgrade() -> None:
    # === §3.2: the Issue's provenance bag (J6). ===
    op.add_column(
        "issues",
        sa.Column(
            "extensions",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )

    # === §3.7 step 1: the third comment table, in §3.7's own shape. ===
    op.create_table(
        "issue_comments",
        sa.Column("comment_id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("issue_id", sa.Text(), nullable=False),
        sa.Column("marker", sa.Text(), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("actor_role", sa.Text(), nullable=True),
        sa.Column("actor_id", sa.Text(), nullable=True),
        sa.Column("request_id", sa.Text(), nullable=True),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["issue_id"], ["issues.issue_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("comment_id"),
        sa.UniqueConstraint("request_id"),
    )
    op.create_index("issue_comments_by_issue", "issue_comments", ["issue_id", "created_at"])

    # === §3.3 and §9: the sprint's reference becomes its identity. ===
    _sprint_identity()

    # === §3.5: the two records that had no representable field. ===
    op.alter_column("tasks", "project_id", existing_type=sa.Text(), nullable=True)
    # The reference is always kept; the foreign key is set only when it resolves.
    op.drop_constraint("task_dependencies_depends_on_fkey", "task_dependencies", type_="foreignkey")
    op.add_column("task_dependencies", sa.Column("depends_on_task", sa.Text(), nullable=True))
    op.execute("UPDATE task_dependencies SET depends_on_task = depends_on")
    op.create_foreign_key(
        "task_dependencies_depends_on_task_fkey",
        "task_dependencies",
        "tasks",
        ["depends_on_task"],
        ["task_ref"],
    )
    op.create_check_constraint(
        "dependency_resolution_is_the_same_reference",
        "task_dependencies",
        "depends_on_task IS NULL OR depends_on_task = depends_on",
    )

    # === §3.13 step 2: the constraints whose targets are forward or mutual references. ===
    _step_two()


def _sprint_identity() -> None:
    """`sprints.ref` becomes the primary key, and every scoped key follows it.

    A key cannot be dropped while something references it, which forces the order: step-2 constraints,
    child foreign keys, the sprint's own key, then each child's column.
    """
    for name, table in (
        ("sprint_current_task_is_in_this_sprint", "sprints"),
        ("sprint_resume_is_of_this_sprint", "sprints"),
        ("budget_card_is_in_this_sprint", "sprint_budget_events"),
        ("decided_issue_is_declared_by_this_sprint", "sprint_decisions"),
        ("decided_card_is_in_this_sprint", "sprint_decisions"),
    ):
        op.drop_constraint(name, table, type_="foreignkey")
    for table, _ in SPRINT_CHILDREN:
        op.drop_constraint(f"{table}_sprint_number_fkey", table, type_="foreignkey")
    for table in SPRINT_REF_ALREADY:
        op.drop_constraint(f"{table}_sprint_number_fkey", table, type_="foreignkey")

    # The stored values survive `DROP EXPRESSION`, so no sprint is renamed.
    op.execute("ALTER TABLE sprints ALTER COLUMN ref DROP EXPRESSION")
    op.execute("ALTER TABLE sprints ALTER COLUMN ref SET NOT NULL")
    op.drop_constraint("sprints_ref_key", "sprints", type_="unique")
    op.drop_constraint("sprints_pkey", "sprints", type_="primary")
    op.create_primary_key("sprints_pkey", "sprints", ["ref"])
    op.alter_column("sprints", "sprint_number", existing_type=sa.Integer(), nullable=True)
    op.create_unique_constraint("sprints_sprint_number_key", "sprints", ["sprint_number"])
    op.create_check_constraint("sprint_ref_is_a_sprint_reference", "sprints", "ref ~ '^sprint:'")
    op.create_check_constraint(
        "sprint_number_agrees_with_ref",
        "sprints",
        "(ref ~ '^sprint:[0-9]+$') = (sprint_number IS NOT NULL) AND "
        "(sprint_number IS NULL OR ref = 'sprint:' || sprint_number)",
    )

    for table, primary_key in SPRINT_CHILDREN:
        op.add_column(table, sa.Column("sprint_ref", sa.Text(), nullable=True))
        op.execute(f"UPDATE {table} SET sprint_ref = 'sprint:' || sprint_number")
        # Dropping the column drops the keys built on it, so they are recreated below.
        op.drop_column(table, "sprint_number")
        if primary_key is not None:
            op.alter_column(table, "sprint_ref", existing_type=sa.Text(), nullable=False)
            op.create_primary_key(f"{table}_pkey", table, list(primary_key))
        op.create_foreign_key(
            f"{table}_sprint_ref_fkey",
            table,
            "sprints",
            ["sprint_ref"],
            ["ref"],
            ondelete=None if table == "tasks" else "CASCADE",
        )
    # The two tables that keep their own primary key.
    op.alter_column("sprint_resumes", "sprint_ref", existing_type=sa.Text(), nullable=False)
    op.create_unique_constraint(
        "sprint_resumes_resume_id_sprint_ref_key", "sprint_resumes", ["resume_id", "sprint_ref"]
    )
    op.create_unique_constraint("tasks_task_ref_sprint_ref_key", "tasks", ["task_ref", "sprint_ref"])

    for table in SPRINT_REF_ALREADY:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN sprint_ref DROP EXPRESSION")
        op.drop_column(table, "sprint_number")
        op.alter_column(table, "sprint_ref", existing_type=sa.Text(), nullable=False)
        op.create_foreign_key(
            f"{table}_sprint_ref_fkey", table, "sprints", ["sprint_ref"], ["ref"], ondelete="CASCADE"
        )
    op.create_index(
        "sprint_decisions_one_per_issue",
        "sprint_decisions",
        ["sprint_ref", "issue_id"],
        unique=True,
        postgresql_where=sa.text("issue_id IS NOT NULL"),
    )
    op.create_index(
        "sprint_decisions_one_per_card",
        "sprint_decisions",
        ["sprint_ref", "task_ref"],
        unique=True,
        postgresql_where=sa.text("task_ref IS NOT NULL"),
    )


def _step_two() -> None:
    """§3.13's second step, for the constraints this revision moved or added."""
    op.create_foreign_key(
        "sprint_current_task_is_in_this_sprint",
        "sprints",
        "tasks",
        ["current_task_ref", "ref"],
        ["task_ref", "sprint_ref"],
        deferrable=True,
        initially="DEFERRED",
    )
    op.create_foreign_key(
        "sprint_resume_is_of_this_sprint",
        "sprints",
        "sprint_resumes",
        ["resume_id", "ref"],
        ["resume_id", "sprint_ref"],
        deferrable=True,
        initially="DEFERRED",
    )
    op.create_foreign_key(
        "budget_card_is_in_this_sprint",
        "sprint_budget_events",
        "tasks",
        ["task_ref", "sprint_ref"],
        ["task_ref", "sprint_ref"],
    )
    op.create_foreign_key(
        "decided_issue_is_declared_by_this_sprint",
        "sprint_decisions",
        "sprint_issues",
        ["sprint_ref", "issue_id"],
        ["sprint_ref", "issue_id"],
    )
    op.create_foreign_key(
        "decided_card_is_in_this_sprint",
        "sprint_decisions",
        "tasks",
        ["task_ref", "sprint_ref"],
        ["task_ref", "sprint_ref"],
    )
    # §3.9's claim key for the new comment table.
    op.add_column("issue_comments", sa.Column("issue_ref", sa.Text(), ISSUE_REF, nullable=True))
    op.create_foreign_key(
        "issue_comment_claims_its_request",
        "issue_comments",
        "requests",
        ["request_id", "issue_ref"],
        ["request_id", "ref"],
    )


def downgrade() -> None:
    """There is none (§7.4): a failed revision rolls back whole, so fix it and run it again."""
    raise NotImplementedError(
        "the board store has no down migration: a failed revision rolls back whole (§7.4), and "
        "unwinding this one would restore a sprint key that cannot hold every sprint on the board"
    )
