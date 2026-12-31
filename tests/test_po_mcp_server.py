"""The MCP server of external PO clients, driven by the SDK's own client over loopback HTTP."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import http.client
import importlib.util
import io
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest import mock

import ummanu
from tests.fakes.tick_board import SPRINT, CountingStore
from tests.head_registry import write_installed_pair
from tests.owner_event_fakes import FakeOwnerEvents
from ummanu.board.backend import record_key
from ummanu.board.owner_handover import OWNER_ANSWER, mark_values
from ummanu.board.sql_cards import BOARD_ID, SPRINT_BOARD_ID
from ummanu.cli import main
from ummanu.kernel.errors import TaskError
from ummanu.po_mcp.clients import clients_dir, issue_client, revoke_client
from ummanu.po_mcp.reads import COMMENT_TEXT_LIMIT
from ummanu.po_mcp.writes import PoWriteLayer

MCP_INSTALLED = importlib.util.find_spec("mcp") is not None
if MCP_INSTALLED:
    import uvicorn
    from mcp import Client
    from mcp.client.oauth import AuthorizationRequiredError, BearerAuth

    from ummanu.po_mcp.server import http_app

SPRINT_KEY = record_key("sprint", SPRINT)
HANDED_AT = "2026-10-02T08:00:00Z"
ANSWERED_AT = "2026-10-03T08:00:00Z"
CLAIMED_AT = "2026-10-01T08:00:00Z"
READ_TOOLS = {"open_questions", "read_card", "read_sprint", "list_sprints", "list_products"}
SETTLE_TOOLS = {"answer_decision", "complete_operation", "hand_to_owner", "record_owner_answer"}
WRITE_TOOLS = SETTLE_TOOLS | {"comment", "file_issue", "open_sprint"}
HEADS = """resources:
  claude-sub: {account: claude-subscription}
profiles:
  first-observer: {adapter: claude, resource: claude-sub}
  second-observer: {adapter: claude, resource: claude-sub}
role_defaults: {new_card: first-observer, reviewer: first-observer, observer: first-observer}
"""
MESSAGE = "https://chat.example.invalid/m/17"
CALL = json.dumps(
    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "open_questions", "arguments": {}}}
)
HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


def dod_item(identifier: str, state: str = "open") -> dict[str, Any]:
    met = state == "met"
    return {
        "id": identifier,
        "text": f"Item {identifier}",
        "state": state,
        "weight": None,
        "weight_reason": None,
        "evidence": "demo-4" if met else None,
        "met_by": {"role": "observer", "actor": "observer", "at": CLAIMED_AT} if met else None,
    }


class Board(CountingStore):
    """The in-memory board, with the `requests` ledger and a switch that makes the store unreachable."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        #: The status and record of each request id, in claim order.
        self.requests: dict[str, tuple[str, dict[str, Any]]] = {}
        self.owner_events = FakeOwnerEvents()
        self.unavailable = False
        self.calls = 0

    def call(self, method: str, **params: Any) -> Any:
        self.calls += 1
        if self.unavailable:
            raise TaskError("backend_unavailable", "the board store is unreachable", 1)
        return super().call(method, **params)

    def _rpc_getTaskByReference(self, *, project_id: int, reference: str) -> dict[str, Any] | None:
        if project_id == SPRINT_BOARD_ID:
            # The SQL store derives the row key first, which refuses a non-canonical number.
            record_key("sprint", reference)
        return super()._rpc_getTaskByReference(project_id=project_id, reference=reference)

    def _query(self, sql: str, params: Any = ()) -> list[tuple[Any, ...]]:
        if "FROM tasks" in sql:
            return []  # No card here has an origin that is owed a return.
        if "FROM products" in sql:
            row = self._rpc_getTaskByReference(project_id=BOARD_ID, reference=f"product:{params[0]}")
            return [] if row is None else [("active" if row["is_active"] else "archived",)]
        if "FROM requests" not in sql:
            return super()._query(sql, params)
        if "WHERE request_id = %s" in sql:
            status, record = self.requests.get(params[0], (None, None))
            if status is None or params[1:] not in ((), (status,)):
                return []
            return [(status, record)] if sql.startswith("SELECT status") else [(record,)]
        if "WHERE status = 'staged'" in sql:
            return [(record,) for status, record in self.requests.values() if status == "staged"]
        if "'event_id'" in sql:
            return [(key,) for key, (_, record) in self.requests.items() if record["event_id"] == params[0]]
        refs = [params[0]] if isinstance(params[0], str) else params[0]
        kinds = params[1] if len(params) > 1 else None
        return [
            (record,)
            for status, record in self.requests.values()
            if status == "committed" and record["ref"] in refs and (kinds is None or record["kind"] in kinds)
        ]

    def _execute(self, sql: str, params: Any = ()) -> int:
        if "INSERT INTO requests" in sql:
            self.requests[params[0]] = (params[3], json.loads(params[2]))
        elif "DELETE FROM requests" in sql:
            del self.requests[params[0]]
        return 1

    def _rpc_createTask(self, *, project_id: int, reference: str, **fields: Any) -> int:
        number = super()._rpc_createTask(project_id=project_id, reference=reference, **fields)
        if project_id == SPRINT_BOARD_ID:
            key = record_key("sprint", reference)
            self.rows[key], self.meta[key] = {**self.rows.pop(number), "id": key}, self.meta.pop(number)
            return key
        return number

    def _rpc_updateTask(self, *, id: int, **fields: Any) -> bool:
        self.rows[id].update(fields)
        return True

    def _rpc_addSwimlane(self, **_fields: Any) -> int:
        return 1

    def _commit_unless_nested(self) -> None:
        """Every statement is durable at once."""

    def state(self) -> Any:
        """Everything a write could change."""
        return copy.deepcopy(
            (self.rows, self.meta, self.comments, self.requests, dict(self.owner_events.rows))
        )

    def question(self, number: int, kind: str, claimed_at: str, **meta: str) -> None:
        self.add(number, "in_progress", kind=kind)
        self.meta[number].update(meta)
        ref = f"demo-{number}"
        record = {"ref": ref, "kind": "claimed", "event_id": f"claim-{number}", "occurred_at": claimed_at}
        self.requests[f"claim-{ref}"] = ("committed", record)

    def record(self, number: int, reference: str, title: str, *, closed: bool = False, **meta: str) -> None:
        """A Product or an Issue row."""
        self.add(number, "issues", closed=closed)
        self.rows[number].update(reference=reference, title=title)
        self.meta[number] = meta

    def product(self, number: int, name: str, *projects: str, closed: bool = False) -> None:
        fields = {"record_type": "product", "product_id": name, "product_projects": json.dumps(projects)}
        self.record(number, f"product:{name}", name.title(), closed=closed, **fields)

    def issue(
        self, number: int, name: str, priority: str = "P1", *, product: str = "demo", closed: bool = False
    ) -> None:
        fields = {"record_type": "issue", "issue_product": product, "issue_kind": "bug"}
        self.record(
            number, f"issue:{name}", f"Issue {name}", closed=closed, issue_priority=priority, **fields
        )

    def comment(self, number: int, *bodies: str) -> None:
        self.comments.setdefault(number, []).extend(
            {"comment": body, "date_creation": 1_790_000_000 + index} for index, body in enumerate(bodies)
        )


