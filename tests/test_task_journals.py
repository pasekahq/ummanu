"""Done retention, the routing journal and the head-change journal of task cards."""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import io
import json
import tempfile
from pathlib import Path
from unittest import mock

from tests.fakes.tasks import writer_seed
from tests.sql_backend_fixtures import CardStoreCase
from ummanu import tasks
from ummanu.board.done_retention import close_old_done
from ummanu.cli import main
from ummanu.routing_journal import (
    HeadRun,
    attempts,
    head_run_from_profile,
    routing_head_snapshot_from_launch,
    routing_payload,
)
from ummanu.runtime.head import HeadRun as LifecycleHeadRun, HeadSpec, TaskRef
from ummanu.tasks import TaskError, TaskReader, TaskWriter
from ummanu.web.page_card import _timeline
from ummanu.webproto.journal import CommittedAudit

_READ_METHODS = {
    "getProjectByName",
    "getColumns",
    "getActiveSwimlanes",
    "getTaskByReference",
    "getTaskMetadata",
    "getAllComments",
    "getTask",
}


class DoneRetentionTests(CardStoreCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.client = self.card_store(writer_seed(), instance_dir=self.tmpdir.name)
        self.reader = TaskReader(self.client)
        self.writer = TaskWriter(self.client, data_dir=self.tmpdir.name)
        self.client.move(12, "done")
        self.client.set_moved(12, 100)
        self.client.save_metadata(12, record_type="task", task_type="code")

    def cleanup(self, *, now: float = 100 + 14 * 86400 + 1) -> dict:
        return close_old_done(self.reader, self.writer, now=now, retention_days=14)

    def test_strict_threshold_missing_timestamp_and_deterministic_order(self) -> None:
        # A card reference ends in its number (§9), so the fixture's refs carry one.
        self.client.add_card(
            14, "a-old-1", title="old", state="done", project=None, metadata={"record_type": "task"}
        )
        self.client.set_moved(14, 100)
        self.client.add_card(
            15, "missing-1", title="missing", state="done", project=None, metadata={"record_type": "task"}
        )
        self.client.set_moved(15, None)
        result = self.cleanup()
        self.assertEqual(result["closed"], ["a-old-1", "ummanu-468"])
        self.assertEqual(result["closed_count"], 2)
        self.assertEqual(self.client.row(15)["is_active"], 1)

        self.client.set_moved(15, 100)
        equal = close_old_done(self.reader, self.writer, now=100 + 14 * 86400, retention_days=14)
        self.assertEqual(equal["closed"], [])

    def _records(self) -> tuple[str, str]:
        """A Product and an Issue in their own tables, as the Product/Issue writer makes them."""
        issue = "issue:" + "b" * 20
        self.client.add_record(
            "product:alpha",
            "Alpha",
            {"record_type": "product", "product_id": "alpha", "product_projects": '["ummanu"]'},
        )
        self.client.add_record(
            issue,
            "Beta",
            {"record_type": "issue", "issue_product": "alpha", "issue_kind": "feature", "issue_priority": "P1"},
        )
        return "product:alpha", issue

    def test_reader_includes_only_active_done_execution_candidates(self) -> None:
        self._records()
        for key, reference, state, closed in (
            (15, "ready-1", "ready", False),
            (16, "closed-1", "done", True),
        ):
            self.client.add_card(
                key, reference, state=state, project=None, closed=closed,
                metadata={"record_type": "task"},
            )
            self.client.set_moved(key, 1)
        self.assertEqual(self.reader.done_retention_candidates(), [{"reference": "ummanu-468", "date_moved": 100}])

    def test_product_or_issue_is_refused_without_close(self) -> None:
        for reference in self._records():
            with self.assertRaisesRegex(TaskError, "cannot be retired") as raised:
                self.writer.retire_done(
                    reference=reference, expected_date_moved=100, cutoff=101, retention_days=14
                )
            self.assertEqual(raised.exception.code, "transition_forbidden")
        self.assertFalse(any(method == "closeTask" for method, _params in self.client.calls))

    def test_race_before_close_skips_changed_episode(self) -> None:
        original = self.client.call
        reads = 0

        def race(method: str, **params: object) -> object:
            nonlocal reads
            if method == "getTaskByReference" and params.get("reference") == "ummanu-468":
                reads += 1
                if reads == 2:
                    self.client.set_moved(12, 200)
            return original(method, **params)

        with mock.patch.object(self.client, "call", side_effect=race):
            result = self.writer.retire_done(
                reference="ummanu-468", expected_date_moved=100, cutoff=101, retention_days=14
            )
        self.assertTrue(result["skipped"])
        self.assertFalse(any(method == "closeTask" for method, _params in self.client.calls))

    def test_race_before_close_skips_state_change(self) -> None:
        original = self.client.call
        reads = 0

        def race(method: str, **params: object) -> object:
            nonlocal reads
            if method == "getTaskByReference" and params.get("reference") == "ummanu-468":
                reads += 1
                if reads == 2:
                    self.client.move(12, "ready")
            return original(method, **params)

        with mock.patch.object(self.client, "call", side_effect=race):
            result = self.writer.retire_done(
                reference="ummanu-468", expected_date_moved=100, cutoff=101, retention_days=14
            )
        self.assertTrue(result["skipped"])
        self.assertFalse(any(method == "closeTask" for method, _params in self.client.calls))

    def test_replay_uses_episode_key_and_no_archive_comment(self) -> None:
        first = self.writer.retire_done(
            reference="ummanu-468", expected_date_moved=100, cutoff=101, retention_days=14
        )
        second = self.writer.retire_done(
            reference="ummanu-468", expected_date_moved=100, cutoff=101, retention_days=14
        )
        self.assertTrue(first["retired"])
        self.assertTrue(second["skipped"])
        self.assertEqual(len([call for call in self.client.calls if call[0] == "closeTask"]), 1)
        self.assertFalse(any(call[0] == "createComment" for call in self.client.calls))
        event = self.writer.audit.events("ummanu-468", kind="retired")[0]
        self.assertEqual(event["actor"]["role"], "retro")
        self.assertEqual(event["payload"]["expected_date_moved"], 100)
        self.assertEqual(event["request_id"], tasks._done_retention_request_id(12, 100))


class RoutingJournalTests(CardStoreCase):
    """secretary-716: the routing record is journal-only and must survive everything the board
    forgets: the reviewer head cleared on the way out of Validate, the routing block reset on the
    way back to Ready."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.client = self.card_store(writer_seed(), instance_dir=self.tmpdir.name)
        self.writer = TaskWriter(self.client, data_dir=self.tmpdir.name)
        self.audit = self.writer.audit

    def _run(self, role: str, head: str):
        return head_run_from_profile(
            role=role,
            head=head,
            head_source="role_default",
            profile={
                "adapter": "codex",
                "model": "gpt-5.6-terra",
                "effort": "extra",
                "resource": "openai-sub",
            },
            resources={"openai-sub": {"account": "openai-subscription"}},
        )

    def _payload(self, attempt: int, phase: str, *heads: tuple[str, str], outcome: str = "") -> dict:
        return routing_payload(
            attempt=attempt,
            attempt_id="att-1",
            phase=phase,
            heads=[self._run(role, head) for role, head in heads],
            outcome=outcome,
        )

    def test_routing_writes_the_journal_without_touching_the_board(self) -> None:
        self.writer.routing(
            role="dispatcher",
            actor="pilot",
            reference="ummanu-468",
            payload=self._payload(1, "worker", ("worker", "codex")),
            request_id="routing-1",
        )

        events = self.audit.events("ummanu-468", kind="routing")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["heads"][0]["head"], "codex")
        self.assertEqual(
            [call for call in self.client.calls if call[0] not in _READ_METHODS],
            [],
            "a routing record is telemetry; it must not mutate the card",
        )

    def test_repeated_routing_record_commits_once(self) -> None:
        for _ in range(2):
            self.writer.routing(
                role="dispatcher",
                actor="pilot",
                reference="ummanu-468",
                payload=self._payload(1, "worker", ("worker", "codex")),
                request_id="routing-1",
            )

        self.assertEqual(len(self.audit.events("ummanu-468", kind="routing")), 1)

    def test_only_the_dispatcher_may_write_routing(self) -> None:
        with self.assertRaisesRegex(TaskError, "not permitted"):
            self.writer.routing(
                role="worker",
                actor="w",
                reference="ummanu-468",
                payload=self._payload(1, "worker", ("worker", "codex")),
            )

    def test_routing_rejects_an_unknown_phase_and_an_empty_head_list(self) -> None:
        with self.assertRaisesRegex(TaskError, "unknown routing phase"):
            self.writer.routing(
                role="dispatcher",
                actor="pilot",
                reference="ummanu-468",
                payload={"attempt": 1, "phase": "guess", "heads": [{"role": "worker"}]},
            )
        with self.assertRaisesRegex(TaskError, "at least one head"):
            self.writer.routing(
                role="dispatcher",
                actor="pilot",
                reference="ummanu-468",
                payload={"attempt": 1, "phase": "worker", "heads": []},
            )

    def test_attempts_rebuild_the_pairs_and_their_outcomes(self) -> None:
        for attempt, outcome in ((1, "red"), (2, "green")):
            self.writer.routing(
                role="dispatcher",
                actor="pilot",
                reference="ummanu-468",
                payload=self._payload(attempt, "worker", ("worker", "codex")),
                request_id=f"routing-worker-{attempt}",
            )
            self.writer.routing(
                role="dispatcher",
                actor="pilot",
                reference="ummanu-468",
                payload=self._payload(attempt, "review", ("reviewer", "codex-reviewer")),
                request_id=f"routing-review-{attempt}",
            )
            self.writer.routing(
                role="dispatcher",
                actor="pilot",
                reference="ummanu-468",
                payload=self._payload(
                    attempt,
                    "verdict",
                    ("worker", "codex"),
                    ("reviewer", "codex-reviewer"),
                    outcome=outcome,
                ),
                request_id=f"routing-verdict-{attempt}",
            )

        history = attempts(self.audit.events("ummanu-468", kind="routing"))
        self.assertEqual([record.attempt for record in history], [1, 2])
        self.assertEqual([record.outcome for record in history], ["red", "green"])
        self.assertEqual([record.worker.head for record in history], ["codex", "codex"])
        self.assertEqual([record.reviewer.head for record in history], ["codex-reviewer"] * 2)

    def test_a_head_without_a_model_must_say_the_cli_resolved_it(self) -> None:
        """The blank-model guard: a record may only omit the model when it names the runtime that
        picked one, so `claude-default` can never be journalled as a silent empty string."""
        with self.assertRaisesRegex(ValueError, "unpinned model"):
            HeadRun(role="worker", head="claude-default", model_source="profile")

        unpinned = head_run_from_profile(
            role="reviewer",
            head="claude-default",
            head_source="card",
            profile={"adapter": "claude", "resource": "claude-sub"},
            resources={"claude-sub": {"account": "claude-subscription"}},
        )

        self.assertEqual((unpinned.model, unpinned.model_source), ("", "cli_default"))

    def test_a_codex_record_names_the_one_launch_mode_whatever_it_was_asked_for(self) -> None:
        """The journal records the mode the head actually ran in, and there is one.

        A profile that still pins the retired `exec`, and a card that still carries it, are both
        legacy routing data. Neither may put a mode in the journal that no bring-up on this
        product could have produced.
        """
        run = head_run_from_profile(
            role="worker",
            head="codex",
            head_source="card",
            profile={
                "adapter": "codex",
                "model": "gpt-5.6-terra",
                "effort": "high",
                "resource": "openai-sub",
                "codex_mode": "exec",
            },
            resources={"openai-sub": {"account": "openai-subscription"}},
        )

        self.assertEqual(run.codex_mode, "tui")
        self.assertNotIn(
            "codex_mode",
            inspect.signature(head_run_from_profile).parameters,
            "no caller may hand the journal a launch mode of its own",
        )

    def test_an_old_journal_record_is_read_back_as_it_was_written(self) -> None:
        """History is read, not rewritten: an attempt that really ran one-shot still says so."""
        legacy = HeadRun.from_json(
            {
                "role": "worker",
                "head": "codex",
                "head_source": "card",
                "adapter": "codex",
                "model": "gpt-5.6-terra",
                "model_source": "profile",
                "effort": "default",
                "codex_mode": "exec",
                "resource": "openai-sub",
                "account": "openai-subscription",
            }
        )

        self.assertEqual(legacy.codex_mode, "exec")

    def test_claude_effort_is_part_of_the_routing_record(self) -> None:
        run = head_run_from_profile(
            role="reviewer",
            head="claude-opus-medium",
            head_source="card",
            profile={
                "adapter": "claude",
                "model": "opus",
                "effort": "medium",
                "resource": "claude-sub",
            },
            resources={"claude-sub": {"account": "claude-subscription"}},
        )

        self.assertEqual(run.effort, "medium")

    def test_head_run_round_trips_session_and_prompt_identity(self) -> None:
        run = HeadRun(
            role="worker",
            head="codex",
            adapter="codex",
            model="gpt-5.6-terra",
            model_source="profile",
            session_id="rollout-123",
            prompt_path="/workspaces/card/TASK.md",
            prompt_version="sha256:" + "a" * 64,
        )

        restored = HeadRun.from_json(run.to_json())

        self.assertEqual(restored, run)
        self.assertEqual(restored.session_id_reason, "")

    def test_launch_prompt_identity_does_not_reread_a_mutated_worker_document(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            document = Path(tmp) / "TASK.md"
            original = b"first launch instruction\n"
            document.write_bytes(original)
            lifecycle = LifecycleHeadRun(
                run_id="worker-launch",
                spec=HeadSpec(profile_id="codex", adapter="codex"),
                workspace=tmp,
                task_ref=TaskRef.card("ummanu-1517", document=str(document)),
                role="worker",
                fanout_policy={
                    "version": 1,
                    "state": "unknown",
                    "terminal_state": "unknown",
                    "events": [],
                    "prompt_identity": {
                        "path": str(document),
                        "version": "sha256:" + hashlib.sha256(original).hexdigest(),
                    },
                },
            )
            document.write_text("later rework instruction\n", encoding="utf-8")

            snapshot = routing_head_snapshot_from_launch(
                self._run("worker", "codex").to_json(), lifecycle_run=lifecycle.to_json()
            )

        self.assertIsInstance(snapshot, HeadRun)
        self.assertEqual(snapshot.prompt_path, str(document))
        self.assertEqual(snapshot.prompt_version, "sha256:" + hashlib.sha256(original).hexdigest())


class HeadChangeJournalTests(CardStoreCase):
    """A head change is one journal-only record that `task show` and the card Timeline read back."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.client = self.card_store(writer_seed(), instance_dir=self.tmpdir.name)
        self.writer = TaskWriter(self.client, data_dir=self.tmpdir.name)

    def _write(self, request_id: str = "head-change-run-a", **override: object) -> dict:
        payload = {
            "role": "worker",
            "cause": "stall",
            "reason": "no terminal output for 1900s",
            "before": {"run_id": "run-a", "profile": "codex", "adapter": "codex", "model": "", "effort": "high"},
            "after": {"run_id": "run-b", "profile": "codex", "adapter": "codex", "model": "", "effort": "high"},
            **override,
        }
        return self.writer.head_changed(
            role="dispatcher", actor="pilot", reference="ummanu-468", payload=payload, request_id=request_id
        )

    def _show(self) -> dict:
        output = io.StringIO()
        with (
            mock.patch("ummanu.task_commands.card_client", return_value=self.client),
            mock.patch.dict("os.environ", {}, clear=True),
            contextlib.redirect_stdout(output),
        ):
            code = main(["task", "show", "--ref", "ummanu-468", "--instance", self.tmpdir.name])
        self.assertEqual(code, 0)
        return json.loads(output.getvalue())

    def test_task_show_and_the_timeline_read_the_written_change(self) -> None:
        state = self.client.state(12)
        self._write()

        self.assertEqual(
            [call for call in self.client.calls if call[0] not in _READ_METHODS],
            [],
            "a head change is history; it must not mutate the card",
        )
        card = self._show()
        self.assertEqual(self.client.state(12), state)
        [change] = card["head_changes"]
        self.assertEqual(
            (change["role"], change["change"], change["cause"], change["reason"]),
            ("worker", "replaced", "stall", "no terminal output for 1900s"),
        )
        self.assertEqual((change["before"]["run_id"], change["after"]["run_id"]), ("run-a", "run-b"))
        self.assertTrue(change["at"])
        page = CommittedAudit(self.writer.audit).page("ummanu-468", cursor=None, limit=500, now=0.0)
        html = _timeline(list(page.items))
        self.assertIn("worker replaced", html)
        self.assertIn("confirmed stall: codex → codex (same profile, new run)", html)
        self.assertIn(change["at"], html)

    def test_a_replay_commits_once_and_another_payload_under_that_id_is_refused(self) -> None:
        first = self._write()
        replayed = self._write()
        with self.assertRaises(TaskError) as refused:
            self._write(after=None)

        self.assertEqual((first["replayed"], replayed["replayed"]), (False, True))
        self.assertEqual(refused.exception.code, "validation")
        self.assertEqual(len(self._show()["head_changes"]), 1)
        self._write("head-change-run-b", before={"run_id": "run-b", "profile": "codex"}, after=None)
        self.assertEqual([change["change"] for change in self._show()["head_changes"]], ["replaced", "stopped"])

    def test_only_the_dispatcher_writes_a_valid_change(self) -> None:
        with self.assertRaisesRegex(TaskError, "not permitted"):
            self.writer.head_changed(
                role="worker", actor="w", reference="ummanu-468", payload={}, request_id="head-change-w"
            )
        with self.assertRaisesRegex(TaskError, "cause is one of"):
            self._write("head-change-bad", cause="guess")
        self.assertEqual(self._show()["head_changes"], [])
