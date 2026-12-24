"""Who may make a mutation: the cross-origin check every POST passes before its handler."""

from __future__ import annotations

from typing import Any

#: The cross-origin refusal text, shown on the page.
CROSS_ORIGIN_REFUSAL = (
    "this request was made from a page this service did not serve, so it is refused before any "
    "operation runs; open the page from this service's own address and submit it there"
)


def cross_origin_reason(headers: Any) -> str | None:
    """Why this POST is refused as cross-origin, or `None` if it may proceed.

    Browsers send `Origin` on every non-GET/HEAD request, so an `Origin` whose host differs from
    `Host` (or `null`, or no `Host`) is refused. No `Origin` means not a browser (`ummanu web-run`,
    `curl`) and is allowed. Compare host and port, never scheme: the TLS front proxies to
    `127.0.0.1` over plain HTTP.
    """
    origin = _header(headers, "Origin")
    if not origin:
        return None
    if origin.strip().lower() == "null":
        return CROSS_ORIGIN_REFUSAL
    host = _header(headers, "Host")
    if not host:
        return CROSS_ORIGIN_REFUSAL
    return None if _authority(origin) == host.strip().lower() else CROSS_ORIGIN_REFUSAL


def _authority(origin: str) -> str:
    """The `host:port` of an origin, with the scheme dropped. See :func:`cross_origin_reason`."""
    text = origin.strip().lower()
    _scheme, separator, rest = text.partition("://")
    return (rest if separator else text).split("/")[0]


def _header(headers: Any, name: str) -> str:
    """One header, from whatever the caller was handed: a mapping, or `http.client.HTTPMessage`."""
    if headers is None:
        return ""
    getter = getattr(headers, "get", None)
    if getter is None:
        return ""
    value = getter(name)
    if value is None:
        value = getter(name.lower())
    return str(value or "")
