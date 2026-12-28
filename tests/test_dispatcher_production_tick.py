"""The production tick: claims, reconcile, checkpoint, requeue, sprint suppression, probe and locks."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.dispatcher_runtime_fixtures import DispatcherRuntimeCase
from tests.fakes.dispatcher import FakeCheckpoint, FakePusher, _configure_git_user, git
from tests.integration_setup import require_disposable_board_fixture
from tests.sql_backend_fixtures import PostgresBoard
from ummanu._fsutil import try_file_lock, write_json
from ummanu.checkpoint import CheckpointResult
from ummanu.dispatch.gate import GateResult
from ummanu.dispatch.host_runtime.catalog import InstanceCatalog
from ummanu.dispatch.production import ProbeAbort, _probe_runtime
from ummanu.dispatch.state import attempt_request_id as _attempt_request_id
from ummanu.dispatch.watchdog import pid_file_path, stall_seconds
from ummanu.head_health import HeadReadiness
from ummanu.infra.checkpoint_run import load_checkpoint_state, run_checkpoint
from ummanu.tasks import task_audit_for


def setUpModule() -> None:
    """Confirm this CI shard can build its disposable board seam before tests run."""
    require_disposable_board_fixture(PostgresBoard.shared)


class DispatcherProductionTickTests(DispatcherRuntimeCase, unittest.TestCase):
    """One production tick end to end: claim, reconcile, checkpoint and its guards."""

    def test_production_tick_claims_first_ready_card_deterministically(self) -> None:

        result = self.runtime.production_tick()

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["actions"][0]["step"], "claim")
        self.assertEqual(result["actions"][0]["pilot_ref"], "ummanu-510")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(self.reader.show("ummanu-511")["state"], "ready")
        self.assertEqual(self.host.prepared, ["ummanu-510"])
        payload = self.runtime.production_state.load()
        self.assertEqual(payload["mode"], "production")
        self.assertEqual(list(payload["records"]), ["ummanu-510"])

    def test_production_tick_reconciles_a_record_left_behind_by_a_move_to_issues(self) -> None:
        self.runtime.production_tick()
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.writer.move(
            role="po",
            actor="operator",
            reference="ummanu-510",
            target="issues",
            reason="PO pulled it back out of the cycle",
            request_id="move-to-issues",
        )
        self.host.calls.clear()
        self.host.prepared.clear()

        result = self.runtime.production_tick()

        reconcile_actions = [a for a in result["actions"] if a["step"] == "production-reconcile"]
        self.assertEqual(len(reconcile_actions), 1)
        action = reconcile_actions[0]
        self.assertEqual(action["ref"], "ummanu-510")
        self.assertEqual(action["action"], "record-removed")
        self.assertEqual(action["card_state"], "issues")
        payload = self.runtime.production_state.load()
        self.assertNotIn("ummanu-510", payload["records"])
        # The record owns the live head. It must be stopped before the record can disappear, or a
        # later requeue will open another writer in the same workspace.
        self.assertIn("stop_head:worker", self.host.calls)
        self.assertNotIn("stop_workspace", self.host.calls)
        self.assertEqual(self.host.torn_down, [])
        self.assertNotIn("ummanu-510", self.host.prepared)

    def test_production_reconcile_keeps_record_when_head_stop_is_unconfirmed(self) -> None:
        self.runtime.production_tick()
        self.writer.move(
            role="po",
            actor="operator",
            reference="ummanu-510",
            target="blocked",
            reason="park it",
            request_id="move-to-blocked-stop-refused",
        )
        self.host.fail_stop_head_reason = "orca terminal close failed"

        result = self.runtime.production_tick()

        actions = [a for a in result["actions"] if a["step"] == "production-reconcile"]
        self.assertEqual([a["action"] for a in actions], ["head-stop-unconfirmed"])
        self.assertEqual(result["status"], "degraded")
        self.assertIn("ummanu-510", self.runtime.production_state.load()["records"])

    def test_production_requeue_stops_previous_head_before_claiming_again(self) -> None:
        self.runtime.production_tick()
        self.writer.move(
            role="po",
            actor="operator",
            reference="ummanu-510",
            target="ready",
            reason="replace the active attempt",
            request_id="production-fast-requeue",
        )
        self.host.calls.clear()

        result = self.runtime.production_tick()

        claim = [a for a in result["actions"] if a.get("step") == "claim"]
        self.assertEqual(len(claim), 1)
        self.assertIn("stop_head:worker", self.host.calls, result)
        self.assertNotIn("stop_workspace", self.host.calls, result)
        self.assertEqual(self.host.prepared.count("ummanu-510"), 2)

    def test_fresh_claim_does_not_fabricate_identity_for_a_legacy_pid_file(self) -> None:
        pid_file = Path(pid_file_path("worker", "ummanu-510"))
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        process = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: process.poll() is None and (process.kill(), process.wait()))
        pid_file.write_text(str(process.pid), encoding="utf-8")

        result = self.runtime.production_tick()

        claim = [a for a in result["actions"] if a.get("step") == "claim"]
        self.assertEqual([a.get("status") for a in claim], ["ok"])
        self.assertNotIn("stop_workspace", self.host.calls)
        self.assertEqual(self.host.prepared, ["ummanu-510"])

    def test_fresh_claim_never_stops_an_unbound_live_heartbeat(self) -> None:
        self.host._write_head_pid("worker", "ummanu-510", run_id="foreign-run")

        result = self.runtime.production_tick()

        claim = [a for a in result["actions"] if a.get("step") == "claim"]
        self.assertEqual([a["action"] for a in claim], ["orphan-worker-heartbeat-unbound"])
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(self.host.prepared, [])
        self.assertNotIn("stop_workspace", self.host.calls)
        self.assertIn("ummanu-510", self.runtime.production_state.load()["records"])

    def test_production_tick_stops_respawn_started_after_po_parked_the_card(self) -> None:
        self.runtime.production_tick()
        payload = self.runtime.production_state.load()
        record = payload["records"]["ummanu-510"]
        stale = time.time() - stall_seconds("worker") - 60
        record["worker_started_at"] = stale
        record["worker_progress_at"] = stale
        self.runtime.production_state.save(payload)
        self.host.worker_status_result = {
            "known": True,
            "live": False,
            "reason": "missing-terminal",
        }
        real_show = self.reader.show
        raced = {"done": False}

        def show_then_park(reference: str):
            task = real_show(reference)
            if reference == "ummanu-510" and not raced["done"]:
                raced["done"] = True
                self.writer.move(
                    role="po",
                    actor="operator",
                    reference=reference,
                    target="blocked",
                    reason="park after the active reread",
                    request_id="park-during-active-tick",
                )
            return task

        with mock.patch.object(self.reader, "show", side_effect=show_then_park):
            result = self.runtime.production_tick()

        actions = [a for a in result["actions"] if a.get("ref") == "ummanu-510"]
        self.assertEqual(actions, [])
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")

        result = self.runtime.production_tick()

        actions = [a for a in result["actions"] if a.get("ref") == "ummanu-510"]
        self.assertEqual([a["action"] for a in actions], ["record-removed"])
        self.assertIn("stop_head:worker", self.host.calls)
        self.assertNotIn("stop_workspace", self.host.calls)
        self.assertNotIn("ummanu-510", self.runtime.production_state.load()["records"])

    def test_production_tick_does_not_reconcile_a_card_that_races_back_to_in_progress(self) -> None:
        # secretary-755 reviewer finding: `active_refs` is a snapshot taken at the top of the
        # tick, before reconciliation runs. If the card leaves the cycle and returns between that
        # snapshot and the moment reconciliation asks the board directly, the ref is missing from
        # the snapshot even though the card is live again. Only the state fetched immediately
        # before removal may decide the record is orphaned.
        self.runtime.production_tick()
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        # This race concerns an execution card already in the dispatcher cycle. It is not an
        # card the PO moved back to the Issues backlog.
        self.board.save_metadata(12, record_type="task")

        self.writer.move(
            role="po",
            actor="operator",
            reference="ummanu-510",
            target="issues",
            reason="PO pulled it back out of the cycle",
            request_id="move-to-issues-race",
        )
        self.host.calls.clear()
        self.host.prepared.clear()

        real_show = self.reader.show
        raced = {"done": False}

        def racing_show(reference: str):
            if reference == "ummanu-510" and not raced["done"]:
                raced["done"] = True
                self.writer.move(
                    role="po",
                    actor="operator",
                    reference="ummanu-510",
                    target="ready",
                    reason="PO put it right back before the tick finished looking",
                    request_id="move-back-to-ready-race",
                )
                self.writer.move(
                    role="dispatcher",
                    actor="dispatcher",
                    reference="ummanu-510",
                    target="in_progress",
                    reason="claimed again before the tick finished looking",
                    request_id="move-back-to-in-progress-race",
                )
            return real_show(reference)

        with mock.patch.object(self.reader, "show", side_effect=racing_show):
            result = self.runtime.production_tick()

        reconcile_actions = [a for a in result["actions"] if a["step"] == "production-reconcile"]
        self.assertEqual(reconcile_actions, [])
        payload = self.runtime.production_state.load()
        self.assertIn("ummanu-510", payload["records"])
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")

    def test_production_tick_stamps_last_reconciled_at_distinctly_from_last_tick_finished_at(self) -> None:
        # secretary-755 reviewer finding: `last_tick_finished_at` predates reconciliation and is
        # stamped by every tick regardless of dispatcher version, so it cannot serve as evidence
        # that this tick's code actually ran the new reconciliation pass.
        self.assertNotIn("last_reconciled_at", self.runtime.production_state.load())

        self.runtime.production_tick()

        payload = self.runtime.production_state.load()
        self.assertIsInstance(payload.get("last_reconciled_at"), str)
        self.assertTrue(payload["last_reconciled_at"])

    def test_production_tick_leaves_in_progress_and_validate_records_intact(self) -> None:
        self.runtime.production_tick()
        self.assertEqual(list(self.runtime.production_state.load()["records"]), ["ummanu-510"])

        result = self.runtime.production_tick()

        reconcile_actions = [a for a in result["actions"] if a["step"] == "production-reconcile"]
        self.assertEqual(reconcile_actions, [])
        self.assertIn("ummanu-510", self.runtime.production_state.load()["records"])

    def test_production_tick_closes_a_divergence_once_its_card_leaves_the_active_cycle(self) -> None:
        self.runtime.production_state.save(
            {
                "version": 1,
                "mode": "production",
                "phase": "production",
                "owner": "ummanu-pilot",
                "records": {},
                "controlled_divergences": [
                    {
                        "id": "div_stale0000000000",
                        "at": "2026-07-01T00:00:00Z",
                        "attempt_id": "attempt-old",
                        "pilot_ref": "ummanu-510",
                        "step": "production-recovery",
                        "reason": "active_claim_mismatch",
                        "expected": {},
                        "actual": {},
                        "details": ["worker"],
                        # No "status" field: a pre-existing divergence from before this field existed.
                    },
                ],
            }
        )
        self.writer.move(
            role="po",
            actor="operator",
            reference="ummanu-510",
            target="issues",
            reason="PO pulled it back out of the cycle",
            request_id="move-to-issues-2",
        )

        result = self.runtime.production_tick()

        reconcile_actions = [a for a in result["actions"] if a["step"] == "production-reconcile"]
        closed = [a for a in reconcile_actions if a["action"] == "divergences-closed"]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["divergence_ids"], ["div_stale0000000000"])
        payload = self.runtime.production_state.load()
        divergence = payload["controlled_divergences"][0]
        self.assertEqual(divergence["status"], "closed")
        self.assertIn("closed_at", divergence)
        self.assertIn("closed_reason", divergence)

    def test_production_tick_does_not_close_a_divergence_while_its_card_is_still_active(self) -> None:
        self.runtime.production_state.save(
            {
                "version": 1,
                "mode": "production",
                "phase": "production",
                "owner": "ummanu-pilot",
                "records": {},
                "controlled_divergences": [
                    {
                        "id": "div_live00000000000",
                        "at": "2026-07-01T00:00:00Z",
                        "attempt_id": "attempt-old",
                        "pilot_ref": "ummanu-510",
                        "step": "production-recovery",
                        "reason": "active_claim_mismatch",
                        "expected": {},
                        "actual": {},
                        "details": ["worker"],
                        "status": "open",
                    },
                ],
            }
        )
        self.writer.move(
            role="dispatcher",
            actor="dispatcher",
            reference="ummanu-510",
            target="in_progress",
            reason="claimed elsewhere",
            request_id="move-to-in-progress",
        )

        self.runtime.production_tick()

        payload = self.runtime.production_state.load()
        divergence = payload["controlled_divergences"][0]
        self.assertEqual(divergence["status"], "open")

    def test_checkpoint_run_writes_its_own_state(self) -> None:
        self.runtime.checkpoint = FakeCheckpoint(
            CheckpointResult(status="committed", commit="abc123", board_cards=2)
        )

        result = run_checkpoint(self.runtime)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["checkpoint"]["status"], "committed")
        self.assertEqual(result["checkpoint"]["commit"], "abc123")
        payload = load_checkpoint_state(self.runtime.data_dir)
        self.assertEqual(payload["checkpoint"]["commit"], "abc123")

    def test_blocked_checkpoint_does_not_degrade_the_tick(self) -> None:
        self.runtime.checkpoint = FakeCheckpoint(
            CheckpointResult(status="blocked", reason="secret detected in state/board/cards.ndjson")
        )
        checkpoint = run_checkpoint(self.runtime)
        self.assertEqual(checkpoint["status"], "failed")
        self.assertEqual(checkpoint["checkpoint"]["status"], "blocked")
        self.assertIn("secret detected", checkpoint["checkpoint"]["reason"])
        result = self.runtime.production_tick()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["actions"][0]["step"], "claim")
        self.assertNotIn("checkpoint", result)
        telemetry = self.runtime.production_state.load()["tick_telemetry"]["last"]
        self.assertTrue(telemetry["healthy"])
        self.assertEqual(telemetry["degradations"], [])
        self.assertNotIn("checkpoint", telemetry["phases"])

    def test_checkpoint_run_pushes_and_carries_the_push_state_forward(self) -> None:
        self.runtime.checkpoint = FakeCheckpoint(CheckpointResult(status="unchanged", board_cards=2))
        pusher = FakePusher({"status": "pushed", "last_push_commit": "abc123"})
        self.runtime.checkpoint_push = pusher

        result = run_checkpoint(self.runtime)

        self.assertEqual(result["checkpoint_push"]["status"], "pushed")
        payload = load_checkpoint_state(self.runtime.data_dir)
        self.assertEqual(payload["checkpoint_push"]["last_push_commit"], "abc123")

        run_checkpoint(self.runtime)
        # The window lives in state, so a sub-five-minute run neither prepares
        # another snapshot nor contacts the remote.
        self.assertEqual(len(pusher.calls), 1)

    def test_runtime_without_checkpoint_keeps_a_due_push_benign(self) -> None:
        """The constrained runtime seam still permits its pre-cadence push-only path."""
        self.runtime.checkpoint_push = FakePusher({"status": "pushed", "last_push_commit": "abc123"})

        result = run_checkpoint(self.runtime)

        self.assertEqual(result["status"], "ok")
        self.assertNotIn("checkpoint", result)
        self.assertEqual(result["checkpoint_push"]["status"], "pushed")

    def test_failed_push_is_reported_by_the_checkpoint_owner(self) -> None:
        self.runtime.checkpoint = FakeCheckpoint(CheckpointResult(status="unchanged", board_cards=2))
        self.runtime.checkpoint_push = FakePusher(
            {"status": "failed", "reason": "could not resolve host github.com", "failures": 3}
        )

        result = run_checkpoint(self.runtime)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["checkpoint_push"]["status"], "failed")
        self.assertEqual(result["checkpoint_push"]["failures"], 3)

    def test_push_crash_is_contained_and_still_closes_its_window(self) -> None:
        self.runtime.checkpoint = FakeCheckpoint(CheckpointResult(status="unchanged", board_cards=2))
        self.runtime.checkpoint_push = FakePusher(RuntimeError("ssh agent is gone"))

        result = run_checkpoint(self.runtime)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["checkpoint_push"]["status"], "failed")
        self.assertIn("ssh agent is gone", result["checkpoint_push"]["reason"])
        self.assertGreater(result["checkpoint_push"]["attempted_epoch"], 0)

    def test_production_observe_reports_checkpoint_freshness(self) -> None:
        self.runtime.checkpoint = FakeCheckpoint(
            CheckpointResult(status="blocked", reason="task audit has 1 unresolved pending record(s)")
        )
        self.runtime.checkpoint_push = FakePusher(
            {
                "status": "diverged",
                "reason": "remote origin/main is at deadbeef0000",
                "remote_diverged": True,
            }
        )
        run_checkpoint(self.runtime)

        observed = self.runtime.production_observe()

        self.assertEqual(observed["checkpoint"]["push_status"], "skipped")
        self.assertFalse(observed["checkpoint"]["remote_diverged"])
        self.assertIn("remote push withheld", observed["checkpoint"]["push_reason"])
        self.assertIn("unresolved pending", observed["checkpoint"]["blocked_reason"])

    def test_checkpoint_crash_is_contained_in_the_checkpoint_result(self) -> None:
        self.runtime.checkpoint = FakeCheckpoint(RuntimeError("git is gone"))

        result = run_checkpoint(self.runtime)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["checkpoint"]["status"], "blocked")
        self.assertIn("git is gone", result["checkpoint"]["reason"])

    def test_checkpoint_cadence_skips_sub_five_minute_runs_without_contacting_git_or_remote(self) -> None:
        """The one-minute timer cycle still runs while export work stays quiet."""
        clock = [1_000.0]
        checkpoint = FakeCheckpoint(CheckpointResult(status="unchanged", board_cards=2))
        pusher = FakePusher({"status": "unchanged", "last_push_commit": "abc123"})
        pusher._clock = lambda: clock[0]
        self.runtime.checkpoint = checkpoint
        self.runtime.checkpoint_push = pusher

        run_checkpoint(self.runtime)
        for minute in range(1, 5):
            clock[0] = 1_000.0 + minute * 60
            result = run_checkpoint(self.runtime)
            self.assertEqual(result["checkpoint"]["status"], "skipped")

        self.assertEqual(checkpoint.calls, 1)
        self.assertEqual(len(pusher.calls), 1)
        clock[0] = 1_300.0
        run_checkpoint(self.runtime)
        self.assertEqual(checkpoint.calls, 2)

    def test_checkpoint_failure_retries_before_the_next_cadence_deadline_and_withholds_push(self) -> None:
        clock = [1_000.0]
        checkpoint = FakeCheckpoint(CheckpointResult(status="blocked", reason="audit pending"))
        pusher = FakePusher({"status": "pushed", "last_push_commit": "abc123"})
        pusher._clock = lambda: clock[0]
        self.runtime.checkpoint = checkpoint
        self.runtime.checkpoint_push = pusher

        first = run_checkpoint(self.runtime)
        self.assertEqual(first["checkpoint"]["status"], "blocked")
        self.assertEqual(first["checkpoint_push"]["status"], "skipped")
        self.assertEqual(pusher.calls, [])
        payload = load_checkpoint_state(self.runtime.data_dir)
        self.assertTrue(payload["checkpoint"]["retry_pending"])
        self.assertNotIn("last_success_epoch", payload["checkpoint"])

        checkpoint.outcome = CheckpointResult(status="unchanged", board_cards=2)
        clock[0] += 60
        second = run_checkpoint(self.runtime)
        self.assertEqual(second["checkpoint"]["status"], "unchanged")
        self.assertEqual(checkpoint.calls, 2)
        self.assertEqual(len(pusher.calls), 1)
        payload = load_checkpoint_state(self.runtime.data_dir)
        self.assertFalse(payload["checkpoint"]["retry_pending"])
        self.assertNotIn("last_failure_reason", payload["checkpoint"])

    def test_clock_rollback_and_due_remote_window_each_force_a_fresh_preparation(self) -> None:
        clock = [1_000.0]
        checkpoint = FakeCheckpoint(CheckpointResult(status="unchanged", board_cards=2))
        pusher = FakePusher({"status": "unchanged", "last_push_commit": "abc123"})
        pusher._clock = lambda: clock[0]
        self.runtime.checkpoint = checkpoint
        self.runtime.checkpoint_push = pusher

        run_checkpoint(self.runtime)
        clock[0] = 990.0
        run_checkpoint(self.runtime)
        self.assertEqual(checkpoint.calls, 2, "a rollback cannot park checkpointing")

        # The ordinary deadline is still in the future, but a deliberately due
        # remote window gets a newly prepared snapshot in this same run.
        payload = load_checkpoint_state(self.runtime.data_dir)
        payload["checkpoint_push"]["attempted_epoch"] = -900.0
        write_json(self.runtime.data_dir / "dispatcher" / "checkpoint-state.json", payload)
        clock[0] = 1_100.0
        result = run_checkpoint(self.runtime)
        self.assertEqual(checkpoint.calls, 3)
        self.assertEqual(result["checkpoint_push"]["status"], "unchanged")
        self.assertEqual(len(pusher.calls), 3)

    def test_older_checkpoint_payload_is_due_on_its_first_independent_run(self) -> None:
        checkpoint = FakeCheckpoint(CheckpointResult(status="unchanged", board_cards=2))
        self.runtime.checkpoint = checkpoint
        self.runtime.production_state.save(
            {
                "version": 1,
                "mode": "production",
                "phase": "production",
                "owner": "ummanu-pilot",
                "records": {},
                "checkpoint": {"status": "committed", "at": "2026-09-12T00:00:00Z"},
            }
        )

        run_checkpoint(self.runtime)

        self.assertEqual(checkpoint.calls, 1)
        self.assertIn("last_success_epoch", load_checkpoint_state(self.runtime.data_dir)["checkpoint"])

    def test_production_tick_repeat_does_not_launch_second_workspace(self) -> None:
        self.runtime.production_tick()

        result = self.runtime.production_tick()

        self.assertEqual(result["actions"][0]["action"], "waiting-worker-report")
        self.assertEqual(self.host.prepared, ["ummanu-510"])
        claim_events = [
            event
            for event in self.audit_events()
            if event.get("record_type") == "board.protocol_event"
            and (event.get("transition") or {}).get("target") == "in_progress"
        ]
        self.assertEqual(len(claim_events), 1)

    def test_production_requeue_after_failed_rework_requires_the_preserved_workspace(self) -> None:
        """A fresh production attempt must retain the failed rework's resume provenance."""
        self.observed_sprint()
        self.runtime.production_tick()
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="ready for review",
            request_id=self._worker_report_request_id(),
        )
        self.assertEqual(self.runtime.production_tick()["actions"][0]["to"], "ci")
        self.assertEqual(self.runtime.production_tick()["actions"][0]["action"], "review-started")
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="red",
            body="fix the outage regression\nOpen blockers: BLOCKER-fixture",
            request_id=self._review_verdict_request_id("red"),
        )
        self.assertEqual(self.runtime.production_tick()["actions"][0]["to"], "assessment")
        self._decide("rework", request_id="production-decision-rework")
        self.host.fail_restart_reason = "terminal service unavailable"
        blocked = self.runtime.production_tick()
        self.assertEqual(blocked["actions"][0]["reason"], "rework bring-up failed")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")

        self.writer.move(
            role="po",
            actor="operator",
            sprint_override=True,
            sprint_override_reason="the operator moves a card of a reserved project by hand",
            reference="ummanu-510",
            target="ready",
            reason="retry after infrastructure outage",
            request_id="production-requeue-missing-workspace",
        )
        self.host.fail_restart_reason = ""
        self.host.fail_prepare_reason = "resume workspace is missing"
        retry = self.runtime.production_tick()

        self.assertEqual(retry["actions"][0]["status"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertEqual(self.host.prepare_requires_existing, [False, True])

    def test_production_requeue_after_failed_gate_rework_preserves_workspace_provenance(self) -> None:
        """A failed gate rework resumes the same committed and dirty worker checkout."""
        self.runtime.production_tick()
        workspace = self.data_dir / "workspaces" / "ummanu-510-pilot"
        git(workspace, "init", "-q")
        _configure_git_user(workspace)
        (workspace / "kept.py").write_text("committed = True\n", encoding="utf-8")
        git(workspace, "add", "kept.py")
        git(workspace, "commit", "-qm", "preserved worker commit")
        commit = git(workspace, "rev-parse", "HEAD")
        (workspace / "wip.py").write_text("uncommitted = True\n", encoding="utf-8")
        git(workspace, "add", "wip.py")

        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="ready for validation",
            request_id=self._worker_report_request_id(),
        )
        self.assertEqual(self.runtime.production_tick()["actions"][0]["to"], "ci")
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self.host.fail_restart_reason = "terminal service unavailable"
        blocked = self.runtime.production_tick()

        self.assertEqual(blocked["actions"][0]["reason"], "rework bring-up failed")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")

        self.writer.move(
            role="po",
            actor="operator",
            reference="ummanu-510",
            target="ready",
            reason="retry preserved gate workspace after infrastructure outage",
            request_id="production-requeue-gate-workspace",
        )
        self.host.fail_restart_reason = ""
        self.host.fail_prepare_reason = "resume workspace is missing"
        retry = self.runtime.production_tick()

        self.assertEqual(retry["actions"][0]["status"], "blocked")
        self.assertEqual(self.host.prepare_requires_existing, [False, True])
        self.assertEqual(git(workspace, "rev-parse", "HEAD"), commit)
        self.assertEqual(git(workspace, "diff", "--cached", "--name-only"), "wip.py")

    def test_a_requeue_after_a_failed_merge_gate_rework_keeps_the_workspace(self) -> None:
        """A retry gives a failed merge-gate rework a new claim and its old checkout."""
        self.start_dispatcher()
        self.tick()
        first_attempt = self.runtime.production_state.load()["attempt_id"]
        workspace = self.data_dir / "workspaces" / "ummanu-510-pilot"
        git(workspace, "init", "-q")
        _configure_git_user(workspace)
        (workspace / "kept.py").write_text("committed = True\n", encoding="utf-8")
        git(workspace, "add", "kept.py")
        git(workspace, "commit", "-qm", "preserved worker commit")
        commit = git(workspace, "rev-parse", "HEAD")
        (workspace / "wip.py").write_text("uncommitted = True\n", encoding="utf-8")
        git(workspace, "add", "wip.py")

        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="ready for validation",
            request_id=self._worker_report_request_id(),
        )
        self.assertEqual(self.tick()["to"], "ci")
        self.host.gate_results = [GateResult("green", "pre-review green"), GateResult("red", "merge red")]
        self.assertEqual(self.tick()["action"], "review-started")
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="green",
            request_id="pilot-review-green-before-merge-gate-red",
        )
        self.host.fail_restart_reason = "terminal service unavailable"
        blocked = self.tick()

        self.assertEqual(blocked["reason"], "rework bring-up failed")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")

        self.writer.move(
            role="po",
            actor="operator",
            sprint_override=True,
            sprint_override_reason="the operator moves a card of a reserved project by hand",
            reference="ummanu-510",
            target="ready",
            reason="retry preserved merge-gate workspace after infrastructure outage",
            request_id="pilot-requeue-merge-gate-workspace",
        )
        self.host.fail_restart_reason = ""
        retried = self.tick()

        self.assertEqual(retried["status"], "ok")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(self.host.prepare_requires_existing, [False, True])
        self.assertNotEqual(self.runtime.production_state.load()["attempt_id"], first_attempt)
        self.assertEqual(git(workspace, "rev-parse", "HEAD"), commit)
        self.assertEqual(git(workspace, "diff", "--cached", "--name-only"), "wip.py")

    def test_production_scan_skips_project_with_active_code_task(self) -> None:
        self.board.move(12, "in_progress")
        self.board.save_metadata(12,
            {
                "claim": "ummanu-510-pilot",
                "resolved_head": "codex",
                "resolved_review_head": "codex-reviewer",
            }
        )
        self.board.add_card(
            14,
            "other-1",
            state="ready",
            title="Other project",
            description="other spec",
            position=3,
            created=1720000000,
            project=None,
            metadata={"project": "other", "task_type": "code", "slug": "other"},
        )

        result = self.runtime.production_tick()

        claimed = next(action for action in result["actions"] if action.get("step") == "claim")
        self.assertEqual(claimed["pilot_ref"], "other-1")
        self.assertEqual(self.reader.show("ummanu-511")["state"], "ready")
        self.assertEqual(self.reader.show("other-1")["state"], "in_progress")
        self.assertEqual(claimed["skipped_ready"][0]["ref"], "ummanu-511")
        self.assertEqual(
            claimed["skipped_ready"][0]["reason"],
            "waiting for a code slot of project ummanu (code_concurrency 1): ummanu-510",
        )

    def test_a_project_code_concurrency_of_two_claims_a_second_code_card(self) -> None:
        self.board.move(12, "in_progress")
        self.board.save_metadata(12, {"claim": "ummanu-510-pilot", "resolved_head": "codex"})
        self.runtime.catalog.code_caps["ummanu"] = 2

        result = self.runtime.production_tick()

        claimed = next(action for action in result["actions"] if action.get("step") == "claim")
        self.assertEqual(claimed["pilot_ref"], "ummanu-511")
        self.assertEqual(self.reader.show("ummanu-511")["state"], "in_progress")

    # A blocked card suppresses claims in its own sprint and its own project, and nowhere else
    # (secretary-1047). The helpers below build the two-open-sprint installation the pilot setting
    # admits, and the one card state a tick genuinely ends as `blocked` without a mock.

    def test_a_blocked_card_suppresses_claims_in_its_own_sprint_only(self) -> None:
        self.admit_open_sprints("sprint:a", "sprint:b")
        self.blocking_pilot_card(sprint="sprint:a")
        self.board.save_metadata(13, sprint_ref="sprint:a")
        self.add_ready_card(14, "other-1", project="other", sprint="sprint:b")

        result = self.runtime.production_tick()

        self.assertEqual(
            [action["status"] for action in result["actions"] if action.get("step") == "production-recovery"],
            ["blocked"],
        )
        claimed = next(action for action in result["actions"] if action.get("step") == "claim")
        self.assertEqual(claimed["pilot_ref"], "other-1")
        self.assertEqual(self.reader.show("other-1")["state"], "in_progress")
        self.assertEqual(self.reader.show("ummanu-511")["state"], "ready")
        self.assertEqual(
            claimed["skipped_ready"],
            [
                {
                    "ref": "ummanu-511",
                    "reason": "this sprint has a card blocked in this cycle",
                }
            ],
        )

    def test_a_blocked_card_suppresses_claims_in_its_own_project(self) -> None:
        """Its sprint is otherwise healthy, and a card sharing only the project still waits."""
        self.admit_open_sprints("sprint:a", "sprint:b")
        self.blocking_pilot_card(sprint="sprint:a")
        # No sprint link: the project is the only thing this card shares with the blocked one.
        self.board.save_metadata(13, {"sprint_ref": ""})
        self.add_ready_card(14, "other-1", project="other", sprint="sprint:b")

        result = self.runtime.production_tick()

        claimed = next(action for action in result["actions"] if action.get("step") == "claim")
        self.assertEqual(claimed["pilot_ref"], "other-1")
        self.assertEqual(self.reader.show("ummanu-511")["state"], "ready")
        self.assertEqual(
            claimed["skipped_ready"],
            [
                {
                    "ref": "ummanu-511",
                    "reason": "this project has a card blocked in this cycle",
                }
            ],
        )

    def test_a_blocked_card_with_no_sprint_still_suppresses_claims_in_its_project(self) -> None:
        self.admit_open_sprints("sprint:b")
        self.blocking_pilot_card()
        self.board.save_metadata(13, {"sprint_ref": ""})
        self.add_ready_card(14, "other-1", project="other", sprint="sprint:b")

        result = self.runtime.production_tick()

        claimed = next(action for action in result["actions"] if action.get("step") == "claim")
        self.assertEqual(claimed["pilot_ref"], "other-1")
        self.assertEqual(self.reader.show("ummanu-511")["state"], "ready")
        self.assertEqual(
            claimed["skipped_ready"][0]["reason"], "this project has a card blocked in this cycle"
        )

    def test_a_blocked_card_stops_the_single_open_sprint_as_before(self) -> None:
        self.admit_open_sprints("sprint:a")
        self.blocking_pilot_card(sprint="sprint:a")
        self.board.save_metadata(13, sprint_ref="sprint:a")

        result = self.runtime.production_tick()

        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertEqual(self.reader.show("ummanu-511")["state"], "ready")
        self.assertEqual([action for action in result["actions"] if action.get("step") == "claim"], [])
        self.assertNotIn("prepare_worker", self.host.calls)

    def test_production_scan_continues_after_unready_resource(self) -> None:
        self.runtime.catalog.worker_head = (  # type: ignore[method-assign]
            lambda task: "claude-opus" if task["ref"] == "ummanu-510" else "codex"
        )

        def readiness(head: str) -> HeadReadiness:
            if head == "claude-opus":
                return HeadReadiness("claude-sub", "unauthenticated", "claude login expired", 1.0)
            return HeadReadiness("openai-sub", "ready", "resource is ready", 1.0)

        self.runtime.head_readiness = readiness
        result = self.runtime.production_tick()

        claimed = next(action for action in result["actions"] if action.get("step") == "claim")
        self.assertEqual(claimed["pilot_ref"], "ummanu-511")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ready")
        self.assertEqual(self.reader.show("ummanu-511")["state"], "in_progress")
        self.assertEqual(
            claimed["skipped_ready"][0],
            {"ref": "ummanu-510", "reason": "claude login expired"},
        )

    def test_production_scan_continues_after_a_refused_failover(self) -> None:
        """secretary-1165, second round. A claim-skip is about the card in front of the scan and
        says nothing about the ones behind it. The refusal to review a card with its own author is
        a claim-skip like any other, and a Ready pass that ended on it would reproduce the failure
        this card exists to remove — a dead resource stopping work that had somewhere to go — one
        layer up, at queue scale, every tick for as long as the resource stays dead.
        """
        self.catalog.profiles["codex"] = dict(self.catalog.profiles["codex"], fallback=["claude-default"])
        self.catalog.profiles["codex-reviewer"] = dict(
            self.catalog.profiles["codex-reviewer"], fallback=["claude-opus"]
        )
        # The pilot pins its worker onto the live family by hand — an ordinary hard-card override —
        # so only its reviewer fails over, straight onto the head its own worker is already on.
        self.board.save_metadata(12, head="claude-opus")

        def readiness(head: str) -> HeadReadiness:
            resource = str(self.catalog.profiles.get(head, {}).get("resource") or "openai-sub")
            if resource == "openai-sub":
                return HeadReadiness(resource, "exhausted", "resource quota is spent", 1.0)
            return HeadReadiness(resource, "ready", "probe succeeded", 1.0)

        self.runtime.head_readiness = readiness
        result = self.runtime.production_tick()

        claimed = next(action for action in result["actions"] if action.get("step") == "claim")
        self.assertEqual(claimed["pilot_ref"], "ummanu-511")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ready")
        self.assertEqual(self.reader.show("ummanu-511")["state"], "in_progress")
        self.assertEqual(claimed["skipped_ready"][0]["ref"], "ummanu-510")
        self.assertIn(
            "worker and reviewer on the same head claude-opus",
            claimed["skipped_ready"][0]["reason"],
        )

    def test_unknown_worker_does_not_stop_the_ready_scan(self) -> None:
        self.board.save_metadata(12, head="retired-worker")
        self._assert_unknown_head_skipped("retired-worker")

    def test_unknown_reviewer_does_not_stop_the_ready_scan(self) -> None:
        self.board.save_metadata(12, review_head="retired-reviewer")
        self._assert_unknown_head_skipped("retired-reviewer")

    def _assert_unknown_head_skipped(self, missing: str) -> None:
        # Unlike the fixture catalogue, the installed catalogue resolves overrides against its profiles.
        catalog = object.__new__(InstanceCatalog)
        catalog._heads = {"profiles": self.catalog.profiles, "role_defaults": self.catalog.role_defaults}
        self.catalog.worker_head = catalog.worker_head
        self.catalog.review_head = catalog.review_head

        result = self.runtime.production_tick()

        claims = [action for action in result["actions"] if action.get("step") == "claim"]
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(len(claims), 1, result)
        claimed = claims[0]
        self.assertEqual(claimed["pilot_ref"], "ummanu-511")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ready")
        self.assertEqual(self.reader.show("ummanu-511")["state"], "in_progress")
        self.assertEqual([skip["ref"] for skip in claimed["skipped_ready"]], ["ummanu-510"])
        self.assertIn(missing, claimed["skipped_ready"][0]["reason"])

    def test_production_scan_continues_after_a_dead_chain(self) -> None:
        """The other claim-skip, at the same level: nothing launchable anywhere for the first card
        must not cost the second card its tick either."""
        self.runtime.catalog.worker_head = (  # type: ignore[method-assign]
            lambda task: "claude-opus" if task["ref"] == "ummanu-510" else "codex"
        )
        self.catalog.profiles["claude-opus"] = dict(
            self.catalog.profiles["claude-opus"], fallback=["claude-default"]
        )

        def readiness(head: str) -> HeadReadiness:
            resource = str(self.catalog.profiles.get(head, {}).get("resource") or "openai-sub")
            if resource == "claude-sub":
                return HeadReadiness(resource, "exhausted", "resource quota is spent", 1.0)
            return HeadReadiness(resource, "ready", "probe succeeded", 1.0)

        self.runtime.head_readiness = readiness
        result = self.runtime.production_tick()

        claimed = next(action for action in result["actions"] if action.get("step") == "claim")
        self.assertEqual(claimed["pilot_ref"], "ummanu-511")
        self.assertEqual(self.reader.show("ummanu-511")["state"], "in_progress")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ready")
        self.assertIn("claude-default on claude-sub is exhausted", claimed["skipped_ready"][0]["reason"])

    def test_production_scan_skips_ready_steward_report(self) -> None:
        self.board.save_metadata(12, steward_report="1")

        result = self.runtime.production_tick()

        claimed = next(action for action in result["actions"] if action.get("step") == "claim")
        self.assertEqual(claimed["pilot_ref"], "ummanu-511")
        self.assertEqual(claimed["skipped_ready"][0]["reason"], "steward report is not claimable")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ready")

    def test_production_tick_contains_unexpected_card_exception(self) -> None:
        self.board.move(12, "in_progress")
        original_tick_task = self.runtime._tick_task

        def fail_once(task, records, payload, attempt_id):
            if task["ref"] == "ummanu-510":
                raise KeyError("bad card")
            return original_tick_task(task, records, payload, attempt_id)

        self.runtime._tick_task = fail_once  # type: ignore[method-assign]

        result = self.runtime.production_tick()

        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["errors"][0]["ref"], "ummanu-510")
        self.assertEqual(result["errors"][0]["code"], "unexpected_error")
        self.assertEqual(result["errors"][0]["message"], "KeyError")

    def test_probe_reports_the_claim_the_next_tick_would_make(self) -> None:

        result = self.runtime.production_probe()

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["step"], "production-probe")
        self.assertEqual(result["ready"], ["ummanu-510", "ummanu-511"])
        claim = [entry for entry in result["would"] if entry["operation"] == "claim"]
        self.assertEqual(claim[0]["detail"]["ref"], "ummanu-510")

    def test_probe_leaves_the_board_state_and_host_untouched(self) -> None:
        before = self.runtime.production_state.load()

        self.runtime.production_probe()

        self.assertFalse(any(call[0] == "saveTaskMetadata" for call in self.board.calls))
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ready")
        self.assertEqual(self.host.prepared, [])
        self.assertEqual(self.runtime.production_state.load(), before)

    def test_probe_fails_the_same_guard_the_real_tick_fails(self) -> None:
        self.runtime.production_state.save(
            {
                "version": 1,
                "mode": "production",
                "phase": "production",
                "owner": "another-dispatcher",
                "records": {},
            }
        )

        result = self.runtime.production_probe()

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["step"], "production-probe")
        self.assertIn("ownership fence", result["reason"])

    def test_probe_is_blocked_while_a_real_tick_holds_the_singleton_lock(self) -> None:
        lock = self.runtime.production_state.tick_lock
        lock.parent.mkdir(parents=True, exist_ok=True)
        with try_file_lock(lock) as acquired:
            self.assertTrue(acquired)
            result = self.runtime.production_probe()

        self.assertEqual(result["status"], "blocked")
        self.assertIn("singleton lock", result["reason"])

    def test_probe_surfaces_a_broken_tick_instead_of_reporting_green(self) -> None:
        self.runtime.production_tick()

        def broken(task, records, payload, attempt_id):
            raise KeyError("bad card")

        self.runtime._tick_task = broken  # type: ignore[method-assign]

        result = self.runtime.production_probe()

        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["errors"][0]["code"], "unexpected_error")

    def test_probe_walks_an_active_card_without_running_the_gate(self) -> None:
        self.runtime.production_tick()
        self.host.prepared.clear()

        result = self.runtime.production_probe()

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["active"], ["ummanu-510"])
        self.assertEqual(self.host.prepared, [])

    def lose_the_claim(self) -> None:
        """Bring the first card's worker up, then leave its record naming another claim than the board."""
        self.runtime.production_tick()
        payload = self.runtime.production_state.load()
        payload["records"]["ummanu-510"]["worker"] = "another-worker"
        self.runtime.production_state.save(payload)
        self.host.calls.clear()

    def test_probe_reports_the_stop_of_a_card_with_a_claim_mismatch_and_stops_nothing(self) -> None:
        self.lose_the_claim()

        result = self.runtime.production_probe()

        self.assertEqual([call for call in self.host.calls if call.startswith("stop")], [])
        [entry] = [entry for entry in result["would"] if entry["ref"] == "ummanu-510"]
        self.assertEqual(entry["operation"], "stop_head")

    def test_probe_stops_no_head_of_a_card_moved_back_to_ready(self) -> None:
        self.runtime.production_tick()
        self.writer.move(
            role="po", actor="operator", reference="ummanu-510", target="ready", reason="start over"
        )
        self.host.calls.clear()

        result = self.runtime.production_probe()

        self.assertEqual([call for call in self.host.calls if call.startswith("stop")], [])
        self.assertIn("stop_head", [entry["operation"] for entry in result["would"]])

    def test_probe_leaves_the_cards_of_a_fenced_sprint_alone_and_records_no_fence(self) -> None:
        self.lose_the_claim()
        before = self.runtime.production_state.load()
        # An open sprint without observer metadata: the tick fences it.
        self.sprints.list = lambda *args, **kwargs: [{"ref": "sprint:1", "reservations": ["ummanu"]}]

        result = self.runtime.production_probe()

        [entry] = [entry for entry in result["would"] if entry["ref"] == "ummanu-510"]
        self.assertEqual((entry["operation"], entry["step"]), ("none", "observer-fence"))
        self.assertNotIn("claim", [entry["operation"] for entry in result["would"]])
        self.assertEqual(self.host.calls, [])
        self.assertEqual(self.writer.audit.events("sprint:1"), [])
        self.assertEqual(self.runtime.production_state.load(), before)

    def test_probe_reports_a_fence_it_cannot_evaluate_and_probes_no_card(self) -> None:
        self.lose_the_claim()
        with mock.patch.object(self.sprints, "list", side_effect=ValueError("bad row")):
            result = self.runtime.production_probe()

        self.assertEqual(result["status"], "degraded")
        self.assertEqual([entry["message"] for entry in result["would"]], ["ValueError"])
        self.assertEqual(self.host.calls, [])

    def test_probe_refuses_the_methods_it_does_not_know(self) -> None:
        probe = _probe_runtime(self.runtime)
        for real, stand_in in (
            (self.host, probe.host),
            (self.runtime.writer, probe.writer),
            (self.runtime.head_health, probe.head_health),
        ):
            with self.subTest(stand_in=type(stand_in).__name__):
                real.erase_everything = mock.Mock()
                with self.assertRaises(ProbeAbort):
                    stand_in.erase_everything()
                real.erase_everything.assert_not_called()

    def test_probe_records_no_provider_verdict(self) -> None:
        self.runtime.production_tick()
        error = {"kind": "authentication", "summary": "signed out"}
        failed = {"state": "failed", "run_id": "", "error": error}
        with (
            mock.patch.object(self.host, "provider_failure", return_value=failed, create=True),
            mock.patch.object(self.runtime.head_health, "record") as record,
        ):
            result = self.runtime.production_probe()

        record.assert_not_called()
        self.assertIn("record", [entry["operation"] for entry in result["would"]])

    def test_probe_host_reads_github_and_changes_nothing_there(self) -> None:
        run_capture = mock.Mock(return_value="answer")
        self.host.run_capture = run_capture
        host = _probe_runtime(self.runtime).host
        read = ["gh", "api", "repos/acme/widgets/actions/runs/1", "--jq", "."]

        self.assertEqual(host.run_capture(read, "run", cwd=None), "answer")
        run_capture.reset_mock()
        for write in (
            ["gh", "api", "--method", "DELETE", "repos/acme/widgets/git/refs/heads/x"],
            ["gh", "api", "repos/acme/widgets/git/refs", "-fref=x"],
            ["gh", "pr", "merge", "1"],
            ["git", "push"],
        ):
            with self.subTest(write=write), self.assertRaises(ProbeAbort):
                host.run_capture(write, "write")
        run_capture.assert_not_called()

    def test_production_run_backs_off_on_blocked_ticks(self) -> None:
        calls = []

        def blocked_tick():
            calls.append("tick")
            return {"status": "blocked", "step": "production-guard"}

        self.runtime.production_tick = blocked_tick  # type: ignore[method-assign]

        with mock.patch("ummanu.dispatch.production.time.sleep") as sleep:
            result = self.runtime.production_run(
                interval_seconds=1,
                max_interval_seconds=10,
                max_ticks=3,
            )

        self.assertEqual(result["ticks"], 3)
        self.assertEqual(len(calls), 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2, 4])

    def test_production_owner_fence_loss_stops_mutations(self) -> None:
        self.runtime.production_state.save(
            {
                "version": 1,
                "mode": "production",
                "phase": "production",
                "owner": "another-dispatcher",
                "records": {},
            }
        )

        result = self.runtime.production_tick()

        self.assertEqual(result["status"], "blocked")
        self.assertIn("ownership fence", result["reason"])
        self.assertFalse(any(call[0] == "saveTaskMetadata" for call in self.board.calls))

    def test_production_active_claim_divergence_blocks_once_and_resumes_queue(self) -> None:
        self.board.move(12, "in_progress")
        self.board.move(13, "blocked")
        self.board.save_metadata(12,
            {
                "claim": "foreign-worker",
                "resolved_head": "codex",
                "resolved_review_head": "codex-reviewer",
            }
        )
        self.board.add_card(
            14,
            "other-9",
            state="ready",
            title="Other project",
            description="other spec",
            position=3,
            created=1720000000,
            project=None,
            metadata={"project": "other", "task_type": "code", "slug": "other"},
        )
        self.runtime.production_state.save(
            {
                "version": 1,
                "mode": "production",
                "phase": "production",
                "owner": "ummanu-pilot",
                "records": {
                    "ummanu-510": {
                        "attempt_id": "production-existing",
                        "claimed_at": 1720000000,
                        "comment_baseline": 0,
                        "handle": "term",
                        "head": "codex",
                        "review_baseline": 0,
                        "review_head": "codex-reviewer",
                        "state": "claimed",
                        "worker": "ummanu-510-pilot",
                        "workspace": str(self.data_dir / "workspaces" / "ummanu-510-pilot"),
                    },
                },
            }
        )

        results = [self.runtime.production_tick() for _ in range(3)]

        self.assertEqual(results[0]["actions"][0]["status"], "blocked")
        self.assertEqual(results[0]["actions"][0]["step"], "production-recovery")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertEqual(self.reader.show("other-9")["state"], "in_progress")
        self.assertEqual(self.host.prepared, ["other-9"])
        payload = self.runtime.production_state.load()
        self.assertEqual(len(payload["controlled_divergences"]), 1)
        self.assertNotIn("ummanu-510", payload["records"])

    def test_production_singleton_lock_blocks_parallel_tick(self) -> None:
        marker = self.data_dir / "lock-ready"
        lock_path = self.runtime.production_state.tick_lock
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import fcntl, pathlib, sys, time;"
                    "path=pathlib.Path(sys.argv[1]); marker=pathlib.Path(sys.argv[2]);"
                    "path.parent.mkdir(parents=True, exist_ok=True);"
                    "handle=path.open('a+');"
                    "fcntl.flock(handle.fileno(), fcntl.LOCK_EX);"
                    "marker.write_text('ready', encoding='utf-8');"
                    "time.sleep(5)"
                ),
                str(lock_path),
                str(marker),
            ]
        )
        try:
            for _ in range(50):
                if marker.exists():
                    break
                time.sleep(0.02)
            self.assertTrue(marker.exists())
            result = self.runtime.production_tick()
        finally:
            holder.terminate()
            holder.wait(timeout=5)

        self.assertEqual(result["status"], "blocked")
        self.assertIn("singleton lock", result["reason"])
        self.assertFalse(any(call[0] == "saveTaskMetadata" for call in self.board.calls))

    def test_production_tick_runs_on_an_installation_without_a_cutover_state_file(self) -> None:
        """The tick reads its own state and nothing else, so an installation that never carried the
        Phase-7 `pilot-state.json` ticks like any other."""
        self.assertFalse((self.data_dir / "dispatcher" / "pilot-state.json").exists())

        result = self.runtime.production_tick()

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["step"], "production-tick")
        self.assertFalse((self.data_dir / "dispatcher" / "pilot-state.json").exists())

    def test_production_tick_refuses_a_state_phase_it_does_not_write(self) -> None:
        self.runtime.production_state.save(
            {
                "version": 1,
                "mode": "production",
                "phase": "rolled_back",
                "owner": "",
                "records": {},
            }
        )

        result = self.runtime.production_tick()

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "production state is not writable")
        self.assertFalse(any(call[0] == "saveTaskMetadata" for call in self.board.calls))

    def test_production_validate_recovery_with_review_intent_restarts_missing_reviewer(self) -> None:
        self.board.move(12, "validate")
        self.board.save_metadata(12,
            {
                "claim": "ummanu-510-pilot",
                "resolved_head": "codex",
                "resolved_review_head": "codex-reviewer",
            }
        )
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="done",
            request_id="existing-report",
        )
        review_baseline = 1
        self.writer.comment(
            role="dispatcher",
            actor="ummanu-pilot",
            reference="ummanu-510",
            body="Dispatcher review launch requested.",
            request_id=_attempt_request_id(
                "review", "start-intent", "ummanu-510", str(review_baseline)
            ),
        )

        result = self.runtime.production_tick()

        self.assertEqual(result["actions"][0]["status"], "ok")
        self.assertEqual(result["actions"][0]["action"], "review-restarted")
        self.assertEqual(self.host.reviews, ["ummanu-510"])

    def test_production_review_starting_recovery_does_not_freeze_other_projects(self) -> None:
        self.board.move(12, "validate")
        self.board.save_metadata(12,
            {
                "claim": "ummanu-510-pilot",
                "resolved_head": "codex",
                "resolved_review_head": "codex-reviewer",
            }
        )
        self.board.add_card(
            14,
            "other-9",
            state="ready",
            title="Other project",
            description="other spec",
            position=3,
            created=1720000000,
            project=None,
            metadata={"project": "other", "task_type": "code", "slug": "other"},
        )
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="done",
            request_id="hard-kill-report",
        )
        review_baseline = 1
        self.writer.comment(
            role="dispatcher",
            actor="ummanu-pilot",
            reference="ummanu-510",
            body="Dispatcher review launch requested.",
            request_id=_attempt_request_id(
                "review", "start-intent", "ummanu-510", str(review_baseline)
            ),
        )

        results = [self.runtime.production_tick() for _ in range(3)]

        self.assertEqual([result["status"] for result in results], ["ok", "ok", "ok"])
        actions = [action for result in results for action in result["actions"]]
        self.assertNotIn("review launch outcome is unknown", [action.get("reason") for action in actions])
        self.assertEqual(self.host.reviews, ["ummanu-510"])
        self.assertEqual(self.reader.show("ummanu-510")["state"], "review")
        self.assertEqual(self.reader.show("other-9")["state"], "in_progress")
        self.assertEqual(self.host.prepared, ["other-9"])

    def test_production_tick_does_not_start_a_second_reviewer_for_a_card_in_review(self) -> None:
        self.start_dispatcher()
        self.tick()
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="done",
            request_id=self._worker_report_request_id(),
        )
        self.tick()
        review_started = self.tick()
        review_request = _attempt_request_id("review", "start-intent", "ummanu-510", "2")

        self.assertEqual(review_started["action"], "review-started")
        self.assertIsNotNone(task_audit_for(self.board).committed_event(review_request))
        self.assertEqual(self.host.reviews, ["ummanu-510"])

        result = self.runtime.production_tick()

        self.assertEqual(result["actions"][0]["status"], "ok")
        self.assertEqual(result["actions"][0]["action"], "waiting-review-verdict")
        self.assertEqual(self.host.reviews, ["ummanu-510"])

    def test_production_review_recovery_lost_state_does_not_start_second_reviewer(self) -> None:
        self.runtime.production_tick()
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="done",
            request_id=self._worker_report_request_id(),
        )
        self.runtime.production_tick()
        review_started = self.runtime.production_tick()
        review_request = _attempt_request_id("review", "start-intent", "ummanu-510", "2")

        self.assertEqual(review_started["actions"][0]["action"], "review-started")
        self.assertIsNotNone(task_audit_for(self.board).committed_event(review_request))
        self.assertEqual(self.host.reviews, ["ummanu-510"])

        self.runtime.production_state.path.unlink()
        result = self.runtime.production_tick()

        self.assertEqual(result["actions"][0]["status"], "ok")
        self.assertEqual(result["actions"][0]["action"], "waiting-review-verdict")
        self.assertEqual(self.host.reviews, ["ummanu-510"])

    def test_production_review_unexpected_launch_error_redacts_every_line_it_reaches(self) -> None:
        """secretary-1401 moved the first such failure off the Blocked path: a reviewer that cannot
        be started holds the green candidate and retries. Host output still reaches an operator —
        the tick's own reason while the card is held, and the Blocked comment once the retries run
        out — so both are asserted here, where only the comment used to be."""
        patch = mock.patch.dict(os.environ, {"UMMANU_REVIEW_INFRA_RETRY_ATTEMPTS": "2"})
        patch.start()
        self.addCleanup(patch.stop)
        self.runtime.production_tick()
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="done",
            request_id=self._worker_report_request_id(),
        )
        self.runtime.production_tick()
        self.host.fail_review_error = OSError(
            "review write failed: API_TOKEN=secret-token raw abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMN123456789"
        )

        held = self.runtime.production_tick()["actions"][0]
        result = self.runtime.production_tick()

        self.assertEqual(held["action"], "review-infrastructure-retry")
        self.assertIn("API_TOKEN=<redacted>", held["reason"])
        self.assertNotIn("secret-token", held["reason"])
        self.assertEqual(result["actions"][0]["status"], "blocked")
        self.assertEqual(result["actions"][0]["reason"], "host review failed")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertEqual(self.host.reviews, [])
        retained = self.runtime.production_state.load()["records"]["ummanu-510"]
        self.assertEqual(retained["gate_state"], "green")
        self.assertEqual(retained["state"], "review_starting")
        self.assertEqual(retained["review_infra_failures"], 2)
        body = self.reader.show("ummanu-510")["comments"][-1]["body"]
        self.assertIn("reviewer infrastructure failed", body)
        self.assertIn("API_TOKEN=<redacted>", body)
        self.assertNotIn("secret-token", body)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMN123456789", body)

    def test_an_attempt_id_is_stable_across_ticks_and_names_every_request(self) -> None:
        self.start_dispatcher()
        claimed = self.tick()
        first = claimed["attempt_id"]

        self.assertEqual(self.runtime.production_state.load()["attempt_id"], first)
        self.assertEqual(self.tick()["attempt_id"], first)
        events = self.audit_events()
        self.assertIn(
            _attempt_request_id(first, "claim", "ummanu-510"),
            [event["request_id"] for event in events],
        )
        # The fixture seeds the card's creation revision before any dispatcher attempt exists.
        # Every event this attempt writes remains namespaced by its stable attempt id.
        attempt_events = [event for event in events if event["request_id"] != "fixture-created"]
        self.assertTrue(all(first in event["request_id"] for event in attempt_events))

    def test_new_attempt_ignores_stale_committed_claim_after_ready_reset(self) -> None:
        old_request = self.append_committed_claim("attempt-old")
        self.board.move(12, "ready")
        self.board.save_metadata(12,
            {
                "claim": "",
                "resolved_head": "",
                "resolved_review_head": "",
            }
        )
        self.start_dispatcher()
        new_attempt = self.attempt_id()
        self.board.calls.clear()

        result = self.tick()

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["attempt_id"], new_attempt)
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(
            self.reader.show("ummanu-510")["claim"]["worker"], "ummanu-510-pilot"
        )
        self.assertTrue(any(call[0] == "saveTaskMetadata" for call in self.board.calls))
        claim_requests = [
            event["request_id"]
            for event in self.audit_events()
            if event.get("record_type") == "board.protocol_event"
            and (event.get("transition") or {}).get("target") == "in_progress"
        ]
        self.assertIn(old_request, claim_requests)
        self.assertIn(_attempt_request_id(new_attempt, "claim", "ummanu-510"), claim_requests)

    def test_claim_success_with_live_mismatch_fails_closed_before_host_launch(self) -> None:
        self.start_dispatcher()
        attempt_id = self.attempt_id()
        self.append_committed_claim(attempt_id)

        result = self.tick()

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "claim live board mismatch")
        self.assertEqual(self.host.prepared, [])
        task = self.reader.show("ummanu-510")
        self.assertEqual(task["state"], "ready")
        self.assertIsNone(task["claim"]["worker"])
        divergences = self.runtime.production_state.load()["controlled_divergences"]
        self.assertEqual(divergences[-1]["attempt_id"], attempt_id)
        self.assertEqual(divergences[-1]["actual"]["state"], "ready")

    def test_claim_retry_inside_same_attempt_uses_verified_live_claim_without_backend_rewrite(self) -> None:
        self.start_dispatcher()
        attempt_id = self.attempt_id()
        self.append_committed_claim(attempt_id)
        self.board.move(12, "in_progress")
        self.board.save_metadata(12,
            {
                "claim": "ummanu-510-pilot",
                "resolved_head": "codex",
                "resolved_review_head": "codex-reviewer",
            }
        )
        self.board.calls.clear()

        result = self.tick()

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["step"], "claim")
        self.assertEqual(self.host.prepared, ["ummanu-510"])
        self.assertFalse(any(call[0] == "saveTaskMetadata" for call in self.board.calls))
        self.assertFalse(any(call[0] == "moveTaskPosition" for call in self.board.calls))

    def test_a_full_card_lifecycle_ignores_the_neighbor_ready_card(self) -> None:
        self.start_dispatcher()

        claimed = self.tick()
        self.assertEqual(claimed["step"], "claim")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(self.reader.show("ummanu-511")["state"], "ready")

        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="PR: https://github.com/example-org/ummanu/pull/1",
            request_id=self._worker_report_request_id(),
        )
        advanced = self.tick()
        self.assertEqual(advanced["to"], "ci")

        review_started = self.tick()
        self.assertEqual(review_started["action"], "review-started")
        self.assertEqual(self.host.reviews, ["ummanu-510"])

        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="green",
            request_id="review-green",
        )
        # The green verdict parks the card; the merge happens on the observer's release.
        done = self._park_and_decide("accept")

        self.assertEqual(done["to"], "done")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "done")
        neighbor = self.reader.show("ummanu-511")
        self.assertEqual(neighbor["state"], "ready")
        self.assertIsNone(neighbor["claim"]["worker"])
        self.assertEqual(self.host.completed, ["ummanu-510"])
        self.assertEqual(self.host.torn_down, self.host.stopped)
        # A green round never stops the worker head on its own: it stays suspended from its done
        # report until the merge tears the whole worktree down.
        self.assertNotIn("stop_head:worker", self.host.calls)
        self.assertTrue(self.host.torn_down, "worktree must be torn down on done")
