"""What an external PO client writes: a completion, a handover to the owner, and the owner's relayed answer.

Every write is a `TaskWriter` call as role `po` under the client's actor. This layer adds the rules a client
may not break and turns a writer refusal into `conflict`, `forbidden`, `validation` or `not_found`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from ummanu.board.completion_evidence import PO_COMPLETION_SECTIONS, is_po_executed, po_completion_fields
from ummanu.board.models import CardState
from ummanu.board.owner_handover import (
    OWNER,
    OWNER_ANSWER,
    attention_record,
    carries_mark_fields,
    waiting_owner,
)
from ummanu.board.production_rights import NO_PRODUCTION, is_allowed, touches_production
from ummanu.board.roles import Role
from ummanu.board.task_routing import TaskType
from ummanu.dispatch.po_executor import EXTERNAL
from ummanu.kernel.errors import TaskError
from ummanu.po_mcp.clients import PoClientIdentity
from ummanu.po_mcp.reads import PoReadLayer
from ummanu.sprints import SprintReader
from ummanu.tasks import TaskWriter

VALIDATION = "validation"
CONFLICT = "conflict"
FORBIDDEN = "forbidden"

#: The exit code of a `TaskError` that reports a fault of the board instead of a refusal.
BACKEND_FAULT = 1
#: The tool that completes a card, by the card's kind.
COMPLETION_TOOLS = {
    TaskType.DECISION.value: "answer_decision",
    TaskType.OPERATION.value: "complete_operation",
}


class PoWriteLayer(PoReadLayer):
    """The reads of `PoReadLayer` and the writes that settle a question."""

    def complete(
        self,
        client: PoClientIdentity,
        *,
        kind: str,
        ref: str,
        outcome: str,
        how_to_verify: str,
        request_id: str,
    ) -> dict[str, str]:
        """Move a `decision` or `operation` card to Done with its completion record."""
        writer = self._writer()
        body = _completion_body(kind, outcome, how_to_verify)

        def admit(card: Mapping[str, Any]) -> None:
            self._check_completion(card, kind)

        return self._settle(
            writer,
            ref,
            _scoped(client, request_id),
            admit,
            lambda scoped: writer.complete(
                role=Role.PO,
                actor=client.actor,
                reference=ref,
                kind=kind,
                body=body,
                request_id=scoped,
                admit=admit,
            ),
        )

    def hand_to_owner(
        self, client: PoClientIdentity, *, ref: str, reason: str, request_id: str
    ) -> dict[str, str]:
        """Leave the card In progress, waiting for the owner; the event id names the handover."""
        writer = self._writer()
        return self._settle(
            writer,
            ref,
            _scoped(client, request_id),
            _check_handover,
            lambda scoped: writer.handover(
                role=Role.PO,
                actor=client.actor,
                reference=ref,
                to=OWNER,
                reason=reason,
                request_id=scoped,
            ),
        )

    def record_owner_answer(
        self,
        client: PoClientIdentity,
        *,
        ref: str,
        handover_event: str,
        quotation: str,
        message_ref: str,
        request_id: str,
    ) -> dict[str, str]:
        """Store the owner's words as the answer to the named handover, relayed by the client's actor."""
        writer = self._writer()
        return self._settle(
            writer,
            ref,
            _scoped(client, request_id),
            lambda card: self._check_relay(card, handover_event),
            lambda scoped: writer.record_owner_answer(
                role=Role.PO,
                actor=client.actor,
                reference=ref,
                handover_event=handover_event,
                quotation=quotation,
                message_ref=message_ref,
                request_id=scoped,
            ),
        )

    def _writer(self) -> TaskWriter:
        """A writer for one call, or a refusal while the installation's PO is not external."""
        report = self.report()
        if report.instance.get("po", {}).get("executor") != EXTERNAL:
            raise _refusal(
                FORBIDDEN,
                "this installation does not take answers from external clients: po.executor in its "
                "instance.yaml is not external. Only its operator can change that",
            )
        return TaskWriter(self._client(), data_dir=self.data_dir(report))

    def _settle(
        self,
        writer: TaskWriter,
        ref: str,
        scoped: str,
        check: Callable[[Mapping[str, Any]], None],
        write: Callable[[str], dict[str, Any]],
    ) -> dict[str, str]:
        """The result of `write`, or its refusal with a code and a message for the client.

        `check` raises what the card as it stands says against the write.
        """
        try:
            return _result(ref, write(scoped))
        except TaskError as exc:
            if exc.exit_code == BACKEND_FAULT:
                raise
            refusal = exc
        if writer.audit.committed_event(scoped) is not None:
            return self._repeat(ref, scoped, write)
        if refusal.code in {CONFLICT, FORBIDDEN}:
            raise refusal
        check(self._card(ref))
        raise _refusal(VALIDATION, refusal.message) from refusal

    @staticmethod
    def _repeat(ref: str, scoped: str, write: Callable[[str], dict[str, Any]]) -> dict[str, str]:
        """Answer a request that is committed: the same call may have committed while this one waited."""
        try:
            return _result(ref, write(scoped))
        except TaskError as exc:
            if exc.exit_code == BACKEND_FAULT:
                raise
            raise _refusal(
                CONFLICT,
                "request_id already recorded another write of yours; repeat it only with the same tool and "
                "arguments, or send a new request_id",
            ) from exc

    def _check_completion(self, card: Mapping[str, Any], kind: str) -> None:
        _check_open(card)
        if card["type"] != kind:
            raise _refusal(
                VALIDATION, f"{card['ref']} is of kind {card['type']}; use {COMPLETION_TOOLS[card['type']]}"
            )
        if carries_mark_fields(card):
            raise _refusal(
                FORBIDDEN,
                f"{card['ref']} waits for the owner. Record the owner's answer with record_owner_answer first",
            )
        if kind == TaskType.OPERATION.value and attention_record(card, OWNER_ANSWER) is None:
            self._check_production(card)

    def _check_production(self, card: Mapping[str, Any]) -> None:
        production = touches_production(card)
        if production == NO_PRODUCTION:
            return
        sprint = card["sprint"]
        if production is not None and sprint and is_allowed(production, self._allowed_productions(sprint)):
            return
        touched = (
            f"touches production {production}" if production else "does not say which production it touches"
        )
        reason = (
            f"sprint {sprint} does not allow it" if sprint else "the card has no sprint that could allow it"
        )
        raise _refusal(
            FORBIDDEN,
            f"{card['ref']} {touched} and {reason}. Use hand_to_owner; the operation can be completed once the "
            "owner's answer is recorded",
        )

    def _allowed_productions(self, sprint: str) -> list[str]:
        reader = SprintReader(self._client())
        return reader.show(sprint, include_cards=False, include_resume_freshness=False)["allowed_productions"]

    def _check_relay(self, card: Mapping[str, Any], handover_event: str) -> None:
        _check_open(card)
        mark = waiting_owner(card)
        if mark is None:
            answered = attention_record(card, OWNER_ANSWER) is not None
            raise _refusal(
                CONFLICT,
                f"{card['ref']} waits for no answer: "
                + ("the owner's answer is already recorded" if answered else "it is not handed to the owner")
                + ". Read it again with read_card",
            )
        if self.handover_event(card, mark) != handover_event:
            raise _refusal(
                CONFLICT,
                f"handover_event is not the current handover of {card['ref']}. Read it again with read_card "
                "and check that the owner's words answer its current reason",
            )


