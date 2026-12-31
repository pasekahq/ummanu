"""PO cards under `po.executor: external`: claimed, left waiting for the client, never sent to the PO service."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from tests.owner_event_fakes import FakeOwnerEvents
from tests.po_card_fakes import DECISION_BODY, OPERATION_BODY, REF, Forbidden, OneCardBoard, SprintView, card
from tests.po_handover_fakes import REASON, SINCE, MemoryAudit, OneCardClient, decision_card
from ummanu.board.owner_events import OwnerEvent, OwnerEventsUnavailable
from ummanu.board.owner_handover import OWNER_ANSWER, attention_record
from ummanu.board.po_execution import create_assignment
from ummanu.board.po_origin import PO_ORIGIN, origin_text
from ummanu.dispatch.claim import claim_ready_task
from ummanu.dispatch.po_cards import advance_po_card, owner_answer_request_id
from ummanu.dispatch.po_executor import po_channel
from ummanu.dispatch.po_questions import notice_waiting_questions
from ummanu.dispatch.production import _probe_runtime
from ummanu.dispatch.runtime import DispatcherRuntime
from ummanu.dispatch.state import DispatcherRecord, attempt_request_id
from ummanu.po.client import OutcomeUnknown
from ummanu.po.store import COMPLETED, RUNNING, SessionClosed
from ummanu.tasks import TaskWriter

ATTEMPT = "attempt-1"
WAITING = "po-card-waiting-client"
BUILTIN: dict[str, Any] = {}
EXTERNAL = {"po": {"executor": "external"}}


class StoreOnlyPo:
    """A PO channel whose store and queue answer, and which fails the test on a resolve, create or submit."""

    def __init__(self) -> None:
        self.requests: dict[str, Any] = {}
        self.queue: dict[str, Any] = {}
        self.turns: dict[tuple[str, int], Any] = {}

    def _refuse(self, **fields: Any) -> Any:
        raise AssertionError(f"the external executor reached the PO service: {fields}")

    sprint_session = create_session = submit = _refuse

    def request(self, request_id: str) -> Any:
        return self.requests.get(request_id)

    def queued(self, request_id: str) -> Any:
        return self.queue.get(request_id)

    def refused(self, request_id: str) -> None:
        return None

    def turn(self, session_id: str, seq: int) -> Any:
        return self.turns[session_id, seq]


class TakingPo(StoreOnlyPo):
    """The same channel with a service that takes inputs, and records the calls that reached it."""

    def __init__(self) -> None:
        super().__init__()
        self.submits: list[dict[str, Any]] = []
        self.resolves: list[str] = []
        self.creates: list[str] = []
        self.closed: set[str] = set()
        self.lose_submits = False

    def sprint_session(self, *, sprint_ref: str, request_id: str) -> dict[str, Any]:
        self.resolves.append(sprint_ref)
        return {"session_id": "sprint-session", "created": False}

    def create_session(self, *, cli: str, model: str, effort: str, request_id: str) -> dict[str, Any]:
        self.creates.append(request_id)
        return {"session_id": f"created-{len(self.creates)}", "created": True}

    def successor_choice(self, session_id: str) -> tuple[str, str, str]:
        return ("claude", "opus", "high")

    def submit(self, **fields: Any) -> dict[str, Any]:
        self.submits.append(fields)
        if self.lose_submits:
            raise OutcomeUnknown("no answer")
        if fields["session_id"] in self.closed:
            raise SessionClosed("closed")
        self.queue[fields["request_id"]] = SimpleNamespace(session_id=fields["session_id"])
        return {"session_id": fields["session_id"], "seq": None}

    def run(self, request_id: str, state: str) -> None:
        """The queued input became a turn in `state`."""
        session = self.queue.pop(request_id).session_id
        self.requests[request_id] = SimpleNamespace(session_id=session, seq=1)
        self.turns[session, 1] = SimpleNamespace(session_id=session, seq=1, state=state)


def out_of_sprint(**bag: Any) -> dict[str, Any]:
    task = card()
    task["sprint"] = ""
    task["extensions"] = {"extra": bag}
    return task


def from_origin() -> dict[str, Any]:
    return out_of_sprint(**{PO_ORIGIN: origin_text("origin-session", "message-1")})


def assigned() -> dict[str, Any]:
    return out_of_sprint(po_execution=create_assignment("dispatcher-e2e-cap-3", "e2e_budget", ["ummanu-7"]))


class ExternalCase(unittest.TestCase):
    def arrange(self, task: dict[str, Any], po: Any, instance: dict[str, Any] = EXTERNAL) -> None:
        self.board = OneCardBoard(task)
        self.board.client = self.bell = FakeOwnerEvents()
        self.payload: dict[str, Any] = {}
        self.service = po
        self.records: dict[str, DispatcherRecord] = {}
        self.configure(instance)

    def configure(self, instance: dict[str, Any]) -> None:
        """A new dispatcher process over the same board, records and PO service, with this instance."""
        self.records = {ref: DispatcherRecord.from_json(row.to_json()) for ref, row in self.records.items()}
        self.runtime = SimpleNamespace(
            owner="dispatcher",
            reader=self.board,
            writer=self.board,
            audit=self.board,
            sprints=SprintView([]),
            po=po_channel(instance, self.service),
            host=Forbidden("host"),
            catalog=Forbidden("catalog"),
            head_health=Forbidden("head health"),
            save_records=lambda *_: None,
        )

    def claim(self) -> dict[str, Any]:
        return claim_ready_task(self.runtime, self.board.show(REF), self.records, {}, ATTEMPT)

    def tick(self) -> dict[str, Any]:
        return advance_po_card(self.runtime, self.board.show(REF), self.records, {}, "later-tick")

    def notice(self, *outcomes: dict[str, Any]) -> list[dict[str, Any]]:
        """The tick's question step over the card outcomes of that tick."""
        return notice_waiting_questions(self.runtime, self.payload, self.records, list(outcomes))

    def questions(self) -> list[OwnerEvent]:
        return self.bell.of_kind("po_question_waiting")

    def answer(self, event_id: str = "answer-1") -> dict[str, Any]:
        """A recorded owner answer, as the writer leaves it on the card."""
        now = datetime.now().astimezone().isoformat()
        answer = {
            "event_id": event_id,
            "handover_event": "handover-1",
            "at": now,
            "quotation": "Provider B.",
            "mark": {"since": now, "reason": REASON, "by": "po"},
            "po_session": "",
        }
        bag = self.board.card.setdefault("extensions", {}).setdefault("extra", {})
        bag[OWNER_ANSWER] = json.dumps(answer)
        return answer

    def assert_waits(self, outcome: dict[str, Any]) -> None:
        self.assertEqual((outcome["status"], outcome["action"]), ("ok", WAITING))
        self.assertIn("external client", outcome["reason"])
        self.assertEqual(self.board.card["state"], "in_progress")
        self.assertIn(REF, self.records)


