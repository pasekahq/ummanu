"""What a sprint close, a reopen and a product archive leave on PostgreSQL and in the reservation index."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest import mock

from tests.fakes.sprints import KEEP_THE_ISSUE_OPEN, SprintFixture
from ummanu.board.sprint_protocol import reservations
from ummanu.board.sql_cards import SqlCardClient
from ummanu.product_issues import ProductIssueStore
from ummanu.sprint_observer import head_choice
from ummanu.sprints import active_sprint_projects
from ummanu.tasks import TaskError, TaskWriter

RESOLVED = {"issues": [{"ref": "issue:open", "verdict": "resolved", "reason": "shipped"}], "cards": []}
DROP_CARDS = {"issues": KEEP_THE_ISSUE_OPEN["issues"], "cards": []}


class SprintCloseBackendTests(SprintFixture):
    def setUp(self) -> None:
        super().setUp()
        self.ref = self._create(goal="ship")["sprint"]["ref"]

    def close(self, request_id: str, decisions: dict = DROP_CARDS) -> dict:
        return self.writer.close(
            role="po", actor="po", reference=self.ref, decisions=decisions, request_id=request_id
        )

    def reopen(self, request_id: str) -> dict:
        return self.writer.reopen(
            role="po",
            actor="po",
            reference=self.ref,
            request_id=request_id,
            observer=head_choice("codex-observer"),
        )

    def test_the_close_after_a_reopen_replaces_the_stored_decision(self) -> None:
        self.close("first")
        self.reopen("again")
        self.close("second", RESOLVED)
        stored = self.client._query(
            "SELECT verdict, reason, request_id FROM sprint_decisions WHERE sprint_ref = %s", (self.ref,)
        )
        self.assertEqual([tuple(row) for row in stored], [("resolved", "shipped", "second")])

    def test_a_rolled_back_close_leaves_the_project_reserved(self) -> None:
        with (
            mock.patch.object(self.writer, "_close_result", side_effect=OSError("store lost")),
            self.assertRaisesRegex(TaskError, "rolled back"),
        ):
            self.close("lost")
        self.assertEqual(self.writer.reader.show(self.ref)["status"], "open")
        self.assertEqual(active_sprint_projects(self.tmp.name), {"ummanu": [self.ref]})
        self.close("closed")
        self.assertEqual(active_sprint_projects(self.tmp.name), {})

    def test_an_open_sprint_is_indexed_even_when_nothing_runs_after_the_commit(self) -> None:
        self.close("closed")
        with mock.patch.object(self.client, "after_commit"):
            self.reopen("reopened")
        self.assertEqual(active_sprint_projects(self.tmp.name), {"ummanu": [self.ref]})

    def test_a_write_over_an_unreadable_index_leaves_the_rebuild_to_the_guard(self) -> None:
        (Path(self.tmp.name) / reservations._GUARD_INDEX).write_text("not json", encoding="utf-8")
        self.writer.comment(role="po", actor="po", reference=self.ref, body="A note.")
        self.assertFalse(reservations.sprint_guard_index_initialized(self.tmp.name))
        guard = TaskWriter(self.client, data_dir=self.tmp.name)
        self.assertEqual(guard.open_sprints_reserving("ummanu"), [self.ref])

    def test_a_close_that_cannot_write_the_index_stands_and_the_next_guard_releases_the_project(self) -> None:
        with mock.patch.object(reservations, "_write_guard_index", side_effect=OSError("disk full")):
            self.close("closed")
        self.assertEqual(self.writer.reader.show(self.ref)["status"], "closed")
        self.assertEqual(active_sprint_projects(self.tmp.name), {"ummanu": [self.ref]})
        guard = TaskWriter(self.client, data_dir=self.tmp.name)
        self.assertEqual(guard.open_sprints_reserving("ummanu"), [])
        self.assertEqual(active_sprint_projects(self.tmp.name), {})


class ProductArchiveBackendTests(SprintFixture):
    def setUp(self) -> None:
        super().setUp()
        self.store = self.store_over(self.client)

    def store_over(self, client: SqlCardClient) -> ProductIssueStore:
        return ProductIssueStore(client, data_dir=self.tmp.name, instance=self.writer.instance)

    def other_store(self) -> ProductIssueStore:
        client = SqlCardClient(self.client.credentials, Path(self.tmp.name))
        self.addCleanup(client.close)
        return self.store_over(client)

    def archive(self, store: ProductIssueStore) -> None:
        store.archive_product(product_id="ummanu", reason="merged", actor="po", request_id="archive")

    def file_issue(self, store: ProductIssueStore) -> None:
        store.create_issue(
            product="ummanu",
            issue_kind="bug",
            priority="P2",
            title="Late",
            description="",
            actor="po",
            request_id="late",
        )

    def settle_issues(self) -> None:
        for issue in self.store.list_issues(product="ummanu"):
            self.store.close_issue(reference=issue["ref"], reason="wont_do", actor="po")

    def meanwhile(self, first, second) -> list[str]:
        """Run `second` on its own connection while `first` stands uncommitted; answer its refusal."""
        refusals: list[str] = []

        def attempt() -> None:
            try:
                second(other)
            except TaskError as exc:
                refusals.append(exc.message)

        other = self.other_store()
        thread = threading.Thread(target=attempt, daemon=True)
        with self.client.transaction():
            first(self.store)
            thread.start()
            thread.join(0.5)
            self.assertTrue(thread.is_alive(), "the second write did not wait for the first")
        thread.join(20)
        self.assertFalse(thread.is_alive())
        return refusals

    def test_an_archived_product_takes_no_reopened_issue_and_no_sprint(self) -> None:
        self.settle_issues()
        self.archive(self.store)
        with self.assertRaisesRegex(TaskError, "archived"):
            self.store.reopen_issue(reference="issue:open", reason="again", actor="po")
        self.assertTrue(self.store.show_issue("issue:open")["closed"])
        with self.assertRaisesRegex(TaskError, "archived"):
            self._create(goal="late")

    def test_an_archive_sees_the_issue_that_was_being_filed(self) -> None:
        self.settle_issues()
        [refusal] = self.meanwhile(self.file_issue, self.archive)
        self.assertIn("1 open issue", refusal)
        self.assertFalse(self.store.show_product("ummanu")["closed"])

    def test_an_issue_filed_during_an_archive_is_refused(self) -> None:
        self.settle_issues()
        [refusal] = self.meanwhile(self.archive, self.file_issue)
        self.assertIn("requires an active Product", refusal)
        self.assertEqual(self.store.list_issues(product="ummanu"), [])
