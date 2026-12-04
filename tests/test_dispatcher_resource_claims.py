"""Claims under head resource readiness: unready, unknown and red resources, and family failover."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests.dispatcher_runtime_fixtures import DispatcherRuntimeCase
from tests.integration_setup import require_disposable_board_fixture
from tests.sql_backend_fixtures import PostgresBoard
from ummanu.dispatch.bootstrap import default_data_dir
from ummanu.dispatch.review import start_review as start_reviewer
from ummanu.dispatch.state import DispatcherRecord
from ummanu.dispatch.types import HostError
from ummanu.head_health import HeadReadiness


def setUpModule() -> None:
    """Confirm this CI shard can build its disposable board seam before tests run."""
    require_disposable_board_fixture(PostgresBoard.shared)


class DispatcherResourceClaimTests(DispatcherRuntimeCase, unittest.TestCase):
    """Resource readiness decides which head, if any, claims a ready card."""

    def test_default_data_dir_anchors_relative_instance_data_dir(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            instance = Path(tmpdir) / "instance.yaml"
            instance.write_text(
                "version: 1\n"
                "name: test\n"
                "data_dir: ummanu-data\n"
                "offsite:\n"
                "  instance_remote: git@example.invalid:test/instance.git\n",
                encoding="utf-8",
            )

            self.assertEqual(default_data_dir(instance), instance.parent / "ummanu-data")

    def test_unauthenticated_worker_resource_is_not_claimed(self) -> None:
        self.start_dispatcher()
        self.runtime.head_readiness = lambda _head: HeadReadiness(
            "openai-sub", "unauthenticated", "resource authentication failed", 1.0
        )

        result = self.tick()

        self.assertEqual(result["action"], "resource-not-ready")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ready")
        self.assertNotIn("prepare_worker", self.host.calls)

    def test_unavailable_worker_resource_is_not_claimed(self) -> None:
        self.start_dispatcher()
        self.runtime.head_readiness = lambda _head: HeadReadiness(
            "openai-sub", "unavailable", "resource provider is unavailable", 1.0
        )

        result = self.tick()

        self.assertEqual(result["action"], "resource-not-ready")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ready")
        self.assertNotIn("prepare_worker", self.host.calls)

    def test_unready_retry_does_not_create_an_attempt(self) -> None:
        self.start_dispatcher()
        self.runtime.head_readiness = lambda _head: HeadReadiness(
            "openai-sub", "unavailable", "resource provider is unavailable", 1.0
        )
        payload: dict[str, Any] = {}

        result = self.runtime._claim(self.reader.show("ummanu-510"), {}, payload, "old-attempt")

        self.assertEqual(result["action"], "resource-not-ready")
        self.assertNotIn("attempt_id", payload)
        self.assertNotIn("attempts", payload)

    def test_an_unknown_worker_resource_claims_the_card_on_the_next_head(self) -> None:
        self.start_dispatcher()
        self.chained_heads()
        self.runtime.head_readiness = self.readiness_by_resource(
            {"openai-sub": ("unknown", "probe returned an unclassified failure")}
        )

        result = self.tick()

        self.assertEqual(result["head"], "claude-opus")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        self.assertIn("prepare_worker", self.host.calls)

    def test_an_all_unknown_worker_chain_leaves_the_card_in_ready(self) -> None:
        self.start_dispatcher()
        self.chained_heads()
        unknown = ("unknown", "probe returned an unclassified failure")
        self.runtime.head_readiness = self.readiness_by_resource({"openai-sub": unknown, "claude-sub": unknown})

        result = self.tick()

        self.assertEqual(result["action"], "resource-not-ready")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ready")
        self.assertNotIn("prepare_worker", self.host.calls)
        self.assertEqual(
            [entry["head"] for entry in result["failover"]["worker"]["rejected"]],
            ["codex", "claude-opus"],
        )

    def test_unavailable_reviewer_resource_does_not_launch_reviewer(self) -> None:
        record = DispatcherRecord(
            worker="ummanu-510-pilot",
            workspace=str(self.data_dir / "workspaces" / "pilot"),
            handle="term:pilot",
            head="codex",
            review_head="codex-reviewer",
            attempt_id="attempt",
            comment_baseline=0,
            review_baseline=0,
            state="review_starting",
            claimed_at=1.0,
        )
        self.runtime.head_readiness = lambda _head: HeadReadiness(
            "openai-sub", "unavailable", "resource provider is unavailable", 1.0
        )

        result = start_reviewer(
            self.runtime,
            self.reader.show("ummanu-510"),
            {},
            record,
            "attempt",
            action="review-started",
            payload={},
        )

        self.assertEqual(result["action"], "review-resource-not-ready")
        self.assertFalse(self.host.reviews)

    def test_unavailable_reviewer_resource_uses_the_green_infrastructure_ceiling(self) -> None:
        self.start_dispatcher()
        self._run_worker_to_validate()
        record = self._record_of()
        record.gate_state = "green"
        record.gate_attestation = {"validated_sha": self.host.commit}
        record.state = "review_starting"
        self.runtime.head_readiness = lambda _head: HeadReadiness(
            "openai-sub", "unavailable", "resource provider is unavailable", 1.0
        )
        payload = self.runtime.production_state.load()
        records = {"ummanu-510": record}

        result = start_reviewer(
            self.runtime,
            self.reader.show("ummanu-510"),
            records,
            record,
            record.attempt_id,
            action="review-started",
            payload=payload,
        )

        self.assertEqual(result["action"], "review-infrastructure-retry")
        self.assertEqual(record.review_infra_failures, 1)
        self.assertFalse(self.host.reviews)

    def test_reviewer_resource_check_failure_uses_the_exact_green_ceiling(self) -> None:
        limit = self._bound_review_infra_retries(2)
        self.start_dispatcher()
        self._run_worker_to_validate()
        record = self._record_of()
        record.gate_state = "green"
        record.gate_attestation = {"validated_sha": self.host.commit}
        record.state = "review_starting"
        payload = self.runtime.production_state.load()
        records = {"ummanu-510": record}
        self.runtime.head_readiness = lambda _head: (_ for _ in ()).throw(
            HostError("review profile disappeared")
        )

        held = start_reviewer(
            self.runtime,
            self.reader.show("ummanu-510"),
            records,
            record,
            record.attempt_id,
            action="review-started",
            payload=payload,
        )
        blocked = start_reviewer(
            self.runtime,
            self.reader.show("ummanu-510"),
            records,
            record,
            record.attempt_id,
            action="review-started",
            payload=payload,
        )

        self.assertEqual(held["action"], "review-infrastructure-retry")
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(record.review_infra_failures, limit)
        self.assertEqual(record.gate_state, "green")
        self.assertFalse(self.host.reviews)

    def test_reviewer_split_fallback_reason_is_visible_in_the_tick(self) -> None:
        self.start_dispatcher()
        self._run_worker_to_validate()
        self.host.review_launch_fallback_reason = "terminal_split_source_not_found"

        result = self.tick()

        self.assertEqual(result["action"], "review-started")
        self.assertEqual(result["reviewer_fallback_reason"], "terminal_split_source_not_found")

    def test_unwritable_reviewer_launch_intent_uses_the_green_infrastructure_ceiling(self) -> None:
        self.start_dispatcher()
        self._run_worker_to_validate()
        record = self._record_of()
        record.gate_state = "green"
        record.gate_attestation = {"validated_sha": self.host.commit}
        record.state = "review_starting"
        payload = self.runtime.production_state.load()
        records = {"ummanu-510": record}
        real_save = self.runtime.save_records

        with mock.patch.object(self.runtime, "save_records", side_effect=[OSError("disk full"), None]):
            result = start_reviewer(
                self.runtime,
                self.reader.show("ummanu-510"),
                records,
                record,
                record.attempt_id,
                action="review-started",
                payload=payload,
            )
        real_save(payload, records)

        self.assertEqual(result["action"], "review-infrastructure-retry")
        self.assertIn("disk full", result["reason"])
        self.assertEqual(record.review_infra_failures, 1)
        self.assertEqual(record.launch_intent, {})
        self.assertFalse(self.host.reviews)

    # secretary-1165. A dead resource used to end every one of these the same way — the card sat in
    # Ready until an operator moved it by hand — because the claim read one head and stopped there.
    # It now walks the chain the canon writes down, and the cases below are the four answers that
    # walk can have: another family, another family after a spent quota, nothing, and a transfer
    # that would have left the card reviewing itself.

    def test_a_red_resource_claims_the_card_on_the_live_family(self) -> None:
        self.start_dispatcher()
        self.chained_heads()
        self.runtime.head_readiness = self.readiness_by_resource(
            {"openai-sub": ("unavailable", "resource provider is unavailable")}
        )

        result = self.tick()

        self.assertEqual(result["step"], "claim")
        self.assertEqual((result["head"], result["preferred_head"]), ("claude-opus", "codex"))
        routing = self.reader.show("ummanu-510")["routing"]
        self.assertEqual(routing["resolved_worker_head"], "claude-opus")
        self.assertEqual(routing["resolved_review_head"], "claude-default")
        self.assertIn("prepare_worker", self.host.calls)

    def test_a_spent_quota_claims_the_card_on_the_live_family(self) -> None:
        """The 2026-08-06 canary exactly: openai-sub out of quota mid-sprint. Two launches and a
        round went into it then; the card now starts on the other subscription instead."""
        self.start_dispatcher()
        self.chained_heads()
        self.runtime.head_readiness = self.readiness_by_resource(
            {"openai-sub": ("exhausted", "resource quota is spent")}
        )

        result = self.tick()

        self.assertEqual(result["head"], "claude-opus")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")
        record = self.runtime.production_state.records(self.runtime.production_state.load())[
            "ummanu-510"
        ]
        self.assertEqual((record.head, record.preferred_head), ("claude-opus", "codex"))
        self.assertEqual(record.preferred_review_head, "codex-reviewer")

    def test_the_substituted_head_is_written_onto_the_card_and_the_journal(self) -> None:
        """Whoever reads the card afterwards — the reviewer, the observer, a retro — has to be able
        to see that this work was not done by the head the card asks for."""
        self.start_dispatcher()
        self.chained_heads()
        self.runtime.head_readiness = self.readiness_by_resource(
            {"openai-sub": ("exhausted", "resource quota is spent")}
        )

        self.tick()

        failover = [line for line in self.card_comments() if "Head failover" in line]
        self.assertEqual(len(failover), 1)
        self.assertIn("Worker head claude-opus instead of codex", failover[0])
        self.assertIn("resource quota is spent", failover[0])
        worker = self.routing_history()[-1].worker
        self.assertEqual((worker.head, worker.head_source), ("claude-opus", "fallback"))

    def test_no_live_family_leaves_the_card_in_ready_and_names_the_dead_resources(self) -> None:
        self.start_dispatcher()
        self.chained_heads()
        self.runtime.head_readiness = self.readiness_by_resource(
            {
                "openai-sub": ("exhausted", "resource quota is spent"),
                "claude-sub": ("unavailable", "resource provider is unavailable"),
            }
        )

        result = self.tick()

        self.assertEqual(result["action"], "resource-not-ready")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ready")
        self.assertNotIn("prepare_worker", self.host.calls)
        self.assertIn("codex on openai-sub is exhausted (resource quota is spent)", result["reason"])
        self.assertIn(
            "claude-opus on claude-sub is unavailable (resource provider is unavailable)",
            result["reason"],
        )
        self.assertEqual(
            [entry["head"] for entry in result["failover"]["worker"]["rejected"]],
            ["codex", "claude-opus"],
        )

    def test_a_transfer_that_would_review_its_own_work_is_refused(self) -> None:
        """Both roles' chains land on one head. That is not a weaker review, it is no review, so
        the card waits in Ready with the reason rather than being claimed."""
        self.start_dispatcher()
        self.catalog.profiles["codex"] = dict(self.catalog.profiles["codex"], fallback=["claude-opus"])
        self.catalog.profiles["codex-reviewer"] = dict(
            self.catalog.profiles["codex-reviewer"], fallback=["claude-opus"]
        )
        self.runtime.head_readiness = self.readiness_by_resource(
            {"openai-sub": ("exhausted", "resource quota is spent")}
        )

        result = self.tick()

        self.assertEqual(result["action"], "failover-collapses-roles")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "ready")
        self.assertNotIn("prepare_worker", self.host.calls)
        self.assertIn("worker and reviewer on the same head claude-opus", result["reason"])

    def test_a_review_skipped_card_is_claimed_whatever_the_reviewer_chain_says(self) -> None:
        """No reviewer is launched for a review-skipped card, so its chain cannot collapse the roles."""
        self.start_dispatcher()
        self.board.save_metadata(12, review="skipped")
        self.catalog.profiles["codex"] = dict(self.catalog.profiles["codex"], fallback=["claude-opus"])
        self.catalog.profiles["codex-reviewer"] = dict(
            self.catalog.profiles["codex-reviewer"], fallback=["claude-opus"]
        )
        self.runtime.head_readiness = self.readiness_by_resource(
            {"openai-sub": ("exhausted", "resource quota is spent")}
        )

        result = self.tick()

        self.assertNotEqual(result.get("action"), "failover-collapses-roles")
        self.assertIn("prepare_worker", self.host.calls)
        self.assertNotEqual(self.reader.show("ummanu-510")["state"], "ready")
        record = self.runtime.production_state.load()["records"]["ummanu-510"]
        self.assertEqual((record["head"], record["review_head"]), ("claude-opus", "codex-reviewer"))

    def test_one_canon_head_for_both_roles_is_still_claimed(self) -> None:
        """The refusal above is about failover, not about role routing: an installation that points
        both roles at one head has decided that itself, and a green resource still claims."""
        self.start_dispatcher()
        self.catalog.role_defaults = dict(
            self.catalog.role_defaults, new_card="claude-opus", reviewer="claude-opus"
        )

        result = self.tick()

        self.assertEqual(result["step"], "claim")
        self.assertEqual(self.reader.show("ummanu-510")["state"], "in_progress")

    def test_a_chain_entry_that_left_the_registry_is_not_launched(self) -> None:
        """A canon may name a profile that a later edit removed. The walk drops it rather than
        pinning the claim to a head nothing can start: an unknown head has no resource to probe,
        so the walk rejects it as `missing` before asking its readiness."""
        self.start_dispatcher()
        self.catalog.profiles["codex"] = dict(
            self.catalog.profiles["codex"], fallback=["claude-retired", "claude-opus"]
        )
        self.runtime.head_readiness = self.readiness_by_resource(
            {"openai-sub": ("exhausted", "resource quota is spent")}
        )

        choice = self.runtime.resolve_head("codex")
        result = self.tick()

        self.assertEqual(result["head"], "claude-opus")
        self.assertEqual(
            [(head, readiness.status) for head, readiness in choice.rejected],
            [("codex", "exhausted"), ("claude-retired", "missing")],
        )