class ClaimTests(ExternalCase):
    def test_every_kind_of_ready_card_is_claimed_and_left_waiting_with_nothing_written_beside_the_claim(self):
        cards = {
            "sprint decision": card(),
            "sprint operation": card("operation"),
            "origin": from_origin(),
            "e2e assignment": assigned(),
            "no sprint, origin or assignment": out_of_sprint(),
        }
        for name, task in cards.items():
            with self.subTest(card=name):
                self.arrange(task, StoreOnlyPo())
                extensions = copy.deepcopy(task.get("extensions"))
                self.assert_waits(self.claim())
                self.assert_waits(self.tick())
                record = self.records[REF]
                self.assertEqual((record.head, record.workspace), ("", ""))
                self.assertEqual([event["kind"] for event in self.board.log], ["claimed"])
                self.assertEqual(self.board.card.get("extensions"), extensions)

    def test_the_dispatcher_runtime_takes_the_executor_from_its_instance(self):
        self.arrange(card(), StoreOnlyPo())
        self.board.client = mock.Mock()
        runtime = DispatcherRuntime(
            self.board,  # type: ignore[arg-type]
            self.board,  # type: ignore[arg-type]
            self.board,  # type: ignore[arg-type]
            Path(self.enterContext(tempfile.TemporaryDirectory())),
            SimpleNamespace(instance=EXTERNAL),  # type: ignore[arg-type]
            Forbidden("host"),  # type: ignore[arg-type]
            sprints=SprintView([]),
            po=self.service,
        )
        self.claim()

        outcome = runtime._tick_task(self.board.show(REF), self.records, {}, "later-tick")

        self.assert_waits(outcome)

    def test_the_production_probe_reports_the_wait_and_no_submit(self):
        self.arrange(card(), StoreOnlyPo())
        self.claim()
        self.runtime.production_state = object()

        probe = _probe_runtime(self.runtime)

        self.assert_waits(advance_po_card(probe, self.board.show(REF), self.records, {}, "probe"))


