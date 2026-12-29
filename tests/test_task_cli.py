"""The task CLI over a card store: redacted errors, installation binding, create and show options, archive."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

from tests.fakes.tasks import reader_seed, writer_seed
from tests.retired_board import LEGACY_ENV, LEGACY_VALUES, write_stale_leftovers
from tests.sql_backend_fixtures import CardStoreCase
from ummanu.cli import main

ADAPTER_BODY = (
    "setup:\n  commands: ['true']\n"
    "smoke:\n  command: 'true'\n"
    "validation:\n  ci: github\n"
    "artifact_policy:\n  write_project_files: false\n"
)


def register_projects(instance: Path, *entries: str) -> None:
    """Write one project registry entry per YAML body into the instance."""
    registry = instance / "projects"
    registry.mkdir(exist_ok=True)
    for index, body in enumerate(entries):
        (registry / f"entry-{index}.yaml").write_text(body, encoding="utf-8")


class TaskCliTests(CardStoreCase):
    def test_backend_error_never_echoes_credentials(self) -> None:
        """A transport failure is `backend_unavailable` and carries none of the token.

        The installation is named and is one this test built: unnamed, the command resolves
        the default live root (`runtime.paths.default_instance_path`), which on the appliance host is
        the *live* installation, whose card backend this suite must never read (secretary-1622).
        The retired transport's variables are still exported while it runs and its stale file is
        still in the named instance, because "not a source of board configuration" is part of what
        this case is about (secretary-1026); the credential that must not be echoed is theirs.
        """
        output, errors = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            instance = Path(tmp)
            write_stale_leftovers(instance)
            with (
                mock.patch.dict("os.environ", dict(zip(LEGACY_ENV, LEGACY_VALUES)), clear=False),
                mock.patch("urllib.request.urlopen", side_effect=OSError(LEGACY_VALUES[2])),
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(errors),
            ):
                code = main(["task", "list", "--instance", str(instance)])

        self.assertEqual(code, 1)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(json.loads(errors.getvalue())["error"]["code"], "backend_unavailable")
        self.assertNotIn(LEGACY_VALUES[2], errors.getvalue())

    def test_missing_runtime_configuration_is_json_error(self) -> None:
        # The instance is named explicitly and points at an empty directory. Clearing the
        # environment is not enough on its own: the default live root is under `Path.home()`, so on
        # the appliance host itself an unnamed run resolves the live installation and reads the
        # production board.
        output, errors = io.StringIO(), io.StringIO()
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict("os.environ", {}, clear=True),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            code = main(["task", "show", "--ref", "ummanu-468", "--instance", tmp])

        self.assertEqual(code, 1)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(json.loads(errors.getvalue())["error"]["code"], "backend_unavailable")

    def test_reads_are_bound_to_the_named_installation(self) -> None:
        """`task list`/`task show` take an instance like every write command does.

        They used to take none at all, so `_instance` fell through to the home default and no
        flag or variable could move them: a process bound to one installation read another's
        board. On the appliance host that other board is production (secretary-1026's class of
        accident, arriving through the home default rather than through ambient credentials).
        """
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict("os.environ", {}, clear=True):
                for argv in (
                    ["task", "list", "--instance", tmp],
                    ["task", "show", "--ref", "ummanu-468", "--instance", tmp],
                ):
                    errors = io.StringIO()
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
                        code = main(argv)
                    self.assertEqual(code, 1, argv)
                    self.assertEqual(json.loads(errors.getvalue())["error"]["code"], "backend_unavailable")

            # The variable is the same source the write commands already honour.
            with mock.patch.dict("os.environ", {"UMMANU_INSTANCE": tmp}, clear=True):
                errors = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
                    code = main(["task", "list"])

        self.assertEqual(code, 1)
        self.assertEqual(json.loads(errors.getvalue())["error"]["code"], "backend_unavailable")

    def test_create_passes_kind_review_and_live_impact_through(self) -> None:
        """secretary-1638: `--type infra`, `--review` and `--live-impact` reach the writer as given."""
        for extra, review, live_impact in (
            ([], "", False),
            (["--review", "skipped", "--live-impact"], "skipped", True),
        ):
            writer = mock.Mock()
            writer.return_value.create.return_value = {"action": "created"}
            with (
                tempfile.TemporaryDirectory() as tmp,
                mock.patch("ummanu.tasks.TaskWriter", writer),
                mock.patch("ummanu.task_commands.card_client"),
                mock.patch.dict("os.environ", {}, clear=True),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                register_projects(Path(tmp), "id: ummanu\nenabled: true\n")
                code = main(
                    ["task", "create", "--role", "po", "--instance", tmp, "--data-dir", tmp,
                     "--project", "ummanu", "--type", "infra", "--title", "T", *extra]
                )
            self.assertEqual(code, 0)
            kwargs = writer.return_value.create.call_args.kwargs
            self.assertEqual(
                (kwargs["task_type"], kwargs["review"], kwargs["live_impact"]), ("infra", review, live_impact)
            )

    def test_a_repeated_create_is_not_refused_for_a_project_disabled_since(self) -> None:
        for recorded, expected in (({"kind": "created"}, 0), (None, 2)):
            writer = mock.Mock()
            writer.return_value.recorded_request.return_value = recorded
            writer.return_value.create.return_value = {"action": "created", "replayed": True}
            with (
                self.subTest(recorded=recorded),
                tempfile.TemporaryDirectory() as tmp,
                mock.patch("ummanu.tasks.TaskWriter", writer),
                mock.patch("ummanu.task_commands.card_client"),
                mock.patch.dict("os.environ", {}, clear=True),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                register_projects(Path(tmp), "id: paused\nenabled: false\n")
                code = main(
                    ["task", "create", "--role", "po", "--instance", tmp, "--data-dir", tmp, "--request-id", "r-1",
                     "--project", "paused", "--type", "infra", "--title", "T"]
                )
                self.assertEqual(code, expected)

    def test_create_refuses_a_project_no_head_can_run_a_card_on(self) -> None:
        broad = f"broad_check:\n  interpreter: {sys.executable}\n  import_package: {{package}}\n"
        cases = (
            ("ghost", "research", "project_not_registered"),
            ("paused", "infra", "project_not_enabled"),
            ("paused", "decision", None),
            ("docs", "code", "broad_check_not_attestable"),
            ("docs", "research", None),
            ("live", "code", None),
        )
        for project, kind, refusal in cases:
            writer = mock.Mock()
            writer.return_value.create.return_value = {"action": "created"}
            errors = io.StringIO()
            with (
                self.subTest(project=project, kind=kind),
                tempfile.TemporaryDirectory() as tmp,
                mock.patch("ummanu.tasks.TaskWriter", writer),
                mock.patch("ummanu.task_commands.card_client"),
                mock.patch.dict("os.environ", {}, clear=True),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(errors),
            ):
                register_projects(
                    Path(tmp),
                    "id: paused\nenabled: false\n",
                    "id: docs\nenabled: true\nadapter: docs\n",
                    "id: live\nenabled: true\nadapter: live\n",
                )
                (Path(tmp) / "adapters").mkdir()
                for adapter, package in (("docs", "doctest"), ("live", "thing")):
                    (Path(tmp) / "adapters" / f"{adapter}.yaml").write_text(
                        ADAPTER_BODY + broad.format(package=package), encoding="utf-8"
                    )
                code = main(
                    ["task", "create", "--role", "po", "--instance", tmp, "--data-dir", tmp,
                     "--project", project, "--type", kind, "--title", "T"]
                )
            if refusal is None:
                self.assertEqual(code, 0, errors.getvalue())
                writer.return_value.create.assert_called_once()
            else:
                self.assertEqual((code, json.loads(errors.getvalue())["error"]["code"]), (2, refusal))
                writer.return_value.create.assert_not_called()

    def test_show_renders_kind_review_and_live_impact(self) -> None:
        client = self.card_store(reader_seed())
        client.save_metadata(12, {"task_type": "research", "review": "skipped", "live_impact": "1"})
        output = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch("ummanu.task_commands.card_client", return_value=client),
            mock.patch.dict("os.environ", {}, clear=True),
            contextlib.redirect_stdout(output),
        ):
            code = main(["task", "show", "--ref", "ummanu-468", "--instance", tmp])
        self.assertEqual(code, 0)
        card = json.loads(output.getvalue())
        self.assertEqual((card["type"], card["review"], card["live_impact"]), ("research", "skipped", True))
        self.assertNotIn("review", card.get("extensions", {}).get("extra", {}))

    def test_create_rejects_codex_mode_for_non_codex_head_before_backend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "instance.yaml").write_text(
                f"version: 1\nname: test\ndata_dir: {root / 'data'}\n"
                "offsite:\n  instance_remote: git@example.invalid:x/y.git\n",
                encoding="utf-8",
            )
            # The generated pair's home is the data directory (ummanu-26).
            (root / "data" / "heads").mkdir(parents=True)
            (root / "data" / "heads" / "heads.yaml").write_text(
                "profiles:\n  claude-opus:\n    adapter: claude\nrole_defaults:\n  new_card: claude-opus",
                encoding="utf-8",
            )
            output, errors = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict("os.environ", {}, clear=True),
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(errors),
            ):
                code = main(
                    [
                        "task",
                        "create",
                        "--role",
                        "po",
                        "--instance",
                        str(root),
                        "--project",
                        "ummanu",
                        "--type",
                        "code",
                        "--title",
                        "T",
                        "--head",
                        "claude-opus",
                        "--codex-mode",
                        "tui",
                    ]
                )

        self.assertEqual(code, 2)
        self.assertEqual(output.getvalue(), "")
        error = json.loads(errors.getvalue())["error"]
        self.assertEqual(error["code"], "validation")
        self.assertIn("requires a Codex worker head", error["message"])

    def test_create_rejects_codex_mode_exec_before_the_registry_is_even_read(self) -> None:
        """`--codex-mode exec` names a launch shape the product removed.

        It is refused with that reason, before the instance registry is opened and long before any
        board call: the CLI must never accept a mode that would then have to be silently launched
        as something else. The instance path here does not exist, so reaching the registry read at
        all would fail with a different error.
        """
        output, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict("os.environ", {}, clear=True),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            code = main(
                [
                    "task",
                    "create",
                    "--role",
                    "po",
                    "--instance",
                    "/nonexistent-instance",
                    "--project",
                    "ummanu",
                    "--type",
                    "code",
                    "--title",
                    "T",
                    "--codex-mode",
                    "exec",
                ]
            )

        self.assertEqual(code, 2)
        self.assertEqual(output.getvalue(), "")
        error = json.loads(errors.getvalue())["error"]
        self.assertEqual(error["code"], "validation")
        self.assertIn("interactive TUI only", error["message"])

    def test_archive_cli_reads_reason_file_and_closes_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            reason = root / "reason.md"
            reason.write_text("backlog cleanup\n", encoding="utf-8")
            client = self.card_store(writer_seed(), instance_dir=tmp)
            client.save_metadata(12, claim="")
            output, errors = io.StringIO(), io.StringIO()
            with (
                mock.patch("ummanu.task_commands.card_client", return_value=client),
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(errors),
            ):
                code = main(
                    [
                        "task",
                        "archive",
                        "--role",
                        "po",
                        "--ref",
                        "ummanu-468",
                        "--instance",
                        tmp,
                        "--data-dir",
                        str(data_dir),
                        "--reason-file",
                        str(reason),
                        "--request-id",
                        "archive-cli",
                    ]
                )

        self.assertEqual(code, 0)
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(json.loads(output.getvalue())["action"], "archived")
        self.assertEqual(client.row(12)["is_active"], 0)