def write_instance(root: Path) -> tuple[Path, Path]:
    data_dir, instance = root / "data", root / "instance"
    data_dir.mkdir()
    instance.mkdir()
    write_config(instance, data_dir, "external")
    (instance / "projects").mkdir()
    for project in ("demo", "shop"):
        (instance / "projects" / f"{project}.yaml").write_text(
            f"id: {project}\nrepo: {root / project}\nenabled: true\nadapter: ummanu\ndefault_branch: main\n",
            encoding="utf-8",
        )
    write_installed_pair(instance, HEADS)
    return instance, data_dir


def write_config(instance: Path, data_dir: Path, executor: str) -> None:
    (instance / "instance.yaml").write_text(
        f"version: 1\nname: test\ndata_dir: {data_dir}\n"
        "offsite:\n  instance_remote: git@example.invalid:x/y.git\n"
        "sprint_budget:\n  signal: 4\n  hard: 9\n"
        f"po:\n  executor: {executor}\n",
        encoding="utf-8",
    )


@unittest.skipUnless(MCP_INSTALLED, "ummanu[memory] is not installed")
class PoMcpServerFixture(unittest.IsolatedAsyncioTestCase):
    """The server over an in-memory board, and one issued client."""

    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.instance, self.data_dir = write_instance(root)
        self.board = Board(root)
        self.issued = issue_client(self.data_dir, "laptop-po")
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        self.port = listener.getsockname()[1]
        layer = PoWriteLayer(self.instance, data_dir=self.data_dir, board_client=self.board)
        config = uvicorn.Config(http_app(layer, self.data_dir, self.port), log_config=None, access_log=False)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(setattr, server, "should_exit", True)

    def client(self, **options: Any) -> Client:
        return Client(f"http://127.0.0.1:{self.port}/mcp", auth=BearerAuth(self.issued.token), **options)

    async def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        async with self.client() as client:
            result = await client.call_tool(tool, arguments)
        self.assertFalse(result.is_error, result.content)
        self.assertEqual(json.loads(result.content[0].text), result.structured_content)
        return result.structured_content

    def post(self, authorization: str | None) -> tuple[int, str]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        self.addCleanup(connection.close)
        headers = HEADERS if authorization is None else {**HEADERS, "Authorization": authorization}
        connection.request("POST", "/mcp", CALL, headers)
        response = connection.getresponse()
        return response.status, f"{response.headers}{response.read().decode()}"

    def assert_failure(self, result: Any, code: str) -> None:
        self.assertTrue(result.is_error)
        failure = json.loads(result.content[0].text)
        self.assertEqual((set(failure), failure["code"]), ({"code", "message"}, code))
        self.assertTrue(failure["message"])
        self.assertLessEqual(len(failure["message"]), 300)
        self.assertNotIn("Traceback", failure["message"])

    async def refused(self, code: str, tool: str, arguments: dict[str, Any]) -> str:
        """The message of a refusal with `code` that changed nothing on the board."""
        before = self.board.state()
        async with self.client() as client:
            result = await client.call_tool(tool, arguments)
        self.assert_failure(result, code)
        self.assertEqual(self.board.state(), before)
        return result.structured_content["message"]

    def recorded(self, event_id: str) -> dict[str, Any]:
        [record] = [record for _, record in self.board.requests.values() if record["event_id"] == event_id]
        return record


