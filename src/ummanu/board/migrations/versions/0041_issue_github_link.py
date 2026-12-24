"""The GitHub issue an Issue mirrors: `issues.github_repository` and `issues.github_number`.

Both nullable, set together (`issue_github_link_is_whole`); every existing Issue loads with no link.
The downgrade refuses while an Issue carries one.
"""

import sqlalchemy as sa
from alembic import op

revision = "0041_issue_github_link"
down_revision = "0040_sprint_stalled"
branch_labels = None
depends_on = None
release_safety = "additive"


def upgrade() -> None:
    op.add_column("issues", sa.Column("github_repository", sa.Text(), nullable=True))
    op.add_column("issues", sa.Column("github_number", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "issue_github_link_is_whole", "issues", "(github_repository IS NULL) = (github_number IS NULL)"
    )


def downgrade() -> None:
    if (
        op.get_bind()
        .exec_driver_sql("SELECT 1 FROM issues WHERE github_repository IS NOT NULL LIMIT 1")
        .first()
    ):
        raise RuntimeError("issues carry a GitHub issue link; downgrade cannot drop it")
    op.drop_constraint("issue_github_link_is_whole", "issues", type_="check")
    op.drop_column("issues", "github_number")
    op.drop_column("issues", "github_repository")
