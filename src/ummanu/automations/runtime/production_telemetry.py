"""Read the production dispatcher's durable tick telemetry and resource-probe cache.

`ummanu.dispatch.production.record_tick_telemetry` writes the record under `tick_telemetry` in the
dispatcher's state file and defines its fields. `runtime/health.py` and the steward's `signals.py`
share this reader, so one place knows where the file is and what a missing one means.

An agent's unit has its own worktree and environment, so the file is the boundary and the dispatcher is
never imported. The path resolves as the dispatcher's own does: `UMMANU_DATA_DIR`, then `data_dir` of
the instance in `UMMANU_INSTANCE`, else beside `UMMANU_RUNTIME_ENV_FILE`, else the default one.
`UMMANU_PRODUCTION_STATE` overrides the whole file.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from ummanu.config import (
    ConfigError,
    DataDirError,
    instance_data_dir as _configured_data_dir,
    load_config,
    validate,
)
from ummanu.head_health import resource_health_path as _resource_health_path
from ummanu.runtime.paths import default_instance_path, env_value, instance_file as _config_file

DEFAULT_INSTANCE = default_instance_path()


def _instance_from_runtime_env() -> Path | None:
    """The directory of the unit's `UMMANU_RUNTIME_ENV_FILE`, or None when it is unset.

    Packaged agent units render that file in the instance directory, so a role without
    `UMMANU_INSTANCE` still finds a non-default instance.
    """
    configured = env_value("UMMANU_RUNTIME_ENV_FILE", nonempty=True)
    return Path(configured).expanduser().parent if configured else None


def instance_file() -> Path:
    configured = os.environ.get("UMMANU_INSTANCE")
    path = Path(configured).expanduser() if configured else (_instance_from_runtime_env() or DEFAULT_INSTANCE)
    return _config_file(path)


def instance_host_configuration() -> tuple[dict | None, str | None]:
    """The validated host section of this process's instance, or None and a diagnostic.

    Read here so no role takes its configuration from the checkout it was imported from.
    """
    path = instance_file()
    try:
        instance = load_config(path)
    except ConfigError as exc:
        return None, f"cannot read {path}: {exc}"
    errors = validate(instance, "instance", path.name)
    if errors:
        return None, f"invalid {path}: {'; '.join(str(error) for error in errors)}"
    if not isinstance(instance, dict):  # The schema guarantees this; do not fail open if it changes.
        return None, f"invalid {path}: instance root is not an object"
    host = instance.get("host", {})
    if not isinstance(host, dict):
        return None, f"invalid {path}: host is not an object"
    return host, None


def instance_data_dir() -> Path | None:
    """The installation's `data_dir` as the dispatcher resolves it, or None if it cannot be read.

    The caller falls back to the home default, so an unparseable instance cannot take down health.
    """
    try:
        return _configured_data_dir(instance_file())
    except DataDirError:
        return None


def data_dir() -> Path:
    configured = os.environ.get("UMMANU_DATA_DIR")
    if configured:
        return Path(configured).expanduser()
    return instance_data_dir() or Path.home() / "ummanu-data"


def state_path() -> Path:
    """The dispatcher's state file, resolved per call so it follows the current environment."""
    configured = env_value("UMMANU_PRODUCTION_STATE", nonempty=True)
    return Path(configured) if configured else data_dir() / "dispatcher" / "production-state.json"


def resource_health_path() -> Path:
    """The resource-probe cache the dispatcher keeps beside its state (writer: `HeadHealth`).

    `UMMANU_PRODUCTION_RESOURCE_HEALTH` overrides the file.
    """
    configured = env_value("UMMANU_PRODUCTION_RESOURCE_HEALTH", nonempty=True)
    return Path(configured) if configured else _resource_health_path(data_dir())


