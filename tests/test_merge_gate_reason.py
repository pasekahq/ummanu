from __future__ import annotations

import unittest
from unittest import mock

from ummanu.dispatch import (
    attempt_accounting,
    e2e_stage,
    gate_lifecycle,
    release_lifecycle,
    review,
    review_verdict,
)
from ummanu.dispatch.gate import GateResult
from ummanu.dispatch.gate_receipt import mint_gate_receipt
from ummanu.dispatch.state import DispatcherRecord
from ummanu.dispatch.types import GateTransportError, HostError, LegacyDispatcherRecord


class MergeGateReasonTests(unittest.TestCase):
    def setUp(self):
        self.task = {"ref": "ummanu-252", "type": "code"}
        self.record = DispatcherRecord(
            worker="worker", workspace="/fixture", handle="worker", head="worker",
            review_head="reviewer", attempt_id="attempt-fixture", comment_baseline=0,
            review_baseline=0, state="reviewing", claimed_at=1,
        )
        self.records = {self.task["ref"]: self.record}
        self.runtime = mock.Mock()
        self.runtime.host.gate_check.side_effect = HostError("gate backend failed")
        self.terminal = self.enterContext(mock.patch.object(attempt_accounting, "terminal_effect"))
        self.events = []
        self.runtime.host.stop_workspace.side_effect = lambda *_: self.events.append("stop")
        self.terminal.side_effect = lambda *_args, **_kwargs: self.events.append("terminal")
        self.runtime.save_records.side_effect = lambda *_: self.events.append(tuple(self.records))

    def read_release(self):
        return release_lifecycle.read_release_gate(
            self.runtime, self.task, self.record, self.records, {}, "tick-attempt"
        )

    def test_same_host_error_is_gate_on_review_and_release_with_unchanged_public_identity(self):
        for consumer, step, action, outcome in (
            (review_verdict.read_merge_gate, "review", "merge-gate-blocked", "merge gate failed"),
            (release_lifecycle.read_release_gate, "assessment", "release-failed-blocked", "release failed"),
        ):
            with self.subTest(step=step):
                self.records[self.task["ref"]] = self.record
                result = consumer(self.runtime, self.task, self.record, self.records, {}, "tick-attempt")
                self.assertEqual(result, ({
                    "status": "blocked", "step": step, "pilot_ref": self.task["ref"], "reason": outcome,
                }, None))
                terminal = self.terminal.call_args.kwargs
                self.assertEqual(terminal["request_id"], f"dispatcher-attempt-fixture-{action}-ummanu-252")
                self.assertEqual(terminal["blocked_reason"], "gate")
                self.assertNotIn(self.task["ref"], self.records)
                self.assertEqual(self.events[-3:], ["stop", "terminal", ()])
        self.runtime.host.complete_green.assert_not_called()

    def test_a_stale_pull_request_text_is_named_on_the_card_and_leaves_the_verdict_alone(self):
        self.runtime.host.gate_check.side_effect = None
        self.runtime.host.gate_check.return_value = GateResult(
            "pending", "CI pending", pr_text_failure="PR #42 edit refused"
        )
        waiting = {"action": "gate-pending"}
        self.enterContext(mock.patch.object(gate_lifecycle, "gate_answered"))
        self.enterContext(mock.patch.object(gate_lifecycle, "gate_pending", return_value=waiting))

        validate = gate_lifecycle.run_gate(self.runtime, self.task, self.record, self.records, {}, "tick-attempt")
        release = release_lifecycle.merge_readiness(self.runtime, self.task, self.record)

        self.assertEqual((validate, release[0]), (waiting, "pending"))
        first, second = (call.kwargs for call in self.runtime.writer.comment.call_args_list)
        self.assertIn("PR #42 edit refused", first["body"])
        self.assertEqual(first, second, "a repeat of the failure replays the comment, not adds one")

    def test_release_red_is_gate_and_drift_remains_implementation(self):
        for kind, cause in (("red", "gate"), ("drift", "implementation")):
            with self.subTest(kind=kind), mock.patch.object(
                release_lifecycle, "merge_readiness", return_value=(kind, None, "changed checkout")
            ):
                self.read_release()
                self.assertEqual(self.terminal.call_args.kwargs["blocked_reason"], cause)
                self.assertEqual(self.terminal.call_args.kwargs["request_id"],
                                 f"dispatcher-attempt-fixture-release-{kind}-blocked-ummanu-252")

    def test_an_infrastructure_red_at_release_reruns_ci_up_to_the_ceiling(self):
        self.runtime.host.gate_check.side_effect = None
        self.runtime.host.gate_check.return_value = red = GateResult(
            "red", "CI red", failure_class="infrastructure", failure_reason="runner-unavailable",
            failed_run_id="7", failed_run_repo="org/repo",
        )
        self.runtime.host.head_commit.return_value = "a" * 40
        self.enterContext(mock.patch.object(gate_lifecycle, "_validation_ci", return_value="github"))
        for count in range(1, gate_lifecycle.GATE_INFRASTRUCTURE_RERUN_MAX_ATTEMPTS + 1):
            self.assertEqual(self.read_release()[0]["action"], "gate-infrastructure-rerun")
            self.assertEqual(self.record.gate_infrastructure_reruns, count)
        self.runtime.host.rerun_failed_ci.assert_called_with(self.task, self.record, red)
        self.terminal.assert_not_called()
        self.runtime.host.stop.assert_not_called()

        outcome, _ = self.read_release()
        self.assertEqual(outcome["action"], "gate-infrastructure-reruns-exhausted")
        self.assertEqual(self.terminal.call_args.kwargs["blocked_reason"], "gate")

    def test_missing_result_is_gate_for_each_consumer_and_state(self):
        for consumer in (review_verdict.read_merge_gate, release_lifecycle.read_release_gate):
            for kind in ("pending", "red", "green"):
                with self.subTest(consumer=consumer.__name__, kind=kind), mock.patch.object(
                    release_lifecycle, "merge_readiness", return_value=(kind, None, "")
                ):
                    consumer(self.runtime, self.task, self.record, self.records, {}, "tick-attempt")
                    self.assertEqual(self.terminal.call_args.kwargs["blocked_reason"], "gate")

    def test_transport_retries_until_existing_ceiling_without_merge_or_early_terminal(self):
        self.runtime.host.gate_check.side_effect = GateTransportError("backend unreachable")
        for count in range(1, gate_lifecycle.GATE_TRANSPORT_MAX_ATTEMPTS):
            outcome, result = self.read_release()
            self.assertIsNone(result)
            self.assertEqual(outcome["action"], "gate-transport-retry")
            self.assertEqual(outcome["attempts"], count)
            self.terminal.assert_not_called()
            self.runtime.host.stop_workspace.assert_not_called()
            self.assertIn(self.task["ref"], self.records)
        outcome, _ = self.read_release()
        self.assertEqual(outcome["reason"], "gate transport unavailable")
        self.assertEqual(self.terminal.call_args.kwargs["blocked_reason"], "gate")
        self.runtime.host.complete_green.assert_not_called()

    def test_each_gate_reader_retries_and_blocks_an_unanswered_question_under_its_own_name(self):
        self.runtime.host.gate_check.side_effect = GateTransportError("backend unreachable")
        attempts = gate_lifecycle.GATE_TRANSPORT_MAX_ATTEMPTS
        reason = (
            f"the mechanical gate could not reach its backend on {attempts} consecutive attempts, so it never "
            "returned a verdict; this is a transport failure, not a red gate. Last transport error: "
            "backend unreachable"
        )
        for reader, step, action, prefix in (
            (gate_lifecycle.run_gate, "gate", "gate-transport-blocked", ""),
            (review_verdict.read_merge_gate, "review", "merge-gate-transport-blocked", ""),
            (
                release_lifecycle.read_release_gate,
                "assessment",
                "release-gate-transport-blocked",
                "Observer decision: accept. ",
            ),
        ):
            with self.subTest(step=step):
                self.record.gate_transport_failures = 0
                self.records[self.task["ref"]] = self.record
                self.terminal.reset_mock()
                outcomes = []
                for _ in range(attempts):
                    answer = reader(self.runtime, self.task, self.record, self.records, {}, "tick-attempt")
                    outcomes.append(answer[0] if isinstance(answer, tuple) else answer)
                self.assertEqual(
                    [(item["action"], item["step"], item["attempts"]) for item in outcomes[:-1]],
                    [("gate-transport-retry", step, count) for count in range(1, attempts)],
                )
                self.assertEqual((outcomes[-1]["status"], outcomes[-1]["step"]), ("blocked", step))
                self.terminal.assert_called_once()
                terminal = self.terminal.call_args.kwargs
                self.assertEqual(terminal["request_id"], f"dispatcher-attempt-fixture-{action}-ummanu-252")
                self.assertEqual(terminal["reason"], prefix + reason)

    def test_a_rate_limit_is_waited_out_by_time_and_blocks_past_its_ceiling(self):
        self.runtime.host.gate_check.side_effect = GateTransportError(
            "gate gh api got no answer: gh: API rate limit exceeded for user ID 1. (HTTP 403)"
        )
        ceiling = gate_lifecycle.GATE_RATE_LIMIT_CEILING_SECONDS
        with mock.patch.object(gate_lifecycle.time, "time", return_value=100.0) as clock:
            for tick in range(3 * gate_lifecycle.GATE_TRANSPORT_MAX_ATTEMPTS):
                clock.return_value = 100.0 + tick
                outcome, result = self.read_release()
                self.assertIsNone(result)
                self.assertEqual((outcome["action"], outcome["waited_seconds"]), ("gate-rate-limited", tick))
                self.assertIn("rate limit", outcome["reason"])
            self.assertEqual(self.record.gate_transport_failures, 0)
            clock.return_value = 100.0 + ceiling - 1
            self.assertEqual(self.read_release()[0]["action"], "gate-rate-limited")
            self.terminal.assert_not_called()
            clock.return_value = 100.0 + ceiling
            self.assertEqual(self.read_release()[0]["reason"], "gate transport unavailable")
        self.assertIn(f"rate limited by GitHub for {ceiling}s", self.terminal.call_args.kwargs["reason"])
        self.runtime.host.complete_green.assert_not_called()

    def test_an_answer_ends_the_rate_limit_wait(self):
        self.record.gate_rate_limited_since = 100.0
        self.record.gate_transport_error = "rate limit"
        self.runtime.host.gate_check.side_effect = None
        self.runtime.host.gate_check.return_value = GateResult("pending", "CI running")
        self.read_release()
        self.assertEqual((self.record.gate_rate_limited_since, self.record.gate_transport_error), (0.0, ""))

    def test_pending_waits_for_existing_ceiling(self):
        self.runtime.host.gate_check.side_effect = None
        self.runtime.host.gate_check.return_value = GateResult("pending", "CI running")
        with mock.patch.object(gate_lifecycle.time, "time", return_value=100.0):
            self.assertEqual(self.read_release()[0]["action"], "merge-gate-pending")
        with (
            mock.patch.object(gate_lifecycle, "_worker_vitality_for_gate", return_value=None),
            mock.patch.object(gate_lifecycle.time, "time", return_value=100.0 + gate_lifecycle.GATE_PENDING_STALL_SECONDS),
        ):
            self.assertEqual(self.read_release()[0]["action"], "merge-gate-pending")
            self.terminal.assert_not_called()
        with (
            mock.patch.object(gate_lifecycle, "_worker_vitality_for_gate", return_value=None),
            mock.patch.object(gate_lifecycle.time, "time", return_value=101.0 + gate_lifecycle.GATE_PENDING_STALL_SECONDS),
        ):
            self.assertEqual(self.read_release()[0]["to"], "blocked")
        self.assertEqual(self.terminal.call_args.kwargs["blocked_reason"], "gate")

    def test_receipt_and_topology_failures_are_gate(self):
        self.runtime.host.mode = "real"
        self.runtime.host.head_commit.return_value = "a" * 40
        receipt = mint_gate_receipt(
            validated_sha="b" * 40, base_sha="c" * 40, gate_mode="github",
            required_checks=[{"name": "test", "conclusion": "SUCCESS", "url": ""}],
            check_set_identity="fixture",
        )
        with mock.patch.object(gate_lifecycle, "_validation_ci", return_value="github"):
            for value in (None, {"invalid": True}, receipt):
                with self.subTest(receipt=value):
                    gate_lifecycle.accept_green_gate(
                        self.runtime, self.task, self.record, self.records, {}, "tick-attempt",
                        GateResult("green", "green", attestation=value), stage="release", review_outcome=None,
                    )
                    self.assertEqual(self.terminal.call_args.kwargs["blocked_reason"], "gate")
        gate_lifecycle.gate_red_to_worker(
            self.runtime, self.task, self.record, self.records, {}, "tick-attempt",
            GateResult("red", "CI unreachable", failure_class="topology"), phase="review-freeze",
        )
        self.assertEqual(self.terminal.call_args.kwargs["blocked_reason"], "gate")

    def test_boundary_requires_cause_and_ignores_action_wording(self):
        kwargs = {"action": "gate-label", "reason": "cause", "step": "review", "outcome": "failed"}
        with self.assertRaises(TypeError):
            release_lifecycle.block_merge_path(
                self.runtime, self.task, self.record, self.records, {}, "tick-attempt", **kwargs
            )
        self.runtime.host.stop_workspace.assert_not_called()
        for label, cause in (("unrelated-label", "gate"), ("gate-label", "implementation")):
            release_lifecycle.block_merge_path(
                self.runtime, self.task, self.record, self.records, {}, "tick-attempt",
                **{**kwargs, "action": label}, blocked_reason=cause,
            )
            self.assertEqual(self.terminal.call_args.kwargs["blocked_reason"], cause)


