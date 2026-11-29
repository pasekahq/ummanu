"""The targeted review round's packet, read from real git history after a base-only move."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from ummanu.dispatch import release_lifecycle
from ummanu.dispatch.gate_receipt import mint_gate_receipt
from ummanu.dispatch.host import CommandHostRuntime
from ummanu.dispatch.host_runtime.packets import REVIEW_PROMPT_LINE_BUDGET
from ummanu.dispatch.launch import REVIEW_ROLE
from ummanu.dispatch.state import DispatcherRecord
from ummanu.dispatch.types import HostError

LINES = "".join(f"line {n}\n" for n in range(12))


def git(repo: Path, *args: str, check: bool = True) -> str:
    completed = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=check)
    return completed.stdout.strip()


def commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "--quiet", "-m", message)
    return git(repo, "rev-parse", "HEAD")


class _Catalog:
    def integration_base(self, project: str, override: str | None) -> str:
        return "main"

    def adapter(self, project: str) -> dict:
        return {"validation": {"ci": "local", "command": "true"}}

    def broad_check_verdict(self, project: str) -> object:
        raise HostError("no broad check is declared for the sample project")


class TargetedReviewPacketTests(unittest.TestCase):
    """A card branch reviewed green, then main merged into it; the packet is the next round's input."""

    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git(root, "init", "--quiet", "--bare", "-b", "main", str(root / "origin.git"))
        self.card = self._clone(root, "card")
        self.main = self._clone(root, "main-writer")
        commit(self.card, {".github/workflows/ci.yml": LINES, "README.md": LINES}, "seed")
        git(self.card, "push", "--quiet", "origin", "main")
        git(self.card, "checkout", "--quiet", "-b", "pipeline/sample-1")
        git(self.main, "pull", "--quiet", "origin", "main")
        self.host = CommandHostRuntime(
            _Catalog(), root / "data", mode="real",  # type: ignore[arg-type]
            audit=SimpleNamespace(events=lambda _ref: []),
        )
        self.task = {"ref": "sample-1", "project": "sample", "type": "code", "description": "card"}
        self.record = DispatcherRecord(
            worker="worker", workspace=str(self.card), handle="worker", head="codex", review_head="reviewer",
            attempt_id="attempt-1", comment_baseline=0, review_baseline=0, state="ci", claimed_at=0,
        )

    def _clone(self, root: Path, name: str) -> Path:
        git(root, "clone", "--quiet", str(root / "origin.git"), str(root / name))
        git(root / name, "config", "user.name", "Test")
        git(root / name, "config", "user.email", "test@example.invalid")
        return root / name

    def review_green(self, files: dict[str, str]) -> None:
        self.record.review_commit = commit(self.card, files, "card change")

    def main_moves(self, files: dict[str, str]) -> None:
        commit(self.main, files, "main change")
        git(self.main, "push", "--quiet", "origin", "main")
        git(self.card, "fetch", "--quiet", "origin")

    def merge_main(self) -> str:
        """Start merging origin/main into the card branch; the caller resolves and commits."""
        return git(self.card, "merge", "--no-ff", "--no-commit", "origin/main", check=False)

    def commit_merge(self) -> str:
        git(self.card, "add", "-A")
        git(self.card, "commit", "--quiet", "--no-edit")
        return git(self.card, "rev-parse", "HEAD")

    def targeted_packet(self) -> tuple[str, str]:
        """The post-review outcome at HEAD and, for `targeted_review`, the round's reviewer document."""
        head = git(self.card, "rev-parse", "HEAD")
        receipt = mint_gate_receipt(
            validated_sha=head, base_sha=git(self.card, "rev-parse", "origin/main"), gate_mode="local",
            required_checks=[{"name": "local", "conclusion": "SUCCESS"}], check_set_identity="true",
        )
        outcome = release_lifecycle.review_outcome(SimpleNamespace(host=self.host), self.task, self.record, receipt)
        assert outcome is not None
        self.assertEqual(outcome.kind, "targeted_review", outcome)
        self.record.targeted_review = {"reviewed_sha": outcome.reviewed_sha, "label": outcome.label()}
        return outcome.label(), self.host._review_prompt(self.task, "attempt-1", 2, record=self.record)

    def test_a_clean_merge_into_both_card_files_gives_main_and_card_diffs_and_no_resolution(self) -> None:
        self.review_green({".github/workflows/ci.yml": "card\n" + LINES, "README.md": "card\n" + LINES})
        self.main_moves({".github/workflows/ci.yml": LINES + "main\n", "README.md": LINES + "main\n"})
        self.merge_main()
        head = self.commit_merge()

        label, document = self.targeted_packet()

        self.assertEqual(label, "targeted review: paths_changed:2")
        self.assertIn("Round: targeted review: paths_changed:2", document)
        self.assertIn(f"git diff {self.record.review_commit} {head}", document)
        self.assertIn("git diff $(git merge-base HEAD origin/main) HEAD", document)
        main_diff, card_diff = document.split("(b) the card's diff on the new base", 1)
        self.assertIn("+main", main_diff.split("(a) main's diff", 1)[1])
        self.assertNotIn("+card", main_diff.split("(a) main's diff", 1)[1])
        self.assertIn("+card", card_diff)
        self.assertNotIn("(c) resolution diff", document)
        self.assertNotIn("## Re-review packet", document)

    def test_a_hand_resolved_conflict_puts_the_resolution_diff_in_the_packet(self) -> None:
        self.review_green({"README.md": "card\n"})
        self.main_moves({"README.md": "main\n"})
        self.assertIn("CONFLICT", self.merge_main())
        (self.card / "README.md").write_text("card and main\n", encoding="utf-8")
        merge = self.commit_merge()

        label, document = self.targeted_packet()

        self.assertEqual(label, f"targeted review: merge_not_clean:{merge}")
        resolution = document.split(f"(c) resolution diff of merge {merge}", 1)[1]
        self.assertIn("-<<<<<<<", resolution)
        self.assertIn("+card and main", resolution)

    def test_an_evil_merge_is_not_clean_and_its_extra_edit_is_in_the_resolution_diff(self) -> None:
        self.review_green({"work.txt": "card\n"})
        self.main_moves({"base.txt": "base\n"})
        self.merge_main()
        (self.card / "README.md").write_text(LINES + "slipped in by the merge\n", encoding="utf-8")
        merge = self.commit_merge()

        label, document = self.targeted_packet()

        self.assertEqual(label, f"targeted review: merge_not_clean:{merge}")
        resolution = document.split(f"(c) resolution diff of merge {merge}", 1)[1]
        self.assertIn("+slipped in by the merge", resolution)

    def test_diffs_over_the_line_budget_go_to_the_evidence_file_and_the_prompt_keeps_stat_and_path(self) -> None:
        self.review_green({"work.txt": "card\n"})
        self.main_moves({"big.txt": "".join(f"big {n}\n" for n in range(REVIEW_PROMPT_LINE_BUDGET))})
        self.merge_main()
        self.commit_merge()

        _label, document = self.targeted_packet()

        evidence = self.host._prompt_document_path(REVIEW_ROLE, "sample-1", 2).with_suffix(".evidence.md")
        self.assertLessEqual(len(document.splitlines()), REVIEW_PROMPT_LINE_BUDGET)
        self.assertIn(f"The full diffs are in {evidence}", document)
        self.assertIn("big.txt", document)
        self.assertNotIn(f"+big {REVIEW_PROMPT_LINE_BUDGET - 1}", document)
        self.assertIn(f"+big {REVIEW_PROMPT_LINE_BUDGET - 1}", evidence.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
