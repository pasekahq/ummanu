"""Background-agents CLI — dispatch to a registered agent's deterministic helpers.

Usage: python3 -P -m ummanu automations <agent> <cmd> [args]

Each triggered-agent (cron/event-driven headless run) shares this runtime: watermark,
lock, precheck, redaction. The per-agent judgment lives in that agent's Orca skill; the
`<cmd>` helpers here are the deterministic parts the agent drives via Bash.

Agents are modules under `ummanu.automations.agents.<name>` exposing `cli.main(argv)`.
`ummanu automations` enters through `ummanu.automations.composition`, which injects the
board ports steward and retro need from `ummanu` and hands everything else to `main` here.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from importlib import import_module

AGENTS = ("curator", "retro", "steward")
# The pipeline is a scheduled production-dispatcher component, not a dispatchable agent; only health
# lists it.
HEALTH_COMPONENTS = ("curator", "retro", "pipeline", "steward")


@dataclass(frozen=True)
class DispatchArguments:
    """The dispatch flags both this runner and the composition root read.

    The variant is the first argument that is not a flag.
    """

    cleanup_only: bool
    variant: str | None


def parse_dispatch_arguments(argv: list[str]) -> DispatchArguments:
    """Parse the dispatch flags without dispatching."""
    return DispatchArguments(
        cleanup_only="--cleanup-only" in argv,
        variant=next((arg for arg in argv if not arg.startswith("--")), None),
    )


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        print("agents:", ", ".join(AGENTS))
        return 0
    if argv[0] == "health":  # cross-agent, not a per-agent cmd
        from .runtime import health

        return health.check(HEALTH_COMPONENTS)
    agent, rest = argv[0], argv[1:]
    if agent not in AGENTS:
        print(f"ummanu automations: unknown agent {agent!r} (known: {', '.join(AGENTS)})", file=sys.stderr)
        return 2
    if rest and rest[0] == "dispatch":
        # Every agent here is an LLM head raised by the generic driver. Task dispatch is separate
        # (`ummanu/dispatch/production.py`), on its own timer.
        parsed = parse_dispatch_arguments(rest[1:])
        from .runtime import dispatch

        # A variant (the steward's "deep-sweep") selects a second schedule and skill of the same agent,
        # from automation.toml's [variants.<name>] table.
        return dispatch.run(agent, parsed.variant, cleanup_only=parsed.cleanup_only)
    cli = import_module(f"ummanu.automations.agents.{agent}.cli")
    return cli.main(rest)


if __name__ == "__main__":
    from ummanu.automations.composition import main as composed_main

    raise SystemExit(composed_main())
