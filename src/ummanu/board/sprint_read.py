"""The typed Sprint read model at the stored metadata boundary.

Sprint storage is string and JSON shaped; the closed vocabularies and compound metadata are parsed here
exactly once, for readers and migration code alike.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ummanu.board.legacy_codec import text
from ummanu.board.models import SprintState
from ummanu.board.po_channel import PoRequest
from ummanu.board.sql_rows import now, rfc3339
from ummanu.kernel.sprint_policy import (
    DEFAULT_BUDGET_HARD as DEFAULT_BUDGET_HARD,
    DEFAULT_BUDGET_SIGNAL as DEFAULT_BUDGET_SIGNAL,
    budget_thresholds as budget_thresholds,
)

SOURCE_AUDIT_FIELDS = ("created_at", "updated_at", "board")

# Charged restart types contribute to total and thresholds.
BUDGET_EVENT_TYPES = (
    "red_review",
    "blocked",
    "red_ci",
    "preempt",
    "recreated_task",
    "hotfix",
)
# Infrastructure bring-up failures are visible but never spend restart budget.
BUDGET_UNCHARGED_INFRASTRUCTURE = "infrastructure_blocked"
BUDGET_UNCHARGED_EVENT_TYPES = (BUDGET_UNCHARGED_INFRASTRUCTURE,)
BUDGET_RECORDED_EVENT_TYPES = BUDGET_EVENT_TYPES + BUDGET_UNCHARGED_EVENT_TYPES
BUDGET_UNCHARGED_FIELD = "sprint_budget_uncharged"

RESUME_FIELDS = (
    "selected_step",
    "selected_why",
    "rejected_alternatives",
    "current_task",
    "dod_state",
    "next_safe_step",
)

#: The ordered current refs of a sprint, carried only when it has more than one;
#: `sprint_current_task` names the first.
CURRENT_TASKS_FIELD = "sprint_current_tasks"


def stored_current_tasks(meta: Mapping[str, str]) -> list[str]:
    """The sprint's current refs in the order they were set, from its stored metadata."""
    listed = meta.get(CURRENT_TASKS_FIELD)
    if listed:
        return [str(ref) for ref in json.loads(listed)]
    single = meta.get("sprint_current_task") or ""
    return [single] if single else []


def public_current_task(status: str, stored: str | None) -> str | None:
    """The current card a read output shows: none for a closed sprint, whatever its row still holds."""
    return None if status == SprintState.CLOSED.value else (stored or None)


def public_current_tasks(status: str, stored: list[str]) -> list[str]:
    """Every current card a read output shows for a sprint, under `public_current_task`'s rule."""
    return [] if status == SprintState.CLOSED.value else list(stored)


def with_live_current_tasks(sprint: dict[str, Any], cards: list[dict[str, Any]]) -> None:
    """Narrow the current refs of a sprint document read with its cards to the live ones.

    A Done or archived card drops out while another current card is still live.
    """
    states = {
        str(card.get("ref") or ""): str(card.get("state") or "") for card in cards if not card.get("closed")
    }
    live = [ref for ref in sprint["current_tasks"] if ref in states and states[ref] != "done"]
    current = live or list(sprint["current_tasks"])
    sprint["current_tasks"] = current
    sprint["current_task"] = current[0] if current else None


def _default_now() -> str:
    return rfc3339(now())


def _unique_strings(values: list[Any]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))


def sprint_string_list(value: str | None) -> list[str]:
    """Read one stored JSON string list, de-duplicated; malformed text reads as empty."""
    try:
        raw = json.loads(value or "[]")
    except ValueError:
        return []
    return list(_unique_strings(raw)) if isinstance(raw, list) else []


def _budget_count(counts: Any, event_type: str) -> int:
    if not isinstance(counts, Mapping):
        return 0
    try:
        return max(0, int(counts.get(event_type, 0)))
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True, slots=True)
class SprintBudget:
    """Normalized charged and uncharged restart accounting for one Sprint."""

    total: int
    by_type: dict[str, int]
    uncharged: dict[str, int]
    thresholds: dict[str, int]
    signal_reached: bool
    hard_reached: bool

    @classmethod
    def from_legacy(
        cls,
        value: Any = None,
        *,
        thresholds: Mapping[str, int] | None = None,
        uncharged: Any = None,
    ) -> SprintBudget:
        source = value if isinstance(value, Mapping) else {}
        if isinstance(value, str):
            try:
                decoded = json.loads(value)
                source = decoded if isinstance(decoded, Mapping) else {}
            except ValueError:
                source = {}
        by_type = source.get("by_type") if isinstance(source, Mapping) else {}
        counts = {event_type: _budget_count(by_type, event_type) for event_type in BUDGET_EVENT_TYPES}
        spare_source = uncharged
        if spare_source is None:
            spare_source = source.get("uncharged") if isinstance(source, Mapping) else {}
        if isinstance(spare_source, str):
            try:
                decoded = json.loads(spare_source)
                spare_source = decoded if isinstance(decoded, Mapping) else {}
            except ValueError:
                spare_source = {}
        spare = {
            event_type: _budget_count(spare_source, event_type) for event_type in BUDGET_UNCHARGED_EVENT_TYPES
        }
        limits = dict(thresholds) if thresholds else budget_thresholds()
        total = sum(counts.values())
        return cls(
            total=total,
            by_type=counts,
            uncharged=spare,
            thresholds=limits,
            signal_reached=total >= limits["signal"],
            hard_reached=total >= limits["hard"],
        )

    def to_document(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "by_type": dict(self.by_type),
            "uncharged": dict(self.uncharged),
            "thresholds": dict(self.thresholds),
            "signal_reached": self.signal_reached,
            "hard_reached": self.hard_reached,
        }