class LifecycleTests(ExternalCase):
    def test_a_completed_card_closes_its_dispatcher_record_on_the_next_tick(self):
        for kind, body in (("decision", DECISION_BODY), ("operation", OPERATION_BODY)):
            with self.subTest(kind=kind):
                self.arrange(card(kind), StoreOnlyPo())
                self.claim()
                self.board.complete_as_po(kind, body)

                outcome = self.tick()

                self.assertEqual(
                    (outcome["action"], outcome["state"], outcome["completion"]),
                    ("po-card-closed", "done", "recorded"),
                )
                self.assertEqual(self.records, {})

    def test_a_lost_dispatcher_record_is_rebuilt_from_the_claim_and_the_card_keeps_waiting(self):
        self.arrange(card(), StoreOnlyPo())
        self.claim()
        before = self.records.pop(REF).po_submission

        self.assert_waits(self.tick())

        self.assertEqual(self.records[REF].attempt_id, ATTEMPT)
        self.assertEqual(self.records[REF].po_submission, before)


class QuestionNoticeTests(ExternalCase):
    def test_a_claim_records_one_notice_with_the_cards_facts_and_not_its_body(self):
        cards = (
            (card(), ("decision card", "The decision to take", "Sprint: sprint:1", "Touches production: none")),
            (card("operation", production="relay"), ("operation card", "Touches production: relay")),
            (out_of_sprint(), ("decision card", "Touches production: none")),
        )
        for task, facts in cards:
            with self.subTest(facts=facts):
                self.arrange(task, StoreOnlyPo())
                self.notice(self.claim())
                for _ in range(2):
                    self.assertEqual(self.notice(self.tick()), [])

                [event] = self.questions()
                claim = self.board.log[0]["event_id"]
                self.assertEqual((event.subject_ref, event.dedup_key), (REF, f"po_question_waiting:{REF}:{claim}"))
                self.assertTrue(event.unread)
                for fact in (*facts, "Follows a recorded owner answer: no"):
                    self.assertIn(fact, event.text)
                self.assertEqual("Sprint:" in event.text, bool(task["sprint"]))
                self.assertNotIn(task["description"], event.text)

    def test_a_recorded_owner_answer_is_a_new_notice_and_ends_the_claims(self):
        self.arrange(card(), StoreOnlyPo())
        self.notice(self.claim())
        self.answer()

        for _ in range(2):
            self.notice(self.tick())

        claimed, answered = self.questions()
        self.assertEqual(answered.dedup_key, f"po_question_waiting:{REF}:answer-1")
        self.assertIn("Follows a recorded owner answer: yes", answered.text)
        self.assertEqual((claimed.unread, answered.unread), (False, True))

    def test_a_failed_write_leaves_the_card_waiting_and_the_next_tick_writes_the_notice(self):
        self.arrange(card(), StoreOnlyPo())
        self.bell.failing = OwnerEventsUnavailable("the board store did not answer")

        outcome = self.claim()
        [failed] = self.notice(outcome)

        self.assert_waits(outcome)
        self.assertEqual((failed["status"], failed["ref"]), ("degraded", REF))
        self.assertEqual(self.questions(), [])
        self.bell.failing = None
        self.notice(self.tick())
        self.assertEqual(len(self.questions()), 1)

    def test_a_card_completed_or_moved_by_anyone_has_its_notice_read_even_when_the_first_try_fails(self):
        def complete() -> None:
            self.board.complete_as_po("decision", DECISION_BODY)

        def block() -> None:
            self.board.card["state"] = "blocked"

        for leave in (complete, block):
            with self.subTest(leave=leave.__name__):
                self.arrange(card(), StoreOnlyPo())
                self.notice(self.claim())
                leave()
                # A card outside the active cycle has no outcome of its own in the tick.
                self.bell.failing = OwnerEventsUnavailable("the board store did not answer")
                self.assertEqual([outcome["status"] for outcome in self.notice()], ["degraded"])
                self.bell.failing = None

                self.notice()

                [event] = self.questions()
                self.assertFalse(event.unread)

    def test_a_waiting_card_the_tick_did_not_advance_keeps_its_notice_unread(self):
        self.arrange(card(), StoreOnlyPo())
        self.notice(self.claim())

        self.notice()

        [event] = self.questions()
        self.assertTrue(event.unread)

    def test_builtin_execution_and_a_card_the_service_took_record_no_notice(self):
        self.arrange(card(), TakingPo(), BUILTIN)
        self.notice(self.claim())
        self.notice(self.tick())
        self.configure(EXTERNAL)

        self.notice(self.tick())

        self.assertEqual(self.questions(), [])

    def test_a_waiting_card_the_service_takes_after_the_setting_changed_has_its_notice_read(self):
        self.arrange(card(), TakingPo())
        self.notice(self.claim())
        self.configure(BUILTIN)

        self.notice(self.tick())

        [event] = self.questions()
        self.assertFalse(event.unread)


