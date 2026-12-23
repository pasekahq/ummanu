"""Closing the pull requests of a cancelled card, over a real cleanup journal and scripted gh answers."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests.support.fakes.gate import ScriptedGateHost
from ummanu.dispatch.card_pull_request import close_card_pull_requests
from ummanu.dispatch.cleanup_journal import CleanupJournal

BRANCH = "pipeline/p-1"
TASK = {"id": 1, "ref": "p-1", "project": "p"}
SILENCE = (1, "", "error connecting to api.example.invalid")


class _Host(ScriptedGateHost):
    mode = "real"

    def __init__(self, answers, *, ci: str = "github") -> None:
        super().__init__(answers)
        self.timeouts: list[float | None] = []
        self.catalog = SimpleNamespace(
            binding=lambda project: {"repo": f"/repos/{project}"},
            adapter=lambda project: {"validation": {"ci": ci}},
        )

    def run_capture(self, args, label, *, cwd=None, timeout=None):
        self.timeouts.append(timeout)
        return super().run_capture(args, label, cwd=cwd)


def _view(state: str = "OPEN", head: str = BRANCH, fork: bool = False) -> tuple[int, str, str]:
    return 0, json.dumps({"state": state, "headRefName": head, "isCrossRepository": fork}), ""


class CardPullRequestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def attempt(self, attempt_id: str, number: int | None = None, *, ref: str = "p-1") -> None:
        record = {"attempt_id": attempt_id, "worker": "w", "workspace": f"/work/{ref}"}
        if number is not None:
            record["gate_pr_authorship"] = {"number": number, "digest": "d", "sent": "s"}
        CleanupJournal(self.data_dir).remember({**TASK, "id": ref, "ref": ref}, record)

    def close(self, host: _Host, *, successor: str = "", reason: str = "The plan changed.") -> list[dict]:
        return close_card_pull_requests(
            self.data_dir, TASK, lambda: SimpleNamespace(host=host), successor=successor, reason=reason
        )

    def test_the_recorded_pull_request_is_closed_with_the_reason_and_its_branch_kept(self) -> None:
        self.attempt("a1", 7)
        self.attempt("other", 8, ref="p-2")
        host = _Host({"cancel pr view": _view(), "cancel pr close": (0, "", "")})

        closed = self.close(
            host, successor="p-3", reason="Split, see /home/dev/notes.md and issue:abc123 for why."
        )

        self.assertEqual(closed, [{"number": 7, "branch": BRANCH, "state": "closed"}])
        view, close = (args for args, _label, _cwd, _project in host.calls)
        self.assertEqual(view[:4], ["gh", "pr", "view", "7"])
        self.assertEqual(close[:5], ["gh", "pr", "close", "7", "--comment"])
        self.assertEqual(
            close[5:],
            [
                (
                    "Card `p-1` was superseded by `p-3`, so this pull request is closed unmerged. "
                    "Branch `pipeline/p-1` is kept.\n\nSplit, see <path> and (internal ref) for why."
                )
            ],
        )
        self.assertEqual({cwd for _args, _label, cwd, _project in host.calls}, {Path("/repos/p")})
        self.assertNotIn(None, host.timeouts)

    def test_a_repeat_leaves_a_settled_pull_request_as_it_is(self) -> None:
        self.attempt("a1", 7)
        for state in ("CLOSED", "MERGED"):
            with self.subTest(state=state):
                host = _Host({"cancel pr view": _view(state)})
                self.assertEqual(self.close(host), [{"number": 7, "branch": BRANCH, "state": state.lower()}])

    def test_a_number_whose_head_is_not_the_card_branch_is_not_touched(self) -> None:
        self.attempt("a1", 7)
        for view in (_view(head="feature"), _view(fork=True)):
            with self.subTest(view=view):
                host = _Host({"cancel pr view": view})
                [left] = self.close(host)
                self.assertEqual((left["number"], left["state"]), (7, "not_closed"))
                self.assertEqual(host.events, ["cancel pr view"])

    def test_each_failure_names_the_pull_request_left_open(self) -> None:
        self.attempt("a1", 7)
        self.attempt("a2", 9)
        for answers, said in (
            ({"cancel pr view": SILENCE}, "error connecting"),
            (
                {"cancel pr view": _view(), "cancel pr close": (1, "", "GraphQL: Resource not accessible")},
                "not accessible",
            ),
            ({"cancel pr view": (0, "not json", "")}, "Expecting value"),
        ):
            with self.subTest(said=said):
                left = self.close(_Host(answers))
                self.assertEqual(
                    [(one["number"], one["state"]) for one in left], [(7, "not_closed"), (9, "not_closed")]
                )
                self.assertIn(said, left[0]["reason"])

        def broken():
            raise ValueError("instance config is unreadable")

        left = close_card_pull_requests(self.data_dir, TASK, broken, successor="", reason="r")
        self.assertEqual([one["number"] for one in left], [7, 9])
        self.assertIn("unreadable", left[0]["reason"])

    def test_an_open_pull_request_the_gate_has_no_record_of_is_named_and_not_closed(self) -> None:
        self.attempt("a1")
        host = _Host({"gate pr list": (0, '[{"number":12,"baseRefName":"main"}]', "")})
        [left] = self.close(host)
        self.assertEqual((left["number"], left["state"]), (12, "not_closed"))
        self.assertEqual(host.events, ["gate pr list"])

        self.assertEqual(self.close(_Host({"gate pr list": (0, "[]", "")})), [])
        [unknown] = self.close(_Host({"gate pr list": SILENCE}))
        self.assertEqual(
            (unknown["number"], unknown["branch"], unknown["state"]), (None, BRANCH, "not_closed")
        )

    def test_a_card_that_never_had_a_workspace_or_a_github_gate_asks_github_nothing(self) -> None:
        host = _Host({}, ci="local")
        self.assertEqual(self.close(host), [])
        self.attempt("a1")
        self.assertEqual(self.close(host), [])
        self.assertEqual(host.events, [])


if __name__ == "__main__":
    unittest.main()
