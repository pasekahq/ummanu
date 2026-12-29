"""The dispatcher launcher: head commands, pinned and tiered registries and gated launches."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import shlex
import subprocess
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

from tests.fakes.dispatcher import (
    FakeCatalog,
    GitBranchHost,
    _commit_file,
    _configure_git_user,
    dispatcher_seed,
    git,
)
from tests.fakes.review_packet import marker_event
from tests.integration_setup import require_disposable_board_fixture
from tests.retired_board import LEGACY_ENV, LEGACY_VALUES, legacy_runtime_lines
from tests.sql_backend_fixtures import PostgresBoard, card_store
from tests.support.managed_venv import guarded_product_env
from ummanu.dispatch import launcher as dispatcher_launcher
from ummanu.dispatch.helpers import _legacy_worker_branch
from ummanu.dispatch.host import CommandHostRuntime, InstanceCatalog
from ummanu.dispatch.launcher import (
    claude_launch_model,
    ensure_claude_workspace_ready,
    ensure_codex_workspace_trusted,
)
from ummanu.dispatch.state import DispatcherRecord, attempt_request_id as _attempt_request_id
from ummanu.dispatch.types import HostError
from ummanu.head_registry import canonical_heads
from ummanu.projects.integration_base import resolve_integration_base
from ummanu.runtime import claude_env, codex_preflight, role_env
from ummanu.runtime.codex_preflight import ensure_codex_update_modal_dismissed
from ummanu.runtime.head import render_head_command, wrap_role_command
from ummanu.tasks import task_audit_for

# A Claude profile that pins no model: the CLI picks one at startup, and the launch record has to
# name that model rather than leave the profile id as the only key.
UNPINNED_CLAUDE = "claude-cli-default"


def _with_unpinned_claude(heads: dict) -> dict:
    profiles = dict(heads["profiles"])
    profiles[UNPINNED_CLAUDE] = {"resource": "claude-sub", "adapter": "claude", "fallback": []}
    return {**heads, "profiles": profiles}


REVIEWED_SHA = "a" * 40


class _RecordingMergeHost(CommandHostRuntime):
    def __init__(
        self, root: Path, adapter: dict | None = None, *, pr_base: str = "main", pr_draft: bool = False
    ) -> None:
        super().__init__(FakeCatalog(adapter), root, mode="real")  # type: ignore[arg-type]
        self.runs: list[list[str]] = []
        # What GitHub says the open pull request targets; the merge refuses any other answer.
        self.pr_base = pr_base
        self.pr_draft = pr_draft

    def _project_remote(self, project, checkout):  # type: ignore[override]
        # No checkout exists behind the stubbed `_run`; its origin is declared local, so remote Git
        # keeps the explicit non-managed command this fixture records.
        from ummanu.infra.github_credential import PROJECT_GIT_PHASE, RemoteExecution

        return RemoteExecution(str(self.data_dir / "origin.git"), PROJECT_GIT_PHASE)

    def _run(self, args, label, *, cwd=None):  # type: ignore[override]
        self.runs.append(list(args))
        if args[:3] == ["gh", "pr", "view"] and "baseRefName,isDraft" in args:
            view = {"baseRefName": self.pr_base, "isDraft": self.pr_draft}
            return subprocess.CompletedProcess(args, 0, json.dumps(view), "")
        if args[:3] == ["gh", "pr", "list"]:
            row = {"headRefOid": REVIEWED_SHA, "baseRefName": self.pr_base, "mergeCommit": {"oid": "e" * 40}}
            return subprocess.CompletedProcess(args, 0, json.dumps([row]), "")
        return subprocess.CompletedProcess(args, 0, "", "")


class _StackedBaseCatalog:
    def __init__(self, repo: Path) -> None:
        self.instance_dir = Path("/nonexistent-instance")
        self._repo = repo

    def binding(self, project: str) -> dict:
        return {"repo": str(self._repo), "default_branch": "main", "orca_binding": project}

    def project_default_branch(self, project: str) -> str:
        return "main"

    def integration_base(self, project: str, override: str | None) -> str:
        return resolve_integration_base(default_branch="main", declared=None, override=override)

    def workspace_seed(self, project: str, task: dict) -> str:
        workspace = task.get("workspace") or {}
        seed = str(workspace.get("seed_ref") or "")
        return seed or self.integration_base(project, workspace.get("base_branch"))

    def adapter(self, project: str) -> dict:
        return {"validation": {"ci": "github"}}


class _FakeGhMergeHost(CommandHostRuntime):
    """Real git over real repos, with `gh` stubbed: the PR merge is GitHub's side."""

    pr_base = "main"

    def _run(self, args, label, *, cwd=None):  # type: ignore[override]
        if args and args[0] == "gh":
            stdout = ""
            if args[:3] == ["gh", "pr", "view"]:
                stdout = json.dumps({"baseRefName": self.pr_base, "isDraft": False})
            elif args[:3] == ["gh", "pr", "merge"]:
                self.merged = args[args.index("--match-head-commit") + 1]
            elif args[:3] == ["gh", "pr", "list"]:
                commit = {"oid": "e" * 40}
                row = {"headRefOid": self.merged, "baseRefName": self.pr_base, "mergeCommit": commit}
                stdout = json.dumps([row])
            return subprocess.CompletedProcess(list(args), 0, stdout, "")
        return super()._run(args, label, cwd=cwd)


class _LiveRootProjectCatalog:
    """A catalog whose one project names the live root itself as its repository."""

    def __init__(self, instance_dir: Path) -> None:
        self.instance_dir = instance_dir

    def binding(self, project: str) -> dict:
        return {"repo": str(self.instance_dir), "default_branch": "main"}

    def project_default_branch(self, project: str) -> str:
        return "main"

    def integration_base(self, project: str, override: str | None) -> str:
        return resolve_integration_base(default_branch="main", declared=None, override=override)

    def workspace_seed(self, project: str, task: dict) -> str:
        workspace = task.get("workspace") or {}
        seed = str(workspace.get("seed_ref") or "")
        return seed or self.integration_base(project, workspace.get("base_branch"))

    def adapter(self, project: str) -> dict:
        return {}


def _live_root_project_fixture(root: Path, ref: str) -> tuple[Path, Path, Path]:
    """A live root that is still a work tree with a remote, and a card branch cloned from it."""
    remote = root / "remote.git"
    instance = root / "secretary-instance"
    workspace = root / "workspace"
    git(root, "init", "--quiet", "--bare", "--initial-branch", "main", str(remote))
    git(root, "clone", "--quiet", str(remote), str(instance))
    _configure_git_user(instance)
    _commit_file(instance, "README.md", "seed\n", "seed")
    _commit_file(instance, "state/board/cards.ndjson", "", "seed board checkpoint")
    _commit_file(instance, "state/runs/runs.ndjson", "", "seed runs checkpoint")
    git(instance, "push", "--quiet", "origin", "main")
    git(root, "clone", "--quiet", str(remote), str(workspace))
    _configure_git_user(workspace)
    git(workspace, "checkout", "--quiet", "-b", _legacy_worker_branch(ref))
    return remote, instance, workspace


def setUpModule() -> None:
    """Confirm this CI shard can build its disposable board seam before tests run."""
    require_disposable_board_fixture(PostgresBoard.shared)