class OwnerEpisodeTests(unittest.TestCase):
    """The handover, the owner's answer and the silence rule through the real `TaskWriter`."""

    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.card = decision_card()
        self.client = OneCardClient(self.card, tmp)
        self.writer = TaskWriter(self.client, data_dir=tmp)  # type: ignore[arg-type]
        self.writer.audit = MemoryAudit()
        self.writer.reader = mock.Mock(show=lambda reference: copy.deepcopy(self.card))
        for target in ("ummanu.tasks._task_number", "ummanu.board.task_protocol.recovery._task_number"):
            self.enterContext(mock.patch(target, return_value=1900))
        claim_id = attempt_request_id(ATTEMPT, "claim", REF)
        self.writer.audit.committed[claim_id] = {
            "request_id": claim_id,
            "ref": REF,
            "kind": "card.started",
            "event_id": "claim-event",
            "occurred_at": SINCE,
            "actor": {"role": "dispatcher", "id": "dispatcher"},
        }
        self.writer.reader.client = self.client
        self.records: dict[str, DispatcherRecord] = {}
        self.payload: dict[str, Any] = {}

    def tick(self, now: float) -> dict[str, Any]:
        runtime = SimpleNamespace(
            owner="dispatcher",
            reader=self.writer.reader,
            writer=self.writer,
            audit=self.writer.audit,
            po=po_channel(EXTERNAL, StoreOnlyPo()),
            save_records=lambda *_: None,
        )
        with mock.patch("ummanu.dispatch.po_cards.time.time", return_value=now):
            outcome = advance_po_card(runtime, self.writer.reader.show(REF), self.records, {}, ATTEMPT)
            notice_waiting_questions(runtime, self.payload, self.records, [outcome])
            return outcome

    def escalations(self) -> list[Any]:
        return self.client.owner_events.of_kind("po_card_escalated")

    def hand_over_and_answer(self) -> dict[str, Any]:
        handover = self.writer.handover(
            role="po", actor="po", reference=REF, to="owner", reason=REASON, request_id="handover-1"
        )
        self.assertEqual(self.tick(0)["action"], "po-card-waiting-owner")
        self.writer.record_owner_answer(
            role="po",
            actor="po",
            reference=REF,
            handover_event=handover["event_id"],
            quotation="Provider B.",
            request_id="answer-1",
        )
        answer = attention_record(self.card, OWNER_ANSWER)
        assert answer is not None
        return answer

    def test_a_handed_over_card_waits_for_the_owner_and_then_for_the_client_with_the_answer_on_it(self):
        answer = self.hand_over_and_answer()

        outcome = self.tick(datetime.fromisoformat(answer["at"]).timestamp())

        self.assertEqual((outcome["status"], outcome["action"]), ("ok", WAITING))
        self.assertIn("owner answer", outcome["reason"])
        self.assertEqual(self.card["state"], "in_progress")
        self.assertEqual(attention_record(self.card, OWNER_ANSWER), answer)

    def test_a_handover_has_the_question_read_and_the_recorded_answer_asks_the_client_again(self):
        self.tick(datetime.fromisoformat(SINCE).timestamp())
        [claimed] = self.client.owner_events.of_kind("po_question_waiting")
        self.assertTrue(claimed.unread)

        answer = self.hand_over_and_answer()

        [claimed] = self.client.owner_events.of_kind("po_question_waiting")
        self.assertFalse(claimed.unread)
        self.tick(datetime.fromisoformat(answer["at"]).timestamp())
        [_, answered] = self.client.owner_events.of_kind("po_question_waiting")
        self.assertEqual(answered.dedup_key, f"po_question_waiting:{REF}:{answer['event_id']}")
        self.assertTrue(answered.unread)

    def test_silence_escalates_once_30_minutes_after_the_claim_and_leaves_the_card_waiting(self):
        claimed = datetime.fromisoformat(SINCE).timestamp()
        self.assertEqual(self.tick(claimed + 1799)["action"], WAITING)
        self.assertEqual(self.escalations(), [])

        for seconds in (1800, 1860, 90000):
            self.assertEqual(self.tick(claimed + seconds)["action"], WAITING)

        [event] = self.escalations()
        self.assertEqual(event.dedup_key, f"po_card_escalated:{REF}:claim-event")
        self.assertEqual(self.card["state"], "in_progress")

    def test_a_recorded_answer_starts_its_own_30_minutes(self):
        answer = self.hand_over_and_answer()
        answered = datetime.fromisoformat(answer["at"]).timestamp()
        self.tick(answered + 1799)
        self.assertEqual(self.escalations(), [])

        for seconds in (1800, 1860):
            self.assertEqual(self.tick(answered + seconds)["action"], WAITING)

        [event] = self.escalations()
        self.assertEqual(event.dedup_key, f"po_card_escalated:{REF}:{answer['event_id']}")