def read_resource_health() -> dict[str, dict] | None:
    """{resource: {status, last_transition}} from the dispatcher's cache, or None when unreadable.

    None means nothing was measured, unlike an empty cache: the caller keeps its previous baseline, so
    a transient read failure cannot erase a flip. `last_transition` is {} until one is recorded.
    """
    try:
        cache = json.loads(resource_health_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(cache, dict):
        return None
    try:
        return {
            str(rid): {
                "status": str(entry["status"]),
                "last_transition": entry.get("last_transition") or {},
            }
            for rid, entry in cache.items()
        }
    except (KeyError, TypeError, AttributeError):
        return None


@dataclass(frozen=True)
class TickTelemetry:
    """What the dispatcher durably recorded about its ticks, or why nothing could be read.

    `unavailable` is the reason as a short slug; it never means "healthy and quiet".
    """

    path: Path
    unavailable: str = ""
    last: dict = field(default_factory=dict)
    last_healthy_at: str = ""
    unhealthy: tuple[dict, ...] = ()
    unhealthy_total: int = 0
    tick_seq: int = 0
    # `incident` is the open run of unhealthy ticks, or {}; `recovery` is the last closed one with the
    # healthy tick that ended it. The totals are monotonic within a generation, so readers dedupe on
    # them.
    incident: dict = field(default_factory=dict)
    incident_total: int = 0
    recovery: dict = field(default_factory=dict)
    recovery_total: int = 0
    # The telemetry history the counters belong to. Empty means the writer stamped none, which a reader
    # must treat as "cannot tell", not as a change.
    generation: str = ""

    @property
    def available(self) -> bool:
        return not self.unavailable


def read() -> TickTelemetry:
    path = state_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return TickTelemetry(path, unavailable="production-state-missing")
    except (OSError, ValueError, UnicodeError):
        return TickTelemetry(path, unavailable="production-state-unreadable")
    telemetry = payload.get("tick_telemetry") if isinstance(payload, dict) else None
    if not isinstance(telemetry, dict):
        # The dispatcher has not recorded a tick in this state file.
        return TickTelemetry(path, unavailable="tick-telemetry-missing")
    last = telemetry.get("last")
    unhealthy = telemetry.get("unhealthy")
    incident = telemetry.get("incident")
    recovery = telemetry.get("recovery")
    return TickTelemetry(
        path=path,
        last=last if isinstance(last, dict) else {},
        last_healthy_at=str(telemetry.get("last_healthy_at") or ""),
        unhealthy=tuple(item for item in (unhealthy or []) if isinstance(item, dict))
        if isinstance(unhealthy, list)
        else (),
        unhealthy_total=_counter(telemetry.get("unhealthy_total")),
        tick_seq=_counter(telemetry.get("tick_seq")),
        generation=str(telemetry.get("generation") or ""),
        incident=incident if isinstance(incident, dict) else {},
        incident_total=_counter(telemetry.get("incident_total")),
        recovery=recovery if isinstance(recovery, dict) else {},
        recovery_total=_counter(telemetry.get("recovery_total")),
    )


def _counter(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def describe(entry: dict) -> str:
    """One-line diagnostic for a recorded tick: its status, caught errors and degraded actions.

    A tick can be red only because an action reported failure without raising, so both are named.
    """
    parts = [str(entry.get("status") or "unknown")]
    reason = str(entry.get("reason") or "")
    if reason:
        parts.append(reason)
    errors = [item for item in (entry.get("errors") or []) if isinstance(item, dict)]
    for error in errors:
        ref = str(error.get("ref") or "")
        code = str(error.get("code") or "error")
        parts.append(f"{ref} {code}".strip())
    hidden = _counter(entry.get("error_count")) - len(errors)
    if hidden > 0:
        parts.append(f"+{hidden} more error(s)")
    degradations = [item for item in (entry.get("degradations") or []) if isinstance(item, dict)]
    for degradation in degradations:
        ref = str(degradation.get("ref") or "")
        what = str(degradation.get("action") or degradation.get("step") or "degraded action")
        detail = str(degradation.get("reason") or "")
        parts.append(" ".join(part for part in (ref, what, detail) if part))
    hidden = _counter(entry.get("degraded_count")) - len(degradations)
    if hidden > 0:
        parts.append(f"+{hidden} more degraded action(s)")
    return "; ".join(parts)


def describe_incident(incident: dict) -> str:
    """One-line diagnostic for an incident: when it started, how long it ran, what caused it.

    The cause is the tick that opened it: later ticks of one outage repeat it.
    """
    if not incident:
        return ""
    opened = incident.get("opened")
    parts = [
        f"since {incident.get('opened_at') or '?'}",
        f"{_counter(incident.get('unhealthy_ticks'))} unhealthy tick(s)",
    ]
    cause = describe(opened) if isinstance(opened, dict) else ""
    if cause:
        parts.append(cause)
    return "; ".join(parts)