@dataclass(frozen=True, slots=True)
class SprintSourceAudit:
    """The source audit carried by a restored Sprint, when one was recorded."""

    created_at: str
    updated_at: str
    board: str

    @classmethod
    def from_legacy(cls, value: Any) -> SprintSourceAudit | None:
        source = value
        if isinstance(value, str):
            try:
                source = json.loads(value or "null")
            except ValueError:
                return None
        if not isinstance(source, Mapping):
            return None
        values = {field: text(source.get(field)) for field in SOURCE_AUDIT_FIELDS}
        if not any(values.values()):
            return None
        return cls(
            created_at=values["created_at"],
            updated_at=values["updated_at"],
            board=values["board"],
        )

    def to_document(self) -> dict[str, str]:
        return {
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "board": self.board,
        }


@dataclass(frozen=True, slots=True)
class SprintResume:
    """One complete observer resume entry projected from legacy metadata."""

    selected_step: str
    selected_why: str
    rejected_alternatives: str
    current_task: str
    dod_state: str
    next_safe_step: str
    recorded_at: str
    po_request: PoRequest | None = None

    @classmethod
    def from_legacy(
        cls,
        value: Any,
        *,
        required: bool = False,
        now: Callable[[], str] = _default_now,
    ) -> SprintResume | None:
        source = value
        if isinstance(value, str):
            try:
                source = json.loads(value)
            except ValueError:
                source = None
        if not isinstance(source, Mapping):
            if required:
                raise ValueError("resume entry must be a JSON object")
            return None
        missing = [
            field
            for field in RESUME_FIELDS
            if not isinstance(source.get(field), str) or not str(source[field]).strip()
        ]
        if missing:
            if required:
                raise ValueError("resume entry is missing required fields: " + ", ".join(missing))
            return None
        recorded_at = text(source.get("recorded_at")) or now()
        try:
            po_request = PoRequest.from_document(source.get("po_request"))
        except ValueError:
            if required:
                raise
            po_request = None
        return cls(
            selected_step=str(source["selected_step"]).strip(),
            selected_why=str(source["selected_why"]).strip(),
            rejected_alternatives=str(source["rejected_alternatives"]).strip(),
            current_task=str(source["current_task"]).strip(),
            dod_state=str(source["dod_state"]).strip(),
            next_safe_step=str(source["next_safe_step"]).strip(),
            recorded_at=recorded_at,
            po_request=po_request,
        )

    def to_document(self) -> dict[str, Any]:
        return {
            "selected_step": self.selected_step,
            "selected_why": self.selected_why,
            "rejected_alternatives": self.rejected_alternatives,
            "current_task": self.current_task,
            "dod_state": self.dod_state,
            "next_safe_step": self.next_safe_step,
            "recorded_at": self.recorded_at,
            **({"po_request": self.po_request.to_document()} if self.po_request else {}),
        }


@dataclass(frozen=True, slots=True)
class SprintReadMetadata:
    """Typed compound fields read from one Sprint's legacy metadata bag."""

    repositories: tuple[str, ...]
    state: SprintState
    budget: SprintBudget
    resume: SprintResume | None
    source_audit: SprintSourceAudit | None

    @classmethod
    def from_legacy(
        cls,
        meta: Mapping[str, Any],
        *,
        thresholds: Mapping[str, int] | None = None,
        now: Callable[[], str] = _default_now,
    ) -> SprintReadMetadata:
        raw_state = text(meta.get("sprint_status"))
        try:
            state = SprintState(raw_state)
        except ValueError:
            state = SprintState.OPEN
        return cls(
            repositories=tuple(sprint_string_list(text(meta.get("sprint_repositories")))),
            state=state,
            budget=SprintBudget.from_legacy(
                meta.get("sprint_budget"),
                thresholds=thresholds,
                uncharged=meta.get(BUDGET_UNCHARGED_FIELD),
            ),
            resume=SprintResume.from_legacy(meta.get("sprint_resume"), now=now),
            source_audit=SprintSourceAudit.from_legacy(meta.get("sprint_source_audit")),
        )


__all__ = [
    "BUDGET_EVENT_TYPES",
    "BUDGET_RECORDED_EVENT_TYPES",
    "BUDGET_UNCHARGED_EVENT_TYPES",
    "BUDGET_UNCHARGED_FIELD",
    "DEFAULT_BUDGET_HARD",
    "DEFAULT_BUDGET_SIGNAL",
    "RESUME_FIELDS",
    "SOURCE_AUDIT_FIELDS",
    "SprintBudget",
    "SprintReadMetadata",
    "SprintResume",
    "SprintSourceAudit",
    "budget_thresholds",
    "sprint_string_list",
]
