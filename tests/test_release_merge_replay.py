"""What a release lands, over real Git and a GitHub stand-in that merges, loses answers and pins heads."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest import mock

from tests.production_runtime_fixtures import registered_production_runtime
from tests.support.git import git
from ummanu.dispatch import post_merge, release_lifecycle
from ummanu.dispatch.host import CommandHostRuntime
from ummanu.dispatch.state import DispatcherRecord
from ummanu.dispatch.types import HostError

REF = "sample-1"
BRANCH = f"pipeline/{REF}"
TASK = {
    "ref": REF,
    "project": "sample",
    "type": "code",
    "title": "t",
    "state": "assessment",
    "comments": [],
    "workspace": {"base_branch": "main"},
}


class GitHub:
    """Pull requests of one branch, merged server-side in a clone of the bare remote."""

    def __init__(self, root: Path) -> None:
        self.root, self.remote = root, root / "origin.git"
        self.merged: list[dict] = []
        self.merges = 0
        self.unanswered: set[str] = set()
        self.before_merge = lambda: None
        self.merge_error = ""
        self.merge_lands = True

    def __call__(self, args: list[str]) -> CompletedProcess:
        code, out, err = 0, "", ""
        command = " ".join(args[1:3])
        if command in self.unanswered:
            code, err = 1, "error connecting to api.github.com"
        elif command == "repo view":
            out = "org/repo"
        elif command == "pr list":
            merged = args[args.index("--state") + 1] == "merged"
            landed = any(row["headRefOid"] == self.tip() for row in self.merged)
            out = json.dumps(
                self.merged if merged else [] if landed else [{"number": 42, "baseRefName": "main"}]
            )
        elif command == "pr create":
            code, err = 1, f"GraphQL: No commits between main and {BRANCH} (createPullRequest)"
        elif command == "pr merge":
            code, err = self.merge(args)
        elif command == "pr view":
            out = (
                self.merged[-1]["mergeCommit"]["oid"]
                if "mergeCommit" in args
                else json.dumps({"baseRefName": "main", "isDraft": False, "title": "t", "body": "b"})
            )
        elif args[1] == "api" and "check-runs" in args[2]:
            check = {"id": 1, "name": "test", "status": "completed", "conclusion": "success"}
            out = json.dumps({"total_count": 1, "check_runs": [check]})
        elif args[1] == "api":
            out = json.dumps({"total_count": 0, "statuses": [], "workflow_runs": []})
        return CompletedProcess(args, code, out, err)

    def tip(self) -> str:
        return git(self.remote, "for-each-ref", "--format=%(objectname)", f"refs/heads/{BRANCH}")

    def merge(self, args: list[str]) -> tuple[int, str]:
        self.merges += 1
        self.before_merge()
        head = self.tip()
        if "--match-head-commit" in args and args[args.index("--match-head-commit") + 1] != head:
            return 1, "GraphQL: Head branch was modified. Review and try the merge again. (mergePullRequest)"
        if self.merge_lands:
            with tempfile.TemporaryDirectory(dir=self.root) as clone:
                git(self.root, "clone", "-q", str(self.remote), clone)
                git(
                    Path(clone),
                    "-c",
                    "user.name=g",
                    "-c",
                    "user.email=g@example.invalid",
                    "merge",
                    "-q",
                    "--no-ff",
                    "-m",
                    "Merge PR",
                    head,
                )
                git(Path(clone), "push", "-q", "origin", "HEAD:main", f":{BRANCH}")
            self.row(head, "main", git(self.remote, "rev-parse", "main"))
        return (1, self.merge_error) if self.merge_error else (0, "")

    def row(self, head: str, base: str, commit: str) -> None:
        self.merged.append({"headRefOid": head, "baseRefName": base, "mergeCommit": {"oid": commit}})


class Catalog:
    """One project whose cards land on `main`."""

    def __init__(self, root: Path, ci: str) -> None:
        self.instance_dir, self.repo, self.ci = root / "instance", root / "checkout", ci

    def adapter(self, project: str) -> dict:
        return {"validation": {"ci": self.ci, "command": "true"}}

    def binding(self, project: str) -> dict:
        return {"repo": str(self.repo)}

    def project_default_branch(self, project: str) -> str:
        return "main"

    def integration_base(self, project: str, override: str | None) -> str:
        return override or "main"


class Host(CommandHostRuntime):
    """The product host over real Git; only `gh`, the runtime fence and the cleanup are stand-ins."""

    def __init__(self, root: Path, github: GitHub, ci: str) -> None:
        super().__init__(
            Catalog(root, ci),  # type: ignore[arg-type]
            root,
            mode="real",
            production_runtime=registered_production_runtime(root),
        )
        self.github = github
        self.refused_boundaries: list[str] = []
        self.torn_down = False

    def _require_production_runtime(self, boundary, within=None):
        if boundary in self.refused_boundaries:
            self.refused_boundaries.remove(boundary)
            raise HostError(f"{boundary}: wrong_root")

    def _decide_workspace_environment_ownership(self, workspace):
        return ""

    def remote_git(self, project, checkout, args, label, *, extra_env=None):
        return super().run_capture(["git", "-C", str(checkout), *args], label, extra_env=extra_env)

    def _remote_git_checked(self, project, checkout, args, label):
        return self._run(["git", "-C", str(checkout), *args], label)

    def run_capture(self, args, label, *, cwd=None, extra_env=None, timeout=None):
        if args[0] == "gh":
            return self.github(args)
        return super().run_capture(args, label, cwd=cwd, extra_env=extra_env, timeout=timeout)

    def _run(self, args, label, *, cwd=None):
        if args[0] == "gh":
            completed = self.github(args)
            if completed.returncode:
                raise HostError(f"{label} failed: {completed.stderr}")
            return completed
        return super()._run(args, label, cwd=cwd)

    def stop(self, record):
        return None

    def teardown(self, record):
        self._require_production_runtime("cleanup-before-stop")
        self.torn_down = True


class ReleaseMerge(unittest.TestCase):
    CI = "github"

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.workspace = self.root / "ws"
        git(self.root, "init", "-q", "--bare", "--initial-branch", "main", "origin.git")
        git(self.root, "clone", "-q", "origin.git", "ws")
        git(self.workspace, "config", "user.name", "Fixture")
        git(self.workspace, "config", "user.email", "fixture@example.invalid")
        git(self.workspace, "checkout", "-q", "-B", "main")
        git(self.workspace, "commit", "-q", "--allow-empty", "-m", "seed")
        git(self.workspace, "push", "-q", "origin", "main")
        git(self.root, "clone", "-q", "origin.git", "checkout")
        git(self.workspace, "checkout", "-q", "-b", BRANCH)
        git(self.workspace, "commit", "-q", "--allow-empty", "-m", "work")
        self.github = GitHub(self.root)
        self.host = Host(self.root, self.github, self.CI)
        self.record = DispatcherRecord(
            worker="w",
            workspace=str(self.workspace),
            handle="",
            head="codex",
            review_head="claude",
            attempt_id="attempt-1",
            comment_baseline=0,
            review_baseline=0,
            state="assessment",
            claimed_at=1.0,
        )
        self.terminal = self.enterContext(
            mock.patch.object(release_lifecycle, "attempt_accounting")
        ).terminal_effect
        self.payload: dict = {}
        self.records = {REF: self.record}
        self.runtime = mock.Mock(host=self.host, owner="dispatcher")
        self.runtime.reader.show.return_value = TASK
        self.runtime.audit.events.return_value = []
        self.runtime.audit.committed_event.return_value = None
        self.runtime.audit.pending_event.return_value = None
        self.runtime.save_records.side_effect = lambda *_: self.save()
        self.host.commit_state = self.save
        self.reviewed = self.head()
        self.record.review_commit = self.reviewed

    def head(self) -> str:
        return git(self.workspace, "rev-parse", "HEAD")

    def remote_main(self) -> str:
        return git(self.root / "origin.git", "rev-parse", "main")

    def save(self) -> None:
        records = {ref: record.to_json() for ref, record in self.records.items()}
        self.disk = json.dumps({"payload": self.payload, "records": records})

    def restart(self) -> None:
        """A new process: only what was saved survives."""
        disk = json.loads(self.disk)
        self.payload = disk["payload"]
        self.records = {ref: DispatcherRecord.from_json(record) for ref, record in disk["records"].items()}
        self.record = self.records[REF]

    def release(self) -> dict:
        with mock.patch.object(
            release_lifecycle, "decision_pointer", return_value="Observer decision: accept."
        ):
            return release_lifecycle.release_parked(
                self.runtime, TASK, self.record, self.records, self.payload, "attempt-1"
            )

    def push_foreign_commit(self) -> str:
        with tempfile.TemporaryDirectory(dir=self.root) as clone:
            git(self.root, "clone", "-q", "-b", BRANCH, str(self.root / "origin.git"), clone)
            git(
                Path(clone),
                "-c",
                "user.name=o",
                "-c",
                "user.email=o@example.invalid",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "foreign",
            )
            git(Path(clone), "push", "-q", "origin", BRANCH)
            return git(Path(clone), "rev-parse", "HEAD")

    def assert_landed_once(self, outcome: dict) -> None:
        self.assertEqual((outcome["status"], outcome.get("to")), ("ok", "post_merge_ci"), outcome)
        watch = post_merge.watches(self.payload)[REF]
        self.assertEqual(
            (watch["merge_sha"], watch["base"], watch["merge_path"]),
            (self.remote_main(), "main", "github-pr"),
        )
        self.assertEqual(self.github.merges, 1)
        self.assertTrue(self.host.torn_down)


class PinnedMergeTests(ReleaseMerge):
    def test_a_commit_pushed_after_the_last_gate_read_is_not_merged(self) -> None:
        before = self.remote_main()
        self.github.before_merge = self.push_foreign_commit
        outcome = self.release()
        self.assertEqual((outcome["status"], outcome["reason"]), ("blocked", "merge failed"))
        self.assertEqual(self.remote_main(), before)


class LocalPushTests(ReleaseMerge):
    CI = "local"

    def test_the_validated_head_lands_when_the_worker_left_its_card_branch(self) -> None:
        git(self.workspace, "checkout", "-q", "-b", "fix")
        git(self.workspace, "branch", "-qf", BRANCH, "main")
        outcome = self.release()
        self.assertEqual(outcome["to"], "post_merge_ci")
        self.assertEqual(self.remote_main(), self.reviewed)
        self.assertEqual(post_merge.watches(self.payload)[REF]["merge_sha"], self.reviewed)


if __name__ == "__main__":
    unittest.main()
