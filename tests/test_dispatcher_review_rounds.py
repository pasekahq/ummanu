"""Review rounds: reviewer panes, verdicts, held green candidates and verdict round bookkeeping."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

from tests.dispatcher_fixtures import PromptAfterStartCatalog, RecordingReviewHost
from tests.dispatcher_runtime_fixtures import DispatcherRuntimeCase
from tests.fakes.dispatcher import FakeCatalog
from tests.integration_setup import require_disposable_board_fixture
from tests.sql_backend_fixtures import PostgresBoard
from ummanu.board.sprint_read import BUDGET_UNCHARGED_INFRASTRUCTURE
from ummanu.dispatch.gate import GateResult
from ummanu.dispatch.host import CommandHostRuntime
from ummanu.dispatch.production import _budget_event_type
from ummanu.dispatch.types import STOPPED_BY_REVIEW_VERDICT, HostError
from ummanu.runtime.head import operations as head_ops
from ummanu.runtime.prompt_document import NUDGE_MAX_BYTES
from ummanu.runtime.tui_delivery import DeliveryEvidence


def setUpModule() -> None:
    """Confirm this CI shard can build its disposable board seam before tests run."""
    require_disposable_board_fixture(PostgresBoard.shared)


class DispatcherReviewTests(DispatcherRuntimeCase, unittest.TestCase):
    """Reviewer panes, verdicts and held green candidates."""

    def test_reworked_card_reruns_the_gate_instead_of_coasting(self) -> None:
        """A gate-red bounce resets the pass; the next done report is fresh code and must be gated
        again. Reusing the stale green would ship exactly the regression the gate exists to stop."""
        self.start_dispatcher()
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self._run_worker_to_validate()
        bounced = self.tick()
        self.assertEqual(bounced["action"], "gate-red-rework")
        self.assertEqual(self.host.gate_calls, ["ummanu-510"])

        self.host.commit = "gate-rework-c0ffee"
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="fixed",
            request_id=self._worker_report_request_id(),
        )
        self.assertEqual(self.tick()["to"], "ci")
        advanced = self.tick()

        self.assertEqual(advanced["action"], "review-started")
        self.assertEqual(
            self.host.gate_calls,
            ["ummanu-510", "ummanu-510"],
            "the gate must re-run for the reworked code state",
        )

    def test_red_review_relaunches_worker_for_rework(self) -> None:
        self.start_dispatcher()
        self.tick()
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="first report",
            request_id=self._worker_report_request_id(),
        )
        self.tick()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="red",
            body="fix the hermetic test\nOpen blockers: BLOCKER-fixture",
            request_id="review-red",
        )

        relaunched = self._park_and_decide("rework")

        self.assertEqual(relaunched["action"], "rework-started")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(self.host.prepared, ["ummanu-510", "ummanu-510"])
        self.assertEqual(
            self.host.stopped_reviews,
            ["review:ummanu-510"],
            "a red verdict must end the reviewer's pane",
        )
        self.assertEqual(self.host.calls.count("stop_head:worker"), 1)
        self.assertEqual(
            self.host.stopped,
            [],
            "the green gate stops the retained worker before review; a red verdict stops only the reviewer",
        )
        self.assertEqual(self.host.torn_down, [], "rework must reuse the workspace, not tear it down")

        self.host.commit = "review-rework-accepted-c0ffee"
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="rework report",
            request_id=self._worker_report_request_id(),
        )
        advanced = self.tick()

        self.assertEqual(advanced["to"], "ci")

    def test_review_persists_the_reviewer_pane_apart_from_the_worker_handle(self) -> None:
        """secretary-651: both heads of a card live in one worktree, so one `handle` field cannot
        address them. Stopping the reviewer used to mean stopping whatever `handle` last pointed
        at, and after a launch that was the reviewer's own pane."""
        self.start_dispatcher()
        self._run_worker_to_validate()

        self.assertEqual(self.tick()["action"], "review-started")

        record = self._record_json()
        self.assertEqual(record["review_handle"], "review:ummanu-510")
        self.assertEqual(record["review_leaf"], "leaf:review:ummanu-510")
        self.assertEqual(record["review_commit"], self.host.commit)
        self.assertNotEqual(record["review_handle"], record["handle"])
        self.assertEqual(
            self.host.split_from,
            ["term:ummanu-510-pilot"],
            "the reviewer pane must be split off the worker's own pane",
        )
        self.assertNotIn(
            "stop_workspace",
            self.host.calls,
            "green handoff must leave the worktree's other panes alone",
        )

    def test_interrupted_review_tick_reuses_the_existing_pane(self) -> None:
        """A tick killed between the launch and its verdict leaves the card in review_starting with
        the pane already up. Recovery must find that pane and wait, not split a second reviewer into
        the worktree next to the first."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        payload = self.runtime.production_state.load()
        payload["records"]["ummanu-510"]["state"] = "review_starting"
        self.runtime.production_state.save(payload)

        recovered = self.tick()

        self.assertEqual(recovered["action"], "waiting-review-verdict")
        self.assertEqual(self.host.reviews, ["ummanu-510"], "a second reviewer was started")
        self.assertEqual(self._record_json()["state"], "reviewing")

    def test_interrupted_review_tick_restarts_a_pane_that_did_not_survive(self) -> None:
        """The mirror case: the record says review_starting but no reviewer pane is up, so the
        launch has to be redone rather than waited on forever."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        payload = self.runtime.production_state.load()
        payload["records"]["ummanu-510"]["state"] = "review_starting"
        self.runtime.production_state.save(payload)
        self.host.review_status_result = {"known": True, "live": False, "reason": "missing-terminal"}

        recovered = self.tick()

        self.assertEqual(recovered["action"], "review-restarted")
        self.assertEqual(self.host.reviews, ["ummanu-510", "ummanu-510"])

    def test_red_verdict_clears_the_reviewer_pane_from_the_record(self) -> None:
        """The workspace comes back to the worker, so a stale reviewer handle left on the record
        would make the next round's stop close a pane that is no longer the reviewer's."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="red",
            body="fix it\nOpen blockers: BLOCKER-fixture",
            request_id="review-red-pane",
        )

        self.assertEqual(self._park_and_decide("rework")["action"], "rework-started")

        record = self._record_json()
        self.assertEqual(record["review_handle"], "")
        self.assertEqual(record["review_leaf"], "")
        self.assertEqual(record["review_commit"], "")
        self.assertEqual(record["handle"], "rework:ummanu-510")
        self.assertEqual(self.host.torn_down, [], "the checkout must survive a red verdict")

    def test_a_red_verdict_names_itself_as_the_reviewers_initiator(self) -> None:
        """secretary-1414: a reviewer that finished its round is not a reviewer that was killed,
        and only the initiator on its run tells the two apart afterwards."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="red",
            body="fix it\nOpen blockers: BLOCKER-fixture",
            request_id="review-red-initiator",
        )

        self._park_and_decide("rework")

        self.assertEqual(self.host.review_stop_initiators, [STOPPED_BY_REVIEW_VERDICT])

    def test_green_verdict_for_a_moved_checkout_is_not_merged(self) -> None:
        """The reviewer judged one commit; if the checkout has moved on, that verdict says nothing
        about what would land. The card goes back to the worker instead of merging unreviewed work."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self.host.commit = "0000000000000000"
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-drifted",
        )

        bounced = self.tick()

        self.assertEqual(bounced["action"], "review-freeze-red-rework")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(self.host.completed, [], "a verdict for another code state must not merge")
        self.assertEqual(self.host.torn_down, [])
        comments = self.reader.show("ummanu-510")["comments"]
        self.assertTrue(any("a different state of the code" in comment["body"] for comment in comments))
        self.assertIn("continuation: replacement", comments[-1]["body"])

    def test_green_verdict_for_a_descendant_checkout_is_not_merged_by_default(self) -> None:
        """A descendant can contain new commits after review; under a receiptless `ci: none` gate a
        moved checkout is never reconciled, because that policy admits only the reviewed SHA."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        reviewed = self.host.commit
        self.host.commit = "1111111111111111"
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-descendant",
        )

        bounced = self.tick()

        self.assertEqual(bounced["action"], "review-freeze-red-rework")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(self.host.completed, [])
        comments = self.reader.show("ummanu-510")["comments"]
        self.assertTrue(any("InvalidAttestation: a ci none gate admits only the reviewed SHA" in comment["body"]
                            for comment in comments))
        self.assertEqual(reviewed, "c0ffee1234567890")

    def test_green_verdict_for_the_reviewed_checkout_merges_and_tears_down(self) -> None:
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-pinned",
        )

        done = self._park_and_decide("accept")

        self.assertEqual(done["to"], "done")
        self.assertEqual(self.host.completed, ["ummanu-510"])
        self.assertEqual(self.host.torn_down, ["ummanu-510-pilot"])

    def test_review_bringup_failure_holds_the_green_candidate_without_touching_the_workspace(self) -> None:
        """A split that fails must not park the card in `reviewing` with no reviewer behind it, must
        leave the worker's checkout alone — it is the only copy of the work — and must not spend the
        round's green gate over a pane that would not open."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.host.fail_review_error = HostError("orca terminal split failed: terminal_exited")

        held = self.tick()

        self.assertEqual(held["status"], "degraded", held)
        self.assertEqual(held["action"], "review-infrastructure-retry")
        self.assertEqual(held["attempts"], 1)
        self.assertIn("infrastructure failure", held["reason"])
        self.assertIn("terminal_exited", held["reason"])
        task = self.reader.show("ummanu-510")
        self.assertEqual(task["state"], "review", "an unstartable reviewer is not a verdict")
        record = self._record_of()
        self.assertEqual(record.state, "review_starting", "the next tick launches only the reviewer")
        self.assertEqual(record.gate_state, "green", "the green gate survives the failed launch")
        self.assertEqual(record.review_infra_failures, 1)
        self.assertEqual(self.host.torn_down, [], "a failed reviewer must not remove the checkout")

    def test_a_failed_review_split_keeps_the_whole_round_for_the_next_reviewer_launch(self) -> None:
        """secretary-1401, from sprint:1300: a green exact-SHA gate, a reviewer split-pane failure,
        then a reviewer that does come up. The second launch judges the same candidate on the same
        evidence — same SHA, same receipt, same report round — and nothing behind it runs twice:
        one worker launch, one gate call, no board move to charge the sprint's budget."""
        self.start_dispatcher()
        self.catalog._adapter = {"validation": {"ci": "local", "command": "python3 -m unittest"}}
        self.host.commit = "c" * 40
        receipt = {
            "validated_sha": self.host.commit,
            "base_sha": "b" * 40,
            "gate_mode": "local",
            "required_checks": [{"name": "unit", "conclusion": "SUCCESS", "url": ""}],
            "completed_at": "2026-08-10T00:00:00+00:00",
            "command_or_check_set_digest": "a" * 64,
        }
        # Exactly one scripted answer: a second broad validation would find the queue empty and
        # fall through to the fixture's default green, so `gate_calls` below is what proves the
        # suite (and the live benchmark behind it) was not run again for the retry.
        self.host.gate_results = [GateResult("green", "initial", attestation=receipt)]
        self._run_worker_to_validate()
        report_request = self._worker_report_request_id()
        generation = self._record_of().report_generation
        self.host.fail_review_error = HostError("orca terminal split failed: terminal_exited")

        held = self.tick()
        self.host.fail_review_error = None
        started = self.tick()

        self.assertEqual(held["action"], "review-infrastructure-retry")
        self.assertEqual(held["candidate_sha"], receipt["validated_sha"])
        self.assertEqual(held["report_generation"], generation)
        self.assertEqual(started["status"], "ok")
        self.assertEqual(started["action"], "review-restarted")
        self.assertEqual(self.host.reviews, ["ummanu-510"])
        record = self._record_of()
        self.assertEqual(record.state, "reviewing")
        self.assertEqual(record.review_commit, self.host.commit, "the same candidate is reviewed")
        self.assertEqual(record.gate_attestation, receipt, "the green receipt is the same one")
        self.assertEqual(record.gate_state, "green")
        self.assertEqual(record.report_generation, generation, "no new report round was opened")
        self.assertEqual(self._worker_report_request_id(), report_request)
        self.assertEqual(record.review_infra_failures, 0, "a started reviewer ends the hold")
        self.assertEqual(self.host.gate_calls, ["ummanu-510"], "no second broad validation")
        self.assertEqual(self.host.prepared, ["ummanu-510"], "one worker launch only")
        self.assertNotIn("restart_worker", self.host.calls)
        self.assertEqual(self.host.torn_down, [])
        moves = [
            event
            for event in self.audit_events()
            if event.get("record_type") == "board.protocol_event"
            and event.get("ref") == "ummanu-510"
            and (event.get("transition") or {}).get("target") == "ci"
        ]
        self.assertEqual(
            [str((event.get("transition") or {}).get("target")) for event in moves],
            ["ci"],
            "the card never went back through Ready and never reached Blocked",
        )
        self.assertEqual(
            [event for event in self.audit_events() if _budget_event_type(event) is not None],
            [],
            "an infrastructure retry charges the sprint no budget event",
        )

    def test_an_unconfirmed_reviewer_nudge_keeps_the_head_and_the_exact_green_evidence(self) -> None:
        """An unconfirmed reviewer delivery keeps its exact green evidence.

        The reviewer receives a nudge at a task document, so an unconfirmed delivery is ambiguous
        by construction: the line is short enough that no provider has failed to take one, and the
        classification that would decide otherwise is the one that called 24 delivered prompts
        failures on the canary. The head therefore stays up and the bring-up hands it back as an
        abort, which keeps the launch intent for the next tick to adopt or stop. Everything the
        green gate left on the record is untouched, exactly as it was under the infrastructure
        retry this replaces.
        """
        self.start_dispatcher()
        self.catalog._adapter = {"validation": {"ci": "local", "command": "python3 -m unittest"}}
        self.host.commit = "d" * 40
        receipt = {
            "validated_sha": self.host.commit,
            "base_sha": "b" * 40,
            "gate_mode": "local",
            "required_checks": [{"name": "unit", "conclusion": "SUCCESS", "url": ""}],
            "completed_at": "2026-08-10T00:00:00+00:00",
            "command_or_check_set_digest": "a" * 64,
        }
        self.host.gate_results = [GateResult("green", "initial", attestation=receipt)]
        self._run_worker_to_validate()
        before = self._record_of()
        before.gate_state = "green"
        before.gate_attestation = receipt
        before.state = "review_starting"
        payload = self.runtime.production_state.load()
        self.runtime.production_state.put_records(payload, {"ummanu-510": before})
        self.runtime.production_state.save(payload)
        report_generation = before.report_generation
        report_request = self._worker_report_request_id()
        worker_identity = (before.handle, before.worker_leaf, before.worker_pid_file, before.worker_run)
        real_host = RecordingReviewHost(self.data_dir, catalog=PromptAfterStartCatalog())
        real_host.audit = self.writer.audit
        real_host.backend.start_failure = head_ops.HeadSpawnAborted(
            "the reviewer never started a turn on its nudge",
            run=None,  # type: ignore[arg-type]
            evidence=DeliveryEvidence(
                handle="reviewer",
                stage="payload_written",
                payload_bytes=120,
                payload_sha256="0123456789abcdef",
                reason="pane-stayed-ready",
            ),
        )
        self.runtime.host = real_host
        isolated_bodies = self.data_dir / "pane-stayed-ready-bodies"
        isolated_bodies.mkdir()
        with (
            mock.patch.dict(os.environ, {"UMMANU_DISPATCHER_BODY_DIR": str(isolated_bodies)}),
            mock.patch.object(
                real_host, "_signal_head", side_effect=AssertionError("unexpected head signal")
            ),
        ):
            held = self.tick()

        self.assertEqual(held["status"], "degraded", held)
        self.assertEqual(held["action"], "review-launch-aborted")
        self.assertIn("nudge", held["reason"])
        record = self._record_of()
        self.assertEqual(record.state, "review_starting")
        [start] = real_host.backend.starts
        self.assertEqual(
            record.launch_intent.get("handle"),
            f"run:{start['run'].run_id}",
            "the intent names the head, so the next tick adopts that reviewer or stops it",
        )
        self.assertEqual(record.gate_attestation, receipt)
        self.assertEqual(record.report_generation, report_generation)
        self.assertEqual(self._worker_report_request_id(), report_request)
        self.assertEqual(
            (record.handle, record.worker_leaf, record.worker_pid_file, record.worker_run),
            worker_identity,
        )
        self.assertEqual(record.review_launch_aborts, 1)
        # What the delivery boundary saw is durable card telemetry rather than a scrubbed sentence.
        self.assertEqual(record.review_delivery_failures, 1)
        evidence = record.review_delivery_evidence
        self.assertEqual(evidence["subject"], "reviewer-launch")
        self.assertEqual(evidence["stage"], "payload_written")
        self.assertEqual(evidence["reason"], "pane-stayed-ready")
        self.assertEqual(self._record_of().review_delivery_evidence, evidence, "it survives the state write")
        # The head was handed a pointer at the document, never the review.
        self.assertLessEqual(len(start["pointer"].text.encode("utf-8")), NUDGE_MAX_BYTES)
        self.assertTrue(Path(start["pointer"].document).is_file())
        self.assertEqual(
            real_host.backend.stops,
            [],
            "a delivery classification never stops a head: it may be working on the nudge",
        )

    def test_a_reviewer_that_never_starts_blocks_the_card_naming_the_held_candidate(self) -> None:
        limit = self._bound_review_infra_retries(3)
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.host.fail_review_error = HostError("orca terminal split failed: terminal_exited")

        for attempt in range(limit - 1):
            held = self.tick()
            self.assertEqual(held["attempts"], attempt + 1)

        blocked = self.tick()

        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["reason"], "host review failed")
        task = self.reader.show("ummanu-510")
        self.assertEqual(task["state"], "blocked")
        reason = task["comments"][-1]["body"]
        self.assertIn("reviewer infrastructure failed", reason)
        self.assertIn("relaunch the reviewer rather than the worker", reason)
        self.assertEqual(self.host.torn_down, [], "a failed reviewer must not remove the checkout")
        retained = self._record_of()
        self.assertEqual(retained.gate_state, "green")
        self.assertEqual(retained.state, "review_starting")
        self.assertEqual(retained.review_infra_failures, limit)
        self.runtime.production_tick()
        retained_next_tick = self._record_of()
        self.assertEqual(retained_next_tick.gate_attestation, retained.gate_attestation)
        self.assertEqual(retained_next_tick.handle, retained.handle)
        self.assertEqual(
            [
                _budget_event_type(event)
                for event in self.audit_events()
                if _budget_event_type(event) is not None
                # The production tick also refuses the neighbour, a code card linked to no sprint on
                # the project sprint:1031 reserves (secretary-1641); that block is its own card's.
                and str(event.get("ref") or "").endswith("ummanu-510")
            ],
            [BUDGET_UNCHARGED_INFRASTRUCTURE],
            # secretary-1457: the escalation is still the one budget event of this episode — the
            # retries before it produce none — but a reviewer the host never brought up is an
            # infrastructure outcome, so it is counted apart instead of spending the sprint.
            "the escalation is the only budget event, and it is the uncharged one",
        )


