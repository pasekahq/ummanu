"""Hermetic code stage, live checkpoint migration and release authority regressions."""

from __future__ import annotations

import contextlib
import copy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.fakes.marker_audit import MarkerAudit
from tests.fakes.tick_board import SPRINT, CountingStore
from tests.observer_identity import bind_observer
from ummanu.board.backend import record_key
from ummanu.board.budget_candidates import is_candidate
from ummanu.board.host import TransitionRequest
from ummanu.board.models import Actor, CardState, EntityKind
from ummanu.board.observer_routing import (
    AUTOMATIC_ASSESSMENT_REASON,
    automatic_assessment_origin,
    observer_managed,
)
from ummanu.board.sql_host import SqlBoardHost
from ummanu.dispatch import (
    assessment_decision,
    assessment_park,
    gate_lifecycle,
    launch,
    release_lifecycle,
    review_verdict,
    runtime as runtime_module,
)
from ummanu.dispatch.gate import GateResult
from ummanu.dispatch.gate_receipt import (
    AcceptedGreenGate,
    InvalidAttestation,
    ReconcileRefusal,
    mint_gate_receipt,
)
from ummanu.dispatch.production import _budget_event_type
from ummanu.dispatch.review import end_review_pane
from ummanu.dispatch.stage_migration import reconcile_validation
from ummanu.dispatch.state import DispatcherRecord
from ummanu.dispatch.types import STOPPED_BY_REVIEW_VERDICT, GateTransportError, HostError, ReviewLaunch
from ummanu.tasks import TaskError, TaskWriter


