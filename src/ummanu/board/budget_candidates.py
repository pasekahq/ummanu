"""The budget pass's candidate set: committed card events that may be budget events, not yet charged.

The predicate, in SQL and in Python, holds for every event `dispatch.production._budget_event_type`
types, in both event shapes, and for some it types as nothing; the budget pass resolves those with a
terminal marker.

An event is uncharged while no committed request has the id `sprint-budget-<identity>`. The set is an
anti-join, not a position, so an event that commits late or cannot be resolved yet stays in it.
"""

from __future__ import annotations

from typing import Any

from ummanu.board.marker_payload import REVIEW_RED
from ummanu.board.task_routing import ACTIVE_STATES

#: As `_budget_event_type` spells them; the SQL below repeats them as literals, and
#: `tests/test_budget_candidates.py` keeps the three in step.
_VERDICT_KINDS = ("verdict", "card.verdict")
_CREATED_BUDGET_EVENTS = ("hotfix", "recreated_task")

#: A charge and a terminal marker both take the request id `CHARGE_PREFIX + identity`.
CHARGE_PREFIX = "sprint-budget-"

#: Over `intent`, the committed record. Textually identical to the partial index predicate of
#: `0037_stage_budget_candidates`, so the planner can prove the index applies. Its `%` are literal: a
#: statement that passes parameters doubles them (`sql_audit`).
CANDIDATE_PREDICATE = (
    "(intent ->> 'ref') <> '' AND (intent ->> 'ref') NOT LIKE 'sprint:%' AND ("
    "((intent ->> 'kind') IN ('verdict', 'card.verdict') "
    "AND 'review:red' IN ((intent -> 'payload' ->> 'marker'), (intent -> 'data' ->> 'marker')))"
    " OR (intent -> 'transition' ->> 'target') = 'blocked'"
    " OR ((intent ->> 'kind') = 'moved' AND (intent -> 'payload' ->> 'to') = 'blocked')"
    " OR ((intent -> 'transition' ->> 'target') = 'ready'"
    " AND (intent -> 'transition' ->> 'source') IN ('assessment', 'in_progress', 'validate', 'ci', 'review'))"
    " OR ((intent ->> 'kind') = 'moved' AND (intent -> 'payload' ->> 'to') = 'ready'"
    " AND (intent -> 'payload' ->> 'from') IN ('assessment', 'in_progress', 'validate', 'ci', 'review'))"
    " OR (((intent -> 'transition' ->> 'target') = 'in_progress'"
    " OR ((intent ->> 'kind') = 'moved' AND (intent -> 'payload' ->> 'to') = 'in_progress'))"
    " AND (intent ->> 'request_id') LIKE '%gate-red%')"
    " OR ((intent ->> 'kind') = 'created'"
    " AND ((intent -> 'payload' ->> 'budget_event') IN ('hotfix', 'recreated_task')"
    " OR (intent -> 'data' ->> 'budget_event') IN ('hotfix', 'recreated_task'))))"
)

#: The event's identity in SQL; :func:`identity` is the same rule in Python.
IDENTITY = "COALESCE(NULLIF(intent ->> 'event_id', ''), NULLIF(intent ->> 'request_id', ''))"


def _text(value: Any) -> str | None:
    """What `->>` answers for a scalar JSON member."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _member(document: Any, *path: str) -> str | None:
    for key in path[:-1]:
        document = document.get(key) if isinstance(document, dict) else None
    return _text(document.get(path[-1])) if isinstance(document, dict) else None


def is_candidate(event: dict[str, Any]) -> bool:
    """`CANDIDATE_PREDICATE` over one record, in Python."""
    reference = _member(event, "ref")
    if not reference or reference.startswith("sprint:"):
        return False
    kind = _member(event, "kind")
    target = _member(event, "transition", "target")
    moved_to = _member(event, "payload", "to") if kind == "moved" else None
    if kind in _VERDICT_KINDS and REVIEW_RED in (
        _member(event, "payload", "marker"),
        _member(event, "data", "marker"),
    ):
        return True
    if "blocked" in (target, moved_to):
        return True
    if target == "ready" and _member(event, "transition", "source") in ACTIVE_STATES:
        return True
    if moved_to == "ready" and _member(event, "payload", "from") in ACTIVE_STATES:
        return True
    if "in_progress" in (target, moved_to) and "gate-red" in (_member(event, "request_id") or ""):
        return True
    return kind == "created" and bool(
        {_member(event, "payload", "budget_event"), _member(event, "data", "budget_event")}
        & set(_CREATED_BUDGET_EVENTS)
    )


def identity(event: dict[str, Any]) -> str:
    return _member(event, "event_id") or _member(event, "request_id") or ""


__all__ = ["CANDIDATE_PREDICATE", "CHARGE_PREFIX", "IDENTITY", "identity", "is_candidate"]
