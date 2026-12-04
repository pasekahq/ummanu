"""Sprint owner decisions and Definition of Done item writes."""

from __future__ import annotations

import json
import uuid
from typing import Any

from ummanu.board import e2e_budget as sprint_e2e, owner_decisions, sprint_dod
from ummanu.board.sprint_protocol.fields import (
    ALLOWED_PRODUCTIONS_FIELD,
    _DodChange,
    _DodFacts,
    _required,
    _sprint_number,
    _structured,
)
from ummanu.board.sprint_protocol.shared import _sql_atomic
from ummanu.board.sprint_write import SprintWriteSnapshot
from ummanu.board.task_protocol.rows import _now
from ummanu.kernel.errors import TaskError
from ummanu.tasks import TaskReader


class SprintDodMixin:
    """Sprint owner decisions and Definition of Done item writes."""

    def _decision_inputs(self, entries: Any) -> list[dict[str, Any]]:
        try:
            parsed = owner_decisions.parse_decisions(entries)
        except ValueError as exc:
            raise TaskError("validation", str(exc), 2) from None
        if any(entry["id"].startswith("owner-comment:") for entry in parsed):
            raise TaskError("validation", "owner-comment: IDs are reserved for the genuine owner-comment adapter", 2)
        projects = {entry["scope"] for entry in parsed if entry["kind"] == "production" or entry["scope"] != "sprint"}
        if projects:
            if self.instance is None:
                raise TaskError("validation", "owner decision project scopes need --instance", 2)
            from ummanu.product_issues import registered_projects

            unknown = projects - registered_projects(self.instance)
            if unknown:
                raise TaskError("validation", "unknown owner decision project scopes: " + ", ".join(sorted(unknown)), 2)
        return parsed

    def record_owner_decisions(
        self, *, role: str, actor: str, reference: str, entries: list[dict[str, Any]],
        request_id: str | None = None,
    ) -> dict[str, Any]:
        self._role(role, {"po"}, actor=actor)
        parsed = self._decision_inputs(entries)
        if not parsed:
            raise TaskError("validation", "record-owner-decisions needs at least one entry", 2)
        return self._record_owner_decisions_atomic(
            role=role, actor=actor, reference=reference, entries=parsed,
            request_id=request_id or str(uuid.uuid4()),
        )

    @_sql_atomic
    def _record_owner_decisions_atomic(
        self, *, role: str, actor: str, reference: str, entries: list[dict[str, Any]], request_id: str,
    ) -> dict[str, Any]:
        # Lock the same row charging updates before reading and projecting the new decisions.
        self.client._execute("SELECT ref FROM sprints WHERE ref = %s FOR UPDATE", (reference,))
        payload = {"entries": entries}
        known = self.audit.committed_event(request_id) or self.audit.pending_event(request_id)
        if known is not None:
            if (known.get("kind"), known.get("ref"), known.get("payload")) != (
                "owner_decisions_recorded", reference, payload,
            ):
                raise TaskError("validation", "request id already belongs to another sprint write", 2)
            return self._write("owner_decisions_recorded", role, actor, reference, request_id, payload, lambda _: None)
        sprint = self.reader.show(reference)
        existing = list(sprint.get("owner_decisions") or [])
        by_id = {entry["id"]: entry for entry in existing}
        added = []
        for entry in entries:
            if entry["id"] in by_id:
                if owner_decisions.input_entry(by_id[entry["id"]]) != entry:
                    raise TaskError("validation", f"owner decision {entry['id']} already has different content", 2)
            else:
                added.append(entry)
        if not added:
            return self._write("owner_decisions_recorded", role, actor, reference, request_id, payload, lambda _: None)
        grant = sum(entry["value"] for entry in added if entry["kind"] == "e2e_grant")
        if int(sprint["e2e"]["budget"]) + grant > 2_147_483_647:
            raise TaskError("validation", "e2e budget exceeds the supported finite counter", 2)

        def mutation(snapshot: SprintWriteSnapshot) -> None:
            event = self.audit.pending_event(request_id)
            assert event is not None
            values = {
                owner_decisions.FIELD: json.dumps([*existing, *owner_decisions.attributed(added, event)], sort_keys=True, separators=(",", ":")),
                ALLOWED_PRODUCTIONS_FIELD: json.dumps(owner_decisions.productions(list(sprint.get("allowed_productions") or []), added), separators=(",", ":")),
            }
            if grant:
                values[sprint_e2e.SPRINT_E2E_BUDGET_ADD] = str(grant)
            self.client.call("saveTaskMetadata", task_id=_sprint_number(snapshot), values=values)

        return self._write("owner_decisions_recorded", role, actor, reference, request_id, payload, mutation)

    def add_dod_items(
        self, *, role: str, actor: str, reference: str, texts: list[str], reason: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Append open items as the PO, making a free-text DoD addressable."""
        self._role(role, {"po"}, actor=actor)
        texts = [str(text).strip() for text in texts]
        if not texts:
            raise TaskError("validation", "adding to the Definition of Done needs at least one --text", 2)
        payload = {"texts": texts, "reason": _required(reason, "adding Definition of Done items needs a --reason")}
        return self._dod_write(
            "dod_items_added", role, actor, reference, request_id, payload,
            lambda items, _by: sprint_dod.new_items(texts, existing=items or []),
        )

    def set_dod_weight(
        self, *, role: str, actor: str, reference: str, item: str, weight: int, reason: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Weigh one DoD item; a later call re-estimates it, and each call is its own history event."""
        self._role(role, {"po", "observer"}, actor=actor)
        payload = {"item": item, "weight": weight, "reason": _required(reason, "a weight needs a --reason")}
        return self._dod_write(
            "dod_item_weighed", role, actor, reference, request_id, payload,
            lambda items, _by: sprint_dod.weighed(_structured(items), item, weight, payload["reason"]),
        )

    def meet_dod_item(
        self, *, role: str, actor: str, reference: str, item: str, evidence: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        self._role(role, {"po", "observer"}, actor=actor)
        payload = {"item": item, "evidence": _required(evidence, "a met item needs its --evidence")}
        return self._dod_write(
            "dod_item_met", role, actor, reference, request_id, payload,
            lambda items, by: sprint_dod.met(_structured(items), item, payload["evidence"], by),
        )

    def mark_dod_in_main(
        self, *, role: str, actor: str, reference: str, item: str, evidence: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Mark delivery with evidence only for an item without any linked cards."""
        self._role(role, {"po", "observer"}, actor=actor)
        payload = {"item": item, "evidence": _required(evidence, "an item in main needs its --evidence")}
        return self._dod_write(
            "dod_item_in_main", role, actor, reference, request_id, payload,
            lambda items, by: sprint_dod.marked_in_main(_structured(items), item, payload["evidence"], by),
        )

    def reopen_dod_item(
        self, *, role: str, actor: str, reference: str, item: str, reason: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Take back a met item whose evidence did not hold."""
        self._role(role, {"po", "observer"}, actor=actor)
        payload = {"item": item, "reason": _required(reason, "reopening an item needs a --reason")}
        return self._dod_write(
            "dod_item_reopened", role, actor, reference, request_id, payload,
            lambda items, _by: sprint_dod.reopened(_structured(items), item),
        )

    def edit_dod_item(
        self, *, role: str, actor: str, reference: str, item: str, text: str, reason: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Reword one open or met item; its history event keeps the wording it replaced."""
        self._role(role, {"po"}, actor=actor)
        payload = {"item": item, "text": _required(text, "an item needs its new wording in --text"),
                   "reason": _required(reason, "rewording an item needs a --reason")}
        return self._dod_write(
            "dod_item_edited", role, actor, reference, request_id, payload,
            lambda items, _by: sprint_dod.reworded(_structured(items), item, payload["text"]),
            recorded=lambda items: {"previous_text": sprint_dod.find(_structured(items), item)["text"]},
        )

    def descope_dod_item(
        self, *, role: str, actor: str, reference: str, item: str, reason: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Take one open item out of the sprint's scope: it counts in no progress and blocks no close."""
        self._role(role, {"po"}, actor=actor)
        payload = {"item": item, "reason": _required(reason, "descoping an item needs a --reason")}
        return self._dod_write(
            "dod_item_descoped", role, actor, reference, request_id, payload,
            lambda items, by: sprint_dod.descoped(_structured(items), item, payload["reason"], by),
        )

    def _dod_write(
        self, kind: str, role: str, actor: str, reference: str, request_id: str | None,
        payload: dict[str, Any], change: _DodChange, *, recorded: _DodFacts | None = None,
    ) -> dict[str, Any]:
        request_id = request_id or str(uuid.uuid4())
        self._guard_observer_identity(role=role, actor=actor, reference=reference, request_id=request_id)
        return self._dod_write_atomic(
            kind=kind, role=role, actor=actor, reference=reference, request_id=request_id,
            payload=payload, change=change, recorded=recorded,
        )

    @_sql_atomic
    def _dod_write_atomic(
        self, *, kind: str, role: str, actor: str, reference: str, request_id: str,
        payload: dict[str, Any], change: _DodChange, recorded: _DodFacts | None,
    ) -> dict[str, Any]:
        self.client._execute("SELECT ref FROM sprints WHERE ref = %s FOR UPDATE", (reference,))
        known = self.audit.committed_event(request_id) or self.audit.pending_event(request_id)
        if known is not None:
            # A replay is matched on what the caller asked; `recorded` facts were read at the first write.
            asked = {key: (known.get("payload") or {}).get(key) for key in payload}
            if (known.get("kind"), known.get("ref"), asked) != (kind, reference, payload):
                raise TaskError("validation", "request id already belongs to another sprint write", 2)
            if kind == "dod_item_in_main" and known["actor"] != {"role": role, "id": actor}:
                raise TaskError("validation", "request id belongs to another author", 2)
            return self._write(kind, role, actor, reference, request_id, payload, lambda _: None)
        items = sprint_dod.items_of(self.reader.show(reference, include_cards=False)["dod"])
        if kind == "dod_item_in_main":
            cards = TaskReader(self.client).list(sprint=reference, include_archived=True)
            if any(card.get("dod_item") == payload["item"] for card in cards):
                raise TaskError("validation", "manual in-main evidence is forbidden for an item with linked cards", 2)
        try:  # refuse a change the items cannot take before anything is staged
            change(items, {"role": role, "actor": actor, "at": _now()})
            if recorded is not None:
                payload = {**payload, **recorded(items)}
        except ValueError as exc:
            raise TaskError("validation", str(exc), 2) from None

        def mutation(snapshot: SprintWriteSnapshot) -> None:
            event = self.audit.pending_event(request_id)
            assert event is not None
            by = {"role": role, "actor": actor, "at": str(event["occurred_at"])}
            if not self.client.call(
                "saveTaskMetadata",
                task_id=_sprint_number(snapshot),
                values={sprint_dod.FIELD: sprint_dod.encode(change(items, by))},
            ):
                raise TaskError("backend_error", "board store rejected the DoD metadata write", 1)

        return self._write(kind, role, actor, reference, request_id, payload, mutation)
