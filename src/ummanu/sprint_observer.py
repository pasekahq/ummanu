"""The observer a sprint declares: one durable tagged value, four forms, nothing implied.

There is no default, no value inherited from the head registry and no missing-field fallback:

  {"kind": "head", "profile": "claude-opus-high"}  executable, one concrete head
  {"kind": "none"}                                  executable, the sprint runs without one
  {"kind": "historical", "profile": <head>,         a closed row whose head the migration
   "source": "observer_lifecycle_audit",            recovered from durable lifecycle events
   "event_id": <evt>}
  {"kind": "historical", "profile": null,           a closed row that never launched one
   "source": "migration_unknown"}

A historical value records what happened and is never executable. An open sprint carrying one is corrupt,
and so is any row without a value.

A sprint may also pin its two executor roles, under a different contract: see "The optional executor
pins" below.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

OBSERVER_FIELD = "sprint_observer"

KIND_HEAD = "head"
KIND_NONE = "none"
KIND_HISTORICAL = "historical"

SOURCE_LIFECYCLE_AUDIT = "observer_lifecycle_audit"
SOURCE_MIGRATION_UNKNOWN = "migration_unknown"

# How `--observer none` is spelled; reserved here because no head profile may be called that.
NONE_SPELLING = "none"

# Why an open sprint's declared observer cannot be executed. Each fails closed; they are named apart
# because the repair differs.
REASON_MISSING = "observer_missing"
REASON_MALFORMED = "observer_malformed"
REASON_HISTORICAL = "observer_historical"
REASON_UNKNOWN_PROFILE = "observer_unknown_profile"


class ObserverMetadataError(Exception):
    """An open sprint whose declared observer cannot be executed."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def head_choice(profile: str) -> dict[str, Any]:
    return {"kind": KIND_HEAD, "profile": str(profile)}


def none_choice() -> dict[str, Any]:
    return {"kind": KIND_NONE}


def historical_recovered(profile: str, event_id: str) -> dict[str, Any]:
    return {
        "kind": KIND_HISTORICAL,
        "profile": str(profile),
        "source": SOURCE_LIFECYCLE_AUDIT,
        "event_id": str(event_id),
    }


def historical_unknown() -> dict[str, Any]:
    return {"kind": KIND_HISTORICAL, "profile": None, "source": SOURCE_MIGRATION_UNKNOWN}


def parse_observer(raw: Any) -> dict[str, Any] | None:
    """One of the four tagged forms, or None for anything else.

    None never means "absent": the caller decides that from the metadata key, because an absent field and an
    unreadable one are repaired differently. Shapes match exactly, keys included, so no extra field can ride
    on the value.
    """
    source = raw
    if isinstance(raw, str):
        try:
            source = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(source, dict):
        return None
    kind = source.get("kind")
    keys = set(source)
    if kind == KIND_NONE and keys == {"kind"}:
        return none_choice()
    if kind == KIND_HEAD and keys == {"kind", "profile"}:
        profile = source.get("profile")
        if isinstance(profile, str) and profile.strip():
            return head_choice(profile.strip())
        return None
    if kind == KIND_HISTORICAL and keys == {"kind", "profile", "source", "event_id"}:
        profile = source.get("profile")
        event_id = source.get("event_id")
        if (
            source.get("source") == SOURCE_LIFECYCLE_AUDIT
            and isinstance(profile, str)
            and profile.strip()
            and isinstance(event_id, str)
            and event_id.strip()
        ):
            return historical_recovered(profile.strip(), event_id.strip())
        return None
    if kind == KIND_HISTORICAL and keys == {"kind", "profile", "source"}:
        if source.get("source") == SOURCE_MIGRATION_UNKNOWN and source.get("profile") is None:
            return historical_unknown()
        return None
    return None


def encode_observer(value: dict[str, Any]) -> str:
    """The exact text one observer value is stored as, so equality is byte equality."""
    parsed = parse_observer(value)
    if parsed is None:
        raise ValueError(f"not an observer value: {value!r}")
    return json.dumps(parsed, sort_keys=True, separators=(",", ":"))


def is_executable(value: dict[str, Any] | None) -> bool:
    return isinstance(value, dict) and value.get("kind") in {KIND_HEAD, KIND_NONE}


def observer_choice(spelling: str) -> dict[str, Any] | None:
    """The executable value an operator spelled, or None when the word is not one."""
    text = (spelling or "").strip()
    if not text:
        return None
    if text == NONE_SPELLING:
        return none_choice()
    return head_choice(text)


