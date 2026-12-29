"""The web application: one handler per route, and one layer operation behind each.

Stateless transport over :mod:`ummanu.webproto`: no session, cache or state between requests (watch
cursors and form request ids live in the client). The only decision made here is who may make a
mutation (:func:`ummanu.web.origin.cross_origin_reason`), once on the POST path. The surface is
`ummanu.web.routes.ROUTES`: an unrouted path is 404 and an unrouted method 405. See docs/protocols/web.md,
"Serving the pipeline locally".
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from typing import Any
from urllib.parse import quote, unquote

from ummanu.web import pages
from ummanu.web.doctor import DoctorLayer
from ummanu.web.origin import cross_origin_reason
from ummanu.web.request_parsing import (
    _all,
    _blank_submission,
    _decisions,
    _events_count,
    _fields,
    _first,
    _flag,
    _incomplete,
    _int,
    _limit,
    _one,
    _payload,
    _pin,
    _query,
    _required,
    _submission,
    _text,
)
from ummanu.web.responses import Response, _html, _json, _redirect
from ummanu.web.routes import (
    CODEX_RESET_FIELDS,
    MAX_BODY_BYTES,
    OWNER_EVENT_FIELDS,
    PAUSE_DRAIN_FIELDS,
    PAUSE_RESUME_FIELDS,
    PO_CLOSE_FIELDS,
    PO_CREATE_FIELDS,
    PO_PREFIX,
    PO_RENAME_FIELDS,
    PO_SEND_FIELDS,
    PO_STOP_FIELDS,
    REVIEW_FIELDS,
    ROUTES,
    SPRINT_CLOSE_FIELDS,
    SPRINT_COMMENT_FIELDS,
    SPRINT_FIELDS,
    START_FIELDS,
    TASK_COMMENT_FIELDS,
    TASK_MOVE_FIELDS,
    Route,
)
from ummanu.web.statuses import status_for
from ummanu.webproto.errors import OperationPending, ReadError, RuntimeUnavailable, ValidationRefused
from ummanu.webproto.journal import MAX_LIMIT
from ummanu.webproto.owner_events import OwnerEventLayer

PO_NOT_SERVED = "this web process was built without the PO layers, so /po is not served"
PROVIDER_OPS_NOT_BUILT = "this web process was built without the provider operation layer"
OWNER_EVENTS_NOT_BUILT = "this web process was built without the owner events layer"

#: How many commands the dashboard's feed and the commands page show per read.
FEED_LIMIT = 25
#: Card-page event read size: enough for a full transition timeline (the API default is a short tail).
TASK_PAGE_EVENTS = 200

#: Role and actor for writes from here. The web has no identity of its own (the front checks the
#: owner's password), so it acts as `po` and names itself `web` in the audit.
SPRINT_ROLE = "po"
SPRINT_ACTOR = "web"


class WebApp:
    """The routing half, built over the read, operation and sprint layers.

    Layers are injected (so tests drive every route against fakes). Required layers are positional,
    so a missing one fails at construction; the keyword-only ones are optional features.
    """

    def __init__(
        self,
        reads: Any,
        ops: Any,
        sprint_reads: Any,
        sprint_ops: Any,
        pause_reads: Any,
        pause_ops: Any,
        command_reads: Any,
        card_ops: Any,
        provider_usage: Any | None = None,
        doctor: Any | None = None,
        *,
        po: Any | None = None,
        owner_events: Any | None = None,
        provider_ops: Any | None = None,
    ) -> None:
        self.reads = reads
        self.ops = ops
        self.sprint_reads = sprint_reads
        self.sprint_ops = sprint_ops
        self.pause_reads = pause_reads
        self.pause_ops = pause_ops
        self.command_reads = command_reads
        self.card_ops = card_ops
        self.provider_usage = provider_usage
        #: Cached recorded health behind the doctor lamp and page. Optional: without it every page
        #: is served and the lamp reads unknown (red).
        self.doctor = doctor
        #: PO sessions. Optional: without them /po is not served.
        self.po = po
        #: The owner's bell. Optional: without it no bell is drawn and its routes answer the reason.
        self.owner_events = owner_events
        #: The Codex reset. Optional: without it the reset route answers 503 and spends nothing.
        self.provider_ops = provider_ops

    # -- the entry point -------------------------------------------------------------------

    def handle(
        self,
        method: str,
        path: str,
        *,
        query: str = "",
        body: bytes = b"",
        headers: Any = None,
    ) -> Response:
        """One request, answered. The only place a protocol code becomes a status.

        The cross-origin check runs here, once for every POST, before any handler. Per-request
        context (set for this call only, never shared between requests): the bottom bar's limits
        source, the doctor lamp source and the bell source as callables (so JSON routes pay no
        read), one pinned health and owner-events reading, and whether this is a POST (a page
        answering a submission must not auto-reload, which would re-send it).
        """
        with (
            pages.limits_source(self._limits_section),
            pages.doctor_source(self._doctor_section),
            pages.bell_source(self._bell_section if self.owner_events is not None else None),
            pages.from_post(method == "POST"),
            self._one_health_reading(),
            self.owner_events.one_reading()
            if isinstance(self.owner_events, OwnerEventLayer)
            else nullcontext(),
        ):
            return self._handle(method, path, query=query, body=body, headers=headers)

    def _handle(
        self,
        method: str,
        path: str,
        *,
        query: str = "",
        body: bytes = b"",
        headers: Any = None,
    ) -> Response:
        route, params = self.match(method, path)
        if route is None:
            return self._refuse(
                method,
                path,
                status=params["status"],
                code=params["code"],
                message=params["message"],
            )
        if route.method == "POST":
            reason = cross_origin_reason(headers)
            if reason is not None:
                return self._deny(route, status=403, code="cross_origin", message=reason)
        # Checked by path so any future /po route is refused too when the PO layer is not built.
        if self.po is None and (route.pattern == PO_PREFIX or route.pattern.startswith(PO_PREFIX + "/")):
            return self._deny(route, status=503, code="po_unavailable", message=PO_NOT_SERVED)
        handler: Callable[..., Response] = getattr(self, f"_{route.handler}")
        try:
            payload = _payload(route, body)
            return handler(params, _query(query), payload)
        except ReadError as exc:
            return self._error(route, exc)

    def match(self, method: str, path: str) -> tuple[Route | None, dict[str, Any]]:
        """The route for this request, or why there is none: 404 for a path, 405 for a method.

        A literal route wins over a placeholder route (`/api/runs/start` is not a run named
        "start"), independent of table order.
        """
        wanted = [unquote(part) for part in path.split("/") if part]
        candidates = [
            (route, params)
            for route, params in ((route, _bind(route.segments, wanted)) for route in ROUTES)
            if params is not None
        ]
        literal = [pair for pair in candidates if not pair[1]]
        for route, params in literal or candidates:
            if route.method == method.upper():
                return route, params
        if candidates:
            allowed = ", ".join(sorted({route.method for route, _ in (literal or candidates)}))
            return None, {
                "status": 405,
                "code": "method_not_allowed",
                "message": f"{method} is not one of the methods this route answers ({allowed})",
            }
        return None, {
            "status": 404,
            "code": "not_found",
            "message": "this service answers only the named routes it publishes; there is no route here",
        }

    def body_limit(self, method: str, path: str) -> int:
        """The most bytes the body of this request may carry."""
        route, _ = self.match(method, path)
        return MAX_BODY_BYTES if route is None else route.max_bytes

    # -- read routes -----------------------------------------------------------------------

    def _system(self, _params, _query, _body) -> Response:
        return _json(200, self.reads.system_snapshot())

    def _task(self, params, query, _body) -> Response:
        return _json(200, self.reads.task_snapshot(params["ref"], events=_events_count(query)))

    def _events(self, params, query, _body) -> Response:
        return _json(
            200,
            self.reads.task_events(params["ref"], _one(query, "cursor"), limit=_limit(query)),
        )

    def _head(self, params, _query, _body) -> Response:
        return _json(200, self.reads.head_view(params["ref"], params["run_id"]))

    def _sprint_head(self, params, _query, _body) -> Response:
        return _json(200, self.reads.sprint_head_view(params["ref"], params["run_id"]))

    def _task_runs(self, params, _query, _body) -> Response:
        return _json(200, self.ops.run_list(params["ref"]))

    def _run(self, params, _query, _body) -> Response:
        return _json(200, self.ops.run_state(params["run_id"]))

    # -- run routes ------------------------------------------------------------------------

    def _start(self, _params, _query, body) -> Response:
        _fields(body, START_FIELDS, "start")
        return _json(
            200,
            self.ops.run_start(
                _required(body, "ref"),
                request_id=_required(body, "request_id"),
                profile=_required(body, "profile"),
                instruction=_text(body.get("instruction")),
            ),
        )

    def _review(self, _params, _query, body) -> Response:
        _fields(body, REVIEW_FIELDS, "review")
        return _json(
            200,
            self.ops.run_review(
                request_id=_required(body, "request_id"),
                profile=_required(body, "profile"),
                ref=_text(body.get("ref")),
                worker_run_id=_text(body.get("worker_run_id")),
            ),
        )

    # -- pause routes ----------------------------------------------------------------------

    def _pause(self, _params, _query, _body) -> Response:
        return _json(200, self.pause_reads.pause_state())

    def _pause_scope(self, _params, _query, _body) -> Response:
        return _json(200, self.pause_reads.pause_scope())

    def _pause_drain(self, _params, _query, body) -> Response:
        _fields(body, PAUSE_DRAIN_FIELDS, "pause drain")
        return _json(200, self.pause_ops.pause_drain(actor=SPRINT_ACTOR, reason=_required(body, "reason")))

    def _pause_resume(self, _params, _query, body) -> Response:
        _fields(body, PAUSE_RESUME_FIELDS, "pause resume")
        return _json(200, self.pause_ops.pause_resume(actor=SPRINT_ACTOR))

    # -- sprint operation routes -----------------------------------------------------------

    def _sprints(self, _params, query, _body) -> Response:
        statuses = [value for value in query.get("status") or [] if value]
        return _json(200, self.sprint_reads.sprint_list(statuses=statuses or None))

    def _sprint_comment(self, params, _query, body) -> Response:
        _fields(body, SPRINT_COMMENT_FIELDS, "sprint comment")
        return _json(
            200,
            self.sprint_ops.sprint_comment(
                request_id=_required(body, "request_id"),
                actor=SPRINT_ACTOR,
                role=SPRINT_ROLE,
                reference=params["ref"],
                body=_required(body, "body"),
            ),
        )

    def _sprint_close(self, params, _query, body) -> Response:
        _fields(body, SPRINT_CLOSE_FIELDS, "sprint close")
        return _json(
            200,
            self.sprint_ops.sprint_close(
                request_id=_required(body, "request_id"),
                actor=SPRINT_ACTOR,
                role=SPRINT_ROLE,
                reference=params["ref"],
                reason=_required(body, "reason"),
                closeout=_required(body, "closeout"),
                decisions=_decisions(body.get("decisions")),
            ),
        )

    # -- command routes --------------------------------------------------------------------

    def _commands(self, _params, query, _body) -> Response:
        return _json(200, self.command_reads.command_history(_one(query, "cursor"), limit=_limit(query)))

    def _command_request(self, params, _query, _body) -> Response:
        return _json(200, self.command_reads.command_request(params["request_id"]))

    # -- card operation routes -------------------------------------------------------------

    def _task_comment(self, params, _query, body) -> Response:
        _fields(body, TASK_COMMENT_FIELDS, "card comment")
        return _json(
            200,
            self.card_ops.task_comment(
                request_id=_required(body, "request_id"),
                actor=SPRINT_ACTOR,
                role=SPRINT_ROLE,
                reference=params["ref"],
                body=_required(body, "body"),
            ),
        )

    def _task_move(self, params, _query, body) -> Response:
        _fields(body, TASK_MOVE_FIELDS, "card move")
        return _json(
            200,
            self.card_ops.task_move(
                request_id=_required(body, "request_id"),
                actor=SPRINT_ACTOR,
                role=SPRINT_ROLE,
                reference=params["ref"],
                target=_required(body, "target"),
                reason=_required(body, "reason"),
                sprint_override=_flag(body.get("sprint_override")),
                sprint_override_reason=_text(body.get("sprint_override_reason")),
            ),
        )

    # -- provider operation routes ---------------------------------------------------------

    def _codex_reset_limit(self, _params, _query, body) -> Response:
        _fields(body, CODEX_RESET_FIELDS, "Codex reset")
        if self.provider_ops is None:
            raise RuntimeUnavailable(PROVIDER_OPS_NOT_BUILT)
        return _json(
            200,
            self.provider_ops.codex_reset_limit(request_id=_required(body, "request_id"), actor=SPRINT_ACTOR),
        )

    # -- pages -----------------------------------------------------------------------------

    def _dashboard(self, _params, _query, _body) -> Response:
        """The operator's one screen, assembled from four reads that fail apart.

        Only the snapshot's refusal fails the page; pause, open sprints and the command feed each
        show their own reason instead.
        """
        snapshot = self.reads.system_snapshot()
        pause = self._or_reason(self.pause_reads.pause_state)
        sprints = self._or_reason(lambda: self.sprint_reads.sprint_list(statuses=["open"]))
        # A count only, so no token; an unavailable PO store just hides it.
        po = self._or_reason(self.po.po_running_count) if self.po is not None else None
        return _html(200, pages.dashboard(snapshot, pause=pause, sprints=sprints, po=po))

    def _board_page(self, _params, query, _body) -> Response:
        document = self.reads.board_view(project=_one(query, "project"), sprint=_one(query, "sprint"))
        return _html(200, pages.board(document, filters=self.reads.board_filters()))

    def _task_page(self, params, query, _body) -> Response:
        ref = params["ref"]
        snapshot = self.reads.task_snapshot(
            ref, events=_int(query, "events", TASK_PAGE_EVENTS, ceiling=MAX_LIMIT)
        )
        return _html(
            200,
            pages.task(snapshot, runs=self._runs_or_reason(ref), sessions=self._session_titles(snapshot)),
        )

    def _session_titles(self, snapshot: dict[str, Any]) -> dict[str, Any] | None:
        """Titles of the PO sessions a card page links to, or the reason they are unavailable.

        None when no session is named or there is no PO layer (the page shows short ids).
        """
        named = pages.po_sessions_named(snapshot)
        if not named or self.po is None:
            return None
        return self._or_reason(lambda: self.po.po_session_titles(named))

    def _head_page(self, params, _query, _body) -> Response:
        return _html(200, pages.head_view(self.reads.head_view(params["ref"], params["run_id"])))

    def _sprint_head_page(self, params, _query, _body) -> Response:
        return _html(200, pages.head_view(self.reads.sprint_head_view(params["ref"], params["run_id"])))

    def _sprints_page(self, _params, query, _body) -> Response:
        view = "archive" if _one(query, "view") == "archive" else "active"
        statuses = ["open"] if view == "active" else ["closed", "stopped"]
        return _html(
            200,
            pages.sprints_page(
                self.sprint_reads.sprint_list(statuses=statuses),
                view=view,
                search=_one(query, "q") or "",
                project=_one(query, "project") or "",
            ),
        )

    def _projects_page(self, _params, _query, _body) -> Response:
        return _html(200, pages.projects_page(self.reads.system_snapshot()))

    def _project_page(self, params, _query, _body) -> Response:
        snapshot = self.reads.system_snapshot()
        projects = (snapshot.get("projects") or {}).get("items") or []
        if not any(
            str(item.get("id") or "") == params["project"] for item in projects if isinstance(item, dict)
        ):
            return _html(
                404,
                pages.error(404, "project_not_found", f"project {params['project']} is not registered"),
            )
        sprints = self._or_reason(lambda: self.sprint_reads.sprint_list(statuses=None))
        markup = pages.project_page(snapshot, project_id=params["project"], sprints=sprints)
        return _html(200, markup)

    def _doctor_page(self, _params, _query, _body) -> Response:
        return _html(200, pages.doctor(self._doctor_section()))

    def _commands_page(self, _params, query, _body) -> Response:
        return _html(
            200,
            pages.commands(self.command_reads.command_history(_one(query, "cursor"), limit=_limit(query))),
        )

    def _owner_events_page(self, _params, query, _body) -> Response:
        # Unread is the default; only `?all=1` widens it, any other value falls back.
        unread_only = _one(query, "all") not in {"1", "true", "yes", "on"}
        document = self._owner_event_layer().owner_event_list(unread_only=unread_only)
        marked = _one(query, "marked")
        if marked is not None and marked.isdecimal():
            document["read_feedback"] = _owner_read_feedback(int(marked), document)
        return _html(200, pages.owner_events(document))

    def _owner_event_read(self, params, _query, body) -> Response:
        _fields(body, OWNER_EVENT_FIELDS, "owner event read")
        self._owner_event_layer().mark_read(params["event_id"])
        return _redirect(_owner_events_back(body), what="the event is read")

    def _owner_events_read_all(self, _params, _query, body) -> Response:
        _fields(body, OWNER_EVENT_FIELDS, "owner events read")
        result = self._owner_event_layer().mark_all_read()
        marked = result["marked"]
        back = _owner_events_back(body)
        back += ("&" if "?" in back else "?") + f"marked={marked}"
        return _redirect(back, what=_owner_read_feedback(marked, result))

    def _owner_event_layer(self) -> Any:
        if self.owner_events is None:
            raise RuntimeUnavailable(OWNER_EVENTS_NOT_BUILT)
        return self.owner_events

    def _bell_section(self) -> dict[str, Any]:
        """The header bell's count, read from the board for this render; a refusal is its reason."""
        try:
            return self._owner_event_layer().unread_count()
        except ReadError as exc:
            return {"state": "unavailable", "reason": exc.message, "count": 0}

    def _limits_section(self) -> dict[str, Any] | None:
        """The provider limits for a page, or `None` when this process was built without them.

        The cached layer's call, behind both the dashboard panel and every page's bottom bar.
        """
        if self.provider_usage is None:
            return None
        return self._or_reason(self.provider_usage.usage_snapshot)

    def _one_health_reading(self) -> AbstractContextManager[None]:
        """One health reading for this whole request: the dashboard's panel and the lamp alike.

        Pins the doctor cache for the request so both lookups agree across a cache expiry. Only a
        real `DoctorLayer` is pinned.
        """
        if isinstance(self.doctor, DoctorLayer):
            return self.doctor.one_reading()
        return nullcontext()

    def _doctor_section(self) -> dict[str, Any] | None:
        """The recorded health for a page, or `None` when this process was built without it.

        The cached layer's call, behind both the lamp and the doctor page.
        """
        if self.doctor is None:
            return None
        return self._or_reason(self.doctor.doctor_snapshot)

    def _or_reason(self, read: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """A section's document, or the reason it has none, for a page made of several reads."""
        try:
            return {"available": True, "reason": None, "document": read()}
        except ReadError as exc:
            return {"available": False, "reason": exc.message, "document": None}

    def _runs_or_reason(self, ref: str) -> dict[str, Any]:
        """The card's product runs for the page, or the reason there are none to show.

        A refused run listing does not take the card page down.
        """
        try:
            return {"available": True, "reason": None, "items": self.ops.card_runs(ref)["items"]}
        except ReadError as exc:
            return {"available": False, "reason": exc.message, "items": []}

    # -- sprint routes ---------------------------------------------------------------------

    def _sprint_form(self, _params, _query, _body) -> Response:
        """The empty form, on this installation's own catalogue.

        The request id is minted here, once per rendered form: a reload is a new intention (new id),
        a resubmission of the open form is the same one (same id).
        """
        return _html(
            200,
            pages.sprint_form(
                self.sprint_reads.sprint_options(),
                submitted=_blank_submission(_request_id()),
                errors={},
            ),
        )

    def _sprint_create(self, _params, _query, body) -> Response:
        """One submission: refuse what is incomplete, hand the rest down, and go to the sprint.

        Missing form fields are refused here per field; admissibility (profiles, issues, projects,
        reservations) is the writer's judgement, shown beside the typed values. Success is a 303 to
        the sprint. `sprint_create` claims the id with an input digest before judging, so a refusal
        other than `OperationPending` re-renders with a fresh id (the old one is spent and nothing was
        created); `OperationPending` keeps the id and values, because only that id reaches the sprint.
        """
        _fields(body, SPRINT_FIELDS, "sprint create")
        submitted = _submission(body)
        errors = _incomplete(submitted)
        try:
            local_run_exceptions = json.loads(submitted["local_run_exceptions"] or "[]")
            if not isinstance(local_run_exceptions, list):
                raise ValueError("local_run_exceptions must be a list")  # noqa: TRY004 - uniform JSON value validation
        except ValueError:
            errors["local_run_exceptions"] = "Enter a JSON list of project, argv and rationale entries."
        if errors:
            # Nothing reached the layer, so this id was never claimed.
            return self._form_again(submitted, errors=errors, status=400)
        try:
            created = self.sprint_ops.sprint_create(
                request_id=submitted["request_id"],
                actor=SPRINT_ACTOR,
                role=SPRINT_ROLE,
                product=submitted["product"],
                goal=submitted["goal"],
                definition_of_done=submitted["definition_of_done"],
                issues=list(submitted["issues"]),
                projects=list(submitted["projects"]),
                observer=submitted["observer"],
                worker=_pin(submitted["worker"]),
                reviewer=_pin(submitted["reviewer"]),
                local_run_exceptions=local_run_exceptions,
            )
        except OperationPending as exc:
            return self._form_again(submitted, errors={}, status=status_for(exc.code), refusal=exc)
        except ReadError as exc:
            return self._form_again(
                submitted, errors={}, status=status_for(exc.code), refusal=exc, fresh=True
            )
        reference = str((created.get("sprint") or {}).get("ref") or "")
        return _redirect(f"/sprints/{quote(reference)}")

    def _sprint_page(self, params, _query, _body) -> Response:
        return _html(200, pages.sprint(self.sprint_reads.sprint_state(params["ref"])))

    def _form_again(
        self,
        submitted: dict[str, Any],
        *,
        errors: dict[str, str],
        status: int,
        refusal: ReadError | None = None,
        fresh: bool = False,
    ) -> Response:
        """The form the person just submitted, with what was refused and everything they typed.

        `fresh` mints a new request id (only when the layer refused without creating a sprint); every
        other value comes back untouched, including a choice the catalogue no longer offers. An
        unreadable catalogue is shown as its own section rather than replacing the refusal.
        """
        shown = dict(submitted)
        if fresh:
            shown["request_id"] = _request_id()
        try:
            options, catalogue = self.sprint_reads.sprint_options(), None
        except ReadError as exc:
            options, catalogue = None, exc.message
        return _html(
            status,
            pages.sprint_form(
                options,
                submitted=shown,
                errors=errors,
                refusal=None if refusal is None else refusal.to_json(),
                catalogue=catalogue,
                reissued=fresh,
            ),
        )

    # -- the PO head -----------------------------------------------------------------------

    def _po_page(self, _params, query, _body) -> Response:
        closed = _first(query, "closed") == "1"
        return _html(200, pages.po_page(self.po.po_overview(closed=closed), request_id=_po_request_id()))

    def _po_create(self, _params, _query, body) -> Response:
        _fields(body, PO_CREATE_FIELDS, "PO session create")
        cli, model = _first(body, "cli"), _first(body, "model")
        # No effort, or `default`, is refused by the PO layer and re-renders the form with the reason.
        effort = _first(body, "effort")
        try:
            created = self.po.po_create_session(
                request_id=_first(body, "request_id"), cli=cli, model=model, effort=effort
            )
        except Exception as caught:  # noqa: BLE001 - any refusal re-renders the form, its id kept unless definite
            exc = _as_refusal(caught)
            request_id = _first(body, "request_id") if _keeps_request_id(exc) else _po_request_id()
            submitted = {"cli": cli, "model": model, "effort": effort}
            return _refused_form(
                exc,
                self.po.po_overview,
                lambda overview: pages.po_page(
                    overview,
                    request_id=request_id,
                    refusal=exc.to_json(),
                    submitted=submitted,
                ),
                lambda unread: pages.po_form_again(
                    "/po/sessions",
                    "new session",
                    refusal=exc.to_json(),
                    unread=unread,
                    kept=[("request_id", request_id), *submitted.items()],
                ),
            )
        return _redirect(f"/po/sessions/{quote(str(created['session_id']))}", what="the session is open")

    def _po_session_page(self, params, _query, _body) -> Response:
        document = self._po_session_document(params["session"])
        return _html(200, pages.po_session(document, request_id=_po_request_id()))

    def _po_session_json(self, params, query, _body) -> Response:
        # The page's poller watches turns only, so `cards=0` skips the board listing.
        return _json(200, self._po_session_document(params["session"], cards=_one(query, "cards") != "0"))

    def _po_session_document(self, session_id: str, *, cards: bool = True) -> dict[str, Any]:
        """The session from the PO layer, plus the cards it delegated from one board listing.

        A refused board marks only `delegated`. Without `cards`, `delegated` is null and the board is
        not read.
        """
        document = self.po.po_session(session_id)
        if not cards:
            return {**document, "delegated": None}
        try:
            delegated = self.reads.po_delegated(session_id)
        except ReadError as exc:
            delegated = {
                "kind": "po_delegated",
                "session": session_id,
                "source": {"state": "unavailable", "reason": exc.message},
                "items": None,
            }
        return {**document, "delegated": delegated}

    def _po_send(self, params, _query, body) -> Response:
        """One message into the PO service's queue. A refusal renders the session again with the text kept.

        A message for a running turn is queued, not refused. The re-rendered form keeps its request id
        (a resend replays) unless the refusal wrote nothing (`_keeps_request_id`).
        """
        _fields(body, PO_SEND_FIELDS, "PO message")
        session_id = params["session"]
        request_id, text = _first(body, "request_id"), _first(body, "text")
        attachments = _all(body, "attachment")
        try:
            self.po.po_send(request_id=request_id, session_id=session_id, text=text, attachments=attachments)
        except Exception as caught:  # noqa: BLE001 - any refusal re-renders the form, its id kept unless definite
            exc = _as_refusal(caught)
            if exc.code == "not_found":
                raise exc from None
            form_id = request_id if _keeps_request_id(exc) else _po_request_id()
            return _refused_form(
                exc,
                lambda: self._po_session_document(session_id),
                lambda document: pages.po_session(
                    document,
                    request_id=form_id,
                    draft=text,
                    attachments=attachments,
                    refusal=exc.to_json(),
                ),
                lambda unread: pages.po_form_again(
                    f"/po/sessions/{quote(session_id)}/messages",
                    "send",
                    refusal=exc.to_json(),
                    unread=unread,
                    kept=[("request_id", form_id), *(("attachment", name) for name in attachments)],
                    text=text,
                ),
            )
        return _redirect(f"/po/sessions/{quote(session_id)}", what="the message is sent")

    def _po_attach(self, params, _query, body) -> Response:
        return _json(200, self.po.po_attach(session_id=params["session"], data=body["data"]))

    def _po_attachment(self, params, _query, _body) -> Response:
        stored = self.po.po_attachment(session_id=params["session"], name=params["name"])
        return Response(200, stored["data"], stored["media_type"])

    def _po_stop(self, params, _query, body) -> Response:
        _fields(body, PO_STOP_FIELDS, "PO stop")
        raw = _first(body, "seq")
        if not raw.isdigit():
            raise ValidationRefused("seq names the running turn to stop, as a whole number")
        self.po.po_stop(session_id=params["session"], seq=int(raw))
        return _redirect(f"/po/sessions/{quote(params['session'])}", what="the turn is stopped")

    def _po_close(self, params, _query, body) -> Response:
        """Close as the owner; closed already is the same answer. A running turn renders the session refused."""
        _fields(body, PO_CLOSE_FIELDS, "PO close")
        session_id = params["session"]
        try:
            self.po.po_close(session_id=session_id)
        except ReadError as exc:
            if exc.code == "not_found":
                raise
            refusal = exc.to_json()
            return _refused_form(
                exc,
                lambda: self._po_session_document(session_id),
                lambda document: pages.po_session(
                    document,
                    request_id=_po_request_id(),
                    refusal=refusal,
                    refused="close",
                ),
                lambda unread: pages.po_form_again(
                    f"/po/sessions/{quote(session_id)}/close",
                    "close",
                    refusal=refusal,
                    unread=unread,
                    refused="close",
                ),
            )
        return _redirect("/po", what="the session is closed")

    def _po_rename(self, params, _query, body) -> Response:
        """Set the title, open or closed; an empty one clears it. A refusal renders the session with the text kept."""
        _fields(body, PO_RENAME_FIELDS, "PO title")
        session_id, title = params["session"], _first(body, "title")
        try:
            self.po.po_rename(session_id=session_id, title=title)
        except ReadError as exc:
            if exc.code == "not_found":
                raise
            refusal = exc.to_json()
            return _refused_form(
                exc,
                lambda: self._po_session_document(session_id),
                lambda document: pages.po_session(
                    document,
                    request_id=_po_request_id(),
                    refusal=refusal,
                    refused="title",
                    title_draft=title,
                ),
                lambda unread: pages.po_form_again(
                    f"/po/sessions/{quote(session_id)}/title",
                    "rename",
                    refusal=refusal,
                    unread=unread,
                    refused="title",
                    title=title,
                ),
            )
        return _redirect(f"/po/sessions/{quote(session_id)}", what="the title is saved")

    # -- failures --------------------------------------------------------------------------

    def _error(self, route: Route, exc: ReadError) -> Response:
        status = status_for(exc.code)
        if route.page:
            return _html(status, pages.error(status, exc.code, exc.message))
        return _json(status, {"error": exc.to_json()})

    def _deny(self, route: Route, *, status: int, code: str, message: str) -> Response:
        """A refusal this transport made itself, in the shape the route answers in."""
        if route.page:
            return _html(status, pages.error(status, code, message))
        return _json(status, {"error": {"code": code, "message": message}})

    def _refuse(self, method: str, path: str, *, status: int, code: str, message: str) -> Response:
        if status == 404 and method.upper() == "GET" and not path.startswith("/api/"):
            return _html(status, pages.error(status, code, message))
        return _json(status, {"error": {"code": code, "message": message}})


# -- helpers of the handlers -------------------------------------------------------------------


def _bind(pattern: tuple[str, ...], wanted: list[str]) -> dict[str, Any] | None:
    if len(pattern) != len(wanted):
        return None
    params: dict[str, Any] = {}
    for expected, given in zip(pattern, wanted, strict=True):
        if expected.startswith("{") and expected.endswith("}"):
            params[expected[1:-1]] = given
        elif expected != given:
            return None
    return params


def _owner_events_back(body: dict[str, Any]) -> str:
    """Where an owner event form returns: the all view when pressed from it, else the unread default."""
    return "/owner-events?all=1" if _one(body, "view") == "all" else "/owner-events"


def _request_id() -> str:
    """The id one form carries for its whole life. See :meth:`WebApp._sprint_form`."""
    return f"web-sprint-{uuid.uuid4()}"


def _po_request_id() -> str:
    """The id one PO form carries for its whole life, as the sprint form's does."""
    return f"web-po-{uuid.uuid4()}"


def _as_refusal(exc: Exception) -> ReadError:
    """A /po form's failure as a refusal to render; an exception of any other type is unmarked."""
    if isinstance(exc, ReadError):
        return exc
    return RuntimeUnavailable(f"the PO layer failed: {type(exc).__name__}: {exc}")


def _refused_form(
    exc: ReadError,
    read: Callable[[], dict[str, Any]],
    page: Callable[[dict[str, Any]], str],
    again: Callable[[str], str],
) -> Response:
    """A refused /po form in its own page, or alone when the store cannot read that page either."""
    status = status_for(exc.code)
    try:
        document = read()
    except Exception as caught:  # noqa: BLE001 - what was typed survives any read failure
        return _html(status, again(_as_refusal(caught).message))
    return _html(status, page(document))


def _keeps_request_id(exc: ReadError) -> bool:
    """Whether a refused create or send form keeps its request id: always, unless it wrote nothing.

    Only a refusal marked `nothing_written` (`ummanu.webproto.errors.NOTHING_WRITTEN`) gets a fresh
    id. Anything else may follow an accepted request, and only the same id makes a resend a replay.
    """
    return exc.data.get("nothing_written") is not True


def _owner_read_feedback(marked: int, document: dict[str, Any]) -> str:
    if document["source"]["state"] != "available":
        return (
            f"Marked {marked} notices read; the events that remain could not be counted: "
            f"{document['source']['reason']}"
        )
    held = document["held_count"]
    needs = document["needs_owner_count"]
    return (
        f"Marked {marked} notices read; {needs} owner-attention events remain: "
        f"{held} held by an unanswered handover or unresolved escalation, "
        f"{needs - held} can be marked read individually. Bulk read marks notices only."
    )
