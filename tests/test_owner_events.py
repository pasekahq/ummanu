"""Owner events and the bell (secretary-1770), unit-level.

The entity's rules on the in-memory store of `tests.owner_event_fakes` (the same CHECK vocabularies as
`owner_events`), every producer writing exactly one event and nothing on a repeat, a writer that fails
never failing its producer, the stay-unread rule by click, by "mark all read" and by the card's
completion, the web's bell, list, pin, filter and the two writes, and the two carried fixes. The
PostgreSQL half (migration 0018 on a pre-0018 store, dedup and mark-read on a real store) is in
`tests/test_board_store_schema.py`, integration-board.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import importlib
import io
import json
import os
import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from tests.owner_checkpoint_fixtures import bell_rows
from tests.owner_event_fakes import CheckViolation, FakeOwnerEvents
from tests.po_card_fakes import DECISION_BODY, REF
from tests.po_handover_fakes import REASON, MemoryAudit, OneCardClient, decision_card
from tests.web_fakes import Recording
from ummanu.board import owner_events, schema, schema_gate
from ummanu.board.owner_checkpoint import (
    LEGACY_OWNER_COVERAGE,
    OwnerCheckpointError,
    require_owner_parity,
    scan_owner_secrets,
    validate_owner_records,
)
from ummanu.board.owner_events import (
    CLASSES,
    KIND_CLASS,
    KINDS,
    NEEDS_OWNER,
    NOTICE,
    STALL,
    OwnerEventsUnavailable,
    ReadRefused,
    class_of,
    needs_human_section,
    record,
    settle,
)
from ummanu.board.owner_handover import (
    OWNER_ANSWER,
    OWNER_ANSWER_RECORDED,
    attention_record,
    mark_values,
    owner_answer_event_ids,
    waiting_owner,
)
from ummanu.cli import main
from ummanu.dispatch.po_cards import advance_po_card
from ummanu.dispatch.state import attempt_request_id
from ummanu.sprints import BUDGET_EVENT_TYPES
from ummanu.tasks import TaskError, TaskReader, TaskWriter
from ummanu.web import page_assets, pages
from ummanu.web.app import WebApp
from ummanu.webproto.errors import OwnerConflict, OwnerEventMissing, RuntimeUnavailable
from ummanu.webproto.owner_events import OwnerEventLayer
from ummanu.webproto.reads import _card_value

SPRINT = "sprint:1"


def fake_for(card: dict[str, Any] | None = None) -> FakeOwnerEvents:
    """A store whose subject lookup answers `card` for its own ref and nothing else."""
    return FakeOwnerEvents(lambda ref: card if card is not None and card.get("ref") == ref else None)


# --- the entity ------------------------------------------------------------------------------


class EntityTests(unittest.TestCase):
    def test_the_class_is_derived_from_the_kind(self) -> None:
        self.assertEqual(set(CLASSES), {NEEDS_OWNER, NOTICE, STALL})
        self.assertEqual({kind for kind in KINDS if class_of(kind) == STALL}, {"sprint_stalled"})
        self.assertEqual(
            {kind for kind in KINDS if class_of(kind) == NEEDS_OWNER},
            # `e2e_budget_spent` since 0023 (secretary-1796): a card whose e2e cap only the owner can raise;
            # `e2e_after_merge` since 0024 (secretary-1807): an after-merge e2e run that needs the owner.
            {"card_handed_to_owner", "steward_needs_human", "po_card_escalated", "po_session_moved_account"},
        )
        for kind in ("sprint_closed", "sprint_stopped", "budget_signal", "observer_dead", "head_dead",
                     "po_turn_failed", "provider_red", "delegated_card_settled", "po_session_moved",
                     "po_question_waiting"):
            self.assertEqual(class_of(kind), NOTICE, kind)
        with self.assertRaises(ValueError):
            class_of("card_moved")

    def test_the_schema_and_the_revision_spell_the_same_vocabularies(self) -> None:
        """The CHECKs of `board/schema.py`, 0018 and 0024 are the lists this module derives classes from."""
        table = schema.metadata.tables["owner_events"]
        import sqlalchemy as sa

        checks = {
            constraint.name: str(constraint.sqltext)
            for constraint in table.constraints
            if isinstance(constraint, sa.CheckConstraint)
        }
        # A kind may carry a digit (`e2e_budget_spent`, secretary-1796).
        spelled = set(re.findall(r"'([a-z0-9_]+)'", checks["owner_event_kind_in_vocabulary"]))
        self.assertEqual(spelled, set(KINDS))
        self.assertEqual(set(re.findall(r"'([a-z_]+)'", checks["owner_event_class_in_vocabulary"])), set(CLASSES))
        needs = re.search(r"kind IN \(([^)]*)\)", checks["owner_event_class_follows_kind"]).group(1)
        self.assertEqual(set(re.findall(r"'([a-z0-9_]+)'", needs)), set(owner_events.NEEDS_OWNER_KINDS))
        revision = importlib.import_module("ummanu.board.migrations.versions.0018_owner_events")
        source = Path(revision.__file__).read_text(encoding="utf-8")
        # 0021 restated the kind vocabulary with `delegated_card_settled` (secretary-1792); 0023 restates
        # it and the class rule with `e2e_budget_spent`, a `needs_owner` kind (secretary-1796); 0024 restates
        # both again with `e2e_after_merge`, a `needs_owner` kind (secretary-1807). The class vocabulary is
        # still the one 0018 created.
        versions = "ummanu.board.migrations.versions."
        classed = importlib.import_module(versions + "0040_sprint_stalled")
        restated = importlib.import_module(versions + "0042_po_question_waiting")
        last_spelled_in = {
            "owner_event_kind_in_vocabulary": restated,
            "owner_event_class_follows_kind": classed,
            "owner_event_class_in_vocabulary": classed,
        }
        for name, text in checks.items():
            module = last_spelled_in.get(name)
            spelled_in = Path(module.__file__).read_text(encoding="utf-8") if module else source
            self.assertIn(
                text.replace("\n", ""),
                spelled_in.replace('"\n            "', "").replace('"\n        "', ""),
                name,
            )
        self.assertEqual(revision.down_revision, "0017_po_card_kinds")
        self.assertEqual(classed.down_revision, "0039_sprint_current_task_set")
        self.assertEqual(restated.down_revision, "0041_issue_github_link")

    def test_the_fake_store_refuses_what_the_checks_refuse(self) -> None:
        store = FakeOwnerEvents()
        for kind, event_class in (
            ("card_moved", NOTICE),
            ("sprint_closed", "urgent"),
            ("sprint_closed", NEEDS_OWNER),
            ("card_handed_to_owner", NOTICE),
            ("sprint_stalled", NOTICE),
            ("sprint_closed", STALL),
        ):
            with self.subTest(kind=kind, event_class=event_class), self.assertRaises(CheckViolation):
                store.insert_row(kind, event_class, None, "x", f"{kind}:{event_class}")
        self.assertEqual(store.rows, {})
        for kind, event_class in KIND_CLASS.items():
            self.assertTrue(store.insert_row(kind, event_class, None, "x", kind))
        self.assertEqual(sorted(store.kinds()), sorted(KINDS))

    def test_the_writer_is_idempotent_on_its_dedup_key(self) -> None:
        store = FakeOwnerEvents()
        self.assertTrue(record("sprint_closed", SPRINT, "closed", "sprint_closed:sprint:1:e1", to=store))
        self.assertFalse(record("sprint_closed", SPRINT, "closed again", "sprint_closed:sprint:1:e1", to=store))
        [event] = store.rows.values()
        self.assertEqual((event.kind, event.event_class, event.text, event.read_at), ("sprint_closed", NOTICE, "closed", None))

    def test_a_writer_that_fails_never_fails_its_caller(self) -> None:
        missing = FakeOwnerEvents()
        missing.missing_table = True
        broken = FakeOwnerEvents()
        broken.failing = RuntimeError("connection reset")
        with self.assertLogs("ummanu.board.owner_events", level="WARNING") as logged:
            self.assertFalse(record("sprint_closed", SPRINT, "x", "k1", to=missing))
            self.assertFalse(record("sprint_closed", SPRINT, "x", "k2", to=broken))
            self.assertFalse(record("not_a_kind", SPRINT, "x", "k3", to=FakeOwnerEvents()))
            self.assertFalse(record("sprint_closed", SPRINT, "x", "", to=FakeOwnerEvents()))
            self.assertEqual(settle(REF, to=missing), 0)
        self.assertTrue(any("migration 0018" in line for line in logged.output), logged.output)
        # Nowhere to write: nothing configured, nothing raised.
        self.assertFalse(record("sprint_closed", SPRINT, "x", "k4", to=None))
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(record("sprint_closed", SPRINT, "x", "k5", to=Path(tmp)))
            self.assertFalse(record("sprint_closed", SPRINT, "x", "k6", to=SimpleNamespace(call=None)))

    def test_the_writer_refuses_a_read_only_kind_and_the_store_still_lists_its_rows(self) -> None:
        store = FakeOwnerEvents()
        self.assertTrue(store.insert("head_dead", REF, "a historical row", "old"))
        with self.assertLogs("ummanu.board.owner_events", level="WARNING"):
            for kind in owner_events.READ_ONLY_KINDS:
                with self.subTest(kind=kind):
                    self.assertFalse(record(kind, REF, "x", f"new-{kind}", to=store))
        self.assertEqual([(event.kind, event.dedup_key) for event in store.events()], [("head_dead", "old")])

    def test_a_postgres_store_without_the_table_is_unavailable_not_an_error_of_the_caller(self) -> None:
        import psycopg

        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def execute(self, sql, *_args, **_kwargs):
                # A store one revision before owner events: the schema gate reads it, and nothing
                # may reach the table it does not have.
                if sql == schema_gate.VERSION_QUERY:
                    return SimpleNamespace(fetchall=lambda: [("0017_po_card_kinds",)])
                raise psycopg.errors.UndefinedTable('relation "owner_events" does not exist')

        store = owner_events.OwnerEventStore(SimpleNamespace(conninfo=lambda: "dbname=x"))
        with mock.patch("psycopg.connect", return_value=Connection()):
            with self.assertRaisesRegex(OwnerEventsUnavailable, r"owes \d+ migration.*0018_owner_events") as raised:
                store.unread_count()
            self.assertEqual(raised.exception.code, "schema_owed")
            self.assertEqual(raised.exception.pending[0], "0018_owner_events")
            with self.assertLogs("ummanu.board.owner_events", level="WARNING"):
                self.assertFalse(record("sprint_closed", SPRINT, "x", "k", to=store))

    def test_a_long_text_is_cut_not_refused(self) -> None:
        store = FakeOwnerEvents()
        record("sprint_closed", SPRINT, "x" * 5000, "k", to=store)
        [event] = store.rows.values()
        self.assertEqual(len(event.text), owner_events.TEXT_LIMIT)

    def test_the_needs_a_human_section_is_read_from_the_report(self) -> None:
        report = "# Steward\n\n## Actions\nnone\n\n## Needs a human\n- pay the relay (ummanu-12)\n\n## Next\nx"
        self.assertEqual(needs_human_section(report), "- pay the relay (ummanu-12)")
        self.assertEqual(needs_human_section("**Needs a human:**\nrotate the key"), "rotate the key")
        for empty in ("## Needs a human\nnone", "## Needs a human\n\n## Next\n", "## Needs a human\n- None.", "no section"):
            with self.subTest(empty=empty):
                self.assertIsNone(needs_human_section(empty))

    def test_the_needs_a_human_section_keeps_its_sub_headings_and_issue_numbers(self) -> None:
        for body, expected in (
            ("### Rotate the key\nthe relay key\n### Pay\nthe host\n# Next\nx", "### Rotate the key\nthe relay key\n### Pay\nthe host"),
            ("#123 needs a decision\n## Next\nx", "#123 needs a decision"),
            ("---\n### Rotate the key", "---\n### Rotate the key"),
            ("none\n### Why\nall green", None),
            ("### Decisions\nnone\n### Rotate the key", "### Decisions\nnone\n### Rotate the key"),
            ("### None", None),
            ("### Decisions\nnone", None),
            ("-", None),
        ):
            with self.subTest(body=body):
                self.assertEqual(needs_human_section("## Needs a human\n" + body), expected)
        self.assertEqual(
            needs_human_section("**Needs a human**\n### Rotate the key\n#7 waits\n## Next\nx"),
            "### Rotate the key\n#7 waits",
        )

    def test_the_needs_a_human_section_ignores_headings_inside_code_fences(self) -> None:
        fenced = "```bash\n# rotate the key\nummanu secret set relay\n```"
        tilded = "~~~sh\n# check status\nummanu status\n~~~"
        for body, expected in (
            (f"{fenced}\n## Next section\nignored", fenced),
            (f"{tilded}\n## Next section\nignored", tilded),
            (fenced, fenced),
            ("```bash\n### Not a sub-heading\necho hi\n```\n## Next\nignored", "```bash\n### Not a sub-heading\necho hi\n```"),
            ("```inline``` code\n## Next\nignored", "```inline``` code"),
        ):
            with self.subTest(body=body):
                self.assertEqual(needs_human_section("## Needs a human\n" + body), expected)


# --- the stay-unread rule and mark-read -----------------------------------------------------------


class StayUnreadStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.card = {**decision_card(), "extensions": {"extra": mark_values("2026-09-26T15:00:00Z", REASON, "po")}}
        self.store = fake_for(self.card)
        record("card_handed_to_owner", REF, "handed", "h", to=self.store)
        record("sprint_closed", SPRINT, "closed", "c", to=self.store)
        self.store.insert("budget_signal", SPRINT, "signal", "b")
        self.needs, self.closed, self.signal = sorted(self.store.rows.values(), key=lambda row: row.id)

    def test_a_click_refuses_a_needs_owner_event_whose_card_still_waits(self) -> None:
        with self.assertRaises(ReadRefused):
            self.store.mark_read(self.needs.id)
        self.assertIsNone(self.store.rows[self.needs.id].read_at)
        self.assertIsNotNone(self.store.mark_read(self.closed.id).read_at)
        self.assertEqual(self.store.unread_count(), 2)

    def test_mark_all_read_takes_notices_only(self) -> None:
        self.assertEqual(self.store.mark_all_read(), 2)
        self.assertEqual(self.store.unread_count(), 1)
        self.assertIsNone(self.store.rows[self.needs.id].read_at)

    def test_a_stall_reads_back_as_its_class_and_marks_read_like_a_notice(self) -> None:
        self.assertTrue(record("sprint_stalled", SPRINT, "sprint:1 has not moved", "stall-1", to=self.store))
        [stall] = self.store.of_kind("sprint_stalled")
        self.assertEqual((stall.event_class, stall.subject_ref, stall.unread, stall.pinned), (STALL, SPRINT, True, False))
        self.assertEqual(self.store.snapshot()["notice_count"], 3)
        self.assertEqual(self.store.mark_all_read(), 3)
        self.assertIsNotNone(self.store.rows[stall.id].read_at)
        self.assertIsNone(self.store.rows[self.needs.id].read_at)

    def test_the_mark_clearing_reads_the_cards_needs_owner_events(self) -> None:
        self.card["extensions"]["extra"] = {}
        self.assertEqual(settle(REF, to=self.store), 1)
        self.assertIsNotNone(self.store.rows[self.needs.id].read_at)
        self.assertIsNone(self.store.rows[self.closed.id].read_at, "a notice is not the card's to clear")

    def test_a_needs_owner_event_whose_card_carries_no_mark_is_read_by_a_click(self) -> None:
        record("steward_needs_human", "ummanu-77", "needs a human", "s", to=self.store)
        steward = self.store.of_kind("steward_needs_human")[0]
        self.assertIsNotNone(self.store.mark_read(steward.id).read_at)

    def test_the_list_pins_open_needs_owner_events_and_then_goes_newest_first(self) -> None:
        events = self.store.events()
        self.assertEqual([event.kind for event in events], ["card_handed_to_owner", "budget_signal", "sprint_closed"])
        self.assertTrue(events[0].pinned and events[0].held)
        self.card["extensions"]["extra"] = {}
        settle(REF, to=self.store)
        self.assertEqual([event.kind for event in self.store.events()], ["budget_signal", "sprint_closed", "card_handed_to_owner"])
        self.store.mark_read(self.signal.id)
        self.assertEqual([event.kind for event in self.store.events(unread_only=True)], ["sprint_closed"])


class StayUnreadThroughTheCardTests(unittest.TestCase):
    """The three paths of the PO's decision on the real writer: a click, mark-all, the card's completion."""

    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.card = decision_card()
        self.client = OneCardClient(self.card, tmp)
        self.events = fake_for(self.card)
        self.client.owner_events = self.events
        self.writer = TaskWriter(self.client, data_dir=tmp)  # type: ignore[arg-type]
        self.writer.audit = MemoryAudit()
        self.writer.reader = mock.Mock(show=lambda reference: copy.deepcopy(self.card))
        self.enterContext(mock.patch("ummanu.tasks._task_number", return_value=1900))
        self.enterContext(mock.patch("ummanu.board.task_protocol.recovery._task_number", return_value=1900))
        typed: dict[str, Any] = {}
        self.writer._typed_event = lambda request_id: typed.get(request_id)  # type: ignore[method-assign]

        def transition(**fields: Any) -> Any:
            with self.writer._mutation():
                fields["finish"](None)
                self.card["state"] = fields["target"].value
                typed[fields["request_id"]] = SimpleNamespace(
                    ref=fields["reference"], reason=fields["reason"], source_state="in_progress"
                )
            return SimpleNamespace(event=SimpleNamespace(event_id="evt-done"))

        self.writer._transition_card = transition  # type: ignore[method-assign]
        self.layer = OwnerEventLayer("/nonexistent", store=self.events)

    def hand_over(self, request_id: str = "handover-1") -> dict[str, Any]:
        return self.writer.handover(
            role="po", actor="po", reference=REF, to="owner", reason=REASON, request_id=request_id
        )

    def test_the_handover_writes_one_needs_owner_event_and_a_repeat_writes_none(self) -> None:
        first = self.hand_over()
        again = self.hand_over()
        self.assertTrue(again["replayed"])
        [event] = self.events.rows.values()
        self.assertEqual((event.kind, event.event_class, event.subject_ref), ("card_handed_to_owner", NEEDS_OWNER, REF))
        self.assertIn(REASON, event.text)
        self.assertEqual(event.dedup_key, f"card_handed_to_owner:{REF}:{first['event_id']}")
        self.assertEqual(self.layer.unread_count()["count"], 1)

    def test_click_and_mark_all_leave_it_unread_and_the_completion_reads_it(self) -> None:
        self.hand_over()
        [event] = self.events.rows.values()
        with self.assertRaises(OwnerConflict):
            self.layer.mark_read(event.id)
        self.assertEqual(self.layer.mark_all_read()["marked"], 0)
        self.assertEqual(self.layer.unread_count()["count"], 1)

        self.writer.complete(role="po", actor="po", reference=REF, kind="decision", body=DECISION_BODY,
                             request_id="complete-1")

        self.assertIsNone(waiting_owner(self.card))
        self.assertIsNotNone(self.events.rows[event.id].read_at)
        self.assertEqual(self.layer.unread_count()["count"], 0)

    def test_a_card_moved_on_without_a_mark_settles_nothing(self) -> None:
        record("card_handed_to_owner", REF, "an older handover's event", "old", to=self.events)
        self.writer._reset_transition_metadata(copy.deepcopy(self.card), source="in_progress", target="blocked")
        self.assertIsNone(self.events.of_kind("card_handed_to_owner")[0].read_at)

    def test_required_handover_and_completion_refuse_an_unavailable_wait_store(self) -> None:
        self.events.missing_table = True
        with self.assertRaisesRegex(TaskError, "required owner wait.*retry the same request ID"):
            self.hand_over()
        self.assertIsNone(waiting_owner(self.card))
        self.events.missing_table = False
        self.hand_over()
        self.events.missing_table = True
        with self.assertRaisesRegex(TaskError, "required owner wait.*retry the same request ID"):
            self.writer.complete(role="po", actor="po", reference=REF, kind="decision", body=DECISION_BODY,
                                 request_id="complete-1")
        self.assertEqual(self.card["state"], "in_progress")
        self.assertIsNotNone(waiting_owner(self.card))


# --- who answered -----------------------------------------------------------------------------


class AnswerAuthorshipTests(unittest.TestCase):
    """Only the owner's own comment is the owner's answer; a relayed one names its relayer and message."""

    MESSAGE = "https://chat.example/m/17?a=1&b=<2>"

    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.tmp = Path(tmp)
        self.card = decision_card()
        self.client = OneCardClient(self.card, tmp)
        self.writer = TaskWriter(self.client, data_dir=tmp)  # type: ignore[arg-type]
        self.writer.audit = MemoryAudit()
        self.writer.reader = mock.Mock(show=lambda reference: copy.deepcopy(self.card))
        self.enterContext(mock.patch("ummanu.tasks._task_number", return_value=1900))
        self.enterContext(mock.patch("ummanu.board.task_protocol.recovery._task_number", return_value=1900))
        self.writer.audit.committed["claim"] = {
            "ref": REF, "kind": "card.started", "event_id": "evt-claim", "occurred_at": "2026-09-26T14:00:00Z",
            "request_id": attempt_request_id("attempt", "claim", REF),
        }
        self.handover = self.writer.handover(
            role="po", actor="po", reference=REF, to="owner", reason=REASON, request_id="handover-1",
            po_session="po-origin",
        )
        [self.event] = self.client.owner_events.of_kind("card_handed_to_owner")

    def relay(self, **fields: Any) -> dict[str, Any]:
        call = {"role": "po", "actor": "po", "reference": REF, "handover_event": self.handover["event_id"],
                "quotation": "Yes, pay it.", "request_id": "relayed-1", **fields}
        return self.writer.record_owner_answer(**call)

    def comment(self, actor: str, request_id: str = "comment-1") -> dict[str, Any]:
        return self.writer.comment(
            role="owner", actor=actor, reference=REF, body="Yes, pay it.", request_id=request_id
        )

    def advance(self) -> tuple[str, mock.Mock]:
        """One dispatcher step over the card, and the PO service it would deliver to."""
        po = mock.Mock()
        po.request.return_value = po.refused.return_value = po.queued.return_value = None
        runtime = SimpleNamespace(
            reader=self.writer.reader, writer=self.writer, audit=self.writer.audit, po=po,
            owner="dispatcher", save_records=lambda *_: None,
        )
        return advance_po_card(runtime, copy.deepcopy(self.card), {}, {}, "attempt")["action"], po

    def delivered_text(self) -> str:
        action, po = self.advance()
        self.assertEqual(action, "po-owner-answer-submitted")
        return str(po.submit.call_args.kwargs["text"])

    def shown(self) -> dict[str, Any]:
        """The card as `task show` prints it."""
        row = {"id": 1900, "reference": REF, "title": "The decision", "column_id": 3, "is_active": 1}
        meta = {"task_type": "decision", **self.card["extensions"]["extra"]}
        return TaskReader(mock.Mock())._normalize(row, {3: "In progress"}, {}, meta, comments=[])

    def page(self) -> str:
        return pages.task(
            {"ref": REF, "card": {"source": None, "value": _card_value(self.shown())}, "project": {},
             "events": {}, "agents": {}},
            runs={},
        )

    def assert_still_waiting(self) -> None:
        self.assertIsNotNone(waiting_owner(self.card))
        self.assertIsNone(attention_record(self.card, OWNER_ANSWER))
        self.assertTrue(self.client.owner_events.rows[self.event.id].unread)
        action, po = self.advance()
        self.assertEqual(action, "po-card-waiting-owner")
        po.submit.assert_not_called()

    def test_an_owner_comment_from_another_actor_leaves_the_card_waiting_for_the_owner(self) -> None:
        writes, comments = list(self.client.writes), copy.deepcopy(self.card["comments"])
        for actor in ("po", "assistant", "web", ""):
            with self.subTest(actor=actor), self.assertRaises(TaskError) as refused:
                self.comment(actor)
            self.assertEqual((refused.exception.code, refused.exception.exit_code), ("role_forbidden", 3))
            self.assertIn("task record-owner-answer", refused.exception.message)
        self.assertEqual((self.client.writes, self.card["comments"]), (writes, comments))
        self.assertEqual(owner_answer_event_ids(self.writer.audit.events(REF)), [])
        self.assert_still_waiting()

    def assert_relay_is_named(self, reference: str | None, said: str) -> None:
        self.relay(actor="assistant", message_ref=reference)

        answer = attention_record(self.card, OWNER_ANSWER)
        self.assertEqual((answer["relayed_by"], answer.get("message_ref")), ("assistant", reference))
        self.assertFalse(self.client.owner_events.rows[self.event.id].unread)
        for text in (self.card["comments"][-1]["body"], self.delivered_text()):
            self.assertIn("relayed by assistant", text)
            self.assertIn(said, text)
            self.assertIn("Yes, pay it.", text)
        self.assertEqual(
            self.shown()["relayed_owner_answer"],
            {"relayed_by": "assistant", "message_ref": reference, "at": answer["at"]},
        )
        self.assertIn("relayed by assistant", self.page())

    def test_a_relayed_answer_names_its_relayer_and_message_wherever_it_is_read(self) -> None:
        self.assert_relay_is_named(self.MESSAGE, f"from message: {self.MESSAGE}")
        self.assertIn("https://chat.example/m/17?a=1&amp;b=&lt;2&gt;", self.page())

    def test_a_relayed_answer_without_a_reference_says_that_none_was_given(self) -> None:
        self.assert_relay_is_named(None, "no message reference was given")
        self.assertNotIn("message_ref", attention_record(self.card, OWNER_ANSWER))

    def test_the_owners_own_comment_is_nowhere_said_to_be_relayed(self) -> None:
        self.comment("owner")

        self.assertIsNone(waiting_owner(self.card))
        self.assertNotIn("relayed_by", attention_record(self.card, OWNER_ANSWER))
        self.assertNotIn("relayed_owner_answer", self.shown())
        for text in (self.card["comments"][-1]["body"], self.delivered_text(), self.page()):
            self.assertNotIn("relayed", text)

    def test_a_relay_with_a_malformed_reference_or_relayer_is_refused_before_any_write(self) -> None:
        writes = list(self.client.writes)
        for fields in ({"message_ref": ""}, {"message_ref": "  "}, {"message_ref": "one\ntwo"},
                       {"actor": ""}, {"actor": "po\n## Production rights"}):
            with self.subTest(fields=fields), self.assertRaises(TaskError) as refused:
                self.relay(**fields)
            self.assertEqual(refused.exception.code, "validation")
        self.assertEqual(self.client.writes, writes)
        self.assert_still_waiting()

    def test_a_request_id_owns_its_message_reference(self) -> None:
        self.relay(message_ref=self.MESSAGE)
        self.assertTrue(self.relay(message_ref=self.MESSAGE)["replayed"])
        for other in (None, "another message"):
            with self.subTest(other=other), self.assertRaises(TaskError) as refused:
                self.relay(message_ref=other)
            self.assertEqual(refused.exception.code, "validation")

    def test_answers_stored_without_a_relayer_replay_and_render_as_they_were(self) -> None:
        digest = hashlib.sha256(b"Yes, pay it.").hexdigest()
        common = {"ref": REF, "outcome": "success", "occurred_at": "2026-09-26T16:00:00Z"}
        self.writer.audit.committed["relayed-1"] = {
            **common, "event_id": "evt-old-relay", "kind": OWNER_ANSWER_RECORDED, "actor": {"role": "po", "id": "po"},
            "payload": {"handover_event": self.handover["event_id"], "quotation_sha256": digest},
        }
        self.writer.audit.committed["comment-1"] = {
            **common, "event_id": "evt-old-comment", "kind": "commented", "actor": {"role": "owner", "id": "owner"},
            "payload": {"marker": "owner", "body_sha256": digest},
        }
        mark = waiting_owner(self.card)
        bag = self.card["extensions"]["extra"]
        for key in ("waiting_owner", "waiting_owner_reason", "waiting_owner_by"):
            bag.pop(key)
        bag[OWNER_ANSWER] = json.dumps({
            "handover_event": self.handover["event_id"], "event_id": "evt-old-relay", "quotation": "Yes, pay it.",
            "mark": mark, "po_session": "po-origin", "at": "2026-09-26T16:00:00Z", "channel": "conversation",
        })
        writes, stored = list(self.client.writes), copy.deepcopy(self.card)

        relayed, commented = self.relay(), self.comment("po")

        self.assertEqual((relayed["replayed"], relayed["event_id"]), (True, "evt-old-relay"))
        self.assertEqual((commented["replayed"], commented["event_id"]), (True, "evt-old-comment"))
        self.assertEqual((self.client.writes, self.card), (writes, stored))
        self.assertNotIn("relayed_owner_answer", self.shown())
        self.assertNotIn("relayed", self.page())
        text = self.delivered_text()
        self.assertIn("## Recorded owner answer\n\n### 2026-09-26T16:00:00Z\n\nYes, pay it.\n", text)
        self.assertNotIn("relayed", text)

    def run_cli(self, *argv: str) -> tuple[int, str]:
        body = self.tmp / "answer.md"
        body.write_text("Yes, pay it.", encoding="utf-8")
        err = io.StringIO()
        with (
            mock.patch.dict(os.environ),
            mock.patch("ummanu.tasks.TaskWriter", return_value=self.writer),
            mock.patch("ummanu.task_commands.card_client"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err),
        ):
            os.environ.pop("BOARD_ACTOR", None)
            code = main(["task", *argv, "--ref", REF, "--body-file", str(body),
                         "--instance", str(self.tmp), "--data-dir", str(self.tmp)])
        return code, err.getvalue()

    def test_the_cli_takes_the_owners_comment_only_under_a_stated_owner_actor(self) -> None:
        for actor in ((), ("--actor", ""), ("--actor", "po")):
            with self.subTest(actor=actor):
                code, err = self.run_cli("comment", "--role", "owner", *actor)
                self.assertEqual(code, 3)
                self.assertIn("task record-owner-answer", err)
        self.assert_still_waiting()

        self.assertEqual(self.run_cli("comment", "--role", "owner", "--actor", "owner")[0], 0)

        self.assertEqual(attention_record(self.card, OWNER_ANSWER)["channel"], "comment")

    def test_the_cli_relays_an_answer_with_its_message_reference(self) -> None:
        code, err = self.run_cli(
            "record-owner-answer", "--role", "po", "--actor", "assistant",
            "--handover-event", self.handover["event_id"], "--message-ref", self.MESSAGE,
        )
        self.assertEqual(code, 0, err)
        answer = attention_record(self.card, OWNER_ANSWER)
        self.assertEqual((answer["relayed_by"], answer["message_ref"]), ("assistant", self.MESSAGE))


# --- the producers ----------------------------------------------------------------------------


class StewardProducerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.card = {
            "ref": "ummanu-77",
            "id": 77,
            "type": "research",
            "state": "in_progress",
            "project": "ummanu",
            "sprint": None,
            "extensions": {"extra": {"steward_report": "1"}},
            "comments": [],
        }
        self.client = OneCardClient(self.card, tmp)
        self.events = FakeOwnerEvents()
        self.client.owner_events = self.events
        self.writer = TaskWriter(self.client, data_dir=tmp)  # type: ignore[arg-type]
        self.writer.audit = MemoryAudit()
        self.writer.reader = mock.Mock(show=lambda reference: copy.deepcopy(self.card))
        self.enterContext(mock.patch("ummanu.tasks._task_number", return_value=77))
        self.enterContext(mock.patch("ummanu.board.task_protocol.recovery._task_number", return_value=77))
        self.writer._typed_event = lambda request_id: None  # type: ignore[method-assign]
        self.writer._guard_sprint_write = lambda **_: {}  # type: ignore[method-assign]

        def transition(**fields: Any) -> Any:
            fields["finish"](None)
            self.card["state"] = fields["target"].value
            return SimpleNamespace(event=SimpleNamespace(event_id=f"evt-{fields['request_id']}"))

        self.writer._transition_card = transition  # type: ignore[method-assign]

    def move(self, reason: str, *, request_id: str = "m-1", **fields: Any) -> dict[str, Any]:
        call = {"role": "steward", "actor": "steward", "reference": "ummanu-77", "target": "blocked",
                "reason": reason, "request_id": request_id, **fields}
        return self.writer.move(**call)

    def test_a_report_card_blocked_with_needs_a_human_writes_one_needs_owner_event(self) -> None:
        self.move("## Needs a human\n- rotate the relay key (ummanu-12)\n")
        [event] = self.events.rows.values()
        self.assertEqual((event.kind, event.event_class, event.subject_ref), ("steward_needs_human", NEEDS_OWNER, "ummanu-77"))
        self.assertIn("rotate the relay key", event.text)
        self.assertEqual(event.dedup_key, "steward_needs_human:ummanu-77:evt-m-1")

    def test_no_section_another_card_or_another_role_writes_nothing(self) -> None:
        self.move("the preflight failed; no sweep ran", request_id="m-2")
        self.card.update(state="in_progress", extensions={"extra": {}})
        self.move("## Needs a human\n- x\n", request_id="m-3")
        self.assertEqual(self.events.rows, {})


class SprintProducerTests(unittest.TestCase):
    """`SprintWriter` writes the close and the hard stop, each once."""

    def writer(self) -> Any:
        from ummanu.sprints import SprintWriter

        writer = SprintWriter.__new__(SprintWriter)
        writer.client = SimpleNamespace(owner_events=self.events, _depth=1)
        writer.data_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        return writer

    def setUp(self) -> None:
        self.events = FakeOwnerEvents()

    def test_a_close_writes_one_sprint_closed_and_its_replay_none(self) -> None:
        writer = self.writer()
        closed = {"action": "sprint_closed", "event_id": "evt-close", "sprint": {"ref": SPRINT}}
        with mock.patch.object(type(writer), "_close_atomic", return_value=closed), mock.patch.object(
            type(writer), "_role"
        ), mock.patch.object(type(writer), "_guard_observer_identity"):
            for _ in range(2):
                writer.close(role="observer", actor="observer", reference=SPRINT, request_id="close-1",
                             reason="all done")
        [event] = self.events.rows.values()
        self.assertEqual((event.kind, event.subject_ref, event.dedup_key), ("sprint_closed", SPRINT, "sprint_closed:sprint:1:evt-close"))
        self.assertIn("all done", event.text)

    def test_the_charge_that_stops_the_sprint_writes_one_sprint_stopped(self) -> None:
        writer = self.writer()
        writer.audit = SimpleNamespace(committed_event=lambda _id: None, event=lambda _id: None)
        writer.reader = SimpleNamespace(show=lambda _ref: {"ref": SPRINT, "status": "stopped"})
        event = {
            "kind": "budget_recorded",
            "ref": SPRINT,
            "actor": {"role": "dispatcher", "id": "d"},
            "event_id": "evt-charge",
            "payload": {
                "event_type": "red_ci",
                "source_event_id": None,
                "hard_limit_stop": True,
                "budget": {"by_type": {name: 0 for name in BUDGET_EVENT_TYPES}},
            },
        }
        with (
            mock.patch.object(type(writer), "_transition_host"),
            mock.patch.object(type(writer), "_record_hard_stop"),
            mock.patch.object(type(writer), "_pending", return_value={"action": "budget_recorded"}),
        ):
            for _ in range(2):
                writer._finish_hard_budget(role="dispatcher", actor="d", reference=SPRINT, event_type="red_ci",
                                           request_id="charge-9", source_event_id="", event=event)
        [written] = self.events.rows.values()
        self.assertEqual((written.kind, written.subject_ref, written.dedup_key), ("sprint_stopped", SPRINT, "sprint_stopped:sprint:1:charge-9"))


class DispatcherProducerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.events = FakeOwnerEvents()
        self.runtime = SimpleNamespace(reader=SimpleNamespace(client=SimpleNamespace(owner_events=self.events)))

    def test_doctor_writes_one_provider_red_per_unauthenticated_provider_and_day(self) -> None:
        from ummanu import cli

        with tempfile.TemporaryDirectory() as tmp:
            instance = Path(tmp)
            (instance / "board-store.env").write_text("", encoding="utf-8")
            report = SimpleNamespace(instance_path=instance / "instance.yaml")
            rows = [
                {"resource": "claude-sub", "state": "unauthenticated", "reason": "resource authentication failed"},
                {"resource": "openai-sub", "state": "ready", "reason": "probe succeeded"},
                {"resource": "openrouter", "state": "exhausted", "reason": "resource quota is spent"},
                {"resource": "codex-sub", "state": "unavailable", "reason": "provider does not answer"},
                {"resource": "gemini", "state": "timed_out", "reason": "probe timed out"},
                {"resource": "local", "state": "probe_broken", "reason": "probe cannot run"},
            ]
            with mock.patch.object(owner_events.OwnerEventStore, "for_instance", return_value=self.events):
                self.assertEqual(cli.record_provider_owner_events(report, rows), 1)
                self.assertEqual(cli.record_provider_owner_events(report, rows), 0)
        kinds = sorted((event.kind, event.subject_ref, event.dedup_key.rsplit(":", 1)[0]) for event in self.events.rows.values())
        self.assertEqual(kinds, [("provider_red", None, "provider_red:claude-sub:unauthenticated")])
        self.assertIn("expired", self.events.of_kind("provider_red")[0].text)

    def test_a_doctor_dry_run_records_nothing(self) -> None:
        from ummanu import cli

        with mock.patch.object(cli, "record_provider_owner_events") as recorded, mock.patch.object(
            cli, "collect_host_inventory"
        ), mock.patch.object(cli, "production_runtime_provenance_finding", return_value=None), mock.patch.object(
            cli, "dispatcher_findings", return_value=[]
        ), mock.patch.object(cli, "checkpoint_rpo_findings", return_value=[]), mock.patch.object(
            cli, "checkpoint_findings", return_value=[]
        ), mock.patch.object(cli, "secret_store_findings", return_value=[]), mock.patch("ummanu.checkpoint.checkpoint_snapshot", return_value={}), mock.patch("ummanu.infra.recovery_inventory.collect_recovery_inventory", return_value={"resources": []}
        ), mock.patch.object(cli, "_restore_findings", return_value=[]), mock.patch.object(
            cli, "_codex_home_status", return_value={"login_missing": "", "codex_required": False}
        ), mock.patch.object(cli, "_recovery_findings", return_value=[]):
            report = SimpleNamespace(instance_path=Path("/i/instance.yaml"), data_dir=Path("/d"), warnings=[], instance={})
            for dry_run, calls in ((True, 0), (False, 1)):
                args = SimpleNamespace(offline=True, dry_run=dry_run, host=False, host_fixture=None, strict=False)
                cli.collect_doctor_inspection(report, args)
                self.assertEqual(recorded.call_count, calls)


# --- the web ----------------------------------------------------------------------------------


class WebTests(unittest.TestCase):
    def setUp(self) -> None:
        self.card = {**decision_card(), "extensions": {"extra": mark_values("2026-09-26T15:00:00Z", REASON, "po")}}
        self.store = fake_for(self.card)
        record("card_handed_to_owner", REF, "handed to the owner", "h", to=self.store)
        record("sprint_closed", SPRINT, "sprint closed", "c", to=self.store)
        self.store.insert("po_turn_failed", "po-session:s-9", "turn failed", "p")
        self.store.insert("head_dead", REF, "head dead", "d")
        self.layer = OwnerEventLayer("/nonexistent", store=self.store)
        layers = [Recording() for _ in range(8)]
        self.app = WebApp(*layers, owner_events=self.layer)

    def get(self, path: str, query: str = "") -> str:
        response = self.app.handle("GET", path, query=query)
        self.assertEqual(response.status, 200, response.body[:400])
        return response.body.decode("utf-8")

    def post(self, path: str, body: bytes = b"") -> Any:
        return self.app.handle("POST", path, body=body)

    def test_the_bell_shows_the_unread_count_on_every_page(self) -> None:
        for path in ("/owner-events", "/doctor", "/history"):
            with self.subTest(path=path):
                page = self.get(path)
                self.assertEqual(page.count('id="owner-bell"'), 1)
                self.assertIn('<span class="bell-count">4</span>', page)
        self.store.mark_all_read()
        self.assertIn('<span class="bell-count">1</span>', self.get("/doctor"))

    def test_the_list_pins_the_open_needs_owner_event_and_orders_newest_first(self) -> None:
        document = self.layer.owner_event_list()
        self.assertEqual(
            [event["kind"] for event in document["events"]],
            ["card_handed_to_owner", "head_dead", "po_turn_failed", "sprint_closed"],
        )
        page = self.get("/owner-events")
        positions = [page.index(f"<code>{kind}</code>") for kind in ("card_handed_to_owner", "head_dead", "sprint_closed")]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("needs the owner", page)
        self.assertIn(f'href="/tasks/{REF}"', page)
        self.assertIn('href="/sprints/sprint%3A1"', page)
        self.assertIn('href="/po/sessions/s-9"', page)
        self.assertIn("current handover has no recorded owner answer", page)
        self.assertEqual(page.count("Mark read</button>"), 3, "every unread notice has its button; the held one has none")
        self.assertIn('<meta name="viewport" content="width=device-width, initial-scale=1">', page)

    def filter_marks(self, page: str) -> dict[str, str]:
        """The two filter links as {label: href}, plus `current`: the one marked `aria-current`."""
        found = re.findall(r'<a href="(/owner-events[^"]*)"( aria-current="true")?>(Unread|All)</a>', page)
        return {**{label: href for href, _mark, label in found}, "current": ",".join(label for _h, mark, label in found if mark)}

    def test_the_list_opens_on_the_unread_and_all_is_one_link_away(self) -> None:
        """secretary-1778: no query is the unread view, `?all=1` is every event, `?unread=1` still works."""
        self.store.mark_read(self.store.of_kind("sprint_closed")[0].id)
        links = {"Unread": "/owner-events", "All": "/owner-events?all=1"}
        for query in ("", "unread=1", "all=0", "all=garbage", "unread=nonsense", "other=1"):
            with self.subTest(query=query):
                page = self.get("/owner-events", query)
                self.assertEqual(self.filter_marks(page), {**links, "current": "Unread"})
                self.assertNotIn("<code>sprint_closed</code>", page)
                self.assertIn("<code>head_dead</code>", page)
                # The open `needs_owner` event is in the unread view, pinned at the top.
                self.assertIn('<li class="unread pinned"', page)
                self.assertLess(page.index("<code>card_handed_to_owner</code>"), page.index("<code>head_dead</code>"))
                self.assertIn('<input type="hidden" name="view" value="unread">', page)
                self.assertNotIn('value="all"', page)
        for query in ("all=1", "all=true", "all=1&unread=1"):
            with self.subTest(query=query):
                page = self.get("/owner-events", query)
                self.assertEqual(self.filter_marks(page), {**links, "current": "All"})
                self.assertIn("<code>sprint_closed</code>", page)
                self.assertIn("<code>card_handed_to_owner</code>", page)
                self.assertIn('<input type="hidden" name="view" value="all">', page)
                self.assertNotIn('value="unread"', page)

    def test_the_read_buttons_return_to_the_view_they_were_pressed_from(self) -> None:
        closed, failed = (self.store.of_kind(kind)[0] for kind in ("sprint_closed", "po_turn_failed"))
        # The forms each view draws post its own field back, so replay exactly what the page carries.
        for query, back in (("all=1", "/owner-events?all=1"), ("", "/owner-events")):
            with self.subTest(view=query or "default"):
                page = self.get("/owner-events", query)
                [field] = set(re.findall(r'<input type="hidden" name="view" value="(\w+)">', page))
                body = f"view={field}".encode()
                response = self.post(f"/owner-events/{(closed if query else failed).id}/read", body)
                self.assertEqual((response.status, response.headers["Location"]), (303, back))
                response = self.post("/owner-events/read-all", body)
                self.assertEqual(response.status, 303)
                self.assertTrue(response.headers["Location"].startswith(back + ("&" if "?" in back else "?") + "marked="))
                self.assertIn("Marked", response.body.decode())
        # A missing or unknown view returns to the unread default.
        for body in (b"", b"view=", b"view=bogus", b"view=unread"):
            with self.subTest(body=body):
                response = self.post("/owner-events/read-all", body)
                self.assertEqual((response.status, response.headers["Location"]), (303, "/owner-events?marked=0"))
                response = self.post(f"/owner-events/{closed.id}/read", body)
                self.assertEqual((response.status, response.headers["Location"]), (303, "/owner-events"))

    def test_mark_read_and_mark_all_keep_the_held_event(self) -> None:
        closed = self.store.of_kind("sprint_closed")[0]
        self.assertEqual(self.post(f"/owner-events/{closed.id}/read", b"view=all").status, 303)
        self.assertNotIn("<code>sprint_closed</code>", self.get("/owner-events"))
        self.assertIn("<code>sprint_closed</code>", self.get("/owner-events", "all=1"))

        held = self.store.of_kind("card_handed_to_owner")[0]
        self.assertEqual(self.post(f"/owner-events/{held.id}/read").status, 409)
        self.assertEqual(self.post("/owner-events/999/read").status, 404)
        self.assertEqual(self.post("/owner-events/read-all").status, 303)
        self.assertEqual(self.layer.unread_count()["count"], 1)
        self.assertIsNone(self.store.rows[held.id].read_at)
        self.assertEqual(self.post("/owner-events/read-all", b"other=1").status, 400)
        # The old filter field is no longer part of the form.
        self.assertEqual(self.post("/owner-events/read-all", b"unread=1").status, 400)

    def test_a_stall_is_listed_with_its_own_badge_and_taken_by_mark_all_notices_read(self) -> None:
        record("sprint_stalled", SPRINT, "sprint:1 has not moved for 31 minutes", "stall-1", to=self.store)
        [stall] = self.store.of_kind("sprint_stalled")
        page = self.get("/owner-events")
        item = page[page.index(f'id="owner-event-{stall.id}"'):]
        item = item[: item.index("</li>")]
        self.assertIn('<span class="chip chip-warn">stalled</span>', item)
        self.assertIn(f'action="/owner-events/{stall.id}/read"', item)
        self.assertEqual(self.layer.owner_event_list()["notice_count"], 4)
        self.assertEqual(self.post("/owner-events/read-all").status, 303)
        self.assertIsNotNone(self.store.rows[stall.id].read_at)

    def test_bulk_feedback_accounts_for_unheld_steward_with_no_notices(self) -> None:
        self.store.rows.clear()
        record("steward_needs_human", REF, "Steward needs a routing decision", "steward", to=self.store)
        [steward] = self.store.events()
        page = self.get("/owner-events")
        self.assertIn("No unread notices to mark.", page)
        self.assertIn("Bulk read marks notices only.", page)
        self.assertIn('disabled title="No unread notices', page)
        self.assertIn(f'action="/owner-events/{steward.id}/read"', page)
        result = self.layer.mark_all_read()
        self.assertEqual((result["marked"], result["needs_owner_count"], result["held_count"]), (0, 1, 0))
        response = self.post("/owner-events/read-all")
        self.assertIn("1 owner-attention events remain", response.body.decode())
        self.assertIn("1 can be marked read individually", self.get("/owner-events", "marked=0"))
        self.assertEqual(self.post(f"/owner-events/{steward.id}/read").status, 303)
        self.assertEqual(self.layer.unread_count()["count"], 0)

    def test_snapshot_counts_all_needs_owner_beyond_the_bounded_event_list(self) -> None:
        for index in range(501):
            record("steward_needs_human", REF, "Steward needs a routing decision", f"steward-{index}", to=self.store)
        document = self.layer.owner_event_list()
        self.assertEqual(len(document["events"]), 500)
        self.assertEqual((document["unread"], document["notice_count"], document["needs_owner_count"], document["held_count"]), (505, 3, 502, 1))
        result = self.layer.mark_all_read()
        self.assertEqual((result["marked"], result["remaining"], result["needs_owner_count"], result["held_count"]), (3, 502, 502, 1))

    def test_bulk_feedback_distinguishes_held_and_unheld_needs_owner(self) -> None:
        record("steward_needs_human", REF, "Steward needs a routing decision", "steward", to=self.store)
        result = self.layer.mark_all_read()
        self.assertEqual((result["marked"], result["remaining"], result["needs_owner_count"], result["held_count"]), (3, 2, 2, 1))
        document = self.layer.owner_event_list()
        self.assertEqual((document["notice_count"], document["needs_owner_count"], document["held_count"]), (0, 2, 1))
        page = self.get("/owner-events", "marked=3")
        for text in ("Marked 3 notices read", "2 owner-attention events remain", "1 held by an unanswered handover", "1 can be marked read individually", "current handover has no recorded owner answer"):
            self.assertIn(text, page)
        held = self.store.of_kind("card_handed_to_owner")[0]
        steward = self.store.of_kind("steward_needs_human")[0]
        self.assertEqual(self.post(f"/owner-events/{held.id}/read").status, 409)
        self.assertEqual(self.post(f"/owner-events/{steward.id}/read").status, 303)

    def test_marking_is_reported_when_the_store_fails_before_the_rest_is_counted(self) -> None:
        with mock.patch.object(self.store, "snapshot", side_effect=OwnerEventsUnavailable("the store went away")):
            result = self.layer.mark_all_read()
            response = self.post("/owner-events/read-all")
            page = self.get("/owner-events", "marked=3")
        self.assertEqual((result["marked"], result["remaining"], result["held_count"]), (3, None, None))
        self.assertEqual((response.status, response.headers["Location"]), (303, "/owner-events?marked=0"))
        self.assertIn("Marked 3 notices read", page)
        self.assertIn("could not be counted: the store went away", page)
        self.assertEqual(self.layer.owner_event_list()["notice_count"], 0)

    def test_the_bell_leads_to_the_unread_view_in_every_state(self) -> None:
        def bell_href() -> str:
            [href] = re.findall(r'<a class="bell[^"]*" id="owner-bell" href="([^"]*)"', self.get("/doctor"))
            return href

        self.assertEqual(bell_href(), "/owner-events")  # some unread
        for event in list(self.store.rows.values()):
            self.store.rows[event.id] = replace(event, read_at=event.created_at)
        self.assertIn('<span class="bell-count">0</span>', self.get("/doctor"))
        self.assertEqual(bell_href(), "/owner-events")  # nothing unread
        self.store.missing_table = True
        self.assertIn('<span class="bell-count">?</span>', self.get("/doctor"))
        self.assertEqual(bell_href(), "/owner-events")  # unknown

    def test_a_board_without_the_table_reads_as_no_events_and_the_writes_refuse(self) -> None:
        self.store.missing_table = True
        document = self.layer.owner_event_list()
        self.assertEqual((document["source"]["state"], document["events"]), ("unavailable", []))
        self.assertIn("migration 0018", document["source"]["reason"])
        page = self.get("/owner-events")
        self.assertIn("could not find out the owner events", page)
        self.assertIn('<span class="bell-count">?</span>', page)
        self.assertEqual(self.post("/owner-events/read-all").status, 503)
        with self.assertRaises(RuntimeUnavailable):
            self.layer.mark_read(1)
        with self.assertRaises(OwnerEventMissing):
            OwnerEventLayer("/x", store=FakeOwnerEvents()).mark_read("x")

    def test_a_process_built_without_the_layer_draws_no_bell(self) -> None:
        app = WebApp(*(Recording() for _ in range(8)))
        page = app.handle("GET", "/doctor").body.decode("utf-8")
        self.assertNotIn('id="owner-bell"', page)
        self.assertEqual(app.handle("GET", "/owner-events").status, 503)

    def test_the_count_and_list_come_from_the_board_on_every_request(self) -> None:
        self.assertIn('<span class="bell-count">4</span>', self.get("/doctor"))
        record("provider_red", None, "provider red", "r", to=self.store)
        self.assertIn('<span class="bell-count">5</span>', self.get("/doctor"))

    def test_the_list_page_works_at_phone_width(self) -> None:
        self.assertIn("ol.owner-events li { display: flex; flex-wrap: wrap;", page_assets.STYLE)
        self.assertIn("overflow-wrap: anywhere", page_assets.STYLE)


# --- the carried fixes ------------------------------------------------------------------------


class CardCommentRoleTests(unittest.TestCase):
    """(a) The dashboard's comment form writes as the owner on a card that waits for the owner."""

    def writer(self, card: dict[str, Any], recorded: dict[str, Any] | None = None) -> Any:
        return SimpleNamespace(
            reader=SimpleNamespace(show=lambda _ref: card),
            audit=SimpleNamespace(committed_event=lambda _id: recorded, pending_event=lambda _id: None),
        )

    def test_the_role_follows_the_mark_and_a_replay_keeps_its_first_role(self) -> None:
        from ummanu.webproto.card_ops import _comment_author

        owner, web = ("owner", "owner"), ("po", "web")
        marked = {"ref": REF, "extensions": {"extra": mark_values("2026-09-26T15:00:00Z", REASON, "po")}}
        plain = {"ref": REF, "extensions": {"extra": {}}}
        answered = {"payload": {"marker": "owner"}}
        self.assertEqual(_comment_author(self.writer(marked), *web, REF, "r-1"), owner)
        self.assertEqual(_comment_author(self.writer(plain), *web, REF, "r-1"), web)
        self.assertEqual(_comment_author(self.writer(plain, answered), *web, REF, "r-1"), owner)
        # A role the caller named itself keeps the caller's actor, for the writer to judge.
        for role in ("observer", "owner"):
            self.assertEqual(_comment_author(self.writer(marked), role, "web", REF, "r-1"), (role, "web"))

    def test_the_layer_writes_the_owners_comment_through_the_writer(self) -> None:
        from ummanu.webproto.card_ops import CardOperationLayer

        with tempfile.TemporaryDirectory() as tmp:
            card = decision_card()
            client = OneCardClient(card, tmp)
            layer = CardOperationLayer(tmp, data_dir=tmp, board_client=client, clock=lambda: 0.0)
            writer = TaskWriter(client, data_dir=tmp)  # type: ignore[arg-type]
            writer.audit = MemoryAudit()
            writer.reader = mock.Mock(show=lambda reference: copy.deepcopy(card))
            with (
                mock.patch.object(CardOperationLayer, "report", return_value=SimpleNamespace(data_dir=Path(tmp))),
                mock.patch("ummanu.webproto.card_ops.TaskWriter", return_value=writer),
                mock.patch("ummanu.tasks._task_number", return_value=1900),
                mock.patch("ummanu.board.task_protocol.recovery._task_number", return_value=1900),
            ):
                writer.handover(role="po", actor="po", reference=REF, to="owner", reason=REASON, request_id="real-handover")
                first = layer.task_comment(request_id="r-1", actor="web", reference=REF, body="Yes, pay it.")
                writes = list(client.writes)
                again = layer.task_comment(request_id="r-1", actor="web", reference=REF, body="Yes, pay it.")
        self.assertEqual((again["result"]["replayed"], again["event_id"]), (True, first["event_id"]))
        self.assertEqual(client.writes, writes)
        self.assertIsNone(waiting_owner(card))
        self.assertEqual(card["comments"][-1]["body"], "[owner]\nYes, pay it.")
        event = writer.audit.committed_event("r-1")
        self.assertEqual(event["actor"], {"role": "owner", "id": "owner"})

    def test_the_card_page_says_the_form_answers_as_the_owner(self) -> None:
        value = {"ref": REF, "title": "The decision", "state": "in_progress",
                 "waiting_owner": {"since": "2026-09-26T15:00:00Z", "reason": REASON, "by": "po"}}
        html = pages.task(
            {"ref": REF, "card": {"source": None, "value": value}, "project": {}, "events": {}, "agents": {}}, runs={}
        )
        self.assertIn("Answer the PO as the owner", html)