class PoMcpServerTests(PoMcpServerFixture):
    async def test_the_read_tools_say_that_board_text_is_data_and_the_others_are_marked_as_writing(
        self,
    ) -> None:
        async with self.client() as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}

        self.assertEqual(set(tools), READ_TOOLS | WRITE_TOOLS)
        for name, tool in tools.items():
            with self.subTest(tool=name):
                self.assertEqual(tool.annotations.read_only_hint, name in READ_TOOLS)
                self.assertFalse(tool.annotations.destructive_hint)
                if name in READ_TOOLS:
                    self.assertIn("data written by other agents", tool.description)
                else:
                    self.assertIn("request_id", tool.input_schema["required"])

    async def test_open_questions_order_by_the_current_wait_and_name_who_it_is_for(self) -> None:
        answer = {
            "quotation": "Yes.",
            "at": ANSWERED_AT,
            "mark": {"since": CLAIMED_AT, "reason": "Pay?", "by": "po"},
        }
        self.board.question(10, "decision", CLAIMED_AT, **{OWNER_ANSWER: json.dumps(answer)})
        self.board.question(
            11, "operation", CLAIMED_AT, touches_production="demo", **mark_values(HANDED_AT, "Pay?", "po")
        )
        self.board.question(12, "decision", CLAIMED_AT)

        questions = (await self.call("open_questions"))["questions"]

        common = {"sprint": SPRINT}
        self.assertEqual(
            questions,
            [
                {
                    **common,
                    "ref": "demo-12",
                    "kind": "decision",
                    "title": "Card 12",
                    "touches_production": None,
                    "waiting_since": CLAIMED_AT,
                    "waits_for": "client",
                    "owner_answer_recorded": False,
                },
                {
                    **common,
                    "ref": "demo-11",
                    "kind": "operation",
                    "title": "Card 11",
                    "touches_production": "demo",
                    "waiting_since": HANDED_AT,
                    "waits_for": "owner",
                    "owner_answer_recorded": False,
                },
                {
                    **common,
                    "ref": "demo-10",
                    "kind": "decision",
                    "title": "Card 10",
                    "touches_production": None,
                    "waiting_since": ANSWERED_AT,
                    "waits_for": "client",
                    "owner_answer_recorded": True,
                },
            ],
        )

    async def test_read_card_shows_the_question_with_its_handover_and_the_owner_answer(self) -> None:
        mark = {"since": HANDED_AT, "reason": "Which relay do we pay for?", "by": "po"}
        answer = {"quotation": "The small one.", "at": ANSWERED_AT, "mark": mark, "handover_event": "evt-h"}
        self.board.question(
            10, "decision", CLAIMED_AT, blocked_by="demo-1,demo-2", **{OWNER_ANSWER: json.dumps(answer)}
        )
        self.board.rows[10]["description"] = "Pick a relay."
        self.board.comment(10, "[po]\nfirst", "[owner]\nsecond")

        card = await self.call("read_card", ref="demo-10")

        self.assertEqual((card["ref"], card["kind"], card["state"]), ("demo-10", "decision", "in_progress"))
        self.assertEqual(card["body"], "Pick a relay.")
        self.assertEqual(card["blocked_by"], ["demo-1", "demo-2"])
        self.assertEqual(card["handover"], {**mark, "event_id": "evt-h"})
        self.assertEqual(
            card["owner_answer"],
            {"text": "The small one.", "at": ANSWERED_AT, "relayed_by": None, "message_ref": None},
        )
        self.assertEqual(
            [(item["marker"], item["body"], item["cut"]) for item in card["comments"]["items"]],
            [("owner", "[owner]\nsecond", False), ("po", "[po]\nfirst", False)],
        )
        self.assertEqual(card["comments"]["left_out"], 0)

    async def test_long_comments_are_cut_from_the_oldest_and_counted(self) -> None:
        third = COMMENT_TEXT_LIMIT // 3
        bodies = [letter * (third + 1) for letter in "abcd"]
        self.board.comment(1, *bodies)
        self.board.comment(SPRINT_KEY, *bodies)
        self.board.comment(2, "old", "x" * (COMMENT_TEXT_LIMIT + 5))

        for tool, ref in (("read_card", "demo-1"), ("read_sprint", SPRINT)):
            with self.subTest(tool=tool):
                comments = (await self.call(tool, ref=ref))["comments"]
                self.assertEqual([item["body"][0] for item in comments["items"]], ["d", "c"])
                self.assertEqual(comments["left_out"], 2)

        [newest] = (oversized := (await self.call("read_card", ref="demo-2"))["comments"])["items"]
        self.assertEqual((len(newest["body"]), newest["cut"]), (COMMENT_TEXT_LIMIT, True))
        self.assertEqual(oversized["left_out"], 1)

    async def test_read_sprint_gives_the_context_of_its_cards(self) -> None:
        resume = {
            "selected_step": "demo-1",
            "selected_why": "first",
            "rejected_alternatives": "none",
            "current_task": "demo-1",
            "dod_state": "d1 met",
            "next_safe_step": "wait",
            "recorded_at": CLAIMED_AT,
        }
        self.board.meta[SPRINT_KEY].update(
            sprint_dod_items=json.dumps([dod_item("d1", "met"), dod_item("d2")]),
            sprint_current_task="demo-1",
            sprint_allowed_productions='["demo"]',
            sprint_resume=json.dumps(resume),
        )
        self.board.comment(SPRINT_KEY, "Opened.")

        sprint = await self.call("read_sprint", ref=SPRINT)

        self.assertEqual((sprint["goal"], sprint["status"]), ("Tick budget", "open"))
        self.assertEqual(
            [(item["id"], item["state"], item["evidence"]) for item in sprint["definition_of_done"]["items"]],
            [("d1", "met", "demo-4"), ("d2", "open", None)],
        )
        self.assertEqual(sprint["progress"], {"met": 1, "total": 2, "share": 0.5})
        self.assertEqual(sprint["budget"]["thresholds"], {"signal": 4, "hard": 9})
        self.assertEqual(sprint["allowed_productions"], ["demo"])
        self.assertEqual(sprint["owner_decisions"], [])
        self.assertEqual(sprint["current_cards"], ["demo-1"])
        self.assertEqual(sprint["resume"], resume)
        self.assertEqual([item["body"] for item in sprint["comments"]["items"]], ["Opened."])
        states = {card["ref"]: (card["state"], card["archived"]) for card in sprint["cards"]}
        self.assertEqual(states["demo-1"], ("in_progress", False))
        self.assertEqual(states["demo-5"], ("done", True))

    async def test_list_sprints_shows_open_ones_until_asked_for_more(self) -> None:
        closed = record_key("sprint", "sprint:2")
        self.board.rows[closed] = {
            **self.board.rows[SPRINT_KEY],
            "id": closed,
            "reference": "sprint:2",
            "date_creation": 1_790_000_000,
        }
        self.board.meta[closed] = {
            "sprint_status": "closed",
            "sprint_goal": "Done before",
            "sprint_dod_items": json.dumps([dod_item("d1", "met")]),
        }

        [listed] = (await self.call("list_sprints"))["sprints"]
        self.assertEqual((listed["ref"], listed["goal"], listed["status"]), (SPRINT, "Tick budget", "open"))
        self.assertIsNone(listed["progress"])

        [listed] = (await self.call("list_sprints", status="closed"))["sprints"]
        self.assertEqual((listed["ref"], listed["progress"]["share"]), ("sprint:2", 1.0))

        everything = await self.call("list_sprints", status="all", limit=1)
        self.assertEqual([row["ref"] for row in everything["sprints"]], ["sprint:2"])
        self.assertEqual(everything["left_out"], 1)

    async def test_list_products_shows_open_issues_by_priority_and_counts_those_past_the_limit(self) -> None:
        self.board.product(20, "demo", "demo", "shop")
        self.board.product(21, "empty", "shop")
        self.board.product(22, "retired", "shop", closed=True)
        self.board.issue(30, "later", "P2")
        self.board.issue(31, "urgent", "P0")
        self.board.issue(32, "gone", "P0", closed=True)

        products = (await self.call("list_products"))["products"]

        issues = [
            {"ref": "issue:urgent", "title": "Issue urgent", "kind": "bug", "priority": "P0"},
            {"ref": "issue:later", "title": "Issue later", "kind": "bug", "priority": "P2"},
        ]
        demo = {"ref": "product:demo", "title": "Demo", "projects": ["demo", "shop"]}
        empty = {"ref": "product:empty", "title": "Empty", "projects": ["shop"]}
        self.assertEqual(
            products,
            [
                {**demo, "issues": issues, "issues_left_out": 0},
                {**empty, "issues": [], "issues_left_out": 0},
            ],
        )
        [cut, _] = (await self.call("list_products", limit=1))["products"]
        self.assertEqual(cut, {**demo, "issues": issues[:1], "issues_left_out": 1})

    async def test_a_failed_call_carries_a_stable_code(self) -> None:
        cases = [
            ("read_card", {"ref": "demo-999"}, "not_found"),
            ("read_sprint", {"ref": "sprint:999"}, "not_found"),
            ("read_sprint", {"ref": "sprint:007"}, "validation"),
            ("read_card", {}, "validation"),
            ("read_card", {"ref": ["demo-1"]}, "validation"),
            ("list_sprints", {"status": "paused"}, "validation"),
            ("read_card", {"ref": "demo-1", "actor": "owner"}, "validation"),
            ("close_card", {}, "validation"),
        ]
        async with self.client() as client:
            for tool, arguments, code in cases:
                with self.subTest(tool=tool, arguments=arguments):
                    self.assert_failure(await client.call_tool(tool, arguments), code)
            self.board.unavailable = True
            for tool, arguments in (
                ("open_questions", {}),
                ("read_card", {"ref": "demo-1"}),
                ("read_sprint", {"ref": SPRINT}),
                ("list_sprints", {}),
                ("list_products", {}),
            ):
                with self.subTest(tool=tool, board="unavailable"):
                    self.assert_failure(await client.call_tool(tool, arguments), "backend_unavailable")

    async def test_a_defect_is_logged_and_its_text_stays_on_the_server(self) -> None:
        del self.board.meta[1]
        with self.assertLogs("ummanu.po_mcp.server", "ERROR") as logs:
            async with self.client() as client:
                result = await client.call_tool("read_card", {"ref": "demo-1"})
        self.assert_failure(result, "internal_error")
        self.assertNotIn("KeyError", result.content[0].text)
        self.assertIn("KeyError", "\n".join(logs.output))

    async def test_a_request_without_a_live_token_reaches_no_tool(self) -> None:
        token = self.issued.token
        client_id, secret = token.split(".")
        revoked = issue_client(self.data_dir, "phone-po")
        revoke_client(self.data_dir, revoked.client.client_id)
        cases = {
            "missing": None,
            "not a bearer": f"Basic {token}",
            "malformed": f"Bearer {secret}",
            "unknown": f"Bearer {'0' * 32}.{secret}",
            "wrong secret": f"Bearer {client_id}.{'x' * len(secret)}",
            "revoked": f"Bearer {revoked.token}",
        }
        with self.assertLogs(level="DEBUG") as logs:
            for name, authorization in cases.items():
                with self.subTest(token=name):
                    status, answer = self.post(authorization)
                    self.assertEqual(status, 401)
                    self.assertNotIn(secret, answer)
            self.assertEqual(self.board.calls, 0)
            self.assertEqual(self.post(f"Bearer {token}")[0], 200)
        self.assertGreater(self.board.calls, 0)
        written = "\n".join(logs.output)
        for held in (secret, revoked.token.split(".")[1]):
            self.assertNotIn(held, written)

    async def test_a_store_fault_refuses_the_request_and_is_logged(self) -> None:
        record = clients_dir(self.data_dir) / f"{self.issued.client.client_id}.json"
        record.write_text("{", encoding="utf-8")
        with self.assertLogs("ummanu.po_mcp.server", "ERROR") as logs:
            status, answer = self.post(f"Bearer {self.issued.token}")
        self.assertEqual((status, self.board.calls), (401, 0))
        self.assertIn(str(record), "\n".join(logs.output))
        self.assertNotIn(self.issued.token.split(".")[1], answer + "\n".join(logs.output))

    async def test_a_revocation_ends_a_connected_client_at_its_next_call(self) -> None:
        for mode in ("auto", "legacy"):
            with self.subTest(mode=mode):
                self.issued = issue_client(self.data_dir, f"{mode}-po")
                with self.assertRaises(AuthorizationRequiredError):
                    async with self.client(mode=mode) as client:
                        self.assertFalse((await client.call_tool("list_sprints", {})).is_error)
                        revoke_client(self.data_dir, self.issued.client.client_id)
                        calls = self.board.calls
                        await client.call_tool("list_sprints", {})
                self.assertEqual(self.board.calls, calls)

    async def test_each_call_is_attributed_to_the_client_of_its_token(self) -> None:
        for actor in ("tablet-po", "phone-po"):
            self.issued = issue_client(self.data_dir, actor)
            with self.assertLogs("ummanu.po_mcp.server", "INFO") as logs:
                await self.call("list_sprints")
            self.assertIn(
                f"client={self.issued.client.client_id} actor={actor} tool=list_sprints", logs.output[-1]
            )


