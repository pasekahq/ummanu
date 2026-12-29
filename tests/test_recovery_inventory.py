from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.head_registry import write_installed_pair
from tests.retired_board import LEGACY_ENV, LEGACY_SECRET_IDS, LEGACY_VALUES
from ummanu.checkpoint import checkpoint_snapshot
from ummanu.cli import _recovery_findings, main
from ummanu.config import validate_instance
from ummanu.head_health import HeadReadiness
from ummanu.host import CollectResult, HostInventory
from ummanu.infra.recovery_inventory import collect_recovery_inventory
from ummanu.secret_store import initialize_store, key_path, set_secret
from ummanu.secret_words import RECOVERY_WORDS
from ummanu.status import collect_status

REGISTRY = """resources:
  never-used:
    account: spare
    probe: 'false'
  used:
    account: primary
    probe: 'true'
profiles:
  worker:
    resource: used
    adapter: codex
    fallback: []
role_defaults:
  new_card: worker
"""


def git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True)


def snapshot_repo(root: Path) -> Path:
    """The default place of the bare repository the checkpoint publishes, for `fixture(root)`."""
    return root / "data" / "backup" / "instance.git"


class RecoveryInventoryTests(unittest.TestCase):
    def fixture(self, root: Path, recorded: dict | None = None) -> tuple[Path, object]:
        """A supported installation: a plain live root and its bare snapshot repository."""
        instance = root / "instance"
        data = root / "data"
        instance.mkdir()
        (instance / "instance.yaml").write_text(
            f"version: 1\nname: test\ndata_dir: {data}\noffsite:\n  instance_remote: https://github.com/example/instance.git\n",
            encoding="utf-8",
        )
        published = snapshot_repo(root)
        published.mkdir(parents=True)
        git(published, "init", "--quiet", "--bare")
        git(published, "remote", "add", "origin", "https://github.com/example/instance.git")
        write_installed_pair(instance, REGISTRY)
        if recorded is not None:
            health = data / "dispatcher" / "resource_health.json"
            health.parent.mkdir(parents=True, exist_ok=True)
            health.write_text(json.dumps(recorded), encoding="utf-8")
        return instance, validate_instance(instance)

    def test_every_installed_resource_is_visible_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, report = self.fixture(Path(tmp))
            snapshot = collect_recovery_inventory(report, inspect_live=False, checkpoint={})

        self.assertEqual([row["resource"] for row in snapshot["resources"]], ["never-used", "used"])
        never = snapshot["resources"][0]
        self.assertEqual(never["profiles"], [])
        self.assertEqual(never["state"], "unknown")
        self.assertEqual(never["source"], "unavailable")

    def test_fresh_cache_is_reused_and_stale_offline_is_explicit(self) -> None:
        now = time.time()
        recorded = {
            "used": {
                "status": "ready", "reason": "cached green", "checked_at": now,
                "model_limits": {"opus": {"reason": "spent", "checked_at": now, "until": 4102444800.0}},
            },
            "never-used": {"status": "ready", "reason": "old green", "checked_at": now - 1000},
        }
        with tempfile.TemporaryDirectory() as tmp:
            _, report = self.fixture(Path(tmp), recorded)
            with mock.patch("ummanu.infra.recovery_inventory.run_probe") as probe:
                snapshot = collect_recovery_inventory(report, inspect_live=False, now=now, checkpoint={})

        probe.assert_not_called()
        rows = {row["resource"]: row for row in snapshot["resources"]}
        self.assertEqual(rows["used"]["source"], "dispatcher-cache")
        self.assertEqual(rows["used"]["state"], "ready")
        self.assertEqual(rows["used"]["reason"], "cached green; opus is held until 2100-01-01T00:00Z")
        self.assertEqual(rows["never-used"]["state"], "stale")
        self.assertEqual(rows["never-used"]["observed_state"], "ready")

    def test_stale_cache_is_reprobed_online_without_writing_cache(self) -> None:
        now = time.time()
        recorded = {"used": {"status": "ready", "reason": "old", "checked_at": now - 1000}}
        with tempfile.TemporaryDirectory() as tmp:
            instance, report = self.fixture(Path(tmp), recorded)
            health = report.data_dir / "dispatcher" / "resource_health.json"
            before = health.read_bytes()
            with mock.patch(
                "ummanu.infra.recovery_inventory.run_probe",
                side_effect=lambda resource, probe, stamp: HeadReadiness(
                    resource, "unauthenticated", "login required", stamp
                ),
            ):
                snapshot = collect_recovery_inventory(report, inspect_live=True, now=now, checkpoint={})
            self.assertEqual(before, health.read_bytes())
            self.assertFalse((instance / "state").exists())

        rows = {row["resource"]: row for row in snapshot["resources"]}
        self.assertEqual(rows["used"]["state"], "unauthenticated")
        self.assertEqual(rows["used"]["source"], "live-read-only-probe")

    def test_online_status_keeps_resource_readiness_metadata_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, report = self.fixture(Path(tmp))
            inventory = HostInventory(units=set(), unit_states={})
            with (
                mock.patch("ummanu.status.LiveHostSource.collect", return_value=CollectResult(inventory)),
                mock.patch("ummanu.infra.recovery_inventory.run_probe") as probe,
            ):
                snapshot = collect_status(report)

        probe.assert_not_called()
        self.assertTrue(snapshot["recovery"]["resources"])
        self.assertTrue(all(row["source"] == "unavailable" for row in snapshot["recovery"]["resources"]))

    def test_managed_readiness_and_old_push_failure_remain_independent(self) -> None:
        checkpoint = {
            "push_status": "failed",
            "push_reason": "earlier credential was missing",
            "last_push_at": "2026-09-04T20:00:00Z",
            "credential": {
                "state": "managed-ready",
                "source": "encrypted-store",
                "reason": "",
                "last_verified_at": "2026-09-04T23:30:54Z",
                "last_verified_age_minutes": 3,
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            _, report = self.fixture(Path(tmp))
            snapshot = collect_recovery_inventory(report, inspect_live=False, checkpoint=checkpoint)

        consumer = snapshot["credential_consumers"][0]
        self.assertEqual(consumer["state"], "managed-ready")
        self.assertEqual(consumer["reason"], "")
        self.assertEqual(checkpoint["push_status"], "failed")
        self.assertNotIn("earlier credential was missing", consumer["reason"])

    def test_absent_consumer_reason_is_distinct_from_a_healthy_empty_reason(self) -> None:
        checkpoint = {"credential": {"state": "unknown"}}
        now = time.time()
        recorded = {"used": {"status": "ready", "reason": "", "checked_at": now}}
        with tempfile.TemporaryDirectory() as tmp:
            _, report = self.fixture(Path(tmp), recorded)
            snapshot = collect_recovery_inventory(report, inspect_live=False, now=now, checkpoint=checkpoint)

        consumers = {row["consumer"]: row for row in snapshot["credential_consumers"]}
        self.assertEqual(
            consumers["checkpoint-github"]["reason"],
            "checkpoint credential has not been inspected",
        )
        self.assertEqual(consumers["provider-login:used"]["reason"], "")

    def test_git_bypass_is_metadata_only_and_actionable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, report = self.fixture(Path(tmp))
            git(
                snapshot_repo(Path(tmp)),
                "config",
                "url.https://credential@example.invalid/.insteadOf",
                "https://github.com/",
            )
            snapshot = collect_recovery_inventory(report, inspect_live=False, checkpoint={})

        row = next(row for row in snapshot["bypasses"] if row["kind"] == "insteadOf")
        self.assertEqual(row["configuration_scope"], "repository")
        self.assertEqual(row["configuration_key"], "url.*.insteadOf")
        self.assertNotIn("credential", json.dumps(row))
        self.assertFalse(row["supported"])
        self.assertTrue(row["supported_next_action"])

    def test_local_checkpoint_remote_is_not_an_authentication_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, report = self.fixture(Path(tmp))
            git(snapshot_repo(Path(tmp)), "remote", "set-url", "origin", str(Path(tmp) / "checkpoint.git"))
            snapshot = collect_recovery_inventory(report, inspect_live=False, checkpoint={})

        self.assertFalse(any(row.get("kind") == "manual-transport" for row in snapshot["bypasses"]))

    def test_applicable_rewrite_is_visible_for_a_local_checkpoint_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, report = self.fixture(Path(tmp))
            local = str(Path(tmp) / "checkpoint.git")
            git(snapshot_repo(Path(tmp)), "remote", "set-url", "origin", local)
            git(snapshot_repo(Path(tmp)), "config", "url.https://example.invalid/.insteadOf", local)
            snapshot = collect_recovery_inventory(report, inspect_live=False, checkpoint={})

        self.assertTrue(any(row.get("kind") == "insteadOf" for row in snapshot["bypasses"]))
        self.assertFalse(any(row.get("kind") == "manual-transport" for row in snapshot["bypasses"]))

    def test_instead_of_bypass_does_not_replace_managed_readiness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            instance, _ = self.fixture(Path(tmp))
            initialize_store(instance, phrase=" ".join(RECOVERY_WORDS[:16]), actor="tester")
            set_secret(
                instance,
                secret_id="github.checkpoint-token",
                value=b"fixture-checkpoint-token",
                scope="installation",
                purpose="checkpoint",
                actor="tester",
            )
            git(
                snapshot_repo(Path(tmp)),
                "config",
                "url.ssh://git@example.invalid/.insteadOf",
                "https://github.com/",
            )
            credential = checkpoint_snapshot(instance)["credential"]

        self.assertEqual(credential["state"], "managed-ready")
        self.assertEqual(credential["source"], "encrypted-store")

    def test_matching_and_conflicting_runtime_overrides_are_distinct(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            instance, report = self.fixture(Path(tmp))
            with mock.patch.dict(
                os.environ,
                {
                    "UMMANU_INSTANCE": str(instance),
                    "UMMANU_RUNTIME_ENV_FILE": str(instance / "runtime.env"),
                },
                clear=False,
            ):
                matching = collect_recovery_inventory(report, inspect_live=False, checkpoint={})
            with mock.patch.dict(
                os.environ,
                {
                    "UMMANU_INSTANCE": str(instance),
                    "UMMANU_RUNTIME_ENV_FILE": str(instance / "elsewhere.env"),
                },
                clear=False,
            ):
                conflicting = collect_recovery_inventory(report, inspect_live=False, checkpoint={})

        match = next(row for row in matching["paths"] if row["capability"] == "runtime-env")
        conflict = next(row for row in conflicting["paths"] if row["capability"] == "runtime-env")
        self.assertEqual(match["state"], "supported")
        self.assertEqual(conflict["state"], "conflicting-override")

    def test_instance_and_pipeline_run_state_path_provenance_is_truthful(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            instance, report = self.fixture(root)
            workspaces = root / "workspaces"
            canonical = workspaces / "ummanu" / "pipeline" / "state" / "pipeline"
            bound = {"UMMANU_INSTANCE": str(instance), "UMMANU_WORKSPACES_ROOT": str(workspaces)}
            with mock.patch.dict(os.environ, bound, clear=True):
                declared = collect_recovery_inventory(report, inspect_live=False, checkpoint={})
            with mock.patch.dict(os.environ, {**bound, "UMMANU_PIPELINE_STATE_DIR": str(canonical)}, clear=True):
                matching = collect_recovery_inventory(report, inspect_live=False, checkpoint={})
            with mock.patch.dict(
                os.environ,
                {**bound, "UMMANU_PIPELINE_STATE_DIR": str(root / "other-state")},
                clear=True,
            ):
                conflicting = collect_recovery_inventory(report, inspect_live=False, checkpoint={})

        instance_row = next(row for row in declared["paths"] if row["capability"] == "instance")
        self.assertEqual(instance_row["source"], "declared-installation")
        run_declared = next(row for row in declared["paths"] if row["capability"] == "pipeline-run-state")
        run_matching = next(row for row in matching["paths"] if row["capability"] == "pipeline-run-state")
        run_conflicting = next(
            row for row in conflicting["paths"] if row["capability"] == "pipeline-run-state"
        )
        self.assertEqual(run_declared["source"], "declared-installation")
        self.assertEqual(run_matching["state"], "supported")
        self.assertEqual(run_matching["source"], "environment-override")
        self.assertEqual(run_conflicting["state"], "conflicting-override")

    def test_pipeline_run_state_action_names_the_variable_that_was_selected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            instance, report = self.fixture(root)
            bound = {"UMMANU_INSTANCE": str(instance), "UMMANU_WORKSPACES_ROOT": str(root / "workspaces")}
            actions = {}
            for name in ("UMMANU_PIPELINE_STATE_DIR", "TA_PIPELINE_STATE_DIR"):
                with mock.patch.dict(os.environ, {**bound, name: str(root / "other-state")}, clear=True):
                    inventory = collect_recovery_inventory(report, inspect_live=False, checkpoint={})
                row = next(row for row in inventory["paths"] if row["capability"] == "pipeline-run-state")
                actions[name] = row["supported_next_action"]

        self.assertEqual(
            actions,
            {
                name: f"remove {name} or make it match the declared workspaces-root contract"
                for name in ("UMMANU_PIPELINE_STATE_DIR", "TA_PIPELINE_STATE_DIR")
            },
        )

    def test_status_and_doctor_leave_recovery_inputs_unchanged_and_launch_no_heads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            instance, report = self.fixture(root)
            data = report.data_dir
            assert data is not None
            initialize_store(
                instance,
                phrase=" ".join(RECOVERY_WORDS[:16]),
                actor="read-only fixture",
            )
            dispatcher = data / "dispatcher"
            dispatcher.mkdir(parents=True, exist_ok=True)
            (dispatcher / "production-state.json").write_text(
                json.dumps({"records": {}, "checkpoint_push": {"status": "failed"}}),
                encoding="utf-8",
            )
            tasks = data / "tasks"
            tasks.mkdir(parents=True)
            (tasks / "audit.jsonl").write_text('{"event":"fixture"}\n', encoding="utf-8")
            runtime = instance / "runtime.env"
            runtime.write_text("FIXTURE=value\n", encoding="utf-8")
            watched = [instance, snapshot_repo(root), dispatcher, tasks]

            def snapshot() -> dict[str, bytes]:
                files: dict[str, bytes] = {}
                for target in watched:
                    paths = (
                        [target] if target.is_file() else sorted(p for p in target.rglob("*") if p.is_file())
                    )
                    for path in paths:
                        files[str(path)] = path.read_bytes()
                return files

            before_files = snapshot()
            bound_env = {
                "HOME": str(root / "home"),
                "UMMANU_INSTANCE": str(instance),
                "UMMANU_RUNTIME_ENV_FILE": str(runtime),
                "UMMANU_PIPELINE_STATE_DIR": str(root / "run-state"),
            }
            with (
                mock.patch.dict(os.environ, bound_env, clear=True),
                mock.patch("ummanu.infra.recovery_inventory.run_probe") as probe,
                mock.patch("ummanu.dispatch.host.CommandHostRuntime.prepare_worker") as worker,
                mock.patch("ummanu.dispatch.host.CommandHostRuntime.start_review") as reviewer,
                mock.patch("ummanu.dispatch.observer._launch_observer") as observer,
                mock.patch("ummanu.dispatch.observer_nudge._launch_observer") as replacement,
                mock.patch("builtins.print"),
            ):
                before_env = dict(os.environ)
                self.assertIn(main(["status", "--offline", "--instance", str(instance)]), (0, 1))
                self.assertIn(main(["doctor", "--offline", "--instance", str(instance)]), (0, 1))
                self.assertEqual(dict(os.environ), before_env)
                probe.assert_not_called()
                worker.assert_not_called()
                reviewer.assert_not_called()
                observer.assert_not_called()
                replacement.assert_not_called()

            self.assertEqual(snapshot(), before_files)

    def test_missing_materialization_and_locked_store_are_not_claimed_healthy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            instance, report = self.fixture(Path(tmp))
            initialize_store(instance, phrase=" ".join(RECOVERY_WORDS[:16]), actor="tester")
            set_secret(
                instance,
                secret_id="provider.token",
                value=b"fixture-provider-value",
                scope="installation",
                purpose="provider login",
                actor="tester",
                environment="PROVIDER_TOKEN",
                materialize={"target": "runtime-env"},
            )
            checkpoint = {
                "credential": {
                    "state": "locked/unverifiable",
                    "source": "none",
                    "reason": "installation key is unavailable",
                }
            }
            snapshot = collect_recovery_inventory(report, inspect_live=False, checkpoint=checkpoint)
            runtime = instance / "runtime.env"
            runtime.write_text("PROVIDER_TOKEN=fixture\n", encoding="utf-8")
            runtime.chmod(0o644)
            drifted = collect_recovery_inventory(report, inspect_live=False, checkpoint=checkpoint)

        self.assertEqual(snapshot["materializations"][0]["state"], "missing")
        self.assertEqual(drifted["materializations"][0]["state"], "drifted")
        self.assertEqual(snapshot["credential_consumers"][0]["state"], "locked/unverifiable")
        self.assertNotIn("equal", snapshot["credential_consumers"][0]["reason"])

    def test_legacy_board_catalog_entries_are_ordinary_entries_with_no_transport_row(self) -> None:
        """Nothing names the retired transport's ids: they add no bypass and no transport capability."""
        with tempfile.TemporaryDirectory() as tmp:
            instance, report = self.fixture(Path(tmp))
            initialize_store(instance, phrase=" ".join(RECOVERY_WORDS[:16]), actor="tester")
            for secret_id, environment, value in zip(LEGACY_SECRET_IDS, LEGACY_ENV, LEGACY_VALUES):
                set_secret(
                    instance,
                    secret_id=secret_id,
                    value=value.encode(),
                    scope="installation",
                    purpose="historic board configuration",
                    actor="tester",
                    environment=environment,
                )
            snapshot = collect_recovery_inventory(report, inspect_live=False, checkpoint={})

        text = json.dumps(snapshot)
        self.assertNotIn("transport", text)
        self.assertFalse([row for row in snapshot["bypasses"] if row.get("entry") in LEGACY_SECRET_IDS])

    def test_only_a_probe_that_reads_the_openrouter_file_expects_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            instance, report = self.fixture(root)
            with mock.patch.dict(os.environ, {"HOME": str(root / "home")}):
                without = collect_recovery_inventory(report, inspect_live=False, checkpoint={})
                write_installed_pair(
                    instance,
                    REGISTRY.replace(
                        "resources:\n",
                        "resources:\n  openrouter:\n    account: pooled\n"
                        "    probe: python3 -P -m ummanu.runtime.resource_probe --resource openrouter\n",
                    ),
                )
                expected = collect_recovery_inventory(report, inspect_live=False, checkpoint={})

        self.assertEqual(without["credential_files"], [])
        self.assertEqual(
            [(row["path"], row["expected_by"], row["state"]) for row in expected["credential_files"]],
            [(str(root / "home" / ".hermes" / ".env"), ["probe:openrouter"], "missing")],
        )

    def test_repeated_inventory_does_not_change_repository_or_dispatcher_cache(self) -> None:
        now = time.time()
        recorded = {"used": {"status": "ready", "reason": "cached", "checked_at": now}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, report = self.fixture(root, recorded)

            def files() -> dict[Path, bytes]:
                return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

            before = files()
            first = collect_recovery_inventory(report, inspect_live=False, now=now, checkpoint={})
            second = collect_recovery_inventory(report, inspect_live=False, now=now, checkpoint={})
            after = files()

        self.assertEqual(first, second)
        self.assertEqual(before, after)

    def test_doctor_names_a_missing_or_locked_checkpoint_credential(self) -> None:
        def findings(report) -> list[tuple[object, object]]:
            checkpoint = checkpoint_snapshot(report.instance_path.parent, data_dir=report.data_dir)
            recovery = collect_recovery_inventory(report, inspect_live=False, checkpoint=checkpoint)
            return [
                (row["code"], row["state"])
                for row in _recovery_findings(recovery)
                if row.get("consumer") == "checkpoint-github"
            ]

        with tempfile.TemporaryDirectory() as tmp:
            instance, report = self.fixture(Path(tmp))
            self.assertEqual(findings(report), [("credential_consumer", "missing/unavailable")])

            initialize_store(instance, phrase=" ".join(RECOVERY_WORDS[:16]), actor="tester")
            set_secret(
                instance,
                secret_id="github.checkpoint-token",
                value=b"fixture-checkpoint-token",
                scope="installation",
                purpose="checkpoint",
                actor="tester",
            )
            self.assertEqual(findings(report), [])

            key_path(instance).unlink()
            self.assertEqual(findings(report), [("credential_consumer", "locked/unverifiable")])

            # The next push goes to the remote instance.yaml names, whatever the last one used.
            declared = (instance / "instance.yaml").read_text(encoding="utf-8")
            (instance / "instance.yaml").write_text(
                declared.replace("https://github.com/example/instance.git", "git@example.invalid:x/y"),
                encoding="utf-8",
            )
            self.assertEqual(findings(report), [])

    def test_only_a_credential_helper_that_can_answer_for_the_remote_is_a_bypass(self) -> None:
        github, ssh = "https://github.com/example/instance.git", "git@example.invalid:example/instance.git"
        for key, value, remote, reported in (
            ("credential.helper", "store", github, True),
            ("credential.https://github.com.helper", "store", github, True),
            ("credential.https://github.com.helper", "", github, False),
            ("credential.https://gitlab.example.helper", "store", github, False),
            ("credential.https://*.com.helper", "store", github, True),
            ("credential.helper", "store", ssh, False),
        ):
            with self.subTest(key=key, value=value, remote=remote), tempfile.TemporaryDirectory() as tmp:
                _, report = self.fixture(Path(tmp))
                git(snapshot_repo(Path(tmp)), "remote", "set-url", "origin", remote)
                git(snapshot_repo(Path(tmp)), "config", key, value)
                with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": "/dev/null"}):
                    rows = collect_recovery_inventory(report, inspect_live=False, checkpoint={})["bypasses"]
                self.assertEqual("credential-helper" in [row["kind"] for row in rows], reported)


OPENROUTER_PROBE = "python3 -P -m ummanu.runtime.resource_probe --resource openrouter"

RESTORE_REGISTRY = f"""resources:
  openrouter:
    account: pooled
    probe: {OPENROUTER_PROBE}
  claude-sub:
    account: primary
    probe: 'true'
  openai-sub:
    account: primary
    probe: 'true'
profiles:
  worker:
    resource: openai-sub
    adapter: codex
    fallback: []
role_defaults:
  new_card: worker
"""

STORED_TOKEN = "fixture-stored-token"
STORED_OPENROUTER = "fixture-openrouter-key"


class PostRestoreDoctorTests(unittest.TestCase):
    """`doctor --json` on a recorded post-restore state and on a healthy one of the same shape."""

    def installation(self, root: Path, *, health: str) -> Path:
        instance = root / "instance"
        data = root / "data"
        instance.mkdir()
        (instance / "instance.yaml").write_text(
            f"version: 1\nname: test\ndata_dir: {data}\n"
            "offsite:\n  instance_remote: https://github.com/example/instance.git\n",
            encoding="utf-8",
        )
        write_installed_pair(instance, RESTORE_REGISTRY)
        now = time.time()
        recorded = {
            "claude-sub": {"status": "exhausted" if health == "red" else "ready", "reason": "fixture",
                           "checked_at": now, "until": now + 3600},
            "openai-sub": {"status": "unauthenticated" if health == "red" else "ready", "reason": "fixture",
                           "checked_at": now, "until": now + 3600},
            "openrouter": {"status": "ready", "reason": "fixture", "checked_at": now, "until": now + 3600},
        }
        cache = data / "dispatcher" / "resource_health.json"
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps(recorded), encoding="utf-8")
        initialize_store(instance, phrase=" ".join(RECOVERY_WORDS[:16]), actor="tester")
        set_secret(
            instance,
            secret_id="provider.token",
            value=STORED_TOKEN.encode(),
            scope="installation",
            purpose="provider login",
            actor="tester",
            environment="PROVIDER_TOKEN",
            materialize={"target": "runtime-env"},
        )
        set_secret(
            instance,
            secret_id="openrouter_api_key",
            value=STORED_OPENROUTER.encode(),
            scope="installation",
            purpose="openrouter",
            actor="tester",
            environment="OPENROUTER_API_KEY",
            materialize={"target": "file", "path": "~/.hermes/.env"},
        )
        return instance

    def write_env(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)

    def doctor(self, root: Path, instance: Path, *arguments: str) -> str:
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(root / "home"), "UMMANU_INSTANCE": str(instance)}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out):
            main(["doctor", "--instance", str(instance), "--offline", "--dry-run", *arguments])
        return out.getvalue()

    @staticmethod
    def values(payload: dict) -> list[tuple]:
        return sorted(
            (row["target"], row["comparison"], item["variable"], item["action"], item["value"])
            for row in payload["status"]["recovery"]["materializations"]
            for item in row["variables"]
        )

    @staticmethod
    def restore_findings(findings: list[dict], root: Path, instance: Path) -> list[tuple]:
        hermes = str(root / "home" / ".hermes" / ".env")
        runtime = str(instance / "runtime.env")
        return sorted(
            [("resource_readiness", row["resource"]) for row in findings if row["code"] == "resource_readiness"]
            + [("credential_file", row["path"]) for row in findings
               if row["code"] == "credential_file" and row["path"] == hermes]
            + [("materialization_divergence", row["path"], row.get("variable"), row.get("secret_id"))
               for row in findings if row["code"] == "materialization_divergence" and row["path"] == runtime]
        )

    def test_post_restore_state_names_red_resources_missing_openrouter_file_and_runtime_env_divergence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            instance = self.installation(root, health="red")
            self.write_env(instance / "runtime.env", "PROVIDER_TOKEN=fixture-live-token\n")
            text = self.doctor(root, instance, "--json")
            findings = json.loads(text)["findings"]

            self.assertEqual(
                self.restore_findings(findings, root, instance),
                [
                    ("credential_file", str(root / "home" / ".hermes" / ".env")),
                    ("materialization_divergence", str(instance / "runtime.env"), "PROVIDER_TOKEN", "provider.token"),
                    ("resource_readiness", "claude-sub"),
                    ("resource_readiness", "openai-sub"),
                ],
            )
            for value in (STORED_TOKEN, "fixture-live-token", STORED_OPENROUTER):
                self.assertNotIn(value, text)

    def test_healthy_state_of_the_same_shape_has_none_of_those_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            instance = self.installation(root, health="ready")
            self.write_env(instance / "runtime.env", f"PROVIDER_TOKEN={STORED_TOKEN}\n")
            self.write_env(root / "home" / ".hermes" / ".env", f"OPENROUTER_API_KEY={STORED_OPENROUTER}\n")
            payload = json.loads(self.doctor(root, instance, "--json"))

            self.assertEqual(self.restore_findings(payload["findings"], root, instance), [])
            self.assertEqual(
                self.values(payload),
                [
                    ("file", "compared", "OPENROUTER_API_KEY", "overwrite", "equal"),
                    ("runtime-env", "compared", "PROVIDER_TOKEN", "overwrite", "equal"),
                ],
            )

    def test_a_dropped_variable_is_a_finding_and_a_missing_key_locks_the_comparison(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            instance = self.installation(root, health="ready")
            self.write_env(instance / "runtime.env", "EXTRA_TOKEN=fixture-extra\nPROVIDER_TOKEN=fixture-live-token\n")
            (instance / "secrets" / "installation.key").unlink()
            payload = json.loads(self.doctor(root, instance, "--json"))
            findings = payload["findings"]

        self.assertEqual(
            self.values(payload),
            [
                ("file", "locked", "OPENROUTER_API_KEY", "add", None),
                ("runtime-env", "locked", "EXTRA_TOKEN", "drop", None),
                ("runtime-env", "locked", "PROVIDER_TOKEN", "overwrite", "locked"),
            ],
        )
        self.assertEqual(
            [(item["variable"], item["secret_id"]) for item in findings if item["code"] == "materialization_divergence"],
            [("EXTRA_TOKEN", "extra_token")],
        )

    def test_text_doctor_prints_each_materialization_path_and_variable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            instance = self.installation(root, health="ready")
            self.write_env(instance / "runtime.env", f"PROVIDER_TOKEN={STORED_TOKEN}\n")
            text = self.doctor(root, instance)

        hermes = root / "home" / ".hermes" / ".env"
        self.assertIn(f"  file {hermes}: missing", text)
        self.assertIn(f"  runtime-env {instance / 'runtime.env'}: ready", text)
        self.assertIn("    PROVIDER_TOKEN: overwrite, value equal", text)
        self.assertIn(f"  {hermes}: missing [expected by probe:openrouter, secret-catalog]", text)
        self.assertNotIn(STORED_TOKEN, text)


if __name__ == "__main__":
    unittest.main()
