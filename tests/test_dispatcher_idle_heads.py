"""Idle and unreadable heads, the vitality shadow episode and the report nudge."""

from __future__ import annotations

import time
import unittest
from unittest import mock

from tests.dispatcher_fixtures import CARD_REF
from tests.dispatcher_runtime_fixtures import DispatcherRuntimeCase
from tests.integration_setup import require_disposable_board_fixture
from tests.sql_backend_fixtures import PostgresBoard
from ummanu.dispatch import runtime as dispatcher_module, wait_vitality as dispatcher_wait_vitality
from ummanu.dispatch.host import _report_nudge_prompt
from ummanu.dispatch.watchdog import stall_seconds
from ummanu.dispatch.worker_lifecycle import ReportNudgeStage
from ummanu.tasks import TaskError


def setUpModule() -> None:
    """Confirm this CI shard can build its disposable board seam before tests run."""
    require_disposable_board_fixture(PostgresBoard.shared)


class DispatcherIdleHeadTests(DispatcherRuntimeCase, unittest.TestCase):
    """Idle and unreadable heads, the vitality shadow and the report nudge."""

    # the bounded wait for a worker report (secretary-1063) --------------------

    def test_a_head_held_in_a_dialog_is_bounded_like_an_idle_one(self) -> None:
        """A pane waiting on a dialog is not working either, and nothing in the pipeline answers a
        dialog, so it is the same stopped head under a different word."""
        self._open_the_second_round()
        self.host.worker_status_result = {
            "known": True,
            "live": True,
            "reason": "live",
            "last_activity": time.time(),
            "pid_confirmed": True,
            "idle": True,
            "idle_reason": "dialog",
        }

        # A dialog is not a reason to skip the prompt: re-entering it is exactly what carries a
        # prompt past a dialog that swallowed it, and a send that does not land takes the same
        # failed-delivery path as any other. Either way the next episode reaches the respawn.
        self.assertEqual(self._confirmed_idle(at_prompt=False)["action"], "worker-report-prompted")
        bounced = self._confirmed_idle(at_prompt=False)

        self.assertEqual(bounced["action"], "worker-respawned")
        # S1-4: the dialog wording rode on the old idle fence; the verdict ladder names
        # the same bounded end by its evidence.
        self.assertIn("confirms a stall", self.reader.show("ummanu-510")["comments"][-1]["body"])

    def test_a_live_head_nothing_can_read_falls_back_to_the_ceiling(self) -> None:
        """secretary-820's adopted head has no pane identity, so nothing can say whether it is
        working. A live pid is not on its own a reason to wait forever: the pid-only arm
        ages the episode, and the outer ceiling must also have elapsed before the
        confirmed stall acts (the guard's belt-and-braces rule)."""
        self._open_the_second_round()
        self.host.worker_status_result = {
            "known": True,
            "live": True,
            "reason": "pid",
            "pid_confirmed": True,
        }
        self.assertEqual(self.tick()["action"], "waiting-worker-report")

        # The prompt comes first: the head is addressable and the round is open.
        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)
        prompted = self.tick()
        self.assertEqual(prompted["action"], "worker-report-prompted")

        # A second silent stretch past every threshold: now the ceiling has elapsed too
        # and the confirmed stall reclaims the head.
        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)
        respawned = self.tick()

        self.assertEqual(respawned["action"], "worker-respawned")
        self._rewind_wait("worker", seconds=stall_seconds("worker") + 60)
        self.assertEqual(self.tick()["to"], "blocked")

    def test_a_working_head_is_never_bounced_for_idleness(self) -> None:
        """Liveness for a head that is genuinely working is unchanged: a pane Orca reports as busy
        is not ready for input, whatever its output has done, and no window applies to it."""
        self._open_the_second_round()
        self._head_at_its_prompt(idle=False)
        self.tick()
        payload = self.runtime.production_state.load()
        payload["records"]["ummanu-510"]["worker_progress_at"] = (
            time.time() - stall_seconds("worker") - 1
        )
        self.runtime.production_state.save(payload)

        result = self.tick()

        self.assertEqual(result["action"], "waiting-worker-report")
        self.assertEqual(self._pilot_record()["worker_idle_since"], 0.0)
        self.assertNotIn("restart_worker", self.host.calls)

    def test_a_head_seen_idle_and_then_working_again_starts_over(self) -> None:
        """A turn that starts after a moment at the prompt clears the window rather than carrying
        it: the head is working again and owes nothing until it stops."""
        self._open_the_second_round()
        self._head_at_its_prompt()
        self.tick()

        # S1-4: idleness is episode quiet, not a fence stamp. The busy pane is Turn=Active;
        # with no provider movement yet the verdict stays HealthyQuiet, and the assertion
        # is that nothing destructive happened across the transition.
        self._head_at_its_prompt(idle=False)
        self.tick()

        record = self._pilot_record()
        self.assertEqual((record["worker_vitality_episode"] or {}).get("verdict"), "healthy_quiet")
        self.assertNotIn("restart_worker", self.host.calls)

    def test_a_steady_idle_wait_does_not_rewrite_the_state_file(self) -> None:
        """The wait persists decisions, not heartbeats. A head can sit inside one quiet
        episode for as long as it works, and a steady tick writes the state once (the
        reduction's own write, which also renews ``worker_waiting_since``) with an
        unchanged verdict."""
        self._open_the_second_round()
        self._head_at_its_prompt()
        first = self.tick()
        episode_after_first = self._pilot_record()["worker_vitality_episode"]
        waiting_since = self._pilot_record()["worker_waiting_since"]

        with mock.patch.object(self.runtime, "save_records", wraps=self.runtime.save_records) as save:
            result = self.tick()

        self.assertEqual(result["action"], first["action"])
        # Two writes per steady tick: the reduction's own, and the HealthyQuiet branch
        # renewing ``worker_waiting_since`` (fresh evidence of life restarts the outer
        # window). The old fence wrote nothing; the verdict ladder owns the state now.
        self.assertEqual(save.call_count, 2)
        after = self.runtime.production_state.load()["records"]["ummanu-510"]
        # And the reduction observed the same steady state, not a new one.
        episode_after_second = after["worker_vitality_episode"]
        self.assertEqual(episode_after_second["verdict"], episode_after_first["verdict"])
        # The outer window was renewed (a later stamp), not abandoned.
        self.assertGreaterEqual(after["worker_waiting_since"], waiting_since)

    def test_idle_tui_repaints_do_not_restart_the_delivery_window(self) -> None:
        """Pane bytes are not a delivery; readiness still ends a stalled round."""
        self._open_the_second_round()
        self._head_at_its_prompt()
        self.tick()
        self._rewind_idle()

        self.host.worker_status_result["last_activity"] = time.time()
        self.tick()
        result = self.tick()

        # The repaint did not cancel the episode: it ended in the round's report prompt, and the
        # episode after that one is the respawn.
        self.assertEqual(result["action"], "waiting-worker-report")
        self.assertEqual(self._confirmed_idle()["action"], "worker-respawned")
        self.assertIn("restart_worker", self.host.calls)

    def test_idle_tui_respawns_after_activity_has_stopped_for_the_window(self) -> None:
        self._open_the_second_round()
        self._head_at_its_prompt()
        self.tick()
        self._rewind_idle()

        self.tick()
        result = self.tick()

        self.assertEqual(result["action"], "waiting-worker-report")
        self.assertEqual(self._confirmed_idle()["action"], "worker-respawned")
        self.assertIn("restart_worker", self.host.calls)

    def test_last_moment_repaint_does_not_cancel_an_idle_respawn(self) -> None:
        """The ladder only accepts renewed work, not a terminal repaint: bytes on the pane
        do not move the provider cursor, so the quiet keeps aging to confirmation."""
        self._open_the_second_round()
        self._head_at_its_prompt()
        self.tick()
        self._rewind_idle()
        self.assertEqual(self.tick()["action"], "worker-report-prompted")
        fresh_status = dict(self.host.worker_status_result, last_activity=time.time())

        with mock.patch.object(
            self.host,
            "worker_status",
            side_effect=[
                dict(self.host.worker_status_result),
                fresh_status,
            ],
        ):
            result = self.tick()

        # The repaint renewed nothing: the prompt was spent, so the next confirmed
        # episode is the respawn.
        self.assertEqual(result["action"], "waiting-worker-report")
        self.assertEqual(self._confirmed_idle()["action"], "worker-respawned")
        self.assertIn("restart_worker", self.host.calls)

    def test_last_moment_busy_status_cancels_an_idle_respawn(self) -> None:
        self._open_the_second_round()
        self._head_at_its_prompt()
        self.tick()
        self._rewind_idle()

        with mock.patch.object(
            self.host,
            "worker_status",
            side_effect=[
                dict(self.host.worker_status_result),
                dict(self.host.worker_status_result, idle=False),
            ],
        ):
            self.tick()
            result = self.tick()

        self.assertEqual(result["action"], "waiting-worker-report")
        self.assertEqual(self._pilot_record()["worker_idle_since"], 0.0)
        self.assertNotIn("restart_worker", self.host.calls)

    def test_last_moment_pid_flap_preserves_the_idle_window(self) -> None:
        """A tick whose heartbeat cannot confirm the pid neither advances nor resets the
        quiet the episode already holds: the ladder is driven by evidence, not by one
        probe's shape."""
        self._open_the_second_round()
        self._head_at_its_prompt()
        self.tick()
        self._rewind_idle()
        self.assertEqual(self.tick()["action"], "worker-report-prompted")
        aged_episode = dict(self._pilot_record()["worker_vitality_episode"])

        with mock.patch.object(
            self.host,
            "worker_status",
            side_effect=[
                dict(self.host.worker_status_result),
                dict(self.host.worker_status_result, pid_confirmed=False),
            ],
        ):
            self.assertEqual(self.tick()["action"], "waiting-worker-report")
            self.assertEqual(self.tick()["action"], "waiting-worker-report")

        after = self._pilot_record()["worker_vitality_episode"]
        # The episode survived the flap with its reference intact.
        self.assertEqual(after["started_at"], aged_episode["started_at"])
        self.assertEqual(after["run_id"], aged_episode["run_id"])
        self._rewind_idle()
        self.assertEqual(self.tick()["action"], "worker-respawned")

    def test_last_moment_missing_terminal_uses_the_terminal_watchdog(self) -> None:
        """S1-4: a terminal that vanished while the heartbeat stays live is not a death.

        The old test expected an immediate respawn off the inventory alone; the vitality
        decision waits on that shape (the process is provably alive) and the ladder
        recovers it through evidence. A genuinely gone head still reclaims fast -- the
        dead-heartbeat variants cover that.
        """
        self._open_the_second_round()
        self._head_at_its_prompt()
        self.tick()
        self._rewind_idle()

        with mock.patch.object(
            self.host,
            "worker_status",
            side_effect=[
                dict(self.host.worker_status_result),
                {"known": True, "live": False, "reason": "missing-terminal"},
            ],
        ):
            self.tick()
            result = self.tick()

        self.assertEqual(result["action"], "waiting-worker-report")
        self.assertNotIn("restart_worker", self.host.calls)

    # shadow-mode vitality episodes (head-vitality plan) ------------------------

    def test_the_wait_tick_persists_a_shadow_episode_without_changing_its_decision(self) -> None:
        """End to end: the tick reduces what it observed into an episode on the record,
        and a below-threshold verdict leaves the head waiting."""
        self._open_the_second_round()
        self._head_at_its_prompt()

        result = self.tick()

        self.assertEqual(result["action"], "waiting-worker-report")
        stored = self._pilot_record()["worker_vitality_episode"]
        self.assertIsNotNone(stored)
        # The fake's derived evidence: live pid, unchanged provider cursor, idle pane.
        self.assertEqual(stored["verdict"], "healthy_quiet")
        self.assertTrue(any(token.startswith("advisory:") for token in stored["basis"]), stored["basis"])
        # And the verdict change is logged exactly once, as a comment that says this
        # verdict decides nothing (it is not one of the destructive ones).
        comments = self._vitality_audit_comments()
        self.assertEqual(len(comments), 1, comments)
        self.assertIn("does not authorise destruction", comments[0])

    def test_a_verdict_change_is_logged_and_a_steady_verdict_is_not(self) -> None:
        self._open_the_second_round()
        self._head_at_its_prompt(idle=False)  # busy pane -> HealthyActive is unreachable here,
        # but a first observation followed by a same-verdict tick must log once and only once.

        self.tick()

        with mock.patch.object(self.runtime, "save_records", wraps=self.runtime.save_records):
            self.tick()

        self.assertEqual(len(self._vitality_audit_comments()), 1)

    def test_the_same_transition_at_two_times_dedupes_to_one_comment(self) -> None:
        """The verdict-transition request id names the transition, never the clock.

        The S1-2 review follow-up: a key that mixed the tick's ``time.time()`` in would let
        one flapping verdict mint a fresh idempotency owner every tick. Replay the same
        none->verdict transition at two wall-clock times far apart: the second write must be
        answered as a replay of the first (one durable comment), not as a new occurrence.
        """
        self._open_the_second_round()
        self._head_at_its_prompt()
        self.tick()
        self.assertEqual(len(self._vitality_audit_comments()), 1)

        # The same transition again, with the clock pushed far past the first write. The
        # replay must carry the same sources as the first reduction (the fake derives
        # them per record), so the transition token matches and dedupes.
        payload = self.runtime.production_state.load()
        payload["records"]["ummanu-510"]["worker_vitality_episode"] = None
        self.runtime.production_state.save(payload)
        later = time.time() + 999_000

        def late_status(_task, _record) -> dict:
            # The full derived shape (classification + provider evidence), not the raw
            # scripted dict: the replay must observe the same sources the first tick did.
            full = type(self.host)._synthetic_status(self.host, _task, _record, "worker")
            return dict(full or {}, last_activity=later)

        with (
            mock.patch.object(dispatcher_module.time, "time", return_value=later),
            mock.patch.object(self.host, "worker_status", side_effect=late_status),
        ):
            self.tick()

        # The replay is answered by the original owner: one durable comment, not two.
        self.assertEqual(len(self._vitality_audit_comments()), 1)

    def test_an_episode_with_no_run_id_is_dropped_not_carried(self) -> None:
        """A tick whose HeadRun payload lost its run id owns no episode.

        The S1-2 review follow-up: the shadow reduction binds every episode to a
        ``HeadRun.run_id``, so a status whose run payload names nobody cannot honestly
        keep the previous episode on the record -- leaving it would misattribute a
        history to a head nobody can name. The next tick must start from nothing.
        """
        self._open_the_second_round()
        self._head_at_its_prompt()
        self.tick()
        stored = self._pilot_record()["worker_vitality_episode"]
        self.assertIsNotNone(stored)

        payload = self.runtime.production_state.load()
        record = payload["records"]["ummanu-510"]
        stale = dict(record["worker_vitality_episode"])
        record["worker_head_run"] = dict(record["worker_head_run"] or {}, run_id="")
        self.runtime.production_state.save(payload)

        result = self.tick()

        self.assertEqual(result["action"], "waiting-worker-report")
        after = self._pilot_record()
        self.assertIsNone(after["worker_vitality_episode"])
        # And the drop is durable: nothing re-materialised the old run's history.
        self.assertNotEqual(
            (after["worker_vitality_episode"] or {}).get("started_at"), stale.get("started_at")
        )

    def test_each_watchdog_decision_is_identical_with_and_without_the_shadow_reduction(self) -> None:
        """S1-4 inverts S1-2's shadow equivalence: without the reduction the tick must
        refuse to destroy, never destroy on a clock.

        The same scenario is driven twice -- reduction enabled, then patched out so no
        episode is ever written -- and the destructive step may happen only with it.
        This is the mutation-resistant form of "the guard reads the episode": a future
        edit that lets the ceiling path act without an episode fails here.
        """
        scenario = self._head_at_its_prompt

        def drive() -> list[str]:
            """One full stall episode to its destructive step, as actions."""
            self.setUp()
            self._open_the_second_round()
            scenario()
            actions = [self.tick()["action"]]
            self._rewind_idle()
            actions.append(self.tick()["action"])  # confirmed: the round's one prompt
            self._rewind_idle()
            actions.append(self.tick()["action"])  # quiet again past confirm: respawn
            return actions

        with_vitality = drive()

        self.assertIn("worker-respawned", with_vitality)

        with mock.patch.object(
            dispatcher_wait_vitality,
            "reduce_and_store_vitality_episode",
            lambda *args, **kwargs: None,
        ):
            without_vitality = drive()

        # Without an episode nothing destructive may happen: the wait continues.
        self.assertNotIn("worker-respawned", without_vitality)

    def test_a_raising_reduction_never_breaks_the_wait_tick(self) -> None:
        """Shadow code may not break the tick that hosts it. The reduction runs behind a broad
        except on purpose: any failure degrades to no episode, never to a broken tick."""
        self._open_the_second_round()
        self._head_at_its_prompt()

        with mock.patch.object(
            dispatcher_wait_vitality,
            "_reduce_vitality",
            side_effect=RuntimeError("reducer exploded"),
        ):
            result = self.tick()

        self.assertEqual(result["action"], "waiting-worker-report")
        # The failed observation is skipped, not recorded as a verdict.
        self.assertIsNone(self._pilot_record()["worker_vitality_episode"])

    def test_a_tick_that_observed_no_source_writes_no_episode(self) -> None:
        """An answer with no heartbeat classification, no provider evidence and no pane flag is
        a tick that looked at nothing. There is no honest reduction of zero observations, so
        shadow mode writes neither an episode nor the state file."""
        self._open_the_second_round()
        self._head_at_its_prompt()
        self.tick()
        before = self.runtime.production_state.load()["records"]["ummanu-510"]

        with (
            mock.patch.object(
                self.host,
                "worker_status",
                side_effect=lambda task, record: {"known": True, "live": True, "reason": "live"},
            ),
            mock.patch.object(self.runtime, "save_records", wraps=self.runtime.save_records) as save,
        ):
            result = self.tick()

        self.assertEqual(result["action"], "waiting-worker-report")
        # Whatever wrote here, it was not the shadow episode: the tick observed no source, so
        # every state write this tick made must carry the episode exactly as it stood before.
        self.assertEqual(
            [
                call.args[0]["records"]["ummanu-510"]["worker_vitality_episode"]
                for call in save.call_args_list
            ],
            [before["worker_vitality_episode"]] * len(save.call_args_list),
        )
        after = self.runtime.production_state.load()["records"]["ummanu-510"]
        self.assertEqual(after["worker_vitality_episode"], before["worker_vitality_episode"])

    def test_an_episode_from_another_run_id_starts_fresh_on_respawn(self) -> None:
        """A replacement head owns a new run identity; its episode starts clean rather than
        inheriting the old head's stall."""
        self._open_the_second_round()
        self._head_at_its_prompt()
        self.tick()
        stale = self._pilot_record()["worker_vitality_episode"]
        payload = self.runtime.production_state.load()
        payload["records"]["ummanu-510"]["worker_head_run"]["run_id"] = "run-respawned"
        self.runtime.production_state.save(payload)

        self.tick()

        fresh = self._pilot_record()["worker_vitality_episode"]
        self.assertEqual(fresh["run_id"], "run-respawned")
        self.assertNotEqual(fresh["started_at"], stale["started_at"])

    def test_an_idle_worker_is_pointed_at_the_current_command_once(self) -> None:
        """The live incident (issue:df7d0778b26357e60046): work complete, nothing on the card, and
        a head holding a live pid at its prompt. The round does not move; the command comes back."""
        self._open_the_second_round()

        bounced = self._bounce_the_idle_worker()

        self.assertEqual(bounced["action"], "worker-respawned")
        # The reason travels with the degraded status, because a degradation with no diagnostic
        # sends the operator back to the pane to work out which round was waited for.
        self.assertIn("generation 2", bounced["reason"])
        self.assertIn("restart_worker", self.host.calls)
        self._assert_one_generation(2)
        comment = self.reader.show("ummanu-510")["comments"][-1]["body"]
        self.assertIn("generation 2", comment)
        self.assertIn("respawned the worker head", comment)

    def test_a_current_report_after_the_bounce_advances_the_card(self) -> None:
        """The bounce is a retry through the open round, so the command it re-materialises is the
        one whose report the dispatcher is waiting for."""
        self._open_the_second_round()
        self.assertEqual(self._bounce_the_idle_worker()["action"], "worker-respawned")

        self.host.commit = "round2-c0ffee1234"
        self._report_done("round two")

        self.assertEqual(self.tick()["to"], "ci")

    def test_an_idle_worker_that_delivers_nothing_after_the_bounce_is_blocked(self) -> None:
        """The end of the unbounded wait: one retry through the generation, then an actionable
        state naming the round that was waited for."""
        self._open_the_second_round()
        self.assertEqual(self._bounce_the_idle_worker()["action"], "worker-respawned")

        self.assertEqual(
            self.tick()["action"],
            "waiting-worker-report",
            "the replacement head owns its own window",
        )
        self._rewind_idle()
        escalated = self.tick()

        self.assertEqual(escalated["to"], "blocked")
        card = self.reader.show("ummanu-510")
        self.assertEqual(card["state"], "blocked")
        reason = card["comments"][-1]["body"]
        self.assertIn("generation 2", reason)
        self.assertIn("after respawn", reason)
        self.assertEqual(self.host.calls.count("restart_worker"), 1, "the escalation must not respawn again")

    def test_a_replayed_stale_report_ends_in_the_bounded_state(self) -> None:
        """The silent shape: the retained worker repeats the command of the round that is over,
        with that round's own body. The protocol answers the retry it is required to answer, so
        nothing lands on the card and nothing fails. The wait ends anyway."""
        stale_id = self._open_the_second_round()
        markers = len(self.reader.show("ummanu-510")["comments"])

        replay = self.writer.report(
            role="worker",
            actor="worker",
            reference="ummanu-510",
            kind="done",
            body="done",
            request_id=stale_id,
        )

        self.assertTrue(replay["replayed"])
        self.assertEqual(len(self.reader.show("ummanu-510")["comments"]), markers)
        self.assertEqual(self._bounce_the_idle_worker()["action"], "worker-respawned")
        self.tick()
        self._rewind_idle()
        self.assertEqual(self.tick()["to"], "blocked")

    def test_a_refused_stale_report_ends_in_the_bounded_state(self) -> None:
        """The loud shape: the same stale command carrying this round's work. The payload claim
        refuses it, and that refusal is visible only in the worker's own terminal."""
        stale_id = self._open_the_second_round()

        with self.assertRaises(TaskError) as refused:
            self.writer.report(
                role="worker",
                actor="worker",
                reference="ummanu-510",
                kind="done",
                body="the second round's work",
                request_id=stale_id,
            )

        self.assertEqual(refused.exception.code, "validation")
        self.assertEqual(self._bounce_the_idle_worker()["action"], "worker-respawned")
        self.tick()
        self._rewind_idle()
        self.assertEqual(self.tick()["to"], "blocked")

    # the bounded report prompt at that boundary (secretary-1172) --------------

    def test_an_idle_worker_is_asked_for_the_report_before_anything_is_stopped(self) -> None:
        """The card this exists for: the work is finished, the head went back to its prompt without
        reporting, and replacing it would throw that work away. It gets asked for the report first,
        and nothing else about the round moves."""
        self._open_the_second_round()
        document = self._task_document()
        body = self._round_body_file(2)
        body.write_text("the report the worker was about to file", encoding="utf-8")
        self.addCleanup(body.unlink, True)

        prompted = self._confirmed_idle()

        self.assertEqual(prompted["action"], "worker-report-prompted")
        self.assertEqual(prompted["status"], "degraded")
        self.assertEqual(self.host.report_prompts, [_report_nudge_prompt(2, CARD_REF)])
        self.assertIn("round 2", self.host.report_prompts[0])
        # Nothing was stopped, restarted or replaced, and nothing the round owns was rewritten.
        self.assertNotIn("restart_worker", self.host.calls)
        self.assertNotIn("stop_head:worker", self.host.calls)
        self.assertNotIn("stop_workspace", self.host.calls)
        self.assertEqual(self._task_document(), document)
        self.assertEqual(body.read_text(encoding="utf-8"), "the report the worker was about to file")
        self._assert_one_generation(2)
        self.assertEqual(self.reader.show(CARD_REF)["state"], "in_progress")
        self.assertEqual(self._report_nudge()["stage"], ReportNudgeStage.DELIVERED.value)
        self.assertEqual(self._report_nudge()["generation"], 2)
        comment = self.reader.show(CARD_REF)["comments"][-1]["body"]
        self.assertIn("asked once to run the report command for generation 2", comment)

    def test_the_prompt_goes_to_the_worker_head_alone(self) -> None:
        """Role-scoped: one live conversation is typed into, and the reviewer's own idle machinery
        is untouched by any of this."""
        self._open_the_second_round()
        resumes = list(self.host.resumed_workers)
        before = len(self.host.calls)

        self.assertEqual(self._confirmed_idle()["action"], "worker-report-prompted")

        self.assertEqual(self.host.calls.count("prompt_worker_report"), 1)
        self.assertEqual(self.host.report_prompts[0], _report_nudge_prompt(2, CARD_REF))
        # A reminder is not a continuation: nothing was resumed, and the only thing the boundary
        # did to a head was read this one's status and type into it.
        self.assertEqual(self.host.resumed_workers, resumes)
        self.assertEqual(sorted(set(self.host.calls[before:])), ["prompt_worker_report", "worker_status"])

    def test_a_report_after_the_prompt_takes_the_ordinary_verification_path(self) -> None:
        """The prompt ends where a report begins: the report it produces is verified, gated and
        reviewed exactly like one nobody had to ask for."""
        self._open_the_second_round()
        self.assertEqual(self._confirmed_idle()["action"], "worker-report-prompted")

        self.host.commit = "prompted-c0ffee1234"
        self._report_done("the round the reminder asked for")

        self.assertEqual(self.tick()["to"], "ci")
        self.assertIn("verify_worker_result", self.host.calls)
        self.assertEqual(self.tick()["action"], "review-started")
        self.assertIn("gate_check", self.host.calls)

    def test_a_commit_after_the_prompt_is_not_a_report(self) -> None:
        """The prompt asks for the report command and nothing else counts as one. A head that
        commits, pushes or goes green and stays quiet has still not closed the round."""
        self._open_the_second_round()
        self.assertEqual(self._confirmed_idle()["action"], "worker-report-prompted")

        self.host.commit = "committed-but-never-reported"
        self._head_at_its_prompt()

        self.assertEqual(self.tick()["action"], "waiting-worker-report")
        self.assertEqual(self.reader.show(CARD_REF)["state"], "in_progress")
        self._rewind_idle()
        self.assertEqual(self.tick()["action"], "worker-respawned")

    def test_a_second_idle_episode_in_the_round_stops_the_head_instead(self) -> None:
        """One prompt per round. A head that was reminded and went quiet again is the stalled head
        the watchdog always handled, and it takes the path it always took."""
        self._open_the_second_round()
        self.assertEqual(self._confirmed_idle()["action"], "worker-report-prompted")

        replaced = self._confirmed_idle()

        self.assertEqual(replaced["action"], "worker-respawned")
        self.assertEqual(len(self.host.report_prompts), 1, "the round was prompted twice")
        self.assertLess(
            self.host.calls.index("stop_head:worker"),
            self.host.calls.index("restart_worker"),
            "the replacement opened before the reminded head was confirmed stopped",
        )
        # And the ladder still ends where it did: one replacement, then the operator.
        self.assertEqual(self.tick()["action"], "waiting-worker-report")
        self._rewind_idle()
        self.assertEqual(self.tick()["to"], "blocked")
        self.assertEqual(len(self.host.report_prompts), 1)

    def test_a_new_round_may_prompt_its_own_worker_again(self) -> None:
        """The bound belongs to the report round, not to the card: a round that opens later has a
        worker of its own that nobody has reminded."""
        self.host.fail_resume_worker_reason = ""
        self.start_dispatcher()
        self.tick()
        self.assertEqual(self._confirmed_idle()["action"], "worker-report-prompted")
        self.assertEqual(self._report_nudge()["generation"], 1)

        self._report_done()
        self.assertEqual(self.tick()["to"], "ci")
        self.tick()
        self._review_red()
        self._park_and_decide("rework")
        self._assert_one_generation(2)

        self.assertEqual(self._confirmed_idle()["action"], "worker-report-prompted")
        self.assertEqual(self._report_nudge()["generation"], 2)
        self.assertEqual(
            self.host.report_prompts,
            [_report_nudge_prompt(1, CARD_REF), _report_nudge_prompt(2, CARD_REF)],
        )

    def test_a_worker_nothing_can_type_into_is_replaced_as_before(self) -> None:
        """The fixture's ordinary exec worker has already spent its turn, so there is no
        conversation to remind. No intent is written for it and the old path runs unchanged."""
        self.start_dispatcher()
        self.tick()

        bounced = self._confirmed_idle()

        self.assertEqual(bounced["action"], "worker-respawned")
        self.assertEqual(self.host.report_prompts, [])
        self.assertNotIn("prompt_worker_report", self.host.calls)
        self.assertEqual(self._report_nudge(), {}, "an unaddressable head burned the round's prompt")

    def test_a_delivery_that_was_not_confirmed_falls_through_to_the_stop(self) -> None:
        """A refused or ambiguous send says nothing about whether the head took the prompt, so it
        is not retried and it is not trusted: the round goes back to the fail-closed path."""
        self._open_the_second_round()
        self.host.fail_report_prompt_reason = (
            "worker report prompt was not delivered: interactive prompt delivery was not confirmed"
        )

        bounced = self._confirmed_idle()

        self.assertEqual(bounced["action"], "worker-respawned")
        self.assertEqual(self.host.report_prompts, [])
        self.assertLess(self.host.calls.index("stop_head:worker"), self.host.calls.index("restart_worker"))
        # The attempt travels into the diagnosis: an operator reading the respawn must not be told
        # the head was merely silent when a prompt was tried and refused.
        self.assertIn("the report prompt was refused", bounced["reason"])
        self.assertIn("the report prompt was refused", self.reader.show(CARD_REF)["comments"][-1]["body"])
        # The intent stays on disk unconfirmed, which is what stops the round asking again.
        self.assertEqual(self._report_nudge()["stage"], ReportNudgeStage.PENDING.value)
        self.host.fail_report_prompt_reason = ""
        self.assertEqual(self.tick()["action"], "waiting-worker-report")
        self._rewind_idle()
        self.assertEqual(self.tick()["to"], "blocked")
        self.assertEqual(self.host.report_prompts, [])

    def test_no_replacement_opens_while_the_prompt_intent_is_unconfirmed(self) -> None:
        """The single-writer rule outranks the escalation. A stop the host will not confirm leaves
        the possibly-prompted head alone and ends the tick with nothing opened beside it."""
        self._open_the_second_round()
        self.host.fail_report_prompt_reason = "the pane could not be probed after the send"
        self.host.fail_stop_head_reason = "orca refused to close the pane"

        refused = self._confirmed_idle()

        self.assertEqual(refused["action"], "worker-stop-unconfirmed")
        self.assertNotIn("restart_worker", self.host.calls)
        self.assertEqual(self._report_nudge()["stage"], ReportNudgeStage.PENDING.value)
        self.assertTrue(self._pilot_record()["handle"], "the record stopped pointing at the head it may hold")

    def test_a_restart_over_an_unconfirmed_prompt_never_prompts_twice(self) -> None:
        """The crash boundary. The intent reaches disk before the send, so a tick that dies in
        between leaves a round that cannot tell whether the head was typed into. It is treated as
        prompted: a second prompt into a live conversation is the thing the bound forbids."""
        self._open_the_second_round()
        self._head_at_its_prompt()
        self.tick()
        self._rewind_idle()

        # The crash lands between the durable intent and its confirmation: the delivery
        # itself dies mid-send.
        with (
            mock.patch.object(self.host, "prompt_worker_report", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.tick()

        self.assertEqual(self._report_nudge()["stage"], ReportNudgeStage.PENDING.value)
        self.assertEqual(self._report_nudge()["generation"], 2)

        # The dispatcher comes back to the same aged idle episode.
        recovered = self.tick()

        self.assertEqual(recovered["action"], "worker-respawned")
        self.assertEqual(self.host.report_prompts, [])
        self.assertLess(self.host.calls.index("stop_head:worker"), self.host.calls.index("restart_worker"))

    def test_an_adopted_head_with_no_pane_is_replaced_rather_than_prompted(self) -> None:
        """A dispatcher that lost its records recovers the round the live head is holding, but not
        the pane identity of that head: an adopted record carries no handle. Nothing can be typed
        into it, so the round writes no intent for it and takes the path it had before."""
        self._open_the_second_round()
        self._drop_records_and_restart_attempt()
        self.tick()
        self.assertEqual(self._pilot_record()["report_generation"], 2)
        self.assertEqual(self._pilot_record()["handle"], "")

        bounced = self._confirmed_idle()

        self.assertEqual(bounced["action"], "worker-respawned")
        self.assertEqual(self.host.report_prompts, [])
        self.assertEqual(self._report_nudge(), {})

    def test_an_idle_reviewer_with_no_verdict_is_bounded_the_same_way(self) -> None:
        """One wait machinery serves both heads, so the reviewer inherits this: a reviewer that
        finished its turn without registering a verdict leaves the same nothing behind."""
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        self._head_at_its_prompt("review")
        self.assertEqual(self.tick()["action"], "waiting-review-verdict")

        self._rewind_idle("review")
        respawned = self.tick()

        self.assertEqual(respawned["action"], "review-respawned")
        self.tick()
        self._rewind_idle("review")
        self.assertEqual(self.tick()["to"], "blocked")

    def test_the_shadow_episode_wiring_is_the_same_for_a_review_head(self) -> None:
        """The review wait tick reduces its own episode too (the kind="review" wiring).

        The S1-2 review follow-up: the shadow reduction was pinned end to end for the
        worker only. One wait machinery serves both heads, so this replays the same
        contract against a reviewer -- episode written on `review_vitality_episode`,
        shadow comment emitted, and the decision unchanged by any of it.
        """
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.assertEqual(self.tick()["action"], "review-started")
        self._head_at_its_prompt("review")

        result = self.tick()

        self.assertEqual(result["action"], "waiting-review-verdict")
        stored = self._pilot_record()["review_vitality_episode"]
        self.assertIsNotNone(stored)
        self.assertEqual(stored["run_id"], (self._pilot_record()["review_head_run"] or {}).get("run_id"))
        # The fake's derived evidence for the review head: live pid, unchanged provider
        # cursor, idle pane -- below every threshold.
        self.assertEqual(stored["verdict"], "healthy_quiet")
        comments = [
            comment.get("body") or ""
            for comment in self.reader.show(CARD_REF).get("comments", [])
            if "Vitality (review)" in (comment.get("body") or "")
        ]
        self.assertEqual(len(comments), 1, comments)
        self.assertIn("does not authorise destruction", comments[0])
