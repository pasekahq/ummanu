"""Request-id ownership of task writes and typed marker recovery."""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import io
import json
import tempfile
from pathlib import Path
from unittest import mock

from tests.fakes.tasks import open_sprint, writer_seed
from tests.retired_board import RETIRED_STORE
from tests.sql_backend_fixtures import CardStoreCase
from ummanu.board.models import Event
from ummanu.board.sql_host import SqlBoardHost
from ummanu.cli import main
from ummanu.routing_journal import head_run_from_profile, routing_payload
from ummanu.tasks import TaskError, TaskWriter


class RequestIdOwnershipFixture(CardStoreCase):
    """A request id owns the operation it committed (secretary-1060).

    A retained worker reused the previous round's report id while submitting the next
    round's body. The committed event was replayed, no comment was appended, and the
    caller was told the report succeeded, so the dispatcher waited for a marker that
    could never arrive. The id has to be refused, not replayed.
    """

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.client = self.card_store(writer_seed(), instance_dir=self.tmpdir.name)
        # Outside git, so the done report's durability gate is not what these tests measure.
        workspace = Path(self.tmpdir.name) / "workspace"
        workspace.mkdir()
        self.writer = TaskWriter(  # type: ignore[arg-type]
            self.client,
            data_dir=self.tmpdir.name,
            workspace=str(workspace),
        )

    def _events(self, request_id: str = "") -> list[dict]:
        recorded = self.writer.audit.events()
        if not request_id:
            return recorded
        return [event for event in recorded if event["request_id"] == request_id]

    def _comments(self, task_id: int = 12) -> list[str]:
        return [str(comment["comment"]) for comment in self.client.comments(task_id)]

    def _report(self, **overrides: object) -> dict:
        call = {
            "role": "worker",
            "actor": "w",
            "reference": "ummanu-468",
            "kind": "done",
            "body": "first round",
            "request_id": "round-1",
        }
        call.update(overrides)
        return self.writer.report(**call)  # type: ignore[arg-type]


