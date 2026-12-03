#!/usr/bin/env python3
"""Phase 6 tests: second variant, C3 identity gate, VDA factsheet, E3 metrics.

Run: python -m unittest tests.test_phase6 -v
"""
from __future__ import annotations

import contextlib
import io
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "src" / "valtoryn_facility"))

import check_config  # noqa: E402
import check_identity  # noqa: E402
import eval_run  # noqa: E402
import gen_urdf  # noqa: E402
import yaml  # noqa: E402
from valtoryn_facility import exporters  # noqa: E402

CONFIG_V1 = ROOT / "config" / "robots" / "ref-amr-diff-v1.yaml"
CONFIG_V2 = ROOT / "config" / "robots" / "ref-amr-diff-v2.yaml"


def _manifests(config_path: Path) -> dict:
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    return {
        m["instance"]: yaml.safe_load(
            (ROOT / "modules" / m["type"] / "manifest.yaml").read_text(encoding="utf-8")
        )
        for m in cfg["modules"]
    }


class TestVariantConfigOnly(unittest.TestCase):
    """Variant 2 must be expressible entirely in config/ + existing modules.

    The 'zero non-config edits' claim is structural: this test only uses
    tools that take a config path, and asserts the generated artifacts
    reflect the config differences. If a platform code change were ever
    required, these assertions would have to change too.
    """

    def test_v2_passes_config_gate(self):
        config_schema = check_config.load_yaml(check_config.CONFIG_SCHEMA)
        manifest_schema = check_config.load_yaml(check_config.MANIFEST_SCHEMA)
        self.assertEqual(
            check_config.check_config(CONFIG_V2, config_schema, manifest_schema), []
        )

    def _urdf_text(self, config_path: Path, backend: str) -> str:
        import xml.etree.ElementTree as ET

        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        urdf = gen_urdf.generate(config, backend_override=backend)
        return ET.tostring(urdf, encoding="unicode")

    def test_v2_generates_dual_lidar_urdf(self):
        text = self._urdf_text(CONFIG_V2, "gazebo")
        self.assertEqual(text.count('type="gpu_lidar"'), 2)
        self.assertIn("scan_rear", text)
        self.assertIn("rear_laser_link", text)

    def test_v1_still_single_lidar(self):
        text = self._urdf_text(CONFIG_V1, "gazebo")
        self.assertEqual(text.count('type="gpu_lidar"'), 1)
        self.assertNotIn("scan_rear", text)

    def test_v2_mounts_unique(self):
        # covered by check_config gate C2, asserted explicitly for clarity
        cfg = yaml.safe_load(CONFIG_V2.read_text(encoding="utf-8"))
        mounts = [
            m2
            for mod in cfg["modules"]
            for m2 in (mod.get("mount") or {}).get("occupied_mounts", [])
        ]
        self.assertEqual(len(mounts), len(set(mounts)))


class TestC3Identity(unittest.TestCase):
    def test_mock_probe_passes_v1(self):
        observed = check_identity.emit_mock(CONFIG_V1)
        results, code = check_identity.verify_identity(CONFIG_V1, observed)
        self.assertEqual(code, 0)
        self.assertTrue(all(r["verdict"] == "PASS" for r in results))

    def test_firmware_out_of_range_fails_closed(self):
        observed = check_identity.emit_mock(CONFIG_V1)
        observed["modules"][0]["firmware"] = "9.9.9"  # chassis on motion path
        results, code = check_identity.verify_identity(CONFIG_V1, observed)
        self.assertEqual(code, 1)
        chassis = next(r for r in results if r["instance"] == "base")
        self.assertEqual(chassis["verdict"], "FAIL")
        self.assertTrue(chassis["motion_path"])

    def test_vendor_mismatch_fails(self):
        observed = check_identity.emit_mock(CONFIG_V1)
        observed["modules"][2]["vendor"] = "evil-corp"  # lidar: informational
        results, code = check_identity.verify_identity(CONFIG_V1, observed)
        lidar = next(r for r in results if r["instance"] == "nav_lidar")
        self.assertEqual(lidar["verdict"], "DEGRADED")
        self.assertEqual(code, 0)  # informational mismatch warns, does not block

    def test_undeclared_module_fails(self):
        observed = check_identity.emit_mock(CONFIG_V1)
        observed["modules"].append(
            {"instance": "rogue", "type": "com.valtoryn.chassis.differential",
             "vendor": "x", "product": "y", "firmware": "1.0.0"}
        )
        _, code = check_identity.verify_identity(CONFIG_V1, observed)
        self.assertEqual(code, 1)

    def test_missing_module_fails_on_motion_path(self):
        observed = check_identity.emit_mock(CONFIG_V1)
        observed["modules"] = [
            m for m in observed["modules"] if m["instance"] != "base"
        ]
        results, code = check_identity.verify_identity(CONFIG_V1, observed)
        self.assertEqual(code, 1)
        base = next(r for r in results if r["instance"] == "base")
        self.assertEqual(base["verdict"], "FAIL")


