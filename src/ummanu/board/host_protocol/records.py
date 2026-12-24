"""Normalized board entities built from reader records and event payloads, and the evidence rules on them."""

from __future__ import annotations

from typing import Any

from ummanu.board.host import ISSUE_EDIT_FIELDS, DescriptionAppend, DescriptionEdit, FieldEdit
from ummanu.board.models import (
    Card,
    CardState,
    GitHubIssueLink,
    Issue,
    IssueState,
    Product,
    ProductState,
    Sprint,
    SprintState,
)
from ummanu.board.task_protocol.rows import _digest
from ummanu.board.transitions import BoardProtocolError


def _product_id(ref: str) -> str:
    prefix = "product:"
    if not ref.startswith(prefix) or not ref[len(prefix) :]:
        raise BoardProtocolError(f"invalid Product ref {ref!r}")
    return ref[len(prefix) :]


def _product(record: dict[str, Any]) -> Product:
    return Product(
        ref=str(record["ref"]),
        title=str(record["title"]),
        state=ProductState.ARCHIVED if bool(record.get("closed")) else ProductState.ACTIVE,
        projects=tuple(str(project) for project in record.get("projects") or ()),
        description=str(record.get("description") or ""),
    )


def _issue(record: dict[str, Any]) -> Issue:
    return Issue(
        ref=str(record["ref"]),
        title=str(record["title"]),
        product_ref=f"product:{record['product']}",
        state=IssueState.CLOSED if bool(record.get("closed")) else IssueState.OPEN,
        priority=str(record.get("priority") or ""),
        issue_kind=str(record.get("kind") or ""),
        description=str(record.get("description") or ""),
        close_reason=record.get("close_reason"),
        github_issue=GitHubIssueLink.from_payload(record["github_issue"]),
    )


def _sprint(record: dict[str, Any]) -> Sprint:
    status = str(record.get("status") or "open")
    try:
        state = SprintState(status)
    except ValueError as exc:
        raise BoardProtocolError(f"invalid Sprint lifecycle state {status!r}") from exc
    return Sprint(
        ref=str(record["ref"]),
        goal=str(record.get("goal") or ""),
        state=state,
        product_ref=f"product:{record['product']}" if record.get("product") else None,
        issue_refs=tuple(str(ref) for ref in record.get("issues") or ()),
        card_refs=tuple(str(card.get("ref")) for card in record.get("cards") or () if isinstance(card, dict)),
    )


def _card(record: dict[str, Any]) -> Card:
    if record.get("record_type") in {"issue", "product"}:
        raise BoardProtocolError(f"{record.get('ref')!r} is not an execution Card")
    state = str(record.get("state") or "")
    try:
        lifecycle = CardState(state)
    except ValueError as exc:
        raise BoardProtocolError(f"invalid Card lifecycle state {state!r}") from exc
    return Card(
        ref=str(record["ref"]),
        title=str(record.get("title") or ""),
        state=lifecycle,
        sprint_ref=str(record["sprint"]) if record.get("sprint") else None,
        description=str(record.get("description") or ""),
    )


def _comment_saved(result: Any) -> bool:
    return result is True or (isinstance(result, int) and not isinstance(result, bool) and result > 0)


def _entity_payload(entity: Product | Issue) -> dict[str, Any]:
    if isinstance(entity, Product):
        return {
            "ref": entity.ref,
            "title": entity.title,
            "state": entity.state.value,
            "projects": list(entity.projects),
            "description": entity.description,
        }
    data = {
        "ref": entity.ref,
        "title": entity.title,
        "product_ref": entity.product_ref,
        "state": entity.state.value,
        "priority": entity.priority,
        "issue_kind": entity.issue_kind,
        "description": entity.description,
        "close_reason": entity.close_reason,
    }
    # Absent rather than null without a link, so the events of Issues without one keep their bytes.
    if entity.github_issue is not None:
        data["github_issue"] = entity.github_issue.payload()
    return data


def _event_data(
    entity: Product | Issue,
    append: DescriptionAppend | None,
    edit: DescriptionEdit | None = None,
    fields: FieldEdit | None = None,
) -> dict[str, Any]:
    """The normalized entity plus explicit description- or field-operation evidence, when present."""
    data = _entity_payload(entity)
    if append is not None:
        data["append"] = append.event_data()
    if edit is not None:
        data["edit"] = edit.event_data()
    if fields is not None:
        data["fields"] = fields.event_data()
        if "github_issue" in fields.fields:
            data.setdefault("github_issue", None)
    return data


def _require_description_append(current: Issue, successor: Issue, append: DescriptionAppend) -> None:
    """Admit the old description byte for byte followed by a non-empty block, and nothing else."""
    kept = (
        successor.title,
        successor.product_ref,
        successor.state,
        successor.priority,
        successor.issue_kind,
        successor.close_reason,
        successor.github_issue,
    ) == (
        current.title,
        current.product_ref,
        current.state,
        current.priority,
        current.issue_kind,
        current.close_reason,
        current.github_issue,
    )
    if (
        not kept
        or len(successor.description) <= len(current.description)
        or not successor.description.startswith(current.description)
        or _digest(current.description) != append.description_sha256_was
        or _digest(successor.description) != append.description_sha256
    ):
        raise BoardProtocolError("Issue replace appends only a non-empty block after the current description")


def _require_description_edit(current: Issue, successor: Issue, edit: DescriptionEdit) -> None:
    from dataclasses import replace

    if (
        replace(successor, description=current.description) != current
        or _digest(current.description) != edit.description_sha256_was
        or _digest(successor.description) != edit.description_sha256
    ):
        raise BoardProtocolError("Issue description edit changes only the exact current description")


def _require_field_edit(current: Issue, successor: Issue, fields: FieldEdit) -> None:
    """Admit new values of exactly the named fields of `ISSUE_EDIT_FIELDS`, and nothing else."""
    from dataclasses import replace

    changed = tuple(name for name in fields.fields if getattr(successor, name) != getattr(current, name))
    if (
        changed != fields.fields
        or replace(successor, **{name: getattr(current, name) for name in ISSUE_EDIT_FIELDS}) != current
        or not successor.title.strip()
        or successor.issue_kind is None
    ):
        raise BoardProtocolError(
            "Issue field edit changes only the named title, kind or GitHub issue to a new value"
        )


def _issue_from_payload(data: dict[str, Any]) -> Issue:
    try:
        return Issue(
            str(data["ref"]),
            str(data["title"]),
            str(data["product_ref"]),
            IssueState(str(data["state"])),
            str(data["priority"]),
            str(data["issue_kind"]),
            str(data.get("description") or ""),
            str(data.get("close_reason") or "") or None,
            GitHubIssueLink.from_payload(data.get("github_issue")),
        )
    except (KeyError, ValueError) as exc:
        raise BoardProtocolError("pending Issue event has invalid normalized evidence") from exc


def _product_from_payload(data: dict[str, Any]) -> Product:
    try:
        projects = data["projects"]
        if not isinstance(projects, list):
            raise TypeError("projects")
        return Product(
            str(data["ref"]),
            str(data["title"]),
            ProductState(str(data["state"])),
            tuple(str(project) for project in projects),
            str(data.get("description") or ""),
        )
    except (KeyError, ValueError) as exc:
        raise BoardProtocolError("pending Product event has invalid normalized evidence") from exc
