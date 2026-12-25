"""Typed Sprint write-side values at the stored document boundary.

The closed Sprint fields are parsed once into immutable values; the released JSON shape is rendered only
at a persistence or public boundary.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ummanu.board.e2e_budget import DEFAULT_E2E_BUDGET
from ummanu.board.local_run import LocalRunException, parse_local_run_exceptions
from ummanu.board.models import SprintState
from ummanu.board.owner_decisions import parse_decisions
from ummanu.board.roles import Role
from ummanu.board.sprint_admission import SprintAdmission
from ummanu.board.sprint_read import CURRENT_TASKS_FIELD, SprintBudget
from ummanu.kernel.errors import TaskError


def changed_current_tasks(stored: list[str], task: str, change: str, sprint: str) -> list[str]:
    """The current set after one change.

    `set` leaves exactly `task`; `add` refuses a ref the set holds; `clear` refuses one it does not.
    """
    if change == "clear":
        if task not in stored:
            raise TaskError("validation", f"{task} is not a current task of {sprint}", 2)
        return [ref for ref in stored if ref != task]
    if change == "add":
        if task in stored:
            raise TaskError("validation", f"{task} is already a current task of {sprint}", 2)
        return [*stored, task]
    if change != "set":
        raise TaskError("validation", f"a current task change is set, add or clear, not {change!r}", 2)
    return [task]


def current_task_values(current: list[str]) -> dict[str, str]:
    """The sprint metadata that stores this current set: the list, and its first ref for older readers."""
    return {
        "sprint_current_task": current[0] if current else "",
        CURRENT_TASKS_FIELD: json.dumps(current, separators=(",", ":")),
    }


def _strings(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item) for item in value)


def _observer(value: Any) -> dict[str, Any] | None:
    return {str(key): item for key, item in value.items()} if isinstance(value, Mapping) else None


@dataclass(frozen=True, slots=True)
class SprintWriteSnapshot:
    """The Sprint fields a mutation may reason about, without comments, cards and presentation summaries."""

    entity_id: str
    ref: str
    state: SprintState
    repositories: tuple[str, ...]
    product: str
    issues: tuple[str, ...]
    reservations: tuple[str, ...]
    budget: SprintBudget
    current_task: str | None
    observer: dict[str, Any] | None
    updated_at: str

    @classmethod
    def from_document(
        cls,
        document: Mapping[str, Any],
        *,
        thresholds: Mapping[str, int] | None = None,
    ) -> SprintWriteSnapshot:
        raw_state = str(document.get("status") or SprintState.OPEN.value)
        try:
            state = SprintState(raw_state)
        except ValueError:
            # An unknown stored status reads as open, as SprintReader reads it.
            state = SprintState.OPEN
        audit = document.get("audit")
        updated_at = str(audit.get("updated_at") or "") if isinstance(audit, Mapping) else ""
        current_task = str(document.get("current_task") or "") or None
        return cls(
            entity_id=str(document.get("id") or ""),
            ref=str(document.get("ref") or ""),
            state=state,
            repositories=_strings(document.get("repositories")),
            product=str(document.get("product") or "").strip(),
            issues=_strings(document.get("issues")),
            reservations=_strings(document.get("reservations")),
            budget=SprintBudget.from_legacy(document.get("budget"), thresholds=thresholds),
            current_task=current_task,
            observer=_observer(document.get("observer")),
            updated_at=updated_at,
        )

    def admission(self) -> SprintAdmission:
        return SprintAdmission(
            ref=self.ref,
            product=self.product,
            reservations=self.reservations,
            repositories=self.repositories,
            state=self.state,
        )


@dataclass(frozen=True, slots=True)
class SprintCreateIntent:
    """Normalized create/restore-create request before it crosses into the transaction store."""

    role: Role
    actor: str
    goal: str
    definition_of_done: str
    repositories: tuple[str, ...]
    product: str
    issues: tuple[str, ...]
    reservations: tuple[str, ...]
    reference: str
    state: SprintState
    observer: dict[str, Any] | None
    worker: str | None
    reviewer: str | None
    # The fields below are left off the document at their default, so an intent staged before one of them
    # existed still replays as the same request.
    po_session: str | None = None
    allowed_productions: tuple[str, ...] = ()
    e2e_budget: int = DEFAULT_E2E_BUDGET
    local_run_exceptions: tuple[LocalRunException, ...] = ()
    owner_decisions: tuple[dict[str, Any], ...] = ()
    # The wording of each DoD item, in order.
    dod_items: tuple[str, ...] = ()

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> SprintCreateIntent:
        return cls(
            role=Role(str(document.get("role") or "")),
            actor=str(document.get("actor") or ""),
            goal=str(document.get("goal") or ""),
            definition_of_done=str(document.get("definition_of_done") or ""),
            repositories=_strings(document.get("repositories")),
            product=str(document.get("product") or ""),
            issues=_strings(document.get("issues")),
            reservations=_strings(document.get("reservations")),
            reference=str(document.get("reference") or ""),
            state=SprintState(str(document.get("status") or SprintState.OPEN.value)),
            observer=_observer(document.get("observer")),
            worker=str(document.get("worker")) if document.get("worker") is not None else None,
            reviewer=str(document.get("reviewer")) if document.get("reviewer") is not None else None,
            po_session=str(document.get("po_session")) if document.get("po_session") else None,
            allowed_productions=_strings(document.get("allowed_productions")),
            e2e_budget=int(document.get("e2e_budget", DEFAULT_E2E_BUDGET)),
            owner_decisions=tuple(parse_decisions(document.get("owner_decisions", []))),
            local_run_exceptions=parse_local_run_exceptions(
                document.get("local_run_exceptions", []), projects=_strings(document.get("reservations"))
            ),
            dod_items=_strings(document.get("dod_items")),
        )

    def to_document(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "role": self.role.value,
            "actor": self.actor,
            "goal": self.goal,
            "definition_of_done": self.definition_of_done,
            "repositories": list(self.repositories),
            "product": self.product,
            "issues": list(self.issues),
            "reservations": list(self.reservations),
            "reference": self.reference,
            "status": self.state.value,
            "observer": dict(self.observer) if self.observer is not None else None,
            "worker": self.worker,
            "reviewer": self.reviewer,
        }
        if self.owner_decisions:
            document["owner_decisions"] = list(self.owner_decisions)
        if self.dod_items:
            document["dod_items"] = list(self.dod_items)
        if self.po_session:
            document["po_session"] = self.po_session
        if self.allowed_productions:
            document["allowed_productions"] = list(self.allowed_productions)
        if self.e2e_budget != DEFAULT_E2E_BUDGET:
            document["e2e_budget"] = self.e2e_budget
        if self.local_run_exceptions:
            document["local_run_exceptions"] = [entry.to_document() for entry in self.local_run_exceptions]
        return document

    def admission(self, *, reference: str | None = None) -> SprintAdmission:
        return SprintAdmission(
            ref=self.reference if reference is None else reference,
            product=self.product,
            reservations=self.reservations,
            repositories=self.repositories,
            state=self.state,
        )


@dataclass(frozen=True, slots=True)
class SprintReopenIntent:
    """The replay identity of one reopen."""

    role: Role
    actor: str
    reference: str
    observer: dict[str, Any] | None

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> SprintReopenIntent:
        return cls(
            role=Role(str(document.get("role") or "")),
            actor=str(document.get("actor") or ""),
            reference=str(document.get("reference") or ""),
            observer=_observer(document.get("observer")),
        )

    def to_document(self) -> dict[str, Any]:
        return {
            "role": self.role.value,
            "actor": self.actor,
            "reference": self.reference,
            "observer": dict(self.observer) if self.observer is not None else None,
        }


@dataclass(frozen=True, slots=True)
class SprintMutationReceipt:
    """Typed operation result until the public Sprint document is projected at return time."""

    action: str
    event_id: str

    def to_document(self, sprint: Mapping[str, Any]) -> dict[str, Any]:
        return {"action": self.action, "sprint": dict(sprint), "event_id": self.event_id}


__all__ = [
    "SprintCreateIntent",
    "SprintMutationReceipt",
    "SprintReopenIntent",
    "SprintWriteSnapshot",
]
