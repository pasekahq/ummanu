"""The dispatcher's stalled-sprint step: one `sprint_stalled` bell event per stall, settled by movement."""

from __future__ import annotations

import contextlib
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from tests.owner_event_fakes import FakeOwnerEvents
from ummanu.board.audit_contract import PROTOCOL_EVENT_RECORD_TYPE
from ummanu.board.owner_events import STALL, OwnerEventsUnavailable
from ummanu.dispatch import pause_ops, production, sprint_stall
from ummanu.dispatch.host import CommandHostRuntime
from ummanu.dispatch.observer_state import ObserverDelivery, ObserverRecord, put_observers
from ummanu.dispatch.pause import ProductionPause
from ummanu.dispatch.ready_skips import READY_SKIPS_KEY
from ummanu.dispatch.sprint_stall import STALL_THRESHOLD_SECONDS, notice_stalled_sprints
from ummanu.kernel.errors import TaskError

SPRINT = "sprint:7"
CREATED = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)
MOVED = CREATED + timedelta(minutes=10)
THRESHOLD = timedelta(seconds=STALL_THRESHOLD_SECONDS)


def _at(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _blocked(ref: str, moment: datetime) -> dict[str, Any]:
    return {"ref": ref, "kind": "moved", "outcome": "success", "actor": {"role": "worker"},
            "payload": {"from": "in_progress", "to": "blocked"}, "occurred_at": _at(moment)}


def _typed(ref: str, kind: str, role: str, moment: datetime, **extra: Any) -> dict[str, Any]:
    return {"record_type": PROTOCOL_EVENT_RECORD_TYPE, "ref": ref, "kind": kind, "actor": {"role": role, "id": role},
            "data": {}, "occurred_at": _at(moment), **extra}


def _generic(ref: str, kind: str, role: str, moment: datetime) -> dict[str, Any]:
    return {"ref": ref, "kind": kind, "outcome": "success", "actor": {"role": role}, "payload": {},
            "occurred_at": _at(moment)}


class _Sprints:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.unreadable: set[str] = set()

    def add(self, ref: str, *, status: str = "open", cards: list[dict[str, Any]] | None = None) -> None:
        self.rows[ref] = {"ref": ref, "status": status, "cards": cards or [], "audit": {"created_at": _at(CREATED)}}

    def list(self, *, statuses: set[str]) -> list[dict[str, Any]]:
        return [{"ref": row["ref"], "status": row["status"]} for row in self.rows.values() if row["status"] in statuses]

    def show(self, ref: str, *, include_resume_freshness: bool) -> dict[str, Any]:
        if ref in self.unreadable:
            raise TaskError("backend_error", "board store returned an invalid sprint", 1)
        return self.rows[ref]


class _Audit:
    def __init__(self) -> None:
        self.journal: list[dict[str, Any]] = []

    def events(self, *, references: set[str]) -> list[dict[str, Any]]:
        return [event for event in self.journal if event["ref"] in references]


class StalledSprintTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = FakeOwnerEvents()
        self.sprints = _Sprints()
        self.audit = _Audit()
        self.runtime = SimpleNamespace(sprints=self.sprints, audit=self.audit, reader=SimpleNamespace(client=self.store))
        self.payload: dict[str, Any] = {}
        self.sprints.add(SPRINT, cards=[{"ref": "kit-1", "state": "blocked"}])
        self.audit.journal.append(_blocked("kit-1", MOVED))

    def tick(self, at: datetime, *, pause_mode: str = "") -> list[dict[str, Any]]:
        with mock.patch.object(sprint_stall.time, "time", return_value=at.timestamp()):
            return notice_stalled_sprints(self.runtime, self.payload, pause_mode=pause_mode)

    def stalls(self) -> list[Any]:
        return self.store.of_kind("sprint_stalled")

    def observe(self, record: ObserverRecord) -> None:
        put_observers(self.payload, {record.sprint: record})

    def test_one_stall_past_the_threshold_however_many_ticks_see_it(self) -> None:
        self.assertEqual(self.tick(MOVED + timedelta(minutes=29)), [])
        self.assertEqual(self.stalls(), [])

        [outcome] = self.tick(MOVED + timedelta(minutes=31))
        self.tick(MOVED + timedelta(minutes=45))
        self.tick(MOVED + timedelta(hours=3))

        [stall] = self.stalls()
        self.assertEqual((outcome["step"], outcome["action"], outcome["sprint"]), ("sprint-stall", "recorded", SPRINT))
        self.assertEqual((stall.event_class, stall.subject_ref), (STALL, SPRINT))
        self.assertEqual(stall.dedup_key, f"sprint_stalled:{SPRINT}:{_at(MOVED)}")

    def test_a_sprint_that_never_moved_is_quiet_since_its_creation(self) -> None:
        self.audit.journal.clear()
        self.tick(CREATED + THRESHOLD + timedelta(seconds=1))
        [stall] = self.stalls()
        self.assertEqual(stall.dedup_key, f"sprint_stalled:{SPRINT}:{_at(CREATED)}")

    def assert_resets_the_clock(self, event: dict[str, Any]) -> None:
        self.audit.journal.append(event)
        self.assertEqual(self.tick(MOVED + timedelta(minutes=31)), [])
        self.tick(MOVED + timedelta(minutes=56))
        [stall] = self.stalls()
        self.assertEqual(stall.dedup_key, f"sprint_stalled:{SPRINT}:{event['occurred_at']}")

    def test_a_claim_resets_the_clock(self) -> None:
        self.assert_resets_the_clock(_typed(
            "kit-1", "card.started", "dispatcher", MOVED + timedelta(minutes=25),
            transition={"source": "ready", "target": "in_progress"},
        ))

    def test_a_worker_report_resets_the_clock(self) -> None:
        self.assert_resets_the_clock(_typed("kit-1", "card.reported", "worker", MOVED + timedelta(minutes=25)))

    def test_an_observer_decision_resets_the_clock(self) -> None:
        self.assert_resets_the_clock(_typed("kit-1", "card.decided", "observer", MOVED + timedelta(minutes=25)))

    def test_an_observer_resume_resets_the_clock(self) -> None:
        self.assert_resets_the_clock(_generic(SPRINT, "resume_recorded", "observer", MOVED + timedelta(minutes=25)))

    def test_a_dispatcher_vitality_comment_is_not_movement(self) -> None:
        self.audit.journal.append(_generic("kit-1", "commented", "dispatcher", MOVED + timedelta(minutes=25)))
        self.tick(MOVED + timedelta(minutes=31))
        [stall] = self.stalls()
        self.assertEqual(stall.dedup_key, f"sprint_stalled:{SPRINT}:{_at(MOVED)}")

    def test_the_text_names_the_facts_the_secretary_judges_the_stall_by(self) -> None:
        self.sprints.add(SPRINT, cards=[
            {"ref": "kit-1", "state": "blocked"},
            {"ref": "kit-2", "state": "ready"},
            {"ref": "kit-3", "state": "in_progress"},
            {"ref": "kit-4", "state": "done"},
        ])
        idle = datetime(2026, 9, 1, 9, 12, 30, tzinfo=UTC)
        self.observe(ObserverRecord(sprint=SPRINT, state="idle-grace", idle_since=idle.timestamp(),
                                    delivery=ObserverDelivery(wake_attempts=3, wake_failures=1)))
        reason = "no launchable head for codex-high: openai-sub is exhausted"
        self.payload[READY_SKIPS_KEY] = {"kit-2": {"reason": reason, "since": MOVED.timestamp(), "until": 0.0,
                                                    "noticed": False}}

        self.tick(MOVED + timedelta(minutes=47))

        [stall] = self.stalls()
        for fact in (SPRINT, "kit-1 (blocked)", "kit-2 (ready)", "kit-3 (in_progress)", "Blocked: kit-1.",
                     _at(MOVED), "47 minutes", "launch state idle-grace", "idle since 2026-09-01T09:12:30Z",
                     "wake attempts 3", "wake failures 1", f"kit-2: {reason}"):
            self.assertIn(fact, stall.text)
        self.assertNotIn("kit-4", stall.text)

    def test_an_unlaunched_observer_is_named_as_such(self) -> None:
        self.tick(MOVED + timedelta(minutes=31))
        self.assertIn("Observer: the dispatcher holds no launch record.", self.stalls()[0].text)

    def test_movement_settles_the_open_stall_and_a_later_stall_is_a_new_event(self) -> None:
        self.tick(MOVED + timedelta(minutes=31))
        moved_again = MOVED + timedelta(minutes=40)
        self.audit.journal.append(_blocked("kit-1", moved_again))

        [outcome] = self.tick(moved_again + timedelta(minutes=1))

        [first] = self.stalls()
        self.assertEqual(outcome["action"], "settled")
        self.assertIsNotNone(first.read_at)
        self.tick(moved_again + timedelta(minutes=31))
        first, second = self.stalls()
        self.assertIsNone(second.read_at)
        self.assertEqual(second.dedup_key, f"sprint_stalled:{SPRINT}:{_at(moved_again)}")

    def test_a_held_stall_is_settled_when_its_sprint_leaves_open(self) -> None:
        self.tick(MOVED + timedelta(minutes=31))
        self.sprints.rows[SPRINT]["status"] = "closed"

        [outcome] = self.tick(MOVED + timedelta(minutes=40))

        [stall] = self.stalls()
        self.assertEqual((outcome["action"], outcome["sprint"]), ("settled", SPRINT))
        self.assertIsNotNone(stall.read_at)
        self.assertEqual(self.tick(MOVED + timedelta(minutes=50)), [])

    def test_a_closed_or_stopped_sprint_records_nothing(self) -> None:
        for status in ("closed", "stopped"):
            with self.subTest(status=status):
                self.sprints.rows[SPRINT]["status"] = status
                self.assertEqual(self.tick(MOVED + timedelta(hours=2)), [])
                self.assertEqual(self.stalls(), [])

    def test_a_paused_dispatcher_records_nothing(self) -> None:
        self.assertEqual(self.tick(MOVED + timedelta(hours=2), pause_mode="drain"), [])
        self.assertEqual(self.stalls(), [])

    def test_resuming_restarts_the_stall_clock_without_counting_as_movement(self) -> None:
        resumed = MOVED + timedelta(hours=2)
        for mode in ("drain", "freeze"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as root:
                self.store = self.runtime.reader.client = FakeOwnerEvents()
                self.runtime.production_state = production.ProductionState(Path(root))
                self.runtime.pause = ProductionPause(Path(root))
                self.runtime.pause.save({"mode": mode, "since": _at(MOVED)})
                with mock.patch.object(pause_ops, "now_rfc3339", return_value=_at(resumed)):
                    pause_ops.resume(self.runtime, actor="operator")
                self.payload = self.runtime.production_state.load()
                self.assertEqual(self.tick(resumed + THRESHOLD - timedelta(seconds=1)), [])
                [outcome] = self.tick(resumed + THRESHOLD)
                self.assertEqual(outcome["minutes"], 30)
                [stall] = self.stalls()
                self.assertEqual(stall.dedup_key, f"sprint_stalled:{SPRINT}:{_at(MOVED)}")

    def test_a_paused_observer_records_nothing(self) -> None:
        self.observe(ObserverRecord(sprint=SPRINT, state="stopped-by-pause", paused_at=MOVED.timestamp()))
        self.assertEqual(self.tick(MOVED + timedelta(hours=2)), [])
        self.assertEqual(self.stalls(), [])

    def test_an_unreadable_sprint_degrades_naming_the_step_and_the_others_are_still_judged(self) -> None:
        self.sprints.add("sprint:8")
        self.sprints.unreadable.add("sprint:8")

        outcomes = self.tick(MOVED + timedelta(minutes=31))

        degraded = [outcome for outcome in outcomes if outcome["status"] == "degraded"]
        self.assertEqual([(o["step"], o["sprint"]) for o in degraded], [("sprint-stall", "sprint:8")])
        self.assertIn("TaskError", degraded[0]["reason"])
        self.assertEqual([stall.subject_ref for stall in self.stalls()], [SPRINT])

    def test_an_owner_event_store_that_does_not_answer_degrades_the_step(self) -> None:
        self.store.failing = OwnerEventsUnavailable("the board store did not answer an owner event operation")
        [outcome] = self.tick(MOVED + timedelta(minutes=31))
        self.assertEqual((outcome["status"], outcome["step"], outcome["sprint"]), ("degraded", "sprint-stall", SPRINT))
        self.assertIn("did not answer", outcome["reason"])

        self.store.failing = None
        self.tick(MOVED + timedelta(minutes=32))
        self.assertEqual(len(self.stalls()), 1)


class StalledSprintTickTests(unittest.TestCase):
    def test_a_failed_step_degrades_the_tick_and_the_tick_runs_on(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "dispatcher").mkdir()
        host = mock.Mock(spec=CommandHostRuntime)
        host.mode = "real"
        host.committing.side_effect = lambda flush: contextlib.nullcontext()
        sprints = mock.Mock(**{"list.side_effect": TaskError("backend_error", "sprint board did not answer", 1)})
        runtime = SimpleNamespace(
            data_dir=root, owner="unit-test", production_state=production.ProductionState(root), host=host,
            reader=mock.Mock(**{"list.return_value": []}), cleanup=mock.Mock(**{"replay.return_value": []}),
            pause=mock.Mock(**{"summary.return_value": {"paused": False, "mode": ""}}), sprints=sprints,
            owner_inbox=None,
        )
        seams = {
            "attempt_accounting.publish_pending_attempt_usage": [],
            "attempt_accounting.publish_pending_attempt_outcomes": [],
            "observer_fence": {},
            "_reconcile_production": [],
            "_advance_active": ([], [], {}),
            "reconcile_post_merge_watches": [],
            "reconcile_after_merge": [],
            "_reconcile_sprint_budget": [],
            "reconcile_observers": [],
            "_production_claim_ready": None,
            "notice_long_ready_skips": [],
            "reconcile_github_issue_claims": [],
            "reconcile_origin_returns": [],
        }
        patched = {name: self.enterContext(mock.patch("ummanu.dispatch.production." + name, return_value=result))
                   for name, result in seams.items()}

        result = production.production_tick(runtime)

        self.assertEqual(result["status"], "degraded")
        self.assertEqual(
            [(action["step"], action["status"]) for action in result["actions"]], [("sprint-stall", "degraded")]
        )
        self.assertIn("sprint board did not answer", result["actions"][0]["reason"])
        patched["reconcile_origin_returns"].assert_called_once()


if __name__ == "__main__":
    unittest.main()
