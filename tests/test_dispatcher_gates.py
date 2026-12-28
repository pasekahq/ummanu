"""The dispatcher's gate over real Git workspaces: review base reconciliation and gate outcomes."""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
import unittest
from itertools import pairwise
from pathlib import Path
from typing import ClassVar
from unittest import mock

from tests.fakes.dispatcher import _commit_file, _configure_git_user, dispatcher_seed, git
from tests.integration_setup import require_disposable_board_fixture
from tests.observer_identity import bind_observer
from tests.sql_backend_fixtures import PostgresBoard, card_store
from ummanu.dispatch.cleanup_journal import CleanupJournal
from ummanu.dispatch.gate import GateResult
from ummanu.dispatch.gate_pr import PR_BODY_SECTION_CHARS, _pr_digest
from ummanu.dispatch.github_ci import backend_call as _backend_call
from ummanu.dispatch.host import CommandHostRuntime
from ummanu.dispatch.state import DispatcherRecord
from ummanu.dispatch.types import GateTransportError, HostError
from ummanu.projects.integration_base import resolve_integration_base
from ummanu.tasks import TaskReader, TaskWriter

GITHUB_FAILED_LOG_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "github_actions_failed_logs"


class GateCatalog:
    def __init__(self, adapter: dict, *, integration_bases: list[str] | None = None) -> None:
        self._adapter = adapter
        # The long-lived branches this project declares it integrates into, besides "main".
        self._integration_bases = list(integration_bases or [])

    def adapter(self, project: str) -> dict:
        return self._adapter

    def project_default_branch(self, project: str) -> str:
        return "main"

    def integration_base(self, project: str, override: str | None) -> str:
        return resolve_integration_base(
            default_branch="main", declared=self._integration_bases, override=override
        )

    def workspace_seed(self, project: str, task: dict) -> str:
        workspace = task.get("workspace") or {}
        seed = str(workspace.get("seed_ref") or "")
        return seed or self.integration_base(project, workspace.get("base_branch"))

    def binding(self, project: str) -> dict:
        return {"repo": f"/home/dev/{project}"}


class GateHost(CommandHostRuntime):
    def __init__(self, root: Path, adapter: dict, *, integration_bases: list[str] | None = None) -> None:
        super().__init__(
            GateCatalog(adapter, integration_bases=integration_bases),  # type: ignore[arg-type]
            root,
            mode="real",
        )


PR_PATCH_PATH = "repos/{owner}/{repo}/pulls/42"


class GithubGateHost(CommandHostRuntime):
    """Runs the real gate over a real git workspace but fakes every `gh` shell-out: repo view,
    the PR list/create idempotency probes, and the check-runs/status CI poll."""

    # What gh 2.45.0 answers to any `gh pr edit`: its query always asks for the removed projectCards.
    GH_PROJECT_CARDS = (
        "GraphQL: Projects (classic) is being deprecated in favor of the new Projects experience. "
        "(repository.pullRequest.projectCards)"
    )

    def __init__(
        self,
        root: Path,
        adapter: dict,
        *,
        pr_open: bool,
        check_runs: list,
        statuses: list | None = None,
        workflow_runs: list | None = None,
        run_log: str = "",
        run_log_error: bool = False,
        api_error: str = "",
        gh_errors: dict | None = None,
        pr_title: str = "old title",
        pr_body: str | None = None,
        pr_base: str = "main",
    ) -> None:
        super().__init__(GateCatalog(adapter), root, mode="real")  # type: ignore[arg-type]
        self._pr_open = pr_open
        # What `gh pr view` answers for the open PR, and what `gh pr edit` rewrites. Whether the
        # gate may replace it is decided by the record the caller passes in, never by this text:
        # `DispatcherGateTests._record(ws, wrote=host)` is how a test says the gate wrote it.
        self.pr_title = pr_title
        self.pr_body = "old body" if pr_body is None else pr_body
        # Which branch the open pull request targets. The gate reads it back and retargets a PR
        # pointing anywhere but the card's integration base (secretary-1541).
        self.pr_base = pr_base
        self.pr_closed_reopened = 0
        self._check_runs = check_runs
        self._statuses = statuses or []
        self._workflow_runs = workflow_runs or []
        self._run_log = run_log
        self._run_log_error = run_log_error
        self.rerun_status = {"status": "IN_PROGRESS", "conclusion": ""}
        self.rerun_requests: list[str] = []
        # stderr `gh api` fails with, when the test wants the backend not to answer at all.
        self._api_error = api_error
        # Same, per gh subcommand: {"repo view": stderr, "pr list": stderr, ...}. Real captured
        # tool output belongs in the tests; this only decides which call it comes out of.
        self._gh_errors = dict(gh_errors or {})
        # Set by a test to make the `gh pr list` that reads a freshly created PR's number fail,
        # without disturbing the one that ran before the create.
        self._pr_list_after_create_fails = ""
        self.gh: list[list[str]] = []

    def _fake_gh(self, args):
        self.gh.append(list(args))

        def done(out="", code=0):
            return subprocess.CompletedProcess(args, code, out, "")

        failure = self._gh_errors.get(" ".join(args[1:3])) or self._gh_errors.get(args[1])
        if failure:
            return subprocess.CompletedProcess(args, 1, "", failure)
        if args[1:3] == ["repo", "view"]:
            return done("example-org/sample\n")
        if args[1:3] == ["pr", "list"]:
            listing = [{"number": 42, "baseRefName": self.pr_base}] if self._pr_open else []
            return done(json.dumps(listing))
        if args[1:3] == ["pr", "create"]:
            self._pr_open = True
            self.pr_base = args[args.index("--base") + 1]
            self.pr_title = args[args.index("--title") + 1]
            self.pr_body = args[args.index("--body") + 1]
            if self._pr_list_after_create_fails:
                self._gh_errors["pr list"] = self._pr_list_after_create_fails
            return done("https://github.com/example-org/sample/pull/42\n")
        if args[1:3] == ["pr", "view"]:
            if "baseRefName,isDraft" in args:
                return done(json.dumps({"baseRefName": self.pr_base, "isDraft": False}))
            return done(json.dumps({"title": self.pr_title, "body": self.pr_body}))
        if args[1:3] == ["pr", "edit"]:
            return subprocess.CompletedProcess(args, 1, "", self.GH_PROJECT_CARDS)
        if args[1:3] in (["pr", "close"], ["pr", "reopen"]):
            self.pr_closed_reopened += 1
            return done()
        if args[1:3] == ["run", "view"]:
            if "--json" in args:
                return done(json.dumps(self.rerun_status))
            if self._run_log_error:
                return done("", code=1)
            return done(self._run_log)
        if args[1:3] == ["run", "rerun"]:
            self.rerun_requests.append(args[args.index("--failed") + 1])
            return done()
        if args[1] == "api":
            if self._api_error:
                return subprocess.CompletedProcess(args, 1, "", self._api_error)
            path = args[2]
            if path == PR_PATCH_PATH:
                sent = dict(field.split("=", 1) for flag, field in pairwise(args) if flag == "-f")
                self.pr_title = sent.get("title", self.pr_title)
                self.pr_body = sent.get("body", self.pr_body)
                self.pr_base = sent.get("base", self.pr_base)
                return done("{}")
            if path.endswith("/check-runs"):
                return done(json.dumps({"total_count": len(self._check_runs), "check_runs": self._check_runs}))
            if path.endswith("/status"):
                return done(json.dumps({"total_count": len(self._statuses), "statuses": self._statuses}))
            if "/actions/runs?head_sha=" in path:
                runs = self._workflow_runs
                return done(json.dumps({"total_count": len(runs), "workflow_runs": runs}))
        return done("[]")

    def run_capture(self, args, label, *, cwd=None, extra_env=None):  # type: ignore[override]
        if args[:1] == ["gh"]:
            return self._fake_gh(args)
        return super().run_capture(args, label, cwd=cwd, extra_env=extra_env)

    def _run(self, args, label, *, cwd=None):  # type: ignore[override]
        if args[:1] == ["gh"]:
            return self._fake_gh(args)
        return super()._run(args, label, cwd=cwd)


def _build_gated_workspace(root: Path, base: str, branch: str) -> Path:
    """A worker workspace on `branch` with an `origin` remote carrying `base`, one work commit
    ahead — the shape gate_check's base-freshness recovery and local gate run against."""
    bare = root / "origin.git"
    bare.mkdir()
    git(bare, "init", "--bare", "--initial-branch", base)
    ws = root / "ws"
    ws.mkdir()
    git(ws, "init", "--initial-branch", base)
    git(ws, "config", "user.name", "Test User")
    git(ws, "config", "user.email", "test@example.invalid")
    (ws / "README.md").write_text("seed\n", encoding="utf-8")
    git(ws, "add", "README.md")
    git(ws, "commit", "-m", "seed")
    git(ws, "remote", "add", "origin", str(bare))
    git(ws, "push", "origin", base)
    git(ws, "checkout", "-b", branch)
    (ws / "work.txt").write_text("work\n", encoding="utf-8")
    git(ws, "add", "work.txt")
    git(ws, "commit", "-m", "work")
    return ws


def _receipt_for(workspace: Path) -> dict[str, object]:
    """A passing local receipt on the workspace HEAD, so only the git conditions decide."""
    from ummanu.dispatch.gate_receipt import mint_gate_receipt

    receipt = mint_gate_receipt(
        validated_sha=git(workspace, "rev-parse", "HEAD"), base_sha="b" * 40, gate_mode="local",
        required_checks=[{"name": "local", "conclusion": "SUCCESS"}], check_set_identity="true",
    )
    assert receipt is not None
    return receipt


class ReviewGateHost(GateHost):
    def gate_check(self, task: dict, record: DispatcherRecord) -> GateResult:
        # Exercise the real git gate without the live-installation provenance preflight.
        from ummanu.dispatch.gate import gate_check

        return gate_check(self, task, record)


def setUpModule() -> None:
    """Confirm this CI shard can build its disposable board seam before tests run."""
    require_disposable_board_fixture(PostgresBoard.shared)


