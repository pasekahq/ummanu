"""Seed versus integration base: the two different git meanings a card's workspace block carries.

The seed is where the checkout starts: a reslice successor inherits its predecessor's unreleased
content from a card branch or an exact object id. The integration base is where the increment lands:
the pull request's base, the range its history is read over, the `base_sha` of the gate receipt and
the merge target. It is durable and shared, never a card branch: a project's `pull_request` CI does not
trigger there, so the gate would wait on an empty check rollup.

The rules live here, not in the dispatcher, because the board refuses a bad card before a workspace
exists.
"""

from __future__ import annotations

import re

# The namespace of one card's published candidate (`dispatch.helpers._legacy_worker_branch`). Such a
# branch dies with its card, so it is a legitimate seed and never an integration target.
CARD_BRANCH_PREFIX = "pipeline/"

# Deliberately narrow: the value travels into `git fetch` and `orca worktree create --base-branch`, so
# anything readable as an option or a path traversal is refused here.
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_EXACT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# A remote serves an object only by its full id, so an abbreviated one cannot be fetched.
_ABBREVIATED_SHA_RE = re.compile(r"^[0-9a-f]{7,39}$")


class IntegrationBaseError(ValueError):
    """A card names an integration base the project cannot integrate into."""


def is_card_branch(ref: str) -> bool:
    """Whether `ref` is in the per-card branch namespace the dispatcher owns."""
    return str(ref or "").startswith(CARD_BRANCH_PREFIX)


def is_exact_sha(ref: str) -> bool:
    return bool(_EXACT_SHA_RE.match(str(ref or "")))


def ref_shape_refusal(value: str, *, field: str) -> str:
    """Why `value` is not a usable git ref for `field`, or "" when it is."""
    if not _REF_RE.match(str(value or "")):
        return (
            f"{field} must be a git ref or object id matching [A-Za-z0-9][A-Za-z0-9._/-]{{0,199}}; "
            f"{value!r} is not"
        )
    if str(value).endswith("/") or "//" in str(value) or ".." in str(value):
        return f"{field} {value!r} is not a well-formed git ref"
    return ""


def integration_base_refusal(value: str) -> str:
    """Why `value` may not be a card's integration base, or "" when its shape is acceptable.

    Shape only: `resolve_integration_base` decides whether this project integrates into the branch.
    """
    shape = ref_shape_refusal(value, field="base branch")
    if shape:
        return shape
    if is_card_branch(value):
        return (
            f"base branch {value!r} is a card branch: it is another card's candidate, it dies with "
            "that card, and the project's pull_request CI does not trigger for it. A successor that "
            "needs the predecessor's content inherits it as a seed (--seed-ref) and integrates into "
            "the project's default branch"
        )
    if is_exact_sha(value):
        return (
            f"base branch {value!r} is an object id, not a branch: an increment is merged into a "
            "branch. An exact candidate belongs in --seed-ref"
        )
    return ""


def seed_ref_refusal(value: str) -> str:
    """Why `value` may not be a card's seed, or "" when it may."""
    if _ABBREVIATED_SHA_RE.match(str(value or "")):
        return (
            f"seed ref {value!r} looks like an abbreviated object id; the dispatcher fetches the seed "
            "from the project remote, which serves an object only by its full 40-character id"
        )
    return ref_shape_refusal(value, field="seed ref")


def resolve_integration_base(*, default_branch: str, declared: list[str] | None, override: str | None) -> str:
    """The branch this card integrates into, refusing an override the project cannot integrate into.

    `declared` is the binding's `integration_bases`: the long-lived branches besides the default one
    for which the project's CI triggers.
    """
    default = str(default_branch or "").strip() or "main"
    chosen = str(override or "").strip()
    if not chosen:
        return default
    refusal = integration_base_refusal(chosen)
    if refusal:
        raise IntegrationBaseError(refusal)
    allowed = {default} | {str(item).strip() for item in (declared or []) if str(item).strip()}
    if chosen not in allowed:
        raise IntegrationBaseError(
            f"base branch {chosen!r} is not an integration target of this project "
            f"(declared: {', '.join(sorted(allowed))}); a card cannot invent one, because the "
            "project's required CI only triggers for the branches it declares"
        )
    return chosen
