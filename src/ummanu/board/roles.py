"""Canonical product-side board role vocabulary.

Runtime launch roles live in ``ummanu.runtime``, which does not import the board.
"""

from __future__ import annotations

from enum import StrEnum


class Role(StrEnum):
    """A role that may act on the normalized product board protocol."""

    PO = "po"
    DISPATCHER = "dispatcher"
    WORKER = "worker"
    REVIEWER = "reviewer"
    OBSERVER = "observer"
    STEWARD = "steward"
    RETRO = "retro"


BOARD_ROLES: frozenset[Role] = frozenset(Role)
COMMENT_ROLES: frozenset[Role] = BOARD_ROLES
CREATE_ROLES: frozenset[Role] = frozenset(
    {
        Role.PO,
        Role.STEWARD,
        Role.WORKER,
        Role.REVIEWER,
        Role.RETRO,
        Role.OBSERVER,
    }
)
# The steward's report card is the one create outside Issues it may make; `TaskWriter` names that
# exception explicitly.
PROPOSAL_CREATE_ROLES: frozenset[Role] = frozenset(
    {
        Role.WORKER,
        Role.REVIEWER,
        Role.RETRO,
        Role.STEWARD,
    }
)
EDIT_ROLES: frozenset[Role] = frozenset(
    {
        Role.PO,
        Role.DISPATCHER,
        Role.OBSERVER,
    }
)
