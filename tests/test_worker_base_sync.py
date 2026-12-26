"""A relaunched worker starts on the current integration base, through `restart_worker` on real Git.

The origin, the clone, its linked worktree and the commits are throwaway local repositories; only the
head's backend is faked, so the fetch, the lag, the rebase and its abort run for real.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.dispatcher_fixtures import PromptAfterStartCatalog, RecordingReviewHost, clear_env as _clear_env
from tests.support.git import git
from ummanu.dispatch.host import CommandHostRuntime
from ummanu.dispatch.runtime_provenance import ProductionRuntime
from ummanu.dispatch.state import DispatcherRecord
from ummanu.dispatch.types import HostError, WorkerBaseSyncRefused

REF = "sample-17"


class GitWorkerHost(RecordingReviewHost):
    """The recording host with its Git calls running for real against the test's repositories."""

    _run = CommandHostRuntime._run
    _validate_resumable_workspace = CommandHostRuntime._validate_resumable_workspace
    _remote_git_checked = CommandHostRuntime._remote_git_checked


def _commit(repo: Path, name: str, text: str, message: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def _configure(repo: Path) -> None:
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "commit.gpgsign", "false")


class RestartWorkerBaseSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.origin = self.root / "origin"
        self.origin.mkdir()
        git(self.origin, "init", "-q", "-b", "main")
        _configure(self.origin)
        _commit(self.origin, "shared.txt", "one\ntwo\nthree\n", "base")
        self.workspace = self.root / "ws"
        repo = self.root / "project"
        git(self.root, "clone", "-q", str(self.origin), str(repo))
        _configure(repo)
        git(repo, "worktree", "add", "-q", "-b", f"pipeline/{REF}", str(self.workspace))
        _clear_env(self, "UMMANU_DISPATCHER_WORKER_COMMAND")
        os.environ["UMMANU_DISPATCHER_BODY_DIR"] = str(self.root / "bodies")
        os.environ["UMMANU_CODEX_SESSIONS"] = str(self.root / "sessions")
        os.environ["UMMANU_CLAUDE_PROJECTS"] = str(self.root / "claude-projects")
        self.addCleanup(os.environ.pop, "UMMANU_CODEX_SESSIONS", None)
        self.addCleanup(os.environ.pop, "UMMANU_CLAUDE_PROJECTS", None)
        self.host = GitWorkerHost(self.root, catalog=PromptAfterStartCatalog())
        self.enterContext(mock.patch.object(self.host.catalog, "binding", return_value={"repo": str(repo)}))
        self.host.audit = SimpleNamespace(events=lambda *_args, **_kwargs: [])
        self.host.production_runtime = ProductionRuntime.current(
            Path(__file__).resolve().parents[1], git_workspaces_root=self.root / "workspaces"
        )
        self.enterContext(mock.patch.object(self.host, "_prepare_workspace_environment"))
        self.task = {
            "ref": REF,
            "project": "ummanu",
            "type": "code",
            "description": "a card",
            "workspace": {"base_branch": "main"},
            "routing": {},
            "comments": [],
        }

    def record(self) -> DispatcherRecord:
        return DispatcherRecord(
            worker=f"{REF}-w",
            workspace=str(self.workspace),
            handle="term-worker",
            head="codex",
            review_head="codex-reviewer",
            attempt_id="attempt-1",
            comment_baseline=0,
            review_baseline=0,
            state="claimed",
            claimed_at=0.0,
        )

    def test_a_lagging_branch_is_rebased_onto_the_current_base_with_its_worker_commits(self) -> None:
        _commit(self.workspace, "worker.txt", "worker change\n", "worker one")
        _commit(self.workspace, "shared.txt", "one\ntwo\nthree\nworker\n", "worker two")
        _commit(self.origin, "upstream.txt", "landed\n", "upstream one")
        base = _commit(self.origin, "shared.txt", "upstream\none\ntwo\nthree\n", "upstream two")

        launched = self.host.restart_worker(self.task, self.record())

        self.assertEqual(launched.base_sync, {"behind": 2, "action": "rebased"})
        self.assertEqual(git(self.workspace, "branch", "--show-current"), f"pipeline/{REF}")
        self.assertEqual(git(self.workspace, "merge-base", "HEAD", "origin/main"), base)
        self.assertEqual(git(self.workspace, "log", "--format=%s", f"{base}..HEAD").splitlines(),
                         ["worker two", "worker one"])
        self.assertEqual((self.workspace / "shared.txt").read_text(), "upstream\none\ntwo\nthree\nworker\n")
        self.assertEqual((self.workspace / "worker.txt").read_text(), "worker change\n")
        self.assertEqual((self.workspace / "upstream.txt").read_text(), "landed\n")
        self.assertEqual(git(self.workspace, "status", "--porcelain", "--untracked-files=no"), "")
        self.assertEqual(len(self.host.backend.starts), 1)

    def test_an_interrupted_rebase_never_launches_a_partial_branch(self) -> None:
        _commit(self.workspace, "first.txt", "one", "first")
        tip = _commit(self.workspace, "second.txt", "two", "second")
        base = _commit(self.origin, "upstream.txt", "landed", "upstream")
        git(self.workspace, "fetch", "origin", "main")
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.workspace, "rebase", "--exec", "false", "origin/main")
        partial = git(self.workspace, "rev-parse", "HEAD")
        self.assertEqual(git(self.workspace, "rev-parse", "HEAD^"), base)
        self.assertEqual(git(self.workspace, "branch", "--show-current"), "")
        self.assertFalse((self.workspace / "second.txt").exists())

        with self.assertRaises(HostError) as refused:
            self.host.restart_worker(self.task, self.record())

        self.assertEqual(refused.exception.bring_up_cause, "workspace_contract")
        self.assertEqual(self.host.backend.starts, [])
        self.assertEqual(git(self.workspace, "rev-parse", "HEAD"), partial)
        self.assertIn("detached", str(refused.exception))

        # Checking out the branch by hand does not end the unfinished rebase.
        git(self.workspace, "checkout", f"pipeline/{REF}")
        with self.assertRaisesRegex(HostError, "rebase") as pending:
            self.host.restart_worker(self.task, self.record())
        self.assertEqual(pending.exception.bring_up_cause, "workspace_contract")
        self.assertEqual(self.host.backend.starts, [])
        git(self.workspace, "rebase", "--abort")
        self.assertEqual(git(self.workspace, "rev-parse", "HEAD"), tip)

    def test_a_conflicting_rebase_is_aborted_and_refuses_the_launch_with_its_paths(self) -> None:
        head = _commit(self.workspace, "shared.txt", "one\nworker\nthree\n", "worker edit")
        _commit(self.origin, "shared.txt", "one\nupstream\nthree\n", "upstream edit")

        with self.assertRaises(WorkerBaseSyncRefused) as caught:
            self.host.restart_worker(self.task, self.record())

        refusal = caught.exception
        self.assertEqual(
            refusal.base_sync, {"behind": 1, "action": "refused", "reason": "conflict", "paths": ["shared.txt"]}
        )
        self.assertEqual(refusal.bring_up_cause, "workspace_contract")
        self.assertIn("1 commit(s) behind origin/main", str(refusal))
        self.assertIn("conflicts in shared.txt", str(refusal))
        self.assertEqual(git(self.workspace, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.workspace, "branch", "--show-current"), f"pipeline/{REF}")
        self.assertEqual(git(self.workspace, "status", "--porcelain", "--untracked-files=no"), "")
        self.assertEqual(self.host.backend.starts, [])
        self.assertFalse((self.workspace / "TASK.md").exists())

    def test_uncommitted_changes_on_a_lagging_branch_refuse_the_launch_and_stay(self) -> None:
        head = _commit(self.workspace, "worker.txt", "worker change\n", "worker one")
        (self.workspace / "worker.txt").write_text("unsaved\n", encoding="utf-8")
        _commit(self.origin, "upstream.txt", "landed\n", "upstream one")

        with self.assertRaises(WorkerBaseSyncRefused) as caught:
            self.host.restart_worker(self.task, self.record())

        self.assertEqual(
            caught.exception.base_sync, {"behind": 1, "action": "refused", "reason": "dirty", "paths": ["worker.txt"]}
        )
        self.assertEqual(git(self.workspace, "rev-parse", "HEAD"), head)
        self.assertEqual((self.workspace / "worker.txt").read_text(), "unsaved\n")
        self.assertEqual(self.host.backend.starts, [])

    def test_a_branch_on_the_current_base_is_not_touched(self) -> None:
        head = _commit(self.workspace, "worker.txt", "worker change\n", "worker one")
        (self.workspace / "worker.txt").write_text("unsaved\n", encoding="utf-8")
        reflog = git(self.workspace, "reflog", "--format=%H %gs")

        launched = self.host.restart_worker(self.task, self.record())

        self.assertEqual(launched.base_sync, {"behind": 0, "action": "unchanged"})
        self.assertEqual(git(self.workspace, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.workspace, "reflog", "--format=%H %gs"), reflog)
        self.assertEqual((self.workspace / "worker.txt").read_text(), "unsaved\n")
        self.assertEqual(len(self.host.backend.starts), 1)


if __name__ == "__main__":
    unittest.main()
