"""PO turns on another account of the same CLI, and the owner told once when no PO account is ready.

A real `PoRunner` and `PoService` run the fake CLIs of `tests.po_cli_fakes` with a registry of two claude
accounts (the second through its `claude_settings` file) and one codex account; resource verdicts are
`HeadHealth` records in a temporary data dir and owner events land in `tests.owner_event_fakes`.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.owner_event_fakes import FakeOwnerEvents
from tests.po_cli_fakes import (
    FAKE_CLAUDE,
    FAKE_CODEX,
    SETTLE_SECONDS,
    eventually,
    kill_live_turns,
    unscoped_test_launch,
)
from tests.po_fake_store import FakeBoard, FakePoStore
from ummanu.board.owner_events import NEEDS_OWNER, PO_SESSION_MOVED_ACCOUNT
from ummanu.board.production_rights import (
    CARD_INPUT,
    DELEGATED_RESULT_INPUT,
    WAIT_KIND,
    WAIT_OUTCOME_INPUT,
    card_facts,
)
from ummanu.head_health import HeadHealth, until_text
from ummanu.po import store as po_store
from ummanu.po.runner import PoRunner
from ummanu.po.service import PoService
from ummanu.runtime.head.spec import HeadSpec

MODELS = {"claude": ("opus",), "codex": ("gpt-6-sol",)}
HELD = 4102444800.0
LATER = 4102531200.0


def limit(reset: float) -> str:
    return f"Claude AI usage limit reached|{int(reset)}"


class PoAccountFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="po-")))
        self.data = self.root / "data"
        (self.data / "po").mkdir(parents=True)
        home = self.data / "codex-home"
        home.mkdir()
        (home / "auth.json").write_text('{"tokens": "fixture"}\n', encoding="utf-8")
        executables = {}
        for name, body in (("claude", FAKE_CLAUDE), ("codex", FAKE_CODEX)):
            path = self.root / "bin" / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(body, encoding="utf-8")
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
            executables[name] = str(path)
        self.log = self.root / "fake.log"
        self.swarm = self.root / "swarm.settings.json"
        self.swarm.write_text('{"env": {}}\n', encoding="utf-8")
        profiles = {
            "claude-opus-high": {"adapter": "claude", "model": "opus", "effort": "high", "resource": "claude-sub"},
            "claude-opus-high-swarm": {"adapter": "claude", "model": "opus", "effort": "high",
                                       "resource": "claude-swarm", "claude_settings": str(self.swarm)},
            "codex-sol-high": {"adapter": "codex", "model": "gpt-6-sol", "effort": "high", "resource": "openai-sub"},
        }
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("UMMANU_CODEX_HOME", None)
        self.runner = PoRunner(
            FakePoStore(FakeBoard()),
            self.data,
            executables=executables,
            turn_launcher=unscoped_test_launch,
            head_specs={name: HeadSpec.from_profile(name, profile) for name, profile in profiles.items()},
            env={**os.environ, "FAKE_LOG": str(self.log), "FAKE_CODEX_HOME": str(home)},
        )
        self.events = FakeOwnerEvents()
        self.service = PoService(self.runner, data_dir=self.data, models=MODELS, owner_events=self.events)
        self.addCleanup(kill_live_turns, self.runner)

    def hold(self, resource: str, until: float = HELD) -> None:
        HeadHealth(None, self.data).record(resource, "exhausted", f"{resource} spent", until=until)

    def run_turn(self, session_id: str, text: str) -> po_store.Turn:
        turn = self.runner.send(session_id, text)
        return self.runner.wait(session_id, turn.seq, SETTLE_SECONDS)

    def calls(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def accounts(self) -> list[tuple[str, str | None]]:
        return [
            (call["cli"], call["argv"][call["argv"].index("--settings") + 1] if "--settings" in call["argv"] else None)
            for call in self.calls()
        ]

    def health(self) -> dict:
        return json.loads((self.data / "dispatcher" / "resource_health.json").read_text(encoding="utf-8"))

    def test_a_refused_turn_runs_on_the_ready_account_of_its_cli_before_the_other_cli(self) -> None:
        self.log.with_name(self.log.name + ".refuse-claude").write_text(limit(HELD) + "\n", encoding="utf-8")
        session = self.runner.create_session("claude", "opus", "high")

        turn = self.run_turn(session.session_id, "hello")

        self.assertEqual(turn.state, po_store.COMPLETED, turn.reason)
        self.assertEqual(self.accounts(), [("claude", None), ("claude", str(self.swarm))])
        first, retry = self.calls()
        self.assertNotEqual(first["argv"][-1], retry["argv"][-1])
        self.assertIn("in a new conversation", retry["prompt"])
        self.assertEqual(self.health()["claude-sub"]["until"], HELD)
        self.assertNotIn("claude-swarm", self.health())
        [event] = self.events.rows.values()
        self.assertEqual((event.kind, event.event_class), (PO_SESSION_MOVED_ACCOUNT, NEEDS_OWNER))
        self.assertIn("moved from account claude-sub to claude-swarm", event.text)
        self.assertIn("new conversation", event.text)

        # While claude-sub is held, the next turn resumes that conversation on claude-swarm directly.
        self.assertEqual(self.run_turn(session.session_id, "again").state, po_store.COMPLETED)
        self.assertEqual(self.calls()[-1]["argv"][-2:], ["--resume", retry["argv"][-1]])
        self.assertEqual(self.accounts()[-1], ("claude", str(self.swarm)))
        self.assertEqual(len(self.events.rows), 1)

    def test_a_turn_avoids_the_account_whose_limit_is_for_its_model(self) -> None:
        self.runner.head_specs["claude-sonnet"] = HeadSpec.from_profile(
            "claude-sonnet", {"adapter": "claude", "model": "sonnet", "effort": "high", "resource": "claude-sub"}
        )
        health = HeadHealth(None, self.data)
        health.record("claude-sub", "exhausted", "You've hit your Opus limit", until=HELD)
        health.record("claude-sub", "ready", "probe succeeded")

        for model, account in (("opus", str(self.swarm)), ("sonnet", None)):
            session = self.runner.create_session("claude", model, "high")
            self.assertEqual(self.run_turn(session.session_id, "hello").state, po_store.COMPLETED)
            self.assertEqual(self.accounts()[-1], ("claude", account))

    def test_a_turn_after_a_stopped_move_goes_on_when_claude_saved_no_conversation(self) -> None:
        session = self.runner.create_session("claude", "opus", "high")
        self.assertEqual(self.run_turn(session.session_id, "remember the plum").state, po_store.COMPLETED)
        self.log.with_name(self.log.name + ".refuse-claude").write_text(limit(HELD) + "\n", encoding="utf-8")
        self.runner.send(session.session_id, "SLEEP NOPERSIST")
        eventually(lambda: self.log.with_name(self.log.name + ".pids").exists(), "the moved turn did not start")
        self.assertEqual(self.runner.stop(session.session_id).state, po_store.INTERRUPTED)
        lost = self.runner.store.session(session.session_id).cli_session_id
        self.assertNotEqual(lost, session.cli_session_id)

        turn = self.run_turn(session.session_id, "and now?")

        self.assertEqual(turn.state, po_store.COMPLETED, turn.reason)
        refused, renewed = self.calls()[-2:]
        self.assertEqual(refused["argv"][-2:], ["--resume", lost])
        self.assertEqual(renewed["argv"][-2], "--session-id")
        self.assertNotIn(renewed["argv"][-1], (lost, session.cli_session_id))
        self.assertIn("remember the plum", renewed["prompt"])
        self.assertTrue(renewed["prompt"].endswith("and now?"))
        # The next turn resumes the new conversation, with nothing repeated.
        self.assertEqual(self.run_turn(session.session_id, "go on").state, po_store.COMPLETED)
        self.assertEqual(self.calls()[-1]["argv"][-2:], ["--resume", renewed["argv"][-1]])
        self.assertEqual(self.calls()[-1]["prompt"], "go on")

    def test_a_removed_conversation_is_replaced_and_a_refusal_there_carries_its_history_once(self) -> None:
        session = self.runner.create_session("claude", "opus", "high")
        self.assertEqual(self.run_turn(session.session_id, "remember the plum").state, po_store.COMPLETED)
        self.log.with_name(self.log.name + ".saved").unlink()
        self.log.with_name(self.log.name + ".refuse-claude").write_text(limit(HELD) + "\n", encoding="utf-8")
        turn = self.run_turn(session.session_id, "go on")

        self.assertEqual(turn.state, po_store.COMPLETED, turn.reason)
        self.assertEqual(self.accounts()[-3:], [("claude", None), ("claude", None), ("claude", str(self.swarm))])
        moved = self.calls()[-1]["prompt"]
        self.assertEqual(moved.count("--- session history ---"), 1)
        self.assertIn("[owner 1] remember the plum", moved)
        self.assertIn("claude-swarm", moved)
        self.assertTrue(moved.endswith("go on"))

    def test_with_its_own_account_and_the_other_cli_red_a_turn_completes_on_the_ready_account(self) -> None:
        self.hold("claude-sub")
        self.hold("openai-sub")
        session = self.runner.create_session("claude", "opus", "high")

        turn = self.run_turn(session.session_id, "hello")

        self.assertEqual(turn.state, po_store.COMPLETED, turn.reason)
        self.assertEqual(self.accounts(), [("claude", str(self.swarm))])
        [event] = self.events.rows.values()
        self.assertEqual((event.kind, event.subject_ref), (PO_SESSION_MOVED_ACCOUNT, f"po-session:{session.session_id}"))
        self.assertIn("moved from account claude-sub to claude-swarm", event.text)
        self.assertIn("the conversation continues", event.text)

    def test_a_refusal_marks_red_the_account_the_turn_ran_on(self) -> None:
        self.hold("claude-sub")
        Path(str(self.swarm) + ".refuse").write_text(limit(LATER) + "\n", encoding="utf-8")
        session = self.runner.create_session("claude", "opus", "high")

        turn = self.run_turn(session.session_id, "hello")

        self.assertEqual(turn.state, po_store.COMPLETED, turn.reason)
        self.assertEqual(self.accounts(), [("claude", str(self.swarm)), ("codex", None)])
        health = self.health()
        self.assertEqual((health["claude-swarm"]["status"], health["claude-swarm"]["until"]), ("exhausted", LATER))
        self.assertEqual((health["claude-sub"]["reason"], health["claude-sub"]["until"]), ("claude-sub spent", HELD))

    def test_with_every_po_account_red_the_turn_fails_and_the_owner_hears_once_per_reset(self) -> None:
        refusal = self.log.with_name(self.log.name + ".refuse-claude")
        refusal.write_text(limit(HELD) + "\n", encoding="utf-8")
        self.hold("claude-sub")
        self.hold("claude-swarm", LATER)
        self.hold("openai-sub", LATER)
        session = self.runner.create_session("claude", "opus", "high")

        for text in ("hello", "again"):
            self.assertEqual(self.run_turn(session.session_id, text).state, po_store.FAILED)

        self.assertEqual(self.accounts(), [("claude", None), ("claude", None)])
        [event] = self.events.rows.values()
        self.assertEqual((event.kind, event.event_class), (PO_SESSION_MOVED_ACCOUNT, NEEDS_OWNER))
        for resource, until in (("claude-sub", HELD), ("claude-swarm", LATER), ("openai-sub", LATER)):
            self.assertIn(f"{resource} exhausted until {until_text(until)}", event.text)

        refusal.write_text(limit(LATER) + "\n", encoding="utf-8")
        self.assertEqual(self.run_turn(session.session_id, "later").state, po_store.FAILED)

        self.assertEqual(len(self.events.rows), 2)
        newest = max(self.events.rows.values(), key=lambda row: row.id)
        self.assertIn(f"claude-sub exhausted until {until_text(LATER)}", newest.text)

    def submit_card(self, session_id: str, ref: str, input: str, kind: str = "code") -> po_store.Turn:
        """One dispatcher input about card `ref`, waited to its settled turn."""
        self.service.submit(
            session_id=session_id, text=f"about {ref}", request_id=f"r-{ref}", source="dispatcher",
            card=card_facts(card_ref=ref, kind=kind, touches_production=None, sprint_ref="", input=input),
        )
        return self.runner.wait(session_id, len(self.runner.store.turns(session_id)), SETTLE_SECONDS)

    def test_with_every_po_account_red_the_owner_hears_of_each_result_the_po_did_not_get(self) -> None:
        self.log.with_name(self.log.name + ".refuse-claude").write_text(limit(HELD) + "\n", encoding="utf-8")
        for resource in ("claude-sub", "claude-swarm", "openai-sub"):
            self.hold(resource)
        session = self.runner.create_session("claude", "opus", "high").session_id

        for ref, input, kind in (("demo-1", DELEGATED_RESULT_INPUT, "code"), ("demo-2", DELEGATED_RESULT_INPUT, "code"),
                                 ("demo-3", WAIT_OUTCOME_INPUT, WAIT_KIND)):
            self.assertEqual(self.submit_card(session, ref, input, kind).state, po_store.FAILED)

        rows = sorted(self.events.rows.values(), key=lambda row: row.id)
        self.assertEqual({(row.kind, row.subject_ref) for row in rows},
                         {(PO_SESSION_MOVED_ACCOUNT, f"po-session:{session}")})
        self.assertEqual(len(rows), 3)
        for row, ref in zip(rows, ("demo-1", "demo-2", "demo-3"), strict=True):
            self.assertIn(f"the result of {ref} ", row.text)
            self.assertIn(f"claude-sub exhausted until {until_text(HELD)}", row.text)

        # The dispatcher follows a decision card itself and escalates it: only the accounts are told, once.
        for ref in ("demo-4", "demo-5"):
            self.assertEqual(self.submit_card(session, ref, CARD_INPUT, "decision").state, po_store.FAILED)
        self.assertEqual(len(self.events.rows), 4)

    def test_a_failure_after_a_move_is_not_blamed_on_the_refusal_before_it(self) -> None:
        codex = Path(self.runner.executables["codex"])
        codex.write_text("#!/bin/sh\necho \"You've hit your usage limit.\" >&2\nexit 1\n", encoding="utf-8")
        session = self.runner.create_session("codex", "gpt-6-sol", "high")

        turn = self.run_turn(session.session_id, "FAIL")

        self.assertEqual(turn.state, po_store.FAILED)
        self.assertEqual(self.accounts(), [("claude", None)])
        self.assertEqual(set(self.health()), {"openai-sub"})
        self.assertIn("boom from fake claude", turn.reason)
        self.assertNotIn("usage limit", turn.reason)


if __name__ == "__main__":
    unittest.main()
