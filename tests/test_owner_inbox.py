"""The owner inbox publisher: owner events past a durable cursor, sent through a transport command."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import re
import shutil
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from tests.owner_event_fakes import FakeOwnerEvents
from tests.owner_inbox_fakes import RELAY, FakeInbox, StoreAnswer
from tests.po_card_fakes import DECISION_BODY, REF, OneCardBoard, SprintView, card
from ummanu.board.owner_events import PO_SESSION_MOVED_ACCOUNT, OwnerEvent, OwnerEventsUnavailable
from ummanu.cli import main as cli_main
from ummanu.config import validate
from ummanu.dispatch import owner_inbox, production
from ummanu.dispatch.claim import claim_ready_task
from ummanu.dispatch.host import CommandHostRuntime
from ummanu.dispatch.owner_inbox import (
    OwnerInboxConfig,
    inbox_findings,
    inbox_message,
    inbox_status,
    owner_inbox_config,
    publish_owner_events,
)
from ummanu.dispatch.po_executor import po_channel

INSTANCE = {
    "version": 1,
    "name": "example",
    "data_dir": "data",
    "offsite": {"instance_remote": "git@example.invalid:x/y.git"},
}
C1_ID = re.compile(r"[a-zA-Z0-9:_-]{1,96}")
#: The fake transport: records each stdin, then answers with the next queued answer (default published).
FAKE_TRANSPORT = """
import json, pathlib, sys, time
root = pathlib.Path(sys.argv[1])
data = sys.stdin.buffer.read()
with open(root / "received", "ab") as sink:
    sink.write(data + b"\\n")
queue = root / "answers"
answers = json.loads(queue.read_text()) if queue.exists() else []
answer = answers.pop(0) if answers else {"exit": 0, "line": {"status": "published", "id": json.loads(data)["id"]}}
queue.write_text(json.dumps(answers))
time.sleep(answer.get("sleep", 0))
if answer.get("line") is not None:
    print(json.dumps(answer["line"]))
if answer.get("stderr"):
    print(answer["stderr"], file=sys.stderr)
