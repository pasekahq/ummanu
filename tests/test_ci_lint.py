"""Candidate lint covers the whole tree of the exact candidate commit."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.ci_lint import candidate_base
from tests.support.git import git


class CandidateLintTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        git(self.root, "init", "-b", "main")
        git(self.root, "config", "user.name", "Test")
        git(self.root, "config", "user.email", "test@example.invalid")
        (self.root / "scripts").mkdir()
        shutil.copy(
            Path(__file__).resolve().parents[1] / "scripts/ci_lint.py", self.root / "scripts/ci_lint.py"
        )
        self.base = self.commit()

    def commit(self):
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "fixture")
        return git(self.root, "rev-parse", "HEAD")

    def run_lint(self, head):
        return subprocess.run(
            [sys.executable, str(self.root / "scripts/ci_lint.py"), "--candidate-sha", head],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_a_finding_in_a_file_the_candidate_did_not_change_fails(self):
        self.assertEqual(self.run_lint(self.base).returncode, 0)
        (self.root / "old debt.py").write_text("missing_name\n")
        self.commit()
        (self.root / "README.md").write_text("documentation\n")
        result = self.run_lint(self.commit())
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("F821", result.stdout)
        self.assertIn("old debt.py", result.stdout)

    def test_a_pin_that_disagrees_with_the_installed_ruff_fails(self):
        (self.root / "pyproject.toml").write_text('[tool.ruff]\nrequired-version = "==0.0.1"\n')
        refused = self.run_lint(self.commit())
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("Required version", refused.stderr)

    def test_a_checkout_that_differs_from_the_candidate_fails_closed(self):
        (self.root / "README.md").write_text("new head\n")
        self.commit()
        for candidate in (self.base, "HEAD"):
            with self.subTest(candidate=candidate):
                result = self.run_lint(candidate)
                self.assertEqual(result.returncode, 1)
                self.assertIn("Cannot run candidate lint", result.stderr)

    def test_manual_run_and_zero_push_base_compare_to_candidate_parent(self):
        (self.root / "new.py").write_text("pass\n")
        head = self.commit()
        for base in ("", "0" * 40):
            with self.subTest(base=base):
                self.assertEqual(candidate_base(self.root, base, head), self.base)
