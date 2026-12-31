"""Shared upgrade context, results, errors and installation path facts."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ummanu.dispatch.entrypoint_guard import EntrypointMoved
from ummanu.host import (
    foreign_units,
)
from ummanu.host_apply import (
    UnitInstaller,
)
from ummanu.infra.process_receipts import ReceiptError as ReceiptError
from ummanu.projects.availability import ProjectAvailability
from ummanu.runtime.paths import component_enabled

MEMORY_COMPONENT = "memory"

WEB_COMPONENT = "web"

WEB_FRONT_COMPONENT = "web-front"

PO_COMPONENT = "po"

# How long an idle PO service is given to exit and come back under `Restart=always`.
PO_RESTART_WAIT_SECONDS = 30.0

PO_RESTART_POLL_SECONDS = 0.5

# As `git diff --name-only` spells it. A prefix that matches no tracked directory would silently restart
# nothing, so tests/test_web_process_coherence.py checks that it exists. Every package under `src/` is
# code a long-lived process imports, and this module must not name the ones it may not depend on.
PRODUCT_SOURCE_PATHS = ("src/",)

DEPENDENCY_PATHS = ("pyproject.toml", "uv.lock", "requirements.txt")

# Long-lived processes read the bundled schemas from the checkout through `importlib.resources` after
# they loaded their validators at start, so a schema change is a restart reason of its own.
SCHEMA_PATHS = ("src/ummanu/schemas/",)

# Shipped unit files. Under `--dry-run` the checkout has not moved, so `step_host` cannot see a revision
# that edits one.
PACKAGED_UNIT_ROOT = "packaging/systemd/"

# Changes here require restarting a long-lived service even if its unit file is unchanged.
MEMORY_CODE_PATHS = (*PRODUCT_SOURCE_PATHS, *DEPENDENCY_PATHS)

# How long a restarted web transport is given to answer one bounded loopback read.
WEB_PROBE_TIMEOUT_SECONDS = 20.0

# How long the restarted PO MCP server is given to refuse a request that carries no token.
PO_MCP_PROBE_TIMEOUT_SECONDS = 20.0


@dataclass
class StepResult:
    name: str
    status: str
    detail: str = ""

    @property
    def failed(self) -> bool:
        return self.status == "failed"


class _SourceCutOwner(Protocol):
    """Context seam that keeps shared types from depending on acquisition."""

    def check(self, selected: Path) -> None: ...

    def digest(self, selected: Path, paths: tuple[str, ...], *, revision: str | None = None) -> str: ...


@dataclass
class UpgradeContext:
    """Everything the steps share, resolved once before the first of them runs."""

    instance_path: Path
    product_root: Path
    base_branch: str
    dry_run: bool
    units: UnitInstaller
    host_fixture: Path | None = None
    pull: bool = True
    report: Any = None
    changed_paths: tuple[str, ...] = ()
    code_changed: bool = False
    schemas_changed: bool = False
    unit_changed: bool = False
    web_unit_changed: bool = False
    # The front's Caddyfile was rewritten; the web pair restarts for it as for a unit.
    web_front_config_changed: bool = False
    # Reconcile updated `ummanu-po.service` or made a reload an earlier run owed; a unit it created was
    # just started and does not count.
    po_unit_changed: bool = False
    # `load_registry` caches per process, so a regenerated head snapshot is invisible to the running
    # transport until it is replaced.
    head_registry_changed: bool = False
    # Product-pack changes require incremental memory reconciliation.
    memory_pack_changed: bool = False
    memory_pack: Any = None
    # Digest of the pack `step_memory_pack` materialized; the memory receipt binds it.
    memory_pack_digest: str | None = None
    # Home-relative artifacts resolve from the installation owner, not the invoker.
    runtime_user: str | None = None
    runtime_home: Path | None = None
    project_availability: ProjectAvailability = field(default_factory=ProjectAvailability)
    pull_result: StepResult | None = None
    handoff_before: str | None = None
    handoff_after: str | None = None
    pulled_before: str | None = None
    pulled_after: str | None = None
    # Invocation-owned; replace() shares it, and run_steps closes it on exit.
    source_cut: _SourceCutOwner | None = field(default=None, repr=False, compare=False)


@dataclass
class UpgradeResult:
    steps: list[StepResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(step.failed for step in self.steps)

    @property
    def changed(self) -> bool:
        return any(step.status == "changed" for step in self.steps)

    def render(self) -> str:
        lines = ["ummanu upgrade"]
        for step in self.steps:
            suffix = f": {step.detail}" if step.detail else ""
            lines.append(f"  {step.status:9} {step.name}{suffix}")
        lines.append("status: " + ("ok" if self.ok else "failed"))
        return "\n".join(lines)


class GitError(RuntimeError):
    """A git command failed; the message carries git's reason."""


class EntrypointRefused(GitError):
    """The upstream target does not keep the running entrypoint; the checkout was left as found.

    `refusal` is the `entrypoint_guard.EntrypointMoved` the release path raises for the same target.
    """

    def __init__(self, root: Path, refusal: EntrypointMoved) -> None:
        self.refusal = refusal
        super().__init__(f"{refusal.reason}: {root} stays at its commit: {refusal}")


# Receipts let the next run compare the installed state with the checkout instead of trusting its own
# pull delta. Each describes this host's venv or process generation, so no backup carries them and the
# next upgrade recreates them.
UPGRADE_RECEIPT_ROOT = Path("upgrade")
MEMORY_PROCESS_RECEIPT_RELATIVE = UPGRADE_RECEIPT_ROOT / "memory-process-receipt.json"
WEB_PROCESS_RECEIPT_RELATIVE = Path("web") / "process-receipt.json"


def _upgrade_receipt_path(context: UpgradeContext, relative: Path) -> Path:
    data_dir = _data_dir(context)
    if not isinstance(data_dir, Path):
        raise ReceiptError("instance has no resolved data directory")
    return data_dir / relative


def _data_dir(context: UpgradeContext) -> Path | None:
    return getattr(context.report, "data_dir", None)


def _component_unit_prefix(report: Any, component: str) -> str:
    """The installation's unit-name prefix for one component's units.

    Not closed with a `.`, so that `web` covers `ummanu-web.service` and `ummanu-web-front.service`.
    """
    prefix = report.host.get("unit_prefix", "") if isinstance(report.host, dict) else ""
    return f"{prefix}{component}" if isinstance(prefix, str) else component


def _memory_unit_prefix(report: Any) -> str:
    return f"{_component_unit_prefix(report, MEMORY_COMPONENT)}."


def _process_unit_enabled(context: UpgradeContext, component: str, unit: str) -> bool:
    """Whether the unit belongs to an enabled component and is not declared foreign."""
    return component_enabled(context.report.host, component) and unit not in foreign_units(
        context.report.host
    )


class WebProcessReceiptError(ReceiptError):
    """The receipt binding a web process generation to its inputs cannot be built, located or written."""


def _po_unit(report: Any) -> str:
    return f"{_component_unit_prefix(report, PO_COMPONENT)}.service"
