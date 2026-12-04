"""Dispatcher record shapes: legacy records, worker continuation, report nudge and vitality episodes."""

from __future__ import annotations

import json
import unittest

from tests.integration_setup import require_disposable_board_fixture
from tests.sql_backend_fixtures import PostgresBoard
from ummanu.dispatch.head_vitality import HeadVitalityError
from ummanu.dispatch.head_vitality_episode import VitalityEpisode, VitalityVerdict
from ummanu.dispatch.state import DispatcherRecord
from ummanu.dispatch.types import DispatcherError
from ummanu.dispatch.worker_lifecycle import (
    ContinuationLivenessState,
    ContinuationProviderCondition,
    ContinuationRecoveryRung,
    ReportNudgeStage,
    WorkerContinuation,
    WorkerContinuationLiveness,
    WorkerContinuationStage,
    WorkerReportNudge,
    head_run_binding,
)
from ummanu.runtime.head import operations as head_ops


def setUpModule() -> None:
    """Confirm this CI shard can build its disposable board seam before tests run."""
    require_disposable_board_fixture(PostgresBoard.shared)


class LegacyDispatcherRecordTests(unittest.TestCase):
    """A record from before the continuation was one object is refused, not read as empty."""

    def test_a_flat_continuation_record_is_refused(self) -> None:
        with self.assertRaises(DispatcherError) as caught:
            DispatcherRecord.from_json(
                {
                    "state": "worker_retained",
                    "worker_retained_at": 1.0,
                    "worker_resume_delivery": "pending",
                }
            )

        self.assertEqual(caught.exception.code, "unsupported_legacy_record")
        self.assertIn("unsupported legacy dispatcher record", caught.exception.message)
        self.assertIn("worker_retained_at", caught.exception.message)
        self.assertIn("worker_resume_delivery", caught.exception.message)

    def test_every_flat_field_is_refused_on_its_own(self) -> None:
        for field_name in (
            "worker_retained_at",
            "worker_resume_delivery",
            "worker_resume_phase",
            "worker_resume_sent_at",
        ):
            with self.subTest(field=field_name), self.assertRaises(DispatcherError):
                DispatcherRecord.from_json({"state": "claimed", field_name: ""})

    def test_a_current_record_still_loads(self) -> None:
        continuation = WorkerContinuation()
        continuation.begin_retention(10.0)
        record = DispatcherRecord.from_json(
            {
                "state": "worker_retained",
                "worker_continuation": continuation.to_json(),
            }
        )

        self.assertTrue(record.worker_continuation.retained)

    def test_gate_receipt_and_rereview_context_round_trip(self) -> None:
        receipt = {
            "validated_sha": "a" * 40,
            "base_sha": "b" * 40,
            "gate_mode": "github",
            "required_checks": [{"name": "unit", "conclusion": "SUCCESS", "url": "https://ci.invalid/1"}],
            "completed_at": "2026-08-04T00:00:00+00:00",
            "command_or_check_set_digest": "c" * 64,
        }
        restored = DispatcherRecord.from_json(
            {
                "gate_attestation": receipt,
                "previous_reviewed_sha": "d" * 40,
                "previous_blockers": "BLOCKER-keeps-state: reachable failure",
            }
        )

        self.assertEqual(restored.gate_attestation, receipt)
        self.assertEqual(restored.previous_reviewed_sha, "d" * 40)
        self.assertIn("BLOCKER-keeps-state", restored.to_json()["previous_blockers"])

    def test_pr_authorship_round_trips_and_is_absent_from_a_record_that_predates_it(self) -> None:
        """The gate's only evidence that a pull request's text is its own (secretary-1439). A
        record written before this field existed — or restored from a backup, or re-adopted from
        the board — comes back empty, which is the answer "not the gate's, leave it alone"."""
        entry = {"number": 42, "digest": "e" * 64}
        restored = DispatcherRecord.from_json({"gate_pr_authorship": entry})

        self.assertEqual(restored.gate_pr_authorship, entry)
        self.assertEqual(restored.to_json()["gate_pr_authorship"], entry)
        self.assertEqual(DispatcherRecord.from_json({"state": "claimed"}).gate_pr_authorship, {})

    def test_a_record_still_carrying_the_removed_dispatch_request_loads_and_drops_it(self) -> None:
        """The research CI dispatch is gone; a state file written while it existed still loads."""
        entry = {"sha": "a" * 40, "workflow": "ci.yml", "run_id": "77"}
        restored = DispatcherRecord.from_json({"state": "validate", "gate_workflow_dispatch": entry})

        self.assertEqual(restored.state, "validate")
        self.assertNotIn("gate_workflow_dispatch", restored.to_json())