class RequestIdOwnershipTests(RequestIdOwnershipFixture):
    def test_a_reused_report_id_with_another_body_is_refused(self) -> None:
        """The live shape of issue:df7d0778b26357e60046."""
        first = self._report()
        self.client.calls.clear()

        with self.assertRaisesRegex(TaskError, "belongs to another operation") as raised:
            self._report(body="third round, a different report entirely")

        self.assertEqual(raised.exception.code, "validation")
        self.assertEqual(raised.exception.exit_code, 2)
        self.assertEqual(self.client.calls, [])
        self.assertEqual(len(self._events("round-1")), 1)
        self.assertEqual(self._events("round-1")[0]["event_id"], first["event_id"])
        self.assertEqual(len(self._comments()), 1)

    def test_the_same_report_under_the_same_id_stays_idempotent(self) -> None:
        first = self._report()
        second = self._report()

        self.assertEqual(first["event_id"], second["event_id"])
        self.assertEqual(second["action"], "reported")
        self.assertEqual(len(self._events("round-1")), 1)
        self.assertEqual(len(self._comments()), 1)

    def test_structured_output_tells_a_replay_from_an_accepted_write(self) -> None:
        self.assertIs(self._report()["replayed"], False)
        self.assertIs(self._report()["replayed"], True)

    def test_a_reused_report_id_with_another_kind_is_refused(self) -> None:
        self._report()

        with self.assertRaisesRegex(TaskError, "belongs to another operation"):
            self._report(kind="blocked", classification="external_fact")

        self.assertEqual(len(self._events("round-1")), 1)
        self.assertEqual(self._events("round-1")[0]["data"]["marker"], "report:done")
        self.assertEqual(len(self._comments()), 1)

    def test_a_reused_report_id_with_another_classification_is_refused(self) -> None:
        self._report(kind="blocked", body="stuck", classification="external_fact")

        with self.assertRaisesRegex(TaskError, "belongs to another operation"):
            self._report(kind="blocked", body="stuck", classification="wrong_task_definition")

        self.assertEqual(self._events("round-1")[0]["data"]["classification"], "external_fact")
        self.assertEqual(len(self._comments()), 1)

    def test_a_reused_report_id_on_another_card_is_refused(self) -> None:
        self._report()

        with self.assertRaisesRegex(TaskError, "belongs to another operation"):
            self._report(reference="old-1")

        self.assertEqual(len(self._events("round-1")), 1)
        self.assertEqual(self._events("round-1")[0]["ref"], "ummanu-468")
        self.assertEqual(self._comments(13), [])

    def test_a_reused_id_from_another_write_is_refused(self) -> None:
        """The claim is over the operation, not only over the report vocabulary."""
        self.writer.comment(
            role="worker",
            actor="w",
            reference="ummanu-468",
            body="a note",
            request_id="round-1",
        )

        with self.assertRaisesRegex(TaskError, "belongs to another operation"):
            self._report()

        self.assertEqual(self._events("round-1")[0]["kind"], "commented")
        self.assertEqual(len(self._comments()), 1)

    def _stage_pending_report(self, body: str) -> dict:
        """A report staged by a crashed attempt: written, never appended."""
        event = {
            "event_id": "evt_staged",
            "schema_version": 1,
            "occurred_at": "2026-08-03T00:00:00Z",
            "actor": {"role": "worker", "id": "w"},
            "kind": "reported",
            "outcome": "success",
            "task_id": f"task_{RETIRED_STORE}_12",
            "ref": "ummanu-468",
            "backend": {"kind": RETIRED_STORE, "task_id": 12, "revision": "pending"},
            "request_id": "round-1",
            "payload": {"marker": "report:done", "body_sha256": hashlib.sha256(body.encode()).hexdigest()},
        }
        self.writer.audit.stage("round-1", event)
        return event

    def test_a_pending_report_is_owned_by_its_id_too(self) -> None:
        self._stage_pending_report("first round")

        with self.assertRaisesRegex(TaskError, "belongs to another operation") as raised:
            self._report(body="third round, a different report entirely")

        self.assertEqual(raised.exception.code, "validation")
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self._events(), [])
        self.assertEqual(self.writer.audit.status(), {"ok": False, "pending": 1})
        self.assertEqual(self._comments(), [])

    def test_a_generic_pending_report_cannot_be_replaced_by_a_typed_owner(self) -> None:
        staged = self._stage_pending_report("first round")

        with self.assertRaisesRegex(TaskError, "belongs to another operation"):
            self._report()

        self.assertEqual(self.writer.audit.pending_event("round-1"), staged)
        self.assertEqual(self.writer.audit.status(), {"ok": False, "pending": 1})
        self.assertEqual(self._comments(), [])

    def test_a_reused_verdict_id_with_another_verdict_is_refused(self) -> None:
        self.writer.verdict(
            role="reviewer",
            actor="r",
            reference="ummanu-468",
            kind="green",
            body="ok",
            request_id="round-1",
        )

        with self.assertRaisesRegex(TaskError, "belongs to another operation"):
            self.writer.verdict(
                role="reviewer",
                actor="r",
                reference="ummanu-468",
                kind="red",
                body="the gate is red\nOpen blockers: BLOCKER-fixture",
                request_id="round-1",
            )

        self.assertEqual(self._events("round-1")[0]["data"]["marker"], "review:green")
        self.assertEqual(len(self._comments()), 1)

    def test_the_cli_refuses_a_reused_report_id_with_exit_code_two(self) -> None:
        data_dir = str(Path(self.tmpdir.name) / "cli")
        body = Path(self.tmpdir.name) / "report.md"
        body.write_text("first round\n", encoding="utf-8")
        argv = [
            "task",
            "report",
            "--role",
            "worker",
            "--ref",
            "ummanu-468",
            "--kind",
            "done",
            "--instance",
            self.tmpdir.name,
            "--data-dir",
            data_dir,
            "--body-file",
            str(body),
            "--request-id",
            "cli-round-1",
        ]
        output, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch("ummanu.task_commands.card_client", return_value=self.client),
            mock.patch("ummanu.tasks.workspace_dirt", return_value=[]),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(main(argv), 0)
            body.write_text("third round, a different report entirely\n", encoding="utf-8")
            code = main(argv)

        self.assertEqual(code, 2)
        self.assertIs(json.loads(output.getvalue().splitlines()[0])["replayed"], False)
        self.assertEqual(json.loads(errors.getvalue())["error"]["code"], "validation")
        self.assertEqual(len(self._comments()), 1)


