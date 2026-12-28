"""Claude and Codex workspace preflight, and the model and environment a head's bring-up journals."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ummanu._fsutil import directory_lock
from ummanu.runtime.codex_preflight import (
    CodexPreflightError,
    ensure_codex_workspace_trusted as _preflight_codex_workspace,
    reject_symlinked_config as _reject_symlinked_config,
)
from ummanu.runtime.head.command import CLAUDE_SETTINGS_KEY
from ummanu.runtime.paths import env_value
from ummanu.runtime.role_env import (
    RoleEnvError,
    runtime_env,
)

CLAUDE_JSON_DEFAULT = str(Path.home() / ".claude.json")
CLAUDE_THEME_DEFAULT = "dark"
# Where the `claude` CLI itself takes a model from when the head profile pins none.
CLAUDE_MANAGED_SETTINGS_DEFAULT = "/etc/claude-code/managed-settings.json"
CLAUDE_MANAGED_SETTINGS_ENV = "CLAUDE_MANAGED_SETTINGS"
CLAUDE_CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"
CLAUDE_MODEL_ENV = "ANTHROPIC_MODEL"


class HeadLaunchError(RuntimeError):
    """A head that cannot be brought up in this workspace: its CLI's first-run state is unwritable."""


def ensure_claude_workspace_ready(
    workspace: str,
    config: Path | None = None,
    *,
    default_theme: str = CLAUDE_THEME_DEFAULT,
) -> None:
    """Pre-answer Claude Code first-run prompts for one headless workspace."""
    config_path = config or Path(env_value("UMMANU_CLAUDE_JSON", CLAUDE_JSON_DEFAULT))
    try:
        with directory_lock(config_path.parent):  # another launch marks its own workspace in the same file
            data = _load_claude_config(config_path)
            changed = _mark_claude_workspace_trusted(data, str(workspace), config_path)
            changed = _ensure_claude_theme(data, default_theme) or changed
            if changed:
                _save_claude_config(config_path, data)
    except OSError as exc:
        raise HeadLaunchError(f"cannot lock Claude config {config_path}: {exc}") from None


def ensure_codex_workspace_trusted(
    profile: dict[str, Any],
    workspace: str,
    config: Path | None = None,
) -> None:
    """The dispatcher's entry to the shared Codex interactive preflight."""
    try:
        _preflight_codex_workspace(profile, workspace, config)
    except CodexPreflightError as exc:
        raise HeadLaunchError(str(exc)) from None


def claude_launch_model(
    profile: dict[str, Any],
    *,
    workspace: str = "",
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """The model a `claude` bring-up will run under, and the source that named it.

    Reads the CLI's own sources in the CLI's precedence; nothing pinned gives an empty model under
    `cli_default`. `env` must be the head's environment: the role wrapper drops variables that are not
    role-allowlisted, so `os.environ` could name a model the CLI never receives.
    """
    environ = os.environ if env is None else env
    managed = _settings_model(
        Path(environ.get(CLAUDE_MANAGED_SETTINGS_ENV) or CLAUDE_MANAGED_SETTINGS_DEFAULT)
    )
    if managed:
        return managed, "managed_settings"
    pinned = str(profile.get("model") or "")
    if pinned:
        return pinned, "profile"
    from_env = str(environ.get(CLAUDE_MODEL_ENV) or "").strip()
    if from_env:
        return from_env, f"env:{CLAUDE_MODEL_ENV}"
    # `--settings` ranks above every settings file below it.
    settings = profile.get(CLAUDE_SETTINGS_KEY)
    if isinstance(settings, str) and settings:
        model = _settings_model(Path(settings))
        if model:
            return model, "profile_settings"
    if workspace:
        for name, source in (
            ("settings.local.json", "project_settings_local"),
            ("settings.json", "project_settings"),
        ):
            model = _settings_model(Path(workspace) / ".claude" / name)
            if model:
                return model, source
    user = _settings_model(_claude_config_dir(environ) / "settings.json")
    if user:
        return user, "user_settings"
    return "", "cli_default"


def _claude_config_dir(env: Mapping[str, str]) -> Path:
    override = env.get(CLAUDE_CONFIG_DIR_ENV)
    if override:
        return Path(override)
    home = env.get("HOME")
    return (Path(home) if home else Path.home()) / ".claude"


def _settings_model(path: Path) -> str:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return ""
    if not isinstance(loaded, dict):
        return ""
    return str(loaded.get("model") or "").strip()


def _load_claude_config(config: Path) -> dict[str, Any]:
    _reject_symlinked_claude_config(config)
    try:
        if not config.exists():
            return {}
        loaded = json.loads(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise HeadLaunchError(f"cannot read Claude config {config}: {exc}") from None
    if not isinstance(loaded, dict):
        raise HeadLaunchError(f"Claude config {config} has an unsupported shape")
    return loaded


def _mark_claude_workspace_trusted(data: dict[str, Any], workspace: str, config: Path) -> bool:
    projects = data.setdefault("projects", {})
    if not isinstance(projects, dict):
        raise HeadLaunchError(f"Claude config {config} has non-object projects")
    entry = projects.setdefault(workspace, {})
    if not isinstance(entry, dict):
        raise HeadLaunchError(f"Claude config {config} has non-object project entry for {workspace}")
    if entry.get("hasTrustDialogAccepted") is True:
        return False
    entry["hasTrustDialogAccepted"] = True
    return True


def _ensure_claude_theme(data: dict[str, Any], default_theme: str) -> bool:
    if data.get("theme"):
        return False
    data["theme"] = default_theme
    return True


def _save_claude_config(config: Path, data: dict[str, Any]) -> None:
    temp_path: Path | None = None
    try:
        _reject_symlinked_claude_config(config)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{config.name}.",
            suffix=".tmp",
            dir=config.parent,
            text=True,
        )
        temp_path = Path(temp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        _reject_symlinked_claude_config(config)
        os.replace(temp_path, config)
    except OSError as exc:
        raise HeadLaunchError(f"cannot update Claude config {config}: {exc}") from None
    finally:
        if temp_path is not None and temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass


def _reject_symlinked_claude_config(config: Path) -> None:
    """The codex preflight's symlink guard, raising this module's failure type."""
    try:
        _reject_symlinked_config(config, "Claude")
    except CodexPreflightError as exc:
        raise HeadLaunchError(str(exc)) from None


def role_launch_env(role: str) -> dict[str, str]:
    """The environment the role env wrapper will hand a head of `role`.

    Uses the wrapper's own call. A role the allowlist does not know falls back to `os.environ`; the
    wrapper cannot launch it.
    """
    try:
        return runtime_env(role)
    except RoleEnvError:
        return dict(os.environ)
