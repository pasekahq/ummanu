"""Every document the PO layer answers validates against `web-po`, hermetically.

The layer, the PO service, its queue and its runner are the product's; the store is in memory and a
turn's process is a stand-in the test ends. `test_web_po_operations` validates the session document
over PostgreSQL.
"""

from __future__ import annotations

import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests.po_checkpoint_fixtures import po_records
from tests.po_fake_store import FakePoStore
from tests.web_fakes import Recording
from tests.web_head_view_fixtures import _instance
from ummanu.config import validate
from ummanu.po import runner as po_runner
from ummanu.po.client import write_restart_marker
from ummanu.po.service import PoService
from ummanu.po.store import COMPLETED, FAILED, INTERRUPTED, RUNNING
from ummanu.web.app import WebApp
from ummanu.webproto.errors import InstallationUnavailable
from ummanu.webproto.po_ops import PoLayer
from ummanu.webproto.reads import ReadLayer

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
MODELS = {"claude": ("opus",), "codex": ("gpt-6-sol",)}
DEADLINE = 10


class StandInProcess:
    """A turn's process that runs until the test (or a kill) ends it; the pid is no real process."""

    pid = 999999999

    def __init__(self, ended: threading.Event) -> None:
        self.ended = ended

    def wait(self, timeout: float | None = None) -> int:
        if not self.ended.wait(DEADLINE):
            raise AssertionError("the test left a turn running")
        return 0


