"""Regression tests for local versus explicitly shareable receipt artifacts."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from _common import (
    ContractError,
    atomic_json,
    make_receipt,
    sha256_file,
    utc_now,
    validate_config,
)
from hfss_sbr import main as cli_main
from hfss_sbr_attach import attachment_contract
from hfss_sbr_nfd import parse_nfd_from_config
from hfss_sbr_profiles import profile_binding
from hfss_sbr_selfcheck import nfd_provenance
from hfss_sbr_receipts import (
    SHAREABLE_RECEIPT_SCHEMA,
    make_shareable_artifact,
)
from hfss_sbr_selfcheck import nfd_text, sample_config
from hfss_sbr_validate import validate_receipt, validate_source_adapter


class ShareableReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="hfss_sbr_receipt_test_"
        )
        self.root = Path(self.temporary.name)
        self.config = validate_config(sample_config(self.root))

    def tearDown(self):
        self.temporary.cleanup()

    def _identity_file(self) -> Path:
        path = self.root / "identity.json"
        atomic_json(
            path,
            {
                "schema_version": (
                    "hfss_sbr_agent/desktop_identity_evidence/v1"
                ),
                "created_utc": utc_now(),
                "host": "localhost",
                "transport": "DesktopPlugin",
                "version": "2026.1",
                "pid": 54321,
                "port": 48123,
                "user": "SyntheticLocalUser",
                "session": 7,
                "creation_time": utc_now(),
                "desktop_configuration": "SyntheticDesktopConfiguration",
                "source_wrapper": "invoke_attached_aedt.ps1",
                "profile": profile_binding(
                    self.config,
                    actual_product_version="2026.1",
                ),
            },
        )
        return path

    def test_attached_pre_shareable_copy_removes_local_identity(self):
        identity = self._identity_file()
        local = attachment_contract(identity)
        self.assertEqual(local["artifact_scope"], "local_traceable")
        self.assertEqual(local["user"], "SyntheticLocalUser")

        shared = make_shareable_artifact(local)
        serialized = json.dumps(shared, ensure_ascii=False, sort_keys=True)
        self.assertEqual(shared["schema_version"], SHAREABLE_RECEIPT_SCHEMA)
        self.assertEqual(shared["artifact_scope"], "shareable_redacted")
        self.assertFalse(shared["operational_evidence"])
        self.assertNotIn(str(identity.resolve()), serialized)
        self.assertNotIn("SyntheticLocalUser", serialized)
        self.assertNotIn("SyntheticDesktopConfiguration", serialized)
        self.assertNotIn("54321", serialized)
        self.assertNotIn("48123", serialized)
        self.assertEqual(
            shared["identity_evidence_sha256"],
            local["identity_evidence_sha256"],
        )
        with self.assertRaises(ContractError):
            validate_receipt(shared, self.config)

    def test_adapter_nfd_and_receipt_paths_are_redacted_but_hashes_remain(self):
        nfd = self.root / "receiver_field.nfd"
        nfd.write_text(nfd_text(), encoding="utf-8")
        adapter = validate_source_adapter(self.config)
        nfd_audit = parse_nfd_from_config(
            nfd,
            self.config,
            nfd_provenance(self.config, nfd),
        )
        input_receipt = self.root / "input_receipt.json"
        atomic_json(input_receipt, make_receipt("input", self.config))

        local = make_receipt(
            "validate",
            self.config,
            design_name=self.config["model"]["design_name"],
            before_active_configuration="SyntheticBeforeConfiguration",
            desired_active_configuration="SyntheticDesiredConfiguration",
            after_active_configuration="SyntheticDesiredConfiguration",
            diagnostic=(
                "Synthetic note for %s"
                % self.config["model"]["project_name"]
            ),
            source_adapter=adapter,
            nfd=[nfd_audit],
            receipts=[
                {
                    "path": str(input_receipt.resolve()),
                    "sha256": sha256_file(input_receipt),
                }
            ],
            path_key_fixture={
                str(self.root / "private-key.nfd"): "synthetic"
            },
        )
        shared = make_shareable_artifact(local)
        serialized = json.dumps(shared, ensure_ascii=False, sort_keys=True)

        for secret in (
            str(self.root.resolve()),
            str(nfd.resolve()),
            str(input_receipt.resolve()),
            str(Path(adapter["path"]).resolve()),
            self.config["model"]["project_name"],
            self.config["model"]["design_name"],
            "SyntheticBeforeConfiguration",
            "SyntheticDesiredConfiguration",
        ):
            self.assertNotIn(secret, serialized)
        self.assertIn("<redacted:path:sha256:", serialized)
        self.assertEqual(
            shared["source_adapter"]["sha256"], adapter["sha256"]
        )
        self.assertEqual(shared["nfd"][0]["sha256"], nfd_audit["sha256"])
        self.assertEqual(
            shared["receipts"][0]["sha256"], sha256_file(input_receipt)
        )

    def test_embedded_punctuated_paths_are_redacted_and_urls_are_preserved(self):
        slash = chr(92)
        drive_path = (
            "C:" + slash + "Users" + slash + "SecretUser"
            + slash + "study.aedt"
        )
        unc_path = (
            slash + slash + "server" + slash + "private"
            + slash + "study.aedt"
        )
        posix_path = "/" + "ho" + "me/secret/study.aedt"
        mounted_path = "/" + "mnt/private/data.nfd"
        local_paths = [
            "failed at [%s]" % drive_path,
            "source,%s" % drive_path,
            "source:%s" % drive_path,
            "failed at [%s]" % unc_path,
            "failed at [%s]" % posix_path,
            "source:%s" % posix_path,
            "path:%s" % mounted_path,
        ]
        local = make_receipt(
            "diagnostic",
            self.config,
            messages=local_paths,
            official_url=(
                "https://ansyshelp.ansys.com/public/Views/Secured/"
                "Electronics/v251/en/"
            ),
        )
        shared = make_shareable_artifact(local)
        serialized = json.dumps(shared, ensure_ascii=False, sort_keys=True)
        for path_text in local_paths:
            self.assertNotIn(path_text, serialized)
        self.assertEqual(
            shared["official_url"],
            local["official_url"],
        )
        self.assertGreaterEqual(
            shared["redaction"]["redacted_value_count"],
            len(local_paths),
        )

    def test_live_identity_aliases_and_free_text_diagnostics_are_redacted(self):
        local = make_receipt(
            "live_example",
            self.config,
            endpoint_port=48123,
            desktop_pid=54321,
            worker_session_id=9,
            error_message=(
                "license server 192.0.2.4 user "
                "public.operator@example.invalid on TEST-HOST"
            ),
            stderr="traceback for public.operator@example.invalid",
            command_line="solver --host TEST-HOST --port 48123",
        )
        shared = make_shareable_artifact(local)
        serialized = json.dumps(shared, ensure_ascii=False, sort_keys=True)
        for secret in (
            "48123",
            "54321",
            "public.operator@example.invalid",
            "192.0.2.4",
            "TEST-HOST",
            "license server",
            "traceback",
        ):
            self.assertNotIn(secret, serialized)
        self.assertEqual(
            shared["endpoint_port"], "<redacted:local-port>"
        )
        self.assertEqual(
            shared["desktop_pid"], "<redacted:process-id>"
        )
        self.assertEqual(
            shared["worker_session_id"], "<redacted:session-id>"
        )

    def test_cli_shareable_mode_and_receipt_directory_boundary(self):
        config_path = self.root / "config.json"
        atomic_json(config_path, self.config)
        outside_local = self.root / "outside-local.json"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(
            io.StringIO()
        ):
            code = cli_main(
                [
                    "audit",
                    "--config",
                    str(config_path),
                    "--receipt",
                    str(outside_local),
                ]
            )
        self.assertEqual(code, 2)
        self.assertFalse(outside_local.exists())
        self.assertIn("exports.receipt_dir", stderr.getvalue())

        local_path = (
            Path(self.config["exports"]["receipt_dir"]) / "audit.local.json"
        )
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli_main(
                [
                    "audit",
                    "--config",
                    str(config_path),
                    "--receipt",
                    str(local_path),
                ]
            )
        self.assertEqual(code, 0)
        local = json.loads(local_path.read_text(encoding="utf-8"))
        self.assertEqual(local["artifact_scope"], "local_traceable")

        shared_path = self.root / "public" / "audit.shareable.json"
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = cli_main(
                [
                    "audit",
                    "--config",
                    str(config_path),
                    "--shareable",
                    "--receipt",
                    str(shared_path),
                ]
            )
        self.assertEqual(code, 0)
        shared = json.loads(shared_path.read_text(encoding="utf-8"))
        self.assertEqual(shared["schema_version"], SHAREABLE_RECEIPT_SCHEMA)
        self.assertNotIn(str(self.root.resolve()), stdout.getvalue())
        self.assertNotIn(
            self.config["model"]["project_name"], stdout.getvalue()
        )

    def test_attached_file_output_requires_shareable_and_redactor_converts(self):
        identity = self._identity_file()
        outside_local = self.root / "outside" / "attached.local.json"
        with contextlib.redirect_stderr(io.StringIO()), (
            contextlib.redirect_stdout(io.StringIO())
        ):
            code = cli_main(
                [
                    "attached-pre",
                    "--identity-evidence",
                    str(identity),
                    "--receipt",
                    str(outside_local),
                ]
            )
        self.assertEqual(code, 2)
        self.assertFalse(outside_local.exists())

        local_path = self.root / "attached.local.json"
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli_main(
                [
                    "attached-pre",
                    "--identity-evidence",
                    str(identity),
                    "--receipt",
                    str(local_path),
                ]
            )
        self.assertEqual(code, 0)
        local = json.loads(local_path.read_text(encoding="utf-8"))
        self.assertEqual(local["artifact_scope"], "local_traceable")
        self.assertEqual(local["user"], "SyntheticLocalUser")

        shared_path = self.root / "public" / "attached.shareable.json"
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli_main(
                [
                    "attached-pre",
                    "--identity-evidence",
                    str(identity),
                    "--shareable",
                    "--receipt",
                    str(shared_path),
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(shared_path.read_text(encoding="utf-8"))[
                "schema_version"
            ],
            SHAREABLE_RECEIPT_SCHEMA,
        )

        operational = self.root / "operational.json"
        atomic_json(
            operational,
            make_receipt(
                "example",
                self.config,
                path=str(self.root / "private-input.nfd"),
            ),
        )
        converted = self.root / "converted.shareable.json"
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli_main(
                [
                    "redact-receipt",
                    "--input",
                    str(operational),
                    "--output",
                    str(converted),
                ]
            )
        self.assertEqual(code, 0)
        text = converted.read_text(encoding="utf-8")
        self.assertNotIn(str(self.root.resolve()), text)
        self.assertIn(SHAREABLE_RECEIPT_SCHEMA, text)


if __name__ == "__main__":
    unittest.main()
