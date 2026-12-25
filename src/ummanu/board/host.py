"""Backend-neutral host contract for normalized board entities."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from ummanu.board.marker_payload import MarkerPayload, marker_payload_from_data
from ummanu.board.models import (
    MARKER_EVENT_KINDS,
    Actor,
    BoardEntity,
    EntityKind,
    EntityRef,
    Event,
    EventKind,
    RelatedRefs,
)
from ummanu.board.transitions import LifecycleState


@dataclass(frozen=True, slots=True)
class Create:
    entity: BoardEntity
    actor: Actor
    reason: str
    related_refs: RelatedRefs = field(default_factory=RelatedRefs)
    request_id: str | None = None


_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_DESCRIPTION_APPEND_KEYS = ("body_sha256", "description_sha256_was", "description_sha256")


@dataclass(frozen=True, slots=True)
class DescriptionAppend:
    """The evidence of a block appended to an Issue description, whose old text stays byte for byte.

    The digests identify the request: once the block is on the board, the description alone cannot tell a
    replay from a second append.
    """

    body_sha256: str
    description_sha256_was: str
    description_sha256: str

    def __post_init__(self) -> None:
        for name in _DESCRIPTION_APPEND_KEYS:
            value = getattr(self, name)
            if not isinstance(value, str) or not _SHA256.fullmatch(value):
                raise ValueError(f"description append {name} must be a SHA-256 hex digest")
        if self.description_sha256 == self.description_sha256_was:
            raise ValueError("description append must change the description")

    def event_data(self) -> dict[str, str]:
        return {name: getattr(self, name) for name in _DESCRIPTION_APPEND_KEYS}

    @classmethod
    def from_event_data(cls, data: object) -> DescriptionAppend:
        if not isinstance(data, dict) or set(data) != set(_DESCRIPTION_APPEND_KEYS):
            raise ValueError("description append evidence must carry exactly its three digests")
        return cls(*(data[name] for name in _DESCRIPTION_APPEND_KEYS))


@dataclass(frozen=True, slots=True)
class DescriptionEdit:
    """The digests before and after a full Issue description replacement."""

    description_sha256_was: str
    description_sha256: str

    def __post_init__(self) -> None:
        for value in (self.description_sha256_was, self.description_sha256):
            if not isinstance(value, str) or not _SHA256.fullmatch(value):
                raise ValueError("description edit evidence must be SHA-256 hex digests")

    def event_data(self) -> dict[str, str]:
        return {
            "description_sha256_was": self.description_sha256_was,
            "description_sha256": self.description_sha256,
        }

    @classmethod
    def from_event_data(cls, data: object) -> DescriptionEdit:
        if not isinstance(data, dict) or set(data) != {"description_sha256_was", "description_sha256"}:
            raise ValueError("description edit evidence must carry exactly its two digests")
        return cls(data["description_sha256_was"], data["description_sha256"])


#: The Issue fields a field edit may replace, in their recorded order.
ISSUE_EDIT_FIELDS = ("github_issue", "issue_kind", "title")


@dataclass(frozen=True, slots=True)
class FieldEdit:
    """The fields of `ISSUE_EDIT_FIELDS` one edit replaces, each with a new value."""

    fields: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.fields or self.fields != tuple(name for name in ISSUE_EDIT_FIELDS if name in self.fields):
            raise ValueError(
                "field edit names github_issue, issue_kind or title, once each and in that order"
            )

    def event_data(self) -> list[str]:
        return list(self.fields)

    @classmethod
    def from_event_data(cls, data: object) -> FieldEdit:
        if not isinstance(data, list):
            raise ValueError("field edit evidence must be a list of field names")  # noqa: TRY004 - preserve the validation error contract
        return cls(tuple(data))


@dataclass(frozen=True, slots=True)
class Replace:
    entity: BoardEntity
    actor: Actor
    reason: str
    related_refs: RelatedRefs = field(default_factory=RelatedRefs)
    request_id: str | None = None
    # The evidence of a description or field edit; an Issue replace without any changes the priority.
    description_append: DescriptionAppend | None = None
    description_edit: DescriptionEdit | None = None
    field_edit: FieldEdit | None = None


@dataclass(frozen=True, slots=True)
class SprintSupplement:
    """The only non-state values a Sprint transition may persist.

    The adapter refuses one that does not belong to the edge, so a transition cannot carry other fields.
    """

    observer: str | None = None
    budget_by_type: tuple[tuple[str, int], ...] = ()

    def __post_init__(self) -> None:
        if self.observer is not None and (not isinstance(self.observer, str) or not self.observer):
            raise ValueError("Sprint observer must be a non-empty string")
        seen: set[str] = set()
        for name, count in self.budget_by_type:
            if not isinstance(name, str) or not name or name in seen:
                raise ValueError("Sprint budget types must be unique non-empty strings")
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                raise ValueError("Sprint budget counts must be non-negative integers")
            seen.add(name)

    def event_data(self) -> dict[str, object]:
        result: dict[str, object] = {}
        if self.observer is not None:
            result["observer"] = self.observer
        if self.budget_by_type:
            result["budget_by_type"] = dict(self.budget_by_type)
        return result


@dataclass(frozen=True, slots=True)
class TransitionRequest:
    kind: EntityKind
    ref: EntityRef
    target: LifecycleState
    actor: Actor
    reason: str
    related_refs: RelatedRefs = field(default_factory=RelatedRefs)
    request_id: str | None = None
    sprint: SprintSupplement | None = None
    # Evidence recorded with the effect, such as an owed attempt outcome a later repair reads back.
    data: dict[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.data, dict):
            raise ValueError("transition data must be an object")  # noqa: TRY004 - preserve the validation error contract


@dataclass(frozen=True, slots=True, init=False)
class MarkerComment:
    """One control-plane comment with its typed marker payload; a dictionary payload is normalized here."""

    ref: EntityRef
    kind: EventKind
    actor: Actor
    reason: str
    payload: MarkerPayload
    related_refs: RelatedRefs
    request_id: str | None
    fresh_admission: Callable[[], None] | None

    def __init__(
        self,
        ref: EntityRef,
        kind: EventKind,
        actor: Actor,
        reason: str,
        data: MarkerPayload | dict[str, object],
        related_refs: RelatedRefs = RelatedRefs(),
        request_id: str | None = None,
        fresh_admission: Callable[[], None] | None = None,
    ) -> None:
        if not isinstance(ref, str) or not ref.strip():
            raise ValueError("marker Card ref must be a non-empty string")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("marker reason must be a non-empty string")
        if kind not in MARKER_EVENT_KINDS:
            raise ValueError("marker comment kind must be a declared control-plane event kind")
        payload = data
        if isinstance(data, dict):
            payload = marker_payload_from_data(kind.value, reason, data)
        object.__setattr__(self, "ref", ref)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "actor", actor)
        object.__setattr__(self, "reason", reason)
        object.__setattr__(self, "payload", payload)
        object.__setattr__(self, "related_refs", related_refs)
        object.__setattr__(self, "request_id", request_id)
        object.__setattr__(self, "fresh_admission", fresh_admission)

    @property
    def data(self) -> dict[str, object]:
        """The payload as board event data."""
        return self.payload.to_event_data()


@dataclass(frozen=True, slots=True)
class MutationResult:
    entity: BoardEntity
    event: Event
    replayed: bool = False
