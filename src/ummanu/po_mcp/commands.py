"""`ummanu po-client` manages the tokens of external PO clients; `ummanu po-mcp-serve` serves the clients."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from ummanu.cli_output import print_json
from ummanu.config import DataDirError, instance_data_dir
from ummanu.po_mcp.clients import PoClientError, issue_client, list_clients, revoke_client
from ummanu.runtime.cli_composition import add_command_parser
from ummanu.runtime.paths import add_instance_argument

EXIT_REFUSED = 1
DEFAULT_PORT = 8078
SHOWN_ONCE = "The token is not shown again; store it in the client now."


def add_po_client_subcommands(subparsers) -> None:
    command = add_command_parser(subparsers, "po-client")
    verbs = command.add_subparsers(dest="po_client_command", required=True)

    add = verbs.add_parser("add", help="issue a client's token and print it once")
    add_instance_argument(add)
    add.add_argument("--actor", required=True, help="the name the client's actions are recorded under")
    add.add_argument("--json", action="store_true", help="one JSON document on stdout instead of lines")
    add.set_defaults(handler=_handler(_add))

    listing = verbs.add_parser("list", help="list the live clients, without their tokens")
    add_instance_argument(listing)
    listing.add_argument("--json", action="store_true", help="one JSON document instead of lines")
    listing.set_defaults(handler=_handler(_list))

    revoke = verbs.add_parser("revoke", help="revoke one client's token by its client id")
    add_instance_argument(revoke)
    revoke.add_argument("--client", required=True, help="the client id `list` prints")
    revoke.set_defaults(handler=_handler(_revoke))


def add_po_mcp_serve_subcommands(subparsers) -> None:
    command = add_command_parser(subparsers, "po-mcp-serve")
    add_instance_argument(command)
    command.add_argument(
        "--port",
        type=_port,
        default=DEFAULT_PORT,
        help=f"the 127.0.0.1 port to bind (default: {DEFAULT_PORT})",
    )
    command.set_defaults(handler=_serve)


def _port(text: str) -> int:
    """An argparse type: a TCP port a client can be given, so not 0."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"a port number, not {text!r}") from None
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError(f"a port from 1 to 65535, not {value}")
    return value


def _serve(args: argparse.Namespace) -> int:
    try:
        # Imported here because only this command needs the MCP SDK.
        from ummanu.po_mcp.server import serve
    except ModuleNotFoundError as exc:
        print(f"ummanu po-mcp-serve: {exc}; install the `memory` extra", file=sys.stderr)
        return EXIT_REFUSED
    instance = Path(args.instance)
    try:
        data_dir = instance_data_dir(instance)
    except DataDirError as exc:
        print(f"ummanu po-mcp-serve: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    serve(instance, data_dir, args.port)
    return 0


def _handler(
    operation: Callable[[argparse.Namespace, Path], None],
) -> Callable[[argparse.Namespace], int]:
    def run(args: argparse.Namespace) -> int:
        try:
            operation(args, instance_data_dir(Path(args.instance)))
        except (DataDirError, PoClientError, OSError) as exc:
            print(f"ummanu po-client {args.po_client_command}: {exc}", file=sys.stderr)
            return EXIT_REFUSED
        return 0

    return run


def _add(args: argparse.Namespace, data_dir: Path) -> None:
    issued = issue_client(data_dir, args.actor)
    if args.json:
        print_json({**asdict(issued.client), "token": issued.token})
        print(SHOWN_ONCE, file=sys.stderr)
        return
    print(f"client: {issued.client.client_id}")
    print(f"actor: {issued.client.actor}")
    print(f"token: {issued.token}")
    print(SHOWN_ONCE)


def _list(args: argparse.Namespace, data_dir: Path) -> None:
    clients = list_clients(data_dir)
    if args.json:
        print_json({"clients": [asdict(client) for client in clients]})
        return
    for client in clients:
        print(f"{client.client_id} {client.actor} {client.created_at}")


def _revoke(args: argparse.Namespace, data_dir: Path) -> None:
    revoke_client(data_dir, args.client)
    print(f"revoked: {args.client}")