class CodeStagesTests(unittest.TestCase):
    def setUp(self):
        self.task = {"ref": "sample-1", "state": "ci", "type": "code", "review": "required", "comments": []}
        self.record = DispatcherRecord(
            worker="worker", workspace="/candidate", handle="", head="worker", review_head="reviewer",
            attempt_id="held", state="ci", claimed_at=1, comment_baseline=0, review_baseline=2,
            report_generation=3,
        )
        self.records = {self.task["ref"]: self.record}
        self.payload = {}
        self.runtime = mock.Mock()
        self.runtime.owner = "dispatcher"
        self.runtime.host.mode = "noop"
        self.runtime.host.head_commit.return_value = "a" * 40
        self.runtime.audit.events.return_value = []
        self.runtime.audit.committed_event.return_value = None
        self.runtime._review_launch_recorded.return_value = False
        self.runtime._end_review_pane_confirmed.return_value = None
        self.runtime.reader.show.side_effect = lambda _: copy.deepcopy(self.task)
        self.moves = []

        def move(**args):
            self.moves.append((self.task["state"], args["target"]))
            self.task["state"] = args["target"]

        self.runtime.writer.move.side_effect = move

    def advance(self):
        return runtime_module.DispatcherRuntime._advance_review(
            self.runtime, self.task, self.records, self.payload, "tick"
        )

    def test_pending_and_transport_retry_stay_in_ci_without_a_review_launch(self):
        for answer in (GateResult("pending", "waiting for checks"), GateTransportError("try again")):
            with self.subTest(answer=answer), mock.patch.object(runtime_module, "_advance_review_verdict", return_value=None):
                self.runtime.host.gate_check.side_effect = answer if isinstance(answer, Exception) else None
                self.runtime.host.gate_check.return_value = answer
                result = self.advance()
                self.assertIn(result["action"], {"gate-pending", "gate-transport-retry"})
                self.assertEqual(self.task["state"], "ci")
                self.assertEqual(self.moves, [])

    def test_green_gate_moves_to_review_before_launch_and_hold_recovery(self):
        self.runtime.host.gate_check.return_value = GateResult("green", "green")
        with (
            mock.patch.object(runtime_module, "_advance_review_verdict", return_value=None),
            mock.patch.object(runtime_module, "_start_review", return_value={"action": "provider-hold"}) as launch,
            mock.patch.object(gate_lifecycle, "_validation_ci", return_value="none"),
        ):
            result = self.advance()
        self.assertEqual(result["action"], "provider-hold")
        self.assertEqual(self.moves, [("ci", "review")])
        self.assertEqual(launch.call_args.args[1]["state"], "review")
        self.assertEqual(self.record.state, "review_starting")
        with (
            mock.patch.object(runtime_module, "_advance_review_verdict", return_value=None),
            mock.patch.object(runtime_module, "_recover_review_launch", return_value={"action": "waiting-launch"}) as recover,
        ):
            self.advance()
        recover.assert_called_once()
        self.assertEqual(self.runtime.host.gate_check.call_count, 1)

    def test_skipped_code_reaches_assessment_without_review(self):
        self.task["review"] = "skipped"
        self.runtime.host.gate_check.return_value = GateResult("green", "green")
        with (
            mock.patch.object(runtime_module, "_advance_review_verdict", return_value=None),
            mock.patch.object(gate_lifecycle, "_validation_ci", return_value="none"),
            mock.patch.object(runtime_module, "_park_green_verdict", return_value={"to": "assessment"}) as park,
            mock.patch.object(runtime_module, "_start_review") as launch,
        ):
            self.assertEqual(self.advance()["to"], "assessment")
        self.assertFalse(park.call_args.kwargs["reviewed"])
        launch.assert_not_called()
        self.assertEqual(self.moves, [])

    def test_red_gate_uses_the_existing_worker_transition_with_its_rejection_evidence(self):
        self.runtime.host.gate_check.return_value = GateResult("red", "assertion failed", "failure log")
        with (
            mock.patch.object(runtime_module, "_advance_review_verdict", return_value=None),
            mock.patch.object(gate_lifecycle, "_begin_red_transition", return_value={"action": "rework"}) as rework,
            mock.patch.object(runtime_module, "_start_review") as launch,
        ):
            self.assertEqual(self.advance()["action"], "rework")
        self.assertEqual(rework.call_args.kwargs["phase"], "gate")
        self.assertIn("assertion failed", rework.call_args.kwargs["move_reason"])
        self.assertEqual(self.record.rejected_sha, "a" * 40)
        launch.assert_not_called()

    def test_automatic_green_review_and_skipped_release_audit_assessment_before_merge(self):
        for reviewed in (True, False):
            with self.subTest(reviewed=reviewed):
                self.task.update(state="review" if reviewed else "ci", sprint="")
                self.moves.clear()
                self.record.worker_continuation.clear()
                self.record.gate_state = "green"
                self.runtime.host.complete_green.side_effect = lambda *_: self.assertEqual(self.task["state"], "assessment")

                def terminal(*args, **kwargs):
                    self.runtime.writer.move(target=kwargs["target"])

                with (
                    mock.patch.object(review_verdict.e2e_stage, "run_stage", return_value=None),
                    mock.patch.object(review_verdict, "merge_ready_for_park", return_value=None),
                    mock.patch.object(gate_lifecycle, "_validation_ci", return_value="none"),
                    mock.patch.object(release_lifecycle.attempt_accounting, "terminal_effect", side_effect=terminal),
                    mock.patch.object(review_verdict.attempt_accounting, "record_attempt_usage"),
                ):
                    result = review_verdict.park_green_verdict(
                        self.runtime, self.task, self.record, self.records, self.payload, "tick", reviewed=reviewed
                    )
                self.assertEqual(result["to"], "done")
                self.assertEqual(self.moves, [("review" if reviewed else "ci", "assessment"), ("assessment", "done")])
                self.records[self.task["ref"]] = self.record

    def test_automatic_assessment_recovery_does_not_synthesize_a_decision_or_reviewer(self):
        self.task.update(state="assessment", sprint="", comments=[
            {"marker": "report:done"}, {"marker": "review:green"},
        ])
        self.record.worker_continuation.begin_park("review", 2, AUTOMATIC_ASSESSMENT_REASON, "green")
        self.record.worker_continuation.confirm_park()
        self.runtime.audit.events.return_value = [{
            "event_id": "visit", "request_id": "park", "record_type": "board.protocol_event",
            "kind": "card.assessed", "actor": {"role": "dispatcher"},
            "transition": {"source": "review", "target": "assessment"},
            "reason": AUTOMATIC_ASSESSMENT_REASON,
        }]
        with (
            mock.patch.object(assessment_decision, "recorded_decision", return_value=("", "", ())),
            mock.patch.object(release_lifecycle, "release_parked", return_value={"to": "done"}) as release,
        ):
            outcome = assessment_decision.advance_assessment(
                self.runtime, self.task, self.records, self.payload, "tick"
            )
        self.assertEqual(outcome["to"], "done")
        self.assertTrue(release.call_args.kwargs["automatic"])
        self.runtime.writer.decide.assert_not_called()
        self.runtime.host.start_review.assert_not_called()

    def test_managed_and_unproven_parks_wait_after_sprint_stop_and_record_loss(self):
        for choice in ("required", "skipped"):
            for status in ("stopped", "closed"):
                for lost in (False, True):
                    for proven_managed in (False, True):
                        with self.subTest(choice=choice, status=status, lost=lost, managed=proven_managed):
                            self.task.update(state="assessment", sprint="sprint:1", review=choice,
                                             comments=[{"marker": "report:done"}, {"marker": "review:green"}])
                            self.runtime.sprints.show.return_value = {"status": status}
                            self.runtime.audit.events.return_value = ([{
                                "event_id": "visit", "request_id": "park", "record_type": "board.protocol_event",
                                "kind": "card.assessed", "actor": {"role": "dispatcher"},
                                "transition": {"source": "review" if choice == "required" else "ci",
                                               "target": "assessment"},
                                "reason": "wait for observer decision",
                            }] if proven_managed else [])
                            record = DispatcherRecord.from_json(self.record.to_json())
                            record.worker_continuation.clear()
                            record.worker_continuation.begin_park("review", 2, AUTOMATIC_ASSESSMENT_REASON, "green")
                            record.worker_continuation.confirm_park()
                            self.records.clear()
                            self.runtime._adopt.return_value = DispatcherRecord.from_json({"state": "adopted"})
                            if not lost:
                                self.records[self.task["ref"]] = record
                            with mock.patch.object(release_lifecycle, "release_parked") as release:
                                outcome = assessment_decision.advance_assessment(
                                    self.runtime, self.task, self.records, self.payload, "tick"
                                )
                            self.assertEqual(outcome["action"], "waiting-observer-decision")
                            release.assert_not_called()
        self.runtime.host.complete_green.assert_not_called()
        self.runtime.host.teardown.assert_not_called()

    def test_live_validate_migration_preserves_the_round_and_is_idempotent(self):
        for state, green, launched, target in (
            ("validate", "", False, "ci"),
            ("validate", "green", False, "ci"),
            ("review_starting", "green", True, "review"),
            ("reviewing", "green", True, "review"),
        ):
            with self.subTest(state=state, green=green):
                self.task["state"] = "validate"
                self.record.state, self.record.gate_state = state, green
                self.runtime._review_launch_recorded.return_value = launched
                before = self.record.to_json()
                self.moves.clear()
                for _ in range(2):
                    reconcile_validation(self.runtime, self.task, self.records, self.payload, "tick")
                self.assertEqual(self.moves, [("validate", target)])
                after = self.record.to_json()
                before.pop("state")
                after.pop("state")
                self.assertEqual(after, before)

    def test_interrupted_board_move_replays_the_same_migration_and_checkpoint(self):
        self.task["state"] = "validate"
        self.record.state = "validate"
        move = self.runtime.writer.move.side_effect
        self.runtime.writer.move.side_effect = HostError("board unavailable")
        with self.assertRaises(HostError):
            reconcile_validation(self.runtime, self.task, self.records, self.payload, "tick")
        request = self.runtime.writer.move.call_args.kwargs["request_id"]
        self.runtime.writer.move.side_effect = move
        reconcile_validation(self.runtime, self.task, self.records, self.payload, "another-tick")
        self.assertEqual(self.runtime.writer.move.call_args.kwargs["request_id"], request)
        self.record.state = "validate"
        reconcile_validation(self.runtime, self.task, self.records, self.payload, "third-tick")
        self.assertEqual(self.record.state, "ci")
        self.assertEqual(self.moves, [("validate", "ci")])

    def test_lost_record_uses_existing_adoption_and_keeps_its_requested_review(self):
        self.task["state"] = "validate"
        self.record.state, self.record.gate_state = "review_starting", "green"
        self.runtime._adopt.return_value = self.record
        self.records.clear()
        reconcile_validation(self.runtime, self.task, self.records, self.payload, "tick")
        self.runtime._adopt.assert_called_once()
        self.assertIs(self.records[self.task["ref"]], self.record)
        self.assertEqual(self.moves, [("validate", "review")])

    def test_unaccepted_review_checkpoint_refuses_migration_without_destroying_it(self):
        self.task["state"] = "validate"
        self.record.state = "reviewing"
        with self.assertRaisesRegex(HostError, "no accepted gate"):
            reconcile_validation(self.runtime, self.task, self.records, self.payload, "tick")
        self.assertEqual(self.moves, [])
        self.assertIs(self.records[self.task["ref"]], self.record)

    def test_non_code_keeps_its_review_choice_without_new_code_stages(self):
        for kind in ("research", "infra"):
            for choice in ("required", "skipped"):
                with self.subTest(kind=kind, choice=choice):
                    self.task.update(type=kind, state="validate", review=choice)
                    with (
                        mock.patch.object(runtime_module, "_advance_review_verdict", return_value=None),
                        mock.patch.object(runtime_module, "_start_review", return_value={"action": "review-started"}) as launch,
                        mock.patch.object(runtime_module, "_park_green_verdict", return_value={"to": "assessment"}) as park,
                    ):
                        self.record.state = "validate"
                        self.advance()
                    self.assertEqual(launch.call_count, int(choice == "required"))
                    self.assertEqual(park.call_count, int(choice == "skipped"))
                    self.assertEqual(self.task["state"], "validate")
        self.runtime.host.gate_check.assert_not_called()


class ReleaseAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.task = {"ref": "sample-1", "type": "code", "state": "assessment", "review": "required", "sprint": ""}
        self.writer = object.__new__(TaskWriter)
        self.writer.client = mock.Mock()
        self.writer.reader = mock.Mock()
        self.writer.reader.show.side_effect = lambda _: copy.deepcopy(self.task)
        self.writer.audit = mock.Mock()
        self.events = [
            {"kind": "card.reported", "record_type": "board.protocol_event", "actor": {"role": "worker"}, "data": {"marker": "report:done"}},
            {"kind": "card.verdict", "record_type": "board.protocol_event", "actor": {"role": "reviewer"}, "data": {"marker": "review:green"}},
            {"kind": "card.assessed", "record_type": "board.protocol_event", "actor": {"role": "dispatcher"},
             "event_id": "visit", "request_id": "park", "reason": AUTOMATIC_ASSESSMENT_REASON,
             "transition": {"source": "review", "target": "assessment"}},
        ]
        self.writer.audit.events.side_effect = lambda _: self.events
        self.gate = AcceptedGreenGate.accept({}, current_sha="a" * 40, reviewed_sha="", gate_mode="none", noop=False)

    def admit(self, gate=None, decision=""):
        self.writer.admit_release(role="dispatcher", actor="dispatcher", reference="sample-1", decision=decision,
                                  automatic_release=gate)

    def test_automatic_release_needs_green_policy_report_and_verdict(self):
        self.admit(self.gate)
        for gate in (None, AcceptedGreenGate(InvalidAttestation("no green gate")), True):
            with self.subTest(gate=gate), self.assertRaises(TaskError):
                self.admit(gate)
        self.events.pop(1)
        with self.assertRaises(TaskError):
            self.admit(self.gate)
        self.task["review"] = "skipped"
        self.admit(self.gate)
        self.events[0]["data"]["marker"] = "report:partial"
        with self.assertRaises(TaskError):
            self.admit(self.gate)

    def test_actual_kind_observer_and_unknown_context_do_not_get_the_exception(self):
        self.task["type"] = "infra"
        with self.assertRaises(TaskError):
            self.admit(self.gate)
        self.task.update(type="code", sprint="sprint:1")
        with mock.patch("ummanu.sprints.SprintReader") as reader:
            for context in ({"status": "open", "observer": {"kind": "head", "profile": "observer"}},
                            {"status": "open", "observer": None}, {}):
                reader.return_value.show.return_value = context
                with self.subTest(context=context), self.assertRaises(TaskError):
                    self.admit(self.gate)
            reader.return_value.show.side_effect = TaskError("not_found", "sprint missing", 3)
            with self.assertRaises(TaskError):
                self.admit(self.gate)

    def test_no_sprint_explicit_none_and_closed_sprint_preserve_automatic_release(self):
        self.admit(self.gate)
        self.task["sprint"] = "sprint:1"
        with mock.patch("ummanu.sprints.SprintReader") as reader:
            for context in ({"status": "open", "observer": {"kind": "none"}},
                            {"status": "open"}, {"status": "closed"}, {"status": "stopped"}):
                reader.return_value.show.return_value = context
                self.admit(self.gate)

    def test_code_terminal_admission_requires_assessment_and_real_decision_for_managed_cards(self):
        for state in ("ci", "review", "validate"):
            self.task["state"] = state
            with self.subTest(state=state), self.assertRaises(TaskError):
                self.admit(self.gate)
        self.task["state"] = "assessment"
        self.writer._decision_recorded = mock.Mock(return_value=False)
        with self.assertRaises(TaskError):
            self.admit(decision="accept")
        self.writer._decision_recorded.return_value = True
        self.admit(decision="accept")

    def test_release_admission_consumes_the_real_writer_observer_decision(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = CountingStore(root)
        audit = MarkerAudit(root)
        self.enterContext(mock.patch("ummanu.board.sql_audit.SqlTaskAudit", return_value=audit))
        store.meta[record_key("sprint", SPRINT)]["sprint_reservations"] = '["alpha"]'
        writer = TaskWriter(store, data_dir=root)
        writer.move(role="dispatcher", actor="dispatcher", reference="demo-1",
                    target="assessment", reason="review complete", request_id="park")
        admission = {"role": "dispatcher", "actor": "dispatcher", "reference": "demo-1", "decision": "accept"}
        with self.assertRaises(TaskError) as refused:
            writer.admit_release(**admission)
        self.assertEqual(refused.exception.code, "decision_required")

        bind_observer(self, SPRINT)
        writer.decide(role="observer", actor="observer", reference="demo-1", kind="accept",
                      body="release the reviewed candidate", request_id="accept")

        writer.admit_release(**admission)
        self.assertEqual(writer.reader.show("demo-1")["state"], "assessment")
        self.assertEqual(audit.events("demo-1")[-1]["data"]["decision"], "accept")

    def test_managed_or_unproven_current_visit_refuses_admission_and_terminal_move(self):
        self.task["sprint"] = "sprint:1"
        automatic = copy.deepcopy(self.events[-1])
        managed = {**automatic, "event_id": "managed", "request_id": "managed-park",
                   "reason": "wait for observer decision"}
        legacy = {"kind": "moved", "event_id": "legacy", "payload": {"to": "assessment"}}
        with mock.patch("ummanu.sprints.SprintReader") as reader:
            for status in ("stopped", "closed"):
                reader.return_value.show.return_value = {"status": status}
                for entries in ([], [managed], [automatic, managed], [automatic, legacy]):
                    self.events[2:] = entries
                    with self.subTest(status=status, entries=entries):
                        with self.assertRaises(TaskError) as refused:
                            self.admit(self.gate)
                        self.assertEqual(refused.exception.code, "decision_required")
                        with self.assertRaises(TaskError) as refused:
                            self.writer._check_decision(self.task, "assessment", "done", "", "dispatcher",
                                                        automatic_release=self.gate)
                        self.assertEqual(refused.exception.code, "decision_required")

    def test_real_automatic_park_intent_and_typed_entry_survive_interrupted_confirmation(self):
        for reviewed in (False, True):
            with self.subTest(reviewed=reviewed):
                root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                store = CountingStore(root)
                store.meta[1].update(sprint_ref="", review="required" if reviewed else "skipped")
                audit = MarkerAudit(root)
                with mock.patch("ummanu.board.sql_audit.SqlTaskAudit", return_value=audit):
                    writer = TaskWriter(store, data_dir=root)
                for index, event in enumerate(self.events[:2]):
                    request = f"marker-{index}"
                    audit.append(request, {**event, "ref": "demo-1", "event_id": request, "request_id": request})
                writer.move(role="dispatcher", actor="dispatcher", reference="demo-1", target="ci",
                            reason="candidate ready", request_id="ci")
                if reviewed:
                    writer.move(role="dispatcher", actor="dispatcher", reference="demo-1", target="review",
                                reason="gate green", request_id="review")
                task = writer.reader.show("demo-1")
                record = DispatcherRecord.from_json({"attempt_id": "held", "state": task["state"]})
                runtime = mock.Mock(writer=writer, audit=audit, reader=writer.reader, owner="dispatcher")
                snapshots = []

                def save(payload, records, *, snapshots=snapshots, record=record):
                    if snapshots:
                        raise OSError("confirmation interrupted")
                    snapshots.append(record.to_json())

                runtime.save_records.side_effect = save
                with self.assertRaisesRegex(OSError, "confirmation interrupted"):
                    assessment_park.begin_park(
                        runtime, task, record, {task["ref"]: record}, {}, "tick",
                        verdict_outcome="green" if reviewed else "missing", move_reason=AUTOMATIC_ASSESSMENT_REASON,
                    )
                before = audit.events(task["ref"])
                self.assertTrue(automatic_assessment_origin(before))
                recovered = DispatcherRecord.from_json(snapshots[0])
                self.assertTrue(recovered.worker_continuation.assessment_pending)
                runtime.save_records.side_effect = None
                assessment_park.complete_park(runtime, recovered, {task["ref"]: recovered}, {}, "next", ref=task["ref"])
                self.assertEqual(audit.events(task["ref"]), before)
                self.assertEqual(recovered.attempt_id, "held")
                writer.admit_release(role="dispatcher", actor="dispatcher", reference=task["ref"], decision="",
                                     automatic_release=self.gate)
                writer.move(role="dispatcher", actor="dispatcher", reference=task["ref"], target="done",
                            reason="automatic completion", automatic_release=self.gate, request_id="done")
                self.assertEqual(writer.reader.show(task["ref"])["state"], "done")

    def test_refused_terminal_authority_precedes_merge_and_teardown(self):
        runtime = mock.Mock()
        runtime.writer.admit_release.side_effect = TaskError("decision_required", "observer decision required", 3)
        record = DispatcherRecord.from_json({"state": "assessment"})
        record.gate_state = "green"
        runtime.host.mode = "noop"
        with (
            mock.patch.object(gate_lifecycle, "_validation_ci", return_value="none"),
            self.assertRaises(TaskError),
        ):
            release_lifecycle.release_effect(runtime, self.task, record, {"sample-1": record}, {}, "tick",
                                             step="assessment", move_reason="release")
        runtime.host.complete_green.assert_not_called()
        runtime.host.teardown.assert_not_called()

    def test_unreadable_sprint_is_not_no_observer(self):
        read = mock.Mock(side_effect=TaskError("not_found", "missing sprint", 3))
        with self.assertRaises(TaskError):
            observer_managed({"sprint": "sprint:1"}, read)


class OperationalConsumerTests(unittest.TestCase):
    def test_stage_admission_holds_the_capacity_lock_during_the_board_effect(self):
        host = object.__new__(SqlBoardHost)
        host.data_dir = "/unused"
        held = set()

        @contextlib.contextmanager
        def lock(_root, reference, **kwargs):
            held.add(reference)
            try:
                yield
            finally:
                held.remove(reference)

        def transition(*args, **kwargs):
            self.assertIn("capacity", held)
            self.assertIn("sample-1", held)
            return "moved"

        host._transition = transition
        with mock.patch("ummanu.board.sql_host.reference_lock", side_effect=lock):
            for stage in (CardState.CI, CardState.REVIEW):
                operation = TransitionRequest(EntityKind.CARD, "sample-1", stage, Actor("dispatcher", "d"), "stage")
                self.assertEqual(host.transition(operation), "moved")
        self.assertEqual(held, set())

    def test_restart_budget_candidates_retain_new_stages_in_both_event_shapes(self):
        for stage in ("ci", "review"):
            for event in (
                {"kind": "moved", "outcome": "success", "payload": {"from": stage, "to": "ready"}},
                {"kind": "card.returned", "record_type": "board.protocol_event",
                 "transition": {"source": stage, "target": "ready"}, "data": {}},
            ):
                event.update(ref="sample-1", request_id="restart")
                self.assertTrue(is_candidate(event))
                self.assertEqual(_budget_event_type(event), "preempt")


class _Crash(BaseException):
    """A dispatcher process dying mid-tick, after its last saved write."""


class PostReviewOutcomeTests(unittest.TestCase):
    """The review → gate → merge lifecycle ends unchanged, targeted_review, rework or unanswered at both seams."""

    REVIEWED, MERGED, REMERGED, BASE = "a" * 40, "c" * 40, "d" * 40, "b" * 40

    def setUp(self):
        self.task = {"ref": "sample-1", "type": "code", "project": "sample", "state": "review",
                     "review": "required", "sprint": "", "comments": []}
        self.record = DispatcherRecord(
            worker="worker", workspace="/candidate", handle="worker", head="worker", review_head="reviewer",
            attempt_id="held", state="reviewing", claimed_at=1, comment_baseline=0, review_baseline=0,
            report_generation=1, review_commit=self.REVIEWED, review_handle="reviewer-pane",
        )
        self.records = {self.task["ref"]: self.record}
        self.saved = self.record.to_json()
        self.head = self.REVIEWED
        self.gate_moves: list[str] = []
        self.base_only: set[tuple[str, str]] = set()
        self.receipt_on: str | None = None
        self.refusal: ReconcileRefusal | None = None
        self.mode, self.noop = "github", False
        self.comments: list[str] = []
        runtime = self.runtime = mock.Mock()
        runtime.owner = "dispatcher"
        runtime.host.mode = "real"
        runtime.host.head_commit.side_effect = lambda _record: self.head
        runtime.host.base_commit.return_value = self.BASE
        runtime.host.reconcile_reviewed_base_move.side_effect = self.reconcile
        runtime.host.gate_check.side_effect = self.gate
        runtime.host.complete_green.return_value = None
        runtime.host.teardown.return_value = None
        runtime.audit.events.return_value = []
        runtime.audit.committed_event.return_value = None
        runtime.audit.pending_event.return_value = None
        runtime.reader.show.side_effect = lambda _: copy.deepcopy(self.task)
        runtime.writer.comment.side_effect = self.comment
        self.comment_requests: set[str] = set()
        runtime.writer.move.side_effect = lambda **kwargs: self.task.update(state=kwargs["target"])
        runtime._end_review_pane_confirmed.side_effect = self.end_reviewer
        runtime.save_records.side_effect = lambda *_: setattr(self, "saved", self.record.to_json())
        self.terminal = self.enterContext(mock.patch.object(release_lifecycle.attempt_accounting, "terminal_effect"))
        self.rework = self.enterContext(mock.patch.object(
            gate_lifecycle, "_begin_red_transition", return_value={"action": "review-freeze-red-rework"}))
        for name in ("record_attempt_usage", "capture_outcome_source", "persist_outcome_round_context"):
            self.enterContext(mock.patch.object(review_verdict.attempt_accounting, name))
        self.enterContext(mock.patch.object(review_verdict.e2e_stage, "run_stage", return_value=None))
        self.enterContext(mock.patch.object(review_verdict, "parks_for_decision", return_value=True))
        for module in (gate_lifecycle, release_lifecycle):
            name = "_validation_ci" if module is gate_lifecycle else "validation_ci"
            self.enterContext(mock.patch.object(module, name, side_effect=lambda *_: self.mode))

    def comment(self, *, body, request_id, **_):
        if request_id in self.comment_requests:
            return
        self.comment_requests.add(request_id)
        self.comments.append(body)
        self.task["comments"].append({"marker": "dispatcher", "body": body})

    def end_reviewer(self, record, *_, initiator, **__):
        """The confirmed stop: it forgets the reviewer's pane and the commit that reviewer judged."""
        end_review_pane(self.runtime.host, record, initiator)

    def board_move(self, *, target, reason, request_id, **_):
        """The board's move: once per request id, with its reason posted as a comment of its own."""
        if request_id in self.comment_requests:
            return
        self.comment(body=reason, request_id=request_id)
        self.task["state"] = target

    def adopt_reviewer(self):
        """The round's reviewer comes up through a deferred handoff and a later tick adopts its launch."""
        self.record.state = "review_starting"
        self.record.launch_intent = {"role": "review", "action": "review-started", "head": "reviewer",
                                     "handle": "reviewer-pane", "at": 1.0}
        with mock.patch.object(launch, "launch_intent_liveness", return_value={"alive": True, "pid_known": True}):
            outcome = launch.resolve_launch_intent(self.runtime, self.task, self.records, {})
        self.assertEqual(outcome["action"], "review-launch-adopted")

    def post_verdict(self, kind):
        """The adopted reviewer posts its verdict and Validate reads it."""
        self.task["comments"].append({"marker": f"review:{kind}", "body": f"{kind} verdict"})
        return review_verdict.advance_review_verdict(self.runtime, self.task, self.record, self.records, {}, "tick")

    def targeted_comments(self):
        return [body for body in self.comments if body.startswith("targeted review")]

    def gate(self, task, record):
        """The gate's base refresh moves HEAD first; an executed gate attests the HEAD it ran on."""
        if self.gate_moves:
            self.head = self.gate_moves.pop(0)
        if self.noop:
            return GateResult("green", "noop gate")
        if self.mode == "none":
            return GateResult("green", "ci none: mechanical gate skipped")
        receipt = mint_gate_receipt(
            validated_sha=self.receipt_on or self.head, base_sha=self.BASE, gate_mode=self.mode,
            required_checks=[{"name": "test", "conclusion": "SUCCESS", "url": ""}], check_set_identity="fixture",
        )
        return GateResult("green", "CI green", attestation=receipt)

    def reconcile(self, task, record, reviewed, current):
        if self.refusal is not None:
            return self.refusal
        if (reviewed, current) not in self.base_only:
            return ReconcileRefusal("paths_changed:2", "2 of the 2 reviewed paths differ between the reviewed SHA and HEAD")
        return {"reviewed_sha": reviewed, "head_sha": current, "base_sha": self.BASE, "reviewed_paths": 2}

    def park(self):
        self.runtime.host.mode = "noop" if self.noop else "real"
        return review_verdict.park_green_verdict(
            self.runtime, self.task, self.record, self.records, {}, "tick")

    def release(self):
        self.runtime.host.mode = "noop" if self.noop else "real"
        if not self.record.worker_continuation.parked:
            self.record.worker_continuation.begin_retention(1.0)
            self.record.worker_continuation.begin_park("review", 0, "review:green", "green")
            self.record.worker_continuation.confirm_park()
        self.record.review_handle = ""
        self.task["state"] = "assessment"
        return release_lifecycle.release_parked(
            self.runtime, self.task, self.record, self.records, {}, "tick")

    def verdict(self, kind):
        """The open round's reviewer, launched on HEAD, posts its verdict; Validate reads it."""
        self.record.review_commit = self.head
        self.record.state = "reviewing"
        self.task["comments"].append({"marker": f"review:{kind}", "body": f"{kind} verdict"})
        return review_verdict.advance_review_verdict(self.runtime, self.task, self.record, self.records, {}, "tick")

    def assert_targeted(self, outcome, label, reviewed=REVIEWED):
        self.assertEqual(outcome["action"], "targeted-review-opened")
        self.assertEqual(outcome["outcome"], label)
        self.assertEqual(self.record.targeted_review, {"reviewed_sha": reviewed, "label": label})
        self.assertEqual(self.record.state, "ci")
        self.assertTrue(self.comments[-1].startswith(f"{label}. "), self.comments[-1])
        self.assertEqual(self.record.review_baseline, len(self.task["comments"]))
        self.assertEqual(self.task["state"], "review")
        self.assertEqual(self.saved, self.record.to_json())
        self.rework.assert_not_called()
        self.terminal.assert_not_called()
        self.runtime.host.complete_green.assert_not_called()

    def assert_rework_at_validate(self, outcome, head, cause):
        self.assertEqual(outcome["action"], "review-freeze-red-rework")
        self.assertEqual(self.rework.call_args.kwargs["phase"], "review-freeze")
        reason = self.rework.call_args.kwargs["move_reason"]
        for fact in ("post-review outcome `rework`", f"reviewed SHA `{self.REVIEWED}`", f"HEAD `{head}`",
                     f"base SHA `{self.BASE}`", cause, "fresh review"):
            self.assertIn(fact, reason)
        self.runtime.writer.move.assert_not_called()

    def assert_rework_at_release(self, outcome, head, cause):
        self.assertEqual(outcome["status"], "blocked")
        terminal = self.terminal.call_args.kwargs
        self.assertEqual(terminal["target"], "blocked")
        self.assertEqual(terminal["blocked_reason"], "implementation")
        for fact in ("post-review outcome `rework`", f"reviewed SHA `{self.REVIEWED}`", f"HEAD `{head}`",
                     f"base SHA `{self.BASE}`", cause):
            self.assertIn(fact, terminal["reason"])
        self.runtime.host.complete_green.assert_not_called()

    def test_each_reconciliation_answer_maps_to_one_post_review_outcome_at_both_seams(self):
        cases = (
            (None, "targeted review"),
            (ReconcileRefusal("paths_changed:2", "2 of the 2 reviewed paths differ"), "targeted review: paths_changed:2"),
            (ReconcileRefusal(f"merge_not_clean:{self.MERGED}", "not the automatic merge"),
             f"targeted review: merge_not_clean:{self.MERGED}"),
            (ReconcileRefusal("foreign_commits:1", "1 non-merge commit"), ""),
            (ReconcileRefusal("not_ancestor", "HEAD does not descend"), ""),
        )
        for refusal, label in cases:
            for seam in ("validate", "release"):
                with self.subTest(refusal=refusal, seam=seam):
                    self.setUp()
                    self.gate_moves = [self.MERGED]
                    self.refusal = refusal
                    self.base_only = {(self.REVIEWED, self.MERGED)}
                    outcome = self.park() if seam == "validate" else self.release()
                    if label:
                        self.assert_targeted(outcome, label)
                    elif seam == "validate":
                        self.assert_rework_at_validate(outcome, self.MERGED, f"reconciliation refused `{refusal.code}`")
                    else:
                        self.assert_rework_at_release(outcome, self.MERGED, f"reconciliation refused `{refusal.code}`")

    def test_a_targeted_round_at_validate_launches_a_reviewer_and_no_worker_and_its_green_parks(self):
        self.record.worker_continuation.begin_retention(1.0)
        self.record.worker_continuation.confirm_validation_move()
        self.gate_moves = [self.MERGED]
        self.refusal = ReconcileRefusal("paths_changed:2", "2 of the 2 reviewed paths differ")
        self.task["comments"].append({"marker": "review:green", "body": "green verdict"})
        with mock.patch.object(runtime_module, "_start_review", return_value={"action": "review-started"}) as launch:
            opened = runtime_module.DispatcherRuntime._advance_review(
                self.runtime, self.task, self.records, {}, "tick")
            self.assert_targeted(opened, "targeted review: paths_changed:2")
            self.assertEqual(self.runtime._end_review_pane_confirmed.call_args.kwargs["initiator"],
                             STOPPED_BY_REVIEW_VERDICT)
            launch.assert_not_called()
            self.assertEqual(runtime_module.DispatcherRuntime._advance_review(
                self.runtime, self.task, self.records, {}, "tick")["action"], "review-started")
        launch.assert_called_once()
        self.assertEqual(self.record.targeted_review["label"], "targeted review: paths_changed:2")
        self.assertTrue(self.record.worker_continuation.retained)
        self.runtime.host.start_worker.assert_not_called()
        self.rework.assert_not_called()

        self.assertEqual(self.verdict("green")["to"], "assessment")
        self.assertEqual(self.record.review_commit, self.MERGED)
        self.assertEqual(self.record.targeted_review, {})
        self.rework.assert_not_called()

    def test_a_red_targeted_verdict_goes_to_rework_as_any_red(self):
        self.gate_moves = [self.MERGED]
        self.base_only = {(self.REVIEWED, self.MERGED)}
        self.assert_targeted(self.park(), "targeted review")
        with (
            mock.patch.object(review_verdict, "parks_for_decision", return_value=False),
            mock.patch.object(review_verdict, "_begin_red_transition", return_value={"action": "rework"}) as red,
        ):
            self.assertEqual(self.verdict("red")["action"], "rework")
        self.assertEqual(red.call_args.kwargs["move_reason"], "review:red")
        self.assertEqual(self.record.rejected_sha, self.MERGED)
        self.assertEqual(self.record.targeted_review, {})

    def test_a_targeted_outcome_at_the_release_returns_the_park_to_review_and_a_green_parks_again(self):
        self.gate_moves = [self.MERGED]
        self.refusal = ReconcileRefusal(f"merge_not_clean:{self.MERGED}", "not the automatic merge")
        label = f"targeted review: merge_not_clean:{self.MERGED}"
        self.assert_targeted(self.release(), label)
        self.runtime.writer.move.assert_called_once()
        self.assertEqual(self.runtime.writer.move.call_args.kwargs["target"], "review")
        self.assertFalse(self.record.worker_continuation.parked)
        self.assertTrue(self.record.worker_continuation.retained)
        self.runtime.writer.admit_release.assert_not_called()

        self.refusal = None
        self.assertEqual(self.verdict("green")["to"], "assessment")
        self.assertEqual(self.task["state"], "assessment")
        self.assertTrue(self.record.worker_continuation.parked)
        self.assertEqual(self.record.review_commit, self.MERGED)
        self.runtime.host.complete_green.assert_not_called()

    def test_a_restart_inside_the_release_opening_finishes_the_move_to_review(self):
        self.gate_moves = [self.MERGED]
        self.base_only = {(self.REVIEWED, self.MERGED)}
        self.runtime.writer.move.side_effect = _Crash
        with self.assertRaises(_Crash):
            self.release()
        self.assertEqual(self.task["state"], "assessment")
        self.record = DispatcherRecord.from_json(copy.deepcopy(self.saved))
        self.records = {self.task["ref"]: self.record}
        self.runtime.writer.move.side_effect = lambda **kwargs: self.task.update(state=kwargs["target"])
        self.runtime.host.gate_check.reset_mock()
        outcome = assessment_decision.advance_assessment(self.runtime, self.task, self.records, {}, "tick")
        self.assert_targeted(outcome, "targeted review")
        self.runtime.host.gate_check.assert_not_called()
        self.assertEqual(len([body for body in self.comments if body.startswith("targeted review. ")]), 1)

    def test_a_base_move_after_a_targeted_green_is_judged_from_that_green(self):
        self.gate_moves = [self.MERGED]
        self.base_only = {(self.REVIEWED, self.MERGED), (self.MERGED, self.REMERGED)}
        self.assert_targeted(self.park(), "targeted review")
        self.gate_moves = [self.REMERGED]
        outcome = self.verdict("green")
        self.assertEqual(outcome["action"], "targeted-review-opened")
        self.assertEqual(self.record.targeted_review, {"reviewed_sha": self.MERGED, "label": "targeted review"})
        self.assertEqual({call.args[2] for call in self.runtime.host.reconcile_reviewed_base_move.call_args_list},
                         {self.REVIEWED, self.MERGED})

    def test_a_green_targeted_verdict_at_the_release_parks_on_its_head_and_the_next_accept_merges(self):
        self.gate_moves = [self.MERGED]
        self.base_only = {(self.REVIEWED, self.MERGED)}
        self.assert_targeted(self.release(), "targeted review")
        self.adopt_reviewer()

        self.assertEqual(self.post_verdict("green")["to"], "assessment")
        self.assertTrue(self.record.worker_continuation.parked)
        self.assertEqual(self.record.targeted_review, {})
        self.assertEqual(len(self.targeted_comments()), 1)

        with mock.patch.object(gate_lifecycle, "accept_green_gate", wraps=gate_lifecycle.accept_green_gate) as accept:
            self.assertEqual(self.release()["to"], "done")
        outcome = accept.call_args.kwargs["review_outcome"]
        self.assertEqual((outcome.kind, outcome.reviewed_sha, outcome.head_sha), ("unchanged", self.MERGED, self.MERGED))
        self.runtime.host.complete_green.assert_called_once()
        self.assertEqual(len(self.targeted_comments()), 1)

    def test_a_green_targeted_verdict_at_validate_parks_on_its_head(self):
        self.gate_moves = [self.MERGED]
        self.base_only = {(self.REVIEWED, self.MERGED)}
        self.task["comments"].append({"marker": "review:green", "body": "green verdict"})
        self.assert_targeted(
            review_verdict.advance_review_verdict(self.runtime, self.task, self.record, self.records, {}, "tick"),
            "targeted review",
        )
        self.adopt_reviewer()

        self.assertEqual(self.post_verdict("green")["to"], "assessment")
        self.assertEqual(self.task["state"], "assessment")
        self.assertEqual(self.record.targeted_review, {})
        self.assertEqual(self.record.review_commit, self.MERGED)
        self.assertEqual(len(self.targeted_comments()), 1)
        self.runtime.host.complete_green.assert_not_called()

    def test_replayed_openings_post_one_round_comment_and_move_once(self):
        self.gate_moves = [self.MERGED]
        self.base_only = {(self.REVIEWED, self.MERGED)}
        self.runtime.writer.move.side_effect = _Crash
        with self.assertRaises(_Crash):
            self.release()
        self.record = DispatcherRecord.from_json(copy.deepcopy(self.saved))
        self.records = {self.task["ref"]: self.record}
        self.runtime.writer.move.side_effect = self.board_move
        for _ in range(2):
            outcome = assessment_decision.advance_assessment(self.runtime, self.task, self.records, {}, "tick")
            self.assertEqual(outcome["action"], "targeted-review-opened")
        self.assertEqual(self.task["state"], "review")
        self.assertEqual(self.targeted_comments(), [self.comments[0]])
        self.assertTrue(self.comments[0].startswith(f"targeted review. Base history was merged into the branch "
                                                    f"after the green review of `{self.REVIEWED[:12]}`"))
        moves = {call.kwargs["request_id"] for call in self.runtime.writer.move.call_args_list}
        self.assertEqual(len(moves), 1)
        self.assertEqual(len(self.comments), 2)

    def test_an_open_round_without_an_exact_reviewed_sha_launches_a_full_review_of_head(self):
        self.head = self.MERGED
        receipt = mint_gate_receipt(
            validated_sha=self.MERGED, base_sha=self.BASE, gate_mode=self.mode,
            required_checks=[{"name": "test", "conclusion": "SUCCESS", "url": ""}], check_set_identity="fixture",
        )
        self.task["comments"] = [{"marker": "dispatcher", "body": f"comment {n}"} for n in range(24)]
        self.record = DispatcherRecord.from_json({
            **self.record.to_json(), "state": "review_starting", "review_commit": "", "review_handle": "",
            "review_baseline": 24, "gate_state": "green", "gate_attestation": receipt,
            "targeted_review": {"label": "targeted review", "reviewed_sha": ""},
        })
        self.records = {self.task["ref"]: self.record}
        launched_rounds = []

        def start_review(task, record):
            launched_rounds.append(dict(record.targeted_review))
            return ReviewLaunch(handle="reviewer-pane", commit=self.head)

        host = self.runtime.host
        host.review_status.return_value = {"live": False}
        host.start_review.side_effect = start_review
        host.preflight_codex_run = host.local_run_snapshot_for_round = host._prompt_document_path = None
        self.runtime.head_readiness.return_value.launch_allowed = True
        with mock.patch.object(runtime_module, "rejected_candidate", return_value=None):
            runtime_module.DispatcherRuntime._advance_review(self.runtime, self.task, self.records, {}, "tick")
        self.assertEqual(launched_rounds, [{}])
        self.assertEqual(self.record.state, "reviewing")
        self.assertEqual(self.record.review_commit, self.MERGED)

        self.assertEqual(self.post_verdict("green")["to"], "assessment")
        self.assertTrue(self.record.worker_continuation.parked)
        self.assertEqual(self.targeted_comments(), [])
        self.assertEqual(self.release()["to"], "done")

    def test_ci_none_and_noop_with_a_moved_head_are_invalid_attestation_and_rework(self):
        for mode, noop in (("none", False), ("local", True)):
            policy = "noop" if noop else "ci none"
            cause = f"InvalidAttestation: a {policy} gate admits only the reviewed SHA"
            for seam in ("validate", "release"):
                with self.subTest(mode=mode, noop=noop, seam=seam):
                    self.setUp()
                    self.mode, self.noop = mode, noop
                    self.head = self.MERGED
                    self.base_only = {(self.REVIEWED, self.MERGED)}
                    if seam == "validate":
                        self.assert_rework_at_validate(self.park(), self.MERGED, cause)
                    else:
                        self.assert_rework_at_release(self.release(), self.MERGED, cause)
                    self.runtime.host.reconcile_reviewed_base_move.assert_not_called()

    def test_ci_none_at_the_reviewed_sha_stays_receiptless_and_releases(self):
        self.mode = "none"
        self.assertEqual(self.park()["to"], "assessment")
        self.assertEqual(self.release()["to"], "done")
        self.runtime.host.complete_green.assert_called_once()

    def test_a_git_step_without_an_answer_keeps_the_card_and_its_verdict_at_both_seams(self):
        unanswered = ReconcileRefusal("git_error:review reconciliation path contents", "exit 128: fatal: bad object")
        for seam in ("validate", "release"):
            with self.subTest(seam=seam):
                self.setUp()
                self.gate_moves = [self.MERGED]
                self.refusal = unanswered
                if seam == "release":
                    self.record.worker_continuation.begin_park("review", 0, "review:green", "green")
                    self.record.worker_continuation.confirm_park()
                before = self.record.to_json()
                outcome = self.park() if seam == "validate" else self.release()
                self.assertEqual(outcome["status"], "degraded")
                self.assertEqual(outcome["action"], "review-reconciliation-retry")
                self.assertIn("`git_error:review reconciliation path contents`", outcome["reason"])
                if seam == "release":
                    before["review_handle"] = ""
                self.assertEqual(self.record.to_json(), before)
                self.rework.assert_not_called()
                self.terminal.assert_not_called()
                self.runtime.writer.move.assert_not_called()
                self.runtime.host.complete_green.assert_not_called()
                self.refusal = None
                self.base_only = {(self.REVIEWED, self.MERGED)}
                self.assert_targeted(self.park() if seam == "validate" else self.release(), "targeted review")

    def test_a_head_move_after_release_admission_blocks_the_merge(self):
        self.runtime.writer.admit_release.side_effect = lambda **_: setattr(self, "head", self.REMERGED)
        self.assert_rework_at_release(
            self.release(), self.REMERGED, "InvalidAttestation: no valid github exact-SHA receipt for HEAD")
