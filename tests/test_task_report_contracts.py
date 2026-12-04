"""Worker report durability before review, and blocked-card contracts."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

from tests.fakes.tasks import writer_seed
from tests.observer_identity import bind_observer
from tests.sql_backend_fixtures import CardStoreCase
from tests.task_fixtures import SPRINT, FakeSprintReader
from ummanu.cli import main
from ummanu.sprints import refresh_active_sprint_projects
from ummanu.tasks import TaskError, TaskWriter


class ReportDurabilityGateTests(CardStoreCase):
    """`report --kind done` refuses to run from a dirty workspace (secretary-653).

    The gate lives in the worker's own session so it can commit and retry, instead of
    learning from the dispatcher post-factum that the card went to blocked."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.client = self.card_store(writer_seed(), instance_dir=self.tmpdir.name)
        self.workspace = Path(self.tmpdir.name) / "workspace"
        self.workspace.mkdir()
        for args in (
            ["init", "-q"],
            ["config", "user.email", "worker@example.invalid"],
            ["config", "user.name", "worker"],
        ):
            subprocess.run(["git", "-C", str(self.workspace), *args], check=True, capture_output=True)
        (self.workspace / "code.py").write_text("print(1)\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.workspace), "add", "-A"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(self.workspace), "commit", "-qm", "work"], check=True, capture_output=True
        )
        self.writer = TaskWriter(
            self.client,  # type: ignore[arg-type]
            data_dir=str(Path(self.tmpdir.name) / "data"),
            workspace=str(self.workspace),
        )

    def _report(self, kind: str, body: str = "ready") -> dict:
        classification = "external_fact" if kind == "blocked" else ""
        return self.writer.report(
            role="worker",
            actor="w",
            reference="ummanu-468",
            kind=kind,
            body=body,
            classification=classification,
        )

    def test_clean_workspace_reports_done(self) -> None:
        self.assertEqual(self._report("done")["action"], "reported")

    def test_registered_code_admission_keeps_bounded_native_snapshot_in_sql_event_and_replays_after_loss(self):
        import sys

        from ummanu.broad_check import ADMISSION_MAX_BYTES, admitted_check, run_broad_check
        from ummanu.check_commands import _spec

        self.client.move(12, "in_progress")
        instance = Path(self.tmpdir.name)
        (instance / "projects").mkdir()
        (instance / "adapters").mkdir()
        (instance / "projects/ummanu.yaml").write_text(json.dumps(
            {"id": "ummanu", "repo": str(self.workspace), "adapter": "native", "enabled": True}))
        (instance / "adapters/native.yaml").write_text(json.dumps({
            "setup": {"commands": ["true"]}, "smoke": {"command": "true"},
            "validation": {"ci": "github"}, "artifact_policy": {"write_project_files": False},
            "broad_check": {"module": "native", "interpreter": sys.executable, "import_package": "app",
                            "local": {"membership": "runner", "selector_args": ["--"]}}}))
        (self.workspace / ".gitignore").write_text(".ummanu-task-env/\nstate/checks/\n__pycache__/\n")
        (self.workspace / "app.py").write_text("VALUE = 1\n")
        (self.workspace / "native.py").write_text(
            "import unittest\nclass Case(unittest.TestCase):\n    def test_value(self):\n        import app\n        self.assertEqual(app.VALUE, 1)\nunittest.main()\n")
        subprocess.run(["git", "-C", str(self.workspace), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.workspace), "commit", "-qm", "native declaration"], check=True, capture_output=True)
        with self.assertRaises(TaskError) as caught:
            self._report("done")
        self.assertEqual(caught.exception.code, "done_receipt_required")
        self.assertEqual(self.client.comments(12), [])
        self.assertEqual(self.writer.reader.show("ummanu-468")["state"], "in_progress")
        args = argparse.Namespace(root=str(self.workspace), instance=str(instance), default_interpreter="",
                                  check_command="broad", selectors=[], module=None, command=None, module_arg=[])
        spec = _spec(args).spec
        status, receipt = run_broad_check(spec, root=self.workspace, stream=io.StringIO())
        self.assertEqual(status, 0)
        request = "native-accepted-report"
        first = self.writer.report(role="worker", actor="w", reference="ummanu-468", kind="done", body="ready", request_id=request)
        admitted = self.writer.board_host.canon.event(request).data["worker_check"]
        self.assertEqual(admitted["receipt_digest"], receipt["receipt_digest"])
        self.assertEqual(admitted_check(admitted), admitted)
        self.assertEqual(admitted["check_set"], receipt["check_set"])
        self.assertEqual(admitted["counts"], {"tests": 1})
        self.assertLessEqual(len(json.dumps(admitted, sort_keys=True, separators=(",", ":")).encode()), ADMISSION_MAX_BYTES)
        self.assertEqual(json.loads(Path(admitted["path"]).read_text()), receipt)
        Path(admitted["path"]).unlink()
        (self.workspace / "app.py").write_text("VALUE = 2\n")
        replay = self.writer.report(role="worker", actor="w", reference="ummanu-468", kind="done", body="ready", request_id=request)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["event_id"], first["event_id"])
        self.assertEqual(self.writer.board_host.canon.event(request).data["worker_check"], admitted)
        self.assertEqual(len(self.client.comments(12)), 1)

    def test_dirty_workspace_is_refused_without_touching_the_board(self) -> None:
        (self.workspace / "code.py").write_text("print(2)\n", encoding="utf-8")
        with self.assertRaises(TaskError) as caught:
            self._report("done")
        self.assertEqual(caught.exception.code, "uncommitted")
        self.assertNotEqual(caught.exception.exit_code, 0)
        self.assertIn("code.py", caught.exception.message)
        self.assertIn("commit", caught.exception.message)
        # The refusal depends on the card's kind (a research/infra card has no candidate to commit),
        # so the card is read first; nothing is written.
        self.assertEqual(
            [method for method, _params in self.client.calls if not method.startswith("get")], []
        )
        self.assertEqual(self.writer.audit.status(), {"ok": True, "pending": 0})

    def test_exact_done_report_replays_after_the_workspace_becomes_dirty(self) -> None:
        first = self.writer.report(
            role="worker",
            actor="w",
            reference="ummanu-468",
            kind="done",
            body="ready",
            request_id="replay-after-dirt",
        )
        (self.workspace / "code.py").write_text("print(2)\n", encoding="utf-8")

        replay = self.writer.report(
            role="worker",
            actor="w",
            reference="ummanu-468",
            kind="done",
            body="ready",
            request_id="replay-after-dirt",
        )

        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["event_id"], first["event_id"])
        self.assertEqual(len(self.client.comments(12)), 1)

    def test_a_research_or_infra_done_report_does_not_require_a_committed_workspace(self) -> None:
        """No candidate is published for these kinds; report artifacts may sit uncommitted."""
        (self.workspace / ".ummanu-report").mkdir()
        (self.workspace / ".ummanu-report" / "report.md").write_text("findings\n", encoding="utf-8")
        infra = "## What was done\nRotated the key.\n\n## How to verify\n`ssh host true`\n"
        for kind, body in (("research", "findings"), ("infra", infra)):
            with self.subTest(kind=kind):
                self.client.save_metadata(12, task_type=kind)
                self.assertEqual(self._report("done", body)["action"], "reported")

    def test_a_research_done_report_without_its_report_file_is_refused_without_touching_the_board(self) -> None:
        self.client.save_metadata(12, task_type="research")
        (self.workspace / "report.md").write_text("findings at the wrong place\n", encoding="utf-8")
        with self.assertRaises(TaskError) as caught:
            self._report("done", "findings")
        self.assertEqual(caught.exception.code, "validation")
        self.assertIn("`.ummanu-report/report.md`", caught.exception.message)
        self.assertEqual(
            [method for method, _params in self.client.calls if not method.startswith("get")], []
        )

    def test_an_infra_done_report_without_both_sections_is_refused(self) -> None:
        self.client.save_metadata(12, task_type="infra")
        for body in (
            "## What was done\nRotated the key.\n",
            "## How to verify\n`ssh host true`\n",
            "## What was done\n\n## How to verify\n`ssh host true`\n",
        ):
            with self.subTest(body=body), self.assertRaises(TaskError) as caught:
                self._report("done", body)
            self.assertEqual(caught.exception.code, "validation")
            self.assertIn("## How to verify", caught.exception.message)
        self.assertEqual(self.client.comments(12), [])

    def test_untracked_file_is_refused(self) -> None:
        (self.workspace / "scratch.py").write_text("print(3)\n", encoding="utf-8")
        with self.assertRaises(TaskError) as caught:
            self._report("done")
        self.assertEqual(caught.exception.code, "uncommitted")
        self.assertIn("scratch.py", caught.exception.message)

    def test_runtime_audit_tail_does_not_block_done(self) -> None:
        board = self.workspace / "ummanu-data" / "board"
        board.mkdir(parents=True)
        (board / "events.ndjson").write_text("{}\n", encoding="utf-8")
        self.assertEqual(self._report("done")["action"], "reported")

    def test_blocked_report_is_not_gated(self) -> None:
        (self.workspace / "code.py").write_text("print(2)\n", encoding="utf-8")
        self.assertEqual(self._report("blocked", body="stuck on the adapter")["action"], "reported")

    def test_non_git_workspace_is_not_gated(self) -> None:
        plain = Path(self.tmpdir.name) / "plain"
        plain.mkdir()
        writer = TaskWriter(
            self.client,  # type: ignore[arg-type]
            data_dir=str(Path(self.tmpdir.name) / "data"),
            workspace=str(plain),
        )
        result = writer.report(role="worker", actor="w", reference="ummanu-468", kind="done", body="ok")
        self.assertEqual(result["action"], "reported")

    def test_cwd_is_the_default_workspace(self) -> None:
        writer = TaskWriter(self.client, data_dir=str(Path(self.tmpdir.name) / "data"))  # type: ignore[arg-type]
        (self.workspace / "code.py").write_text("print(2)\n", encoding="utf-8")
        with (
            mock.patch("ummanu.tasks.Path.cwd", return_value=self.workspace),
            self.assertRaises(TaskError) as caught,
        ):
            writer.report(role="worker", actor="w", reference="ummanu-468", kind="done", body="ok")
        self.assertEqual(caught.exception.code, "uncommitted")

    PARTIAL = "## Done\nThe parser.\n\n## Not working\nThe writer.\n\n## Propose to extract\nThe writer.\n"

    def _head(self) -> str:
        return subprocess.run(
            ["git", "-C", str(self.workspace), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()

    def _partial(self, body: str = PARTIAL, request_id: str = "partial-1", classification: str = "") -> dict:
        return self.writer.report(
            role="worker",
            actor="w",
            reference="ummanu-468",
            kind="partial",
            body=body,
            classification=classification,
            request_id=request_id,
        )

    def test_a_partial_report_pins_the_committed_head_and_replays(self) -> None:
        head = self._head()
        first = self._partial()

        self.assertEqual(first["action"], "reported")
        data = self.writer.board_host.canon.event("partial-1").data
        self.assertEqual((data["marker"], data["status"]), ("report:partial", "partial"))
        self.assertIsNone(data["classification"])
        self.assertEqual(data["partial_commit"], head)
        self.assertEqual(len(head), 40)
        comment = self.writer.reader.show("ummanu-468")["comments"][-1]
        self.assertEqual(comment["marker"], "report:partial")
        self.assertIn("## Propose to extract", comment["body"])

        (self.workspace / "code.py").write_text("print(2)\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.workspace), "commit", "-qam", "more"], check=True, capture_output=True)
        replay = self._partial()
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["event_id"], first["event_id"])
        self.assertEqual(self.writer.board_host.canon.event("partial-1").data["partial_commit"], head)
        self.assertEqual(len(self.client.comments(12)), 1)

    def test_a_partial_report_missing_a_section_is_refused_naming_it(self) -> None:
        sections = {"Done": "The parser.", "Not working": "The writer.", "Propose to extract": "The writer."}
        for name in sections:
            for text in ("", None):
                body = "".join(
                    f"## {heading}\n{text if heading == name else content}\n\n"
                    for heading, content in sections.items()
                    if not (heading == name and text is None)
                )
                with self.subTest(section=name, present=text is not None), self.assertRaises(TaskError) as caught:
                    self._partial(body, request_id=f"partial-{name}-{text is None}")
                self.assertEqual(caught.exception.code, "validation")
                self.assertIn(f"`## {name}`", caught.exception.message.split("missing or empty:")[1])
        self.assertEqual(self.client.comments(12), [])
        self.assertEqual(
            [method for method, _params in self.client.calls if not method.startswith("get")], []
        )

    def test_a_partial_report_with_a_classification_is_refused(self) -> None:
        with self.assertRaises(TaskError) as caught:
            self._partial(classification="external_fact")
        self.assertEqual(caught.exception.code, "validation")
        self.assertIn("no classification", caught.exception.message)
        self.assertEqual(self.client.comments(12), [])

    def test_a_partial_report_from_a_dirty_workspace_is_refused(self) -> None:
        (self.workspace / "code.py").write_text("print(2)\n", encoding="utf-8")
        with self.assertRaises(TaskError) as caught:
            self._partial()
        self.assertEqual(caught.exception.code, "uncommitted")
        self.assertIn("code.py", caught.exception.message)
        self.assertEqual(
            [method for method, _params in self.client.calls if not method.startswith("get")], []
        )

    def test_a_research_or_infra_partial_report_records_no_commit(self) -> None:
        (self.workspace / "notes.md").write_text("draft\n", encoding="utf-8")
        for kind in ("research", "infra"):
            with self.subTest(kind=kind):
                self.client.save_metadata(12, task_type=kind)
                self.assertEqual(self._partial(request_id=f"partial-{kind}")["action"], "reported")
                self.assertNotIn("partial_commit", self.writer.board_host.canon.event(f"partial-{kind}").data)

    def test_the_cli_records_a_partial_report(self) -> None:
        self.client.save_metadata(12, task_type="research")
        body = Path(self.tmpdir.name) / "partial.md"
        body.write_text(self.PARTIAL, encoding="utf-8")
        output, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch("ummanu.task_commands.card_client", return_value=self.client),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            code = main(
                [
                    "task", "report", "--role", "worker", "--ref", "ummanu-468", "--kind", "partial",
                    "--instance", self.tmpdir.name, "--data-dir", str(Path(self.tmpdir.name) / "cli"),
                    "--body-file", str(body), "--request-id", "cli-partial",
                ]
            )

        self.assertEqual(code, 0, errors.getvalue())
        self.assertEqual(json.loads(output.getvalue())["action"], "reported")
        self.assertEqual(self.client.comments(12)[-1]["comment"].splitlines()[0], "[report:partial]")


class BlockedContractTests(CardStoreCase):
    """Why a card is blocked, and what the observer did about it (secretary-1034).

    Both halves are recorded rather than left in prose: the worker names the kind of blocker
    it hit, and the observer's move out of Blocked carries the reason it moved.
    """

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.client = self.card_store(writer_seed(), instance_dir=self.tmpdir.name)
        # A workspace outside git, so the done report's durability gate is not what these
        # tests are measuring.
        workspace = Path(self.tmpdir.name) / "workspace"
        workspace.mkdir()
        self.writer = TaskWriter(  # type: ignore[arg-type]
            self.client,
            data_dir=self.tmpdir.name,
            workspace=str(workspace),
        )

    def _events(self, kind: str) -> list[dict]:
        typed = {"reported": "card.reported", "verdict": "card.verdict", "decided": "card.decided"}
        return [event for event in self.writer.audit.events() if event["kind"] in {kind, typed.get(kind)}]

    def _reserve(self) -> None:
        bind_observer(self, SPRINT)
        self.client.save_metadata(12, sprint_ref=SPRINT)
        reader = FakeSprintReader({"ref": SPRINT, "status": "open", "reservations": ["ummanu"]})
        patcher = mock.patch("ummanu.sprints.SprintReader", return_value=reader)
        patcher.start()
        self.addCleanup(patcher.stop)
        refresh_active_sprint_projects(self.tmpdir.name, reader)

    def test_a_blocked_report_without_a_classification_is_refused(self) -> None:
        with self.assertRaisesRegex(TaskError, "require --classification") as raised:
            self.writer.report(
                role="worker",
                actor="w",
                reference="ummanu-468",
                kind="blocked",
                body="the upstream API is down",
                request_id="blocked-unclassified",
            )
        self.assertEqual(raised.exception.code, "validation")
        self.assertEqual(raised.exception.exit_code, 2)
        self.assertEqual(self.client.calls, [])

    def test_an_unknown_classification_is_refused(self) -> None:
        with self.assertRaisesRegex(TaskError, "require --classification"):
            self.writer.report(
                role="worker",
                actor="w",
                reference="ummanu-468",
                kind="blocked",
                body="stuck",
                classification="something_else",
                request_id="blocked-unknown",
            )
        self.assertEqual(self.client.calls, [])

    def test_each_classification_reaches_the_audit_and_the_card(self) -> None:
        for index, classification in enumerate(("external_fact", "wrong_task_definition")):
            with self.subTest(classification=classification):
                result = self.writer.report(
                    role="worker",
                    actor="w",
                    reference="ummanu-468",
                    kind="blocked",
                    body="stuck on the adapter",
                    classification=classification,
                    request_id=f"blocked-{classification}",
                )
                self.assertEqual(result["action"], "reported")
                event = self._events("reported")[index]
                self.assertEqual(event["record_type"], "board.protocol_event")
                self.assertEqual(event["kind"], "card.reported")
                payload = event["data"]
                self.assertEqual(payload["marker"], "report:blocked")
                self.assertEqual(payload["classification"], classification)
                self.assertEqual(
                    payload["body_sha256"],
                    hashlib.sha256(b"stuck on the adapter").hexdigest(),
                )
                comment = self.client.comments(12)[-1]["comment"]
                self.assertTrue(comment.startswith("[report:blocked]\n"))
                self.assertIn(f"classification: {classification}", comment)
                self.assertIn("stuck on the adapter", comment)

    def test_a_blocked_report_is_a_single_backend_write(self) -> None:
        """Two writes could disagree; the comment and the audit event cannot."""
        self.writer.report(
            role="worker",
            actor="w",
            reference="ummanu-468",
            kind="blocked",
            body="stuck",
            classification="external_fact",
            request_id="blocked-one-write",
        )
        written = [
            method
            for method, _ in self.client.calls
            if method.startswith(("create", "save", "move", "update"))
        ]
        self.assertEqual(written, ["createComment"])

    def test_a_done_report_carries_no_classification(self) -> None:
        result = self.writer.report(
            role="worker",
            actor="w",
            reference="ummanu-468",
            kind="done",
            body="ready",
            request_id="done-no-classification",
        )
        self.assertEqual(result["action"], "reported")
        self.assertIsNone(self._events("reported")[0]["data"]["classification"])
        self.assertNotIn("classification:", self.client.comments(12)[-1]["comment"])
        with self.assertRaisesRegex(TaskError, "no classification") as raised:
            self.writer.report(
                role="worker",
                actor="w",
                reference="ummanu-468",
                kind="done",
                body="ready",
                classification="external_fact",
                request_id="done-with-classification",
            )
        self.assertEqual(raised.exception.code, "validation")

    def test_the_cli_refuses_an_unclassified_blocked_report(self) -> None:
        body = Path(self.tmpdir.name) / "report.md"
        body.write_text("the upstream API is down\n", encoding="utf-8")
        output, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch("ummanu.task_commands.card_client", return_value=self.client),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            code = main(
                [
                    "task",
                    "report",
                    "--role",
                    "worker",
                    "--ref",
                    "ummanu-468",
                    "--kind",
                    "blocked",
                    "--instance",
                    self.tmpdir.name,
                    "--data-dir",
                    str(Path(self.tmpdir.name) / "cli"),
                    "--body-file",
                    str(body),
                    "--request-id",
                    "cli-blocked-unclassified",
                ]
            )

        self.assertEqual(code, 2)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(json.loads(errors.getvalue())["error"]["code"], "validation")

    def test_the_cli_records_a_classified_blocked_report(self) -> None:
        body = Path(self.tmpdir.name) / "report.md"
        body.write_text("the card contradicts itself\n", encoding="utf-8")
        output, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch("ummanu.task_commands.card_client", return_value=self.client),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            code = main(
                [
                    "task",
                    "report",
                    "--role",
                    "worker",
                    "--ref",
                    "ummanu-468",
                    "--kind",
                    "blocked",
                    "--classification",
                    "wrong_task_definition",
                    "--instance",
                    self.tmpdir.name,
                    "--data-dir",
                    str(Path(self.tmpdir.name) / "cli"),
                    "--body-file",
                    str(body),
                    "--request-id",
                    "cli-blocked-classified",
                ]
            )

        self.assertEqual(code, 0)
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(json.loads(output.getvalue())["action"], "reported")
        comment = self.client.comments(12)[-1]["comment"]
        self.assertIn("classification: wrong_task_definition", comment)

    def test_an_observer_moving_a_card_out_of_blocked_must_say_why(self) -> None:
        self._reserve()
        self.client.move(12, "blocked")

        with self.assertRaisesRegex(TaskError, "out of Blocked requires a non-empty reason") as raised:
            self.writer.move(
                role="observer",
                actor="observer",
                reference="ummanu-468",
                target="ready",
                reason="   ",
                request_id="observer-silent-disposition",
            )
        self.assertEqual(raised.exception.code, "validation")
        self.assertEqual(raised.exception.exit_code, 2)
        self.assertEqual(self.client.state(12), "blocked")

        reason = "the upstream fix landed, the card is workable again"
        moved = self.writer.move(
            role="observer",
            actor="observer",
            reference="ummanu-468",
            target="ready",
            reason=reason,
            request_id="observer-disposition",
        )
        self.assertEqual(moved["task"]["state"], "ready")
        event = self._events("card.unblocked")[-1]
        self.assertEqual(event["transition"], {"source": "blocked", "target": "ready"})
        self.assertEqual(event["reason"], reason)
        # The sprint the card belongs to is related to its transition without the caller
        # having to say so, which is what keeps a sprint's own history complete.
        self.assertEqual(event["related_refs"], [SPRINT])
        self.assertEqual(event["actor"], {"role": "observer", "id": "observer"})
        self.assertIn(reason, self.client.comments(12)[-1]["comment"])

        # Every exit is guarded, not just the requeue to Ready.
        self.client.move(12, "blocked")
        with self.assertRaisesRegex(TaskError, "out of Blocked requires a non-empty reason"):
            self.writer.move(
                role="observer",
                actor="observer",
                reference="ummanu-468",
                target="done",
                reason="",
                request_id="observer-silent-close",
            )

    def test_the_observer_may_still_move_a_card_into_blocked_without_a_reason(self) -> None:
        """Only the exit is guarded here. The entry paths are unchanged."""
        self._reserve()
        self.client.move(12, "in_progress")
        moved = self.writer.move(
            role="observer",
            actor="observer",
            reference="ummanu-468",
            target="blocked",
            reason="",
            request_id="observer-into-blocked",
        )
        self.assertEqual(moved["task"]["state"], "blocked")

    def test_a_po_move_from_blocked_into_validate_names_the_return_to_ready(self) -> None:
        self.client.move(12, "blocked")

        with self.assertRaises(TaskError) as raised:
            self.writer.move(
                role="po",
                actor="operator",
                reference="ummanu-468",
                target="validate",
                reason="relaunch the reviewer",
                request_id="po-blocked-to-validate",
            )

        self.assertEqual(raised.exception.code, "transition_forbidden")
        message = str(raised.exception)
        self.assertIn("po may not move blocked to validate", message)
        self.assertIn("return the card to Ready", message)
        self.assertIn("`task decide --kind rework`", message)
        self.assertEqual(self.client.state(12), "blocked")

    def test_an_observer_move_from_ready_into_in_progress_names_the_withdraw_verbs(self) -> None:
        self._reserve()
        self.client.move(12, "ready")

        with self.assertRaises(TaskError) as raised:
            self.writer.move(
                role="observer",
                actor="observer",
                reference="ummanu-468",
                target="in_progress",
                reason="start it now",
                request_id="observer-ready-to-in-progress",
            )

        self.assertEqual(raised.exception.code, "transition_forbidden")
        message = str(raised.exception)
        self.assertIn("observer may not move ready to in_progress", message)
        self.assertIn("`task cancel`", message)
        self.assertIn("`task supersede`", message)
        self.assertEqual(self.client.state(12), "ready")

    def test_the_record_of_a_block_survives_the_card_leaving_blocked(self) -> None:
        """The classification is history, not card state: nothing on the card to go stale."""
        self._reserve()
        self.writer.report(
            role="worker",
            actor="w",
            reference="ummanu-468",
            kind="blocked",
            body="the upstream API is down",
            classification="external_fact",
            request_id="blocked-before-requeue",
        )
        self.client.move(12, "blocked")
        requeued = self.writer.move(
            role="observer",
            actor="observer",
            reference="ummanu-468",
            target="ready",
            reason="the upstream fix landed",
            request_id="observer-requeue",
        )
        self.assertEqual(requeued["task"]["state"], "ready")
        self.assertNotIn("blocked_classification", requeued["task"])
        self.assertNotIn("blocked_classification", self.client.metadata(12))
        self.assertEqual(self._events("reported")[0]["data"]["classification"], "external_fact")

    def test_the_steward_requirement_is_untouched(self) -> None:
        self.client.move(12, "in_progress")
        with self.assertRaisesRegex(TaskError, "this steward transition requires a non-empty reason"):
            self.writer.move(
                role="steward",
                actor="s",
                reference="ummanu-468",
                target="blocked",
                reason="",
            )
        escalated = self.writer.move(
            role="steward",
            actor="s",
            reference="ummanu-468",
            target="blocked",
            reason="the head went silent",
            request_id="steward-escalation",
        )
        self.assertEqual(escalated["task"]["state"], "blocked")
        # And its own exit out of Blocked keeps the shape it had: Ready needs nothing, Done does.
        self.assertEqual(
            self.writer.move(
                role="steward",
                actor="s",
                reference="ummanu-468",
                target="ready",
                reason="",
                request_id="steward-requeue",
            )["task"]["state"],
            "ready",
        )
