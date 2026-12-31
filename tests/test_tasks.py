from __future__ import annotations

import contextlib
import hashlib
import inspect
import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

from tests.fakes.tasks import empty_seed, open_sprint, reader_seed, writer_seed
from tests.observer_identity import as_observer
from tests.retired_board import RETIRED_STORE
from tests.sql_backend_fixtures import CardStoreCase, ensure_sprint_row
from ummanu import tasks
from ummanu.board import sprint_dod
from ummanu.board.card_transitions import CARD_TRANSITIONS, CardTransitionForbidden
from ummanu.board.completion_evidence import po_completion_record
from ummanu.board.estimate import DEFAULT_ESTIMATE_MINUTES
from ummanu.board.host import TransitionRequest
from ummanu.board.models import Actor, EntityKind, RelatedRefs
from ummanu.board.sql_audit import SqlTaskAudit
from ummanu.board.steward_reports import StewardReportBoard
from ummanu.board.task_protocol import creation
from ummanu.board.transitions import TRANSITIONS
from ummanu.cli import main
from ummanu.data import export_board, init_layout
from ummanu.dispatch.state import claim_mismatch
from ummanu.restore import import_normalized_board
from ummanu.sprint_observer import none_choice
from ummanu.tasks import _STATE_BY_COLUMN, TaskError, TaskReader, TaskWriter, specification_revision


class BoardFixture:
    """The board as a fixture, in the card client's own vocabulary.

    Every helper here speaks either the card client's own protocol — the one `TaskReader` and
    `TaskWriter` speak to the store — or the reader's normalized card. None of them reaches into
    a fake's rows, its metadata map or its RPC log, which is what used to pin ninety writer cases
    to one implementation (a fixture-only list that tests/test_tasks_sql_backend.py once kept).

    `self.rpc` is the transport log, and it is the test's own rather than a fake's: it records
    what the product asked the *client interface* for.  That makes it truthful, but it does not
    make it the right thing to assert: **where the fact is an effect, assert the
    effect.**  A refused write is `assertBoardUnchanged`, a scrubbed comment is the comment the
    reader returns, an archive is the card reading as closed — each is stronger than a call count.
    A count survives only where the claim *is* the absence of a call and no state distinguishes
    it; there are five such cases and each says so at the assertion.  A wire behaviour — the batch
    log below, the order two writes were issued in — is not a subject here.
    """

    #: Neither client selects a card by the project id; both take it because the RPC carries one.
    PROJECT_ID = 7

    #: The methods that change the board.  "Does not write" is asserted against these.
    WRITE_METHODS = (
        "createTask",
        "updateTask",
        "moveTaskPosition",
        "saveTaskMetadata",
        "createComment",
        "closeTask",
        "addSwimlane",
    )

    def record_board_calls(self) -> None:
        """Wrap the client's own entry point, so the log is the product's calls and not a fake's."""
        self.rpc: list[tuple[str, dict]] = []
        #: The client's own entry point, before the log wraps it.  The fixture's arranging calls
        #: go through this one, so `self.rpc` holds the product's transport and only that.
        self._board = self.client.call

        def call(method: str, /, **params: object) -> object:
            self.rpc.append((method, dict(params)))
            return self._board(method, **params)

        self.client.call = call  # type: ignore[method-assign]

        self.rpc_batches: list[list[tuple[str, dict]]] = []
        batched = self.client.call_batch

        def call_batch(calls):
            batch = [(method, dict(params)) for method, params in calls]
            self.rpc_batches.append(batch)
            return batched(batch)

        self.client.call_batch = call_batch  # type: ignore[method-assign]

    # --- transport ------------------------------------------------------------------

    def board_calls(self, method: str) -> list[dict]:
        return [params for name, params in self.rpc if name == method]

    def board_call_count(self, method: str) -> int:
        return len(self.board_calls(method))

    def board_writes(self) -> list[str]:
        return [name for name, _params in self.rpc if name in self.WRITE_METHODS]

    @contextlib.contextmanager
    def _off_the_record(self):
        """A fixture read the transport log does not see.

        `self.rpc` answers "what did the *product* ask the client for", and a case that asserts
        it saw no call at all must not be defeated by the assertion's own read.
        """
        rpc, batches = self.rpc, self.rpc_batches
        self.rpc, self.rpc_batches = [], []
        try:
            yield
        finally:
            self.rpc, self.rpc_batches = rpc, batches

    # --- reading the card through the product's own read path ------------------------

    def board_snapshot(self) -> dict[str, dict]:
        """Every card the board holds, live and archived, as `TaskReader` returns it.

        The effect-shaped answer to "nothing was written": a refused operation leaves this
        equal to what it was, and any write at all — a column, a metadata key, a comment, a new
        card — changes it.  Stronger than counting the calls that did not happen, and true or
        false on either backend by construction.
        """
        with self._off_the_record():
            return self.board_read().restore_snapshot()

    def assertBoardUnchanged(self, before: dict[str, dict]) -> None:
        self.assertEqual(self.board_snapshot(), before)

    def board_read(self) -> TaskReader:
        raise NotImplementedError

    def card(self, reference: str) -> dict:
        return self.board_read().show(reference)

    def card_state(self, reference: str) -> str:
        return str(self.card(reference)["state"])

    def card_comments(self, reference: str) -> list[str]:
        return [str(comment["body"]) for comment in self.card(reference)["comments"]]

    def card_extension(self, reference: str, key: str) -> object:
        return (self.card(reference).get("extensions") or {}).get("extra", {}).get(key)

    def card_exists(self, reference: str) -> bool:
        try:
            self.card(reference)
        except TaskError:
            return False
        return True

    # --- arranging the board ---------------------------------------------------------

    def backend_row(self, reference: str) -> dict:
        row = self._board("getTaskByReference", project_id=self.PROJECT_ID, reference=reference)
        assert isinstance(row, dict), f"no card carries {reference}"
        return row

    def backend_id(self, reference: str) -> int:
        return int(self.backend_row(reference)["id"])

    def column_ids(self) -> dict[str, int]:
        """The column each state is on *this* board: the two backends number them differently."""
        return {
            state: int(column["id"])
            for column in self._board("getColumns", project_id=self.PROJECT_ID)
            if (state := _STATE_BY_COLUMN.get(str(column["title"])))
        }

    def lane_id(self, name: str) -> int:
        for lane in self._board("getActiveSwimlanes", project_id=self.PROJECT_ID):
            if str(lane["name"]) == name:
                return int(lane["id"])
        return 0

    def place_card(self, reference: str, state: str, position: int = 1) -> None:
        row = self.backend_row(reference)
        self._board(
            "moveTaskPosition",
            project_id=self.PROJECT_ID,
            task_id=int(row["id"]),
            column_id=self.column_ids()[state],
            position=position,
            swimlane_id=int(row.get("swimlane_id") or 0),
        )

    def set_card_metadata(self, reference: str, **values: object) -> None:
        self._board("saveTaskMetadata", task_id=self.backend_id(reference), values=dict(values))

    def clear_card_metadata(self, reference: str, *keys: str) -> None:
        """Both backends read an empty value as no value, which is what a removed key means."""
        self.set_card_metadata(reference, **{key: "" for key in keys})

    def add_card(
        self,
        *,
        reference: str,
        title: str,
        state: str = "issues",
        description: str = "",
        lane: str | None = "Ummanu",
        archived: bool = False,
        metadata: dict[str, object] | None = None,
    ) -> int:
        task_id = int(
            self._board(
                "createTask",
                project_id=self.PROJECT_ID,
                title=title,
                description=description,
                column_id=self.column_ids()[state],
                swimlane_id=self.lane_id(lane) if lane else 0,
                reference=reference,
            )
        )
        if metadata:
            self._board("saveTaskMetadata", task_id=task_id, values=dict(metadata))
        if archived:
            self._board("closeTask", task_id=task_id)
        return task_id

    @contextlib.contextmanager
    def open_sprint(self, ref: str = "sprint:test", project: str = "ummanu"):
        """The open sprint every Ready card needs, and the row `tasks.sprint_ref` refers to (§3.3).

        The guard reads `SprintReader`, which the module-level helper mocks; the store makes
        `tasks.sprint_ref` a foreign key, so the row is there as well.
        """
        self.client.ensure_sprint(ref)
        with (
            mock.patch("ummanu.sprints.sprint_guard_index_initialized", return_value=True),
            open_sprint(ref, project) as sprint,
        ):
            yield sprint

    def add_comment(self, reference: str, body: str) -> None:
        self._board("createComment", task_id=self.backend_id(reference), content=body)

    def remove_card(self, reference: str) -> None:
        """Delete a card outright: the one verb the card protocol does not carry (`closeTask` archives)."""
        self.client.remove_card(reference)

    # --- injecting the faults a board can have ---------------------------------------

    @staticmethod
    def refusal(method: str) -> TaskError:
        return TaskError("backend_error", f"the board refused the {method} write", 1)

    @contextlib.contextmanager
    def board_refuses(self, method: str, error: TaskError | None = None):
        """The board rejects one method outright: nothing of it is applied."""
        served = self.client.call

        def call(name: str, /, **params: object) -> object:
            if name == method:
                # The attempt reached the board and was refused there, so the transport log
                # holds it exactly as it holds the calls that succeed.
                self.rpc.append((name, dict(params)))
                raise error or self.refusal(method)
            return served(name, **params)

        with mock.patch.object(self.client, "call", side_effect=call):
            yield

    @contextlib.contextmanager
    def board_loses_reply(self, method: str):
        """The write lands and its reply does not: the caller cannot know it happened."""
        served = self.client.call

        def call(name: str, /, **params: object) -> object:
            result = served(name, **params)
            if name == method:
                raise TaskError("backend_unavailable", "the board is unavailable", 1)
            return result

        with mock.patch.object(self.client, "call", side_effect=call):
            yield


class TaskReaderTests(BoardFixture, CardStoreCase):
    """The reader's contract, over a real card store seeded with ``reader_seed``."""

    def board_client(self):
        return self.card_store(reader_seed())

    def setUp(self) -> None:
        self.client = self.board_client()
        self.record_board_calls()
        self.reader = TaskReader(self.client)  # type: ignore[arg-type]

    def board_read(self) -> TaskReader:
        return self.reader

    def test_cli_closed_sprint_list_includes_archived_done_and_keeps_filters(self) -> None:
        with self.client.transaction():
            ensure_sprint_row(self.client, "sprint:closed-list", status="closed")
            ensure_sprint_row(self.client, "sprint:open-list")
        for ref, sprint, archived in (("ummanu-9901", "sprint:closed-list", True),
                                       ("ummanu-9902", "sprint:closed-list", False),
                                       ("ummanu-9903", "sprint:open-list", False)):
            self.add_card(reference=ref, title="Sprint list card", state="done" if archived else "ready",
                          archived=archived, metadata={"project": "ummanu", "type": "code", "sprint_ref": sprint})
        self.rpc.clear()
        self.rpc_batches.clear()
        output = io.StringIO()
        with (mock.patch("ummanu.task_commands.card_client", return_value=self.client),
              contextlib.redirect_stdout(output)):
            code = main(["task", "list", "--instance", "/fixture", "--sprint", "sprint:closed-list"])
        self.assertEqual(code, 0)
        cards = json.loads(output.getvalue())
        self.assertEqual({c["ref"] for c in cards}, {"ummanu-9901", "ummanu-9902"})
        done = next(c for c in cards if c["ref"] == "ummanu-9901")
        self.assertTrue(done["closed"])
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["project"], "ummanu")
        self.assertEqual(len(self.rpc_batches), 1)
        self.assertFalse(self.board_calls("getAllComments"))
        self.assertFalse(self.board_writes())
        for flags, expected in (
            (["--state", "done", "--project", "ummanu"], {"ummanu-9901"}),
            (["--project", "other"], set()),
        ):
            output = io.StringIO()
            with (mock.patch("ummanu.task_commands.card_client", return_value=self.client),
                  contextlib.redirect_stdout(output)):
                code = main(["task", "list", "--instance", "/fixture",
                             "--sprint", "sprint:closed-list", *flags])
            self.assertEqual(code, 0)
            self.assertEqual({c["ref"] for c in json.loads(output.getvalue())}, expected)
        self.assertEqual([c["ref"] for c in self.reader.list(sprint="sprint:closed-list")], ["ummanu-9902"])
        self.assertEqual(self.reader.list(sprint="sprint:closed-list", states={"done"}), [])
        self.assertEqual(self.reader.list(sprint="sprint:closed-list", project="other"), [])
        self.assertEqual([c["ref"] for c in self.reader.list(sprint="sprint:open-list")], ["ummanu-9903"])
        self.assertNotIn("ummanu-9901", [c["ref"] for c in self.reader.list()])
        self.assertEqual(self.client._query("SELECT status FROM sprints WHERE ref = %s", ("sprint:closed-list",)), [("closed",)])

    def test_list_normalizes_and_filters_deterministically(self) -> None:
        result = self.reader.list(states={"ready"}, project="ummanu")

        self.assertEqual([task["ref"] for task in result], ["ummanu-468"])
        task = result[0]
        self.assertEqual(task["claim"], {"worker": "codex-terra", "claimed_at": None})
        self.assertEqual(task["retry"], {"same": 2, "switched": 0, "heads": ["codex-terra", "claude-opus"]})
        self.assertEqual(task["routing"]["complexity"], "standard")
        self.assertEqual(task["routing"]["codex_launch_mode"], "tui")
        # secretary-1678: the tasks table states the row's kind even where the bag never did.
        self.assertEqual(
            task["extensions"]["extra"],
            {"record_type": "task", "steward_report": "1", "swimlane": "Ummanu"},
        )
        self.assertNotIn("comments", task)

    def test_list_names_the_card_identity_of_its_backend(self) -> None:
        """§9 of docs/BOARD_STORE.md: the identity is `tasks.board_key` (`task_postgres_<key>`)."""
        task = self.reader.list(states={"ready"}, project="ummanu")[0]
        self.assertEqual(task["id"], "task_postgres_12")
        self.assertEqual(task["audit"]["backend"]["kind"], "postgres")

    def test_show_preserves_comments_and_legacy_defaults(self) -> None:
        task = self.reader.show("old-1")

        self.assertEqual(task["project"], "")
        self.assertEqual(task["type"], "")
        self.assertIsNone(task["blocked_by"])
        self.assertEqual(task["position"], 0)
        self.assertEqual(task["routing"]["family_preference"], "auto")
        self.assertEqual(task["comments"][0]["marker"], "report:done")
        self.assertEqual(task["comments"][0]["created_at"], "2024-07-03T09:47:00Z")

    def test_show_reports_missing_task(self) -> None:
        with self.assertRaisesRegex(TaskError, "not found") as raised:
            self.reader.show("missing")
        self.assertEqual(raised.exception.code, "not_found")


