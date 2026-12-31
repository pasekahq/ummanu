"""Bearer tokens of external PO clients.

A token names one client and one actor. The store keeps only its digest, and the actor of a request
comes only from the resolved token.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ummanu._fsutil import directory_lock, fsync_directory, sha256_text, write_private_json
from ummanu.board.owner_handover import OWNER
from ummanu.board.roles import BOARD_ROLES
from ummanu.board.sql_rows import now, rfc3339
from ummanu.kernel.identifiers import MachineIdError, require_machine_id
from ummanu.po.sprints import RESOLVER_ACTOR

STORE_DIR_NAME = "po-clients"
RECORD_VERSION = 1
RESERVED_ACTORS = frozenset({OWNER, "ummanu", RESOLVER_ACTOR, *(role.value for role in BOARD_ROLES)})

TOKEN_MISSING = "token_missing"
TOKEN_MALFORMED = "token_malformed"
TOKEN_UNKNOWN = "token_unknown"
TOKEN_MISMATCH = "token_mismatch"

_CLIENT_ID = re.compile(r"[0-9a-f]{32}")
_TOKEN = re.compile(r"([0-9a-f]{32})\.[A-Za-z0-9_-]{43}")


class PoClientError(ValueError):
    """A client operation is refused, or the store holds a record that cannot be used."""


@dataclass(frozen=True)
class PoClient:
    client_id: str
    actor: str
    created_at: str


@dataclass(frozen=True)
class IssuedPoClient:
    """A new client with its bearer token, which nothing can read again."""

    client: PoClient
    token: str


@dataclass(frozen=True)
class PoClientIdentity:
    client_id: str
    actor: str


@dataclass(frozen=True)
class PoClientRefusal:
    """Why a token has no identity. A revoked token is `token_unknown`: its record is gone."""

    code: str


def clients_dir(data_dir: Path) -> Path:
    return data_dir / STORE_DIR_NAME


def issue_client(data_dir: Path, actor: str) -> IssuedPoClient:
    """Store a client for `actor` and return its token. The data directory must exist."""
    _require_actor(actor)
    directory = clients_dir(data_dir)
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    with directory_lock(directory):
        for existing in _stored_clients(directory):
            if existing.actor == actor:
                raise PoClientError(f"actor {actor!r} already belongs to client {existing.client_id}")
        client = PoClient(uuid.uuid4().hex, actor, rfc3339(now()))
        token = f"{client.client_id}.{secrets.token_urlsafe(32)}"
        write_private_json(
            _record_path(directory, client.client_id),
            {
                "version": RECORD_VERSION,
                "client_id": client.client_id,
                "actor": client.actor,
                "created_at": client.created_at,
                "token_digest": sha256_text(token),
            },
        )
        fsync_directory(directory)
    return IssuedPoClient(client, token)


def list_clients(data_dir: Path) -> list[PoClient]:
    """The live clients, oldest first."""
    directory = clients_dir(data_dir)
    if not directory.is_dir():
        return []
    with directory_lock(directory):
        clients = _stored_clients(directory)
    return sorted(clients, key=lambda client: (client.created_at, client.actor))


def revoke_client(data_dir: Path, client_id: str) -> None:
    """Remove the client's record, readable or not, so its token no longer resolves."""
    if not _CLIENT_ID.fullmatch(client_id):
        raise PoClientError(f"client id {client_id!r} is not 32 lowercase hex digits")
    directory = clients_dir(data_dir)
    if not directory.is_dir():
        raise PoClientError(f"client {client_id} does not exist")
    with directory_lock(directory):
        try:
            _record_path(directory, client_id).unlink()
        except FileNotFoundError:
            raise PoClientError(f"client {client_id} does not exist") from None
        fsync_directory(directory)


def resolve_token(data_dir: Path, token: str | None) -> PoClientIdentity | PoClientRefusal:
    """The identity behind a bearer token, read from the store on every call.

    An unreadable or malformed record raises `PoClientError` or `OSError`: that is a fault of the store,
    not of the token.
    """
    if not token:
        return PoClientRefusal(TOKEN_MISSING)
    match = _TOKEN.fullmatch(token)
    if match is None:
        return PoClientRefusal(TOKEN_MALFORMED)
    try:
        client, digest = _read_record(_record_path(clients_dir(data_dir), match[1]))
    except FileNotFoundError:
        return PoClientRefusal(TOKEN_UNKNOWN)
    if not hmac.compare_digest(digest, sha256_text(token)):
        return PoClientRefusal(TOKEN_MISMATCH)
    return PoClientIdentity(client.client_id, client.actor)


def _require_actor(actor: object) -> str:
    try:
        name = require_machine_id("actor", actor)
    except MachineIdError as exc:
        raise PoClientError(str(exc)) from None
    if name in RESERVED_ACTORS:
        raise PoClientError(f"actor {name!r} is reserved for the owner or the pipeline")
    return name


def _record_path(directory: Path, client_id: str) -> Path:
    return directory / f"{client_id}.json"


def _stored_clients(directory: Path) -> list[PoClient]:
    return [_read_record(path)[0] for path in directory.glob("*.json")]


def _read_record(path: Path) -> tuple[PoClient, str]:
    """The client and token digest of one record, whose id must be the file's name."""
    raw = path.read_bytes()
    try:
        payload: Any = json.loads(raw)
        if payload["version"] != RECORD_VERSION or payload["client_id"] != path.stem:
            raise ValueError("wrong version or client id")
        created_at, digest = payload["created_at"], payload["token_digest"]
        if not isinstance(created_at, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("wrong creation time or digest")
        return PoClient(path.stem, _require_actor(payload["actor"]), created_at), digest
    except (KeyError, TypeError, ValueError) as exc:
        raise PoClientError(f"client record {path} is malformed: {exc}") from None
