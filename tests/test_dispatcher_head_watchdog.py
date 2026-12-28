"""Head watchdogs: silent, dead and stalled workers and reviewers, respawn, escalation and head changes."""

from __future__ import annotations

import contextlib
import io
import json
import os
import time
import unittest
from unittest import mock

from tests.dispatcher_fixtures import settle_stopped_reviewers
from tests.dispatcher_runtime_fixtures import DispatcherRuntimeCase
from tests.fakes.dispatcher import _configure_git_user, git
from tests.integration_setup import require_disposable_board_fixture
from tests.sql_backend_fixtures import PostgresBoard
from ummanu.cli import main as task_main
from ummanu.dispatch.launch import bring_up_failure_class
from ummanu.dispatch.review import _review_chain_switch, prompt_review_verdict
from ummanu.dispatch.types import STOPPED_BY_WATCHDOG, HostError
from ummanu.dispatch.watchdog import INITIAL_OUTPUT_STALL_DEFAULT, idle_stall_seconds, stall_seconds
from ummanu.runtime.provider_errors import KIND_QUOTA, ProviderError
from ummanu.web.page_card import _timeline
from ummanu.webproto.journal import CommittedAudit


def setUpModule() -> None:
    """Confirm this CI shard can build its disposable board seam before tests run."""
    require_disposable_board_fixture(PostgresBoard.shared)