class TaskWriterTests(BoardFixture, CardStoreCase):
    """The writer's contract, over a real card store seeded with ``writer_seed``."""

    def board_client(self):
        return self.card_store(writer_seed(), instance_dir=self.tmpdir.name)

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.client = self.board_client()
        self.record_board_calls()
        self.writer = TaskWriter(self.client, data_dir=self.tmpdir.name)

    def board_read(self) -> TaskReader:
        return self.writer.reader

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_forbidden_role_does_not_write(self) -> None:
        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "not permitted") as raised:
            self.writer.report(role="reviewer", actor="r", reference="ummanu-468", kind="done", body="")
        self.assertEqual(raised.exception.code, "role_forbidden")
        self.assertBoardUnchanged(before)
        # The claim the effect cannot carry: the guard refused before the board was touched at
        # all, not even for a read.  There is no card state that distinguishes "read and
        # refused" from "refused without reading", so the absence of the call is the assertion.
        self.assertEqual(self.rpc, [])

    def test_stale_transition_does_not_write(self) -> None:
        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "may not move") as raised:
            self.writer.move(role="po", actor="p", reference="ummanu-468", target="ready", reason="")
        self.assertEqual(raised.exception.code, "transition_forbidden")
        self.assertBoardUnchanged(before)

    def test_create_refuses_a_slug_outside_the_machine_id_grammar_before_any_write(self) -> None:
        before = self.board_snapshot()
        for slug in ("задача", "café", "two words", "under_score", "-leading", "Upper", "a" * 31):
            with self.subTest(slug=slug):
                with self.assertRaisesRegex(TaskError, r"slug .* must match \[a-z0-9\]\[a-z0-9-\]\*") as raised:
                    self.writer.create(
                        role="po",
                        actor="p",
                        project="ummanu",
                        task_type="code",
                        title="Задача с русским заголовком",
                        slug=slug,
                    )
                self.assertEqual(raised.exception.code, "validation")
        self.assertBoardUnchanged(before)

    def test_generic_create_keeps_in_progress_closed_to_steward_reports(self) -> None:
        self.assertNotIn("steward_report", inspect.signature(self.writer.create).parameters)
        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "only a steward report") as raised:
            self.writer.create(
                role="steward",
                actor="dispatch",
                project="ummanu",
                task_type="research",
                title="not an accounting artifact",
                target="in_progress",
                slug="not-a-report",
            )
        self.assertEqual(raised.exception.code, "transition_forbidden")
        self.assertBoardUnchanged(before)

    def test_steward_report_create_is_audited_directly_in_progress_and_replays(self) -> None:
        self.add_card(
            reference="ummanu-700", title="Archived high-water mark", state="done", archived=True
        )

        result = self.writer.create_steward_report(
            actor="dispatch",
            project="ummanu",
            title="steward: hourly sweep",
            slug="steward-sweep-20260830-120000",
            request_id="steward-report-create",
        )

        self.assertEqual(result["task"]["ref"], "ummanu-701")
        self.assertEqual(result["task"]["state"], "in_progress")
        # The whole card, compared exactly, and not a list of fields that happen to match: the
        # released case compared the complete metadata map, so an extra key the create starts
        # writing has to fail here.  Every metadata key reaches the reader — the model's own keys
        # as named fields, everything else in `extensions.extra` — so the exhaustive claim
        # survives the move intact.  Three keys are dropped by name because they are the board's
        # identity and placement rather than anything the create stamped.
        report = self.card("ummanu-701")
        for backend_owned in ("id", "audit", "position"):
            report.pop(backend_owned)
        self.assertEqual(
            report,
            {
                "ref": "ummanu-701",
                "title": "steward: hourly sweep",
                "description": "",
                "state": "in_progress",
                "closed": False,
                "project": "ummanu",
                "type": "research",
                "blocked_by": None,
                "claim": {"worker": "steward-sweep-20260830-120000", "claimed_at": None},
                "routing": {
                    "complexity": "standard",
                    "family_preference": "auto",
                    "head_override": None,
                    "review_head_override": None,
                    "resolved_worker_family": None,
                    "resolved_worker_head": None,
                    "resolved_review_family": None,
                    "resolved_review_head": None,
                    "routing_reason": None,
                    "quota_snapshot_at": None,
                    "codex_launch_mode": None,
                },
                "workspace": {
                    "slug": "steward-sweep-20260830-120000",
                    "base_branch": None,
                    "seed_ref": None,
                    "supersedes": None,
                },
                "retry": {"same": 0, "switched": 0, "heads": []},
                "sprint": None,
                "dod_item": None,
                "record_type": "task",
                # secretary-1638: a research card's stored review choice defaults to skipped.
                "review": "skipped",
                "live_impact": False,
                "extensions": {
                    "extra": {
                        "record_type": "task",
                        "steward_report": "1",
                        "swimlane": "Ummanu",
                    }
                },
                # A worker card with no stored estimate reads the default.
                "estimate": {"minutes": DEFAULT_ESTIMATE_MINUTES, "source": "default"},
                "comments": [],
            },
        )
        # A card created directly in In progress and one created in Issues and then moved read
        # the same afterwards, so this too is a claim only the call log can carry.
        self.assertEqual(self.board_call_count("moveTaskPosition"), 0)
        after_create = self.board_snapshot()
        event = self.writer.audit.committed_event("steward-report-create")
        assert event is not None
        self.assertTrue(event["payload"]["steward_report"])

        replay = self.writer.create_steward_report(
            actor="dispatch",
            project="ummanu",
            title="steward: hourly sweep",
            slug="steward-sweep-20260830-120000",
            request_id="steward-report-create",
        )
        self.assertTrue(replay["replayed"])
        self.assertBoardUnchanged(after_create)

    def test_steward_cannot_close_an_ordinary_in_progress_card(self) -> None:
        self.place_card("ummanu-468", "in_progress")
        self.clear_card_metadata("ummanu-468", "steward_report")
        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "only for its own report") as raised:
            self.writer.move(
                role="steward",
                actor="dispatch",
                reference="ummanu-468",
                target="done",
                reason="close",
                request_id="ordinary-steward-close",
            )
        self.assertEqual(raised.exception.code, "transition_forbidden")
        self.assertBoardUnchanged(before)

    def test_steward_can_close_its_in_progress_report(self) -> None:
        self.place_card("ummanu-468", "in_progress")
        result = self.writer.move(
            role="steward",
            actor="dispatch",
            reference="ummanu-468",
            target="done",
            reason="sweep complete",
            request_id="report-steward-close",
        )
        self.assertEqual(result["task"]["state"], "done")

    def test_steward_report_adapter_is_structural_task_reader_writer_composition(self) -> None:
        board = StewardReportBoard(self.writer.reader, self.writer, actor="dispatch")
        reference = board.create_report(
            project="ummanu",
            title="steward: hourly sweep",
            slug="steward-sweep-20260830-120002",
        )

        self.assertEqual(board.in_progress_reports(project="ummanu")[0]["reference"], reference)
        board.move_report(reference=reference, target="done", reason="sweep complete")
        self.assertEqual(self.writer.reader.show(reference)["state"], "done")

    def test_board_host_executes_every_held_card_edge_through_the_typed_canon(self) -> None:
        """Every declared edge some role holds runs through the host as its first holder; an edge
        no role holds is refused before anything is staged."""
        host = self.writer.board_host
        held = 0
        for index, declaration in enumerate(TRANSITIONS[EntityKind.CARD].values()):
            edge = (declaration.source, declaration.target)
            holders = [role for role, edges in CARD_TRANSITIONS.items() if edge in edges]
            self.place_card("ummanu-468", declaration.source.value)
            request = TransitionRequest(
                EntityKind.CARD,
                "ummanu-468",
                declaration.target,
                Actor(holders[0] if holders else "po", "operator"),
                "registry contract",
                RelatedRefs(("sprint:1031",)),
                f"host-edge-{index}",
            )
            if not holders:
                with self.assertRaises(CardTransitionForbidden):
                    host.transition(request)
                continue
            result = host.transition(request)
            held += 1
            self.assertEqual(result.entity.state, declaration.target)
            self.assertEqual(result.event.kind, declaration.event_kind)
            self.assertEqual(
                (result.event.source_state, result.event.target_state),
                (declaration.source.value, declaration.target.value),
            )
        self.assertEqual(len(host.canon.events(ref="ummanu-468")), held)

    def test_the_typed_event_is_staged_exactly_once_before_the_column_effect(self) -> None:
        """Staging is a precondition of the effect, and the committed event is that same record."""
        self.place_card("ummanu-468", "in_progress")
        staged: list[dict | None] = []
        real_call = self.client.call

        def call(method: str, /, **params: object) -> object:
            if method == "moveTaskPosition":
                staged.append(self.writer.audit.pending_event("staged-once"))
            return real_call(method, **params)

        with mock.patch.object(self.client, "call", call):
            self.writer.move(
                role="dispatcher",
                actor="d",
                reference="ummanu-468",
                target="validate",
                reason="submit",
                request_id="staged-once",
            )

        self.assertEqual(len(staged), 1)
        self.assertEqual(staged[0]["record_type"], "board.protocol_event")
        self.assertEqual(staged[0]["transition"], {"source": "in_progress", "target": "validate"})
        self.assertEqual(self.writer.audit.status(), {"ok": True, "pending": 0})
        self.assertEqual(
            self.writer.audit.committed_event("staged-once")["event_id"],
            staged[0]["event_id"],
        )

    def test_a_refused_card_edge_stages_no_typed_event(self) -> None:
        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "may not move") as raised:
            self.writer.move(
                role="po",
                actor="p",
                reference="ummanu-468",
                target="ready",
                reason="",
                request_id="refused-edge",
            )

        self.assertEqual(raised.exception.code, "transition_forbidden")
        self.assertBoardUnchanged(before)
        self.assertIsNone(self.writer.audit.event("refused-edge"))
        self.assertEqual(self.writer.audit.status(), {"ok": True, "pending": 0})
        self.assertEqual(self.writer.audit.events(), [])

    def _released_move_record(self, request_id: str, **payload: object) -> dict[str, object]:
        """One generic `moved` record shaped exactly as the released writer wrote it."""
        return {
            "event_id": f"evt_{request_id}",
            "schema_version": 1,
            "occurred_at": "2026-08-01T00:00:00+00:00",
            "actor": {"role": "dispatcher", "id": "d"},
            "kind": "moved",
            "outcome": "success",
            "task_id": self.writer.reader.show("ummanu-468")["id"],
            "ref": "ummanu-468",
            "backend": {"kind": RETIRED_STORE, "task_id": 12, "revision": "r1"},
            "request_id": request_id,
            "payload": dict(payload),
        }

    def test_generic_pending_contender_cannot_be_published_as_a_typed_transition(self) -> None:
        """A released record owns its request id, and the typed request may not borrow it."""
        self.place_card("ummanu-468", "in_progress")
        contender = self._released_move_record("contended-transition", to="validate")
        contender["event_id"] = "legacy-contender"
        self.writer.audit.stage("contended-transition", contender)
        before = self.board_snapshot()

        with self.assertRaisesRegex(TaskError, "another operation or payload") as raised:
            self.writer.move(
                role="dispatcher",
                actor="d",
                reference="ummanu-468",
                target="validate",
                reason="submit",
                request_id="contended-transition",
            )

        self.assertEqual(raised.exception.code, "validation")
        pending = self.writer.audit.pending_event("contended-transition")
        self.assertEqual(pending["event_id"], "legacy-contender")
        self.assertNotIn("record_type", pending)
        self.assertBoardUnchanged(before)

    def test_a_released_generic_move_id_still_replays_after_the_migration(self) -> None:
        """The upgrade does not turn a pre-migration move id into a validation error.

        Dispatcher move ids are deterministic per attempt, so an attempt spanning the upgrade
        re-issues one. It has to answer as the released replay it is, not as a typed request.
        """
        self.place_card("ummanu-468", "validate")
        released = self._released_move_record(
            "released-move",
            **{
                "from": "in_progress",
                "to": "validate",
                "reason_sha256": hashlib.sha256(b"submit").hexdigest(),
            },
        )
        self.writer.audit.stage("released-move", released)
        self.writer.audit.append("released-move", released)
        before = self.board_snapshot()

        replayed = self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="validate",
            reason="submit",
            request_id="released-move",
        )

        self.assertEqual(replayed["action"], "moved")
        self.assertIs(replayed["replayed"], True)
        self.assertEqual(replayed["event_id"], "evt_released-move")
        self.assertBoardUnchanged(before)
        self.assertEqual(self.writer.audit.status(), {"ok": True, "pending": 0})
        self.assertEqual(len(self.writer.audit.events()), 1)

    def test_a_released_pending_generic_move_is_finished_by_its_released_cleanup(self) -> None:
        """The other released half: a pending generic move still completes its Ready reset."""
        self.place_card("ummanu-468", "ready")
        released = self._released_move_record(
            "released-pending-move",
            **{"from": "in_progress", "to": "ready", "reason_sha256": None},
        )
        self.writer.audit.stage("released-pending-move", released)

        replayed = self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="ready",
            reason="",
            request_id="released-pending-move",
        )

        self.assertIs(replayed["replayed"], True)
        self.assertEqual(self.writer.audit.status(), {"ok": True, "pending": 0})
        task = self.writer.reader.show("ummanu-468")
        # Recovery finished the Ready reset and moved nothing: the card is where the released
        # half-move already left it.
        self.assertEqual(task["state"], "ready")
        self.assertIsNone(task["claim"]["worker"])
        self.assertNotIn("record_type", self.writer.audit.events()[0])

    def test_retry_does_not_repeat_backend_write_or_event(self) -> None:
        result = self.writer.comment(
            role="worker", actor="w", reference="ummanu-468", body="safe", request_id="same"
        )
        second = self.writer.comment(
            role="worker", actor="w", reference="ummanu-468", body="safe", request_id="same"
        )
        self.assertEqual(result["event_id"], second["event_id"])
        self.assertEqual(sum("safe" in body for body in self.card_comments("ummanu-468")), 1)
        self.assertEqual(len(self.writer.audit.events()), 1)

    def test_comment_scrubs_runtime_secret_before_board_and_audit(self) -> None:
        runtime = Path(self.tmpdir.name) / "external" / "runtime.env"
        secret = "opaque-token-value"
        url = "https://board.example.invalid/rpc"
        runtime.parent.mkdir()
        runtime.write_text(f"EXAMPLE_URL={url}\nEXAMPLE_API_TOKEN={secret}\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"UMMANU_RUNTIME_ENV_FILE": str(runtime)}):
            self.writer.comment(
                role="worker",
                actor="w",
                reference="ummanu-468",
                body=f"Check {url}; token {secret}",
                request_id="scrubbed-comment",
            )

        content = self.card_comments("ummanu-468")[-1]
        self.assertIn(url, content)
        self.assertNotIn(secret, content)
        self.assertIn("«REDACTED»:env-value", content)
        self.assertNotIn(secret, json.dumps(self.writer.audit.events()))

    def test_ordinary_long_text_is_preserved_for_board_protocol_text(self) -> None:
        ordinary = "build-attestation-" + "a" * 64

        self.writer.comment(
            role="worker",
            actor="w",
            reference="ummanu-468",
            body=ordinary,
            request_id="ordinary-long-comment",
        )
        self.writer.report(
            role="worker",
            actor="w",
            reference="ummanu-468",
            kind="blocked",
            classification="external_fact",
            body=ordinary,
            request_id="ordinary-long-report",
        )
        self.writer.verdict(
            role="reviewer",
            actor="r",
            reference="ummanu-468",
            kind="red",
            body=ordinary + "\nOpen blockers: BLOCKER-fixture",
            request_id="ordinary-long-verdict",
        )

        comments = self.card_comments("ummanu-468")
        self.assertTrue(all(ordinary in content for content in comments[-3:]))

    def test_custom_catalog_value_is_scrubbed_before_a_board_comment(self) -> None:
        secret = "custom-catalogued-credential"
        with mock.patch("ummanu.secret_store.redaction_values", return_value=(secret,)):
            self.writer.comment(
                role="worker",
                actor="w",
                reference="ummanu-468",
                body=secret,
                request_id="custom-catalog-scrub",
            )

        content = self.card_comments("ummanu-468")[-1]
        self.assertNotIn(secret, content)
        self.assertIn("«REDACTED»:env-value", content)

    def test_backend_failure_removes_uncommitted_pending_record(self) -> None:
        with (
            self.board_refuses("createComment"),
            self.assertRaisesRegex(TaskError, "refused"),
        ):
            self.writer.comment(role="worker", actor="w", reference="ummanu-468", body="safe")
        self.assertEqual(self.writer.audit.status(), {"ok": True, "pending": 0})

    def test_edit_is_po_only_and_requires_a_change(self) -> None:
        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "not permitted") as raised:
            self.writer.edit(role="worker", actor="w", reference="ummanu-468", description="new spec")
        self.assertEqual(raised.exception.code, "role_forbidden")
        self.assertBoardUnchanged(before)
        # As in test_forbidden_role_does_not_write: both guards refuse before the board is
        # touched at all, and only the empty call log says so.
        self.assertEqual(self.rpc, [])

        with self.assertRaisesRegex(TaskError, "requires a new") as raised:
            self.writer.edit(role="po", actor="operator", reference="ummanu-468")
        self.assertEqual(raised.exception.code, "validation")
        self.assertBoardUnchanged(before)
        self.assertEqual(self.rpc, [])

    def test_edit_refuses_every_state_outside_issues_ready_and_blocked(self) -> None:
        for state in ("in_progress", "validate", "ci", "review", "assessment", "done"):
            with self.subTest(state=state):
                self.place_card("ummanu-468", state)
                before = self.board_snapshot()
                with self.assertRaisesRegex(TaskError, "Issues, Ready or Blocked") as raised:
                    self.writer.edit(role="po", actor="operator", reference="ummanu-468", description="new spec")
                self.assertEqual(raised.exception.code, "edit_forbidden")
                self.assertBoardUnchanged(before)
        self.assertEqual(self.writer.audit.status(), {"ok": True, "pending": 0})
        self.assertEqual(self.writer.audit.events("ummanu-468", kind="edited"), [])

    def test_edit_revises_a_card_in_issues_in_place(self) -> None:
        self.place_card("ummanu-468", "issues")

        result = self.writer.edit(
            role="po", actor="operator", reference="ummanu-468", title="Revised", description="revised spec"
        )

        self.assertEqual(result["action"], "edited")
        card = self.card("ummanu-468")
        self.assertEqual((card["state"], card["title"], card["description"]), ("issues", "Revised", "revised spec"))
        [event] = self.writer.audit.events("ummanu-468", kind="edited")
        self.assertEqual(event["payload"]["description_sha256"], hashlib.sha256(b"revised spec").hexdigest())

    def test_edit_updates_spec_and_routing_and_writes_audit(self) -> None:
        before = self.card("ummanu-468")
        old_description = str(before["description"])

        result = self.writer.edit(
            role="po",
            actor="operator",
            reference="ummanu-468",
            description="revised spec",
            head="codex-terra",
            review_head="claude-opus",
            request_id="edit-once",
        )

        self.assertEqual(result["action"], "edited")
        self.assertEqual(result["task"]["description"], "revised spec")
        # The exhaustive half of what the two board writes used to say: the description and the
        # two routing overrides changed, and the card is otherwise the card it was.  Reading it
        # back proves more than the calls did — a field written and then overwritten by another
        # write would still be caught here.
        after = self.card("ummanu-468")
        self.assertEqual(
            {key: value for key, value in after.items() if key != "audit"},
            {
                **{key: value for key, value in before.items() if key != "audit"},
                "description": "revised spec",
                "routing": {
                    **before["routing"],
                    "head_override": "codex-terra",
                    "review_head_override": "claude-opus",
                },
            },
        )
        event = self.writer.audit.events()[0]
        self.assertEqual(event["kind"], "edited")
        payload = event["payload"]
        self.assertEqual(payload["description_sha256"], hashlib.sha256(b"revised spec").hexdigest())
        self.assertEqual(
            payload["description_sha256_was"], hashlib.sha256(old_description.encode()).hexdigest()
        )
        self.assertIsNone(payload["title_sha256"])
        self.assertEqual(payload["head"], "codex-terra")
        self.assertEqual(payload["review_head"], "claude-opus")
        self.assertEqual(
            specification_revision(self.writer.audit.events("ummanu-468"), "revised spec"),
            event["event_id"],
        )

    def test_edit_retry_does_not_repeat_backend_write(self) -> None:
        first = self.writer.edit(
            role="po", actor="operator", reference="ummanu-468", description="v2", request_id="same-edit"
        )
        second = self.writer.edit(
            role="po", actor="operator", reference="ummanu-468", description="v2", request_id="same-edit"
        )
        self.assertEqual(first["event_id"], second["event_id"])
        self.assertEqual(self.card("ummanu-468")["description"], "v2")
        # A repeated write of the same description leaves the same card, so the only observation
        # of "it did not write twice" is the count of the product's own calls.
        self.assertEqual(self.board_call_count("updateTask"), 1)

    def test_archive_is_po_only_and_requires_reason(self) -> None:
        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "not permitted") as raised:
            self.writer.archive(role="worker", actor="w", reference="ummanu-468", reason="cleanup")
        self.assertEqual(raised.exception.code, "role_forbidden")
        self.assertBoardUnchanged(before)

        with self.assertRaisesRegex(TaskError, "non-empty reason") as raised:
            self.writer.archive(role="po", actor="operator", reference="ummanu-468", reason=" ")
        self.assertEqual(raised.exception.code, "validation")
        self.assertBoardUnchanged(before)

    def test_archive_refuses_live_work_or_active_claim(self) -> None:
        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "active claim") as raised:
            self.writer.archive(role="po", actor="operator", reference="ummanu-468", reason="cleanup")
        self.assertEqual(raised.exception.code, "live_work")
        self.assertBoardUnchanged(before)

        self.clear_card_metadata("ummanu-468", "claim")
        self.place_card("ummanu-468", "validate")
        parked = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "live worker or reviewer") as raised:
            self.writer.archive(role="po", actor="operator", reference="ummanu-468", reason="cleanup")
        self.assertEqual(raised.exception.code, "live_work")
        self.assertBoardUnchanged(parked)

    def test_archive_closes_card_and_writes_audit(self) -> None:
        self.clear_card_metadata("ummanu-468", "claim")

        result = self.writer.archive(
            role="po",
            actor="operator",
            reference="ummanu-468",
            reason="backlog cleanup",
            request_id="archive-once",
        )

        self.assertEqual(result["action"], "archived")
        self.assertTrue(self.card("ummanu-468")["closed"])
        # One reason comment, stored, and no second one.  The order in which the two board
        # writes were issued is a wire observation, not asserted here.
        self.assertEqual(
            [body for body in self.card_comments("ummanu-468") if body.startswith("[archive]")],
            ["[archive]\nbacklog cleanup"],
        )
        event = self.writer.audit.events()[0]
        self.assertEqual(event["kind"], "archived")
        self.assertEqual(event["payload"].keys(), {"reason_sha256"})
        self.assertNotIn("ummanu-468", [task["ref"] for task in self.writer.reader.list()])
        from ummanu.dispatch.cleanup import CleanupJournal
        retained = CleanupJournal(self.writer.data_dir).summary()
        self.assertEqual(retained[0]["ref"], "ummanu-468")
        self.assertEqual(retained[0]["disposition"], "archive")
        self.assertEqual(retained[0]["status"], "pending")

    def test_archive_refuses_dispatcher_record_after_claim_was_cleared(self) -> None:
        self.clear_card_metadata("ummanu-468", "claim")
        state_dir = Path(self.tmpdir.name) / "dispatcher"
        state_dir.mkdir()
        (state_dir / "production-state.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "phase": "production",
                    "records": {
                        "ummanu-468": {
                            "worker": "worker-ummanu-468",
                            "workspace": "/home/dev/orca/workspaces/ummanu/468-archive",
                            "handle": "terminal-1",
                            "review_handle": "review-1",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "live dispatcher work") as raised:
            self.writer.archive(
                role="po",
                actor="operator",
                reference="ummanu-468",
                reason="cleanup",
                request_id="archive-live-dispatcher-record",
            )

        self.assertEqual(raised.exception.code, "live_work")
        self.assertBoardUnchanged(before)

    def test_restore_comment_retry_uses_digest_occurrence_not_history_index(self) -> None:
        self.add_comment("ummanu-468", "first")
        with (
            self.board_loses_reply("createComment"),
            self.assertRaisesRegex(TaskError, "no repair is owed"),
        ):
            self.writer.restore_comment(
                reference="ummanu-468",
                body="second",
                occurrence=0,
                request_id="restore-second-lost-reply",
            )
        self.writer.restore_comment(
            reference="ummanu-468",
            body="second",
            occurrence=0,
            request_id="restore-second-lost-reply",
        )
        self.assertEqual(self.card_comments("ummanu-468"), ["first", "second"])

        with (
            self.board_loses_reply("createComment"),
            self.assertRaisesRegex(TaskError, "no repair is owed"),
        ):
            self.writer.restore_comment(
                reference="ummanu-468",
                body="second",
                occurrence=1,
                request_id="restore-duplicate-lost-reply",
            )
        self.writer.restore_comment(
            reference="ummanu-468",
            body="second",
            occurrence=1,
            request_id="restore-duplicate-lost-reply",
        )
        self.assertEqual(self.card_comments("ummanu-468"), ["first", "second", "second"])

    def test_dispatcher_claim_stamps_metadata_moves_and_audits(self) -> None:
        self.clear_card_metadata("ummanu-468", "claim")
        result = self.writer.claim(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            worker="ummanu-468-runtime",
            resolved_head="codex",
            resolved_review_head="codex-reviewer",
            request_id="claim-once",
        )

        self.assertEqual(result["action"], "claimed")
        self.assertEqual(result["task"]["state"], "in_progress")
        claimed = self.card("ummanu-468")
        self.assertEqual(claimed["claim"]["worker"], "ummanu-468-runtime")
        self.assertEqual(claimed["routing"]["resolved_worker_head"], "codex")
        self.assertEqual(claimed["routing"]["resolved_review_head"], "codex-reviewer")
        event = self.writer.audit.events()[0]
        self.assertEqual(event["kind"], "card.started")
        self.assertEqual(event["transition"], {"source": "ready", "target": "in_progress"})

    def test_create_stores_codex_launch_mode_and_audits(self) -> None:
        with self.open_sprint() as sprint:
            result = self.writer.create(
                role="observer",
                actor="observer",
                project="ummanu",
                task_type="code",
                title="Launch mode",
                description="body",
                target="ready",
                reference="ummanu-522",
                head="codex-extra",
                codex_launch_mode="tui",
                request_id="create-tui",
                sprint=sprint,
            )

        self.assertEqual(result["action"], "created")
        self.assertEqual(result["task"]["ref"], "ummanu-522")
        self.assertEqual(result["task"]["state"], "ready")
        self.assertEqual(result["task"]["routing"]["head_override"], "codex-extra")
        self.assertEqual(result["task"]["routing"]["codex_launch_mode"], "tui")
        self.assertEqual(self.card("ummanu-522")["routing"]["codex_launch_mode"], "tui")
        event = self.writer.audit.events()[0]
        self.assertEqual(event["kind"], "created")
        self.assertEqual(event["payload"]["codex_launch_mode"], "tui")
        self.assertEqual(event["payload"]["head"], "codex-extra")
        self.assertIn("title_sha256", event["payload"])

    BOUNDS = (
        "Probe the live queue.\n\n## Impact bounds\n\n### Allowed\nRead the staging queue.\n\n"
        "### Forbidden\nWrites to production.\n\n### Cleanup\nDrop the probe consumer.\n"
    )

    def stored_metadata(self, reference: str) -> dict:
        return dict(self._board("getTaskMetadata", task_id=self.backend_id(reference)) or {})

    def create_kind(self, reference: str, task_type: str, **fields: object) -> dict:
        with self.open_sprint() as sprint:
            return self.writer.create(
                role="observer",
                actor="observer",
                project="ummanu",
                task_type=task_type,
                title=f"{task_type} card",
                reference=reference,
                request_id=f"create-{reference}",
                sprint=sprint,
                **fields,
            )

    def test_create_stores_each_kind_with_its_default_review(self) -> None:
        """secretary-1638: three kinds, and the review choice is stored per kind, not derived."""
        for number, (task_type, review) in enumerate(
            (("code", "required"), ("research", "skipped"), ("infra", "skipped")), start=530
        ):
            with self.subTest(task_type=task_type):
                result = self.create_kind(f"ummanu-{number}", task_type)
                card = self.card(f"ummanu-{number}")
                self.assertEqual(
                    (card["type"], card["review"], card["live_impact"]), (task_type, review, False)
                )
                self.assertEqual(result["task"]["review"], review)
                self.assertEqual(self.writer.audit.events(f"ummanu-{number}")[0]["payload"]["review"], review)
        # The stored value is a board fact: clearing it is what makes a card legacy again.
        self.assertEqual(self.stored_metadata("ummanu-531")["review"], "skipped")

    def test_a_legacy_card_with_no_stored_review_reads_as_required(self) -> None:
        card = self.card("ummanu-468")
        self.assertNotIn("review", self.stored_metadata("ummanu-468"))
        self.assertEqual((card["review"], card["live_impact"]), ("required", False))

    def test_create_refuses_a_dependency_nothing_can_release(self) -> None:
        self.add_card(reference="ummanu-760", title="Blocked predecessor", state="blocked", metadata={"project": "ummanu"})
        self.add_card(reference="ummanu-761", title="Archived", state="done", archived=True, metadata={"project": "ummanu"})
        self.add_card(reference="ummanu-762", title="Ready predecessor", state="ready", metadata={"project": "ummanu"})
        refused = {
            "ummanu-763": {"blocked_by": "ummanu-760"},
            "ummanu-764": {"blocked_by": "ummanu-761"},
            "ummanu-765": {"blocked_by": "ummanu-762", "supersedes": "ummanu-762", "seed_ref": "a" * 40},
        }
        before = self.board_snapshot()
        for reference, fields in refused.items():
            with self.subTest(reference=reference), self.assertRaises(TaskError) as raised:
                self.create_kind(reference, "code", **fields)
            self.assertEqual(raised.exception.code, "dependency_unreleasable")
        self.assertBoardUnchanged(before)

        created = self.create_kind("ummanu-766", "code", blocked_by="ummanu-762")

        self.assertEqual(created["task"]["blocked_by"], "ummanu-762")

    def test_a_repeated_create_answers_with_its_card_after_the_board_moved_on(self) -> None:
        """The answer to a create was lost; what it was admitted against has changed since."""
        self.add_card(reference="ummanu-762", title="Predecessor", state="ready", metadata={"project": "ummanu"})
        first = self.create_kind("ummanu-766", "code", blocked_by="ummanu-762")
        self.assertFalse(first["replayed"])

        self.place_card("ummanu-762", "blocked")
        before = self.board_snapshot()
        repeated = self.create_kind("ummanu-766", "code", blocked_by="ummanu-762")
        self.assertEqual((repeated["replayed"], repeated["task"]["ref"]), (True, "ummanu-766"))
        self.assertEqual(repeated["event_id"], first["event_id"])

        closed = {"ref": "sprint:test", "status": "closed", "reservations": [], "dod": sprint_dod.section(None)}
        with mock.patch("ummanu.sprints.SprintReader.show", return_value=closed), as_observer("sprint:test"):
            repeated = self.writer.create(
                role="observer", actor="observer", project="ummanu", task_type="code", title="code card",
                reference="ummanu-766", request_id="create-ummanu-766", sprint="sprint:test", blocked_by="ummanu-762",
            )
        self.assertTrue(repeated["replayed"])
        # The request id still binds the request: another title under it is refused.
        with self.assertRaisesRegex(TaskError, "belongs to another operation"), self.open_sprint() as sprint:
            self.writer.create(
                role="observer", actor="observer", project="ummanu", task_type="code", title="another card",
                reference="ummanu-766", request_id="create-ummanu-766", sprint=sprint, blocked_by="ummanu-762",
            )
        self.assertBoardUnchanged(before)

    def test_create_accepts_a_review_override_in_both_directions(self) -> None:
        self.create_kind("ummanu-540", "code", review="skipped")
        self.create_kind("ummanu-541", "research", review="required")
        self.create_kind("ummanu-542", "infra", review="required")
        self.assertEqual(
            [self.card(f"ummanu-{number}")["review"] for number in (540, 541, 542)],
            ["skipped", "required", "required"],
        )

    def test_an_explicit_reviewer_head_does_not_decide_the_review(self) -> None:
        """Whether review runs is `--review` or the kind default; a reviewer head never changes it."""
        self.create_kind("ummanu-543", "code", review_head="claude-opus")
        card = self.card("ummanu-543")
        self.assertEqual((card["review"], card["routing"]["review_head_override"]), ("required", "claude-opus"))
        self.create_kind("ummanu-544", "research", review="required", review_head="claude-opus")
        self.assertEqual(self.card("ummanu-544")["review"], "required")

        before = self.board_snapshot()
        for task_type, fields in (
            ("code", {"review": "skipped"}),
            # No `--review`: research defaults to skipped, and a head the sprint does not pin contradicts it.
            ("research", {}),
        ):
            with self.subTest(task_type=task_type), self.assertRaisesRegex(TaskError, "review is skipped") as raised:
                self.create_kind("ummanu-545", task_type, review_head="claude-opus", **fields)
            self.assertEqual(raised.exception.code, "validation")
        self.assertBoardUnchanged(before)

        with self.assertRaisesRegex(TaskError, "review must be one of") as raised:
            self.create_kind("ummanu-545", "code", review="sometimes")
        self.assertEqual(raised.exception.code, "validation")
        self.assertBoardUnchanged(before)

    def test_live_impact_is_refused_outside_research(self) -> None:
        before = self.board_snapshot()
        for task_type in ("code", "infra"):
            with self.subTest(task_type=task_type), self.assertRaisesRegex(TaskError, "research attribute") as raised:
                self.create_kind("ummanu-545", task_type, live_impact=True, description=self.BOUNDS)
            self.assertEqual(raised.exception.code, "validation")
        self.assertBoardUnchanged(before)

    def test_live_impact_research_needs_declared_impact_bounds(self) -> None:
        before = self.board_snapshot()
        for description, missing in (
            ("no bounds at all", "needs a '## Impact bounds' section"),
            ("## Impact bounds\n### Allowed\nstaging\n### Cleanup\nundo\n", "missing '### Forbidden'"),
            (
                "## Impact bounds\n### Allowed\nstaging\n### Forbidden\n\n### Cleanup\nundo\n",
                "empty '### Forbidden'",
            ),
            (
                "## Impact bounds\n### Allowed\nstaging\n### Forbidden\nprod\n## Notes\n### Cleanup\nundo\n",
                "missing '### Cleanup'",
            ),
        ):
            with self.subTest(missing=missing), self.assertRaisesRegex(TaskError, re.escape(missing)) as raised:
                self.create_kind("ummanu-546", "research", live_impact=True, description=description)
            self.assertEqual(raised.exception.code, "validation")
        self.assertBoardUnchanged(before)

        result = self.create_kind("ummanu-546", "research", live_impact=True, description=self.BOUNDS)
        self.assertTrue(result["task"]["live_impact"])
        card = self.card("ummanu-546")
        self.assertEqual((card["type"], card["review"], card["live_impact"]), ("research", "skipped", True))
        self.assertTrue(self.writer.audit.events("ummanu-546")[0]["payload"]["live_impact"])
        # Without the flag a research card's description is its own business.
        self.create_kind("ummanu-547", "research", description="no bounds needed")
        self.assertFalse(self.card("ummanu-547")["live_impact"])

    def test_edit_cannot_strip_the_impact_bounds_of_a_live_impact_card(self) -> None:
        self.create_kind("ummanu-548", "research", live_impact=True, description=self.BOUNDS)
        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "needs a '## Impact bounds' section") as raised:
            self.writer.edit(role="po", actor="operator", reference="ummanu-548", description="bounds gone")
        self.assertEqual(raised.exception.code, "validation")
        self.assertBoardUnchanged(before)

        revised = self.BOUNDS.replace("Read the staging queue.", "Read the staging queue twice.")
        self.create_kind("ummanu-547", "research", description=self.BOUNDS)
        with self.open_sprint():
            self.writer.edit(role="observer", actor="observer", reference="ummanu-548", description=revised)
            # A card without the flag keeps its free-form description.
            self.writer.edit(role="observer", actor="observer", reference="ummanu-547", description="anything")
        self.assertEqual(self.card("ummanu-548")["description"], revised)
        self.assertEqual(self.card("ummanu-547")["description"], "anything")

    def test_the_audit_that_follows_the_client_sees_the_report_the_journal_never_gets(self) -> None:
        """What the dispatcher must read on this backend, and what it read on 2026-09-10.

        The worker's `report:done` is committed to `requests`/`board_events`; the file journal
        under the same data dir stays empty. A reader built from the data dir alone (the retired file
        journal) would wait for that report forever, which is how secretary-1614 was declared stalled.
        """
        # A done report is refused from a dirty checkout, so give the writer a clean one of its
        # own rather than whatever the test process was started in.
        workspace = Path(self.tmpdir.name) / "workspace"
        workspace.mkdir()
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
        subprocess.run(
            ["git", *identity, "commit", "-q", "--allow-empty", "-m", "seed"],
            cwd=workspace,
            check=True,
        )
        self.writer.workspace = workspace
        self.writer.report(
            role="worker",
            actor="w",
            reference="ummanu-468",
            kind="done",
            body="ready",
            request_id="audit-follows-the-client",
        )
        audit = tasks.task_audit_for(self.client, self.tmpdir.name)
        self.assertIsInstance(audit, SqlTaskAudit)
        reported = audit.events("ummanu-468", kind="reported")
        self.assertEqual([event["request_id"] for event in reported], ["audit-follows-the-client"])
        self.assertEqual(reported[0]["data"]["marker"], "report:done")
        self.assertFalse((Path(self.tmpdir.name) / "board" / "events.ndjson").exists())

    def restore_destination(self):
        """A fresh store holding only the project and sprint the restored cards name."""
        destination = self.card_store(empty_seed(), instance_dir=self.tmpdir.name)
        with destination.transaction():
            destination._execute(
                "INSERT INTO projects (project_id, enabled, registry_present) VALUES ('ummanu', true, true)"
            )
            ensure_sprint_row(destination, "sprint:test")
        self.prepare_sprint_export(destination)
        return destination

    def prepare_sprint_export(self, client):
        """Give minimal legacy sprint parents a closed, explicitly unobserved export shape."""
        with client.transaction():
            for sprint in client.sprints.rows():
                client.sprints.save_metadata(int(sprint["id"]), {
                    "sprint_status": "closed", "sprint_observer": json.dumps(none_choice()),
                })

    def test_kind_review_and_live_impact_survive_export_and_restore(self) -> None:
        self.create_kind("ummanu-550", "research", live_impact=True, description=self.BOUNDS)
        self.create_kind("ummanu-551", "infra", review="required")
        self.create_kind("ummanu-552", "code", review="skipped")
        # The fixture's two legacy rows predate `record_type`; the export requires one.
        self.set_card_metadata("ummanu-468", record_type="task")
        self.set_card_metadata("old-1", record_type="task", project="ummanu", task_type="research")
        expected = {
            "old-1": ("research", "required", False),
            "ummanu-468": ("code", "required", False),
            "ummanu-550": ("research", "skipped", True),
            "ummanu-551": ("infra", "required", False),
            "ummanu-552": ("code", "skipped", False),
        }
        data_dir = Path(self.tmpdir.name) / "round-trip"
        init_layout(data_dir)
        self.prepare_sprint_export(self.client)
        export_board(
            data_dir,
            instance_dir=Path(self.tmpdir.name),
            reader=self.writer.reader,
            sprint_client=self.client,
        )
        exported = {
            card["reference"]: card
            for card in json.loads((data_dir / "board" / "cards.json").read_text(encoding="utf-8"))["cards"]
        }
        self.assertEqual(exported["ummanu-550"]["metadata"]["live_impact"], "1")
        self.assertEqual(exported["ummanu-551"]["metadata"]["review"], "required")
        self.assertNotIn("review", exported["ummanu-468"]["metadata"])

        destination = self.restore_destination()
        self.assertEqual(import_normalized_board(data_dir, client=destination), len(exported))
        restored = TaskReader(destination)
        self.assertEqual(
            {
                reference: (card["type"], card["review"], card["live_impact"])
                for reference in expected
                for card in [restored.show(reference)]
            },
            expected,
        )

    def test_a_worker_card_shows_its_estimate_or_the_default_and_a_refused_one_writes_nothing(self) -> None:
        created = self.create_kind("ummanu-553", "code", estimate_minutes="90")
        self.create_kind("ummanu-554", "research", estimate_minutes="45")
        self.create_kind("ummanu-555", "infra")
        self.create_kind("ummanu-556", "decision")
        default = {"minutes": DEFAULT_ESTIMATE_MINUTES, "source": "default"}

        self.assertEqual(created["task"]["estimate"], {"minutes": 90, "source": "card"})
        self.assertEqual(self.card("ummanu-554")["estimate"], {"minutes": 45, "source": "card"})
        self.assertEqual(self.card("ummanu-555")["estimate"], default)
        # A card that existed before the field reads the default too.
        self.assertEqual(self.card("ummanu-468")["estimate"], default)
        self.assertNotIn("estimate", self.card("ummanu-556"))
        listed = {row["ref"]: row.get("estimate") for row in self.writer.reader.list(states={"ready"})}
        self.assertEqual(listed["ummanu-553"], {"minutes": 90, "source": "card"})

        before = self.board_snapshot()
        for number, (kind, value) in enumerate((("code", "0"), ("infra", "-3"), ("research", "1.5"),
                                                 ("decision", "30")), start=557):
            with self.subTest(kind=kind, value=value), self.assertRaises(TaskError) as raised:
                self.create_kind(f"ummanu-{number}", kind, estimate_minutes=value)
            self.assertEqual(raised.exception.code, "validation")
        # The estimate is part of the create's identity: the same request id with another one is refused.
        with self.assertRaises(TaskError):
            self.create_kind("ummanu-553", "code", estimate_minutes="60")
        self.assertBoardUnchanged(before)

    def test_an_estimate_survives_export_and_restore(self) -> None:
        self.create_kind("ummanu-553", "code", estimate_minutes="90")
        self.create_kind("ummanu-555", "infra")
        self.set_card_metadata("ummanu-468", record_type="task")
        self.set_card_metadata("old-1", record_type="task", project="ummanu", task_type="research")
        data_dir = Path(self.tmpdir.name) / "round-trip"
        init_layout(data_dir)
        self.prepare_sprint_export(self.client)
        export_board(
            data_dir,
            instance_dir=Path(self.tmpdir.name),
            reader=self.writer.reader,
            sprint_client=self.client,
        )

        destination = self.restore_destination()
        import_normalized_board(data_dir, client=destination)
        restored = TaskReader(destination)
        self.assertEqual(restored.show("ummanu-553")["estimate"], {"minutes": 90, "source": "card"})
        self.assertEqual(
            restored.show("ummanu-555")["estimate"], {"minutes": DEFAULT_ESTIMATE_MINUTES, "source": "default"}
        )

    def test_edit_refuses_a_reviewer_head_on_a_skipped_card(self) -> None:
        self.create_kind("ummanu-549", "infra")
        before = self.board_snapshot()
        # The sprint pins no reviewer, so any head the caller names contradicts `skipped`.
        with self.open_sprint(), self.assertRaisesRegex(TaskError, "review is skipped") as raised:
            self.writer.edit(role="observer", actor="observer", reference="ummanu-549", review_head="claude-opus")
        self.assertEqual(raised.exception.code, "validation")
        self.assertBoardUnchanged(before)

    @contextlib.contextmanager
    def pinned_sprint(self):
        """The open sprint with both executors pinned, as `sprint:1446` itself is."""
        from ummanu.sprint_observer import executor_pinned

        with self.open_sprint() as ref:
            sprint = {
                "ref": ref,
                "status": "open",
                "repositories": ["ummanu"],
                "reservations": ["ummanu"],
                "dod": sprint_dod.section(None),
                "executors": {"worker": executor_pinned("codex-worker"), "reviewer": executor_pinned("claude-review")},
            }
            with mock.patch("ummanu.sprints.SprintReader.show", return_value=sprint):
                yield ref

    def create_in(self, sprint_context, reference: str, task_type: str, **fields: object) -> dict:
        role = str(fields.pop("role", "observer"))
        with sprint_context as sprint:
            self.writer.create(
                role=role,
                actor=role,
                project="ummanu",
                task_type=task_type,
                title=f"{task_type} card",
                reference=reference,
                request_id=f"create-{reference}",
                sprint=sprint or "",
                **fields,
            )
        card = self.card(reference)
        return (card["review"], card["routing"]["head_override"] or None, card["routing"]["review_head_override"] or None)

    def test_a_sprint_reviewer_pin_decides_who_reviews_whatever_the_review_choice(self) -> None:
        """secretary-1638 round 3: the pin is applied as on base; `skipped` refuses only an unpinned head."""
        pinned = ("codex-worker", "claude-review")
        for reference, task_type, fields, expected in (
            ("ummanu-560", "research", {}, ("skipped", *pinned)),
            ("ummanu-561", "infra", {}, ("skipped", *pinned)),
            ("ummanu-562", "code", {}, ("required", *pinned)),
            ("ummanu-563", "research", {"review": "required"}, ("required", *pinned)),
            ("ummanu-564", "research", {"review": "skipped", "review_head": "claude-review"}, ("skipped", *pinned)),
            ("ummanu-565", "research", {"review_head": "claude-review"}, ("skipped", *pinned)),
        ):
            with self.subTest(reference=reference):
                self.assertEqual(self.create_in(self.pinned_sprint(), reference, task_type, **fields), expected)

        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "pins its reviewer") as raised:
            self.create_in(self.pinned_sprint(), "ummanu-566", "research", review="skipped", review_head="other")
        self.assertEqual(raised.exception.code, "sprint_executor_pinned")
        self.assertBoardUnchanged(before)

    def test_without_a_sprint_skipped_refuses_any_explicit_reviewer_head(self) -> None:
        # A proposal in Issues is the create that names no sprint.
        no_sprint = contextlib.nullcontext(None)
        self.assertEqual(self.create_in(no_sprint, "ummanu-567", "research", target="issues", role="retro"), ("skipped", None, None))
        self.assertEqual(self.create_in(no_sprint, "ummanu-568", "code", target="issues", role="retro"), ("required", None, None))
        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "review is skipped") as raised:
            self.create_in(no_sprint, "ummanu-569", "research", target="issues", role="retro", review_head="claude-review")
        self.assertEqual(raised.exception.code, "validation")
        self.assertBoardUnchanged(before)

    def test_a_repeated_create_keeps_the_heads_its_sprint_pinned_the_first_time(self) -> None:
        fields = {
            "role": "observer", "actor": "observer", "project": "ummanu", "task_type": "code", "title": "T",
            "reference": "ummanu-572", "request_id": "pinned-create", "sprint": "sprint:test",
        }
        with self.pinned_sprint():
            self.writer.create(**fields)
        with self.open_sprint():
            repeated = self.writer.create(**fields)
            self.assertTrue(repeated["replayed"])
            self.assertEqual(repeated["task"]["routing"]["review_head_override"], "claude-review")
            with self.assertRaisesRegex(TaskError, "belongs to another operation"):
                self.writer.create(**fields, review_head="other")

    def test_edit_of_a_skipped_card_in_a_pinned_sprint_keeps_the_pin(self) -> None:
        self.create_in(self.pinned_sprint(), "ummanu-570", "infra")
        self.create_in(self.pinned_sprint(), "ummanu-571", "code")
        self.set_card_metadata("ummanu-570", review_head="")
        with self.pinned_sprint():
            # Empty head: the pin is written, exactly as on base.
            self.writer.edit(role="observer", actor="observer", reference="ummanu-570", review_head="")
            self.assertEqual(self.card("ummanu-570")["routing"]["review_head_override"], "claude-review")
            self.writer.edit(role="observer", actor="observer", reference="ummanu-570", review_head="claude-review")
            self.assertEqual(self.card("ummanu-570")["review"], "skipped")
            # A required card is untouched by the review choice.
            self.writer.edit(role="observer", actor="observer", reference="ummanu-571", review_head="")
            self.assertEqual(self.card("ummanu-571")["routing"]["review_head_override"], "claude-review")

        before = self.board_snapshot()
        with self.pinned_sprint(), self.assertRaisesRegex(TaskError, "pins its reviewer") as raised:
            self.writer.edit(role="observer", actor="observer", reference="ummanu-570", review_head="other")
        self.assertEqual(raised.exception.code, "sprint_executor_pinned")
        self.assertBoardUnchanged(before)

    def test_auto_reference_enumeration_failure_writes_no_card(self) -> None:
        before = self.board_snapshot()
        original_call = self.client.call

        def invalid_task_reference(method: str, **params: object) -> object:
            if method == "getNextTaskReference":
                return {"unexpected": "shape"}
            return original_call(method, **params)

        with (
            mock.patch.object(self.client, "call", side_effect=invalid_task_reference),
            mock.patch("ummanu.sprints.sprint_guard_index_initialized", return_value=True),
            self.open_sprint() as sprint,
            self.assertRaisesRegex(TaskError, "invalid task reference") as raised,
        ):
            self.writer.create(
                role="observer",
                actor="observer",
                project="ummanu",
                task_type="code",
                title="No fallback",
                request_id="auto-reference-failure",
                sprint=sprint,
            )

        self.assertEqual(raised.exception.code, "backend_error")
        self.assertBoardUnchanged(before)

    def test_auto_reference_refuses_null_or_false_enumeration(self) -> None:
        before = self.board_snapshot()
        original_call = self.client.call

        for reply in (None, False):
            with (
                self.subTest(reply=reply),
                mock.patch.object(
                    self.client,
                    "call",
                    side_effect=lambda method, reply=reply, **params: (
                        reply if method == "getNextTaskReference" else original_call(method, **params)
                    ),
                ),
                mock.patch("ummanu.sprints.sprint_guard_index_initialized", return_value=True),
                self.open_sprint() as sprint,
                self.assertRaisesRegex(TaskError, "invalid task reference") as raised,
            ):
                self.writer.create(
                    role="observer",
                    actor="observer",
                    project="ummanu",
                    task_type="code",
                    title="No fallback",
                    request_id=f"null-reference-{reply}",
                    sprint=sprint,
                )

            self.assertEqual(raised.exception.code, "backend_error")
            self.assertBoardUnchanged(before)

    def test_create_passes_reference_to_atomic_backend_write(self) -> None:
        with (
            mock.patch("ummanu.sprints.sprint_guard_index_initialized", return_value=True),
            self.open_sprint() as sprint,
        ):
            result = self.writer.create(
                role="observer",
                actor="observer",
                project="ummanu",
                task_type="code",
                title="Atomic reference",
                request_id="atomic-reference",
                sprint=sprint,
            )

        # The effect: the card exists under the reference the create answered with.
        self.assertEqual(self.card(result["task"]["ref"])["ref"], result["task"]["ref"])
        # And the claim that has no effect to read: the reference was never patched in by a
        # second write.  A card that was created blank and then updated reads exactly the same,
        # so the absence of the call is the only observation there is.  It is the product's own
        # call either way, so it holds on both backends.
        self.assertEqual(self.board_call_count("updateTask"), 0)

    def test_an_allocated_reference_clears_the_archived_rows_too(self) -> None:
        """An archived card keeps its reference for good, so the counter has to see it."""
        self.add_card(
            reference="ummanu-1404",
            title="Archived",
            state="done",
            archived=True,
            metadata={"project": "ummanu"},
        )

        with self.open_sprint() as sprint:
            created = self.writer.create(
                role="observer",
                actor="observer",
                project="ummanu",
                task_type="code",
                title="Next in line",
                request_id="allocate-above-archived",
                sprint=sprint,
            )

        self.assertEqual(created["task"]["ref"], "ummanu-1405")

    def test_an_allocated_reference_that_is_claimed_is_refused_not_written(self) -> None:
        """The claim check is what proves a reference free; allocation only proposes one.

        An enumeration that missed a row is simulated by allocating a reference the board already
        holds: the card must not be created under someone else's reference.
        """
        before = self.board_snapshot()
        with (
            mock.patch.object(creation, "next_project_reference", return_value="ummanu-468"),
            self.open_sprint() as sprint,
            self.assertRaisesRegex(TaskError, "ummanu-468 is already claimed") as raised,
        ):
            self.writer.create(
                role="observer",
                actor="observer",
                project="ummanu",
                task_type="code",
                title="Collides",
                request_id="allocated-collision",
                sprint=sprint,
            )

        self.assertEqual(raised.exception.code, "validation")
        self.assertBoardUnchanged(before)

    def test_explicit_reference_collision_is_still_refused(self) -> None:
        before = self.board_snapshot()
        with (
            self.open_sprint() as sprint,
            self.assertRaisesRegex(TaskError, "ummanu-468 is already claimed") as raised,
        ):
            self.writer.create(
                role="observer",
                actor="observer",
                project="ummanu",
                task_type="code",
                title="Duplicate",
                reference="ummanu-468",
                request_id="explicit-collision",
                sprint=sprint,
            )

        self.assertEqual(raised.exception.code, "validation")
        self.assertBoardUnchanged(before)

    def test_ready_reset_preserves_codex_launch_mode(self) -> None:
        self.place_card("ummanu-468", "in_progress")
        self.set_card_metadata("ummanu-468", codex_launch_mode="tui")

        result = self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="ready",
            reason="retry",
            request_id="ready-preserves-mode",
        )

        self.assertEqual(result["task"]["routing"]["codex_launch_mode"], "tui")
        self.assertEqual(self.card("ummanu-468")["routing"]["codex_launch_mode"], "tui")

    def test_create_rejects_invalid_codex_launch_mode_without_write(self) -> None:
        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "codex launch mode") as raised:
            self.writer.create(
                role="observer",
                actor="observer",
                project="ummanu",
                task_type="code",
                title="Launch mode",
                codex_launch_mode="shell",
            )

        self.assertEqual(raised.exception.exit_code, 2)
        self.assertBoardUnchanged(before)

    def test_create_rejects_the_retired_exec_launch_mode_without_write(self) -> None:
        """The service layer refuses it too, not only the command that usually calls it."""
        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "codex launch mode must be tui") as raised:
            self.writer.create(
                role="observer",
                actor="observer",
                project="ummanu",
                task_type="code",
                title="Launch mode",
                codex_launch_mode="exec",
            )

        self.assertEqual(raised.exception.exit_code, 2)
        self.assertBoardUnchanged(before)

    def test_worker_create_ready_is_forbidden_without_backend_write(self) -> None:
        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "only proposals in Issues") as raised:
            self.writer.create(
                role="worker",
                actor="w",
                project="ummanu",
                task_type="code",
                title="Continuation",
                target="ready",
            )

        self.assertEqual(raised.exception.code, "role_forbidden")
        self.assertBoardUnchanged(before)

    def test_steward_proposes_in_issues_and_is_audited_as_the_creator(self) -> None:
        """secretary-1709: outside its report, the steward creates proposals as retro does."""
        created = self.writer.create(
            role="steward",
            actor="steward",
            project="ummanu",
            task_type="code",
            title="Finding from the sweep",
            description="non-urgent improvement",
            target="issues",
            request_id="steward-proposal",
        )

        self.assertEqual(created["task"]["state"], "issues")
        self.assertEqual(self.card(created["task"]["ref"])["state"], "issues")
        event = self.writer.audit.committed_event("steward-proposal")
        assert event is not None
        self.assertEqual(event["kind"], "created")
        self.assertEqual(event["actor"], {"role": "steward", "id": "steward"})
        self.assertNotIn("steward_report", event["payload"])

    def test_steward_create_outside_issues_is_refused_as_for_every_proposal_role(self) -> None:
        for role in ("worker", "reviewer", "retro", "steward"):
            with self.subTest(role=role):
                before = self.board_snapshot()
                with self.assertRaisesRegex(TaskError, "only proposals in Issues") as raised:
                    self.writer.create(
                        role=role,
                        actor=role,
                        project="ummanu",
                        task_type="code",
                        title="Continuation",
                        target="ready",
                    )
                self.assertEqual(raised.exception.code, "role_forbidden")
                self.assertBoardUnchanged(before)

    def _failed_claim(self, request_id: str, worker: str = "ummanu-468-runtime") -> None:
        """A claim whose column move is refused: the whole attempt leaves nothing behind."""
        with (
            self.board_refuses("moveTaskPosition"),
            self.assertRaisesRegex(TaskError, "refused the moveTaskPosition") as raised,
        ):
            self.writer.claim(
                role="dispatcher",
                actor="d",
                reference="ummanu-468",
                worker=worker,
                resolved_head="codex",
                request_id=request_id,
            )
        self.assertEqual(raised.exception.code, "backend_error")

    def test_a_failed_claim_move_leaves_neither_a_typed_event_nor_a_claim(self) -> None:
        """The claim write is inside the transition, so a refused move claims nothing.

        The released path wrote the claim metadata first and left a pending record for
        `reconcile` to finish by moving the card. Recovery may no longer repeat a move, so the
        claim is written only once the column effect is proven: a failed attempt has to be
        indistinguishable from one that never ran.
        """
        self.clear_card_metadata("ummanu-468", "claim")

        self._failed_claim("claim-replay")

        self.assertEqual(self.writer.audit.status(), {"ok": True, "pending": 0})
        task = self.writer.reader.show("ummanu-468")
        self.assertEqual(task["state"], "ready")
        self.assertIsNone(task["claim"]["worker"])
        self.assertIsNone(task["routing"]["resolved_worker_head"])

        replayed = self.writer.claim(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            worker="ummanu-468-runtime",
            resolved_head="codex",
            request_id="claim-replay",
        )

        self.assertEqual(replayed["task"]["state"], "in_progress")
        self.assertEqual(replayed["task"]["claim"]["worker"], "ummanu-468-runtime")
        self.assertEqual(self.writer.audit.status(), {"ok": True, "pending": 0})
        self.assertEqual(len(self.writer.audit.events()), 1)

    def test_reconcile_has_nothing_to_repeat_after_a_failed_claim_move(self) -> None:
        self.clear_card_metadata("ummanu-468", "claim")
        self._failed_claim("claim-reconcile")

        self.assertEqual(self.writer.reconcile(), (0, 0))
        task = self.writer.reader.show("ummanu-468")
        self.assertEqual(task["state"], "ready")
        self.assertIsNone(task["claim"]["worker"])

    def test_a_retry_after_a_failed_claim_move_still_meets_every_admission_guard(self) -> None:
        """A new attempt is a new admission, whoever it is: no attempt earns a skipped guard.

        The claimant id is derived from the card, so a retrying dispatcher computes the same
        worker id as the attempt that failed. That must not read as "already mine".
        """
        self.clear_card_metadata("ummanu-468", "claim")
        self._failed_claim("claim-attempt-1")
        # Another code card of the same project is claimed before the retry.
        self.add_card(
            reference="ummanu-999",
            title="Other code",
            state="in_progress",
            metadata={"project": "ummanu", "task_type": "code", "claim": "other-worker"},
        )
        before = self.board_snapshot()

        with self.assertRaisesRegex(TaskError, "waiting for a code slot of project ummanu .*ummanu-999") as raised:
            self.writer.claim(
                role="dispatcher",
                actor="d",
                reference="ummanu-468",
                worker="ummanu-468-runtime",
                resolved_head="codex-b",
                request_id="claim-attempt-2",
            )

        self.assertEqual(raised.exception.code, "capacity_reached")
        self.assertBoardUnchanged(before)
        task = self.writer.reader.show("ummanu-468")
        self.assertEqual(task["state"], "ready")
        self.assertIsNone(task["claim"]["worker"])
        self.assertEqual(self.writer.audit.status(), {"ok": True, "pending": 0})

    def test_a_retry_after_a_failed_claim_move_records_the_head_it_asks_for(self) -> None:
        """The head a new attempt resolved is the head the card gets, not the failed one's.

        A dropped head is the disagreement `claim_mismatch` exists to catch, so a partial claim
        must not leave the next attempt launching against a head the dispatcher no longer holds.
        """
        self.clear_card_metadata("ummanu-468", "claim")
        with (
            self.board_refuses("moveTaskPosition"),
            self.assertRaisesRegex(TaskError, "refused the moveTaskPosition"),
        ):
            self.writer.claim(
                role="dispatcher",
                actor="d",
                reference="ummanu-468",
                worker="ummanu-468-runtime",
                resolved_head="codex-a",
                request_id="claim-head-1",
            )

        claimed = self.writer.claim(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            worker="ummanu-468-runtime",
            resolved_head="codex-b",
            request_id="claim-head-2",
        )

        self.assertIs(claimed["replayed"], False)
        self.assertEqual(claimed["task"]["state"], "in_progress")
        self.assertEqual(claimed["task"]["routing"]["resolved_worker_head"], "codex-b")
        self.assertNotIn(
            "resolved_head",
            claim_mismatch(claimed["task"], "ummanu-468-runtime", "codex-b", ""),
        )

    def test_a_claim_on_a_held_card_is_refused_even_when_it_names_the_same_worker(self) -> None:
        """A live claim closes the door, and naming its holder is not a key to it."""
        held = str(self.card("ummanu-468")["claim"]["worker"])
        before = self.board_snapshot()

        with self.assertRaisesRegex(TaskError, "already claimed") as raised:
            self.writer.claim(
                role="dispatcher",
                actor="d",
                reference="ummanu-468",
                worker=held,
                resolved_head="codex-b",
                request_id="claim-contender",
            )

        self.assertEqual(raised.exception.code, "claim_conflict")
        self.assertBoardUnchanged(before)
        self.assertEqual(self.card("ummanu-468")["routing"]["head_override"], "codex-terra")
        self.assertEqual(self.writer.audit.status(), {"ok": True, "pending": 0})

    def _released_claim_record(self, request_id: str, **payload: object) -> dict[str, object]:
        """One generic `claimed` record shaped exactly as the released writer wrote it."""
        return {
            "event_id": f"evt_{request_id}",
            "schema_version": 1,
            "occurred_at": "2026-08-01T00:00:00+00:00",
            "actor": {"role": "dispatcher", "id": "d"},
            "kind": "claimed",
            "outcome": "success",
            "task_id": self.writer.reader.show("ummanu-468")["id"],
            "ref": "ummanu-468",
            "backend": {"kind": RETIRED_STORE, "task_id": 12, "revision": "r1"},
            "request_id": request_id,
            "payload": dict(payload),
        }

    def _released_pending_claim(self, request_id: str) -> None:
        """The released half-claim: metadata written, column move still owed."""
        self.set_card_metadata("ummanu-468", claim="ummanu-468-runtime")
        self.set_card_metadata("ummanu-468", resolved_head="codex")
        self.writer.audit.stage(
            request_id,
            self._released_claim_record(
                request_id,
                worker="ummanu-468-runtime",
                resolved_head="codex",
                resolved_review_head=None,
                slug=None,
                base_branch=None,
                cap=3,
            ),
        )

    def test_a_released_pending_claim_is_still_finished_by_reconcile(self) -> None:
        """The released recovery survives the migration for the records that need it.

        A claim written before this migration wrote its metadata before the column move, so its
        pending record is an owed move. `reconcile` still completes it exactly as the released
        code did; only the typed path forbids recovery from moving a card.
        """
        self._released_pending_claim("released-pending-claim")

        self.assertEqual(self.writer.reconcile(), (1, 0))

        task = self.writer.reader.show("ummanu-468")
        self.assertEqual(task["state"], "in_progress")
        self.assertEqual(task["claim"]["worker"], "ummanu-468-runtime")
        self.assertEqual(self.writer.audit.status(), {"ok": True, "pending": 0})
        record = self.writer.audit.events()[0]
        self.assertNotIn("record_type", record)
        self.assertEqual(record["kind"], "claimed")

    def test_a_released_pending_claim_id_replays_through_its_released_path(self) -> None:
        """Retrying that id is still the released claim, not a typed transition request."""
        self._released_pending_claim("released-claim-replay")

        replayed = self.writer.claim(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            worker="ummanu-468-runtime",
            resolved_head="codex",
            request_id="released-claim-replay",
        )

        self.assertIs(replayed["replayed"], True)
        self.assertEqual(replayed["task"]["state"], "in_progress")
        self.assertEqual(replayed["task"]["claim"]["worker"], "ummanu-468-runtime")
        self.assertEqual(self.writer.audit.status(), {"ok": True, "pending": 0})
        self.assertEqual(len(self.writer.audit.events()), 1)

    def test_claim_rejects_project_code_capacity_without_write(self) -> None:
        self.clear_card_metadata("ummanu-468", "claim")
        self.add_card(
            reference="ummanu-999",
            title="Other code",
            state="in_progress",
            metadata={"project": "ummanu", "task_type": "code", "claim": "other-worker"},
        )
        before = self.board_snapshot()

        with self.assertRaisesRegex(TaskError, "waiting for a code slot of project ummanu .*ummanu-999") as raised:
            self.writer.claim(
                role="dispatcher",
                actor="d",
                reference="ummanu-468",
                worker="ummanu-468-runtime",
            )

        self.assertEqual(raised.exception.code, "capacity_reached")
        self.assertBoardUnchanged(before)

    def test_a_project_code_concurrency_of_two_admits_a_second_code_card(self) -> None:
        self.clear_card_metadata("ummanu-468", "claim")
        self.add_card(
            reference="ummanu-999",
            title="Other code",
            state="in_progress",
            metadata={"project": "ummanu", "task_type": "code", "claim": "other-worker"},
        )

        claimed = self.writer.claim(
            role="dispatcher", actor="d", reference="ummanu-468", worker="ummanu-468-runtime", code_cap=2
        )

        self.assertEqual(claimed["task"]["state"], "in_progress")

    def test_a_full_installation_names_the_cards_holding_its_slots(self) -> None:
        self.clear_card_metadata("ummanu-468", "claim")
        self.add_card(
            reference="other-1",
            title="Research elsewhere",
            state="in_progress",
            metadata={"project": "other", "task_type": "research", "claim": "other-worker"},
        )
        before = self.board_snapshot()

        with self.assertRaisesRegex(TaskError, r"waiting for a slot \(head_capacity 1\): other-1") as raised:
            self.writer.claim(role="dispatcher", actor="d", reference="ummanu-468", worker="w", cap=1)

        self.assertEqual(raised.exception.code, "capacity_reached")
        self.assertBoardUnchanged(before)

    def test_claim_counts_a_parked_card_as_an_active_code_task(self) -> None:
        """A card in an active stage holds its project's code slot."""
        self.clear_card_metadata("ummanu-468", "claim")
        self.add_card(
            reference="ummanu-999",
            title="Parked code",
            state="assessment",
            metadata={"project": "ummanu", "task_type": "code", "claim": "other-worker"},
        )
        for state in ("assessment", "ci", "review"):
            with self.subTest(state=state):
                self.place_card("ummanu-999", state)
                before = self.board_snapshot()
                with self.assertRaisesRegex(
                    TaskError, "waiting for a code slot of project ummanu .*ummanu-999"
                ) as raised:
                    self.writer.claim(
                        role="dispatcher", actor="d", reference="ummanu-468", worker="ummanu-468-runtime",
                    )
                self.assertEqual(raised.exception.code, "capacity_reached")
                self.assertBoardUnchanged(before)

    def test_archive_refuses_a_parked_card(self) -> None:
        """Assessment is a wait, not a resting place: the worker and workspace are still owned."""
        self.clear_card_metadata("ummanu-468", "claim")
        self.place_card("ummanu-468", "assessment")
        before = self.board_snapshot()

        with self.assertRaisesRegex(TaskError, "live worker or reviewer") as raised:
            self.writer.archive(role="po", actor="operator", reference="ummanu-468", reason="cleanup")

        self.assertEqual(raised.exception.code, "live_work")
        self.assertBoardUnchanged(before)

    def test_reviewer_verdict_uses_review_marker(self) -> None:
        result = self.writer.verdict(
            role="reviewer",
            actor="r",
            reference="ummanu-468",
            kind="green",
            body="ok",
            request_id="green",
        )

        self.assertEqual(result["action"], "verdict")
        self.assertEqual(self.card_comments("ummanu-468")[-1], "[review:green]\nok")
        self.assertEqual(self.card("ummanu-468")["comments"][-1]["marker"], "review:green")

    def test_validate_to_in_progress_rework_is_dispatcher_only(self) -> None:
        self.place_card("ummanu-468", "validate")
        self.set_card_metadata("ummanu-468", resolved_review_head="codex-reviewer")

        result = self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="in_progress",
            reason="review:red",
            request_id="rework",
        )

        self.assertEqual(result["task"]["state"], "in_progress")
        self.assertIsNone(self.card("ummanu-468")["routing"]["resolved_review_head"])

    def test_completed_ready_replay_does_not_reset_metadata_again(self) -> None:
        self.place_card("ummanu-468", "in_progress")
        self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="ready",
            reason="",
            request_id="ready-done",
        )
        self.place_card("ummanu-468", "validate")
        self.set_card_metadata("ummanu-468", claim="codex-terra")
        self.set_card_metadata("ummanu-468", resolved_head="codex-terra")
        self.set_card_metadata("ummanu-468", resolved_review_head="codex-reviewer")
        self.set_card_metadata("ummanu-468", retry_same="1")
        before = self.card("ummanu-468")
        second = self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="ready",
            reason="",
            request_id="ready-done",
        )

        self.assertEqual(second["task"]["state"], "validate")
        # Nothing was reset a second time: the whole card is what the fixture left, claim and
        # resolved heads and retry counters included.
        self.assertEqual(self.card("ummanu-468"), before)
        self.assertEqual(self.card("ummanu-468")["claim"]["worker"], "codex-terra")
        self.assertEqual(len(self.writer.audit.events()), 1)

    # --- decision and operation cards (secretary-1758) -------------------------------------

    DECISION_BODY = "## Decision\nShip the narrow cut.\n\n## How to verify\n`ummanu sprint show`\n"

    def test_the_observer_and_the_po_create_both_kinds_skipped_and_unpinned(self) -> None:
        """The PO needs no sprint override for them, and a sprint's executor pins do not apply."""
        for number, (kind, role) in enumerate(
            (("decision", "observer"), ("operation", "observer"), ("decision", "po"), ("operation", "po")),
            start=580,
        ):
            with self.subTest(kind=kind, role=role):
                reference = f"ummanu-{number}"
                # An operation card names its production (secretary-1764).
                production = {"touches_production": "none"} if kind == "operation" else {}
                self.assertEqual(
                    self.create_in(self.pinned_sprint(), reference, kind, role=role, **production),
                    ("skipped", None, None),
                )
                card = self.card(reference)
                self.assertEqual((card["type"], card["sprint"], card["state"]), (kind, "sprint:test", "ready"))
                self.assertEqual(self.writer.audit.events(reference)[0]["payload"]["review"], "skipped")

    def test_a_decision_create_refused_for_a_flag_writes_nothing(self) -> None:
        before = self.board_snapshot()
        with self.open_sprint() as sprint, self.assertRaisesRegex(TaskError, "takes no --head") as raised:
            self.writer.create(
                role="po", actor="po", project="ummanu", task_type="decision", title="T",
                sprint=sprint, head="codex",
            )
        self.assertEqual(raised.exception.code, "validation")
        with self.assertRaisesRegex(TaskError, "needs --sprint"):
            self.writer.create(role="po", actor="po", project="ummanu", task_type="operation", title="T")
        self.assertBoardUnchanged(before)

    def register_projects(self, *projects: str) -> None:
        """The instance's project registry, which `--touches-production` is checked against."""
        registry = Path(self.tmpdir.name) / "projects"
        registry.mkdir(exist_ok=True)
        for project in projects:
            (registry / f"{project}.yaml").write_text(f"id: {project}\n", encoding="utf-8")

    def test_an_operation_create_requires_a_registered_production_or_none_and_writes_nothing_otherwise(self) -> None:
        """secretary-1764: required on operation, refused on every other kind, an unknown project refused."""
        self.register_projects("ummanu", "relay")
        before = self.board_snapshot()
        for number, (kind, fields, message) in enumerate(
            (
                ("operation", {}, "needs --touches-production <project>|none"),
                ("operation", {"touches_production": "ghost"}, "unknown registered project: ghost"),
                ("decision", {"touches_production": "none"}, "a decision card takes none"),
                ("research", {"touches_production": "relay"}, "a research card takes none"),
            ),
            start=596,
        ):
            with self.subTest(kind=kind, fields=fields), self.assertRaisesRegex(TaskError, message) as raised:
                self.create_kind(f"ummanu-{number}", kind, **fields)
            self.assertEqual(raised.exception.code, "validation")
        self.assertBoardUnchanged(before)

    def test_an_operation_stores_its_production_and_show_and_list_carry_it(self) -> None:
        self.register_projects("ummanu", "relay")
        created = self.create_kind("ummanu-594", "operation", touches_production="relay")
        self.create_kind("ummanu-595", "operation", touches_production="none")
        self.create_kind("ummanu-593", "decision")

        self.assertEqual(created["task"]["touches_production"], "relay")
        card = self.card("ummanu-594")
        self.assertEqual(card["touches_production"], "relay")
        self.assertEqual(card["extensions"]["extra"]["touches_production"], "relay")
        self.assertEqual(self.card("ummanu-595")["touches_production"], "none")
        self.assertNotIn("touches_production", self.card("ummanu-593"))
        listed = {row["ref"]: row.get("touches_production") for row in self.writer.reader.list(states={"ready"})}
        self.assertEqual(
            (listed["ummanu-594"], listed["ummanu-595"], listed["ummanu-593"]), ("relay", "none", None)
        )
        # The production is part of the create's identity: the same request id with another one is refused.
        self.assertEqual(self.writer.audit.events("ummanu-594")[0]["payload"]["touches_production"], "relay")
        after = self.board_snapshot()
        with self.assertRaises(TaskError):
            self.create_kind("ummanu-594", "operation", touches_production="ummanu")
        self.assertBoardUnchanged(after)

    def in_progress_decision(self, reference: str = "ummanu-590") -> str:
        self.create_kind(reference, "decision")
        self.place_card(reference, "in_progress")
        return reference

    def test_complete_writes_the_record_and_the_done_in_one_transition_and_repeats_as_a_replay(self) -> None:
        reference = self.in_progress_decision()

        first = self.writer.complete(
            role="po", actor="po", reference=reference, kind="decision", body=self.DECISION_BODY,
            request_id="complete-590",
        )
        after = self.board_snapshot()
        again = self.writer.complete(
            role="po", actor="po", reference=reference, kind="decision", body=self.DECISION_BODY,
            request_id="complete-590",
        )

        self.assertEqual((first["replayed"], again["replayed"]), (False, True))
        self.assertEqual(first["event_id"], again["event_id"])
        self.assertBoardUnchanged(after)
        card = self.card(reference)
        self.assertEqual(card["state"], "done")
        [comment] = [body for body in self.card_comments(reference) if "[completion:decision]" in body]
        self.assertTrue(comment.startswith("[po]\n[completion:decision]\n"))
        self.assertEqual(
            po_completion_record(card),
            {"Decision": "Ship the narrow cut.", "How to verify": "`ummanu sprint show`"},
        )
        [done] = [event for event in self.writer.audit.events(reference) if event.get("transition", {}).get("target") == "done"]
        self.assertEqual((done["actor"]["role"], done["transition"]["source"]), ("po", "in_progress"))

        with self.assertRaises(TaskError) as raised:
            self.writer.complete(
                role="po", actor="po", reference=reference, kind="decision",
                body=self.DECISION_BODY.replace("narrow", "wide"), request_id="complete-590",
            )
        self.assertEqual(raised.exception.code, "request_conflict")
        self.assertBoardUnchanged(after)

    def test_complete_refuses_a_card_not_in_progress_another_kind_or_a_body_without_its_sections(self) -> None:
        reference = self.in_progress_decision("ummanu-591")
        self.create_kind("ummanu-592", "decision")
        before = self.board_snapshot()
        for fields, code in (
            ({"reference": "ummanu-592"}, "transition_forbidden"),
            ({"kind": "operation", "body": "## What was done\nx\n\n## How to verify\ny\n"}, "validation"),
            ({"body": "## Decision\nYes.\n"}, "validation"),
            ({"role": "observer"}, "role_forbidden"),
        ):
            call = {"role": "po", "actor": "po", "reference": reference, "kind": "decision", "body": self.DECISION_BODY,
                    "request_id": f"complete-{len(fields)}-{code}", **fields}
            with self.subTest(fields=fields), self.assertRaises(TaskError) as raised:
                self.writer.complete(**call)
            self.assertEqual(raised.exception.code, code)
        self.assertBoardUnchanged(before)

    def test_a_decision_card_takes_no_head_capacity(self) -> None:
        """Three active cards fill the capacity for a head, not for a card the PO executes."""
        for number in (901, 902, 903):
            self.add_card(
                reference=f"ummanu-{number}",
                title="Other work",
                state="in_progress",
                metadata={"project": "ummanu", "task_type": "research", "claim": f"w{number}"},
            )
        reference = "ummanu-593"
        self.create_kind(reference, "decision")

        claimed = self.writer.claim(role="dispatcher", actor="d", reference=reference, worker="po-card")

        self.assertEqual(claimed["task"]["state"], "in_progress")
        self.clear_card_metadata("ummanu-468", "claim")
        self.place_card("ummanu-903", "done")
        # The active decision card is not counted either: two headed cards and it leave room for one.
        self.writer.claim(role="dispatcher", actor="d", reference="ummanu-468", worker="ummanu-468-runtime")
        self.assertEqual(self.card_state("ummanu-468"), "in_progress")

    # --- handover to the owner (secretary-1761) -----------------------------------------------

    HANDOVER_REASON = "Pay the relay provider: the owner holds the card."

    def hand_over(self, reference: str, request_id: str, reason: str = HANDOVER_REASON) -> dict:
        return self.writer.handover(
            role="po", actor="po", reference=reference, to="owner", reason=reason, request_id=request_id
        )

    def refusing_comments(self):
        served = self.client.call

        def refuse(method: str, **params: object) -> object:
            if method == "createComment":
                raise TaskError("backend_error", "the board refused the comment write", 1)
            return served(method, **params)

        return mock.patch.object(self.client, "call", side_effect=refuse)

    def test_handover_marks_and_comments_in_one_write_and_repeats_as_a_replay(self) -> None:
        reference = self.in_progress_decision("ummanu-594")

        first = self.hand_over(reference, "handover-594")
        after = self.board_snapshot()
        again = self.hand_over(reference, "handover-594")

        self.assertEqual((first["replayed"], again["replayed"]), (False, True))
        self.assertEqual(first["event_id"], again["event_id"])
        self.assertBoardUnchanged(after)
        card = self.card(reference)
        self.assertEqual(card["state"], "in_progress")
        self.assertEqual((card["waiting_owner"]["reason"], card["waiting_owner"]["by"]), (self.HANDOVER_REASON, "po"))
        self.assertEqual(self.card_extension(reference, "waiting_owner_reason"), self.HANDOVER_REASON)
        [comment] = [body for body in self.card_comments(reference) if "[handover:owner]" in body]
        self.assertTrue(comment.startswith("[po]\n[handover:owner]\n"))
        [event] = [e for e in self.writer.audit.events(reference) if e.get("kind") == "handed_to_owner"]
        self.assertEqual((event["request_id"], event["payload"]["to"]), ("handover-594", "owner"))
        [listed] = [task for task in self.writer.reader.list() if task["ref"] == reference]
        self.assertEqual(listed["waiting_owner"], card["waiting_owner"])

        with self.assertRaises(TaskError) as raised:
            self.hand_over(reference, "handover-594-again", reason="Another reason.")
        self.assertEqual(raised.exception.code, "already_handed_over")
        self.assertBoardUnchanged(after)

    def test_a_handover_that_fails_after_its_mark_leaves_nothing(self) -> None:
        reference = self.in_progress_decision("ummanu-595")
        before = self.board_snapshot()

        with self.refusing_comments(), self.assertRaises(TaskError):
            self.hand_over(reference, "handover-595")

        self.assertBoardUnchanged(before)
        self.assertNotIn("waiting_owner", self.card(reference))
        self.assertIsNone(self.card_extension(reference, "waiting_owner"))
        self.assertIsNone(self.writer.audit.committed_event("handover-595"))

    def test_complete_clears_the_mark_with_the_done_and_a_failed_completion_keeps_both(self) -> None:
        reference = self.in_progress_decision("ummanu-596")
        self.hand_over(reference, "handover-596")
        before = self.board_snapshot()

        with self.refusing_comments(), self.assertRaises(TaskError):
            self.writer.complete(
                role="po", actor="po", reference=reference, kind="decision", body=self.DECISION_BODY,
                request_id="complete-596",
            )
        self.assertBoardUnchanged(before)
        self.assertEqual(self.card(reference)["waiting_owner"]["reason"], self.HANDOVER_REASON)

        self.writer.complete(
            role="po", actor="po", reference=reference, kind="decision", body=self.DECISION_BODY,
            request_id="complete-596",
        )

        card = self.card(reference)
        self.assertEqual(card["state"], "done")
        self.assertNotIn("waiting_owner", card)
        for key in ("waiting_owner", "waiting_owner_reason", "waiting_owner_by"):
            self.assertIsNone(self.card_extension(reference, key), key)

    def test_the_owner_comments_on_any_card_as_the_owner(self) -> None:
        self.writer.comment(role="owner", actor="owner", reference="ummanu-468", body="Yes.", request_id="owner-468")

        self.assertEqual(self.card_comments("ummanu-468")[-1], "[owner]\nYes.")
        self.assertEqual(self.card("ummanu-468")["comments"][-1]["marker"], "owner")
        event = self.writer.audit.committed_event("owner-468")
        self.assertEqual((event["kind"], event["actor"], event["payload"]["marker"]), ("commented", {"role": "owner", "id": "owner"}, "owner"))

    # --- wait cards (secretary-1790) ------------------------------------------------------------

    RUN_URL = "https://github.com/vladmesh/ummanu/actions/runs/4242"

    def create_wait(self, reference: str, **wait: object) -> dict:
        request = {"run": self.RUN_URL, "deadline": "2h", "returns": ["observer", "dependents"], **wait}
        return self.create_kind(reference, "wait", wait=request)

    def freeze(self, reference: str, outcome: str = "target_reached") -> None:
        """What the dispatcher writes when it freezes the wait's first terminal fact."""
        from ummanu.board.wait_card import WaitState, result_key

        result = {"outcome": outcome, "fact": {"conclusion": "failure"}, "summary": "s", "evidence": "", "frozen_at": "t"}
        result["key"] = result_key(result)
        self.set_card_metadata(reference, wait_state=WaitState(since="t", result=result).text())

    def test_a_wait_card_stores_its_spec_and_show_and_list_carry_its_wait_block(self) -> None:
        with mock.patch.object(TaskWriter, "_po_session_state", return_value="open"):
            created = self.create_wait("ummanu-610", returns=["observer", "dependents", "po-session:s-1"])
        self.create_wait("ummanu-611", run="", card="ummanu-468", states="done,blocked", deadline="1d")
        self.create_wait("ummanu-612", run="", until="2099-01-01T00:00:00Z", deadline="2099-01-02T00:00:00Z")

        card = self.card("ummanu-610")
        self.assertEqual((card["type"], card["review"], card["state"]), ("wait", "skipped", "ready"))
        stored = json.loads(self.card_extension("ummanu-610", "wait"))
        self.assertEqual(stored["target"], {"kind": "github_run", "repo": "vladmesh/ummanu", "run_id": 4242, "url": self.RUN_URL})
        self.assertEqual(stored["return"], ["observer", "dependents", "po-session:s-1"])
        block = card["wait"]
        self.assertEqual((block["state"], block["target"]["link"], block["deadline"]), ("waiting", self.RUN_URL, stored["deadline"]))
        self.assertEqual(created["task"]["wait"], block)
        self.assertEqual(self.card("ummanu-611")["wait"]["target"], {"kind": "card", "ref": "ummanu-468", "states": ["done", "blocked"]})
        self.assertEqual(self.card("ummanu-612")["wait"]["target"], {"kind": "time", "at": "2099-01-01T00:00:00Z"})
        [listed] = [row for row in self.writer.reader.list(states={"ready"}) if row["ref"] == "ummanu-610"]
        self.assertEqual(listed["wait"], block)
        self.assertNotIn("wait", self.card("ummanu-468"))
        # The request id binds the flags as given, so a retry is a replay whatever the clock says.
        payload = self.writer.audit.events("ummanu-610")[0]["payload"]
        self.assertEqual(payload["wait_request"]["returns"], ["observer", "dependents", "po-session:s-1"])
        after = self.board_snapshot()
        with mock.patch.object(TaskWriter, "_po_session_state", return_value="open"):
            again = self.create_wait("ummanu-610", returns=["observer", "dependents", "po-session:s-1"])
        self.assertTrue(again["replayed"])
        self.assertBoardUnchanged(after)

    def test_a_wait_card_needs_no_project_reservation_and_a_refused_one_writes_nothing(self) -> None:
        with self.open_sprint():
            self.writer.create(
                role="po", actor="po", project="relay", task_type="wait", title="Wait", reference="ummanu-614",
                sprint="sprint:test", wait={"until": "2099-01-01T00:00:00Z", "deadline": "2099-01-02T00:00:00Z",
                                            "returns": ["observer"]},
            )
        self.assertEqual((self.card("ummanu-614")["project"], self.card("ummanu-614")["sprint"]), ("relay", "sprint:test"))
        before = self.board_snapshot()
        with (
            mock.patch.object(TaskWriter, "_po_session_state", return_value=""),
            self.assertRaisesRegex(TaskError, "names no PO session") as raised,
        ):
            self.create_wait("ummanu-615", returns=["po-session:ghost"])
        self.assertEqual(raised.exception.code, "validation")
        with self.assertRaisesRegex(TaskError, "has already passed"):
            self.create_wait("ummanu-615", deadline="2020-01-01T00:00:00Z")
        self.assertBoardUnchanged(before)

    def test_cancel_marks_and_comments_once_and_refuses_what_it_cannot_cancel(self) -> None:
        self.create_wait("ummanu-616")
        self.place_card("ummanu-616", "in_progress")

        first = self.writer.cancel(
            role="po", actor="po", reference="ummanu-616", reason="The release was withdrawn.", request_id="cancel-616"
        )
        after = self.board_snapshot()
        again = self.writer.cancel(
            role="po", actor="po", reference="ummanu-616", reason="The release was withdrawn.", request_id="cancel-616"
        )

        self.assertEqual((first["replayed"], again["replayed"]), (False, True))
        self.assertBoardUnchanged(after)
        card = self.card("ummanu-616")
        self.assertEqual(card["state"], "in_progress")
        self.assertEqual((card["wait"]["cancel"]["reason"], card["wait"]["cancel"]["role"]), ("The release was withdrawn.", "po"))
        [comment] = [body for body in self.card_comments("ummanu-616") if "[wait:cancel]" in body]
        self.assertTrue(comment.startswith("[po]\n[wait:cancel]\n"))
        self.assertEqual(self.writer.audit.committed_event("cancel-616")["kind"], "wait_cancelled")
        for reference, fields, code in (
            ("ummanu-616", {"reason": "Again."}, "already_cancelled"),
            ("ummanu-616", {"reason": "  "}, "validation"),
        ):
            with self.subTest(reference=reference, fields=fields), self.assertRaises(TaskError) as raised:
                self.writer.cancel(role="po", actor="po", reference=reference, **fields)
            self.assertEqual(raised.exception.code, code)
        self.assertBoardUnchanged(after)

        self.create_wait("ummanu-617")
        self.freeze("ummanu-617", "deadline_passed")
        with self.assertRaises(TaskError) as raised:
            self.writer.cancel(role="po", actor="po", reference="ummanu-617", reason="Too late.")
        self.assertEqual(raised.exception.code, "already_settled")
        with as_observer("sprint:other"), self.assertRaises(TaskError):
            self.writer.cancel(role="observer", actor="observer", reference="ummanu-617", reason="Not mine.")
        self.assertIsNone(self.card("ummanu-617")["wait"]["cancel"])

        self.create_wait("ummanu-618")
        with as_observer("sprint:test"):
            self.writer.cancel(role="observer", actor="observer", reference="ummanu-618", reason="Mine.")
        self.assertEqual(self.card("ummanu-618")["wait"]["cancel"]["role"], "observer")

    def test_a_cancelled_waiting_wait_card_still_has_cancelled_delivered_to_its_returns(self) -> None:
        from types import SimpleNamespace

        from ummanu.dispatch.wait_cards import advance_wait_card

        self.create_wait("ummanu-628")
        self.create_kind("ummanu-629", "code", blocked_by="ummanu-628")
        self.place_card("ummanu-628", "in_progress")

        cancelled = self.writer.cancel(
            role="po", actor="po", reference="ummanu-628", reason="Not needed.", request_id="cancel-628"
        )
        with self.assertRaises(TaskError) as raised:
            self.writer.cancel(role="po", actor="po", reference="ummanu-628", reason="Again.")
        runtime = SimpleNamespace(
            owner="ummanu-dispatcher", reader=self.writer.reader, writer=self.writer, audit=self.writer.audit,
            save_records=lambda payload, records: None,
        )
        ended = advance_wait_card(runtime, self.writer.reader.show("ummanu-628"), {}, {}, "attempt-628")

        self.assertEqual((cancelled["action"], cancelled["task"]["closed"]), ("wait_cancelled", False))
        self.assertEqual(raised.exception.code, "already_cancelled")
        self.assertIn("delivery to dependents, the terminal move is pending", raised.exception.message)
        self.assertEqual((ended["action"], ended["state"]), ("wait-ended", "done"))
        card = self.card("ummanu-628")
        self.assertEqual((card["state"], card["wait"]["state"], card["wait"]["delivery"]), ("done", "cancelled", "complete"))
        self.assertEqual(self.card_state("ummanu-629"), "blocked")
        self.assertTrue(any("[wait:cancelled]" in body for body in self.card_comments("ummanu-629")))

    def test_the_dispatcher_takes_its_two_wait_edges_only_for_waits_and_neither_is_charged(self) -> None:
        from ummanu.dispatch.production import _budget_event_type

        self.create_kind("ummanu-620", "research")
        self.place_card("ummanu-620", "in_progress")
        self.create_wait("ummanu-621")
        self.place_card("ummanu-621", "in_progress")
        self.create_kind("ummanu-622", "code", blocked_by="ummanu-621")
        self.create_kind("ummanu-623", "code", blocked_by="ummanu-620")
        before = self.board_snapshot()
        for reference, target in (("ummanu-620", "done"), ("ummanu-621", "done"), ("ummanu-623", "blocked")):
            with self.subTest(reference=reference), self.assertRaises(TaskError) as raised:
                self.writer.move(role="dispatcher", actor="d", reference=reference, target=target, reason="r")
            self.assertEqual(raised.exception.code, "transition_forbidden")
        self.assertBoardUnchanged(before)

        self.freeze("ummanu-621")
        self.writer.move(
            role="dispatcher", actor="d", reference="ummanu-621", target="done", reason="[wait:target_reached]",
            request_id="wait-done-621", wait_outcome="target_reached",
        )
        self.writer.move(
            role="dispatcher", actor="d", reference="ummanu-622", target="blocked", reason="the wait ended",
            request_id="wait-dependent-622", wait_outcome="cancelled",
            terminal_taxonomy={"version": 2, "disposition": "blocked", "blocked_reason": "other",
                               "source_evidence": "other", "budget_class": "blocked", "provenance": "forward"},
        )
        self.writer.move(role="dispatcher", actor="d", reference="ummanu-620", target="blocked", reason="other",
                         request_id="plain-blocked-620")

        self.assertEqual((self.card_state("ummanu-621"), self.card_state("ummanu-622")), ("done", "blocked"))
        self.assertIn("[dispatcher]\n[wait:target_reached]", self.card_comments("ummanu-621"))
        for request_id, charged in (("wait-done-621", None), ("wait-dependent-622", None), ("plain-blocked-620", "blocked")):
            event = self.writer.audit.committed_event(request_id)
            self.assertEqual(_budget_event_type(event), charged, request_id)

    def test_the_dispatcher_closes_a_cancelled_wait_as_done_but_not_an_unreached_one(self) -> None:
        for reference, outcome in (("ummanu-625", "cancelled"), ("ummanu-626", "deadline_passed")):
            self.create_wait(reference)
            self.place_card(reference, "in_progress")
            self.freeze(reference, outcome)

        self.writer.move(
            role="dispatcher", actor="d", reference="ummanu-625", target="done", reason="[wait:cancelled]",
            request_id="wait-done-625", wait_outcome="cancelled",
        )
        with self.assertRaises(TaskError) as raised:
            self.writer.move(
                role="dispatcher", actor="d", reference="ummanu-626", target="done", reason="[wait:deadline_passed]",
                request_id="wait-done-626", wait_outcome="deadline_passed",
            )

        self.assertEqual(raised.exception.code, "transition_forbidden")
        self.assertEqual((self.card_state("ummanu-625"), self.card_state("ummanu-626")), ("done", "in_progress"))

    def test_only_the_dispatcher_records_a_wait_state_and_only_on_a_wait_card(self) -> None:
        self.create_wait("ummanu-624")
        self.writer.record_wait_state(role="dispatcher", actor="d", reference="ummanu-624", state='{"since":"t"}')
        self.assertEqual(self.card_extension("ummanu-624", "wait_state"), '{"since":"t"}')
        with self.assertRaises(TaskError):
            self.writer.record_wait_state(role="po", actor="po", reference="ummanu-624", state="{}")
        with self.assertRaisesRegex(TaskError, "not a wait card"):
            self.writer.record_wait_state(role="dispatcher", actor="d", reference="ummanu-468", state="{}")

    # --- PO delegation: the PO turn a card came from (secretary-1792) -----------------------------

    ORIGIN: ClassVar[dict[str, str]] = {"session": "po-s-1", "request": "web-msg-9"}

    def create_as_po(self, reference: str, task_type: str = "research", **fields: object) -> dict:
        """The PO's create outside every sprint, as `task create --role po` inside or outside a PO turn."""
        with self.open_sprint():
            return self.writer.create(
                role="po", actor="po", project="ummanu", task_type=task_type, title=f"{task_type} card",
                reference=reference, request_id=f"create-{reference}", **fields,
            )

    def test_a_create_in_a_po_turn_records_its_origin_and_show_and_list_carry_it(self) -> None:
        created = self.create_as_po("ummanu-630", origin=self.ORIGIN)

        card = self.card("ummanu-630")
        self.assertEqual(json.loads(self.card_extension("ummanu-630", "po_origin")), self.ORIGIN)
        self.assertEqual(
            card["origin"],
            {"po_session": "po-s-1", "request_id": "web-msg-9", "current_session": "po-s-1", "executor": None,
             "returns": []},
        )
        self.assertEqual(created["task"]["origin"], card["origin"])
        [listed] = [row for row in self.writer.reader.list(states={"ready"}) if row["ref"] == "ummanu-630"]
        self.assertEqual(listed["origin"], card["origin"])
        self.assertEqual(self.writer.audit.events("ummanu-630")[0]["payload"]["po_origin"], self.ORIGIN)

        # Outside a PO turn there is no origin, on any role's card.
        self.create_as_po("ummanu-631")
        self.create_kind("ummanu-632", "research")
        for reference in ("ummanu-631", "ummanu-632"):
            self.assertNotIn("origin", self.card(reference))
            self.assertIsNone(self.card_extension(reference, "po_origin"))

        # The origin is part of the request identity: the same turn replays, another one conflicts.
        after = self.board_snapshot()
        self.assertTrue(self.create_as_po("ummanu-630", origin=self.ORIGIN)["replayed"])
        with self.assertRaises(TaskError):
            self.create_as_po("ummanu-630", origin={"session": "po-s-2", "request": "other"})
        self.assertBoardUnchanged(after)

    # --- the origin-return outbox (secretary-1792) ----------------------------------------------

    def outbox(self, reference: str | None = None) -> list[tuple]:
        """`origin_returns` as the store holds it: (card, event id, column, status, session), in id order."""
        rows = self.client._query(
            "SELECT task_ref, event_id, target_state, status, session FROM origin_returns ORDER BY id"
        )
        return [tuple(row) for row in rows if reference is None or row[0] == reference]

    def event_id_of(self, request_id: str) -> str:
        return str(self.writer.audit.committed_event(request_id)["event_id"])

    def test_every_writer_of_a_terminal_transition_writes_its_outbox_row_in_the_same_commit(self) -> None:
        wait = {"until": "2099-01-01T00:00:00Z", "deadline": "2099-01-02T00:00:00Z"}
        self.create_as_po("ummanu-650", origin=self.ORIGIN)
        self.create_as_po("ummanu-651", origin=self.ORIGIN)
        self.create_as_po("ummanu-652", "decision", origin=self.ORIGIN)
        with mock.patch.object(TaskWriter, "_po_session_state", return_value="open"):
            self.create_as_po("ummanu-653", "wait", origin=self.ORIGIN, wait=wait)
        self.create_as_po("ummanu-654")
        for reference in ("ummanu-651", "ummanu-652", "ummanu-653", "ummanu-654"):
            self.place_card(reference, "in_progress")

        with self.open_sprint():
            # The PO's move, by hand.
            self.writer.move(role="po", actor="po", reference="ummanu-650", target="done", reason="done", request_id="m-650")
            # A dispatcher edge.
            self.writer.move(role="dispatcher", actor="d", reference="ummanu-651", target="blocked",
                             reason="the worker stalled", request_id="m-651")
            # `task complete`.
            self.writer.complete(role="po", actor="po", reference="ummanu-652", kind="decision",
                                 body=self.DECISION_BODY, request_id="m-652", po_session="po-s-1")
            # The dispatcher's wait edge: a wait card owes no return; it has its own addresses.
            self.freeze("ummanu-653")
            self.writer.move(role="dispatcher", actor="d", reference="ummanu-653", target="done",
                             reason="[wait:target_reached]", request_id="m-653", wait_outcome="target_reached")
            # A card with no origin owes nothing.
            self.writer.move(role="po", actor="po", reference="ummanu-654", target="blocked", reason="x",
                             request_id="m-654")

        expected = [
            ("ummanu-650", self.event_id_of("m-650"), "done", None, None),
            ("ummanu-651", self.event_id_of("m-651"), "blocked", None, None),
            ("ummanu-652", self.event_id_of("m-652"), "done", None, None),
        ]
        self.assertEqual(self.outbox(), expected)
        [(event_id, request_id)] = self.client._query(
            "SELECT event_id, request_id FROM origin_returns WHERE task_ref = 'ummanu-650'"
        )
        self.assertEqual((event_id, request_id), (self.event_id_of("m-650"), "m-650"))

        # Reopen, a later move and archive write no row and touch none; a replay writes nothing.
        with self.open_sprint():
            self.writer.move(role="po", actor="po", reference="ummanu-650", target="ready", reason="reopen",
                             request_id="r-650")
            self.writer.move(role="po", actor="po", reference="ummanu-650", target="done", reason="done",
                             request_id="m-650")
            self.writer.archive(role="po", actor="po", reference="ummanu-651", reason="parked for good")
        self.assertEqual(self.outbox(), expected)
        # `task show` reads the card's rows for its origin block.
        [shown] = self.card("ummanu-652")["origin"]["returns"]
        self.assertEqual((shown["event_id"], shown["state"], shown["status"]), (self.event_id_of("m-652"), "done", None))

    def test_a_transition_and_its_outbox_row_commit_together_or_not_at_all(self) -> None:
        self.create_as_po("ummanu-655", origin=self.ORIGIN)
        before = self.board_snapshot()

        with (
            self.open_sprint(),
            mock.patch.object(SqlTaskAudit, "_write_board_event", side_effect=RuntimeError("injected before commit")),
            self.assertRaises((RuntimeError, TaskError)),
        ):
            self.writer.move(role="po", actor="po", reference="ummanu-655", target="done", reason="done",
                             request_id="m-655")

        self.assertEqual(self.card_state("ummanu-655"), "ready")
        self.assertIsNone(self.writer.audit.committed_event("m-655"))
        self.assertEqual(self.outbox("ummanu-655"), [])
        self.assertBoardUnchanged(before)

    def test_no_writer_bypasses_the_outbox_because_every_committed_record_goes_through_append(self) -> None:
        """The bypass guard: over the store's one commit entry point, not over each caller."""
        # 1. The code: a committed audit record is written in one place, `SqlTaskAudit.append`.
        source_root = Path(tasks.__file__).resolve().parent
        inserts = [
            str(path.relative_to(source_root))
            for path in sorted(source_root.rglob("*.py"))
            if "migrations" not in path.parts and "INSERT INTO requests" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(inserts, ["board/sql_audit.py"])
        audit_source = inspect.getsource(SqlTaskAudit)
        self.assertEqual(audit_source.count('status="committed"'), 1)
        self.assertIn("origin_outbox.enqueue(self, request_id, event)", inspect.getsource(SqlTaskAudit.append))

        # 2. The entry point: whatever writer commits a transition into Done or Blocked, of either
        # record shape, on a delegated card, the row is written; nothing else writes one.
        self.create_as_po("ummanu-656", origin=self.ORIGIN)
        self.create_as_po("ummanu-657")
        records = {
            "typed-656": {"record_type": "board.protocol_event", "event_id": "evt_typed_656", "ref": "ummanu-656",
                          "kind": "card.blocked", "transition": {"source": "ready", "target": "blocked"}},
            "legacy-656": {"event_id": "evt_legacy_656", "ref": "ummanu-656", "kind": "moved", "outcome": "success",
                           "payload": {"from": "blocked", "to": "done"}},
            "out-656": {"record_type": "board.protocol_event", "event_id": "evt_out_656", "ref": "ummanu-656",
                        "kind": "card.moved", "transition": {"source": "done", "target": "validate"}},
            "plain-657": {"record_type": "board.protocol_event", "event_id": "evt_plain_657", "ref": "ummanu-657",
                          "kind": "card.blocked", "transition": {"source": "ready", "target": "blocked"}},
        }
        # The normalized-board restore replays history: an old transition owes no new return.
        restored = {"record_type": "board.protocol_event", "event_id": "evt_restored_656", "ref": "ummanu-656",
                    "kind": "card.moved", "transition": {"source": "in_progress", "target": "done"}}
        with mock.patch.object(SqlTaskAudit, "_write_board_event"):
            for request_id, record in records.items():
                self.writer.audit.append(request_id, record)
            self.writer.audit.append("restored-656", restored, restoring=True)
        self.assertEqual(
            [(row[0], row[1], row[2]) for row in self.outbox()],
            [("ummanu-656", "evt_typed_656", "blocked"), ("ummanu-656", "evt_legacy_656", "done")],
        )

    def test_a_card_archived_before_any_pass_returns_its_done_once_with_no_owner_event(self) -> None:
        """BLOCKER-ARCHIVED-ORIGIN-RETURN-LOSS, over PostgreSQL."""
        from ummanu.dispatch.origin_returns import reconcile_origin_returns, return_request_id

        self.create_as_po("ummanu-658", origin=self.ORIGIN)
        with self.open_sprint():
            self.writer.move(role="po", actor="po", reference="ummanu-658", target="done", reason="shipped",
                             request_id="m-658")
            self.writer.archive(role="po", actor="po", reference="ummanu-658", reason="archived at once")
        self.assertNotIn("ummanu-658", [card["ref"] for card in self.writer.reader.list()])

        class Po:
            def __init__(self) -> None:
                self.inputs: dict[str, dict] = {}

            def submit(self, *, session_id: str, text: str, request_id: str, source: str, card: dict) -> dict:
                self.inputs.setdefault(request_id, {"session_id": session_id, "text": text, "card": card})
                return {"session_id": session_id, "queued": True}

        po = Po()
        runtime = mock.Mock(owner="d", reader=self.writer.reader, writer=self.writer, audit=self.writer.audit, po=po)

        [outcome] = reconcile_origin_returns(runtime)

        event_id = self.event_id_of("m-658")
        self.assertEqual((outcome["action"], outcome["event_id"]), ("origin-returned", event_id))
        self.assertEqual(list(po.inputs), [return_request_id("ummanu-658", event_id)])
        self.assertEqual(po.inputs[return_request_id("ummanu-658", event_id)]["session_id"], "po-s-1")
        self.assertIn("settled Done", po.inputs[return_request_id("ummanu-658", event_id)]["text"])
        self.assertEqual([tuple(row) for row in self.client._query("SELECT kind FROM owner_events")], [])
        self.assertEqual(self.outbox("ummanu-658"), [("ummanu-658", event_id, "done", "delivered", "po-s-1")])
        # A delivered row is never selected again.
        self.assertEqual(reconcile_origin_returns(runtime), [])
        self.assertEqual(len(po.inputs), 1)

    def test_an_origin_is_the_pos_alone_and_nothing_after_create_rewrites_it(self) -> None:
        before = self.board_snapshot()
        with self.open_sprint() as sprint, self.assertRaisesRegex(TaskError, "only the PO records") as raised:
            self.writer.create(
                role="observer", actor="observer", project="ummanu", task_type="research", title="T",
                sprint=sprint, origin=self.ORIGIN,
            )
        self.assertEqual(raised.exception.code, "validation")
        self.assertBoardUnchanged(before)

        self.create_as_po("ummanu-633", origin=self.ORIGIN)
        stored = self.card_extension("ummanu-633", "po_origin")
        with self.open_sprint():
            self.writer.edit(role="po", actor="po", reference="ummanu-633", title="Renamed", description="New body")
        self.writer.record_po_return(
            role="dispatcher", actor="d", reference="ummanu-633", state='{"executor":"po-s-9"}'
        )
        with self.open_sprint():
            self.writer.move(role="po", actor="po", reference="ummanu-633", target="blocked", reason="parked")

        self.assertEqual(self.card_extension("ummanu-633", "po_origin"), stored)
        self.assertEqual(self.card("ummanu-633")["origin"]["po_session"], "po-s-1")
        self.assertEqual(self.card("ummanu-633")["origin"]["executor"], "po-s-9")
        with self.assertRaises(TaskError):
            self.writer.record_po_return(role="po", actor="po", reference="ummanu-633", state="{}")
        with self.assertRaisesRegex(TaskError, "names no PO origin"):
            self.writer.record_po_return(role="dispatcher", actor="d", reference="ummanu-468", state="{}")

    def test_an_out_of_sprint_decision_or_operation_card_needs_a_po_turn(self) -> None:
        before = self.board_snapshot()
        for reference, kind, production in (("ummanu-634", "decision", ""), ("ummanu-635", "operation", "none")):
            with self.subTest(kind=kind), self.assertRaisesRegex(TaskError, "needs --sprint") as raised:
                self.create_as_po(reference, kind, touches_production=production)
            self.assertEqual(raised.exception.code, "validation")
        self.assertBoardUnchanged(before)

        self.create_as_po("ummanu-634", "decision", origin=self.ORIGIN)
        self.create_as_po("ummanu-635", "operation", origin=self.ORIGIN, touches_production="none")
        for reference, kind in (("ummanu-634", "decision"), ("ummanu-635", "operation")):
            card = self.card(reference)
            self.assertEqual((card["type"], card["state"], card["review"]), (kind, "ready", "skipped"))
            self.assertFalse(card["sprint"])
            self.assertEqual(card["origin"]["po_session"], "po-s-1")

    def test_complete_and_handover_record_the_po_session_whose_turn_ran_them(self) -> None:
        """The proof a delegated card's return reads (secretary-1792); it permits nothing."""
        reference = self.in_progress_decision("ummanu-638")
        self.hand_over_in(reference, "handover-638", "po-s-1")
        [handover] = [event for event in self.writer.audit.events(reference) if event.get("request_id") == "handover-638"]
        self.assertEqual(handover["payload"]["po_session"], "po-s-1")

        self.writer.complete(
            role="po", actor="po", reference=reference, kind="decision", body=self.DECISION_BODY,
            request_id="complete-638", po_session="po-s-1",
        )
        done = self.writer.audit.committed_event("complete-638")
        self.assertEqual((done["transition"]["target"], done["data"]["po_session"]), ("done", "po-s-1"))
        # A repeat from another session (or none) is the recorded completion, unchanged.
        after = self.board_snapshot()
        again = self.writer.complete(
            role="po", actor="po", reference=reference, kind="decision", body=self.DECISION_BODY,
            request_id="complete-638", po_session="po-s-2",
        )
        self.assertTrue(again["replayed"])
        self.assertBoardUnchanged(after)
        self.assertEqual(self.writer.audit.committed_event("complete-638")["data"]["po_session"], "po-s-1")

        # Outside a PO turn nothing is recorded, and nothing is refused either.
        other = self.in_progress_decision("ummanu-639")
        self.writer.complete(
            role="po", actor="po", reference=other, kind="decision", body=self.DECISION_BODY,
            request_id="complete-639",
        )
        self.assertNotIn("po_session", self.writer.audit.committed_event("complete-639")["data"])

    def hand_over_in(self, reference: str, request_id: str, po_session: str) -> dict:
        return self.writer.handover(
            role="po", actor="po", reference=reference, to="owner", reason=self.HANDOVER_REASON,
            request_id=request_id, po_session=po_session,
        )

    def test_a_wait_cut_in_a_po_turn_returns_to_that_session_when_it_names_no_address(self) -> None:
        wait = {"until": "2099-01-01T00:00:00Z", "deadline": "2099-01-02T00:00:00Z"}
        with mock.patch.object(TaskWriter, "_po_session_state", side_effect=AssertionError("the turn's session")):
            self.create_as_po("ummanu-636", "wait", origin=self.ORIGIN, wait=wait)
        card = self.card("ummanu-636")
        self.assertEqual(card["wait"]["return_to"], ["po-session:po-s-1"])
        self.assertEqual(card["origin"]["po_session"], "po-s-1")
        # The flags as given are the identity: no --wait-return, so none is recorded as given.
        self.assertNotIn("returns", self.writer.audit.events("ummanu-636")[0]["payload"]["wait_request"])

        before = self.board_snapshot()
        with self.assertRaisesRegex(TaskError, "at least one --wait-return"):
            self.create_as_po("ummanu-637", "wait", wait=wait)
        self.assertBoardUnchanged(before)


class LegacyTaskCodecTests(unittest.TestCase):
    def test_legacy_task_codec_preserves_released_normalization(self) -> None:
        from ummanu.board import legacy_codec

        self.assertEqual(legacy_codec.text(None), "")
        self.assertEqual(legacy_codec.text(17), "17")
        self.assertEqual(legacy_codec.positive_int("3"), 3)
        self.assertIsNone(legacy_codec.positive_int("0"))
        self.assertEqual(legacy_codec.nonnegative_int("-3"), 0)
        self.assertEqual(legacy_codec.split_heads("a,,b"), ["a", "b"])
        self.assertEqual(legacy_codec.enum_or_default("x", {"x"}, "d"), "x")
        self.assertEqual(legacy_codec.enum_or_default("y", {"x"}, "d"), "d")
        self.assertIsNone(legacy_codec.enum_or_none("y", {"x"}))
