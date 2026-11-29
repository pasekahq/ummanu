"""Web, memory and PO process revisions against the production checkout: status, doctor, overview."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ummanu.cli import main
from ummanu.config import validate, validate_instance
from ummanu.host import CollectResult, HostInventory, build_doctor_expectations
from ummanu.host_apply import UnitProcessIdentity, resolve_installed_packaged
from ummanu.infra import process_receipts
from ummanu.po import client as po_client
from ummanu.status import process_revisions
from ummanu.web.page_overview import dashboard
from ummanu.webproto.reads import health_summary

OLD = "a0ce250d" + "1" * 32
NEW = "25dbe397" + "2" * 32
DIGEST = "3" * 64
IDENTITY = UnitProcessIdentity(4242, 99, "invocation")
WEB, MEMORY, PO = "ummanu-web.service", "ummanu-memory.service", "ummanu-po.service"


def _inputs(spec: process_receipts.ProcessReceiptSpec, revision: str) -> dict[str, str | None]:
    values: dict[str, str | None] = {key: DIGEST for key, _, _ in spec.fields}
    values["product_revision"] = revision
    if "memory_model" in values:
        values["memory_model"] = "model"
    return values


class ProcessRevisionFixture(unittest.TestCase):
    """An installation with its own data root and a fixture host that runs every expected unit."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "data"
        (self.data / "dispatcher").mkdir(parents=True)
        self.instance = self.root / "instance.yaml"
        self.instance.write_text(
            "version: 1\nname: test\n"
            f"data_dir: {self.data}\n"
            "offsite:\n  instance_remote: git@example.invalid:x/y.git\n"
            "host:\n  projects_root: /projects\n  unit_prefix: ummanu-\n",
            encoding="utf-8",
        )
        self.report = validate_instance(self.instance)
        self.expected = build_doctor_expectations(
            self.report.instance,
            self.report.bindings,
            data_dir=self.data,
            packaged=resolve_installed_packaged(
                self.report.instance, instance_path=self.root, data_dir=self.data
            ),
        )
        self.fixture = self.root / "host"
        self.fixture.mkdir()
        (self.fixture / "units.txt").write_text("\n".join(sorted(self.expected.units)), encoding="utf-8")
        (self.fixture / "unit-states.txt").write_text(
            "\n".join(f"{name} enabled active" for name in sorted(self.expected.units)), encoding="utf-8"
        )

    def receipt(self, unit: str, revision: str) -> None:
        spec, path = {
            WEB: (process_receipts.WEB, self.data / "web" / "process-receipt.json"),
            MEMORY: (process_receipts.MEMORY, self.data / "upgrade" / "memory-process-receipt.json"),
            PO: (process_receipts.PO, po_client.process_receipt_path(self.data)),
        }[unit]
        process_receipts.write_process_receipt(
            path, spec, IDENTITY, _inputs(spec, revision), None, process_receipts.ReceiptError,
            unit if spec.has_unit else None,
        )

    def checkout_head(self, revision: str) -> None:
        (self.fixture / "product-revision.txt").write_text(revision + "\n", encoding="utf-8")

    def run_cli(self, *arguments: str) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main([*arguments, "--instance", str(self.instance)])
        return code, output.getvalue()

    def doctor_findings(self, *flags: str) -> list[dict]:
        _, output = self.run_cli("doctor", "--json", "--findings-only", *flags)
        return [
            finding for finding in json.loads(output)["findings"]
            if str(finding["code"]).startswith("process_")
        ]


