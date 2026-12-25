"""The board client of an installation and the identity vocabulary its callers share with it.

The PostgreSQL board store (docs/BOARD_STORE.md) is the only backend. The vocabulary is the capabilities
a call site asks for, the transport's integer key ranges and the `<kind>_<store>_<n>` row identities.
"""

from __future__ import annotations

import hashlib
import re
from enum import StrEnum
from pathlib import Path
from typing import Any

#: What a row's identity and `audit.backend.kind` name as the store that answered.
BOARD_STORE_KIND = "postgres"


class BoardIdentityError(RuntimeError):
    """A board identity or key is outside the vocabulary this build reads."""


class BoardCapability(StrEnum):
    """A normalized board surface a caller requires from the board client."""

    CARD = "card"
    SPRINT = "sprint"
    PRODUCT_ISSUE = "product/issue"


#: Short names for the enum members.
CARD = BoardCapability.CARD
SPRINT = BoardCapability.SPRINT
PRODUCT_ISSUE = BoardCapability.PRODUCT_ISSUE

#: Which normalized surfaces the PostgreSQL implementation answers.
POSTGRES_SERVES: frozenset[BoardCapability] = frozenset({CARD, PRODUCT_ISSUE, SPRINT})


# The integer keys of the board client are one namespace: Cards below two billion, then a range per
# record kind. A Sprint range is split in half, so numbered references stay reversible and never collide
# with hashed custom ones.
CARD_KEY_BASE = 1
CARD_KEY_LIMIT = 2_000_000_000
RECORD_KINDS = ("sprint", "product", "issue")
RECORD_KEY_BASES = {"sprint": 2_000_000_000, "product": 3_000_000_000, "issue": 4_000_000_000}
RECORD_KEY_SPAN = 1_000_000_000
SPRINT_NUMBER_KEY_SPAN = RECORD_KEY_SPAN // 2
_ASCII_NUMBERED_SPRINT_REF = re.compile(r"^sprint:([0-9]+)$")


def sprint_reference_number(identifier: object) -> int | None:
    """The number of a canonical ``sprint:N`` reference, or None for a custom one."""
    text = str(identifier).strip()
    match = _ASCII_NUMBERED_SPRINT_REF.fullmatch(text)
    if match is None:
        return None
    number = int(match.group(1))
    if text != f"sprint:{number}":
        raise BoardIdentityError(f"a numbered Sprint reference must be canonical, not {text!r}")
    return number


def record_key(kind: str, identifier: str) -> int:
    """The stable transport key of one Sprint, Product or Issue identity."""
    if kind not in RECORD_KINDS:
        raise BoardIdentityError(f"a board record names one of {', '.join(RECORD_KINDS)}, not {kind!r}")
    text = str(identifier).strip()
    if not text:
        raise BoardIdentityError(f"a {kind} key needs an identifier")
    number = sprint_reference_number(text) if kind == "sprint" else None
    if number is not None:
        if number >= SPRINT_NUMBER_KEY_SPAN:
            raise BoardIdentityError(
                f"a numbered Sprint must be below {SPRINT_NUMBER_KEY_SPAN}, not {number}"
            )
        return RECORD_KEY_BASES[kind] + number
    digest = hashlib.sha256(f"{kind}:{text}".encode()).digest()
    offset = SPRINT_NUMBER_KEY_SPAN if kind == "sprint" else 0
    span = SPRINT_NUMBER_KEY_SPAN if kind == "sprint" else RECORD_KEY_SPAN
    return RECORD_KEY_BASES[kind] + offset + int.from_bytes(digest[:8], "big") % span


def record_key_kind(value: object) -> str | None:
    """The record kind whose range holds this transport key, or None."""
    try:
        number = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None
    for kind in RECORD_KINDS:
        base = RECORD_KEY_BASES[kind]
        if base <= number < base + RECORD_KEY_SPAN:
            return kind
    return None


