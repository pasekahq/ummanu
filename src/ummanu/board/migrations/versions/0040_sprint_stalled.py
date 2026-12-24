"""Owner event kind `sprint_stalled` of a new class `stall`: an open sprint that has not moved.

All three owner event CHECKs are restated one for one. The downgrade restores `0033`'s and refuses
while a `sprint_stalled` row exists.
"""

from alembic import op

revision = "0040_sprint_stalled"
down_revision = "0039_sprint_current_task_set"
branch_labels = None
depends_on = None
release_safety = "additive"

_KINDS = (
    "'card_handed_to_owner','steward_needs_human','sprint_closed','sprint_stopped',"
    "'budget_signal','observer_dead','head_dead','po_turn_failed','provider_red',"
    "'delegated_card_settled','e2e_budget_spent','e2e_after_merge','card_waits_for_person','po_card_escalated',"
    "'po_session_moved','po_session_moved_account'"
)
_NEEDS_OWNER = "'card_handed_to_owner','steward_needs_human','po_card_escalated','po_session_moved_account'"


def upgrade() -> None:
    op.drop_constraint("owner_event_class_follows_kind", "owner_events", type_="check")
    op.drop_constraint("owner_event_class_in_vocabulary", "owner_events", type_="check")
    op.create_check_constraint(
        "owner_event_class_in_vocabulary", "owner_events", "class IN ('needs_owner','notice','stall')"
    )
    op.create_check_constraint(
        "owner_event_class_follows_kind",
        "owner_events",
        "(class = 'needs_owner') = (kind IN ('card_handed_to_owner','steward_needs_human','po_card_escalated',"
        "'po_session_moved_account')) AND (class = 'stall') = (kind IN ('sprint_stalled'))",
    )
    op.drop_constraint("owner_event_kind_in_vocabulary", "owner_events", type_="check")
    op.create_check_constraint(
        "owner_event_kind_in_vocabulary",
        "owner_events",
        "kind IN ('card_handed_to_owner','steward_needs_human','sprint_closed','sprint_stopped',"
        "'budget_signal','observer_dead','head_dead','po_turn_failed','provider_red',"
        "'delegated_card_settled','e2e_budget_spent','e2e_after_merge','card_waits_for_person','po_card_escalated',"
        "'po_session_moved','po_session_moved_account','sprint_stalled')",
    )


def downgrade() -> None:
    if (
        op.get_bind()
        .exec_driver_sql("SELECT 1 FROM owner_events WHERE kind = 'sprint_stalled' LIMIT 1")
        .first()
    ):
        raise RuntimeError("sprint stalled events exist; downgrade cannot drop their kind and class")
    op.drop_constraint("owner_event_class_follows_kind", "owner_events", type_="check")
    op.drop_constraint("owner_event_class_in_vocabulary", "owner_events", type_="check")
    op.create_check_constraint(
        "owner_event_class_in_vocabulary", "owner_events", "class IN ('needs_owner','notice')"
    )
    op.create_check_constraint(
        "owner_event_class_follows_kind",
        "owner_events",
        f"(class = 'needs_owner') = (kind IN ({_NEEDS_OWNER}))",
    )
    op.drop_constraint("owner_event_kind_in_vocabulary", "owner_events", type_="check")
    op.create_check_constraint("owner_event_kind_in_vocabulary", "owner_events", f"kind IN ({_KINDS})")
