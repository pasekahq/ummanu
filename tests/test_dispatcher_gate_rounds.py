"""Gate red rounds, rejected SHAs, gate transport retries and the merge and release gates."""

from __future__ import annotations

import unittest
from unittest import mock

from tests.dispatcher_runtime_fixtures import DispatcherRuntimeCase
from tests.integration_setup import require_disposable_board_fixture
from tests.sql_backend_fixtures import PostgresBoard
from ummanu.dispatch.gate import (
    GATE_TRANSPORT_MAX_ATTEMPTS,
    LOCAL_GATE_DEFERRED,
    LOCAL_GATE_TIMEOUT,
    GateResult,
)
from ummanu.dispatch.production import _budget_event_type
from ummanu.dispatch.types import GateTransportError, HostError
from ummanu.dispatch.worker_lifecycle import WorkerContinuationStage


def setUpModule() -> None:
    """Confirm this CI shard can build its disposable board seam before tests run."""
    require_disposable_board_fixture(PostgresBoard.shared)


class DispatcherGateRoundTests(DispatcherRuntimeCase, unittest.TestCase):
    """Gate red rounds, rejected SHAs, transport retries and merge gates."""

    def test_a_retained_worker_of_unclear_liveness_is_stopped_before_the_reviewer(self) -> None:
        """Retention is a record; the heartbeat decides. An unclear answer costs the session."""
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.host.retained_worker_alive = False

        started = self.tick()

        record = self.runtime.production_state.load()["records"]["ummanu-510"]
        self.assertEqual(started["action"], "review-started")
        self.assertIn("stop_head:worker", self.host.calls)
        self.assertLess(self.host.calls.index("stop_head:worker"), self.host.calls.index("start_review"))
        self.assertEqual(record["worker_continuation"], {})
        self._review_red()

        reworked = self._park_and_decide("rework")

        self.assertEqual(reworked["action"], "rework-started")
        self.assertEqual(self.host.resumed_workers, [])
        self.assertEqual(self.host.calls.count("restart_worker"), 1)

    def test_gate_red_with_an_old_record_stops_before_replacement(self) -> None:
        """A pre-retention record cannot turn unknown worker liveness into a second writer."""
        self.start_dispatcher()
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self._run_worker_to_validate()
        # The head is up and suspended; only the record forgot about it, the way one written by a
        # dispatcher that predates retention would have.
        payload = self.runtime.production_state.load()
        payload["records"]["ummanu-510"]["worker_continuation"] = {}
        self.runtime.production_state.save(payload)
        self.host.calls.clear()

        gated = self.tick()

        self.assertEqual(gated["action"], "gate-red-rework")
        self.assertEqual(self.host.calls.count("restart_worker"), 1)
        self.assertLess(self.host.calls.index("stop_head:worker"), self.host.calls.index("restart_worker"))

    def test_gate_red_retries_an_unconfirmed_stop_before_a_replacement(self) -> None:
        """A non-retained worker cannot strand the card after a red gate stop refusal.

        The red transition is already durable and the card is already back with the worker: what
        the refusal costs is the replacement, and the next tick picks the transition up from the
        record rather than re-running the gate.
        """
        self.start_dispatcher()
        self.host.gate_results = [
            GateResult("red", "local validation failed", "assert False"),
            GateResult("red", "local validation failed", "assert False"),
        ]
        self._run_worker_to_validate()
        payload = self.runtime.production_state.load()
        payload["records"]["ummanu-510"]["worker_continuation"] = {}
        self.runtime.production_state.save(payload)
        self.host.fail_stop_head_reason = "Orca cannot confirm terminal stop"

        stopped = self.tick()

        self.assertEqual(stopped["action"], "worker-stop-unconfirmed")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(self.host.calls.count("restart_worker"), 0)
        record = self.runtime.production_state.load()["records"]["ummanu-510"]
        self.assertEqual(
            record["worker_continuation"]["stage"],
            WorkerContinuationStage.RED_TRANSITION_PENDING.value,
        )

        self.host.fail_stop_head_reason = ""
        retried = self.tick()

        self.assertEqual(retried["action"], "gate-red-rework")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(self.host.calls.count("restart_worker"), 1)

    def test_failed_retention_with_an_unconfirmed_stop_never_enters_validate(self) -> None:
        self.start_dispatcher()
        self.tick()
        self.host.fail_retain_worker_reason = "head is gone"
        self.host.fail_stop_head_reason = "Orca cannot confirm terminal stop"
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="done",
            request_id=self._worker_report_request_id(),
        )

        outcome = self.tick()

        self.assertEqual(outcome["action"], "worker-stop-unconfirmed")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")

    def test_gate_red_bounces_card_to_worker(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self._run_worker_to_validate()

        gated = self.tick()

        self.assertEqual(gated["action"], "gate-red-rework")
        task = self.reader.show("ummanu-510")
        self.assertEqual(task["state"], "in_progress")
        self.assertIn("The mechanical validation gate is red", task["comments"][-2]["body"])
        self.assertIn("continuation: replacement", task["comments"][-1]["body"])
        self.assertEqual(self.host.reviews, [])
        # worker prepared once at claim, once on the gate-red relaunch
        self.assertEqual(self.host.prepared, ["ummanu-510", "ummanu-510"])

    def test_a_publication_refusal_reads_as_one_on_the_card_and_is_bounded(self) -> None:
        """secretary-1540. A branch that could not be published is not a red CI run, and the card
        has to say which one happened: no check ran, so there is nothing for the worker to fix in
        the code. The class is persisted, so it is not flattened into `substantive` where a later
        tick reads it, and the ordinary stale-done bound is what stops it from repeating forever —
        one bounce, then Blocked for a human, because nothing the worker does moves a foreign ref.
        """
        self.start_dispatcher()
        self.host.gate_results = [
            GateResult(
                "red",
                "branch `pipeline/ummanu-510` was not published: `origin/...` is at "
                "`beefbeefbeef`, not the `c0ffeec0ffee` this dispatcher last published — someone "
                "else pushed to the card branch",
                "expected origin/... = c0ffee\nobserved origin/... = beefbeef",
                failure_class="publication",
                failure_reason="remote-branch-moved",
            )
        ]
        self._run_worker_to_validate()

        gated = self.tick()

        self.assertEqual(gated["action"], "gate-red-rework")
        body = self.reader.show("ummanu-510")["comments"][-2]["body"]
        self.assertIn("never reached CI", body)
        self.assertIn("could not be published", body)
        self.assertIn("No check ran", body)
        self.assertNotIn("The mechanical validation gate is red", body)
        record = self._pilot_record()
        self.assertEqual(record["rejected_failure_class"], "publication")
        self.assertEqual(record["rejected_failure_reason"], "remote-branch-moved")

        # An unchanged done report is not a retry of the publication: it takes the stale-done
        # bound, one bounce and then a human.
        self._report_done("the branch is not mine to move")
        self.assertEqual(self.tick()["action"], "stale-done-rework")
        self._report_done("still not mine")
        self.assertEqual(self.tick()["reason"], "worker repeatedly reported rejected SHA")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")

    def test_repeated_gate_red_for_the_same_reason_is_marked_as_a_second_pass(self) -> None:
        """secretary-766: a second bounce for the identical failure must say so, or it reads to
        the worker (and the PO) as if `restart_worker` silently did nothing the first time."""
        self.start_dispatcher()
        self.host.gate_results = [
            GateResult("red", "local validation failed", "assert False"),
            GateResult("red", "local validation failed", "assert False"),
        ]
        self._run_worker_to_validate()
        first = self.tick()
        self.assertEqual(first["action"], "gate-red-rework")
        self.assertNotIn("Repeat return", self.reader.show("ummanu-510")["comments"][-1]["body"])

        self.runtime.production_state.load()["records"]["ummanu-510"]
        self.host.commit = "newc0ffee1234567"
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="fixed",
            request_id=self._worker_report_request_id(),
        )
        self.assertEqual(self.tick()["to"], "ci")

        second = self.tick()

        self.assertEqual(second["action"], "gate-red-rework")
        self.assertIn("Repeat return", self.reader.show("ummanu-510")["comments"][-2]["body"])

    def test_repeated_github_gate_red_for_the_same_reason_survives_a_new_sha(self) -> None:
        """secretary-766 review: a GitHub gate's rendered detail always carries the head SHA,
        which changes on every rework commit, so repeat detection keyed on that text never fires
        twice. It must key on the fingerprint (job/step/error text) instead."""
        self.start_dispatcher()
        self.host.gate_results = [
            GateResult(
                "red",
                'CI red: job "tests" failed on `pipeline/x` @ `aaa111`',
                "AssertionError: boom",
                fingerprint="ci-boom",
            ),
            GateResult(
                "red",
                'CI red: job "tests" failed on `pipeline/x` @ `bbb222`',
                "AssertionError: boom",
                fingerprint="ci-boom",
            ),
        ]
        self._run_worker_to_validate()
        first = self.tick()
        self.assertEqual(first["action"], "gate-red-rework")
        self.assertNotIn("Repeat return", self.reader.show("ummanu-510")["comments"][-1]["body"])

        self.runtime.production_state.load()["records"]["ummanu-510"]
        self.host.commit = "newc0ffee1234567"
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="fixed",
            request_id=self._worker_report_request_id(),
        )
        self.assertEqual(self.tick()["to"], "ci")

        second = self.tick()

        self.assertEqual(second["action"], "gate-red-rework")
        self.assertIn("Repeat return", self.reader.show("ummanu-510")["comments"][-2]["body"])

    def test_gate_red_with_a_different_local_error_is_not_marked_as_a_repeat(self) -> None:
        """secretary-766 review: two distinct local-gate failures must not be conflated into a
        'same reason' repeat just because both summaries read 'local validation failed'."""
        self.start_dispatcher()
        self.host.gate_results = [
            GateResult("red", "local validation failed", "assert False"),
            GateResult("red", "local validation failed", "TypeError: boom"),
        ]
        self._run_worker_to_validate()
        first = self.tick()
        self.assertEqual(first["action"], "gate-red-rework")

        self.runtime.production_state.load()["records"]["ummanu-510"]
        self.host.commit = "newc0ffee1234567"
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="fixed",
            request_id=self._worker_report_request_id(),
        )
        self.assertEqual(self.tick()["to"], "ci")

        second = self.tick()

        self.assertEqual(second["action"], "gate-red-rework")
        self.assertNotIn("Repeat return", self.reader.show("ummanu-510")["comments"][-1]["body"])

    def test_done_at_a_gate_rejected_sha_is_returned_for_rework(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "gate-red-rework")
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="nothing changed",
            request_id=self._worker_report_request_id(),
        )

        result = self.tick()

        self.assertEqual(result["action"], "stale-done-rework")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertIn("was already rejected", self.reader.show("ummanu-510")["comments"][-1]["body"])
        record = self.runtime.production_state.load()["records"]["ummanu-510"]
        self.assertEqual(record["rejected_sha"], self.host.commit)
        self.assertEqual(record["rejected_done_reports"], 1)

    def test_done_after_a_new_commit_is_accepted_after_stale_done_rework(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "gate-red-rework")
        record = self.runtime.production_state.load()["records"]["ummanu-510"]
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="nothing changed",
            request_id=self._worker_report_request_id(),
        )
        self.assertEqual(self.tick()["action"], "stale-done-rework")

        record = self.runtime.production_state.load()["records"]["ummanu-510"]
        self.host.commit = "newc0ffee1234567"
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="fixed",
            request_id=self._worker_report_request_id(),
        )

        result = self.tick()

        self.assertEqual(result["to"], "ci")
        record = self.runtime.production_state.load()["records"]["ummanu-510"]
        self.assertEqual(record["rejected_done_reports"], 0)

    def test_each_rejected_commit_gets_a_rework_round_in_one_attempt(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [GateResult("red", "tests failed"), GateResult("red", "tests failed")]
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "gate-red-rework")
        self._report_done("still on the first commit")
        self.assertEqual(self.tick()["action"], "stale-done-rework")
        self.host.commit = "b" * 40
        self._report_done("new work")
        self.assertEqual(self.tick()["to"], "ci")
        self.assertEqual(self.tick()["action"], "gate-red-rework")
        self._report_done("still on the second commit")

        result = self.runtime.production_tick()

        self.assertEqual(result["errors"], [])
        self.assertIn("stale-done-rework", [item.get("action") for item in result["actions"]])
        card = self.reader.show("ummanu-510")
        self.assertEqual(card["state"], "in_progress")
        self.assertIn(self.host.commit, card["comments"][-1]["body"])

    def test_a_failed_rework_comment_does_not_count_as_another_done_report(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [GateResult("red", "tests failed")]
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "gate-red-rework")
        self._report_done("unchanged")
        with mock.patch.object(self.writer, "comment", side_effect=OSError("board unavailable")):
            failed = self.runtime.production_tick()
        self.assertEqual(failed["errors"][0]["ref"], "ummanu-510")

        retried = self.runtime.production_tick()

        self.assertIn("stale-done-rework", [item.get("action") for item in retried["actions"]])
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self._report_done("unchanged again")
        self.assertEqual(self.tick()["reason"], "worker repeatedly reported rejected SHA")

    def test_second_done_at_a_rejected_sha_blocks_the_card(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "gate-red-rework")
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="nothing changed",
            request_id=self._worker_report_request_id(),
        )
        self.assertEqual(self.tick()["action"], "stale-done-rework")
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="still nothing changed",
            request_id=self._worker_report_request_id(),
        )

        result = self.tick()

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertIn("reported done twice", self.reader.show("ummanu-510")["comments"][-1]["body"])

    def test_repeated_rejected_done_retries_an_unconfirmed_stop_before_blocking(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "gate-red-rework")
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="nothing changed",
            request_id=self._worker_report_request_id(),
        )
        self.assertEqual(self.tick()["action"], "stale-done-rework")
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="still nothing changed",
            request_id=self._worker_report_request_id(),
        )
        self.host.fail_stop_head_reason = "Orca cannot confirm terminal stop"

        refused = self.tick()

        self.assertEqual(refused["action"], "worker-stop-unconfirmed")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertEqual(self._record_of().rejected_done_reports, 1)

        self.host.fail_stop_head_reason = ""
        blocked = self.tick()

        self.assertEqual(blocked["reason"], "worker repeatedly reported rejected SHA")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertNotIn("ummanu-510", self.runtime.production_state.load()["records"])

    def test_done_on_a_review_rejected_sha_is_refused_in_the_next_attempt(self) -> None:
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        verdict_request = self._review_verdict_request_id("red")
        self._review_red(verdict_request)
        self.assertEqual(self.tick()["to"], "assessment")
        verdict = next(event for event in self.audit_events() if event["request_id"] == verdict_request)
        park = next(
            event
            for event in self.audit_events()
            if event.get("transition", {}).get("target") == "assessment"
        )
        self.assertEqual(
            park["data"]["rejected_candidate"],
            {"sha": self.host.commit, "source": "review", "verdict_event_id": verdict["event_id"]},
        )
        self._decide("reslice")
        self.tick()
        self._requeue_blocked("requeue-after-review-red")

        self._report_done("the same commit again")
        refused = self.tick()

        self.assertEqual(refused["action"], "stale-done-rework")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        comment = self.reader.show("ummanu-510")["comments"][-1]["body"]
        self.assertIn(f"HEAD {self.host.commit} was already rejected", comment)
        self.assertIn(f"the red review verdict {verdict['event_id']}", comment)

    def test_done_on_a_gate_rejected_sha_is_refused_in_the_next_attempt(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "gate-red-rework")
        gate_red = self._gate_red_move()
        self.assertEqual(gate_red["data"]["rejected_candidate"], {"sha": self.host.commit, "source": "gate"})
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="blocked",
            body="cannot fix it here",
            classification="external_fact",
            request_id=self._worker_report_request_id("blocked", "external_fact"),
        )
        self.tick()
        self._requeue_blocked("requeue-after-gate-red")

        self._report_done("the same commit again")
        refused = self.tick()

        self.assertEqual(refused["action"], "stale-done-rework")
        comment = self.reader.show("ummanu-510")["comments"][-1]["body"]
        self.assertIn(f"the red mechanical gate {gate_red['event_id']}", comment)

        self._report_done("still the same commit")
        blocked = self.tick()

        self.assertEqual(blocked["reason"], "worker repeatedly reported rejected SHA")
        self.assertIn(
            f"the red mechanical gate {gate_red['event_id']}",
            self.reader.show("ummanu-510")["comments"][-1]["body"],
        )

    def test_a_card_moved_to_validate_on_a_rejected_sha_is_blocked_before_the_gate(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "gate-red-rework")
        gate_red = self._gate_red_move()
        gate_calls = list(self.host.gate_calls)
        self._move_to_validate("manual-validate-on-rejected-sha")

        result = self.tick()

        self.assertEqual(result["reason"], "rejected candidate")
        self.assertEqual(self.host.gate_calls, gate_calls)
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        reason = self.reader.show("ummanu-510")["comments"][-1]["body"]
        self.assertIn(f"Neither the mechanical gate nor review runs on HEAD {self.host.commit}", reason)
        self.assertIn(f"the red mechanical gate {gate_red['event_id']}", reason)

    def test_a_parked_red_review_moved_back_to_validate_is_blocked_before_gate_and_review(self) -> None:
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        verdict_request = self._review_verdict_request_id("red")
        self._review_red(verdict_request)
        self.assertEqual(self.tick()["to"], "assessment")
        verdict = next(event for event in self.audit_events() if event["request_id"] == verdict_request)
        self.assertEqual(self._pilot_record()["gate_state"], "green")
        gate_calls = list(self.host.gate_calls)
        reviews = list(self.host.reviews)
        self._decide("rework")
        self.writer.move(
            role="dispatcher",
            actor="dispatcher",
            reference="ummanu-510",
            target="in_progress",
            reason="",
            decision="rework",
            request_id="rework-after-parked-red-review",
        )
        self._move_to_validate("manual-validate-after-parked-red-review")

        result = self.tick()

        self.assertEqual(result["reason"], "rejected candidate")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertEqual(self.host.gate_calls, gate_calls)
        self.assertEqual(self.host.reviews, reviews)
        reason = self.reader.show("ummanu-510")["comments"][-1]["body"]
        self.assertIn(f"the red review verdict {verdict['event_id']}", reason)

    def test_publication_and_infrastructure_gate_failures_leave_the_sha_open_to_the_gate(self) -> None:
        publication = GateResult(
            "red",
            "branch `pipeline/ummanu-510` was not published",
            "expected origin/... = c0ffee",
            failure_class="publication",
            failure_reason="remote-branch-moved",
        )
        infrastructure = GateResult(
            "red",
            "CI red: job «build» failed",
            "Getting action download info: HTTP 502",
            failure_class="infrastructure",
            failure_reason="action-download-http-5xx",
            failed_run_id="999",
            failed_run_repo="example-org/sample",
        )
        self.start_dispatcher()
        self.host.gate_results = [publication, infrastructure, infrastructure, infrastructure]
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "gate-red-rework")
        self.assertNotIn("rejected_candidate", self._gate_red_move()["data"])

        self._move_to_validate("manual-validate-after-publication")
        self.assertEqual(self.tick()["action"], "gate-infrastructure-rerun")
        self.assertEqual(self.tick()["action"], "gate-infrastructure-rerun")
        self.assertEqual(self.tick()["action"], "gate-infrastructure-reruns-exhausted")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")

        gate_calls = len(self.host.gate_calls)
        # The publication rework left the round without an admitted done, so the return opens a
        # worker round in a new attempt, where the same SHA is reported again.
        self._requeue_blocked("return-after-infrastructure")
        self._report_done("the same commit after the CI outage")
        self.assertEqual(self.tick()["to"], "ci")
        result = self.tick()

        self.assertNotEqual(result.get("reason"), "rejected candidate")
        self.assertEqual(len(self.host.gate_calls), gate_calls + 1)
        self.assertFalse(
            [event for event in self.audit_events() if "rejected_candidate" in (event.get("data") or {})]
        )

    def test_gate_red_scrubs_secrets_in_bounce_comment(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [
            GateResult("red", "local validation failed", "API_TOKEN=super-secret-value boom")
        ]
        self._run_worker_to_validate()

        self.tick()

        body = self.reader.show("ummanu-510")["comments"][-2]["body"]
        self.assertIn("API_TOKEN=<redacted>", body)
        self.assertNotIn("super-secret-value", body)

    def test_gate_pending_waits_without_review(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [GateResult("pending", "CI pending")]
        self._run_worker_to_validate()

        gated = self.tick()

        self.assertEqual(gated["action"], "gate-pending")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ci")
        self.assertEqual(self.host.reviews, [])

    def test_gate_pending_then_green_advances_to_review(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [GateResult("pending", "CI pending"), GateResult("green", "CI green")]
        self._run_worker_to_validate()

        self.tick()
        advanced = self.tick()

        self.assertEqual(advanced["action"], "review-started")
        self.assertEqual(self.host.reviews, ["ummanu-510"])

    def test_gate_infra_failure_blocks_card(self) -> None:
        self.start_dispatcher()
        self.host.gate_error = HostError("gate workspace is missing")
        self._run_worker_to_validate()

        result = self.tick()

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertEqual(self.host.reviews, [])

    def test_a_missing_remote_base_ref_blocks_without_spending_transport_retries(self) -> None:
        self.start_dispatcher()
        self.host.gate_error = HostError(
            "gate base fetch (git fetch) refused: fatal: couldn't find remote ref removed-base"
        )
        self._run_worker_to_validate()

        blocked = self.tick()

        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertEqual(len(self.host.gate_calls), 1)
        reason = self._blocked_reason()
        self.assertIn("git fetch", reason)
        self.assertIn("couldn't find remote ref removed-base", reason)
        self.assertNotIn("no answer", reason)

    # --- secretary-1164: a gate backend that never answered is not a red gate ---

    def test_gate_transport_failure_leaves_the_card_waiting_and_retries(self) -> None:
        """A question the backend never answered decides nothing: the card stays in Validate and
        the gate is asked again on the next tick."""
        self.start_dispatcher()
        self.host.gate_results = [
            GateTransportError(self.TRANSPORT_ERROR),
            GateResult("green", "CI green"),
        ]
        self._run_worker_to_validate()

        deferred = self.tick()

        self.assertEqual(deferred["action"], "gate-transport-retry")
        self.assertEqual(deferred["attempts"], 1)
        self.assertIn("TLS handshake timeout", deferred["reason"])
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ci")
        self.assertEqual(self.host.reviews, [], "an unanswered gate must not advance the card")

        advanced = self.tick()

        self.assertEqual(advanced["action"], "review-started")
        self.assertEqual(self.host.reviews, ["ummanu-510"])

    def test_gate_transport_failures_block_only_once_the_attempts_are_spent(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [
            GateTransportError(self.TRANSPORT_ERROR) for _ in range(GATE_TRANSPORT_MAX_ATTEMPTS)
        ]
        self._run_worker_to_validate()

        for attempt in range(1, GATE_TRANSPORT_MAX_ATTEMPTS):
            deferred = self.tick()
            self.assertEqual(deferred["action"], "gate-transport-retry")
            self.assertEqual(deferred["attempts"], attempt)
            self.assertEqual(self.reader.show("ummanu-510")["state"], "ci")

        blocked = self.tick()

        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["reason"], "gate transport unavailable")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        reason = self._blocked_reason()
        self.assertIn("transport failure, not a red gate", reason)
        self.assertIn("TLS handshake timeout", reason)
        self.assertNotIn("gate failed:", reason)
        self.assertEqual(
            len(self.host.gate_calls),
            GATE_TRANSPORT_MAX_ATTEMPTS,
            "every attempt must actually ask the backend again",
        )

    def test_an_answered_gate_clears_earlier_transport_attempts(self) -> None:
        """The budget counts consecutive silence: one answer, of any colour, starts it over."""
        self.start_dispatcher()
        self.host.gate_results = [
            GateTransportError(self.TRANSPORT_ERROR),
            GateResult("pending", "CI pending"),
        ] + [GateTransportError(self.TRANSPORT_ERROR) for _ in range(GATE_TRANSPORT_MAX_ATTEMPTS - 1)]
        self._run_worker_to_validate()

        self.assertEqual(self.tick()["action"], "gate-transport-retry")
        self.assertEqual(self.tick()["action"], "gate-pending")
        for attempt in range(1, GATE_TRANSPORT_MAX_ATTEMPTS):
            deferred = self.tick()
            self.assertEqual(deferred["action"], "gate-transport-retry")
            self.assertEqual(deferred["attempts"], attempt)
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ci")

    def test_a_hung_local_gate_blocks_at_once_with_its_own_reason(self) -> None:
        """A local validation command that ran past its ceiling asked no backend, so it must not
        enter the retry loop: the card blocks on the first tick with the accurate reason, the way
        it did before the transport class existed."""
        self.start_dispatcher()
        self.host.gate_error = HostError(
            "local gate failed: Command '['bash', '-lc', 'python3 -m unittest']' timed out after 900 seconds"
        )
        self._run_worker_to_validate()

        blocked = self.tick()

        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["reason"], "validation gate failed")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertEqual(len(self.host.gate_calls), 1, "a hung local suite must not be re-run")
        reason = self._blocked_reason()
        self.assertIn("timed out after 900 seconds", reason)
        self.assertNotIn("transport", reason)

    def test_a_local_gate_timeout_on_a_worker_green_tree_reruns_uncharged_then_blocks_as_infrastructure(
        self,
    ) -> None:
        self.start_dispatcher()
        self.catalog._adapter = {"validation": {"ci": "local", "command": "python3 -m unittest"}}
        timed_out = GateResult(
            "red",
            "local validation timed out after 900s on tree 0123456789ab, which the worker's admitted "
            "broad receipt already passed",
            failure_class="infrastructure",
            failure_reason=LOCAL_GATE_TIMEOUT,
        )
        self.host.gate_results = [timed_out] * 3
        self._run_worker_to_validate()

        first = self.tick()

        self.assertEqual(first["action"], "gate-infrastructure-rerun")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ci")
        self.assertIn("The local gate runs again on a later tick (1/2)", self._blocked_reason())
        self.assertEqual(self._pilot_record()["rejected_failure_reason"], LOCAL_GATE_TIMEOUT)
        self.assertNotIn("rerun_failed_ci", self.host.calls)
        self.assertNotIn("restart_worker", self.host.calls)
        self.assertEqual(self.tick()["action"], "gate-infrastructure-rerun")

        exhausted = self.tick()

        self.assertEqual(exhausted["action"], "gate-infrastructure-reruns-exhausted")
        self.assertEqual(len(self.host.gate_calls), 3)
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertIn("2 local gate rerun(s)", self._blocked_reason())
        terminal = next(
            event for event in self.audit_events() if "infrastructure-reruns-exhausted" in event["request_id"]
        )
        self.assertEqual(terminal["data"]["terminal_taxonomy"]["blocked_reason"], "infrastructure")
        budget = [_budget_event_type(event) for event in self.audit_events()]
        self.assertEqual(_budget_event_type(terminal), "infrastructure_blocked")
        self.assertNotIn("blocked", budget)
        self.assertNotIn("red_ci", budget)

    def test_a_local_gate_waiting_for_the_host_slot_is_pending_with_its_reason(self) -> None:
        self.start_dispatcher()
        self.catalog._adapter = {"validation": {"ci": "local", "command": "python3 -m unittest"}}
        deferred = GateResult(
            "pending",
            "local gate deferred: pid 42: ummanu check broad in /elsewhere holds the host's heavy-check slot",
            failure_class="infrastructure",
            failure_reason=LOCAL_GATE_DEFERRED,
        )
        self.host.gate_results = [deferred, deferred]
        self._run_worker_to_validate()

        outcomes = [self.tick(), self.tick()]

        self.assertEqual([outcome["action"] for outcome in outcomes], ["gate-pending", "gate-pending"])
        self.assertIn("ummanu check broad in /elsewhere", outcomes[0]["reason"])
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ci")
        notes = [
            comment["body"] for comment in self.reader.show("ummanu-510")["comments"]
            if "is deferred" in comment["body"]
        ]
        self.assertEqual(len(notes), 1, "one deferral note per SHA, not one per tick")
        self.assertIn("does not count against the gate's time limit", notes[0])
        self.assertFalse([event for event in self.audit_events() if _budget_event_type(event)])

    def test_merge_gate_transport_failure_keeps_the_green_verdict_waiting(self) -> None:
        """The pre-merge re-check under a green verdict: an unreachable backend must not bounce
        the card to the worker the way a red gate does."""
        self.start_dispatcher()
        self.host.gate_results = [
            GateResult("green", "green"),
            GateTransportError(self.TRANSPORT_ERROR),
            GateResult("green", "green"),
        ]
        self._run_worker_to_validate()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-transport",
        )

        deferred = self.tick()

        self.assertEqual(deferred["action"], "gate-transport-retry")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "review")
        self.assertEqual(self.host.completed, [])

        released = self._park_and_decide("accept")

        self.assertEqual(released["to"], "done")
        self.assertEqual(self.host.completed, ["ummanu-510"])

    def test_merge_gate_transport_blocks_with_a_transport_reason_when_spent(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [GateResult("green", "green")] + [
            GateTransportError(self.TRANSPORT_ERROR) for _ in range(GATE_TRANSPORT_MAX_ATTEMPTS)
        ]
        self._run_worker_to_validate()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-transport-spent",
        )

        for _ in range(GATE_TRANSPORT_MAX_ATTEMPTS - 1):
            self.assertEqual(self.tick()["action"], "gate-transport-retry")

        blocked = self.tick()

        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertIn("transport failure, not a red gate", self._blocked_reason())
        self.assertEqual(self.host.completed, [])

    def test_release_gate_transport_failure_keeps_the_decision_parked(self) -> None:
        """The release re-check asks the backend once more; silence there must not turn a release
        decision into a Blocked card while attempts remain."""
        self.start_dispatcher()
        self.host.gate_results = [
            GateResult("green", "green"),
            GateResult("green", "green"),
            GateTransportError(self.TRANSPORT_ERROR),
            GateResult("green", "green"),
        ]
        self._run_worker_to_validate()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-release-transport",
        )

        deferred = self._park_and_decide("accept")

        self.assertEqual(deferred["action"], "gate-transport-retry")
        self.assertEqual(deferred["step"], "assessment")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "assessment")
        self.assertEqual(self.host.completed, [])

        released = self.tick()

        self.assertEqual(released["to"], "done")
        self.assertEqual(self.host.completed, ["ummanu-510"])

    def test_release_gate_transport_blocks_with_a_transport_reason_when_spent(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [
            GateResult("green", "green"),
            GateResult("green", "green"),
        ] + [GateTransportError(self.TRANSPORT_ERROR) for _ in range(GATE_TRANSPORT_MAX_ATTEMPTS)]
        self._run_worker_to_validate()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-release-transport-spent",
        )

        self.assertEqual(self._park_and_decide("accept")["action"], "gate-transport-retry")
        for _ in range(GATE_TRANSPORT_MAX_ATTEMPTS - 2):
            self.assertEqual(self.tick()["action"], "gate-transport-retry")

        blocked = self.tick()

        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        reason = self._blocked_reason()
        self.assertIn("Observer decision: accept.", reason)
        self.assertIn("transport failure, not a red gate", reason)
        self.assertIn("TLS handshake timeout", reason)
        self.assertEqual(self.host.completed, [])

    def test_a_red_merge_gate_still_bounces_the_card_to_the_worker(self) -> None:
        """The received answer keeps deciding: only the absence of one is retried."""
        self.start_dispatcher()
        self.host.gate_results = [
            GateResult("green", "green"),
            GateResult("red", "CI red: job «tests» failed", "assert False"),
        ]
        self._run_worker_to_validate()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-still-red",
        )

        bounced = self.tick()

        self.assertEqual(bounced["action"], "merge-gate-red-rework")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")

    def test_an_infrastructure_red_merge_gate_reruns_ci_without_opening_rework(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [
            GateResult("green", "green"),
            GateResult(
                "red",
                "CI red: job «tests» failed",
                "Getting action download info: HTTP 502",
                failure_class="infrastructure",
                failure_reason="action-download-http-5xx",
                failed_run_id="999",
                failed_run_repo="example-org/sample",
            ),
        ]
        self._run_worker_to_validate()
        self.tick()
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="looks good",
            request_id="review-green-infrastructure-merge-gate",
        )

        rerun = self.tick()

        self.assertEqual(rerun["action"], "gate-infrastructure-rerun")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "review")
        record = self._pilot_record()
        self.assertEqual(record["rejected_failure_class"], "infrastructure")
        self.assertEqual(record["rejected_failure_reason"], "action-download-http-5xx")
        self.assertNotIn("restart_worker", self.host.calls)
        self.assertNotIn("red_ci", [_budget_event_type(event) for event in self.audit_events()])

    def test_merge_blocked_when_gate_not_green(self) -> None:
        self.start_dispatcher()
        # pre-review gate green, then the merge re-check goes red (CI broke after review started).
        self.host.gate_results = [GateResult("green", "green"), GateResult("red", "CI red", "boom")]
        self._run_worker_to_validate()
        self.tick()  # gate green -> review started
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="green",
            request_id="review-green",
        )

        result = self.tick()

        self.assertEqual(result["action"], "merge-gate-red-rework")
        self.assertEqual(self.host.completed, [], "a non-green gate must never merge")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")

    def test_merge_proceeds_when_gate_green(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [GateResult("green", "green"), GateResult("green", "green")]
        self._run_worker_to_validate()
        self.tick()  # gate green -> review started
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="green",
            request_id="review-green",
        )

        result = self._park_and_decide("accept")

        self.assertEqual(result["to"], "done")
        self.assertEqual(self.host.completed, ["ummanu-510"])

    def test_merge_publishes_from_the_workspace_before_tearing_it_down(self) -> None:
        """`complete_green` pushes out of the worker workspace and `teardown` removes that
        worktree. Swapping them merges nothing and only fails on a live host, so pin the order."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()  # gate green -> review started
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="green",
            request_id="review-green",
        )

        self._park_and_decide("accept")

        self.assertIn("complete_green", self.host.calls)
        self.assertIn("teardown", self.host.calls)
        self.assertLess(
            self.host.calls.index("complete_green"),
            self.host.calls.index("teardown"),
            "the merge must publish before the worktree is removed",
        )

    def test_review_failed_merge_gate_persists_gate_taxonomy_and_attempt_outcome(self) -> None:
        self._assert_failed_merge_gate_taxonomy(release=False)

    def test_release_failed_merge_gate_persists_gate_taxonomy_and_attempt_outcome(self) -> None:
        self._assert_failed_merge_gate_taxonomy(release=True)

    def test_rejected_merge_blocks_the_card_instead_of_escaping_the_tick(self) -> None:
        """The merge push is rejected when the branch is not a fast-forward of main.

        On a card that merges on its own tick there is no parked state to hold it in, so the
        card lands in Blocked: an escaping HostError would leave a green verdict in Validate and
        every later tick would retry the same doomed merge with the worker terminals still up.
        A card with an observer holds the decision instead, which is the test below.
        """
        self.start_dispatcher()
        self.unobserved_card()
        self.host.fail_complete_reason = "merge push failed: ! [rejected] non-fast-forward"
        self._drive_to_green_verdict()

        result = self.tick()

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "merge failed")
        task = self.reader.show("ummanu-510")
        self.assertEqual(task["state"], "blocked")
        self.assertIn("non-fast-forward", task["comments"][-1]["body"])
        self.assertEqual(self.host.torn_down, [], "a failed merge must not remove the workspace")
        self.assertEqual(self.host.stopped, ["ummanu-510-pilot"])
        terminal = next(event for event in self.audit_events() if "merge-blocked" in event["request_id"])
        self.assertEqual(terminal["data"]["terminal_taxonomy"]["blocked_reason"], "implementation")
        self.assertEqual(_budget_event_type(terminal), "blocked")

    def test_rework_bringup_failure_after_red_review_blocks_the_card(self) -> None:
        """The rework workspace can be gone by the time a red verdict lands. The card has already
        been moved to In progress at that point, so the failure has to move it on to Blocked."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        self.host.fail_restart_reason = "rework workspace is missing"
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="red",
            body="fix it\nOpen blockers: BLOCKER-fixture",
            request_id="review-red",
        )

        result = self._park_and_decide("rework")

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "rework bring-up failed")
        task = self.reader.show("ummanu-510")
        self.assertEqual(task["state"], "blocked")
        self.assertIn("rework workspace is missing", task["comments"][-1]["body"])
        self.assertNotIn("ummanu-510", self.runtime.production_state.load()["records"])

    def test_rework_bringup_failure_after_red_gate_blocks_the_card(self) -> None:
        self.start_dispatcher()
        self.host.gate_results = [GateResult("red", "local validation failed", "assert False")]
        self.host.fail_restart_reason = "rework workspace is missing"
        self._run_worker_to_validate()

        result = self.tick()

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["reason"], "rework bring-up failed")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")

    def test_review_recovery_restarts_a_reviewer_whose_terminal_died(self) -> None:
        """Recovery reads reviewer status, not whether one was ever launched.

        A dead terminal must be relaunched rather than waited on forever.
        """
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()  # gate green -> review started
        self.assertEqual(self.host.reviews, ["ummanu-510"])
        record = self.runtime.production_state.records(self.runtime.production_state.load())[
            "ummanu-510"
        ]
        self.assertEqual(record.state, "reviewing")
        record.state = "review_starting"  # a tick died between launch intent and confirmation
        payload = self.runtime.production_state.load()
        self.runtime.production_state.put_records(payload, {"ummanu-510": record})
        self.runtime.production_state.save(payload)
        self.host.review_status_result = {"known": True, "live": False, "reason": "missing-terminal"}

        result = self.tick()

        self.assertEqual(result["action"], "review-restarted")
        self.assertEqual(self.host.reviews, ["ummanu-510", "ummanu-510"])

    def test_review_inventory_failure_preserves_launch_ambiguity_without_a_ceiling(self) -> None:
        """An inventory that will not answer cannot prove whether a reviewer is already live."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.tick()
        record = self.runtime.production_state.records(self.runtime.production_state.load())[
            "ummanu-510"
        ]
        record.state = "review_starting"
        payload = self.runtime.production_state.load()
        self.runtime.production_state.put_records(payload, {"ummanu-510": record})
        self.runtime.production_state.save(payload)
        self.host.review_status_error = HostError("orca terminal list failed")

        for _ in range(3):
            held = self.tick()
            self.assertEqual(held["action"], "review-inventory-unavailable")
            self.assertEqual(held["status"], "degraded")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "review")
        self.assertEqual(self._record_of().review_infra_failures, 0)
