"""Card marker comments of the board host: `report`, `verdict` and `decide` as rendered events."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from ummanu.board.backend import entity_number
from ummanu.board.events import BoardEventPending, MutationEventTransaction, event_id, render_marker_comment
from ummanu.board.host import MarkerComment, MutationResult
from ummanu.board.host_protocol.records import _card, _comment_saved
from ummanu.board.models import MARKER_EVENT_KINDS, Card, EntityKind, Event, EventKind, RelatedRefs
from ummanu.board.transitions import BoardProtocolError
from ummanu.tasks import TaskReader


class CardMarkerMixin:
    """One marker comment per staged occurrence, and the recovery of a pending one."""

    def marker_comment(self, operation: MarkerComment) -> MutationResult:
        """Render one staged control-plane Card event as its marker comment."""
        if self.canon is None:
            raise BoardProtocolError("Card marker comments require a configured data directory")
        with self.canon.audit.marker_comment_lock(operation.ref):
            request_id = self._request_id(operation.request_id, "card-marker")
            existing = self.canon.event(request_id)
            replayed = existing is not None
            if existing is not None:
                self._require_marker_operation(existing, operation)
                current = self.read(EntityKind.CARD, operation.ref)
                if not isinstance(current, Card):
                    raise BoardProtocolError("Card marker comment resolved a non-Card entity")
                if self.canon.committed(request_id) is not None:
                    return MutationResult(current, existing, replayed=True)
                event = existing
            else:
                if operation.fresh_admission is not None:
                    operation.fresh_admission()
                current = self.read(EntityKind.CARD, operation.ref)
                if not isinstance(current, Card):
                    raise BoardProtocolError("Card marker comment resolved a non-Card entity")
                related = operation.related_refs
                if current.sprint_ref and current.sprint_ref not in related.refs:
                    related = RelatedRefs(related.refs + (current.sprint_ref,))
                # The staged ordinal distinguishes this occurrence from older matching comments.
                preview = self._marker_event(current, operation, related, request_id)
                content = self.render_marker(preview)
                owner = self.canon.audit.pending_marker_owner(operation.ref, content, request_id=request_id)
                if owner is not None:
                    raise BoardEventPending(
                        "an earlier identical Card marker occurrence is pending; "
                        f"reconcile request {owner} first"
                    )
                occurrence = self._marker_occurrences(operation.ref, content) + 1
                event = self._marker_event(
                    current,
                    operation,
                    related,
                    request_id,
                    marker_occurrence=occurrence,
                )

            content = self.render_marker(event)

            def effect() -> None:
                # Re-read before comment, `_card` refusing a non-Card; post-write transport failure is
                # uncertain.
                task = TaskReader(self.client).show(operation.ref)
                _card(task)
                task_id = self._card_task_id(task)
                try:
                    reply = self.client.call(
                        "createComment",
                        task_id=task_id,
                        user_id=0,
                        content=content,
                    )
                except Exception as exc:
                    # Only unavailable transport can hide an applied effect.
                    from ummanu.kernel.errors import TaskError

                    if isinstance(exc, TaskError) and exc.code == "backend_unavailable":
                        return
                    raise
                if not _comment_saved(reply):
                    raise BoardProtocolError("board store rejected the Card marker comment")

            def confirm() -> Card:
                task = TaskReader(self.client).show(operation.ref)
                if not self._marker_is_proven(event, task):
                    raise BoardProtocolError("Card marker comment is not proven on the board store")
                return _card(task)

            entity = MutationEventTransaction(
                self.canon,
                request_id=request_id,
                event=event,
            ).execute(effect, confirm=confirm)
            return MutationResult(entity, event, replayed=replayed)

    def recover_marker_comment(self, request_id: str) -> MutationResult:
        """Publish a pending marker only after its exact rendered comment exists."""
        if self.canon is None:
            raise BoardProtocolError("Card marker recovery requires a configured data directory")
        event = self.canon.event(request_id)
        if event is None or event.entity_kind is not EntityKind.CARD:
            raise BoardProtocolError("pending event is not a recoverable Card marker occurrence")
        with self.canon.audit.marker_comment_lock(event.ref):
            event = self.canon.event(request_id)
            if event is None or event.entity_kind is not EntityKind.CARD:
                raise BoardProtocolError("pending event is not a recoverable Card marker occurrence")
            if event.kind not in MARKER_EVENT_KINDS:
                raise BoardProtocolError("pending event is not a recoverable Card marker occurrence")
            self.render_marker(event)
            task = TaskReader(self.client).show(event.ref)
            if not self._marker_is_proven(event, task):
                raise BoardProtocolError("pending Card marker comment is not proven on the board store")
            entity = self.read(EntityKind.CARD, event.ref)
            if not isinstance(entity, Card):
                raise BoardProtocolError("pending Card marker comment resolved a non-Card entity")
            self.canon.commit(request_id, event)
            return MutationResult(entity, event)

    @staticmethod
    def _card_task_id(task: dict[str, Any]) -> int:
        """The card's number, read through the one identity parser rather than one prefix.

        A literal identity prefix here once answered `None` for every card another store word
        normalized, so `report`, `verdict` and `decide` refused while the reader that produced
        the identity worked (`board/backend.py`).
        """
        task_id = entity_number("task", task.get("id"))
        if task_id is None:
            raise BoardProtocolError("board store returned an invalid Card")
        return task_id

    @staticmethod
    def _marker_is_proven(event: Event, task: dict[str, Any]) -> bool:
        """Whether the board has the precise marker occurrence event staged.

        Earlier protocol events did not retain an occurrence witness; they stay readable as historical
        records, while every new occurrence requires its staged matching-row ordinal.
        """
        content = CardMarkerMixin.render_marker(event)
        matching = sum(
            str(comment.get("body") or "") == content
            for comment in task.get("comments", [])
            if isinstance(comment, dict)
        )
        occurrence = event.data.get("marker_occurrence")
        if occurrence is None:
            return matching > 0
        if not isinstance(occurrence, int) or isinstance(occurrence, bool) or occurrence < 1:
            raise BoardProtocolError("Card marker event has an invalid occurrence witness")
        return matching >= occurrence

    def _marker_occurrences(self, ref: str, content: str) -> int:
        task = TaskReader(self.client).show(ref)
        return sum(
            str(comment.get("body") or "") == content
            for comment in task.get("comments", [])
            if isinstance(comment, dict)
        )

    @staticmethod
    def render_marker(event: Event) -> str:
        """Render the established marker grammar from complete typed data."""
        try:
            return render_marker_comment(event)
        except ValueError as exc:
            raise BoardProtocolError(str(exc)) from None

    @classmethod
    def _marker_event(
        cls,
        card: Card,
        operation: MarkerComment,
        related: RelatedRefs,
        request_id: str,
        *,
        marker_occurrence: int | None = None,
    ) -> Event:
        data = dict(operation.data)
        data["request_related_refs"] = list(operation.related_refs.refs)
        if marker_occurrence is not None:
            data["marker_occurrence"] = marker_occurrence
        identity = {
            "request_id": request_id,
            "kind": operation.kind.value,
            "ref": card.ref,
            "actor": [operation.actor.role, operation.actor.id, operation.actor.head_run_ref],
            "reason": operation.reason,
            "related_refs": list(related.refs),
            "data": data,
        }
        event = Event(
            event_id(identity),
            operation.kind,
            EntityKind.CARD,
            card.ref,
            operation.actor,
            operation.reason,
            datetime.now(UTC),
            related,
            data=data,
        )
        # Validate before staging so malformed payloads cannot consume request ids.
        cls.render_marker(event)
        return event

    @staticmethod
    def _require_marker_operation(existing: Event, operation: MarkerComment) -> None:
        data = dict(operation.data)
        request_related = existing.data.get("request_related_refs")
        if request_related != list(operation.related_refs.refs):
            raise ValueError("request id belongs to another operation or payload")
        if (
            existing.kind is not operation.kind
            or existing.entity_kind is not EntityKind.CARD
            or existing.ref != operation.ref
            or existing.actor != operation.actor
            or existing.reason != operation.reason
        ):
            raise ValueError("request id belongs to another operation or payload")
        expected_data = {
            key: value
            for key, value in existing.data.items()
            if key not in {"request_related_refs", "marker_occurrence"}
        }
        # Admission is mutable; check the stable decision owner first.
        if existing.kind is EventKind.CARD_DECIDED and "assessment_visit" not in data:
            expected_data.pop("assessment_visit", None)
        if expected_data != data:
            raise ValueError("request id belongs to another operation or payload")
        CardMarkerMixin.render_marker(existing)
