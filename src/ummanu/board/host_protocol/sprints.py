"""Sprint status edges of the board host."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from ummanu.board.backend import entity_number
from ummanu.board.events import MutationEventTransaction, event_id
from ummanu.board.host import MutationResult, SprintSupplement, TransitionRequest
from ummanu.board.models import EntityKind, Event, EventKind, RelatedRefs, Sprint, SprintState
from ummanu.board.transitions import BoardProtocolError, transition, transition_for
from ummanu.sprints import SprintReader


class SprintTransitionMixin:
    """One checked Sprint transition and the recovery of a pending one."""

    def _transition_sprint(self, operation: TransitionRequest) -> MutationResult:
        """Apply one checked Sprint status edge under one typed event."""
        if self.canon is None:
            raise BoardProtocolError("Sprint transitions require a configured data directory")
        if not isinstance(operation.target, SprintState):
            raise BoardProtocolError("Sprint transitions require a SprintState target")
        self._validate_sprint_supplement(operation)
        request_id = self._request_id(operation.request_id, "sprint-transition")
        current = self.read(EntityKind.SPRINT, operation.ref)
        if not isinstance(current, Sprint):
            raise BoardProtocolError("Sprint transition resolved a non-Sprint entity")
        existing = self.canon.event(request_id)
        if existing is not None:
            if (
                existing.entity_kind is not EntityKind.SPRINT
                or existing.ref != operation.ref
                or existing.actor != operation.actor
                or existing.reason != operation.reason
                or existing.target_state != operation.target.value
                or existing.data != self._sprint_event_data(operation)
                or not self._declared_sprint_event(existing)
            ):
                raise ValueError("request id belongs to another operation or payload")
            if self.canon.committed(request_id) is not None:
                return MutationResult(current, existing)
            event = existing
        else:
            successor, declaration = transition(current, operation.target)
            if not isinstance(successor, Sprint):
                raise BoardProtocolError("Sprint transition resolved an invalid successor")
            related = operation.related_refs
            required = tuple(
                ref for ref in (current.product_ref, *current.issue_refs, *current.card_refs) if ref
            )
            if any(ref not in related.refs for ref in required):
                related = RelatedRefs(related.refs + required)
            event = self._sprint_event(
                declaration.event_kind,
                successor,
                operation.actor,
                operation.reason,
                related,
                request_id,
                source=current.state.value,
                target=operation.target.value,
                data=self._sprint_event_data(operation),
            )

        def effect() -> None:
            live = self.read(EntityKind.SPRINT, operation.ref)
            if not isinstance(live, Sprint):
                raise BoardProtocolError("Sprint transition resolved a non-Sprint entity")
            transition(live, operation.target)
            task_id = self._sprint_task_id(operation.ref)
            supplement = operation.sprint
            # Persist observer before reopen so a refused status write can compensate.
            if supplement is not None and supplement.observer is not None:
                if (
                    self.client.call(
                        "saveTaskMetadata",
                        task_id=task_id,
                        values={"sprint_observer": supplement.observer},
                    )
                    is not True
                ):
                    raise BoardProtocolError("board store rejected Sprint transition")
                if not self._sprint_metadata_matches(task_id, {"sprint_observer": supplement.observer}):
                    raise BoardProtocolError("Sprint transition observer remains incomplete")
            values = {"sprint_status": operation.target.value}
            if supplement is not None and supplement.budget_by_type:
                values["sprint_budget"] = json.dumps(
                    {"by_type": dict(supplement.budget_by_type)},
                    separators=(",", ":"),
                )
            reply = self.client.call("saveTaskMetadata", task_id=task_id, values=values)
            if reply is not True:
                raise BoardProtocolError("board store rejected Sprint transition")

        def confirm() -> Sprint:
            entity = self.read(EntityKind.SPRINT, operation.ref)
            if not isinstance(entity, Sprint) or entity.state is not operation.target:
                raise BoardProtocolError("Sprint transition is not proven on the board store")
            return entity

        entity = MutationEventTransaction(self.canon, request_id=request_id, event=event).execute(
            effect,
            confirm=confirm,
        )
        return MutationResult(entity, event)

    def recover_sprint(self, request_id: str) -> MutationResult:
        """Commit a pending Sprint event once the Sprint is in its target state."""
        if self.canon is None:
            raise BoardProtocolError("Sprint recovery requires a configured data directory")
        event = self.canon.event(request_id)
        if event is None or event.entity_kind is not EntityKind.SPRINT:
            raise BoardProtocolError("pending event is not a recoverable Sprint occurrence")
        if event.target_state is None:
            raise BoardProtocolError("pending Sprint event has no target state")
        try:
            target = SprintState(event.target_state)
        except ValueError as exc:
            raise BoardProtocolError("pending Sprint event has an invalid target") from exc
        entity = self.read(EntityKind.SPRINT, event.ref)
        if not isinstance(entity, Sprint) or entity.state is not target:
            raise BoardProtocolError("pending Sprint transition is not proven on the board store")
        if not self._declared_sprint_event(event):
            raise BoardProtocolError("pending Sprint event has an unsupported lifecycle edge")
        self.canon.commit(request_id, event)
        return MutationResult(entity, event)

    @staticmethod
    def _sprint_data(operation: TransitionRequest) -> dict[str, object]:
        return operation.sprint.event_data() if operation.sprint is not None else {}

    @classmethod
    def _sprint_event_data(cls, operation: TransitionRequest) -> dict[str, object]:
        """The supplement's data plus the refs the caller passed, which a replay must match."""
        data = cls._sprint_data(operation)
        data["request_related_refs"] = list(operation.related_refs.refs)
        return data

    @staticmethod
    def _validate_sprint_supplement(operation: TransitionRequest) -> None:
        supplement = operation.sprint
        if supplement is None:
            return
        if not isinstance(supplement, SprintSupplement):
            raise BoardProtocolError("Sprint transition supplement must be normalized")
        if operation.target is SprintState.OPEN:
            if supplement.budget_by_type:
                raise BoardProtocolError("Sprint reopen cannot persist a budget")
            return
        if operation.target is SprintState.STOPPED:
            if supplement.observer is not None or not supplement.budget_by_type:
                raise BoardProtocolError("Sprint hard stop requires its computed budget only")
            return
        raise BoardProtocolError("Sprint close cannot persist supplementary values")

    def _sprint_task_id(self, ref: str) -> int:
        record = SprintReader(self.client, data_dir=self.data_dir).show(ref, include_cards=False)
        task_id = entity_number("sprint", record.get("id"))
        if task_id is None:
            raise BoardProtocolError("board store returned an invalid Sprint")
        return task_id

    def _sprint_metadata_matches(self, task_id: int, values: dict[str, str]) -> bool:
        actual = self.client.call("getTaskMetadata", task_id=task_id)
        if not isinstance(actual, dict):
            raise BoardProtocolError("board store returned invalid Sprint metadata")
        return all(str(actual.get(key) or "") == value for key, value in values.items())

    @staticmethod
    def _declared_sprint_event(event: Event) -> bool:
        if event.source_state is None or event.target_state is None:
            return False
        try:
            source = SprintState(event.source_state)
            target = SprintState(event.target_state)
        except ValueError:
            return False
        try:
            declaration = transition_for(EntityKind.SPRINT, source, target)
        except BoardProtocolError:
            return False
        return event.kind is declaration.event_kind

    @staticmethod
    def _sprint_event(
        kind: EventKind,
        entity: Sprint,
        actor,
        reason: str,
        related: RelatedRefs,
        request_id: str,
        *,
        source: str | None = None,
        target: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> Event:
        identity = {
            "request_id": request_id,
            "kind": kind.value,
            "entity": [
                entity.ref,
                entity.goal,
                entity.state.value,
                entity.product_ref,
                entity.issue_refs,
                entity.card_refs,
            ],
            "actor": [actor.role, actor.id, actor.head_run_ref],
            "reason": reason,
            "related_refs": list(related.refs),
            "source": source,
            "target": target,
            "data": data or {},
        }
        return Event(
            event_id(identity),
            kind,
            EntityKind.SPRINT,
            entity.ref,
            actor,
            reason,
            datetime.now(UTC),
            related,
            source,
            target,
            data or {},
        )