class TypedMarkerRecoveryTests(RequestIdOwnershipFixture):
    """The three migrated marker families share one staged typed transaction."""

    def setUp(self) -> None:
        super().setUp()
        self.writer._guard_sprint_write = lambda **_kwargs: {}  # type: ignore[method-assign]
        self.writer._sprint_holds_project = lambda _project: True  # type: ignore[method-assign]

    def _write(self, family: str, request_id: str, body: str = "complete typed reason") -> dict:
        if family == "report":
            return self.writer.report(
                role="worker",
                actor="worker",
                reference="ummanu-468",
                kind="done",
                body=body,
                request_id=request_id,
            )
        if family == "verdict":
            return self.writer.verdict(
                role="reviewer",
                actor="reviewer",
                reference="ummanu-468",
                kind="green",
                body=body,
                request_id=request_id,
            )
        self.client.move(12, "assessment")
        return self.writer.decide(
            role="observer",
            actor="observer",
            reference="ummanu-468",
            kind="accept",
            body=body,
            request_id=request_id,
        )

    def test_each_marker_is_rendered_from_a_complete_typed_event(self) -> None:
        expected = {
            "report": ("card.reported", "report:done"),
            "verdict": ("card.verdict", "review:green"),
            "decision": ("card.decided", "decision:accept"),
        }
        for family, (kind, marker) in expected.items():
            with self.subTest(family=family):
                request_id = f"typed-{family}"
                result = self._write(family, request_id)
                event = self.writer.audit.committed_event(request_id)
                assert event is not None
                self.assertEqual(event["record_type"], "board.protocol_event")
                self.assertEqual(event["kind"], kind)
                self.assertEqual(event["subject"], {"kind": "card", "ref": "ummanu-468"})
                self.assertEqual(event["reason"], "complete typed reason")
                self.assertEqual(event["data"]["marker"], marker)
                self.assertEqual(event["data"]["body"], "complete typed reason")
                self.assertEqual(event["data"]["marker_occurrence"], 1)
                self.assertEqual(
                    self.client.comments(12)[-1]["comment"],
                    SqlBoardHost.render_marker(Event.from_record(event)),
                )
                self.assertEqual(result["event_id"], event["event_id"])

    def test_backend_refusal_discards_each_typed_owner(self) -> None:
        served = self.client.call

        def refuse_comments(method: str, **params: object) -> object:
            if method == "createComment":
                raise TaskError("backend_error", "the board refused the comment write", 1)
            return served(method, **params)

        for family in ("report", "verdict", "decision"):
            with self.subTest(family=family), mock.patch.object(self.client, "call", side_effect=refuse_comments):
                request_id = f"refused-{family}"
                with self.assertRaises(TaskError):
                    self._write(family, request_id)
                self.assertIsNone(self.writer.audit.event(request_id))

    def test_generic_pending_owner_cannot_be_replaced_by_any_typed_marker(self) -> None:
        for family in ("report", "verdict", "decision"):
            with self.subTest(family=family):
                request_id = f"generic-{family}"
                generic = {
                    "event_id": request_id,
                    "request_id": request_id,
                    "kind": "commented",
                    "payload": {},
                }
                self.writer.audit.stage(request_id, generic)
                with self.assertRaisesRegex(TaskError, "belongs to another operation"):
                    self._write(family, request_id)
                self.assertEqual(self.writer.audit.pending_event(request_id), generic)

    def test_every_write_has_to_declare_what_its_id_claims(self) -> None:
        """A new caller cannot inherit the blind replay by forgetting one keyword."""
        identity = inspect.signature(TaskWriter._write).parameters["identity"]
        self.assertIs(identity.default, inspect.Parameter.empty)

    def _routing_payload(self, attempt: int, head: str = "codex-terra") -> dict:
        return routing_payload(
            attempt=attempt,
            attempt_id="att-1",
            phase="worker",
            heads=[
                head_run_from_profile(
                    role="worker",
                    head=head,
                    head_source="role_default",
                    profile={"adapter": "codex", "model": "gpt-5.6-terra", "effort": "extra"},
                    resources={},
                )
            ],
        )

    def _routing(self, attempt: int, **overrides: object) -> dict:
        call = {
            "role": "dispatcher",
            "actor": "pilot",
            "reference": "ummanu-468",
            "payload": self._routing_payload(attempt),
            "request_id": "round-1",
        }
        call.update(overrides)
        return self.writer.routing(**call)  # type: ignore[arg-type]

    def test_a_reused_routing_id_with_another_record_is_refused(self) -> None:
        """A journal-only write is caller-supplied end to end, so it owns its id too."""
        first = self._routing(1)

        with self.assertRaisesRegex(TaskError, "belongs to another operation") as raised:
            self._routing(2)

        self.assertEqual(raised.exception.exit_code, 2)
        recorded = self._events("round-1")
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["event_id"], first["event_id"])
        self.assertEqual(recorded[0]["payload"]["attempt"], 1)

    def test_a_staged_routing_record_is_owned_by_its_id_too(self) -> None:
        staged = {
            "event_id": "evt_staged_routing",
            "schema_version": 1,
            "occurred_at": "2026-08-03T00:00:00Z",
            "actor": {"role": "dispatcher", "id": "pilot"},
            "kind": "routing",
            "outcome": "success",
            "task_id": f"task_{RETIRED_STORE}_12",
            "ref": "ummanu-468",
            "backend": {"kind": RETIRED_STORE, "task_id": 12, "revision": "pending"},
            "request_id": "round-1",
            "payload": self._routing_payload(1),
        }
        self.writer.audit.stage("round-1", staged)

        with self.assertRaisesRegex(TaskError, "belongs to another operation"):
            self._routing(2)

        self.assertEqual(self._events(), [])
        self.assertEqual(self.writer.audit.status(), {"ok": False, "pending": 1})

        # The record its own id claims still commits.
        self.assertEqual(self._routing(1)["event_id"], "evt_staged_routing")
        self.assertEqual(self._events("round-1")[0]["payload"]["attempt"], 1)

    def test_a_reused_edit_id_with_another_spec_is_refused(self) -> None:
        self.writer.edit(
            role="po",
            actor="operator",
            reference="ummanu-468",
            description="first spec",
            request_id="round-1",
        )

        with self.assertRaisesRegex(TaskError, "belongs to another operation"):
            self.writer.edit(
                role="po",
                actor="operator",
                reference="ummanu-468",
                description="second spec",
                request_id="round-1",
            )

        self.assertEqual(len(self._events("round-1")), 1)
        self.assertEqual(self.client.row(12)["description"], "first spec")

    def test_an_edit_retried_after_it_landed_stays_idempotent(self) -> None:
        """The `_was` digests are of text the edit replaced, so a retry must not compare them."""
        first = self.writer.edit(
            role="po",
            actor="operator",
            reference="ummanu-468",
            description="one spec",
            head="codex-terra",
            request_id="round-1",
        )
        second = self.writer.edit(
            role="po",
            actor="operator",
            reference="ummanu-468",
            description="one spec",
            head="codex-terra",
            request_id="round-1",
        )

        self.assertEqual(first["event_id"], second["event_id"])
        self.assertIs(second["replayed"], True)
        self.assertEqual(len([call for call in self.client.calls if call[0] == "updateTask"]), 1)

    def test_a_reused_claim_id_with_another_worker_is_refused(self) -> None:
        self.client.save_metadata(12, claim="")
        self.writer.claim(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            worker="worker-a",
            request_id="round-1",
        )

        with self.assertRaisesRegex(TaskError, "belongs to another operation"):
            self.writer.claim(
                role="dispatcher",
                actor="d",
                reference="ummanu-468",
                worker="worker-b",
                request_id="round-1",
            )

        self.assertEqual(self._events("round-1")[0]["reason"], "claimed by worker-a")
        self.assertEqual(self.client.metadata(12)["claim"], "worker-a")

    def test_a_reused_move_id_with_another_destination_is_refused(self) -> None:
        self.client.move(12, "in_progress")
        self.writer.move(
            role="dispatcher",
            actor="d",
            reference="ummanu-468",
            target="ready",
            reason="requeue",
            request_id="round-1",
        )

        with self.assertRaisesRegex(TaskError, "belongs to another operation"):
            self.writer.move(
                role="dispatcher",
                actor="d",
                reference="ummanu-468",
                target="blocked",
                reason="requeue",
                request_id="round-1",
            )
        with self.assertRaisesRegex(TaskError, "belongs to another operation"):
            self.writer.move(
                role="dispatcher",
                actor="d",
                reference="ummanu-468",
                target="ready",
                reason="a different reason entirely",
                request_id="round-1",
            )

        self.assertEqual(len(self._events("round-1")), 1)
        self.assertEqual(self._events("round-1")[0]["transition"]["target"], "ready")

    def test_a_move_retried_after_it_landed_stays_idempotent(self) -> None:
        """`from` is the column the move left, so a retry must not compare it."""
        self.client.move(12, "in_progress")
        call = {
            "role": "dispatcher",
            "actor": "d",
            "reference": "ummanu-468",
            "target": "ready",
            "reason": "requeue",
            "request_id": "round-1",
        }
        first = self.writer.move(**call)  # type: ignore[arg-type]
        second = self.writer.move(**call)  # type: ignore[arg-type]

        self.assertEqual(first["event_id"], second["event_id"])
        self.assertIs(second["replayed"], True)
        self.assertEqual(self._events("round-1")[0]["transition"]["source"], "in_progress")

    def test_a_reused_restore_id_with_another_placement_is_refused(self) -> None:
        self.writer.restore_card(
            reference="ummanu-468",
            metadata={"project": "ummanu"},
            target="ready",
            request_id="round-1",
        )

        with self.assertRaisesRegex(TaskError, "belongs to another operation"):
            self.writer.restore_card(
                reference="ummanu-468",
                metadata={"project": "ummanu"},
                target="blocked",
                request_id="round-1",
            )

        self.assertEqual(len(self._events("round-1")), 1)
        self.assertEqual(self._events("round-1")[0]["payload"]["target"], "ready")

    def test_a_reused_restore_comment_id_with_another_body_is_refused(self) -> None:
        self.writer.restore_comment(
            reference="ummanu-468",
            body="the original comment",
            occurrence=0,
            request_id="round-1",
        )

        with self.assertRaisesRegex(TaskError, "belongs to another operation"):
            self.writer.restore_comment(
                reference="ummanu-468",
                body="another comment entirely",
                occurrence=0,
                request_id="round-1",
            )

        self.assertEqual(len(self._events("round-1")), 1)
        self.assertEqual(self._comments(), ["the original comment"])

    def _create(self, **overrides: object) -> dict:
        call = {
            "role": "observer",
            "actor": "observer",
            "project": "ummanu",
            "task_type": "code",
            "title": "First card",
            "target": "ready",
            "request_id": "create-1",
        }
        call.update(overrides)
        self.client.ensure_sprint("sprint:test")
        with open_sprint() as sprint:
            return self.writer.create(sprint=sprint, **call)  # type: ignore[arg-type]

    def test_a_reused_create_id_with_another_card_is_refused(self) -> None:
        created = self._create()
        cards = self.client.card_count()

        with self.assertRaisesRegex(TaskError, "belongs to another operation") as raised:
            self._create(title="A different card entirely")

        self.assertEqual(raised.exception.exit_code, 2)
        self.assertEqual(self.client.card_count(), cards)
        self.assertEqual(len(self._events("create-1")), 1)
        self.assertEqual(self._events("create-1")[0]["event_id"], created["event_id"])

    def test_the_same_create_under_the_same_id_stays_idempotent(self) -> None:
        first = self._create()
        cards = self.client.card_count()

        second = self._create()

        self.assertEqual(first["event_id"], second["event_id"])
        self.assertEqual(first["task"]["ref"], second["task"]["ref"])
        self.assertIs(first["replayed"], False)
        self.assertIs(second["replayed"], True)
        self.assertEqual(self.client.card_count(), cards)
        self.assertEqual(len(self._events("create-1")), 1)
