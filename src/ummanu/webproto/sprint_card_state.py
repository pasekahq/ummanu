"""Where a sprint's current card stands: its mandatory checks and its last committed transition."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from ummanu.tasks import RELEASE_MERGE_KEY, post_merge_ci_fact, recorded_card_transition

#: Mandatory-check state of the current card. `unknown` (no dispatcher record names the card) is
#: never folded into `not_green`.
CHECKS_GREEN = "green"
CHECKS_NOT_GREEN = "not_green"
CHECKS_UNKNOWN = "unknown"
CHECKS_NOT_APPLICABLE = "not_applicable"

CHECK_STATES = (CHECKS_GREEN, CHECKS_NOT_GREEN, CHECKS_UNKNOWN, CHECKS_NOT_APPLICABLE)

#: Whether the journal dates the current card's board state. `recorded` carries a moment; `absent`
#: (no transition on the journal) is never a zero age; `not_applicable` is no current card or an
#: ended sprint's card; `unknown` is the journal or Pipeline listing unreadable.
TRANSITION_RECORDED = "recorded"
TRANSITION_ABSENT = "absent"
TRANSITION_NOT_APPLICABLE = "not_applicable"
TRANSITION_UNKNOWN = "unknown"

TRANSITION_STATES = (
    TRANSITION_RECORDED,
    TRANSITION_ABSENT,
    TRANSITION_NOT_APPLICABLE,
    TRANSITION_UNKNOWN,
)


def _gate(record: dict[str, Any]) -> dict[str, Any]:
    """The mechanical gate fields of one dispatcher record, copied so internals are not a contract."""
    attestation = record.get("gate_attestation")
    attestation = attestation if isinstance(attestation, dict) else {}
    return {
        "state": str(record.get("gate_state") or "") or None,
        # `validated_sha` is the attested candidate; `base_sha` is what it was validated against.
        "attested_sha": str(attestation.get("validated_sha") or "") or None,
        "base_sha": str(attestation.get("base_sha") or "") or None,
        "gate_mode": str(attestation.get("gate_mode") or "") or None,
        "pending_since": record.get("gate_pending_since") or None,
        "transport_error": str(record.get("gate_transport_error") or "") or None,
        "record_state": str(record.get("state") or "") or None,
    }


def _not_green_reason(gate: dict[str, Any], card: str) -> str:
    """Why the current card's gate is not green, from the record's own evidence and no other."""
    if gate["transport_error"]:
        return f"the gate backend did not answer for {card}: {gate['transport_error']}"
    if gate["pending_since"]:
        return f"the gate for {card} is waiting on a run that has not finished"
    return (
        f"the mechanical gate has not passed for the current code state of {card} "
        f"(the dispatcher record is {gate['record_state'] or 'unnamed'})"
    )


#: The current-card standing that claims nothing; shared by every no-claim branch.
_STANDING_BLANK: dict[str, Any] = {
    "card": None,
    "title": None,
    "state": None,
    "since": None,
    "age_seconds": None,
    "transition": TRANSITION_UNKNOWN,
    "reason": None,
}


def _last_transition(events: list[dict[str, Any]], card: str) -> dict[str, Any] | None:
    """The last event that moved this card (:func:`ummanu.tasks.recorded_card_transition`).

    Walks the append-ordered journal backwards; only transitions count, never later comments or
    verdicts.
    """
    if not card:
        return None
    for event in reversed(events):
        if str(event.get("ref") or "") != card:
            continue
        if recorded_card_transition(event) is not None:
            return event
    return None


def _merge_ci_result(events: list[dict[str, Any]], card: str) -> dict[str, Any] | None:
    """The committed post-merge CI result of the release merge the card's last transition records.

    `None` while that merge has no result yet, or when the last transition records no release merge.
    """
    moved = _last_transition(events, card)
    data = moved.get("data") if moved is not None else None
    merge = data.get(RELEASE_MERGE_KEY) if isinstance(data, dict) else None
    if not isinstance(merge, dict):
        return None
    wanted = (merge.get("base"), merge.get("merge_sha"))
    for event in reversed(events):
        fact = post_merge_ci_fact(event) if str(event.get("ref") or "") == card else None
        if fact is not None and (fact.get("base"), fact.get("merge_sha")) == wanted:
            return fact
    return None


def _elapsed(moment: str | None, now: float) -> float | None:
    """Seconds since a journal moment, or `None` (never `0`) when it cannot be parsed."""
    if not moment:
        return None
    try:
        parsed = datetime.fromisoformat(moment)
    except ValueError:
        return None
    # The journal writes UTC; a naive moment is UTC, not host-local time.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return max(0.0, round(now - parsed.timestamp(), 3))
