"""`ummanu owner-inbox test`: one test event through the configured transport, the way a tick sends one."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

from ummanu.config import validate_instance
from ummanu.dispatch.owner_inbox import PUBLISHED, deliver, message_bytes, owner_inbox_config, probe_message
from ummanu.runtime.cli_composition import add_command_parser
from ummanu.runtime.paths import add_instance_argument

EXIT_NOT_PUBLISHED = 1
EXIT_CONFIG = 2


def add_owner_inbox_subcommands(subparsers: Any) -> None:
    command = add_command_parser(subparsers, "owner-inbox")
    verbs = command.add_subparsers(dest="owner_inbox_command", required=True)
    probe = verbs.add_parser(
        "test",
        help="send one task_result test event through owner_inbox.transport and print the relay's answer",
    )
    add_instance_argument(probe, help="path to an instance dir or instance.yaml")
    probe.set_defaults(handler=run_owner_inbox_test)


def run_owner_inbox_test(args: argparse.Namespace) -> int:
    """0 when the relay published the event, 1 for any other answer, 2 for an instance that cannot send."""
    report = validate_instance(Path(args.instance))
    if not report.ok:
        print("ummanu owner-inbox: invalid instance config", file=sys.stderr)
        for error in report.errors:
            print(f"  {error}", file=sys.stderr)
        return EXIT_CONFIG
    config = owner_inbox_config(report.instance)
    if config is None:
        print("ummanu owner-inbox: owner_inbox is not configured in instance.yaml", file=sys.stderr)
        return EXIT_CONFIG
    delivery = deliver(config.transport, message_bytes(probe_message(time.time())))
    if delivery.line:
        print(delivery.line)
    if delivery.outcome == PUBLISHED:
        return 0
    print(f"ummanu owner-inbox: {delivery.outcome}: {delivery.message}", file=sys.stderr)
    return EXIT_NOT_PUBLISHED


__all__ = ["add_owner_inbox_subcommands", "run_owner_inbox_test"]