def card_transport_key(value: object) -> int | None:
    """The value as a Card transport key, or None outside the Card range."""
    try:
        number = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None
    return number if CARD_KEY_BASE <= number < CARD_KEY_LIMIT else None


def board_client(
    instance_dir: str | Path,
    *,
    serves: tuple[BoardCapability, ...] = (CARD,),
    role: str = "app",
) -> Any:
    """The board client of one installation, which its reader, writer, audit owner and host follow.

    An unusable or unconfigured store raises `TaskError` with the store's own reason. `serves` names the
    surfaces the call site needs; one outside `POSTGRES_SERVES` is refused.
    """
    from ummanu.kernel.errors import TaskError

    unknown = tuple(entity for entity in serves if entity not in POSTGRES_SERVES)
    if unknown:
        raise TaskError(
            "backend_error",
            f"the board store serves {', '.join(sorted(POSTGRES_SERVES))} only, not {', '.join(unknown)}",
            1,
        )
    from ummanu.board.sql_cards import SqlCardClient
    from ummanu.board.store import BoardStoreError, resolve_role

    try:
        credentials = resolve_role(instance_dir, role)
    except BoardStoreError as exc:
        raise _store_refusal(exc) from None
    return SqlCardClient(credentials, instance_dir)


def card_client(instance_dir: str | Path, *, role: str = "app") -> Any:
    """`board_client` for a call site that needs cards only."""
    return board_client(instance_dir, serves=(CARD,), role=role)


def _store_refusal(exc: Exception) -> Exception:
    """The `TaskError` for a store refusal: CLI handlers print it, a `BoardStoreError` is a traceback."""
    from ummanu.kernel.errors import TaskError

    return TaskError("backend_unavailable", f"board store is not usable: {exc}", 1)


ENTITY_KINDS = ("task", "sprint")

#: `<kind>_<store word>_<n>`. Any lowercase store word matches, because recorded history holds identities
#: of an earlier store (docs/BOARD_STORE.md §9).
_ENTITY_IDENTITY = re.compile(r"^(?P<kind>[a-z]+)_[a-z]+_(?P<number>[0-9]+)$")


def entity_id(kind: str, number: int) -> str:
    """The `<kind>_postgres_<n>` identity of a row, where `number` is its `board_key`.

    Minted only here; `entity_number` reads it back.
    """
    if kind not in ENTITY_KINDS:
        raise BoardIdentityError(f"an entity identity names one of {', '.join(ENTITY_KINDS)}, not {kind!r}")
    return f"{kind}_{BOARD_STORE_KIND}_{int(number)}"


def entity_number(kind: str, value: object) -> int | None:
    """The positive number in a `<kind>_<store word>_<n>` identity, or None when it is not of this kind.

    A bare number is accepted too: old journal records carry no store word.
    """
    if kind not in ENTITY_KINDS:
        raise BoardIdentityError(f"an entity identity names one of {', '.join(ENTITY_KINDS)}, not {kind!r}")
    text = "" if value is None else str(value).strip()
    match = _ENTITY_IDENTITY.fullmatch(text)
    if match is not None:
        if match.group("kind") != kind:
            return None
        text = match.group("number")
    if not text.isdigit():
        return None
    number = int(text)
    return number if number > 0 else None


__all__ = [
    "BOARD_STORE_KIND",
    "CARD",
    "CARD_KEY_BASE",
    "CARD_KEY_LIMIT",
    "ENTITY_KINDS",
    "PRODUCT_ISSUE",
    "RECORD_KEY_BASES",
    "RECORD_KEY_SPAN",
    "RECORD_KINDS",
    "SPRINT",
    "BoardCapability",
    "BoardIdentityError",
    "board_client",
    "card_client",
    "card_transport_key",
    "entity_id",
    "entity_number",
    "record_key",
    "record_key_kind",
    "sprint_reference_number",
]