class SettleToolTests(PoMcpServerFixture):
    """The writing tools. demo-10 is a decision, demo-11 an operation without a production."""

    def setUp(self) -> None:
        super().setUp()
        self.board.question(10, "decision", CLAIMED_AT)
        self.board.question(11, "operation", CLAIMED_AT, touches_production="none")

    def decision(self, **changes: str) -> dict[str, str]:
        fields = {"ref": "demo-10", "decision": "Take B.", "how_to_verify": "Read it.", "request_id": "r-1"}
        return {**fields, **changes}

    def operation(self, **changes: str) -> dict[str, str]:
        fields = {"ref": "demo-11", "what_was_done": "Ran it.", "how_to_verify": "Look.", "request_id": "r-1"}
        return {**fields, **changes}

    async def hand_over(self, ref: str = "demo-10", request_id: str = "h-1", reason: str = "Pay?") -> str:
        written = await self.call("hand_to_owner", ref=ref, reason=reason, request_id=request_id)
        return written["event_id"]

    def relay(self, handover_event: str, **changes: str) -> dict[str, str]:
        fields = {"ref": "demo-10", "handover_event": handover_event, "quotation": "Yes, pay it."}
        return {**fields, "message_ref": MESSAGE, "request_id": "a-1", **changes}

    async def test_a_completion_moves_the_card_to_done_with_its_record_under_the_actor_of_the_token(
        self,
    ) -> None:
        for tool, arguments, section in (
            ("answer_decision", self.decision(), "## Decision\n\nTake B."),
            ("complete_operation", self.operation(request_id="r-2"), "## What was done\n\nRan it."),
        ):
            with self.subTest(tool=tool):
                written = await self.call(tool, **arguments)

                card = await self.call("read_card", ref=arguments["ref"])
                self.assertEqual((written["ref"], written["action"]), (arguments["ref"], "completed"))
                self.assertEqual(card["state"], "done")
                [comment] = card["comments"]["items"]
                self.assertEqual(comment["marker"], "po")
                self.assertIn(section, comment["body"])
                actor = self.recorded(written["event_id"])["actor"]
                self.assertEqual((actor["role"], actor["id"]), ("po", "laptop-po"))

    async def test_a_handover_and_the_relayed_answer_show_who_passed_it_on(self) -> None:
        event_id = await self.hand_over()
        handover = (await self.call("read_card", ref="demo-10"))["handover"]
        self.assertEqual(
            (handover["reason"], handover["by"], handover["event_id"]), ("Pay?", "laptop-po", event_id)
        )
        [event] = self.board.owner_events.events()
        self.assertEqual((event.kind, event.subject_ref), ("card_handed_to_owner", "demo-10"))

        written = await self.call("record_owner_answer", **self.relay(event_id))

        self.assertEqual(self.recorded(written["event_id"])["actor"], {"role": "po", "id": "laptop-po"})
        card = await self.call("read_card", ref="demo-10")
        self.assertEqual((card["state"], card["handover"]), ("in_progress", handover))
        answer = card["owner_answer"]
        self.assertEqual(
            (answer["text"], answer["relayed_by"], answer["message_ref"]),
            ("Yes, pay it.", "laptop-po", MESSAGE),
        )
        await self.call("answer_decision", **self.decision())
        self.assertEqual((await self.call("read_card", ref="demo-10"))["state"], "done")

    async def test_a_repeat_answers_the_first_result_and_writes_nothing(self) -> None:
        handover = {"ref": "demo-10", "reason": "Pay?", "request_id": "h-1"}
        handed = await self.call("hand_to_owner", **handover)
        calls = [
            ("hand_to_owner", handover, handed),
            ("record_owner_answer", self.relay(handed["event_id"]), None),
            ("answer_decision", self.decision(), None),
        ]
        first = [answer or await self.call(tool, **arguments) for tool, arguments, answer in calls]
        before = self.board.state()

        repeated = [await self.call(tool, **arguments) for tool, arguments, _ in calls]

        self.assertEqual(repeated, first)
        self.assertEqual(self.board.state(), before)

    async def test_a_request_id_is_refused_for_another_write_of_its_client(self) -> None:
        event_id = await self.hand_over()
        relay = self.relay(event_id)
        await self.call("record_owner_answer", **relay)
        await self.call("answer_decision", **self.decision())
        for tool, arguments in (
            ("answer_decision", self.decision(decision="Take A.")),
            ("answer_decision", self.decision(how_to_verify="Ask me.")),
            ("complete_operation", self.operation()),
            ("hand_to_owner", {"ref": "demo-10", "reason": "Why?", "request_id": "h-1"}),
            ("hand_to_owner", {"ref": "demo-11", "reason": "Pay?", "request_id": "h-1"}),
            ("record_owner_answer", {**relay, "quotation": "No."}),
            ("record_owner_answer", {**relay, "message_ref": "another message"}),
        ):
            with self.subTest(tool=tool, arguments=arguments):
                self.assertIn("request_id", await self.refused("conflict", tool, arguments))

    async def test_two_clients_can_use_one_request_id(self) -> None:
        await self.call("answer_decision", **self.decision())
        self.issued = issue_client(self.data_dir, "phone-po")

        settled = await self.refused("conflict", "answer_decision", self.decision())
        written = await self.call("complete_operation", **self.operation())

        self.assertIn("already settled", settled)
        self.assertEqual(self.recorded(written["event_id"])["actor"]["id"], "phone-po")

    async def test_no_tool_writes_while_the_po_is_not_external(self) -> None:
        event_id = await self.hand_over()
        calls = [
            ("answer_decision", self.decision()),
            ("complete_operation", self.operation()),
            ("hand_to_owner", {"ref": "demo-11", "reason": "Pay?", "request_id": "h-2"}),
            ("record_owner_answer", self.relay(event_id)),
        ]
        write_config(self.instance, self.data_dir, "builtin")
        for tool, arguments in calls:
            with self.subTest(tool=tool):
                self.assertIn("po.executor", await self.refused("forbidden", tool, arguments))

        write_config(self.instance, self.data_dir, "external")
        await self.call("complete_operation", **self.operation())

    async def test_a_card_that_waits_for_the_owner_is_not_completed(self) -> None:
        for tool, arguments in (
            ("answer_decision", self.decision()),
            ("complete_operation", self.operation()),
        ):
            with self.subTest(tool=tool):
                await self.hand_over(arguments["ref"], f"h-{tool}")
                self.assertIn("record_owner_answer", await self.refused("forbidden", tool, arguments))

    async def test_an_operation_needs_its_production_allowed_or_an_owner_answer(self) -> None:
        self.board.meta[SPRINT_KEY]["sprint_allowed_productions"] = '["demo"]'
        for number, fields in (
            (12, {"touches_production": "shop"}),
            (13, {"touches_production": "demo", "sprint_ref": ""}),
            (14, {}),
        ):
            with self.subTest(fields=fields):
                self.board.question(number, "operation", CLAIMED_AT, **fields)
                ref = f"demo-{number}"
                call = self.operation(ref=ref, request_id=f"r-{number}")
                self.assertIn("hand_to_owner", await self.refused("forbidden", "complete_operation", call))

                event_id = await self.hand_over(ref, f"h-{number}")
                await self.call(
                    "record_owner_answer", **self.relay(event_id, ref=ref, request_id=f"a-{number}")
                )
                await self.call("complete_operation", **call)

        self.board.question(15, "operation", CLAIMED_AT, touches_production="demo")
        await self.call("complete_operation", **self.operation(ref="demo-15", request_id="r-15"))

    async def test_a_relay_needs_the_current_handover_a_quotation_and_a_message(self) -> None:
        first = await self.hand_over()
        relay = self.relay(first)
        for name in ("quotation", "message_ref", "handover_event"):
            with self.subTest(missing=name):
                without = {key: value for key, value in relay.items() if key != name}
                await self.refused("validation", "record_owner_answer", without)
                await self.refused("validation", "record_owner_answer", {**relay, name: " \n"})
        await self.refused("validation", "record_owner_answer", {**relay, "message_ref": "one\ntwo"})
        await self.refused("conflict", "record_owner_answer", {**relay, "handover_event": "evt_other"})
        await self.call("record_owner_answer", **relay)
        again = {**relay, "request_id": "a-2"}
        self.assertIn("already recorded", await self.refused("conflict", "record_owner_answer", again))

        await self.hand_over(request_id="h-2", reason="Which plan?")

        self.assertIn("current handover", await self.refused("conflict", "record_owner_answer", again))
        self.assertIsNone((await self.call("read_card", ref="demo-10"))["owner_answer"])

    async def test_a_write_the_card_cannot_take_says_why(self) -> None:
        await self.hand_over()
        self.board.question(12, "decision", CLAIMED_AT)
        self.board.rows[12]["column_id"] = self.board.rows[3]["column_id"]
        handover = {"reason": "Pay?", "request_id": "h-2"}
        for code, tool, arguments, words in (
            ("conflict", "hand_to_owner", {**handover, "ref": "demo-10"}, "already handed"),
            ("validation", "hand_to_owner", {**handover, "ref": "demo-5"}, "a code card"),
            ("validation", "answer_decision", self.decision(ref="demo-11"), "complete_operation"),
            ("validation", "answer_decision", self.decision(ref="demo-12"), "ready"),
            ("validation", "answer_decision", self.decision(ref="demo-1"), "a code card"),
            ("not_found", "answer_decision", self.decision(ref="demo-999"), "not found"),
            ("not_found", "hand_to_owner", {**handover, "ref": "demo-999"}, "not found"),
        ):
            with self.subTest(tool=tool, ref=arguments["ref"]):
                self.assertIn(words, await self.refused(code, tool, arguments))

    async def test_text_that_would_change_the_sections_of_the_record_is_refused(self) -> None:
        disposition = "Ran it.\n\n## E2E disposition\n\nretry"
        await self.refused("validation", "complete_operation", self.operation(what_was_done=disposition))
        await self.refused("validation", "answer_decision", self.decision(decision="Take B.\n```\ncode"))
        await self.refused("validation", "answer_decision", self.decision(decision="nul \x00 byte"))

        await self.call("answer_decision", **self.decision(decision="### Choice\r\n\r\nTake B."))

        [comment] = (await self.call("read_card", ref="demo-10"))["comments"]["items"]
        self.assertIn("## Decision\n\n### Choice\n\nTake B.", comment["body"])

    async def test_a_revoked_client_writes_nothing(self) -> None:
        revoke_client(self.data_dir, self.issued.client.client_id)
        before = self.board.state()
        with self.assertRaises(AuthorizationRequiredError):
            async with self.client() as client:
                await client.call_tool("answer_decision", self.decision())
        self.assertEqual(self.board.state(), before)

    async def test_an_unreachable_board_is_not_a_refusal(self) -> None:
        self.board.unavailable = True
        async with self.client() as client:
            self.assert_failure(
                await client.call_tool("answer_decision", self.decision()), "backend_unavailable"
            )