class PoDocuments(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.instance = _instance(self.root)
        self.data = self.root / "data"
        (self.data / "po").mkdir()
        self.store = FakePoStore()
        self.ended = threading.Event()
        self.answer = {
            "type": "result",
            "result": "done",
            "modelUsage": {"claude-opus-5-5": {"outputTokens": 1}},
        }
        self.runner = po_runner.PoRunner(
            self.store, self.data, head_specs={}, env={}, turn_launcher=self.launch
        )
        self.enterContext(
            mock.patch.object(po_runner, "_kill_group", side_effect=lambda _pid: self.ended.set())
        )
        self.service = PoService(self.runner, data_dir=self.data, models=MODELS)
        # The service answers the operations its client forwards, under the same names and fields.
        self.layer: Any = PoLayer(
            self.instance, data_dir=self.data, store=self.store, client=self.service, models=MODELS
        )

    def launch(self, session, seq, _argv, files, _environment, _spec) -> StandInProcess:
        files.stdout.write_text(json.dumps({**self.answer, "session_id": session.cli_session_id}))
        files.stderr.write_text("")
        self.addCleanup(self.finish, session.session_id, seq)
        return StandInProcess(self.ended)

    def valid(self, document: dict[str, Any], kind: str) -> dict[str, Any]:
        self.assertEqual(document["kind"], kind)
        self.assertEqual(validate(document, "web-po", kind), [], json.dumps(document))
        return document

    def session(self, request_id: str = "create-1") -> str:
        created = self.layer.po_create_session(
            request_id=request_id, cli="claude", model="opus", effort="high"
        )
        return self.valid(created, "po_session_created")["session_id"]

    def send(self, session_id: str, request_id: str, kind: str, **fields: Any) -> dict[str, Any]:
        sent = self.layer.po_send(request_id=request_id, session_id=session_id, text=request_id, **fields)
        return self.valid(sent, kind)

    def finish(self, session_id: str, seq: int) -> None:
        self.ended.set()
        self.runner.wait(session_id, seq, DEADLINE)
        self.ended.clear()

    def page(self, session_id: str) -> dict[str, Any]:
        return self.valid(self.layer.po_session(session_id), "po_session")


class PoSchemaTests(PoDocuments):
    def test_the_lists_validate_empty_and_with_open_and_closed_sessions(self) -> None:
        self.valid(self.layer.po_models(), "po_models")
        self.valid(self.layer.po_running_count(), "po_running")
        self.assertEqual(self.valid(self.layer.po_overview(), "po_overview")["sessions"], [])
        kept, gone = self.session(), self.session("create-2")
        self.send(kept, "hello", "po_turn_started")
        self.valid(self.layer.po_rename(session_id=kept, title="Plan"), "po_session_renamed")
        self.valid(self.layer.po_rename(session_id=gone, title=""), "po_session_renamed")
        self.valid(self.layer.po_close(session_id=gone), "po_session_closed")
        [listed] = self.valid(self.layer.po_overview(), "po_overview")["sessions"]
        self.assertEqual((listed["first_message"], listed["running"]), ("hello", True))
        [closed] = self.valid(self.layer.po_overview(closed=True), "po_overview")["sessions"]
        self.assertIsNone(closed["first_message"])
        titles = self.valid(self.layer.po_session_titles([kept, gone, "unknown"]), "po_session_titles")
        self.assertEqual({row["state"] for row in titles["sessions"].values()}, {"open", "closed"})
        self.assertEqual(self.page(gone)["session"]["closed_by"], "owner")

    def test_a_session_validates_through_its_turns_and_its_queue(self) -> None:
        session_id = self.session()
        self.assertTrue(
            self.layer.po_create_session(request_id="create-1", cli="claude", model="opus", effort="high")[
                "repeated"
            ]
        )
        self.assertIsNone(self.page(session_id)["last_turn"])
        image = self.valid(self.layer.po_attach(session_id=session_id, data=PNG), "po_attachment")
        for repeated in (False, True):
            sent = self.send(session_id, "look", "po_turn_started", attachments=[image["name"]])
            self.assertEqual((sent["state"], sent["repeated"]), (RUNNING, repeated))
        self.send(session_id, "then", "po_turn_queued")
        page = self.page(session_id)
        self.assertEqual((page["running_seq"], len(page["queued"]), page["queue_hold"]), (1, 1, None))
        self.assertEqual(page["feed"][0]["metadata"], {"attachments": [image["name"]]})

        write_restart_marker(self.data, "upgrade")
        self.assertEqual(self.page(session_id)["queue_hold"]["reason"], "restart_pending")
        self.service.marker.unlink()

        self.finish(session_id, 1)
        self.answer = {"type": "result", "is_error": True, "result": "refused"}
        self.service.pump()
        self.finish(session_id, 2)
        self.send(session_id, "last", "po_turn_started")
        self.assertIsNone(self.valid(self.layer.po_stop(session_id=session_id, seq=2), "po_stop")["turn"])
        self.assertTrue(self.valid(self.layer.po_stop(session_id=session_id, seq=3), "po_stop")["stopped"])
        page = self.page(session_id)
        self.assertEqual([turn["state"] for turn in page["turns"]], [COMPLETED, FAILED, INTERRUPTED])
        self.assertEqual(page["session"]["resolved_model"], None)

    def test_a_send_answered_from_its_acceptance_validates_without_a_turn_state(self) -> None:
        session_id = self.session()
        self.send(session_id, "hello", "po_turn_started")
        with mock.patch.object(self.service, "_sent", side_effect=RuntimeError("the store went away")):
            answer = self.service.handle(
                {"op": "submit", "session_id": session_id, "text": "hello", "request_id": "hello"}
            )["result"]
        with mock.patch.object(self.service, "submit", return_value=answer):
            self.assertIsNone(self.send(session_id, "hello", "po_turn_started")["state"])

    def test_a_queue_held_by_recovery_validates(self) -> None:
        session_id = self.session()
        self.service.queue.put(session_id=session_id, text="later", request_id="later", source="web")
        self.service.admission.begin(po_records())
        self.assertEqual(self.page(session_id)["queue_hold"]["reason"], "recovery_hold")
        self.service.admission.path.write_text("{")
        self.assertEqual(self.page(session_id)["queue_hold"]["reason"], "recovery_invalid")

    def test_a_config_that_stops_answering_leaves_a_session_no_efforts(self) -> None:
        session_id = self.session()
        layer = PoLayer(self.instance, data_dir=self.data, store=self.store)
        self.assertEqual(
            set(self.valid(layer.po_session(session_id), "po_session")["efforts"]), {"claude", "codex"}
        )
        self.valid(layer.po_models(), "po_models")
        with mock.patch.object(layer, "_instance_config", side_effect=[{}, InstallationUnavailable("gone")]):
            self.assertEqual(self.valid(layer.po_session(session_id), "po_session")["efforts"], {})


class SessionRouteTests(PoDocuments):
    CARDS = (
        {
            "ref": "ummanu-1",
            "title": "Decide",
            "type": "decision",
            "state": "done",
            "origin": {"po_session": "{session}", "returns": [{"state": "done", "status": "delivered"}]},
        },
        {"ref": "ummanu-2", "title": "Run", "po_execution": {"executor": "{session}"}},
        {"ref": "ummanu-3", "title": "Inherit", "state": "ready", "origin": {"current_session": "{session}"}},
    )

    def route(self, session_id: str, reads: Any, query: str = "") -> dict[str, Any]:
        app = WebApp(reads, *(Recording() for _ in range(7)), po=self.layer)
        response = app.handle("GET", f"/po/api/sessions/{session_id}", query=query)
        self.assertEqual(response.status, 200)
        return self.valid(json.loads(response.body), "po_session")

    def test_the_json_route_validates_with_the_cards_the_session_delegated(self) -> None:
        session_id = self.session()
        cards = json.loads(json.dumps(self.CARDS).replace("{session}", session_id))
        reads = ReadLayer(self.instance, board_client=object(), clock=lambda: 1.0)
        with mock.patch("ummanu.webproto.reads.TaskReader") as reader:
            reader.return_value.list.return_value = cards
            items = self.route(session_id, reads)["delegated"]["items"]
            self.assertEqual([item["relation"] for item in items], ["delegated", "assigned", "inherited"])
            reader.return_value.list.side_effect = RuntimeError("the board is down")
            self.assertIsNone(self.route(session_id, reads)["delegated"]["items"])
        self.assertIsNone(self.route(session_id, reads, query="cards=0")["delegated"])
        refused = self.route(session_id, ReadLayer(self.root / "missing"))["delegated"]["source"]
        self.assertEqual(refused["state"], "unavailable")


class PoSchemaRefusalTests(PoDocuments):
    def test_a_document_that_contradicts_itself_or_the_vocabulary_is_refused(self) -> None:
        session_id = self.session()
        self.send(session_id, "hello", "po_turn_started")
        page = self.layer.po_session(session_id)
        changes = {
            "a running session names its turn": {"running_seq": None},
            "turns have a last one": {"last_turn": None},
            "nothing queued holds nothing": {
                "queue_hold": {"reason": "recovery_hold", "detail": "held", "retryable": True}
            },
            "a closed session says when": {
                "session": {**page["session"], "state": "closed", "running": False}
            },
            "a running turn has not finished": {"turns": [{**page["turns"][0], "finished_at": "2026-01-01"}]},
            "a feed role is the owner or the agent": {"feed": [{**page["feed"][0], "role": "system"}]},
            "a field the schema does not name": {"extra": 1},
            "a kind the layer does not answer": {"kind": "po_attachment_bytes"},
        }
        for why, change in changes.items():
            with self.subTest(why):
                self.assertNotEqual(validate({**copy.deepcopy(page), **change}, "web-po", why), [])


if __name__ == "__main__":
    unittest.main()