class WorkerContinuationStateTests(unittest.TestCase):
    def test_legacy_unbound_v1_condition_survives_the_fenced_stop_retry(self) -> None:
        run = head_ops.HeadRun(
            run_id="retained-run",
            spec=head_ops.HeadSpec(profile_id="codex-extra", adapter="codex"),
            workspace="/tmp/continuation",
            task_ref=head_ops.TaskRef.card("ummanu-1435"),
            role="worker",
        ).to_json()
        liveness = WorkerContinuationLiveness.begin(run)

        observation = liveness.observe_provider(
            {
                "state": "unavailable",
                "source": "codex-session",
                "continuation_condition": ContinuationProviderCondition.LEGACY_UNBOUND_V1.value,
            },
            10.0,
            head_run=run,
        )
        liveness.terminalize("replacement", "fenced stop was unconfirmed")

        restored = WorkerContinuationLiveness.from_json(liveness.to_json())

        self.assertEqual(observation, ContinuationProviderCondition.LEGACY_UNBOUND_V1.value)
        self.assertTrue(restored.bound)
        self.assertTrue(restored.terminal)
        self.assertEqual(restored.state, ContinuationLivenessState.UNAVAILABLE)

    def test_liveness_is_versioned_bound_and_historical_state_is_typed_unknown(self) -> None:
        run = head_ops.HeadRun(
            run_id="retained-run",
            spec=head_ops.HeadSpec(profile_id="codex-extra", adapter="codex"),
            workspace="/tmp/continuation",
            task_ref=head_ops.TaskRef.card("ummanu-1429"),
            role="worker",
        ).to_json()
        liveness = WorkerContinuationLiveness.begin(run)
        _, fingerprint = head_run_binding(run)
        baseline = {
            "state": "observed",
            "admission": "accepted",
            "head_run_id": "retained-run",
            "head_run_fingerprint": fingerprint,
            "source": "codex-session",
            "source_fingerprint": "a" * 32,
            "cursor": "2:one",
        }
        self.assertEqual(liveness.observe_provider(baseline, 10.0, head_run=run), "baseline")
        self.assertEqual(liveness.busy_attempts, 0)
        self.assertEqual(
            liveness.observe_provider(
                {**baseline, "cursor": "3:two"},
                20.0,
                head_run=run,
            ),
            "progressed",
        )
        restored = WorkerContinuationLiveness.from_json(liveness.to_json())
        self.assertEqual(restored.head_run_id, "retained-run")
        self.assertEqual(restored.last_provider_progress_at, 20.0)
        self.assertEqual(restored.state, ContinuationLivenessState.PROGRESSED)
        self.assertEqual(
            WorkerContinuationLiveness.from_json(None).state,
            ContinuationLivenessState.UNKNOWN,
        )
        malformed = WorkerContinuationLiveness.from_json({"version": 999})
        self.assertEqual(malformed.state, ContinuationLivenessState.UNKNOWN)
        self.assertEqual(malformed.reason, "unsupported version")
        legacy = WorkerContinuationLiveness.from_json(None)
        legacy.legacy_busy_attempts = 11
        self.assertEqual(
            legacy.observe_provider(baseline, 30.0, head_run=run),
            "unknown",
        )
        self.assertEqual(legacy.busy_attempts, 0)
        self.assertEqual(legacy.legacy_busy_attempts, 11)

    def test_liveness_rejects_a_different_headrun_without_resetting_the_episode(self) -> None:
        first = head_ops.HeadRun(
            run_id="first",
            spec=head_ops.HeadSpec(profile_id="codex", adapter="codex"),
            workspace="/tmp/one",
            task_ref=head_ops.TaskRef.card("ummanu-1429"),
            role="worker",
        ).to_json()
        second = head_ops.HeadRun(
            run_id="second",
            spec=head_ops.HeadSpec(profile_id="codex", adapter="codex"),
            workspace="/tmp/two",
            task_ref=head_ops.TaskRef.card("ummanu-1429"),
            role="worker",
        ).to_json()
        liveness = WorkerContinuationLiveness.begin(first)
        _, fingerprint = head_run_binding(first)
        evidence = {
            "state": "observed",
            "admission": "accepted",
            "head_run_id": "first",
            "head_run_fingerprint": fingerprint,
            "source": "codex-session",
            "source_fingerprint": "b" * 32,
            "cursor": "2:one",
        }
        self.assertEqual(liveness.observe_provider(evidence, 1.0, head_run=first), "baseline")
        self.assertEqual(liveness.observe_provider(evidence, 2.0, head_run=second), "unknown")
        self.assertFalse(liveness.admitted)
        self.assertEqual(liveness.busy_attempts, 0)

    def test_rejected_source_preserves_and_seals_the_existing_ladder(self) -> None:
        """A foreign cursor cannot turn an exhausted episode into a fresh baseline."""
        run = head_ops.HeadRun(
            run_id="retained-run",
            spec=head_ops.HeadSpec(profile_id="codex", adapter="codex"),
            workspace="/tmp/continuation",
            task_ref=head_ops.TaskRef.card("ummanu-1432"),
            role="worker",
        ).to_json()
        _, fingerprint = head_run_binding(run)
        evidence = {
            "state": "observed",
            "admission": "accepted",
            "head_run_id": "retained-run",
            "head_run_fingerprint": fingerprint,
            "source": "codex-session",
            "source_fingerprint": "a" * 32,
            "cursor": "2:one",
        }
        liveness = WorkerContinuationLiveness.begin(run)
        self.assertEqual(liveness.observe_provider(evidence, 1.0, head_run=run), "baseline")
        self.assertEqual(liveness.observe_provider(evidence, 2.0, head_run=run), "stalled")
        liveness.note_busy(2.0)
        liveness.begin_safe_recovery(2.0)

        self.assertEqual(
            liveness.observe_provider(
                {**evidence, "source_fingerprint": "b" * 32, "cursor": "3:foreign"},
                3.0,
                head_run=run,
            ),
            "unknown",
        )
        self.assertTrue(liveness.source_rejected)
        self.assertEqual(liveness.provider_cursor, "2:one")
        self.assertEqual(liveness.busy_attempts, 1)
        self.assertEqual(liveness.recovery_rung, ContinuationRecoveryRung.SAFE_RECOVERY_PENDING)
        self.assertEqual(liveness.last_provider_observed_at, 2.0)
        self.assertEqual(liveness.observe_provider(evidence, 4.0, head_run=run), "unknown")

        restored = WorkerContinuationLiveness.from_json(liveness.to_json())
        self.assertTrue(restored.source_rejected)
        self.assertFalse(restored.admitted)
        self.assertEqual(restored.busy_attempts, 1)
        self.assertEqual(restored.recovery_rung, ContinuationRecoveryRung.SAFE_RECOVERY_PENDING)
        self.assertEqual(restored.observe_provider(evidence, 5.0, head_run=run), "unknown")

    def test_unavailable_liveness_round_trips_the_existing_exact_episode(self) -> None:
        """A temporarily unreadable exact source cannot erase a bound no-progress ladder."""
        run = head_ops.HeadRun(
            run_id="retained-run",
            spec=head_ops.HeadSpec(profile_id="codex", adapter="codex"),
            workspace="/tmp/continuation",
            task_ref=head_ops.TaskRef.card("ummanu-1434"),
            role="worker",
        ).to_json()
        _, fingerprint = head_run_binding(run)
        evidence = {
            "state": "observed",
            "admission": "accepted",
            "head_run_id": "retained-run",
            "head_run_fingerprint": fingerprint,
            "source": "codex-session",
            "source_fingerprint": "a" * 32,
            "cursor": "2:one",
        }
        liveness = WorkerContinuationLiveness.begin(run)
        self.assertEqual(liveness.observe_provider(evidence, 10.0, head_run=run), "baseline")
        self.assertEqual(liveness.observe_provider(evidence, 20.0, head_run=run), "stalled")
        liveness.note_busy(20.0)
        liveness.begin_safe_recovery(20.0)
        self.assertEqual(
            liveness.observe_provider(
                {"state": "unavailable", "reason": "selected journal is unreadable"},
                30.0,
                head_run=run,
            ),
            "unavailable",
        )

        restored = WorkerContinuationLiveness.from_json(liveness.to_json())

        self.assertEqual(restored.state, ContinuationLivenessState.UNAVAILABLE)
        self.assertEqual(restored.head_run_id, "retained-run")
        self.assertEqual(restored.head_run_fingerprint, fingerprint)
        self.assertEqual(restored.provider_cursor, "2:one")
        self.assertEqual(restored.busy_attempts, 1)
        self.assertEqual(restored.recovery_rung, ContinuationRecoveryRung.SAFE_RECOVERY_PENDING)
        self.assertEqual(restored.last_provider_observed_at, 30.0)
        self.assertEqual(restored.observe_provider(evidence, 40.0, head_run=run), "stalled")
        self.assertEqual(restored.busy_attempts, 1)
        self.assertEqual(restored.recovery_rung, ContinuationRecoveryRung.SAFE_RECOVERY_PENDING)

    def test_liveness_decoder_refuses_unbound_stalled_and_invalid_fingerprints(self) -> None:
        for malformed in (
            {
                "version": 1,
                "state": "stalled",
                "head_run_id": "",
                "head_run_fingerprint": "",
                "busy_attempts": 11,
                "recovery_rung": "none",
            },
            {
                "version": 1,
                "state": "stalled",
                "head_run_id": "run",
                "head_run_fingerprint": "z" * 32,
                "baseline_established": True,
                "provider_source": "codex-session",
                "provider_source_fingerprint": "a" * 32,
                "provider_cursor": "2:one",
                "recovery_rung": "none",
            },
            {
                "version": 1,
                "state": "baselined",
                "head_run_id": "run",
                "head_run_fingerprint": "a" * 32,
                "baseline_established": True,
                "provider_source": "codex-session",
                "provider_source_fingerprint": "b" * 32,
                "provider_cursor": "2:one",
                "recovery_rung": "terminal",
            },
        ):
            with self.subTest(malformed=malformed):
                restored = WorkerContinuationLiveness.from_json(malformed)
                self.assertEqual(restored.state, ContinuationLivenessState.UNKNOWN)
                self.assertFalse(restored.bound)

    def test_a_park_outlives_the_session_it_was_opened_over(self) -> None:
        """A dropped session ends a plain retention. It does not end a park: the card is still
        waiting for a decision, and a rework decision on it is owed a replacement worker."""
        continuation = WorkerContinuation()
        continuation.begin_retention(10.0)
        continuation.confirm_validation_move()
        continuation.begin_park("review", 4, "parked", "red")
        continuation.confirm_park()

        continuation.drop_session()

        self.assertEqual(continuation.stage, WorkerContinuationStage.ASSESSMENT_PARKED)
        self.assertFalse(continuation.session_held)
        self.assertFalse(continuation.retained)
        self.assertTrue(continuation.parked)

    def test_a_park_is_confirmed_only_from_its_own_pending_stage(self) -> None:
        continuation = WorkerContinuation()

        with self.assertRaises(ValueError):
            continuation.confirm_park()

        continuation.begin_park("review", 2, "parked", "green")
        continuation.confirm_park()
        continuation.confirm_park()  # idempotent: the recovery of a lost checkpoint re-enters it

        self.assertEqual(continuation.stage, WorkerContinuationStage.ASSESSMENT_PARKED)

        continuation.begin_red_transition("review", 2, "rework", "red", "rework")

        self.assertEqual(continuation.stage, WorkerContinuationStage.RED_TRANSITION_PENDING)
        self.assertEqual(continuation.decision, "rework")
        with self.assertRaises(ValueError):
            continuation.begin_park("review", 2, "parked again", "red")

    def test_unknown_nested_stage_is_not_silently_discarded(self) -> None:
        with self.assertRaises(ValueError):
            DispatcherRecord.from_json(
                {
                    "worker_continuation": {"stage": "future-stage"},
                }
            )


