"""Workspace resume over real Git branches."""

from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.fakes.dispatcher import (
    FakeCatalog,
    GitBranchHost,
    _commit_file,
    _configure_git_user,
    dispatcher_seed,
    git,
)
from tests.fakes.review_packet import marker_event
from tests.integration_setup import require_disposable_board_fixture
from tests.sql_backend_fixtures import PostgresBoard, card_store
from ummanu.dispatch.helpers import _legacy_worker_branch
from ummanu.dispatch.state import attempt_request_id as _attempt_request_id
from ummanu.dispatch.types import HostError
from ummanu.tasks import task_audit_for


def setUpModule() -> None:
    """Confirm this CI shard can build its disposable board seam before tests run."""
    require_disposable_board_fixture(PostgresBoard.shared)


class WorkspaceResumeTests(unittest.TestCase):
    def test_prepare_worker_reuses_registered_branch_without_touching_commit_or_wip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            workspace_root = root / "workspaces"
            worker = "ummanu-510-pilot"
            workspace = workspace_root / "ummanu" / worker
            repo.mkdir()
            git(repo, "init", "--initial-branch", "main")
            _configure_git_user(repo)
            (repo / "README.md").write_text("base\n", encoding="utf-8")
            git(repo, "add", "README.md")
            git(repo, "commit", "-m", "base")
            workspace.parent.mkdir(parents=True)
            git(repo, "worktree", "add", "-b", _legacy_worker_branch("ummanu-510"), str(workspace))
            _configure_git_user(workspace)
            commit = _commit_file(workspace, "kept.py", "commit = True\n", "preserved commit")
            (workspace / "wip.py").write_text("uncommitted = True\n", encoding="utf-8")
            git(workspace, "add", "wip.py")
            git(workspace, "config", "core.excludesFile", str(root / "exclude"))
            (root / "exclude").write_text("TASK.md\n", encoding="utf-8")

            class Catalog(FakeCatalog):
                def binding(self, project: str) -> dict:
                    return {"repo": str(repo), "default_branch": "main", "orca_binding": project}

            host = GitBranchHost(root, audit=task_audit_for(card_store(self, dispatcher_seed())))
            host.catalog = Catalog()  # type: ignore[assignment]
            task = {
                "ref": "ummanu-510",
                "project": "ummanu",
                "description": "updated task description",
                "comments": [{"marker": "review:red", "body": "[review:red]\nlatest finding"}],
                "workspace": {"base_branch": "main"},
            }
            digest = hashlib.sha256(task["description"].encode("utf-8")).hexdigest()
            host.audit.append(
                "task-created",
                {
                    "event_id": "task-created",
                    "kind": "created",
                    "ref": task["ref"],
                    "request_id": "task-created",
                    "payload": {"description_sha256": digest},
                },
            )
            request = _attempt_request_id("attempt-retry", "review-red", task["ref"], "1")
            host.audit.append(
                request,
                marker_event(
                    "review:red",
                    "latest finding",
                    request,
                    ref=task["ref"],
                    description=task["description"],
                    revision="task-created",
                ),
            )
            with mock.patch.dict(os.environ, {"UMMANU_DISPATCHER_WORKSPACES_ROOT": str(workspace_root)}):
                result = host.prepare_worker(task, worker, "codex", attempt_id="attempt-retry")

            self.assertEqual(result["workspace"], str(workspace))
            self.assertEqual(git(workspace, "rev-parse", "HEAD"), commit)
            self.assertEqual(git(workspace, "diff", "--cached", "--name-only"), "wip.py")
            task_doc = (workspace / "TASK.md").read_text(encoding="utf-8")
            self.assertIn("updated task description", task_doc)
            self.assertIn("latest finding", task_doc)
            self.assertIn("attempt-retry", task_doc)

    def test_prepare_worker_refuses_missing_workspace_when_resuming(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace_root = root / "workspaces"
            host = GitBranchHost(root, audit=task_audit_for(card_store(self, dispatcher_seed())))
            task = {
                "ref": "ummanu-510",
                "project": "ummanu",
                "description": "updated task description",
                "workspace": {"base_branch": "main"},
            }

            with mock.patch.dict(  # noqa: SIM117
                os.environ, {"UMMANU_DISPATCHER_WORKSPACES_ROOT": str(workspace_root)}
            ):
                with self.assertRaisesRegex(HostError, "resume workspace is missing"):
                    host.prepare_worker(
                        task,
                        "ummanu-510-pilot",
                        "codex",
                        attempt_id="attempt-retry",
                        require_existing_workspace=True,
                    )

    def test_prepare_worker_refuses_resumed_workspace_on_a_different_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            workspace_root = root / "workspaces"
            workspace = workspace_root / "ummanu" / "ummanu-510-pilot"
            repo.mkdir()
            git(repo, "init", "--initial-branch", "main")
            _configure_git_user(repo)
            (repo / "README.md").write_text("base\n", encoding="utf-8")
            git(repo, "add", "README.md")
            git(repo, "commit", "-m", "base")
            workspace.parent.mkdir(parents=True)
            git(repo, "worktree", "add", "-b", "foreign-branch", str(workspace))

            class Catalog(FakeCatalog):
                def binding(self, project: str) -> dict:
                    return {"repo": str(repo), "default_branch": "main", "orca_binding": project}

            host = GitBranchHost(root, audit=task_audit_for(card_store(self, dispatcher_seed())))
            host.catalog = Catalog()  # type: ignore[assignment]
            task = {
                "ref": "ummanu-510",
                "project": "ummanu",
                "workspace": {"base_branch": "main"},
            }
            with mock.patch.dict(  # noqa: SIM117
                os.environ, {"UMMANU_DISPATCHER_WORKSPACES_ROOT": str(workspace_root)}
            ):
                with self.assertRaisesRegex(HostError, "resume workspace is on branch foreign-branch"):
                    host.prepare_worker(
                        task,
                        "ummanu-510-pilot",
                        "codex",
                        attempt_id="attempt-retry",
                        require_existing_workspace=True,
                    )
