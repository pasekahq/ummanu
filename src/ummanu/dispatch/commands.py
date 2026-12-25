"""CLI handlers for the production dispatcher.

The soft pause, the resume and the pause reads are clients of :mod:`ummanu.webproto.pause_ops` and
:mod:`ummanu.webproto.pause_reads`. `pause freeze` is deliberately not routed through that layer: it
stops live heads and must never be reachable as a variant of the soft path.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from ummanu.cli_output import print_error, usage_handler
from ummanu.dispatch.bootstrap import runtime_from_args
from ummanu.dispatch.head_status import head_status
from ummanu.dispatch.pause import PAUSE_MODES, normalize_pause_mode
from ummanu.dispatch.types import DispatcherError, HostError
from ummanu.kernel.errors import TaskError
from ummanu.runtime.cli_composition import add_command_parser
from ummanu.runtime.codex_home import bound_data_dir
from ummanu.runtime.paths import add_instance_argument
from ummanu.webproto.commands import _RUN_EXIT_BY_CODE, EXIT_BACKEND
from ummanu.webproto.errors import ReadError
from ummanu.webproto.pause_ops import PauseOperationLayer
from ummanu.webproto.pause_reads import DRAIN, PauseReadLayer


def add_dispatcher_subcommands(subparsers) -> None:
    dispatcher = add_command_parser(subparsers, "dispatcher")
    commands = dispatcher.add_subparsers(dest="dispatcher_command")

    for name, handler in (
        ("production-tick", run_dispatcher_production_tick),
        ("production-observe", run_dispatcher_production_observe),
        ("resource-health", run_dispatcher_resource_health),
        ("resource-reprobe", run_dispatcher_resource_reprobe),
        ("production-run", run_dispatcher_production_run),
    ):
        command = commands.add_parser(name)
        add_common(command)
        command.set_defaults(handler=handler)
        if name == "production-tick":
            command.add_argument(
                "--probe",
                action="store_true",
                help="run the tick with every write aborted, as a health gate",
            )
        if name == "production-run":
            command.add_argument("--interval-seconds", type=float, default=60.0)
            command.add_argument("--max-interval-seconds", type=float, default=300.0)
            command.add_argument("--max-ticks", type=int)
        if name == "resource-reprobe":
            command.add_argument(
                "--resource",
                required=True,
                help="probe this resource now; its answer replaces any held verdict",
            )

    dispatcher.set_defaults(handler=usage_handler("dispatcher subcommand required"))


def add_pause_commands(subparsers) -> None:
    """The one door to the pipeline-wide pause, top level because it is an operator action.

    The legacy `pipeline pause` entry refuses and points here, so no second implementation exists.
    """
    pause = add_command_parser(subparsers, "pause")
    add_common(pause)
    pause.add_argument("mode", choices=(*PAUSE_MODES, "soft", "hard"))
    reason = pause.add_mutually_exclusive_group()
    reason.add_argument("--reason", help="why the pipeline is paused; required")
    reason.add_argument("--reason-file")
    pause.add_argument(
        "--exclude-workspace",
        action="append",
        default=[],
        help="freeze: leave the head in this workspace running (initiator exception)",
    )
    pause.set_defaults(handler=run_pause)

    resume = add_command_parser(subparsers, "resume")
    add_common(resume)
    resume.set_defaults(handler=run_resume)

    status = add_command_parser(subparsers, "pause-status")
    add_common(status)
    status.set_defaults(handler=run_pause_status)

    scope = add_command_parser(subparsers, "pause-scope")
    add_common(scope)
    scope.set_defaults(handler=run_pause_scope)


def add_head_status_command(subparsers) -> None:
    """The operator's read-only answer to "is there a head in this workspace?".

    Lives with the dispatcher's commands because the records naming those heads are its own state.
    """
    command = add_command_parser(subparsers, "head-status")
    add_common(command)
    command.add_argument(
        "--workspace",
        required=True,
        help="the live workspace to look at; every head the dispatcher holds there is reported",
    )
    command.set_defaults(handler=run_head_status)


def add_common(parser: argparse.ArgumentParser) -> None:
    add_instance_argument(parser)
    # Same environment default as `ummanu task` and the production-telemetry reader: an installation
    # that moves its data plane must move the dispatcher's writes and their readers together.
    parser.add_argument("--data-dir", default=os.environ.get("UMMANU_DATA_DIR"))
    parser.add_argument("--owner", default=os.environ.get("UMMANU_DISPATCHER_OWNER", "ummanu-dispatcher"))
    parser.add_argument("--actor", default=os.environ.get("BOARD_ACTOR", "operator"))
    parser.add_argument(
        "--host-mode",
        choices=("real", "noop"),
        default=os.environ.get("UMMANU_DISPATCHER_HOST_MODE", "real"),
    )


def run_dispatcher_production_tick(args: argparse.Namespace) -> int:
    if getattr(args, "probe", False):
        return _run_production(args, lambda runtime: runtime.production_probe())
    return _run_production(args, lambda runtime: runtime.production_tick(), completed=_TICK_COMPLETED)


def run_dispatcher_production_observe(args: argparse.Namespace) -> int:
    return _run_production(args, lambda runtime: runtime.production_observe())


def run_dispatcher_resource_health(args: argparse.Namespace) -> int:
    return _run_production(
        args,
        lambda runtime: {
            "status": "ok",
            "step": "resource-health",
            "resources": runtime.head_health.snapshot(),
        },
    )


def run_dispatcher_resource_reprobe(args: argparse.Namespace) -> int:
    return _run_production(
        args,
        lambda runtime: {
            "status": "ok",
            "step": "resource-reprobe",
            "verdict": runtime.head_health.reprobe(args.resource).to_json(),
        },
    )


def run_dispatcher_production_run(args: argparse.Namespace) -> int:
    return _run_production(
        args,
        lambda runtime: runtime.production_run(
            interval_seconds=args.interval_seconds,
            max_interval_seconds=args.max_interval_seconds,
            max_ticks=args.max_ticks,
        ),
    )


def run_pause(args: argparse.Namespace) -> int:
    """The soft pause through the named operation, the freeze through the runtime.

    `pause_drain` takes no mode, so no argument or default can turn a soft pause into a freeze.
    """
    try:
        reason = (args.reason or "").strip() or _read_reason_file(args.reason_file).strip()
    except DispatcherError as exc:
        print_error({"code": exc.code, "message": exc.message})
        return exc.exit_code
    if not reason:
        print_error({"code": "usage", "message": "pause requires --reason or --reason-file"})
        return 2
    if normalize_pause_mode(args.mode) == DRAIN:
        return _answer(lambda: _pause_operations(args).pause_drain(actor=args.actor, reason=reason))
    return _run_production(
        args,
        lambda runtime: runtime.pause_pipeline(
            mode=args.mode,
            actor=args.actor,
            reason=reason,
            exclude_workspaces=list(args.exclude_workspace or []),
        ),
    )


def run_resume(args: argparse.Namespace) -> int:
    return _answer(lambda: _pause_operations(args).pause_resume(actor=args.actor))


def run_pause_status(args: argparse.Namespace) -> int:
    return _answer(lambda: _pause_reads(args).pause_state())


def run_pause_scope(args: argparse.Namespace) -> int:
    return _answer(lambda: _pause_reads(args).pause_scope())


def _pause_operations(args: argparse.Namespace) -> PauseOperationLayer:
    return PauseOperationLayer(
        args.instance,
        data_dir=args.data_dir,
        host_mode=args.host_mode,
        owner=args.owner,
    )


def _pause_reads(args: argparse.Namespace) -> PauseReadLayer:
    return PauseReadLayer(args.instance, data_dir=args.data_dir)


def _answer(call) -> int:
    """One protocol document on stdout, or one typed refusal on stderr with `web-run`'s exit status."""
    try:
        document = call()
    except ReadError as exc:
        print_error(exc.to_json(), stderr=True)
        return _RUN_EXIT_BY_CODE.get(exc.code, EXIT_BACKEND)
    print(json.dumps(document, sort_keys=True, separators=(",", ":")))
    return 0