class OwnerEventsCliTests(unittest.TestCase):
    """`ummanu owner-events list`: the list page's read, through the read role, marking nothing."""

    def run_cli(self, *argv: str, store: Any) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(owner_events.OwnerEventStore, "for_instance", return_value=store) as opened,
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = main(["owner-events", "list", "--instance", "/srv/instance", *argv])
        self.assertEqual(opened.call_args.kwargs, {"role": "read"})
        return code, out.getvalue(), err.getvalue()

    def test_it_lists_what_needs_the_owner_first_and_marks_nothing(self) -> None:
        card = {**decision_card(), "extensions": {"extra": mark_values("2026-09-26T15:00:00Z", REASON, "po")}}
        store = fake_for(card)
        record("sprint_closed", SPRINT, "closed", "c", to=store)
        record("card_handed_to_owner", REF, "handed\nsecond line", "h", to=store)
        code, out, _err = self.run_cli(store=store)
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(lines[0], "2 unread")
        self.assertRegex(lines[1], rf"^\* #2 \S+ needs_owner card_handed_to_owner {REF}$")
        self.assertEqual(lines[2:4], ["    handed", "    second line"])
        self.assertIn("notice sprint_closed sprint:1", out)
        self.assertEqual(store.unread_count(), 2)
        code, out, _err = self.run_cli("--json", "--unread", store=store)
        self.assertEqual(code, 0)
        document = json.loads(out)
        self.assertEqual((document["unread"], [event["kind"] for event in document["events"]]),
                         (2, ["card_handed_to_owner", "sprint_closed"]))

    def test_a_board_without_the_table_exits_one_with_the_reason(self) -> None:
        store = FakeOwnerEvents()
        store.missing_table = True
        code, _out, err = self.run_cli(store=store)
        self.assertEqual(code, 1)
        self.assertIn("migration 0018", err)


