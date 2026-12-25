"""Owner event kind `e2e_after_merge`, a `needs_owner` kind: an after-merge e2e run needs the owner.

The downgrade refuses while such an event exists.
"""

from __future__ import annotations

from alembic import op

revision = "0024_e2e_after_merge_kind"
down_revision = "0023_sprint_e2e_budget"
branch_labels = None
depends_on = None

KIND_CHECK = "owner_event_kind_in_vocabulary"
CLASS_CHECK = "owner_event_class_follows_kind"


def upgrade() -> None:
    # Spelled here, not imported: a shipped revision is frozen.
    op.drop_constraint(KIND_CHECK, "owner_events", type_="check")
    op.create_check_constraint(
        KIND_CHECK,
        "owner_events",
        "kind IN ('card_handed_to_owner','steward_needs_human','sprint_closed','sprint_stopped',"
        "'budget_signal','observer_dead','head_dead','po_turn_failed','provider_red',"
        "'delegated_card_settled','e2e_budget_spent','e2e_after_merge')",
    )
    op.drop_constraint(CLASS_CHECK, "owner_events", type_="check")
    op.create_check_constraint(
        CLASS_CHECK,
        "owner_events",
        "(class = 'needs_owner') = (kind IN ('card_handed_to_owner','steward_needs_human','e2e_budget_spent',"
        "'e2e_after_merge'))",
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.exec_driver_sql("SELECT 1 FROM owner_events WHERE kind = 'e2e_after_merge' LIMIT 1").first():
        raise RuntimeError("an e2e_after_merge owner event exists; 0024 cannot be downgraded")
    op.drop_constraint(CLASS_CHECK, "owner_events", type_="check")
    op.create_check_constraint(
        CLASS_CHECK,
        "owner_events",
        "(class = 'needs_owner') = (kind IN ('card_handed_to_owner','steward_needs_human','e2e_budget_spent'))",
    )
    op.drop_constraint(KIND_CHECK, "owner_events", type_="check")
    op.create_check_constraint(
        KIND_CHECK,
        "owner_events",
        "kind IN ('card_handed_to_owner','steward_needs_human','sprint_closed','sprint_stopped',"
        "'budget_signal','observer_dead','head_dead','po_turn_failed','provider_red',"
        "'delegated_card_settled','e2e_budget_spent')",
    )
