"""The whole externally reachable surface: every route, and the fields each POST accepts.

No route runs a command, script or path, and there is no catch-all.
"""

from __future__ import annotations

from dataclasses import dataclass

from ummanu.webproto.po_ops import MAX_ATTACHMENT_BYTES

#: Route body encodings: a JSON object (programs) or a submitted form (browsers; the sprint form's
#: request id lives in the markup, so a double click or retry is one sprint).
JSON_BODY = "json"
FORM_BODY = "form"
#: The raw bytes of one image.
IMAGE_BODY = "image"

#: The largest body of an ordinary route: a handful of short fields.
MAX_BODY_BYTES = 64 * 1024
#: The largest form of one PO message. A form spells a non-Latin letter in six bytes or more.
MAX_MESSAGE_FORM_BYTES = 512 * 1024


@dataclass(frozen=True, slots=True)
class Route:
    """One reachable thing, and the operation behind it."""

    method: str
    pattern: str
    handler: str
    #: The layer call this route is a transport for, named so the table reads as the contract it is.
    operation: str
    #: JSON object or HTML form, which decode to the same shape under the same closed field list, or
    #: the bytes of one image.
    body: str = JSON_BODY
    #: Page routes render a refusal as a page with the same status.
    page: bool = False
    #: The most bytes a request body may carry.
    max_bytes: int = MAX_BODY_BYTES

    @property
    def segments(self) -> tuple[str, ...]:
        return tuple(part for part in self.pattern.split("/") if part)


#: The whole externally reachable surface of this service.
ROUTES: tuple[Route, ...] = (
    Route("GET", "/", "dashboard", "reads.system_snapshot", page=True),
    Route("GET", "/board", "board_page", "reads.board_view", page=True),
    Route("GET", "/tasks/{ref}", "task_page", "reads.task_snapshot", page=True),
    # One of the card's local-pty heads, read-only; an unrecorded run id is 404.
    Route("GET", "/tasks/{ref}/heads/{run_id}", "head_page", "reads.head_view", page=True),
    Route("GET", "/sprints", "sprints_page", "sprint_reads.sprint_list", page=True),
    Route("GET", "/projects", "projects_page", "reads.system_snapshot", page=True),
    Route("GET", "/projects/{project}", "project_page", "reads.system_snapshot", page=True),
    Route("GET", "/sprints/new", "sprint_form", "sprint_reads.sprint_options", page=True),
    Route("POST", "/sprints", "sprint_create", "sprint_ops.sprint_create", body=FORM_BODY, page=True),
    Route("GET", "/sprints/{ref}", "sprint_page", "sprint_reads.sprint_state", page=True),
    # The sprint's observer head, read-only, in the card head view's shape; another run id is 404.
    Route("GET", "/sprints/{ref}/heads/{run_id}", "sprint_head_page", "reads.sprint_head_view", page=True),
    Route("GET", "/api/system", "system", "reads.system_snapshot"),
    Route("GET", "/api/tasks/{ref}", "task", "reads.task_snapshot"),
    Route("GET", "/api/tasks/{ref}/events", "events", "reads.task_events"),
    Route("GET", "/api/tasks/{ref}/runs", "task_runs", "ops.run_list"),
    Route("GET", "/api/tasks/{ref}/heads/{run_id}", "head", "reads.head_view"),
    Route("GET", "/api/runs/{run_id}", "run", "ops.run_state"),
    Route("POST", "/api/runs/start", "start", "ops.run_start"),
    Route("POST", "/api/runs/review", "review", "ops.run_review"),
    # The operator's routes: each is one existing layer operation.
    Route("GET", "/history", "commands_page", "command_reads.command_history", page=True),
    # The page behind the bottom bar's lamp: recorded problems by code, and which make it red.
    Route("GET", "/doctor", "doctor_page", "doctor.doctor_snapshot", page=True),
    Route("GET", "/api/pause", "pause", "pause_reads.pause_state"),
    Route("GET", "/api/pause/scope", "pause_scope", "pause_reads.pause_scope"),
    Route("POST", "/api/pause/drain", "pause_drain", "pause_ops.pause_drain"),
    Route("POST", "/api/pause/resume", "pause_resume", "pause_ops.pause_resume"),
    Route("GET", "/api/sprints", "sprints", "sprint_reads.sprint_list"),
    Route("GET", "/api/sprints/{ref}/heads/{run_id}", "sprint_head", "reads.sprint_head_view"),
    Route("POST", "/api/sprints/{ref}/comment", "sprint_comment", "sprint_ops.sprint_comment"),
    Route("POST", "/api/sprints/{ref}/close", "sprint_close", "sprint_ops.sprint_close"),
    Route("GET", "/api/history", "commands", "command_reads.command_history"),
    Route("GET", "/api/history/{request_id}", "command_request", "command_reads.command_request"),
    Route("POST", "/api/tasks/{ref}/comment", "task_comment", "card_ops.task_comment"),
    Route("POST", "/api/tasks/{ref}/move", "task_move", "card_ops.task_move"),
    # Spends one Codex rate-limit reset credit; idempotent on `request_id` (also the provider's redeem id).
    Route("POST", "/api/providers/codex/reset-limit", "codex_reset_limit", "provider_ops.codex_reset_limit"),
    # The PO head, behind the same front password as every other route.
    Route("GET", "/po", "po_page", "po.po_overview", page=True),
    Route("POST", "/po/sessions", "po_create", "po.po_create_session", body=FORM_BODY, page=True),
    Route("GET", "/po/sessions/{session}", "po_session_page", "po.po_session", page=True),
    Route(
        "POST",
        "/po/sessions/{session}/messages",
        "po_send",
        "po.po_send",
        body=FORM_BODY,
        page=True,
        max_bytes=MAX_MESSAGE_FORM_BYTES,
    ),
    # The composer's script uploads a pasted or picked image here before the message names it.
    Route(
        "POST",
        "/po/sessions/{session}/attachments",
        "po_attach",
        "po.po_attach",
        body=IMAGE_BODY,
        max_bytes=MAX_ATTACHMENT_BYTES,
    ),
    Route("GET", "/po/sessions/{session}/attachments/{name}", "po_attachment", "po.po_attachment"),
    Route("POST", "/po/sessions/{session}/stop", "po_stop", "po.po_stop", body=FORM_BODY, page=True),
    Route("POST", "/po/sessions/{session}/close", "po_close", "po.po_close", body=FORM_BODY, page=True),
    Route("POST", "/po/sessions/{session}/title", "po_rename", "po.po_rename", body=FORM_BODY, page=True),
    Route("GET", "/po/api/sessions/{session}", "po_session_json", "po.po_session"),
    # The owner's bell: list, mark one read, mark all read (notices only); board `owner_events` only.
    Route("GET", "/owner-events", "owner_events_page", "owner_events.owner_event_list", page=True),
    Route(
        "POST",
        "/owner-events/read-all",
        "owner_events_read_all",
        "owner_events.mark_all_read",
        body=FORM_BODY,
        page=True,
    ),
    Route(
        "POST",
        "/owner-events/{event_id}/read",
        "owner_event_read",
        "owner_events.mark_read",
        body=FORM_BODY,
        page=True,
    ),
)

