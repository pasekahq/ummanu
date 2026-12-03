"""`successor_choice`: the CLI, model and effort a successor PO session opens with."""

from __future__ import annotations

import unittest

from ummanu.po.models import successor_choice

MODELS = {"claude": ("claude-opus-5-5",), "codex": ("gpt-6-astra", "gpt-6-sol")}
EFFORTS = {"claude": ("high", "low"), "codex": ("medium", "high")}


class SuccessorChoiceTest(unittest.TestCase):
    def test_an_offered_model_and_effort_are_kept(self) -> None:
        self.assertEqual(
            successor_choice(("codex", "gpt-6-sol", "high"), MODELS, EFFORTS), ("codex", "gpt-6-sol", "high")
        )

    def test_a_model_taken_off_the_list_gives_way_to_the_first_offered_for_its_cli(self) -> None:
        self.assertEqual(
            successor_choice(("claude", "fable", "high"), MODELS, EFFORTS), ("claude", "claude-opus-5-5", "high")
        )
        self.assertEqual(
            successor_choice(("codex", "gpt-5.6-terra", "high"), MODELS, EFFORTS), ("codex", "gpt-6-astra", "high")
        )

    def test_a_cli_with_no_model_left_gives_way_to_the_form_default(self) -> None:
        models = {"claude": (), "codex": ("gpt-6-astra",)}
        self.assertEqual(
            successor_choice(("claude", "fable", "low"), models, EFFORTS), ("codex", "gpt-6-astra", "medium")
        )

    def test_no_model_anywhere_is_none(self) -> None:
        self.assertIsNone(successor_choice(("claude", "fable", "high"), {"claude": (), "codex": ()}, EFFORTS))

    def test_no_previous_session_takes_the_form_default(self) -> None:
        self.assertEqual(successor_choice(None, MODELS, EFFORTS), ("claude", "claude-opus-5-5", "high"))


if __name__ == "__main__":
    unittest.main()