class WorkerReportNudgeStateTests(unittest.TestCase):
    """The one report prompt a round may spend, as a value (secretary-1172)."""

    def test_the_bound_belongs_to_the_report_round(self) -> None:
        nudge = WorkerReportNudge()
        self.assertFalse(nudge.spent(2))

        nudge.begin(2, 10.0)
        nudge.confirm()

        self.assertTrue(nudge.spent(2))
        # A later round is a different number, and its worker has not been reminded of anything.
        self.assertFalse(nudge.spent(3))
        with self.assertRaises(ValueError):
            nudge.begin(2, 20.0)

    def test_an_unconfirmed_intent_is_as_spent_as_a_delivered_one(self) -> None:
        """The crash boundary in one value: a tick that died after reserving the prompt may have
        typed into a live conversation, so the round must not open a second one."""
        nudge = WorkerReportNudge()
        nudge.begin(1, 5.0)

        self.assertTrue(nudge.unconfirmed)
        self.assertTrue(nudge.spent(1))
        with self.assertRaises(ValueError):
            nudge.begin(1, 6.0)

    def test_it_round_trips_through_a_record(self) -> None:
        nudge = WorkerReportNudge()
        nudge.begin(4, 7.5)
        nudge.confirm()

        restored = DispatcherRecord.from_json({"worker_report_nudge": nudge.to_json()})

        self.assertEqual(restored.worker_report_nudge.stage, ReportNudgeStage.DELIVERED)
        self.assertEqual(restored.worker_report_nudge.generation, 4)
        self.assertEqual(restored.worker_report_nudge.sent_at, 7.5)
        # A record written before the prompt existed carries none, which is a round that may
        # still spend one rather than an unreadable state.
        self.assertEqual(DispatcherRecord.from_json({}).worker_report_nudge.to_json(), {})
        self.assertFalse(DispatcherRecord.from_json({}).worker_report_nudge.spent(0))

    def test_an_unknown_stage_is_not_silently_discarded(self) -> None:
        with self.assertRaises(ValueError):
            DispatcherRecord.from_json({"worker_report_nudge": {"stage": "future-stage"}})


