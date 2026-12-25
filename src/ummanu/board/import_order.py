"""The normalized board import's write order: the one place it is defined.

:data:`IMPORT_PHASES` names the write phases in the order the import runs them and the schema tables each
writes. :func:`order_violations` checks it against the foreign keys, so a new schema table must be placed
here or named in :data:`NOT_IMPORTED`.

``history`` comes first because later rows claim its `requests` rows. The card restore sorts both of its
sweeps by :func:`record_rank`. ``po_sql`` runs in its own transaction after the board import commits.

A request a writer stages for its own effect in the same call is not a phase, so `requests` appears only
in ``history``. A phase that inserts missing `projects` parents lists `projects` too.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ImportPhase:
    """One write phase of the board import and the schema tables it writes."""

    name: str
    tables: tuple[str, ...]
    #: The normalized `record_type` a record phase creates; empty for the others.
    record_type: str = ""


IMPORT_PHASES: tuple[ImportPhase, ...] = (
    ImportPhase("history", ("requests", "board_events")),
    ImportPhase("product", ("products", "product_projects", "projects"), record_type="product"),
    ImportPhase("issue", ("issues",), record_type="issue"),
    ImportPhase(
        "card",
        ("tasks", "projects", "task_issues", "task_dependencies", "task_supersessions", "task_retry_heads"),
        record_type="task",
    ),
    ImportPhase("card_comments", ("task_comments", "issue_comments", "product_comments")),
    ImportPhase("closure", ("tasks", "issues", "products")),
    ImportPhase("order", ("tasks",)),
    ImportPhase(
        "sprints",
        (
            "sprints",
            "projects",
            "repositories",
            "sprint_repositories",
            "sprint_issues",
            "sprint_projects",
            "sprint_resumes",
            "sprint_current_tasks",
            "sprint_budget_events",
            "sprint_e2e_charges",
        ),
    ),
    ImportPhase("sprint_comments", ("sprint_comments",)),
    ImportPhase("sprint_close", ("sprints", "sprint_decisions")),
    ImportPhase("origin_returns", ("origin_returns",)),
    ImportPhase("owner_events", ("owner_events",)),
    ImportPhase("po_sql", ("po_sessions", "po_turns", "po_feed", "po_requests")),
)

NOT_IMPORTED: frozenset[str] = frozenset()


def phase_rank(name: str) -> int:
    """The position of the phase `name` in the import order."""
    for rank, phase in enumerate(IMPORT_PHASES):
        if phase.name == name:
            return rank
    raise KeyError(f"no board import phase is named {name!r}")


def record_rank(record_type: str) -> int:
    """The position of the phase that writes a record of `record_type`; an unknown one counts as a card."""
    for rank, phase in enumerate(IMPORT_PHASES):
        if phase.record_type and phase.record_type == (record_type or "task"):
            return rank
    return phase_rank("card")


@dataclass(frozen=True)
class ForeignKeyEdge:
    """One foreign key of the schema, child table to parent table."""

    child: str
    parent: str
    name: str
    #: `DEFERRABLE INITIALLY DEFERRED`: checked at commit, so any order in the transaction satisfies it.
    deferred: bool


def foreign_key_edges(metadata: Any) -> list[ForeignKeyEdge]:
    """Every foreign key of `metadata`, named or not, as child-to-parent edges."""
    edges: list[ForeignKeyEdge] = []
    for table in metadata.sorted_tables:
        for constraint in table.foreign_key_constraints:
            edges.append(
                ForeignKeyEdge(
                    child=table.name,
                    parent=constraint.referred_table.name,
                    name=constraint.name or f"{table.name}({', '.join(constraint.column_keys)})",
                    deferred=bool(constraint.deferrable)
                    and str(constraint.initially or "").upper() == "DEFERRED",
                )
            )
    return edges


def order_violations(
    metadata: Any,
    phases: Iterable[ImportPhase] = IMPORT_PHASES,
    not_imported: frozenset[str] = NOT_IMPORTED,
) -> list[str]:
    """What the import order gets wrong against `metadata`'s tables and foreign keys.

    Every table is either written by a phase or named as not imported. For an immediate foreign key the
    parent's first phase is no later than any phase that writes the child; within one phase the writer
    orders its own statements.
    """
    phases = tuple(phases)
    first: dict[str, int] = {}
    writers: dict[str, list[int]] = {}
    for rank, phase in enumerate(phases):
        for table in phase.tables:
            first.setdefault(table, rank)
            writers.setdefault(table, []).append(rank)
    problems: list[str] = []
    tables = set(metadata.tables)
    for table in sorted(tables - set(first) - not_imported):
        problems.append(f"{table}: not placed in the import order and not named as not imported")
    for table in sorted(set(first) & not_imported):
        problems.append(f"{table}: both placed in the import order and named as not imported")
    for table in sorted((set(first) | not_imported) - tables):
        problems.append(f"{table}: named by the import order but not a schema table")
    for edge in foreign_key_edges(metadata):
        if edge.deferred or edge.child not in first or edge.parent not in first:
            continue
        for rank in writers[edge.child]:
            if first[edge.parent] > rank:
                problems.append(
                    f"{edge.name}: {edge.child} is written in phase {phases[rank].name!r} before its "
                    f"parent {edge.parent} is first written in phase {phases[first[edge.parent]].name!r}"
                )
    return problems


__all__ = [
    "IMPORT_PHASES",
    "NOT_IMPORTED",
    "ForeignKeyEdge",
    "ImportPhase",
    "foreign_key_edges",
    "order_violations",
    "phase_rank",
    "record_rank",
]