def _check_handover(card: Mapping[str, Any]) -> None:
    _check_open(card)
    if carries_mark_fields(card):
        raise _refusal(
            CONFLICT, f"{card['ref']} is already handed to the owner; read_card shows the handover"
        )


def _check_open(card: Mapping[str, Any]) -> None:
    """Refuse a card that is no question, one that is settled, and one that is not asked yet."""
    ref, state = card["ref"], card["state"]
    if not is_po_executed(card):
        raise _refusal(
            VALIDATION, f"{ref} is a {card['type']} card; only a decision or an operation is yours"
        )
    if card["closed"] or state == CardState.DONE.value:
        raise _refusal(CONFLICT, f"{ref} is already settled; read_card shows how")
    if state != CardState.IN_PROGRESS.value:
        raise _refusal(VALIDATION, f"{ref} is {state}; only a card in_progress takes an answer or a handover")


def _completion_body(kind: str, outcome: str, how_to_verify: str) -> str:
    """The two sections of the record; text that would change its sections is refused, never cut."""
    names = PO_COMPLETION_SECTIONS[kind]
    texts = ["\n".join(text.splitlines()).strip() for text in (outcome, how_to_verify)]
    sections = dict(zip(names, texts, strict=True))
    body = "\n\n".join(f"## {name}\n\n{text}" for name, text in sections.items())
    fields, _missing = po_completion_fields(kind, body)
    if fields != sections:
        raise _refusal(
            VALIDATION,
            "the text cannot hold a # or ## heading or an unclosed code fence; use ### or deeper headings",
        )
    return body


def _scoped(client: PoClientIdentity, request_id: str) -> str:
    """The client's request id in the board's one namespace of request ids."""
    return f"po-mcp:{client.client_id}:{request_id}"


def _result(ref: str, written: Mapping[str, Any]) -> dict[str, str]:
    """What the write recorded, so a repeat answers the same whatever happened to the card since."""
    return {"ref": ref, "action": written["action"], "event_id": written["event_id"]}


def _refusal(code: str, message: str) -> TaskError:
    return TaskError(code, message, 2 if code == VALIDATION else 3)
