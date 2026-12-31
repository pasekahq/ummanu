"""Public task reader and writer over the Pipeline PostgreSQL board."""

from __future__ import annotations

import contextlib
import json
import os
import re
import uuid
from collections.abc import Callable, Collection, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ummanu.board import (
    e2e_record,
    owner_events,
    po_execution as execution_field,
    po_origin as origin_field,
    wait_card,
)
from ummanu.board.backend import BOARD_STORE_KIND, entity_id
from ummanu.board.blocked_rework import (
    BLOCKED_VISIT_KEY,
    blocked_decision_refusal,
    blocked_rework,
    return_blocked_rework,
)
from ummanu.board.card_transitions import (
    DECISION_BOUND_ROLES,
    CardMoveFacts,
    CardMoveReasonRequired,
    CardTransitionForbidden,
    admit_card_move,
    forbidden_move_message,
)
from ummanu.board.completion_evidence import (
    PO_COMPLETION_MARKERS,
    has_candidate,
    infra_report_fields,
    is_headless,
    is_po_executed,
    is_wait,
    partial_report_fields,
    po_completion_fields,
    render_po_completion_record,
    research_report_refusal,
    review_required,
)
from ummanu.board.estimate import (
    estimate_view,
)
from ummanu.board.events import BoardEventPending
from ummanu.board.extension_bag import EXTENSION_BAG
from ummanu.board.host import MutationResult, TransitionRequest
from ummanu.board.legacy_codec import (
    TASK_KNOWN_METADATA as _KNOWN_METADATA,
    TASK_STATE_BY_COLUMN as _STATE_BY_COLUMN,
    nonnegative_int as _nonnegative_int,
    positive_int as _positive_int,
    text as _text,
)
from ummanu.board.marker_payload import (
    BLOCK_CLASSIFICATION_VALUES,
    DECISION_VALUES,
    REPORT_DONE,
    REPORT_STATUSES,
    REVIEW_GREEN,
    VERDICT_STATUSES,
    BlockClassification,
    ReportStatus,
    TaskDecision,
    VerdictStatus,
    decision_marker,
    report_marker,
    review_marker,
)
from ummanu.board.models import Actor, CardState, EntityKind, EventKind, RelatedRefs
from ummanu.board.owner_handover import (
    CLEAR_MARK,
    HANDED_TO_OWNER,
    OWNER,
    OWNER_ANSWER,
    OWNER_ANSWER_RECORDED,
    OWNER_ESCALATION,
    OWNER_ROLE,
    attention_record,
    carries_mark_fields,
    current_handover,
    mark_values,
    owner_answer_event_ids,
    owner_comments_since_handover,
    po_episode,
    relay_line,
    relayed_owner_answer,
    render_handover_comment,
    waiting_owner,
)
from ummanu.board.production_rights import (
    touches_production as card_production,
)
from ummanu.board.protocol_artifacts import ArtifactOwnershipViolation, validate_rework_prerequisites
from ummanu.board.review_blockers import BLOCKER, open_blockers, repeated_open_blockers
from ummanu.board.roles import (
    BOARD_ROLES,
    COMMENT_ROLES,
    EDIT_ROLES,
    Role,
)
from ummanu.board.task_routing import (
    ACTIVE_STATES,
    DECIDED_TARGETS,
    DECISION_TARGETS,
    EDITABLE_STATES,
    UNDECIDED_EXITS,
    TaskMetadata,
    TaskReview,
    impact_bounds_refusal,
)
from ummanu.board.transitions import BoardProtocolError
from ummanu.dispatch.cleanup_journal import CleanupJournal as CleanupJournal
from ummanu.dispatch.ownership import (
    bulk_lane as bulk_lane,
    capacity_serialized,
    reference_lock as reference_lock,
)
from ummanu.kernel.capacity_policy import (
    DEFAULT_CODE_CONCURRENCY,
    DEFAULT_HEAD_CAPACITY,
    code_slot_wait,
    head_slot_wait,
)
from ummanu.kernel.errors import TaskError as TaskError
from ummanu.runtime.redact import redact, secret_store_refused
from ummanu.runtime.role_env import RUNTIME_ENV_FILE_ENVS, runtime_env_path

if TYPE_CHECKING:
    from ummanu.board.sql_cards import SqlCardClient
    from ummanu.dispatch.gate_receipt import AcceptedGreenGate

from ummanu.board.task_protocol.creation import TaskCreationMixin
from ummanu.board.task_protocol.dispatcher import DispatcherTaskWrites
from ummanu.board.task_protocol.recovery import RecoveryMixin
from ummanu.board.task_protocol.rows import (
    _BATCH_CHUNK as _BATCH_CHUNK,
    _CODEX_LAUNCH_MODES as _CODEX_LAUNCH_MODES,
    _MARKER_EVENT_ACTIONS as _MARKER_EVENT_ACTIONS,
    _READY_RESET_METADATA as _READY_RESET_METADATA,
    _TYPED_RECORD_TYPES as _TYPED_RECORD_TYPES,
    _WAIT_FIELDS as _WAIT_FIELDS,
    MASQUERADE as MASQUERADE,
    PO_SESSION_KEY as PO_SESSION_KEY,
    POST_MERGE_CI_KEY as POST_MERGE_CI_KEY,
    POST_MERGE_CI_RESULTS as POST_MERGE_CI_RESULTS,
    POST_MERGE_DISPOSITION_KEY,
    REJECTED_CANDIDATE_KEY,
    RELEASE_MERGE_KEY as RELEASE_MERGE_KEY,
    RUNTIME_TAILS as RUNTIME_TAILS,
    STALE_ROUND_KEY,
    WAIT_OUTCOME_KEY as WAIT_OUTCOME_KEY,
    ArtifactOwnershipTaskError as ArtifactOwnershipTaskError,
    SprintReservationUnverifiable as SprintReservationUnverifiable,
    _artifact_ownership_refusal_request_id as _artifact_ownership_refusal_request_id,
    _audit_repair_required as _audit_repair_required,
    _blocker_refs as _blocker_refs,
    _charge_time as _charge_time,
    _check_execution_record as _check_execution_record,
    _check_open,
    _CommittedWriteError as _CommittedWriteError,
    _create_metadata as _create_metadata,
    _create_metadata_values as _create_metadata_values,
    _digest as _digest,
    _dispatcher_record_has_live_work as _dispatcher_record_has_live_work,
    _done_retention_request_id as _done_retention_request_id,
    _event_action as _event_action,
    _event_payload as _event_payload,
    _has_archive_reason as _has_archive_reason,
    _is_steward_report as _is_steward_report,
    _is_steward_report_card as _is_steward_report_card,
    _matches_optional as _matches_optional,
    _matching_swimlane as _matching_swimlane,
    _normalize_comment as _normalize_comment,
    _now as _now,
    _origin_request as _origin_request,
    _po_card_create_refusal as _po_card_create_refusal,
    _projection_slice as _projection_slice,
    _ready_cleanup_incomplete as _ready_cleanup_incomplete,
    _revision as _revision,
    _rfc3339 as _rfc3339,
    _sprint_guard_denial_request_id as _sprint_guard_denial_request_id,
    _sprint_guard_override_request_id as _sprint_guard_override_request_id,
    _target_column_id as _target_column_id,
    _task_is_active as _task_is_active,
    _task_metadata as _task_metadata,
    _task_number as _task_number,
    _transition_reason as _transition_reason,
    _wait_request as _wait_request,
    admit_role as admit_role,
    all_project_cards as all_project_cards,
    assessment_decision_lock as assessment_decision_lock,
    assessment_resolution as assessment_resolution,
    durability_dirt as durability_dirt,
    is_dispatcher_hotfix as is_dispatcher_hotfix,
    is_merged_release as is_merged_release,
    is_significant_card_event as is_significant_card_event,
    is_significant_observer_event as is_significant_observer_event,
    next_project_reference as next_project_reference,
    partial_report_park,
    post_merge_ci_fact as post_merge_ci_fact,
    project_card_by_id as project_card_by_id,
    project_card_by_reference as project_card_by_reference,
    recorded_card_transition as recorded_card_transition,
    specification_revision as specification_revision,
    standing_decision as standing_decision,
    workspace_dirt as workspace_dirt,
    workspace_head,
)
from ummanu.board.task_protocol.sprint_guard import SprintGuardMixin


