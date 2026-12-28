"""The dispatcher's GitHub issue claims: sprints mark the GitHub issues of their Issues as taken and free.

A scripted `gh` that records every call and an in-memory board; no GitHub call is made.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ummanu.board.models import EntityKind, GitHubIssueLink, Issue
from ummanu.dispatch.github_issue_claims import CLAIMS_KEY, reconcile_github_issue_claims
from ummanu.dispatch.types import HostError
from ummanu.kernel.errors import TaskError

SPRINT = "sprint:7"
ISSUE = "issue:aa11"
CHECKOUT = "/srv/checkouts/widgets"
CLAIM_TEXT = "In progress in sprint sprint:7 (agent factory); please pick another issue."
RELEASE_TEXT = "Released: sprint sprint:7 closed without a fix; this issue is free again."


class _GitHub:
    """`gh` over one repository: assignees and comments per issue number, every call recorded."""

    def __init__(self, repository: str = "acme/widgets") -> None:
        self.repository = repository
        self.calls: list[list[str]] = []
        self.assigned: set[int] = set()
        self.comments: dict[int, list[str]] = {}
        self.refusing: set[str] = set()

    def run_capture(self, args: list[str], label: str, *, cwd: Path | None = None) -> subprocess.CompletedProcess:
        self.calls.append(list(args))
        verb = " ".join(args[1:3])
        if verb in self.refusing:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 403: Resource not accessible by integration")
        if verb == "repo view":
            if cwd != Path(CHECKOUT):
                raise HostError(f"repo view ran in {cwd}")
            return subprocess.CompletedProcess(args, 0, self.repository + "\n", "")
        if verb == "api --paginate":
            number = int(args[3].split("/")[-2])
            return subprocess.CompletedProcess(args, 0, "".join(f"{body}\n" for body in self.comments.get(number, [])), "")
        number = int(args[3])
        if verb == "issue edit":
            (self.assigned.add if args[6] == "--add-assignee" else self.assigned.discard)(number)
        elif verb == "issue comment":
            self.comments.setdefault(number, []).append(args[args.index("--body") + 1])
        else:
            raise AssertionError(f"unexpected gh call {args}")
        return subprocess.CompletedProcess(args, 0, "", "")

    def writes(self) -> list[list[str]]:
        return [call for call in self.calls if call[1:3] in (["issue", "edit"], ["issue", "comment"])]


class _Issues:
    def __init__(self) -> None:
        self.issues: dict[str, Issue] = {}

    def add(self, ref: str, link: str | None) -> None:
        self.issues[ref] = Issue(ref, f"Issue {ref}", "product:acme", github_issue=GitHubIssueLink.parse(link) if link else None)

    def read(self, kind: EntityKind, ref: str) -> Issue:
        assert kind is EntityKind.ISSUE
        return self.issues[ref]


class _Sprints:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.failing: TaskError | None = None

    def add(self, ref: str, issues: list[str], *, reservations: list[str], status: str = "open") -> None:
        self.rows[ref] = {"ref": ref, "status": status, "issues": issues, "reservations": reservations}

    def list(self, *, statuses: set[str]) -> list[dict[str, Any]]:
        if self.failing is not None:
            raise self.failing
        return [dict(row) for row in self.rows.values() if row["status"] in statuses]


class _Catalog:
    def __init__(self, opted: set[str]) -> None:
        self.opted = opted

    def github_issue_claims(self, project: str) -> bool:
        return project in self.opted

    def binding(self, project: str) -> dict[str, Any]:
        return {"id": project, "repo": CHECKOUT}


class _Cards:
    def __init__(self) -> None:
        self.cards: list[dict[str, Any]] = []

    def list(self, *, sprint: str, states: set[str], include_archived: bool) -> list[dict[str, Any]]:
        assert include_archived
        return [card for card in self.cards if card["sprint"] == sprint and card["state"] in states]


class GitHubIssueClaimTests(unittest.TestCase):
    def setUp(self) -> None:
        self.github = _GitHub()
        self.issues = _Issues()
        self.sprints = _Sprints()
        self.cards = _Cards()
        self.catalog = _Catalog({"widgets"})
        self.github.issue_reader = self.issues
        self.runtime = SimpleNamespace(sprints=self.sprints, catalog=self.catalog, host=self.github, reader=self.cards)
        self.payload: dict[str, Any] = {}
        self.issues.add(ISSUE, "acme/widgets#12")
        self.sprints.add(SPRINT, [ISSUE], reservations=["widgets"])

    def tick(self) -> list[dict[str, Any]]:
        return reconcile_github_issue_claims(self.runtime, self.payload)

    def close(self, status: str = "closed") -> None:
        self.sprints.rows[SPRINT]["status"] = status

    def test_a_project_that_has_not_opted_in_makes_no_gh_call(self) -> None:
        self.catalog.opted.clear()
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.github.calls, [])

    def test_an_issue_without_a_link_makes_no_gh_call(self) -> None:
        self.issues.add(ISSUE, None)
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.github.calls, [])

    def test_a_link_to_another_repository_is_not_claimed_and_is_judged_once(self) -> None:
        self.issues.add(ISSUE, "acme/other#3")
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.github.writes(), [])
        calls = len(self.github.calls)
        self.tick()
        self.assertEqual(len(self.github.calls), calls)

    def test_an_open_sprint_claims_once_and_a_second_tick_calls_nothing(self) -> None:
        [outcome] = self.tick()

        self.assertEqual(
            (outcome["status"], outcome["step"], outcome["sprint"], outcome["issue"], outcome["action"]),
            ("ok", "github-issue-claims", SPRINT, ISSUE, "claimed"),
        )
        self.assertEqual(self.github.assigned, {12})
        self.assertIn(["gh", "issue", "edit", "12", "--repo", "acme/widgets", "--add-assignee", "@me"], self.github.calls)
        [comment] = self.github.comments[12]
        self.assertTrue(comment.startswith(CLAIM_TEXT))
        self.assertIn(SPRINT, comment.removeprefix(CLAIM_TEXT))
        calls = len(self.github.calls)
        self.assertEqual(self.tick(), [])
        self.assertEqual(len(self.github.calls), calls)

    def test_a_marker_already_on_the_issue_suppresses_the_post_after_a_lost_payload(self) -> None:
        self.tick()
        self.payload.clear()

        self.tick()

        self.assertEqual(len(self.github.comments[12]), 1)
        self.assertEqual(sum(call[1:3] == ["issue", "comment"] for call in self.github.calls), 1)

    def test_a_sprint_closed_without_a_done_closing_card_releases_once_and_leaves_the_key(self) -> None:
        self.tick()
        self.cards.cards.append({"ref": "widgets-1", "sprint": SPRINT, "state": "in_progress", "closes_issues": [ISSUE]})
        self.close()

        [outcome] = self.tick()

        self.assertEqual((outcome["status"], outcome["action"], outcome["issue"]), ("ok", "released", ISSUE))
        self.assertEqual(self.github.assigned, set())
        self.assertIn(["gh", "issue", "edit", "12", "--repo", "acme/widgets", "--remove-assignee", "@me"], self.github.calls)
        _claim, release = self.github.comments[12]
        self.assertTrue(release.startswith(RELEASE_TEXT))
        self.assertNotIn(SPRINT, self.payload[CLAIMS_KEY])
        calls = len(self.github.calls)
        self.assertEqual(self.tick(), [])
        self.assertEqual(len(self.github.calls), calls)

    def test_a_done_card_closing_the_issue_releases_nothing(self) -> None:
        self.tick()
        self.cards.cards.append({"ref": "widgets-1", "sprint": SPRINT, "state": "done", "closes_issues": [ISSUE]})
        self.close()
        writes = len(self.github.writes())

        self.assertEqual(self.tick(), [])

        self.assertEqual(len(self.github.writes()), writes)
        self.assertEqual(self.github.assigned, {12})
        self.assertNotIn(SPRINT, self.payload[CLAIMS_KEY])

    def test_a_stopped_sprint_keeps_its_claim(self) -> None:
        self.tick()
        self.close("stopped")
        calls = len(self.github.calls)

        self.assertEqual(self.tick(), [])

        self.assertEqual(len(self.github.calls), calls)
        self.assertEqual(self.github.assigned, {12})
        self.assertIn(SPRINT, self.payload[CLAIMS_KEY])

    def assert_the_second_sprint_holds_the_issue_until_it_closes(self) -> None:
        self.assertEqual(self.github.assigned, {12})
        self.assertFalse(any(body.startswith("Released:") for body in self.github.comments[12]))
        self.assertEqual(set(self.payload[CLAIMS_KEY]), {"sprint:8"})
        self.sprints.rows["sprint:8"]["status"] = "closed"

        [outcome] = self.tick()

        self.assertEqual((outcome["action"], outcome["sprint"]), ("released", "sprint:8"))
        self.assertEqual(self.github.assigned, set())

    def test_closing_a_stopped_sprint_keeps_an_issue_a_later_sprint_holds(self) -> None:
        self.tick()
        self.close("stopped")
        self.sprints.add("sprint:8", [ISSUE], reservations=["widgets"])
        self.tick()
        self.close()

        self.assertEqual(self.tick(), [])

        self.assert_the_second_sprint_holds_the_issue_until_it_closes()

    def test_a_sprint_closed_and_another_opened_between_two_ticks_keep_the_issue(self) -> None:
        for newest_first in (False, True):
            with self.subTest(newest_first=newest_first):
                self.setUp()
                self.tick()
                self.close()
                self.sprints.add("sprint:8", [ISSUE], reservations=["widgets"])
                if newest_first:
                    self.sprints.rows = dict(reversed(self.sprints.rows.items()))

                [outcome] = self.tick()

                self.assertEqual((outcome["action"], outcome["sprint"]), ("claimed", "sprint:8"))
                self.assert_the_second_sprint_holds_the_issue_until_it_closes()

    def test_an_issue_whose_next_claim_never_succeeds_is_still_released(self) -> None:
        self.tick()
        self.close()
        self.sprints.add("sprint:8", [ISSUE], reservations=["widgets"])
        self.github.refusing.add("issue edit")
        self.assertEqual([outcome["status"] for outcome in self.tick()], ["degraded"])
        self.assertEqual(self.github.assigned, {12})
        self.github.refusing.clear()
        self.sprints.rows["sprint:8"]["status"] = "closed"

        self.assertEqual([outcome["action"] for outcome in self.tick()], ["released"])

        self.assertEqual(self.github.assigned, set())
        self.assertEqual(self.payload[CLAIMS_KEY], {})

    def test_closing_a_sprint_keeps_an_issue_a_stopped_sprint_holds(self) -> None:
        self.sprints.add("sprint:8", [ISSUE], reservations=["widgets"])
        self.tick()
        self.sprints.rows["sprint:8"]["status"] = "stopped"
        self.close()

        self.assertEqual(self.tick(), [])

        self.assert_the_second_sprint_holds_the_issue_until_it_closes()

    def test_a_gh_refusal_degrades_naming_the_issue_and_a_later_tick_completes_the_claim(self) -> None:
        self.issues.add("issue:bb22", "acme/widgets#13")
        self.sprints.rows[SPRINT]["issues"] = [ISSUE, "issue:bb22"]
        self.github.refusing.add("issue comment")

        outcomes = self.tick()

        self.assertEqual(
            [(o["status"], o["step"], o["sprint"], o["issue"]) for o in outcomes],
            [("degraded", "github-issue-claims", SPRINT, ISSUE), ("degraded", "github-issue-claims", SPRINT, "issue:bb22")],
        )
        self.assertIn("HTTP 403", outcomes[0]["reason"])
        self.assertEqual(self.github.assigned, {12, 13})
        self.github.refusing.clear()

        self.assertEqual([o["action"] for o in self.tick()], ["claimed", "claimed"])

        self.assertEqual([len(self.github.comments[n]) for n in (12, 13)], [1, 1])
        self.assertEqual(sum(call[1:3] == ["issue", "edit"] for call in self.github.calls), 2)

    def test_a_refused_release_is_retried_by_a_later_tick(self) -> None:
        self.tick()
        self.close()
        self.github.refusing.add("issue edit")

        [outcome] = self.tick()

        self.assertEqual((outcome["status"], outcome["sprint"], outcome["issue"]), ("degraded", SPRINT, ISSUE))
        self.assertEqual(self.github.assigned, {12})
        self.github.refusing.clear()
        [outcome] = self.tick()
        self.assertEqual(outcome["action"], "released")
        self.assertEqual(self.github.assigned, set())

    def test_one_failing_sprint_does_not_hide_another_sprints_claim(self) -> None:
        self.sprints.add("sprint:8", ["issue:cc33"], reservations=["widgets"])
        self.issues.add("issue:cc33", "acme/widgets#14")
        del self.issues.issues[ISSUE]

        outcomes = self.tick()

        self.assertEqual([(o["status"], o["sprint"]) for o in outcomes], [("degraded", SPRINT), ("ok", "sprint:8")])
        self.assertEqual(self.github.assigned, {14})

    def test_an_unreadable_sprint_list_is_a_degraded_outcome_not_an_exception(self) -> None:
        self.sprints.failing = TaskError("backend_error", "sprint board did not answer", 1)
        [outcome] = self.tick()
        self.assertEqual((outcome["status"], outcome["step"]), ("degraded", "github-issue-claims"))
        self.assertEqual(self.github.calls, [])


class GitHubIssueClaimsPolicyTests(unittest.TestCase):
    def catalog(self, policy: str) -> Any:
        from tests.head_registry import write_installed_pair
        from ummanu.dispatch.host import InstanceCatalog

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        instance = root / "instance"
        (instance / "projects").mkdir(parents=True)
        (instance / "instance.yaml").write_text(
            f"version: 1\nname: claims\ndata_dir: {root / 'data'}\n"
            "offsite:\n  instance_remote: git@example.invalid:x/y.git\nhost:\n  unit_prefix: ummanu-\n",
            encoding="utf-8",
        )
        write_installed_pair(
            instance,
            "resources:\n  sub:\n    account: account\nprofiles:\n  head:\n    resource: sub\n    adapter: claude\n"
            "role_defaults:\n  new_card: head\n",
        )
        (instance / "projects" / "widgets.yaml").write_text(
            f"id: widgets\nrepo: {root / 'repo'}\nadapter: widgets\nenabled: true\ndefault_branch: main\n{policy}",
            encoding="utf-8",
        )
        return InstanceCatalog(instance / "instance.yaml")

    def test_a_binding_opts_in_with_policy_github_issue_claims(self) -> None:
        self.assertTrue(self.catalog("policy:\n  github_issue_claims: true\n").github_issue_claims("widgets"))

    def test_an_absent_field_is_off(self) -> None:
        self.assertFalse(self.catalog("").github_issue_claims("widgets"))


if __name__ == "__main__":
    unittest.main()
