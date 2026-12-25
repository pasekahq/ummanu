"""The guarded front: Caddy as a reverse proxy before the loopback web transport.

`ummanu.web` binds only a loopback address and implements no password, TLS or authorisation, so
everything from outside this host arrives through Caddy, which terminates TLS and authenticates the
owner. Caddy admits a browser with `basicauth`, then by a 30-day bearer cookie derived from an
independent session secret; `set-password` rotates that secret and so revokes every issued bearer.

:mod:`ummanu.webfront.caddyfile` renders the configuration. :mod:`ummanu.webfront.guard` reads one back,
edited or not, and names the published routes it serves without authenticating the owner.
"""

from __future__ import annotations

from ummanu.webfront.caddyfile import (
    DEFAULT_UPSTREAM_HOST,
    DEFAULT_UPSTREAM_PORT,
    HASH_SECRET_ID,
    PASSWORD_SECRET_ID,
    SESSION_SECRET_ID,
    USERNAME,
    FrontConfig,
    render,
)
from ummanu.webfront.guard import CaddyfileSyntaxError, unguarded_routes, upstreams

__all__ = [
    "DEFAULT_UPSTREAM_HOST",
    "DEFAULT_UPSTREAM_PORT",
    "HASH_SECRET_ID",
    "PASSWORD_SECRET_ID",
    "SESSION_SECRET_ID",
    "USERNAME",
    "CaddyfileSyntaxError",
    "FrontConfig",
    "render",
    "unguarded_routes",
    "upstreams",
]
