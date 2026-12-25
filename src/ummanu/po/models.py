"""Which models and reasoning efforts a PO session may be opened with, per CLI.

`instance.yaml` sets ``po.models`` and ``po.efforts``; a CLI it does not name keeps the product default,
and an empty list offers that CLI none. A new session's effort is always explicit
(:func:`require_explicit_effort`). ``default``, which passes no effort flag, is never offered, even when
listed; it exists only as the stored value of older sessions, which still resume without a flag.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ummanu.po.store import CLIS, DEFAULT_EFFORT

DEFAULT_MODELS: dict[str, tuple[str, ...]] = {
    "claude": ("claude-opus-5-5",),
    "codex": ("gpt-6-astra", "gpt-6-sol", "gpt-5.6-terra"),
}

# What each CLI's flag takes (checked on Claude Code 2.1.280, `--effort`, and Codex 0.155.1,
# `-c model_reasoning_effort=`), with `high` first so a form preselects it.
DEFAULT_EFFORTS: dict[str, tuple[str, ...]] = {
    "claude": ("high", "low", "medium", "xhigh", "max"),
    "codex": ("high", "low", "medium", "xhigh"),
}

# Values that name no effort: the stored `default` and what a form or row may say instead.
UNSET_EFFORTS = frozenset({"", DEFAULT_EFFORT, "none"})


class EffortRefused(ValueError):
    """A new session's effort that is missing, `default`, or not offered for its CLI."""


def models_from_instance(instance: Mapping[str, Any] | None) -> dict[str, tuple[str, ...]]:
    return _lists(instance, "models", DEFAULT_MODELS)


def efforts_from_instance(instance: Mapping[str, Any] | None) -> dict[str, tuple[str, ...]]:
    return {
        cli: tuple(value for value in values if value.lower() not in UNSET_EFFORTS)
        for cli, values in _lists(instance, "efforts", DEFAULT_EFFORTS).items()
    }


def first_effort(cli: str, efforts: Mapping[str, Any]) -> str | None:
    """The effort a session of `cli` opens at without a choice: the first offered, or None."""
    for value in efforts.get(cli) or ():
        value = str(value).strip()
        if value.lower() not in UNSET_EFFORTS:
            return value
    return None


def require_explicit_effort(cli: str, effort: Any, efforts: Mapping[str, Any]) -> str:
    """The one gate for a new session's effort: `effort` stripped, or `EffortRefused` naming the offered."""
    offered = [
        value
        for value in (str(item).strip() for item in efforts.get(cli) or ())
        if value.lower() not in UNSET_EFFORTS
    ]
    listing = ", ".join(offered) if offered else "none"
    value = str(effort or "").strip()
    if value.lower() in UNSET_EFFORTS:
        raise EffortRefused(
            f"a new PO session needs an explicit effort; this installation offers for {cli}: {listing}"
        )
    if value not in offered:
        raise EffortRefused(f"{value!r} is not an effort this installation offers for {cli}: {listing}")
    return value


def _lists(
    instance: Mapping[str, Any] | None, key: str, defaults: Mapping[str, tuple[str, ...]]
) -> dict[str, tuple[str, ...]]:
    section = (instance or {}).get("po") if isinstance(instance, Mapping) else None
    configured = section.get(key) if isinstance(section, Mapping) else None
    found: dict[str, tuple[str, ...]] = {}
    for cli in CLIS:
        values = configured.get(cli) if isinstance(configured, Mapping) else None
        if values is None:
            found[cli] = defaults[cli]
        else:
            found[cli] = tuple(str(value).strip() for value in values if str(value).strip())
    return found


def default_session_choice(models: Mapping[str, Any]) -> tuple[str, str] | None:
    """The CLI and model of a session opened without a choice, or None when no CLI offers a model.

    The first CLI that offers any model, and its first one. The web's new-session form spells the same
    rule itself (`web/page_po.py`, `_po_new_session_form`), because the web transport imports nothing
    outside `ummanu.web` and `ummanu.webproto`: change both together.
    """
    for cli, values in models.items():
        listed = [str(value) for value in values or () if str(value).strip()]
        if listed:
            return str(cli), listed[0]
    return None


def successor_choice(
    previous: tuple[str, str, str] | None,
    models: Mapping[str, Any],
    efforts: Mapping[str, Any],
) -> tuple[str, str, str] | None:
    """The CLI, model and effort of a session opened to succeed a closed or missing one.

    The previous session's choice, or `default_session_choice` without one. A model or effort no longer
    offered gives way to the CLI's first offered one, or to the default choice when the CLI offers no
    model, so a model taken off `po.models` never returns through a successor. None when no CLI offers
    a model.
    """
    if previous is not None:
        cli, model, effort = previous
        offered = [str(value).strip() for value in models.get(cli) or () if str(value).strip()]
        if model not in offered:
            if offered:
                model = offered[0]
            else:
                choice = default_session_choice(models)
                if choice is None:
                    return None
                (cli, model) = choice
    else:
        choice = default_session_choice(models)
        if choice is None:
            return None
        (cli, model), effort = choice, ""
    if effort not in (efforts.get(cli) or ()):
        effort = first_effort(cli, efforts) or ""
    return cli, model, effort


__all__ = [
    "DEFAULT_EFFORTS",
    "DEFAULT_MODELS",
    "UNSET_EFFORTS",
    "EffortRefused",
    "default_session_choice",
    "efforts_from_instance",
    "first_effort",
    "models_from_instance",
    "require_explicit_effort",
    "successor_choice",
]