class DispatcherRecordsLoadUnchangedTests(unittest.TestCase):
    """A dispatcher record of a PO card written before the bell loads and saves byte for byte."""

    def test_a_pre_bell_po_record_round_trips(self) -> None:
        from ummanu.dispatch.state import DispatcherRecord

        document = {
            "worker": "po", "workspace": "", "handle": "", "head": "", "review_head": "", "attempt_id": "a-1",
            "comment_baseline": 0, "review_baseline": 0, "state": "po_submitted", "claimed_at": 1.0,
        }
        loaded = DispatcherRecord.from_json(document)
        self.assertEqual(DispatcherRecord.from_json(loaded.to_json()).to_json(), loaded.to_json())
        self.assertEqual(loaded.state, "po_submitted")


class OwnerCheckpointTests(unittest.TestCase):
    def test_complete_history_accepts_historical_kinds_subjects_and_equal_timestamp_order(self):
        rows = bell_rows(513)
        validate_owner_records(rows)
        require_owner_parity(rows, [dict(row, id=index + 100) for index, row in enumerate(rows)])

    def test_invalid_fields_types_vocabulary_classes_order_identity_and_timestamps_refuse_safely(self):
        rows = bell_rows()
        for field, value in (
            ("id", True),
            ("id", 0),
            ("kind", "private-value"),
            ("kind", []),
            ("class", "notice"),
            ("subject_ref", 9),
            ("text", None),
            ("text", "bad\x00text"),
            ("dedup_key", ""),
            ("created_at", "bad"),
            ("created_at", 3),
            ("read_at", "2026-09-01T01:00:00+00:00"),
        ):
            with self.subTest(field=field, value=value):
                changed = copy.deepcopy(rows)
                changed[2][field] = value
                with self.assertRaises(OwnerCheckpointError) as failure:
                    validate_owner_records(changed)
                self.assertNotIn("private-value", str(failure.exception))
        for changed in (rows[::-1], rows + [dict(rows[-1], id=100)], [dict(rows[0], held=True)]):
            with self.assertRaises(OwnerCheckpointError):
                validate_owner_records(changed)

    def test_parity_refuses_semantic_changes_missing_extra_and_reordered_rows_without_contents(self):
        rows = bell_rows()
        for field in rows[0]:
            if field == "id":
                continue
            changed = copy.deepcopy(rows)
            changed[0][field] = "private-secret-value"
            with self.subTest(field=field), self.assertRaises(OwnerCheckpointError) as failure:
                require_owner_parity(rows, changed)
            self.assertNotIn("private-secret-value", str(failure.exception))
        for changed in (rows[:-1], rows + [dict(rows[0], dedup_key="extra")], rows[::-1]):
            with self.assertRaises(OwnerCheckpointError):
                require_owner_parity(rows, changed)

    def test_secret_scan_decodes_json_escaped_text_and_dedup_with_safe_field_diagnostic(self):
        from ummanu.runtime.redact import redact

        for field in ("text", "dedup_key"):
            rows = bell_rows(1)
            secret = 'private\n"secret\tvalue'
            rows[0][field] = secret
            payload = json.dumps(rows[0]) + "\n"
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(OwnerCheckpointError, f"record 0 field {field}") as failure,
            ):
                scan_owner_secrets(
                    payload, lambda value, secret=secret: redact(value, secret_values=(secret,))
                )
            self.assertNotIn("private", str(failure.exception))

    def test_legacy_coverage_does_not_block_status_but_incomplete_promised_parity_does(self):
        from ummanu.restore import restore_findings, restore_state

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            path = data_dir / "restore-state.json"
            state = {
                "version": 1,
                "board": "complete",
                "board_parity": "complete",
                "sprints": "complete",
                "sprint_parity": "complete",
                "memory_index": "complete",
                "reconcile": "complete",
                "owner_events_coverage": "unavailable",
                "owner_events_parity": "unavailable",
                "owner_events_diagnostic": LEGACY_OWNER_COVERAGE,
            }
            path.write_text(json.dumps(state))
            self.assertEqual(restore_findings(data_dir), [])
            self.assertEqual(restore_state(data_dir)["owner_events_diagnostic"], LEGACY_OWNER_COVERAGE)
            state.update(owner_events_coverage="restored", owner_events_parity="failed")
            path.write_text(json.dumps(state))
            self.assertEqual(restore_findings(data_dir), ["owner events restore parity is incomplete"])


if __name__ == "__main__":
    unittest.main()
