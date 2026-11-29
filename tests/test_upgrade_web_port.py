"""The upgrade probes and fronts the web port the unit serves as systemd starts it, drop-ins included."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.fakes.upgrade import FakeUnitInstaller
from ummanu.host_apply import SystemdUnitInstaller
from ummanu.installation.upgrade import (
    host as upgrade_host,
    services as upgrade_services,
    types as upgrade_types,
)
from ummanu.web.health import WebTarget, target_from_unit
from ummanu.web.server import LoopbackOnly

WEB_UNIT = "ummanu-web.service"
FRAGMENT = (
    b"[Unit]\nDescription=web\n\n[Service]\nType=simple\n"
    b"ExecStart=/opt/u/.venv/bin/ummanu web-serve --instance /srv/i --host 127.0.0.1 --port 8787\n"
    b"Restart=always\n\n[Install]\nWantedBy=multi-user.target\n"
)


def drop_in(port: int, host: str = "127.0.0.1") -> bytes:
    """A drop-in that resets `ExecStart` and serves `host:port`, the shape an operator writes."""
    return (
        "[Service]\nExecStart=\n"
        f"ExecStart=/opt/u/.venv/bin/ummanu web-serve --instance /srv/i --host {host} --port {port}\n"
    ).encode()


class EffectiveExecStartTests(unittest.TestCase):
    def test_a_drop_in_that_resets_exec_start_names_the_port(self) -> None:
        self.assertEqual(target_from_unit(FRAGMENT, drop_ins=(drop_in(8797),)), WebTarget("127.0.0.1", 8797))

    def test_without_a_drop_in_the_fragment_port_stands(self) -> None:
        self.assertEqual(target_from_unit(FRAGMENT, drop_ins=()), WebTarget("127.0.0.1", 8787))

    def test_the_last_drop_in_wins(self) -> None:
        target = target_from_unit(FRAGMENT, drop_ins=(drop_in(8797), drop_in(8798)))

        self.assertEqual(target, WebTarget("127.0.0.1", 8798))

    def test_a_drop_in_without_exec_start_keeps_the_fragment_command(self) -> None:
        target = target_from_unit(FRAGMENT, drop_ins=(b"[Service]\nRestartSec=5\n",))

        self.assertEqual(target, WebTarget("127.0.0.1", 8787))

    def test_a_drop_in_serving_off_loopback_is_refused(self) -> None:
        with self.assertRaises(LoopbackOnly):
            target_from_unit(FRAGMENT, drop_ins=(drop_in(8797, host="10.1.2.3"),))


class SystemdDropInsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.unit_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.unit_dir / WEB_UNIT).write_bytes(FRAGMENT)
        self.installer = SystemdUnitInstaller(unit_dir=self.unit_dir, sudo=False)

    def test_no_drop_in_directory_reads_as_none(self) -> None:
        self.assertEqual(self.installer.drop_ins(WEB_UNIT), ())

    def test_conf_files_are_read_in_lexical_order_and_the_last_sets_the_port(self) -> None:
        directory = self.unit_dir / f"{WEB_UNIT}.d"
        directory.mkdir()
        (directory / "20-later.conf").write_bytes(drop_in(8798))
        (directory / "10-port-8797.conf").write_bytes(drop_in(8797))
        (directory / "30-disabled.conf.off").write_bytes(drop_in(9999))

        drop_ins = self.installer.drop_ins(WEB_UNIT)

        self.assertEqual(drop_ins, (drop_in(8797), drop_in(8798)))
        target = target_from_unit(self.installer.installed(WEB_UNIT), drop_ins=drop_ins)
        self.assertEqual(target, WebTarget("127.0.0.1", 8798))


class UpgradeWebPortTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.root / "data"
        self.data.mkdir()
        self.units = FakeUnitInstaller(present={WEB_UNIT: FRAGMENT}, active={WEB_UNIT})
        self.context = upgrade_types.UpgradeContext(
            instance_path=self.root / "instance",
            product_root=self.root / "product",
            base_branch="main",
            dry_run=False,
            units=self.units,
            pull=False,
            report=SimpleNamespace(
                host={"unit_prefix": "ummanu-", "web_front": {"sites": ["https://front.example"]}},
                data_dir=self.data,
            ),
        )
        inputs = {"product_revision": "a" * 40}
        self.enterContext(mock.patch.object(upgrade_services, "web_process_inputs", return_value=inputs))
        self.probe = self.enterContext(mock.patch.object(upgrade_services, "probe_web", return_value=200))

    def drop_ins(self, **files: bytes) -> None:
        self.units.drop_in_files[WEB_UNIT] = {f"{name}.conf": content for name, content in files.items()}

    def probed(self) -> WebTarget:
        [call] = self.probe.call_args_list
        return call.args[0]

    def render_argv(self) -> tuple[upgrade_types.StepResult, list[str] | None]:
        with mock.patch.object(
            upgrade_host.state_repo,
            "run_as_git_child",
            return_value=SimpleNamespace(returncode=0, stdout='{"changed": true}', stderr=""),
        ) as render:
            result = upgrade_host.step_web_front_config(self.context)
        return result, (render.call_args.args[1] if render.called else None)

    def upstream_port(self, argv: list[str]) -> str | None:
        return argv[argv.index("--upstream-port") + 1] if "--upstream-port" in argv else None

    def test_web_step_probes_the_port_a_drop_in_serves(self) -> None:
        self.drop_ins(**{"10-port-8797": drop_in(8797)})

        result = upgrade_services.step_web(self.context)

        self.assertEqual(result.status, "changed", result.detail)
        self.assertEqual(self.probed(), WebTarget("127.0.0.1", 8797))
        self.assertIn("probed http://127.0.0.1:8797/api/system -> 200", result.detail)

    def test_web_step_without_a_drop_in_probes_the_fragment_port(self) -> None:
        result = upgrade_services.step_web(self.context)

        self.assertEqual(result.status, "changed", result.detail)
        self.assertEqual(self.probed(), WebTarget("127.0.0.1", 8787))

    def test_web_step_probes_the_lexically_last_drop_in(self) -> None:
        self.drop_ins(**{"20-later": drop_in(8798), "10-port-8797": drop_in(8797)})

        result = upgrade_services.step_web(self.context)

        self.assertEqual(result.status, "changed", result.detail)
        self.assertEqual(self.probed(), WebTarget("127.0.0.1", 8798))

    def test_web_step_refuses_a_drop_in_off_loopback_without_restarting(self) -> None:
        self.drop_ins(**{"10-port-8797": drop_in(8797, host="10.1.2.3")})

        result = upgrade_services.step_web(self.context)

        self.assertEqual(result.status, "failed", result.detail)
        self.assertIn("does not serve a loopback address", result.detail)
        self.assertNotIn(("restart", WEB_UNIT), self.units.calls)
        self.probe.assert_not_called()

    def test_web_dry_run_names_the_drop_in_address(self) -> None:
        self.drop_ins(**{"10-port-8797": drop_in(8797)})
        self.context = replace(self.context, dry_run=True)

        result = upgrade_services.step_web(self.context)

        self.assertEqual(result.status, "changed", result.detail)
        self.assertIn("probe http://127.0.0.1:8797/api/system", result.detail)
        self.assertEqual(self.units.calls, [])

    def test_front_render_gets_the_port_a_drop_in_serves(self) -> None:
        self.drop_ins(**{"10-port-8797": drop_in(8797)})

        result, argv = self.render_argv()

        self.assertEqual(result.status, "changed", result.detail)
        assert argv is not None
        self.assertEqual(self.upstream_port(argv), "8797")

    def test_front_render_without_a_drop_in_gets_the_fragment_port(self) -> None:
        result, argv = self.render_argv()

        self.assertEqual(result.status, "changed", result.detail)
        assert argv is not None
        self.assertEqual(self.upstream_port(argv), "8787")

    def test_front_render_gets_the_lexically_last_drop_in(self) -> None:
        self.drop_ins(**{"20-later": drop_in(8798), "10-port-8797": drop_in(8797)})

        _result, argv = self.render_argv()

        assert argv is not None
        self.assertEqual(self.upstream_port(argv), "8798")

    def test_front_render_without_a_web_unit_keeps_the_default(self) -> None:
        self.units.files.clear()

        result, argv = self.render_argv()

        self.assertEqual(result.status, "changed", result.detail)
        assert argv is not None
        self.assertIsNone(self.upstream_port(argv))

    def test_front_render_refuses_a_web_drop_in_off_loopback(self) -> None:
        self.drop_ins(**{"10-port-8797": drop_in(8797, host="10.1.2.3")})

        result, argv = self.render_argv()

        self.assertEqual(result.status, "failed", result.detail)
        self.assertIn("does not serve a loopback address", result.detail)
        self.assertIsNone(argv)


if __name__ == "__main__":
    unittest.main()
