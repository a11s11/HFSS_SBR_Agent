"""Regression tests for host evidence and Windows edge cases."""
from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from _common import ContractError, atomic_json, parse_utc, validate_config
from hfss_sbr_attach import attachment_contract
from hfss_sbr_diagnostics import decode_typeperf_output, snapshot_directory
from hfss_sbr_profiles import profile_binding_for_id
from hfss_sbr_selfcheck import sample_config


class PlatformEdgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hfss_platform_edges_")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def _identity(self):
        timestamp = (
            dt.datetime.now(dt.timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        return {
            "schema_version": "hfss_sbr_agent/desktop_identity_evidence/v1",
            "created_utc": timestamp,
            "host": "localhost",
            "transport": "DesktopPlugin",
            "version": "2026.1",
            "pid": 2468,
            "port": 48123,
            "user": "PUBLIC\\operator",
            "session": 3,
            "creation_time": timestamp,
            "desktop_configuration": "DesktopPlugin-local",
            "source_wrapper": "invoke_attached_aedt.ps1",
            "profile": profile_binding_for_id(
                "hfss-2026.1-live",
                actual_product_version="2026.1",
            ),
        }

    def test_identity_version_pid_port_and_session_drift_is_rejected(self):
        evidence_path = self.root / "identity.json"
        valid = self._identity()
        atomic_json(evidence_path, valid)
        self.assertTrue(
            attachment_contract(evidence_path)[
                "identity_evidence_contract_verified"
            ]
        )
        mutations = (
            ("version", "2026.2"),
            ("pid", 0),
            ("port", 0),
            ("session", -1),
        )
        for field, value in mutations:
            with self.subTest(field=field):
                drifted = json.loads(json.dumps(valid))
                drifted[field] = value
                atomic_json(evidence_path, drifted)
                with self.assertRaises(ContractError):
                    attachment_contract(evidence_path)

    def test_long_path_and_seven_digit_timestamp_are_rejected(self):
        config = sample_config(self.root)
        long_root = self.root / ("r" * 120)
        config["run_root"] = str(long_root)
        config["project_path"] = str(long_root / "PublicSbrExample.aedt")
        config["exports"] = {
            "nfd_dir": str(long_root / "nfd"),
            "receipt_dir": str(long_root / "receipts"),
            "payload_dir": str(long_root / "payloads"),
        }
        config["validation"]["max_path_length"] = 80
        with self.assertRaisesRegex(ContractError, "路径过长"):
            validate_config(config)
        parse_utc("2026-01-01T00:00:00.123456Z")
        with self.assertRaisesRegex(ContractError, "小数秒"):
            parse_utc("2026-01-01T00:00:00.1234567Z")

    def test_typeperf_multiple_encodings_are_normalized(self):
        text = '"Timestamp","\\\\Processor(_Total)\\\\% Processor Time"\r\n'
        fixtures = (
            (text.encode("utf-8"), "utf-8"),
            (b"\xef\xbb\xbf" + text.encode("utf-8"), "utf-8-sig"),
            (b"\xff\xfe" + text.encode("utf-16-le"), "utf-16"),
            ("处理器利用率\r\n".encode("gb18030"), "gb18030"),
        )
        for raw, expected in fixtures:
            with self.subTest(encoding=expected):
                decoded = decode_typeperf_output(raw)
                self.assertEqual(decoded["encoding"], expected)
                self.assertTrue(decoded["text"].strip())
                self.assertNotIn("\x00", decoded["text"])
        with self.assertRaises(ContractError):
            decode_typeperf_output(b"")

    def test_empty_directory_snapshot_is_not_missing(self):
        missing = snapshot_directory(self.root / "missing")
        self.assertFalse(missing["exists"])
        empty_dir = self.root / "empty"
        empty_dir.mkdir()
        empty = snapshot_directory(empty_dir)
        self.assertTrue(empty["exists"])
        self.assertTrue(empty["is_directory"])
        self.assertTrue(empty["empty"])
        self.assertEqual(empty["entry_count"], 0)
        (empty_dir / "evidence.json").write_text("{}\n", encoding="utf-8")
        populated = snapshot_directory(empty_dir)
        self.assertFalse(populated["empty"])
        self.assertEqual(populated["entries"], ["evidence.json"])


if __name__ == "__main__":
    unittest.main()