class TestVdaFactsheet(unittest.TestCase):
    def test_factsheet_identity_and_topics(self):
        cfg = yaml.safe_load(CONFIG_V1.read_text(encoding="utf-8"))
        mans = _manifests(CONFIG_V1)
        fs = exporters.vehicle_factsheet(cfg, mans, serial_number="SN-001")
        self.assertEqual(fs["documentType"], "valtoryn.vehicleFactsheet")
        self.assertEqual(fs["manufacturer"], "valtoryn")
        self.assertEqual(fs["serialNumber"], "SN-001")
        self.assertEqual(fs["variant"], "diff-v1")
        self.assertIn("vda5050/v3/order/valtoryn/SN-001", fs["topics"]["order"])
        self.assertEqual(len(fs["modules"]), 3)
        self.assertTrue(any("diff_drive_hw" in c for c in fs["capabilities"]))

    def test_factsheet_simulation_labelled(self):
        cfg = yaml.safe_load(CONFIG_V1.read_text(encoding="utf-8"))
        fs = exporters.vehicle_factsheet(cfg, _manifests(CONFIG_V1))
        self.assertEqual(fs["evidence"], "simulated")

    def test_v2_factsheet_has_two_lidars(self):
        cfg = yaml.safe_load(CONFIG_V2.read_text(encoding="utf-8"))
        fs = exporters.vehicle_factsheet(cfg, _manifests(CONFIG_V2))
        types = [m["type"] for m in fs["modules"]]
        self.assertEqual(types.count("com.valtoryn.sensor.lidar_2d"), 2)


class TestEvalRun(unittest.TestCase):
    def _write_log(self, rows: list[dict]) -> Path:
        f = tempfile.NamedTemporaryFile(
            "w", suffix=".jsonl", delete=False, encoding="utf-8"
        )
        for r in rows:
            f.write(json.dumps(r) + "\n")
        f.close()
        return Path(f.name)

    def test_metrics_perfect_tracking(self):
        rows = [
            {"t": i * 0.1, "gt_x": i, "gt_y": 0.0, "est_x": i, "est_y": 0.0,
             "gt_yaw": 0.0, "est_yaw": 0.0,
             "cmd_vx": 1.0, "act_vx": 1.0, "cmd_vyaw": 0.0, "act_vyaw": 0.0}
            for i in range(10)
        ]
        path = self._write_log(rows)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            eval_run.main([str(path), "--evidence", "E3"])
        report = json.loads(buf.getvalue())
        m = report["overall"]
        self.assertEqual(report["evidence"], "E3")
        self.assertEqual(m["position_rmse_m"], 0.0)
        self.assertEqual(m["vel_rmse_mps"], 0.0)
        self.assertEqual(m["samples"], 10)

    def test_metrics_detect_drift_and_payload_sensitivity(self):
        rows = []
        for i in range(20):
            payload = 0.0 if i < 10 else 50.0
            drift = 0.0 if i < 10 else 0.1 * (i - 10) / 10
            rows.append(
                {"t": i * 0.1, "gt_x": float(i), "gt_y": 0.0,
                 "est_x": float(i) + drift, "est_y": 0.0,
                 "payload_kg": payload,
                 "cmd_vx": 1.0, "act_vx": 1.0 + 0.05}
            )
        path = self._write_log(rows)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            eval_run.main([str(path), "--evidence", "E3"])
        report = json.loads(buf.getvalue())
        m = report["overall"]
        self.assertGreater(m["position_max_m"], 0.0)
        self.assertAlmostEqual(m["vel_rmse_mps"], 0.05, places=6)
        self.assertGreater(m["payload_sensitivity_m_per_kg"], 0.0)
        self.assertIn("0.0", m["payload_bins"])
        self.assertIn("50.0", m["payload_bins"])

    def test_floor_grouping(self):
        rows = [
            {"t": 0, "gt_x": 0, "gt_y": 0, "est_x": 0.01, "est_y": 0, "floor": "concrete"},
            {"t": 1, "gt_x": 1, "gt_y": 0, "est_x": 1.05, "est_y": 0, "floor": "asphalt"},
        ]
        path = self._write_log(rows)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            eval_run.main([str(path), "--evidence", "E2"])
        report = json.loads(buf.getvalue())
        self.assertIn("concrete", report["overall"]["per_floor"])
        self.assertIn("asphalt", report["overall"]["per_floor"])


if __name__ == "__main__":
    unittest.main()