class VitalityEpisodeRecordTests(unittest.TestCase):
    """Shadow-mode vitality episodes on the record, as durable values (head-vitality plan)."""

    def test_an_episode_round_trips_through_a_record(self) -> None:
        stored = VitalityEpisode(
            run_id="run-1",
            verdict=VitalityVerdict.SUSPECTED_STALL,
            started_at=0.0,
            suspected_since=300.0,
            last_progress_at=100.0,
            last_progress_source="provider_cursor",
            evidence_cursors={"provider_cursor": "14:def"},
            unavailable_since={"pane_advisory": 500.0},
            basis=("quiet:400s@provider_cursor", "suspected-stall"),
            reason="strong quiet for 400s with no advancement",
            activity_epoch=2,
            updated_at=400.0,
        )

        restored = DispatcherRecord.from_json(
            {
                "worker_vitality_episode": json.loads(json.dumps(stored.to_json())),
                "review_vitality_episode": json.loads(json.dumps(stored.to_json())),
            }
        )

        self.assertEqual(restored.worker_vitality_episode, stored)
        self.assertEqual(restored.review_vitality_episode, stored)

    def test_absence_is_no_episode_not_an_empty_one(self) -> None:
        """A record from before the field existed - or a role never yet observed - carries no
        claim at all, which is the one reading shadow mode may not fudge."""
        record = DispatcherRecord.from_json({})

        self.assertIsNone(record.worker_vitality_episode)
        self.assertIsNone(record.review_vitality_episode)
        self.assertIsNone(record.to_json()["worker_vitality_episode"])
        self.assertIsNone(record.to_json()["review_vitality_episode"])

    def test_a_damaged_stored_episode_stops_the_load(self) -> None:
        with self.assertRaises(HeadVitalityError):
            DispatcherRecord.from_json(
                {
                    "worker_vitality_episode": {"version": 1, "verdict": "totally-fine"},
                }
            )
