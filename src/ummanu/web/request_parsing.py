"""What a request carries, decoded and checked for shape: the query, the body and the sprint form.

A malformed value is a `ValidationRefused`; whether a well-formed one is admissible is the layer's to say.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs

from ummanu.web.routes import FORM_BODY, IMAGE_BODY, Route
from ummanu.webproto.errors import ValidationRefused
from ummanu.webproto.journal import DEFAULT_LIMIT, MAX_LIMIT
from ummanu.webproto.po_ops import MAX_ATTACHMENT_BYTES
from ummanu.webproto.reads import TASK_SNAPSHOT_EVENTS
from ummanu.webproto.sprint_reads import NONE_SPELLING

#: The largest request body read; every accepted body is a handful of short fields.
MAX_BODY_BYTES = 64 * 1024

#: The executor selects' "observer chooses" option; :func:`_pin` turns it into `None` (unpinned).
EXECUTOR_UNPINNED = ""


def _query(raw: str) -> dict[str, list[str]]:
    return parse_qs(raw or "", keep_blank_values=True)


def _one(query: dict[str, list[str]], name: str) -> str | None:
    values = query.get(name) or []
    return values[-1] if values and values[-1] != "" else None


def _int(query: dict[str, list[str]], name: str, default: int, *, ceiling: int) -> int:
    raw = _one(query, name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValidationRefused(f"{name} must be a whole number, not {raw!r}") from None
    if value < 1 or value > ceiling:
        raise ValidationRefused(f"{name} must be between 1 and {ceiling}")
    return value


def _limit(query: dict[str, list[str]]) -> int:
    return _int(query, "limit", DEFAULT_LIMIT, ceiling=MAX_LIMIT)


def _events_count(query: dict[str, list[str]]) -> int:
    return _int(query, "events", TASK_SNAPSHOT_EVENTS, ceiling=MAX_LIMIT)


def _payload(route: Route, raw: bytes) -> dict[str, Any]:
    """The body of this request, decoded the way this route says its clients send one."""
    if route.method != "POST":
        return {}
    if route.body == IMAGE_BODY:
        if len(raw) > MAX_ATTACHMENT_BYTES:
            raise ValidationRefused(f"an attachment is at most {MAX_ATTACHMENT_BYTES} bytes")
        return {"data": raw}
    return _form(raw) if route.body == FORM_BODY else _body(raw)


def _form(raw: bytes) -> dict[str, Any]:
    """A submitted HTML form, as the fields it carries.

    Repeated fields are lists. Blank values are kept: an empty executor select means "observer
    chooses", which must differ from an absent field.
    """
    if len(raw) > MAX_BODY_BYTES:
        raise ValidationRefused(f"this request body is larger than the {MAX_BODY_BYTES} bytes accepted here")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationRefused(f"this form is not UTF-8 text: {exc}") from None
    return {name: values for name, values in parse_qs(text, keep_blank_values=True).items()}


def _body(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_BODY_BYTES:
        raise ValidationRefused(f"this request body is larger than the {MAX_BODY_BYTES} bytes accepted here")
    if not raw.strip():
        raise ValidationRefused("this route takes a JSON object body")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValidationRefused(f"this request body is not JSON: {exc}") from None
    if not isinstance(payload, dict):
        raise ValidationRefused("this route takes a JSON object body")
    return payload


def _fields(body: dict[str, Any], allowed: frozenset[str], operation: str) -> None:
    unknown = sorted(set(body) - allowed)
    if unknown:
        raise ValidationRefused(
            f"the {operation} operation takes only {', '.join(sorted(allowed))}; "
            f"it was given {', '.join(unknown)}"
        )


def _required(body: dict[str, Any], name: str) -> str:
    value = _text(body.get(name))
    if not value:
        raise ValidationRefused(f"{name} is required")
    return value


def _text(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationRefused("every field of these requests is a string")
    return value


def _flag(value: Any) -> bool:
    """A JSON boolean, or the strings a form sends for one. Anything else is refused by name."""
    if value is None or value is False or value == "":
        return False
    if value is True:
        return True
    if isinstance(value, str) and value.lower() in {"true", "on", "yes", "1"}:
        return True
    if isinstance(value, str) and value.lower() in {"false", "off", "no", "0"}:
        return False
    raise ValidationRefused("sprint_override is a boolean")


def _decisions(value: Any) -> Any:
    """The close decisions as sent: absent, the CLI's decisions file as text, or its parsed object.

    Not parsed here; the layer uses the CLI's parser, so the web refuses exactly what it refuses.
    """
    if value is None or value == "" or value == {}:
        return None
    if not isinstance(value, str | dict):
        raise ValidationRefused("decisions is the decisions document as text, or as an object")
    return value


# -- the sprint submission ----------------------------------------------------------------------


def _submission(form: dict[str, Any]) -> dict[str, Any]:
    """One form as the sprint create's own vocabulary, and as what to put back in the boxes.

    The single shape both the handler and the page use, so a refused submission re-renders from
    exactly what was sent.
    """
    return {
        "request_id": _first(form, "request_id"),
        "product": _first(form, "product"),
        "goal": _first(form, "goal"),
        "definition_of_done": _first(form, "definition_of_done"),
        "issues": _all(form, "issues"),
        "projects": _all(form, "projects"),
        "observer": _first(form, "observer"),
        "worker": _first(form, "worker"),
        "reviewer": _first(form, "reviewer"),
        "local_run_exceptions": _first(form, "local_run_exceptions"),
    }


def _blank_submission(request_id: str) -> dict[str, Any]:
    submission = _submission({})
    submission["request_id"] = request_id
    return submission


def _first(form: dict[str, Any], name: str) -> str:
    values = _all(form, name)
    return values[-1] if values else ""


def _all(form: dict[str, Any], name: str) -> list[str]:
    raw = form.get(name)
    values = raw if isinstance(raw, list) else [] if raw is None else [raw]
    for value in values:
        if not isinstance(value, str):
            raise ValidationRefused("every field of a submitted form is text")
    return [value.strip() for value in values if str(value).strip()]


#: Fields the form itself requires, with their refusal text. Admissibility of filled values is the
#: writer's, never decided here.
_REQUIRED: tuple[tuple[str, str], ...] = (
    (
        "request_id",
        "this submission carries no request id, so it cannot be repeated safely; open the form again",
    ),
    ("product", "choose the product this sprint serves"),
    ("goal", "say what this sprint is for; a sprint with no goal cannot be reviewed against one"),
    ("definition_of_done", "say what would make this sprint done"),
    ("issues", "choose at least one open issue of that product for this sprint to serve"),
    ("projects", "choose at least one registered project for this sprint to reserve"),
    ("observer", "choose the observer head that will run this sprint"),
)


#: `none` is refused on this route only: it raises no observer, so the "start" button would start
#: nothing. It stays legal for `ummanu sprint create` and existing rows. Compared against the layer's
#: own `NONE_SPELLING`.
OBSERVER_MUST_BE_A_PROFILE = (
    "a sprint opened from here names the head that will run it: opening one with no observer means "
    "nothing is raised for it, which is not what this page's button says. Choose a profile, or open "
    "such a sprint with `ummanu sprint create --observer none`"
)


def _incomplete(submitted: dict[str, Any]) -> dict[str, str]:
    errors = {name: reason for name, reason in _REQUIRED if not submitted.get(name)}
    if "observer" not in errors and submitted.get("observer") == NONE_SPELLING:
        errors["observer"] = OBSERVER_MUST_BE_A_PROFILE
    return errors


def _pin(value: str) -> str | None:
    """One executor select, as the layer spells it: a profile, or `None` (nothing said, unpinned).

    An empty string must never travel down as if it were a profile name.
    """
    text = str(value or "").strip()
    return None if text == EXECUTOR_UNPINNED else text