class ConfirmedStopBeforeBlockTests(unittest.TestCase):
    """A card goes to Blocked and loses its record only over heads the host confirmed stopped."""

    def setUp(self):
        self.task = {"ref": "ummanu-252", "type": "code", "state": "ci", "comments": []}
        self.record = DispatcherRecord(
            worker="worker", workspace="/fixture", handle="worker", head="worker",
            review_head="reviewer", attempt_id="attempt-fixture", comment_baseline=0,
            review_baseline=0, state="claimed", claimed_at=1,
        )
        self.terminal = self.enterContext(mock.patch.object(attempt_accounting, "terminal_effect"))
        self.enterContext(mock.patch.object(gate_lifecycle, "_validation_ci", return_value="github"))
        self.enterContext(mock.patch.object(gate_lifecycle, "_worker_vitality_for_gate", return_value=None))

    def gate(self, runtime, record, records, answer):
        runtime.host.gate_check.side_effect = [answer]
        return gate_lifecycle.run_gate(runtime, self.task, record, records, {}, "tick-attempt")

    def gate_error(self, runtime, record, records):
        return self.gate(runtime, record, records, HostError("gate backend failed"))

    def missing_receipt(self, runtime, record, records):
        return self.gate(runtime, record, records, GateResult("green", "green without evidence"))

    def reruns_exhausted(self, runtime, record, records):
        record.gate_infrastructure_reruns_sha = "a" * 40
        record.gate_infrastructure_reruns = gate_lifecycle.GATE_INFRASTRUCTURE_RERUN_MAX_ATTEMPTS
        return self.gate(runtime, record, records, GateResult(
            "red", "CI red", failure_class="infrastructure", failed_run_id="9", failed_run_repo="o/r"))

    def rerun_refused(self, runtime, record, records):
        runtime.host.rerun_failed_ci.side_effect = HostError("rerun refused")
        return self.gate(runtime, record, records, GateResult(
            "red", "CI red", failure_class="infrastructure", failed_run_id="9", failed_run_repo="o/r"))

    def pending_stall(self, runtime, record, records):
        record.gate_pending_since = 1.0
        return self.gate(runtime, record, records, GateResult("pending", "CI running"))

    def merge_path(self, runtime, record, records):
        return release_lifecycle.block_merge_path(
            runtime, self.task, record, records, {}, "tick-attempt", action="merge-blocked",
            blocked_reason="implementation", reason="merge failed", step="assessment", outcome="merge failed")

    def e2e_declaration(self, runtime, record, records):
        with mock.patch.object(e2e_stage, "declared_e2e", side_effect=HostError("unreadable")):
            return e2e_stage.run_stage(
                runtime, self.task, record, records, {}, "tick-attempt", step="review", gate=mock.Mock())

    def reviewer_preflight(self, runtime, record, records):
        runtime.host.preflight_codex_run.side_effect = OSError("disk full")
        return review.start_review(
            runtime, self.task, records, record, "tick-attempt", action="review-started", payload={})

    def reviewer_bring_up(self, runtime, record, records):
        runtime.host.preflight_codex_run = None
        runtime.host.start_review.side_effect = HostError("no reviewer")
        return review.start_review(
            runtime, self.task, records, record, "tick-attempt", action="review-started", payload={})

    def exits(self):
        return (self.gate_error, self.missing_receipt, self.reruns_exhausted, self.rerun_refused,
                self.pending_stall, self.merge_path, self.e2e_declaration, self.reviewer_preflight,
                self.reviewer_bring_up)

    def run_exit(self, leave, stop_error):
        runtime = mock.MagicMock()
        runtime.host.mode = "real"
        runtime.host.head_commit.return_value = "a" * 40
        runtime.host._prompt_document_path.return_value = "/fixture/REVIEW.md"
        runtime.host.local_run_snapshot_for_round = None
        runtime.host.stop_workspace.side_effect = stop_error
        self.terminal.reset_mock()
        record = DispatcherRecord.from_json(self.record.to_json())
        records = {self.task["ref"]: record}
        return leave(runtime, record, records), record, records, runtime

    def test_an_unconfirmed_stop_keeps_the_record_and_the_column(self):
        for leave in self.exits():
            with self.subTest(exit=leave.__name__):
                outcome, record, records, _ = self.run_exit(leave, HostError("supervisor did not answer"))

                self.assertEqual((outcome["status"], outcome["action"]), ("degraded", "head-stop-unconfirmed"))
                self.assertIn("supervisor did not answer", outcome["reason"])
                self.assertEqual(records, {self.task["ref"]: record})
                self.terminal.assert_not_called()

    def test_a_confirmed_stop_blocks_the_card_and_drops_the_record(self):
        for stop_error in (None, LegacyDispatcherRecord("the record", "it is an Orca worktree", verb="stop")):
            for leave in self.exits():
                with self.subTest(exit=leave.__name__, stop=stop_error):
                    _, record, records, runtime = self.run_exit(leave, stop_error)

                    runtime.host.stop_workspace.assert_called_once_with(record)
                    self.assertEqual(self.terminal.call_args.kwargs["target"], "blocked")
                    self.assertEqual(records, {})