def run_head_status(args: argparse.Namespace) -> int:
    return _run_production(args, lambda runtime: head_status(runtime, workspace=args.workspace))


#: A degraded tick ran to its end and reports itself in its JSON and tick telemetry, so the oneshot
#: unit records success; any other status is a tick that did not finish its work.
_TICK_COMPLETED = frozenset({"ok", "skipped", "degraded"})
_OPERATION_COMPLETED = frozenset({"ok", "skipped"})


def _run_production(
    args: argparse.Namespace, operation, *, completed: frozenset[str] = _OPERATION_COMPLETED
) -> int:
    try:
        runtime = runtime_from_args(args.instance, args.data_dir, host_mode=args.host_mode, owner=args.owner)
        # Every Codex head this operation launches resolves its CODEX_HOME against this data dir.
        with bound_data_dir(runtime.data_dir):
            result = operation(runtime)
    except (DispatcherError, TaskError) as exc:
        print_error({"code": exc.code, "message": exc.message}, compact=True, sort_keys=True)
        return exc.exit_code
    except HostError as exc:
        print_error({"code": "host_error", "message": str(exc)}, compact=True, sort_keys=True)
        return 1
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0 if result.get("status") in completed else 3


def _read_reason_file(path: str | None) -> str:
    if path is None:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise DispatcherError("usage", f"cannot read --reason-file: {exc}", 2) from None
