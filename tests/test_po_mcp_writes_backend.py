"""The reads and writes of external PO clients over PostgreSQL: a handed over card, and the races of two clients."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest import mock

from tests.webproto_sprint_fixtures import SprintProtocolFixture
from ummanu.board.sql_audit import SqlTaskAudit
from ummanu.board.sql_cards import SqlCardClient
from ummanu.kernel.errors import TaskError
from ummanu.po_mcp.clients import PoClientIdentity
from ummanu.po_mcp.writes import PoWriteLayer
from ummanu.tasks import TaskWriter

REF = "ummanu-12"
LAPTOP = PoClientIdentity("1" * 32, "laptop-po")
PHONE = PoClientIdentity("2" * 32, "phone-po")
#: How long one side of a race waits for the other before the test fails.
RACE_SECONDS = 20


class PoClientRaceTests(SprintProtocolFixture):
    """`self.layers` holds one layer per client, each over its own connections."""

    def setUp(self) -> None:
        super().setUp()
        with (self.instance / "instance.yaml").open("a", encoding="utf-8") as config:
            config.write("po:\n  executor: external\n")
        self.board.save_metadata(12, task_type="decision")
        self.writer = TaskWriter(self.board, data_dir=self.data_dir, workspace=self.tmp)
        self.writer.claim(
            role="dispatcher", actor="dispatcher", reference=REF, worker="fixture", request_id="claim-12"
        )
        self.layers = {client: self.layer() for client in (LAPTOP, PHONE)}

    def layer(self) -> PoWriteLayer:
        board = SqlCardClient(self.board.credentials, self.instance)
        self.addCleanup(board.close)
        return PoWriteLayer(self.instance, data_dir=self.data_dir, board_client=board)

    def complete(self, client: PoClientIdentity) -> dict[str, str]:
        return self.layers[client].complete(
            client,
            kind="decision",
            ref=REF,
            outcome=f"{client.actor} decides.",
            how_to_verify="Read it.",
            request_id="settle",
        )

    def hand_over(self, client: PoClientIdentity, request_id: str = "handover") -> dict[str, str]:
        return self.layers[client].hand_to_owner(client, ref=REF, reason="Pay?", request_id=request_id)

    def relay(self, client: PoClientIdentity, handover_event: str) -> dict[str, str]:
        return self.layers[client].record_owner_answer(
            client,
            ref=REF,
            handover_event=handover_event,
            quotation=f"Yes, to {client.actor}.",
            message_ref="message 17",
            request_id="relay",
        )

    def done_transitions(self) -> list[dict[str, Any]]:
        return [
            event
            for event in self.writer.audit.events(REF)
            if event.get("transition", {}).get("target") == "done"
        ]

    @contextlib.contextmanager
    def before(self, owner: type, method: str, step: Callable[[], Any]) -> Iterator[None]:
        """Run `step` in another thread, to its end, before the first call of `method` goes on."""
        original = getattr(owner, method)
        first = threading.Lock()

        def raced(*args: Any, **kwargs: Any) -> Any:
            if first.acquire(blocking=False):
                with ThreadPoolExecutor(1) as other:
                    other.submit(step).result(timeout=RACE_SECONDS)
            return original(*args, **kwargs)

        with mock.patch.object(owner, method, raced):
            yield

    def test_a_handed_over_card_reads_back_its_handover_and_the_relayed_answer(self) -> None:
        reads = self.layers[PHONE]
        self.assertIsNone(reads.read_card(REF)["handover"])

        event_id = self.hand_over(LAPTOP)["event_id"]

        card = reads.read_card(REF)
        self.assertEqual(
            {key: card["handover"][key] for key in ("reason", "by", "event_id")},
            {"reason": "Pay?", "by": "laptop-po", "event_id": event_id},
        )
        self.assertIsNone(card["owner_answer"])
        [question] = reads.open_questions()["questions"]
        self.assertEqual((question["ref"], question["waits_for"]), (REF, "owner"))

        self.relay(PHONE, event_id)

        answered = reads.read_card(REF)
        self.assertEqual(answered["handover"], card["handover"])
        self.assertEqual(
            {key: answered["owner_answer"][key] for key in ("text", "relayed_by", "message_ref")},
            {"text": "Yes, to phone-po.", "relayed_by": "phone-po", "message_ref": "message 17"},
        )
        [question] = reads.open_questions()["questions"]
        self.assertEqual((question["waits_for"], question["owner_answer_recorded"]), ("client", True))

        second = self.hand_over(PHONE, "handover-2")["event_id"]
        again = reads.read_card(REF)
        self.assertEqual((again["handover"]["event_id"], again["owner_answer"]), (second, None))

    def test_two_clients_that_settle_one_card_at_once_make_one_done_transition(self) -> None:
        ready = threading.Barrier(2, timeout=RACE_SECONDS)
        transition = TaskWriter._transition_card

        def together(*args: Any, **kwargs: Any) -> Any:
            ready.wait()
            return transition(*args, **kwargs)

        def settle(client: PoClientIdentity) -> dict[str, str] | TaskError:
            try:
                return self.complete(client)
            except TaskError as exc:
                return exc

        with (
            mock.patch.object(TaskWriter, "_transition_card", together),
            ThreadPoolExecutor(2) as clients,
        ):
            outcomes = list(clients.map(settle, (LAPTOP, PHONE)))

        [refusal] = [outcome for outcome in outcomes if isinstance(outcome, TaskError)]
        [settled] = [outcome for outcome in outcomes if not isinstance(outcome, TaskError)]
        self.assertEqual(refusal.code, "conflict")
        self.assertIn("already settled", refusal.message)
        [done] = self.done_transitions()
        self.assertEqual(done["event_id"], settled["event_id"])
        self.assertEqual(len(self.writer.reader.show(REF)["comments"]), 1)

    def test_a_handover_that_commits_first_stops_a_completion_that_already_read_the_card(self) -> None:
        with (
            self.before(TaskWriter, "_transition_card", lambda: self.hand_over(PHONE)),
            self.assertRaises(TaskError) as refused,
        ):
            self.complete(LAPTOP)

        self.assertEqual(refused.exception.code, "forbidden")
        card = self.layers[LAPTOP].read_card(REF)
        self.assertEqual((card["state"], card["handover"]["by"]), ("in_progress", "phone-po"))
        self.assertEqual(self.done_transitions(), [])

        self.relay(PHONE, card["handover"]["event_id"])
        self.complete(LAPTOP)
        self.assertEqual(len(self.done_transitions()), 1)

    def test_a_completion_that_commits_first_stops_a_handover(self) -> None:
        with (
            self.before(TaskWriter, "_write", lambda: self.complete(PHONE)),
            self.assertRaises(TaskError) as refused,
        ):
            self.hand_over(LAPTOP)

        self.assertEqual(refused.exception.code, "conflict")
        card = self.layers[LAPTOP].read_card(REF)
        self.assertEqual((card["state"], card["handover"]), ("done", None))

    def test_the_second_of_two_relays_of_one_handover_does_not_replace_the_first(self) -> None:
        event_id = self.hand_over(LAPTOP)["event_id"]

        with (
            self.before(SqlTaskAudit, "stage", lambda: self.relay(PHONE, event_id)),
            self.assertRaises(TaskError) as refused,
        ):
            self.relay(LAPTOP, event_id)

        self.assertEqual(refused.exception.code, "conflict")
        self.assertEqual(self.layers[LAPTOP].read_card(REF)["owner_answer"]["relayed_by"], "phone-po")
