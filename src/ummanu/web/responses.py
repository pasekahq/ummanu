"""What a handler answers with, before any HTTP machinery has touched it."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ummanu.web import pages

JSON_TYPE = "application/json; charset=utf-8"
HTML_TYPE = "text/html; charset=utf-8"
FORM_TYPE = "application/x-www-form-urlencoded"


@dataclass(frozen=True, slots=True)
class Response:
    """What a handler produced, before any HTTP machinery has touched it."""

    status: int
    body: bytes
    content_type: str
    headers: dict[str, str] = field(default_factory=dict)


def _json(status: int, document: Any) -> Response:
    return Response(status, json.dumps(document, sort_keys=True).encode("utf-8"), JSON_TYPE)


def _html(status: int, markup: str) -> Response:
    return Response(status, markup.encode("utf-8"), HTML_TYPE)


def _redirect(location: str, *, what: str = "this sprint is open") -> Response:
    """See the thing that was made, at its own address.

    303 so the browser GETs the result and a refresh re-reads it instead of re-posting the form.
    """
    return Response(
        303, pages.redirect(location, what=what).encode("utf-8"), HTML_TYPE, {"Location": location}
    )
