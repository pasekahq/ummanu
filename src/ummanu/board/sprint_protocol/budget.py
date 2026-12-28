"""Sprint budget writes: manual e2e charges, the e2e budget, recorded usage, the hard stop and resume."""

from __future__ import annotations

import json
import uuid
from typing import Any

from ummanu.board import e2e_budget as sprint_e2e, owner_events
from ummanu.board.audit_contract import require_claim
from ummanu.board.models import SprintState
from ummanu.board.sprint_protocol.fields import _budget_json, _sprint_number, _timestamp
from ummanu.board.sprint_protocol.shared import _sql_atomic
from ummanu.board.sprint_read import (
    BUDGET_EVENT_TYPES,
    BUDGET_RECORDED_EVENT_TYPES,
    BUDGET_UNCHARGED_FIELD,
    RESUME_FIELDS,
    SprintBudget,
    SprintResume,
)
from ummanu.board.sprint_write import SprintWriteSnapshot
from ummanu.board.task_protocol.rows import _digest, _now
from ummanu.kernel.errors import TaskError


class SprintBudgetMixin:
    """Sprint budget writes: manual e2e charges, the e2e budget, recorded usage, the hard stop and resume."""

    def charge_manual_e2e(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        card: str,
        run: str | None = None,
        stand_intent: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """PO only: charge a GitHub run or physical stand intent once against an open sprint.

        A stand intent binds permanently to one sprint and card and proves no provisioning or execution.
        """
        self._role(role, {"po"}, actor=actor)
        if (run is None) == (stand_intent is None):
            raise TaskError("validation", "give exactly one of --run or --stand-intent", 2)
        run_id = sprint_e2e.manual_run_id(run) if run is not None else None
        if stand_intent is not None:
            stand_intent = sprint_e2e.stand_intent_id(stand_intent)
        card = str(card or "").strip()
        if not card:
            raise TaskError("validation", "--card names the card the run belongs to; it is empty", 2)
        return self._charge_manual_e2e_atomic(
            role=role,
            actor=actor,
            reference=reference,
            run_id=run_id,
            stand_intent=stand_intent,
            card=card,
            request_id=request_id
            or (
                f"e2e-charge-stand-intent-{stand_intent}"
                if stand_intent is not None
                else f"e2e-charge-{run_id}"
            ),
        )

    @_sql_atomic
    def record_budget(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        event_type: str,
        request_id: str | None = None,
        source_event_id: str = "",
    ) -> dict[str, Any]:
        self._role(role, {"po", "dispatcher", "steward"}, actor=actor)
        if event_type not in BUDGET_RECORDED_EVENT_TYPES:
            raise TaskError("validation", "unknown budget event type " + repr(event_type), 2)
        # Both families are recorded here; an uncharged type can never reach the hard limit, so it never
        # takes the typed hard-stop edge below.
        charged = event_type in BUDGET_EVENT_TYPES
        request_id = request_id or str(uuid.uuid4())
        existing = self.audit.committed_event(request_id) or self.audit.pending_event(request_id)
        if existing is not None:
            if existing.get("record_type") == "board.protocol_event":
                raise TaskError(
                    "validation",
                    "request id belongs to a typed Sprint lifecycle occurrence; retry its protocol recovery",
                    2,
                )
            payload = existing.get("payload") if isinstance(existing.get("payload"), dict) else {}
            require_claim(
                existing,
                kind="budget_recorded",
                reference=reference,
                identity={"event_type": event_type, "source_event_id": source_event_id or None},
            )
            if bool(payload.get("hard_limit_stop")):
                return self._finish_hard_budget(
                    role=role,
                    actor=actor,
                    reference=reference,
                    event_type=event_type,
                    request_id=request_id,
                    source_event_id=source_event_id,
                    event=existing,
                )
            return (
                self._committed("budget_recorded", existing)
                if self.audit.committed_event(request_id)
                else self._pending("budget_recorded", existing)
            )
        before_document = self.reader.show(reference)
        before = SprintWriteSnapshot.from_document(before_document, thresholds=self.thresholds)
        before_budget = before.budget
        hard_stop = (
            charged
            and before.state is SprintState.OPEN
            and before_budget.total + 1 >= self.thresholds["hard"]
        )
        if hard_stop:
            counts = dict(before_budget.by_type)
            counts[event_type] += 1
            budget = SprintBudget.from_legacy({"by_type": counts}, thresholds=self.thresholds)
            event = self._event(
                "budget_recorded",
                role,
                actor,
                reference,
                request_id,
                {
                    "event_type": event_type,
                    "source_event_id": source_event_id or None,
                    "hard_limit_stop": True,
                    "budget": {"by_type": dict(budget.by_type)},
                },
                before,
            )
            self.audit.stage(request_id, event)
            return self._finish_hard_budget(
                role=role,
                actor=actor,
                reference=reference,
                event_type=event_type,
                request_id=request_id,
                source_event_id=source_event_id,
                event=event,
            )

        def mutation(sprint: SprintWriteSnapshot) -> None:
            budget = sprint.budget
            if charged:
                counts = dict(budget.by_type)
                counts[event_type] += 1
                normalized = SprintBudget.from_legacy({"by_type": counts}, thresholds=self.thresholds)
                values = {"sprint_budget": _budget_json(normalized.to_document())}
            else:
                uncharged = dict(budget.uncharged)
                uncharged[event_type] += 1
                values = {
                    BUDGET_UNCHARGED_FIELD: json.dumps(uncharged, sort_keys=True, separators=(",", ":"))
                }
            self.client.call("saveTaskMetadata", task_id=_sprint_number(sprint), values=values)

        return self._write(
            "budget_recorded",
            role,
            actor,
            reference,
            request_id,
            {
                "event_type": event_type,
                "source_event_id": source_event_id or None,
                "hard_limit_stop": False,
            },
            mutation,
        )

    def _finish_hard_budget(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        event_type: str,
        request_id: str,
        source_event_id: str,
        event: dict[str, Any],
    ) -> dict[str, Any]:
        """Finish one hard charge and its stopped state as one host-owned effect.

        The generic charge owns the request and is staged first, but publishes only after the typed
        hard-stop occurrence persisted the budget and the stopped state and committed.
        """
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if (
            event.get("kind") != "budget_recorded"
            or event.get("ref") != reference
            or event.get("actor") != {"role": role, "id": actor}
            or payload.get("event_type") != event_type
            or payload.get("source_event_id") != (source_event_id or None)
            or payload.get("hard_limit_stop") is not True
        ):
            raise TaskError("validation", "request id belongs to another operation or payload", 2)
        stored_budget = payload.get("budget") if isinstance(payload.get("budget"), dict) else {}
        by_type = stored_budget.get("by_type") if isinstance(stored_budget.get("by_type"), dict) else None
        if by_type is None or set(by_type) != set(BUDGET_EVENT_TYPES):
            raise TaskError("audit_pending", "hard-budget record lacks its normalized budget", 4)
        counts = tuple(sorted((name, value) for name, value in by_type.items()))
        if any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for _name, value in counts):
            raise TaskError("audit_pending", "hard-budget record has an invalid normalized budget", 4)
        try:
            self._transition_host(
                role=role,
                actor=actor,
                reference=reference,
                target="stopped",
                reason="budget hard limit reached",
                request_id=request_id + ":typed-hard-stop",
                budget_by_type=counts,
            )
        except TaskError:
            # A generic charge may wait only on the exact typed occurrence that owns the state effect.
            # If none survived, neither record is kept, or the request would be stranded once another
            # command changes the sprint's state.
            typed_request_id = request_id + ":typed-hard-stop"
            if self.audit.event(typed_request_id) is None:
                self.audit.discard(request_id, event)
            raise
        result = (
            self._committed("budget_recorded", event)
            if self.audit.committed_event(request_id)
            else self._pending("budget_recorded", event)
        )
        self._record_hard_stop(
            role=role,
            actor=actor,
            reference=reference,
            request_id=request_id,
            budget_event_id=str(event.get("event_id") or ""),
            event_type=event_type,
            source_event_id=source_event_id,
        )
        # Once per charge that stopped the sprint, in this transaction.
        owner_events.record(
            owner_events.SPRINT_STOPPED,
            reference,
            f"{reference} was stopped: its budget reached the hard limit ({event_type} charged)",
            f"{owner_events.SPRINT_STOPPED}:{reference}:{request_id}",
            to=self.client,
        )
        # Read after the typed transition, so the caller sees the stopped row.
        result["sprint"] = self.reader.show(reference)
        return result

    def _record_hard_stop(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        request_id: str,
        budget_event_id: str,
        event_type: str,
        source_event_id: str,
    ) -> None:
        """Record the state transition separately from the charge that caused it."""
        stop_request_id = request_id + ":budget-hard-stop"
        if self.audit.committed_event(stop_request_id) is not None:
            return
        sprint_document = self.reader.show(reference)
        sprint = SprintWriteSnapshot.from_document(sprint_document, thresholds=self.thresholds)
        event = self._event(
            "budget_hard_stopped",
            role,
            actor,
            reference,
            stop_request_id,
            {
                "reason": "budget_hard_limit",
                "budget_event_id": budget_event_id or None,
                "event_type": event_type,
                "source_event_id": source_event_id or None,
            },
            sprint,
        )
        self.audit.stage(stop_request_id, event)
        self._record("budget_hard_stopped", event)

    def resume(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        entry: dict[str, Any],
        request_id: str | None = None,
        delivery_id: str = "",
        through_event: str = "",
    ) -> dict[str, Any]:
        self._role(role, {"po", "dispatcher", "observer", "steward"}, actor=actor)
        try:
            normalized = SprintResume.from_legacy(entry, required=True, now=_now)
        except ValueError as exc:
            raise TaskError("validation", str(exc), 2) from None
        if normalized is None:
            raise TaskError("validation", "resume entry must be a JSON object", 2)
        if _timestamp(normalized.recorded_at) is None:
            raise TaskError("validation", "resume recorded_at must include a timezone", 2)
        delivery_id = delivery_id.strip()
        through_event = through_event.strip()
        if bool(delivery_id) != bool(through_event):
            raise TaskError(
                "validation",
                "resume delivery acknowledgement requires both delivery_id and through_event",
                2,
            )
        if (delivery_id or through_event) and role != "observer":
            raise TaskError("role_forbidden", "only an observer resume can acknowledge delivery", 3)
        # A resume moves the sprint's acknowledgement cursor, so the observer must be this sprint's.
        request_id = request_id or str(uuid.uuid4())
        self._guard_observer_identity(
            role=role,
            actor=actor,
            reference=reference,
            request_id=request_id,
        )

        try:
            return self._resume_atomic(
                role=role,
                actor=actor,
                reference=reference,
                normalized=normalized,
                request_id=request_id,
                delivery_id=delivery_id,
                through_event=through_event,
            )
        except TaskError as exc:
            self._channel_denial(
                exc, role, actor, reference, request_id, json.dumps(normalized.to_document(), sort_keys=True)
            )
            raise

    @_sql_atomic
    def _resume_atomic(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        normalized: SprintResume,
        request_id: str,
        delivery_id: str,
        through_event: str,
    ) -> dict[str, Any]:
        def mutation(sprint: SprintWriteSnapshot) -> None:
            self._validate_po_step(reference, normalized)
            self.client.call(
                "saveTaskMetadata",
                task_id=_sprint_number(sprint),
                values={"sprint_resume": json.dumps(normalized.to_document(), separators=(",", ":"))},
            )
            self.client.call(
                "createComment",
                task_id=_sprint_number(sprint),
                user_id=0,
                content="[sprint:resume]\n" + normalized.selected_step,
            )

        # `recorded_at` defaults to the time of the call, so a retry does not repeat it.
        content = {key: value for key, value in normalized.to_document().items() if key != "recorded_at"}
        payload: dict[str, Any] = {
            "fields": list(RESUME_FIELDS),
            "resume_sha256": _digest(json.dumps(content, sort_keys=True)),
        }
        if delivery_id:
            payload.update({"delivery_id": delivery_id, "through_event": through_event})
        identity = {**payload, "delivery_id": delivery_id or None, "through_event": through_event or None}
        return self._write(
            "resume_recorded", role, actor, reference, request_id, payload, mutation, identity=identity
        )
