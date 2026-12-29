"""Health of every scheduled agent: is its timer active, and how fresh is its last answered tick.

Prints one line per agent and exits nonzero if any is red. A precheck that found nothing still proves
the runtime works. Results in `_UNANSWERED_RESULTS` do not: a dead board logs one every tick and would
otherwise look alive forever. A role whose ticks answer while no head works is red too (`no_work`). The last `advance` is informational, since a quiet upstream leaves it
old.

Curator, steward and retro are read from the `runs.jsonl` their `AgentState` writes, the pipeline from
the production dispatcher's tick telemetry (`production_telemetry`), where an unhealthy last tick is red
whatever healthy tick preceded it.
"""

from __future__ import annotations

import datetime
import os
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

from ummanu.runtime.paths import component_enabled, configured_product_root, env_value
from ummanu.runtime.state import AgentState

from . import production_telemetry
from .run_findings import no_work, read_runs, trailing_busy_skips

_ENV_MAX_AGE_NAME = (
    "UMMANU_HEALTH_MAX_AGE_S" if os.environ.get("UMMANU_HEALTH_MAX_AGE_S") else "TA_HEALTH_MAX_AGE_S"
)
_ENV_MAX_AGE = env_value("UMMANU_HEALTH_MAX_AGE_S", nonempty=True)  # overrides every agent's budget
# Most agents map to <prefix><agent>.timer; the pipeline's clock is the production dispatcher's timer,
# named after the component.
_UNIT_PREFIX = os.environ.get("UMMANU_UNIT_PREFIX", "ummanu-")
_UNIT_COMPONENT = {"pipeline": "dispatcher-production"}
_ROLE_COMPONENT = {"pipeline": "dispatcher-production"}
# Freshness budget per systemd cadence: timer period plus slack.
_CADENCE_MAX_AGE_S = {"hourly": 3 * 3600, "daily": 26 * 3600}


@dataclass(frozen=True)
class RoleExpectation:
    """What this installation declares for a scheduled role, before systemd or telemetry is read."""

    component: str
    enabled: bool
    unit_prefix: str
    max_age_s: int


def _max_age_s(agent: str, product_root: Path | None = None) -> int:
    """Freshness budget from the configured product's automation spec, 3 hours when it is unreadable.

    `_role_expectations` is the fail-closed reading of the same spec.
    """
    if _ENV_MAX_AGE:
        return int(_ENV_MAX_AGE)
    try:
        spec = tomllib.loads(
            (
                (product_root or configured_product_root())
                / "src"
                / "ummanu"
                / "automations"
                / "agents"
                / agent
                / "automation.toml"
            ).read_text(encoding="utf-8")
        )
    except (OSError, tomllib.TOMLDecodeError):
        return 3 * 3600
    return _max_age_from_spec(spec)


def _max_age_from_spec(spec: dict) -> int:
    # An explicit [health] max_age_s wins; a raw OnCalendar expression has no named cadence below.
    health = spec.get("health", {})
    systemd = spec.get("systemd", {})
    if not isinstance(health, dict) or not isinstance(systemd, dict):
        raise ValueError("health or systemd table is not an object")  # noqa: TRY004 - public validation contract
    explicit = health.get("max_age_s")
    if explicit is not None:
        if isinstance(explicit, bool):
            raise ValueError("health.max_age_s is not an integer")
        try:
            max_age_s = int(explicit)
        except (TypeError, ValueError):
            raise ValueError("health.max_age_s is not an integer") from None
        if max_age_s <= 0:
            raise ValueError("health.max_age_s is not positive")
        return max_age_s
    cadence = systemd.get("calendar", "hourly")
    if not isinstance(cadence, str):
        raise ValueError("systemd.calendar is not a string")  # noqa: TRY004 - public validation contract
    return _CADENCE_MAX_AGE_S.get(cadence, 3 * 3600)


