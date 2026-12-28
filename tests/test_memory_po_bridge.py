"""Lifecycle of the ordinary-session PO Memory identity."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from ummanu.memory import access
from ummanu.memory.po_bridge import BridgeBinding, BridgeError, _call, bind_operator
from ummanu.runtime.head_runtime_backends import is_legacy_record
from ummanu.runtime.head_runtimes import LOCAL_PTY_RUNTIME


class MemoryPoBridgeTests(unittest.TestCase):
    def test_bridge_owns_an_installation_wide_grant_and_cleans_it_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            binding = bind_operator(data_dir)
            self.addCleanup(binding.close)

            identity = access.resolve_token(binding.grant.token, data_dir=data_dir)
            self.assertIsInstance(identity, access.MemoryReadIdentity)
            assert isinstance(identity, access.MemoryReadIdentity)
            self.assertEqual(identity.role, "po")
            self.assertIsNone(identity.scopes)
            self.assertTrue(binding.grant_path.is_file())
            self.assertTrue(binding.pid_path.is_file())
            # Named, not defaulted: a hand-built spec would carry the legacy Orca record rule.
            self.assertEqual(binding.run.spec.runtime, LOCAL_PTY_RUNTIME)
            self.assertFalse(is_legacy_record(binding.run))

            binding.close()
            self.assertFalse(binding.grant_path.exists())
            self.assertFalse(binding.pid_path.exists())
            denial = access.resolve_token(binding.grant.token, data_dir=data_dir)
            self.assertIsInstance(denial, access.MemoryAccessDenial)
            assert isinstance(denial, access.MemoryAccessDenial)
            self.assertEqual(denial.code, "runtime_identity_unknown")


class MemoryPoBridgeRenewalTests(unittest.IsolatedAsyncioTestCase):
    async def call(self, binding: BridgeBinding) -> str:
        """The bridge's error against a closed port, reached after it has looked after its grant."""
        with self.assertRaises(BridgeError) as raised:
            await _call(binding, "http://127.0.0.1:1/mcp", "memory_list", {})
        return str(raised.exception)

    async def test_a_call_after_the_grant_ended_renews_it_and_a_failed_renewal_is_named(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            binding = bind_operator(data_dir)
            self.addCleanup(binding.close)
            later = time.time() + 13 * 60 * 60
            with mock.patch.object(access.time, "time", return_value=later):
                before = access.resolve_token(binding.grant.token, data_dir=data_dir)
                self.assertEqual(before, access.MemoryAccessDenial("runtime_identity_stale"))
                self.assertNotIn("could not be renewed", await self.call(binding))
                after = access.resolve_token(binding.grant.token, data_dir=data_dir)
                self.assertIsInstance(after, access.MemoryReadIdentity)

            access.revoke_grant(binding.grant.grant_id, data_dir=data_dir)
            self.assertIn("could not be renewed", await self.call(binding))
            self.assertFalse(binding.grant_path.exists())


class MemoryPoBridgeProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_server_advertises_only_memory_read_tools_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bindings = Path(tmp) / "access-grants"
            env = {
                **os.environ,
                access.MEMORY_ACCESS_BINDINGS_ENV: str(bindings),
            }
            parameters = StdioServerParameters(
                command=sys.executable,
                # Port 1 refuses connections, so a tool call exercises the bridge's own error.
                args=["-m", "ummanu.memory.po_bridge", "--url", "http://127.0.0.1:1/mcp"],
                env=env,
            )
            async with stdio_client(parameters) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                self.assertEqual(
                    {tool.name for tool in tools.tools},
                    {"memory_get", "memory_list", "memory_search"},
                )
                failed = await session.call_tool("memory_list", {})
                self.assertTrue(failed.is_error)
                self.assertIn("Memory MCP request failed", failed.content[0].text)
                self.assertEqual(len(list(bindings.glob("*.json"))), 1)
                self.assertEqual(len(list((bindings / "po-bridges").glob("*.pid"))), 1)

            self.assertEqual(list(bindings.glob("*.json")), [])
            self.assertEqual(list((bindings / "po-bridges").glob("*.pid")), [])


if __name__ == "__main__":
    unittest.main()