class DispatcherHeadWatchdogTests(DispatcherRuntimeCase, unittest.TestCase):
    """Watchdogs over live, silent, dead and stalled heads."""

    def test_silent_reviewer_is_respawned_once_then_escalated(self) -> None:
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")

        waiting = self.tick()
        self.assertEqual(waiting["action"], "waiting-review-verdict")

        # The reviewer head exited without registering a verdict (secretary-637), or is up but
        # wedged. Either way nothing lands and the ceiling ends the wait.
        self._rewind_wait("review", seconds=stall_seconds("review") + 60)
        respawned = self.tick()

        self.assertEqual(respawned["action"], "review-respawned")
        self.assertEqual(self.host.reviews, ["ummanu-510", "ummanu-510"])
        attempt = self.routing_history()[-1]
        self.assertEqual([run.head for run in attempt.reviewer_runs], ["codex-reviewer", "codex-reviewer"])
        self.assertNotEqual(attempt.reviewer_runs[0].session_id, attempt.reviewer_runs[1].session_id)
        card = self.reader.show("ummanu-510")
        self.assertEqual(card["state"], "review")
        # The operator must be able to tell a first stall from an already-restarted head, hours
        # before the escalation shows up.
        self.assertIn("respawned the review head", card["comments"][-1]["body"])

        self._rewind_wait("review", seconds=stall_seconds("review") + 60)
        escalated = self.tick()

        self.assertEqual(escalated["to"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertEqual(len(self.host.reviews), 2, "escalation must not start a third reviewer")
        # secretary-1414: both of those stops were the watchdog's decision over a head that may
        # well still have been running, and the record says so rather than saying only that the
        # reviewer went.
        self.assertEqual(self.host.review_stop_initiators, [STOPPED_BY_WATCHDOG, STOPPED_BY_WATCHDOG])

    def test_quiet_reviewer_gets_one_verdict_reminder_and_its_verdict_clears_the_wait(self) -> None:
        prompted = self._remind_quiet_reviewer()

        self.assertEqual(prompted["action"], "review-verdict-prompted")
        self.assertEqual(len(self.host.verdict_prompts), 1)
        for kind in ("green", "red"):
            self.assertIn(self._review_verdict_request_id(kind), self.host.verdict_prompts[0])
        self.assertIn("was asked once", self.reader.show("ummanu-510")["comments"][-1]["body"])
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="green after the reminder",
            request_id=self._review_verdict_request_id("green"),
        )

        parked = self.tick()

        self.assertEqual(parked["to"], "assessment")
        self.assertEqual(self.host.reviews, ["ummanu-510"], "a verdict after the reminder needs no respawn")
        self.assertEqual(len(self.host.verdict_prompts), 1)

    def test_replacement_reviewer_can_record_its_own_verdict_reminder(self) -> None:
        self.assertEqual(self._remind_quiet_reviewer()["action"], "review-verdict-prompted")
        ref = "ummanu-510"
        payload = self.runtime.production_state.load()
        records = self.runtime.production_state.records(payload)
        record = records[ref]
        record.review_head_run["run_id"] = "fallback-run"
        task = self.reader.show(ref)

        for trigger in ("replacement went quiet", "still quiet"):
            prompt_review_verdict(
                self.runtime, task, record, records, payload, record.attempt_id, trigger=trigger
            )

        reminders = [c for c in self.reader.show(ref)["comments"] if "was asked once" in c["body"]]
        self.assertEqual(len(self.host.verdict_prompts), 2)
        self.assertEqual(len(reminders), 2)

    def test_replaying_a_reviewer_switch_with_a_new_probe_reason_records_one_switch(self) -> None:
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.catalog.profiles["codex-reviewer"]["fallback"] = ["claude-opus"]
        task = self.reader.show("ummanu-510")
        for reason in ("quota spent", "quota resets tomorrow"):
            self.runtime.head_readiness = self.readiness_by_resource({"openai-sub": ("exhausted", reason)})
            record = self._record_of()
            readiness = self.runtime.head_readiness(record.review_head)
            _review_chain_switch(self.runtime, task, record, record.attempt_id, readiness)
            self.assertEqual(record.review_head, "claude-opus")

        [switch] = self._reviewer_switches()
        self.assertIn("claude-opus instead of codex-reviewer", switch)
        self.assertIn("quota spent", switch)
        self.assertNotIn("quota resets tomorrow", switch)

    def test_repeated_switch_after_another_reviewer_run_gets_its_own_comment(self) -> None:
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.catalog.profiles["codex-reviewer"]["fallback"] = ["claude-opus"]
        task = self.reader.show("ummanu-510")
        record = self._record_of()
        exhausted = {"openai-sub": ("exhausted", "quota spent")}
        for resources in (exhausted, {}, exhausted):
            self.runtime.head_readiness = self.readiness_by_resource(resources)
            readiness = self.runtime.head_readiness(record.review_head)
            _review_chain_switch(self.runtime, task, record, record.attempt_id, readiness)
            record.review_head_run = self.host.start_review(task, record).head_run

        first, second, third = self._reviewer_switches()
        self.assertIn("claude-opus instead of codex-reviewer", first)
        self.assertIn("codex-reviewer instead of claude-opus", second)
        self.assertEqual(third, first)

    def _reviewer_switches(self) -> list[str]:
        comments = self.reader.show("ummanu-510")["comments"]
        return [c["body"] for c in comments if "Reviewer head:" in c["body"]]

    def test_reviewer_still_quiet_after_its_reminder_takes_the_respawn_path(self) -> None:
        self.assertEqual(self._remind_quiet_reviewer()["action"], "review-verdict-prompted")
        self._rewind_wait("review", seconds=stall_seconds("review") + 60)

        respawned = self.tick()

        self.assertEqual(respawned["action"], "review-respawned")
        self.assertEqual(self.host.reviews, ["ummanu-510", "ummanu-510"])
        self.assertEqual(len(self.host.verdict_prompts), 1)
        self.assertIn("respawned the review head", self.reader.show("ummanu-510")["comments"][-1]["body"])

    def test_second_reviewer_stall_retries_an_unconfirmed_stop_before_blocking(self) -> None:
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        self.assertEqual(self.tick()["action"], "waiting-review-verdict")
        self._rewind_wait("review", seconds=stall_seconds("review") + 60)
        self.assertEqual(self.tick()["action"], "review-respawned")
        record = self._record_of()
        identity = (record.review_handle, record.review_leaf, record.review_pid_file)
        self._rewind_wait("review", seconds=stall_seconds("review") + 60)
        self.host.fail_stop_review_reason = "Orca cannot confirm terminal stop"

        refused = self.tick()

        self.assertEqual(refused["action"], "review-stop-unconfirmed")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "review")
        record = self._record_of()
        self.assertEqual((record.review_handle, record.review_leaf, record.review_pid_file), identity)
        self.assertEqual(self.host.calls.count("stop_review"), 2)
        self.assertNotIn("stop_workspace", self.host.calls)

        self.host.fail_stop_review_reason = ""
        blocked = self.tick()

        self.assertEqual(blocked["to"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertNotIn("ummanu-510", self.runtime.production_state.load()["records"])
        self.assertIn("stop_head:worker", self.host.calls)

    def test_live_reviewer_keeps_waiting_inside_the_stall_ceiling(self) -> None:
        """S1-4: the ladder confirms at confirm_after (15 min), not at the 90-min ceiling.

        A reviewer silent for a minute inside that window is HealthyQuiet: it waits.
        (The old test aged the wait by nearly the whole 90-minute ceiling; under the
        verdict ladder that much silence is a confirmed stall, so "inside the ceiling"
        now means inside ``confirm_after``.)
        """
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self.tick()

        self._rewind_wait("review", seconds=60)
        waiting = self.tick()

        self.assertEqual(waiting["action"], "waiting-review-verdict")
        self.assertEqual(self.host.reviews, ["ummanu-510"])

    def test_fresh_output_keeps_a_live_worker_past_the_old_total_wait_ceiling(self) -> None:
        """A progress signal renews the silence window instead of respawning real work.

        S1-4: progress is a moving provider cursor, not terminal bytes -- an advancing
        transcript keeps the episode HealthyActive no matter how old the wait clock is.
        """
        self.start_dispatcher()
        self.tick()
        self.tick()
        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)
        self.host.provider_cursor = f"advanced:{time.time()}"
        self.host.worker_status_result = {
            "known": True,
            "live": True,
            "reason": "live",
            "last_activity": time.time() - 1,
        }

        result = self.tick()

        self.assertEqual(result["action"], "waiting-worker-report")
        self.assertNotIn("restart_worker", self.host.calls)

    def test_fresh_output_keeps_a_live_reviewer_past_the_old_total_wait_ceiling(self) -> None:
        """S1-4: an advancing transcript keeps a reviewer HealthyActive past any clock."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self.tick()
        self._rewind_wait("review", seconds=stall_seconds("review") + 60)
        self.host.provider_cursor = f"advanced:{time.time()}"
        self.host.review_status_result = {
            "known": True,
            "live": True,
            "reason": "live",
            "last_activity": time.time() - 1,
        }

        result = self.tick()

        self.assertEqual(result["action"], "waiting-review-verdict")
        self.assertEqual(self.host.reviews, ["ummanu-510"])

    def test_live_reviewer_is_checked_by_its_saved_handle(self) -> None:
        """The wait path probes every tick, but does not use the mutable terminal title."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self.tick()

        self.host.calls.clear()
        self._rewind_wait("review", seconds=60)
        waiting = self.tick()

        self.assertEqual(waiting["action"], "waiting-review-verdict")
        self.assertEqual(self.host.reviews, ["ummanu-510"], "healthy reviewer was killed")
        self.assertIn("review_status", self.host.calls)

    def test_missing_worker_terminal_respawns_without_waiting_for_ceiling(self) -> None:
        """S1-4: the reclaim needs the heartbeat to agree the head is gone.

        A terminal that vanished while the process behind it still runs is NOT a death
        (the vitality decision waits on it); this test models the genuinely-gone shape:
        no pane AND a dead heartbeat, which reduces to ``Dead`` and reclaims immediately.
        """
        self.start_dispatcher()
        self.tick()
        # The head's process genuinely died after the first tick: rewrite its heartbeat
        # with a reaped pid, which is what makes this a reclaimable death.
        self.host.head_pid = self._dead_pid()
        record = self.runtime.production_state.records(self.runtime.production_state.load())[
            "ummanu-510"
        ]
        self.host._write_head_pid(
            "worker",
            "ummanu-510",
            head_run=record.worker_head_run,
            leaf=record.worker_leaf,
        )
        self.host.worker_status_result = {"known": True, "live": False, "reason": "missing-terminal"}

        result = self.tick()

        self.assertEqual(result["action"], "worker-respawned")
        self.assertIn("gone", self.reader.show("ummanu-510")["comments"][-1]["body"])

    def test_worker_process_exited_with_shell_left_behind_respawns_without_waiting_for_ceiling(self) -> None:
        """secretary-751 (the secretary-736/secretary-731 incident): the head crashed, Orca kept
        the workspace's own shell alive in the pane, and only the pid heartbeat says the head
        itself is gone. First observation respawns in the same workspace; the next escalates to
        Blocked. Committed and uncommitted worker work survive both."""
        self.start_dispatcher()
        self.tick()
        workspace = self.data_dir / "workspaces" / "ummanu-510-pilot"
        git(workspace, "init", "-q")
        _configure_git_user(workspace)
        (workspace / "kept.py").write_text("committed = True\n", encoding="utf-8")
        git(workspace, "add", "kept.py")
        git(workspace, "commit", "-qm", "preserved worker commit")
        commit = git(workspace, "rev-parse", "HEAD")
        (workspace / "wip.py").write_text("uncommitted = True\n", encoding="utf-8")
        git(workspace, "add", "wip.py")
        # The head's process died; its pane shell outlived it. Rewrite the heartbeat so
        # the scripted process-exited answer carries consistent evidence.
        self.host.head_pid = self._dead_pid()
        record = self.runtime.production_state.records(self.runtime.production_state.load())[
            "ummanu-510"
        ]
        self.host._write_head_pid(
            "worker",
            "ummanu-510",
            head_run=record.worker_head_run,
            leaf=record.worker_leaf,
        )
        self.host.worker_status_result = {"known": True, "live": False, "reason": "process-exited"}

        respawned = self.tick()

        self.assertEqual(respawned["action"], "worker-respawned")
        self.assertIn(
            "gone",
            self.reader.show("ummanu-510")["comments"][-1]["body"],
        )
        self.assertEqual(git(workspace, "rev-parse", "HEAD"), commit)
        self.assertEqual(git(workspace, "diff", "--cached", "--name-only"), "wip.py")

        self.host.worker_status_result = {"known": True, "live": False, "reason": "process-exited"}
        escalated = self.tick()

        self.assertEqual(escalated["to"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertEqual(self.host.calls.count("restart_worker"), 1, "escalation must not respawn again")
        self.assertEqual(git(workspace, "rev-parse", "HEAD"), commit)
        self.assertEqual(git(workspace, "diff", "--cached", "--name-only"), "wip.py")

    def test_missing_reviewer_terminal_respawns_without_waiting_for_ceiling(self) -> None:
        """S1-4: the reviewer reclaim needs the heartbeat to agree the head is gone."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self.host.head_pid = self._dead_pid()
        record = self.runtime.production_state.records(self.runtime.production_state.load())[
            "ummanu-510"
        ]
        self.host._write_head_pid(
            "review",
            "ummanu-510",
            head_run=record.review_head_run,
            leaf=record.review_leaf,
        )
        self.host.review_status_result = {"known": True, "live": False, "reason": "missing-terminal"}

        result = self.tick()

        self.assertEqual(result["action"], "review-respawned")

    def test_live_worker_without_new_output_is_respawned(self) -> None:
        """A worker silent for hours past every threshold is confirmed stalled and replaced."""
        self.start_dispatcher()
        self.tick()
        self.tick()
        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)
        self.host.worker_status_result = {
            "known": True,
            "live": True,
            "reason": "live",
            "last_activity": time.time() - stall_seconds("worker") - 1,
        }

        result = self.tick()

        self.assertEqual(result["action"], "worker-respawned")

    def test_a_dead_worker_respawn_and_its_escalation_are_head_changes_of_the_card(self) -> None:
        self.start_dispatcher()
        self.tick()
        dead = self._kill_recorded_head("worker")

        self.assertEqual(self.tick()["action"], "worker-respawned")

        successor = str(self._record_of().worker_head_run["run_id"])
        [replaced] = self._head_changes()
        self.assertEqual((replaced["role"], replaced["change"], replaced["cause"]), ("worker", "replaced", "head_exit"))
        self.assertEqual((replaced["before"]["run_id"], replaced["after"]["run_id"]), (dead, successor))
        self.assertEqual((replaced["before"]["profile"], replaced["after"]["profile"]), ("codex", "codex"))
        self.assertIn("gone", replaced["reason"])
        self.assertTrue(replaced["at"])
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")

        self.assertEqual(self.tick()["to"], "blocked")

        changes = self._head_changes()
        self.assertEqual([change["change"] for change in changes], ["replaced", "stopped"])
        self.assertEqual((changes[1]["before"]["run_id"], changes[1]["after"]), (successor, None))
        self.assertEqual(changes[0], replaced, "a later change leaves the recorded one as it was")

    def test_a_stalled_worker_respawn_is_a_same_profile_head_change_recorded_once(self) -> None:
        self.start_dispatcher()
        self.tick()
        self.tick()
        stalled = str(self._record_of().worker_head_run["run_id"])
        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)
        self.host.worker_status_result = {
            "known": True,
            "live": True,
            "reason": "live",
            "last_activity": time.time() - stall_seconds("worker") - 1,
        }

        self.assertEqual(self.tick()["action"], "worker-respawned")
        self.host.worker_status_result = None
        self.tick()

        [replaced] = self._head_changes()
        self.assertEqual((replaced["cause"], replaced["before"]["run_id"]), ("stall", stalled))
        self.assertNotEqual(replaced["after"]["run_id"], stalled)
        self.assertEqual(replaced["before"]["profile"], replaced["after"]["profile"])

    def test_a_dead_reviewer_respawn_is_a_reviewer_head_change(self) -> None:
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        dead = self._kill_recorded_head("review")

        self.assertEqual(self.tick()["action"], "review-respawned")

        [replaced] = self._head_changes()
        self.assertEqual((replaced["role"], replaced["cause"]), ("reviewer", "head_exit"))
        self.assertEqual(replaced["before"]["run_id"], dead)
        self.assertEqual(replaced["after"]["run_id"], self._record_of().review_head_run["run_id"])
        self.assertEqual(replaced["after"]["profile"], "codex-reviewer")

    def test_a_reviewer_replaced_after_an_infrastructure_retry_is_one_head_change(self) -> None:
        settled = settle_stopped_reviewers(self.host)
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        dead = self._kill_recorded_head("review")
        self.host.fail_review_error = HostError("orca terminal split failed: terminal_exited")

        held = self.tick()

        self.assertEqual(held["action"], "review-infrastructure-retry", held)
        self.assertEqual(settled, [dead])
        self.assertEqual(self._head_changes(), [], "no successor exists yet")
        self.assertEqual(self._record_of().head_changes_owed["review"]["before"]["run_id"], dead)

        self.host.fail_review_error = None
        self.host.head_pid = os.getpid()
        self.assertEqual(self.tick()["action"], "review-restarted")
        self.host.review_status_result = None
        self.tick()
        self.tick()

        successor = str(self._record_of().review_head_run["run_id"])
        [replaced] = self._head_changes()
        self.assertEqual((replaced["role"], replaced["change"], replaced["cause"]), ("reviewer", "replaced", "head_exit"))
        self.assertEqual((replaced["before"]["run_id"], replaced["after"]["run_id"]), (dead, successor))
        self.assertEqual((replaced["before"]["profile"], replaced["after"]["profile"]), ("codex-reviewer",) * 2)
        self.assertEqual(self._record_of().head_changes_owed, {})
        output = io.StringIO()
        with mock.patch("ummanu.task_commands.card_client", return_value=self.board), contextlib.redirect_stdout(output):
            self.assertEqual(task_main(["task", "show", "--ref", "ummanu-510", "--instance", str(self.data_dir)]), 0)
        self.assertEqual(json.loads(output.getvalue())["head_changes"], [replaced])
        page = CommittedAudit(self.writer.audit).page("ummanu-510", cursor=None, limit=500, now=0.0)
        self.assertIn("head exited: codex-reviewer → codex-reviewer (same profile, new run)", _timeline(list(page.items)))

    def test_an_unconfirmed_stop_is_no_head_change(self) -> None:
        self.start_dispatcher()
        self.tick()
        self._kill_recorded_head("worker")
        self.assertEqual(self.tick()["action"], "worker-respawned")
        self.host.fail_stop_head_reason = "Orca cannot confirm terminal stop"

        self.assertEqual(self.tick()["action"], "worker-stop-unconfirmed")

        self.assertEqual([change["change"] for change in self._head_changes()], ["replaced"])
        self.host.fail_stop_head_reason = ""
        self.assertEqual(self.tick()["to"], "blocked")
        self.assertEqual([change["change"] for change in self._head_changes()], ["replaced", "stopped"])

    def test_worker_without_first_output_is_respawned_within_the_short_window(self) -> None:
        """A live login prompt that never progresses is confirmed stalled by the ladder.

        S1-4: the initial-output shortcut is folded into the verdict ladder -- a head
        whose transcript has never moved is confirmed at ``confirm_after`` and replaced.
        """
        self.start_dispatcher()
        self.tick()
        self.tick()
        self._rewind_wait("worker", seconds=3 * idle_stall_seconds() + 60)
        self.host.worker_status_result = {
            "known": True,
            "live": True,
            "reason": "live",
            "last_activity": time.time() - INITIAL_OUTPUT_STALL_DEFAULT - 60,
        }

        result = self.tick()

        self.assertEqual(result["action"], "worker-respawned")

    def test_reviewer_without_first_output_is_respawned_within_the_short_window(self) -> None:
        """S1-4: a reviewer with no transcript movement confirms at ``confirm_after``."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        self.tick()
        self._rewind_wait("review", seconds=3 * idle_stall_seconds() + 60)
        self.host.review_status_result = {
            "known": True,
            "live": True,
            "reason": "live",
            "last_activity": time.time() - INITIAL_OUTPUT_STALL_DEFAULT - 60,
        }

        result = self.tick()

        self.assertEqual(result["action"], "review-respawned")

    def test_pid_confirmed_worker_silent_past_first_output_window_is_not_respawned(self) -> None:
        """secretary-751: a runtime that can prove liveness via pid must not be respawned or
        blocked for silence alone. Only an actual exit (already covered by the process-exited
        path) may end this wait for it."""
        self.start_dispatcher()
        self.tick()
        payload = self.runtime.production_state.load()
        record = payload["records"]["ummanu-510"]
        started = time.time() - INITIAL_OUTPUT_STALL_DEFAULT - 1
        record["worker_started_at"] = started
        record["worker_progress_at"] = started
        self.runtime.production_state.save(payload)
        self.host.worker_status_result = {
            "known": True,
            "live": True,
            "reason": "live",
            "last_activity": started,
            "pid_confirmed": True,
        }

        result = self.tick()

        self.assertEqual(result["action"], "waiting-worker-report")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")

    def test_a_working_pid_confirmed_reviewer_survives_the_long_ceiling(self) -> None:
        """A live reviewer that is working must survive even the long inactivity ceiling: silence
        from a head the runtime says is mid-turn proves nothing, so no clock applies to it."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        self.assertEqual(self.tick()["action"], "waiting-review-verdict")
        # S1-4: the reviewer is mid-turn (pane busy) and its transcript advances -- real
        # work, which keeps the episode HealthyActive no matter how old the wait clock is.
        self._rewind_wait("review", seconds=stall_seconds("review") + 60)
        self.host.provider_cursor = f"working:{time.time()}"
        self.host.review_status_result = {
            "known": True,
            "live": True,
            "reason": "live",
            "last_activity": None,
            "pid_confirmed": True,
            "idle": False,
        }

        result = self.tick()

        self.assertEqual(result["action"], "waiting-review-verdict")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "review")

    def test_a_pid_confirmed_head_nothing_can_read_still_hits_the_long_ceiling(self) -> None:
        """secretary-1063 changed this. A heartbeat says the process is alive; it does not say the
        head is doing anything, and when nothing can say — an adopted head with no pane identity,
        a pane binding the runtime has lost — the wait was unbounded. The long ceiling is the
        fallback for exactly that, as it is for a runtime with no signals at all.

        The shape is the one `command_terminal_status` really returns for a live heartbeat whose
        pane the inventory no longer lists: a `pid_status` and NO provider channel at all. Since
        secretary-1543 that absent channel is an outage like any other, so the first such tick
        freezes the episode for the bounded dark window and the reclaim lands one aged tick
        later — a window later, not a rung weaker.
        """
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        self.assertEqual(self.tick()["action"], "waiting-review-verdict")
        self._rewind_wait("review", seconds=stall_seconds("review") + 60)
        self.host.review_status_result = {
            "known": True,
            "live": True,
            "reason": "pid",
            "last_activity": None,
            "pid_confirmed": True,
            "pid_status": {
                "known": True,
                "alive": True,
                "match": True,
                "state": "live-match",
                "stopped": False,
            },
        }

        frozen = self.tick()

        self.assertEqual(frozen["action"], "waiting-review-verdict")
        self._rewind_wait("review", seconds=stall_seconds("review") + 60)
        respawned = self.tick()

        self.assertEqual(respawned["action"], "review-respawned")
        self._rewind_wait("review", seconds=stall_seconds("review") + 60)
        self.assertEqual(self.tick()["to"], "blocked")

    def test_unreadable_runtime_does_not_treat_the_launch_as_output(self) -> None:
        self.start_dispatcher()
        self.tick()
        self.tick()
        payload = self.runtime.production_state.load()
        record = payload["records"]["ummanu-510"]
        record["worker_progress_at"] -= stall_seconds("worker") + 60
        self.runtime.production_state.save(payload)
        self.host.worker_status_error = HostError("terminal list unavailable")
        self.assertEqual(self.tick()["action"], "worker-runtime-unavailable")

        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)
        self.assertEqual(self.tick()["action"], "worker-unobserved-wait-escalated")
        self.host.worker_status_error = HostError("another inventory failure")
        self.assertEqual(self._tick_later(60)["action"], "worker-unobserved-wait-escalated")
        self.assertEqual(self._operator_escalations(), 1)

    def _tick_later(self, seconds: float) -> dict:
        with mock.patch("time.time", return_value=time.time() + seconds):
            return self.tick()

    def _lose_past_the_ceiling(self, kind: str) -> None:
        setattr(self.host, f"{kind}_status_error", HostError("terminal list unavailable"))
        self.assertEqual(self.tick()["action"], f"{kind}-runtime-unavailable")
        for minutes in (1, 2):
            lost = self._tick_later(stall_seconds(kind) + 60 * minutes)
            self.assertEqual(lost["action"], f"{kind}-unobserved-wait-escalated")
        setattr(self.host, f"{kind}_status_error", None)

    def _fail_on_the_provider(self, kind: str) -> None:
        run_id = self._record_of().role_head_run(kind)["run_id"]
        self.host.failed_runs = {run_id: ProviderError(KIND_QUOTA, 429, "usage limit", at=time.time())}

    def test_each_wait_of_one_attempt_that_passes_the_ceiling_is_escalated(self) -> None:
        self.catalog.profiles["codex"]["fallback"] = ["claude-opus"]
        self.start_dispatcher()
        self.tick()
        self.tick()
        self._lose_past_the_ceiling("worker")
        self.assertEqual(self._operator_escalations(), 1)

        self.assertEqual(self.tick()["action"], "waiting-worker-report")
        self._lose_past_the_ceiling("worker")
        self.assertEqual(self._operator_escalations(), 2, "the same head was lost again")

        self._fail_on_the_provider("worker")
        self.assertEqual(self.tick()["action"], "worker-provider-fallback")
        self._lose_past_the_ceiling("worker")
        self.assertEqual(self._operator_escalations(), 3, "the replacement head was lost")

    def test_a_reviewer_relaunched_after_a_failed_replacement_starts_a_new_wait(self) -> None:
        self.catalog.profiles["codex-reviewer"]["fallback"] = ["claude-opus"]
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        self.tick()
        self._lose_past_the_ceiling("review")
        self.assertEqual(self._operator_escalations(), 1)

        self._fail_on_the_provider("review")
        self.host.fail_review_error = HostError("orca terminal split failed: terminal_exited")
        self.assertEqual(self.tick()["action"], "review-infrastructure-retry")
        self.host.fail_review_error = None
        # The stopped reviewer's pane is gone; recovery must launch, not adopt it.
        self.host.review_status_result = {"known": True, "live": False, "reason": "missing-terminal"}
        self.assertEqual(self.tick()["action"], "review-restarted")
        self.host.review_status_result = None
        self._lose_past_the_ceiling("review")
        self.assertEqual(self._operator_escalations(), 2)

    def test_worker_mismatch_checks_the_journal_and_escalates_once(self) -> None:
        self.start_dispatcher()
        self.tick()
        self._check_mismatched_head("worker")

    def test_reviewer_mismatch_checks_the_journal_and_escalates_once(self) -> None:
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        self._check_mismatched_head("review")

    def _check_mismatched_head(self, kind: str) -> None:
        self.tick()
        calls = len(self.host.calls)
        status = {"identity_mismatch": True, "known": True, "live": True}
        setattr(self.host, f"{kind}_status_result", status)
        self.assertEqual(self.tick()["action"], f"{kind}-heartbeat-identity-mismatch")
        self._rewind_wait(kind, seconds=stall_seconds(kind) + 60)
        for seconds in (0, 60):
            self.assertEqual(self._tick_later(seconds)["action"], f"{kind}-unobserved-wait-escalated")
        self.assertEqual(self._operator_escalations(), 1)

        run_id = self._record_exit(kind)
        outcome = self.tick()
        self.assertEqual(outcome["action"], f"{kind}-unobserved-wait-escalated")
        self.assertIn("run-exited", outcome["reason"])
        self.assertEqual(self._operator_escalations(), 1)
        record = self.runtime.production_state.load()["records"]["ummanu-510"]
        self.assertEqual(record[f"{kind}_vitality_episode"]["verdict"], "dead")
        self.assertEqual(record[f"{kind}_head_run"]["run_id"], run_id)
        for call in self.host.calls[calls:]:
            self.assertFalse(call.startswith(("stop", "restart", "launch", "nudge")), call)

    def _record_exit(self, kind: str) -> str:
        from ummanu.runtime.head.local_pty import journal

        record = self.runtime.production_state.load()["records"]["ummanu-510"]
        run_id = record[f"{kind}_head_run"]["run_id"]
        path = self.host._local_pty_root() / run_id / "journal.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with journal.JournalWriter(path, run_id) as writer:
            writer.append(journal.RUN_STARTED, head_pid=os.getpid())
            writer.append(journal.RUN_EXITED, signal=15, exit_code=None)
        return run_id

    def _escalations_for_exited_run(self, kind: str) -> int:
        self.tick()
        self._record_exit(kind)
        before = self._operator_escalations()
        calls = len(self.host.calls)
        setattr(self.host, f"{kind}_status_result", {"identity_mismatch": True, "known": True, "live": True})
        self.assertEqual(self.tick()["action"], f"{kind}-heartbeat-identity-mismatch")
        self.assertEqual(self._operator_escalations(), before)
        self._rewind_wait(kind, seconds=stall_seconds(kind) + 60)
        for _ in range(2):
            outcome = self.tick()
            self.assertEqual(outcome["action"], f"{kind}-unobserved-wait-escalated")
            self.assertIn("run-exited", outcome["reason"])
        for call in self.host.calls[calls:]:
            self.assertFalse(call.startswith(("stop", "restart", "launch", "nudge")), call)
        return self._operator_escalations()

    def _operator_escalations(self) -> int:
        comments = self.reader.show("ummanu-510")["comments"]
        return sum("NOT stopped or replaced" in row["body"] for row in comments)

    def test_worker_mismatch_escalates_each_exited_run_in_the_same_attempt(self) -> None:
        self.start_dispatcher()
        self.tick()
        first = self._escalations_for_exited_run("worker")
        self.host.worker_status_result = None
        self.assertEqual(self.tick()["action"], "worker-respawned")
        second = self._escalations_for_exited_run("worker")
        self.assertEqual((first, second), (1, 2))

    def test_reviewer_mismatch_escalates_an_exited_run(self) -> None:
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        self.assertEqual(self._escalations_for_exited_run("review"), 1)

    def test_changed_ceiling_keeps_one_operator_comment(self) -> None:
        self.start_dispatcher()
        self.tick()
        self.tick()
        self.host.worker_status_error = HostError("terminal list unavailable")
        self._rewind_wait("worker", seconds=600)
        for ceiling in ("300", "450"):
            with mock.patch.dict(os.environ, {"UMMANU_WORKER_REPORT_STALL_SECONDS": ceiling}):
                outcome = self.tick()
            self.assertEqual(outcome["action"], "worker-unobserved-wait-escalated")
            self.assertIn(f"ceiling {ceiling}s", outcome["reason"])
        self.assertEqual(self._operator_escalations(), 1)

    def test_runtime_inventory_failure_is_degraded_not_a_head_death(self) -> None:
        self.start_dispatcher()
        self.tick()
        self.host.worker_status_error = HostError("orca terminal list failed")

        result = self.tick()

        self.assertEqual(result["action"], "worker-runtime-unavailable")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")

    def test_runtime_inventory_failure_still_bounds_the_wait(self) -> None:
        """S1-4: an Orca outage over a recently-healthy head never reclaims, but escalates.

        The old test expected a ceiling respawn even though the last real observation
        said HealthyQuiet -- exactly the kill-on-a-clock the plan forbids. The guard
        makes destruction unreachable for an unobservable head, so once the outer
        ceiling elapses with no readable evidence the tick escalates to the OPERATOR
        instead: a durable comment plus a degraded outcome, head untouched. The wait is
        bounded by escalation, not by replacement.
        """
        self.start_dispatcher()
        self.tick()
        self.tick()
        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)
        self.host.worker_status_error = HostError("orca terminal list failed")

        result = self.tick()

        # No destructive step: the head stays up and the record keeps its leaf.
        self.assertNotIn("restart_worker", self.host.calls)
        self.assertNotIn("stop_head:worker", self.host.calls)
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        # The bound is operator escalation, visibly degraded telemetry.
        self.assertEqual(result["action"], "worker-unobserved-wait-escalated")
        self.assertEqual(result["status"], "degraded")
        last = self.reader.show("ummanu-510")["comments"][-1]["body"]
        self.assertIn("NOT stopped or replaced", last)
        self.assertIn(f"ceiling {stall_seconds('worker')}s", result["reason"])

    def test_dead_worker_is_respawned_once_then_escalated(self) -> None:
        self.start_dispatcher()
        self.tick()

        waiting = self.tick()
        self.assertEqual(waiting["action"], "waiting-worker-report")

        # The rework worker never came up / died before reporting (secretary-649).
        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)
        respawned = self.tick()

        self.assertEqual(respawned["action"], "worker-respawned")
        self.assertIn("restart_worker", self.host.calls)
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")

        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)
        escalated = self.tick()

        self.assertEqual(escalated["to"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertEqual(self.host.calls.count("restart_worker"), 1, "escalation must not respawn again")

    def test_second_worker_stall_retries_an_unconfirmed_stop_before_blocking(self) -> None:
        self.start_dispatcher()
        self.tick()
        self.assertEqual(self.tick()["action"], "waiting-worker-report")
        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)
        self.assertEqual(self.tick()["action"], "worker-respawned")
        record = self._record_of()
        identity = (record.handle, record.worker_leaf, record.worker_pid_file)
        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)
        self.host.fail_stop_head_reason = "Orca cannot confirm terminal stop"

        refused = self.tick()

        self.assertEqual(refused["action"], "worker-stop-unconfirmed")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        record = self._record_of()
        self.assertEqual((record.handle, record.worker_leaf, record.worker_pid_file), identity)
        self.assertEqual(self.host.calls.count("restart_worker"), 1)
        self.assertEqual(self.host.prepared, ["ummanu-510", "ummanu-510"])
        self.assertEqual(self.host.calls.count("stop_head:worker"), 2)
        self.assertNotIn("stop_workspace", self.host.calls)

        self.host.fail_stop_head_reason = ""
        blocked = self.tick()

        self.assertEqual(blocked["to"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertNotIn("ummanu-510", self.runtime.production_state.load()["records"])
        self.assertEqual(self.host.calls.count("restart_worker"), 1)
        self.assertEqual(self.host.calls.count("stop_head:worker"), 3)

    def test_second_stall_cycle_escalates_again_instead_of_deduping(self) -> None:
        """secretary-654: attempt_id outlives the card and the record is dropped on escalation, so
        an escalation request-id without a per-cycle token repeats on the next stall. TaskWriter
        answers a repeated request-id with success and no mutation, which would leave the tick
        reporting "blocked" while the card sits in in_progress forever."""
        self.start_dispatcher()
        self.tick()

        first = self._stall_worker_wait_to_blocked()
        self.assertEqual(first["to"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")

        self.writer.move(
            role="po",
            actor="operator",
            sprint_override=True,
            sprint_override_reason="the operator moves a card of a reserved project by hand",
            reference="ummanu-510",
            target="ready",
            reason="operator retries the card",
            request_id="po-unblock",
        )
        # Back in progress with no record: the next tick adopts it under the card's constant attempt.
        self.writer.move(
            role="dispatcher",
            actor="dispatcher",
            reference="ummanu-510",
            target="in_progress",
            reason="operator retries the card",
            request_id="dispatcher-restart",
        )
        second = self._stall_worker_wait_to_blocked()

        self.assertEqual(second["to"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        stalls = [
            event["request_id"]
            for event in self.audit_events()
            if event.get("record_type") == "board.protocol_event"
            and event.get("transition", {}).get("target") == "blocked"
            and "worker-wait-stall" in event["request_id"]
        ]
        self.assertEqual(len(set(stalls)), 2, f"escalations must be distinct requests: {stalls}")
        comments = self.reader.show("ummanu-510")["comments"]
        respawns = [c for c in comments if "respawned the worker head" in c["body"]]
        self.assertEqual(len(respawns), 2, "each stall cycle must leave its own respawn trace")

    def test_second_respawn_failure_blocks_the_card_instead_of_deduping(self) -> None:
        """secretary-654: the respawn-failed escalation needs a per-cycle request-id for the same
        reason the stall escalation does. In production attempt_id is a constant per card, so a
        bare attempt-scoped id makes the request-id a pure function of the ref: once committed,
        every later respawn failure on that card dedups into a success with no mutation, the tick
        reports "blocked", and the card sits in in_progress being re-adopted forever."""
        self.start_dispatcher()
        self.tick()

        first = self._stall_worker_wait_to_respawn_failure()
        self.assertEqual(first["status"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")

        self.writer.move(
            role="po",
            actor="operator",
            sprint_override=True,
            sprint_override_reason="the operator moves a card of a reserved project by hand",
            reference="ummanu-510",
            target="ready",
            reason="operator restored the workspace",
            request_id="po-unblock",
        )
        # Back in progress with no record: the next tick adopts it under the card's constant attempt.
        self.writer.move(
            role="dispatcher",
            actor="dispatcher",
            reference="ummanu-510",
            target="in_progress",
            reason="operator restored the workspace",
            request_id="dispatcher-restart",
        )
        second = self._stall_worker_wait_to_respawn_failure()

        self.assertEqual(second["status"], "blocked")
        self.assertEqual(
            self.reader.show("ummanu-510")["state"],
            "blocked",
            "tick reported blocked but the card never moved",
        )
        blocks = [
            event["request_id"]
            for event in self.audit_events()
            if event.get("record_type") == "board.protocol_event"
            and event.get("transition", {}).get("target") == "blocked"
            and "worker-respawn" in event["request_id"]
            and "blocked" in event["request_id"]
        ]
        self.assertEqual(len(set(blocks)), 2, f"escalations must be distinct requests: {blocks}")
        # secretary-1456: a respawn the host never brought a head up for is an infrastructure
        # outcome, and the class is durable on the transition itself.
        self.assertTrue(
            all(bring_up_failure_class(block) == "infrastructure" for block in blocks),
            blocks,
        )