def _role_expectations(agents: tuple[str, ...]) -> tuple[dict[str, RoleExpectation] | None, str | None]:
    """Read scheduled-role intent from the instance this process is bound to, or None and the error.

    `host.components` decides whether a component is wanted: an omitted one is enabled, a disabled one
    makes its timer and telemetry irrelevant. An unreadable instance or spec is an error, never the
    importing checkout's defaults.
    """
    host, error = production_telemetry.instance_host_configuration()
    if error:
        return None, error
    assert host is not None
    configured_prefix = host.get("unit_prefix")
    unit_prefix = configured_prefix if isinstance(configured_prefix, str) else _UNIT_PREFIX
    product_root = configured_product_root()
    expectations: dict[str, RoleExpectation] = {}
    for agent in agents:
        component = _ROLE_COMPONENT.get(agent, agent)
        enabled = component_enabled(host, component)
        if not enabled:
            expectations[agent] = RoleExpectation(component, False, unit_prefix, 0)
            continue
        spec_path = product_root / "src" / "ummanu" / "automations" / "agents" / agent / "automation.toml"
        try:
            spec = tomllib.loads(spec_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            return None, f"cannot read scheduled-role spec {spec_path}: {exc}"
        if not isinstance(spec, dict):
            return None, f"invalid scheduled-role spec {spec_path}"
        if _ENV_MAX_AGE:
            try:
                max_age_s = int(_ENV_MAX_AGE)
            except ValueError:
                return None, f"{_ENV_MAX_AGE_NAME} is not an integer"
            if max_age_s <= 0:
                return None, f"{_ENV_MAX_AGE_NAME} is not positive"
        else:
            try:
                max_age_s = _max_age_from_spec(spec)
            except ValueError as exc:
                return None, f"invalid scheduled-role spec {spec_path}: {exc}"
        expectations[agent] = RoleExpectation(component, True, unit_prefix, max_age_s)
    return expectations, None


_SYSTEMCTL_TIMEOUT_SECONDS = 10


def timer_unit(agent: str, unit_prefix: str | None = None) -> str:
    return (
        f"{unit_prefix if unit_prefix is not None else _UNIT_PREFIX}{_UNIT_COMPONENT.get(agent, agent)}.timer"
    )


def _timer_active(agent: str, unit_prefix: str | None = None) -> bool:
    """Whether systemd reports the timer active; no answer in time counts as inactive."""
    try:
        p = subprocess.run(
            ["systemctl", "is-active", timer_unit(agent, unit_prefix)],
            capture_output=True,
            text=True,
            check=False,
            timeout=_SYSTEMCTL_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return False
    return p.stdout.strip() == "active"


def _runs(agent: str) -> list[dict]:
    return read_runs(AgentState(agent).dir / "runs.jsonl")


def _age_s(ts: str) -> float:
    then = datetime.datetime.fromisoformat(ts)
    if then.tzinfo is None:
        then = then.replace(tzinfo=datetime.UTC)
    return (datetime.datetime.now(datetime.UTC) - then).total_seconds()


def _stale(ts: str, agent: str, max_age_s: int | None = None) -> str | None:
    """Problem text when `ts` is older than the agent's freshness budget or unparseable, else None."""
    try:
        age = _age_s(ts)
    except ValueError:
        return f"last healthy tick has an unreadable timestamp ({ts!r})"
    max_age = max_age_s if max_age_s is not None else _max_age_s(agent)
    if age > max_age:
        return f"last healthy tick {int(age / 60)}min ago (> {max_age // 60}min)"
    return None


#: How many head dispatches in a row may be busy skips before health names the agent.
BUSY_SKIP_STREAK = 3

#: Results of a tick that got no answer: the agent broke, the board refused every attempt of the gate, or
#: the precheck refused the pending record. None proves the agent alive, so none sets the freshness clock.
_UNANSWERED_RESULTS = {"error", "board-unreachable", "pending-refused"}


def _runs_status(agent: str, max_age_s: int | None = None) -> tuple[list[str], str]:
    """(problems, informational detail) from the agent's own runs.jsonl."""
    runs = _runs(agent)
    if not runs:
        return ["no runs.jsonl yet"], ""
    problems = []
    healthy = [r for r in runs if r.get("result") not in _UNANSWERED_RESULTS]
    if not healthy:
        problems.append("no answered tick yet — board/env never came up")
        last_tick = runs[-1]
    else:
        last_tick = healthy[-1]
        stale = _stale(str(last_tick.get("ts") or ""), agent, max_age_s)
        if stale:
            problems.append(stale)
    skips = trailing_busy_skips(runs)
    if skips >= BUSY_SKIP_STREAK:
        problems.append(f"last {skips} head dispatches were busy skips: a standing head holds the role")
    problems += [str(finding["message"]) for finding in no_work(agent, runs)]
    last_advance = next((r for r in reversed(runs) if r.get("event") == "advance"), None)
    tick = last_tick.get("ts", "-")
    adv = last_advance["ts"] if last_advance else "-"
    return problems, f"last tick {tick}, last advance {adv}"


def _pipeline_status(max_age_s: int | None = None) -> tuple[list[str], str]:
    """(problems, informational detail) from the production dispatcher's durable tick telemetry.

    The dispatcher keeps ticking through a broken board or host, so the last tick's own outcome decides.
    Freshness catches a timer or tick that stopped producing records at all.
    """
    telemetry = production_telemetry.read()
    if not telemetry.available:
        return [f"{telemetry.unavailable} ({telemetry.path})"], ""
    problems = []
    last = telemetry.last
    if not last:
        problems.append("no production tick recorded yet")
    elif not last.get("healthy"):
        problems.append(f"last tick unhealthy: {production_telemetry.describe(last)}")
    if not telemetry.last_healthy_at:
        problems.append("no healthy production tick recorded yet")
    else:
        stale = _stale(telemetry.last_healthy_at, "pipeline", max_age_s)
        if stale:
            problems.append(stale)
    detail = f"last tick {last.get('at', '-')}, last healthy {telemetry.last_healthy_at or '-'}"
    return problems, detail


def check(agents: tuple[str, ...]) -> int:
    expectations, error = _role_expectations(agents)
    if error:
        for agent in agents:
            print(f"ERROR {agent}: effective installation configuration unavailable: {error}")
        return 1
    assert expectations is not None
    rc = 0
    for agent in agents:
        expectation = expectations[agent]
        if not expectation.enabled:
            print(f"DISABLED {agent}: {expectation.component} disabled by installation configuration")
            continue
        problems = []
        if not _timer_active(agent, expectation.unit_prefix):
            problems.append(f"{timer_unit(agent, expectation.unit_prefix)} not active")
        source_problems, detail = (
            _pipeline_status(expectation.max_age_s)
            if agent == "pipeline"
            else _runs_status(agent, expectation.max_age_s)
        )
        problems += source_problems
        status = "RED " if problems else "OK  "
        print(f"{status}{agent}: {'; '.join(problems) if problems else detail}")
        if problems:
            rc = 1
    return rc
