"""Owner event kind `po_question_waiting`, a notice: a card waits for the external client.

The kind CHECK is restated; the class CHECKs already make every unnamed kind a notice. The downgrade
restores `0040`'s and refuses while a `po_question_waiting` row exists.
"""

from alembic import op

revision = "0042_po_question_waiting"
down_revision = "0041_issue_github_link"
branch_labels = None
depends_on = None
release_safety = "additive"

_KINDS = (
    "'card_handed_to_owner','steward_needs_human','sprint_closed','sprint_stopped',"
    "'budget_signal','observer_dead','head_dead','po_turn_failed','provider_red',"
    "'delegated_card_settled','e2e_budget_spent','e2e_after_merge','card_waits_for_person','po_card_escalated',"
    "'po_session_moved','po_session_moved_account','sprint_stalled'"
)


def upgrade() -> None:
    op.drop_constraint("owner_event_kind_in_vocabulary", "owner_events", type_="check")
    op.create_check_constraint(
        "owner_event_kind_in_vocabulary",
        "owner_events",
        "kind IN ('card_handed_to_owner','steward_needs_human','sprint_closed','sprint_stopped',"
        "'budget_signal','observer_dead','head_dead','po_turn_failed','provider_red',"
        "'delegated_card_settled','e2e_budget_spent','e2e_after_merge','card_waits_for_person','po_card_escalated',"
        "'po_session_moved','po_session_moved_account','sprint_stalled','po_question_waiting')",
    )


def downgrade() -> None:
    if (
        op.get_bind()
        .exec_driver_sql("SELECT 1 FROM owner_events WHERE kind = 'po_question_waiting' LIMIT 1")
        .first()
    ):
        raise RuntimeError("PO question events exist; downgrade cannot drop their kind")
    op.drop_constraint("owner_event_kind_in_vocabulary", "owner_events", type_="check")
    op.create_check_constraint("owner_event_kind_in_vocabulary", "owner_events", f"kind IN ({_KINDS})")