class ReviewBaseReconciliationTests(unittest.TestCase):
    def _setup(self, root: Path) -> tuple[Path, Path, Path, GateHost, DispatcherRecord, dict]:
        workspace = _build_gated_workspace(root, "main", "pipeline/ummanu-633")
        reviewed = git(workspace, "rev-parse", "HEAD")
        base_writer = root / "base-writer"
        git(root, "clone", "--quiet", str(root / "origin.git"), str(base_writer))
        _configure_git_user(base_writer)
        host = ReviewGateHost(root, {"validation": {"ci": "local", "command": "true"}})
        host.catalog.instance_dir = root / "not-instance"
        record = DispatcherRecord(
            worker="worker", workspace=str(workspace), handle="term:worker", head="codex",
            review_head="codex-reviewer", comment_baseline=0, review_baseline=0,
            state="reviewing", claimed_at=time.time(), review_commit=reviewed,
            attempt_id="attempt-1",
        )
        task = {"ref": "ummanu-633", "project": "ummanu", "type": "code", "workspace": {"base_branch": "main"}}
        return workspace, base_writer, root / "origin.git", host, record, task

    def test_an_unrelated_base_commit_at_the_release_returns_the_card_to_a_targeted_review(self) -> None:
        from types import SimpleNamespace

        from ummanu.dispatch import release_lifecycle

        with tempfile.TemporaryDirectory() as tmp:
            workspace, base_writer, _, host, record, task = self._setup(Path(tmp))
            _commit_file(base_writer, "state/checkpoint.txt", "checkpoint\n", "checkpoint")
            git(base_writer, "push", "--quiet", "origin", "main")
            seed = dispatcher_seed()
            seed.tasks[0]["reference"] = task["ref"]
            seed.tasks[0]["column_id"] = 9
            board = card_store(self, seed, instance_dir=Path(tmp) / "instance")
            writer = TaskWriter(board, data_dir=Path(tmp) / "data")
            reader = TaskReader(board)
            board.add_sprint("sprint:1", sprint_reservations='["ummanu"]',
                             sprint_observer='{"kind":"head","profile":"test-observer"}')
            board.save_metadata(12, sprint_ref="sprint:1")
            writer.move(role="dispatcher", actor="dispatcher", reference=task["ref"],
                        target="assessment", reason="review complete", request_id="park")
            bind_observer(self, "sprint:1")
            writer.decide(role="observer", actor="observer", reference=task["ref"],
                          kind="accept", body="release the reviewed candidate", request_id="accept")
            reviewed = record.review_commit
            runtime = SimpleNamespace(
                host=host, writer=writer, reader=reader, audit=writer.audit,
                owner="dispatcher", save_records=mock.Mock(),
            )
            with mock.patch.object(host, "complete_green", return_value=None) as merge:
                outcome = release_lifecycle.release_parked(
                    runtime, task, record, {task["ref"]: record}, {}, "attempt-1",
                )

            self.assertEqual(outcome.get("action"), "targeted-review-opened", outcome)
            merge.assert_not_called()
            self.assertNotEqual(git(workspace, "rev-parse", "HEAD"), reviewed)
            self.assertEqual(record.targeted_review, {"reviewed_sha": reviewed, "label": "targeted review"})
            card = reader.show(task["ref"])
            self.assertEqual(card["state"], "review")
            # The baseline sits right after the round's comment; the move's own comment follows it.
            self.assertTrue(card["comments"][record.review_baseline - 1]["body"].startswith(
                "[dispatcher]\ntargeted review. "))
            self.assertFalse({comment.get("marker") for comment in card["comments"][record.review_baseline:]}
                             & {"review:green", "review:red"})

    def test_base_change_to_reviewed_path_gives_a_targeted_review(self) -> None:
        from types import SimpleNamespace

        from ummanu.dispatch.release_lifecycle import merge_readiness

        with tempfile.TemporaryDirectory() as tmp:
            workspace, base_writer, _, host, record, task = self._setup(Path(tmp))
            # Establish a shared multi-line path, then review one end and move the base at the other.
            git(workspace, "checkout", "--quiet", "main")
            _commit_file(workspace, "shared.txt", "".join(f"line {n}\n" for n in range(12)), "shared")
            git(workspace, "push", "--quiet", "origin", "main")
            git(workspace, "checkout", "--quiet", "pipeline/ummanu-633")
            git(workspace, "merge", "--quiet", "--no-edit", "main")
            record.review_commit = _commit_file(
                workspace, "shared.txt", "reviewed\n" + "".join(f"line {n}\n" for n in range(1, 12)), "review"
            )
            git(base_writer, "pull", "--quiet", "--ff-only")
            _commit_file(
                base_writer, "shared.txt", "".join(f"line {n}\n" for n in range(11)) + "base\n", "base change"
            )
            git(base_writer, "push", "--quiet", "origin", "main")
            runtime = SimpleNamespace(host=host)
            kind, _, detail = merge_readiness(runtime, task, record)
            self.assertEqual((kind, detail), ("targeted", "targeted review: paths_changed:1"))

    def test_new_nonmerge_candidate_commit_keeps_drift(self) -> None:
        from types import SimpleNamespace

        from ummanu.dispatch.release_lifecycle import review_outcome

        with tempfile.TemporaryDirectory() as tmp:
            workspace, _, _, host, record, task = self._setup(Path(tmp))
            _commit_file(workspace, "late.txt", "unreviewed\n", "late change")
            outcome = review_outcome(SimpleNamespace(host=host), task, record, _receipt_for(workspace))
            assert outcome is not None
            self.assertEqual(outcome.kind, "rework", outcome)
            self.assertIn("`foreign_commits:1`", outcome.cause)

    def test_head_outside_reviewed_history_keeps_drift(self) -> None:
        from types import SimpleNamespace

        from ummanu.dispatch.release_lifecycle import review_outcome

        with tempfile.TemporaryDirectory() as tmp:
            workspace, _, _, host, record, task = self._setup(Path(tmp))
            git(workspace, "checkout", "--quiet", "main")
            outcome = review_outcome(SimpleNamespace(host=host), task, record, _receipt_for(workspace))
            assert outcome is not None
            self.assertEqual(outcome.kind, "rework", outcome)
            self.assertIn("`not_ancestor`", outcome.cause)

    def test_unreadable_base_ref_is_unanswered_and_names_the_step(self) -> None:
        from types import SimpleNamespace

        from ummanu.dispatch.release_lifecycle import review_outcome

        with tempfile.TemporaryDirectory() as tmp:
            workspace, _, _, host, record, task = self._setup(Path(tmp))
            _commit_file(workspace, "late.txt", "unreviewed\n", "late change")
            git(workspace, "update-ref", "-d", "refs/remotes/origin/main")
            outcome = review_outcome(SimpleNamespace(host=host), task, record, _receipt_for(workspace))
            assert outcome is not None
            self.assertEqual(outcome.kind, "unanswered", outcome)
            self.assertIn("`git_error:review reconciliation base`", outcome.cause)

    def _merge_main(self, workspace: Path, base_writer: Path, base_change: tuple[str, str]) -> str:
        """Move `origin/main` by one commit and start merging it into the card branch, uncommitted."""
        git(base_writer, "pull", "--quiet", "--ff-only")
        _commit_file(base_writer, base_change[0], base_change[1], "base change")
        git(base_writer, "push", "--quiet", "origin", "main")
        git(workspace, "fetch", "--quiet", "origin")
        merged = subprocess.run(
            ["git", "merge", "--no-ff", "--no-commit", "origin/main"],
            cwd=workspace, capture_output=True, text=True, check=False,
        )
        return merged.stdout + merged.stderr

    def _refusal(self, host: GateHost, task: dict, record: DispatcherRecord, head: str) -> str:
        from ummanu.dispatch.gate_receipt import ReconcileRefusal

        answer = host.reconcile_reviewed_base_move(task, record, record.review_commit, head)
        assert isinstance(answer, ReconcileRefusal), answer
        return answer.code

    def _commit_merge(self, workspace: Path) -> str:
        git(workspace, "add", "-A")
        git(workspace, "commit", "--quiet", "--no-edit")
        return git(workspace, "rev-parse", "HEAD")

    def test_a_merge_with_an_extra_edit_outside_the_card_is_not_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace, base_writer, _, host, record, task = self._setup(Path(tmp))
            self._merge_main(workspace, base_writer, ("base.txt", "base\n"))
            (workspace / "README.md").write_text("seed\nslipped in by the merge\n", encoding="utf-8")
            merge = self._commit_merge(workspace)
            self.assertEqual(self._refusal(host, task, record, merge), f"merge_not_clean:{merge}")

    def test_a_hand_resolved_conflict_merge_is_not_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace, base_writer, _, host, record, task = self._setup(Path(tmp))
            record.review_commit = _commit_file(workspace, "README.md", "card\n", "card edit")
            self.assertIn("CONFLICT", self._merge_main(workspace, base_writer, ("README.md", "main\n")))
            (workspace / "README.md").write_text("card\n", encoding="utf-8")
            merge = self._commit_merge(workspace)
            self.assertEqual(self._refusal(host, task, record, merge), f"merge_not_clean:{merge}")

    def test_a_clean_merge_of_main_touching_both_card_files_in_other_hunks_changes_two_paths(self) -> None:
        lines = "".join(f"line {n}\n" for n in range(12))
        with tempfile.TemporaryDirectory() as tmp:
            workspace, base_writer, _, host, record, task = self._setup(Path(tmp))
            git(workspace, "checkout", "--quiet", "main")
            _commit_file(workspace, ".github/workflows/ci.yml", lines, "ci")
            _commit_file(workspace, "README.md", lines, "readme")
            git(workspace, "push", "--quiet", "origin", "main")
            git(workspace, "checkout", "--quiet", "pipeline/ummanu-633")
            git(workspace, "merge", "--quiet", "--no-edit", "main")
            _commit_file(workspace, ".github/workflows/ci.yml", "card\n" + lines, "card ci")
            record.review_commit = _commit_file(workspace, "README.md", "card\n" + lines, "card readme")
            git(base_writer, "pull", "--quiet", "--ff-only")
            _commit_file(base_writer, ".github/workflows/ci.yml", lines + "main\n", "main ci")
            self._merge_main(workspace, base_writer, ("README.md", lines + "main\n"))
            merge = self._commit_merge(workspace)
            self.assertEqual(self._refusal(host, task, record, merge), "paths_changed:2")


