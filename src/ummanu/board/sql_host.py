"""The normalized BoardHost over the board store client: entity reads and Card transitions."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ummanu.board.card_transitions import card_transition
from ummanu.board.events import BoardEventCanon, MutationEventTransaction, event_id
from ummanu.board.host import MutationResult, TransitionRequest
from ummanu.board.host_protocol.card_markers import CardMarkerMixin
from ummanu.board.host_protocol.product_issues import ProductIssueMixin
from ummanu.board.host_protocol.records import _card, _issue, _product, _product_id, _sprint
from ummanu.board.host_protocol.sprints import SprintTransitionMixin
from ummanu.board.legacy_codec import positive_int as _positive_int
from ummanu.board.models import BoardEntity, Card, CardState, EntityKind, Event, EventKind, RelatedRefs
from ummanu.board.task_protocol.rows import _target_column_id, project_card_by_reference
from ummanu.board.task_routing import ACTIVE_STATES
from ummanu.board.tick_snapshot import select_cards, select_sprints
from ummanu.board.transitions import BoardProtocolError
from ummanu.dispatch.ownership import reference_lock
from ummanu.product_issues import ProductIssueStore
from ummanu.sprints import SprintReader
from ummanu.tasks import TaskReader, task_audit_for

if TYPE_CHECKING:
    from ummanu.board.sql_cards import SqlCardClient


class SqlBoardHost(ProductIssueMixin, SprintTransitionMixin, CardMarkerMixin):
    """Translate the board store's readers and lifecycle edges at the normalized host seam."""

    def __init__(
        self,
        client: SqlCardClient,
        *,
        data_dir: str | None = None,
        instance: str | None = None,
        audit: Any | None = None,
    ) -> None:
        self.client = client
        self.data_dir = data_dir
        self.instance = instance
        # The typed canon follows this host's own client and never the data directory: with no audit
        # handed in it is the card audit, `requests`/`board_events` (`docs/BOARD_STORE.md` §7.3).
        # Sprint and Product/Issue callers hand in the same audit.
        self.canon = (
            BoardEventCanon(audit or task_audit_for(client, data_dir)) if data_dir is not None else None
        )

    def read(self, kind: EntityKind, ref: str) -> BoardEntity:
        if kind is EntityKind.CARD:
            return _card(TaskReader(self.client).show(ref))
        if kind is EntityKind.SPRINT:
            return _sprint(SprintReader(self.client, data_dir=self.data_dir).show(ref))
        store = self._product_issues()
        if kind is EntityKind.PRODUCT:
            return _product(store.show_product(_product_id(ref)))
        if kind is EntityKind.ISSUE:
            return _issue(store.show_issue(ref))
        raise BoardProtocolError(f"unknown entity kind {kind!r}")

    def list(self, kind: EntityKind) -> Sequence[BoardEntity]:
        if kind is EntityKind.CARD:
            return tuple(
                _card(record)
                for record in select_cards(TaskReader(self.client))
                if record.get("record_type") not in {"issue", "product"}
            )
        if kind is EntityKind.SPRINT:
            return tuple(
                _sprint(record)
                for record in select_sprints(SprintReader(self.client, data_dir=self.data_dir), create=False)
            )
        store = self._product_issues()
        if kind is EntityKind.PRODUCT:
            return tuple(_product(record) for record in store.list_products())
        if kind is EntityKind.ISSUE:
            return tuple(_issue(record) for record in store.list_issues(include_closed=True))
        raise BoardProtocolError(f"unknown entity kind {kind!r}")

    def transition(
        self,
        operation: TransitionRequest,
        *,
        finish: Callable[[Card], None] | None = None,
    ) -> MutationResult:
        """Fence direct Card callers as well as the TaskWriter facade."""
        if operation.kind is not EntityKind.CARD or self.data_dir is None:
            return self._transition(operation, finish=finish)
        with (
            reference_lock(self.data_dir, operation.ref),
            (
                reference_lock(self.data_dir, "capacity", lane="admission")
                if operation.target in ACTIVE_STATES
                else contextlib.nullcontext()
            ),
        ):
            return self._transition(operation, finish=finish)

    def _transition(
        self,
        operation: TransitionRequest,
        *,
        finish: Callable[[Card], None] | None = None,
    ) -> MutationResult:
        """Move one Card along a declared, role-authorized lifecycle edge.

        The order is the contract: validate the live Card and the caller's authority for its edge, stage
        the exact event this occurrence will publish, perform the single column operation, confirm it on
        the board, then commit that event. Only a failure before the column operation owes the journal
        nothing; once it has returned, every later failure owes the caller a repair and keeps the pending
        event that names it.

        ``finish`` is the caller's own idempotent board work for this same edge. It runs once the target
        is proven, never on a replay of an already committed occurrence, and never before the column
        effect.
        """
        if operation.kind is EntityKind.SPRINT:
            return self._transition_sprint(operation)
        if operation.kind is EntityKind.ISSUE:
            return self._transition_issue(operation)
        if operation.kind is EntityKind.PRODUCT:
            return self._transition_product(operation)
        if operation.kind is not EntityKind.CARD:
            self._migration_pending("transition", operation.kind)
        if self.canon is None:
            raise BoardProtocolError("Card transitions require a configured data directory")
        if not isinstance(operation.target, CardState):
            raise BoardProtocolError("Card transitions require a CardState target")
        request_id = operation.request_id or f"card-transition-{uuid.uuid4().hex}"
        existing = self.canon.event(request_id)
        if existing is not None:
            if (
                existing.entity_kind is not EntityKind.CARD
                or existing.ref != operation.ref
                or existing.actor != operation.actor
                or existing.reason != operation.reason
                or existing.target_state != operation.target.value
                or existing.data != operation.data
            ):
                raise ValueError("request id belongs to another operation or payload")
            event = existing
        else:
            event = None
        current = self.read(EntityKind.CARD, operation.ref)
        if not isinstance(current, Card):
            raise BoardProtocolError("Card transition resolved a non-Card entity")
        # Committed history is not a lease on current state; do not write again.
        if event is not None and self.canon.committed(request_id) is not None:
            return MutationResult(current, event)
        if event is None:
            declaration = card_transition(operation.actor.role, current.state, operation.target)
            related = operation.related_refs
            if current.sprint_ref and current.sprint_ref not in related.refs:
                # Every Card transition includes its sprint ref.
                related = RelatedRefs(related.refs + (current.sprint_ref,))
            event = self._event(current, declaration.event_kind, operation, related, request_id)

        def confirm() -> Card:
            entity = self.read(EntityKind.CARD, operation.ref)
            if not isinstance(entity, Card) or entity.state is not operation.target:
                raise BoardProtocolError("Card transition is not proven on the board store")
            return entity

        def effect() -> None:
            # Re-read before move; post-move confirmation is outside the discard window.
            entity = self.read(EntityKind.CARD, operation.ref)
            if not isinstance(entity, Card):
                raise BoardProtocolError("Card transition resolved a non-Card entity")
            card_transition(operation.actor.role, entity.state, operation.target)
            self._move_card(entity, operation.target)

        entity = MutationEventTransaction(
            self.canon,
            request_id=request_id,
            event=event,
        ).execute(effect, confirm=confirm, finish=finish)
        return MutationResult(entity, event)

    def recover_transition(self, request_id: str) -> MutationResult:
        """Commit a pending Card event only after its exact target is live.

        This deliberately never calls ``moveTaskPosition``: a pending event is evidence of an attempted
        effect, not authority to attempt it again.
        """
        if self.canon is None:
            raise BoardProtocolError("Card transition recovery requires a configured data directory")
        event = self.canon.event(request_id)
        if event is None:
            raise BoardProtocolError("pending Card transition was not found")
        if event.entity_kind is not EntityKind.CARD or event.target_state is None:
            raise BoardProtocolError("pending event is not a recoverable Card transition")
        try:
            target = CardState(event.target_state)
        except ValueError as exc:
            raise BoardProtocolError("pending Card transition has an invalid target") from exc
        entity = self.read(EntityKind.CARD, event.ref)
        if not isinstance(entity, Card) or entity.state is not target:
            raise BoardProtocolError("pending Card transition is not proven on the board store")
        self.canon.commit(request_id, event)
        return MutationResult(entity, event)

    @staticmethod
    def _request_id(request_id: str | None, prefix: str) -> str:
        result = request_id or f"{prefix}-{uuid.uuid4().hex}"
        if not isinstance(result, str) or not result.strip():
            raise ValueError("request id must not be empty")
        return result

    def _move_card(self, card: Card, target: CardState) -> None:
        reader = TaskReader(self.client)
        board_id, columns, _ = reader._board()
        column_id = _target_column_id(columns, target.value)
        if column_id is None:
            raise BoardProtocolError("board schema is invalid")
        raw = project_card_by_reference(self.client, board_id, card.ref)
        if not isinstance(raw, dict):
            raise BoardProtocolError("Card was not found")
        swimlane_id = _positive_int(raw.get("swimlane_id")) or 0
        task_id = _positive_int(raw.get("id"))
        if task_id is None:
            raise BoardProtocolError("board store returned an invalid Card")
        if not self.client.call(
            "moveTaskPosition",
            project_id=board_id,
            task_id=task_id,
            column_id=column_id,
            position=1,
            swimlane_id=swimlane_id,
        ):
            raise BoardProtocolError("board store rejected the Card transition")

    @staticmethod
    def _event(
        card: Card,
        kind: EventKind,
        operation: TransitionRequest,
        related: RelatedRefs,
        request_id: str,
    ) -> Event:
        """Build the one complete occurrence this request publishes.

        The id is derived from the request and its exact payload, so a retry of the same request names
        the same occurrence and a different payload can never borrow it.
        """
        identity = {
            "request_id": request_id,
            "kind": kind.value,
            "ref": card.ref,
            "actor": [operation.actor.role, operation.actor.id, operation.actor.head_run_ref],
            "reason": operation.reason,
            "related_refs": list(related.refs),
            "source": card.state.value,
            "target": operation.target.value,
            "data": operation.data,
        }
        return Event(
            event_id(identity),
            kind,
            EntityKind.CARD,
            card.ref,
            operation.actor,
            operation.reason,
            datetime.now(UTC),
            related,
            card.state.value,
            operation.target.value,
            dict(operation.data),
        )

    def _product_issues(self) -> ProductIssueStore:
        if self.data_dir is None or self.instance is None:
            raise BoardProtocolError(
                "Product/Issue reads require the configured data and instance directories"
            )
        return ProductIssueStore(self.client, data_dir=self.data_dir, instance=self.instance)

    @staticmethod
    def _migration_pending(operation: str, kind: EntityKind) -> None:
        raise BoardProtocolError(
            f"SqlBoardHost {operation} for {kind.value} is not migrated; "
            "use the established writer until its migration card preserves its audit semantics"
        )
