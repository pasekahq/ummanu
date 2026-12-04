"""The red-review counter and report generations across respawns, crashes and adoption."""

from __future__ import annotations

import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from tests.dispatcher_runtime_fixtures import DispatcherRuntimeCase
from tests.fakes.dispatcher import FakeCatalog
from tests.integration_setup import require_disposable_board_fixture
from tests.sql_backend_fixtures import PostgresBoard
from ummanu.dispatch import claim as dispatcher_claim, worker_continuation as dispatcher_worker_continuation
from ummanu.dispatch.gate import GateResult
from ummanu.dispatch.helpers import RED_REVIEW_CEILING, red_review_count
from ummanu.dispatch.host import CommandHostRuntime, _body_file_path
from ummanu.dispatch.state import attempt_request_id as _attempt_request_id
from ummanu.task_commands import _read_body
from ummanu.tasks import TaskError


def setUpModule() -> None:
    """Confirm this CI shard can build its disposable board seam before tests run."""
    require_disposable_board_fixture(PostgresBoard.shared)


class DispatcherReportRoundTests(DispatcherRuntimeCase, unittest.TestCase):
    """The red-review counter and one report generation per worker round."""

    # the no-observer ceiling (secretary-1033) --------------------------------

    def test_repeated_red_blocks_without_launch_and_requeued_card_runs_again(self) -> None:
        self._unobserved_card_in_progress()
        body = "Open blockers: BLOCKER-contract"
        self.assertEqual(self._red_round(1, body)["action"], "review-red-reused-worker")
        workspace = self._pilot_record()["workspace"]
        worker_starts = self.host.calls.count("restart_worker")
        self.assertEqual(self._red_round(2, body)["reason"], "repeated review blockers")
        card = self.reader.show("ummanu-510")
        self.assertEqual(card["state"], "blocked")
        self.assertIn("Repeated open blockers: BLOCKER-contract", card["comments"][-1]["body"])
        self.assertIn("PO that cut the card", card["comments"][-1]["body"])
        self.assertTrue(Path(workspace).is_dir())
        self.assertEqual(self.host.torn_down, [])
        self.assertEqual(self.host.calls.count("resume_worker"), 1)
        self.assertEqual(self.host.calls.count("restart_worker"), worker_starts)

        self.writer.move(
            role="po", actor="operator", reference="ummanu-510", target="ready",
            reason="Resolve the goal and wording", sprint_override=True,
            sprint_override_reason="PO resolved the repeated blocker", request_id="po-retry-repeat",
        )
        restarted = self.tick()
        self.assertEqual(restarted["status"], "ok", restarted)
        self.assertEqual(restarted["workspace"], workspace)
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(self.host.prepare_requires_existing, [False, True])

    def test_a_blocked_rework_round_keeps_its_decision_across_returns_to_ready(self) -> None:
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        self._review_red()
        decision = "Keep the reader and narrow it to the states its producer emits."
        self.assertEqual(self._park_and_decide("rework", reason=decision)["action"], "review-red-reused-worker")
        self._assert_one_generation(2)
        workspace = self._pilot_record()["workspace"]
        first_attempt = self._pilot_record()["attempt_id"]
        self.writer.report(
            role="worker", actor="worker", reference="ummanu-510", kind="blocked",
            body="the fixture service is down", classification="external_fact",
            request_id=self._worker_report_request_id("blocked", "external_fact"),
        )
        self.assertEqual(self.tick()["to"], "blocked")
        self._return_to_ready("return-blocked-rework-round")

        resumed = self.tick()

        self.assertEqual(resumed["status"], "ok", resumed)
        self.assertEqual(resumed["workspace"], workspace)
        self.assertTrue(self.host.prepare_requires_existing[-1])
        self.assertNotEqual(self._pilot_record()["attempt_id"], first_attempt)
        self._assert_one_generation(3)
        self.assertIn(decision, self._decision_instruction())
        self.assertEqual(self._pilot_record()["report_decision"], decision)

        second_attempt = self._pilot_record()["attempt_id"]
        self.writer.report(
            role="worker", actor="worker", reference="ummanu-510", kind="blocked",
            body="the fixture service is down again", classification="external_fact",
            request_id=self._worker_report_request_id("blocked", "external_fact"),
        )
        self.assertEqual(self.tick()["to"], "blocked")
        self._return_to_ready("return-blocked-rework-round-again")

        again = self.tick()

        self.assertEqual(again["status"], "ok", again)
        self.assertEqual(again["workspace"], workspace)
        self.assertNotEqual(self._pilot_record()["attempt_id"], second_attempt)
        self._assert_one_generation(4)
        self.assertIn(decision, self._decision_instruction())
        self.assertEqual(self._pilot_record()["report_decision"], decision)

    def test_a_repeated_blocker_block_resumes_on_the_production_claim_past_its_old_verdicts(self) -> None:
        self._unobserved_card_in_progress()
        body = "Open blockers: BLOCKER-contract"
        self._red_round(1, body)
        workspace = self._pilot_record()["workspace"]
        self.assertEqual(self._red_round(2, body)["reason"], "repeated review blockers")
        self._return_to_ready("return-repeated-blocker")

        claimed = [
            action for action in self.runtime.production_tick()["actions"] if action.get("step") == "claim"
        ]

        self.assertEqual([action["workspace"] for action in claimed], [workspace])
        self.assertTrue(self.host.prepare_requires_existing[-1])
        self.host.commit = "resumed-c0ffee5678"
        self.writer.move(
            role="dispatcher", actor="dispatcher", reference="ummanu-510", target="validate",
            reason="validate the new commit", request_id="validate-resumed-round",
        )
        validated = self.tick()
        self.assertEqual(validated["action"], "review-started", validated)
        self.assertEqual(self.reader.show("ummanu-510")["state"], "review")

    def test_an_admission_refused_card_returned_to_ready_opens_a_fresh_workspace(self) -> None:
        self.observed_sprint()
        with mock.patch.object(dispatcher_claim, "live_root_project_refusal", return_value="live root"):
            self.runtime.production_tick()
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self._return_to_ready("return-admission-refused")

        self.runtime.production_tick()

        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(self.host.prepared, ["ummanu-510"])
        self.assertEqual(self.host.prepare_requires_existing, [False])

    def test_repeated_observed_red_parks_with_repeated_ids(self) -> None:
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self.tick()
        body = "Open blockers: BLOCKER-contract"
        self.assertEqual(self._red_round(1, body)["to"], "assessment")
        self._decide("rework", request_id="observer-rework-repeat")
        self.assertEqual(self.tick()["action"], "review-red-reused-worker")
        self.assertEqual(self._red_round(2, body)["to"], "assessment")
        card = self.reader.show("ummanu-510")
        self.assertEqual(card["state"], "assessment")
        self.assertIn("Repeated open blockers: BLOCKER-contract", card["comments"][-1]["body"])
        self.assertEqual(self.host.calls.count("resume_worker"), 1)

    def test_repeated_blocker_requires_named_decision_before_next_worker_round(self) -> None:
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self.tick()
        body = "Open blockers: BLOCKER-contract"
        self.assertEqual(self._red_round(1, body)["to"], "assessment")
        self._decide("rework", request_id="first-local-rework")
        self.assertEqual(self.tick()["action"], "review-red-reused-worker")
        self.assertEqual(self._red_round(2, body)["to"], "assessment")
        parked = self.reader.show("ummanu-510")
        record = self._pilot_record()

        with self.assertRaisesRegex(TaskError, "missing repeated blocker IDs: BLOCKER-contract") as raised:
            self._decide("rework", "Fix the invariant again.", request_id="changed-approach")

        self.assertEqual(raised.exception.code, "validation")
        self.assertEqual(self.reader.show("ummanu-510"), parked)
        self.assertEqual(self._pilot_record(), record)
        self.tick()
        self.assertEqual(self.reader.show("ummanu-510")["state"], "assessment")
        self.assertEqual(self.host.calls.count("resume_worker"), 1)

        decision = "BLOCKER-contract: structural contract: enforce the invariant at the current reader."
        self._decide("rework", decision, request_id="changed-approach")
        self.assertEqual(self.reader.show("ummanu-510")["comments"][-1]["marker"], "decision:rework")
        self.assertEqual(self.tick()["action"], "review-red-reused-worker")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(self.host.calls.count("resume_worker"), 2)
        self._assert_one_generation(3)
        instruction = self._task_document().split("## Observer rework decision to follow", 1)[1].split("\n## ", 1)[0]
        self.assertIn(decision, instruction)
        self.assertEqual(self._pilot_record()["report_decision"], decision)

    def test_third_red_review_blocks_a_card_with_no_observer(self) -> None:
        """Criterion: a card nobody decides for consumes a bounded number of rounds and stops.

        The first two reds open another round exactly as before. The third does not: it names the
        ceiling, leaves the checkout and the branch where the round left them, and asks a person.
        """
        self.assertEqual(RED_REVIEW_CEILING, 3, "this test drives the ceiling by hand")
        self._unobserved_card_in_progress()
        workspace = self.data_dir / "workspaces" / "ummanu-510-pilot"

        self.assertEqual(self._red_round(1)["action"], "review-red-reused-worker")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(self._red_round(2)["action"], "review-red-reused-worker")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")

        third = self._red_round(3)

        self.assertEqual(third["status"], "blocked")
        self.assertEqual(third["reason"], "red review ceiling reached")
        task = self.reader.show("ummanu-510")
        self.assertEqual(task["state"], "blocked")
        blocked_reason = task["comments"][-1]["body"]
        self.assertIn("3 substantive red reviews", blocked_reason)
        self.assertIn("no-observer ceiling", blocked_reason)
        # The ceiling stops the card; it does not throw the round's work away.
        self.assertTrue(workspace.is_dir(), "the workspace survives the ceiling")
        self.assertEqual(self.host.torn_down, [], "the checkout is kept for whoever unblocks it")
        self.assertEqual(self.host.calls.count("resume_worker"), 2, "the third red opened no further round")
        # The verdict still happened: it is recorded against the heads that earned it.
        verdicts = [
            event
            for event in self.audit_events()
            if event["kind"] == "routing" and event["payload"]["phase"] == "verdict"
        ]
        self.assertEqual([event["payload"]["outcome"] for event in verdicts], ["red", "red", "red"])

    def test_a_replayed_red_verdict_does_not_advance_the_counter_twice(self) -> None:
        """Idempotence: the same verdict is one red however many times it is written or read.

        A verdict retried under its own request id creates no second comment, and a tick that
        re-reads the board counts the same comments, so the second round still opens.
        """
        self._unobserved_card_in_progress()
        self._red_round(1)
        self._red_round(2)
        # The reviewer's client retried the same verdict, and the dispatcher tick ran again.
        self._review_red("review-red-2")
        self._review_red("review-red-2")
        task = self.reader.show("ummanu-510")

        self.assertEqual(red_review_count(task), 2)

        third = self._red_round(3)

        self.assertEqual(third["status"], "blocked")
        self.assertEqual(third["reason"], "red review ceiling reached")

    def test_the_red_counter_survives_a_dispatcher_restart(self) -> None:
        """The count is on the card, so a dispatcher that lost every record still finds it.

        Two reds, then the records are dropped and the attempt id is fresh: the tick that adopts
        the card re-reads its comments, counts the third red as the third, and blocks. Nothing
        restart-local is consulted.
        """
        self._unobserved_card_in_progress()
        self._red_round(1)
        self._red_round(2)

        self._drop_records_and_restart_attempt()

        third = self._red_round(3)

        self.assertEqual(third["status"], "blocked")
        self.assertEqual(third["reason"], "red review ceiling reached")
        task = self.reader.show("ummanu-510")
        self.assertEqual(task["state"], "blocked")
        self.assertIn("3 substantive red reviews", task["comments"][-1]["body"])

    def test_a_mechanical_gate_red_does_not_count_toward_the_ceiling(self) -> None:
        """The separation the sprint budget already makes: a red gate is not a red review.

        Two red reviews with a red gate bounce between them leaves the counter at two, so the
        card gets its third worker round instead of being blocked by CI's opinion.
        """
        self._unobserved_card_in_progress()
        self._red_round(1)
        self.host.commit = "gate-red-c0ffee1234"
        self.host.gate_results = [GateResult("red", "pytest failed", "E   assert False")]
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="done",
            request_id=self._worker_report_request_id(),
        )
        self.assertEqual(self.tick()["to"], "ci")
        gated = self.tick()
        self.assertIn("gate-red", gated["action"])

        self.assertEqual(red_review_count(self.reader.show("ummanu-510")), 1)

        self.assertEqual(self._red_round(2)["action"], "review-red-reused-worker")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")

    def test_an_observed_card_is_never_blocked_by_the_red_review_counter(self) -> None:
        """Criterion: with an observer the ceiling is the observer's judgement.

        Three reds with a rework decision on each: the card parks every time and never blocks,
        because a counter that fired here would be deciding a card the observer is still holding.
        """
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self.tick()
        for index in (1, 2, 3):
            self.host.commit = f"round{index}-c0ffee1234"
            self.writer.report(
                role="worker",
                actor="worker",
                reference="ummanu-510",
                kind="done",
                body="done",
                request_id=self._worker_report_request_id(),
            )
            self.assertEqual(self.tick()["to"], "ci")
            self.tick()
            self._review_red(f"review-red-{index}")
            reworked = self._park_and_decide("rework", request_id=f"decision-rework-{index}")
            self.assertEqual(reworked["action"], "review-red-reused-worker")

        task = self.reader.show("ummanu-510")
        self.assertEqual(red_review_count(task), 3)
        self.assertEqual(task["state"], "in_progress", "the observer decides, not the counter")

    # the report generation (secretary-1061) ----------------------------------

    def test_a_fresh_worker_is_handed_the_attempts_first_generation(self) -> None:
        self.start_dispatcher()

        self.tick()

        self._assert_one_generation(1)

    def test_each_block_classification_gets_its_own_report_request_id(self) -> None:
        """secretary-1060 made a request id an ownership claim on its payload, so one id shared by
        both classifications answers a block restated under the other one with `validation`."""
        self.start_dispatcher()
        self.tick()
        external = self._worker_report_request_id("blocked", "external_fact")
        wrong = self._worker_report_request_id("blocked", "wrong_task_definition")

        self.assertNotEqual(external, wrong)
        for classification, request_id in (("external_fact", external), ("wrong_task_definition", wrong)):
            self.writer.report(
                role="worker",
                actor="worker",
                reference="ummanu-510",
                kind="blocked",
                classification=classification,
                body="blocked",
                request_id=request_id,
            )
        with self.assertRaises(TaskError) as refused:
            self.writer.report(
                role="worker",
                actor="worker",
                reference="ummanu-510",
                kind="blocked",
                classification="wrong_task_definition",
                body="blocked",
                request_id=external,
            )
        self.assertEqual(refused.exception.code, "validation")

    def test_a_replacement_worker_opens_the_next_generation(self) -> None:
        """A red round whose session cannot take the continuation is still a new report round."""
        self.start_dispatcher()
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self._run_worker_to_validate()

        gated = self.tick()

        self.assertEqual(gated["action"], "gate-red-rework")
        self.assertIn("restart_worker", self.host.calls)
        self._assert_one_generation(2)

    def test_a_worker_respawn_stays_inside_its_report_round(self) -> None:
        """A head that died without reporting is replaced, not given a new round: the generation
        it was launched on is still the one the card is waiting for a report on."""
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "gate-red-rework")
        self._assert_one_generation(2)
        record = self._pilot_record()
        # The rework head's process genuinely died (dead heartbeat behind a missing
        # terminal), which is the reclaimable shape.
        self.host.head_pid = self._dead_pid()
        current = self.runtime.production_state.records(self.runtime.production_state.load())[
            "ummanu-510"
        ]
        self.host._write_head_pid(
            "worker",
            "ummanu-510",
            head_run=current.worker_head_run,
            leaf=current.worker_leaf,
        )
        self.host.worker_status_result = {"known": True, "live": False, "reason": "missing-terminal"}

        respawned = self.tick()

        self.assertEqual(respawned["action"], "worker-respawned")
        self._assert_one_generation(2)
        self.assertEqual(self._pilot_record()["attempt_round"], record["attempt_round"])

    def test_a_gate_red_round_keeps_its_gate_cause_through_a_respawn_and_a_stale_bounce(self) -> None:
        """secretary-1615: the round this attempt's red gate opened is told why, and so is every
        head that round is handed to afterwards: a replacement for a dead head, and the relaunch a
        same-SHA done report earns. Both run on the record that holds the gate's rejection."""
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "gate-red-rework")
        document = self._task_document()
        self.assertIn("## Mechanical gate failure to address", document)
        self.assertIn("local validation failed", document)
        self.assertIn("assert False", document)
        self.assertIn("re-report the", document)

        # Only a document rendered again can bring the section back.
        (Path(self._pilot_record()["workspace"]) / "TASK.md").unlink()
        self.host.head_pid = self._dead_pid()
        current = self.runtime.production_state.records(self.runtime.production_state.load())[
            "ummanu-510"
        ]
        self.host._write_head_pid(
            "worker",
            "ummanu-510",
            head_run=current.worker_head_run,
            leaf=current.worker_leaf,
        )
        self.host.worker_status_result = {"known": True, "live": False, "reason": "missing-terminal"}
        self.assertEqual(self.tick()["action"], "worker-respawned")
        self._assert_one_generation(2)
        respawned = self._task_document()
        self.assertIn("## Mechanical gate failure to address", respawned)
        self.assertIn("assert False", respawned)

        self.host.worker_status_result = {}
        self._report_done("the same commit again")
        self.assertEqual(self.tick()["action"], "stale-done-rework")
        bounced = self._task_document()
        self.assertIn("## Mechanical gate failure to address", bounced)
        self.assertIn("assert False", bounced)

    def test_a_retained_gate_red_continuation_is_handed_its_gate_cause(self) -> None:
        """secretary-1615: the retained conversation a red gate sends back reads the same section."""
        self.host.fail_resume_worker_reason = ""
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self.start_dispatcher()
        self._run_worker_to_validate()

        self.assertEqual(self.tick()["action"], "gate-red-reused-worker")

        document = self._task_document()
        self.assertIn("## Mechanical gate failure to address", document)
        self.assertIn("local validation failed", document)
        self.assertIn("assert False", document)

    def test_a_new_attempt_after_blocked_does_not_inherit_the_previous_gate_red(self) -> None:
        """secretary-1615, the secretary-1614 shape: a red gate bounced the card, the rework went
        Blocked, and after the red was dealt with outside the card it went back to Ready. The
        new attempt has no rejected SHA, so the same commit is a legitimate report, and its
        TASK.md must not tell it otherwise from the previous attempt's comment."""
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "gate-red-rework")
        self.assertIn("## Mechanical gate failure to address", self._task_document())
        first_attempt = self._pilot_record()["attempt_id"]
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="blocked",
            body="the red is a flake of a suite this card does not touch",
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
            reason="the failed jobs were rerun green",
            request_id="po-requeue-after-gate-flake",
        )

        self.assertEqual(self.tick()["step"], "claim")

        self.assertNotEqual(self._pilot_record()["attempt_id"], first_attempt)
        comments = self.reader.show("ummanu-510")["comments"]
        self.assertTrue(any("The mechanical validation gate is red" in item["body"] for item in comments))
        document = self._task_document()
        self.assertNotIn("Mechanical gate failure", document)
        self.assertNotIn("assert False", document)
        self.assertNotIn("re-report the same commit", document)

    def test_three_retained_red_rounds_each_get_their_own_generation(self) -> None:
        """The incident shape: one attempt, one conversation, several rework rounds. Every round
        has to be a different report identity, in the state, in the document and in the wake."""
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self.tick()
        self._assert_one_generation(1)
        generations = [1]

        for index in (1, 2, 3):
            self.host.commit = f"round{index}-c0ffee1234"
            self._report_done()
            self.assertEqual(self.tick()["to"], "ci")
            self.assertEqual(self.tick()["action"], "review-started")
            self._review_red(f"review-red-{index}")
            reworked = self._park_and_decide("rework", request_id=f"decision-rework-{index}")

            self.assertEqual(reworked["action"], "review-red-reused-worker")
            generation = self._pilot_record()["report_generation"]
            self._assert_one_generation(generation)
            self.assertIn(f"Generation {generation}", self.host.resumed_continuations[-1])
            generations.append(generation)

        self.assertEqual(generations, sorted(set(generations)), f"repeated or backwards: {generations}")
        self.assertEqual(len(generations), 4)
        self.assertEqual(self.host.resumed_workers.count(self._pilot_record()["handle"]), 3)

    def test_a_previous_generations_report_id_is_refused_in_the_next_round(self) -> None:
        """The live incident, from the worker's side: a retained head that replays the command
        from its previous turn is refused, and the round it is actually in is a different id."""
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self.tick()
        stale = self._worker_report_request_id()
        self._report_done("round one")
        self.assertEqual(self.tick()["to"], "ci")
        self.tick()
        self._review_red()
        self._park_and_decide("rework")
        self.host.commit = "round2-c0ffee1234"

        self.assertNotEqual(self._worker_report_request_id(), stale)
        with self.assertRaises(TaskError) as refused:
            self.writer.report(
                role="worker",
                actor="worker",
                reference="ummanu-510",
                kind="done",
                body="round two",
                request_id=stale,
            )

        self.assertEqual(refused.exception.code, "validation")
        self.assertEqual(refused.exception.exit_code, 2)
        # The round's own id records the report the stale one could not.
        self._report_done("round two")
        self.assertEqual(self.tick()["to"], "ci")

    def test_a_crash_before_the_wake_leaves_the_generation_durable(self) -> None:
        """Ordering: the new generation is on disk before anything wakes the worker, and the
        recovery that finishes the wake stays on that same generation."""
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        self._review_red()

        class DispatcherDied(BaseException):
            pass

        def die(task: dict, record) -> None:
            self.host.calls.append("resume_worker")
            raise DispatcherDied()

        with mock.patch.object(self.host, "resume_worker", die), self.assertRaises(DispatcherDied):
            self._park_and_decide("rework")

        crashed = self._pilot_record()
        self.assertEqual(crashed["report_generation"], 2)
        self.assertEqual(crashed["worker_continuation"]["stage"], "delivery_pending")
        self.assertEqual(self.host.resumed_workers, [], "nothing was woken on this generation yet")

        recovered = self.tick()

        self.assertEqual(recovered["action"], "review-red-reused-worker")
        self._assert_one_generation(2)
        self.assertIn("Generation 2", self.host.resumed_continuations[-1])

    def test_a_crash_between_the_generation_and_the_delivery_reuses_its_reservation(self) -> None:
        """One rework round, one generation, however many ticks it takes to finish the transition.

        The transition is completed by whichever tick finds it open, so a generation computed at
        completion time would advance again on recovery and hand the round a second number, leaving
        the worker with a document nobody is waiting on. The reservation is written with the intent,
        before the move, and completion assigns it.
        """
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        self._review_red()

        class DispatcherDied(BaseException):
            pass

        with (
            mock.patch.object(dispatcher_worker_continuation, "_deliver_red_continuation", side_effect=DispatcherDied),
            self.assertRaises(DispatcherDied),
        ):
            self._park_and_decide("rework")

        crashed = self._pilot_record()
        self.assertEqual(crashed["worker_continuation"]["stage"], "red_transition_pending")
        self.assertEqual(crashed["worker_continuation"]["reserved_generation"], 2)
        self.assertEqual(crashed["report_generation"], 2)
        self.assertEqual(self.host.resumed_workers, [], "nothing was woken on this generation yet")

        recovered = self.tick()

        self.assertEqual(recovered["action"], "review-red-reused-worker")
        self._assert_one_generation(2)
        self.assertIn("Generation 2", self.host.resumed_continuations[-1])

    def test_released_full_reason_continuation_survives_native_move_save_crash(self) -> None:
        """The released continuation and native request retain the same bytes at upgrade."""
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        self._review_red()
        self.assertEqual(self.tick()["to"], "assessment")
        body = "Repair the native replay defect and keep the worker instruction."
        self._decide("rework", body)
        task = self.reader.show("ummanu-510")
        payload = self.runtime.production_state.load()
        records = self.runtime.production_state.records(payload)
        record = records["ummanu-510"]
        original = f"Observer decision: rework. {body}"
        record.worker_continuation.begin_red_transition(
            "review", len(task["comments"]), original, "red", "rework",
            reserved_generation=2, decision_body=body)
        self.runtime.save_records(payload, records)
        request_id = _attempt_request_id(
            record.attempt_id, "review-red", "ummanu-510", str(len(task["comments"])))
        canon = self.writer.board_host.canon
        with (mock.patch.object(self.runtime, "save_records", side_effect=OSError("lost state save")),
              self.assertRaisesRegex(OSError, "lost state save")):
            dispatcher_worker_continuation.complete_red_transition(
                self.runtime, task, record, records, payload, record.attempt_id, ref="ummanu-510")
        owned = canon.committed(request_id)
        self.assertIsNotNone(owned)
        self.assertEqual(owned.reason, original)
        self.assertEqual(self._pilot_record()["report_generation"], 1)
        with mock.patch.object(self.writer.board_host, "_move_card", wraps=self.writer.board_host._move_card) as move:
            recovered = self.tick()
        self.assertEqual(recovered["action"], "review-red-reused-worker")
        move.assert_not_called()
        self.assertEqual(canon.committed(request_id), owned)
        self._assert_one_generation(2)
        prompt = self.host.resumed_continuations[-1]
        self.assertIn(str(Path(self._pilot_record()["workspace"]) / "TASK.md"), prompt)
        self.assertIn("observer decision outranks", prompt)
        self.assertEqual(self._pilot_record()["report_decision"], body)
        document = self._task_document()
        self.assertIn("## Observer rework decision to follow", document)
        self.assertIn(body, document)
        self.assertEqual(self.card_comments().count(f"[dispatcher]\n{original}"), 1)

    def test_report_and_verdict_handoffs_read_their_body_from_the_private_data_dir(self) -> None:
        """ummanu-241: with no override the worker's report and the reviewer's verdict are handed a
        body path under `<data_dir>/artifacts/bodies/<ref>` (0700, like the root above it), and the
        commands they hold read it from there and move the card: report to validate, red verdict to
        assessment."""
        # The host's own data dir: the fixture roots the fake host at `<data_dir>/workspaces`.
        bodies = Path(self.host.data_dir) / "artifacts" / "bodies" / "ummanu-510"
        with mock.patch.dict(os.environ):
            os.environ.pop("UMMANU_DISPATCHER_BODY_DIR", None)
            self.start_dispatcher()
            self.tick()
            record = self._pilot_record()
            workspace = record.get("workspace") or (self.data_dir / "workspaces" / "ummanu-510-pilot")
            document = (Path(workspace) / "TASK.md").read_text(encoding="utf-8")
            report_line = next(line for line in document.splitlines() if "--kind done" in line)
            report_body = bodies / f"ummanu-report-ummanu-510-{record['report_generation']}.md"
            self.assertIn(f"--body-file {report_body}", report_line)
            self.assertEqual(stat.S_IMODE(bodies.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(bodies.parent.stat().st_mode), 0o700)
            report_body.write_text("worker report from the private body file", encoding="utf-8")

            argv, code, errors = self._run_handed_command(report_line)

            self.assertEqual((argv[:2], code, errors), (["task", "report"], 0, ""))
            self.assertEqual(self.tick()["to"], "ci")
            self.tick()
            self.assertEqual(self.host.reviews, ["ummanu-510"])
            record = self._pilot_record()
            review = CommandHostRuntime(FakeCatalog(), self.host.data_dir, mode="noop")._review_prompt(  # type: ignore[arg-type]
                self.reader.show("ummanu-510"), str(record["attempt_id"]), int(record["review_baseline"])
            )
            verdict_line = next(line for line in review.splitlines() if "--kind red" in line)
            verdict_body = bodies / f"ummanu-verdict-ummanu-510-{record['review_baseline']}.md"
            self.assertIn(f"--body-file {verdict_body}", verdict_line)
            self.assertIn(f"--request-id {self._review_verdict_request_id('red')}", verdict_line)
            verdict_body.write_text(
                "reviewer verdict from the private body file\nOpen blockers: BLOCKER-handoff",
                encoding="utf-8",
            )

            argv, code, errors = self._run_handed_command(verdict_line)

            self.assertEqual((argv[:2], code, errors), (["task", "verdict"], 0, ""))
            self.assertEqual(self.tick()["to"], "assessment")
        bodies_on_card = [comment["body"] for comment in self.reader.show("ummanu-510")["comments"]]
        for body in ("worker report from the private body file", "reviewer verdict from the private body file"):
            self.assertTrue(any(body in text for text in bodies_on_card), body)

    def test_a_new_round_removes_the_previous_rounds_report_body(self) -> None:
        """The last thing that could make a command from a round that is over report this one.

        A request id is an ownership claim over its payload, not a lock on the round: an identical
        retry is answered from the committed event, so a report command replayed out of a retained
        conversation succeeds as long as the body it reads is byte-identical. The body file left in
        place by the round that is over is exactly how that happens, so it goes when the next round
        opens, and the replayed command fails on its first step instead.
        """
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self.tick()
        stale_id = self._worker_report_request_id()
        stale_body = Path(_body_file_path(self.data_dir, "report", "ummanu-510", 1))
        stale_body.parent.mkdir(parents=True, exist_ok=True)
        stale_body.write_text("same body", encoding="utf-8")
        self._report_done("same body")
        self.assertEqual(self.tick()["to"], "ci")
        self.tick()
        self._review_red()
        self._park_and_decide("rework")

        self.assertEqual(self._pilot_record()["report_generation"], 2)
        self.assertFalse(stale_body.exists(), "the previous round's body file outlived its round")
        # The whole reason it has to go: the id alone does not refuse this call.
        replay = self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="same body",
            request_id=stale_id,
        )
        self.assertTrue(replay["replayed"], "an identical retry is answered from its own event")
        # What the worker's command actually does now that the file is gone.
        with self.assertRaises(TaskError) as refused:
            _read_body(str(stale_body))
        self.assertEqual(refused.exception.exit_code, 2)
        self.assertEqual(refused.exception.code, "usage")

    def test_a_recreated_body_file_still_answers_a_stale_command_with_its_own_round(self) -> None:
        """The boundary this contour does not close, pinned so it is read rather than assumed.

        Nothing stops a worker writing the previous round's body path again. The command then
        carries the payload the previous round committed, and the protocol answers it as the retry
        it looks like: no new marker, no new event, and the card still waiting for this round's
        report. Refusing it means authorising the attempt's open generation inside the report
        protocol, which is a durable protocol change with its own promise about stale retries.

        What the wait does with that is no longer nothing (secretary-1063): the round it leaves
        open is closed by the dispatcher, which is the only component that knows which generation
        that is.
        """
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self.tick()
        stale_id = self._worker_report_request_id()
        stale_body = Path(_body_file_path(self.data_dir, "report", "ummanu-510", 1))
        stale_body.parent.mkdir(parents=True, exist_ok=True)
        stale_body.write_text("same body", encoding="utf-8")
        self._report_done("same body")
        self.assertEqual(self.tick()["to"], "ci")
        self.tick()
        self._review_red()
        self._park_and_decide("rework")
        markers = len(self.reader.show("ummanu-510")["comments"])

        # The retained conversation writes its old body file again and repeats its old command.
        stale_body.write_text("same body", encoding="utf-8")
        replay = self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body=_read_body(str(stale_body)),
            request_id=stale_id,
        )

        self.assertTrue(replay["replayed"])
        self.assertEqual(len(self.reader.show("ummanu-510")["comments"]), markers)
        self.assertEqual(self.tick()["action"], "waiting-worker-report")

        # And that wait ends: the head is at its prompt with nothing on the card for the open
        # generation, so it is pointed at the current command once and then the card is blocked.
        self.assertEqual(self._bounce_the_idle_worker()["action"], "worker-respawned")
        self.tick()
        self._rewind_idle()
        self.assertEqual(self.tick()["to"], "blocked")

    def test_an_adopted_card_recovers_the_generation_its_worker_is_holding(self) -> None:
        """The generation is dispatcher state, and this is the path where that state is lost. The
        document in the checkout is what the live worker is working from, so it answers."""
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self._review_red()
        self._park_and_decide("rework")
        self.assertEqual(self._pilot_record()["report_generation"], 2)
        document = self._task_document()

        self._drop_records_and_restart_attempt()
        self.tick()

        self.assertEqual(self._pilot_record()["report_generation"], 2)
        self.assertEqual(self._task_document(), document, "the adopted round rewrote its own doc")

    def test_a_lost_record_with_no_readable_document_never_reuses_a_generation(self) -> None:
        """No TASK.md to read: the reports already on the board are the floor. A generation may
        skip, because an unused id costs nothing; repeating one loses a round's report."""
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self._review_red()
        self._park_and_decide("rework")
        (Path(self._pilot_record()["workspace"]) / "TASK.md").unlink()

        self._drop_records_and_restart_attempt()
        self.tick()

        self.assertGreaterEqual(self._pilot_record()["report_generation"], 2)