class TaskReader:
    def __init__(self, client: SqlCardClient, board_name: str = "Pipeline") -> None:
        self.client = client
        self.board_name = board_name

    def capacity_peers(self) -> list[dict[str, Any]]:
        """Live capacity keys, independent of a tick's selection snapshot."""
        from ummanu.board.sql_cards import SqlCardClient

        if isinstance(self.client, SqlCardClient):
            return [{"ref": reference} for reference in self.client.call("getCapacityReferences")]
        return self.list(states=set(ACTIVE_STATES))

    def list(
        self,
        *,
        states: set[str] | None = None,
        project: str | None = None,
        sprint: str | None = None,
        include_archived: bool = False,
        of_sprints: Collection[str] | None = None,
    ) -> list[dict[str, Any]]:
        """List active cards; `include_archived` adds archived history before filtering.

        `of_sprints` reads only the cards linked to those sprints, archived ones included. The store
        filters them, so the cost does not grow with the board's history.
        """
        project_id, columns, swimlanes = self._board()
        cards: Any
        if of_sprints is not None:
            cards = self.client.call("getSprintCards", references=sorted(of_sprints))
        elif include_archived:
            cards = all_project_cards(self.client, project_id)
        else:
            cards = self.client.call("getAllTasks", project_id=project_id, status_id=1) or []
        if not isinstance(cards, list):
            raise TaskError("backend_error", "board store returned an invalid task list", 1)
        rows = [card for card in cards if isinstance(card, dict)]
        # One batched read: metadata is stored per task, so reading it row by row costs a round trip each.
        metadata = self._metadata_of(rows)
        result = []
        for card in rows:
            normalized = self._normalize(
                card, columns, swimlanes, metadata[_task_number(card)], comments=None
            )
            if states and normalized["state"] not in states:
                continue
            if project is not None and normalized["project"] != project:
                continue
            if sprint is not None and normalized["sprint"] != sprint:
                continue
            result.append(normalized)
        self._attach_origin_returns(result)
        return sorted(result, key=lambda task: (task["state"], task["position"], task["ref"], task["id"]))

    def archived_after_merge_cards(self) -> list[dict[str, Any]]:
        """Archived e2e carriers/marks, without the archive's comments or unrelated rows."""
        project_id, columns, swimlanes = self._board()
        rows = self.client.call("getArchivedAfterMergeTasks", project_id=project_id)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise TaskError("backend_error", "board store returned invalid archived carriers", 1)
        metadata = self._metadata_of(rows)
        return [
            self._normalize(row, columns, swimlanes, metadata[_task_number(row)], comments=None)
            for row in rows
        ]

    def _attach_origin_returns(self, cards: list[dict[str, Any]]) -> None:
        """Fill each delegated card's `origin.returns` from its outbox rows, in one read.

        The outbox (`board/origin_outbox.py`) is the one record of what a card owes its origin session
        and what was delivered.
        """
        delegated = [card for card in cards if isinstance(card.get("origin"), dict)]
        if not delegated:
            return
        from ummanu.board.origin_outbox import outbox_for

        outbox = outbox_for(self.client)
        if outbox is None:
            return
        rows = outbox.rows_for(card["ref"] for card in delegated)
        for card in delegated:
            card["origin"]["returns"] = [row.to_json() for row in rows.get(card["ref"], [])]

    def steward_reports_in_progress(self, project: str) -> list[dict[str, Any]]:
        """The steward report cards In progress for `project`: reference, `date_moved` and report marker only.

        A steward dispatch uses it to decide whether a sweep is already running.
        """
        project_id, columns, _ = self._board()
        in_progress_id = next(
            (identifier for identifier, title in columns.items() if title == "In progress"), None
        )
        if in_progress_id is None:
            raise TaskError("backend_error", "board schema is invalid", 1)
        raw = self.client.call("getAllTasks", project_id=project_id, status_id=1) or []
        if not isinstance(raw, list):
            raise TaskError("backend_error", "board store returned an invalid task list", 1)
        cards = [
            card
            for card in raw
            if isinstance(card, dict) and _positive_int(card.get("column_id")) == in_progress_id
        ]
        metadata = self._metadata_of(cards)
        reports: list[dict[str, Any]] = []
        for card in cards:
            task_id = _task_number(card)
            meta = metadata[task_id]
            if meta.get("project") != project or meta.get("steward_report") != "1":
                continue
            reports.append(
                {
                    "reference": _text(card.get("reference")),
                    "date_moved": _positive_int(card.get("date_moved")),
                    "steward_report": "1",
                }
            )
        return reports

    def steward_signal_cards(
        self, *, states: set[str] | None = None, project: str | None = None
    ) -> list[dict[str, Any]]:
        """The active-card fields steward anomaly reads need; deliberately narrower than :meth:`list`."""
        if states is not None and (unknown := states - set(_STATE_BY_COLUMN.values())):
            raise TaskError("validation", f"unknown task states: {sorted(unknown)}", 2)
        project_id, columns, _ = self._board()
        raw = self.client.call("getAllTasks", project_id=project_id, status_id=1)
        if not isinstance(raw, list) or any(not isinstance(card, dict) for card in raw):
            raise TaskError("backend_error", "board store returned an invalid task list", 1)
        metadata = self._metadata_of(raw)
        cards: list[dict[str, Any]] = []
        for card in raw:
            task_id = _task_number(card)
            column = columns.get(_positive_int(card.get("column_id")) or -1)
            state = _STATE_BY_COLUMN.get(column or "")
            if state is None:
                raise TaskError("backend_error", "board schema is invalid", 1)
            meta = metadata[task_id]
            card_project = _text(meta.get("project"))
            if states is not None and state not in states:
                continue
            if project is not None and card_project != project:
                continue
            cards.append(
                {
                    "reference": _text(card.get("reference")),
                    "state": state,
                    "column": column,
                    "project": card_project,
                    "date_moved": _positive_int(card.get("date_moved")),
                    "steward_report": _text(meta.get("steward_report")),
                }
            )
        return cards

    def done_retention_candidates(self) -> list[dict[str, Any]]:
        """Reference and `date_moved` of every active Done card, for Done-retention cleanup.

        Costs one active-board snapshot and one metadata batch.
        """
        project_id, columns, _ = self._board()
        done_id = next((identifier for identifier, title in columns.items() if title == "Done"), None)
        if done_id is None:
            raise TaskError("backend_error", "board schema is invalid", 1)
        raw = self.client.call("getAllTasks", project_id=project_id, status_id=1)
        if not isinstance(raw, list) or any(not isinstance(card, dict) for card in raw):
            raise TaskError("backend_error", "board store returned an invalid task list", 1)
        done = [
            card for card in raw if _positive_int(card.get("column_id")) == done_id and _task_is_active(card)
        ]
        metadata = self._metadata_of(done)
        candidates: list[dict[str, Any]] = []
        for card in done:
            task_id = _task_number(card)
            # Products and Issues can sit in a task column but are not retention candidates.
            if metadata[task_id].get("record_type") in _TYPED_RECORD_TYPES:
                continue
            candidates.append(
                {
                    "reference": _text(card.get("reference")),
                    "date_moved": _positive_int(card.get("date_moved")),
                }
            )
        return sorted(candidates, key=lambda candidate: str(candidate["reference"]))

    def export(self) -> list[dict[str, Any]]:
        """The complete legacy checkpoint projection, comments included, in bounded board reads."""
        # The installed head registry is the authority for legacy effective-head values.
        from ummanu.board.sql_cards import SqlCardClient
        from ummanu.runtime.heads import HeadRegistryError, default_head, reviewer_head

        def role_default_or_blank(lookup: Callable[[], str]) -> str:
            # A role without a registry default leaves the effective head blank: a read must not refuse.
            try:
                return lookup()
            except HeadRegistryError:
                return ""

        project_id, columns, swimlanes = self._board()
        cards = (
            self.client.call("getBoardRows", project_id=project_id)
            if isinstance(self.client, SqlCardClient)
            else all_project_cards(self.client, project_id)
        )
        if not isinstance(cards, list):
            raise TaskError("backend_error", "board store returned an invalid task list", 1)
        rows = [card for card in cards if isinstance(card, dict)]
        task_ids = [_task_number(card) for card in rows]
        answers = self.client.call_batch(
            (method, {"task_id": task_id})
            for task_id in task_ids
            for method in ("getTaskMetadata", "getAllComments")
        )
        result = []
        for index, card in enumerate(rows):
            meta = _task_metadata(answers[index * 2])
            raw_comments = answers[index * 2 + 1] or []
            if not isinstance(raw_comments, list):
                raise TaskError("backend_error", "board store returned invalid task comments", 1)
            task_id = task_ids[index]
            head = _text(meta.get("head"))
            review = _text(meta.get("review_head"))
            result.append(
                {
                    "id": task_id,
                    "reference": _text(card.get("reference")),
                    "title": _text(card.get("title")),
                    "description": _text(card.get("description")),
                    "column": columns.get(_positive_int(card.get("column_id")) or -1, ""),
                    "swimlane": swimlanes.get(_positive_int(card.get("swimlane_id")) or -1, ""),
                    "position": _nonnegative_int(card.get("position")),
                    "date_moved": _positive_int(card.get("date_moved")),
                    "closed": not _task_is_active(card),
                    "metadata": meta,
                    "task_type": _text(meta.get("task_type")),
                    "project": _text(meta.get("project")),
                    "blocked_by": _text(meta.get("blocked_by")),
                    "head": head,
                    "effective_head": _text(meta.get("resolved_head"))
                    or head
                    or role_default_or_blank(default_head),
                    "review_head": review,
                    "effective_review_head": (
                        _text(meta.get("resolved_review_head"))
                        or review
                        or role_default_or_blank(reviewer_head)
                    ),
                    "claim": _text(meta.get("claim")),
                    "slug": _text(meta.get("slug")),
                    "base_branch": _text(meta.get("base_branch")),
                    "seed_ref": _text(meta.get("seed_ref")),
                    "supersedes": _text(meta.get("supersedes")),
                    "comments": [
                        {
                            "ts": _text(comment.get("date_creation")),
                            "text": _text(comment.get("comment")),
                        }
                        for comment in raw_comments
                        if isinstance(comment, dict)
                    ],
                }
            )
        return result

    def restore_snapshot(self) -> dict[str, dict[str, Any]]:
        """Every active or archived card by reference, normalized with comments; an open row wins a duplicate.

        Recovery reads it after its setup writes and again for final parity.
        """
        project_id, columns, swimlanes = self._board()
        rows = [row for row in all_project_cards(self.client, project_id) if isinstance(row, dict)]
        task_ids = [_task_number(row) for row in rows]
        answers = self.client.call_batch(
            (method, {"task_id": task_id})
            for task_id in task_ids
            for method in ("getTaskMetadata", "getAllComments")
        )
        result: dict[str, dict[str, Any]] = {}
        for index, row in enumerate(rows):
            raw_comments = answers[index * 2 + 1] or []
            if not isinstance(raw_comments, list):
                raise TaskError("backend_error", "board store returned invalid task comments", 1)
            card = self._normalize(
                row,
                columns,
                swimlanes,
                _task_metadata(answers[index * 2]),
                comments=[_normalize_comment(value) for value in raw_comments if isinstance(value, dict)],
            )
            previous = result.get(card["ref"])
            if previous is None or (not card.get("closed") and previous.get("closed")):
                result[card["ref"]] = card
        return result

    def show(self, reference: str) -> dict[str, Any]:
        project_id, columns, swimlanes = self._board()
        card = project_card_by_reference(self.client, project_id, reference)
        return self._show_card(card, columns, swimlanes)

    def sprint_e2e_budget(self, sprint_ref: str) -> dict[str, Any] | None:
        """`{budget, used, charges}` of a sprint's e2e run budget, or None for no sprint."""
        return self.client.call("getSprintE2eBudget", sprint_ref=sprint_ref)

    def show_id(self, task_id: int) -> dict[str, Any]:
        """Return one row by board id, without resolving a duplicate reference."""
        project_id, columns, swimlanes = self._board()
        card = project_card_by_id(self.client, project_id, task_id)
        return self._show_card(card, columns, swimlanes)

    def _show_card(
        self,
        card: dict[str, Any] | None,
        columns: dict[int, str],
        swimlanes: dict[int, str],
    ) -> dict[str, Any]:
        if not isinstance(card, dict):
            raise TaskError("not_found", "task was not found", 2)
        task_id = _positive_int(card.get("id"))
        if task_id is None:
            raise TaskError("backend_error", "board store returned an invalid task", 1)
        raw_comments = self.client.call("getAllComments", task_id=task_id) or []
        comments = [_normalize_comment(comment) for comment in raw_comments if isinstance(comment, dict)]
        shown = self._normalize(
            card,
            columns,
            swimlanes,
            _task_metadata(self.client.call("getTaskMetadata", task_id=task_id)),
            comments=comments,
        )
        self._attach_origin_returns([shown])
        return shown

    def _metadata_of(self, cards: list[dict[str, Any]]) -> dict[int, dict[str, str]]:
        """The task metadata of every given row, keyed by board task id, in one batched read."""
        task_ids = [_task_number(card) for card in cards]
        answers = self.client.call_batch(("getTaskMetadata", {"task_id": task_id}) for task_id in task_ids)
        return {task_id: _task_metadata(answer) for task_id, answer in zip(task_ids, answers, strict=True)}

    def _board(self) -> tuple[int, dict[int, str], dict[int, str]]:
        board = self.client.call("getProjectByName", name=self.board_name)
        if not isinstance(board, dict) or (project_id := _positive_int(board.get("id"))) is None:
            raise TaskError("backend_error", "Pipeline board is unavailable", 1)
        columns = {
            identifier: str(column.get("title") or "")
            for column in (self.client.call("getColumns", project_id=project_id) or [])
            if isinstance(column, dict) and (identifier := _positive_int(column.get("id"))) is not None
        }
        swimlanes = {
            identifier: str(swimlane.get("name") or "")
            for swimlane in (self.client.call("getActiveSwimlanes", project_id=project_id) or [])
            if isinstance(swimlane, dict) and (identifier := _positive_int(swimlane.get("id"))) is not None
        }
        return project_id, columns, swimlanes

    def _normalize(
        self,
        card: dict[str, Any],
        columns: dict[int, str],
        swimlanes: dict[int, str],
        meta: dict[str, str],
        *,
        comments: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        task_id = _positive_int(card.get("id"))
        column = columns.get(_positive_int(card.get("column_id")) or -1)
        if task_id is None or column not in _STATE_BY_COLUMN:
            raise TaskError("backend_error", "board schema is invalid", 1)
        ref = _text(card.get("reference"))
        kind = BOARD_STORE_KIND
        result: dict[str, Any] = {
            "id": entity_id("task", task_id),
            "ref": ref,
            "title": _text(card.get("title")),
            "description": _text(card.get("description")),
            "state": _STATE_BY_COLUMN[column],
            "closed": _nonnegative_int(card.get("is_active", card.get("status", 1))) == 0,
            "position": _nonnegative_int(card.get("position")),
            **TaskMetadata.from_legacy(meta, codex_modes=_CODEX_LAUNCH_MODES).to_document_fields(),
            "audit": {
                "created_at": _rfc3339(card.get("date_creation")),
                "updated_at": _rfc3339(card.get("date_modification")),
                "backend": {"kind": kind, f"{kind}_task_id": task_id, "board": self.board_name},
            },
        }
        if meta.get("issues"):
            result["closes_issues"] = meta["issues"].split(",")
        extensions = {key: value for key, value in meta.items() if key not in _KNOWN_METADATA}
        lane = swimlanes.get(_positive_int(card.get("swimlane_id")) or -1)
        if lane:
            extensions["swimlane"] = lane
        if extensions:
            result["extensions"] = {EXTENSION_BAG: extensions}
            # The owner's turn is shown where a reader looks first, not only in the bag.
            if (mark := waiting_owner(result)) is not None:
                result["waiting_owner"] = mark
            if (relayed := relayed_owner_answer(result)) is not None:
                result["relayed_owner_answer"] = relayed
            if (production := card_production(result)) is not None:
                result["touches_production"] = production
        if (estimate := estimate_view(result)) is not None:
            result["estimate"] = estimate
        if (waiting := wait_card.wait_view(result)) is not None:
            result["wait"] = waiting
        # The PO session a delegated card came from, and where its results went.
        if (origin := origin_field.origin_view(result)) is not None:
            result["origin"] = origin
        if (execution := execution_field.assignment(result)) is not None:
            result[execution_field.PO_EXECUTION] = execution.to_document()
        # The e2e runs the dispatcher dispatched for a code card, and their wait cards.
        if (e2e := e2e_record.e2e_view(result)) is not None:
            result["e2e"] = e2e
        if comments is not None:
            result["comments"] = comments
        return result


def task_audit_for(client: Any, data_dir: str | os.PathLike[str] | None = None) -> Any:
    """The card client's own `requests`/`board_events` audit.

    `data_dir` is ignored: SQL-backed card events must never be read from an unrelated file journal.
    """
    from ummanu.board.sql_audit import SqlTaskAudit

    return SqlTaskAudit(client)


class TaskWriter(TaskCreationMixin, DispatcherTaskWrites, SprintGuardMixin, RecoveryMixin):
    """Protocol writes, role guards and normalized audit events."""

    def __init__(
        self,
        client: SqlCardClient,
        *,
        data_dir: str | os.PathLike[str],
        workspace: str | os.PathLike[str] | None = None,
    ) -> None:
        self.client = client
        self.reader = TaskReader(client)
        self.data_dir = Path(data_dir)
        self.instance_dir = Path(client.instance_dir).expanduser().resolve()
        self.audit = task_audit_for(client, data_dir)
        # Imported here so the protocol leaves stay usable by the legacy task reader.
        from ummanu.board.sql_host import SqlBoardHost

        self.board_host = SqlBoardHost(
            client,
            data_dir=os.fspath(data_dir),
            instance=os.fspath(self.instance_dir),
            audit=self.audit,
        )
        self.workspace = Path(workspace) if workspace is not None else None
        self._redaction_cache: tuple[tuple[tuple[str, int, int, int], ...], tuple[str, ...]] | None = None

    def _redaction_values(self) -> tuple[str, ...]:
        """Open the catalog at most once while its on-disk inputs are unchanged."""
        root = self.instance_dir / "secrets"
        paths = [root / "catalog.yaml", root / "installation.key"]
        values_dir = root / "values"
        if secret_store_refused(values_dir):
            return ()  # a confined head can neither read nor leak the store; `redact` scrubs its env
        if values_dir.is_dir():
            paths.extend(sorted(path for path in values_dir.iterdir() if path.is_file()))
        fingerprint: list[tuple[str, int, int, int]] = []
        for path in paths:
            try:
                info = path.stat()
            except OSError:
                fingerprint.append((str(path), -1, -1, -1))
            else:
                fingerprint.append((str(path), info.st_mtime_ns, info.st_size, info.st_mode))
        key = tuple(fingerprint)
        if self._redaction_cache is not None and self._redaction_cache[0] == key:
            return self._redaction_cache[1]
        from ummanu.secret_store import SecretStoreError, redaction_values

        try:
            values = redaction_values(self.instance_dir)
        except SecretStoreError as exc:
            raise TaskError(
                "backend_unavailable", f"board redaction configuration is unavailable: {exc}", 1
            ) from None
        self._redaction_cache = (key, values)
        return values

    def _redact_for_board(self, text: str) -> str:
        """Remove credentials before the text reaches the board or the audit history.

        Every comment is exported into the checkpoint and an interrupted archive keeps its retry body
        locally, so scrubbing happens once here and both copies carry the same safe text.
        """
        # A top-level import would close the config/sprints cycle.
        return redact(
            text,
            env_files=[
                runtime_env_path()
                if any(os.environ.get(name) for name in RUNTIME_ENV_FILE_ENVS)
                else self.instance_dir / "runtime.env"
            ],
            secret_values=self._redaction_values(),
        )

    def comment(
        self, *, role: str, actor: str, reference: str, body: str, request_id: str | None = None
    ) -> dict[str, Any]:
        """One role comment on a card.

        The owner is not a board role: it comments on any card, only as actor `owner`, and a comment on a
        card waiting for the owner is stored as the answer to its handover. Another actor under role `owner`
        gets only the replay of an already committed request. On a sprint-reserved project, roles other
        than po, observer, dispatcher and owner comment only on their own card: an executor on a card of
        the holding sprint, the steward on its report.
        """
        if str(role) == OWNER_ROLE:
            role = OWNER_ROLE
            if actor != OWNER_ROLE and (not request_id or self.audit.committed_event(request_id) is None):
                raise TaskError(
                    "role_forbidden",
                    "a comment with role owner is the owner's own and needs --actor owner; pass on the owner's "
                    "words with `task record-owner-answer`",
                    3,
                )
        else:
            role = self._role(role, COMMENT_ROLES, actor=actor)
        # Fixed before staging so the answer can name its own audit event.
        request_id = request_id or str(uuid.uuid4())
        if (
            role not in {OWNER_ROLE, "po", "observer", "dispatcher"}
            and self.audit.committed_event(request_id) is None
        ):
            task = self.reader.show(reference)
            self._guard_sprint_write(
                role=role,
                actor=actor,
                project=task["project"],
                card_sprint=str(task.get("sprint") or ""),
                linked_sprint=None,
                sprint_override=False,
                sprint_override_reason="",
                request_id=request_id,
                reference=reference,
                steward_report=_is_steward_report_card(task),
                card_executor=role in {"worker", "reviewer"},
            )
        body = self._redact_for_board(body)
        payload = {"marker": role, "body_sha256": _digest(body)}

        def mutation(task: dict[str, Any]) -> None:
            self.client.call(
                "createComment", task_id=_task_number(task), user_id=0, content=f"[{role}]\n{body}"
            )
            if role == OWNER_ROLE and body.strip() and waiting_owner(task) is not None:
                handover = current_handover(self.audit.events(reference))
                if handover is None:
                    raise TaskError("validation", "owner mark has no audited handover", 2)
                occurrence = self.audit.pending_event(request_id)
                self._store_owner_answer(task, handover, body, occurrence)

        return self._write(
            "commented",
            role,
            actor,
            reference,
            request_id,
            payload,
            mutation,
            identity=payload,
        )

    def _store_owner_answer(
        self,
        task: dict[str, Any],
        handover: Any,
        quotation: str,
        occurrence: Any,
        *,
        comments: Any = None,
        relay: dict[str, str] | None = None,
    ) -> None:
        """Store the answer and settle its handover; `relay` holds the fields only a relayed answer has."""
        mark = waiting_owner(task)
        if not quotation.strip():
            raise TaskError("empty_owner_answer", "empty owner comment is not an answer", 2)
        if (
            mark is None
            or occurrence is None
            or task.get("state") != CardState.IN_PROGRESS
            or task.get("closed")
            or self._card_superseded(task["ref"])
        ):
            raise TaskError("validation", "answer requires a current unanswered handover", 2)
        if (handover.get("payload") or {}).get("waiting_owner") != mark["since"]:
            raise TaskError("validation", "owner mark does not match the audited handover epoch", 2)
        answer = {
            "handover_event": handover["event_id"],
            "event_id": occurrence["event_id"],
            "quotation": quotation,
            "mark": mark,
            "po_session": (handover.get("payload") or {}).get(PO_SESSION_KEY, ""),
            "at": occurrence["occurred_at"],
            "channel": "comment" if occurrence["kind"] == "commented" else "conversation",
            **(relay or {}),
        }
        if comments is not None:
            answer["comments"] = comments
        owner_events.settle_required_wait(task["ref"], to=self.client)
        self.client.call(
            "saveTaskMetadata",
            task_id=_task_number(task),
            values={**CLEAR_MARK, OWNER_ESCALATION: "", OWNER_ANSWER: json.dumps(answer)},
        )

    def record_owner_answer(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        handover_event: str,
        quotation: str,
        message_ref: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """PO relays the owner's verbatim answer to one handover; it grants nothing itself.

        The answer names `actor` as its relayer and `message_ref`, when given, as the owner's message.
        """
        role = self._role(role, {Role.PO}, actor=actor)
        if len(actor.strip().splitlines()) != 1:
            raise TaskError("validation", "a relayed answer needs its recording actor on one line", 2)
        relay = {"relayed_by": actor.strip()}
        if message_ref is not None:
            message_ref = self._redact_for_board(message_ref).strip()
            if len(message_ref.splitlines()) != 1:
                raise TaskError("validation", "a message reference is one non-empty line", 2)
            relay["message_ref"] = message_ref
        quotation = self._redact_for_board(quotation)
        if not quotation.strip() or not handover_event.strip():
            raise TaskError("validation", "answer needs a non-empty owner quotation and handover event ID", 2)
        request_id = request_id or str(uuid.uuid4())
        payload = {"handover_event": handover_event, "quotation_sha256": _digest(quotation)}
        # None matches a record without a reference, so adding or dropping one is another payload.
        identity = {**payload, "message_ref": message_ref}
        if message_ref is not None:
            payload["message_ref"] = message_ref

        def mutation(_task: dict[str, Any]) -> None:
            # `_task` was read before the request lock: another write may have settled the handover since.
            task = self.reader.show(reference)
            events = self.audit.events(reference)
            handover = current_handover(events)
            if owner_answer_event_ids(events) and any(
                comment["body"].strip()
                for comment in owner_comments_since_handover(task.get("comments") or [])
            ):
                raise TaskError(
                    "validation",
                    "this handover already has an owner answer; accept that comment before a new handover",
                    2,
                )
            if (
                task.get("closed")
                or task.get("state") != CardState.IN_PROGRESS
                or handover is None
                or handover["event_id"] != handover_event
            ):
                raise TaskError("validation", "answer must name this card's current handover", 2)
            self._store_owner_answer(
                task, handover, quotation, self.audit.pending_event(request_id), relay=relay
            )
            self.client.call(
                "createComment",
                task_id=_task_number(task),
                user_id=0,
                content=f"[po]\n[owner-answer:{handover_event}]\n"
                f"{relay_line(relay['relayed_by'], message_ref)}\n\n{quotation}",
            )

        return self._write(
            OWNER_ANSWER_RECORDED, role, actor, reference, request_id, payload, mutation, identity=identity
        )

    def accept_owner_comment(self, *, actor: str, reference: str, event_id: str) -> dict[str, Any]:
        """Settle a released owner comment as the answer to the current handover, quoting it verbatim.

        Only the dispatcher's recovery path uses this.
        """
        role = self._role("dispatcher", {Role.DISPATCHER}, actor=actor)
        identity = {"owner_comment": event_id}
        request_id = f"owner-comment-answer-{event_id}"

        def mutation(task: dict[str, Any]) -> None:
            events = self.audit.events(reference)
            handover = current_handover(events)
            if handover is None:
                raise TaskError("validation", "no audited handover for this owner comment", 2)
            after = False
            event = None
            for item in events:
                if item.get("event_id") == handover["event_id"]:
                    after = True
                elif (
                    after
                    and item.get("event_id") == event_id
                    and item.get("kind") == "commented"
                    and (item.get("payload") or {}).get("marker") == OWNER_ROLE
                ):
                    event = item
            if event is None:
                raise TaskError("validation", "comment is not an owner answer after this handover", 2)
            for comment in task.get("comments") or []:
                text = str(comment.get("body") or "")
                if comment.get("marker") == OWNER_ROLE and text.startswith("[owner]\n"):
                    text = text[len("[owner]\n") :]
                    if _digest(text) == event["payload"].get("body_sha256"):
                        self._store_owner_answer(
                            task,
                            handover,
                            text,
                            event,
                            comments=owner_comments_since_handover(task.get("comments") or []),
                        )
                        return
            raise TaskError("validation", "audited owner quotation is unavailable", 2)

        return self._write(
            "owner_comment_accepted",
            role,
            actor,
            reference,
            request_id,
            identity,
            mutation,
            identity=identity,
        )

    def _card_superseded(self, reference: str) -> bool:
        return bool(
            getattr(self.client, "credentials", None)
            and self.client._query("SELECT 1 FROM task_supersessions WHERE supersedes = %s", (reference,))
        )

    def escalate_po_card(self, *, actor: str, reference: str, episode: str, reason: str) -> dict[str, Any]:
        """Dispatcher escalates an unresolved persisted PO episode, atomically with its bell."""
        role = self._role("dispatcher", {Role.DISPATCHER}, actor=actor)
        if not reason.strip() or not episode.strip():
            raise TaskError("validation", "escalation requires an episode and explicit reason", 2)
        identity = {"episode": episode}
        request_id = f"po-escalation-{episode}"

        def mutation(task: dict[str, Any]) -> None:
            claim = po_episode(self.audit.events(reference))
            answer = attention_record(task, OWNER_ANSWER)
            expected = answer["event_id"] if answer else (claim["event_id"] if claim else "")
            if (
                self._card_superseded(reference)
                or not is_po_executed(task)
                or task.get("closed")
                or task.get("state") != CardState.IN_PROGRESS
                or waiting_owner(task) is not None
                or expected != episode
            ):
                raise TaskError("attention_resolved", "PO episode was resolved or replaced", 3)
            owner_events.record_required_wait(
                owner_events.PO_CARD_ESCALATED,
                reference,
                reason,
                f"po_card_escalated:{reference}:{episode}",
                to=self.client,
            )
            self.client.call(
                "saveTaskMetadata",
                task_id=_task_number(task),
                values={OWNER_ESCALATION: json.dumps({"episode": episode, "reason": reason})},
            )

        return self._write(
            "po_card_escalated",
            role,
            actor,
            reference,
            request_id,
            {**identity, "reason": reason},
            mutation,
            identity=identity,
        )

    def post_merge_ci(
        self,
        *,
        actor: str,
        reference: str,
        body: str,
        fact: dict[str, Any],
        request_id: str,
    ) -> dict[str, Any]:
        """Record a release's post-merge CI result as one dispatcher comment on the card.

        The observer wake predicate reads the fact from the event payload (`post_merge_ci_fact`); the body
        says the same for a human.
        """
        if str(fact.get("result") or "") not in POST_MERGE_CI_RESULTS:
            raise TaskError(
                "validation", "post-merge CI result must be one of " + ", ".join(POST_MERGE_CI_RESULTS), 2
            )
        return self._dispatcher_fact_comment(actor, reference, body, POST_MERGE_CI_KEY, fact, request_id)

    def stale_round(
        self,
        *,
        actor: str,
        reference: str,
        body: str,
        fact: dict[str, Any],
        request_id: str,
    ) -> dict[str, Any]:
        """Record a stale worker round as one dispatcher comment on the card.

        The observer wake predicate reads the fact from the event payload (`stale_round_fact`).
        """
        if not str(fact.get("rule") or ""):
            raise TaskError("validation", "stale round fact needs its rule", 2)
        return self._dispatcher_fact_comment(actor, reference, body, STALE_ROUND_KEY, fact, request_id)

    def _dispatcher_fact_comment(
        self, actor: str, reference: str, body: str, key: str, fact: dict[str, Any], request_id: str
    ) -> dict[str, Any]:
        role = self._role("dispatcher", COMMENT_ROLES, actor=actor)
        body = self._redact_for_board(body)
        payload = {"marker": role, "body_sha256": _digest(body), key: dict(fact)}
        return self._write(
            "commented",
            role,
            actor,
            reference,
            request_id,
            payload,
            lambda task: self.client.call(
                "createComment", task_id=_task_number(task), user_id=0, content=f"[{role}]\n{body}"
            ),
            identity=payload,
        )

    def _research_report_refusal(self) -> str:
        """The research report directory check, over the checkout the worker reports from."""
        if self.workspace is not None:
            return research_report_refusal(self.workspace)
        try:
            return research_report_refusal(Path.cwd())
        except OSError:
            return ""

    def _require_committed_workspace(self) -> None:
        """Refuse a done or partial report from a dirty checkout.

        The worker runs this from its own workspace, so it can commit and retry in the same session instead
        of having its card Blocked later.
        """
        if self.workspace is not None:
            workspace: Path = self.workspace
        else:
            try:
                workspace = Path.cwd()
            except OSError:
                return
        dirt = workspace_dirt(workspace)
        if not dirt:
            return
        shown = [line[3:].strip().strip('"') for line in dirt[:10]]
        files = ", ".join(shown)
        if len(dirt) > len(shown):
            files += f", +{len(dirt) - len(shown)} more"
        raise TaskError(
            "uncommitted", f"workspace has uncommitted changes: {files}; commit them and retry", 3
        )

    def report(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        kind: str,
        body: str,
        classification: str = "",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Record a worker's report.

        A blocked report must classify its blocker, because an external fact and a wrong task definition are
        repaired by different people. A partial report on a code card pins the committed checkout HEAD as
        `partial_commit`.
        """
        role = self._role(role, {Role.WORKER}, actor=actor)
        body = self._redact_for_board(body)
        if kind not in REPORT_STATUSES or not body.strip():
            raise TaskError("validation", "reports require a non-empty body", 2)
        classification = classification.strip()
        if kind == ReportStatus.BLOCKED and classification not in BLOCK_CLASSIFICATION_VALUES:
            raise TaskError(
                "validation",
                "blocked reports require --classification, one of " + ", ".join(BLOCK_CLASSIFICATION_VALUES),
                2,
            )
        if kind in {ReportStatus.DONE, ReportStatus.PARTIAL} and classification:
            raise TaskError("validation", f"a {kind} report carries no classification", 2)
        if kind == "partial":
            _fields, refusal = partial_report_fields(body)
            if refusal:
                raise TaskError("validation", refusal, 2)
        classification_value = BlockClassification(classification) if classification else None
        request_id = request_id or str(uuid.uuid4())
        # Resolve request ownership before admission or a card read: a replay must stay a pure replay even
        # when the checkout is dirty by then or the card is unreadable.
        legacy_owned = False
        try:
            owned = self.board_host.canon.event(request_id)
        except ValueError:
            owned = None
            legacy_owned = (
                self.audit.committed_event(request_id) is not None
                or self.audit.pending_event(request_id) is not None
            )
            if not legacy_owned:
                raise
        marker_data = owned.data if owned is not None else {}
        check_data: dict[str, Any] = {}
        if owned is None and not legacy_owned:
            # Bind the report to the specification it answers, because the card description is mutable and
            # cannot be matched to the report later.
            current = self.reader.show(reference)
            if kind == ReportStatus.DONE:
                if has_candidate(current):
                    self._require_committed_workspace()
                    from ummanu.broad_check import BroadCheckError
                    from ummanu.check_commands import completion_check
                    from ummanu.config import ConfigError

                    try:
                        evidence = completion_check(
                            str(current.get("project") or ""), self.workspace or Path.cwd(), self.instance_dir
                        )
                    except (BroadCheckError, ConfigError) as exc:
                        raise TaskError("done_receipt_required", str(exc), 3) from exc
                    if evidence is not None:
                        check_data = {"worker_check": evidence}
                elif current.get("type") == "infra":
                    # No candidate, so the checkout may hold uncommitted artifacts; an infra report carries
                    # its completion record instead.
                    _fields, refusal = infra_report_fields(body)
                    if refusal:
                        raise TaskError("validation", refusal, 2)
                elif current.get("type") == "research":
                    refusal = self._research_report_refusal()
                    if refusal:
                        raise TaskError("validation", refusal, 2)
            elif kind == "partial" and has_candidate(current):
                self._require_committed_workspace()
                workspace = self.workspace or Path.cwd()
                head = workspace_head(workspace)
                if head is None:
                    raise TaskError(
                        "validation", f"a partial report needs a commit; {workspace} has no HEAD", 2
                    )
                check_data = {"partial_commit": head}
            revision = specification_revision(self.audit.events(reference), current["description"])
            specification_data = {
                "description_sha256": _digest(current["description"]),
                "specification_revision": revision or None,
            }
        else:
            # Marker records without the specification fields replay as they are, never rewritten.
            specification_data = {
                name: marker_data[name]
                for name in ("description_sha256", "specification_revision")
                if name in marker_data
            }
            check_data = {
                name: marker_data[name] for name in ("worker_check", "partial_commit") if name in marker_data
            }
        return self._marker_write(
            action="reported",
            event_kind=EventKind.CARD_REPORTED,
            role=role,
            actor=actor,
            reference=reference,
            reason=body,
            request_id=request_id,
            data={
                "marker": report_marker(kind),
                "status": kind,
                "body": body,
                "body_sha256": _digest(body),
                **specification_data,
                **check_data,
                "classification": classification_value.value if classification_value is not None else None,
            },
            fresh_admission=None,
        )

    def complete(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        kind: str,
        body: str,
        request_id: str | None = None,
        po_session: str = "",
        admit: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Complete an In progress delegated card: the `[completion:<kind>]` comment and Done commit together.

        `po_session` is recorded as evidence, not permission. A repeated request id is idempotent and one
        with another record is refused before writing. The sprint move guard does not apply here.
        `admit` may refuse the card as the transition's own transaction reads it; a replay skips it.
        """
        role = self._role(role, {Role.PO}, actor=actor)
        if kind not in PO_COMPLETION_MARKERS:
            known = ", ".join(sorted(PO_COMPLETION_MARKERS))
            raise TaskError("validation", f"task complete takes --kind {known}, not {kind!r}", 2)
        body = self._redact_for_board(body)
        fields, refusal = po_completion_fields(kind, body)
        if refusal:
            raise TaskError("validation", refusal, 2)
        record = render_po_completion_record(kind, fields)
        request_id = request_id or str(uuid.uuid4())
        task = self.reader.show(reference)
        existing = self._typed_event(request_id)
        if existing is not None:
            if str(existing.ref) != reference or existing.reason != record:
                raise TaskError(
                    "request_conflict",
                    f"request id {request_id!r} already completed {existing.ref} with another record; "
                    "repeat a completion only with the same card and body",
                    3,
                )
            result = self._transition_card(
                reference=reference,
                target=CardState.DONE,
                role=role,
                actor=actor,
                reason=record,
                request_id=request_id,
                # A replay keeps the recorded session, whichever session repeats it.
                po_session=str((getattr(existing, "data", None) or {}).get(PO_SESSION_KEY) or ""),
                finish=self._transition_cleanup(
                    task, source=str(existing.source_state or ""), target=CardState.DONE, reason="", role=role
                ),
            )
            return {
                "action": "completed",
                "task": self.reader.show(reference),
                "event_id": result.event.event_id,
                "replayed": True,
            }
        _check_execution_record(task)
        if str(task.get("type") or "") != kind:
            raise TaskError(
                "validation",
                f"{reference} is a {task.get('type') or 'typeless'} card; task complete --kind {kind} "
                f"completes only a {kind} card",
                2,
            )
        if task["state"] != CardState.IN_PROGRESS.value:
            raise TaskError(
                "transition_forbidden",
                f"task complete needs the card In progress, where the dispatcher put it when it "
                f"submitted it to the PO; {reference} is {task['state']}",
                3,
            )
        result = self._transition_card(
            reference=reference,
            target=CardState.DONE,
            role=role,
            actor=actor,
            reason=record,
            request_id=request_id,
            po_session=po_session.strip(),
            archived_refusal="transition_forbidden",
            before_effect=admit,
            finish=self._transition_cleanup(
                task, source=task["state"], target=CardState.DONE, reason=record, role=role
            ),
        )
        return {
            "action": "completed",
            "task": self.reader.show(reference),
            "event_id": result.event.event_id,
            "replayed": False,
        }

    def handover(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        to: str,
        reason: str,
        request_id: str | None = None,
        po_session: str = "",
    ) -> dict[str, Any]:
        """Hand a delegated card to the owner; it stays In progress.

        The `waiting_owner` mark, `[handover:owner]` comment, unread owner event, settlement of the prior
        PO wait and `handed_to_owner` audit commit atomically. `po_session` is evidence, not authority.
        Retries are idempotent; conflicting requests and invalid state are refused before writing.
        """
        role = self._role(role, {Role.PO}, actor=actor)
        if to != OWNER:
            raise TaskError("validation", f"a card is handed to the {OWNER}, not to {to!r}", 2)
        reason = self._redact_for_board(reason).strip()
        if not reason:
            raise TaskError("validation", "a handover needs a reason: what the owner has to decide or do", 2)
        request_id = request_id or str(uuid.uuid4())
        since = _now()
        identity = {"to": OWNER, "reason_sha256": _digest(reason)}

        def payload(task: dict[str, Any]) -> dict[str, Any]:
            _check_execution_record(task)
            _check_open(task, "transition_forbidden")
            kind = str(task.get("type") or "")
            if not is_po_executed(task):
                raise TaskError(
                    "validation",
                    f"{reference} is a {kind or 'typeless'} card; only a decision or operation card is "
                    "handed to the owner",
                    2,
                )
            if task["state"] != CardState.IN_PROGRESS.value:
                raise TaskError(
                    "transition_forbidden",
                    f"task handover needs the card In progress, where the PO answers it; {reference} is "
                    f"{task['state']}",
                    3,
                )
            if carries_mark_fields(task):
                held = waiting_owner(task) or {}
                raise TaskError(
                    "already_handed_over",
                    f"{reference} is already handed to the owner"
                    + (f" since {held['since']}: {held['reason']}" if held else ""),
                    3,
                )
            return {
                "marker": role.value,
                **identity,
                "kind": kind,
                "sprint": task.get("sprint"),
                "waiting_owner": since,
                **({PO_SESSION_KEY: po_session.strip()} if po_session.strip() else {}),
            }

        def mutation(task: dict[str, Any]) -> None:
            number = _task_number(task)
            if self._card_superseded(reference):
                raise TaskError("attention_resolved", "superseded card cannot open a new owner turn", 3)
            occurrence = self.audit.pending_event(request_id)
            if occurrence is None:
                raise TaskError("backend_error", "handover has no staged occurrence", 1)
            owner_events.record_required_wait(
                owner_events.CARD_HANDED_TO_OWNER,
                reference,
                f"{reference} is handed to the owner: {reason}",
                f"{owner_events.CARD_HANDED_TO_OWNER}:{reference}:{occurrence['event_id']}",
                to=self.client,
            )
            owner_events.settle_required_wait(reference, to=self.client, kind=owner_events.PO_CARD_ESCALATED)
            self.client.call(
                "saveTaskMetadata",
                task_id=number,
                values={**mark_values(since, reason, actor), OWNER_ANSWER: "", OWNER_ESCALATION: ""},
            )
            self.client.call(
                "createComment",
                task_id=number,
                user_id=0,
                content=f"[{role.value}]\n{render_handover_comment(reason)}",
            )

        return self._write(
            HANDED_TO_OWNER, role, actor, reference, request_id, payload, mutation, identity=identity
        )

    def cancel(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        reason: str,
        request_id: str | None = None,
        runtime: Callable[[], Any] | None = None,
    ) -> dict[str, Any]:
        """Cancel a non-Done card; `runtime` builds the dispatcher runtime that stops its heads."""
        from ummanu.dispatch.card_cancel import cancel_card

        return cancel_card(
            self,
            role=role,
            actor=actor,
            reference=reference,
            reason=reason,
            request_id=request_id,
            runtime=runtime,
        )

    def supersede(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        successor: str,
        reason: str,
        request_id: str | None = None,
        runtime: Callable[[], Any] | None = None,
    ) -> dict[str, Any]:
        """Cancel `reference` in favour of `successor`, repointing its open dependents to it."""
        from ummanu.dispatch.card_cancel import supersede_card

        return supersede_card(
            self,
            role=role,
            actor=actor,
            reference=reference,
            successor=successor,
            reason=reason,
            request_id=request_id,
            runtime=runtime,
        )

    def verdict(
        self, *, role: str, actor: str, reference: str, kind: str, body: str, request_id: str | None = None
    ) -> dict[str, Any]:
        role = self._role(role, {Role.REVIEWER}, actor=actor)
        body = self._redact_for_board(body)
        if kind == VerdictStatus.RED and open_blockers(body) is None:
            raise TaskError(
                "validation",
                "a red verdict requires exactly one line listing at least one open blocker: "
                "Open blockers: BLOCKER-a, BLOCKER-b",
                2,
            )
        if kind not in VERDICT_STATUSES or not body.strip():
            raise TaskError("validation", "verdicts require a non-empty body", 2)
        current = self.reader.show(reference)
        revision = specification_revision(self.audit.events(reference), current["description"])
        return self._marker_write(
            action="verdict",
            event_kind=EventKind.CARD_VERDICTED,
            role=role,
            actor=actor,
            reference=reference,
            reason=body,
            request_id=request_id,
            data={
                "marker": review_marker(kind),
                "status": kind,
                "body": body,
                "body_sha256": _digest(body),
                "description_sha256": _digest(current["description"]),
                "specification_revision": revision or None,
            },
        )

    def decide(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        kind: str,
        body: str,
        protocol_prerequisites: Iterable[str] = (),
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Record the observer's decision for a parked card, separately from its move.

        Leaving Assessment requires the recorded decision; a rework on a Blocked card returns it to Ready in
        the same write. Only the observer of the sprint that holds the project may decide.
        """
        role = self._role(role, {Role.OBSERVER}, actor=actor)
        body = self._redact_for_board(body)
        if kind not in DECISION_VALUES:
            raise TaskError("validation", f"decision must be one of {', '.join(sorted(DECISION_VALUES))}", 2)
        decision_kind = TaskDecision(kind)
        kind = decision_kind.value
        if not body.strip():
            raise TaskError("validation", "a decision requires a non-empty reason", 2)
        declared_prerequisites = tuple(protocol_prerequisites)
        request_id = request_id or str(uuid.uuid4())
        with assessment_decision_lock(self.data_dir, reference):
            # Resolve request ownership before reading mutable decision state.
            try:
                owned = self.board_host.canon.event(request_id)
            except ValueError as exc:
                message = str(exc)
                if "released generic audit record" in message:
                    message = "request id belongs to another operation or payload"
                raise TaskError("validation", message, 2) from None
            if owned is not None:
                # A retry must carry the binding the first decision committed: never re-derive it from mutable
                # board state or drop it from the marker identity.
                owned_data = owned.data if isinstance(owned.data, dict) else {}
                if tuple(owned_data.get("protocol_prerequisites") or ()) != declared_prerequisites:
                    raise TaskError("validation", "request id belongs to another operation or payload", 2)
                replay_data = {
                    "marker": decision_marker(kind),
                    "decision": kind,
                    "body": body,
                    "body_sha256": _digest(body),
                }
                for field_name in (
                    "description_sha256",
                    "specification_revision",
                    "protocol_prerequisites",
                    BLOCKED_VISIT_KEY,
                ):
                    if field_name in owned_data:
                        replay_data[field_name] = owned_data[field_name]
                return return_blocked_rework(
                    self,
                    blocked=BLOCKED_VISIT_KEY in owned_data,
                    role=role,
                    actor=actor,
                    reference=reference,
                    body=body,
                    request_id=request_id,
                    write=lambda: self._marker_write(
                        action="decided",
                        event_kind=EventKind.CARD_DECIDED,
                        role=role,
                        actor=actor,
                        reference=reference,
                        reason=body,
                        request_id=request_id,
                        data=replay_data,
                    ),
                )
            current = self.reader.show(reference)
            # Authorization comes first: which sprint holds the project decides whether this observer may
            # write here at all.
            self._guard_sprint_write(
                role=role,
                actor=actor,
                project=current["project"],
                card_sprint=str(current.get("sprint") or ""),
                linked_sprint=None,
                sprint_override=False,
                sprint_override_reason="",
                request_id=request_id,
                reference=reference,
            )
            if not self._sprint_holds_project(current["project"]):
                raise TaskError("role_forbidden", "role is not permitted for this operation", 3)
            committed_events = self.audit.events(reference)
            pending_decisions = [
                event
                for event in self.audit.pending_events()
                if str(event.get("ref") or "") == reference and _event_action(event) == "decided"
            ]
            blocked = current["state"] == CardState.BLOCKED
            visit, existing = (
                (blocked_rework(committed_events)[0], None)
                if blocked
                else assessment_resolution([*committed_events, *pending_decisions])
            )
            marker_data = {
                "marker": decision_marker(kind),
                "decision": kind,
                "body": body,
                "body_sha256": _digest(body),
                **({BLOCKED_VISIT_KEY: visit} if blocked else {"assessment_visit": visit or None}),
                "description_sha256": _digest(current["description"]),
                "specification_revision": specification_revision(committed_events, current["description"])
                or None,
                "protocol_prerequisites": list(declared_prerequisites),
            }
            if refusal := blocked_decision_refusal(current["state"], kind, visit):
                raise TaskError("transition_forbidden", refusal, 3)
            if decision_kind is TaskDecision.ACCEPT and partial_report_park(committed_events):
                raise TaskError(
                    "validation", "a partial report needs rework or reslice; accept is refused", 2
                )
            if existing is not None:
                existing_payload = _event_payload(existing)
                existing_kind = str(existing_payload.get("decision") or "")
                existing_request = str(existing.get("request_id") or "")
                if self.audit.pending_event(existing_request) is not None:
                    raise TaskError(
                        "decision_pending",
                        f"Assessment visit {visit} has an unfinished {existing_kind} decision; reconcile request {existing_request}",
                        4,
                    )
                if existing_kind != kind:
                    raise TaskError(
                        "decision_already_recorded",
                        f"Assessment visit {visit} already has a {existing_kind} decision",
                        3,
                    )
                return {
                    "action": "decided",
                    "task": current,
                    "event_id": str(existing.get("event_id") or existing.get("request_id") or ""),
                    "replayed": True,
                }
            if decision_kind is TaskDecision.REWORK:
                named = set(re.findall(BLOCKER, body))
                missing = [blocker for blocker in repeated_open_blockers(current) if blocker not in named]
                if missing:
                    raise TaskError(
                        "validation",
                        f"rework decision is missing repeated blocker IDs: {', '.join(missing)}. "
                        "A repeated blocker needs a changed approach (narrowed or rejected requirement, "
                        "deferral with an issue, structural contract) or a reslice.",
                        2,
                    )
                try:
                    validate_rework_prerequisites(
                        declared_prerequisites,
                        specification_revision=marker_data["specification_revision"],
                    )
                except ValueError as exc:
                    raise TaskError("validation", str(exc), 2) from None
                except ArtifactOwnershipViolation as violation:
                    self._deny_rework_artifact_ownership(
                        violation=violation,
                        role=role,
                        actor=actor,
                        reference=reference,
                        request_id=request_id,
                        protocol_prerequisites=declared_prerequisites,
                    )
            elif declared_prerequisites:
                raise TaskError("validation", "protocol prerequisites are only supported for rework", 2)
            return return_blocked_rework(
                self,
                blocked=blocked,
                role=role,
                actor=actor,
                reference=reference,
                body=body,
                request_id=request_id,
                write=lambda: self._marker_write(
                    action="decided",
                    event_kind=EventKind.CARD_DECIDED,
                    role=role,
                    actor=actor,
                    reference=reference,
                    reason=body,
                    request_id=request_id,
                    data=marker_data,
                    require_assessment=not blocked,
                ),
            )

    @capacity_serialized
    def claim(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        worker: str,
        resolved_head: str = "",
        resolved_review_head: str = "",
        expected_head_override: str | None = None,
        expected_review_head_override: str | None = None,
        slug: str = "",
        base_branch: str = "",
        cap: int = DEFAULT_HEAD_CAPACITY,
        code_cap: int = DEFAULT_CODE_CONCURRENCY,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        role = self._role(role, {Role.DISPATCHER}, actor=actor)
        worker = worker.strip()
        if not worker:
            raise TaskError("validation", "claim requires a non-empty worker id", 2)
        if cap < 1 or code_cap < 0:
            raise TaskError("validation", "claim cap must be positive and code cap non-negative", 2)
        request_id = request_id or str(uuid.uuid4())
        if self._legacy_record(request_id) is not None:
            # Legacy generic claims keep their replay path and cannot move non-Cards.
            _check_execution_record(self.reader.show(reference))
            payload = {
                "worker": worker,
                "resolved_head": resolved_head or None,
                "resolved_review_head": resolved_review_head or None,
                "slug": slug or None,
                "base_branch": base_branch or None,
                "cap": cap,
            }
            return self._write(
                "claimed",
                role,
                actor,
                reference,
                request_id,
                payload,
                lambda task: None,
                identity=payload,
            )
        existing = self._typed_event(request_id)
        task = self.reader.show(reference)
        # A product or an issue never takes a claim, even dragged into Ready by hand. Checked on a replay
        # too, because a card can be retyped between the attempts.
        _check_execution_record(task)
        if existing is None:
            cleanup_refusal = CleanupJournal(self.data_dir).admission_refusal(reference)
            if cleanup_refusal:
                raise TaskError("live_work", cleanup_refusal, 3)
            # Only a fresh request is admitted, and every rule binds: from Ready, held by nobody, within
            # the predecessor and capacity rules. A failed attempt leaves no claim, so a retry with a new
            # request passes the same checks.
            if task["state"] != CardState.READY:
                raise TaskError("claim_conflict", "claim requires a Ready task", 3)
            if task["claim"]["worker"] is not None:
                raise TaskError("claim_conflict", "task is already claimed", 3)
            blocked_by = task.get("blocked_by")
            if blocked_by:
                predecessor = self.reader.show(str(blocked_by))
                if predecessor["state"] != CardState.DONE:
                    raise TaskError("predecessor_open", "blocked_by task is not Done", 3)
            # A decision, operation or wait card runs no head: it neither takes nor counts against the
            # capacity, which is the number of heads running at once.
            headed = [
                active
                for selected in self.reader.capacity_peers()
                if (active := self.reader.show(selected["ref"]))["state"] in ACTIVE_STATES
                and active["id"] != task["id"]
                and not _is_steward_report(active)
                and not is_headless(active)
            ]
            code_peers = [
                active["ref"]
                for active in headed
                if active["type"] == "code" and active["project"] == task["project"]
            ]
            if task["type"] == "code" and len(code_peers) >= code_cap:
                raise TaskError("capacity_reached", code_slot_wait(task["project"], code_cap, code_peers), 3)
            if len(headed) >= cap and not is_headless(task):
                raise TaskError(
                    "capacity_reached", head_slot_wait(cap, [active["ref"] for active in headed]), 3
                )

        values = {
            "claim": worker,
            "resolved_head": resolved_head or task["routing"]["head_override"] or "",
        }
        if resolved_review_head:
            values["resolved_review_head"] = resolved_review_head
        if slug:
            values["slug"] = slug
        if base_branch:
            values["base_branch"] = base_branch

        def check_overrides(latest: dict[str, Any]) -> None:
            routing = latest.get("routing") or {}
            if expected_head_override is not None:
                actual = str(routing.get("head_override") or "").strip()
                expected = expected_head_override.strip()
                if actual != expected:
                    raise TaskError(
                        "claim_conflict",
                        f"head override changed from {expected or 'default'!r} to {actual or 'default'!r} "
                        "after the card was read",
                        3,
                    )
            if expected_review_head_override is not None:
                actual = str(routing.get("review_head_override") or "").strip()
                expected = expected_review_head_override.strip()
                if actual != expected:
                    raise TaskError(
                        "claim_conflict",
                        f"review head override changed from {expected or 'default'!r} to "
                        f"{actual or 'default'!r} after the card was read",
                        3,
                    )

        check_expected = (
            check_overrides
            if existing is None
            and (expected_head_override is not None or expected_review_head_override is not None)
            else None
        )
        # Write claim metadata only after the transition effect is proven.
        result = self._transition_card(
            reference=reference,
            target=CardState.IN_PROGRESS,
            role=role,
            actor=actor,
            reason=f"claimed by {worker}",
            request_id=request_id,
            # The dispatcher's claim pass skips this code and goes on to the next Ready card.
            archived_refusal="claim_conflict" if existing is None else "",
            before_effect=check_expected,
            finish=lambda _card: self.client.call(
                "saveTaskMetadata",
                task_id=_task_number(task),
                values=values,
            ),
        )
        return {
            "action": "claimed",
            "task": self.reader.show(reference),
            "event_id": result.event.event_id,
            "replayed": existing is not None,
        }

    def move(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        target: str,
        reason: str,
        decision: str = "",
        sprint_override: bool = False,
        sprint_override_reason: str = "",
        request_id: str | None = None,
        outcome_owed: dict[str, Any] | None = None,
        terminal_taxonomy: dict[str, Any] | None = None,
        release_merge: dict[str, Any] | None = None,
        wait_outcome: str | None = None,
        release_claim: bool = False,
        rejected_candidate: dict[str, Any] | None = None,
        automatic_release: AcceptedGreenGate | None = None,
    ) -> dict[str, Any]:
        role = self._role(role, BOARD_ROLES, actor=actor)
        reason = self._redact_for_board(reason)
        sprint_override_reason = self._redact_for_board(sprint_override_reason)
        request_id = request_id or str(uuid.uuid4())
        if outcome_owed is not None and not isinstance(outcome_owed, dict):
            raise TaskError("validation", "attempt outcome obligation must be an object", 2)
        if terminal_taxonomy is not None and not isinstance(terminal_taxonomy, dict):
            raise TaskError("validation", "terminal taxonomy must be an object", 2)
        if release_merge is not None and (
            not isinstance(release_merge, dict)
            or role != "dispatcher"
            or target not in {CardState.DONE, CardState.POST_MERGE_CI}
        ):
            raise TaskError("validation", "a release merge marker belongs on a dispatcher release", 2)
        if release_claim and (role != "dispatcher" or target != CardState.BLOCKED):
            raise TaskError("validation", "a claim release belongs on a dispatcher Blocked", 2)
        if rejected_candidate is not None and role != "dispatcher":
            raise TaskError("role_forbidden", "only the dispatcher ledgers a rejected candidate", 3)
        task = self.reader.show(reference)
        if role == "observer" and task.get("record_type") in _TYPED_RECORD_TYPES:
            # The observer files issues and never promotes, moves or closes one.
            raise TaskError("role_forbidden", "the observer may file an issue but not move one", 3)
        if self._legacy_record(request_id) is not None:
            # A move recorded as a generic audit operation stays one: its retry replays that record and the
            # legacy cleanup finishes its pending form.
            return self._legacy_move(
                role=role,
                actor=actor,
                reference=reference,
                target=target,
                reason=reason,
                decision=decision,
                sprint_override=sprint_override,
                sprint_override_reason=sprint_override_reason,
                request_id=request_id,
                task=task,
            )
        existing = self._typed_event(request_id)
        # Replays resolve before the guards: their request id already owns a typed event.
        if existing is not None:
            # A recorded transition without an outcome obligation is a valid replay and is not rewritten to
            # add one; the caller finishes its observation best-effort.
            if outcome_owed is not None:
                stored_obligation = existing.data.get("attempt_outcome_owed")
                # The committed event owns the telemetry identity on a replay. The dispatcher record may
                # already describe the next generation, so re-deriving it would make an exact retry a
                # conflicting payload.
                outcome_owed = dict(stored_obligation) if isinstance(stored_obligation, dict) else None
            if terminal_taxonomy is not None:
                stored_taxonomy = existing.data.get("terminal_taxonomy")
                terminal_taxonomy = dict(stored_taxonomy) if isinstance(stored_taxonomy, dict) else None
            if release_merge is not None:
                # Same rule: the committed Done owns whether it said a merge landed.
                stored_merge = existing.data.get(RELEASE_MERGE_KEY)
                release_merge = dict(stored_merge) if isinstance(stored_merge, dict) else None
            if rejected_candidate is not None:
                rejected_candidate = existing.data.get(REJECTED_CANDIDATE_KEY)
            try:
                target_state = CardState(target)
            except ValueError:
                raise TaskError(
                    "transition_forbidden",
                    forbidden_move_message(role, task["state"], target),
                    3,
                ) from None
            source = str(existing.source_state or "")
            # A replay repeats no admission check and no backend move, but finishes the idempotent board
            # cleanup the first attempt may have lost. The comment is not idempotent and is not repeated.
            comment = ""
        else:
            override_payload = self._guard_sprint_write(
                role=role,
                actor=actor,
                project=task["project"],
                card_sprint=str(task.get("sprint") or ""),
                linked_sprint=None,
                sprint_override=sprint_override,
                sprint_override_reason=sprint_override_reason.strip(),
                request_id=request_id,
                reference=reference,
                steward_report=_is_steward_report_card(task),
            )
            source = task["state"]
            _check_execution_record(task)
            if source == CardState.POST_MERGE_CI or (
                target == CardState.POST_MERGE_CI and source != CardState.ASSESSMENT
            ):
                raise TaskError(
                    "transition_forbidden",
                    "the post-merge watch owns this transition; a non-green "
                    "result is closed only by `task dispose-post-merge`",
                    3,
                )
            if target == CardState.POST_MERGE_CI:
                if task.get("type") != "code" or release_merge is None:
                    raise TaskError("transition_forbidden", "Post-merge CI requires a code release merge", 3)
                self._check_release_merge(release_merge)
            elif release_merge is not None:
                raise TaskError("transition_forbidden", "a merged release must enter Post-merge CI", 3)
            if (
                role == "observer"
                and not override_payload
                and not self._sprint_holds_project(task["project"])
            ):
                raise TaskError("role_forbidden", "role is not permitted for this operation", 3)
            try:
                admit_card_move(role, source, target, self._move_facts(task, reason))
            except CardMoveReasonRequired as exc:
                raise TaskError("validation", str(exc), 2) from None
            except CardTransitionForbidden as exc:
                raise TaskError("transition_forbidden", str(exc), 3) from None
            target_state = CardState(target)
            self._check_decision(task, source, target, decision, role, automatic_release=automatic_release)
            comment = reason
        result = self._transition_card(
            reference=reference,
            target=target_state,
            role=role,
            actor=actor,
            reason=_transition_reason(reason, target),
            request_id=request_id,
            outcome_owed=outcome_owed,
            terminal_taxonomy=terminal_taxonomy,
            release_merge=release_merge,
            wait_outcome=wait_outcome,
            rejected_candidate=rejected_candidate,
            archived_refusal="transition_forbidden" if existing is None else "",
            finish=self._transition_cleanup(
                task,
                source=source,
                target=target,
                reason=comment,
                role=role,
                release_claim=release_claim,
            ),
        )
        moved = {
            "action": "moved",
            "task": self.reader.show(reference),
            "event_id": result.event.event_id,
            "replayed": existing is not None,
        }
        if outcome_owed is not None:
            moved["outcome_owed"] = outcome_owed
        self._steward_needs_human(task, role=role, target=target, reason=reason, moved=moved)
        return moved

    def _move_facts(self, task: dict[str, Any], reason: str) -> CardMoveFacts:
        """The facts of `task` the registry's conditional edges read, each read on demand."""

        def wait_outcome() -> str | None:
            result = wait_card.wait_state(task).result if is_wait(task) else None
            return None if result is None else str(result.get("outcome") or "")

        def held_by_wait_card() -> bool:
            for blocker in _blocker_refs(task):
                try:
                    if is_wait(self.reader.show(blocker)):
                        return True
                except TaskError:
                    continue
            return False

        def after_merge_hotfix() -> bool:
            return any(
                str(event.get("request_id") or "").startswith(e2e_record.AFTER_MERGE_HOTFIX_REQUEST_PREFIX)
                for event in self.audit.events(str(task.get("ref") or ""), kind="created")
            )

        return CardMoveFacts(
            reason=reason,
            steward_report=_is_steward_report(task),
            wait_outcome=wait_outcome,
            held_by_wait_card=held_by_wait_card,
            after_merge_hotfix=after_merge_hotfix,
        )

    def _steward_needs_human(
        self, task: dict[str, Any], *, role: str, target: str, reason: str, moved: dict[str, Any]
    ) -> None:
        """Write one `needs_owner` event when the steward's report card goes Blocked with "Needs a human".

        The steward skill moves its report card with that section as the reason, so this move is the one
        place the fact is decided.
        """
        if role != Role.STEWARD.value or target != CardState.BLOCKED.value or not _is_steward_report(task):
            return
        section = owner_events.needs_human_section(reason)
        if section is None:
            return
        reference = str(task.get("ref") or "")
        owner_events.record(
            owner_events.STEWARD_NEEDS_HUMAN,
            reference,
            f"The steward's report {reference} needs a human:\n{section}",
            f"{owner_events.STEWARD_NEEDS_HUMAN}:{reference}:{moved.get('event_id')}",
            to=self.client,
        )

    def _transition_cleanup(
        self,
        task: dict[str, Any],
        *,
        source: str,
        target: str,
        reason: str,
        role: str,
        release_claim: bool = False,
    ) -> Callable[[Any], None]:
        """The board work a Card state edge owes once its column effect lands.

        The adapter runs it inside the transition's transaction, before the event commits. An incomplete one
        leaves the pending typed record that a retry or :meth:`reconcile` finishes.
        """

        def finish(_entity: Any) -> None:
            self._reset_transition_metadata(task, source=source, target=target, release_claim=release_claim)
            if reason.strip():
                self.client.call(
                    "createComment",
                    task_id=_task_number(task),
                    user_id=0,
                    content=f"[{role}]\n{reason}",
                )

        return finish

    def _reset_transition_metadata(
        self, task: dict[str, Any], *, source: str, target: str, release_claim: bool = False
    ) -> None:
        """Apply the board metadata a Card state edge resets.

        Must stay idempotent: a retry or :meth:`reconcile` may repeat it after the column effect and its
        typed event are durable.
        """
        # The owner mark lives only while the card is In progress: any move off it clears the mark in the
        # same transaction.
        clear_mark = CLEAR_MARK if source == CardState.IN_PROGRESS and carries_mark_fields(task) else {}
        if attention_record(task, OWNER_ESCALATION):
            clear_mark = {**clear_mark, OWNER_ESCALATION: ""}
        if target == CardState.READY and attention_record(task, OWNER_ANSWER):
            clear_mark = {**clear_mark, OWNER_ANSWER: ""}
        if clear_mark:
            owner_events.settle_required_wait(str(task.get("ref") or ""), to=self.client)
        if target in {CardState.READY, CardState.DONE, CardState.POST_MERGE_CI} or release_claim:
            self.client.call(
                "saveTaskMetadata", task_id=_task_number(task), values={**_READY_RESET_METADATA, **clear_mark}
            )
        elif clear_mark:
            self.client.call("saveTaskMetadata", task_id=_task_number(task), values=clear_mark)
        if source in {CardState.VALIDATE, CardState.REVIEW} and target not in {
            CardState.READY,
            CardState.DONE,
            CardState.CI,
            CardState.REVIEW,
        }:
            self.client.call(
                "saveTaskMetadata", task_id=_task_number(task), values={"resolved_review_head": ""}
            )

    def _transition_card(
        self,
        *,
        reference: str,
        target: CardState,
        role: str,
        actor: str,
        reason: str,
        request_id: str,
        outcome_owed: dict[str, Any] | None = None,
        terminal_taxonomy: dict[str, Any] | None = None,
        release_merge: dict[str, Any] | None = None,
        post_merge_ci_event: str | None = None,
        post_merge_disposition: dict[str, str] | None = None,
        wait_outcome: str | None = None,
        po_session: str | None = None,
        rejected_candidate: dict[str, Any] | None = None,
        archived_refusal: str = "",
        before_effect: Callable[[dict[str, Any]], None] | None = None,
        finish: Callable[[Any], None] | None = None,
    ) -> MutationResult:
        """Run a Card state edge through the typed adapter.

        Request staging, the board effect, `finish` and the committed audit share one `_mutation()`:
        PostgreSQL rolls them back together, a client without transactions keeps partial-state recovery. The
        adapter reads the live sprint binding itself. `archived_refusal` is the error code an archived
        card is refused with; a replay leaves it empty.
        """
        try:
            with (
                reference_lock(self.data_dir, reference),
                (
                    reference_lock(self.data_dir, "capacity", lane="admission")
                    if target.value in ACTIVE_STATES
                    else contextlib.nullcontext()
                ),
                self._mutation(),
            ):
                if before_effect is not None and self._transactional:
                    self.audit.hold_requests()
                if archived_refusal or before_effect is not None:
                    latest = self.reader.show(reference)
                    if archived_refusal:
                        _check_open(latest, archived_refusal)
                    if before_effect is not None:
                        before_effect(latest)

                def finish_with_decline(entity: Any) -> None:
                    if finish is not None:
                        finish(entity)
                    card = self.reader.show(reference)
                    state = e2e_record.e2e_state(card)
                    if state.budget_decline and (
                        target != CardState.BLOCKED or state.budget_decline.get("request_id") != request_id
                    ):
                        state.budget_decline = None
                        self.client.call(
                            "saveTaskMetadata",
                            task_id=_task_number(card),
                            values={e2e_record.E2E_FIELD: state.text()},
                        )

                return self.board_host.transition(
                    TransitionRequest(
                        EntityKind.CARD,
                        reference,
                        target,
                        Actor(role, actor),
                        reason,
                        RelatedRefs(()),
                        request_id,
                        data={
                            **(
                                {"attempt_outcome_owed": dict(outcome_owed)}
                                if outcome_owed is not None
                                else {}
                            ),
                            **(
                                {"terminal_taxonomy": dict(terminal_taxonomy)}
                                if terminal_taxonomy is not None
                                else {}
                            ),
                            **({RELEASE_MERGE_KEY: dict(release_merge)} if release_merge is not None else {}),
                            **({"post_merge_ci_event": post_merge_ci_event} if post_merge_ci_event else {}),
                            **(
                                {POST_MERGE_DISPOSITION_KEY: post_merge_disposition}
                                if post_merge_disposition
                                else {}
                            ),
                            # Set for a wait card and for a dependent it Blocks: never a budget charge.
                            **({WAIT_OUTCOME_KEY: wait_outcome} if wait_outcome else {}),
                            **({PO_SESSION_KEY: po_session} if po_session else {}),
                            **({REJECTED_CANDIDATE_KEY: rejected_candidate} if rejected_candidate else {}),
                        },
                    ),
                    finish=finish_with_decline,
                )
        except BoardEventPending:
            raise self._post_effect_refusal("the card transition") from None
        except ValueError as exc:
            raise TaskError("validation", str(exc), 2) from None
        except CardTransitionForbidden as exc:
            raise TaskError("transition_forbidden", str(exc), 3) from None
        except BoardProtocolError as exc:
            raise TaskError("backend_error", str(exc), 1) from None

    def _typed_event(self, request_id: str) -> Any | None:
        if self.board_host.canon is None:
            return None
        try:
            return self.board_host.canon.event(request_id)
        except ValueError as exc:
            raise TaskError("validation", str(exc), 2) from None

    def _check_decision(
        self,
        task: dict[str, Any],
        source: str,
        target: str,
        decision: str,
        role: str,
        *,
        automatic_release: AcceptedGreenGate | None = None,
    ) -> None:
        """Assessment exits require a recorded decision or admitted automatic code release.

        Failure escalation to Blocked remains undecided; observers decide without moving the card.
        """
        if decision and decision not in DECISION_VALUES:
            raise TaskError("validation", f"decision must be one of {', '.join(sorted(DECISION_VALUES))}", 2)
        decision_kind = TaskDecision(decision) if decision else None
        if decision_kind is not None and source != CardState.ASSESSMENT:
            raise TaskError("validation", "a decision is only carried by a move out of Assessment", 2)
        if decision_kind is not None and target not in DECISION_TARGETS[decision_kind]:
            raise TaskError(
                "decision_mismatch",
                f"a {decision} decision moves the card to "
                f"{', '.join(sorted(DECISION_TARGETS[decision_kind]))}, not {target}",
                3,
            )
        if (
            source == CardState.ASSESSMENT
            and target in DECIDED_TARGETS
            and decision_kind is None
            and role in DECISION_BOUND_ROLES
            and not (
                target in {CardState.DONE, CardState.POST_MERGE_CI}
                and self._automatic_code_release(task, automatic_release)
            )
        ):
            raise TaskError(
                "decision_required",
                "a card leaves Assessment only on a recorded decision: record one with "
                "`task decide` and pass it as --decision",
                3,
            )
        if source == CardState.ASSESSMENT and target in UNDECIDED_EXITS and role in DECISION_BOUND_ROLES:
            raise TaskError(
                "decision_required",
                f"{role} may not move a parked card to {target}: that leaves Assessment with "
                "nothing decided. Decide the card, or have the PO move it",
                3,
            )
        if decision_kind is not None and not self._decision_recorded(task["ref"], decision_kind.value):
            raise TaskError(
                "decision_required",
                f"no {decision} decision is recorded on this card since it entered Assessment",
                3,
            )

    def _automatic_code_release(self, task: dict[str, Any], gate: AcceptedGreenGate | None) -> bool:
        """Automatic Assessment exit requires its own origin, green policy and no observer."""
        from ummanu.board.observer_routing import automatic_assessment_origin, observer_managed
        from ummanu.dispatch.gate_receipt import AcceptedGreenGate
        from ummanu.sprints import SprintReader

        if not isinstance(gate, AcceptedGreenGate) or not gate.policy_valid or task.get("type") != "code":
            return False
        events = self.audit.events(task["ref"])
        if not automatic_assessment_origin(events):
            return False
        if observer_managed(task, lambda ref: SprintReader(self.client).show(ref, include_cards=False)):
            return False
        report = ""
        verdict = ""
        for event in events:
            data = _event_payload(event)
            marker = str(data.get("marker") or "")
            actor = event.get("actor")
            event_role = actor.get("role") if isinstance(actor, dict) else event.get("role")
            if event.get("kind") in {"reported", "card.reported"} and event_role == "worker":
                report, verdict = marker, ""
            elif event.get("kind") in {"verdict", "card.verdict"} and event_role == "reviewer":
                verdict = marker
        return report == REPORT_DONE and (not review_required(task) or verdict == REVIEW_GREEN)

    def admit_release(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        decision: str,
        automatic_release: AcceptedGreenGate | None = None,
    ) -> None:
        """Check terminal authority before a release merges or tears down its workspace."""
        self._role(role, {Role.DISPATCHER}, actor=actor)
        task = self.reader.show(reference)
        if task.get("type") == "code" and task["state"] != CardState.ASSESSMENT:
            raise TaskError("transition_forbidden", "code release requires Assessment", 3)
        self._check_decision(
            task, task["state"], CardState.DONE, decision, role, automatic_release=automatic_release
        )

    def _decision_recorded(self, reference: str, decision: str) -> bool:
        return standing_decision(self.audit.events(reference)) == decision

    def edit(
        self,
        *,
        role: str,
        actor: str,
        reference: str,
        title: str | None = None,
        description: str | None = None,
        head: str | None = None,
        review_head: str | None = None,
        sprint_override: bool = False,
        sprint_override_reason: str = "",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Revise a card's spec in place; the audit event chains old and new content digests."""
        role = self._role(role, EDIT_ROLES, actor=actor)
        title = self._redact_for_board(title) if title is not None else None
        description = self._redact_for_board(description) if description is not None else None
        sprint_override_reason = self._redact_for_board(sprint_override_reason)
        request_id = request_id or str(uuid.uuid4())
        if title is not None and not title.strip():
            raise TaskError("validation", "edit title must be non-empty", 2)
        if title is None and description is None and head is None and review_head is None:
            raise TaskError("validation", "edit requires a new title, description, head or review head", 2)
        current = self.reader.show(reference)
        if role == "observer" and current.get("record_type") in _TYPED_RECORD_TYPES:
            raise TaskError("role_forbidden", "the observer may file an issue but not edit one", 3)
        if current.get("record_type") in _TYPED_RECORD_TYPES:
            raise TaskError("edit_forbidden", "edit a product or an issue with product edit or issue edit", 3)
        # The impact bounds make a live-impact card admissible, so an edit cannot remove them.
        if (
            description is not None
            and current.get("live_impact")
            and (bounds_refusal := impact_bounds_refusal(description))
        ):
            raise TaskError("validation", bounds_refusal, 2)
        # The PO service or the dispatcher runs a headless card, so no edit gives it a head.
        if is_headless(current) and ((head or "").strip() or (review_head or "").strip()):
            runner = "the dispatcher advances it" if is_wait(current) else "the PO service runs it"
            raise TaskError(
                "validation", f"a {current.get('type')} card takes no head or reviewer: {runner}", 2
            )
        override_payload = self._guard_sprint_write(
            role=role,
            actor=actor,
            project=current["project"],
            card_sprint=str(current.get("sprint") or ""),
            linked_sprint=None,
            sprint_override=sprint_override,
            sprint_override_reason=sprint_override_reason.strip(),
            request_id=request_id,
            reference=reference,
        )
        if (
            role in {"observer", "dispatcher"}
            and not override_payload
            and not self._sprint_holds_project(current["project"])
        ):
            raise TaskError("role_forbidden", "role is not permitted for this operation", 3)
        # An edit reaches the same two executor fields as create, so it passes the same guard. Only the
        # fields this edit writes are checked.
        head, review_head = self._sprint_executor_pins(
            sprint_ref=str(current.get("sprint") or ""),
            head=head,
            review_head=review_head,
        )
        # A legacy card with no stored choice reads as required and is never refused.
        if review_head is not None and current.get("review") == TaskReview.SKIPPED.value:
            self._refuse_unpinned_reviewer_on_skipped(
                sprint_ref=str(current.get("sprint") or ""), review_head=review_head.strip()
            )
        payload = {
            "title_sha256": _digest(title.strip()) if title is not None else None,
            "title_sha256_was": _digest(current["title"]) if title is not None else None,
            "description_sha256": _digest(description) if description is not None else None,
            "description_sha256_was": _digest(current["description"]) if description is not None else None,
            "head": head.strip() or None if head is not None else None,
            "head_was": current["routing"]["head_override"] if head is not None else None,
            "review_head": review_head.strip() or None if review_head is not None else None,
            "review_head_was": current["routing"]["review_head_override"]
            if review_head is not None
            else None,
            **override_payload,
        }

        def mutation(task: dict[str, Any]) -> Any:
            # The staged request holds the store's request lock, which every claim and move takes too, so
            # only this read is safe from a claim or archive that committed after the caller's.
            latest = self.reader.show(reference)
            _check_open(latest, "edit_forbidden")
            if latest["state"] not in EDITABLE_STATES:
                raise TaskError("edit_forbidden", "edit requires a card in Issues, Ready or Blocked", 3)
            number = _task_number(task)
            update: dict[str, Any] = {}
            if title is not None:
                update["title"] = title.strip()
            if description is not None:
                update["description"] = description
            committed = False
            if update:
                if not self.client.call("updateTask", id=number, **update):
                    raise TaskError("backend_error", "board store rejected the write", 1)
                committed = True
            values = {}
            if head is not None:
                values["head"] = head.strip()
            if review_head is not None:
                values["review_head"] = review_head.strip()
            if values:
                try:
                    self.client.call("saveTaskMetadata", task_id=number, values=values)
                except Exception as exc:
                    if committed:
                        raise _CommittedWriteError() from exc
                    raise

        # Replay compares both replaced-text digests and requested values.
        identity = {key: value for key, value in payload.items() if not key.endswith("_was")}
        return self._write("edited", role, actor, reference, request_id, payload, mutation, identity=identity)
