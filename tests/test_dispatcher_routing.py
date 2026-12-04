"""Head routing, the routing journal, adoption of claimed heads and new attempts after preemption."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.dispatcher_runtime_fixtures import DispatcherRuntimeCase
from tests.integration_setup import require_disposable_board_fixture
from tests.sql_backend_fixtures import PostgresBoard
from ummanu.dispatch.production import _budget_event_type
from ummanu.dispatch.state import CLAIM_SKIP_OLD_HEAD_STOP_UNCONFIRMED, DispatcherRecord
from ummanu.dispatch.watchdog import pid_file_path, stall_seconds
from ummanu.dispatch.worker_lifecycle import WorkerContinuationStage
from ummanu.runtime.head import HeadRun, HeadSpec, TaskRef


def setUpModule() -> None:
    """Confirm this CI shard can build its disposable board seam before tests run."""
    require_disposable_board_fixture(PostgresBoard.shared)


class DispatcherRoutingTests(DispatcherRuntimeCase, unittest.TestCase):
    """Routing heads, the routing journal and attempts across adoption and preemption."""

    def test_routing_head_overrides_reach_the_board_and_the_host(self) -> None:
        """A card can pin its own worker/reviewer head. The resolved pair is written to the board
        at claim and re-read on adoption, so a lost override shows up as a claim divergence."""
        self.start_dispatcher()
        self.board.save_metadata(12, {"head": "claude-opus", "review_head": "claude-default"})

        self.tick()

        routing = self.reader.show("ummanu-510")["routing"]
        self.assertEqual(routing["resolved_worker_head"], "claude-opus")
        self.assertEqual(routing["resolved_review_head"], "claude-default")
        record = self.runtime.production_state.records(self.runtime.production_state.load())[
            "ummanu-510"
        ]
        self.assertEqual(record.head, "claude-opus")
        self.assertEqual(record.review_head, "claude-default")

    def test_codex_worker_routing_records_the_mock_session_and_prompt_version(self) -> None:
        self.start_dispatcher()

        self.tick()

        worker = self.routing_history()[-1].worker
        self.assertEqual(worker.adapter, "codex")
        self.assertTrue(worker.session_id)
        self.assertEqual(worker.session_id_reason, "")
        self.assertTrue(worker.prompt_path.endswith("/TASK.md"))
        self.assertRegex(worker.prompt_version, r"^sha256:[0-9a-f]{64}$")

    def test_claude_worker_routing_records_the_mock_session_and_prompt_version(self) -> None:
        self.start_dispatcher()
        self.board.save_metadata(12, head="claude-opus")

        self.tick()

        worker = self.routing_history()[-1].worker
        self.assertEqual(worker.adapter, "claude")
        self.assertTrue(worker.session_id)
        self.assertEqual(worker.session_id_reason, "")
        self.assertTrue(worker.prompt_path.endswith("/TASK.md"))
        self.assertRegex(worker.prompt_version, r"^sha256:[0-9a-f]{64}$")

    def test_both_attempts_keep_their_head_pair_in_the_journal(self) -> None:
        """secretary-716: a finished card must still say who worked and who reviewed each attempt.

        The board cannot answer this: `resolved_review_head` is cleared on the way out of Validate
        and the whole routing block is reset on the way back to Ready. So the append-only journal is
        the record, and a second round adds an attempt instead of overwriting the first.
        """
        self.start_dispatcher()
        self.tick()
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="first",
            request_id=self._worker_report_request_id(),
        )
        self.assertEqual(self.tick()["to"], "ci")
        self.assertEqual(self.tick()["action"], "review-started")
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="red",
            body="fix it\nOpen blockers: BLOCKER-fixture",
            request_id="review-red-attempt-1",
        )
        # The registry is re-pinned between the two rounds. Attempt 1 keeps the model it actually
        # ran on; only attempt 2 sees the new pin.
        self.catalog.profiles["codex"] = dict(self.catalog.profiles["codex"], model="gpt-6-terra")
        self.assertEqual(self._park_and_decide("rework")["action"], "rework-started")
        # The rework produced new work; a done report on the rejected SHA would bounce instead.
        self.host.commit = "attempt-two-c0ffee"
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="reworked",
            request_id=self._worker_report_request_id(),
        )
        self.assertEqual(self.tick()["to"], "ci")
        self.assertEqual(self.tick()["action"], "review-started")
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="ok",
            request_id="review-green-attempt-2",
        )
        self.assertEqual(
            self._park_and_decide("accept", request_id="decision-release-attempt-2")["to"], "done"
        )

        card = self.reader.show("ummanu-510")
        self.assertEqual(card["state"], "done")
        self.assertIsNone(
            card["routing"]["resolved_review_head"],
            "the board is expected to have dropped the reviewer head; the journal is the record",
        )
        history = self.routing_history()
        self.assertEqual([attempt.attempt for attempt in history], [1, 2])
        self.assertEqual([attempt.outcome for attempt in history], ["red", "green"])
        first, second = history
        self.assertEqual((first.worker.head, first.reviewer.head), ("codex", "codex-reviewer"))
        self.assertEqual((second.worker.head, second.reviewer.head), ("codex", "codex-reviewer"))
        self.assertEqual(first.worker.model, "gpt-5.6-terra")
        self.assertEqual(second.worker.model, "gpt-6-terra", "the round must keep its own snapshot")
        self.assertEqual(first.reviewer.effort, "extra")
        self.assertEqual(first.reviewer.account, "openai-subscription")
        # The effective mode, not the profile's or the card's opinion of one: a Codex head has a
        # single launch shape and the journal names it.
        self.assertEqual(first.worker.codex_mode, "tui")

    def test_adoption_keeps_the_heads_the_card_was_claimed_with(self) -> None:
        """The head is decided once, at claim. A dispatcher that lost its record and picks the card
        back up must resume the attempt's own pair: re-reading the role default here would move the
        reviewer of a running attempt to whatever the registry says now, and the journal would
        faithfully record a head that was never the one this attempt was claimed with."""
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
        self._drop_records_and_restart_attempt()
        self.catalog.role_defaults = {"new_card": "claude-opus", "reviewer": "claude-opus"}

        self.assertEqual(self.tick()["to"], "ci")
        self.assertEqual(self.tick()["action"], "review-started")

        record = self.runtime.production_state.records(self.runtime.production_state.load())[
            "ummanu-510"
        ]
        self.assertEqual((record.head, record.review_head), ("codex", "codex-reviewer"))
        attempt = self.routing_history()[-1]
        self.assertEqual(attempt.worker.head, "codex")
        self.assertEqual(attempt.reviewer.head, "codex-reviewer")
        self.assertEqual(attempt.reviewer.model, "gpt-5.6-terra")

    def test_adopted_worker_relaunch_keeps_the_head_the_card_was_claimed_with(self) -> None:
        """Same loss inside the attempt that claimed the card: the dispatcher re-verifies the claim
        and brings the worker back up. That bring-up belongs to the running attempt, so it uses the
        claimed head rather than the role default as it reads now."""
        self.start_dispatcher()
        self.tick()
        payload = self.runtime.production_state.load()
        self.runtime.production_state.put_records(payload, {})
        self.runtime.production_state.save(payload)
        self.catalog.role_defaults = {"new_card": "claude-opus", "reviewer": "claude-opus"}

        relaunched = self.tick()

        self.assertEqual(relaunched["status"], "ok", relaunched)
        record = self.runtime.production_state.records(self.runtime.production_state.load())[
            "ummanu-510"
        ]
        self.assertEqual(record.head, "codex")
        self.assertEqual(self.routing_history()[-1].worker.head, "codex")

    def test_adoption_of_a_card_claimed_before_heads_were_recorded_uses_the_current_default(
        self,
    ) -> None:
        """A card claimed by an older dispatcher carries no resolved pair. There is nothing to
        resume, so adoption falls back to the current decision rather than refusing to pick it up."""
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
        self._drop_records_and_restart_attempt()
        self.board.save_metadata(12, {"resolved_head": "", "resolved_review_head": ""})
        self.catalog.role_defaults = {"new_card": "claude-opus", "reviewer": "claude-opus"}

        self.assertEqual(self.tick()["to"], "ci")
        self.assertEqual(self.tick()["action"], "review-started")

        record = self.runtime.production_state.records(self.runtime.production_state.load())[
            "ummanu-510"
        ]
        self.assertEqual((record.head, record.review_head), ("claude-opus", "claude-opus"))

    def test_adoption_of_a_card_whose_claimed_head_left_the_registry_blocks(self) -> None:
        """The claimed head is gone from `heads.yaml` and the dispatcher lost its record. There is
        no substitution at bring-up in this installation, so the attempt stops: launching today's
        role default would put a head the claim never picked into the running attempt. The card goes
        to Blocked for a human, and the journal keeps the attempt as the last real bring-up left
        it."""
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
        self._drop_records_and_restart_attempt()
        before = self.routing_history()
        self.catalog.profiles.pop("codex")
        self.catalog.role_defaults = {"new_card": "claude-opus", "reviewer": "claude-opus"}

        blocked = self.tick()

        self.assertEqual(blocked["status"], "blocked", blocked)
        self.assertEqual(blocked["reason"], "claimed head is unavailable")
        card = self.reader.show("ummanu-510")
        self.assertEqual(card["state"], "blocked")
        self.assertIn("claimed head is unavailable", card["comments"][-1]["body"])
        self.assertIn("codex", card["comments"][-1]["body"])
        self.assertNotIn("ummanu-510", self.runtime.production_state.load()["records"])
        self.assertEqual(self.host.prepared, ["ummanu-510"], "nothing new may be launched")
        self.assertEqual(self.host.reviews, [])
        terminal = next(event for event in self.audit_events() if "adopt-head-blocked" in event["request_id"])
        self.assertEqual(terminal["data"]["terminal_taxonomy"]["blocked_reason"], "other")
        self.assertEqual(_budget_event_type(terminal), "blocked")
        history = self.routing_history()
        self.assertEqual(
            [[run.head for run in attempt.worker_runs] for attempt in history],
            [[run.head for run in attempt.worker_runs] for attempt in before],
            "a head that never launched must not be appended to the attempt",
        )
        self.assertIsNone(history[-1].reviewer)

    def test_reviewer_without_a_pinned_model_records_the_model_the_cli_resolves(self) -> None:
        """`claude-default` pins no model: the launcher renders `claude` with no `--model` and the
        CLI resolves one at startup. The journal has to name that model, or the profile id becomes
        the only historical key, which is exactly what this telemetry exists to avoid."""
        self.start_dispatcher()
        self.board.save_metadata(12, review_head="claude-default")
        with tempfile.TemporaryDirectory() as config:
            (Path(config) / "settings.json").write_text(json.dumps({"model": "opus"}), encoding="utf-8")
            env = {
                "CLAUDE_CONFIG_DIR": config,
                "CLAUDE_MANAGED_SETTINGS": str(Path(config) / "absent.json"),
            }
            with mock.patch.dict(os.environ, env):
                os.environ.pop("ANTHROPIC_MODEL", None)
                self._run_worker_to_validate()
                self.assertEqual(self.tick()["action"], "review-started")

        reviewer = self.routing_history()[-1].reviewer
        self.assertEqual((reviewer.head, reviewer.adapter), ("claude-default", "claude"))
        self.assertEqual((reviewer.model, reviewer.model_source), ("opus", "user_settings"))
        self.assertEqual(reviewer.account, "claude-subscription")

    def test_reviewer_model_the_cli_picks_itself_is_marked_not_left_blank(self) -> None:
        """Nothing pins a model anywhere: the CLI falls back to its own built-in default, which the
        dispatcher cannot read. The record says the model was resolved at runtime instead of
        carrying a silent empty string."""
        self.start_dispatcher()
        self.board.save_metadata(12, review_head="claude-default")
        with tempfile.TemporaryDirectory() as empty:
            env = {
                "CLAUDE_CONFIG_DIR": str(Path(empty) / "none"),
                "CLAUDE_MANAGED_SETTINGS": str(Path(empty) / "absent.json"),
            }
            with mock.patch.dict(os.environ, env):
                os.environ.pop("ANTHROPIC_MODEL", None)
                self._run_worker_to_validate()
                self.assertEqual(self.tick()["action"], "review-started")

        reviewer = self.routing_history()[-1].reviewer
        self.assertEqual((reviewer.model, reviewer.model_source), ("", "cli_default"))

    def test_card_requeued_to_ready_starts_a_new_attempt(self) -> None:
        """An operator-approved retry is a second attempt, not a rewrite of the first: the Ready
        reset wipes the card's routing metadata, so only the journal can tell the two apart."""
        self.start_dispatcher()
        self.tick()
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="blocked",
            body="stuck",
            classification="external_fact",
            request_id=self._worker_report_request_id("blocked", "external_fact"),
        )
        self.assertEqual(self.tick()["to"], "blocked")
        self.writer.move(
            role="po",
            actor="operator",
            reference="ummanu-510",
            sprint_override=True,
            sprint_override_reason="the operator moves a card of a reserved project by hand",
            target="ready",
            reason="retry",
            request_id="po-requeue-attempt-2",
        )
        self.board.save_metadata(12, head="claude-opus")

        self.assertEqual(self.tick()["step"], "claim")

        history = self.routing_history()
        self.assertEqual([attempt.attempt for attempt in history], [1, 2])
        self.assertEqual(history[0].worker.head, "codex")
        self.assertEqual(history[1].worker.head, "claude-opus")
        self.assertEqual(history[1].worker.head_source, "card")

    def test_blocked_report_retries_an_unconfirmed_stop_before_terminal_move(self) -> None:
        """A blocked report keeps its live writer and record until the stop is confirmed."""
        self.start_dispatcher()
        self.tick()
        first = self._record_of()
        identity = (first.handle, first.worker_leaf, first.worker_pid_file)
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="blocked",
            classification="external_fact",
            body="the dependency is down",
            request_id=self._worker_report_request_id("blocked", "external_fact"),
        )
        self.host.fail_stop_head_reason = "Orca cannot confirm terminal stop"

        refused = self.tick()

        self.assertEqual(refused["action"], "worker-stop-unconfirmed")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        record = self._record_of()
        self.assertEqual((record.handle, record.worker_leaf, record.worker_pid_file), identity)
        self.assertEqual(self.host.calls.count("stop_head:worker"), 1)
        self.assertNotIn("stop_workspace", self.host.calls)
        self.assertNotIn("stop", self.host.calls)
        self.assertEqual(self.host.prepared, ["ummanu-510"])

        self.host.fail_stop_head_reason = ""
        blocked = self.tick()

        self.assertEqual(blocked["to"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertNotIn("ummanu-510", self.runtime.production_state.load()["records"])
        self.assertEqual(self.host.calls.count("stop_head:worker"), 2)
        self.assertEqual(self.host.prepared, ["ummanu-510"])

    def test_blocked_report_refusal_stops_a_po_requeue_from_starting_a_second_worker(self) -> None:
        """A PO requeue cannot claim the checkout while the blocked report's head is unconfirmed."""
        self.start_dispatcher()
        self.tick()
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="blocked",
            classification="external_fact",
            body="the dependency is down",
            request_id=self._worker_report_request_id("blocked", "external_fact"),
        )
        self.host.fail_stop_head_reason = "Orca cannot confirm terminal stop"
        self.assertEqual(self.tick()["action"], "worker-stop-unconfirmed")
        self.writer.move(
            role="po",
            actor="operator",
            reference="ummanu-510",
            target="ready",
            reason="attempt requeue while the original worker may still be alive",
            sprint_override=True,
            sprint_override_reason="the operator is resolving a blocked worker handoff",
            request_id="po-requeue-before-worker-stop-confirmed",
        )
        self.host.calls.clear()

        requeue = self.tick()

        self.assertEqual(requeue["action"], CLAIM_SKIP_OLD_HEAD_STOP_UNCONFIRMED)
        self.assertIn("Orca cannot confirm terminal stop", requeue["reason"])
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ready")
        self.assertIn("ummanu-510", self.runtime.production_state.load()["records"])
        self.assertEqual(self.host.prepared, ["ummanu-510"])
        self.assertEqual(self.host.calls, ["stop_head:worker"])

    def test_active_card_preempted_back_to_ready_starts_a_new_attempt(self) -> None:
        """A preempt out of in_progress is part of the documented workflow and nothing about it is
        blocked, so the retry-after-block path never sees it. The card still has to be claimed
        again, and the second bring-up has to reach the journal as its own attempt."""
        self.start_dispatcher()
        self.tick()
        first_attempt = self.runtime.production_state.load()["attempt_id"]
        payload = self.runtime.production_state.load()
        record = payload["records"]["ummanu-510"]
        record["handle"] = ""
        record["worker_leaf"] = ""
        record["worker_pid_file"] = ""
        record["review_handle"] = ""
        record["review_leaf"] = ""
        record["review_pid_file"] = ""
        self.runtime.production_state.save(payload)
        Path(pid_file_path("worker", "ummanu-510")).unlink(missing_ok=True)
        self.writer.move(
            role="po",
            actor="operator",
            reference="ummanu-510",
            sprint_override=True,
            sprint_override_reason="the operator moves a card of a reserved project by hand",
            target="ready",
            reason="preempted",
            request_id="po-preempt-attempt-2",
        )
        self.board.save_metadata(12, head="claude-opus")

        claimed = self.tick()

        self.assertEqual(claimed["step"], "claim")
        self.assertEqual(claimed["status"], "ok")
        self.assertNotEqual(claimed["attempt_id"], first_attempt)
        card = self.reader.show("ummanu-510")
        self.assertEqual(card["state"], "in_progress")
        self.assertEqual(card["routing"]["resolved_worker_head"], "claude-opus")
        # The preempted head is not left running in the workspace the new round claims.
        self.assertEqual(self.host.stopped, ["ummanu-510-pilot"])
        history = self.routing_history()
        self.assertEqual([attempt.attempt for attempt in history], [1, 2])
        self.assertEqual([attempt.worker.head for attempt in history], ["codex", "claude-opus"])

    def test_card_preempted_out_of_validate_starts_a_new_attempt(self) -> None:
        """Same for a card pulled back from validate: the first attempt keeps its reviewer, and the
        second is a new pair rather than an overwrite of the first."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        first_attempt = self.runtime.production_state.load()["attempt_id"]
        self.writer.move(
            role="po",
            actor="operator",
            reference="ummanu-510",
            sprint_override=True,
            sprint_override_reason="the operator moves a card of a reserved project by hand",
            target="ready",
            reason="preempted in review",
            request_id="po-preempt-validate",
        )

        claimed = self.tick()

        self.assertEqual(claimed["step"], "claim")
        self.assertNotEqual(claimed["attempt_id"], first_attempt)
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        # start_review already closed the worker pane, so only the reviewer of the preempted
        # attempt is still up. It has to go before a new worker takes over the same checkout.
        self.assertEqual(
            self.host.stopped_reviews,
            ["review:ummanu-510"],
            "the preempted attempt's reviewer must not outlive the claim of the next one",
        )
        history = self.routing_history()
        self.assertEqual([attempt.attempt for attempt in history], [1, 2])
        self.assertEqual(history[0].reviewer.head, "codex-reviewer")
        self.assertIsNone(history[1].reviewer)

    def test_a_preempt_out_of_validate_drops_the_retained_session(self) -> None:
        """Retention follows the attempt, not the workspace. A preempt back to Ready ends the
        attempt, so the suspended worker is stopped and the next round gets a fresh head rather
        than the conversation that was frozen for the gate."""
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self._run_worker_to_validate()
        retained = self.runtime.production_state.load()["records"]["ummanu-510"]
        self.assertEqual(retained["worker_continuation"]["stage"], WorkerContinuationStage.RETAINED.value)
        self.writer.move(
            role="po",
            actor="operator",
            reference="ummanu-510",
            sprint_override=True,
            sprint_override_reason="the operator moves a card of a reserved project by hand",
            target="ready",
            reason="preempted while validating",
            request_id="po-preempt-retained",
        )

        claimed = self.tick()

        self.assertEqual(claimed["step"], "claim")
        self.assertEqual(self.host.resumed_workers, [])
        self.assertEqual(self.host.calls.count("stop_head:worker"), 1)
        record = self.runtime.production_state.load()["records"]["ummanu-510"]
        self.assertEqual(record["worker_continuation"], {})

    def test_worker_respawn_on_an_unchanged_head_records_its_new_provider_session(self) -> None:
        """A same-profile respawn opens a new conversation and is a second real bring-up."""
        self.start_dispatcher()
        self.tick()
        self.assertEqual(self.tick()["action"], "waiting-worker-report")
        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)

        self.assertEqual(self.tick()["action"], "worker-respawned")

        attempt = self.routing_history()[-1]
        self.assertEqual([run.head for run in attempt.worker_runs], ["codex", "codex"])
        self.assertNotEqual(attempt.worker_runs[0].session_id, attempt.worker_runs[1].session_id)

    def test_worker_routing_crash_retry_keeps_the_same_provider_session_event(self) -> None:
        self.start_dispatcher()
        self.tick()
        record = self._record_of()

        self.runtime.record_worker_routing(
            self.reader.show("ummanu-510"), record, dict(record.worker_run)
        )

        attempt = self.routing_history()[-1]
        self.assertEqual(len(attempt.worker_runs), 1)

    def test_unbound_claude_launch_ids_distinguish_respawns_without_a_late_bind_event(self) -> None:
        """Claude's transcript may arrive after routing, so lifecycle identity fences the launch."""
        self.start_dispatcher()
        task = self.reader.show("ummanu-510")
        record = DispatcherRecord(
            worker="ummanu-510-pilot",
            workspace=str(self.data_dir / "workspaces" / "pilot"),
            handle="",
            head="claude-opus",
            review_head="claude-opus",
            attempt_id="claude-launch-identities",
            comment_baseline=0,
            review_baseline=0,
            state="claimed",
            claimed_at=0.0,
            attempt_round=1,
        )

        def lifecycle(role: str, launch_id: str, *, session_id: str = "") -> dict:
            policy: dict[str, object] = {
                "version": 1,
                "state": "unknown",
                "terminal_state": "unknown",
                "events": [],
            }
            if session_id:
                policy["provider_progress_source"] = {"state": "bound", "session_id": session_id}
            return HeadRun(
                run_id=launch_id,
                spec=HeadSpec(profile_id="claude-opus", adapter="claude"),
                workspace=record.workspace,
                task_ref=TaskRef.card(task["ref"]),
                role=role,
                fanout_policy=policy,
            ).to_json()

        record.worker_head_run = lifecycle("worker", "claude-worker-first")
        self.runtime.record_worker_routing(task, record)
        record.worker_head_run = lifecycle("worker", "claude-worker-second")
        self.runtime.record_worker_routing(task, record)
        record.worker_head_run = lifecycle("worker", "claude-worker-second", session_id="late-worker")
        self.runtime.record_worker_routing(task, record)

        record.review_head_run = lifecycle("reviewer", "claude-review-first")
        self.runtime.record_review_routing(task, record)
        record.review_head_run = lifecycle("reviewer", "claude-review-second")
        self.runtime.record_review_routing(task, record)
        record.review_head_run = lifecycle("reviewer", "claude-review-second", session_id="late-review")
        self.runtime.record_review_routing(task, record)

        attempt = self.routing_history()[-1]
        self.assertEqual(
            [run.launch_id for run in attempt.worker_runs],
            ["claude-worker-first", "claude-worker-second"],
        )
        self.assertEqual(
            [run.launch_id for run in attempt.reviewer_runs],
            ["claude-review-first", "claude-review-second"],
        )

    def test_worker_respawned_onto_a_repinned_profile_is_a_second_record(self) -> None:
        """A respawn after a registry repin runs a different configuration, and the round's verdict
        belongs to that one. Both bring-ups stay in the journal."""
        self.start_dispatcher()
        self.tick()
        self.assertEqual(self.tick()["action"], "waiting-worker-report")
        self.catalog.profiles["codex"] = dict(self.catalog.profiles["codex"], effort="high")
        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)

        self.assertEqual(self.tick()["action"], "worker-respawned")

        attempt = self.routing_history()[-1]
        self.assertEqual([run.effort for run in attempt.worker_runs], ["default", "high"])
        self.assertEqual(attempt.worker.effort, "high", "the round follows the head that is up")