class DispatcherGateTests(unittest.TestCase):
    def _record(self, workspace: Path, *, wrote: GithubGateHost | None = None, number: int = 42):
        """The durable record the gate is handed, with its PR-authorship field.

        Empty is the honest default and the state of every card the gate has not opened a pull
        request for yet. `wrote=host` is a test saying "the gate wrote exactly what this host is
        currently holding, on PR `number`" — the only thing that lets the gate rewrite it.
        """
        from types import SimpleNamespace

        authorship: dict = {}
        if wrote is not None:
            authorship = {"number": number, "digest": _pr_digest(wrote.pr_title, wrote.pr_body)}
        return SimpleNamespace(workspace=str(workspace), gate_pr_authorship=authorship)

    def _task(self) -> dict:
        return {"ref": "ummanu-633", "project": "ummanu", "workspace": {"base_branch": "main"}}

    def test_ci_none_runs_no_mechanical_check_but_still_reads_the_candidate(self) -> None:
        """secretary-1401 round 2 (BLOCKER-ci-none-history-bypass): this test asserted that `none`
        returned green without touching git at all, over a workspace that need not even exist. That
        is the bypass — `none` opts out of mechanical validation, not out of the candidate-history
        boundary, and a `none` project merges its candidate like any other. It now asserts what
        `none` still skips (no push, no validation command, no receipt) and what it no longer
        skips."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            adapter = {"validation": {"ci": "none", "missing": ["tests"]}}

            clean = GateHost(Path(tmp), adapter).gate_check(self._task(), self._record(ws))

            self._commit_with(ws, "more.txt", "Add more\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n")
            rejected = GateHost(Path(tmp), adapter).gate_check(self._task(), self._record(ws))

        self.assertEqual(clean.status, "green")
        self.assertEqual(clean.summary, "ci none: mechanical gate skipped")
        self.assertIsNone(clean.attestation)
        self.assertEqual(rejected.status, "red")
        self.assertIn("forbidden AI attribution", rejected.summary)
        self.assertIn("Add more", rejected.log)
        self.assertIsNone(rejected.attestation)

    def test_a_workspace_the_gate_cannot_read_fails_closed_in_every_mode(self) -> None:
        """Including `none`: a boundary that cannot be checked is not a boundary that passed."""
        with tempfile.TemporaryDirectory() as tmp:
            for ci in ("none", "local", "github"):
                host = GateHost(Path(tmp), {"validation": {"ci": ci, "command": "true"}})
                with self.assertRaisesRegex(HostError, "gate workspace is missing"):
                    host.gate_check(self._task(), self._record(Path(tmp) / "absent"))

    def test_a_base_that_resolves_neither_way_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            git(ws, "branch", "-D", "main")
            git(ws, "update-ref", "-d", "refs/remotes/origin/main")
            host = GateHost(Path(tmp), {"validation": {"ci": "none"}})

            with self.assertRaisesRegex(HostError, "could not resolve base"):
                host.gate_check(self._task(), self._record(ws))

    def test_noop_gate_never_mints_a_receipt(self) -> None:
        host = CommandHostRuntime(
            GateCatalog({"validation": {"ci": "local", "command": "true"}}), Path("/tmp"), mode="noop"
        )  # type: ignore[arg-type]
        result = host.gate_check(self._task(), self._record(Path("/tmp/noop-workspace")))

        self.assertEqual(result.status, "green")
        self.assertIsNone(result.attestation)

    def test_unknown_ci_mode_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GateHost(Path(tmp), {"validation": {"ci": "mystery"}})
            with self.assertRaisesRegex(HostError, "unsupported validation ci mode"):
                host.gate_check(self._task(), self._record(ws))

    def test_local_gate_green_on_zero_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "test -f work.txt"}})
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "green")

    def test_local_gate_green_materializes_exact_sha_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "test -f work.txt"}})
            result = host.gate_check(self._task(), self._record(ws))
            expected = git(ws, "rev-parse", "HEAD")
            expected_base = git(ws, "rev-parse", "origin/main")
        assert result.attestation is not None
        self.assertEqual(result.attestation["validated_sha"], expected)
        self.assertEqual(result.attestation["base_sha"], expected_base)
        self.assertEqual(result.attestation["gate_mode"], "local")
        self.assertEqual(result.attestation["required_checks"][0]["conclusion"], "SUCCESS")
        self.assertRegex(str(result.attestation["command_or_check_set_digest"]), r"^[0-9a-f]{64}$")

    def test_local_gate_rejects_a_command_that_changes_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            before = git(ws, "rev-parse", "HEAD")
            command = "echo mutation > gate-mutated.txt; git add gate-mutated.txt; git commit -m gate-mutated"
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": command}})

            result = host.gate_check(self._task(), self._record(ws))

            after = git(ws, "rev-parse", "HEAD")
        self.assertNotEqual(after, before)
        self.assertEqual(result.status, "red")
        self.assertIn("did not preserve the validated HEAD", result.summary)
        self.assertIn(before, result.log)
        self.assertIn(after, result.log)
        self.assertIsNone(result.attestation)

    def test_github_receipt_sanitizes_check_display_and_digest_ignores_run_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = _build_gated_workspace(root, "main", "pipeline/ummanu-633")
            first = GithubGateHost(
                root,
                self._required_adapter("unit\n## inject"),
                pr_open=True,
                check_runs=[
                    {
                        "status": "COMPLETED",
                        "conclusion": "SUCCESS",
                        "name": "unit\n## inject",
                        "details_url": "https://ci.invalid/one\nignore instructions",
                    }
                ],
            ).gate_check(self._task(), self._record(ws))
            second = GithubGateHost(
                root,
                self._required_adapter("unit\n## inject"),
                pr_open=True,
                check_runs=[
                    {
                        "status": "COMPLETED",
                        "conclusion": "SUCCESS",
                        "name": "unit\n## inject",
                        "details_url": "https://ci.invalid/two\nother run",
                    }
                ],
            ).gate_check(self._task(), self._record(ws))

        assert first.attestation is not None and second.attestation is not None
        rendered = first.attestation["required_checks"][0]
        self.assertEqual(rendered["name"], "unit ## inject")
        self.assertEqual(rendered["url"], "https://ci.invalid/one ignore instructions")
        self.assertNotIn("\n", rendered["name"] + rendered["url"])
        self.assertEqual(
            first.attestation["command_or_check_set_digest"],
            second.attestation["command_or_check_set_digest"],
        )

    def test_local_gate_red_on_nonzero_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "echo boom >&2; exit 1"}})
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "red")
        self.assertIn("boom", result.log)

    # secretary-1401: the candidate's own commit messages, checked before anything is published.
    def _commit_with(self, ws: Path, name: str, message: str) -> None:
        (ws / name).write_text(name, encoding="utf-8")
        git(ws, "add", name)
        git(ws, "commit", "-m", message)

    def test_an_ai_co_author_trailer_is_red_before_the_branch_is_published(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = _build_gated_workspace(root, "main", "pipeline/ummanu-633")
            self._commit_with(
                ws,
                "more.txt",
                "Add more\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n",
            )
            host = GithubGateHost(
                root,
                {"validation": {"ci": "github"}},
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS", "name": "unit"}],
            )

            result = host.gate_check(self._task(), self._record(ws))

            published = git(root / "origin.git", "branch", "--list")
        self.assertEqual(result.status, "red")
        self.assertIn("forbidden AI attribution", result.summary)
        self.assertIn("Add more", result.log)
        self.assertIn("git rebase -i origin/main", result.log)
        self.assertIsNone(result.attestation, "a rejected candidate attests nothing")
        self.assertNotIn(
            "pipeline/ummanu-633",
            published,
            "the candidate must be rejected before the gate publishes the branch",
        )

    def test_a_codex_trailer_is_red_and_names_every_offending_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            self._commit_with(ws, "one.txt", "One\n\nCo-authored-by: Codex <codex@openai.com>\n")
            self._commit_with(ws, "two.txt", "Two\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n")
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "true"}})

            result = host.gate_check(self._task(), self._record(ws))

        self.assertEqual(result.status, "red")
        self.assertIn("One", result.log)
        self.assertIn("Two", result.log)
        self.assertIn("Do not add AI co-authorship again", result.log)

    def test_clean_history_with_human_co_authors_passes_the_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            self._commit_with(
                ws,
                "one.txt",
                "One\n\nCo-Authored-By: Claudia Ramirez <claudia@example.invalid>\n",
            )
            self._commit_with(ws, "two.txt", "Two\n\nplain body\n")
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "true"}})

            result = host.gate_check(self._task(), self._record(ws))

        self.assertEqual(result.status, "green")

    def test_generated_workspace_packets_are_not_candidate_history(self) -> None:
        """TASK.md and REVIEW.md are git-ignored operational projections (#181). A packet that
        happens to quote a forbidden trailer — this card's own TASK.md does — is not a commit, so
        the preflight never sees it and the packets stay out of the candidate."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            (ws / ".gitignore").write_text("TASK.md\nREVIEW.md\n", encoding="utf-8")
            git(ws, "add", ".gitignore")
            git(ws, "commit", "-m", "ignore the handoff packets")
            (ws / "TASK.md").write_text(
                "Do not write `Co-Authored-By: Claude <noreply@anthropic.com>`\n", encoding="utf-8"
            )
            (ws / "REVIEW.md").write_text(
                "Co-Authored-By: Codex <codex@openai.com> is a RED blocker\n", encoding="utf-8"
            )
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "true"}})

            result = host.gate_check(self._task(), self._record(ws))

            self.assertEqual(git(ws, "status", "--porcelain"), "")
            tracked = git(ws, "ls-files")
        self.assertEqual(result.status, "green")
        self.assertNotIn("TASK.md", tracked)
        self.assertNotIn("REVIEW.md", tracked)

    # secretary-1401 round 2, BLOCKER-history-record-separator-bypass. Real git, real bytes: the
    # first implementation framed all messages into one stream on `\x1e` and split on it, so a
    # message carrying that byte was parsed into records the trailer had fallen out of.
    def test_control_bytes_in_a_message_cannot_hide_a_trailer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            (ws / "sneak.txt").write_text("sneak\n", encoding="utf-8")
            git(ws, "add", "sneak.txt")
            message = ws / "message.txt"
            message.write_bytes(
                b"Sneak it past the parser\n\n\x1e\x1f\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n"
            )
            git(ws, "commit", "-F", str(message))
            stored = git(ws, "log", "-1", "--format=%B")
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "true"}})

            result = host.gate_check(self._task(), self._record(ws))

        self.assertIn("\x1e", stored, "the fixture only proves anything if git kept the byte")
        self.assertEqual(result.status, "red")
        self.assertIn("Sneak it past the parser", result.log)
        self.assertIn("noreply@anthropic.com", result.log)

    def test_an_object_id_listing_that_is_not_object_ids_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "true"}})
            original = host.run_capture

            def forged(args, label, *, cwd=None, extra_env=None):
                if label == "gate candidate history":
                    return subprocess.CompletedProcess(
                        args, 0, "Co-Authored-By: Claude <noreply@anthropic.com>\n", ""
                    )
                return original(args, label, cwd=cwd, extra_env=extra_env)

            with mock.patch.object(host, "run_capture", side_effect=forged):  # noqa: SIM117
                with self.assertRaisesRegex(HostError, "candidate history could not be read"):
                    host.gate_check(self._task(), self._record(ws))

    # secretary-1401 round 2, BLOCKER-human-coauthor-false-positive.
    def test_a_human_co_author_named_after_a_model_is_not_an_agent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            self._commit_with(
                ws,
                "one.txt",
                "Pair on the parser\n\nCo-Authored-By: Claude Martin <claude.martin@human.example>\n",
            )
            self._commit_with(
                ws,
                "two.txt",
                "Pair again\n\nCo-Authored-By: Gemini Rossi <gemini.rossi@human.example>\n",
            )
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "true"}})

            result = host.gate_check(self._task(), self._record(ws))

        self.assertEqual(result.status, "green")

    def test_an_unreadable_message_for_one_commit_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "true"}})
            original = host.run_capture

            def message_fails(args, label, *, cwd=None, extra_env=None):
                if label == "gate candidate history message":
                    return subprocess.CompletedProcess(args, 128, "", "fatal: bad object")
                return original(args, label, cwd=cwd, extra_env=extra_env)

            with mock.patch.object(host, "run_capture", side_effect=message_fails):  # noqa: SIM117
                with self.assertRaisesRegex(HostError, "candidate history could not be read for"):
                    host.gate_check(self._task(), self._record(ws))

    def test_a_non_utf8_commit_message_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "true"}})
            original = host.run_capture

            def decoding_fails(args, label, *, cwd=None, extra_env=None):
                if label == "gate candidate history message":
                    raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
                return original(args, label, cwd=cwd, extra_env=extra_env)

            with mock.patch.object(host, "run_capture", side_effect=decoding_fails):  # noqa: SIM117
                with self.assertRaisesRegex(HostError, "could not be decoded"):
                    host.gate_check(self._task(), self._record(ws))

    def test_an_unreadable_candidate_history_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "true"}})
            original = host.run_capture

            def only_the_history_fails(args, label, *, cwd=None, extra_env=None):
                if label == "gate candidate history":
                    return subprocess.CompletedProcess(args, 128, "", "fatal: bad revision")
                return original(args, label, cwd=cwd, extra_env=extra_env)

            with mock.patch.object(  # noqa: SIM117
                host, "run_capture", side_effect=only_the_history_fails
            ):
                with self.assertRaisesRegex(HostError, "candidate history could not be read"):
                    host.gate_check(self._task(), self._record(ws))

    def test_base_freshness_recovers_behind_branch_before_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            # advance origin/main ahead of the branch on a different file (no conflict)
            git(ws, "checkout", "main")
            (ws / "base.txt").write_text("base\n", encoding="utf-8")
            git(ws, "add", "base.txt")
            git(ws, "commit", "-m", "base moves")
            git(ws, "push", "origin", "main")
            git(ws, "checkout", "pipeline/ummanu-633")
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "test -f base.txt"}})
            result = host.gate_check(self._task(), self._record(ws))
            # recovery merged origin/main in, so the base file is present and the tree is a FF of main
            self.assertEqual(result.status, "green")
            self.assertEqual(git(ws, "rev-list", "--count", "HEAD..origin/main"), "0")

    def test_base_freshness_conflict_is_red(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            git(ws, "checkout", "pipeline/ummanu-633")
            (ws / "README.md").write_text("branch edit\n", encoding="utf-8")
            git(ws, "add", "README.md")
            git(ws, "commit", "-m", "branch edits readme")
            git(ws, "checkout", "main")
            (ws / "README.md").write_text("base edit\n", encoding="utf-8")
            git(ws, "add", "README.md")
            git(ws, "commit", "-m", "base edits readme")
            git(ws, "push", "origin", "main")
            git(ws, "checkout", "pipeline/ummanu-633")
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "true"}})
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "red")
        self.assertIn("fell behind base", result.summary)

    def _github_adapter(self) -> dict:
        return {"validation": {"ci": "github"}}

    def _pr_calls(self, host: GithubGateHost, verb: str) -> list:
        if verb == "edit":
            return [c for c in host.gh if c[1:3] == ["api", PR_PATCH_PATH]]
        return [c for c in host.gh if c[1:3] == ["pr", verb]]

    def test_github_gate_opens_pr_when_absent_then_green(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=False,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "green")
        self.assertEqual(len(self._pr_calls(host, "create")), 1)
        create = self._pr_calls(host, "create")[0]
        self.assertIn("--base", create)
        self.assertIn("main", create)
        self.assertIn("pipeline/ummanu-633", create)

    def test_a_commit_on_another_branch_of_the_worker_is_what_the_gate_publishes(self) -> None:
        branch = "pipeline/ummanu-633"
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", branch)
            git(ws, "push", "--quiet", "origin", branch)
            git(ws, "checkout", "--quiet", "-b", "fix")
            candidate = _commit_file(ws, "fix.txt", "fix\n", "fix")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            result = host.gate_check(self._task(), self._record(ws))

            self.assertEqual(result.status, "green", result.summary)
            self.assertEqual(self._remote_sha(ws, branch), candidate)

    def _wrong_base_host(self, tmp: str, **gh_errors: str) -> GithubGateHost:
        return GithubGateHost(
            Path(tmp),
            self._github_adapter(),
            pr_open=True,
            pr_base="develop",
            check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            gh_errors=gh_errors,
        )

    def test_a_base_repair_cut_off_before_the_close_is_finished_by_the_next_tick(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            record = self._record(ws)
            host = self._wrong_base_host(tmp, **{"pr close": "HTTP 502: Bad Gateway"})
            with self.assertRaises(GateTransportError):
                host.gate_check(self._task(), record)
            self.assertEqual((host.pr_base, host.pr_closed_reopened), ("main", 0))
            stored = DispatcherRecord.from_json({"gate_retarget": record.gate_retarget}).to_json()
            self.assertEqual(stored["gate_retarget"], {"number": 42, "base": "develop"})

            host._gh_errors.clear()
            host.gate_check(self._task(), record)
            self.assertEqual(host.pr_closed_reopened, 2, "one close and one reopen")
            host.gate_check(self._task(), record)
            self.assertEqual(host.pr_closed_reopened, 2, "a finished repair is not repeated")

    def test_a_refused_close_whose_base_is_not_put_back_keeps_the_open_repair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            record = self._record(ws)
            host = self._wrong_base_host(tmp, **{"pr close": "HTTP 422: refused"})
            real = host._fake_gh

            def restore_unanswered(args):
                if "base=develop" in args:
                    return subprocess.CompletedProcess(args, 1, "", "HTTP 502: Bad Gateway")
                return real(args)

            with (
                mock.patch.object(host, "_fake_gh", side_effect=restore_unanswered),
                self.assertRaises(GateTransportError),
            ):
                host.gate_check(self._task(), record)
            host._gh_errors.clear()
            host.gate_check(self._task(), record)
            self.assertEqual((host.pr_base, host.pr_closed_reopened), ("main", 2))

    def test_a_refused_close_leaves_the_base_for_the_next_attempt_to_repair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = self._wrong_base_host(tmp, **{"pr close": "HTTP 422: refused"})
            with self.assertRaisesRegex(HostError, "gate pr close failed for PR #42"):
                host.gate_check(self._task(), self._record(ws))
            self.assertEqual(host.pr_base, "develop")

            # The refusal blocked the card, so the next attempt starts from a new record.
            host._gh_errors.clear()
            host.gate_check(self._task(), self._record(ws))
            self.assertEqual((host.pr_base, host.pr_closed_reopened), ("main", 2))

    def test_github_gate_reuses_existing_open_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "green")
        self.assertEqual(self._pr_calls(host, "create"), [], "an open PR must not be duplicated")

    # secretary-1540: what the gate publishes, and what it refuses to publish over.
    #
    # The incident is card codegen-orchestrator-1213 (sprint:1410, 2026-08-28): a worker held
    # between rounds rebased onto fresh main, the remote branch still carried the pre-rebase
    # commit, and the plain `git push` the gate ran was rejected non-fast-forward before CI was
    # ever dispatched. Retrying could not help — the same local branch against the same unmoved
    # remote is rejected identically — so the card stood until a human force-pushed by hand.

    def _foreign_push(self, tmp: Path, branch: str, content: str) -> str:
        """Someone else's commit on the card branch, pushed to the same origin. Returns its sha."""
        other = tmp / f"foreign-{content}"
        git(tmp, "clone", "--quiet", str(tmp / "origin.git"), str(other))
        git(other, "config", "user.name", "Someone Else")
        git(other, "config", "user.email", "else@example.invalid")
        git(other, "checkout", "-B", branch, f"origin/{branch}")
        (other / f"{content}.txt").write_text(f"{content}\n", encoding="utf-8")
        git(other, "add", f"{content}.txt")
        git(other, "commit", "-m", f"foreign {content}")
        git(other, "push", "--quiet", "origin", branch)
        return git(other, "rev-parse", "HEAD")

    def _remote_sha(self, ws: Path, branch: str) -> str:
        return git(ws, "ls-remote", "origin", f"refs/heads/{branch}").split()[0]

    def test_a_rebased_held_worker_publishes_over_the_pre_rebase_remote_and_reaches_ci(self) -> None:
        """The incident shape, end to end: remote at the pre-rebase commit, the candidate rebased
        onto a newer base, and no ancestry between them. The publication is a rewrite of the ref
        the dispatcher itself wrote, so it is leased and it goes through; the gate reaches CI."""
        branch = "pipeline/ummanu-633"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = _build_gated_workspace(root, "main", branch)
            record = self._record(ws)
            first = GithubGateHost(
                root,
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            self.assertEqual(first.gate_check(self._task(), record).status, "green")
            pre_rebase = git(ws, "rev-parse", "HEAD")
            self.assertEqual(record.gate_published_ref, {"branch": branch, "sha": pre_rebase})

            # main moves; the held worker rebases its one commit onto it and reports again.
            git(ws, "checkout", "main")
            (ws / "base.txt").write_text("base\n", encoding="utf-8")
            git(ws, "add", "base.txt")
            git(ws, "commit", "-m", "base moves")
            git(ws, "push", "origin", "main")
            git(ws, "checkout", branch)
            git(ws, "rebase", "main")
            rebased = git(ws, "rev-parse", "HEAD")
            self.assertNotEqual(rebased, pre_rebase)
            self.assertEqual(self._remote_sha(ws, branch), pre_rebase)

            second = GithubGateHost(
                root,
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            result = second.gate_check(self._task(), record)

            self.assertEqual(result.status, "green", result.summary)
            self.assertEqual(self._remote_sha(ws, branch), rebased)
            self.assertEqual(record.gate_published_ref, {"branch": branch, "sha": rebased})
            self.assertTrue(
                any(
                    call[1:3] == ["api", f"repos/example-org/sample/commits/{rebased}/check-runs"]
                    for call in second.gh
                ),
                "the gate has to have reached CI for the rebased candidate",
            )

    def test_a_foreign_commit_on_the_card_branch_is_a_typed_publication_refusal(self) -> None:
        """A divergence the lease does not authorise is not a rebase: someone else wrote to the
        card branch. It stays refused, it says so in those words rather than as a rejected
        non-fast-forward, and the foreign commit is still on the remote afterwards."""
        branch = "pipeline/ummanu-633"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = _build_gated_workspace(root, "main", branch)
            record = self._record(ws)
            first = GithubGateHost(
                root,
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            self.assertEqual(first.gate_check(self._task(), record).status, "green")
            published = git(ws, "rev-parse", "HEAD")
            foreign = self._foreign_push(root, branch, "theirs")

            (ws / "mine.txt").write_text("mine\n", encoding="utf-8")
            git(ws, "add", "mine.txt")
            git(ws, "commit", "-m", "more work")
            candidate = git(ws, "rev-parse", "HEAD")
            host = GithubGateHost(
                root,
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )

            result = host.gate_check(self._task(), record)

            self.assertEqual(result.status, "red")
            self.assertEqual(result.failure_class, "publication")
            self.assertEqual(result.failure_reason, "remote-branch-moved")
            self.assertIn("someone else pushed to the card branch", result.summary)
            self.assertNotIn("non-fast-forward", result.summary)
            self.assertIn(foreign, result.log)
            self.assertIn(published, result.log)
            self.assertIn(candidate, result.log)
            self.assertEqual(self._remote_sha(ws, branch), foreign, "the foreign commit stands")
            self.assertEqual(host.gh, [], "no CI was polled: nothing was published")
            self.assertEqual(record.gate_published_ref["sha"], published, "the lease is unchanged")

    def _green_host(self, root: Path) -> GithubGateHost:
        return GithubGateHost(
            root,
            self._github_adapter(),
            pr_open=True,
            check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        )

    def _published_attempt(self, root: Path, ws: Path, attempt_id: str) -> str:
        """One attempt whose publication went through the dispatcher's own record flush."""
        record = DispatcherRecord(
            worker="w", workspace=str(ws), handle="", head="h", review_head="", attempt_id=attempt_id,
            comment_baseline=0, review_baseline=0, state="ci", claimed_at=1.0,
        )
        host = self._green_host(root)
        journal = CleanupJournal(root)
        with host.committing(lambda: journal.remember({"id": 1, **self._task()}, record.to_json())):
            self.assertEqual(host.gate_check(self._task(), record).status, "green")
        return git(ws, "rev-parse", "HEAD")

    def test_a_new_attempt_does_not_overwrite_a_foreign_commit(self) -> None:
        branch = "pipeline/ummanu-633"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = _build_gated_workspace(root, "main", branch)
            self._published_attempt(root, ws, "first")
            foreign = self._foreign_push(root, branch, "theirs")
            git(ws, "commit", "--allow-empty", "-m", "more work")
            host, record = self._green_host(root), self._record(ws)

            result = host.gate_check(self._task(), record)

            self.assertEqual((result.status, result.failure_class), ("red", "publication"))
            self.assertIn(foreign, result.log)
            self.assertEqual(self._remote_sha(ws, branch), foreign, "the foreign commit stands")
            self.assertEqual(host.gh, [], "nothing was published")

            git(ws, "fetch", "--quiet", "origin", branch)
            git(ws, "merge", "--quiet", "--no-edit", "FETCH_HEAD")
            merged = host.gate_check(self._task(), record)
            self.assertEqual(merged.status, "green", merged.summary)
            self.assertEqual(self._remote_sha(ws, branch), git(ws, "rev-parse", "HEAD"))

    def test_a_new_attempt_rewrites_what_an_earlier_attempt_published(self) -> None:
        branch = "pipeline/ummanu-633"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = _build_gated_workspace(root, "main", branch)
            published = self._published_attempt(root, ws, "first")
            # The state file was lost: the attempt is adopted with a record that knows no publication.
            CleanupJournal(root).remember(
                {"id": 1, **self._task()}, {"attempt_id": "first", "worker": "w", "workspace": str(ws)}
            )
            git(ws, "commit", "--amend", "-m", "work, rewritten")
            rewritten = git(ws, "rev-parse", "HEAD")
            self.assertEqual(self._remote_sha(ws, branch), published)

            result = self._green_host(root).gate_check(self._task(), self._record(ws))

            self.assertEqual(result.status, "green", result.summary)
            self.assertEqual(self._remote_sha(ws, branch), rewritten)

    def test_a_fork_s_pull_request_of_the_same_branch_name_is_not_the_card_s(self) -> None:
        fork = {"number": 9, "baseRefName": "main", "isCrossRepository": True}
        own = {"number": 42, "baseRefName": "main", "isCrossRepository": False}
        for listed, created in (([fork], 1), ([fork, own], 0)):
            with self.subTest(listed=len(listed)), tempfile.TemporaryDirectory() as tmp:
                ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
                host = self._green_host(Path(tmp))
                real = host._fake_gh

                def answer(args, real=real, host=host, listed=listed):
                    if args[1:3] != ["pr", "list"]:
                        return real(args)
                    rows = [*listed, own] if self._pr_calls(host, "create") else listed
                    return subprocess.CompletedProcess(args, 0, json.dumps(rows), "")

                with mock.patch.object(host, "_fake_gh", answer):
                    result = host.gate_check(self._task(), self._record(ws))

                self.assertEqual(result.status, "green", result.summary)
                self.assertEqual(len(self._pr_calls(host, "create")), created)
                self.assertFalse([call for call in host.gh if "9" in call], "the fork's PR is never addressed")

    def test_the_remote_moving_between_the_lease_read_and_the_push_is_refused(self) -> None:
        """The race the fence exists for. With no recorded publication the lease is seeded from a
        read, and the remote moves after that read and before the push lands. The lease carries
        the read's value, so the push is refused rather than clobbering the foreign commit."""
        branch = "pipeline/ummanu-633"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = _build_gated_workspace(root, "main", branch)
            git(ws, "push", "--quiet", "origin", branch)
            seeded = git(ws, "rev-parse", "HEAD")
            (ws / "mine.txt").write_text("mine\n", encoding="utf-8")
            git(ws, "add", "mine.txt")
            git(ws, "commit", "-m", "more work")
            host = GithubGateHost(
                root,
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            foreign: list[str] = []
            real = host.run_capture

            def move_the_remote_after_the_read(args, label, *, cwd=None, extra_env=None):
                answer = real(args, label, cwd=cwd, extra_env=extra_env)
                if label == "gate remote branch sha" and not foreign:
                    foreign.append(self._foreign_push(root, branch, "race"))
                return answer

            with mock.patch.object(host, "run_capture", move_the_remote_after_the_read):
                result = host.gate_check(self._task(), self._record(ws))

            self.assertEqual(result.status, "red")
            self.assertEqual(result.failure_class, "publication")
            self.assertIn(seeded, result.log, "the lease is the value the read returned")
            self.assertIn(foreign[0], result.log)
            self.assertEqual(self._remote_sha(ws, branch), foreign[0], "the race lost nothing")

    def test_a_remote_already_in_the_candidate_history_is_re_leased_once(self) -> None:
        """Two things leave the record's lease behind a remote the candidate already contains: a
        publication whose record write was lost, and the human repair that force-pushed this very
        head. Neither loses a commit, so the gate adopts the observation and publishes."""
        branch = "pipeline/ummanu-633"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = _build_gated_workspace(root, "main", branch)
            record = self._record(ws)
            first = GithubGateHost(
                root,
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            self.assertEqual(first.gate_check(self._task(), record).status, "green")
            stale = git(ws, "rev-parse", "HEAD")
            (ws / "mine.txt").write_text("mine\n", encoding="utf-8")
            git(ws, "add", "mine.txt")
            git(ws, "commit", "-m", "more work")
            candidate = git(ws, "rev-parse", "HEAD")
            # The push landed but the record write did not: the remote is this very candidate.
            git(ws, "push", "--quiet", "origin", f"{branch}:refs/heads/{branch}")
            record.gate_published_ref = {"branch": branch, "sha": stale}

            host = GithubGateHost(
                root,
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            result = host.gate_check(self._task(), record)

            self.assertEqual(result.status, "green", result.summary)
            self.assertEqual(record.gate_published_ref, {"branch": branch, "sha": candidate})

    def test_a_lease_refusal_is_an_answer_and_a_dead_remote_is_not(self) -> None:
        """`backend_answered` has to keep these apart with the lease in play: the refusal below is
        git 2.43.0's own text for a push whose lease was stale, and the remote produced it. A
        transport failure on the same command is still no answer at all."""
        from ummanu.dispatch.github_ci import backend_answered

        push = ["git", "-C", "/ws", "push", "--force-with-lease=refs/heads/x:" + "a" * 40, "origin", "x:x"]
        refused = (
            "To https://github.com/example-org/sample.git\n"
            " ! [rejected]        pipeline/ummanu-633 -> pipeline/ummanu-633 (stale info)\n"
            "error: failed to push some refs to 'https://github.com/example-org/sample.git'"
        )
        silence = (
            "fatal: unable to access 'https://github.com/example-org/sample.git/': "
            "Could not resolve host: github.com"
        )
        self.assertTrue(backend_answered(refused, push))
        self.assertFalse(backend_answered(silence, push))

    # --- secretary-1439: the PR carries the task, not a fixed stub ---

    def _described_task(self, *, report: bool = True) -> dict:
        """A card the way the gate sees it after a done report: title, statement, and the worker's
        own account of the round in a `report:done` comment."""
        task = dict(self._task())
        task["title"] = "МР открывается с фиксированной заглушкой вместо описания задачи"
        task["description"] = "Пул-реквест должен нести описание задачи, а не литерал.\n\nSecond line."
        comments = [
            {"marker": "dispatcher", "body": "[dispatcher]\nmoved to validate"},
        ]
        if report:
            comments.append(
                {
                    "marker": "report:done",
                    "body": "[report:done]\nПереписал `_ensure_pr`: тело собирается из карточки.\n"
                    "Тесты: pytest tests/test_dispatcher.py.",
                }
            )
        task["comments"] = comments
        return task

    def _pr_argument(self, call: list, flag: str) -> str:
        return call[call.index(flag) + 1]

    def test_pr_title_names_the_card_and_the_ref_once(self) -> None:
        """The old title was `<ref>: pipeline/<ref>` — the reference twice and the card never."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=False,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            host.gate_check(self._described_task(), self._record(ws))
        title = self._pr_argument(self._pr_calls(host, "create")[0], "--title")
        self.assertEqual(
            title, "ummanu-633: МР открывается с фиксированной заглушкой вместо описания задачи"
        )
        self.assertNotIn("pipeline/", title)
        self.assertEqual(title.count("ummanu-633"), 1)

    def test_pr_body_is_built_from_card_and_worker_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=False,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            task = self._described_task()
            task["comments"][-1]["body"] = (
                "[report:done]\nПереписал `_ensure_pr` по issue:abc123, лог в /home/dev/run.log.\n\n"
                "## Checks\n\nunit green"
            )
            host.gate_check(task, self._record(ws))
            head = git(ws, "rev-parse", "HEAD")
        body = self._pr_argument(self._pr_calls(host, "create")[0], "--body")
        self.assertEqual(
            body,
            "## What\n\nПереписал `_ensure_pr` по (internal ref), лог в <path>\n\n"
            "## Why\n\nПул-реквест должен нести описание задачи, а не литерал.\n\n"
            f"## How verified\n\nCI runs every check of the `pull_request` workflow on `{head[:12]}`; "
            "the merge waits for them to pass.\n\nCard: `ummanu-633`",
        )

    def test_pr_body_omits_sources_that_do_not_exist_yet(self) -> None:
        """The gate also runs before any report exists, and a bare card is not a gate failure."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=False,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            result = host.gate_check(self._described_task(report=False), self._record(ws))
            bare = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=False,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            bare_result = bare.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "green")
        body = self._pr_argument(self._pr_calls(host, "create")[0], "--body")
        self.assertIn("## What\n\nМР открывается с фиксированной заглушкой вместо описания задачи\n", body)
        self.assertEqual(bare_result.status, "green", "a card with no title or statement still gates")
        bare_body = self._pr_argument(self._pr_calls(bare, "create")[0], "--body")
        self.assertIn("## What\n\nummanu-633\n\n## Why\n\n(the card carries no statement)\n", bare_body)
        self.assertEqual(self._pr_argument(self._pr_calls(bare, "create")[0], "--title"), "ummanu-633")

    def test_the_pr_the_gate_opens_is_recorded_as_its_own(self) -> None:
        """Authorship is established when the gate writes, not when it reads. The record names the
        pull request, digests what GitHub hands back as `digest` — that is what ownership is later
        decided against, byte for byte, so no assumption about the round trip is needed — and
        digests what was sent as `sent`, which is what a later tick compares a fresh rendering to."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=False,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            record = self._record(ws)
            host.gate_check(self._described_task(), record)
        create = self._pr_calls(host, "create")[0]
        sent_title = self._pr_argument(create, "--title")
        sent_body = self._pr_argument(create, "--body")
        self.assertEqual(
            record.gate_pr_authorship,
            {
                "number": 42,
                "digest": _pr_digest(host.pr_title, host.pr_body),
                "sent": _pr_digest(sent_title, sent_body),
            },
        )
        self.assertNotIn("ummanu-gate", host.pr_body, "nothing in the body claims to identify the gate")

    def test_the_authorship_record_is_flushed_where_the_tick_lends_its_state(self) -> None:
        """The record is durable state and the gate does not own the file it lives in, so it is
        written through the same flush a head-run transition uses: a dispatcher that dies later in
        the tick still knows which pull request is its own. One that dies before the flush does
        not, and then leaves the pull request alone — the direction ambiguity has to fall."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=False,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            record = self._record(ws)
            head = git(ws, "rev-parse", "HEAD")
            flushed: list[dict] = []

            def snapshot() -> None:
                flushed.append(
                    {
                        "published": dict(record.gate_published_ref),
                        "authorship": dict(record.gate_pr_authorship),
                    }
                )

            with host.committing(snapshot):
                host.gate_check(self._described_task(), record)
        # secretary-1540 added a second durable write on the same flush: the published object id,
        # which the next publication is leased against. It lands before the pull request exists,
        # because it is what the push it records already did.
        self.assertEqual(flushed[0]["published"], {"branch": "pipeline/ummanu-633", "sha": head})
        self.assertEqual(flushed[0]["authorship"], {})
        self.assertEqual(flushed[-1]["authorship"], dict(record.gate_pr_authorship))
        self.assertEqual(flushed[-1]["authorship"]["number"], 42)

    def test_an_open_pr_the_gate_wrote_is_updated_with_the_better_description(self) -> None:
        """The stub used to be permanent: `_ensure_pr` returned on the first open PR and nothing
        ever called `gh pr edit`, so the description built before the worker reported was final.

        The gate opens the PR before the worker has reported; the report arrives, and the tick
        after it carries the better text over — because the gate's own record says that PR is
        still holding exactly what the gate last wrote there."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=False,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            record = self._record(ws)
            host.gate_check(self._described_task(report=False), record)
            self.assertNotIn("Переписал `_ensure_pr`", host.pr_body)
            first = dict(record.gate_pr_authorship)
            result = host.gate_check(self._described_task(), record)
        self.assertEqual(result.status, "green")
        edits = self._pr_calls(host, "edit")
        self.assertEqual(len(edits), 1)
        self.assertIn(f"title={host.pr_title}", edits[0])
        self.assertIn("Переписал `_ensure_pr`", host.pr_body)
        self.assertEqual(len(self._pr_calls(host, "create")), 1, "an open PR is edited, not reopened")
        self.assertEqual(
            record.gate_pr_authorship,
            {
                "number": 42,
                "digest": _pr_digest(host.pr_title, host.pr_body),
                "sent": _pr_digest(host.pr_title, host.pr_body),
            },
            "the record follows the write it describes",
        )
        self.assertNotEqual(record.gate_pr_authorship, first)

    def test_a_second_done_report_on_a_new_sha_rewrites_what_and_how_verified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=False,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            record = self._record(ws)
            task = self._described_task()
            task["comments"] = [{"marker": "report:done", "body": "[report:done]\nFirst report."}]
            host.gate_check(task, record)
            first = git(ws, "rev-parse", "HEAD")
            self._commit_with(ws, "rework.txt", "Rework\n")
            task["comments"].append({"marker": "report:done", "body": "[report:done]\nAccepted report."})
            result = host.gate_check(task, record)
            merged = git(ws, "rev-parse", "HEAD")
        self.assertEqual((result.status, result.pr_text_failure), ("green", ""))
        self.assertIn("## What\n\nAccepted report.\n", host.pr_body)
        self.assertNotIn("First report.", host.pr_body)
        self.assertIn(f"on `{merged[:12]}`", host.pr_body)
        self.assertNotIn(first[:12], host.pr_body)

    def test_a_repeat_tick_on_the_same_data_makes_no_edit_call(self) -> None:
        """Idempotence: the body is a pure function of the card, so an unchanged card reaches the
        comparison against the record and stops there."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            record = self._record(ws, wrote=host)
            task = self._described_task()
            host.gate_check(task, record)
            self.assertEqual(len(self._pr_calls(host, "edit")), 1, "the first tick writes it")
            host.gate_check(task, record)
            self.assertEqual(len(self._pr_calls(host, "edit")), 1, "the second tick must not")
            # Whatever GitHub does to the text on the way in, the record was taken over what it
            # handed back, so the next read reproduces it and the repeat tick is still a no-op —
            # no guess about line endings is involved. Text that changes *after* that read-back is
            # a different matter and is covered by the ownership tests: it is indistinguishable
            # from a person's edit, and is treated as one.
            host.pr_body = host.pr_body.replace("\n", "\r\n")
            host.gate_check(task, record)
            self.assertEqual(len(self._pr_calls(host, "edit")), 1, "and it is still not re-sent")

    def test_a_markdown_hard_break_added_by_a_reader_is_not_overwritten(self) -> None:
        """This was BLOCKER-markdown-trailing-space-overwrite, and it is the third time the same
        mistake was made in a different disguise.

        An earlier form canonicalised the text before digesting it — line endings normalised,
        trailing whitespace stripped — so that the gate would still recognise its own writing after
        a round trip through GitHub. But two trailing spaces are a Markdown hard line break: a
        reviewer who adds one changes what every reader sees, and the digest, having stripped it,
        said nothing had changed. The gate then replaced their edit.

        The repair is not a better guess about what GitHub normalises. It is to stop guessing: the
        record is taken over what GitHub hands back after the write, so ownership compares byte for
        byte and any difference at all — hard break, invisible whitespace, a whole rewrite — means
        somebody else has been here."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            record = self._record(ws, wrote=host)
            host.gate_check(self._described_task(report=False), record)
            self.assertEqual(len(self._pr_calls(host, "edit")), 1, "the gate wrote it")
            # A reviewer adds a hard break to an interior line and changes nothing else.
            lines = host.pr_body.split("\n")
            interior = next(i for i, line in enumerate(lines) if line.strip())
            lines[interior] = lines[interior] + "  "
            host.pr_body = "\n".join(lines)
            edited = host.pr_body
            result = host.gate_check(self._described_task(), record)
        self.assertEqual(result.status, "green", "a description is never a reason to fail a card")
        self.assertEqual(len(self._pr_calls(host, "edit")), 1, "the reviewer's line break survives")
        self.assertEqual(host.pr_body, edited)

    def test_a_hand_written_pr_body_is_never_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                pr_title="A title a person chose",
                pr_body="I opened this by hand and wrote why it matters.",
            )
            result = host.gate_check(self._described_task(), self._record(ws))
        self.assertEqual(result.status, "green")
        self.assertEqual(self._pr_calls(host, "edit"), [])
        self.assertEqual(host.pr_body, "I opened this by hand and wrote why it matters.")
        self.assertEqual(host.pr_title, "A title a person chose")

    def test_a_manual_pr_with_no_body_at_all_is_left_alone(self) -> None:
        """A body is optional on GitHub, so a person may open a PR with a human title and nothing
        else — and a whitespace or CRLF-only body is the same thing typed differently.

        This was BLOCKER-empty-manual-pr-overwrite: an empty body canonicalises to empty, and the
        text-derived ownership test read "no text" as "no evidence against me" and replaced both
        the title and the description. Emptiness is not evidence of authorship; nothing in a body
        is. There is no record for this PR, so it is not the gate's, and that is the ordinary rule
        rather than a case carved out for it."""
        for body in ("", "   ", "\r\n \r\n\t\r\n", "\n\n"):
            with self.subTest(body=repr(body)):
                with tempfile.TemporaryDirectory() as tmp:
                    ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
                    host = GithubGateHost(
                        Path(tmp),
                        self._github_adapter(),
                        pr_open=True,
                        check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                        pr_title="WIP — waiting for rollout",
                        pr_body=body,
                    )
                    result = host.gate_check(self._described_task(), self._record(ws))
                self.assertEqual(result.status, "green")
                self.assertEqual(self._pr_calls(host, "edit"), [])
                self.assertEqual(host.pr_title, "WIP — waiting for rollout")
                self.assertEqual(host.pr_body, body, "an empty description is a deliberate one")

    def test_a_pr_the_gate_has_no_record_of_is_left_alone(self) -> None:
        """No record, no ownership — whatever the body says. The legacy stub every pre-1439 gate
        wrote is included on purpose: recognising it would be authorship read out of the text
        again, and the cost of not recognising it is a stale description on a PR that predates
        this change, never someone's words."""
        stub = (
            "Automatic PR for worker branch `pipeline/ummanu-633` of task ummanu-633. "
            "Opened by the CI gate so that the pull_request CI runs."
        )
        for body in (stub, stub + "\n\nReviewer: merge this before the 1402 rollback."):
            with self.subTest(body=body[-30:]):
                with tempfile.TemporaryDirectory() as tmp:
                    ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
                    host = GithubGateHost(
                        Path(tmp),
                        self._github_adapter(),
                        pr_open=True,
                        check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                        pr_body=body,
                    )
                    result = host.gate_check(self._described_task(), self._record(ws))
                self.assertEqual(result.status, "green")
                self.assertEqual(self._pr_calls(host, "edit"), [])
                self.assertEqual(host.pr_body, body)

    def test_a_pull_request_opened_before_this_change_keeps_its_stub_by_decision(self) -> None:
        """The upgrade case, asserted as the intended behaviour it is (secretary-1439 round 4).

        An in-flight card whose pre-1439 gate already opened the automatic PR carries a record
        deserialised from a state file written before `gate_pr_authorship` existed, so the field
        loads empty and the pull request can never become the gate's. The owner decided this is
        where it ends: such a pull request keeps its stub and is edited by hand if anyone cares —
        no migration, no recognition of the stub text, no operator override, because every one of
        those would infer authorship from something other than the gate's own accepted write, and
        an old stub costs a reader some context while a wrong overwrite costs a person their words.

        So the gate reads it only to look for AI attribution, finds none, and edits nothing.
        """
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            stub_title = "ummanu-633: pipeline/ummanu-633"
            stub_body = (
                "Automatic PR for worker branch `pipeline/ummanu-633` of task ummanu-633. "
                "Opened by the CI gate so that the pull_request CI runs."
            )
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                pr_title=stub_title,
                pr_body=stub_body,
            )
            # Exactly what a record saved by the previous release loads as: no authorship key.
            record = DispatcherRecord.from_json({"workspace": str(ws), "state": "validating"})
            self.assertEqual(record.gate_pr_authorship, {})

            result = host.gate_check(self._described_task(), record)

        self.assertEqual(result.status, "green", "an unrefreshed description never colours the gate")
        self.assertEqual(self._pr_calls(host, "edit"), [])
        self.assertEqual((host.pr_title, host.pr_body), (stub_title, stub_body))
        self.assertEqual(record.gate_pr_authorship, {}, "and it is not adopted on the way past")

    def test_ai_attribution_is_removed_from_a_pr_the_gate_did_not_open(self) -> None:
        body = (
            "Fixes the parser.\n\nTests: unit suite green.\n\n"
            "🤖 Generated with [Claude Code](https://claude.com/claude-code)\n\n"
            "Co-Authored-By: Claude <noreply@anthropic.com>\n"
            "Co-Authored-By: Ada Lovelace <ada@example.org>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                pr_title="A worker's own title",
                pr_body=body,
            )
            record = self._record(ws)
            result = host.gate_check(self._described_task(), record)
        self.assertEqual(result.status, "green")
        self.assertEqual(
            host.pr_body,
            "Fixes the parser.\n\nTests: unit suite green.\n\n\nCo-Authored-By: Ada Lovelace <ada@example.org>",
        )
        self.assertEqual(host.pr_title, "A worker's own title")
        self.assertEqual(record.gate_pr_authorship, {}, "the cleaned PR is not adopted")

    def test_a_person_s_pr_naming_a_tool_in_prose_is_left_alone(self) -> None:
        body = "Generated by the build script; see the Claude Code docs for the hook."
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                pr_body=body,
            )
            host.gate_check(self._described_task(), self._record(ws))
        self.assertEqual(self._pr_calls(host, "edit"), [])
        self.assertEqual(host.pr_body, body)

    def test_a_record_from_another_pull_request_owns_nothing_here(self) -> None:
        """The record is about one pull request. A PR whose number it does not name — the card's
        first PR was closed and a person opened another from the same branch — is not covered by
        it, even if the text somehow matched."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                pr_title="A title a person chose",
                pr_body="Their own description.",
            )
            record = self._record(ws, wrote=host, number=41)
            result = host.gate_check(self._described_task(), record)
        self.assertEqual(result.status, "green")
        self.assertEqual(self._pr_calls(host, "edit"), [])
        self.assertEqual(host.pr_body, "Their own description.")

    def test_an_edit_to_a_gate_written_body_makes_it_the_person_s(self) -> None:
        """The blocker of round 1, under the new rule: a reviewer adds a deployment caveat to a
        body the gate really did write. The record still names this PR, but it no longer describes
        what GitHub returns, so somebody changed it and it is theirs from now on — including on
        every later tick, because the record is left as it is and keeps failing to match."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                pr_title="ummanu-633: a card",
                pr_body="**Card:** `ummanu-633`",
            )
            record = self._record(ws, wrote=host)
            edited = host.pr_body + "\n\n> Deploy note: hold until the migration lands."
            host.pr_body = edited
            result = host.gate_check(self._described_task(), record)
            self.assertEqual(self._pr_calls(host, "edit"), [])
            host.gate_check(self._described_task(), record)
        self.assertEqual(result.status, "green")
        self.assertEqual(self._pr_calls(host, "edit"), [], "and it stays theirs on the next tick")
        self.assertEqual(host.pr_body, edited, "the reviewer's note is still there")

    def test_a_retitled_pr_is_left_alone(self) -> None:
        """The gate writes the title too, so a person who retitles a PR has written something the
        gate must not throw away: the recorded digest covers the title as well as the body."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                pr_title="old title",
                pr_body="old body",
            )
            record = self._record(ws, wrote=host)
            host.pr_title = "WIP — do not merge, see thread"
            result = host.gate_check(self._described_task(), record)
        self.assertEqual(result.status, "green")
        self.assertEqual(self._pr_calls(host, "edit"), [])
        self.assertEqual(host.pr_title, "WIP — do not merge, see thread")

    def test_a_backend_refusal_on_pr_edit_does_not_colour_the_gate(self) -> None:
        """The description is not a condition on the code: neither an answered refusal nor a call
        that never got through may bounce, retry or block a card whose CI is green. The record is
        left describing what GitHub still holds, so the next tick tries the same edit again."""
        for failure in ("gh: Validation Failed (HTTP 422)", self.GH_NO_ANSWER):
            with self.subTest(failure=failure[:30]):
                with tempfile.TemporaryDirectory() as tmp:
                    ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
                    host = GithubGateHost(
                        Path(tmp),
                        self._github_adapter(),
                        pr_open=True,
                        check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                        gh_errors={f"api {PR_PATCH_PATH}": failure},
                    )
                    record = self._record(ws, wrote=host)
                    before = dict(record.gate_pr_authorship)
                    result = host.gate_check(self._described_task(), record)
                    self.assertEqual(len(self._pr_calls(host, "edit")), 1, "it was attempted once")
                    host.gate_check(self._described_task(), record)
                self.assertEqual(result.status, "green")
                self.assertIn("PR #42", result.pr_text_failure)
                self.assertIn(failure.splitlines()[0], result.pr_text_failure)
                self.assertEqual(len(self._pr_calls(host, "edit")), 2, "and again on the next tick")
                self.assertEqual(record.gate_pr_authorship, before, "a refused write is not a write")

    def test_an_unreadable_pr_view_leaves_the_pr_alone(self) -> None:
        for failure in ("gh: Not Found (HTTP 404)", self.GH_NO_ANSWER):
            with self.subTest(failure=failure[:30]):
                with tempfile.TemporaryDirectory() as tmp:
                    ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
                    host = GithubGateHost(
                        Path(tmp),
                        self._github_adapter(),
                        pr_open=True,
                        check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                        gh_errors={"pr view": failure},
                    )
                    result = host.gate_check(self._described_task(), self._record(ws, wrote=host))
                self.assertEqual(result.status, "green")
                self.assertEqual(self._pr_calls(host, "edit"), [])

    def test_a_create_whose_number_the_backend_will_not_name_records_nothing(self) -> None:
        """The pull request is open and the CI it exists for will run, so the gate is green — but
        without a number there is nothing to record, and an unrecorded PR is never edited. The
        ambiguity costs a description, which is the side it must always fall on."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=False,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            record = self._record(ws)
            host._pr_list_after_create_fails = self.GH_NO_ANSWER
            result = host.gate_check(self._described_task(), record)
        self.assertEqual(result.status, "green")
        self.assertEqual(len(self._pr_calls(host, "create")), 1)
        self.assertEqual(record.gate_pr_authorship, {})

    def test_a_long_card_and_report_are_bounded_in_the_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            task = self._described_task()
            # Ordinary prose, not one long token: `scrub_host_output` redacts a 40-character run
            # of blob-shaped characters, so a `"x" * N` filler would test the redactor instead.
            task["description"] = "a line of the statement\n" * (PR_BODY_SECTION_CHARS // 10)
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=False,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            host.gate_check(task, self._record(ws))
        body = self._pr_argument(self._pr_calls(host, "create")[0], "--body")
        self.assertIn("truncated", body)
        self.assertLess(len(body), 3 * PR_BODY_SECTION_CHARS)
        self.assertIn("Переписал `_ensure_pr`", body, "a long statement must not eat the report")

    def test_github_gate_red_on_failed_pr_ci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "FAILURE", "name": "tests"}],
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "red")
        self.assertIn("tests", result.summary)

    # --- secretary-1164: only a call to the backend can report that no answer came back ---
    #
    # Everything below was captured from the binaries this gate runs, on this machine
    # (gh version 2.45.0, git version 2.43.0). Nothing here is invented prose.
    #
    # Answers — the shapes that say the backend replied:
    #   $ gh api repos/vladmesh/<absent>/commits/abc/check-runs --jq .check_runs
    #     gh: Not Found (HTTP 404)
    #   $ gh run view 1 -R vladmesh/ummanu --log-failed
    #     failed to get run: HTTP 404: Not Found (https://api.github.com/repos/.../runs/1?...)
    #   $ gh repo view --json nameWithOwner -q .nameWithOwner   (origin = an absent repository)
    #     GraphQL: Could not resolve to a Repository with the name 'vladmesh/...'. (repository)
    #   $ gh pr list --head foo --state open --json number,baseRefName        (same origin)
    #     GraphQL: Could not resolve to a Repository with the name 'vladmesh/...'. (repository)
    #   $ git push origin main:main            (the remote moved on)
    #     To ../bare.git
    #      ! [rejected]        main -> main (fetch first)
    #     error: failed to push some refs to '../bare.git'
    #   $ git push origin main:main --force    (a pre-receive hook refused it)
    #     remote: policy: branch is protected
    #      ! [remote rejected] main -> main (pre-receive hook declined)
    #
    # Silence — the tool never got an answer:
    #   $ gh api repos/x/y --jq .check_runs --hostname nonexistent.invalid
    #     error connecting to nonexistent.invalid
    #     check your internet connection or https://githubstatus.com
    #   $ git ls-remote https://nonexistent.invalid/x/y
    #     fatal: unable to access '...': Could not resolve host: nonexistent.invalid
    #   $ git ls-remote http://127.0.0.1:1/x/y
    #     fatal: unable to access '...': Failed to connect to 127.0.0.1 port 1 after 0 ms:
    #     Couldn't connect to server
    #   $ git ls-remote https://httpbin.org/status/502
    #     fatal: unable to access '...': The requested URL returned error: 503
    # and the three connection-drop texts the observer reproduced on the branch tree, which the
    # phrase list of round 3 read as answers (GNUTLS_DROP, HTTP2_DROP, GO_EOF below).
    GH_NO_ANSWER = (
        "error connecting to nonexistent.invalid\ncheck your internet connection or https://githubstatus.com"
    )
    # A connection dropped mid-transfer: git's HTTPS transport here is libcurl-gnutls, and this is
    # what it prints when the TLS connection dies after the handshake.
    GNUTLS_DROP = (
        "fatal: unable to access 'https://github.com/vladmesh/ummanu/': GnuTLS recv error "
        "(-110): The TLS connection was non-properly terminated."
    )
    # The same drop over HTTP/2, which is what GitHub negotiates.
    HTTP2_DROP = "error: RPC failed; curl 92 HTTP/2 stream 5 was not closed cleanly: INTERNAL_ERROR (err 2)"
    # Go rendering a bare io.EOF as a url.Error, which is how gh surfaces a dropped round trip.
    GO_EOF = 'Get "https://api.github.com/repos/vladmesh/ummanu/commits/d9b1ca7/check-runs": EOF'
    # The wording from the incident this card came from (sprint:1200 / secretary-1161).
    GH_TLS_TIMEOUT = (
        'Get "https://api.github.com/repos/vladmesh/ummanu/commits/d9b1ca7/check-runs": '
        "net/http: TLS handshake timeout"
    )

    GH_BACKEND_LABELS: ClassVar = {
        "gate repo view",
        "gate pr list",
        "gate pr create",
        "gate pr view",
        "gate pr base",
        "gate pr edit",
        "gate pr close",
        "gate pr reopen",
        "gate pr retarget",
        "gate gh api",
        "gate failed log",
    }

    def _spy_backend_calls(self):
        """Record the label of every question that goes through the single backend call point."""
        from ummanu.dispatch import github_ci as gate_module

        seen: list[str] = []
        real = gate_module.backend_call

        def spy(host, args, label, *, cwd=None, project="", extra_env=None):
            seen.append(label)
            return real(host, args, label, cwd=cwd, project=project, extra_env=extra_env)

        return seen, mock.patch.object(gate_module, "backend_call", spy)

    def test_every_backend_question_goes_through_the_single_call_point(self) -> None:
        """The inventory, asserted rather than counted by hand: on a full github gate run every
        remote question — and every `gh` invocation there is — passes through `_backend_call`."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=False,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            seen, patched = self._spy_backend_calls()
            with patched:
                result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "green")
        self.assertEqual(
            seen,
            [
                "gate base fetch",  # git fetch origin main
                "gate remote branch sha",  # git ls-remote origin <branch> (seeds the push lease)
                "gate publish branch",  # git push --force-with-lease origin <branch>
                "gate pr list",  # gh pr list (is a PR already open?)
                "gate pr create",  # gh pr create
                "gate pr list",  # gh pr list (which number did it get, to record it?)
                "gate pr view",  # gh pr view (what did GitHub store? that is what is digested)
                "gate repo view",  # gh repo view --json nameWithOwner
                "gate gh api",  # gh api .../actions/runs?head_sha=
                "gate gh api",  # gh api .../check-runs
                "gate gh api",  # gh api .../status
            ],
        )
        self.assertEqual(
            len([label for label in seen if label in self.GH_BACKEND_LABELS]),
            len(host.gh),
            "every gh invocation of the gate must be one of these calls",
        )

    def test_a_red_run_adds_only_the_failed_log_backend_call(self) -> None:
        run_log = "tests\tRun tests\t##[error]assert False"
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[
                    {
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "name": "tests",
                        "details_url": "https://github.com/example-org/sample/actions/runs/7",
                    }
                ],
                run_log=run_log,
            )
            seen, patched = self._spy_backend_calls()
            with patched:
                result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "red")
        self.assertEqual(seen[-1], "gate failed log")
        self.assertEqual(len([label for label in seen if label in self.GH_BACKEND_LABELS]), len(host.gh))

    def test_the_local_gate_asks_the_backend_only_for_the_base(self) -> None:
        """A path that talks to nothing cannot report that nothing answered: the local gate's own
        command never goes through the backend call point."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "true"}})
            seen, patched = self._spy_backend_calls()
            with patched:
                result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "green")
        self.assertEqual(seen, ["gate base fetch"])

    def test_an_unreachable_failed_log_does_not_undo_a_red_verdict(self) -> None:
        """The one backend call whose silence is deliberately not a transport failure: the red
        answer already arrived, and retrying the card over a missing log excerpt would send genuinely
        failing CI back around the loop."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[
                    {
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "name": "tests",
                        "details_url": "https://github.com/example-org/sample/actions/runs/7",
                    }
                ],
                gh_errors={"run view": self.GH_NO_ANSWER},
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "red")
        self.assertIn("tests", result.summary)
        self.assertIn("log", result.log.lower())

    def test_gh_dns_failure_in_its_real_wording_is_no_answer(self) -> None:
        """The wording gh actually prints when it cannot reach the host — its `api` command
        special-cases DNS errors instead of surfacing the Go text, which is why a classifier
        written against invented `dial tcp` prose passed while this path stayed broken."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[],
                api_error=self.GH_NO_ANSWER,
            )
            with self.assertRaises(GateTransportError) as caught:
                host.gate_check(self._task(), self._record(ws))
        self.assertIn("error connecting to", str(caught.exception))

    def test_gh_tls_timeout_from_the_incident_is_no_answer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[],
                api_error=self.GH_TLS_TIMEOUT,
            )
            with self.assertRaises(GateTransportError) as caught:
                host.gate_check(self._task(), self._record(ws))
        self.assertIn("TLS handshake timeout", str(caught.exception))

    def test_a_dropped_connection_on_the_base_fetch_is_no_answer(self) -> None:
        """`git fetch origin <base>` is the first backend call of every gate run, on both ci modes
        and from all three dispatcher paths. A connection dropped mid-transfer used to reach the
        card as `validation gate failed:` on the first tick — the very shape this card removes."""

        class DroppedFetch(GateHost):
            def __init__(self, root, adapter, text):
                super().__init__(root, adapter)
                self.text = text

            def run_capture(self, args, label, *, cwd=None, extra_env=None):  # type: ignore[override]
                if args[:1] == ["git"] and "fetch" in args:
                    return subprocess.CompletedProcess(args, 128, "", self.text)
                return super().run_capture(args, label, cwd=cwd, extra_env=extra_env)

        for text in (self.GNUTLS_DROP, self.HTTP2_DROP):
            with self.subTest(text=text[:40]):
                with tempfile.TemporaryDirectory() as tmp:
                    ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
                    host = DroppedFetch(Path(tmp), {"validation": {"ci": "local", "command": "true"}}, text)
                    with self.assertRaises(GateTransportError) as caught:
                        host.gate_check(self._task(), self._record(ws))
                self.assertIn("gate base fetch", str(caught.exception))

    def test_a_dropped_round_trip_from_gh_is_no_answer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[],
                api_error=self.GO_EOF,
            )
            with self.assertRaises(GateTransportError) as caught:
                host.gate_check(self._task(), self._record(ws))
        self.assertIn("EOF", str(caught.exception))

    def test_an_answered_refusal_from_the_remote_still_blocks(self) -> None:
        """The push report exists only because the remote answered, so a rejected ref stays a
        determinate gate failure and does not enter the retry budget."""

        class RejectedPush(GithubGateHost):
            def _run(self, args, label, *, cwd=None):  # type: ignore[override]
                return super()._run(args, label, cwd=cwd)

            def run_capture(self, args, label, *, cwd=None, extra_env=None):  # type: ignore[override]
                if args[:1] == ["git"] and "push" in args:
                    return subprocess.CompletedProcess(
                        args,
                        1,
                        "",
                        "To https://github.com/example-org/sample.git\n"
                        " ! [remote rejected] pipeline/ummanu-633 -> pipeline/ummanu-633 "
                        "(protected branch hook declined)\n"
                        "error: failed to push some refs",
                    )
                return super().run_capture(args, label, cwd=cwd, extra_env=extra_env)

        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = RejectedPush(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[],
            )
            with self.assertRaises(HostError) as caught:
                host.gate_check(self._task(), self._record(ws))
        self.assertNotIsInstance(caught.exception, GateTransportError)
        self.assertIn("remote rejected", str(caught.exception))

    def test_gh_backend_5xx_is_no_answer(self) -> None:
        """A 5xx is the backend failing to serve an answer, which criterion 1 names explicitly."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[],
                api_error="gh: Server Error (HTTP 502)",
            )
            with self.assertRaises(GateTransportError):
                host.gate_check(self._task(), self._record(ws))

    def test_gh_answered_404_stays_a_host_failure(self) -> None:
        """An answer that arrived and says the repository is wrong is not a transport failure:
        retrying it forever would hide a real misconfiguration."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[],
                api_error="gh: Not Found (HTTP 404)",
            )
            with self.assertRaises(HostError) as caught:
                host.gate_check(self._task(), self._record(ws))
        self.assertNotIsInstance(caught.exception, GateTransportError)

    def test_repo_view_carries_the_tool_text_into_the_transport_failure(self) -> None:
        """`gh repo view` used to raise a fixed sentence and drop the tool's stderr, leaving the
        classification nothing to read on a call made on every github gate run."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[],
                gh_errors={"repo view": self.GH_NO_ANSWER},
            )
            with self.assertRaises(GateTransportError) as caught:
                host.gate_check(self._task(), self._record(ws))
        self.assertIn("error connecting to", str(caught.exception))

    def test_repo_view_answered_error_stays_a_host_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[],
                gh_errors={"repo view": "gh: Could not resolve to a Repository. (HTTP 404)"},
            )
            with self.assertRaises(HostError) as caught:
                host.gate_check(self._task(), self._record(ws))
        self.assertNotIsInstance(caught.exception, GateTransportError)
        self.assertIn("HTTP 404", str(caught.exception), "the tool's own words must survive")

    def test_pr_list_without_an_answer_never_opens_a_second_pr(self) -> None:
        """ "No PR is open" is a positive fact about the backend's state, so a `gh pr list` that
        never got through must not be read as one — it used to drive a duplicate `gh pr create`."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[],
                gh_errors={"pr list": self.GH_NO_ANSWER},
            )
            with self.assertRaises(GateTransportError):
                host.gate_check(self._task(), self._record(ws))
        self.assertEqual(self._pr_calls(host, "create"), [], "an unanswered probe must not create")

    def test_pr_create_without_an_answer_is_a_transport_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=False,
                check_runs=[],
                gh_errors={"pr create": self.GH_NO_ANSWER},
            )
            with self.assertRaises(GateTransportError):
                host.gate_check(self._task(), self._record(ws))

    def test_pr_create_answered_refusal_still_blocks(self) -> None:
        """gh answering "I will not open that" is a determinate gate failure, as before."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=False,
                check_runs=[],
                gh_errors={
                    "pr create": "pull request create failed: GraphQL: No commits between "
                    "main and pipeline/ummanu-633 (createPullRequest)"
                },
            )
            with self.assertRaises(HostError) as caught:
                host.gate_check(self._task(), self._record(ws))
        self.assertNotIsInstance(caught.exception, GateTransportError)

    def test_base_fetch_without_an_answer_is_a_transport_failure(self) -> None:
        """The first backend call of every gate run, made by real `git` against a port nothing
        listens on: `fatal: unable to access ...: Couldn't connect to server`."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            git(ws, "remote", "set-url", "origin", "http://127.0.0.1:1/x/y")
            host = GateHost(Path(tmp), {"validation": {"ci": "local", "command": "true"}})
            with self.assertRaises(GateTransportError) as caught:
                host.gate_check(self._task(), self._record(ws))
        self.assertIn("gate base fetch", str(caught.exception))

    def test_base_fetch_missing_remote_ref_is_a_determinate_git_refusal(self) -> None:
        """A remote that says a requested base ref is absent answered `git fetch`; it is not
        transport silence and must reach the dispatcher as a one-tick blocking failure."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            # The project declares this branch an integration target, so the base survives the
            # card's own admission and the fetch is what refuses it — which is this test's subject.
            host = GateHost(
                Path(tmp),
                {"validation": {"ci": "local", "command": "true"}},
                integration_bases=["removed-base"],
            )
            task = self._task()
            task["workspace"] = {"base_branch": "removed-base"}

            with self.assertRaises(HostError) as caught:
                host.gate_check(task, self._record(ws))

        self.assertNotIsInstance(caught.exception, GateTransportError)
        self.assertIn("git fetch", str(caught.exception))
        self.assertIn("fatal: couldn't find remote ref removed-base", str(caught.exception))

    def test_local_gate_timeout_is_never_a_transport_failure(self) -> None:
        """A local validation command that hung is a determinate answer about the branch: no
        backend was asked, so the local gate cannot reach the transport class at all, and the
        card blocks at once with the accurate reason instead of re-running the hung suite."""

        class HangingLocalGate(GateHost):
            def run_capture(self, args, label, *, cwd=None, extra_env=None, timeout=None):  # type: ignore[override]
                if args[:2] == ["bash", "-lc"]:
                    raise HostError(
                        "local gate failed: Command '['bash', '-lc', 'python3 -m unittest']' "
                        "timed out after 900 seconds"
                    )
                return super().run_capture(args, label, cwd=cwd, extra_env=extra_env)

        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = HangingLocalGate(
                Path(tmp), {"validation": {"ci": "local", "command": "python3 -m unittest"}}
            )
            with self.assertRaises(HostError) as caught:
                host.gate_check(self._task(), self._record(ws))
        self.assertNotIsInstance(caught.exception, GateTransportError)
        self.assertIn("timed out after 900 seconds", str(caught.exception))

    def test_backend_call_reads_the_answer_out_of_what_the_tool_printed(self) -> None:
        """The single decision point, over captured real-tool output (see the block above)."""

        class Stub:
            def __init__(self, code: int, err: str) -> None:
                self.code, self.err = code, err

            def run_capture(self, args, label, *, cwd=None):
                return subprocess.CompletedProcess(args, self.code, "", self.err)

        no_answer = (
            self.GH_NO_ANSWER,
            self.GH_TLS_TIMEOUT,
            # The three the phrase list of round 3 called answers, verbatim.
            self.GNUTLS_DROP,
            self.HTTP2_DROP,
            self.GO_EOF,
            "gh: Server Error (HTTP 502)",
            "gh: Service Unavailable (HTTP 503)",
            "gh: API rate limit exceeded for user ID 1. (HTTP 403)",
            "HTTP 403: You have exceeded a secondary rate limit. (https://api.github.com/graphql)",
            "gh: Too Many Requests (HTTP 429)",
            "GraphQL: API rate limit already exceeded for user ID 1.",
            "fatal: unable to access 'https://x/y/': Could not resolve host: nonexistent.invalid",
            (
                "fatal: unable to access 'http://127.0.0.1:1/x/y/': Failed to connect to 127.0.0.1 "
                "port 1 after 0 ms: Couldn't connect to server"
            ),
            "fatal: unable to access 'https://x/y/': The requested URL returned error: 503",
            "error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502",
            # Nothing at all, and a wording nobody has captured yet: the default is silence.
            "",
            "fatal: something no one has seen before",
        )
        for text in no_answer:
            with self.subTest(text=text or "(empty)"), self.assertRaises(GateTransportError):
                _backend_call(Stub(1, text), ["gh", "api", "x"], "gate gh api")
        answered = (
            "gh: Not Found (HTTP 404)",
            "gh: Must have admin rights to Repository. (HTTP 403)",
            "gh: Validation Failed (HTTP 422)",
            (
                "failed to get run: HTTP 404: Not Found "
                "(https://api.github.com/repos/x/y/actions/runs/1?exclude_pull_requests=true)"
            ),
            "GraphQL: Could not resolve to a Repository with the name 'x/y'. (repository)",
            "remote: policy: rate limit your pushes\n ! [remote rejected] main -> main (pre-receive hook declined)",
            "pull request create failed: GraphQL: A pull request already exists for x:y.",
            (
                "To ../bare.git\n ! [rejected]        main -> main (fetch first)\n"
                "error: failed to push some refs to '../bare.git'"
            ),
            (
                "remote: policy: branch is protected\nTo ../bare.git\n"
                " ! [remote rejected] main -> main (pre-receive hook declined)"
            ),
        )
        for text in answered:
            with self.subTest(text=text):
                completed = _backend_call(Stub(1, text), ["gh", "api", "x"], "gate gh api")
                self.assertEqual(completed.returncode, 1)
        self.assertEqual(_backend_call(Stub(0, ""), ["gh", "api", "x"], "gate gh api").returncode, 0)

    def test_only_git_fetch_reads_a_missing_remote_ref_as_an_answer(self) -> None:
        class Stub:
            def run_capture(self, args, label, *, cwd=None):
                return subprocess.CompletedProcess(
                    args, 128, "", "fatal: couldn't find remote ref removed-base"
                )

        completed = _backend_call(
            Stub(),
            ["git", "-C", "workspace", "fetch", "origin", "removed-base"],
            "gate base fetch",
        )

        self.assertEqual(completed.returncode, 128)
        with self.assertRaises(GateTransportError):
            _backend_call(Stub(), ["gh", "api", "x"], "gate gh api")

    def test_github_gate_red_fragment_skips_aggregate_job_echo(self) -> None:
        """secretary-766: `--log-failed` dumps every failed job, including one that only
        aggregates the others (`needs: [...]`) and echoes a generic summary after the real
        error. The fragment must come from the actually-failed job's own `##[error]` line,
        not a blind tail that lands on the aggregator's echo."""
        run_log = "tests\tRun pytest\tcollecting tests\ntests\tRun pytest\t##[error]AssertionError: expected 2, got 3\ntests\tRun pytest\t##[error]Process completed with exit code 1.\ngate\tSummarize\tone or more jobs failed\ngate\tSummarize\t##[error]Process completed with exit code 1."
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[
                    {
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "name": "tests",
                        "details_url": "https://github.com/example-org/sample/actions/runs/999",
                    }
                ],
                run_log=run_log,
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "red")
        self.assertIn('step "Run pytest"', result.summary)
        self.assertIn("AssertionError: expected 2, got 3", result.log)
        self.assertNotIn("one or more jobs failed", result.log)

    def test_github_gate_red_fragment_keeps_unmarked_error_ahead_of_the_runner_echo(self) -> None:
        """A red gate fragment keeps the unmarked exception line, not only the runner's error-marked echo.

        The runner marks only its generic completion line; the real cause above it carries no marker."""
        run_log = "tests\tRun script\tFileNotFoundError: absent\ntests\tRun script\t##[error]Process completed with exit code 1."
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[
                    {
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "name": "tests",
                        "details_url": "https://github.com/example-org/sample/actions/runs/999",
                    }
                ],
                run_log=run_log,
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "red")
        self.assertIn("FileNotFoundError: absent", result.log)

    def test_github_failed_log_fixture_corpus_classifies_the_enumerated_signatures(self) -> None:
        """Every accepted signature and its near miss use runner-shaped `--log-failed` fixtures.

        The fixture header records whether a sample is an actual capture or a documented runner/
        daemon form.  The gate still receives the unmodified tab-separated output, including the
        separate action-download and error entries that `_failed_log` joins into one fragment.
        """
        cases = (
            ("action-download-http-5xx.true.log", "infrastructure", "action-download-http-5xx"),
            ("action-download-http-5xx.false.log", "substantive", ""),
            ("image-registry-unavailable.true.log", "infrastructure", "image-registry-unavailable"),
            ("image-registry-unavailable.false.log", "substantive", ""),
            ("runner-unavailable.true.log", "infrastructure", "runner-unavailable"),
            ("runner-unavailable.false.log", "substantive", ""),
            ("buildx-registry-unavailable.true.log", "infrastructure", "buildx-registry-unavailable"),
            ("buildx-registry-unavailable.false.log", "substantive", ""),
        )
        for fixture, expected_class, expected_reason in cases:
            with self.subTest(fixture=fixture):
                run_log = (GITHUB_FAILED_LOG_FIXTURES / fixture).read_text(encoding="utf-8")
                with tempfile.TemporaryDirectory() as tmp:
                    ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
                    host = GithubGateHost(
                        Path(tmp),
                        self._github_adapter(),
                        pr_open=True,
                        check_runs=[
                            {
                                "status": "COMPLETED",
                                "conclusion": "FAILURE",
                                "name": "build",
                                "details_url": "https://github.com/example-org/sample/actions/runs/999",
                            }
                        ],
                        run_log=run_log,
                    )
                    result = host.gate_check(self._task(), self._record(ws))
                self.assertEqual(result.status, "red")
                self.assertEqual(result.failure_class, expected_class)
                self.assertEqual(result.failure_reason, expected_reason)

    def test_github_gate_reads_a_snake_case_actions_run_url(self) -> None:
        run_log = (GITHUB_FAILED_LOG_FIXTURES / "action-download-http-5xx.true.log").read_text(
            encoding="utf-8"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[
                    {
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "name": "build",
                        "target_url": "https://github.com/example-org/sample/actions/runs/999",
                    }
                ],
                run_log=run_log,
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.failed_run_id, "999")
        self.assertEqual(result.failure_reason, "action-download-http-5xx")

    def test_github_infrastructure_rerun_waits_for_its_new_attempt_then_reads_the_new_terminal_checks(
        self,
    ) -> None:
        """The gate, not a dispatcher fake default, proves a rerun can replace the old red."""
        run_log = (GITHUB_FAILED_LOG_FIXTURES / "action-download-http-5xx.true.log").read_text(
            encoding="utf-8"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = _build_gated_workspace(root, "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                root,
                self._github_adapter(),
                pr_open=True,
                check_runs=[
                    {
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "name": "tests",
                        "details_url": "https://github.com/example-org/sample/actions/runs/999",
                    }
                ],
                run_log=run_log,
            )
            record = self._record(ws)
            red = host.gate_check(self._task(), record)
            self.assertEqual(red.failure_class, "infrastructure")
            host.rerun_failed_ci(self._task(), record, red)
            self.assertEqual(host.rerun_requests, ["999"])

            record.gate_infrastructure_reruns_sha = git(ws, "rev-parse", "HEAD")
            record.gate_infrastructure_rerun_run_id = "999"
            record.gate_infrastructure_rerun_reason = red.failure_reason
            pending = host.gate_check(self._task(), record)
            self.assertEqual(pending.status, "pending")
            self.assertIn("rerun 999", pending.summary)

            host.rerun_status = {"status": "COMPLETED", "conclusion": "SUCCESS"}
            host._check_runs = [{"status": "COMPLETED", "conclusion": "SUCCESS", "name": "tests"}]
            green = host.gate_check(self._task(), record)

        self.assertEqual(green.status, "green")

    def test_github_gate_red_reports_unavailable_log_when_not_an_actions_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                # A legacy commit status has no Actions run URL at all.
                check_runs=[{"status": "COMPLETED", "conclusion": "FAILURE", "context": "external-ci"}],
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "red")
        self.assertIn("log unavailable", result.log)

    def test_github_gate_red_reports_unavailable_log_when_gh_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[
                    {
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "name": "tests",
                        "details_url": "https://github.com/example-org/sample/actions/runs/999",
                    }
                ],
                run_log_error=True,
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "red")
        self.assertIn("log unavailable", result.log)

    def test_github_gate_pending_while_pr_ci_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[{"status": "IN_PROGRESS"}],
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "pending")

    def _required_adapter(self, *names: str) -> dict:
        return {"validation": {"ci": "github", "required_checks": list(names)}}

    def test_github_gate_green_when_required_check_passes_next_to_a_failed_optional(self) -> None:
        """The declared set is the whole truth. An `optional-suite` failing on the
        same sha is not the project's gate and must not bounce the card."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._required_adapter("test"),
                pr_open=True,
                check_runs=[
                    {"status": "COMPLETED", "conclusion": "SUCCESS", "name": "test"},
                    {"status": "COMPLETED", "conclusion": "FAILURE", "name": "optional-suite"},
                ],
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "green")

    def test_github_gate_red_names_the_failed_required_check(self) -> None:
        run_log = "test\tRun unittest\t##[error]AssertionError: expected 2, got 3"
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._required_adapter("test"),
                pr_open=True,
                check_runs=[
                    {
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "name": "test",
                        "details_url": "https://github.com/example-org/sample/actions/runs/999",
                    },
                    {"status": "COMPLETED", "conclusion": "SUCCESS", "name": "optional-suite"},
                ],
                run_log=run_log,
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "red")
        self.assertIn("test", result.summary)
        self.assertIn("AssertionError: expected 2, got 3", result.log)

    def test_github_gate_pending_while_a_required_check_still_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._required_adapter("test"),
                pr_open=True,
                check_runs=[
                    {"status": "IN_PROGRESS", "name": "test"},
                    {"status": "COMPLETED", "conclusion": "FAILURE", "name": "optional-suite"},
                ],
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "pending")

    def test_github_gate_pending_while_a_required_check_is_missing(self) -> None:
        """A required name nothing posted for this sha is "CI did not start", not green: the
        pending watchdog escalates it if it never arrives."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._required_adapter("test", "lint"),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "SUCCESS", "name": "test"}],
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "pending")

    def test_github_gate_matches_a_required_legacy_status_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._required_adapter("external-ci"),
                pr_open=True,
                check_runs=[{"status": "COMPLETED", "conclusion": "FAILURE", "name": "optional-suite"}],
                statuses=[{"state": "success", "context": "external-ci"}],
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "green")

    def test_github_gate_without_a_required_list_still_judges_every_check(self) -> None:
        """Migration safety: an adapter that has not declared `required_checks` keeps the pre-841
        behaviour, where any failing check on the sha is red."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = _build_gated_workspace(Path(tmp), "main", "pipeline/ummanu-633")
            host = GithubGateHost(
                Path(tmp),
                self._github_adapter(),
                pr_open=True,
                check_runs=[
                    {"status": "COMPLETED", "conclusion": "SUCCESS", "name": "test"},
                    {"status": "COMPLETED", "conclusion": "FAILURE", "name": "optional-suite"},
                ],
            )
            result = host.gate_check(self._task(), self._record(ws))
        self.assertEqual(result.status, "red")
        self.assertIn("optional-suite", result.summary)

    def test_github_rollup_honours_the_required_set(self) -> None:
        from ummanu.dispatch.github_ci import check_rollup as _rollup

        items = [
            {"status": "COMPLETED", "conclusion": "SUCCESS", "name": "test"},
            {"status": "COMPLETED", "conclusion": "FAILURE", "name": "optional-suite"},
            {"status": "IN_PROGRESS", "name": "slow-optional"},
        ]
        self.assertEqual(_rollup(items, ["test"])[0], "SUCCESS")
        self.assertEqual(_rollup(items, ["test", "optional-suite"])[0], "FAILURE")
        self.assertEqual(_rollup(items, ["absent"])[0], "PENDING")
        self.assertEqual(_rollup([], ["test"])[0], "PENDING")
        # legacy status entries match on `context`
        self.assertEqual(
            _rollup([{"state": "failure", "context": "external-ci"}], ["external-ci"])[0], "FAILURE"
        )

    def test_github_rollup_classification(self) -> None:
        from ummanu.dispatch.github_ci import check_rollup as _rollup

        self.assertEqual(_rollup([])[0], "NONE")
        self.assertEqual(_rollup([{"status": "COMPLETED", "conclusion": "SUCCESS"}])[0], "SUCCESS")
        self.assertEqual(
            _rollup(
                [
                    {"status": "COMPLETED", "conclusion": "SUCCESS"},
                    {"status": "IN_PROGRESS"},
                ]
            )[0],
            "PENDING",
        )
        rollup, failed = _rollup(
            [
                {"status": "COMPLETED", "conclusion": "FAILURE", "name": "tests"},
            ]
        )
        self.assertEqual(rollup, "FAILURE")
        self.assertEqual(failed["name"], "tests")
        # a legacy commit status still counts
        self.assertEqual(_rollup([{"state": "success"}])[0], "SUCCESS")
        self.assertEqual(_rollup([{"state": "failure"}])[0], "FAILURE")
