"""Producer goldens captured on main 780125e before the mechanical extraction.

The digest covers ordered outcome JSON, ordered collaborator calls (including record
snapshots at each call), and final persisted record content. No real host or board runs.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import signal
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock

from ummanu.dispatch import wait_vitality as wait
from ummanu.dispatch.head_vitality_episode import VitalityEpisode, VitalityVerdict
from ummanu.dispatch.head_vitality_guard import GuardDecision, GuardRefusal
from ummanu.dispatch.head_vitality_policy import RecoveryDecision, RecoveryIntent
from ummanu.dispatch.stale_round import WorkspaceReading
from ummanu.dispatch.state import DispatcherRecord
from ummanu.dispatch.watchdog import HEARTBEAT_LIVE_MATCH

CASES = (
    "paused", "identity", "provider-forward", "healthy", "healthy-degraded",
    "healthy-escalation", "suspected", "retained", "retained-degraded",
    "no-observation", "no-observation-degraded", "unobservable", "recovery-missing",
    "observe", "observe-escalated", "sigcont", "sigcont-foreign", "suspension-escalation",
    "guard-missing", "guard-foreign", "guard-allowed", "respawn", "respawn-degraded",
    "respawn-refused", "respawn-failed", "intent-unwritable", "terminal", "terminal-refused",
)
GOLDENS = {
    "worker/paused": "7302184659381e6b2df22029dc58c6a04228cdb828228d108d377ddbe7943e19",
    "worker/identity": "7e172ebd053f0ef85a7155e26510f454bda6e9e8d22a84791b37bbd00bf8c3b0",
    "worker/provider-forward": "d1d3a833fa630e3029a2656fcfad5b64fad53edec809cd50fa6a83fc926ae437",
    "worker/healthy": "e7ee8611fced898aa8be90c9dbd809498f2796dc7f4ae45892ccfdc4c36dadd6",
    "worker/healthy-degraded": "f73082a139c81dddee82f1dc34964dfcd078ae8d8e37856d0130fb8eb17a1a78",
    "worker/healthy-escalation": "439101826efcd9bcb781f48d3d0ab56cdc943cfdf8b975833105e83e55ee6513",
    "worker/suspected": "311850392057632ad27716ae563087ff252a212c4dce7762c85df1a7e18ec367",
    "worker/retained": "6609ad3e866337d9c87b65bf2d9677c81d3357c6c2951f62a6fc649d3f88d8e4",
    "worker/retained-degraded": "e97c0548fd8c408a662dbcfdc55fc13621aa3a03a1e3614a52610336620087f9",
    "worker/no-observation": "49f58fc9077ad48879f60800e4279953766cafbbcbff248f2a3f4b7b2308cb90",
    "worker/no-observation-degraded": "5b5c02d034ff33e250c80d7013a83a8801877279cf6818e13c9765283ed5b76b",
    "worker/unobservable": "c43a60b11d3506a9240ce5c1473b347d19f9337b65dc9d5a5c7d299f0ea60f67",
    "worker/recovery-missing": "4375b9c3ae794237964eb3ce5d4e43c5b55bc341368f3acb294099b25c2968f9",
    "worker/observe": "43470fcf1170264364e1e29cee72863e1de9525800b6e60141bc5f88e9167ad1",
    "worker/observe-escalated": "1b5644bd3b5c824afbb1470c069f0136e8a4b1ec549054b6315dd9441a2252cc",
    "worker/sigcont": "9ed13f46092f5b1c2ecc7060511061d9e5f10c6ebf3605326caeba76bb72562e",
    "worker/sigcont-foreign": "f24d0682c885b825301f1e200986a18aae11ce22c1c89ba17babdb413cd6c07c",
    "worker/suspension-escalation": "cf70630cb1e115352262da8908ebbe41162977fbafcfe3d4f4845497d6f03086",
    "worker/guard-missing": "0fe83a371fc5f5aee7dc16178cfd154d670fe40d2800012e0799daedeb51ae42",
    "worker/guard-foreign": "16a83367396f6757af82516ff88801c054cf0126f2dc2458ec4e76626240d85b",
    "worker/guard-allowed": "5f0ae93fc29fc3d8c4b857b8cb3695fa9c57bac60ceb6ccdada30c2f89356927",
    "worker/respawn": "e06df152a3ac263d962b3bbbe2c89c60b3ae94a6aa9ffef7c12497655c0b1c51",
    "worker/respawn-degraded": "503cc22ee036a8374230bca13935daf688dcda7ed6bf350b5cb8438fe71bb50a",
    "worker/respawn-refused": "75dbff99675b720d525e00cb69cb5683cf0a8c0115b430ab22239ddfdde2f2c9",
    "worker/respawn-failed": "13116e4340f5b4cadd794edbc044b666793a27a30954a1382e0f62256a89ab75",
    "worker/intent-unwritable": "040697f77580c94fccfda593e60f5f6b88b99e2f14a1ab4df5a08e4909366693",
    "worker/terminal": "a6d1422b4136e0f918ccfa0e7c02f10dfeaccba4eb0c1e419c8192ebe3294bec",
    "worker/terminal-refused": "75dbff99675b720d525e00cb69cb5683cf0a8c0115b430ab22239ddfdde2f2c9",
    "review/paused": "9a7d1e228ee6cbdb015815cef93477aedbe10d260771e2d93c8168fdd6bb4a76",
    "review/identity": "29fb5ca4c06c80e249bed8f1c2dd1aedd91bdb0865257cbec560236e13ab5277",
    "review/provider-forward": "54885c970af81dd02bfaa89d3d70a6359cfdd44bee3d68cd4ba09ca88a63cbdb",
    "review/healthy": "b271f86738e1ec51733e85e4e037b1e71e84693bfc53d3c2bde91bdc43570785",
    "review/healthy-degraded": "78d64f59c1eeb20c202398969d5145fed06fec27a9a2f5159e5066c7de6d9ed4",
    "review/healthy-escalation": "6a1039bac524ff96e95a8c538745b5edf877ccf9484d582d8f4723671488c64d",
    "review/suspected": "115bd10784b563839a624759e5c34b07a692524aaa7b168aa8ad6b95f9a6b604",
    "review/retained": "3651284cd71761800500e31e8472fc1d029cbef1f9630a227c1b73f673db911f",
    "review/retained-degraded": "e7933d1cd864328a7a89edffd115531683353906d41f970fa1ccc8607b8b0ddb",
    "review/no-observation": "b634da4c27b99c19edaf61e78f7c89a08851aacaba207e884d0310f51e996682",
    "review/no-observation-degraded": "72c58166fc82371d498669fe9be56636752e70bc2f780fb04c0bff7cb7807107",
    "review/unobservable": "b9c7e61d10b1695ec0d0e715f432610e4cc60dbd5346ddeb384135d27691c375",
    "review/recovery-missing": "2efcd48abac63e45dab34e1afcd0caed150bc632b752f328a46cfde4153eb8b8",
    "review/observe": "9fc0a9957dee9e53c3f0818f7e4082d373ed44244284112a39e113e16e66f973",
    "review/observe-escalated": "6f4224f08ea565bb2cea43b175b7b2038de022def9739b042596ea7e70cecb54",
    "review/sigcont": "a117627862fec5d4b1c93d7b6ff6ab58b3e64cccd77b7263c36193cd8498e71b",
    "review/sigcont-foreign": "56c162cfacbd9d673c0ad2b5ee329e455ed91a79572401f67dee0ffca59ff733",
    "review/suspension-escalation": "b9d51faabff39c284c66ef80a5e11b657ab5967b768c9cd318afa174da3d9928",
    "review/guard-missing": "d5feb65d7fa260bfee73bca08683b504e7b3b1e9c6071bdd7a6ca3644dc5003c",
    "review/guard-foreign": "283382b405c4c4e5445e28fd2caf69821fae1f837164ae7c206c729d49f2fbbd",
    "review/guard-allowed": "379aa1bbf86f3f2e117791fe95391c25b4f42e80db3e82a8b2fa8c40b898371d",
    "review/respawn": "989ef7bfe3371acc600d0c24e6b946e03cf9ea6368e4d783e6924ff4d24ca2b2",
    "review/respawn-degraded": "5fcaa8f1d24c7a42892a677e1d9af8e61013ffdc07b9ae43b0b19b755908d419",
    "review/respawn-refused": "4aad132524f026f63b31542e982e1dd7654fb8bc7d181ed7ab2b7b4e0e8bee14",
    "review/respawn-failed": "3c45ecc86a368453b868ab4bbe21daebd9d95ba3306ffa91b2ae3841f470f8fd",
    "review/intent-unwritable": "989ef7bfe3371acc600d0c24e6b946e03cf9ea6368e4d783e6924ff4d24ca2b2",
    "review/terminal": "3270412aaaa5168331391e3ded9c34ad57e1c6a1ffe16ccb2510ccde2c76ee0e",
    "review/terminal-refused": "4aad132524f026f63b31542e982e1dd7654fb8bc7d181ed7ab2b7b4e0e8bee14",
}


class WaitOutcomeTests(unittest.TestCase):
    def scenario(self, kind, case):
        record = DispatcherRecord(
            worker="owner", workspace="/candidate", handle="worker-pane", head="codex",
            review_head="claude", attempt_id="record-attempt", comment_baseline=2,
            review_baseline=3, state="waiting", claimed_at=10.0, report_generation=4,
            review_handle="review-pane", worker_pid_file="worker.pid", review_pid_file="review.pid",
            worker_head_run={"run_id": "worker-run"}, review_head_run={"run_id": "review-run"},
        )
        setattr(record, f"{kind}_waiting_since", 900.0)
        records, payload, task = {"DUP-1": record}, {"marker": "payload"}, {"ref": "DUP-1"}
        runtime = mock.Mock(owner="owner")
        runtime.host.mode = "real"
        runtime.host.head_run_end.return_value = None
        runtime.reader.client = "board-client"
        events = []

        def normal(value):
            if value is runtime:
                return "runtime"
            if isinstance(value, (DispatcherRecord, VitalityEpisode, RecoveryDecision, GuardDecision)):
                return value.to_json()
            if isinstance(value, dict):
                return {key: normal(item) for key, item in value.items()}
            if isinstance(value, (tuple, list)):
                return [normal(item) for item in value]
            if isinstance(value, SimpleNamespace):
                return normal(vars(value))
            return value

        def capture(name, result=None, error=None):
            def called(*args, **kwargs):
                events.append([name, normal(args), normal(kwargs)])
                if error:
                    raise error
                return result
            return called

        verdict = VitalityVerdict.HEALTHY_ACTIVE
        if case.startswith("retained"):
            verdict = VitalityVerdict.RETAINED
        elif case == "suspected":
            verdict = VitalityVerdict.SUSPECTED_STALL
        episode = VitalityEpisode(run_id=f"{kind}-run", verdict=verdict, reason="quiet evidence")
        if case.startswith("no-observation") or case == "unobservable":
            episode = None
        intent = RecoveryIntent.OBSERVE
        if case.startswith("sigcont"):
            intent = RecoveryIntent.SIGCONT
        elif case in ("healthy-escalation", "suspension-escalation"):
            intent = RecoveryIntent.ESCALATE_OPERATOR
        decision = RecoveryDecision(
            intent, 4 if "escalat" in case else 2, reason="policy reason",
            detail={"span_started_at": 100.0, "response_window_seconds": 300.0,
                    "suspended_for_seconds": 600, "deterministic_class": "invalid_configuration",
                    "identical_refusals": 3},
        )
        forwarded = {"status": "degraded", "step": "caller-step", "reason": "forwarded"}
        status = {"known": True, "live": True}
        if case == "identity":
            status["identity_mismatch"] = True
        if case == "paused":
            setattr(record, f"paused_{'reviewer' if kind == 'review' else 'worker'}_at", 20.0)
        if case == "unobservable":
            setattr(record, f"{kind}_waiting_since", 100.0)
        refusal = GuardRefusal.FOREIGN_RUN if case == "guard-foreign" else GuardRefusal.MISSING_EPISODE
        guard = GuardDecision("respawn", case == "guard-allowed", refusal, "guard reason",
                              "Unverifiable", "foreign-run")
        identity_status = {"pid": 123, "process_alive": True}
        if case == "sigcont":
            identity_status["state"] = HEARTBEAT_LIVE_MATCH
        with ExitStack() as stack:
            def patch(owner, name, result=None, error=None):
                return stack.enter_context(mock.patch.object(
                    owner, name, side_effect=capture(name, result, error)))

            patch(wait.time, "time", 1000.0)
            patch(runtime, "save_records")
            comment = patch(runtime.writer, "comment")
            patch(runtime.host, "worker_status", status)
            patch(runtime.host, "review_status", status)
            patch(runtime.host, "round_workspace", WorkspaceReading())
            patch(wait, "_provider_failure_outcome", forwarded if case == "provider-forward" else None)
            patch(wait, "reduce_and_store_vitality_episode", episode)
            patch(wait, "_recovery_policy_decision", None if case == "recovery-missing" else (decision, episode))
            patch(wait, "_prompt_worker_report", (None, "spent prompt"))
            patch(wait, "_prompt_review_verdict", (None, "spent prompt"))
            patch(wait, "_stall_seconds", 300)
            patch(wait, "_vitality_guard_decision", guard)
            identity = patch(wait, "_guard_head_run_identity", identity_status,
                  wait._HeadRunIdentityMismatch("foreign identity") if case == "sigcont-foreign" else None)
            getpgid = patch(wait.os, "getpgid", 123)
            getpgrp = patch(wait.os, "getpgrp", 456)
            killpg = patch(wait.os, "killpg")
            kill = patch(wait.os, "kill")
            refused = forwarded if case in ("respawn-refused", "terminal-refused") else None
            patch(runtime, "_stop_worker_confirmed", refused)
            patch(runtime, "_end_review_pane_confirmed", refused)
            patch(wait, "_start_review", forwarded if case == "respawn-failed" else {"status": "ok"})
            patch(wait, "_write_worker_relaunch_intent", "disk refused" if case == "intent-unwritable" else None)
            patch(wait, "_launch_intent_unwritable", forwarded)
            patch(wait, "_bring_up_worker_head", (None, forwarded) if case == "respawn-failed"
                  else (SimpleNamespace(run={"run_id": "successor"}, base_sync={}), None))
            patch(runtime, "record_worker_routing")
            patch(wait.attempt_accounting, "terminal_effect")
            args = (runtime, task, record, records, payload, "tick-attempt")
            if case.startswith("guard-"):
                proceed = mock.Mock(side_effect=capture("proceed", forwarded))
                outcome = wait._guard_or_wait(runtime, task, record, "tick-attempt", kind=kind,
                                             action="respawn", proceed=proceed, current_run_id="bound-run")
            elif case.startswith("respawn") or case == "intent-unwritable":
                outcome = wait._respawn_wait(*args, kind=kind, now=1000.0, cause="stall", trigger="stall trigger",
                                            degraded=case == "respawn-degraded")
            elif case.startswith("terminal"):
                outcome = wait._escalate_wait(*args, kind=kind, stall=300, cause="stall", trigger="stall trigger")
            elif case in ("recovery-missing", "observe", "observe-escalated", "sigcont",
                          "sigcont-foreign", "suspension-escalation"):
                outcome = wait.execute_recovery_intent(*args, episode=episode, kind=kind, now=1000.0)
            else:
                if case.endswith("degraded"):
                    getattr(runtime.host, f"{'review' if kind == 'review' else 'worker'}_status").side_effect = (
                        capture("status-unavailable", error=RuntimeError("provider offline")))
                outcome = wait.wait_watchdog(*args, kind=kind)
            if case in ("provider-forward", "guard-allowed", "respawn-refused", "respawn-failed",
                        "terminal-refused") or (case == "intent-unwritable" and kind == "worker"):
                self.assertIs(outcome, forwarded)
            if case == "terminal":
                self.assertEqual(records, {})
                self.assertEqual(list(outcome), ["status", "step", "pilot_ref", "attempt_id", "to"])
            if case in ("paused", "respawn"):
                self.assertNotIn("reason", outcome)
            if case == "respawn-degraded":
                self.assertEqual(outcome["reason"], "stall trigger")
            if case == "guard-allowed":
                proceed.assert_called_once_with()
            elif case.startswith("guard-"):
                proceed.assert_not_called()
            if case in ("sigcont", "sigcont-foreign"):
                identity.assert_called_once_with(
                    f"{'review' if kind == 'review' else 'worker'}.pid",
                    run={"run_id": f"{kind}-run"}, role=kind, task="card:DUP-1", leaf="",
                )
                comment.assert_called_once()
                expected_calls = ["_recovery_policy_decision", "save_records", "_guard_head_run_identity"]
                if case == "sigcont":
                    self.assertEqual(outcome["action"], f"{kind}-sigcont-sent")
                    getpgid.assert_called_once_with(123)
                    getpgrp.assert_called_once_with()
                    killpg.assert_called_once_with(123, signal.SIGCONT)
                    self.assertIn("Sent one identity-fenced SIGCONT", comment.call_args.kwargs["body"])
                    expected_calls.extend(["getpgid", "getpgrp", "killpg"])
                else:
                    self.assertEqual(outcome["action"], f"{kind}-sigcont-fenced")
                    for collaborator in (getpgid, getpgrp, killpg):
                        collaborator.assert_not_called()
                    self.assertIn("Could NOT verify the process identity", comment.call_args.kwargs["body"])
                kill.assert_not_called()
                self.assertEqual([event[0] for event in events], [*expected_calls, "comment"])
            snapshot = {"outcome": outcome, "events": events, "record": record.to_json(),
                        "records": normal(records)}
            return json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))

    def test_producer_goldens(self):
        for kind in ("worker", "review"):
            self.assertNotEqual(GOLDENS[f"{kind}/sigcont"], GOLDENS[f"{kind}/sigcont-foreign"])
        for kind in ("worker", "review"):
            for case in CASES:
                with self.subTest(kind=kind, case=case):
                    snapshot = self.scenario(kind, case)
                    self.assertEqual(hashlib.sha256(snapshot.encode()).hexdigest(), GOLDENS[f"{kind}/{case}"])

    def test_builder_inventory_and_explicit_step(self):
        source = ast.parse(inspect.getsource(wait))
        returns = [node.value for node in ast.walk(source) if isinstance(node, ast.Return)]
        owned = [node for node in returns if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id == "_wait_outcome"]
        self.assertEqual(len(owned), 15)  # One walk: nested plain_wait counts once.
        bases = [node for node in returns if isinstance(node, ast.Dict)
                 and any(isinstance(key, ast.Constant) and key.value == "pilot_ref" for key in node.keys)]
        self.assertEqual(len(bases), 1)
        payload = {"intent": "observe"}
        for kind in ("worker", "review"):
            for step in ("known-step", ""):
                outcome = wait._wait_outcome(status="degraded", kind=kind, pilot_ref="DUP-1",
                                             attempt_id="tick", step=step, recovery=payload, action="caller-action")
                self.assertEqual(list(outcome.items()), [("status", "degraded"), ("step", step),
                                 ("pilot_ref", "DUP-1"), ("attempt_id", "tick"),
                                 ("recovery", payload), ("action", "caller-action")])
                self.assertIs(outcome["recovery"], payload)
        for kind in ("reviewer", "observer", "unknown"):
            with self.assertRaises(KeyError):
                wait._wait_outcome(status="ok", kind=kind, pilot_ref="DUP-1", attempt_id="tick")
