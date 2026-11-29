"""Two independent code cards of one sprint and one project, driven side by side by the production tick."""

from __future__ import annotations

import hashlib
import unittest
from pathlib import Path

from tests.dispatcher_fixtures import DispatcherRuntimeFixture
from tests.fakes.dispatcher import FakeCatalog, FakeHost
from ummanu.dispatch.gate import GateResult
from ummanu.dispatch.gate_receipt import ReconcileRefusal, mint_gate_receipt
from ummanu.dispatch.runtime import DispatcherRuntime
from ummanu.dispatch.state import attempt_request_id

FIRST, SECOND, THIRD = "ummanu-510", "ummanu-511", "ummanu-512"
SPRINT = "sprint:1031"
# Every host verb that receives a card together with a dispatcher record.
OWNED_CALLS = (
    "worker_status",
    "review_status",
    "provider_progress",
    "provider_failure",
    "verify_worker_result",
    "gate_check",
    "start_review",
    "restart_worker",
    "resume_worker",
    "prompt_worker_report",
    "deliver_worker_comments",
    "retained_workspace_state",
    "round_workspace",
    "base_commit",
    "reconcile_reviewed_base_move",
    "complete_green",
)


def _sha(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


class TwoCardHost(FakeHost):
    """One checkout per card on one shared base: each card has its own HEAD and gate script.

    The gate's base refresh merges a base that moved since the card last synced, which is a
    base-only commit over the card's unchanged paths. A merge moves the shared base. Every call
    that hands over a card with a record whose worker belongs to another card is kept in `crossed`.
    """

    def __init__(self, root: Path, catalog: FakeCatalog, refs: tuple[str, ...]) -> None:
        super().__init__(root, catalog)
        self.base = _sha("base")
        self.heads = {ref: _sha(ref) for ref in refs}
        self.synced_base = dict.fromkeys(refs, self.base)
        self.base_only: dict[str, set[str]] = {ref: set() for ref in refs}
        self.scripted_gates: dict[str, list[GateResult]] = {ref: [] for ref in refs}
        self.crossed: list[tuple[str, str, str]] = []
        for name in OWNED_CALLS:
            setattr(self, name, self._owned(name, getattr(self, name)))

    def _owned(self, name, call):
        def checked(task, record, *args, **kwargs):
            ref = str(task["ref"])
            workspace = Path(record.workspace).name if record.workspace else ref + "-"
            if not record.worker.startswith(ref + "-") or not workspace.startswith(ref + "-"):
                self.crossed.append((name, ref, record.worker))
            return call(task, record, *args, **kwargs)

        return checked

    def _ref_of(self, record) -> str:
        return next(ref for ref in self.heads if record.worker.startswith(ref + "-"))

    def head_commit(self, record) -> str:
        self.calls.append("head_commit")
        return self.heads[self._ref_of(record)]

    def start_review(self, task, record):
        self.commit = self.heads[task["ref"]]
        return super().start_review(task, record)

    def retained_workspace_state(self, task, record) -> dict:
        self.commit = self.heads[task["ref"]]
        return super().retained_workspace_state(task, record)

    def gate_check(self, task, record) -> GateResult:
        ref = task["ref"]
        self.calls.append("gate_check")
        self.gate_calls.append(ref)
        if self.scripted_gates[ref]:
            return self.scripted_gates[ref].pop(0)
        if self.synced_base[ref] != self.base:
            merged = _sha(f"{self.heads[ref]}+{self.base}")
            self.heads[ref] = merged
            self.synced_base[ref] = self.base
            self.base_only[ref].add(merged)
        receipt = mint_gate_receipt(
            validated_sha=self.heads[ref],
            base_sha=self.base,
            gate_mode="github",
            required_checks=[{"name": "test", "conclusion": "SUCCESS", "url": ""}],
            check_set_identity=ref,
        )
        return GateResult("green", "CI green", attestation=receipt)

    def base_commit(self, task, record) -> str:
        self.calls.append("base_commit")
        return self.base

    def reconcile_reviewed_base_move(self, task, record, reviewed_commit, current_commit):
        self.calls.append("reconcile_reviewed_base_move")
        if reviewed_commit != record.review_commit or current_commit not in self.base_only[task["ref"]]:
            return ReconcileRefusal("paths_changed:1", "1 of the 2 reviewed paths differ between the reviewed SHA and HEAD")
        return {"reviewed_sha": reviewed_commit, "head_sha": current_commit, "base_sha": self.base, "reviewed_paths": 2}

    def complete_green(self, task, record) -> None:
        super().complete_green(task, record)
        self.base = _sha(f"{self.base}+{self.heads[task['ref']]}")


class TwoCodeCardTests(DispatcherRuntimeFixture, unittest.TestCase):
    """Both cards claim, gate, review and merge on their own; one card's trouble stays its own."""

    def setUp(self) -> None:
        super().setUp()
        self.host = TwoCardHost(self.data_dir / "workspaces", self.catalog, (FIRST, SECOND, THIRD))
        self.host.audit = self.writer.audit
        self.runtime = DispatcherRuntime(
            self.reader,
            self.writer,
            self.writer.audit,
            self.data_dir,
            self.catalog,  # type: ignore[arg-type]
            self.host,  # type: ignore[arg-type]
            owner="ummanu-pilot",
            sprints=self.sprints,
        )
        self.catalog._adapter = {"validation": {"ci": "github"}}
        self.catalog.code_caps["ummanu"] = 2
        self.start_dispatcher()
        self.board.save_metadata(13, sprint_ref=SPRINT)
        self.seed_created(SECOND)

    def seed_created(self, ref: str) -> None:
        """The durable creation revision the review and decision packets select, as for the pilot."""
        self.writer.audit.append(
            f"fixture-created-{ref}",
            {
                "event_id": f"fixture-created-{ref}",
                "kind": "created",
                "ref": ref,
                "request_id": f"fixture-created-{ref}",
                "payload": {
                    "description_sha256": hashlib.sha256(
                        self.reader.show(ref)["description"].encode("utf-8")
                    ).hexdigest()
                },
            },
        )

    def add_third_card(self) -> None:
        self.board.add_card(
            14,
            THIRD,
            state="ready",
            title="Third",
            description="third spec",
            position=3,
            created=1720000000,
            project=None,
            metadata={"project": "ummanu", "task_type": "code", "slug": "third"},
        )
        self.board.save_metadata(14, sprint_ref=SPRINT)
        self.seed_created(THIRD)

    # driving -------------------------------------------------------------------------------------

    def production_tick(self) -> dict:
        return self.runtime.production_tick()

    def state(self, ref: str) -> str:
        return self.reader.show(ref)["state"]

    def record(self, ref: str) -> dict:
        return self.runtime.production_state.load()["records"][ref]

    def report(self, ref: str, kind: str = "done", classification: str = "") -> None:
        """Report through the command this card's worker holds in its own TASK.md."""
        document = (Path(self.record(ref)["workspace"]) / "TASK.md").read_text(encoding="utf-8")
        wanted = f"--kind {kind}" + (f" --classification {classification}" if classification else "")
        line = next(line for line in document.splitlines() if wanted in line)
        extra = {"classification": classification} if classification else {}
        self.writer.report(
            role="worker",
            actor="worker",
            reference=ref,
            kind=kind,
            body=f"{kind} for {ref}",
            request_id=line.split("--request-id ", 1)[1].split()[0],
            **extra,
        )

    def verdict(self, ref: str, kind: str) -> None:
        record = self.record(ref)
        request_id = attempt_request_id(str(record["attempt_id"]), f"review-{kind}", ref, str(record["review_baseline"]))
        body = "green" if kind == "green" else f"fix it\nOpen blockers: BLOCKER-{_sha(request_id)[:12]}"
        self.writer.verdict(
            role="reviewer", actor="reviewer", reference=ref, kind=kind, body=body, request_id=request_id
        )

    def decide(self, ref: str, kind: str, visit: int = 1) -> None:
        self.writer.decide(
            role="observer",
            actor="observer",
            reference=ref,
            kind=kind,
            body=f"the observer decided {kind} for {ref}",
            request_id=f"decision-{kind}-{ref}-{visit}",
        )

    def assert_states(self, expected: dict[str, str], result: dict) -> None:
        self.assertEqual({ref: self.state(ref) for ref in expected}, expected, result)

    def claim_both(self) -> None:
        first = self.production_tick()
        self.assert_states({FIRST: "in_progress", SECOND: "ready"}, first)
        second = self.production_tick()
        self.assert_states({FIRST: "in_progress", SECOND: "in_progress"}, second)
        self.assertNotEqual(self.record(FIRST)["workspace"], self.record(SECOND)["workspace"])
        self.assertNotEqual(self.record(FIRST)["attempt_id"], self.record(SECOND)["attempt_id"])

    def both_to_review(self) -> None:
        self.claim_both()
        self.report(FIRST)
        self.report(SECOND)
        self.assert_states({FIRST: "ci", SECOND: "ci"}, self.production_tick())
        self.assert_states({FIRST: "review", SECOND: "review"}, self.production_tick())
        self.assertEqual(sorted(self.host.reviews), [FIRST, SECOND])

    def both_to_assessment(self) -> dict[str, str]:
        """Both cards parked green on the commits their reviewers judged; hands those commits back."""
        self.both_to_review()
        reviewed = {ref: self.record(ref)["review_commit"] for ref in (FIRST, SECOND)}
        self.assertEqual(reviewed, {ref: self.host.heads[ref] for ref in (FIRST, SECOND)})
        self.verdict(FIRST, "green")
        self.verdict(SECOND, "green")
        self.assert_states({FIRST: "assessment", SECOND: "assessment"}, self.production_tick())
        return reviewed

    def release_audit(self, ref: str) -> str:
        comments = self.reader.show(ref)["comments"]
        return next(item["body"] for item in reversed(comments) if "release audit" in item["body"])

    def assert_refs_apart(self) -> None:
        self.assertEqual(self.host.crossed, [])

    # scenarios -----------------------------------------------------------------------------------

    def merge_in_order(self, first: str, second: str) -> None:
        reviewed = self.both_to_assessment()
        self.decide(first, "accept")
        self.assert_states({first: "done", second: "assessment"}, self.production_tick())
        self.decide(second, "accept")

        targeted = self.production_tick()

        self.assert_states({first: "done", second: "review"}, targeted)
        self.assertIn(self.host.heads[second], self.host.base_only[second])
        self.assertEqual(self.host.completed, [first])
        self.assertEqual(self.record(second)["targeted_review"],
                         {"reviewed_sha": reviewed[second], "label": "targeted review"})
        self.assertTrue(any(comment["body"].startswith("[dispatcher]\ntargeted review. ")
                            for comment in self.reader.show(second)["comments"]))
        self.production_tick()
        self.assertEqual(self.state(second), "review")
        self.assertEqual(sorted(self.host.reviews), sorted([FIRST, SECOND, second]))
        self.assertEqual(self.record(second)["review_commit"], self.host.heads[second])
        self.verdict(second, "green")
        self.assert_states({first: "done", second: "assessment"}, self.production_tick())
        self.assertNotIn("targeted_review", self.record(second))
        self.decide(second, "accept", visit=2)

        released = self.production_tick()

        self.assert_states({first: "done", second: "done"}, released)
        self.assertEqual(self.host.completed, [first, second])
        self.assertEqual(self.host.heads[first], reviewed[first])
        self.assertNotIn("post-review outcome", self.release_audit(first))
        self.assertIn(f"validated_sha: {reviewed[first]}", self.release_audit(first))
        self.assertNotIn("post-review outcome", self.release_audit(second))
        self.assertIn(f"validated_sha: {self.host.heads[second]}", self.release_audit(second))
        self.assert_refs_apart()

    def test_two_cards_merge_first_then_second_through_a_targeted_review_of_the_base_move(self) -> None:
        self.merge_in_order(FIRST, SECOND)

    def test_two_cards_merge_second_then_first_through_a_targeted_review_of_the_base_move(self) -> None:
        self.merge_in_order(SECOND, FIRST)

    def test_with_one_code_slot_the_second_card_waits_for_it(self) -> None:
        self.catalog.code_caps["ummanu"] = 1
        self.production_tick()
        self.report(FIRST)
        for _tick in range(2):
            result = self.production_tick()
            self.assert_states({SECOND: "ready"}, result)
            skipped = next(action for action in result["actions"] if action.get("skipped_ready"))
            self.assertIn(
                {"ref": SECOND, "reason": f"waiting for a code slot of project ummanu (code_concurrency 1): {FIRST}"},
                skipped["skipped_ready"],
            )
        self.assertEqual(self.state(FIRST), "review")

    def test_a_red_gate_sends_back_only_its_card_and_the_other_merges(self) -> None:
        self.claim_both()
        self.host.scripted_gates[SECOND] = [GateResult("red", "CI red", "assert False")]
        self.report(FIRST)
        self.report(SECOND)
        self.assert_states({FIRST: "ci", SECOND: "ci"}, self.production_tick())
        self.assert_states({FIRST: "review", SECOND: "in_progress"}, self.production_tick())
        self.verdict(FIRST, "green")
        self.assert_states({FIRST: "assessment", SECOND: "in_progress"}, self.production_tick())
        self.decide(FIRST, "accept")

        released = self.production_tick()

        self.assert_states({FIRST: "done", SECOND: "in_progress"}, released)
        self.assertEqual(self.host.completed, [FIRST])
        self.assertEqual(self.host.reviews, [FIRST])
        self.assertEqual(self.record(SECOND)["report_generation"], 2)
        self.assert_refs_apart()

    def test_a_red_review_sends_back_only_its_card_and_the_other_merges(self) -> None:
        self.both_to_review()
        self.verdict(FIRST, "green")
        self.verdict(SECOND, "red")
        self.assert_states({FIRST: "assessment", SECOND: "assessment"}, self.production_tick())
        self.decide(FIRST, "accept")
        self.decide(SECOND, "rework")

        released = self.production_tick()

        self.assert_states({FIRST: "done", SECOND: "in_progress"}, released)
        self.assertEqual(self.host.completed, [FIRST])
        self.assertEqual(self.record(SECOND)["report_generation"], 2)
        self.assert_refs_apart()

    def test_a_blocked_card_frees_its_slot_and_the_other_merges(self) -> None:
        self.add_third_card()
        self.claim_both()
        waiting = self.production_tick()
        self.assert_states({THIRD: "ready"}, waiting)
        self.report(FIRST)
        self.report(SECOND, "blocked", "external_fact")

        blocked = self.production_tick()

        self.assert_states({FIRST: "ci", SECOND: "blocked", THIRD: "ready"}, blocked)
        self.assertNotIn(SECOND, self.runtime.production_state.load()["records"])
        self.assert_states({FIRST: "review", THIRD: "in_progress"}, self.production_tick())
        self.verdict(FIRST, "green")
        self.assert_states({FIRST: "assessment"}, self.production_tick())
        self.decide(FIRST, "accept")
        self.assert_states({FIRST: "done", SECOND: "blocked", THIRD: "in_progress"}, self.production_tick())
        self.assertEqual(self.host.completed, [FIRST])
        self.assert_refs_apart()


if __name__ == "__main__":
    unittest.main()
