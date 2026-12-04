"""Sprint budget writes: manual e2e charges, the e2e budget, recorded usage, the hard stop and resume."""

from __future__ import annotations

import json
import uuid
from typing import Any

from ummanu.board import e2e_budget as sprint_e2e, owner_decisions, owner_events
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
from ummanu.board.task_protocol.rows import _charge_time, _now
from ummanu.kernel.errors import TaskError
from ummanu.tasks import TaskReader


class SprintBudgetMixin:
    """Sprint budget writes: manual e2e charges, the e2e budget, recorded usage, the hard stop and resume."""

    def charge_manual_e2e(
        self, *, role: str, actor: str, reference: str, card: str, run: str | None = None,
        stand_intent: str | None = None, request_id: str | None = None,
    ) -> dict[str, Any]:
        """PO only: charge a GitHub run or physical stand intent once against an open sprint.
        A stand intent binds permanently to one sprint/card and proves no provisioning or execution.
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
            request_id=request_id or (
                f"e2e-charge-stand-intent-{stand_intent}" if stand_intent is not None else f"e2e-charge-{run_id}"
            ),
        )

    @_sql_atomic
    def _charge_manual_e2e_atomic(
        self, *, role: str, actor: str, reference: str, run_id: str | None,
        stand_intent: str | None, card: str, request_id: str,
    ) -> dict[str, Any]:
        if stand_intent is not None:
            # Caller-owned transactions skip the decorator's cross-sprint admission lock.
            self.client._execute("SELECT pg_advisory_xact_lock(%s)", (1_600,))
        self.client._execute("SELECT ref FROM sprints WHERE ref = %s FOR UPDATE", (reference,))
        if TaskReader(self.client).show(card).get("sprint") != reference:
            raise TaskError("validation", f"{card} is not a card of {reference}", 2)
        if stand_intent is not None:
            dispatch_id = sprint_e2e.STAND_INTENT_PREFIX + stand_intent
            payload = {"stand_intent": stand_intent, "card": card, "dispatch_id": dispatch_id}
        else:
            assert run_id is not None
            dispatch_id = sprint_e2e.MANUAL_DISPATCH_PREFIX + run_id
            payload = {"run": run_id, "card": card, "dispatch_id": dispatch_id}
        known = self.audit.committed_event(request_id) or self.audit.pending_event(request_id)
        if known is not None:
            previous = known.get("payload") if isinstance(known.get("payload"), dict) else {}
            same_identity = previous == payload if stand_intent is not None else (
                previous.get("run"), previous.get("card")
            ) == (run_id, card)
            if (known.get("kind"), known.get("ref"), same_identity) != (
                "e2e_charged",
                reference,
                True,
            ):
                raise TaskError(
                    "validation",
                    f"request id {request_id!r} already belongs to another sprint write; a charge is "
                    "repeated only with the same sprint, run or stand intent, and --card",
                    2,
                )
        if stand_intent is not None:
            bindings = self.client._query(
                "SELECT sprint_ref, task_ref FROM sprint_e2e_charges WHERE dispatch_id = %s", (dispatch_id,)
            )
            if bindings and tuple(bindings[0]) != (reference, card):
                bound_sprint, bound_card = bindings[0]
                raise TaskError(
                    "stand_intent_conflict",
                    f"stand intent {stand_intent!r} is already charged to {bound_sprint}/{bound_card}; "
                    "it cannot be rebound to another sprint or card",
                    2,
                )
        if known is None:
            sprint = self.reader.show(reference)
            status = str(sprint.get("status") or "")
            if status != SprintState.OPEN.value:
                raise TaskError("closed", f"sprint {reference} is {status}; it takes no e2e charge", 3)
            if any(charge["dispatch_id"] == dispatch_id for charge in sprint["e2e"]["charges"]):
                return {"action": "already_charged", "sprint": sprint, "event_id": None}

        def mutation(snapshot: SprintWriteSnapshot) -> None:
            charge = self.client.call(
                "chargeSprintE2e", sprint_ref=reference, task_ref=card, dispatch_id=dispatch_id, at=_charge_time()
            )
            if not charge.get("charged"):
                raise TaskError(
                    "e2e_budget_spent",
                    f"sprint {reference} has no e2e run left (e2e: {charge['used']} of {charge['budget']}) "
                    "or a standing owner decision refuses more; raise the budget before the run",
                    3,
                )

        return self._write(
            "e2e_charged",
            role,
            actor,
            reference,
            request_id,
            payload,
            mutation,
        )

    def raise_e2e_budget(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        authorized_by: str,
        add: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Raise an open sprint's e2e budget as PO only, using an eligible
        post-handover owner comment `e2e budget: raise <N>` identified by
        `authorized_by`. Increment must match N; `no` never authorizes. One event
        raises once, with idempotent request id derived from that event.
        """
        self._role(role, {"po"}, actor=actor)
        if add is not None and (isinstance(add, bool) or not isinstance(add, int) or add < 1):
            raise TaskError("validation", f"--add is a whole number of runs, 1 or more; not {add!r}", 2)
        authorized_by = str(authorized_by or "").strip()
        decision, runs = sprint_e2e.authorized_raise(self.audit, TaskReader(self.client), authorized_by, reference, add)
        return self._raise_e2e_budget_atomic(
            role=role,
            actor=actor,
            reference=reference,
            add=runs,
            authorized_by=authorized_by,
            decision=decision,
            request_id=request_id or f"e2e-budget-raise-{authorized_by}",
        )

    @_sql_atomic
    def _raise_e2e_budget_atomic(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        add: int,
        authorized_by: str,
        decision: str,
        request_id: str,
    ) -> dict[str, Any]:
        self.client._execute("SELECT ref FROM sprints WHERE ref = %s FOR UPDATE", (reference,))
        identity = (sprint_e2e.SPRINT_BUDGET_RAISED, reference, add, authorized_by)
        known = self.audit.committed_event(request_id) or self.audit.pending_event(request_id)
        if known is not None:
            payload = known.get("payload") if isinstance(known.get("payload"), dict) else {}
            if (known.get("kind"), known.get("ref"), payload.get("add"), payload.get("authorized_by")) != identity:
                raise TaskError(
                    "validation",
                    f"request id {request_id!r} already belongs to another sprint write; a raise is repeated "
                    "only with the same sprint, --add and --authorized-by",
                    2,
                )
        else:
            if any(entry["id"] == f"owner-comment:{authorized_by}" for entry in self.reader.show(reference).get("owner_decisions") or []):
                raise TaskError("authorization_refused", f"the owner's comment {authorized_by} already has a grant entry; each answer raises once", 3)
            for event in self.audit.events(reference, kind=sprint_e2e.SPRINT_BUDGET_RAISED):
                payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
                if payload.get("authorized_by") == authorized_by:
                    raise TaskError(
                        "authorization_refused",
                        f"the owner's comment {authorized_by} already authorized a raise of {reference} "
                        f"({event.get('request_id')}); each answer raises once",
                        3,
                    )

        def mutation(sprint: SprintWriteSnapshot) -> None:
            current = self.reader.show(reference)
            if int(current["e2e"]["budget"]) + add > 2_147_483_647:
                raise TaskError("validation", "e2e budget exceeds the supported finite counter", 2)
            authorizing = self.audit.committed_event(self.audit.event_id_owner(authorized_by))
            body = sprint_e2e._comment_body(TaskReader(self.client), decision, authorizing["payload"]["body_sha256"])
            if body is None:
                raise TaskError("authorization_refused", "the authorizing owner quotation is no longer readable", 3)
            entry = {"id": f"owner-comment:{authorized_by}", "kind": "e2e_grant", "scope": "sprint", "value": add, "quotation": body}
            recorded = owner_decisions.attributed([entry], self.audit.pending_event(request_id))
            self.client.call(
                "saveTaskMetadata",
                task_id=_sprint_number(sprint),
                values={sprint_e2e.SPRINT_E2E_BUDGET_ADD: str(add),
                        owner_decisions.FIELD: json.dumps([*(current.get("owner_decisions") or []), *recorded], sort_keys=True, separators=(",", ":"))},
            )

        return self._write(
            "e2e_budget_raised",
            role,
            actor,
            reference,
            request_id,
            {"add": add, "authorized_by": authorized_by, "decision": decision},
            mutation,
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
        # One recording path for both families; only the charge is conditional. An uncharged type
        # can never reach the hard limit, so it never takes the typed hard-stop edge below.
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
            if existing.get("kind") != "budget_recorded":
                raise TaskError("validation", "request id belongs to another operation or payload", 2)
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
        """Finish one hard charge and its stopped state as one host-owned effect. The
        generic charge is the request owner and is staged first, but it may not publish
        until the typed hard-stop occurrence has staged, persisted the computed budget
        plus stopped state, and committed.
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
            # If staging/effect admission failed before that occurrence survived, retain neither record:
            # the released generic write discarded on every failed mutation, and otherwise this request
            # can become stranded once the Sprint changes state through another command.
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
        # The charge that stopped the sprint, once: written in this transaction, beside the stop.
        owner_events.record(
            owner_events.SPRINT_STOPPED,
            reference,
            f"{reference} was stopped: its budget reached the hard limit ({event_type} charged)",
            f"{owner_events.SPRINT_STOPPED}:{reference}:{request_id}",
            to=self.client,
        )
        # The generic event is deliberately returned only after the typed host
        # transition, so callers and dispatcher output observe the stopped row.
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
        # Guard whole resumes by sprint as acknowledgements move its event cursor.
        request_id = request_id or str(uuid.uuid4())
        self._guard_observer_identity(
            role=role,
            actor=actor,
            reference=reference,
            request_id=request_id,
        )

        try:
            return self._resume_atomic(
                role=role, actor=actor, reference=reference, normalized=normalized,
                request_id=request_id, delivery_id=delivery_id, through_event=through_event,
            )
        except TaskError as exc:
            self._channel_denial(exc, role, actor, reference, request_id,
                                 json.dumps(normalized.to_document(), sort_keys=True))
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

        payload = {"fields": list(RESUME_FIELDS)}
        if delivery_id:
            payload.update({"delivery_id": delivery_id, "through_event": through_event})
        return self._write("resume_recorded", role, actor, reference, request_id, payload, mutation)