class StatusProcessRevisionTests(ProcessRevisionFixture):
    def test_status_reports_each_receipt_revision_against_the_fixture_checkout(self) -> None:
        self.receipt(WEB, OLD)
        self.receipt(MEMORY, NEW)
        self.checkout_head(NEW)
        code, output = self.run_cli("status", "--json", "--host-fixture", str(self.fixture))
        self.assertEqual(code, 0, output)
        payload = json.loads(output)
        self.assertEqual(validate(payload, "status", "status.json"), [])
        rows = {row["service"]: row for row in payload["host"]["processes"]}
        self.assertEqual(
            {key: rows["web"][key] for key in ("receipt_revision", "checkout_revision", "stale", "state", "line")},
            {"receipt_revision": OLD, "checkout_revision": NEW, "stale": True, "state": "stale",
             "line": f"web runs {OLD[:12]}, checkout is {NEW[:12]}"},
        )
        self.assertEqual((rows["memory"]["stale"], rows["memory"]["line"]), (False, f"memory runs {NEW[:12]}, current"))
        self.assertEqual(rows["po"]["receipt_error"], "the PO process receipt is missing")
        self.assertIsNone(rows["po"]["stale"])

    def test_an_unreadable_checkout_is_unknown_and_never_current(self) -> None:
        self.receipt(WEB, OLD)
        code, output = self.run_cli("status", "--json", "--host-fixture", str(self.fixture))
        self.assertEqual(code, 0, output)
        web = next(row for row in json.loads(output)["host"]["processes"] if row["service"] == "web")
        self.assertEqual(
            (web["checkout_revision"], web["checkout_error"], web["stale"], web["state"]),
            (None, "the fixture host records no product revision", None, "checkout_unknown"),
        )

    def test_the_live_checkout_is_the_configured_one(self) -> None:
        self.receipt(WEB, OLD)
        product = self.root / "product"
        product.mkdir()
        for args in (["init", "--quiet"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                           "commit", "--quiet", "--allow-empty", "-m", "A"]):
            subprocess.run(["git", "-C", str(product), *args], check=True, capture_output=True)
        head = subprocess.run(["git", "-C", str(product), "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True).stdout.strip()
        running = CollectResult(HostInventory(unit_states={WEB: ("enabled", "active")}))
        for root, expected in ((product, (head, None)), (self.root / "absent", None)):
            with self.subTest(root=root), mock.patch.dict(os.environ, {"UMMANU_REPO": str(root)}):
                web = next(row for row in process_revisions(self.report, self.expected.units, running)
                           if row["service"] == "web")
                if expected is None:
                    self.assertIsNone(web["checkout_revision"])
                    self.assertIn("cannot read product revision", web["checkout_error"])
                    self.assertEqual(web["state"], "checkout_unknown")
                else:
                    self.assertEqual((web["checkout_revision"], web["checkout_error"]), expected)
                    self.assertEqual(web["line"], f"web runs {OLD[:12]}, checkout is {head[:12]}")


class DoctorProcessRevisionTests(ProcessRevisionFixture):
    def test_doctor_names_a_stale_process_and_a_missing_receipt_and_nothing_current(self) -> None:
        self.receipt(WEB, OLD)
        self.receipt(MEMORY, NEW)
        self.checkout_head(NEW)
        self.assertEqual(
            self.doctor_findings("--host-fixture", str(self.fixture)),
            [
                {"code": "process_stale", "service": "web",
                 "message": f"web runs {OLD[:12]}, checkout is {NEW[:12]}; run `ummanu upgrade`"},
                {"code": "process_receipt_unreadable", "service": "po",
                 "message": "po: the PO process receipt is missing; run `ummanu upgrade`"},
            ],
        )

    def test_a_malformed_receipt_is_its_own_finding(self) -> None:
        for unit in (WEB, MEMORY, PO):
            self.receipt(unit, NEW)
        (self.data / "web" / "process-receipt.json").write_text("{}", encoding="utf-8")
        self.checkout_head(NEW)
        self.assertEqual(
            self.doctor_findings("--host-fixture", str(self.fixture)),
            [{"code": "process_receipt_unreadable", "service": "web",
              "message": "web: the web process receipt is malformed; run `ummanu upgrade`"}],
        )

    def test_a_stopped_service_and_an_offline_run_raise_nothing(self) -> None:
        self.receipt(WEB, OLD)
        self.checkout_head(NEW)
        (self.fixture / "unit-states.txt").write_text(f"{WEB} enabled inactive\n", encoding="utf-8")
        self.assertEqual(self.doctor_findings("--host-fixture", str(self.fixture)), [])
        self.assertEqual(self.doctor_findings("--offline"), [])
        _, output = self.run_cli("status", "--json", "--offline")
        self.assertEqual({row["state"] for row in json.loads(output)["host"]["processes"]}, {"unknown"})


class OverviewProcessRevisionTests(unittest.TestCase):
    def test_the_installation_block_warns_on_a_stale_process_and_shows_a_current_revision(self) -> None:
        stale_line = f"web runs {OLD[:12]}, checkout is {NEW[:12]}"
        current_line = f"memory runs {NEW[:12]}, current"
        status = health_summary({"host": {"processes": [
            {"service": "web", "state": "stale", "line": stale_line},
            {"service": "memory", "state": "current", "line": current_line},
        ]}})
        page = dashboard({"installation": {"health": {"status": status}}})
        self.assertIn(f'<span class="chip chip-warn">{stale_line}</span>', page)
        self.assertIn(f"<td>{current_line}</td>", page)
        self.assertNotIn(f'<span class="chip chip-warn">{current_line}', page)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
