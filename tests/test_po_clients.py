"""Tokens of external PO clients: issue, resolve, revoke, and the `po-client` commands."""

from __future__ import annotations

import contextlib
import io
import json
import stat
import tempfile
import unittest
from pathlib import Path

from ummanu.backup_policy import POLICIES, should_skip_data_entry
from ummanu.board.roles import BOARD_ROLES
from ummanu.cli import main
from ummanu.po_mcp import clients
from ummanu.po_mcp.clients import (
    PoClientError,
    PoClientIdentity,
    PoClientRefusal,
    issue_client,
    list_clients,
    resolve_token,
    revoke_client,
)


class PoClientStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data_dir = Path(temporary.name)
        self.store = self.data_dir / "po-clients"

    def test_each_token_resolves_to_its_own_client_and_actor(self) -> None:
        for actor in ("laptop-po", "phone-po"):
            issued = issue_client(self.data_dir, actor)
            self.assertEqual(
                resolve_token(self.data_dir, issued.token), PoClientIdentity(issued.client.client_id, actor)
            )

    def test_unusable_tokens_get_a_typed_refusal(self) -> None:
        token = issue_client(self.data_dir, "laptop-po").token
        client_id, secret = token.split(".")
        cases = {
            None: clients.TOKEN_MISSING,
            "": clients.TOKEN_MISSING,
            client_id: clients.TOKEN_MALFORMED,
            f"../{token}": clients.TOKEN_MALFORMED,
            f"{token}\n": clients.TOKEN_MALFORMED,
            f"{client_id}.{secret[:-1]}é": clients.TOKEN_MALFORMED,
            f"{'0' * 32}.{secret}": clients.TOKEN_UNKNOWN,
            f"{client_id}.{'x' * len(secret)}": clients.TOKEN_MISMATCH,
        }
        for presented, code in cases.items():
            with self.subTest(presented=presented):
                self.assertEqual(resolve_token(self.data_dir, presented), PoClientRefusal(code))

    def test_revocation_applies_to_the_next_call_and_only_to_that_client(self) -> None:
        revoked = issue_client(self.data_dir, "laptop-po")
        kept = issue_client(self.data_dir, "phone-po")
        self.assertIsInstance(resolve_token(self.data_dir, revoked.token), PoClientIdentity)

        revoke_client(self.data_dir, revoked.client.client_id)

        self.assertEqual(resolve_token(self.data_dir, revoked.token), PoClientRefusal(clients.TOKEN_UNKNOWN))
        self.assertIsInstance(resolve_token(self.data_dir, kept.token), PoClientIdentity)
        self.assertEqual(list_clients(self.data_dir), [kept.client])

    def test_reserved_and_ungrammatical_actors_are_refused_and_store_nothing(self) -> None:
        for actor in ("owner", "ummanu", "po-service", *BOARD_ROLES, "", "Laptop", "laptop po", "../laptop"):
            with self.subTest(actor=actor), self.assertRaises(PoClientError):
                issue_client(self.data_dir, actor)
        self.assertEqual(list_clients(self.data_dir), [])

    def test_an_actor_has_one_live_client_and_is_free_after_revocation(self) -> None:
        first = issue_client(self.data_dir, "laptop-po")
        with self.assertRaisesRegex(PoClientError, first.client.client_id):
            issue_client(self.data_dir, "laptop-po")

        revoke_client(self.data_dir, first.client.client_id)
        second = issue_client(self.data_dir, "laptop-po")

        self.assertEqual(resolve_token(self.data_dir, first.token), PoClientRefusal(clients.TOKEN_UNKNOWN))
        self.assertEqual(
            resolve_token(self.data_dir, second.token), PoClientIdentity(second.client.client_id, "laptop-po")
        )

    def test_the_store_is_private_and_holds_no_token(self) -> None:
        self.store.mkdir(mode=0o755)
        issued = issue_client(self.data_dir, "laptop-po")

        self.assertEqual(stat.S_IMODE(self.store.stat().st_mode), 0o700)
        [record] = self.store.iterdir()
        self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
        self.assertNotIn(issued.token.split(".")[1], record.read_text(encoding="utf-8"))

    def test_no_archive_kind_takes_a_client_record(self) -> None:
        issue_client(self.data_dir, "laptop-po")
        [record] = self.store.iterdir()
        for policy in POLICIES.values():
            with self.subTest(kind=policy.kind):
                self.assertTrue(should_skip_data_entry(record.relative_to(self.data_dir), policy=policy))

    def test_a_malformed_record_is_an_error_until_its_client_is_revoked(self) -> None:
        issued = issue_client(self.data_dir, "laptop-po")
        [record] = self.store.iterdir()
        payload = json.loads(record.read_text(encoding="utf-8"))
        for broken in (
            "{",
            "[]",
            json.dumps({**payload, "actor": "owner"}),
            json.dumps({**payload, "token_digest": 1}),
        ):
            with self.subTest(broken=broken):
                record.write_text(broken, encoding="utf-8")
                with self.assertRaises(PoClientError):
                    resolve_token(self.data_dir, issued.token)
                with self.assertRaisesRegex(PoClientError, issued.client.client_id):
                    list_clients(self.data_dir)

        revoke_client(self.data_dir, issued.client.client_id)
        self.assertEqual(list_clients(self.data_dir), [])


class PoClientCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data_dir = Path(temporary.name) / "data"
        self.data_dir.mkdir()
        self.instance = Path(temporary.name) / "instance"
        self.instance.mkdir()
        (self.instance / "instance.yaml").write_text(
            f"version: 1\nname: test\ndata_dir: {self.data_dir}\n"
            "offsite:\n  instance_remote: git@example.invalid:x/y.git\n",
            encoding="utf-8",
        )

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["po-client", *argv, "--instance", str(self.instance)])
        return code, out.getvalue(), err.getvalue()

    def test_add_prints_the_token_once_with_the_reminder(self) -> None:
        code, out, _ = self.run_cli("add", "--actor", "laptop-po")

        self.assertEqual(code, 0)
        [token] = [line.removeprefix("token: ") for line in out.splitlines() if line.startswith("token: ")]
        self.assertEqual(out.count(token), 1)
        self.assertIn("not shown again", out)
        identity = resolve_token(self.data_dir, token)
        assert isinstance(identity, PoClientIdentity)
        self.assertEqual(identity.actor, "laptop-po")

    def test_list_shows_clients_without_token_or_digest(self) -> None:
        code, out, err = self.run_cli("add", "--actor", "laptop-po", "--json")
        self.assertEqual(code, 0)
        self.assertIn("not shown again", err)
        added = json.loads(out)
        token = added.pop("token")
        [record] = (self.data_dir / "po-clients").iterdir()
        digest = json.loads(record.read_text(encoding="utf-8"))["token_digest"]

        _, text, _ = self.run_cli("list")
        _, document, _ = self.run_cli("list", "--json")

        self.assertEqual(text.split(), [added["client_id"], "laptop-po", added["created_at"]])
        self.assertEqual(json.loads(document), {"clients": [added]})
        for output in (text, document):
            self.assertNotIn(token.split(".")[1], output)
            self.assertNotIn(digest, output)

    def test_revoke_ends_the_token_and_refuses_an_unknown_client(self) -> None:
        issued = issue_client(self.data_dir, "laptop-po")
        client_id = issued.client.client_id

        self.assertEqual(self.run_cli("revoke", "--client", client_id)[0], 0)
        self.assertEqual(resolve_token(self.data_dir, issued.token), PoClientRefusal(clients.TOKEN_UNKNOWN))

        for unknown in (client_id, "nobody"):
            code, out, err = self.run_cli("revoke", "--client", unknown)
            self.assertEqual((code, out), (1, ""))
            self.assertIn(unknown, err)

    def test_a_refused_actor_fails_the_command_with_its_reason(self) -> None:
        code, out, err = self.run_cli("add", "--actor", "owner", "--json")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("reserved", err)


if __name__ == "__main__":
    unittest.main()
