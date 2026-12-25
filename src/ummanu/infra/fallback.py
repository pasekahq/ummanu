"""Cross-family diagnostics for doctor and live-root config checks."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from ummanu.config import SchemaError


def fallback_errors(instance_dir: Path, instance: Any) -> list[SchemaError]:
    """Every head and PO session must be able to fall over to the other subscription family.

    The installation's own `heads/heads.toml`, when present, has to give each `claude` and `codex`
    profile a cross-family fallback at the same effort, and an unreadable one is an error. `po.models`
    has to offer a model on both CLIs or on neither. `ummanu config check` and `ummanu doctor` fail on
    these errors; `validate_instance` does not, so an installation with a gap still upgrades and runs.
    """
    from ummanu.head_registry import INSTANCE_HEADS_RELATIVE
    from ummanu.po.models import models_from_instance
    from ummanu.runtime.heads import HeadRegistryError, cross_family_gaps, validate_registry

    errors: list[SchemaError] = []
    path = instance_dir / INSTANCE_HEADS_RELATIVE
    if path.is_file():
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            profiles = data.get("profiles") or {}
            validate_registry(data.get("resources") or {}, profiles)
        except (OSError, UnicodeError, ValueError, HeadRegistryError, AttributeError) as exc:
            errors.append(
                SchemaError(str(INSTANCE_HEADS_RELATIVE), "<file>", f"head registry is invalid: {exc}")
            )
        else:
            for gap in cross_family_gaps(profiles):
                errors.append(SchemaError(str(INSTANCE_HEADS_RELATIVE), "profiles.fallback", gap))
    if not isinstance(instance, dict):
        return errors
    try:
        models = models_from_instance(instance)
    except (AttributeError, TypeError):
        return errors
    offered = {cli: bool(values) for cli, values in models.items()}
    if any(offered.values()) and not all(offered.values()):
        lone = next(cli for cli, has in offered.items() if has)
        missing = ", ".join(cli for cli, has in offered.items() if not has)
        errors.append(
            SchemaError(
                "instance.yaml",
                "po.models",
                f"a {lone} PO session has no model on {missing} to fall over to when its subscription is down",
            )
        )
    return errors