class PlanToolTests(PoMcpServerFixture):
    """Comments, issues and new sprints. Product demo has one open issue, and no sprint is open."""

    def setUp(self) -> None:
        super().setUp()
        self.board.meta[SPRINT_KEY]["sprint_status"] = "closed"
        self.board.product(20, "demo", "demo", "shop")
        self.board.issue(30, "open")
        self.calls = [
            ("comment", {"ref": "demo-1", "text": "Use B.", "request_id": "r-card"}),
            ("comment", {"ref": SPRINT, "text": "Slow down.", "request_id": "r-sprint"}),
            ("file_issue", self.issue()),
            ("open_sprint", self.sprint()),
        ]

    def issue(self, **changes: Any) -> dict[str, Any]:
        fields = {"product": "product:demo", "kind": "feature", "priority": "P2", "title": "Add a relay"}
        return {**fields, "description": "It is slow.", "request_id": "r-issue", **changes}

    def sprint(self, **changes: Any) -> dict[str, Any]:
        fields = {"goal": "Ship the relay", "definition_of_done": ["It runs.", "It is documented."]}
        scope = {"product": "product:demo", "issues": ["issue:open"], "projects": ["demo"]}
        return {**fields, **scope, "request_id": "r-open", **changes}

    def occupy(self, **meta: str) -> None:
        self.board.meta[SPRINT_KEY].update(sprint_status="open", **meta)

    async def test_a_comment_is_the_po_s_under_the_actor_of_the_token(self) -> None:
        for reader, (tool, arguments) in zip(("read_card", "read_sprint"), self.calls[:2], strict=True):
            with self.subTest(ref=arguments["ref"]):
                written = await self.call(tool, **arguments)

                self.assertEqual((written["ref"], written["action"]), (arguments["ref"], "commented"))
                self.assertEqual(
                    self.recorded(written["event_id"])["actor"], {"role": "po", "id": "laptop-po"}
                )
                [comment] = (await self.call(reader, ref=arguments["ref"]))["comments"]["items"]
                self.assertEqual(comment["body"], f"[po]\n{arguments['text']}")

    async def test_a_comment_leaves_a_card_waiting_for_the_owner(self) -> None:
        self.board.question(10, "decision", CLAIMED_AT)
        await self.call("hand_to_owner", ref="demo-10", reason="Pay?", request_id="h-1")
        handover = (await self.call("read_card", ref="demo-10"))["handover"]

        await self.call("comment", ref="demo-10", text="[owner]\nYes, pay it.", request_id="r-1")

        card = await self.call("read_card", ref="demo-10")
        self.assertEqual((card["handover"], card["owner_answer"]), (handover, None))
        [question] = (await self.call("open_questions"))["questions"]
        self.assertEqual(question["waits_for"], "owner")

    async def test_a_filed_issue_is_open_in_its_product(self) -> None:
        written = await self.call("file_issue", **self.issue())

        actor = self.recorded(written["event_id"])["actor"]
        self.assertEqual((actor["role"], actor["id"]), ("po", "laptop-po"))
        [product] = (await self.call("list_products"))["products"]
        self.assertIn(
            {"ref": written["ref"], "title": "Add a relay", "kind": "feature", "priority": "P2"},
            product["issues"],
        )
        [row] = [row for row in self.board.rows.values() if row["reference"] == written["ref"]]
        self.assertEqual(row["description"], "It is slow.")

    async def test_an_opened_sprint_has_the_default_observer_and_allows_no_production(self) -> None:
        written = await self.call("open_sprint", **self.sprint())

        self.assertEqual((written["ref"], written["action"]), ("sprint:2", "created"))
        self.assertEqual(self.recorded(written["event_id"])["actor"], {"role": "po", "id": "laptop-po"})
        sprint = await self.call("read_sprint", ref="sprint:2")
        self.assertEqual((sprint["goal"], sprint["status"]), ("Ship the relay", "open"))
        self.assertEqual(
            [(item["text"], item["state"]) for item in sprint["definition_of_done"]["items"]],
            [("It runs.", "open"), ("It is documented.", "open")],
        )
        self.assertEqual((sprint["allowed_productions"], sprint["owner_decisions"]), ([], []))
        stored = self.board.meta[record_key("sprint", "sprint:2")]
        self.assertEqual(json.loads(stored["sprint_observer"])["profile"], "first-observer")

    async def test_open_sprint_takes_no_grant_of_the_owner(self) -> None:
        for name, value in (
            ("allowed_productions", ["demo"]),
            ("standing_decisions", []),
            ("e2e_budget", 9),
            ("local_run_exceptions", []),
        ):
            with self.subTest(argument=name):
                message = await self.refused("validation", "open_sprint", self.sprint(**{name: value}))
                self.assertIn("unknown argument", message)

    async def test_a_repeat_answers_the_first_result_and_writes_nothing(self) -> None:
        first = [await self.call(tool, **arguments) for tool, arguments in self.calls]
        # Neither a new default head nor what happened to the sprint since changes the request.
        write_installed_pair(
            self.instance, HEADS.replace("observer: first-observer}", "observer: second-observer}")
        )
        self.board.meta[record_key("sprint", "sprint:2")]["sprint_status"] = "stopped"
        before = self.board.state()

        repeated = [await self.call(tool, **arguments) for tool, arguments in self.calls]

        self.assertEqual(repeated, first)
        self.assertEqual(self.board.state(), before)

    async def test_a_request_id_is_refused_for_another_write_of_its_client(self) -> None:
        for tool, arguments in self.calls:
            await self.call(tool, **arguments)
        [card, sprint, issue, opened] = [arguments for _, arguments in self.calls]
        for tool, arguments in (
            ("comment", {**card, "text": "Use A."}),
            ("comment", {**card, "ref": "demo-2"}),
            ("comment", {**card, "ref": "demo-999"}),
            ("comment", {**sprint, "ref": "demo-1"}),
            ("comment", {**card, "ref": SPRINT}),
            ("comment", {**card, "request_id": "r-open"}),
            ("file_issue", {**issue, "title": "Add two relays"}),
            ("file_issue", {**issue, "priority": "P0"}),
            ("file_issue", {**issue, "request_id": "r-card"}),
            ("open_sprint", {**opened, "goal": "Ship two relays"}),
            ("open_sprint", {**opened, "definition_of_done": ["It runs."]}),
            ("open_sprint", {**opened, "projects": ["shop"]}),
            ("open_sprint", {**opened, "request_id": "r-card"}),
            ("open_sprint", {**opened, "request_id": "r-issue"}),
        ):
            with self.subTest(tool=tool, arguments=arguments):
                self.assertIn("request_id", await self.refused("conflict", tool, arguments))

    async def test_two_clients_can_use_one_request_id(self) -> None:
        laptop = self.issued
        phone = issue_client(self.data_dir, "phone-po")
        for tool, arguments in self.calls[:3]:
            with self.subTest(tool=tool, request_id=arguments["request_id"]):
                self.issued = laptop
                mine = await self.call(tool, **arguments)
                self.issued = phone
                theirs = await self.call(tool, **arguments)
                self.assertNotEqual(theirs["event_id"], mine["event_id"])
                self.assertEqual(self.recorded(theirs["event_id"])["actor"]["id"], "phone-po")

        self.issued = laptop
        await self.call("open_sprint", **self.sprint())
        self.issued = phone
        self.assertIn("sprint:2", await self.refused("conflict", "open_sprint", self.sprint()))

    async def test_no_tool_writes_while_the_po_is_not_external(self) -> None:
        write_config(self.instance, self.data_dir, "builtin")
        for tool, arguments in self.calls:
            with self.subTest(tool=tool, request_id=arguments["request_id"]):
                self.assertIn("po.executor", await self.refused("forbidden", tool, arguments))

    async def test_a_sprint_is_refused_what_another_open_sprint_holds(self) -> None:
        self.occupy(sprint_product="demo", sprint_issues='["issue:open"]', sprint_reservations='["demo"]')
        message = await self.refused("conflict", "open_sprint", self.sprint())
        self.assertIn("demo held by sprint:1", message)
        self.assertIn("after it is closed", message)

        with (self.instance / "instance.yaml").open("a", encoding="utf-8") as config:
            config.write("open_sprint_limit: 2\n")
        self.occupy(sprint_repositories="[]")
        message = await self.refused("conflict", "open_sprint", self.sprint(projects=["shop"]))
        self.assertIn("already the product of open sprint sprint:1", message)

    async def test_a_reference_the_board_does_not_know_says_where_to_look(self) -> None:
        self.board.issue(31, "closed", closed=True)
        self.board.product(21, "other", "shop")
        self.board.product(22, "retired", "shop", closed=True)
        self.board.issue(32, "foreign", product="other")
        for code, tool, arguments, words in (
            ("not_found", "comment", {"ref": "demo-999", "text": "Hi.", "request_id": "r"}, "not found"),
            ("not_found", "comment", {"ref": "issue:open", "text": "Hi.", "request_id": "r"}, "not found"),
            ("not_found", "comment", {"ref": "sprint:99", "text": "Hi.", "request_id": "r"}, "not found"),
            ("validation", "comment", {"ref": "sprint:007", "text": "Hi.", "request_id": "r"}, "reference"),
            ("not_found", "file_issue", self.issue(product="product:none"), "list_products"),
            ("validation", "file_issue", self.issue(product="product:retired"), "list_products"),
            ("validation", "file_issue", self.issue(kind="chore"), "kind"),
            ("not_found", "open_sprint", self.sprint(product="product:none"), "list_products"),
            ("not_found", "open_sprint", self.sprint(issues=["issue:none"]), "list_products"),
            ("validation", "open_sprint", self.sprint(issues=["issue:closed"]), "is closed"),
            ("validation", "open_sprint", self.sprint(issues=["issue:foreign"]), "belongs to product"),
            ("validation", "open_sprint", self.sprint(projects=["none"]), "unknown registered project"),
            ("validation", "open_sprint", self.sprint(definition_of_done=[]), "definition_of_done"),
            ("validation", "open_sprint", self.sprint(definition_of_done=[" "]), "definition_of_done"),
        ):
            with self.subTest(tool=tool, arguments=arguments):
                self.assertIn(words, await self.refused(code, tool, arguments))

    async def test_an_installation_without_a_default_observer_is_a_fault_and_opens_nothing(self) -> None:
        write_installed_pair(self.instance, HEADS.replace(", observer: first-observer", ""))

        message = await self.refused("backend_unavailable", "open_sprint", self.sprint())

        self.assertIn("role_defaults.observer", message)


