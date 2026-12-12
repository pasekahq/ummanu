"""`task create --closes-issue`: which Issues a card may be marked as closing, and how the mark reads back."""

from __future__ import annotations

from tests.fakes.sprints import SprintFixture
from tests.observer_identity import as_observer
from ummanu.sprint_observer import head_choice
from ummanu.tasks import TaskError, TaskReader, TaskWriter


class CardClosingIssueTests(SprintFixture):
    """A sprint declaring `issue:open`, over the seed's closed `issue:done` and other-product `issue:foreign`."""

    def setUp(self) -> None:
        super().setUp()
        self.sprint_ref = self.writer.create(
            role="po",
            actor="operator",
            goal="close the open issue",
            reference="sprint:closing",
            product="ummanu",
            issues=["issue:open"],
            projects=["ummanu"],
            observer=head_choice("codex-observer"),
        )["sprint"]["ref"]
        self.tasks = TaskWriter(self.client, data_dir=self.tmp.name)  # type: ignore[arg-type]

    def _create(self, *closes: str, request_id: str) -> dict:
        with as_observer(self.sprint_ref):
            return self.tasks.create(
                role="observer",
                actor="observer",
                project="ummanu",
                task_type="code",
                title="complete the issue",
                target="ready",
                sprint=self.sprint_ref,
                closes_issues=list(closes),
                request_id=request_id,
            )["task"]

    def test_a_marked_card_shows_the_issues_it_closes_and_its_sibling_shows_none(self) -> None:
        marked = self._create("issue:open", request_id="marked")
        sibling = self._create(request_id="sibling")

        reader = TaskReader(self.client)  # type: ignore[arg-type]
        self.assertEqual(reader.show(marked["ref"])["closes_issues"], ["issue:open"])
        self.assertNotIn("closes_issues", reader.show(sibling["ref"]))

    def test_an_issue_that_is_missing_closed_or_outside_the_sprint_is_refused_with_nothing_written(self) -> None:
        for ref, reason in (
            ("issue:missing", "does not exist"),
            ("issue:done", "is closed"),
            ("issue:foreign", "not among the issues of sprint:closing"),
        ):
            with self.subTest(ref=ref):
                before = self.persisted_record_count(self.client)

                with self.assertRaisesRegex(TaskError, reason) as refused:
                    self._create("issue:open", ref, request_id=f"refused-{ref}")

                self.assertEqual(refused.exception.exit_code, 2)
                self.assertEqual(self.persisted_record_count(self.client), before)