class DispatcherLauncherTests(unittest.TestCase):
    # Which model a codex head runs on is installation configuration, not something the shipped
    # registry decides, so the model-pinning cases here run against a fixture registry of their own.
    PINNED_REGISTRY: ClassVar = {
        "resources": {"openai-sub": {"account": "openai-subscription"}},
        "profiles": {
            "pinned-terra": {
                "resource": "openai-sub",
                "adapter": "codex",
                "model": "gpt-5.6-terra",
                "effort": "extra",
            },
        },
        "role_defaults": {"new_card": "pinned-terra"},
    }

    def test_a_card_head_override_launches_that_profiles_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            workspace.mkdir()
            catalog = object.__new__(InstanceCatalog)
            catalog._heads = self.PINNED_REGISTRY  # type: ignore[attr-defined]
            task = {"routing": {"head_override": "pinned-terra"}}

            head = catalog.worker_head(task)  # type: ignore[attr-defined]
            command = catalog.head_launch(
                head,
                "TASK.md",
                workspace=str(workspace),
                role="worker",
            ).command

        self.assertEqual(head, "pinned-terra")
        self.assertIn("-m gpt-5.6-terra", command)

    # secretary-1697: an installation's registry after it retired its old ids. Every persisted
    # override naming one of them was written against a registry that no longer exists, and no alias
    # table maps it onto today's tiers.
    TIER_REGISTRY: ClassVar = {
        "resources": {"openai-sub": {"account": "openai-subscription"}},
        "profiles": {
            "codex-terra-high": {"resource": "openai-sub", "adapter": "codex", "effort": "high"},
            "claude-opus-high": {"resource": "openai-sub", "adapter": "claude", "model": "opus"},
        },
        "role_defaults": {"new_card": "codex-terra-high", "reviewer": "claude-opus-high"},
    }

    def test_a_retired_override_fails_closed_by_name_on_every_route(self) -> None:
        """Worker, reviewer and claimed routes all refuse a retired id rather than substitute."""
        catalog = object.__new__(InstanceCatalog)
        catalog._heads = self.TIER_REGISTRY  # type: ignore[attr-defined]

        for retired in ("codex-terra", "codex-high", "claude-opus"):
            for route, task in (
                ("worker", {"routing": {"head_override": retired}}),
                ("review", {"routing": {"review_head_override": retired}}),
                ("claimed-worker", {"routing": {"resolved_worker_head": retired}}),
                ("claimed-review", {"routing": {"resolved_review_head": retired}}),
            ):
                with (
                    self.subTest(head=retired, route=route),
                    self.assertRaisesRegex(HostError, f"unknown head {retired!r}"),
                ):
                    if route == "worker":
                        catalog.worker_head(task)  # type: ignore[attr-defined]
                    elif route == "review":
                        catalog.review_head(task)  # type: ignore[attr-defined]
                    elif route == "claimed-worker":
                        catalog.claimed_worker_head(task)  # type: ignore[attr-defined]
                    else:
                        catalog.claimed_review_head(task)  # type: ignore[attr-defined]

    def test_head_run_snapshots_the_launched_profiles_configuration(self) -> None:
        """The launch record must carry the configuration, not just the profile id: two profiles
        can be one model at different effort, so the id alone cannot answer which head ran."""
        catalog = object.__new__(InstanceCatalog)
        catalog._heads = self.PINNED_REGISTRY  # type: ignore[attr-defined]

        worker = catalog.head_run(  # type: ignore[attr-defined]
            {"routing": {"head_override": "pinned-terra", "codex_launch_mode": "tui"}}, role="worker"
        )

        self.assertEqual(
            worker.to_json(),
            {
                "role": "worker",
                "head": "pinned-terra",
                "head_source": "card",
                "adapter": "codex",
                "model": "gpt-5.6-terra",
                "model_source": "profile",
                "effort": "extra",
                "codex_mode": "tui",
                "resource": "openai-sub",
                "account": "openai-subscription",
                "session_id": None,
                "session_id_reason": "",
                "launch_id": "",
                "prompt_path": "",
                "prompt_version": "",
            },
        )

    def test_a_legacy_exec_card_is_journalled_under_the_mode_that_ran(self) -> None:
        """The journal names the effective mode, so a card the launcher no longer reads for one
        cannot leave a record claiming a launch shape that did not happen."""
        catalog = object.__new__(InstanceCatalog)
        catalog._heads = self.PINNED_REGISTRY  # type: ignore[attr-defined]

        worker = catalog.head_run(  # type: ignore[attr-defined]
            {"routing": {"head_override": "pinned-terra", "codex_launch_mode": "exec"}},
            role="worker",
        )

        self.assertEqual(worker.codex_mode, "tui")

    def test_head_run_reads_the_reviewer_role_default_from_the_registry(self) -> None:
        """Which profile reviews is configuration and moves with the quota that is up; what this
        asserts is that the record carries that profile's real configuration rather than its id."""
        catalog = object.__new__(InstanceCatalog)
        catalog._heads = canonical_heads(Path(__file__).resolve().parents[1])  # type: ignore[attr-defined]

        reviewer = catalog.head_run({"routing": {}}, role="reviewer")  # type: ignore[attr-defined]

        expected = catalog._heads["role_defaults"]["reviewer"]  # type: ignore[attr-defined]
        profile = catalog._heads["profiles"][expected]  # type: ignore[attr-defined]
        self.assertEqual(reviewer.head_source, "role_default")
        self.assertEqual(reviewer.head, expected)
        self.assertEqual(reviewer.effort, profile.get("effort", ""))
        self.assertEqual(reviewer.model, profile.get("model", ""))

    def test_head_run_snapshots_the_cli_model_for_a_profile_that_pins_none(self) -> None:
        """A Claude profile that pins no model leaves the CLI to pick one from its settings at startup. The
        record has to name that model: an empty field would make the profile id the only historical
        key, which is exactly what this telemetry exists to avoid."""
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "claude-config"
            config.mkdir()
            (config / "settings.json").write_text(json.dumps({"model": "opus"}), encoding="utf-8")
            workspace = Path(tmp) / "workspace"
            (workspace / ".claude").mkdir(parents=True)
            catalog = object.__new__(InstanceCatalog)
            catalog._heads = _with_unpinned_claude(canonical_heads(Path(__file__).resolve().parents[1]))  # type: ignore[attr-defined]
            card = {"routing": {"review_head_override": UNPINNED_CLAUDE}}
            env = {"CLAUDE_CONFIG_DIR": str(config), "CLAUDE_MANAGED_SETTINGS": str(config / "none.json")}
            with mock.patch.dict(os.environ, env):
                os.environ.pop("ANTHROPIC_MODEL", None)
                user = catalog.head_run(card, role="reviewer", workspace=str(workspace))  # type: ignore[attr-defined]
                # The workspace's own settings win over the user's, as they do for the CLI.
                (workspace / ".claude" / "settings.json").write_text(
                    json.dumps({"model": "sonnet"}), encoding="utf-8"
                )
                project = catalog.head_run(card, role="reviewer", workspace=str(workspace))  # type: ignore[attr-defined]

        self.assertEqual((user.head, user.adapter), (UNPINNED_CLAUDE, "claude"))
        self.assertEqual((user.model, user.model_source), ("opus", "user_settings"))
        self.assertEqual((project.model, project.model_source), ("sonnet", "project_settings"))

    def test_claude_snapshot_reads_the_env_the_role_wrapper_delivers(self) -> None:
        """The head does not run in the dispatcher's environment. `wrap_role_command` hands
        it to `ummanu.runtime.role_env exec`, which drops every `runtime.env` variable that is not
        role-allowlisted, and `ANTHROPIC_MODEL` is not. A snapshot read from `os.environ` would
        journal a model the launched CLI never receives, so the record is taken from the env the
        wrapper delivers and checked here against what the wrapped process actually gets."""
        repo = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            (home / ".claude").mkdir(parents=True)
            (home / ".claude" / "settings.json").write_text(json.dumps({"model": "sonnet"}), encoding="utf-8")
            workspace = root / "workspace"
            workspace.mkdir()
            runtime = root / "runtime.env"
            runtime.write_text(legacy_runtime_lines() + "ANTHROPIC_MODEL=opus\n", encoding="utf-8")
            env = {
                **guarded_product_env(root),
                "HOME": str(home),
                "UMMANU_RUNTIME_ENV_FILE": str(runtime),
                "UMMANU_INSTANCE": str(root),
                "ANTHROPIC_MODEL": "opus",
                "CLAUDE_MANAGED_SETTINGS": str(root / "no-managed.json"),
                **dict(zip(LEGACY_ENV, LEGACY_VALUES)),
            }
            catalog = object.__new__(InstanceCatalog)
            catalog._heads = _with_unpinned_claude(canonical_heads(repo))  # type: ignore[attr-defined]
            card = {"routing": {"review_head_override": UNPINNED_CLAUDE}}
            probe = (
                f"PYTHONPATH={shlex.quote(str(repo / 'src'))} python3 -c 'import json,sys;"
                "from ummanu.dispatch.launcher import claude_launch_model;"
                'print(json.dumps(claude_launch_model({"adapter": "claude"}, workspace=sys.argv[1])))\' '
                + shlex.quote(str(workspace))
            )
            with mock.patch.dict(os.environ, env, clear=True):
                run = catalog.head_run(  # type: ignore[attr-defined]
                    card, role="reviewer", workspace=str(workspace)
                )
                # What the dispatcher's own environment says, which is the value the wrapper drops.
                naive = claude_launch_model({"adapter": "claude"}, workspace=str(workspace))
                # The wrapper binds names out of the launcher's own environment, so it has to be
                # rendered inside it: rendered outside, a live host's UMMANU_RUNTIME_ENV_FILE
                # would reach the launched process and the fixture's runtime.env never would.
                candidate_python = workspace / ".ummanu-task-env" / "venv" / "bin" / "python3"
                candidate_python.parent.mkdir(parents=True)
                candidate_python.symlink_to("/usr/bin/python3")
                wrapped = wrap_role_command("reviewer", probe, workspace=str(workspace))

            delivered = subprocess.run(
                ["/bin/sh", "-c", wrapped],
                capture_output=True,
                text=True,
                env=env,
                cwd=tmp,
                check=False,
            )
            self.assertFalse((root / "docker-calls").exists(), "the model probe must not call native Docker")

        self.assertEqual(delivered.returncode, 0, delivered.stderr)
        self.assertEqual(naive, ("opus", "env:ANTHROPIC_MODEL"))
        self.assertEqual(json.loads(delivered.stdout.strip().splitlines()[-1]), ["sonnet", "user_settings"])
        self.assertEqual((run.model, run.model_source), ("sonnet", "user_settings"))

    def test_claude_launch_model_reports_the_cli_default_it_cannot_name(self) -> None:
        """Nothing pinned anywhere: the CLI falls back to its own built-in default, which the
        dispatcher has no way to read. The record says so instead of inventing a model id."""
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "CLAUDE_CONFIG_DIR": str(Path(tmp) / "empty"),
                "CLAUDE_MANAGED_SETTINGS": str(Path(tmp) / "no-managed.json"),
            }
            with mock.patch.dict(os.environ, env):
                os.environ.pop("ANTHROPIC_MODEL", None)
                unpinned = claude_launch_model({"adapter": "claude"}, workspace=tmp)
                os.environ["ANTHROPIC_MODEL"] = "opus"
                from_env = claude_launch_model({"adapter": "claude"}, workspace=tmp)
                pinned = claude_launch_model({"adapter": "claude", "model": "fable"}, workspace=tmp)

        self.assertEqual(unpinned, ("", "cli_default"))
        self.assertEqual(from_env, ("opus", "env:ANTHROPIC_MODEL"))
        # A profile that pins a model renders `--model`, which outranks the environment.
        self.assertEqual(pinned, ("fable", "profile"))

    def test_claude_launch_model_reads_the_profile_settings_file(self) -> None:
        """`claude_settings` is passed as `--settings`, which outranks the user and project files."""
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "second.settings.json"
            settings.write_text(json.dumps({"model": "sonnet"}), encoding="utf-8")
            env = {
                "CLAUDE_CONFIG_DIR": str(Path(tmp) / "empty"),
                "CLAUDE_MANAGED_SETTINGS": str(Path(tmp) / "no-managed.json"),
            }
            with mock.patch.dict(os.environ, env):
                os.environ.pop("ANTHROPIC_MODEL", None)
                profile = {"adapter": "claude", "claude_settings": str(settings)}
                from_settings = claude_launch_model(profile, workspace=tmp)
                pinned = claude_launch_model({**profile, "model": "opus"}, workspace=tmp)

        self.assertEqual(from_settings, ("sonnet", "profile_settings"))
        self.assertEqual(pinned, ("opus", "profile"))

    def test_unknown_explicit_head_is_rejected_before_claim(self) -> None:
        catalog = object.__new__(InstanceCatalog)
        catalog._heads = canonical_heads(Path(__file__).resolve().parents[1])  # type: ignore[attr-defined]

        with self.assertRaisesRegex(HostError, "unknown head 'codex-does-not-exist'"):
            catalog.worker_head(  # type: ignore[attr-defined]
                {"routing": {"head_override": "codex-does-not-exist"}}
            )

    def test_an_ordinary_override_is_launched_under_its_own_id(self) -> None:
        """No resolution step renames a head: the id on the card is the id that runs."""
        catalog = object.__new__(InstanceCatalog)
        catalog._heads = self.TIER_REGISTRY  # type: ignore[attr-defined]

        worker = catalog.worker_head({"routing": {"head_override": "claude-opus-high"}})  # type: ignore[attr-defined]
        run = catalog.head_run(  # type: ignore[attr-defined]
            {"routing": {"head_override": "claude-opus-high"}}, role="worker", head=worker
        )

        self.assertEqual(worker, "claude-opus-high")
        self.assertEqual((run.head, run.head_source), ("claude-opus-high", "card"))

    def test_an_unknown_non_codex_head_is_still_rejected(self) -> None:
        """Nothing is substituted for an id the registry does not define."""
        catalog = object.__new__(InstanceCatalog)
        catalog._heads = {  # type: ignore[attr-defined]
            "profiles": {"codex": {"adapter": "codex", "resource": "openai-sub"}},
            "role_defaults": {"new_card": "codex"},
        }

        with self.assertRaisesRegex(HostError, "unknown head 'claude-retired'"):
            catalog.worker_head({"routing": {"head_override": "claude-retired"}})  # type: ignore[attr-defined]

    def test_codex_command_uses_the_interactive_profile_contract(self) -> None:
        """The one Codex launch shape: an interactive session carrying no prompt at all.

        Replaces the `codex exec` contract this asserted before secretary-1173. The one-shot head
        is gone from the product, so the profile's model, effort and directory trust are what a
        Codex command still states, and the prompt is delivered into the pane afterwards.
        """
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            workspace.mkdir()

            command = render_head_command(
                {"adapter": "codex", "model": "gpt-5.5", "effort": "extra", "codex_home": "/tmp/codex-home"},
                prompt=None,
                workspace=str(workspace),
            ).command

        self.assertIn("CODEX_HOME=/tmp/codex-home codex --dangerously-bypass-approvals-and-sandbox", command)
        self.assertNotIn("codex exec", command)
        self.assertNotIn("--skip-git-repo-check", command)
        self.assertIn("-m gpt-5.5", command)
        self.assertIn('model_reasoning_effort="xhigh"', command)
        self.assertIn('trust_level="trusted"', command)
        self.assertNotIn('"$(cat TASK.md)"', command)

    def test_a_launch_prompt_never_reaches_a_codex_command_line(self) -> None:
        """Neither prompt input is rendered: both are for the delivery that follows the launch."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            workspace.mkdir()

            launch = render_head_command(
                {"adapter": "codex", "model": "gpt-5.5", "codex_home": "/tmp/codex-home"},
                # The prompt inputs a caller resolves for every adapter alike; a Codex head takes
                # neither on its command line.
                prompt="read TASK.md first",
                workspace=str(workspace),
            )

        self.assertTrue(launch.prompt_after_start)
        self.assertNotIn("codex exec", launch.command)
        self.assertNotIn('"$(cat TASK.md)"', launch.command)
        self.assertNotIn("read TASK.md first", launch.command)

    def test_a_launch_prompt_never_reaches_a_claude_command_line(self) -> None:
        """Claude shares the post-start prompt transport but keeps its plain body framing."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace = str(Path(tmp) / "workspace")
            catalog = object.__new__(InstanceCatalog)
            catalog._heads = {  # type: ignore[attr-defined]
                "profiles": {"claude-opus": {"adapter": "claude", "model": "opus"}}
            }
            with mock.patch.dict(os.environ, {"UMMANU_CLAUDE_JSON": str(Path(tmp) / ".claude.json")}):
                launch = catalog.head_launch(  # type: ignore[attr-defined]
                    "claude-opus",
                    "TASK.md",
                    workspace=workspace,
                    role="worker",
                    launch_prompt="read TASK.md first",
                )

        self.assertTrue(launch.prompt_after_start)
        self.assertEqual(launch.adapter, "claude")
        self.assertNotIn('"$(cat TASK.md)"', launch.command)
        self.assertNotIn("read TASK.md first", launch.command)

    def test_a_legacy_card_launch_mode_cannot_select_exec(self) -> None:
        """A card carrying the retired `exec` still launches the interactive head.

        Replaces `test_card_launch_mode_overrides_codex_profile_mode`, which asserted that the
        card's mode selected the launch shape. Nothing selects it now: the routing field is not an
        input to the launcher at all, so a persisted `exec` cannot bring the one-shot head back.
        """
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            workspace.mkdir()
            catalog = object.__new__(InstanceCatalog)
            catalog._heads = {  # type: ignore[attr-defined]
                "profiles": {
                    "codex-tui": {
                        "adapter": "codex",
                        "model": "gpt-5.5",
                        "codex_mode": "tui",
                        # A real bring-up, so the trust preflight writes a config: name a home
                        # inside this test's own tmpdir rather than a fixed /tmp path shared with
                        # every other user and run of the suite.
                        "codex_home": str(Path(tmp) / "codex-home"),
                    }
                }
            }
            host = CommandHostRuntime(catalog, Path(tmp) / "data", mode="noop")

            launch = catalog.head_launch(  # type: ignore[attr-defined]
                "codex-tui",
                "TASK.md",
                workspace=str(workspace),
                role="worker",
            )

        self.assertTrue(launch.prompt_after_start)
        self.assertNotIn("codex exec", launch.command)
        self.assertNotIn('"$(cat TASK.md)"', launch.command)
        # `_launch` is the only caller, and it has no launch-mode input left to hand over.
        self.assertNotIn("codex_mode", inspect.signature(host._launch).parameters)
        self.assertNotIn("codex_mode", inspect.signature(catalog.head_launch).parameters)

    def test_binding_resolves_underscore_swimlane_to_hyphen_id(self) -> None:
        catalog = object.__new__(InstanceCatalog)
        catalog.bindings = {  # type: ignore[attr-defined]
            "codegen-orchestrator": {
                "id": "codegen-orchestrator",
                "repo": "/home/dev/projects/codegen_orchestrator",
                "enabled": True,
            }
        }

        binding = catalog.binding("codegen_orchestrator")  # type: ignore[attr-defined]
        self.assertEqual(binding["id"], "codegen-orchestrator")
        self.assertIs(binding, catalog.binding("codegen-orchestrator"))  # type: ignore[attr-defined]

        with self.assertRaises(HostError) as ctx:
            catalog.binding("missing_project")  # type: ignore[attr-defined]
        self.assertIn("not enabled", str(ctx.exception))

    def test_claude_command_prepares_workspace_before_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / ".claude.json"
            workspace = str(Path(tmp) / "workspace")
            catalog = object.__new__(InstanceCatalog)
            catalog._heads = {  # type: ignore[attr-defined]
                "profiles": {"claude-opus": {"adapter": "claude", "model": "opus"}}
            }
            with mock.patch.dict(os.environ, {"UMMANU_CLAUDE_JSON": str(config)}):
                command = catalog.head_launch(
                    "claude-opus",
                    "TASK.md",
                    workspace=workspace,
                    role="worker",
                ).command
            data = json.loads(config.read_text(encoding="utf-8"))

        self.assertTrue(data["projects"][workspace]["hasTrustDialogAccepted"])
        self.assertEqual(data["theme"], "dark")
        self.assertIn("claude --dangerously-skip-permissions --strict-mcp-config", command)
        self.assertIn("--model opus", command)
        self.assertIn("python3 -P -m ummanu.runtime.role_env exec --role worker", command)

    def test_claude_command_pins_profile_effort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = str(Path(tmp) / "workspace")
            catalog = object.__new__(InstanceCatalog)
            catalog._heads = {  # type: ignore[attr-defined]
                "profiles": {"claude-opus-medium": {"adapter": "claude", "model": "opus", "effort": "medium"}}
            }
            command = catalog.head_launch(
                "claude-opus-medium", "TASK.md", workspace=workspace, role="reviewer"
            ).command

        self.assertIn("--model opus --effort medium", command)
        self.assertIn("python3 -P -m ummanu.runtime.role_env exec --role reviewer", command)

    def test_claude_ready_preserves_existing_theme_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / ".claude.json"
            config.write_text(
                json.dumps(
                    {
                        "theme": "light",
                        "projects": {"/ws/x": {"hasTrustDialogAccepted": True}},
                    }
                ),
                encoding="utf-8",
            )

            ensure_claude_workspace_ready("/ws/x", config)
            after_first = json.loads(config.read_text(encoding="utf-8"))
            with mock.patch("ummanu.dispatch.launcher.os.replace") as replace:
                ensure_claude_workspace_ready("/ws/x", config)

        self.assertEqual(after_first["theme"], "light")
        self.assertTrue(after_first["projects"]["/ws/x"]["hasTrustDialogAccepted"])
        replace.assert_not_called()

    def test_claude_ready_preserves_other_config_entries_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / ".claude.json"
            config.write_text(
                json.dumps(
                    {
                        "theme": "dark",
                        "projects": {
                            "/old": {"hasTrustDialogAccepted": False, "note": "keep"},
                            "/ws/x": {"hasTrustDialogAccepted": True, "other": 1},
                        },
                        "other": {"keep": True},
                    }
                ),
                encoding="utf-8",
            )

            ensure_claude_workspace_ready("/ws/new", config)
            after_first = json.loads(config.read_text(encoding="utf-8"))
            with mock.patch("ummanu.dispatch.launcher.os.replace") as replace:
                ensure_claude_workspace_ready("/ws/new", config)

        self.assertEqual(after_first["theme"], "dark")
        self.assertEqual(after_first["other"], {"keep": True})
        self.assertEqual(after_first["projects"]["/old"], {"hasTrustDialogAccepted": False, "note": "keep"})
        self.assertEqual(after_first["projects"]["/ws/x"], {"hasTrustDialogAccepted": True, "other": 1})
        self.assertTrue(after_first["projects"]["/ws/new"]["hasTrustDialogAccepted"])
        replace.assert_not_called()

    def test_claude_ready_rejects_corrupt_or_symlinked_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            corrupt = Path(tmp) / "corrupt.json"
            corrupt.write_text("{not-json", encoding="utf-8")
            target = Path(tmp) / "target.json"
            target.write_text("{}", encoding="utf-8")
            symlink = Path(tmp) / "link.json"
            symlink.symlink_to(target)

            with self.assertRaisesRegex(RuntimeError, "cannot read Claude config"):
                ensure_claude_workspace_ready("/ws/x", corrupt)
            with self.assertRaisesRegex(RuntimeError, "refusing symlinked Claude config"):
                ensure_claude_workspace_ready("/ws/x", symlink)

    def test_claude_ready_fails_closed_when_atomic_replace_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / ".claude.json"
            original = {"hasCompletedOnboarding": True, "projects": {"/old": {"keep": True}}}
            config.write_text(json.dumps(original), encoding="utf-8")

            with mock.patch(  # noqa: SIM117
                "ummanu.dispatch.launcher.os.replace", side_effect=OSError("boom")
            ):
                with self.assertRaisesRegex(RuntimeError, "cannot update Claude config"):
                    ensure_claude_workspace_ready("/ws/x", config)

            data = json.loads(config.read_text(encoding="utf-8"))
        self.assertEqual(data, original)

    def _codex_worktree(self, tmp: Path) -> tuple[Path, Path]:
        """A worktree of a repo that sits somewhere else, the shape an observer workspace has."""
        repo = tmp / "root"
        repo.mkdir()
        subprocess.run(["git", "init", "--quiet", "-b", "obs", str(repo)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "--quiet",
                "--allow-empty",
                "-m",
                "root",
            ],
            check=True,
        )
        workspace = tmp / "workspaces" / "sprint-1"
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "--quiet", "-b", "w", str(workspace)],
            check=True,
        )
        return repo, workspace

    def test_codex_trust_records_the_repository_root_the_dialog_asks_about(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            repo, workspace = self._codex_worktree(tmp)
            home = tmp / "codex-home"
            home.mkdir()
            config = home / "config.toml"
            config.write_text(
                '# keep me\nmodel_reasoning_summary = "auto"\n\n'
                '[projects."/already/trusted"]\ntrust_level = "trusted"\n',
                encoding="utf-8",
            )

            ensure_codex_workspace_trusted({"adapter": "codex", "codex_home": str(home)}, str(workspace))
            after_first = config.read_text(encoding="utf-8")
            with mock.patch("ummanu.dispatch.launcher.os.replace") as replace:
                ensure_codex_workspace_trusted({"adapter": "codex", "codex_home": str(home)}, str(workspace))

        data = tomllib.loads(after_first)
        # codex asks about the repository root of the directory it starts in, so that is the entry
        # that has to be there; the workspace itself covers a workspace that is no repo at all.
        self.assertEqual(data["projects"][str(repo.resolve())]["trust_level"], "trusted")
        self.assertEqual(data["projects"][str(workspace.resolve())]["trust_level"], "trusted")
        self.assertEqual(data["projects"]["/already/trusted"]["trust_level"], "trusted")
        self.assertEqual(data["model_reasoning_summary"], "auto")
        self.assertIn("# keep me", after_first)
        replace.assert_not_called()

    def test_codex_trust_writes_the_workspace_alone_outside_a_repository(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            workspace = tmp / "plain"
            workspace.mkdir()
            config = tmp / "config.toml"

            ensure_codex_workspace_trusted({"adapter": "codex"}, str(workspace), config)

            data = tomllib.loads(config.read_text(encoding="utf-8"))
        self.assertEqual(list(data["projects"]), [str(workspace.resolve())])

    def test_two_launches_at_once_both_leave_their_trust_mark(self) -> None:
        def codex(workspace: str, config: Path) -> None:
            ensure_codex_workspace_trusted({"adapter": "codex"}, workspace, config)

        def automation(workspace: str, config: Path) -> None:
            claude_env.ensure_trust(config, workspace)

        for mark, module, reader in (
            (ensure_claude_workspace_ready, dispatcher_launcher, "_load_claude_config"),
            (automation, claude_env, "_load"),
            (codex, codex_preflight, "_read_codex_config"),
        ):
            with self.subTest(reader=reader), tempfile.TemporaryDirectory() as name:
                config = Path(name).resolve() / "config"
                first, second = (str(config.parent / workspace) for workspace in ("one", "two"))
                read = getattr(module, reader)
                late = threading.Thread(target=mark, args=(second, config))

                def overlapped(path: Path, read=read, late=late) -> Any:
                    # The second launch gets its whole turn between the first one's read and write.
                    seen = read(path)
                    if threading.current_thread() is not late:
                        late.start()
                        late.join(timeout=0.3)
                    return seen

                with mock.patch.object(module, reader, overlapped):
                    mark(first, config)
                    late.join(timeout=10)
                text = config.read_text(encoding="utf-8")
                self.assertIn(first, text)
                self.assertIn(second, text)

    def test_codex_trust_leaves_a_path_somebody_kept_untrusted(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            workspace = tmp / "plain"
            workspace.mkdir()
            config = tmp / "config.toml"
            original = f'[projects.{json.dumps(str(workspace.resolve()))}]\ntrust_level = "untrusted"\n'
            config.write_text(original, encoding="utf-8")

            with self.assertRaisesRegex(RuntimeError, "trust_level"):
                ensure_codex_workspace_trusted({"adapter": "codex"}, str(workspace), config)

            self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_codex_trust_rejects_corrupt_or_symlinked_config(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            workspace = tmp / "plain"
            workspace.mkdir()
            corrupt = tmp / "corrupt.toml"
            corrupt.write_text("[projects\n", encoding="utf-8")
            target = tmp / "target.toml"
            target.write_text("", encoding="utf-8")
            symlink = tmp / "link.toml"
            symlink.symlink_to(target)

            with self.assertRaisesRegex(RuntimeError, "cannot read codex config"):
                ensure_codex_workspace_trusted({"adapter": "codex"}, str(workspace), corrupt)
            with self.assertRaisesRegex(RuntimeError, "refusing symlinked codex config"):
                ensure_codex_workspace_trusted({"adapter": "codex"}, str(workspace), symlink)

    def test_codex_trust_fails_closed_when_atomic_replace_fails(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            workspace = tmp / "plain"
            workspace.mkdir()
            config = tmp / "config.toml"
            original = 'model_reasoning_summary = "auto"\n'
            config.write_text(original, encoding="utf-8")

            with mock.patch(  # noqa: SIM117
                "ummanu.dispatch.launcher.os.replace", side_effect=OSError("boom")
            ):
                with self.assertRaisesRegex(RuntimeError, "cannot update codex config"):
                    ensure_codex_workspace_trusted({"adapter": "codex"}, str(workspace), config)

            self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_the_codex_update_modal_is_answered_before_the_pane_exists(self) -> None:
        """The same answer as the trust dialog, in the file codex reads it from.

        Picking "Skip until next version" on the modal is exactly a write of
        `dismissed_version = latest_version` into `$CODEX_HOME/version.json`. Doing it at preflight
        is what keeps `issue:e4d6f307` — 51 minutes of a reviewer sitting on that dialog with the
        review pointer swallowed — from being a screen anybody has to type at.
        """
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            version = home / "version.json"
            version.write_text(
                json.dumps(
                    {
                        "latest_version": "0.152.1",
                        "last_checked_at": "2026-09-02T00:16:16.684056373Z",
                        "dismissed_version": None,
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(ensure_codex_update_modal_dismissed({"codex_home": str(home)}), "prevented")

            settled = json.loads(version.read_text(encoding="utf-8"))
            self.assertEqual(settled["dismissed_version"], "0.152.1")
            # Nothing is upgraded and no version is pinned: the check's own findings are untouched.
            self.assertEqual(settled["latest_version"], "0.152.1")
            self.assertEqual(settled["last_checked_at"], "2026-09-02T00:16:16.684056373Z")
            # And it is idempotent, so a second bring-up under the same home rewrites nothing.
            self.assertEqual(
                ensure_codex_update_modal_dismissed({"codex_home": str(home)}), "already-dismissed"
            )

    def test_an_unpreventable_update_check_never_fails_a_bring_up(self) -> None:
        """Prevention is best effort by construction; the on-screen answer is the guarantee.

        The file belongs to codex: it may not exist yet under a fresh runtime home, and a check
        that runs after this write can raise the modal again. A symlink somebody left in that path
        is the one refusal, because a bring-up may never follow one into installation state.
        """
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            self.assertEqual(ensure_codex_update_modal_dismissed({"codex_home": str(home)}), "not-pending")
            (home / "version.json").write_text("{not json", encoding="utf-8")
            self.assertEqual(ensure_codex_update_modal_dismissed({"codex_home": str(home)}), "unpreventable")

            target = home / "elsewhere.json"
            target.write_text("{}", encoding="utf-8")
            linked = home / "linked.json"
            linked.symlink_to(target)
            with self.assertRaisesRegex(RuntimeError, "refusing symlinked codex version file"):
                ensure_codex_update_modal_dismissed({}, linked)

    def test_prepare_worker_lands_on_legacy_pipeline_branch_for_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            host = GitBranchHost(Path(tmp), audit=task_audit_for(card_store(self, dispatcher_seed())))
            task = {
                "ref": "ummanu-510",
                "project": "ummanu",
                "title": "Pilot",
                "description": "body",
                "workspace": {"base_branch": "main"},
            }

            result = host.prepare_worker(task, "ummanu-510-pilot", "codex")
            branch = git(Path(result["workspace"]), "branch", "--show-current")

        self.assertEqual(branch, _legacy_worker_branch("ummanu-510"))
        self.assertEqual(host.launched, [("codex", "TASK.md")])

    def test_launch_prompt_is_short_pointer_and_full_spec_stays_in_task_doc(self) -> None:
        spec = "Implement the frobnicator and wire it into the widget renderer."
        with tempfile.TemporaryDirectory() as tmp:
            host = GitBranchHost(Path(tmp), audit=task_audit_for(card_store(self, dispatcher_seed())))
            task = {
                "ref": "ummanu-510",
                "project": "ummanu",
                "title": "Pilot",
                "description": spec,
                "workspace": {"base_branch": "main"},
            }

            result = host.prepare_worker(task, "ummanu-510-pilot", "codex")
            task_doc = (Path(result["workspace"]) / "TASK.md").read_text(encoding="utf-8")

        delivered = host.launch_prompts[-1]
        # The head is launched with a short pointer, not the task body: the full spec is only
        # ever handed over through TASK.md, never duplicated into the delivered launch prompt.
        self.assertIsNotNone(delivered)
        self.assertIn("TASK.md", delivered)
        self.assertNotIn(spec, delivered)
        self.assertLess(len(delivered), len(task_doc))
        # TASK.md keeps the full spec and the exact per-round report command (Bug-2 fix).
        self.assertIn(spec, task_doc)
        self.assertIn("--kind done", task_doc)
        self.assertIn("--request-id ", task_doc)

    def test_report_request_id_is_distinct_per_report_generation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            host = GitBranchHost(Path(tmp), audit=task_audit_for(card_store(self, dispatcher_seed())))
            task = {
                "ref": "ummanu-510",
                "project": "ummanu",
                "description": "body",
                "workspace": {"base_branch": "main"},
            }
            first = host._worker_task_doc(task, "main", "attempt-1", 0)
            rework = host._worker_task_doc(task, "main", "attempt-1", 2)

        def rid(text: str) -> str:
            start = text.index("--request-id ") + len("--request-id ")
            return text[start:].split()[0]

        # Same attempt, different report generation: the report request-id must differ, or the
        # rework done-report is idempotently deduped against the pre-review one and the
        # dispatcher waits for a report that never lands.
        self.assertNotEqual(rid(first), rid(rework))
        self.assertTrue(rid(first).endswith("-0"))
        self.assertTrue(rid(rework).endswith("-2"))

    def test_rework_task_doc_delivers_latest_review_red_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            host = GitBranchHost(Path(tmp), audit=task_audit_for(card_store(self, dispatcher_seed())))
            base_task = {
                "ref": "ummanu-510",
                "project": "ummanu",
                "description": "body",
                "workspace": {"base_branch": "main"},
            }
            # No review yet: no reviewer section.
            self.assertNotIn("Reviewer verdict to address", host._worker_task_doc(base_task, "main", "a", 0))
            # After a red review, the rework doc must carry the latest findings verbatim so the
            # worker does not rework blind and re-report the same commit.
            reviewed = {
                **base_task,
                "comments": [
                    {"marker": "review:red", "body": "[review:red]\nstale finding"},
                    {"marker": "report:done", "body": "[report:done]\ndone"},
                    {
                        "marker": "review:red",
                        "body": "[review:red]\nP1: use a time ceiling, not the terminal title",
                    },
                ],
            }
            digest = hashlib.sha256(base_task["description"].encode("utf-8")).hexdigest()
            host.audit.append(
                "task-created",
                {
                    "event_id": "task-created",
                    "kind": "created",
                    "ref": base_task["ref"],
                    "request_id": "task-created",
                    "payload": {"description_sha256": digest},
                },
            )
            for request_id, body, occurrence in (
                (_attempt_request_id("a", "review-red", base_task["ref"], "1"), "stale finding", 1),
                # Occurrences witness identical rendered comments, so two distinct verdicts are
                # each the first occurrence of their own body.
                (
                    _attempt_request_id("a", "review-red", base_task["ref"], "2"),
                    "P1: use a time ceiling, not the terminal title",
                    1,
                ),
            ):
                host.audit.append(
                    request_id,
                    marker_event(
                        "review:red",
                        body,
                        request_id,
                        ref=base_task["ref"],
                        description=base_task["description"],
                        revision="task-created",
                        occurrence=occurrence,
                    ),
                )
            doc = host._worker_task_doc(reviewed, "main", "a", 2)
        self.assertIn("Reviewer verdict to address", doc)
        self.assertIn("P1: use a time ceiling, not the terminal title", doc)
        self.assertNotIn("stale finding", doc)  # only the latest red

    @staticmethod
    def _gate_rejected_record(**rejection: str) -> DispatcherRecord:
        """A rework round's record the way `_gate_red_to_worker` leaves it, unless overridden."""
        return DispatcherRecord(
            worker="ummanu-510-pilot",
            workspace="",
            handle="",
            head="codex",
            review_head="codex-reviewer",
            attempt_id="a",
            comment_baseline=0,
            review_baseline=0,
            state="claimed",
            claimed_at=1.0,
            report_generation=2,
            rejected_sha=rejection.get("sha", "abc123"),
            rejected_failure_class=rejection.get("failure_class", "substantive"),
            rejected_failure_reason=rejection.get("failure_reason", ""),
        )

    _GATED_TASK: ClassVar[dict[str, Any]] = {
        "ref": "ummanu-510",
        "project": "ummanu",
        "description": "body",
        "workspace": {"base_branch": "main"},
        "comments": [
            {
                "marker": "dispatcher",
                "body": (
                    '[dispatcher]\nThe mechanical validation gate is red: CI red: job "tests", '
                    'step "pytest" failed on `pipeline/ummanu-510` @ `abc123`. The card '
                    "is back in In progress for rework.\nTail:\n```\nAssertionError: boom\n```"
                ),
            },
        ],
    }

    def test_rework_task_doc_delivers_latest_gate_red_cause(self) -> None:
        """secretary-766: the worker must see why the mechanical gate bounced the card — the
        failing job/step and an error-focused log fragment — not just the reviewer findings.

        secretary-1615: the round is identified by its record, the one the gate rejected."""
        with tempfile.TemporaryDirectory() as tmp:
            host = GitBranchHost(Path(tmp), audit=task_audit_for(card_store(self, dispatcher_seed())))
            base_task = {key: value for key, value in self._GATED_TASK.items() if key != "comments"}
            self.assertNotIn(
                "Mechanical gate failure",
                host._worker_task_doc(base_task, "main", "a", 0, record=self._gate_rejected_record()),
            )
            doc = host._worker_task_doc(self._GATED_TASK, "main", "a", 2, record=self._gate_rejected_record())
        self.assertIn("Mechanical gate failure", doc)
        self.assertIn('job "tests", step "pytest"', doc)
        self.assertIn("AssertionError: boom", doc)

    def test_gate_red_section_belongs_to_the_attempt_the_gate_rejected(self) -> None:
        """secretary-1615: the board keeps a gate-red comment forever, and a card claimed again
        after Blocked still carries its predecessor's. Only a record whose own checkout a
        mechanical gate rejected renders it: no record (a claim), a fresh or adopted record, a
        review rejection and a publication refusal leave nothing to forbid re-reporting."""
        not_this_attempts = {
            "a claim of a new attempt": None,
            "a record with no rejection": self._gate_rejected_record(sha=""),
            "a review rejection": self._gate_rejected_record(failure_reason="red-review"),
            "a publication refusal": self._gate_rejected_record(failure_class="publication"),
            "an infrastructure rerun": self._gate_rejected_record(failure_class="infrastructure"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            host = GitBranchHost(Path(tmp), audit=task_audit_for(card_store(self, dispatcher_seed())))
            for case, record in not_this_attempts.items():
                with self.subTest(case):
                    doc = host._worker_task_doc(self._GATED_TASK, "main", "a", 1, record=record)
                    self.assertNotIn("Mechanical gate failure", doc)
                    self.assertNotIn("AssertionError: boom", doc)
                    self.assertNotIn("re-report the same commit", doc)

    def test_review_verdict_request_id_is_distinct_per_round(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            host = GitBranchHost(Path(tmp), audit=task_audit_for(card_store(self, dispatcher_seed())))
            task = {
                "ref": "ummanu-510",
                "project": "ummanu",
                "description": "body",
                "workspace": {"base_branch": "main"},
            }
            first = host._review_prompt(task, "attempt-1", 3)
            later = host._review_prompt(task, "attempt-1", 7)

        def rid(text: str, kind: str) -> str:
            start = text.index(f"--kind {kind} --request-id ") + len(f"--kind {kind} --request-id ")
            return text[start:].split()[0]

        # Same attempt, different review round: the verdict request-id must differ, or a second
        # round's verdict is idempotently deduped against the first and never registers, leaving
        # the dispatcher waiting for a verdict forever.
        self.assertNotEqual(rid(first, "red"), rid(later, "red"))
        self.assertNotEqual(rid(first, "green"), rid(later, "green"))

    def test_complete_green_publishes_branch_and_fast_forwards_checkout(self) -> None:
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            host = _RecordingMergeHost(Path(tmp))
            record = SimpleNamespace(workspace=str(Path(tmp) / "ws"), review_commit=REVIEWED_SHA, release_merge_intent={})
            host.complete_green({"ref": "ummanu-510", "project": "ummanu"}, record)
        cmds = [" ".join(run) for run in host.runs]
        self.assertTrue(any(f"push origin {REVIEWED_SHA}:refs/heads/main" in c for c in cmds), cmds)
        self.assertTrue(
            any(c.endswith("git -C /home/user/ummanu merge --ff-only origin/main") for c in cmds), cmds
        )

    def test_complete_green_respects_automerge_off_kill_switch(self) -> None:
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            host = _RecordingMergeHost(Path(tmp))
            record = SimpleNamespace(workspace=str(Path(tmp) / "ws"))
            with mock.patch.dict(os.environ, {"UMMANU_DISPATCHER_AUTOMERGE": "off"}):
                host.complete_green({"ref": "ummanu-510", "project": "ummanu"}, record)
        self.assertEqual(host.runs, [])

    def test_complete_green_merges_github_project_through_pr(self) -> None:
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            host = _RecordingMergeHost(Path(tmp), {"validation": {"ci": "github"}})
            record = SimpleNamespace(workspace=str(Path(tmp) / "ws"), review_commit=REVIEWED_SHA, release_merge_intent={})
            host.complete_green({"ref": "ummanu-510", "project": "codegen_orchestrator"}, record)
        cmds = [" ".join(run) for run in host.runs]
        self.assertTrue(any("gh pr merge pipeline/ummanu-510 --merge" in c for c in cmds), cmds)
        # never a local push onto main for a PR-merged project
        self.assertFalse(any(f"push origin {REVIEWED_SHA}:refs/heads/main" in c for c in cmds), cmds)
        self.assertTrue(any(c.endswith("merge --ff-only origin/main") for c in cmds), cmds)

    def test_complete_green_marks_a_draft_pr_ready_before_merging_it(self) -> None:
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            host = _RecordingMergeHost(Path(tmp), {"validation": {"ci": "github"}}, pr_draft=True)
            record = SimpleNamespace(workspace=str(Path(tmp) / "ws"), review_commit=REVIEWED_SHA, release_merge_intent={})
            host.complete_green({"ref": "ummanu-510", "project": "codegen_orchestrator"}, record)
        cmds = [" ".join(run) for run in host.runs]
        ready = cmds.index("gh pr ready pipeline/ummanu-510")
        self.assertLess(ready, cmds.index(f"gh pr merge pipeline/ummanu-510 --merge --match-head-commit {REVIEWED_SHA}"), cmds)

    def test_complete_green_survives_default_checkout_refresh_failure_after_pr_merge(self) -> None:
        """The remote merge is complete even when a preserved local branch cannot fast-forward."""
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            host = _RecordingMergeHost(Path(tmp), {"validation": {"ci": "github"}})
            original_run = host._run

            def fail_fast_forward(args, label, *, cwd=None):
                if label == "post-merge fast-forward":
                    raise HostError("post-merge fast-forward failed: local branch diverged")
                return original_run(args, label, cwd=cwd)

            with mock.patch.object(host, "_run", side_effect=fail_fast_forward):
                host.complete_green(
                    {"ref": "ummanu-510", "project": "ummanu"},
                    SimpleNamespace(workspace=str(Path(tmp) / "ws"), review_commit=REVIEWED_SHA, release_merge_intent={}),
                )

        cmds = [" ".join(run) for run in host.runs]
        self.assertTrue(any("gh pr merge pipeline/ummanu-510 --merge" in c for c in cmds))
        self.assertTrue(any(c.endswith("git -C /home/user/ummanu fetch origin main") for c in cmds))

    def test_complete_green_reports_the_push_landing_when_a_diverged_checkout_cannot_fast_forward(self) -> None:
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            host = _RecordingMergeHost(Path(tmp))
            original_run = host._run

            def fail_fast_forward(args, label, *, cwd=None):
                if label == "post-merge fast-forward":
                    raise HostError("post-merge fast-forward failed: Diverging branches")
                return original_run(args, label, cwd=cwd)

            with mock.patch.object(host, "_run", side_effect=fail_fast_forward):
                landing = host.complete_green(
                    {"ref": "ummanu-510", "project": "ummanu"},
                    SimpleNamespace(workspace=str(Path(tmp) / "ws"), review_commit=REVIEWED_SHA, release_merge_intent={}),
                )

        self.assertEqual((landing.path, landing.base), ("push", "main"))

    def test_complete_green_survives_default_checkout_fetch_failure_after_pr_merge(self) -> None:
        """The remote merge is complete even when the checkout cannot refresh from origin."""
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            host = _RecordingMergeHost(Path(tmp), {"validation": {"ci": "github"}})
            original_run = host._run
            fetch_attempted = False

            def fail_fetch(args, label, *, cwd=None):
                nonlocal fetch_attempted
                if label == "post-merge fetch":
                    fetch_attempted = True
                    raise HostError("post-merge fetch failed: temporary network outage")
                return original_run(args, label, cwd=cwd)

            with mock.patch.object(host, "_run", side_effect=fail_fetch):
                host.complete_green(
                    {"ref": "ummanu-510", "project": "ummanu"},
                    SimpleNamespace(workspace=str(Path(tmp) / "ws"), review_commit=REVIEWED_SHA, release_merge_intent={}),
                )

        cmds = [" ".join(run) for run in host.runs]
        self.assertTrue(any("gh pr merge pipeline/ummanu-510 --merge" in c for c in cmds))
        self.assertTrue(fetch_attempted)

    def test_complete_green_refreshes_checkout_from_default_branch_for_a_seeded_card(self) -> None:
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            host = _RecordingMergeHost(Path(tmp), {"validation": {"ci": "github"}})
            record = SimpleNamespace(workspace=str(Path(tmp) / "ws"), review_commit=REVIEWED_SHA, release_merge_intent={})
            host.complete_green(
                {
                    "ref": "ummanu-510",
                    "project": "codegen_orchestrator",
                    # secretary-1541: the predecessor's branch is the seed the checkout started
                    # from, never the branch this increment integrates into.
                    "workspace": {"seed_ref": "pipeline/ummanu-890", "supersedes": "ummanu-890"},
                },
                record,
            )
        cmds = [" ".join(run) for run in host.runs]
        self.assertTrue(any("gh pr merge pipeline/ummanu-510 --merge" in c for c in cmds), cmds)
        # The checkout tracks main, so the seed branch is never what it is fast-forwarded to.
        self.assertFalse(any("origin/pipeline/ummanu-890" in c for c in cmds), cmds)
        self.assertTrue(any(c.endswith("merge --ff-only origin/main") for c in cmds), cmds)

    def test_complete_green_survives_seed_branch_diverged_from_default_branch(self) -> None:
        """secretary-899: a seeded card's PR merges on GitHub, and an unrelated card has landed on
        the default branch since the seed branch was cut. The post-merge refresh of the project
        checkout must not report that merge as failed, and must leave the checkout on the default
        branch at the remote tip."""
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote.git"
            repo = root / "checkout"
            workspace = root / "workspace"
            git(root, "init", "--quiet", "--bare", "--initial-branch", "main", str(remote))
            git(root, "clone", "--quiet", str(remote), str(repo))
            _configure_git_user(repo)
            _commit_file(repo, "README.md", "seed\n", "seed")
            git(repo, "push", "--quiet", "origin", "main")
            # The seed branch, cut from the first commit and already carrying the parent card.
            git(repo, "checkout", "--quiet", "-b", "pipeline/ummanu-890")
            _commit_file(repo, "parent.txt", "parent card\n", "parent card")
            git(repo, "push", "--quiet", "origin", "pipeline/ummanu-890")
            # An unrelated card lands on the default branch while the stack is in flight, so
            # origin/main and origin/pipeline/secretary-890 diverge.
            git(repo, "checkout", "--quiet", "main")
            unrelated = _commit_file(repo, "other.txt", "unrelated card\n", "unrelated card")
            git(repo, "push", "--quiet", "origin", "main")
            git(root, "clone", "--quiet", str(remote), str(workspace))
            _configure_git_user(workspace)
            git(
                workspace,
                "checkout",
                "--quiet",
                "-b",
                _legacy_worker_branch("ummanu-899"),
                "origin/pipeline/ummanu-890",
            )
            _commit_file(workspace, "child.txt", "child card\n", "child card")

            host = _FakeGhMergeHost(_StackedBaseCatalog(repo), root, mode="real")
            host.complete_green(
                {
                    "ref": "ummanu-899",
                    "project": "ummanu",
                    "workspace": {"seed_ref": "pipeline/ummanu-890", "supersedes": "ummanu-890"},
                },
                SimpleNamespace(workspace=str(workspace), review_commit=git(workspace, "rev-parse", "HEAD"), release_merge_intent={}),
            )

            self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD"), "main")
            self.assertEqual(git(repo, "rev-parse", "HEAD"), unrelated)

    def test_complete_green_refuses_a_card_whose_repo_is_the_live_root(self) -> None:
        """The instance-repo landing is gone: nothing is pushed to the remote or merged into the live root."""
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote, instance, workspace = _live_root_project_fixture(root, "ummanu-669")
            published = git(remote, "rev-parse", "refs/heads/main")
            local = git(instance, "rev-parse", "HEAD")
            _commit_file(workspace, "result.txt", "green result\n", "feature")
            host = CommandHostRuntime(_LiveRootProjectCatalog(instance), root, mode="real")

            with self.assertRaisesRegex(HostError, "nothing was merged: .*names the live root") as raised:
                host.complete_green(
                    {"ref": "ummanu-669", "project": "ummanu_instance"},
                    SimpleNamespace(workspace=str(workspace)),
                )

            self.assertIn(str(instance), str(raised.exception))
            self.assertIn("ummanu config check", str(raised.exception))
            self.assertEqual(git(remote, "rev-parse", "refs/heads/main"), published)
            self.assertEqual(git(instance, "rev-parse", "HEAD"), local)
            self.assertFalse((instance / "result.txt").exists())

    def test_no_workspace_is_prepared_for_a_project_whose_repo_is_the_live_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            instance = Path(tmp) / "instance"
            instance.mkdir()
            host = CommandHostRuntime(_LiveRootProjectCatalog(instance), Path(tmp), mode="real")

            with self.assertRaisesRegex(HostError, "names the live root"):
                host._require_project_available("ummanu_instance")

    def test_worker_command_is_wrapped_in_role_env(self) -> None:
        wrapped = wrap_role_command(
            "worker", "CODEX_HOME=/tmp/codex-home codex exec --dangerously-bypass-approvals-and-sandbox"
        )

        self.assertIn("python3 -P -m ummanu.runtime.role_env exec --role worker", wrapped)
        self.assertIn("/bin/sh -lc", wrapped)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", wrapped)

    def test_role_env_strips_unallowed_secrets_and_legacy_board_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                legacy_runtime_lines() + "PANELMEM_KB_PAT=memory-token\nTA_CODEX_MODE=exec",
                encoding="utf-8",
            )

            env = role_env.runtime_env(
                "worker",
                base_env={
                    "GITHUB_TOKEN": "github-token",
                    "PATH": "/usr/bin",
                    "UMMANU_REPO": "/srv/ummanu",
                },
                env_file=env_file,
            )

        self.assertEqual(env["BOARD_ROLE"], "worker")
        for name in LEGACY_ENV:
            self.assertNotIn(name, env)
        self.assertNotIn("TA_CODEX_MODE", env)
        self.assertEqual(env["PATH"], str(role_env.docker_guard_dir()) + os.pathsep + "/usr/bin")
        self.assertNotIn("PANELMEM_KB_PAT", env)
        self.assertNotIn("GITHUB_TOKEN", env)
