"""Shared helpers of the dispatcher runtime suites (`tests/test_dispatcher_*.py`).

`DispatcherRuntimeCase` adds the card, attempt, wait and round helpers those suites drive the
runtime with, on top of `tests.dispatcher_fixtures.DispatcherRuntimeFixture`.
"""

from __future__ import annotations

import contextlib
import io
import os
import shlex
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock

from tests.dispatcher_fixtures import CARD_REF, DispatcherRuntimeFixture, ensure_attempt
from tests.fakes.dispatcher import FakeCatalog, _legacy_unbound_v1_run
from ummanu.board.head_changes import HEAD_CHANGED_KIND, head_changes
from ummanu.board.models import Actor, EntityKind, Event, EventKind
from ummanu.cli import main as task_main
from ummanu.dispatch.helpers import _task_doc_decision
from ummanu.dispatch.host import CommandHostRuntime, _body_file_path
from ummanu.dispatch.production import _budget_event_type
from ummanu.dispatch.state import DispatcherRecord, attempt_request_id as _attempt_request_id
from ummanu.dispatch.tui import provider_progress_for_run
from ummanu.dispatch.types import HostError
from ummanu.dispatch.watchdog import stall_seconds
from ummanu.dispatch.worker_lifecycle import WorkerContinuationStage
from ummanu.head_health import HeadReadiness
from ummanu.projects.contract import ADAPTER_INVALID, ContractVerdict
from ummanu.routing_journal import attempts as routing_attempts
from ummanu.runtime.head import operations as head_ops
from ummanu.sprints import instance_open_sprint_limit
from ummanu.tasks import TaskError, TaskWriter, task_audit_for