@unittest.skipUnless(MCP_INSTALLED, "ummanu[memory] is not installed")
class PoMcpServeCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root_logger, logger = logging.getLogger(), logging.getLogger("ummanu.po_mcp.server")
        self.enterContext(mock.patch.object(root_logger, "handlers", []))
        # SIGINT sets this process-wide flag, and every later SSE stream of the process would end at once.
        self.enterContext(mock.patch("sse_starlette.sse.AppStatus.should_exit", False))
        self.enterContext(mock.patch("sse_starlette.sse.AppStatus.enable_automatic_graceful_drain", True))
        self.addCleanup(root_logger.setLevel, root_logger.level)
        self.addCleanup(logger.setLevel, logger.level)

    def test_a_stop_signal_ends_the_process_while_a_client_holds_a_subscription_stream(self) -> None:
        instance, data_dir = write_instance(self.root)
        token = issue_client(data_dir, "laptop-po").token
        port = free_port()
        # The shorter limit only keeps the test fast.
        program = (
            "import sys; from ummanu.cli import main; from ummanu.po_mcp import server; "
            "server.STOP_SECONDS = 0.5; sys.exit(main(sys.argv[1:]))"
        )
        command = ["po-mcp-serve", "--instance", str(instance), "--port", str(port)]
        process = subprocess.Popen(
            [sys.executable, "-P", "-c", program, *command],
            env={**os.environ, "PYTHONPATH": str(Path(ummanu.__file__).parents[1])},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)

        async def stop_while_listening() -> int:
            async with (
                Client(f"http://127.0.0.1:{port}/mcp", auth=BearerAuth(token)) as client,
                client.listen(tools_list_changed=True),
            ):
                process.send_signal(signal.SIGTERM)
                return await asyncio.to_thread(process.wait, 20)

        wait_for(port)
        self.assertEqual(asyncio.run(stop_while_listening()), -signal.SIGTERM)

    def test_the_command_serves_loopback_only_until_stopped_and_logs_no_token(self) -> None:
        instance, data_dir = write_instance(self.root)
        token = issue_client(data_dir, "laptop-po").token
        port = free_port()

        def visit() -> tuple[bool, int, Any]:
            """Whether another loopback address answers, a request with the token in its URL, one call."""
            try:
                wait_for(port)
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
                with contextlib.closing(connection):
                    connection.request("GET", f"/mcp?token={token}")
                    status = connection.getresponse().status
                return listens("127.0.0.2", port), status, asyncio.run(call(port, token))
            finally:
                # The command holds the main thread, as in a terminal; this is its Ctrl-C.
                os.kill(os.getpid(), signal.SIGINT)

        async def call(port: int, token: str) -> Any:
            async with Client(f"http://127.0.0.1:{port}/mcp", auth=BearerAuth(token)) as client:
                return (await client.call_tool("open_questions", {})).structured_content

        written = io.StringIO()
        with ThreadPoolExecutor(1) as visitor:
            with contextlib.redirect_stdout(written), contextlib.redirect_stderr(written):
                visited = visitor.submit(visit)
                code = main(["po-mcp-serve", "--instance", str(instance), "--port", str(port)])
            elsewhere, status, answer = visited.result(timeout=4)

        self.assertEqual((code, elsewhere, status), (0, False, 401))
        self.assertEqual(answer["code"], "backend_unavailable")
        self.assertFalse(listens("127.0.0.1", port))
        self.assertIn("actor=laptop-po tool=open_questions result=backend_unavailable", written.getvalue())
        self.assertNotIn(token.split(".")[1], written.getvalue())


class PoMcpServePortTests(unittest.TestCase):
    def test_a_port_no_client_can_be_given_is_a_usage_error(self) -> None:
        for port in ("0", "-1", "65536", "http"):
            with self.subTest(port), contextlib.redirect_stderr(io.StringIO()) as written:
                code = main(["po-mcp-serve", "--instance", "/nowhere", f"--port={port}"])

                self.assertEqual(code, 2)
                self.assertIn("argument --port", written.getvalue())


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def listens(host: str, port: int) -> bool:
    try:
        socket.create_connection((host, port), timeout=1).close()
    except ConnectionRefusedError:
        return False
    return True


def wait_for(port: int) -> None:
    deadline = time.monotonic() + 4
    while not listens("127.0.0.1", port):
        if time.monotonic() > deadline:
            raise AssertionError("the server did not start")
        time.sleep(0.01)


if __name__ == "__main__":
    unittest.main()
