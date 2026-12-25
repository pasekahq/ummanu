"""A partial index on `requests` holding only the budget pass's candidate rows, in claim order.

The predicate is a frozen copy of `ummanu.board.budget_candidates.CANDIDATE_PREDICATE` at this revision;
`0037_stage_budget_candidates` replaces the index. The budget pass is correct without it.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013_budget_candidates"
down_revision = "0012_request_read_indexes"
branch_labels = None
depends_on = None

#: The candidate predicate over `intent`.
CANDIDATE_PREDICATE = (
    "(intent ->> 'ref') <> '' AND (intent ->> 'ref') NOT LIKE 'sprint:%' AND ("
    "((intent ->> 'kind') IN ('verdict', 'card.verdict') "
    "AND 'review:red' IN ((intent -> 'payload' ->> 'marker'), (intent -> 'data' ->> 'marker')))"
    " OR (intent -> 'transition' ->> 'target') = 'blocked'"
    " OR ((intent ->> 'kind') = 'moved' AND (intent -> 'payload' ->> 'to') = 'blocked')"
    " OR ((intent -> 'transition' ->> 'target') = 'ready'"
    " AND (intent -> 'transition' ->> 'source') IN ('assessment', 'in_progress', 'validate'))"
    " OR ((intent ->> 'kind') = 'moved' AND (intent -> 'payload' ->> 'to') = 'ready'"
    " AND (intent -> 'payload' ->> 'from') IN ('assessment', 'in_progress', 'validate'))"
    " OR (((intent -> 'transition' ->> 'target') = 'in_progress'"
    " OR ((intent ->> 'kind') = 'moved' AND (intent -> 'payload' ->> 'to') = 'in_progress'))"
    " AND (intent ->> 'request_id') LIKE '%gate-red%')"
    " OR ((intent ->> 'kind') = 'created'"
    " AND ((intent -> 'payload' ->> 'budget_event') IN ('hotfix', 'recreated_task')"
    " OR (intent -> 'data' ->> 'budget_event') IN ('hotfix', 'recreated_task'))))"
)


def upgrade() -> None:
    op.create_index(
        "requests_budget_candidates",
        "requests",
        ["settled_at", "created_at", "request_id"],
        postgresql_where=sa.text("status = 'committed' AND " + CANDIDATE_PREDICATE),
    )


def downgrade() -> None:
    raise NotImplementedError("board-store migrations are forward-only")
