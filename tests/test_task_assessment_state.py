"""The assessment state: verdicts, decisions and moves of a card under review."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from tests.fakes.tasks import writer_seed
from tests.observer_identity import as_observer, bind_observer, unbound_observer
from tests.sql_backend_fixtures import CardStoreCase
from tests.task_fixtures import SPRINT, FakeSprintReader
from ummanu import tasks
from ummanu.board.card_transitions import CARD_TRANSITIONS
from ummanu.board.models import Actor, CardState, EntityKind, Event
from ummanu.board.transitions import transition_for
from ummanu.cli import main
from ummanu.sprints import refresh_active_sprint_projects
from ummanu.tasks import (
    _STATE_BY_COLUMN,
    ArtifactOwnershipTaskError,
    TaskError,
    TaskReader,
    TaskWriter,
    is_significant_observer_event,
    recorded_card_transition,
    standing_decision,
)

CARD_STATES = (
    "issues", "ready", "in_progress", "validate", "ci", "review", "assessment", "post_merge_ci", "blocked", "done"
)


def _move_target_option_strings() -> list[str]:
    """Every flag `task move` accepts for the destination state."""
    from ummanu.task_commands import add_task_subcommands

    parser = argparse.ArgumentParser()
    add_task_subcommands(parser.add_subparsers(dest="command"))
    task = parser._subparsers._group_actions[0].choices["task"]  # type: ignore[union-attr]
    move = task._subparsers._group_actions[0].choices["move"]  # type: ignore[union-attr]
    return [option for action in move._actions if action.dest == "to" for option in action.option_strings]


def _task_state_choices() -> dict[tuple[str, str], tuple[str, ...]]:
    """{(task subcommand, argument dest): its choices} for every state-valued task argument."""
    from ummanu.task_commands import add_task_subcommands

    parser = argparse.ArgumentParser()
    add_task_subcommands(parser.add_subparsers(dest="command"))
    task = parser._subparsers._group_actions[0].choices["task"]  # type: ignore[union-attr]
    found: dict[tuple[str, str], tuple[str, ...]] = {}
    for name, sub in task._subparsers._group_actions[0].choices.items():  # type: ignore[union-attr]
        for action in sub._actions:
            if action.dest in {"state", "to"} and action.choices:
                found[(name, action.dest)] = tuple(action.choices)
    return found


class AssessmentStateTests(CardStoreCase):
    """secretary-1025/1031: the durable wait between a reviewer verdict and the observer's decision.

    These pin the model: who may move a card in and out of the column, that the column
    round-trips through the state map, and that a card only leaves it on a decision somebody
    recorded.
    """

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.client = self.card_store(writer_seed(), instance_dir=self.tmpdir.name)
        self.writer = TaskWriter(self.client, data_dir=self.tmpdir.name)

    def reserve_project(
        self,
        *,
        card_sprint: str = SPRINT,
        project: str = "ummanu",
        data_dir: str = "",
    ) -> None:
        """Put the card in an open sprint that reserves its project.

        That reservation is what entitles an observer to decide about the card, so the tests of
        the decision path set it up as the board would have it: the guard index and the live
        sprint row both naming the sprint the card is linked to.

        The caller is bound to the card's own sprint, which is the head that would be deciding
        here. A test about a caller from elsewhere binds its own.
        """
        bind_observer(self, card_sprint)
        self.client.save_metadata(12, sprint_ref=card_sprint)
        reader = FakeSprintReader({"ref": SPRINT, "status": "open", "reservations": [project]})
        patcher = mock.patch("ummanu.sprints.SprintReader", return_value=reader)
        patcher.start()
        self.addCleanup(patcher.stop)
        refresh_active_sprint_projects(data_dir or self.tmpdir.name, reader)

    def test_column_order_and_state_map(self) -> None:
        self.assertEqual(_STATE_BY_COLUMN["Assessment"], "assessment")
        self.assertEqual(
            list(_STATE_BY_COLUMN),
            [
                "Issues", "Ready", "In progress", "Validate", "CI", "Review", "Assessment", "Post-merge CI",
                "Blocked", "Done",
            ],
        )

    def test_ci_review_and_validate_round_trip_with_metadata_and_transition_history(self) -> None:
        for stages in (("ci", "review", "assessment"), ("ci", "assessment"), ("validate", "assessment")):
            with self.subTest(stages=stages):
                self.client.move(12, "in_progress")
                self.client.save_metadata(12, claim="worker", round_id="round-fixture")
                reader = TaskReader(self.client)
                before = reader.show("ummanu-468")
                source = "in_progress"
                for index, target in enumerate(stages):
                    request = f"chain-{'-'.join(stages)}-{index}"
                    moved = self.writer.move(
                        role="dispatcher", actor="d", reference="ummanu-468", target=target,
                        reason="stage completed", request_id=request,
                    )
                    shown = reader.show("ummanu-468")
                    self.assertEqual(shown["state"], target)
                    self.assertEqual(shown["id"], before["id"])
                    self.assertEqual(shown["claim"], before["claim"])
                    self.assertEqual(shown["extensions"], before["extensions"])
                    self.assertEqual(shown["workspace"], before["workspace"])
                    self.assertEqual(
                        [card["ref"] for card in reader.list(states={target}, project="ummanu")],
                        ["ummanu-468"],
                    )
                    self.assertEqual(moved["task"]["state"], target)
                    self.assertEqual(recorded_card_transition(self.writer.audit.event(request)), (source, target))
                    self.assertEqual(shown["comments"][:len(before["comments"])], before["comments"])
                    source = target

    def test_a_stored_post_merge_ci_card_reads_back_whole_through_show_list_and_filter(self) -> None:
        self.client.move(12, "in_progress")
        self.client.save_metadata(12, claim="worker", round_id="round-fixture")
        self.writer.move(
            role="dispatcher", actor="d", reference="ummanu-468", target="blocked",
            reason="history before the wait", request_id="history-before-wait",
        )
        self.client.save_metadata(12, sprint_ref=SPRINT, dod_item="d2")
        self.client.move(12, "post_merge_ci")
        reader = TaskReader(self.client)
        before = reader.show("ummanu-468")

        self.assertEqual(before["state"], "post_merge_ci")
        self.assertEqual((before["ref"], before["sprint"], before["dod_item"]), ("ummanu-468", SPRINT, "d2"))
        self.assertEqual(before["claim"]["worker"], "worker")
        self.assertEqual(
            recorded_card_transition(self.writer.audit.event("history-before-wait")), ("in_progress", "blocked")
        )
        self.assertEqual(
            [card["ref"] for card in reader.list(states={"post_merge_ci"}, project="ummanu", sprint=SPRINT)],
            ["ummanu-468"],
        )
        self.assertNotIn("ummanu-468", [card["ref"] for card in reader.list(states={"assessment", "done"})])
        self.assertEqual(reader.show("ummanu-468"), before)

    def test_ci_review_recovery_uses_writer_cleanup_and_audit(self) -> None:
        for source in ("ci", "review"):
            for target in ("in_progress", "ready", "blocked"):
                with self.subTest(source=source, target=target):
                    self.client.move(12, source)
                    self.client.save_metadata(12, claim="worker", resolved_review_head="reviewer" if source == "review" else "")
                    request = f"recover-{source}-{target}"
                    moved = self.writer.move(
                        role="dispatcher", actor="d", reference="ummanu-468", target=target,
                        reason="recover round", request_id=request,
                    )
                    self.assertEqual(moved["task"]["state"], target)
                    self.assertEqual(moved["task"]["claim"]["worker"], None if target == "ready" else "worker")
                    self.assertEqual(recorded_card_transition(self.writer.audit.event(request)), (source, target))
                    self.assertIsNone(moved["task"]["routing"]["resolved_review_head"])

    def test_dispatcher_transitions_are_exact(self) -> None:
        """Pinned exactly: a later card must widen this table deliberately, not by accident."""
        self.assertEqual(
            CARD_TRANSITIONS["dispatcher"],
            {
                (CardState.READY, CardState.IN_PROGRESS),
                # secretary-1790, widened deliberately: a wait card's target_reached, and a Ready
                # card a wait card holds, Blocked by the wait's other outcome. `TaskWriter.move`
                # admits the two edges for those cards only.
                (CardState.IN_PROGRESS, CardState.DONE),
                (CardState.READY, CardState.BLOCKED),
                (CardState.IN_PROGRESS, CardState.VALIDATE),
                (CardState.IN_PROGRESS, CardState.CI),
                (CardState.CI, CardState.REVIEW),
                (CardState.CI, CardState.ASSESSMENT),
                (CardState.REVIEW, CardState.ASSESSMENT),
                (CardState.CI, CardState.IN_PROGRESS),
                (CardState.REVIEW, CardState.IN_PROGRESS),
                (CardState.CI, CardState.READY),
                (CardState.REVIEW, CardState.READY),
                (CardState.CI, CardState.BLOCKED),
                (CardState.REVIEW, CardState.BLOCKED),
                (CardState.IN_PROGRESS, CardState.BLOCKED),
                (CardState.IN_PROGRESS, CardState.READY),
                # A worker's partial report parks the card for a decision.
                (CardState.IN_PROGRESS, CardState.ASSESSMENT),
                (CardState.VALIDATE, CardState.IN_PROGRESS),
                (CardState.VALIDATE, CardState.BLOCKED),
                (CardState.VALIDATE, CardState.DONE),
                (CardState.VALIDATE, CardState.CI),
                (CardState.VALIDATE, CardState.REVIEW),
                (CardState.VALIDATE, CardState.ASSESSMENT),
                (CardState.ASSESSMENT, CardState.IN_PROGRESS),
                # A targeted review round after a base-only move, with no decision performed.
                (CardState.ASSESSMENT, CardState.REVIEW),
                (CardState.ASSESSMENT, CardState.DONE),
                (CardState.ASSESSMENT, CardState.POST_MERGE_CI),
                (CardState.POST_MERGE_CI, CardState.DONE),
                (CardState.DONE, CardState.POST_MERGE_CI),
                (CardState.ASSESSMENT, CardState.BLOCKED),
            },
        )

    def test_worker_and_reviewer_stay_out_of_assessment(self) -> None:
        self.assertEqual(CARD_TRANSITIONS["worker"], frozenset())
        self.assertEqual(CARD_TRANSITIONS["reviewer"], frozenset())
        self.assertIn((CardState.ASSESSMENT, CardState.READY), CARD_TRANSITIONS["po"])
        self.assertEqual(
            {edge for edge in CARD_TRANSITIONS["steward"] if CardState.ASSESSMENT in edge},
            {(CardState.ASSESSMENT, CardState.BLOCKED)},
        )

    def test_the_observer_takes_no_exit_out_of_assessment(self) -> None:
        """The observer decides; the dispatcher performs. A board move by the observer would be a
        release with nothing merged, so the authority matrix has no exit for it at all."""
        self.assertEqual(
            {edge for edge in CARD_TRANSITIONS["observer"] if edge[0] is CardState.ASSESSMENT}, set()
        )

    def test_writer_admits_the_dispatcher_stages_to_the_dispatcher_only(self) -> None:
        """Every role over every edge through the public writer: only the dispatcher moves a card
        into In progress, Validate or Assessment, and every other edge keeps its holders."""
        dispatcher = {
            ("ready", "in_progress"),
            ("in_progress", "validate"),
            ("in_progress", "ci"),
            ("ci", "review"),
            ("ci", "assessment"),
            ("review", "assessment"),
            ("ci", "in_progress"),
            ("review", "in_progress"),
            ("ci", "ready"),
            ("review", "ready"),
            ("ci", "blocked"),
            ("review", "blocked"),
            ("validate", "ci"),
            ("validate", "review"),
            ("in_progress", "blocked"),
            ("in_progress", "ready"),
            ("in_progress", "assessment"),
            ("validate", "in_progress"),
            ("validate", "blocked"),
            ("validate", "done"),
            ("validate", "assessment"),
            ("assessment", "in_progress"),
            ("assessment", "review"),
            ("assessment", "done"),
            ("assessment", "blocked"),
        }
        steward = {
            ("blocked", "ready"),
            ("blocked", "done"),
            ("in_progress", "done"),
            ("ready", "blocked"),
            ("in_progress", "blocked"),
            ("validate", "blocked"),
            ("ci", "blocked"),
            ("review", "blocked"),
            ("assessment", "blocked"),
        }

        def authorized(role: str, source: str, target: str) -> bool:
            if source == target or "post_merge_ci" in {source, target}:
                return False
            if role in {"po", "observer"} and target in {"in_progress", "validate", "ci", "review", "assessment"}:
                return False
            if role == "po":
                return source not in {"ci", "review"} or target in {"ready", "blocked"}
            if role == "observer":
                return source != "assessment" and (source not in {"ci", "review"} or target in {"ready", "blocked"})
            if role == "dispatcher":
                return (source, target) in dispatcher
            if role == "steward":
                return (source, target) in steward
            return False

        with as_observer(SPRINT), mock.patch.object(self.writer, "_sprint_holds_project", return_value=True):
            for role in ("po", "dispatcher", "observer", "steward", "worker", "reviewer", "retro"):
                for source in CARD_STATES:
                    for target in CARD_STATES:
                        self.client.move(12, source)
                        try:
                            self.writer.move(
                                role=role,
                                actor=role,
                                reference="ummanu-468",
                                target=target,
                                reason="authorization contract",
                                request_id=f"transition-contract-{role}-{source}-{target}",
                            )
                        except TaskError as exc:
                            admitted = exc.code != "transition_forbidden"
                        else:
                            admitted = True
                        self.assertEqual(admitted, authorized(role, source, target), (role, source, target))

    def _park(self, request_id: str = "into-assessment") -> None:
        self.client.move(12, "validate")
        entered = self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="assessment",
            reason="",
            request_id=request_id,
        )
        self.assertEqual(entered["task"]["state"], "assessment")
        self.assertEqual(self.client.state(12), "assessment")

    def _decide(self, kind: str, request_id: str = "") -> dict:
        if not self.client.metadata(12).get("sprint_ref"):
            self.reserve_project()
        return self.writer.decide(
            role="observer",
            actor="observer",
            reference="ummanu-468",
            kind=kind,
            body="the round converged",
            request_id=request_id or f"decision-{kind}",
        )

    def test_dispatcher_moves_a_card_into_and_out_of_assessment(self) -> None:
        self._park()
        self._decide("rework")

        left = self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="in_progress",
            reason="",
            decision="rework",
            request_id="out-of-assessment",
        )
        self.assertEqual(left["task"]["state"], "in_progress")
        self.assertEqual(self.client.state(12), "in_progress")

    def test_a_release_with_no_recorded_decision_is_refused(self) -> None:
        """The seam's whole point: nothing acts on a parked card that nobody decided about."""
        self._park()

        with self.assertRaisesRegex(TaskError, "recorded decision") as raised:
            self.writer.move(
                role="dispatcher",
                actor="d",
                reference="ummanu-468",
                target="done",
                reason="",
                request_id="undecided-release",
            )

        self.assertEqual(raised.exception.code, "decision_required")
        self.assertEqual(self.client.state(12), "assessment")
        # The decision rule runs before the typed canon is touched at all: a refused release
        # leaves neither a staged event to recover nor a request id somebody has to release.
        self.assertIsNone(self.writer.audit.event("undecided-release"))
        self.assertEqual(self.writer.audit.status()["pending"], 0)

    def test_a_move_naming_a_decision_nobody_recorded_is_refused(self) -> None:
        """Carrying the word is not deciding: the audit is what the refusal reads."""
        self._park()

        with self.assertRaisesRegex(TaskError, "no accept decision is recorded"):
            self.writer.move(
                role="dispatcher",
                actor="d",
                reference="ummanu-468",
                target="done",
                reason="",
                decision="accept",
                request_id="claimed-release",
            )

        self.assertEqual(self.client.state(12), "assessment")

    def test_a_decision_from_an_earlier_parking_does_not_release_a_later_one(self) -> None:
        """A decision is about the round it was written for, not about every later round."""
        self._park()
        self._decide("accept")
        self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="done",
            reason="",
            decision="accept",
            request_id="first-release",
        )
        self._park(request_id="parked-again")

        with self.assertRaisesRegex(TaskError, "no accept decision is recorded"):
            self.writer.move(
                role="dispatcher",
                actor="d",
                reference="ummanu-468",
                target="done",
                reason="",
                decision="accept",
                request_id="replayed-release",
            )

    def test_exact_decision_replay_survives_dispatcher_leaving_assessment(self) -> None:
        self._park()
        first = self._decide("accept", request_id="replay-after-release")
        self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="done",
            reason="",
            decision="accept",
            request_id="apply-release",
        )

        replay = self._decide("accept", request_id="replay-after-release")

        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["event_id"], first["event_id"])
        self.assertEqual(replay["task"]["state"], "done")
        self.assertEqual(
            len(
                [
                    comment
                    for comment in self.client.comments(12)
                    if comment["comment"] == "[decision:accept]\nthe round converged"
                ]
            ),
            1,
        )

    def test_a_merged_release_wakes_on_its_post_merge_result_not_on_the_merge(self) -> None:
        """A merge enters headless CI waiting; only its result wakes the observer."""
        self._park()
        self._decide("accept")
        marker = {"base": "main", "merge_sha": "a" * 40, "path": "github-pr"}
        first = self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="post_merge_ci",
            reason="Observer decision: accept.",
            decision="accept",
            request_id="merged-release",
            release_merge=marker,
        )
        replay = self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="post_merge_ci",
            reason="Observer decision: accept.",
            decision="accept",
            request_id="merged-release",
            release_merge=marker,
        )
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["event_id"], first["event_id"])
        fact = {
            "result": "red",
            "card": "ummanu-468",
            "base": "main",
            "merge_sha": "a" * 40,
            "runs": [{"id": "9", "url": "https://github.com/o/r/actions/runs/9"}],
            "failed_checks": ["unit"],
            "classification": "product",
            "waited_seconds": 60,
        }
        for _ in range(2):
            self.writer.post_merge_ci(
                actor="d",
                reference="ummanu-468",
                body="Post-merge CI RED for ummanu-468",
                fact=fact,
                request_id="post-merge-ci-card",
            )
        events = self.writer.audit.events("ummanu-468")
        [pending] = [event for event in events if (recorded_card_transition(event) or ("", ""))[1] == "post_merge_ci"]
        self.assertEqual(pending["data"]["release_merge"], marker)
        woken = [
            event
            for event in events
            if is_significant_observer_event(event, linked_refs={"ummanu-468"}, sprint_ref=SPRINT)
        ]
        self.assertEqual([event["payload"]["post_merge_ci"] for event in woken[-1:]], [fact])
        self.assertNotIn(pending, woken)
        self.assertEqual(self.writer.reader.show("ummanu-468")["state"], "post_merge_ci")
        self.assertEqual(
            len([c for c in self.client.comments(12) if "Post-merge CI RED" in c["comment"]]), 1
        )
        with self.assertRaisesRegex(TaskError, "release merge marker"):
            self.writer.move(
                role="po",
                actor="po",
                reference="ummanu-468",
                target="blocked",
                reason="not a release",
                request_id="po-with-marker",
                release_merge=marker,
            )

    def test_exact_green_finalization_is_replayable_and_has_no_second_decision(self) -> None:
        self._park()
        self._decide("accept")
        marker = {"base": "main", "merge_sha": "a" * 40, "path": "github-pr"}
        self.writer.move(role="dispatcher", actor="d", reference="ummanu-468", target="post_merge_ci",
                         reason="release merged", decision="accept", release_merge=marker, request_id="release")
        arguments = {"actor": "d", "reference": "ummanu-468", "merge": marker, "result_request_id": "green",
                     "request_id": "finish", "complete": True}
        with self.assertRaises(TaskError):
            self.writer.settle_post_merge_ci(**arguments)
        self.writer.post_merge_ci(actor="d", reference="ummanu-468", body="merge CI green", request_id="green",
                                  fact={"result": "green", "card": "ummanu-468", "base": "main", "merge_sha": "a" * 40})
        first = self.writer.settle_post_merge_ci(**arguments)
        replay = self.writer.settle_post_merge_ci(**arguments)
        self.assertEqual((first["task"]["state"], replay["event_id"], replay["replayed"]),
                         ("done", first["event_id"], True))
        self.assertIsNone(first["task"]["claim"]["worker"])
        self.assertEqual(recorded_card_transition(self.writer.audit.event("finish")), ("post_merge_ci", "done"))

    def test_a_stale_round_record_is_one_dispatcher_comment_whose_fact_wakes_the_observer(self) -> None:
        fact = {
            "card": "ummanu-468",
            "rule": "quiet",
            "generation": 1,
            "elapsed_seconds": 1800,
            "estimate_minutes": 60,
            "commits": 1,
            "files_changed": 2,
            "lines_added": 10,
            "lines_removed": 3,
            "last_change_at": "2026-01-01T00:00:00Z",
            "workspace_unknown": "",
        }
        for _ in range(2):
            self.writer.stale_round(
                actor="d",
                reference="ummanu-468",
                body="Stale round: rule quiet",
                fact=fact,
                request_id="stale-round-ummanu-468-1",
            )
        woken = [
            event
            for event in self.writer.audit.events("ummanu-468")
            if is_significant_observer_event(event, linked_refs={"ummanu-468"}, sprint_ref=SPRINT)
        ]
        self.assertEqual([event["payload"]["stale_round"] for event in woken if event["kind"] == "commented"], [fact])
        self.assertEqual(
            [c["comment"] for c in self.client.comments(12) if "Stale round:" in c["comment"]],
            ["[dispatcher]\nStale round: rule quiet"],
        )

    def test_exact_decision_replay_uses_its_original_assessment_visit(self) -> None:
        self._park()
        first = self._decide("accept", request_id="replay-after-later-visit")
        self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="done",
            reason="",
            decision="accept",
            request_id="apply-first-visit",
        )
        # A PO may return the Card to Validate before the dispatcher parks a
        # second Assessment visit.  The replay must still describe visit one.
        self.client.move(12, "validate")
        self._park(request_id="park-second-visit")

        replay = self._decide("accept", request_id="replay-after-later-visit")

        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["event_id"], first["event_id"])
        self.assertEqual(
            len(
                [
                    comment
                    for comment in self.client.comments(12)
                    if comment["comment"] == "[decision:accept]\nthe round converged"
                ]
            ),
            1,
        )

    def test_unowned_decision_remains_refused_after_leaving_assessment(self) -> None:
        self._park()
        self._decide("accept", request_id="first-release")
        self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="done",
            reason="",
            decision="accept",
            request_id="apply-first-release",
        )

        with self.assertRaisesRegex(TaskError, "only recorded on a card in Assessment") as raised:
            self._decide("accept", request_id="unowned-after-release")

        self.assertEqual(raised.exception.code, "transition_forbidden")

    def test_mismatched_decision_replay_is_refused_before_assessment_admission(self) -> None:
        self._park()
        self._decide("accept", request_id="mismatched-after-release")
        self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="done",
            reason="",
            decision="accept",
            request_id="apply-mismatched-release",
        )

        with self.assertRaisesRegex(TaskError, "belongs to another operation") as raised:
            self._decide("rework", request_id="mismatched-after-release")

        self.assertEqual(raised.exception.code, "validation")

    def test_a_decision_is_recorded_on_the_card_and_in_the_audit(self) -> None:
        self._park()

        decided = self._decide("reslice")

        self.assertEqual(decided["action"], "decided")
        comment = decided["task"]["comments"][-1]
        self.assertEqual(comment["marker"], "decision:reslice")
        self.assertIn("the round converged", comment["body"])
        event = self.writer.audit.events("ummanu-468", kind="decided")[-1]
        self.assertEqual(event["kind"], "card.decided")
        self.assertEqual(event["data"]["decision"], "reslice")
        self.assertEqual(event["actor"], {"role": "observer", "id": "observer"})

    def test_rework_refuses_a_worker_requirement_for_a_dispatcher_gate_receipt(self) -> None:
        """issue:7360d39d4956435c9cc6: the gate receipt is not worker evidence."""
        self._park()
        self.reserve_project()
        body = "Repair the local implementation and report the focused regression coverage."
        request_id = "dispatcher-receipt-rework"

        with mock.patch("ummanu.tasks.specification_revision", return_value="specification-revision-1"):
            with self.assertRaises(ArtifactOwnershipTaskError) as raised:
                self.writer.decide(
                    role="observer",
                    actor="observer",
                    reference="ummanu-468",
                    kind="rework",
                    body=body,
                    protocol_prerequisites=("dispatcher_executed_exact_sha_gate_receipt",),
                    request_id=request_id,
                )

            # Retrying the same denied request neither creates a second audit fact nor changes the
            # card into a worker-blocked/external-fact outcome.
            with self.assertRaises(ArtifactOwnershipTaskError) as retried:
                self.writer.decide(
                    role="observer",
                    actor="observer",
                    reference="ummanu-468",
                    kind="rework",
                    body=body,
                    protocol_prerequisites=("dispatcher_executed_exact_sha_gate_receipt",),
                    request_id=request_id,
                )

        self.assertEqual(raised.exception.code, "artifact_ownership_violation")
        self.assertEqual(retried.exception.code, "artifact_ownership_violation")
        self.assertIn("owned by dispatcher", raised.exception.message)
        self.assertIn("specification-revision-1", raised.exception.message)
        self.assertEqual(self.writer.reader.show("ummanu-468")["state"], "assessment")
        self.assertFalse(
            any(comment.get("marker") == "decision:rework" for comment in self.client.comments(12))
        )
        refusals = self.writer.audit.events("ummanu-468", kind="card.decision_refused")
        self.assertEqual(len(refusals), 1)
        refusal = refusals[0]["data"]
        self.assertEqual(refusal["code"], "artifact_ownership_violation")
        self.assertEqual(refusal["artifact_owner"], "dispatcher")
        self.assertEqual(refusal["requested_role"], "worker")
        self.assertEqual(refusal["protocol_prerequisites"], ["dispatcher_executed_exact_sha_gate_receipt"])
        self.assertEqual(refusal["specification_revision"], "specification-revision-1")
        self.assertNotIn("external_fact", str(refusal))

        # A corrected instruction uses the normal decision path on this same Assessment visit and
        # candidate. The refusal did not consume the decision's retry identity.
        corrected = self.writer.decide(
            role="observer",
            actor="observer",
            reference="ummanu-468",
            kind="rework",
            body="Repair the local implementation and report the focused regression coverage.",
            protocol_prerequisites=("worker_local_broad_check_receipt",),
            request_id=request_id,
        )
        self.assertFalse(corrected["replayed"])
        self.assertEqual(corrected["task"]["state"], "assessment")
        decisions = self.writer.audit.events("ummanu-468", kind="card.decided")
        self.assertEqual(len(decisions), 1)
        self.assertTrue(decisions[0]["data"]["assessment_visit"])
        self.assertEqual(decisions[0]["data"]["protocol_prerequisites"], ["worker_local_broad_check_receipt"])

    def test_normal_rework_with_reviewer_verdict_context_is_recordable(self) -> None:
        self._park()
        self.reserve_project()

        decided = self.writer.decide(
            role="observer",
            actor="observer",
            reference="ummanu-468",
            kind="rework",
            body="Do not obtain an executed exact-SHA gate receipt. Address each reviewer finding.",
            protocol_prerequisites=(),
            request_id="normal-reviewer-context-rework",
        )

        self.assertFalse(decided["replayed"])
        self.assertEqual(decided["task"]["state"], "assessment")
        self.assertEqual(
            self.writer.audit.events("ummanu-468", kind="card.decision_refused"), []
        )
        self.assertEqual(self.writer.audit.events("ummanu-468", kind="card.decided")[0]["data"]["decision"], "rework")

    def test_rework_names_every_repeated_id_and_refusal_keeps_request_available(self) -> None:
        self._park()
        self.reserve_project()
        for index, ids in enumerate(("BLOCKER-a, BLOCKER-b, BLOCKER-closed", "BLOCKER-a, BLOCKER-b, BLOCKER-new")):
            self.writer.verdict(
                role="reviewer", actor="reviewer", reference="ummanu-468", kind="red",
                body=f"Open blockers: {ids}", request_id=f"repeat-red-{index}",
            )
        before = self.writer.reader.show("ummanu-468")
        for body, missing in (("Try again", "BLOCKER-a, BLOCKER-b"), ("BLOCKER-a BLOCKER-b-extra", "BLOCKER-b")):
            with self.subTest(body=body), self.assertRaises(TaskError) as raised:
                self.writer.decide(
                    role="observer", actor="observer", reference="ummanu-468", kind="rework",
                    body=body, request_id="repeat-disposition",
                )
            self.assertEqual(raised.exception.code, "validation")
            self.assertIn(f"missing repeated blocker IDs: {missing}.", raised.exception.message)
            self.assertIn("changed approach", raised.exception.message)
            self.assertIn("narrowed or rejected requirement", raised.exception.message)
            self.assertIn("deferral with an issue, structural contract) or a reslice", raised.exception.message)
            self.assertEqual(self.writer.reader.show("ummanu-468"), before)
            self.assertEqual(self.writer.audit.events("ummanu-468", kind="card.decided"), [])

        result = self.writer.decide(
            role="observer", actor="observer", reference="ummanu-468", kind="rework",
            body="BLOCKER-a and BLOCKER-b: repair inside the named structural boundary.",
            request_id="repeat-disposition",
        )
        self.assertFalse(result["replayed"])
        self.assertEqual(len(self.writer.audit.events("ummanu-468", kind="card.decided")), 1)

    def test_repeated_ids_do_not_restrict_accept_or_reslice(self) -> None:
        self.reserve_project()
        for index in range(2):
            self.writer.verdict(
                role="reviewer", actor="reviewer", reference="ummanu-468", kind="red",
                body="Open blockers: BLOCKER-contract", request_id=f"repeat-red-{index}",
            )
        for kind in ("accept", "reslice"):
            with self.subTest(kind=kind):
                self._park(request_id=f"park-{kind}")
                result = self._decide(kind)
                self.assertFalse(result["replayed"])

    def test_rework_without_repeated_ids_needs_no_blocker_name(self) -> None:
        self.reserve_project()
        for index, (kind, body) in enumerate((
            ("red", "Open blockers: BLOCKER-old"),
            ("red", "Open blockers: BLOCKER-current"),
            ("green", "Complete"),
            ("red", "Open blockers: BLOCKER-current"),
        )):
            self.writer.verdict(
                role="reviewer", actor="reviewer", reference="ummanu-468", kind=kind,
                body=body, request_id=f"verdict-{index}",
            )
            with self.subTest(index=index):
                self._park(request_id=f"park-{index}")
                result = self.writer.decide(
                    role="observer", actor="observer", reference="ummanu-468", kind="rework",
                    body="Repair the local finding.", request_id=f"local-rework-{index}",
                )
                self.assertFalse(result["replayed"])

    def test_decide_cli_persists_declared_protocol_prerequisites(self) -> None:
        self._park()
        data_dir = Path(self.tmpdir.name) / "cli"
        self.reserve_project(data_dir=str(data_dir))
        reason = Path(self.tmpdir.name) / "decision.md"
        reason.write_text("repair the local implementation\n", encoding="utf-8")
        output, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch("ummanu.task_commands.card_client", return_value=self.client),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            code = main(
                [
                    "task",
                    "decide",
                    "--ref",
                    "ummanu-468",
                    "--role",
                    "observer",
                    "--kind",
                    "rework",
                    "--protocol-prerequisite",
                    "worker_local_broad_check_receipt",
                    "--reason-file",
                    str(reason),
                    "--instance",
                    self.tmpdir.name,
                    "--data-dir",
                    str(data_dir),
                    "--request-id",
                    "cli-structured-rework",
                ]
            )

        self.assertEqual((code, errors.getvalue()), (0, ""))
        event = tasks.task_audit_for(self.client).events("ummanu-468", kind="card.decided")[-1]
        self.assertEqual(event["data"]["body"], "repair the local implementation\n")
        self.assertEqual(event["data"]["protocol_prerequisites"], ["worker_local_broad_check_receipt"])

    def test_verdict_cli_uses_the_established_writer_path(self) -> None:
        body = Path(self.tmpdir.name) / "verdict.md"
        body.write_text("looks good\n", encoding="utf-8")
        output, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch("ummanu.task_commands.card_client", return_value=self.client),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            code = main(
                [
                    "task",
                    "verdict",
                    "--ref",
                    "ummanu-468",
                    "--role",
                    "reviewer",
                    "--kind",
                    "green",
                    "--body-file",
                    str(body),
                    "--instance",
                    self.tmpdir.name,
                    "--data-dir",
                    str(Path(self.tmpdir.name) / "cli-verdict"),
                    "--request-id",
                    "cli-verdict",
                ]
            )

        self.assertEqual((code, errors.getvalue()), (0, ""))
        self.assertEqual(json.loads(output.getvalue())["action"], "verdict")

    def test_assessment_visit_accepts_one_canonical_decision_across_delivery_retries(self) -> None:
        self._park()

        first = self._decide("accept", request_id="decision-first-delivery")
        replay = self._decide("accept", request_id="decision-retried-delivery")

        self.assertFalse(first["replayed"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["event_id"], first["event_id"])
        decisions = self.writer.audit.events("ummanu-468", kind="decided")
        self.assertEqual(len(decisions), 1)
        self.assertTrue(decisions[0]["data"]["assessment_visit"])
        with self.assertRaisesRegex(TaskError, "already has a accept decision") as raised:
            self._decide("rework", request_id="decision-conflicting-delivery")
        self.assertEqual(raised.exception.code, "decision_already_recorded")

    def test_concurrent_assessment_decisions_have_one_canonical_winner(self) -> None:
        self._park()
        self.writer._guard_sprint_write = lambda **_kwargs: {}  # type: ignore[method-assign]
        self.writer._sprint_holds_project = lambda _project: True  # type: ignore[method-assign]
        gate = threading.Barrier(2)
        outcomes: list[tuple[str, object]] = []

        def decide(kind: str) -> None:
            gate.wait()
            try:
                with as_observer(SPRINT):
                    outcomes.append(
                        (
                            kind,
                            self.writer.decide(
                                role="observer",
                                actor="observer",
                                reference="ummanu-468",
                                kind=kind,
                                body=kind,
                                request_id="race-" + kind,
                            ),
                        )
                    )
            except TaskError as exc:
                outcomes.append((kind, exc))

        threads = [threading.Thread(target=decide, args=(kind,)) for kind in ("accept", "rework")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        decisions = self.writer.audit.events("ummanu-468", kind="decided")
        self.assertEqual(len(decisions), 1, outcomes)
        self.assertEqual(sum(isinstance(result, dict) for _kind, result in outcomes), 1)
        self.assertEqual(sum(isinstance(result, TaskError) for _kind, result in outcomes), 1)

    def test_concurrent_same_id_decision_mismatch_is_refused(self) -> None:
        self._park()
        self.writer._guard_sprint_write = lambda **_kwargs: {}  # type: ignore[method-assign]
        self.writer._sprint_holds_project = lambda _project: True  # type: ignore[method-assign]
        gate = threading.Barrier(2)
        outcomes: list[object] = []

        def decide(body: str) -> None:
            gate.wait()
            try:
                outcomes.append(
                    self.writer.decide(
                        role="observer",
                        actor="observer",
                        reference="ummanu-468",
                        kind="accept",
                        body=body,
                        request_id="same-id-different-body",
                    )
                )
            except TaskError as exc:
                outcomes.append(exc)

        threads = [threading.Thread(target=decide, args=(body,)) for body in ("first body", "different body")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(sum(isinstance(result, dict) for result in outcomes), 1)
        refused = [result for result in outcomes if isinstance(result, TaskError)]
        self.assertEqual(len(refused), 1)
        self.assertEqual(refused[0].code, "validation")
        self.assertIn("belongs to another operation", refused[0].message)

    def test_observer_wake_predicate_excludes_routine_and_self_card_events(self) -> None:
        refs = {"ummanu-468"}

        def event(kind: str, *, actor: str, ref: str = "ummanu-468", payload: dict | None = None) -> dict:
            return {
                "ref": ref,
                "kind": kind,
                "outcome": "success",
                "actor": {"role": actor},
                "payload": payload or {},
            }

        for routine in (
            event("created", actor="observer"),
            event("claimed", actor="dispatcher"),
            event("reported", actor="worker"),
            event("commented", actor="dispatcher"),
            event("moved", actor="dispatcher", payload={"to": "validate"}),
            event("moved", actor="dispatcher", payload={"from": "assessment", "to": "issues"}),
            event("routing", actor="dispatcher"),
            event("decided", actor="observer", payload={"decision": "accept"}),
        ):
            self.assertFalse(
                is_significant_observer_event(
                    routine,
                    linked_refs=refs,
                    sprint_ref=SPRINT,
                )
            )
        for semantic in (
            event("moved", actor="dispatcher", payload={"to": "assessment"}),
            event("moved", actor="dispatcher", payload={"to": "blocked"}),
            event("moved", actor="dispatcher", payload={"to": "done"}),
            event("moved", actor="po", payload={"from": "in_progress", "to": "issues"}),
            event("moved", actor="po", payload={"from": "validate", "to": "issues"}),
            event("moved", actor="po", payload={"from": "assessment", "to": "issues"}),
            event("moved", actor="steward", payload={"from": "assessment", "to": "issues"}),
            event("budget_recorded", actor="dispatcher", ref=SPRINT),
            event("commented", actor="po", ref=SPRINT),
        ):
            self.assertTrue(
                is_significant_observer_event(
                    semantic,
                    linked_refs=refs,
                    sprint_ref=SPRINT,
                )
            )

    def test_observer_wake_predicate_reads_typed_transitions_by_their_own_shape(self) -> None:
        """The migrated representation carries the same semantics, in its own fields.

        The predicate is told which record it holds by ``record_type``; it never reads a
        transition out of a generic payload or an outcome out of a typed one.
        """
        refs = {"ummanu-468"}

        def typed(source: CardState, target: CardState, *, actor: str = "dispatcher") -> dict:
            declaration = transition_for(EntityKind.CARD, source, target)
            return Event(
                f"board-event-{actor}-{source.value}-{target.value}",
                declaration.event_kind,
                EntityKind.CARD,
                "ummanu-468",
                Actor(actor, actor),
                "why",
                datetime(2026, 8, 11, tzinfo=UTC),
                source_state=source.value,
                target_state=target.value,
            ).to_record(f"request-{actor}-{source.value}-{target.value}")

        for routine in (
            typed(CardState.READY, CardState.IN_PROGRESS),
            typed(CardState.IN_PROGRESS, CardState.VALIDATE),
            typed(CardState.VALIDATE, CardState.IN_PROGRESS),
            typed(CardState.IN_PROGRESS, CardState.READY),
            # The observer's own writes never wake it again, whatever the edge says.
            typed(CardState.VALIDATE, CardState.BLOCKED, actor="observer"),
        ):
            self.assertFalse(
                is_significant_observer_event(routine, linked_refs=refs, sprint_ref=SPRINT),
                routine,
            )
        for semantic in (
            typed(CardState.VALIDATE, CardState.ASSESSMENT),
            typed(CardState.IN_PROGRESS, CardState.BLOCKED),
            typed(CardState.ASSESSMENT, CardState.DONE),
            typed(CardState.IN_PROGRESS, CardState.ISSUES, actor="po"),
        ):
            self.assertTrue(
                is_significant_observer_event(semantic, linked_refs=refs, sprint_ref=SPRINT),
                semantic,
            )

    def test_a_decision_needs_a_parked_card_a_reason_and_a_permitted_role(self) -> None:
        self._park()
        with self.assertRaisesRegex(TaskError, "non-empty reason"):
            self.writer.decide(
                role="observer",
                actor="observer",
                reference="ummanu-468",
                kind="accept",
                body="  ",
                request_id="empty-reason",
            )
        with self.assertRaisesRegex(TaskError, "decision must be one of"):
            self.writer.decide(
                role="observer",
                actor="observer",
                reference="ummanu-468",
                kind="merge",
                body="ship it",
                request_id="unknown-kind",
            )
        with self.assertRaisesRegex(TaskError, "role is not permitted"):
            self.writer.decide(
                role="worker",
                actor="w",
                reference="ummanu-468",
                kind="accept",
                body="ship it",
                request_id="worker-decision",
            )
        # The card leaves the column. Its project stays reserved by the observer's own sprint, so
        # what refuses this is the state and not the reservation.
        self.reserve_project()
        self.client.move(12, "validate")
        with self.assertRaisesRegex(TaskError, "only recorded on a card in Assessment"):
            self.writer.decide(
                role="observer",
                actor="observer",
                reference="ummanu-468",
                kind="accept",
                body="ship it",
                request_id="unparked-decision",
            )

    def test_a_blocked_escalation_out_of_assessment_needs_no_decision(self) -> None:
        """Blocked stays reachable without one: it is what rescues a card nobody decided about."""
        self._park()

        escalated = self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="blocked",
            reason="the release could not land",
            request_id="parked-card-blocked",
        )

        self.assertEqual(escalated["task"]["state"], "blocked")

    def test_only_the_observer_decides(self) -> None:
        """One authority for the decision. A PO that has to intervene overrides visibly."""
        self._park()

        with self.assertRaisesRegex(TaskError, "role is not permitted"):
            self.writer.decide(
                role="po",
                actor="operator",
                reference="ummanu-468",
                kind="accept",
                body="ship it",
                request_id="po-decision",
            )

    def test_a_decision_moves_the_card_where_that_decision_goes(self) -> None:
        """A recorded accept paired with a move back to In progress is a rework nobody decided."""
        self._park()
        self._decide("accept")

        with self.assertRaisesRegex(TaskError, "accept decision moves the card to done") as raised:
            self.writer.move(
                role="dispatcher",
                actor="d",
                reference="ummanu-468",
                target="in_progress",
                reason="",
                decision="accept",
                request_id="release-to-in-progress",
            )

        self.assertEqual(raised.exception.code, "decision_mismatch")
        self.assertEqual(self.client.state(12), "assessment")

    def test_the_undecided_exits_from_assessment_are_closed(self) -> None:
        """Ready, Validate and Issues all leave the column with nothing decided, and Ready also
        clears the claim, which is what would let a second worker start on a reviewed checkout."""
        self._park()

        for target in ("ready", "validate", "issues"):
            with self.assertRaises(TaskError) as raised:
                self.writer.move(
                    role="dispatcher",
                    actor="d",
                    reference="ummanu-468",
                    target=target,
                    reason="",
                    request_id=f"dispatcher-bypass-{target}",
                )
            self.assertIn(raised.exception.code, {"decision_required", "transition_forbidden"})
        self.assertEqual(self.client.state(12), "assessment")

    def test_the_observer_may_not_perform_its_own_decision(self) -> None:
        """The observer records the decision; the dispatcher performs it.

        A matching decision is checkable, but a board move is not a release: the card would read
        Done with nothing merged, In progress with no worker relaunched. So every
        decision-carrying exit is refused to the observer, on its own sprint's card and with the
        decision standing on the card.
        """
        self._park()

        self._decide("accept", request_id="decision-performed-by-observer")
        with self.assertRaises(TaskError) as raised:
            self.writer.move(
                role="observer",
                actor="observer",
                reference="ummanu-468",
                target="done",
                reason="",
                decision="accept",
                request_id="observer-performs-release",
            )
        self.assertEqual(raised.exception.code, "transition_forbidden")
        self.assertIn("task decide", str(raised.exception))
        self.assertEqual(self.client.state(12), "assessment")

        # And the dispatcher performs the one canonical decision that is standing.
        performed = self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="done",
            reason="",
            decision="accept",
            request_id="dispatcher-performs-release",
        )
        self.assertEqual(performed["task"]["state"], "done")

    def test_a_decision_needs_an_open_sprint_to_hold_the_project(self) -> None:
        """A decision is refused where no open sprint holds the card's project, the reservation
        `move` already checks. What it does not do is say who the caller is: see the test below.
        """
        self._park()
        # A bound caller, so what is being tested is the reservation and not the identity: this
        # observer is somebody's head, and the card it reaches for is held by no open sprint.
        bind_observer(self, SPRINT)

        with self.assertRaisesRegex(TaskError, "role is not permitted") as unheld:
            self.writer.decide(
                role="observer",
                actor="observer",
                reference="ummanu-468",
                kind="accept",
                body="ship it",
                request_id="decision-without-a-sprint",
            )
        self.assertEqual(unheld.exception.code, "role_forbidden")

        # A card linked to another sprint than the one holding its project is refused too, and
        # refused as the reservation it crosses.
        self.reserve_project(card_sprint="sprint:1030")
        with self.assertRaises(TaskError) as other:
            self.writer.decide(
                role="observer",
                actor="observer",
                reference="ummanu-468",
                kind="accept",
                body="ship it",
                request_id="decision-from-another-sprint",
            )
        self.assertEqual(other.exception.code, "sprint_write_forbidden")
        self.assertEqual(standing_decision(self.writer.audit.events("ummanu-468")), "")

    def test_the_decision_guard_also_places_the_caller(self) -> None:
        """The other half of the guard: which sprint's observer is writing.

        Every observer process still runs as `--role observer --actor observer`, so the actor id
        places nobody. The sprint its head was launched for does: the card's own observer decides,
        and a head of another sprint is refused as the identity failure it is.
        """
        self._park()
        self.reserve_project()

        decided = self.writer.decide(
            role="observer",
            actor="observer",
            reference="ummanu-468",
            kind="accept",
            body="deciding from this card's own head",
            request_id="decision-from-its-own-head",
        )

        self.assertEqual(decided["action"], "decided")
        event = self.writer.audit.events("ummanu-468", kind="decided")[-1]
        self.assertEqual(event["actor"], {"role": "observer", "id": "observer"})

        self._park(request_id="park-again")
        with as_observer("sprint:2000"), self.assertRaises(TaskError) as stranger:
            self.writer.decide(
                role="observer",
                actor="observer",
                reference="ummanu-468",
                kind="accept",
                body="deciding about a sprint I do not observe",
                request_id="decision-from-another-head",
            )
        self.assertEqual(stranger.exception.code, "observer_sprint_mismatch")
        denial = self.writer.audit.events("ummanu-468", kind="sprint_guard_denied")[-1]
        self.assertEqual(denial["payload"]["code"], "observer_sprint_mismatch")
        self.assertEqual(denial["payload"]["sprint"], "sprint:2000")

        with self.assertRaises(TaskError) as unbound, unbound_observer():
            self.writer.decide(
                role="observer",
                actor="observer",
                reference="ummanu-468",
                kind="accept",
                body="deciding from a head nobody bound",
                request_id="decision-from-an-unbound-head",
            )
        self.assertEqual(unbound.exception.code, "observer_identity_unbound")

    def _block(self) -> str:
        """Block the card through an audited dispatcher move, and hand back that move's event id."""
        self.reserve_project()
        self.client.move(12, "in_progress")
        return self.writer.move(
            role="dispatcher", actor="d", reference="ummanu-468", target="blocked",
            reason="the worker is stuck", request_id="worker-blocked",
        )["event_id"]

    def test_a_rework_on_a_blocked_card_records_it_and_returns_the_card_to_ready(self) -> None:
        visit = self._block()

        decided = self._decide("rework", request_id="blocked-rework")

        self.assertEqual((decided["task"]["state"], self.client.state(12)), ("ready", "ready"))
        events = self.writer.audit.events("ummanu-468")
        decision = next(event for event in events if event["request_id"] == "blocked-rework")
        self.assertEqual(
            (decision["data"]["decision"], decision["data"]["blocked_visit"]), ("rework", visit)
        )
        returned = next(event for event in events if event["request_id"] == "blocked-rework-return-ready")
        self.assertEqual(recorded_card_transition(returned), ("blocked", "ready"))
        self.assertEqual(returned["actor"]["role"], "observer")

        # A replay after the dispatcher claimed the card neither records nor moves anything again.
        self.client.move(12, "in_progress")
        replayed = self._decide("rework", request_id="blocked-rework")
        self.assertTrue(replayed["replayed"])
        self.assertEqual(self.client.state(12), "in_progress")
        self.assertEqual(len(self.writer.audit.events("ummanu-468")), len(events))

    def test_accept_and_reslice_on_a_blocked_card_are_refused(self) -> None:
        self._block()
        for kind in ("accept", "reslice"):
            with self.subTest(kind=kind), self.assertRaisesRegex(TaskError, "takes only a rework decision") as raised:
                self._decide(kind)
            self.assertEqual(raised.exception.code, "transition_forbidden")
        self.assertEqual(self.client.state(12), "blocked")
        self.assertEqual(
            [
                event for event in self.writer.audit.events("ummanu-468")
                if str(event.get("request_id") or "").startswith("decision-")
            ],
            [],
        )

    def test_a_blocked_rework_by_an_observer_of_another_sprint_is_refused(self) -> None:
        self._block()
        with as_observer("sprint:2000"), self.assertRaises(TaskError) as stranger:
            self._decide("rework")
        self.assertEqual(stranger.exception.code, "observer_sprint_mismatch")
        self.assertEqual(self.client.state(12), "blocked")

    def test_a_decision_on_a_ready_card_names_what_is_admitted(self) -> None:
        self.reserve_project()
        self.client.move(12, "ready")
        with self.assertRaisesRegex(
            TaskError, "only recorded on a card in Assessment, or a rework on a Blocked card"
        ) as raised:
            self._decide("rework")
        self.assertEqual(raised.exception.code, "transition_forbidden")

    def test_a_po_override_still_takes_a_parked_card_back_to_ready(self) -> None:
        """The escape hatch stays open, and it is recorded as the override it is."""
        self._park()

        requeued = self.writer.move(
            role="po",
            actor="operator",
            reference="ummanu-468",
            target="ready",
            reason="taking this one back by hand",
            request_id="po-requeue",
        )

        self.assertEqual(requeued["task"]["state"], "ready")

    def test_a_po_override_finishes_a_parked_card_with_nothing_decided(self) -> None:
        """A seam stuck with no observer to release it is when an operator finishes a parked card
        by hand. Only the dispatcher is held to a recorded decision, because only it performs one.
        """
        self.reserve_project()
        self._park(request_id="po-release-park")

        moved = self.writer.move(
            role="po",
            actor="operator",
            reference="ummanu-468",
            target="done",
            reason="finishing this one by hand",
            sprint_override=True,
            sprint_override_reason="no observer is coming back for it",
            request_id="po-release",
        )

        self.assertEqual(moved["task"]["state"], "done")

    def test_a_po_move_out_of_assessment_still_checks_a_decision_it_names(self) -> None:
        """Not being held to a decision is not licence to invent one: a decision the PO passes is
        read against the card and its destination like anybody else's."""
        self._park()

        with self.assertRaisesRegex(TaskError, "no accept decision is recorded"):
            self.writer.move(
                role="po",
                actor="operator",
                reference="ummanu-468",
                target="done",
                reason="",
                decision="accept",
                request_id="po-claimed-release",
            )
        self._decide("accept")
        with self.assertRaises(TaskError) as mismatched:
            self.writer.move(
                role="po",
                actor="operator",
                reference="ummanu-468",
                target="ready",
                reason="",
                decision="accept",
                sprint_override=True,
                sprint_override_reason="stepping in on a reserved project",
                request_id="po-mismatched-release",
            )

        self.assertEqual(mismatched.exception.code, "decision_mismatch")
        self.assertEqual(self.client.state(12), "assessment")

    def test_worker_may_not_move_a_card_out_of_assessment(self) -> None:
        self.client.move(12, "assessment")
        with self.assertRaisesRegex(TaskError, "may not move") as raised:
            self.writer.move(
                role="worker",
                actor="w",
                reference="ummanu-468",
                target="done",
                reason="",
            )
        self.assertEqual(raised.exception.code, "transition_forbidden")
        self.assertFalse(any(call[0] == "moveTaskPosition" for call in self.client.calls))

    def test_steward_escalates_an_assessment_card_with_a_reason(self) -> None:
        self.client.move(12, "assessment")
        with self.assertRaisesRegex(TaskError, "non-empty reason"):
            self.writer.move(
                role="steward",
                actor="s",
                reference="ummanu-468",
                target="blocked",
                reason="",
            )
        escalated = self.writer.move(
            role="steward",
            actor="s",
            reference="ummanu-468",
            target="blocked",
            reason="the observer never came back",
            request_id="assessment-escalation",
        )
        self.assertEqual(escalated["task"]["state"], "blocked")
        self.assertEqual(self.writer.reader.show("ummanu-468")["state"], "blocked")

    def _move_cli(self, *arguments: str) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch("ummanu.task_commands.card_client", return_value=self.client),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            code = main(
                [
                    "task",
                    "move",
                    "--ref",
                    "ummanu-468",
                    "--instance",
                    self.tmpdir.name,
                    "--data-dir",
                    str(Path(self.tmpdir.name) / "data"),
                    *arguments,
                ]
            )
        return code, output.getvalue(), errors.getvalue()

    def test_cli_move_target_assessment_moves_the_card(self) -> None:
        """Criterion 3 spells this `--target`; `--to` is the same argument under another name."""
        self.client.move(12, "validate")
        code, output, errors = self._move_cli(
            "--role",
            "dispatcher",
            "--target",
            "assessment",
            "--request-id",
            "cli-target",
        )

        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(json.loads(output)["action"], "moved")
        self.assertEqual(self.client.state(12), "assessment")

        # The way back out is the decision path, through the CLI as well: the writer checks
        # `--decision` against the audit, so the recorded decision has to come first.
        code, output, errors = self._move_cli(
            "--role",
            "dispatcher",
            "--to",
            "done",
            "--request-id",
            "cli-to-undecided",
        )
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(errors)["error"]["code"], "decision_required")

        # The CLI writes its audit and its sprint guard index under its own data dir, so both the
        # decision and the reservation that authorizes it have to be set up there.
        self.reserve_project(data_dir=str(Path(self.tmpdir.name) / "data"))
        reason = Path(self.tmpdir.name) / "reason.md"
        reason.write_text("ship it", encoding="utf-8")
        output, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch("ummanu.task_commands.card_client", return_value=self.client),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            decided = main(
                [
                    "task",
                    "decide",
                    "--ref",
                    "ummanu-468",
                    "--role",
                    "observer",
                    "--kind",
                    "accept",
                    "--reason-file",
                    str(reason),
                    "--instance",
                    self.tmpdir.name,
                    "--data-dir",
                    str(Path(self.tmpdir.name) / "data"),
                    "--request-id",
                    "cli-decision",
                ]
            )
        self.assertEqual((decided, errors.getvalue()), (0, ""))
        self.assertEqual(json.loads(output.getvalue())["action"], "decided")
        code, output, errors = self._move_cli(
            "--role",
            "dispatcher",
            "--to",
            "done",
            "--decision",
            "accept",
            "--request-id",
            "cli-to",
        )
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(self.client.state(12), "done")

    def test_cli_move_target_assessment_is_refused_for_a_forbidden_role(self) -> None:
        self.client.move(12, "validate")
        code, output, errors = self._move_cli(
            "--role",
            "worker",
            "--target",
            "assessment",
            "--request-id",
            "cli-forbidden",
        )

        self.assertEqual((code, output), (3, ""))
        self.assertEqual(json.loads(errors)["error"]["code"], "transition_forbidden")
        self.assertEqual(self.client.state(12), "validate")

    def test_cli_choice_lists_accept_assessment_where_a_state_is_legal(self) -> None:
        """`list --state` and `move --to` take it; `create --state` still cannot open a card there."""
        choices = _task_state_choices()
        self.assertIn("assessment", choices[("list", "state")])
        self.assertIn("assessment", choices[("move", "to")])
        self.assertEqual(choices[("create", "state")], ("issues", "ready"))
        # One argument, two spellings: `--target` is not a second option with its own dest.
        self.assertEqual(sorted(_move_target_option_strings()), ["--target", "--to"])
