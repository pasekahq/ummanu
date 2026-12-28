"""Head bring-up failures and the project contract preflight before a claim."""

from __future__ import annotations

import shutil
import unittest
from pathlib import Path
from unittest import mock

from tests.dispatcher_fixtures import CARD_REF
from tests.dispatcher_runtime_fixtures import DispatcherRuntimeCase
from tests.integration_setup import require_disposable_board_fixture
from tests.sql_backend_fixtures import PostgresBoard
from ummanu.board.sprint_read import BUDGET_UNCHARGED_INFRASTRUCTURE
from ummanu.dispatch import claim
from ummanu.dispatch.launch import (
    BRING_UP_CAUSE_CLASSES,
    CAUSE_HOST_UNAVAILABLE,
    CAUSE_WORKSPACE_CONTRACT,
    FAILURE_CLASS_INFRASTRUCTURE,
    FAILURE_CLASS_TASK,
    bring_up_failure_class,
    classify_bring_up_failure,
)
from ummanu.dispatch.production import _budget_event_type
from ummanu.dispatch.state import DispatcherRecord
from ummanu.dispatch.types import HostError
from ummanu.projects.contract import (
    BROAD_CHECK_NOT_DECLARED,
    CONTRACT_REFUSALS,
    UNDECIDABLE_NO_REGISTERED_PROJECT,
    UNDECIDABLE_PROJECT_UNAVAILABLE,
    UNDECIDABLE_RELATIVE_INTERPRETER,
    ContractVerdict,
)


def setUpModule() -> None:
    """Confirm this CI shard can build its disposable board seam before tests run."""
    require_disposable_board_fixture(PostgresBoard.shared)


