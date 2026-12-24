"""A sandboxed reviewer records its verdict on a real board while the kernel refuses the secret store."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from tests.fakes.tasks import SEED_COLUMN, CardSeed
from tests.sql_backend_fixtures import APP_PASSWORD, CardStoreCase, PostgresBoard, docker
from ummanu.runtime.head import sandbox
from ummanu.tasks import TaskReader

REPO_ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = REPO_ROOT / "src" / "ummanu" / "runtime" / "head" / "sandbox.py"
CARD = "app-7"


@unittest.skipUnless(sandbox.landlock_abi() >= 1, "the kernel offers no Landlock")
class SandboxedVerdictTests(CardStoreCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve() / "home"
        self.data = self.home / "data"
        self.instance = self.home / "instance"
        self.workspace = self.data / "workspaces" / "app" / CARD
        self.workspace.mkdir(parents=True)
        (self.instance / "secrets" / "values").mkdir(parents=True)
        # Not a usable store: a command that read it would fail on it.
        (self.instance / "secrets" / "installation.key").write_text("private-key\n", encoding="utf-8")
        (self.instance / "secrets" / "catalog.yaml").write_text("not a catalog\n", encoding="utf-8")
        (self.instance / "runtime.env").write_text(
            "EXAMPLE_API_TOKEN=private-token-value\n", encoding="utf-8"
        )
        (self.instance / "instance.yaml").write_text(
            f"version: 1\nname: sandboxed-verdict\ndata_dir: {self.data}\n"
            "offsite:\n  instance_remote: git@example.invalid:x/y\n",
            encoding="utf-8",
        )
        row = {
            "id": 12,
            "reference": CARD,
            "title": "Card",
            "description": "",
            "swimlane_id": 4,
            "column_id": SEED_COLUMN["review"],
            "date_creation": "1720000000",
        }
        self.client = self.card_store(
            CardSeed([row], {12: {"project": "app", "task_type": "code"}}), instance_dir=self.instance
        )
        self._write_store_file()

    def _write_store_file(self) -> None:
        """Name the server by its loopback port: the one board address the sandbox admits."""
        board = PostgresBoard.shared()
        port = int(docker("port", board.container, "5432/tcp").splitlines()[0].rsplit(":", 1)[1])
        config = replace(board.config(self.client.credentials.dbname), host="127.0.0.1", port=port)
        path = self.instance / "board-store.env"
        path.write_text(
            "".join(f"{key}={value}\n" for key, value in config.as_environ().items()), encoding="utf-8"
        )
        path.chmod(0o600)

    def launch(self, script: str) -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(REPO_ROOT / "src"),
            "UMMANU_INSTANCE": str(self.instance),
            "BOARD_ROLE": "reviewer",
            "BOARD_ACTOR": "claude-reviewer",
            "UMMANU_HEAD_CARD": CARD,
        }
        return subprocess.run(
            [
                sys.executable,
                "-I",
                str(LAUNCHER),
                "--workspace",
                str(self.workspace),
                "--product-root",
                str(REPO_ROOT),
                "--",
                "/bin/sh",
                "-c",
                script,
            ],
            env=env,
            cwd=self.workspace,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    @unittest.skipIf(os.geteuid() == 0, "root is not a head's user")
    def test_a_verdict_is_recorded_and_scrubbed_with_the_store_refused(self) -> None:
        body = self.data / "artifacts" / "bodies" / CARD / f"ummanu-verdict-{CARD}-1.md"
        verdict = shlex.join(
            [
                sys.executable,
                "-P",
                "-m",
                "ummanu",
                "task",
                "verdict",
                "--role",
                "reviewer",
                "--ref",
                CARD,
                "--kind",
                "green",
                "--body-file",
                str(body),
                "--request-id",
                "sandboxed-verdict-1",
            ]
        )
        result = self.launch(
            f"cat {self.instance}/runtime.env; ls {self.instance}/secrets; "
            f"cat {self.instance}/secrets/installation.key; "
            f"printf '%s\\n' 'Reviewed inside the sandbox.' {shlex.quote('dsn ' + APP_PASSWORD)} > {body}; "
            f"exec {verdict}"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.count("Permission denied"), 3, result.stderr)
        self.assertNotIn("private-", result.stdout)
        comments = [comment["body"] for comment in TaskReader(self.client).show(CARD)["comments"]]
        self.assertEqual(len(comments), 1, comments)
        self.assertIn("[review:green]", comments[0])
        self.assertIn("Reviewed inside the sandbox.", comments[0])
        self.assertNotIn(APP_PASSWORD, comments[0])


if __name__ == "__main__":
    unittest.main()
