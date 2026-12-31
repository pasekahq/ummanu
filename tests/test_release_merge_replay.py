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
from ummanu.dispatch import gate, post_merge, production_checkout, release_lifecycle
from ummanu.dispatch.gate_types import GATE_TRANSPORT_MAX_ATTEMPTS
from ummanu.dispatch.host import CommandHostRuntime
from ummanu.dispatch.state import DispatcherRecord
from ummanu.dispatch.types import HostError, ProjectGitAccessError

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
        # One failure of the first later command that contains the key.
        self.fails_once: dict[str, str] = {}
        self.before_merge = lambda: None
        self.merge_error = ""
        self.merge_lands = True

    def __call__(self, args: list[str]) -> CompletedProcess:
        code, out, err = 0, "", ""
        command = " ".join(args[1:3])
        failing = next((part for part in self.fails_once if part in " ".join(args)), "")
        if failing:
            code, err = 1, self.fails_once.pop(failing)
        elif command in self.unanswered:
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
                # GitHub's side of the merge deletes the branch; the host's pre-push hook refuses deletions.
                unhooked = ("-c", "core.hooksPath=/dev/null")
                git(Path(clone), *unhooked, "push", "-q", "origin", "HEAD:main", f":{BRANCH}")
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

    def stop_workspace(self, record):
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

    def push_foreign_commit(self, branch: str = BRANCH) -> str:
        with tempfile.TemporaryDirectory(dir=self.root) as clone:
            git(self.root, "clone", "-q", "-b", branch, str(self.root / "origin.git"), clone)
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
            git(Path(clone), "push", "-q", "origin", branch)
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

    def test_a_failed_production_refresh_keeps_the_watch_and_finishes_next_tick(self) -> None:
        self.enterContext(mock.patch.object(self.host, "_is_production_checkout", return_value=True))
        with mock.patch.object(
            production_checkout, "advance", side_effect=HostError("post-merge fast-forward failed: diverged")
        ):
            outcome = self.release()
        self.assertEqual(outcome["status"], "degraded", outcome)
        self.assertIn("post-merge fast-forward failed", outcome["reason"])
        self.restart()
        self.assertEqual(self.release()["to"], "post_merge_ci")
        self.assertEqual(post_merge.watches(self.payload)[REF]["merge_sha"], self.reviewed)

    def test_a_crash_after_the_push_lands_the_same_commit_behind_a_moved_base(self) -> None:
        with (
            mock.patch.object(self.host, "_refresh_checkout", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.release()
        other = self.push_foreign_commit("main")
        self.restart()

        outcome = self.release()

        self.assertEqual(outcome.get("to"), "post_merge_ci", outcome)
        self.assertEqual(post_merge.watches(self.payload)[REF]["merge_sha"], self.reviewed)
        self.assertEqual((self.head(), self.remote_main()), (self.reviewed, other))

    def test_a_remote_that_does_not_say_whether_the_push_landed_is_asked_again(self) -> None:
        self.record.release_merge_intent = {"sha": self.reviewed, "attempts": 1}
        remote, away = self.root / "origin.git", self.root / "away.git"
        remote.rename(away)
        self.assertEqual(self.release()["status"], "degraded")
        self.terminal.assert_not_called()
        away.rename(remote)
        self.assertEqual(self.release()["to"], "post_merge_ci")

    def test_a_push_that_landed_without_an_answer_is_watched(self) -> None:
        real = self.host._remote_git_checked

        def lose_the_answer(project, checkout, args, label):
            completed = real(project, checkout, args, label)
            if label == "merge push":
                raise HostError("merge push failed: the remote end hung up unexpectedly")
            return completed

        with mock.patch.object(self.host, "_remote_git_checked", side_effect=lose_the_answer):
            self.assertEqual(self.release()["to"], "post_merge_ci")
        self.assertEqual(post_merge.watches(self.payload)[REF]["merge_sha"], self.reviewed)

    def test_a_push_refused_for_its_credential_blocks_at_once(self) -> None:
        refused = ProjectGitAccessError("sample", "credential-rejected", "no access")
        with mock.patch.object(self.host, "_remote_git_checked", side_effect=refused):
            outcome = self.release()
        self.assertEqual((outcome["status"], outcome["reason"]), ("blocked", "merge failed"))

    def test_a_card_for_another_base_leaves_the_local_default_branch_alone(self) -> None:
        seed = self.remote_main()
        git(self.workspace, "push", "-q", "origin", "main:develop")
        task = {**TASK, "workspace": {"base_branch": "develop"}}
        landing = self.host.complete_green(task, self.record)
        self.assertEqual((landing.base, landing.sha), ("develop", self.reviewed))
        self.assertEqual(git(self.root / "origin.git", "rev-parse", "develop"), self.reviewed)
        self.assertEqual(git(self.root / "checkout", "rev-parse", "main"), seed)


class MergeReplayTests(ReleaseMerge):
    def crash_after_the_merge(self) -> None:
        with (
            mock.patch.object(self.host, "_advance_checkout", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.release()
        self.restart()

    def test_a_crash_after_the_merge_resumes_into_the_post_merge_watch(self) -> None:
        self.crash_after_the_merge()
        self.assert_landed_once(self.release())
        self.assertEqual(self.head(), self.reviewed)

    def test_a_lost_merge_answer_is_settled_by_the_pull_request_itself(self) -> None:
        self.github.merge_error = "HTTP 502: Bad Gateway (https://api.github.com/graphql)"
        self.assert_landed_once(self.release())

    def test_a_merge_step_that_got_no_answer_is_repeated_on_the_next_tick(self) -> None:
        steps = ("pr view " + BRANCH + " --json baseRefName,isDraft", "pr merge")
        errors = (
            "error connecting to api.github.com",
            'Post "https://api.github.com/graphql": read tcp: connection reset by peer',
            "GraphQL: API rate limit exceeded for user ID 1.",
        )
        for step in steps:
            for error in errors:
                with self.subTest(step=step, error=error):
                    self.setUp()
                    self.github.fails_once[step] = error
                    waiting = self.release()
                    self.assertEqual(waiting["status"], "degraded", waiting)
                    self.assertEqual(self.github.fails_once, {})
                    self.terminal.assert_not_called()
                    self.restart()
                    self.assert_landed_once(self.release())

    def test_a_pull_request_gh_itself_judges_unmergeable_blocks_at_once(self) -> None:
        self.github.fails_once["pr merge"] = (
            "X Pull request org/repo#42 is not mergeable: the base branch policy prohibits the merge."
        )
        outcome = self.release()
        self.assertEqual((outcome["status"], outcome["reason"]), ("blocked", "merge failed"))

    def test_an_unknown_merge_outcome_waits_for_github_to_answer(self) -> None:
        self.github.merge_error = "HTTP 502: Bad Gateway (https://api.github.com/graphql)"
        self.github.before_merge = lambda: self.github.unanswered.add("pr list")
        self.assertEqual(self.release()["status"], "degraded")
        self.assertEqual(self.release()["status"], "degraded")
        self.terminal.assert_not_called()
        self.github.unanswered.clear()
        self.restart()
        self.assert_landed_once(self.release())

    def test_a_silent_github_blocks_the_card_after_the_transport_ceiling(self) -> None:
        self.crash_after_the_merge()
        self.github.unanswered.add("pr list")
        outcomes = [self.release()["status"] for _ in range(GATE_TRANSPORT_MAX_ATTEMPTS)]
        self.assertEqual(outcomes, ["degraded"] * (GATE_TRANSPORT_MAX_ATTEMPTS - 1) + ["blocked"])

    def test_a_merge_that_never_answers_nor_lands_is_bounded(self) -> None:
        self.github.merge_error, self.github.merge_lands = "HTTP 502: Bad Gateway", False
        outcomes = [self.release()["status"] for _ in range(GATE_TRANSPORT_MAX_ATTEMPTS)]
        self.assertEqual(outcomes, ["degraded"] * (GATE_TRANSPORT_MAX_ATTEMPTS - 1) + ["blocked"])

    def test_only_the_reviewed_sha_merged_into_the_expected_base_counts(self) -> None:
        self.github.merge_error = "GraphQL: Pull Request is not mergeable (mergePullRequest)"
        self.github.merge_lands = False
        self.github.row("d" * 40, "main", "e" * 40)
        self.github.row(self.reviewed, "release", "f" * 40)
        self.github.tip = lambda: self.reviewed
        with mock.patch.object(gate.gate_pr, "_open_pr", return_value={"number": 42, "base": "main"}):
            outcome = self.release()
        self.assertEqual((outcome["status"], outcome["reason"]), ("blocked", "merge failed"))
        self.assertEqual(post_merge.watches(self.payload), {})

    def test_a_queued_pull_request_is_watched_only_once_it_is_merged(self) -> None:
        self.github.merge_lands = False
        self.assertEqual(self.release()["status"], "pending")
        self.assertEqual(post_merge.watches(self.payload), {})
        self.restart()
        self.assertEqual(self.release()["status"], "pending")
        self.github.merge_lands = True
        self.github.merge(["gh", "pr", "merge"])
        self.github.merges = 1
        self.restart()
        self.assert_landed_once(self.release())

    def test_a_landed_merge_is_watched_although_the_runtime_is_refused_before_its_replay(self) -> None:
        self.crash_after_the_merge()
        self.host.refused_boundaries = ["release-before"]
        self.assertEqual(self.release()["status"], "degraded")
        self.assertIn(REF, post_merge.watches(self.payload))
        self.assert_landed_once(self.release())

    def test_answers_between_failures_keep_a_queued_pull_request_waiting(self) -> None:
        self.github.merge_lands = False
        self.release()
        for _ in range(GATE_TRANSPORT_MAX_ATTEMPTS + 1):
            self.github.fails_once["pr list"] = "error connecting to api.github.com"
            self.assertEqual(self.release()["status"], "degraded")
            self.assertEqual(self.release()["status"], "pending")

    def test_a_queued_pull_request_that_never_merges_blocks_the_card(self) -> None:
        self.github.merge_lands = False
        self.release()
        self.record.release_merge_intent["accepted_at"] -= post_merge.ceiling_seconds()
        outcome = self.release()
        self.assertEqual((outcome["status"], outcome["reason"]), ("blocked", "merge not landed"))
        self.assertIn("merge queue", self.terminal.call_args.kwargs["reason"])
        self.assertEqual((self.github.merges, post_merge.watches(self.payload)), (1, {}))

    def test_a_runtime_refusal_after_the_merge_keeps_the_watch_and_finishes_next_tick(self) -> None:
        self.host.refused_boundaries = ["release-after"]
        self.assertEqual(self.release()["status"], "degraded")
        self.assertIn(REF, post_merge.watches(self.payload))
        self.restart()
        self.assert_landed_once(self.release())


if __name__ == "__main__":
    unittest.main()