class DispatcherBringupTests(DispatcherRuntimeCase, unittest.TestCase):
    """Bring-up failures and the contract preflight that stops a card before its claim."""

    def test_an_ordinary_worker_bringup_failure_still_blocks_at_once(self) -> None:
        """A failed worker bring-up blocks the card on its first attempt."""
        self.start_dispatcher()
        self.host.fail_prepare_reason = "resume workspace is missing"

        blocked = self.tick()

        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        self.assertIn(
            "dispatcher bring-up failed", self.reader.show("ummanu-510")["comments"][-1]["body"]
        )

    def test_a_card_whose_first_bringup_failed_before_its_checkout_starts_once_the_cause_is_repaired(self) -> None:
        self.start_dispatcher()
        self.host.fail_prepare_reason = "git fetch failed: could not read from remote repository"
        self.assertEqual(self.tick()["status"], "blocked")
        self.host.fail_prepare_reason = ""
        self._return_to_ready("return-after-the-remote-came-back")

        started = self.tick()

        self.assertEqual(started["status"], "ok", started)
        self.assertEqual(self.host.prepared, ["ummanu-510"])

    def _assert_a_lost_checkout_is_not_replaced(self) -> None:
        self.host.stop_head(self._record_of(), "worker", "test")
        shutil.rmtree(self._record_of().workspace)
        self._drop_records_and_restart_attempt()
        self.host.retained_workspace_reason = "workspace_missing"
        self.assertEqual(self.tick()["recovery_error"], "workspace_missing")
        self._return_to_ready("return-with-a-lost-checkout")

        refused = self.tick()

        self.assertEqual(refused["status"], "blocked", refused)
        self.assertEqual(refused["failure_cause"], CAUSE_WORKSPACE_CONTRACT)
        self.assertEqual(self.host.prepared, [CARD_REF])

    def test_a_launched_checkout_that_is_lost_is_not_replaced_by_a_new_one(self) -> None:
        self.start_dispatcher()
        self.assertEqual(self.tick()["status"], "ok")
        self._assert_a_lost_checkout_is_not_replaced()

    def test_the_lost_checkout_of_a_worker_adopted_after_a_crash_is_not_replaced_either(self) -> None:
        self.start_dispatcher()
        with (
            mock.patch.object(self.runtime, "record_worker_routing", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.tick()
        self.assertEqual(self.tick()["action"], "worker-launch-adopted")
        self._assert_a_lost_checkout_is_not_replaced()

    def test_a_tick_that_died_right_after_the_claim_leaves_a_card_the_next_claim_can_start(self) -> None:
        self.start_dispatcher()
        payload = self.runtime.production_state.load()
        with (
            mock.patch.object(self.runtime, "open_worker_round", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            claim.claim_ready_task(self.runtime, self.reader.show(CARD_REF), {}, payload, "attempt-died")
        self.assertEqual(self.reader.show(CARD_REF)["state"], "in_progress")
        self.host.retained_workspace_reason = "workspace_missing"
        self.assertEqual(self.tick()["recovery_error"], "workspace_missing")
        self._return_to_ready("return-after-a-died-claim")

        started = self.tick()

        self.assertEqual(started["status"], "ok", started)
        self.assertEqual(self.host.prepared, [CARD_REF])

    # --- secretary-1456: one classification of a bring-up that produced no head -----------------

    def test_the_same_classifier_answers_for_the_worker_and_the_reviewer(self) -> None:
        """One implementation, called by both paths: the same failure cannot be a host failure for
        one role and a defect of the card for the other, which is what the two copies allowed."""
        record = DispatcherRecord(
            worker="w",
            workspace="",
            handle="",
            head="codex",
            review_head="codex",
            attempt_id="attempt-1",
            comment_baseline=0,
            review_baseline=0,
            state="claimed",
            claimed_at=0.0,
        )

        worker = classify_bring_up_failure(
            HostError("orca terminal split failed"),
            record,
            "worker",
            stage="claim",
            attempt_id="attempt-1",
        )
        reviewer = classify_bring_up_failure(
            HostError("orca terminal split failed"),
            record,
            "review",
            stage="review",
            attempt_id="attempt-1",
        )

        self.assertEqual(worker.failure_class, FAILURE_CLASS_INFRASTRUCTURE)
        self.assertEqual((worker.failure_class, worker.cause), (reviewer.failure_class, reviewer.cause))
        self.assertEqual(worker.cause, CAUSE_HOST_UNAVAILABLE)
        # The cause is enumerable, and it is the cause that decides the class.
        self.assertIn(worker.cause, BRING_UP_CAUSE_CLASSES)
        self.assertEqual(
            classify_bring_up_failure(
                HostError("resume workspace is missing", bring_up_cause=CAUSE_WORKSPACE_CONTRACT),
                record,
                "worker",
                stage="claim",
                attempt_id="attempt-1",
            ).failure_class,
            FAILURE_CLASS_TASK,
        )

    def test_a_worker_bringup_the_host_never_answered_is_an_infrastructure_outcome(self) -> None:
        """A host that never opened a pane says nothing about the card, so the card must not reach
        the observer looking like a defect of the task."""
        self.start_dispatcher()
        self.host.fail_prepare_reason = "orca terminal split failed: terminal_exited"

        blocked = self.tick()

        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["failure_class"], FAILURE_CLASS_INFRASTRUCTURE)
        self.assertEqual(blocked["failure_cause"], CAUSE_HOST_UNAVAILABLE)
        evidence = blocked["bring_up"]
        self.assertEqual(evidence["stage"], "claim")
        self.assertEqual(evidence["head"], "worker")
        self.assertTrue(evidence["attempt_id"])
        self.assertIn("orca terminal split failed", evidence["detail"])
        task = self.reader.show("ummanu-510")
        self.assertEqual(task["state"], "blocked")
        # The card and the tick say the same thing, in the same words.
        self.assertTrue(task["comments"][-1]["body"].endswith(blocked["failure_reason"]))
        self.assertIn(f"class={FAILURE_CLASS_INFRASTRUCTURE}", task["comments"][-1]["body"])
        # And the class survives the tick: it is readable off the transition itself.
        transition = self._blocked_transition()
        self.assertEqual(bring_up_failure_class(transition["request_id"]), FAILURE_CLASS_INFRASTRUCTURE)
        self.assertIn(evidence["attempt_id"], transition["request_id"])
        # No second attempt is opened here or on the tick after it: one bring-up was tried, and the
        # card waits for a person rather than the dispatcher retrying it into the ground.
        self.assertEqual(self.host.calls.count("prepare_worker"), 1)
        self.assertNotIn("ummanu-510", self.runtime.production_state.load()["records"])
        self.tick()
        self.assertEqual(self.host.calls.count("prepare_worker"), 1)
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")

    # --- secretary-1458: the contract preflight, before a card is given to a worker at all -----

    def test_every_unusable_contract_shape_stops_the_card_before_it_is_claimed(self) -> None:
        """AC1/AC2/AC3: the refusal is read off the registry, and nothing is spent finding it.

        Each shape gets a fresh fixture, because a card is only ever handed out once.
        """
        for index, shape in enumerate(CONTRACT_REFUSALS):
            with self.subTest(shape=shape):
                if index:
                    self.tearDown()
                    self.setUp()
                message = self._refused_contract(shape)
                self.start_dispatcher()

                blocked = self.tick()

                self.assertEqual(blocked["status"], "blocked")
                self.assertEqual(blocked["step"], "contract-preflight")
                self.assertEqual(blocked["failure_class"], FAILURE_CLASS_INFRASTRUCTURE)
                self.assertEqual(
                    blocked["contract_refusal"],
                    {"shape": shape, "adapter": "ummanu", "detail": message},
                    "the evidence names the adapter and the exact form of the refusal",
                )
                # The card reads the same as the tick, and names what is missing in the adapter.
                task = self.reader.show(CARD_REF)
                self.assertEqual(task["state"], "blocked")
                reason = task["comments"][-1]["body"]
                self.assertIn(message, reason)
                self.assertIn(shape, reason)
                self.assertIn(f"class={FAILURE_CLASS_INFRASTRUCTURE}", reason)
                self.assertTrue(reason.endswith(blocked["failure_reason"]))
                # AC1: the decision was made off the registry alone, with the card still in
                # Ready and the host untouched — not after the claim, where finding it would
                # already have cost what this card exists to save.
                self.assertEqual(
                    self.asked_while,
                    [("ummanu", "ready", [])],
                    "the contract was resolved before the card was claimed and before any host "
                    "call, exactly once",
                )
                # And the claim is a door, not a round: the board protocol gives the dispatcher no
                # Ready-to-Blocked edge, so the outcome has to be written from a claimed card —
                # but nothing at all happens in between, so there is no window in which the card
                # sits In progress without the outcome that belongs to it.
                self.assertEqual(
                    self._events_between_claim_and_block(),
                    [],
                    "no workspace, no head, no comment, no other work between claim and outcome",
                )
                # AC3: no round was spent. No workspace was restored, no head was brought up and
                # no worker was ever handed the card.
                self.assertEqual(self.host.calls, [], "the host was never asked for anything")
                self.assertEqual(self.host.prepared, [], "no workspace")
                self.assertEqual(self.runtime.production_state.load()["records"], {})
                self.assertFalse((self.data_dir / "workspaces").exists())

    def test_an_adapter_that_declares_no_broad_check_blocks_before_the_claim(self) -> None:
        """The card is refused before `writer.claim` does anything with a workspace or a head, and
        the refusal carried names the undeclared contract."""
        message = self._refused_contract(BROAD_CHECK_NOT_DECLARED)
        self.start_dispatcher()

        blocked = self.tick()

        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["step"], "contract-preflight")
        self.assertEqual(
            blocked["contract_refusal"],
            {"shape": BROAD_CHECK_NOT_DECLARED, "adapter": "ummanu", "detail": message},
        )
        self.assertEqual(
            self.asked_while,
            [("ummanu", "ready", [])],
            "asked off the registry with the card still in Ready and the host untouched",
        )
        self.assertEqual(self.host.calls, [], "no workspace was created and no head brought up")
        self.assertEqual(self.host.prepared, [])
        self.assertFalse((self.data_dir / "workspaces").exists())

    def test_a_card_whose_project_repo_is_the_live_root_is_refused_at_admission(self) -> None:
        """The instance-repo landing is gone, so such a card has nowhere to land: it is blocked at
        admission, naming the live root, before the contract or the host is asked anything."""
        self._watch_the_preflight()
        live_root = Path(self.catalog.binding("ummanu")["repo"])
        self.catalog.instance_dir = live_root
        self.start_dispatcher()

        blocked = self.tick()

        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["step"], "live-root-project-refused")
        self.assertEqual(blocked["failure_class"], FAILURE_CLASS_INFRASTRUCTURE)
        task = self.reader.show(CARD_REF)
        self.assertEqual(task["state"], "blocked")
        reason = task["comments"][-1]["body"]
        self.assertIn(f"names the live root {live_root}", reason)
        self.assertIn("refused at admission", reason)
        self.assertTrue(reason.endswith(blocked["failure_reason"]))
        self.assertEqual(self._events_between_claim_and_block(), [])
        self.assertEqual(self.asked_while, [], "the contract was never asked")
        self.assertEqual(self.host.calls, [], "the host was never asked for anything")
        self.assertEqual(self.host.prepared, [])
        self.assertFalse((self.data_dir / "workspaces").exists())

        again = self.tick()

        self.assertEqual(again["action"], "terminal-state")
        self.assertEqual(self.host.prepared, [])

    def test_the_preflight_block_is_the_infrastructure_class_the_budget_reads(self) -> None:
        """AC2: not a new branch — the class is in the transition, where the budget already looks."""
        blocked = self._preflight_blocked()

        transition = self._blocked_transition()
        self.assertEqual(bring_up_failure_class(transition["request_id"]), FAILURE_CLASS_INFRASTRUCTURE)
        self.assertIn(blocked["bring_up"]["attempt_id"], transition["request_id"])
        self.assertEqual(
            [
                _budget_event_type(event)
                for event in self.audit_events()
                if _budget_event_type(event) is not None
            ],
            [BUDGET_UNCHARGED_INFRASTRUCTURE],
            "the sprint is not charged for a card the installation could not check",
        )

    def test_the_dispatcher_does_not_retry_a_card_with_no_usable_contract(self) -> None:
        """AC2: a block is not a retry. The card waits for the adapter to be repaired by a person."""
        self._preflight_blocked()

        again = self.tick()

        self.assertEqual(again["action"], "terminal-state")
        self.assertEqual(self.reader.show(CARD_REF)["state"], "blocked")
        self.assertEqual(self.host.prepared, [])
        self.assertEqual(
            len(
                [
                    event
                    for event in self.audit_events()
                    if event.get("record_type") == "board.protocol_event"
                    and event.get("transition", {}).get("target") == "blocked"
                ]
            ),
            1,
            "one block, not one per tick",
        )

    def test_a_project_whose_contract_attests_it_is_claimed_exactly_as_before(self) -> None:
        """AC4 and the `fit` state, the regression that would stop this very sprint.

        The pilot project is Ummanu, whose adapter declares its own `broad_check`, so the card
        is claimed on a contract its owner wrote down. It used to be dispatched on the default an
        adapter that declared nothing inherited; that default is gone, and silence is now the
        `broad_check_not_declared` refusal covered by the shape loop above.
        """
        self._watch_the_preflight()
        self.start_dispatcher()

        claimed = self.tick()

        self.assertEqual(claimed["step"], "claim")
        self.assertEqual(self.reader.show(CARD_REF)["state"], "in_progress")
        self.assertEqual(self.host.prepared, [CARD_REF])
        self.assertIsNone(self.catalog.broad_check_state, "the fixture answered `fit`")
        self.assertEqual(
            [state for _, state, _ in self.asked_while],
            ["ready", "in_progress"],
            "asked before the claim, exactly as a refusal is — and asked again after it, when\n"
            "the task packet renders the exact broad-check command the contract names\n"
            "(issue:8b39e60e4df361c6138e). The question is offline and cheap by construction —\n"
            "a binding and the adapter beside it, no workspace and no process — and the second\n"
            "ask is what stopped the packet printing a placeholder the worker had to guess at.",
        )

    def test_an_undecidable_contract_issues_the_card_and_says_so_by_name(self) -> None:
        """AC6, the third state: `undecidable` is a decision with a name, not a silence.

        A relative interpreter is resolved from the candidate workspace, which does not exist at
        preflight. The observer settled that this resolves in favour of the documented
        compatibility promise rather than of saving the round: the card is issued, and the side
        that will hold the tree answers the question there. What is asserted here is that the
        dispatcher reaches that outcome through the named state — the same path a `fit` takes —
        and not through a branch that lets an unanswered question pass as approval.
        """
        cases = {
            UNDECIDABLE_RELATIVE_INTERPRETER: "resolved from the candidate workspace",
            UNDECIDABLE_NO_REGISTERED_PROJECT: "no registered project",
            UNDECIDABLE_PROJECT_UNAVAILABLE: "could not be read",
        }
        for index, (question, detail) in enumerate(cases.items()):
            with self.subTest(question=question):
                if index:
                    self.tearDown()
                    self.setUp()
                self.catalog.broad_check_state = ContractVerdict.as_undecidable(question, "ummanu", detail)
                self._watch_the_preflight()
                self.start_dispatcher()

                claimed = self.tick()

                self.assertEqual(claimed["step"], "claim", "the card goes to work")
                self.assertEqual(self.reader.show(CARD_REF)["state"], "in_progress")
                self.assertEqual(self.host.prepared, [CARD_REF])
                self.assertNotIn("contract_refusal", claimed)
                self.assertEqual(
                    self.reader.show(CARD_REF)["state"],
                    "in_progress",
                    "no card is blocked on a question nobody was in a position to answer",
                )
                self.assertEqual([state for _, state, _ in self.asked_while], ["ready", "in_progress"])

    def test_an_unreadable_contract_state_is_never_a_default_allow(self) -> None:
        """The hole this card kept re-growing: "nothing came back, so the card may go".

        There is no such branch left. The dispatcher's decision is exhaustive over the three named
        states, and a verdict it does not recognise stops the pass instead of being waved through.
        """
        self.start_dispatcher()
        self.catalog.broad_check_state = ContractVerdict(state="who-knows", adapter="ummanu")

        with self.assertRaises(HostError) as caught:
            self.tick()

        self.assertIn("who-knows", str(caught.exception))
        self.assertEqual(self.reader.show(CARD_REF)["state"], "ready", "not claimed either")
        self.assertEqual(self.host.prepared, [])

    def test_a_worker_bringup_this_cards_own_checkout_broke_stays_a_task_outcome(self) -> None:
        """The other half: a checkout this card's claim recorded and that is no longer there is not
        an infrastructure excuse, and it blocks exactly as it always did."""
        self.start_dispatcher()
        self.host.fail_prepare_error = HostError(
            "resume workspace is missing", bring_up_cause=CAUSE_WORKSPACE_CONTRACT
        )

        blocked = self.tick()

        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["failure_class"], FAILURE_CLASS_TASK)
        self.assertEqual(blocked["failure_cause"], CAUSE_WORKSPACE_CONTRACT)
        task = self.reader.show("ummanu-510")
        self.assertEqual(task["state"], "blocked")
        self.assertIn("dispatcher bring-up failed", task["comments"][-1]["body"])
        self.assertTrue(task["comments"][-1]["body"].endswith(blocked["failure_reason"]))
        transition = self._blocked_transition()
        self.assertEqual(bring_up_failure_class(transition["request_id"]), FAILURE_CLASS_TASK)
        self.assertIn("bringup-blocked", transition["request_id"])
        self.assertNotIn("infrastructure", transition["request_id"])
        self.assertEqual(transition["data"]["terminal_taxonomy"]["blocked_reason"], "task_contract")

    def test_a_reviewer_bringup_that_never_came_up_is_the_same_infrastructure_outcome(self) -> None:
        """The reviewer's hold over a green candidate stays, and past its ceiling the outcome is
        classified by the very call the worker path makes."""
        limit = self._bound_review_infra_retries(2)
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.host.fail_review_error = HostError("orca terminal split failed: terminal_exited")

        for attempt in range(limit - 1):
            held = self.tick()
            self.assertEqual(held["action"], "review-infrastructure-retry")
            self.assertEqual(held["failure_class"], FAILURE_CLASS_INFRASTRUCTURE)
            self.assertEqual(held["attempts"], attempt + 1)
        blocked = self.tick()

        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["failure_class"], FAILURE_CLASS_INFRASTRUCTURE)
        self.assertEqual(blocked["failure_cause"], CAUSE_HOST_UNAVAILABLE)
        self.assertEqual(blocked["bring_up"]["stage"], "review")
        self.assertEqual(blocked["bring_up"]["head"], "reviewer")
        task = self.reader.show("ummanu-510")
        self.assertEqual(task["state"], "blocked")
        self.assertTrue(task["comments"][-1]["body"].endswith(blocked["failure_reason"]))
        self.assertIn(f"class={FAILURE_CLASS_INFRASTRUCTURE}", task["comments"][-1]["body"])
        self.assertEqual(
            bring_up_failure_class(self._blocked_transition()["request_id"]),
            FAILURE_CLASS_INFRASTRUCTURE,
        )
        # Past the ceiling the reviewer is not launched again either.
        self.assertEqual(self.host.calls.count("start_review"), limit)

    def test_a_reviewer_bringup_over_a_broken_checkout_is_a_task_outcome_and_is_not_held(self) -> None:
        """A green candidate is held over infrastructure, not over a card whose own bring-up
        contract is broken: relaunching a reviewer cannot repair that, so it blocks at once."""
        self._bound_review_infra_retries(3)
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.host.fail_review_error = HostError(
            "review workspace is not a registered worktree of the project repo",
            bring_up_cause=CAUSE_WORKSPACE_CONTRACT,
        )

        blocked = self.tick()

        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["failure_class"], FAILURE_CLASS_TASK)
        self.assertEqual(blocked["failure_cause"], CAUSE_WORKSPACE_CONTRACT)
        task = self.reader.show("ummanu-510")
        self.assertEqual(task["state"], "blocked")
        self.assertTrue(task["comments"][-1]["body"].endswith(blocked["failure_reason"]))
        transition = self._blocked_transition()
        self.assertEqual(bring_up_failure_class(transition["request_id"]), FAILURE_CLASS_TASK)
        self.assertNotIn("infrastructure", transition["request_id"])
        self.assertEqual(self.host.calls.count("start_review"), 1)
        self.assertEqual(transition["data"]["terminal_taxonomy"]["blocked_reason"], "task_contract")
