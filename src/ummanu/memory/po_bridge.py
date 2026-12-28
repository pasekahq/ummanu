"""Per-client stdio bridge from an ordinary operator session to Memory HTTP MCP.

Claude and Codex start this process from their user-level MCP configuration. The bridge, not the
provider process, owns the interactive PO ``HeadRun``: its PID is the liveness boundary, and its bearer
never appears in client configuration or the model context. Pipeline roles never start it; their
launchers issue card- and sprint-bound grants directly.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import TextContent

from ummanu.memory import access
from ummanu.runtime.head import HeadRun, HeadSpec, TaskRef, new_run_id
from ummanu.runtime.head.identity import publish_heartbeat
from ummanu.runtime.head_runtimes import LOCAL_PTY_RUNTIME

DEFAULT_MEMORY_URL = "http://127.0.0.1:8077/mcp"
MEMORY_URL_ENV = "UMMANU_MEMORY_URL"
# A search may wait for the service's embedder, so reads outlast the other phases.
HTTP_TIMEOUT = httpx2.Timeout(30, read=300)


class BridgeError(ToolError):
    """The operator bridge cannot establish or use its runtime identity.

    A `ToolError`, because the SDK withholds the message of any other exception from the client.
    """


@dataclass(frozen=True)
class BridgeBinding:
    run: HeadRun
    grant: access.MemoryAccessGrant
    grant_path: Path
    pid_path: Path

    def close(self) -> None:
        for path in (self.grant_path, self.pid_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass


def bind_operator(data_dir: str | Path | None = None) -> BridgeBinding:
    """Issue the PO grant whose lifetime is this stdio process."""
    run_id = new_run_id()
    bindings = access.bindings_dir(data_dir)
    pid_path = bindings / "po-bridges" / f"{run_id}.pid"
    run = HeadRun(
        run_id=run_id,
        # Named, because a hand-built spec defaults to the legacy runtime. The bridge's liveness is its
        # own heartbeat, as a local-pty head's is.
        spec=HeadSpec(profile_id="memory-po-bridge", adapter="mcp-stdio", runtime=LOCAL_PTY_RUNTIME),
        workspace=os.getcwd(),
        task_ref=TaskRef.standing("interactive"),
        role="po",
        pid_file=str(pid_path),
    )
    grant = access.issue_grant(run, access.interactive_po_subject(), data_dir=data_dir)
    binding = BridgeBinding(run, grant, bindings / f"{grant.grant_id}.json", pid_path)
    try:
        publish_heartbeat(
            str(pid_path),
            {"run_id": run_id, "role": "po", "task": "standing:interactive"},
        )
    except Exception:
        binding.close()
        raise
    return binding


async def _call(binding: BridgeBinding, url: str, name: str, arguments: dict[str, Any]) -> Any:
    not_renewed = ""
    try:
        access.renew_grant(binding.grant_path)
    except access.MemoryAccessError as exc:
        # The grant may still have hours left, so the request decides.
        not_renewed = f". Access could not be renewed: {exc}. Restart the session if this persists"
    headers = {"Authorization": f"Bearer {binding.grant.token}"}
    try:
        async with (
            httpx2.AsyncClient(headers=headers, timeout=HTTP_TIMEOUT) as http_client,
            streamable_http_client(url, http_client=http_client) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            result = await session.call_tool(name, arguments)
    # The SDK raises transport failures as an ExceptionGroup whose leaves vary by HTTP backend; none of
    # those details belong on the MCP wire.
    except Exception as exc:  # noqa: BLE001
        raise BridgeError(f"Memory MCP request failed: {type(exc).__name__}{not_renewed}") from None
    if result.is_error:
        raise BridgeError("Memory MCP tool call failed")
    structured = result.structured_content
    if structured is not None:
        return structured.get("result", structured) if isinstance(structured, dict) else structured
    values: list[Any] = []
    for block in result.content:
        if not isinstance(block, TextContent):
            continue
        try:
            values.append(json.loads(block.text))
        except json.JSONDecodeError:
            values.append(block.text)
    if len(values) == 1:
        return values[0]
    return values


@asynccontextmanager
async def _lifespan(_server: MCPServer) -> AsyncIterator[dict[str, Any]]:
    binding = bind_operator()
    try:
        yield {
            "binding": binding,
            "url": os.environ.get(MEMORY_URL_ENV, DEFAULT_MEMORY_URL),
        }
    finally:
        binding.close()


mcp = MCPServer("ummanu-memory-po", lifespan=_lifespan)


def _state(ctx: Context) -> tuple[BridgeBinding, str]:
    state = ctx.request_context.lifespan_context
    if not isinstance(state, dict) or not isinstance(state.get("binding"), BridgeBinding):
        raise BridgeError("operator bridge identity is unavailable")
    return state["binding"], str(state["url"])


@mcp.tool()
async def memory_search(ctx: Context, query: str, k: int = 5, scope: str = "", caller: str = "") -> Any:
    """Search installation memory as the interactive PO; scope can only narrow access."""
    del caller
    binding, url = _state(ctx)
    return await _call(binding, url, "memory_search", {"query": query, "k": k, "scope": scope})


@mcp.tool()
async def memory_get(ctx: Context, id: int) -> Any:
    """Fetch one memory entry through the interactive PO identity."""
    binding, url = _state(ctx)
    return await _call(binding, url, "memory_get", {"id": id})


@mcp.tool()
async def memory_list(ctx: Context, limit: int = 50) -> Any:
    """List recent memory entries through the interactive PO identity."""
    binding, url = _state(ctx)
    return await _call(binding, url, "memory_list", {"limit": limit})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="run the interactive PO Memory MCP bridge")
    parser.add_argument("--data-dir", help="installation data directory")
    parser.add_argument("--url", default=DEFAULT_MEMORY_URL, help="Memory HTTP MCP endpoint")
    args = parser.parse_args(argv)
    if args.data_dir:
        os.environ[access.MEMORY_ACCESS_BINDINGS_ENV] = str(access.bindings_dir(args.data_dir))
    os.environ[MEMORY_URL_ENV] = args.url
    try:
        mcp.run(transport="stdio")
    except (BridgeError, OSError, ValueError, access.MemoryAccessError) as exc:
        print(f"ummanu memory PO bridge: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
