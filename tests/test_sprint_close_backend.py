"""What a sprint close, a reopen and a product archive leave on PostgreSQL and in the reservation index."""

from __future__ import annotations

import contextlib
import threading
from pathlib import Path
from unittest import mock

from tests.fakes.sprints import KEEP_THE_ISSUE_OPEN, SprintFixture, drop_cards
from ummanu.board.sprint_protocol import reservations
from ummanu.board.sql_cards import SqlCardClient
from ummanu.dispatch import ownership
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


class SprintCloseLockOrderTests(SprintFixture):
    """A close beside another writer. Each case has its own time limit: the defect was a silent hang."""

    CARD = "ummanu-12"

    def setUp(self) -> None:
        super().setUp()
        self.ref = self._create(goal="ship")["sprint"]["ref"]
        self.arrange_card_sprint(self.CARD, self.ref)
        self.other = SqlCardClient(self.client.credentials, Path(self.tmp.name))
        self.addCleanup(self.other.close)
        self.cards = TaskWriter(self.other, data_dir=self.tmp.name)

    def close(self, decisions: dict | None = None) -> dict:
        return self.writer.close(
            role="po",
            actor="po",
            reference=self.ref,
            decisions=decisions or drop_cards(self.CARD),
            request_id="close",
        )

    def move(self, target: str = "blocked") -> dict:
        return self.cards.move(
            role="po",
            actor="po",
            reference=self.CARD,
            target=target,
            reason="waits",
            sprint_override=True,
            sprint_override_reason="test",
            request_id="move",
        )

    def create(self, **fields: str) -> dict:
        return self.cards.create(
            role="po",
            actor="po",
            project="ummanu",
            task_type="code",
            title="Late",
            sprint=self.ref,
            sprint_override=True,
            sprint_override_reason="test",
            request_id="late",
            **fields,
        )

    def start(self, work) -> tuple[threading.Thread, list]:
        """Run `work` on its own thread; its result or refusal is the one entry of the list."""
        outcome: list = []

        def run() -> None:
            try:
                outcome.append(work())
            except TaskError as exc:
                outcome.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, outcome

    def finish(self, *threads: threading.Thread) -> None:
        for thread in threads:
            thread.join(15)
        self.assertEqual([thread.is_alive() for thread in threads], [False] * len(threads), "deadlock")

    @contextlib.contextmanager
    def stopped_at(self, owner: object, name: str):
        """Stop the first call of `owner.name` until the block ends; yields the event of its arrival."""
        arrived, resume, real = threading.Event(), threading.Event(), getattr(owner, name)

        def stop(*args, **kwargs):
            if not arrived.is_set():
                arrived.set()
                resume.wait(15)
            return real(*args, **kwargs)

        with mock.patch.object(owner, name, stop):
            try:
                yield arrived
            finally:
                resume.set()

    def beside(self, owner: object, name: str, first, second) -> tuple[object, object]:
        """`first` stops at `owner.name`, `second` starts and waits, `first` goes on; both results."""
        with self.stopped_at(owner, name) as arrived:
            one, first_outcome = self.start(first)
            self.assertTrue(arrived.wait(15))
            two, second_outcome = self.start(second)
            two.join(1)
            self.assertTrue(two.is_alive(), f"the second writer did not wait: {second_outcome}")
        self.finish(one, two)
        return first_outcome[0], second_outcome[0]

    def test_a_close_waits_for_a_move_that_holds_its_card_and_sees_the_result(self) -> None:
        moved, closed = self.beside(self.cards.board_host, "transition", self.move, self.close)
        self.assertEqual(moved["task"]["state"], "blocked")
        event = self.writer.audit.committed_event("close")
        self.assertEqual(event["payload"]["targets"]["remaining_states"], {self.CARD: "blocked"})
        self.assertEqual(closed["disposed_tasks"], [self.CARD])

    def test_a_close_waits_for_a_write_that_holds_its_issue(self) -> None:
        store = ProductIssueStore(self.other, data_dir=self.tmp.name, instance=self.writer.instance)
        decisions = {**drop_cards(self.CARD), "issues": RESOLVED["issues"]}
        edited, closed = self.beside(
            store,
            "_host_mutation",
            lambda: store.update_priority(
                reference="issue:open", priority="P0", reason="urgent", actor="po", request_id="priority"
            ),
            lambda: self.close(decisions),
        )
        self.assertEqual(edited["priority"], "P0")
        self.assertEqual(closed["closed_issues"], ["issue:open"])

    def test_a_card_created_during_a_close_is_refused_and_leaves_nothing(self) -> None:
        closed, refusal = self.beside(self.writer, "_run_close", self.close, self.create)
        self.assertEqual(closed["sprint"]["status"], "closed")
        self.assertEqual(getattr(refusal, "code", refusal), "closed")
        self.assertEqual(self.client._query("SELECT 1 FROM requests WHERE request_id = 'late'"), [])
        self.assertEqual(self.client._query("SELECT 1 FROM tasks WHERE title = 'Late'"), [])

    def test_a_close_counts_the_card_that_was_being_created(self) -> None:
        created, refusal = self.beside(self.cards, "_create_backend", self.create, self.close)
        self.assertIn(created["task"]["ref"], refusal.message)
        self.assertEqual(self.sprint(self.ref)["status"], "open")
        reference = created["task"]["ref"]
        self.assertEqual(
            self.close(drop_cards(self.CARD, reference))["disposed_tasks"], sorted([self.CARD, reference])
        )

    def test_a_create_that_names_a_live_card_waits_for_its_move(self) -> None:
        moved, refusal = self.beside(
            self.cards.board_host,
            "transition",
            self.move,
            lambda: TaskWriter(self.client, data_dir=self.tmp.name).create(
                role="po",
                actor="po",
                project="ummanu",
                task_type="code",
                title="Taken",
                reference=self.CARD,
                request_id="taken",
            ),
        )
        self.assertEqual(moved["task"]["state"], "blocked")
        self.assertIn("already claimed", refusal.message)

    def test_a_close_whose_card_stays_locked_is_refused_and_stops_no_other_write(self) -> None:
        with (
            mock.patch.object(ownership, "BOARD_LOCK_WAIT", 2.0),
            ownership.reference_lock(Path(self.tmp.name), self.CARD),
        ):
            thread, outcome = self.start(self.close)
            thread.join(0.5)
            self.cards.comment(role="po", actor="po", reference=self.CARD, body="A note.")
            self.assertTrue(thread.is_alive(), outcome)
            self.finish(thread)
        self.assertEqual(outcome[0].code, "backend_unavailable")
        self.assertIn(self.CARD, outcome[0].message)
        self.assertEqual(self.sprint(self.ref)["status"], "open")
        self.assertEqual(self.close()["sprint"]["status"], "closed")

    def test_a_close_that_waits_for_the_cleanup_journal_says_the_store_was_busy(self) -> None:
        with (
            mock.patch.object(ownership, "BOARD_LOCK_WAIT", 0.2),
            ownership.ownership_lock(Path(self.tmp.name)),
        ):
            thread, outcome = self.start(self.close)
            self.finish(thread)
        self.assertEqual(outcome[0].code, "backend_unavailable")
        self.assertEqual(self.close()["sprint"]["status"], "closed")

    def test_an_open_transaction_gives_up_on_a_locked_card(self) -> None:
        def move_inside() -> dict:
            with self.other.transaction():
                return self.move()

        with (
            mock.patch.object(ownership, "BOARD_LOCK_WAIT", 0.2),
            ownership.reference_lock(Path(self.tmp.name), self.CARD),
        ):
            thread, outcome = self.start(move_inside)
            self.finish(thread)
        self.assertEqual(outcome[0].code, "backend_unavailable")
        self.assertEqual(self.client._query("SELECT 1 FROM requests WHERE request_id = 'move'"), [])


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