class DispatcherVerdictRoundTests(DispatcherRuntimeCase, unittest.TestCase):
    """Verdict round bookkeeping, result durability and validate adoption."""

    def test_second_red_verdict_in_one_attempt_is_registered(self) -> None:
        """secretary-654: attempt_id survives review:red -> rework -> report:done, so a round-less
        red request-id made round 2's verdict a replay of round 1. The write was deduped, the
        reviewer was told "recorded" and exited, and the card sat in validate until the watchdog
        escalated it with the findings lost."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")

        round_one = self._reviewer_red_request_id()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="red",
            body="round 1: fix the hermetic test\nOpen blockers: BLOCKER-fixture",
            request_id=round_one,
        )
        self.assertEqual(
            self._park_and_decide("rework", request_id="decision-rework-round-1")["action"],
            "rework-started",
        )

        self.host.commit = "round-two-c0ffee"
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="rework report",
            request_id=self._worker_report_request_id(),
        )
        self.assertEqual(self.tick()["to"], "ci")
        self.assertEqual(self.tick()["action"], "review-started")

        round_two = self._reviewer_red_request_id()
        self.assertNotEqual(round_two, round_one, "round 2 must not reuse round 1's request-id")

        before = len(self.reader.show("ummanu-510")["comments"])
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="red",
            body="round 2: the fix regressed the watchdog\nOpen blockers: BLOCKER-fixture",
            request_id=round_two,
        )
        after = self.reader.show("ummanu-510")["comments"]

        self.assertEqual(len(after), before + 1, "round 2 verdict was deduped away")
        self.assertIn("round 2", after[-1]["body"])

        reworked = self._park_and_decide(
            "rework",
            reason="BLOCKER-fixture: repair the invariant at its existing enforcement boundary.",
            request_id="decision-rework-round-2",
        )
        self.assertEqual(reworked["action"], "rework-started")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")

    def test_verdict_body_file_is_per_round(self) -> None:
        """Heads are told to leave the body file behind, so a shared name lets round 2 post
        round 1's body if the head reuses the file without rewriting it."""
        host = CommandHostRuntime(FakeCatalog(), self.data_dir, mode="noop")  # type: ignore[arg-type]
        task = {"ref": "ummanu-510", "project": "ummanu", "routing": {}}

        first = host._review_prompt(task, "attempt-1", 4)
        second = host._review_prompt(task, "attempt-1", 9)

        def body_file(doc: str) -> str:
            line = next(line for line in doc.splitlines() if "--kind red" in line)
            return line.split("--body-file ", 1)[1].split()[0]

        self.assertNotEqual(body_file(first), body_file(second))

    def test_done_report_with_uncommitted_result_blocks_before_review(self) -> None:
        self.start_dispatcher()
        self.tick()
        self.host.fail_result_reason = "worker reported done with uncommitted changes"
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="tests pass",
            request_id=self._worker_report_request_id(),
        )

        result = self.tick()

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "worker result is not durable")
        task = self.reader.show("ummanu-510")
        self.assertEqual(task["state"], "blocked")
        self.assertIn("uncommitted changes", task["comments"][-1]["body"])
        self.assertEqual(self.host.reviews, [])
        terminal = next(
            event for event in self.audit_events() if "worker-result-blocked" in event["request_id"]
        )
        self.assertEqual(terminal["data"]["terminal_taxonomy"]["blocked_reason"], "implementation")
        self.assertEqual(_budget_event_type(terminal), "blocked")

    def test_not_durable_worker_result_retries_an_unconfirmed_stop_before_blocking(self) -> None:
        self.start_dispatcher()
        self.tick()
        self.host.fail_result_reason = "worker reported done with uncommitted changes"
        self.host.fail_stop_head_reason = "Orca cannot confirm terminal stop"
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="tests pass",
            request_id=self._worker_report_request_id(),
        )

        refused = self.tick()

        self.assertEqual(refused["action"], "worker-stop-unconfirmed")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertIn("ummanu-510", self.runtime.production_state.load()["records"])
        self.assertIn("stop_head:worker", self.host.calls)
        self.assertNotIn("stop_workspace", self.host.calls)

        self.host.fail_stop_head_reason = ""
        blocked = self.tick()

        self.assertEqual(blocked["reason"], "worker result is not durable")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertNotIn("ummanu-510", self.runtime.production_state.load()["records"])

    def test_validate_adoption_restores_workspace_from_claim(self) -> None:
        self.start_dispatcher()
        self.board.move(12, "validate")
        self.board.save_metadata(12, claim="ummanu-510-pilot")

        result = self.tick()

        self.assertEqual(result["action"], "review-started")
        self.assertEqual(self.host.reviews, ["ummanu-510"])

    def test_validate_adoption_processes_existing_review_verdict(self) -> None:
        self.start_dispatcher()
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="done",
            request_id="existing-report",
        )
        self.board.move(12, "validate")
        self.board.save_metadata(12, claim="ummanu-510-pilot")
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="green",
            request_id="existing-verdict",
        )

        result = self._park_and_decide("accept")

        self.assertEqual(result["to"], "done")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "done")
        self.assertEqual(self.host.reviews, [])

    def test_host_error_comment_is_scrubbed(self) -> None:
        self.start_dispatcher()
        self.host.fail_prepare_reason = (
            "setup failed: API_TOKEN=secret-token raw abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMN123456789"
        )

        result = self.tick()

        self.assertEqual(result["status"], "blocked")
        task = self.reader.show("ummanu-510")
        self.assertEqual(task["state"], "blocked")
        body = task["comments"][-1]["body"]
        self.assertIn("API_TOKEN=<redacted>", body)
        self.assertNotIn("secret-token", body)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMN123456789", body)