class ChangedSettingTests(ExternalCase):
    def test_a_card_waiting_for_the_client_is_submitted_once_the_setting_is_builtin(self):
        for task, session in ((card(), "sprint-session"), (from_origin(), "origin-session"), (assigned(), "created-1")):
            with self.subTest(session=session):
                self.arrange(task, TakingPo())
                self.assert_waits(self.claim())
                self.configure(BUILTIN)

                outcome = self.tick()

                self.assertEqual((outcome["action"], outcome["po_session"]), ("po-card-submitted", session))

    def test_an_answered_card_goes_to_its_session_once_the_setting_is_builtin(self):
        for task, session in ((card(), "sprint-session"), (from_origin(), "origin-session"), (assigned(), "created-1")):
            with self.subTest(session=session):
                self.arrange(task, TakingPo())
                self.claim()
                answer = self.answer()
                self.assert_waits(self.tick())
                self.configure(BUILTIN)

                outcome = self.tick()

                self.assertEqual(
                    (outcome["action"], outcome["po_session"], outcome["po_request_id"]),
                    ("po-owner-answer-submitted", session, owner_answer_request_id(REF, answer["event_id"])),
                )

    def test_a_submit_the_service_never_took_waits_for_the_client_once_the_setting_is_external(self):
        self.arrange(card(), TakingPo(), BUILTIN)
        self.service.lose_submits = True
        self.assertEqual(self.claim()["action"], "po-service-unanswered")
        self.configure(EXTERNAL)

        self.assert_waits(self.tick())

        self.assertEqual(len(self.service.submits), 1)

    def test_a_card_the_service_took_keeps_its_turn_rules_with_or_without_its_record(self):
        for record_lost in (False, True):
            for state, action in ((RUNNING, "po-card-turn-running"), (COMPLETED, "po-card-blocked")):
                with self.subTest(record_lost=record_lost, turn=state):
                    self.arrange(card(), TakingPo(), BUILTIN)
                    submit_id = self.claim()["po_request_id"]
                    if record_lost:
                        self.records.clear()
                    self.configure(EXTERNAL)
                    self.assertEqual(self.tick()["action"], "po-card-queued")
                    self.service.run(submit_id, state)

                    self.assertEqual(self.tick()["action"], action)

    def test_the_answer_of_a_card_the_service_took_goes_to_its_session_or_that_sessions_successor(self):
        for record_lost in (False, True):
            for closed, session in ((set(), "origin-session"), ({"origin-session"}, "created-1")):
                with self.subTest(record_lost=record_lost, session=session):
                    self.arrange(from_origin(), TakingPo(), BUILTIN)
                    self.service.run(self.claim()["po_request_id"], COMPLETED)
                    self.answer()
                    self.service.closed = closed
                    if record_lost:
                        self.records.clear()
                    self.configure(EXTERNAL)

                    outcome = self.tick()

                    self.assertEqual(
                        (outcome["action"], outcome["po_session"]), ("po-owner-answer-submitted", session)
                    )

    def test_a_taken_input_with_no_delivery_record_is_repeated_until_the_service_answers(self):
        self.arrange(card(), TakingPo(), BUILTIN)
        submit_id = self.claim()["po_request_id"]
        self.configure(EXTERNAL)
        self.service.queue.clear()
        self.service.lose_submits = True
        self.assertEqual(self.tick()["action"], "po-service-unanswered")
        self.configure(EXTERNAL)
        self.service.lose_submits = False

        self.assertEqual(self.tick()["action"], "po-card-submitted")

        self.assertEqual({sent["request_id"] for sent in self.service.submits}, {submit_id})


if __name__ == "__main__":
    unittest.main()