def executable_observer(sprint: dict[str, Any]) -> dict[str, Any]:
    """The choice an open sprint declares, or `ObserverMetadataError` naming why there is none."""
    if "observer" not in sprint:
        raise ObserverMetadataError(
            REASON_MISSING,
            f"sprint {sprint.get('ref') or '?'} declares no observer",
        )
    value = parse_observer(sprint.get("observer"))
    if value is None:
        raise ObserverMetadataError(
            REASON_MALFORMED,
            f"sprint {sprint.get('ref') or '?'} carries an observer value that is not one of the "
            "four tagged forms",
        )
    if not is_executable(value):
        raise ObserverMetadataError(
            REASON_HISTORICAL,
            f"sprint {sprint.get('ref') or '?'} carries migration provenance "
            f"({value.get('source')}), which is a record of what ran and never a head to run",
        )
    return value


def installed_head_profiles(instance: str | Path | None) -> set[str]:
    """The head profiles this installation runs off, or `ObserverMetadataError`.

    The snapshot the dispatcher resolves a declared head against, so "valid profile" means one thing
    everywhere. An unreadable registry is a refusal, never a pass.
    """
    if instance is None:
        raise ObserverMetadataError(
            REASON_UNKNOWN_PROFILE,
            "the head registry is needed to validate a head profile, and no instance directory was given",
        )
    from ummanu.head_registry import HeadRegistryConfigError, installed_heads

    try:
        profiles = installed_heads(Path(instance)).get("profiles")
    except HeadRegistryConfigError as exc:
        raise ObserverMetadataError(
            REASON_UNKNOWN_PROFILE, f"the head registry could not be read: {exc}"
        ) from None
    if not isinstance(profiles, dict):
        raise ObserverMetadataError(REASON_UNKNOWN_PROFILE, "the head registry has no profiles table")
    return {str(name) for name in profiles}


def check_observer_profile(value: dict[str, Any], profiles: set[str], *, subject: str) -> None:
    """Refuse a declared head the registry does not have. `none` and provenance have no profile."""
    if not isinstance(value, dict) or value.get("kind") != KIND_HEAD:
        return
    profile = str(value.get("profile") or "")
    if profile not in profiles:
        raise ObserverMetadataError(
            REASON_UNKNOWN_PROFILE,
            f"{subject} declares observer head {profile!r}, which is not a profile of this "
            "installation's head registry",
        )


# --- The optional executor pins -----------------------------------------------------------------
#
# A sprint may fix the head profile its cards run on, for the worker and the reviewer independently.
# Three states, kept apart everywhere:
#
#   the field is absent   nothing is pinned; the observer picks the profile per card
#   the field names a     every card of this sprint runs that role on exactly that profile
#   registry profile
#   the field holds       corruption; reported as such, never read as "pinned nothing"
#   anything else
#
# There is no `none`: a sprint can run without an observer, but not without a worker or reviewer, so the
# word is refused.

WORKER_FIELD = "sprint_worker"
REVIEWER_FIELD = "sprint_reviewer"
# The two executor roles, in the order they are shown, with the field each one is stored in.
EXECUTOR_FIELDS: dict[str, str] = {"worker": WORKER_FIELD, "reviewer": REVIEWER_FIELD}

EXECUTOR_UNSET = "unset"
EXECUTOR_PINNED = "pinned"
EXECUTOR_MALFORMED = "malformed"


def executor_unset() -> dict[str, Any]:
    """No constraint: the owner pinned no profile for this role."""
    return {"state": EXECUTOR_UNSET}


def executor_pinned(profile: str) -> dict[str, Any]:
    return {"state": EXECUTOR_PINNED, "profile": str(profile)}


def executor_malformed() -> dict[str, Any]:
    return {"state": EXECUTOR_MALFORMED}


def parse_executor(raw: Any) -> dict[str, Any]:
    """The stored pin of one executor role: pinned or malformed, never unset.

    The caller decides absence from the metadata key, as for the observer; a corrupt field did not choose to
    pin nothing.
    """
    if not isinstance(raw, str):
        return executor_malformed()
    if not raw or raw != raw.strip() or raw == NONE_SPELLING:
        return executor_malformed()
    return executor_pinned(raw)


def encode_executor(profile: str) -> str:
    """The exact text one pin is stored as, so equality is byte equality."""
    value = parse_executor(profile)
    if value["state"] != EXECUTOR_PINNED:
        raise ValueError(f"not an executor profile: {profile!r}")
    return str(value["profile"])


def stored_executors(meta: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Both pins as the row holds them, with a state for each role whatever the row carries."""
    return {
        role: (parse_executor(meta[field]) if field in meta else executor_unset())
        for role, field in EXECUTOR_FIELDS.items()
    }


def pinned_executor(sprint: dict[str, Any], role: str) -> str:
    """The profile this sprint pins for `role`, or `""` when it pins none or the value is malformed.

    A caller that must fail closed on a malformed pin reads the state instead.
    """
    state = (sprint.get("executors") or {}).get(role) or executor_unset()
    return str(state.get("profile") or "") if state.get("state") == EXECUTOR_PINNED else ""
