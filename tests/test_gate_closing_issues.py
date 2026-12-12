"""The `Fixes` lines a GitHub gate writes into a card's pull request for the Issues the card closes.

Scripted gh answers and an in-memory Issue reader; no GitHub call is made.
"""

from __future__ import annotations

import unittest

from tests.support.fakes.gate import github_fixture
from ummanu.board.models import EntityKind, GitHubIssueLink, Issue
from ummanu.dispatch import gate, gate_pr
from ummanu.kernel.errors import TaskError


class _Issues:
    """Issues by ref, read the way the dispatcher's board host reads them."""

    def __init__(self, *issues: Issue) -> None:
        self.issues = {issue.ref: issue for issue in issues}
        self.reads: list[str] = []

    def read(self, kind: EntityKind, ref: str) -> Issue:
        if kind is not EntityKind.ISSUE:
            raise AssertionError(f"the gate read a {kind}, not an Issue")
        self.reads.append(ref)
        if ref not in self.issues:
            raise TaskError("not_found", "issue was not found", 2)
        return self.issues[ref]


def _issue(ref: str, link: str | None) -> Issue:
    return Issue(ref, f"Issue {ref}", "product:acme", github_issue=GitHubIssueLink.parse(link) if link else None)


class ClosingIssueFixesTests(unittest.TestCase):
    def _opened_body(self, task: dict, issues: _Issues) -> str:
        """The body of the pull request the gate opens for `task`, on a repository named `org/repo`."""
        host, _task, record, _sha = github_fixture()
        host.answers.update({"gate pr list": (0, "[]", ""), "gate pr create": (0, "", "")})
        host.issue_reader = issues
        result = gate._github_gate(host, task, record, "/fixture", "main", ["tests"])
        self.assertEqual(result.status, "green")
        (create,) = [args for args, label, _cwd, _project in host.calls if label == "gate pr create"]
        return create[create.index("--body") + 1]

    def _card(self, ref: str, *closes: str) -> dict:
        card = {"ref": ref, "project": "p", "title": "Gate", "sprint": "sprint:7"}
        if closes:
            card["closes_issues"] = list(closes)
        return card

    def _unmarked_body(self, ref: str) -> str:
        return gate_pr._pr_body(self._card(ref), f"pipeline/{ref}", "a" * 40, ["tests"])

    def test_a_link_in_the_pull_requests_repository_is_fixes_hash_n(self) -> None:
        issues = _Issues(_issue("issue:one", "ORG/Repo#12"))

        body = self._opened_body(self._card("p-1", "issue:one"), issues)

        self.assertEqual(body, self._unmarked_body("p-1").replace("\n\nCard:", "\n\nFixes #12\n\nCard:"))
        self.assertEqual(issues.reads, ["issue:one"])

    def test_a_link_in_another_repository_names_it(self) -> None:
        body = self._opened_body(self._card("p-1", "issue:one"), _Issues(_issue("issue:one", "acme/lib#3")))

        self.assertTrue(body.endswith("pass.\n\nFixes acme/lib#3\n\nCard: `p-1`"), body)

    def test_two_closing_issues_give_two_lines_in_repository_and_number_order(self) -> None:
        issues = _Issues(_issue("issue:one", "org/repo#40"), _issue("issue:two", "acme/lib#9"),
                         _issue("issue:three", "org/repo#5"))

        body = self._opened_body(self._card("p-1", "issue:one", "issue:two", "issue:three"), issues)

        self.assertTrue(
            body.endswith("pass.\n\nFixes acme/lib#9\nFixes #5\nFixes #40\n\nCard: `p-1`"), body
        )

    def test_a_sibling_card_of_the_sprint_without_the_mark_gets_no_closing_keyword(self) -> None:
        issues = _Issues(_issue("issue:one", "org/repo#12"))
        self._opened_body(self._card("p-1", "issue:one"), issues)

        sibling = self._opened_body(self._card("p-2"), issues)

        self.assertEqual(sibling, self._unmarked_body("p-2"))
        self.assertNotIn("Fixes", sibling)
        self.assertNotIn("Refs", sibling)
        self.assertEqual(issues.reads, ["issue:one"])

    def test_a_closing_issue_without_a_link_adds_nothing(self) -> None:
        body = self._opened_body(self._card("p-1", "issue:bare"), _Issues(_issue("issue:bare", None)))

        self.assertEqual(body, self._unmarked_body("p-1"))

    def test_a_failed_issue_read_fails_the_gate_before_a_pull_request_is_written(self) -> None:
        host, _task, record, _sha = github_fixture()
        host.answers.update({"gate pr list": (0, "[]", ""), "gate pr create": (0, "", "")})
        host.issue_reader = _Issues()

        with self.assertRaises(TaskError):
            gate._github_gate(host, self._card("p-1", "issue:gone"), record, "/fixture", "main", ["tests"])

        self.assertNotIn("gate pr create", host.events)
        self.assertNotIn("gate pr view", host.events)


if __name__ == "__main__":
    unittest.main()
