"""Assessment park, release and partial-report park, including crash recovery and record loss."""

from __future__ import annotations

import time
import unittest
from unittest import mock

from tests.dispatcher_runtime_fixtures import DispatcherRuntimeCase
from tests.integration_setup import require_disposable_board_fixture
from tests.sql_backend_fixtures import PostgresBoard
from ummanu.dispatch.gate import GATE_PENDING_STALL_SECONDS, GateResult
from ummanu.dispatch.review_packet import dispositions, resolve_review_evidence
from ummanu.dispatch.runtime import DispatcherRuntime
from ummanu.dispatch.worker_lifecycle import WorkerContinuationStage
from ummanu.tasks import TaskError, task_audit_for


def setUpModule() -> None:
    """Confirm this CI shard can build its disposable board seam before tests run."""
    require_disposable_board_fixture(PostgresBoard.shared)


class DispatcherParkTests(DispatcherRuntimeCase, unittest.TestCase):
    """Verdicts park in assessment before any merge, release or rework."""

    # the verdict seam (secretary-1031) ---------------------------------------

    def test_a_green_verdict_parks_before_it_merges(self) -> None:
        """The ordering proof, in two halves.

        The release effect is broken before the verdict is even given. The verdict's own tick
        parks the card and stops there, so the failure never happens: nothing merged, nothing
        torn down. Then the decision is recorded and the broken effect does run, and the card is
        still parked in Assessment rather than merged, blocked or sent back for rework.
        """
        self.start_dispatcher()
        self.host.fail_complete_reason = "merge push failed: ! [rejected] non-fast-forward"
        self._run_worker_to_validate()
        self.tick()  # gate green -> review started
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-parks",
        )

        parked = self.tick()

        self.assertEqual(parked["to"], "assessment")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "assessment")
        self.assertEqual(self.host.completed, [], "nothing was merged")
        self.assertEqual(self.host.torn_down, [], "the checkout is kept for the decision")
        self.assertEqual(
            self._parked_record()["worker_continuation"]["stage"],
            WorkerContinuationStage.ASSESSMENT_PARKED.value,
        )
        # The reviewer is stopped cleanly and the worker of the round is still owned.
        self.assertEqual(self.host.stopped_reviews, ["review:ummanu-510"])
        self.assertEqual(self.host.stopped, [])
        self.assertTrue(self._parked_record()["worker_continuation"]["session_held"])
        # The reviewed commit outlives the reviewer's pane: the release may land that and nothing
        # else, however long the decision takes.
        self.assertEqual(self._parked_record()["review_commit"], self.host.commit)

        # And it stays parked: an undecided card is not something a later tick acts on.
        waiting = self.tick()

        self.assertEqual(waiting["action"], "waiting-observer-decision")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "assessment")
        self.assertEqual(self.host.completed, [])

        # Now record the decision, so the broken effect is actually reached.
        self._decide("accept")

        failed = self.tick()

        self.assertEqual(failed["status"], "blocked")
        self.assertIn("complete_green", self.host.calls, "the release effect was exercised")
        self.assertEqual(self.host.completed, [], "nothing was merged")
        self.assertEqual(self.host.torn_down, [])
        self.assertEqual(self.host.resumed_workers, [], "and it was not reworked either")
        # A release the dispatcher cannot carry out goes to Blocked with the reason on it, which
        # is where a merge that cannot land has always ended up. Keeping the card parked and
        # taking the decision back down is the deferred recovery card, not this one.
        card = self.reader.show("ummanu-510")
        self.assertEqual(card["state"], "blocked")
        self.assertIn("non-fast-forward", card["comments"][-1]["body"])
        self.assertEqual(self.host.calls.count("complete_green"), 1)

    def test_green_observer_rework_binds_the_parked_predecessor_to_the_new_report(self) -> None:
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        reviewed = self.host.commit
        review_request = self._review_verdict_request_id("green")
        self.writer.verdict(
            role="reviewer", actor="reviewer", reference="ummanu-510", kind="green",
            body="GREEN: invariants hold.", request_id=review_request,
        )
        self.assertEqual(self.tick()["to"], "assessment")
        parked = self._parked_record()
        reason = "Accept BLOCKER-observer-packet: carry this GREEN predecessor through rework."
        self._decide("rework", reason=reason)
        # A mutable worktree cannot replace the SHA the accepted park reviewed.
        self.host.commit = "b" * 40
        self.assertEqual(self.tick()["action"], "review-red-reused-worker")
        record = self._parked_record()
        self.assertEqual(record["previous_reviewed_sha"], reviewed)
        self.assertEqual(record["previous_blockers"], "GREEN: invariants hold.")
        self.assertEqual(record["report_generation"], parked["report_generation"] + 1)
        self.assertEqual(record["review_commit"], "")
        self.assertEqual(record["report_decision"], reason)
        report = "BLOCKER-observer-packet: fixed; commit: " + self.host.commit
        self._report_done(report)
        task = self.reader.show("ummanu-510")
        events = task_audit_for(self.board).events("ummanu-510")
        evidence = resolve_review_evidence(
            task, events, attempt=record["attempt_id"], generation=record["report_generation"],
            decision=record["report_decision"], decision_id=record["report_decision_id"],
            review_id=record["previous_review_id"], previous=record["previous_blockers"],
        )
        self.assertEqual(evidence.verdict, "green")
        self.assertEqual(evidence.decision, reason)
        self.assertEqual(evidence.report, report)
        self.assertEqual(evidence.diagnostic, "applicable round/spec evidence")
        self.assertEqual(dispositions(evidence), [(
            "BLOCKER-observer-packet", "fixed (reported, verify independently); commit: " + self.host.commit,
        )])

    def test_a_red_verdict_parks_before_the_worker_continues(self) -> None:
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self._review_red()

        parked = self.tick()

        self.assertEqual(parked["to"], "assessment")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "assessment")
        self.assertEqual(self.host.resumed_workers, [], "no rework round was opened")
        self.assertNotIn("restart_worker", self.host.calls)
        self.assertEqual(self._parked_record()["attempt_round"], 1)

        waiting = self.tick()

        self.assertEqual(waiting["action"], "waiting-observer-decision")
        self.assertEqual(self.host.resumed_workers, [])

    def test_a_mechanical_gate_verdict_never_passes_through_assessment(self) -> None:
        """CI and the local gate resolve in Validate, before the observer is ever involved."""
        self.start_dispatcher()
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self._run_worker_to_validate()

        gated = self.tick()

        self.assertEqual(gated["action"], "gate-red-rework")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")

    def test_a_gate_that_turns_red_under_a_green_verdict_bounces_from_validate(self) -> None:
        """The pre-merge re-check stays on the Validate side: a card only parks once the
        mechanical state is green, so a red gate is never a question for the observer."""
        self.start_dispatcher()
        self.host.gate_results = [GateResult("green", "green"), GateResult("red", "CI went red")]
        self._run_worker_to_validate()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-late-red-gate",
        )

        bounced = self.tick()

        self.assertEqual(bounced["action"], "merge-gate-red-rework")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")

    def test_a_pending_gate_under_a_green_verdict_waits_in_validate(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [GateResult("green", "green"), GateResult("pending", "CI running")]
        self._run_worker_to_validate()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-pending-gate",
        )

        waiting = self.tick()

        self.assertEqual(waiting["action"], "merge-gate-pending")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "review")

    def test_a_stalled_pending_merge_gate_blocks_at_the_same_ceiling(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [
            GateResult("green", "green"),
            GateResult("pending", "CI rerun queued"),
            GateResult("pending", "CI rerun queued"),
        ]
        self._run_worker_to_validate()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-pending-stall",
        )
        self.assertEqual(self.tick()["action"], "merge-gate-pending")
        payload = self.runtime.production_state.load()
        record = payload["records"]["ummanu-510"]
        record["gate_pending_since"] = time.time() - GATE_PENDING_STALL_SECONDS - 1
        self.runtime.production_state.save(payload)

        stalled = self.tick()

        self.assertEqual(stalled["to"], "blocked")
        self.assertEqual(stalled["step"], "review")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")

    def test_a_stalled_pending_release_gate_blocks_at_the_same_ceiling(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [
            GateResult("green", "green"),
            GateResult("green", "green"),
            GateResult("pending", "CI rerun queued"),
            GateResult("pending", "CI rerun queued"),
        ]
        self._run_worker_to_validate()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-release-pending-stall",
        )
        self.assertEqual(self.tick()["to"], "assessment")
        self._decide("accept")
        self.assertEqual(self.tick()["action"], "merge-gate-pending")
        payload = self.runtime.production_state.load()
        record = payload["records"]["ummanu-510"]
        record["gate_pending_since"] = time.time() - GATE_PENDING_STALL_SECONDS - 1
        self.runtime.production_state.save(payload)

        stalled = self.tick()

        self.assertEqual(stalled["to"], "blocked")
        self.assertEqual(stalled["step"], "assessment")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")

    def test_a_reslice_decision_stops_the_heads_and_keeps_the_workspace(self) -> None:
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self._review_red()

        resliced = self._park_and_decide("reslice")

        self.assertEqual((resliced["to"], resliced["decision"]), ("blocked", "reslice"))
        card = self.reader.show("ummanu-510")
        self.assertEqual(card["state"], "blocked")
        self.assertIn("Observer decision: reslice", card["comments"][-1]["body"])
        self.assertIn("stop_head:worker", self.host.calls)
        self.assertEqual(self.host.torn_down, [], "the recut starts from the work that is there")

    def test_a_parked_card_survives_a_dispatcher_restart_with_its_worker(self) -> None:
        """Criterion 3: the park is on disk, so a dispatcher that comes back finds the card still
        waiting, the workspace still owned and the round's own conversation still resumable."""
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        before = self.runtime.production_state.load()["records"]["ummanu-510"]
        self._review_red()
        self.assertEqual(self.tick()["to"], "assessment")

        restarted = DispatcherRuntime(
            self.reader,
            self.writer,
            task_audit_for(self.board),
            self.data_dir,
            self.catalog,  # type: ignore[arg-type]
            self.host,  # type: ignore[arg-type]
            owner="ummanu-pilot",
        )

        self.assertEqual(self.tick(restarted)["action"], "waiting-observer-decision")
        parked = restarted.production_state.load()["records"]["ummanu-510"]
        self.assertEqual(parked["workspace"], before["workspace"])
        self.assertEqual(parked["handle"], before["handle"])
        self.assertTrue(parked["worker_continuation"]["session_held"])

        self._decide("rework")
        reworked = self.tick(restarted)

        self.assertEqual(reworked["action"], "review-red-reused-worker")
        self.assertEqual(self.host.resumed_workers, [before["handle"]])

    def test_a_release_move_carries_its_decision_into_the_audit(self) -> None:
        """Criterion 4: the transition out of Assessment names the decision it performed, so the
        seam is checkable from the audit without reading a comment."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-audited",
        )

        self.assertEqual(self._park_and_decide("accept")["to"], "done")

        audit = task_audit_for(self.board)
        decided = audit.events("ummanu-510", kind="decided")[-1]
        moved = [
            event
            for event in audit.events("ummanu-510")
            if event.get("record_type") == "board.protocol_event"
            and (event.get("transition") or {}).get("source") == "assessment"
        ]
        self.assertEqual(decided["kind"], "card.decided")
        self.assertEqual(decided["data"]["decision"], "accept")
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0]["transition"]["target"], "done")

    def test_a_checkout_that_moved_while_parked_blocks_the_release(self) -> None:
        """The reviewed commit is the only thing a release may land, and a park can last a while.
        A card whose checkout moved under it is a release that cannot be carried out, so it goes
        to Blocked naming the commit the decision was made about."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        reviewed = self.host.commit
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-drift-while-parked",
        )
        self.assertEqual(self.tick()["to"], "assessment")
        self.host.commit = "moved-under-the-park-c0ffee"
        self._decide("accept")

        blocked = self.tick()

        self.assertEqual(blocked["status"], "blocked")
        card = self.reader.show("ummanu-510")
        self.assertEqual(card["state"], "blocked")
        self.assertIn(reviewed[:12], card["comments"][-1]["body"])
        self.assertEqual(self.host.completed, [])
        self.assertEqual(self.host.torn_down, [])

    def test_a_crash_inside_the_release_resumes_the_parked_card(self) -> None:
        """A tick that dies inside the merge itself. There is no half-release state to recover:
        the card resumes parked with the decision still standing, and the next tick runs the
        release from the top. Telling a publish that landed from one that did not, so the retry
        can be skipped, is the deferred recovery card."""
        self.start_dispatcher()
        self._drive_to_green_verdict()
        self.assertEqual(self.tick()["to"], "assessment")
        self._decide("accept")

        def die_before_publishing(task: dict, record) -> None:
            raise OSError("the dispatcher died on its way into the merge")

        with mock.patch.object(self.host, "complete_green", die_before_publishing):  # noqa: SIM117
            with self.assertRaises(OSError):
                self.tick()

        self.assertEqual(self.reader.show("ummanu-510")["state"], "assessment")
        self.assertEqual(
            self._parked_record()["worker_continuation"]["stage"],
            WorkerContinuationStage.ASSESSMENT_PARKED.value,
            "the card resumes parked, with the decision still the only thing standing",
        )
        self.assertEqual(self.host.completed, [])

        recovered = self.tick()

        self.assertEqual(recovered["to"], "done")
        self.assertEqual(self.host.completed, ["ummanu-510"])
        self.assertEqual(
            self.host.calls.count("complete_green"),
            1,
            "the crashed attempt never reached the host's own merge, and recovery ran it once",
        )

    def test_a_card_with_no_observer_merges_on_the_verdict_tick(self) -> None:
        """A green verdict crosses Assessment and releases automatically without an observer."""
        self.start_dispatcher()
        self.unobserved_card()
        self._drive_to_green_verdict()

        merged = self.tick()

        self.assertEqual(merged["to"], "done")
        self.assertEqual(self.host.completed, ["ummanu-510"])

        from ummanu.board.audit_contract import card_transition_of
        stages = [(card_transition_of(event) or ("", ""))[1]
                  for event in self.writer.audit.events("ummanu-510")]
        self.assertEqual([stage for stage in stages if stage in {"ci", "review", "assessment", "done"}],
                         ["ci", "review", "assessment", "done"])

    def test_reviewed_managed_assessment_waits_after_sprint_stop_and_record_loss(self) -> None:
        self._managed_park_keeps_decision_authority(reviewed=True, status="stopped")

    def test_reviewed_managed_assessment_waits_after_sprint_close_and_record_loss(self) -> None:
        self._managed_park_keeps_decision_authority(reviewed=True, status="closed")

    def test_skipped_managed_assessment_waits_after_sprint_stop_and_record_loss(self) -> None:
        self._managed_park_keeps_decision_authority(reviewed=False, status="stopped")

    def test_skipped_managed_assessment_waits_after_sprint_close_and_record_loss(self) -> None:
        self._managed_park_keeps_decision_authority(reviewed=False, status="closed")

    def test_reviewed_automatic_park_replays_before_its_board_move(self) -> None:
        self._automatic_park_recovery(reviewed=True, landed=False)

    def test_skipped_automatic_park_replays_before_its_board_move(self) -> None:
        self._automatic_park_recovery(reviewed=False, landed=False)

    def test_reviewed_automatic_entry_releases_after_record_loss(self) -> None:
        self._automatic_park_recovery(reviewed=True, landed=True)

    def test_skipped_automatic_entry_releases_after_record_loss(self) -> None:
        self._automatic_park_recovery(reviewed=False, landed=True)

    def test_a_card_whose_sprint_declares_no_observer_reworks_on_the_verdict_tick(self) -> None:
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self.sprints.rows["sprint:1031"]["observer"] = {"kind": "none"}
        self._run_worker_to_validate()
        self.tick()
        self._review_red()

        reworked = self.tick()

        self.assertEqual(reworked["action"], "review-red-reused-worker")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")

    def test_a_closed_sprint_does_not_park_the_cards_it_left_behind(self) -> None:
        self.start_dispatcher()
        self.sprints.rows["sprint:1031"]["status"] = "closed"
        self.board.add_sprint("sprint:1031", status="closed")
        self._drive_to_green_verdict()

        merged = self.tick()

        self.assertEqual(merged["to"], "done")

        from ummanu.board.audit_contract import card_transition_of
        stages = [(card_transition_of(event) or ("", ""))[1]
                  for event in self.writer.audit.events("ummanu-510")]
        self.assertEqual([stage for stage in stages if stage in {"ci", "review", "assessment", "done"}],
                         ["ci", "review", "assessment", "done"])

    def test_an_unreadable_sprint_board_refuses_release(self) -> None:
        """Unknown sprint routing cannot authorize merge or teardown."""
        self.start_dispatcher()
        self.sprints.rows.clear()
        self._drive_to_green_verdict()

        with self.assertRaises(TaskError):
            self.tick()
        self.assertEqual(self.host.completed, [])
        self.assertNotIn("teardown", self.host.calls)

    def test_a_crash_between_the_verdict_and_the_park_resumes_parked(self) -> None:
        """Boundary one. The verdict is durable before the board moves, so the recovery of a
        tick that died in between is the park itself, never a re-decision of the verdict."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self._review_red()
        real_move = self.writer.move

        def fail_the_park(**kwargs):
            if kwargs.get("target") == "assessment":
                raise OSError("dispatcher died before the park's board move")
            return real_move(**kwargs)

        with mock.patch.object(self.writer, "move", fail_the_park), self.assertRaises(OSError):
            self.tick()

        stranded = self._parked_record()
        self.assertEqual(
            stranded["worker_continuation"]["stage"],
            WorkerContinuationStage.ASSESSMENT_PENDING.value,
        )
        self.assertEqual(self.reader.show("ummanu-510")["state"], "review")
        self.assertEqual(self.host.resumed_workers, [])

        recovered = self.tick()

        self.assertEqual(recovered["to"], "assessment")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "assessment")
        self.assertEqual(
            self._parked_record()["worker_continuation"]["stage"],
            WorkerContinuationStage.ASSESSMENT_PARKED.value,
        )

    def test_a_partial_report_parks_in_assessment_without_a_review(self) -> None:
        self.start_dispatcher()
        self.tick()
        self._report_partial()

        parked = self.tick()

        self.assertEqual(parked["to"], "assessment")
        card = self.reader.show("ummanu-510")
        self.assertEqual(card["state"], "assessment")
        self.assertEqual(self._partial_park_moves(), 1)
        self.assertIn(
            self.PARTIAL_REPORT.strip(),
            next(c["body"] for c in card["comments"] if c.get("marker") == "report:partial"),
        )
        record = self._parked_record()
        self.assertEqual(
            record["worker_continuation"]["stage"], WorkerContinuationStage.ASSESSMENT_PARKED.value
        )
        self.assertTrue(record["worker_continuation"]["session_held"])
        self.assertEqual(len(self.host.retained_workers), 1)
        self.assertEqual(self.host.stopped, [])
        self.assertEqual(self.host.reviews, [], "no review is launched")
        self.assertEqual(self.host.gate_calls, [])

        waiting = self.tick()

        self.assertEqual(waiting["action"], "waiting-observer-decision")
        self.assertEqual(self.host.reviews, [])

    def test_a_partial_park_refuses_accept_and_reworks_the_held_worker(self) -> None:
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self.tick()
        self._report_partial()
        self.assertEqual(self.tick()["to"], "assessment")
        generation = self._parked_record()["report_generation"]

        with self.assertRaises(TaskError) as refused:
            self._decide("accept")

        self.assertEqual(refused.exception.code, "validation")
        self.assertIn("rework or reslice", refused.exception.message)
        self.assertEqual(self.reader.show("ummanu-510")["state"], "assessment")

        reason = "Rework: finish the parser only; the writer becomes its own card."
        self._decide("rework", reason=reason)
        reworked = self.tick()

        self.assertEqual(reworked["action"], "review-red-reused-worker")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(len(self.host.resumed_workers), 1)
        self.assertEqual(self._parked_record()["report_decision"], reason)
        self.assertIn(reason, self._task_document())
        self._assert_one_generation(generation + 1)
        self.assertEqual(self.host.reviews, [])

    def test_a_partial_park_reslices_to_blocked(self) -> None:
        self.start_dispatcher()
        self.tick()
        self._report_partial()

        resliced = self._park_and_decide("reslice")

        self.assertEqual((resliced["to"], resliced["decision"]), ("blocked", "reslice"))
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertIn("stop_head:worker", self.host.calls)
        self.assertEqual(self.host.reviews, [])

    def test_a_crash_before_the_partial_park_move_moves_the_card_once(self) -> None:
        self._crash_at_the_partial_park_then_recover(landed=False)

    def test_a_crash_after_the_partial_park_move_moves_the_card_once(self) -> None:
        self._crash_at_the_partial_park_then_recover(landed=True)

    def test_a_crash_between_the_park_and_the_release_resumes_parked(self) -> None:
        """Boundary two. The card is on the board in Assessment and the record died before its
        checkpoint: the single well-defined state is parked, with the decision re-read from the
        card rather than replayed from anything the dead tick believed."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-crash",
        )
        real_save = self.runtime.production_state.save

        def die_after_the_park(payload: dict) -> None:
            record = payload.get("records", {}).get("ummanu-510", {})
            if record.get("state") == "assessment":
                raise OSError("dispatcher died after the park's board move")
            real_save(payload)

        with mock.patch.object(self.runtime.production_state, "save", die_after_the_park):  # noqa: SIM117
            with self.assertRaises(OSError):
                self.tick()

        self.assertEqual(self.reader.show("ummanu-510")["state"], "assessment")
        self.assertEqual(
            self._parked_record()["worker_continuation"]["stage"],
            WorkerContinuationStage.ASSESSMENT_PENDING.value,
        )

        recovered = self.tick()

        self.assertEqual(recovered["to"], "assessment")
        self.assertEqual(self.host.completed, [], "recovery merges nothing on its own")
        self._decide("accept")

        released = self.tick()

        self.assertEqual(released["to"], "done")
        self.assertEqual(self.host.completed, ["ummanu-510"])

    def test_a_parked_card_whose_record_was_lost_is_adopted_as_parked(self) -> None:
        """A dispatcher restart over a parked card: the board is the fact, and the decision is
        still the only thing that moves it."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self._review_red()
        self.assertEqual(self.tick()["to"], "assessment")
        self._drop_records_and_restart_attempt()

        adopted = self.tick()

        self.assertEqual(adopted["action"], "waiting-observer-decision")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "assessment")
        record = self._parked_record()
        self.assertEqual(record["state"], "assessment")
        self.assertEqual(
            record["worker_continuation"]["stage"],
            WorkerContinuationStage.ASSESSMENT_PARKED.value,
        )

        self._decide("rework")
        reworked = self.tick()

        # Nothing proves the old session is still suspended, so the rework opens a replacement
        # behind a confirmed stop of the checkout rather than resuming a conversation on trust.
        self.assertEqual(reworked["action"], "rework-started")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(self.host.resumed_workers, [])
        self.assertLess(self.host.calls.index("stop_workspace"), self.host.calls.index("restart_worker"))