class DispatcherRuntimeCase(DispatcherRuntimeFixture):
    """The dispatcher runtime suites' shared helpers over `DispatcherRuntimeFixture`."""

    def unobserved_card(self) -> None:
        """Take the observer away again: the card parks nowhere and its verdicts act at once."""
        self.board.save_metadata(12, {"sprint_ref": ""})
        self.sprints.rows.clear()
        self.board.clear_sprints()

    def chained_heads(self) -> None:
        """Give the codex heads the cross-family chain a canon writes for them, distinct per role.

        Distinct is the point: the reviewer's chain lands somewhere other than the worker's, so a
        transfer of both roles is still two heads. A canon that collapses them is a different case,
        and it has its own test below.
        """
        self.catalog.profiles["codex"] = dict(self.catalog.profiles["codex"], fallback=["claude-opus"])
        self.catalog.profiles["codex-reviewer"] = dict(
            self.catalog.profiles["codex-reviewer"], fallback=["claude-default"]
        )

    def readiness_by_resource(self, dead: dict[str, tuple[str, str]]):
        """Readiness read off the head's own resource, so a test can kill an account, not a head."""

        def readiness(head: str) -> HeadReadiness:
            resource = str(self.catalog.profiles.get(head, {}).get("resource") or "openai-sub")
            status, reason = dead.get(resource, ("ready", "probe succeeded"))
            return HeadReadiness(resource, status, reason, 1.0)

        return readiness

    def card_comments(self) -> list[str]:
        return [comment.get("comment", "") for comment in self.board.comments(12)]

    def append_committed_claim(self, attempt_id: str) -> str:
        request_id = _attempt_request_id(attempt_id, "claim", "ummanu-510")
        event = Event(
            f"evt_{attempt_id}",
            EventKind.CARD_STARTED,
            EntityKind.CARD,
            "ummanu-510",
            Actor("dispatcher", "ummanu-pilot"),
            "claimed by ummanu-510-pilot",
            datetime(2026, 7, 14, tzinfo=UTC),
            source_state="ready",
            target_state="in_progress",
        )
        task_audit_for(self.board).append(request_id, event.to_record(request_id))
        return request_id

    def attempt_id(self) -> str:
        """The attempt id the next tick will run under, opened here so a test can name it up front."""
        payload = self.runtime.production_state.load()
        attempt_id = ensure_attempt(payload, CARD_REF, self.runtime.owner, self.runtime.owner)
        self.runtime.production_state.save(payload)
        return attempt_id

    def audit_events(self) -> list[dict]:
        return task_audit_for(self.board).events()

    def admit_open_sprints(self, *references: str) -> None:
        """Open these sprints on an installation whose setting admits that many."""
        (self.data_dir / "instance.yaml").write_text(
            f"open_sprint_limit: {len(references)}\n",
            encoding="utf-8",
        )
        self.assertEqual(instance_open_sprint_limit(self.data_dir), len(references))
        for reference in references:
            self.sprints.rows[reference] = {"ref": reference, "status": "open"}

    def add_ready_card(
        self, task_id: int, reference: str, *, project: str, sprint: str = "", position: int = 3
    ) -> None:
        self.board.add_card(
            task_id,
            reference,
            state="ready",
            title=reference,
            description="spec",
            position=position,
            created=1720000000,
            project=None,
            metadata={"project": project, "task_type": "code", "slug": reference},
        )
        if sprint:
            self.board.save_metadata(task_id, sprint_ref=sprint)

    def blocking_pilot_card(self, *, sprint: str = "") -> None:
        """Leave the pilot card where the tick blocks it: an active claim no production record owns."""
        self.board.move(12, "in_progress")
        self.board.save_metadata(12,
            {
                "claim": "foreign-worker",
                "resolved_head": "codex",
                "resolved_review_head": "codex-reviewer",
            }
        )
        if sprint:
            self.board.save_metadata(12, sprint_ref=sprint)
        self.runtime.production_state.save(
            {
                "version": 1,
                "mode": "production",
                "phase": "production",
                "owner": "ummanu-pilot",
                "records": {
                    "ummanu-510": {
                        "attempt_id": "production-existing",
                        "claimed_at": 1720000000,
                        "comment_baseline": 0,
                        "handle": "term",
                        "head": "codex",
                        "review_baseline": 0,
                        "review_head": "codex-reviewer",
                        "state": "claimed",
                        "worker": "ummanu-510-pilot",
                        "workspace": str(self.data_dir / "workspaces" / "ummanu-510-pilot"),
                    },
                },
            }
        )

    def _drop_records_and_restart_attempt(self) -> None:
        """A dispatcher that came back without its records: the card is mid-flight on the board and
        the next tick has to adopt it under a fresh attempt id."""
        payload = self.runtime.production_state.load()
        self.runtime.production_state.put_records(payload, {})
        payload["attempt_id"] = "attempt-after-restart"
        self.runtime.production_state.save(payload)

    def _age_launch_intent(self, seconds: float) -> None:
        """Push a stored launch intent back in time, so its grace window has run out."""
        payload = self.runtime.production_state.load()
        payload["records"]["ummanu-510"]["launch_intent"]["at"] -= seconds
        self.runtime.production_state.save(payload)

    def _dead_pid(self) -> int:
        """A pid the kernel has already reaped, for heartbeats that name a gone process."""
        proc = subprocess.Popen(["true"])
        proc.wait()
        return proc.pid

    def _rewind_wait(self, kind: str, seconds: float = 100_000.0) -> None:
        """Age the current wait so the next tick sees it past the watchdog thresholds.

        S1-4: the wait clock alone no longer decides anything, so this ages the vitality
        episode's quiet reference by the same span -- the ceiling tests model a head
        that has genuinely been silent for `seconds`, and the verdict ladder must see
        exactly that silence. An episode still naming a replaced run is rebound to the
        current run first (with its reference reset): it belongs to a dead head, and a
        silence attributed to it must not be spent on the replacement -- but the wait
        being aged here IS the current head's wait, so its episode starts from now and
        ages with the same rewind.
        """
        payload = self.runtime.production_state.load()
        record = payload["records"]["ummanu-510"]
        self.assertTrue(record[f"{kind}_waiting_since"], f"{kind} wait was never stamped")
        record[f"{kind}_waiting_since"] -= seconds
        episode = record.get(f"{kind}_vitality_episode")
        if episode is not None:
            current_run_id = (record.get(f"{kind}_head_run") or {}).get("run_id") or ""
            if current_run_id and episode.get("run_id") != current_run_id:
                # A fresh episode for the current run, starting its quiet at this rewind.
                episode = dict(episode)
                episode["run_id"] = current_run_id
                episode["started_at"] = time.time()
                episode["updated_at"] = time.time()
            # Age only evidence-time fields: the verdict stays what was earned, but
            # its quiet reference moves with the same operator rewind. Since
            # secretary-1543 that reference is `quiet_since` once a report nudge has
            # restarted the clock, so the rewind moves it too -- these tests model a head
            # that really was silent for `seconds`, prompt included.
            for name in ("started_at", "quiet_since", "updated_at"):
                if episode.get(name):
                    episode[name] -= seconds
            # A source's outage is evidence-time too: the same rewind moves when it was
            # first seen dark, or the bounded dark window could never expire in a test.
            episode["unavailable_since"] = {
                name: stamp - seconds for name, stamp in (episode.get("unavailable_since") or {}).items()
            }
            record[f"{kind}_vitality_episode"] = episode
        self.runtime.production_state.save(payload)

    def _remind_quiet_reviewer(self) -> dict:
        """A conversational reviewer whose turn ended with no verdict, aged past the stall."""
        self.host.review_takes_prompts = True
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        self.assertEqual(self.tick()["action"], "waiting-review-verdict")
        self._rewind_wait("review", seconds=stall_seconds("review") + 60)
        return self.tick()

    def _head_changes(self) -> list[dict]:
        return head_changes(self.writer.audit.events("ummanu-510", kind=HEAD_CHANGED_KIND))

    def _kill_recorded_head(self, kind: str) -> str:
        """Leave the role's head dead behind a reaped pid, and hand back its run id."""
        self.host.head_pid = self._dead_pid()
        record = self._record_of()
        run = record.review_head_run if kind == "review" else record.worker_head_run
        leaf = record.review_leaf if kind == "review" else record.worker_leaf
        self.host._write_head_pid(kind, "ummanu-510", head_run=run, leaf=leaf)
        setattr(self.host, f"{kind}_status_result", {"known": True, "live": False, "reason": "missing-terminal"})
        return str(run["run_id"])

    def _stall_worker_wait_to_blocked(self) -> dict:
        """Drive one full stall cycle: wait past the ceiling, respawn, stall again, escalate."""
        for _ in range(5):
            if self.tick().get("action") == "waiting-worker-report":
                break
        else:
            self.fail("card never reached the worker wait")
        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)
        self.assertEqual(self.tick()["action"], "worker-respawned")
        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)
        return self.tick()

    def _stall_worker_wait_to_respawn_failure(self) -> dict:
        """Wait past the ceiling, then fail the respawn itself (the workspace went missing)."""
        for _ in range(5):
            if self.tick().get("action") == "waiting-worker-report":
                break
        else:
            self.fail("card never reached the worker wait")
        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)
        self.host.fail_restart_reason = "rework workspace is missing"
        try:
            return self.tick()
        finally:
            self.host.fail_restart_reason = ""

    def _reach_rework_decision(self, request_id: str) -> None:
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="red",
            body="fix this\nOpen blockers: BLOCKER-fixture",
            request_id=request_id,
        )
        self.assertEqual(self.tick()["to"], "assessment")
        self._decide("rework")

    def _install_legacy_unbound_v1_worker_source(
        self,
        source_patch: dict[str, Any] | None = None,
    ) -> None:
        """Make the retained worker's probe use the real Codex v1 source classifier."""
        payload = self.runtime.production_state.load()
        stored = payload["records"]["ummanu-510"]
        worker_head_run = _legacy_unbound_v1_run(
            stored["worker_head_run"],
            root=self.data_dir / "codex-sessions",
        )
        if source_patch:
            worker_head_run["fanout_policy"]["provider_source"].update(source_patch)
        stored["worker_head_run"] = worker_head_run
        self.runtime.production_state.save(payload)

        def progress(_task, record, _kind) -> dict[str, str]:
            return provider_progress_for_run(head_ops.HeadRun.from_json(record.worker_head_run))

        self.host.provider_progress = progress

    def _parked_record(self) -> dict:
        return self.runtime.production_state.load()["records"]["ummanu-510"]

    def _managed_park_keeps_decision_authority(self, *, reviewed: bool, status: str) -> None:
        from ummanu.dispatch.gate_receipt import AcceptedGreenGate
        from ummanu.tasks import assessment_resolution

        self.start_dispatcher()
        if reviewed:
            self._drive_to_green_verdict()
        else:
            self.board.save_metadata(12, review="skipped")
            self._run_worker_to_validate()
        self.assertEqual(self.tick()["to"], "assessment")
        visit, _decision = assessment_resolution(self.writer.audit.events("ummanu-510"))
        self.sprints.rows["sprint:1031"]["status"] = status
        self.board.add_sprint("sprint:1031", status=status)
        gate = AcceptedGreenGate.accept({}, current_sha=self.host.commit, reviewed_sha="", gate_mode="none", noop=False)
        launches = self.host.calls.count("prepare_worker"), len(self.host.reviews)
        for lost in (False, True):
            with self.subTest(lost=lost):
                if lost:
                    self._drop_records_and_restart_attempt()
                self.assertEqual(self.tick()["action"], "waiting-observer-decision")
                self.assertEqual(self.reader.show("ummanu-510")["state"], "assessment")
                self.assertEqual(assessment_resolution(self.writer.audit.events("ummanu-510")), (visit, None))
                with self.assertRaises(TaskError) as refused:
                    self.writer.admit_release(role="dispatcher", actor="dispatcher", reference="ummanu-510",
                                              decision="", automatic_release=gate)
                self.assertEqual(refused.exception.code, "decision_required")
                with self.assertRaises(TaskError) as refused:
                    self.writer.move(role="dispatcher", actor="dispatcher", reference="ummanu-510", target="done",
                                     reason="automatic release", automatic_release=gate, request_id="unadmitted")
                self.assertEqual(refused.exception.code, "decision_required")
                self.assertEqual(self.host.completed, [])
                self.assertEqual(self.host.torn_down, [])
                self.assertEqual((self.host.calls.count("prepare_worker"), len(self.host.reviews)), launches)

    def _automatic_park_recovery(self, *, reviewed: bool, landed: bool) -> None:
        from ummanu.board.observer_routing import automatic_assessment_origin

        self.start_dispatcher()
        self.unobserved_card()
        if reviewed:
            self._drive_to_green_verdict()
        else:
            self.board.save_metadata(12, review="skipped")
            self._run_worker_to_validate()
        before = self._pilot_record()
        launches = self.host.calls.count("prepare_worker"), len(self.host.reviews)
        move = self.writer.move

        def interrupted(**kwargs):
            if kwargs["target"] == "assessment":
                if landed:
                    move(**kwargs)
                raise OSError("park interrupted")
            return move(**kwargs)

        with mock.patch.object(self.writer, "move", side_effect=interrupted), self.assertRaises(OSError):
            self.tick()
        self.assertEqual(self.host.completed, [])
        self.assertEqual(self.host.torn_down, [])
        if landed:
            self.assertTrue(automatic_assessment_origin(self.writer.audit.events("ummanu-510")))
            self._drop_records_and_restart_attempt()
        else:
            self.assertEqual(self.tick()["to"], "assessment")
            recovered = self._pilot_record()
            self.assertEqual((recovered["attempt_id"], recovered["report_generation"]),
                             (before["attempt_id"], before["report_generation"]))
        with mock.patch.object(self.writer, "decide") as decide:
            self.assertEqual(self.tick()["to"], "done")
        decide.assert_not_called()
        self.assertEqual(self.host.completed, ["ummanu-510"])
        self.assertEqual((self.host.calls.count("prepare_worker"), len(self.host.reviews)), launches)
        entries = [event for event in self.writer.audit.events("ummanu-510")
                   if event.get("kind") == "card.assessed"]
        self.assertEqual(len(entries), 1)

    PARTIAL_REPORT = "## Done\nThe parser.\n\n## Not working\nThe writer.\n\n## Propose to extract\nThe writer.\n"

    def _report_partial(self) -> None:
        """A partial report from a committed checkout, through the command the worker holds."""
        checkout = self.data_dir / "partial-checkout"
        git = ["git", "-C", str(checkout), "-c", "user.name=worker", "-c", "user.email=worker@example.invalid"]
        if not checkout.exists():
            checkout.mkdir()
            subprocess.run([*git, "init", "-q"], check=True, capture_output=True)
            subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "partial"], check=True, capture_output=True)
        self.writer.workspace = checkout
        try:
            self.writer.report(
                role="worker",
                actor="worker",
                reference="ummanu-510",
                kind="partial",
                body=self.PARTIAL_REPORT,
                request_id=self._worker_report_request_id("partial"),
            )
        finally:
            self.writer.workspace = self.data_dir

    def _partial_park_moves(self) -> int:
        return sum(
            "worker report:partial" in (comment.get("body") or "")
            for comment in self.reader.show("ummanu-510")["comments"]
        )

    def _crash_at_the_partial_park_then_recover(self, *, landed: bool) -> None:
        """A tick dies at the park's board move, before or after it commits; the next one parks once."""
        self.start_dispatcher()
        self.tick()
        self._report_partial()
        real_move = self.writer.move

        def die_at_the_park(**kwargs):
            if kwargs.get("target") != "assessment":
                return real_move(**kwargs)
            if landed:
                real_move(**kwargs)
            raise OSError("dispatcher died at the park's board move")

        with mock.patch.object(self.writer, "move", die_at_the_park), self.assertRaises(OSError):
            self.tick()

        self.assertEqual(
            self._parked_record()["worker_continuation"]["stage"],
            WorkerContinuationStage.ASSESSMENT_PENDING.value,
        )
        self.assertEqual(self.reader.show("ummanu-510")["state"], "assessment" if landed else "in_progress")

        recovered = self.tick()

        self.assertEqual(recovered["to"], "assessment")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "assessment")
        self.assertEqual(self._partial_park_moves(), 1)
        self.assertEqual(
            self._parked_record()["worker_continuation"]["stage"],
            WorkerContinuationStage.ASSESSMENT_PARKED.value,
        )
        self.assertEqual(len(self.host.retained_workers), 1)
        self.assertEqual(self.host.reviews, [])

    def _requeue_blocked(self, request_id: str) -> None:
        """The operator returns a Blocked card to Ready, and the next tick claims a new attempt."""
        self.assertEqual(self.reader.show("ummanu-510")["state"], "blocked")
        first_attempt = self.runtime.production_state.load()["attempt_id"]
        self.writer.move(
            role="po",
            actor="operator",
            sprint_override=True,
            sprint_override_reason="the operator moves a card of a reserved project by hand",
            reference="ummanu-510",
            target="ready",
            reason="retry the card",
            request_id=request_id,
        )
        self.assertEqual(self.tick()["status"], "ok")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertNotEqual(self.runtime.production_state.load()["attempt_id"], first_attempt)

    def _move_to_validate(self, request_id: str) -> None:
        """The dispatcher moves the card to Validate on whatever commit it holds, with no worker report."""
        self.writer.move(
            role="dispatcher",
            actor="dispatcher",
            reference="ummanu-510",
            target="validate",
            reason="validate the current commit",
            request_id=request_id,
        )

    def _gate_red_move(self) -> dict:
        return next(
            event
            for event in self.audit_events()
            if "-gate-red-" in event["request_id"]
            and event.get("transition", {}).get("target") == "in_progress"
        )

    TRANSPORT_ERROR = (
        "gate gh api failed: Get "
        '"https://api.github.com/repos/example/sample/commits/d9b1ca7/check-runs": '
        "net/http: TLS handshake timeout"
    )

    def _blocked_reason(self) -> str:
        return self.reader.show("ummanu-510")["comments"][-1]["body"]

    def _drive_to_green_verdict(self) -> None:
        self._run_worker_to_validate()
        self.tick()  # gate green -> review started
        self.writer.verdict(
            role="reviewer",
            actor="reviewer",
            reference="ummanu-510",
            kind="green",
            body="green",
            request_id="review-green",
        )

    def _assert_failed_merge_gate_taxonomy(self, *, release: bool) -> None:
        self.start_dispatcher()
        self._drive_to_green_verdict()
        if release:
            self.assertEqual(self.tick()["to"], "assessment")
            self._decide("accept")
        self.host.gate_results = [HostError("gate backend failed")]
        action = "release-failed-blocked" if release else "merge-gate-blocked"
        attempt = self._pilot_record()["attempt_id"]

        result = self.tick()

        self.assertEqual(result, {
            "status": "blocked", "step": "assessment" if release else "review",
            "pilot_ref": CARD_REF, "reason": "release failed" if release else "merge gate failed",
        })
        request_id = f"dispatcher-{attempt}-{action}-{CARD_REF}"
        terminal = next(event for event in self.audit_events() if event["request_id"] == request_id)
        taxonomy = terminal["data"]["terminal_taxonomy"]
        self.assertEqual(taxonomy["blocked_reason"], "gate")
        self.assertEqual(taxonomy["budget_class"], "blocked")
        self.assertEqual(_budget_event_type(terminal), "blocked")
        canon = self.writer.board_host.canon
        outcomes = canon.attempt_outcome_occurrences(ref=CARD_REF)
        self.assertEqual(len(outcomes), 1)
        self.assertFalse(outcomes[0].pending)
        outcome = outcomes[0].event
        self.assertEqual(outcome.data["blocked_reason"], "gate")
        self.assertEqual(outcome.data["terminal_state"], "blocked")
        effect = canon.event(request_id)
        self.assertEqual(outcome.data["source_event_ids"]["effect"], effect.event_id)
        self.assertEqual(effect.data["terminal_taxonomy"], taxonomy)
        self.assertEqual(self.host.completed, [])
        self.assertEqual(self.host.torn_down, [])

    def routing_history(self) -> list:
        return routing_attempts(task_audit_for(self.board).events("ummanu-510", kind="routing"))

    def _record_json(self) -> dict:
        return self.runtime.production_state.load()["records"]["ummanu-510"]

    # secretary-1401: a reviewer that cannot be started over a green candidate is an
    # infrastructure-stage failure, not a verdict. This test used to assert that the first such
    # failure blocked the card and dropped its record; in sprint:1300 that recovery returned the
    # card to Ready and relaunched the worker, which repeated the whole suite and the live
    # benchmark for a new SHA. The card keeps its evidence and retries the reviewer now, and only
    # the ceiling below still blocks.
    def _bound_review_infra_retries(self, limit: int) -> int:
        """Pin the infrastructure-hold bound for this test, so assertions do not ride on the default."""
        patch = mock.patch.dict(os.environ, {"UMMANU_REVIEW_INFRA_RETRY_ATTEMPTS": str(limit)})
        patch.start()
        self.addCleanup(patch.stop)
        return limit

    def _record_of(self, ref: str = "ummanu-510") -> DispatcherRecord:
        return self.runtime.production_state.records(self.runtime.production_state.load())[ref]

    def _blocked_transition(self, ref: str = "ummanu-510") -> dict:
        """The transition event of the block this tick wrote, with the durable action token in it."""
        blocked = [
            event
            for event in self.audit_events()
            if event.get("record_type") == "board.protocol_event"
            and event.get("transition", {}).get("target") == "blocked"
            and str(event.get("ref") or "").endswith(ref)
        ]
        self.assertTrue(blocked, "no blocked transition was written")
        return blocked[-1]

    def _refused_contract(self, shape: str) -> str:
        """Make this card's registered project one nobody can broad-check, and say why.

        The board state at the moment the preflight is asked is recorded too: that is the property
        AC1 is about, and the only way to see it from outside is to look while the question is
        being answered.
        """
        message = f"adapter 'ummanu' is unusable for this project ({shape})"
        self.catalog.broad_check_state = ContractVerdict.as_refused(shape, "ummanu", message)
        self._watch_the_preflight()
        return message

    def _watch_the_preflight(self) -> None:
        """Record what the board and the host looked like each time the verdict was asked for."""
        self.asked_while = []
        self.catalog.broad_check_probe = lambda project: self.asked_while.append(
            (project, self.reader.show(CARD_REF)["state"], list(self.host.calls))
        )

    def _events_between_claim_and_block(self) -> list[dict]:
        """Everything the audit recorded strictly between this card's claim and its block."""
        events = self.audit_events()
        targets = [
            index
            for index, event in enumerate(events)
            if event.get("record_type") == "board.protocol_event"
            and (event.get("transition") or {}).get("target") in ("in_progress", "blocked")
            and str(event.get("ref") or "").endswith(CARD_REF)
        ]
        self.assertEqual(len(targets), 2, "the card was claimed once and blocked once")
        return events[targets[0] + 1 : targets[1]]

    def _preflight_blocked(self, shape: str = ADAPTER_INVALID) -> dict:
        self._refused_contract(shape)
        self.start_dispatcher()
        return self.tick()

    def _reviewer_red_request_id(self) -> str:
        """The red request-id the dispatcher actually hands the reviewer, taken from the prompt
        it renders rather than recomputed here."""
        record = self.runtime.production_state.load()["records"]["ummanu-510"]
        prompt = CommandHostRuntime(
            FakeCatalog(),
            self.data_dir,
            mode="noop",  # type: ignore[arg-type]
        )._review_prompt(
            self.reader.show("ummanu-510"),
            record["attempt_id"],
            int(record["review_baseline"]),
        )
        line = next(line for line in prompt.splitlines() if "--kind red" in line)
        return line.split("--request-id ", 1)[1].split()[0]

    def _unobserved_card_in_progress(self) -> None:
        """A claimed card whose sprint has nobody to decide for it, worker up and running."""
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self.unobserved_card()
        self.tick()

    def _red_round(self, index: int, body: str = "fix the hermetic test") -> dict:
        """Complete a fresh-SHA worker round and return the tick that consumes its RED review."""
        self.host.commit = f"round{index}-c0ffee1234"
        self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="done",
            request_id=self._worker_report_request_id(),
        )
        self.assertEqual(self.tick()["to"], "ci")
        self.assertEqual(self.tick()["action"], "review-started")
        self._review_red(f"review-red-{index}", body=body)
        return self.tick()

    def _return_to_ready(self, request_id: str) -> None:
        self.writer.move(
            role="po", actor="operator", reference="ummanu-510", target="ready",
            reason="the blocker is resolved", sprint_override=True,
            sprint_override_reason="the PO returns the card from Blocked", request_id=request_id,
        )

    def _decision_instruction(self) -> str:
        return self._task_document().split("## Observer rework decision to follow", 1)[1].split("\n## ", 1)[0]

    def _run_handed_command(self, line: str) -> tuple[list[str], int, str]:
        """Run one head-visible report/verdict line through the CLI, as the head would.

        Only the writer's workspace is pinned (the done gate would otherwise read this repo's own
        checkout); the argument vector, the body-file read and the protocol write are the real ones.
        """
        tokens = shlex.split(line)
        argv = tokens[tokens.index("ummanu") + 1:]
        errors = io.StringIO()
        with (
            mock.patch("ummanu.task_commands.card_client", return_value=self.board),
            mock.patch(
                "ummanu.tasks.TaskWriter",
                lambda client, data_dir: TaskWriter(client, data_dir=data_dir, workspace=self.data_dir),
            ),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(errors),
        ):
            code = task_main([*argv, "--instance", str(self.data_dir), "--data-dir", str(self.data_dir)])
        return argv, code, errors.getvalue()

    def _document_decision(self) -> str:
        """What the worker in the checkout was told to follow, read out of its own TASK.md."""
        return _task_doc_decision(self._pilot_record()["workspace"])

    def _post_raw_comment(self, marker: str, body: str) -> None:
        """A comment the writer's own guards would not allow, straight onto the board.

        `decide` refuses a decision on a card that is not in Assessment, so a newer decision
        comment on a running round cannot be written through the protocol. It is exactly what a
        document built from "the most recent decision comment" would pick up, which is the defect
        this record exists to close, so the board is given one directly.
        """
        self.board.call("createComment", task_id=12, content=f"[{marker}]\n{body}")

    def _drive_red_round(self, index: int, findings: str, decision: str) -> dict:
        """One full round: worker reports, review goes red, the observer decides rework."""
        self.host.commit = f"round{index}-c0ffee1234"
        self._report_done(f"round {index}")
        self.assertEqual(self.tick()["to"], "ci")
        self.tick()
        self._review_red(body=findings)
        return self._park_and_decide("rework", reason=decision, request_id=f"decision-rework-{index}")

    def _vitality_audit_comments(self) -> list[str]:
        """The durable dispatcher comments the vitality reduction has written so far."""
        return [
            comment.get("body") or ""
            for comment in self.reader.show("ummanu-510").get("comments", [])
            if "Vitality" in (comment.get("body") or "")
        ]

    def _report_nudge(self) -> dict:
        return self._pilot_record().get("worker_report_nudge") or {}

    def _round_body_file(self, generation: int) -> Path:
        return Path(_body_file_path(self.data_dir, "report", CARD_REF, generation))
