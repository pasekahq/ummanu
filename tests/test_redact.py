"""Board-comment scrub contract (`ummanu.runtime.redact.scrub_secrets`).

It used to live in the pipeline dispatcher's worker.py with no coverage at all; the dispatcher is
gone (secretary-1135) and its two surviving callers — ops.add_comment for steward bodies and the
steward's own precheck error path — now read it from the runtime. These pin what has to keep
being masked and, just as important, what must not be: a git sha in a CI-failure comment.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

from ummanu.runtime.redact import PATTERNS, REDACTED, redact, redactor, scrub_secrets
from ummanu.runtime.role_env import load_env_file


class RedactorTests(unittest.TestCase):
    #: One match per pattern, assembled here so that no file holds a whole key shape.
    SHAPES: ClassVar[dict[str, tuple[str, ...]]] = {
        "age-secret-key": ("AGE-SECRET-" + "KEY-1" + "Q" * 58,),
        "anthropic-key": ("sk-" + "ant-" + "a" * 24,),
        "openrouter-key": ("sk-" + "or-v1-" + "a" * 24,),
        "openai-project-key": ("sk-" + "proj-" + "a" * 24,),
        "openai-key": ("sk-" + "a" * 40,),
        "github-token": tuple(f"gh{kind}_" + "a" * 36 for kind in "pousr"),
        "github-pat": ("github_" + "pat_" + "a" * 24,),
        "slack-token": tuple(f"xox{kind}-" + "1" * 12 for kind in "baprs"),
        "slack-webhook": ("https://hooks.slack.com/" + "services/T1/B1/abc",),
        "aws-access-key-id": ("AKIA" + "A1" * 8,),
        "google-api-key": ("AIza" + "a" * 35,),
        "bearer-token": ("Bearer " + "a" * 24, "bearer " + "a" * 24, "BEARER " + "a" * 24),
        "private-key-block": ("-----BEGIN RSA PRIVATE " + "KEY-----\nx\n-----END RSA PRIVATE KEY-----",),
    }

    def test_every_pattern_fires_where_its_start_stands(self):
        self.assertEqual(set(self.SHAPES), {label for _pattern, label in PATTERNS})
        for label, samples in self.SHAPES.items():
            for sample in samples:
                with self.subTest(label=label, sample=sample[:12]):
                    self.assertEqual(redact(f"before {sample} after"), f"before {REDACTED}:{label} after")

    def test_a_key_shape_inside_a_word_is_still_no_key(self):
        """The lookbehind sees the character before the place the pattern is tried at."""
        for label in ("openai-key", "github-token", "aws-access-key-id"):
            for sample in self.SHAPES[label]:
                with self.subTest(label=label, sample=sample[:6]):
                    self.assertEqual(redact(f"ta{sample}"), f"ta{sample}")
                    self.assertEqual(redact(f"ta{sample} {sample}"), f"ta{sample} {REDACTED}:{label}")

    def test_a_key_block_needs_an_end_after_a_begin(self):
        begin, end = ("-----" + word + " PRIVATE " + "KEY-----" for word in ("BEGIN", "END"))
        for text in (begin, end, f"{end} {begin}", f"{begin} {begin} x"):
            with self.subTest(text=text):
                self.assertEqual(redact(text), text)
        self.assertEqual(redact(f"{end} {begin} x {end}"), f"{end} {REDACTED}:private-key-block")

    def test_a_redactor_reads_its_env_file_once_and_answers_as_redact(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir) / "runtime.env"
            runtime.write_text("SOME_TOKEN=synthetic-runtime-value\n", encoding="utf-8")
            texts = ["", "clean", "x synthetic-runtime-value y", "z synthetic-stored-value"]
            with mock.patch("ummanu.runtime.redact.DEFAULT_ENV_FILES", []):
                expected = [redact(text, [runtime], ["synthetic-stored-value"]) for text in texts]
                scrub = redactor([runtime], ["synthetic-stored-value"])
                runtime.unlink()
                self.assertEqual([scrub(text) for text in texts], expected)
        self.assertEqual(expected[2:], [f"x {REDACTED}:env-value y", f"z {REDACTED}:env-value"])


class ScrubSecretsTests(unittest.TestCase):
    def test_empty_text_passes_through(self):
        self.assertEqual(scrub_secrets(""), "")

    def test_a_secret_looking_assignment_loses_its_value(self):
        out = scrub_secrets("export GH_TOKEN=ghs_notarealvalue")

        self.assertEqual(out, f"export GH_TOKEN={REDACTED}")

    def test_a_known_key_shape_is_masked_by_the_pattern_layer(self):
        out = scrub_secrets("key sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWX rest")

        self.assertNotIn("sk-ant-api03", out)
        self.assertIn("rest", out)

    def test_a_long_token_shaped_blob_is_masked(self):
        out = scrub_secrets("payload " + "A" * 44)

        self.assertEqual(out, f"payload {REDACTED}:blob")

    def test_a_git_sha_survives(self):
        """A commit reference in a CI-failure comment is the useful part of it, not a leak."""
        sha = "4baca94f8f7605cd18cd9495b838092ba41aaaa1"

        self.assertEqual(scrub_secrets(f"failed at {sha}"), f"failed at {sha}")
        self.assertEqual(scrub_secrets("failed at 4baca94"), "failed at 4baca94")

    def test_a_filesystem_path_survives(self):
        path = "/home/dev/orca/workspaces/ummanu/ummanu-1135-drop-pipeline/tests"

        self.assertEqual(scrub_secrets(f"cwd {path}"), f"cwd {path}")

    def test_plain_runtime_url_is_not_an_exact_value_secret(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir) / "runtime.env"
            url = "https://board.example.invalid/rpc"
            runtime.write_text(
                f"EXAMPLE_URL={url}\nEXAMPLE_API_TOKEN=opaque-token-value\n",
                encoding="utf-8",
            )

            self.assertEqual(redact(f"board is {url}", env_files=[runtime]), f"board is {url}")

    def test_named_runtime_secret_is_an_exact_value_secret(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir) / "runtime.env"
            runtime.write_text("EXAMPLE_API_TOKEN=opaque-token-value\n", encoding="utf-8")

            self.assertEqual(
                redact("token opaque-token-value", env_files=[runtime]),
                f"token {REDACTED}:env-value",
            )

    def test_escaped_runtime_secrets_are_redacted_in_both_serialized_and_decoded_forms(self):
        cases = (
            (r"opaque\-credential\-sentinel", "opaque-credential-sentinel"),
            (r'"opaque\$credential\"sentinel"', 'opaque$credential"sentinel'),
            (r"opaque\ credential\ sentinel", "opaque credential sentinel"),
            (r"'opaque\credential\sentinel'", r"opaque\credential\sentinel"),
            ("opaque\\-credential\\-sentinel\\ ", "opaque-credential-sentinel "),
            ("opaque\\-credential\\-sentinel\\\t", "opaque-credential-sentinel\t"),
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir) / "runtime.env"
            for serialized, expected in cases:
                with self.subTest(value=serialized):
                    runtime.write_text(f"API_TOKEN={serialized}\n", encoding="utf-8")
                    actual = load_env_file(runtime)["API_TOKEN"]
                    self.assertEqual(actual, expected)
                    output = redact(f"runtime: {actual}\nfile: {serialized}", env_files=[runtime])
                    self.assertNotIn(expected, output)
                    self.assertNotIn(serialized, output)
                    self.assertEqual(output.count(REDACTED), 2)

    def test_crlf_and_non_lf_unicode_separators_preserve_the_whole_credential(self):
        serialized = "opaque\\-credential\u2028sentinel"
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir) / "runtime.env"
            runtime.write_bytes(f"API_TOKEN={serialized}\r\n".encode())
            actual = load_env_file(runtime)["API_TOKEN"]
            self.assertEqual(actual, "opaque-credential\u2028sentinel")
            output = redact(f"runtime: {actual}\nfile: {serialized}", env_files=[runtime])
        self.assertEqual(output, f"runtime: {REDACTED}:env-value\nfile: {REDACTED}:env-value")

    def test_malformed_env_line_does_not_discard_other_secret_matches(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir) / "runtime.env"
            runtime.write_text(
                'BAD_TOKEN="unfinished-credential-value\nGOOD_TOKEN=second\\-credential\\-value\n',
                encoding="utf-8",
            )
            output = redact("unfinished-credential-value second-credential-value", env_files=[runtime])
        self.assertEqual(output, f"{REDACTED}:env-value {REDACTED}:env-value")

    def test_pat_and_identity_runtime_names_are_exact_value_secrets(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir) / "runtime.env"
            runtime.write_text(
                "GITHUB_PAT=opaque-pat-value\nORCA_IDENTITY=opaque-identity-value\n",
                encoding="utf-8",
            )

            output = redact("pat opaque-pat-value identity opaque-identity-value", env_files=[runtime])

            self.assertNotIn("opaque-pat-value", output)
            self.assertNotIn("opaque-identity-value", output)

    def test_github_pat_and_slack_webhook_patterns_are_redacted(self):
        pat = "github_pat_" + "a" * 24
        webhook = "https://hooks.slack.com/services/T00000000/B00000000/abcdEFGHijklMNOP"

        output = redact(f"{pat} {webhook}", env_files=[])

        self.assertNotIn(pat, output)
        self.assertNotIn(webhook, output)

    def test_an_id_ending_in_sk_is_not_a_key(self):
        text = "codegen task-" + "0123456789abcdef" * 2 + " and desk-" + "A1" * 20

        self.assertEqual(redact(text, env_files=[]), text)

    def test_a_key_after_a_separator_is_still_redacted(self):
        key = "sk-" + "0123456789abcdef" * 2

        for text in (key, f"key {key}", f"'{key}'", f'"{key}"', f"OPENAI={key}"):
            with self.subTest(text=text):
                self.assertNotIn(key, redact(text, env_files=[]))

    def test_selected_runtime_file_adds_to_the_default_scan(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            default = root / "default.env"
            selected = root / "selected.env"
            default.write_text("SERVICE_TOKEN=default-secret-value\n", encoding="utf-8")
            selected.write_text("SERVICE_TOKEN=selected-secret-value\n", encoding="utf-8")
            with mock.patch("ummanu.runtime.redact.DEFAULT_ENV_FILES", [default]):
                output = redact("default-secret-value selected-secret-value", env_files=[selected])

        self.assertNotIn("default-secret-value", output)
        self.assertNotIn("selected-secret-value", output)

    def test_url_with_embedded_credentials_stays_an_exact_value_secret(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = Path(tmpdir) / "runtime.env"
            url = "https://operator:password@board.example.invalid/rpc"
            runtime.write_text(f"EXAMPLE_URL={url}\n", encoding="utf-8")

            self.assertEqual(redact(f"board is {url}", env_files=[runtime]), f"board is {REDACTED}:env-value")


class HeadSandboxRedactionTests(unittest.TestCase):
    """A confined head (ummanu#887) cannot read the store or the env files; the kernel refuses them."""

    def _refused(self, root: Path) -> Path:
        env = root / "runtime.env"
        env.write_text("SERVICE_TOKEN=unreadable-secret-value\n", encoding="utf-8")
        return env

    def test_inside_the_sandbox_a_refused_env_file_is_skipped_and_the_own_environment_scrubbed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = self._refused(Path(tmpdir))
            environ = {"UMMANU_HEAD_SANDBOX": "1", "UMMANU_MEMORY_ACCESS_TOKEN": "visible-head-token-value"}
            with (
                mock.patch.dict("os.environ", environ),
                mock.patch("ummanu.runtime.redact.DEFAULT_ENV_FILES", []),
                mock.patch.object(Path, "read_bytes", side_effect=PermissionError(13, "denied")),
            ):
                output = redact("token visible-head-token-value here", env_files=[env])

        self.assertEqual(output, f"token {REDACTED}:env-value here")

    def test_outside_the_sandbox_a_refused_env_file_still_fails(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = self._refused(Path(tmpdir))
            with (
                mock.patch.dict("os.environ", {"UMMANU_HEAD_SANDBOX": ""}),
                mock.patch("ummanu.runtime.redact.DEFAULT_ENV_FILES", []),
                mock.patch.object(Path, "read_bytes", side_effect=PermissionError(13, "denied")),
                self.assertRaises(PermissionError),
            ):
                redact("text", env_files=[env])

    @unittest.skipIf(os.geteuid() == 0, "root reads a 0000 directory")
    def test_a_refused_secrets_directory_counts_even_without_values(self):
        from ummanu.runtime.redact import secret_store_refused

        with tempfile.TemporaryDirectory() as tmpdir:
            secrets = Path(tmpdir) / "secrets"
            secrets.mkdir()
            (secrets / "catalog.yaml").write_text("secrets: []\n", encoding="utf-8")
            secrets.chmod(0)
            try:
                with mock.patch.dict("os.environ", {"UMMANU_HEAD_SANDBOX": "1"}):
                    self.assertTrue(secret_store_refused(secrets / "values"))
                with mock.patch.dict("os.environ", {"UMMANU_HEAD_SANDBOX": ""}):
                    self.assertFalse(secret_store_refused(secrets / "values"))
            finally:
                secrets.chmod(0o700)
            with mock.patch.dict("os.environ", {"UMMANU_HEAD_SANDBOX": "1"}):
                self.assertFalse(
                    secret_store_refused(secrets / "values")
                )  # readable, no values/: read as always

    def test_inside_the_sandbox_the_readable_board_credentials_are_scrubbed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            instance = Path(tmpdir)
            (instance / "board-store.env").write_text(
                "UMMANU_DB_HOST=127.0.0.1\nUMMANU_DB_PASSWORD=board-db-password-value\n", encoding="utf-8"
            )
            text = "dsn password board-db-password-value"
            with (
                mock.patch("ummanu.runtime.redact.DEFAULT_ENV_FILES", []),
                mock.patch.dict("os.environ", {"UMMANU_HEAD_SANDBOX": "1", "UMMANU_INSTANCE": str(instance)}),
            ):
                self.assertEqual(redact(text), f"dsn password {REDACTED}:env-value")

    @unittest.skipIf(os.geteuid() == 0, "root reads a 0000 directory")
    def test_board_redaction_values_inside_and_outside_the_sandbox(self):
        from types import SimpleNamespace

        from ummanu.tasks import TaskWriter

        with tempfile.TemporaryDirectory() as tmpdir:
            instance = Path(tmpdir)
            values = instance / "secrets" / "values"
            values.mkdir(parents=True)
            writer = SimpleNamespace(instance_dir=instance, _redaction_cache=None)
            values.chmod(0)
            try:
                with mock.patch.dict("os.environ", {"UMMANU_HEAD_SANDBOX": "1"}):
                    self.assertEqual(TaskWriter._redaction_values(writer), ())
                # Unmarked, a store it cannot list is still an error, never an empty redaction.
                with (
                    mock.patch.dict("os.environ", {"UMMANU_HEAD_SANDBOX": ""}),
                    self.assertRaises(PermissionError),
                ):
                    TaskWriter._redaction_values(writer)
            finally:
                values.chmod(0o700)
            # Marked but able to list the store: it is read as always.
            with (
                mock.patch.dict("os.environ", {"UMMANU_HEAD_SANDBOX": "1"}),
                mock.patch("ummanu.secret_store.redaction_values", return_value=("store-secret-value",)),
            ):
                self.assertEqual(TaskWriter._redaction_values(writer), ("store-secret-value",))


if __name__ == "__main__":
    unittest.main()
