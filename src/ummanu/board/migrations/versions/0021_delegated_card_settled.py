"""Owner event kind `delegated_card_settled`: a delegated card's result went back to its PO session.

A notice, so `owner_event_class_follows_kind`, which names only `needs_owner` kinds, stays as it is. The
downgrade refuses while such an event exists.
"""

from __future__ import annotations

from alembic import op

revision = "0021_delegated_card_settled"
down_revision = "0020_wait_card_kind"
branch_labels = None
depends_on = None

KIND_CHECK = "owner_event_kind_in_vocabulary"


def upgrade() -> None:
    # Spelled here, not imported: a shipped revision is frozen.
    op.drop_constraint(KIND_CHECK, "owner_events", type_="check")
    op.create_check_constraint(
        KIND_CHECK,
        "owner_events",
        "kind IN ('card_handed_to_owner','steward_needs_human','sprint_closed','sprint_stopped',"
        "'budget_signal','observer_dead','head_dead','po_turn_failed','provider_red',"
        "'delegated_card_settled')",
    )


def downgrade() -> None:
    op.drop_constraint(KIND_CHECK, "owner_events", type_="check")
    op.create_check_constraint(
        KIND_CHECK,
        "owner_events",
        "kind IN ('card_handed_to_owner','steward_needs_human','sprint_closed','sprint_stopped',"
        "'budget_signal','observer_dead','head_dead','po_turn_failed','provider_red')",
    )
