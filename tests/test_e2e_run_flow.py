"""Where the two e2e placements differ while they name a run and open its wait card."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest import mock

from ummanu.board.e2e_record import E2eRun, E2eState
from ummanu.dispatch import e2e_after_merge, e2e_stage
from ummanu.dispatch.types import HostError

INTENT = datetime(2026, 1, 2, 3, 0, tzinfo=UTC)
SHA = "a" * 40
MOVED = "b" * 40
RUN_URL = "https://github.com/example-org/app/actions/runs/7"
FOUND = {"id": 7, "html_url": RUN_URL, "created_at": "2026-01-02T03:01:00Z", "head_sha": SHA}


class RunFlowFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.now = self.enterContext(mock.patch.object(e2e_stage, "utcnow", return_value=INTENT))
        self.matching = self.enterContext(mock.patch.object(e2e_stage, "matching_runs", return_value=[FOUND]))
        self.head = self.enterContext(mock.patch.object(e2e_stage, "run_head_sha", return_value=SHA))
        self.declared = self.enterContext(mock.patch.object(e2e_after_merge, "declared_e2e"))
        self.declared.return_value = SimpleNamespace(dispatch_id_input="")
        self.runtime = mock.Mock(owner="dispatcher")
        self.writer = self.runtime.writer
        self.writer.create.return_value = {"task": {"ref": "app-9"}}
        self.runtime.reader.show.return_value = {"ref": "app-1"}
        self.runtime.sprints.show.return_value = {"status": "open"}

    def run_record(self, **fields: Any) -> E2eRun:
        return E2eRun(
            dispatch_id="app-1-e2e-1-ab",
            sha=SHA,
            repo="example-org/app",
            branch="pipeline/app-1",
            workflow="e2e.yml",
            intent_at="2026-01-02T03:00:00Z",
            deadline="2h",
            git_ref="e2e/app-1",
            charged_to="sprint:2",
            covered=[{"ref": "app-0", "merge_sha": MOVED}, {"ref": "app-1", "merge_sha": SHA}],
            **fields,
        )

    def before_merge(self, run: E2eRun, *, minutes: float = 6, dispatch_id_input: str = "") -> Any:
        self.now.return_value = INTENT + timedelta(minutes=minutes)
        declaration: Any = SimpleNamespace(dispatch_id_input=dispatch_id_input)
        return e2e_stage._identify(
            self.runtime, {"ref": "app-1"}, "attempt-1", E2eState(runs=[run]), run, declaration, step="review"
        )

    def after_merge(self, run: E2eRun, *, minutes: float = 6) -> Any:
        self.now.return_value = INTENT + timedelta(minutes=minutes)
        return e2e_after_merge._identify(self.runtime, "app", "app-1", E2eState(), run)

    def writes(self) -> list[str]:
        return [call[0] for call in self.writer.method_calls]


class IdentifyDifferenceTests(RunFlowFixture):
    def test_the_settle_window_opens_at_the_intent_or_at_the_branch_s_creation(self) -> None:
        self.assertIsNone(self.before_merge(self.run_record(git_ref_at="2026-01-02T03:04:00Z")))
        self.assertEqual(self.matching.call_args.kwargs["since"], INTENT)

        waiting = self.after_merge(self.run_record(git_ref_at="2026-01-02T03:04:00Z"))
        self.assertEqual(waiting["recovery_settles_at"], "2026-01-02T03:09:00Z")
        self.assertIsNone(self.after_merge(self.run_record()), "no recorded creation reads as the intent")

    def test_the_run_is_looked_up_on_the_card_s_branch_or_on_the_dispatcher_s(self) -> None:
        for identify, branch in ((self.before_merge, "pipeline/app-1"), (self.after_merge, "e2e/app-1")):
            with self.subTest(branch=branch):
                run = self.run_record()
                identify(run)
                self.assertEqual(self.matching.call_args.kwargs["branch"], branch)
                self.assertIn(f"run of e2e.yml on {branch} at {SHA}", run.recovery_rule)

    def test_the_pending_outcome_names_the_attempt_or_the_project(self) -> None:
        fields = {
            "status": "ok",
            "pilot_ref": "app-1",
            "sha": SHA,
            "dispatch_id": "app-1-e2e-1-ab",
            "recovery_settles_at": "2026-01-02T03:05:00Z",
        }
        self.assertEqual(
            self.before_merge(self.run_record(), minutes=1),
            {**fields, "step": "review", "attempt_id": "attempt-1", "action": "e2e-identifying"},
        )
        self.assertEqual(
            self.after_merge(self.run_record(), minutes=1),
            {**fields, "step": "e2e-after-merge", "project": "app", "action": "e2e-after-merge-identifying"},
        )

    def test_the_title_rule_comes_from_the_caller_or_from_a_fresh_declaration(self) -> None:
        self.before_merge(self.run_record(), dispatch_id_input="sid")
        self.assertEqual(self.matching.call_args.kwargs["dispatch_id"], "app-1-e2e-1-ab")
        self.declared.assert_not_called()

        for declaration, dispatch_id in (
            (SimpleNamespace(dispatch_id_input="sid"), "app-1-e2e-1-ab"),
            (None, ""),
        ):
            self.declared.return_value = declaration
            self.after_merge(self.run_record())
            self.assertEqual(self.matching.call_args.kwargs["dispatch_id"], dispatch_id)

    def test_an_unreadable_after_merge_declaration_is_a_failed_lookup(self) -> None:
        self.declared.side_effect = HostError("adapter unreadable")

        self.assertNotIn(
            "error", self.after_merge(self.run_record(), minutes=1), "not read before the lookup"
        )
        self.assertEqual(self.after_merge(self.run_record())["error"], "adapter unreadable")
        self.assertIsNone(self.after_merge(self.run_record(run_id=7)), "not read for a run GitHub named")

    def test_a_recovered_run_is_announced_in_each_placement_s_words_and_request_id(self) -> None:
        for identify, opening, request_id in (
            (self.before_merge, "E2E run", "dispatcher-e2e-recovered-app-1-e2e-1-ab"),
            (self.after_merge, "After-merge e2e run", "dispatcher-e2e-am-recovered-app-1-e2e-1-ab"),
        ):
            with self.subTest(opening=opening):
                run = self.run_record()
                identify(run)
                said = self.writer.comment.call_args.kwargs
                self.assertEqual(said["request_id"], request_id)
                self.assertEqual(
                    said["body"],
                    f"{opening} {RUN_URL} was identified by recovery, not by GitHub's dispatch answer "
                    f"(that answer was lost): {run.recovery_rule}.",
                )

    def test_a_confirmed_after_merge_run_is_marked_on_covered_cards_before_the_last_write(self) -> None:
        self.before_merge(self.run_record())
        self.assertEqual(self.writes(), ["record_e2e_state", "comment", "record_e2e_state"])

        self.writer.reset_mock()
        self.after_merge(self.run_record())
        self.assertEqual(
            self.writes(),
            [
                "record_after_merge_run",
                "comment",
                "record_after_merge_mark",
                "record_after_merge_mark",
                "record_after_merge_run",
            ],
        )
        marks = [call.kwargs for call in self.writer.record_after_merge_mark.call_args_list]
        self.assertEqual([mark["reference"] for mark in marks], ["app-0", "app-1"])
        self.assertEqual({mark["changes"]["run_url"] for mark in marks}, {RUN_URL})


class ClosedRunTests(RunFlowFixture):
    def assert_closed(self, run: E2eRun, reason: str, *, after_merge: bool) -> None:
        self.assertEqual(run.closing_reason, reason)
        action = "e2e-am-closed" if after_merge else "e2e-blocked"
        self.assertEqual(run.closing, f"dispatcher-{action}-app-1-e2e-1-ab")
        self.assertEqual(run.acted, not after_merge, "an after-merge run still has its cards to requeue")
        self.assertEqual(self.writes(), ["record_after_merge_run" if after_merge else "record_e2e_state"])
        self.writer.reset_mock()

    def test_several_matches(self) -> None:
        self.matching.return_value = [{**FOUND, "id": 8, "html_url": ""}, FOUND]
        listed = f"{RUN_URL} (created 2026-01-02T03:01:00Z), 8 (created 2026-01-02T03:01:00Z)"
        self.before_merge(run := self.run_record())
        self.assert_closed(
            run,
            "The e2e run dispatched at 2026-01-02T03:00:00Z for `aaaaaaaaaaaa` cannot be told apart: 2 `e2e.yml` "
            f"workflow_dispatch runs on `pipeline/app-1` at that SHA were created since: {listed}. GitHub's "
            "answer naming the run was lost, so none is taken as this candidate's e2e result, and nothing is "
            "dispatched again.",
            after_merge=False,
        )
        self.after_merge(run := self.run_record())
        self.assert_closed(
            run,
            "The after-merge e2e run dispatched at 2026-01-02T03:00:00Z on `e2e/app-1` cannot be told apart: 2 "
            f"`e2e.yml` workflow_dispatch runs at `aaaaaaaaaaaa` were created since: {listed}. None is taken as "
            "its result, and nothing is dispatched again.",
            after_merge=True,
        )

    def test_no_match_within_the_window(self) -> None:
        self.matching.return_value = []
        for identify, noun, at, branch in (
            (self.before_merge, "e2e run", "03:00:00", "pipeline/app-1"),
            (self.after_merge, "after-merge e2e run", "03:01:00", "e2e/app-1"),
        ):
            with self.subTest(noun=noun):
                run = self.run_record(git_ref_at="2026-01-02T03:01:00Z", dispatch_detail="unconfirmed: 502")
                identify(run, minutes=60)
                self.assert_closed(
                    run,
                    f"The {noun} dispatched at 2026-01-02T{at}Z for `aaaaaaaaaaaa` (dispatch id "
                    f"`app-1-e2e-1-ab`) could not be identified: no `e2e.yml` workflow_dispatch run on `{branch}` "
                    "at that SHA was found within 15 minutes (unconfirmed: 502). Nothing was dispatched a second "
                    "time.",
                    after_merge=identify == self.after_merge,
                )

    def test_a_run_on_another_sha(self) -> None:
        self.head.return_value = MOVED
        self.before_merge(run := self.run_record(run_id=7, run_url=RUN_URL))
        self.assert_closed(
            run,
            f"The e2e run {RUN_URL} ran on `bbbbbbbbbbbb`, not on the candidate `aaaaaaaaaaaa`: `pipeline/app-1` "
            "moved between the dispatch and the run. It is not accepted as this candidate's e2e result.",
            after_merge=False,
        )
        self.after_merge(run := self.run_record(run_id=7, run_url=RUN_URL))
        self.assert_closed(
            run,
            f"The after-merge e2e run {RUN_URL} ran on `bbbbbbbbbbbb`, not on the target `aaaaaaaaaaaa`: "
            "`e2e/app-1` moved between the dispatch and the run. It is not attached to the covered cards.",
            after_merge=True,
        )


class WaitCardDifferenceTests(RunFlowFixture):
    def created(self) -> dict[str, Any]:
        return self.writer.create.call_args.kwargs

    def before_merge_wait(self, **task: Any) -> dict[str, Any]:
        run = self.run_record(run_url=RUN_URL)
        e2e_stage._create_wait(self.runtime, {"ref": "app-1", "project": "app", **task}, E2eState(), run)
        self.assertEqual(run.wait_ref, "app-9")
        return self.created()

    def after_merge_wait(self) -> dict[str, Any]:
        run = self.run_record(run_url=RUN_URL)
        e2e_after_merge._create_wait(self.runtime, "app", "app-1", E2eState(), run)
        self.assertEqual(run.wait_ref, "app-9")
        return self.created()

    def test_the_card_says_which_run_it_waits_for_and_shares_everything_else(self) -> None:
        before = self.before_merge_wait()
        self.assertEqual(self.writes(), ["create", "record_e2e_state"])
        self.writer.reset_mock()
        self.runtime.sprints.show.return_value = {"status": "closed"}
        after = self.after_merge_wait()
        self.assertEqual(self.writes(), ["create", "record_after_merge_run"])

        self.assertEqual(before.pop("title"), "E2E run e2e.yml for app-1 @ aaaaaaaaaaaa")
        self.assertEqual(
            before.pop("description"),
            f"The dispatcher's e2e stage waits here for the `e2e.yml` run it dispatched on `pipeline/app-1` @ `{SHA}` "
            "for app-1 (dispatch id `app-1-e2e-1-ab`). Its result returns to app-1, whose e2e record names this card.",
        )
        self.assertEqual(after.pop("title"), "E2E after merge: e2e.yml on app @ aaaaaaaaaaaa")
        self.assertEqual(
            after.pop("description"),
            f"The dispatcher waits here for the after-merge `e2e.yml` run it dispatched on `e2e/app-1` @ `{SHA}` "
            "(dispatch id `app-1-e2e-1-ab`), covering app-0, app-1. Its result returns to app-1, the newest covered "
            "card, whose e2e record names this card.",
        )
        self.assertEqual(before, after)
        self.assertEqual(before["request_id"], "dispatcher-e2e-wait-app-1-e2e-1-ab")
        self.assertEqual(before["wait"], {"run": RUN_URL, "deadline": "2h", "returns": ["card:app-1"]})

    def test_the_sprint_is_the_card_s_own_or_the_open_one_that_paid(self) -> None:
        self.assertEqual(self.before_merge_wait(sprint="sprint:1")["sprint"], "sprint:1")
        self.assertEqual(self.after_merge_wait()["sprint"], "sprint:2")
        self.runtime.sprints.show.return_value = {"status": "closed"}
        self.assertEqual(self.after_merge_wait()["sprint"], "")

    def test_a_candidate_s_dod_item_goes_with_its_sprint(self) -> None:
        self.assertEqual(self.before_merge_wait(sprint="sprint:1", dod_item="d1")["dod_item"], "d1")
        self.assertNotIn("dod_item", self.before_merge_wait(dod_item="d1"))


if __name__ == "__main__":
    unittest.main()