#: Every route under this prefix needs the PO layer.
PO_PREFIX = "/po"
PO_CREATE_FIELDS = frozenset({"request_id", "cli", "model", "effort"})
PO_SEND_FIELDS = frozenset({"request_id", "text", "attachment"})
PO_STOP_FIELDS = frozenset({"seq"})
PO_CLOSE_FIELDS: frozenset[str] = frozenset()
PO_RENAME_FIELDS = frozenset({"title"})
#: Form fields of every /po POST, by handler. A set with `request_id` marks a route whose operation
#: takes the id into `PoStore`'s request transaction (held by `tests.test_web_po_transport`).
PO_FORM_FIELDS = {
    "po_create": PO_CREATE_FIELDS,
    "po_send": PO_SEND_FIELDS,
    "po_stop": PO_STOP_FIELDS,
    "po_close": PO_CLOSE_FIELDS,
    "po_rename": PO_RENAME_FIELDS,
}


#: The fields each POST accepts, and the only ones; unknown fields are refused, never ignored.
START_FIELDS = frozenset({"ref", "request_id", "profile", "instruction"})
SPRINT_COMMENT_FIELDS = frozenset({"request_id", "body"})
SPRINT_CLOSE_FIELDS = frozenset({"request_id", "reason", "closeout", "decisions"})
PAUSE_DRAIN_FIELDS = frozenset({"reason"})
PAUSE_RESUME_FIELDS: frozenset[str] = frozenset()
TASK_COMMENT_FIELDS = frozenset({"request_id", "body"})
TASK_MOVE_FIELDS = frozenset({"request_id", "target", "reason", "sprint_override", "sprint_override_reason"})
CODEX_RESET_FIELDS = frozenset({"request_id"})
#: Owner event forms carry only the return view: `view=all`, else the unread default.
OWNER_EVENT_FIELDS = frozenset({"view"})
REVIEW_FIELDS = frozenset({"ref", "request_id", "profile", "worker_run_id"})
SPRINT_FIELDS = frozenset(
    {
        "request_id",
        "product",
        "goal",
        "definition_of_done",
        "issues",
        "projects",
        "observer",
        "worker",
        "reviewer",
        "local_run_exceptions",
    }
)