sys.exit(answer["exit"])
"""


class PublisherCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="owner-inbox-"))
        self.addCleanup(shutil.rmtree, self.dir)
        script = self.dir / "transport.py"
        script.write_text(FAKE_TRANSPORT, encoding="utf-8")
        self.transport = [sys.executable, "-I", str(script), str(self.dir)]
        self.store = FakeOwnerEvents()
        self.config: OwnerInboxConfig | None = owner_inbox_config({"owner_inbox": {"transport": self.transport}})
        self.payload: dict[str, Any] = {}
        self.now = datetime(2026, 9, 26, 13, tzinfo=UTC).timestamp()

    def runtime(self) -> SimpleNamespace:
        return SimpleNamespace(owner_inbox=self.config, reader=SimpleNamespace(client=self.store))

    def tick(self, *, at: float | None = None) -> list[dict[str, Any]]:
        with mock.patch.object(owner_inbox.time, "time", return_value=self.now if at is None else at):
            return publish_owner_events(self.runtime(), self.payload)

    def add(self, kind: str, key: str, *, subject: str | None = "sprint:7", text: str = "it happened") -> OwnerEvent:
        self.store.insert(kind, subject, text, key)
        return self.store.rows[max(self.store.rows)]

    def answer(self, *answers: dict[str, Any]) -> None:
        (self.dir / "answers").write_text(json.dumps(list(answers)), encoding="utf-8")

    def received(self) -> list[bytes]:
        path = self.dir / "received"
        return path.read_bytes().splitlines() if path.exists() else []

    def sent_ids(self) -> list[str]:
        return [json.loads(line)["id"] for line in self.received()]

    def state(self) -> dict[str, Any]:
        return self.payload[owner_inbox.STATE_KEY]

    def started(self) -> None:
        self.assertEqual([outcome["action"] for outcome in self.tick()], ["started"])


class ConfigTests(unittest.TestCase):
    def errors(self, section: object) -> list[Any]:
        document = copy.deepcopy(INSTANCE)
        document["owner_inbox"] = section
        return [error for error in validate(document, "instance", "instance.yaml") if error.path.startswith("owner_inbox")]

    def test_a_transport_and_optional_kinds_validate(self) -> None:
        self.assertEqual(self.errors({"transport": ["ssh", "dev@inbox.example"]}), [])
        self.assertEqual(self.errors({"transport": ["ssh", "dev@inbox.example"], "kinds": ["sprint_closed"]}), [])
        self.assertEqual(self.errors({"transport": ["ssh"], "kinds": ["po_question_waiting"]}), [])

    def test_a_malformed_section_fails_instance_validation(self) -> None:
        for section in (
            {},
            {"transport": []},
            {"transport": "ssh dev@inbox.example"},
            {"transport": [""]},
            {"transport": ["ssh"], "kinds": ["no_such_kind"]},
            {"transport": ["ssh"], "kinds": ["card_waits_for_person"]},
            {"transport": ["ssh"], "timeout": 5},
            ["ssh"],
        ):
            with self.subTest(section=section):
                self.assertTrue(self.errors(section))


class NotConfiguredTests(PublisherCase):
    def test_the_step_does_nothing_and_status_says_not_configured(self) -> None:
        self.config = None
        self.add("sprint_closed", "sprint_closed:sprint:7")

        self.assertEqual(self.tick(), [])

        self.assertEqual(self.payload, {})
        self.assertEqual(self.received(), [])
        status = inbox_status(INSTANCE, {"owner_inbox": {"cursor": 4}})
        self.assertEqual((status["configured"], status["state"]), (False, "not configured"))
        self.assertEqual(status["line"], "owner inbox: not configured")
        self.assertEqual(inbox_findings(status, self.now), [])


class PublishingTests(PublisherCase):
    def test_the_first_tick_starts_at_the_newest_event_and_sends_no_backlog(self) -> None:
        self.add("sprint_closed", "sprint_closed:sprint:1")
        newest = self.add("sprint_stopped", "sprint_stopped:sprint:2")

        self.started()
        self.assertEqual(self.tick(), [])

        self.assertEqual(self.state()["cursor"], newest.id)
        self.assertEqual(self.received(), [])

    def test_new_events_of_forwarded_kinds_go_in_id_order_and_others_only_move_the_cursor(self) -> None:
        self.started()
        closed = self.add("sprint_closed", "sprint_closed:sprint:7", text="sprint:7 closed: goal met")
        moved = self.add("po_session_moved", "po_session_moved:abc")
        stalled = self.add("sprint_stalled", "sprint_stalled:sprint:8:2026-09-26T12:00:00Z", subject="sprint:8")
        handed = self.add("card_handed_to_owner", "handover:kit-3:1", subject=None, text="answer the card")

        outcomes = self.tick()

        self.assertEqual([outcome["event_id"] for outcome in outcomes], [closed.id, stalled.id, handed.id])
        self.assertEqual({outcome["action"] for outcome in outcomes}, {"published"})
        messages = [json.loads(line) for line in self.received()]
        self.assertEqual(messages[0], {
            "kind": "task_result",
            "id": "ummanu:sprint_closed:sprint:7",
            "payload": "ummanu sprint_closed sprint:7\nsprint:7 closed: goal met",
            "source_ts": closed.created_at.timestamp(),
        })
        self.assertEqual(messages[1]["kind"], "task_blocked")
        self.assertEqual(messages[1]["id"], "ummanu:sprint_stalled:sprint:8:2026-09-26T12:00:00Z")
        self.assertEqual(messages[2]["payload"], "ummanu card_handed_to_owner\nanswer the card")
        self.assertEqual((self.state()["cursor"], self.state()["pending"]), (handed.id, 0))
        self.assertNotIn(moved.id, [outcome["event_id"] for outcome in outcomes])

    def test_configured_kinds_replace_the_defaults(self) -> None:
        self.config = OwnerInboxConfig(tuple(self.transport), ("po_session_moved",))
        self.started()
        self.add("sprint_closed", "sprint_closed:sprint:7")
        moved = self.add("po_session_moved", "po_session_moved:abc")

        self.assertEqual([outcome["event_id"] for outcome in self.tick()], [moved.id])

    def test_an_id_outside_the_c1_pattern_is_rewritten_and_a_long_one_hashed(self) -> None:
        dotted = self.add("provider_red", "provider_red:openai sub:2026-09-26 12.00")
        long_key = "sprint_stalled:sprint:9:" + "x" * 200
        long_a = self.add("sprint_stalled", long_key)
        long_b = self.add("sprint_stalled", long_key + "y")

        self.assertEqual(inbox_message(dotted)["id"], "ummanu:provider_red:openai_sub:2026-09-26_12_00")
        first, second = inbox_message(long_a)["id"], inbox_message(long_b)["id"]
        self.assertTrue(C1_ID.fullmatch(first) and C1_ID.fullmatch(second), (first, second))
        self.assertTrue(first.startswith("ummanu:sprint_stalled:sprint:9:x"))
        self.assertNotEqual(first, second)
        self.assertEqual(inbox_message(long_a)["id"], first)

    def test_the_payload_is_capped_at_the_c1_limit(self) -> None:
        event = OwnerEvent(1, "sprint_closed", "notice", "sprint:7", "é" * 40000, datetime.now(UTC), None, "k")

        payload = inbox_message(event)["payload"]

        self.assertLessEqual(len(payload.encode("utf-8")), owner_inbox.PAYLOAD_MAX_BYTES)
        self.assertTrue(payload.startswith("ummanu sprint_closed sprint:7\né"))

    def test_one_tick_sends_a_bounded_number_and_the_next_tick_the_rest(self) -> None:
        self.started()
        events = [self.add("sprint_closed", f"sprint_closed:sprint:{n}") for n in range(owner_inbox.SENDS_PER_TICK + 2)]

        first = self.tick()
        self.assertEqual(len(first), owner_inbox.SENDS_PER_TICK)
        self.assertEqual(self.state()["pending"], 2)
        second = self.tick()

        self.assertEqual([outcome["event_id"] for outcome in first + second], [event.id for event in events])
        self.assertEqual(self.state()["pending"], 0)

    def test_the_real_relay_publishes_what_the_tick_sends(self) -> None:
        socket_path = str(self.dir / "inbox.sock")
        key = self.dir / "producer.key"
        key.write_bytes(bytes(32))
        key.chmod(0o600)
        inbox = FakeInbox(socket_path, StoreAnswer())
        self.addCleanup(inbox.close)
        self.config = OwnerInboxConfig(
            (sys.executable, "-I", str(RELAY), "--socket", socket_path, "--key-file", str(key)), owner_inbox.DEFAULT_KINDS
        )
        self.started()
        self.add("sprint_closed", "sprint_closed:sprint:7", text="Готово ✓")

        [outcome] = self.tick()

        self.assertEqual(outcome["action"], "published")
        [body] = inbox.bodies
        packet = json.loads(body)["packet"]
        self.assertEqual((packet["kind"], packet["id"]), ("task_result", "ummanu:sprint_closed:sprint:7"))


class RetryAndDedupTests(PublisherCase):
    def test_a_retry_resends_byte_identical_input_and_published_is_never_sent_again(self) -> None:
        self.started()
        event = self.add("sprint_closed", "sprint_closed:sprint:7")
        cursor = self.state()["cursor"]
        self.answer({"exit": 75, "line": {"status": "unavailable", "reason": "inbox socket missing"}})

        [waiting] = self.tick()
        self.assertEqual((waiting["action"], waiting["outcome"]), ("retry", "unavailable"))
        self.assertEqual(self.state()["cursor"], cursor)
        self.assertEqual(self.state()["pending"], 1)
        [published] = self.tick()
        self.assertEqual(self.tick(), [])

        self.assertEqual(published["action"], "published")
        first, second = self.received()
        self.assertEqual(first, second)
        self.assertEqual(self.state()["cursor"], event.id)
        self.assertIsNone(self.state()["retry"])

    def test_every_retryable_answer_keeps_the_cursor(self) -> None:
        cases = {
            "no socket": {"exit": 75, "line": {"status": "unavailable", "reason": "no socket"}},
            "Connection refused": {"exit": 255, "stderr": "ssh: connect to host inbox.example port 22: Connection refused"},
            "internal: disk": {"exit": 4, "line": {"status": "refused", "code": "internal", "message": "disk"}},
        }
        for name, answer in cases.items():
            with self.subTest(name):
                self.payload = {}
                self.started()
                self.add("sprint_closed", f"sprint_closed:{name}")
                cursor = self.state()["cursor"]
                self.answer(answer)

                [outcome] = self.tick()

                self.assertEqual(outcome["action"], "retry")
                self.assertIn(name, outcome["message"])
                self.assertEqual(self.state()["cursor"], cursor)

    def test_a_timeout_keeps_the_cursor(self) -> None:
        self.started()
        self.add("sprint_closed", "sprint_closed:sprint:7")
        cursor = self.state()["cursor"]
        self.answer({"exit": 0, "sleep": 5, "line": {"status": "published"}})

        with mock.patch.object(owner_inbox, "SEND_TIMEOUT_SECONDS", 0.5):
            [outcome] = self.tick()

        self.assertEqual((outcome["action"], outcome["outcome"]), ("retry", "timeout"))
        self.assertEqual(self.state()["cursor"], cursor)

    def test_a_retry_stops_the_tick_so_later_events_keep_their_order(self) -> None:
        self.started()
        first = self.add("sprint_closed", "sprint_closed:sprint:1")
        self.add("sprint_closed", "sprint_closed:sprint:2")
        self.answer({"exit": 255, "stderr": "ssh: no route"})

        outcomes = self.tick()

        self.assertEqual([outcome["event_id"] for outcome in outcomes], [first.id])
        self.assertEqual(len(self.received()), 1)

    def test_a_held_failure_moves_on_and_does_not_stop_the_next_event(self) -> None:
        cases = {
            "conflict": {"exit": 3, "line": {"status": "conflict", "id": "x", "message": "id holds other content"}},
            "refused": {"exit": 4, "line": {"status": "refused", "code": "forbidden", "message": "no"}},
            "invalid": {"exit": 65, "line": {"status": "invalid", "reason": "source_ts is in the future"}},
            "config": {"exit": 78, "line": {"status": "config", "reason": "key file: mode 644"}},
        }
        for outcome_name, answer in cases.items():
            with self.subTest(outcome_name):
                self.payload = {}
                self.started()
                bad = self.add("sprint_stopped", f"sprint_stopped:{outcome_name}")
                good = self.add("sprint_closed", f"sprint_closed:{outcome_name}")
                self.answer(answer)

                held, published = self.tick()

                self.assertEqual((held["action"], held["outcome"], held["event_id"]), ("held", outcome_name, bad.id))
                self.assertEqual((published["action"], published["event_id"]), ("published", good.id))
                self.assertEqual(self.state()["cursor"], good.id)
                [record] = self.state()["held"]
                self.assertEqual((record["event_id"], record["outcome"]), (bad.id, outcome_name))
                self.assertTrue(record["message"])


class VisibilityTests(PublisherCase):
    def configured(self) -> dict[str, Any]:
        return {**INSTANCE, "owner_inbox": {"transport": self.transport}}

    def test_status_reports_cursor_pending_last_success_last_failure_and_held(self) -> None:
        self.assertEqual(inbox_status(self.configured(), {})["state"], "not started")
        self.started()
        self.add("sprint_stopped", "sprint_stopped:sprint:1")
        closed = self.add("sprint_closed", "sprint_closed:sprint:2")
        self.add("sprint_closed", "sprint_closed:sprint:3")
        self.answer(
            {"exit": 65, "line": {"status": "invalid", "reason": "payload is blank"}},
            {"exit": 0, "line": {"status": "published"}},
            {"exit": 75, "line": {"status": "unavailable", "reason": "no socket"}},
        )
        self.tick()

        status = inbox_status(self.configured(), self.payload)

        self.assertEqual((status["configured"], status["state"]), (True, "retrying"))
        self.assertEqual((status["cursor"], status["pending"]), (closed.id, 1))
        self.assertEqual(status["last_success_at"], "2026-09-26T13:00:00Z")
        self.assertEqual((status["last_failure"]["outcome"], status["last_failure"]["message"]),
                         ("unavailable", "no socket"))
        self.assertEqual(status["retry"]["event_id"], closed.id + 1)
        [held] = status["held"]
        self.assertEqual((held["outcome"], held["message"]), ("invalid", "payload is blank"))
        self.assertIn("1 held", status["line"])

    def test_doctor_names_a_retry_pending_over_ten_minutes(self) -> None:
        self.started()
        event = self.add("sprint_closed", "sprint_closed:sprint:7")
        self.answer({"exit": 255, "stderr": "ssh: connection timed out"},
                    {"exit": 255, "stderr": "ssh: connection timed out"})
        self.tick()
        self.tick(at=self.now + 300)
        status = inbox_status(self.configured(), self.payload)

        self.assertEqual(inbox_findings(status, self.now + 600), [])
        [finding] = inbox_findings(status, self.now + 601)

        self.assertEqual((finding["code"], finding["event_id"], finding["outcome"]),
                         ("owner_inbox_retry_pending", event.id, "unavailable"))
        self.assertIn("ssh: connection timed out", finding["message"])
        self.assertEqual(status["retry"]["attempts"], 2)

    def test_doctor_names_each_held_failure(self) -> None:
        self.started()
        event = self.add("sprint_closed", "sprint_closed:sprint:7")
        self.answer({"exit": 3, "line": {"status": "conflict", "id": "x", "message": "id holds other content"}})
        self.tick()

        [finding] = inbox_findings(inbox_status(self.configured(), self.payload), self.now)

        self.assertEqual((finding["code"], finding["event_id"], finding["outcome"]),
                         ("owner_inbox_held", event.id, "conflict"))
        self.assertIn("ummanu:sprint_closed:sprint:7", finding["message"])

    def test_a_failure_inside_the_step_is_a_degraded_outcome_naming_it(self) -> None:
        self.started()
        self.store.failing = OwnerEventsUnavailable("the board store did not answer")

        outcomes = self.tick()

        [degraded] = production.degraded_actions(outcomes)
        self.assertEqual(degraded["step"], "owner-inbox")
        self.assertIn("the board store did not answer", degraded["reason"])


class TickTests(PublisherCase):
    def stub_steps(self, **results: Any) -> None:
        """Every tick step before the owner event steps answers nothing, or its value in `results`."""
        seams = {
            "attempt_accounting.publish_pending_attempt_usage": [],
            "attempt_accounting.publish_pending_attempt_outcomes": [],
            "observer_fence": {},
            "_reconcile_production": [],
            "_advance_active": ([], [], {}),
            "reconcile_post_merge_watches": [],
            "reconcile_after_merge": [],
            "_reconcile_sprint_budget": [],
            "reconcile_observers": [],
            "_production_claim_ready": None,
            "notice_long_ready_skips": [],
            "notice_stalled_sprints": [],
            "reconcile_github_issue_claims": [],
            "reconcile_origin_returns": [],
        }
        for name, value in {**seams, **results}.items():
            self.enterContext(mock.patch("ummanu.dispatch.production." + name, return_value=value))

    def test_a_failed_step_degrades_the_production_tick_and_its_state_is_saved(self) -> None:
        (self.dir / "dispatcher").mkdir()
        host = mock.Mock(spec=CommandHostRuntime)
        host.mode = "real"
        host.committing.side_effect = lambda flush: contextlib.nullcontext()
        state = production.ProductionState(self.dir)
        state.save({"version": 1, owner_inbox.STATE_KEY: {"cursor": 3, "pending": 0}})
        self.store.failing = OwnerEventsUnavailable("the board store did not answer")
        runtime = SimpleNamespace(
            data_dir=self.dir, owner="unit-test", production_state=state, host=host,
            reader=mock.Mock(**{"list.return_value": []}, client=self.store),
            cleanup=mock.Mock(**{"replay.return_value": []}),
            pause=mock.Mock(**{"summary.return_value": {"paused": False, "mode": ""}}), owner_inbox=self.config,
        )
        self.stub_steps()

        result = production.production_tick(runtime)

        self.assertEqual(result["status"], "degraded")
        self.assertEqual([(action["step"], action["status"]) for action in result["actions"]],
                         [("owner-inbox", "degraded")])
        self.assertEqual(state.load()[owner_inbox.STATE_KEY]["cursor"], 3)

    def test_a_new_question_is_sent_in_the_tick_that_claims_its_card_and_read_after_its_completion_in_a_freeze(self) -> None:
        (self.dir / "dispatcher").mkdir()
        host = mock.Mock(spec=CommandHostRuntime)
        host.mode = "real"
        host.committing.side_effect = lambda flush: contextlib.nullcontext()
        state = production.ProductionState(self.dir)
        state.save({"version": 1, owner_inbox.STATE_KEY: {"cursor": 0, "pending": 0}})
        board = OneCardBoard(card())
        board.client = self.store
        pause = {"paused": False, "mode": ""}
        runtime = SimpleNamespace(
            data_dir=self.dir, owner="unit-test", production_state=state, host=host,
            reader=board, writer=board, audit=board, sprints=SprintView([]),
            po=po_channel(
                {"po": {"executor": "external"}},
                mock.Mock(**{"request.return_value": None, "queued.return_value": None, "refused.return_value": None}),
            ),
            save_records=lambda payload, records: None,
            cleanup=mock.Mock(**{"replay.return_value": []}),
            pause=mock.Mock(**{"summary.return_value": pause, "load.return_value": {}}), owner_inbox=self.config,
        )
        self.stub_steps(_production_claim_ready=claim_ready_task(runtime, board.show(REF), {}, {}, "attempt-1"))

        production.production_tick(runtime)

        [message] = [json.loads(line) for line in self.received()]
        self.assertTrue(message["payload"].startswith(f"ummanu po_question_waiting {REF}\n"))
        self.assertIn("The decision to take", message["payload"])
        self.assertEqual(message["kind"], "task_blocked")

        board.complete_as_po("decision", DECISION_BODY)
        pause.update(paused=True, mode="freeze")
        with mock.patch.object(production, "retry_pending_observer_stops", return_value=[]):
            production.production_tick(runtime)

        self.assertEqual(self.store.unread_count(), 0)

    def test_a_frozen_tick_sends_new_events_and_its_state_keeps_the_cursor(self) -> None:
        (self.dir / "dispatcher").mkdir()
        host = mock.Mock(spec=CommandHostRuntime)
        host.mode = "real"
        state = production.ProductionState(self.dir)
        state.save({"version": 1, owner_inbox.STATE_KEY: {"cursor": 0, "pending": 0}})
        event = self.add(PO_SESSION_MOVED_ACCOUNT, "k-1", subject="po-session:s-1")
        runtime = SimpleNamespace(
            data_dir=self.dir, owner="unit-test", production_state=state, host=host,
            reader=SimpleNamespace(client=self.store),
            pause=mock.Mock(**{"summary.return_value": {"paused": True, "mode": "freeze"}, "load.return_value": {}}), owner_inbox=self.config,
        )

        with mock.patch.object(production, "retry_pending_observer_stops", return_value=[]):
            first = production.production_tick(runtime)
            self.assertEqual(self.sent_ids(), ["ummanu:k-1"])
            self.assertEqual(state.load()[owner_inbox.STATE_KEY]["cursor"], event.id)
            production.production_tick(runtime)
            self.assertEqual(self.sent_ids(), ["ummanu:k-1"])

            self.store.failing = OwnerEventsUnavailable("the board store did not answer")
            failed = production.production_tick(runtime)

        self.assertEqual((first["status"], first["reason"]), ("skipped", "pipeline is frozen by pause"))
        self.assertEqual([(action["step"], action["action"]) for action in first["actions"]],
                         [("owner-inbox", "published")])
        self.assertEqual(failed["status"], "degraded")


class TestCommandTests(PublisherCase):
    def write_instance(self, document: dict[str, Any]) -> Path:
        path = self.dir / "instance" / "instance.yaml"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(document), encoding="utf-8")
        return path.parent

    def run_cli(self, instance: Path) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(owner_inbox.time, "time", return_value=1790000000.7):
            code = cli_main(["owner-inbox", "test", "--instance", str(instance)])
        return code, out.getvalue(), err.getvalue()

    def test_sends_one_task_result_through_the_transport_and_prints_the_relay_line(self) -> None:
        instance = self.write_instance({**INSTANCE, "owner_inbox": {"transport": self.transport}})

        code, out, _ = self.run_cli(instance)

        self.assertEqual(code, 0)
        [line] = self.received()
        message = json.loads(line)
        self.assertEqual((message["kind"], message["id"], message["source_ts"]),
                         ("task_result", "ummanu:test:1790000000", 1790000000))
        self.assertEqual(json.loads(out), {"status": "published", "id": "ummanu:test:1790000000"})

    def test_a_relay_refusal_is_printed_and_fails(self) -> None:
        instance = self.write_instance({**INSTANCE, "owner_inbox": {"transport": self.transport}})
        self.answer({"exit": 78, "line": {"status": "config", "reason": "key file: mode 644"}})

        code, out, err = self.run_cli(instance)

        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["status"], "config")
        self.assertIn("config: key file: mode 644", err)

    def test_an_instance_without_the_key_refuses(self) -> None:
        code, _, err = self.run_cli(self.write_instance(INSTANCE))

        self.assertEqual(code, 2)
        self.assertIn("not configured", err)
        self.assertEqual(self.received(), [])


if __name__ == "__main__":
    unittest.main()
