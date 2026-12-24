from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from tests.fakes.marker_audit import MarkerAudit
from ummanu.board.host import MarkerComment
from ummanu.board.marker_payload import DecisionPayload, ReportPayload, VerdictPayload
from ummanu.board.models import Actor, EventKind
from ummanu.board.sql_host import SqlBoardHost
from ummanu.board.transitions import BoardProtocolError


class MarkerPayloadTests(unittest.TestCase):
    def test_report_dictionary_normalizes_without_changing_wire_shape(self) -> None:
        data = {
            "marker": "report:blocked",
            "body": "dependency is unavailable",
            "status": "blocked",
            "classification": "external_fact",
            "body_sha256": "a" * 64,
        }
        operation = MarkerComment(
            "card:1",
            EventKind.CARD_REPORTED,
            Actor("worker", "worker-1"),
            data["body"],
            data,
        )
        self.assertIsInstance(operation.payload, ReportPayload)
        self.assertEqual(operation.data, data)

    def test_partial_report_dictionary_keeps_its_commit(self) -> None:
        data = {
            "marker": "report:partial",
            "body": "## Done\nparser\n## Not working\nwriter\n## Propose to extract\nwriter",
            "status": "partial",
            "classification": None,
            "partial_commit": "f" * 40,
        }
        operation = MarkerComment(
            "card:1",
            EventKind.CARD_REPORTED,
            Actor("worker", "worker-1"),
            data["body"],
            data,
        )
        self.assertIsInstance(operation.payload, ReportPayload)
        self.assertEqual(operation.payload.partial_commit, "f" * 40)
        self.assertEqual(operation.data, data)

    def test_typed_partial_report_projects_its_commit(self) -> None:
        payload = ReportPayload("partial", "progress", partial_commit="e" * 40)
        self.assertEqual(
            payload.to_event_data(),
            {"marker": "report:partial", "body": "progress", "status": "partial", "partial_commit": "e" * 40},
        )
        with self.assertRaisesRegex(ValueError, "no classification"):
            ReportPayload("partial", "progress", classification="external_fact")

    def test_verdict_dictionary_normalizes_without_changing_wire_shape(self) -> None:
        data = {
            "marker": "review:green",
            "body": "checks passed",
            "status": "green",
            "specification_revision": "specification-1",
        }
        operation = MarkerComment(
            "card:1",
            EventKind.CARD_VERDICTED,
            Actor("reviewer", "reviewer-1"),
            data["body"],
            data,
        )
        self.assertIsInstance(operation.payload, VerdictPayload)
        self.assertEqual(operation.data, data)

    def test_decision_dictionary_keeps_recovery_and_lineage_evidence(self) -> None:
        data = {
            "marker": "decision:rework",
            "body": "keep the repair local",
            "decision": "rework",
            "body_sha256": "a" * 64,
            "assessment_visit": "assessment-1",
            "description_sha256": "b" * 64,
            "specification_revision": "specification-1",
            "protocol_prerequisites": ["worker_local_broad_check_receipt"],
        }
        operation = MarkerComment(
            "card:1",
            EventKind.CARD_DECIDED,
            Actor("observer", "observer-1"),
            data["body"],
            data,
        )
        self.assertIsInstance(operation.payload, DecisionPayload)
        self.assertEqual(operation.data, data)

    def test_typed_payload_projects_the_released_dictionary(self) -> None:
        payload = DecisionPayload("accept", "ship it", ("worker_local_broad_check_receipt",))
        operation = MarkerComment(
            "card:1",
            EventKind.CARD_DECIDED,
            Actor("observer", "observer-1"),
            "ship it",
            payload,
        )
        self.assertEqual(
            operation.data,
            {
                "marker": "decision:accept",
                "body": "ship it",
                "decision": "accept",
                "protocol_prerequisites": ["worker_local_broad_check_receipt"],
            },
        )

    def test_kind_and_marker_must_agree(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsupported marker payload"):
            MarkerComment(
                "card:1",
                EventKind.CARD_VERDICTED,
                Actor("reviewer", "reviewer-1"),
                "checks passed",
                {"marker": "review:red", "body": "checks passed", "status": "green"},
            )


class _MarkerCard:
    """One card behind both seams a marker comment uses: the client's write and the reader's show."""

    def __init__(self, **fields: object) -> None:
        self.task = {
            "id": "task_postgres_468",
            "ref": "ummanu-468",
            "title": "Card",
            "state": "validate",
            "comments": [],
            **fields,
        }
        self.reads = 0
        self.written: list[dict] = []

    def call(self, method: str, **params: object) -> int:
        assert method == "createComment", method
        self.written.append(params)
        self.task["comments"].append({"body": params["content"]})
        return len(self.written)

    def show(self, reference: str) -> dict:
        assert reference == "ummanu-468", reference
        self.reads += 1
        return self.task


class MarkerCommentReadTests(unittest.TestCase):
    def report(self, card: _MarkerCard, audit: MarkerAudit):
        host = SqlBoardHost(card, data_dir="/data", audit=audit)  # type: ignore[arg-type]
        operation = MarkerComment(
            "ummanu-468",
            EventKind.CARD_REPORTED,
            Actor("worker", "worker-1"),
            "complete",
            ReportPayload("done", "complete"),
            request_id="round-1",
        )
        with (
            mock.patch("ummanu.board.sql_host.TaskReader", return_value=card),
            mock.patch("ummanu.board.host_protocol.card_markers.TaskReader", return_value=card),
        ):
            return host.marker_comment(operation)

    def test_a_marker_reads_the_card_once_per_step_and_its_replay_once(self) -> None:
        card, audit = _MarkerCard(), MarkerAudit(Path("/data"))
        self.assertFalse(self.report(card, audit).replayed)
        # Admission, the occurrence count, the read before the write and the confirmation.
        self.assertEqual(card.reads, 4)
        self.assertEqual(card.written, [{"task_id": 468, "user_id": 0, "content": "[report:done]\ncomplete"}])
        replay = self.report(card, audit)
        self.assertTrue(replay.replayed)
        self.assertEqual((card.reads, len(card.written)), (5, 1))

    def test_a_card_without_a_number_is_refused_before_the_write(self) -> None:
        card, audit = _MarkerCard(id="task-468"), MarkerAudit(Path("/data"))
        with self.assertRaisesRegex(BoardProtocolError, "invalid Card"):
            self.report(card, audit)
        self.assertEqual(card.written, [])
        self.assertIsNone(audit.event("round-1"))


if __name__ == "__main__":
    unittest.main()
