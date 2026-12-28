"""Sprint settings writes: current task, PO session, allowed productions and executors."""

from __future__ import annotations

import json
import uuid
from typing import Any

from ummanu.board.models import SprintState
from ummanu.board.sprint_protocol.fields import ALLOWED_PRODUCTIONS_FIELD, PO_SESSION_FIELD, _sprint_number
from ummanu.board.sprint_protocol.shared import _sql_atomic
from ummanu.board.sprint_write import SprintWriteSnapshot
from ummanu.kernel.errors import TaskError
from ummanu.sprint_observer import EXECUTOR_FIELDS, encode_executor, pinned_executor


class SprintSettingsMixin:
    """Sprint settings writes: current task, PO session, allowed productions and executors."""

    def set_current_task(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        task_reference: str,
        change: str = "set",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        self._role(role, {"po", "dispatcher", "observer", "steward"}, actor=actor)
        task_reference = task_reference.strip()
        if not task_reference:
            raise TaskError("validation", "current task requires a task reference", 2)
        # Moving the cursor of another observer's sprint is refused here.
        request_id = request_id or str(uuid.uuid4())
        self._guard_observer_identity(
            role=role,
            actor=actor,
            reference=reference,
            request_id=request_id,
        )

        return self._set_current_task_atomic(
            role=role,
            actor=actor,
            reference=reference,
            task_reference=task_reference,
            change=change,
            request_id=request_id,
        )

    @_sql_atomic
    def set_po_session(
        self, *, role: str, actor: str, reference: str, session_id: str, request_id: str
    ) -> dict[str, Any]:
        """Record the PO session a sprint answers to.

        For the PO service's resolver, which calls it only after opening a fresh session because the
        recorded one is closed or missing. It is no edit of the sprint's contract.
        """
        self._role(role, {"po"}, actor=actor)
        session_id = str(session_id or "").strip()
        if not session_id:
            raise TaskError("validation", "a PO session id is required", 2)

        def mutation(sprint: SprintWriteSnapshot) -> None:
            self.client.call(
                "saveTaskMetadata", task_id=_sprint_number(sprint), values={PO_SESSION_FIELD: session_id}
            )

        # The kind stays a literal: a test reads the terminal-write table of docs/protocols/sprints.md
        # against these `_write` calls.
        return self._write(
            "po_session_set", role, actor, reference, request_id, {"po_session": session_id}, mutation
        )

    @_sql_atomic
    def _allow_production_atomic(
        self, *, role: str, actor: str, reference: str, project: str, reason: str, request_id: str
    ) -> dict[str, Any]:
        known = self.audit.committed_event(request_id) or self.audit.pending_event(request_id)
        allowed: list[str] = []
        if known is not None:
            payload = known.get("payload") if isinstance(known.get("payload"), dict) else {}
            if (known.get("kind"), known.get("ref"), payload.get("project")) != (
                "production_allowed",
                reference,
                project,
            ):
                raise TaskError(
                    "validation",
                    f"request id {request_id!r} already belongs to another sprint write; a request id is "
                    "repeated only with the same sprint and project",
                    2,
                )
        else:
            sprint = self.reader.show(reference)
            status = str(sprint.get("status") or "")
            if status != SprintState.OPEN.value:
                raise TaskError("closed", f"sprint {reference} is {status}; it allows no new production", 3)
            allowed = [str(item) for item in sprint.get("allowed_productions") or []]
            for entry in reversed(sprint.get("owner_decisions") or []):
                if entry["kind"] == "production" and entry["scope"] == project:
                    if not entry["value"]:
                        raise TaskError(
                            "authorization_refused",
                            f"standing owner decision {entry['id']} refuses this production; record a later quoted answer",
                            3,
                        )
                    break
            if project in allowed:
                return {"action": "already_allowed", "sprint": sprint, "event_id": None}

        def mutation(sprint: SprintWriteSnapshot) -> None:
            self.client.call(
                "saveTaskMetadata",
                task_id=_sprint_number(sprint),
                values={ALLOWED_PRODUCTIONS_FIELD: json.dumps([*allowed, project], separators=(",", ":"))},
            )

        return self._write(
            "production_allowed",
            role,
            actor,
            reference,
            request_id,
            {"project": project, "reason": reason},
            mutation,
            identity={"project": project},
        )

    def set_executors(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        worker: str | None = None,
        reviewer: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Re-pin an open sprint's worker or reviewer profile; role `po` only.

        A role left out keeps its pin, and a card already cut keeps the profiles it was written with.
        """
        self._role(role, {"po"}, actor=actor)
        if worker is None and reviewer is None:
            raise TaskError("validation", "sprint executors needs --worker, --reviewer or both", 2)
        stated = self._executor_intent(worker=worker, reviewer=reviewer)
        return self._set_executors_atomic(
            role=role,
            actor=actor,
            reference=reference,
            pins={executor: profile for executor, profile in stated.items() if profile},
            request_id=request_id or str(uuid.uuid4()),
        )

    @_sql_atomic
    def _set_executors_atomic(
        self, *, role: str, actor: str, reference: str, pins: dict[str, str], request_id: str
    ) -> dict[str, Any]:
        self.client._execute("SELECT ref FROM sprints WHERE ref = %s FOR UPDATE", (reference,))
        previous: dict[str, str] = {}
        known = self.audit.committed_event(request_id) or self.audit.pending_event(request_id)
        if known is not None:
            payload = known.get("payload") if isinstance(known.get("payload"), dict) else {}
            if (known.get("kind"), known.get("ref"), payload.get("pins")) != (
                "executors_set",
                reference,
                pins,
            ):
                raise TaskError(
                    "validation",
                    f"request id {request_id!r} already belongs to another sprint write; a re-pin is "
                    "repeated only with the same sprint, --worker and --reviewer",
                    2,
                )
        else:
            sprint = self.reader.show(reference)
            status = str(sprint.get("status") or "")
            if status != SprintState.OPEN.value:
                raise TaskError("closed", f"sprint {reference} is {status}; its executors are final", 3)
            previous = {executor: pinned_executor(sprint, executor) for executor in pins}
            if previous == pins:
                return {"action": "already_set", "sprint": sprint, "event_id": None}

        def mutation(sprint: SprintWriteSnapshot) -> None:
            self.client.call(
                "saveTaskMetadata",
                task_id=_sprint_number(sprint),
                values={
                    EXECUTOR_FIELDS[executor]: encode_executor(profile) for executor, profile in pins.items()
                },
            )

        return self._write(
            "executors_set",
            role,
            actor,
            reference,
            request_id,
            {"pins": pins, "previous": previous},
            mutation,
            identity={"pins": pins},
        )

    def switch_po_session(
        self, *, role: str, actor: str, reference: str, session_id: str, request_id: str
    ) -> dict[str, Any]:
        """Point an open sprint at another open PO session; role `po` only, idempotent on the request id.

        The switch is audited and announced on the sprint as the PO service.
        """
        self._role(role, {"po"}, actor=actor)
        session_id = str(session_id or "").strip()
        request_id = str(request_id or "").strip()
        if not session_id:
            raise TaskError("validation", "--session names an open PO session; it is empty", 2)
        if not request_id:
            raise TaskError("validation", "switching the PO session requires --request-id", 2)
        return self._switch_po_session_atomic(
            role=role, actor=actor, reference=reference, session_id=session_id, request_id=request_id
        )
