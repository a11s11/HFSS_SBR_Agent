"""Offline tests for the fixed DesktopPlugin DSO transaction boundary."""
from __future__ import annotations

import contextlib
import copy
import ast
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _common import atomic_json, sha256_file, utc_now, validate_config
from hfss_sbr import main as cli_main
import hfss_sbr_dso_desktopplugin as dso_live
from hfss_sbr_dso_desktopplugin import (
    ACTIVE_DSO_CONFIGURATION_KEY,
    execute_dso_action,
)
from hfss_sbr_live_runner import LiveExecutionError
from hfss_sbr_selfcheck import sample_config
from hfss_sbr_profiles import profile_binding


class FakeDesktop:
    """Exact fake for the three allowed Desktop registry calls."""

    def __init__(self) -> None:
        self.active_configuration = "PublicDefault"
        self.calls: list[tuple] = []
        self.pid = 4242
        self.version = "2026.1.0"
        self.desktop_configuration = "All"
        self.target_readback_mismatch_once = False
        self.rollback_import_fails = False
        self.tamper_snapshot_after_import_once = False
        self.import_returns: list[object] = [None, None]
        self._stale_active_once: str | None = None

    def GetVersion(self):
        return self.version

    def GetProcessID(self):
        return self.pid

    def GetDesktopConfiguration(self):
        return self.desktop_configuration

    def GetRegistryString(self, key):
        self.calls.append(("GetRegistryString", key))
        if self._stale_active_once is not None:
            value = self._stale_active_once
            self._stale_active_once = None
            return value
        return self.active_configuration

    def SetRegistryFromFile(self, path):
        resolved = str(Path(path).resolve())
        self.calls.append(("SetRegistryFromFile", resolved))
        contents = Path(resolved).read_bytes()
        if (
            self.rollback_import_fails
            and b"synthetic rollback" in contents
        ):
            raise RuntimeError("synthetic rollback import failure")
        if self.tamper_snapshot_after_import_once:
            self.tamper_snapshot_after_import_once = False
            os.chmod(resolved, stat.S_IREAD | stat.S_IWRITE)
            Path(resolved).write_bytes(contents + b"synthetic tamper\n")
        return self.import_returns.pop(0) if self.import_returns else None

    def SetRegistryString(self, key, value):
        self.calls.append(("SetRegistryString", key, value))
        before = self.active_configuration
        self.active_configuration = value
        if (
            self.target_readback_mismatch_once
            and value == "PublicParallel"
        ):
            self.target_readback_mismatch_once = False
            self._stale_active_once = before
        return True


class FakeConnection:
    def __init__(self, desktop: FakeDesktop, calls: list[tuple]) -> None:
        self.desktop = desktop
        self._calls = calls

    def release(self):
        self._calls.append(("Release",))


class FakeFactory:
    def __init__(self, desktop: FakeDesktop) -> None:
        self.desktop = desktop
        self.calls: list[tuple] = desktop.calls

    def connect(self, host, port):
        self.calls.append(("Connect", host, port))
        return FakeConnection(self.desktop, self.calls)


class DesktopPluginDsoTransactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(
            prefix="hfss_sbr_dso_live_test_"
        )
        self.root = Path(self.temporary.name)
        base = sample_config(self.root)
        base["safety"]["allow_registry_mutation"] = True
        self.config = validate_config(base)
        self.target = Path(self.config["dso"]["target_acf"]["path"])
        self.rollback = Path(self.config["dso"]["rollback_acf"]["path"])
        self.config_path = self.root / "config.json"
        atomic_json(self.config_path, self.config)
        self.receipt_dir = Path(self.config["exports"]["receipt_dir"])
        self.receipt_dir.mkdir(parents=True)
        self.identity = self.receipt_dir / "identity.json"
        self.write_identity()

    def tearDown(self) -> None:
        snapshot_root = self.receipt_dir / "dso_snapshots"
        if snapshot_root.exists():
            for path in snapshot_root.glob("*.acf"):
                try:
                    os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
                except OSError:
                    pass
        self.temporary.cleanup()

    def write_identity(self, **changes) -> None:
        evidence = {
            "schema_version": (
                "hfss_sbr_agent/desktop_identity_evidence/v1"
            ),
            "created_utc": utc_now(),
            "host": "localhost",
            "transport": "DesktopPlugin",
            "version": "2026.1",
            "pid": 4242,
            "port": 50123,
            "user": "PUBLIC\\operator",
            "session": 1,
            "creation_time": "2026-01-01T00:00:00Z",
            "desktop_configuration": "All",
            "source_wrapper": "invoke_attached_aedt.ps1",
            "profile": profile_binding(
                self.config,
                actual_product_version="2026.1",
            ),
        }
        evidence.update(changes)
        atomic_json(self.identity, evidence)

    def execute(
        self,
        operation: str,
        desktop: FakeDesktop,
        *,
        allow: bool = True,
    ):
        primary = self.rollback if operation == "restore" else self.target
        fallback = self.target if operation == "restore" else self.rollback
        return execute_dso_action(
            operation,
            self.config,
            primary,
            self.identity,
            rollback_acf_path=(
                None if operation == "audit" else fallback
            ),
            allow_registry_mutation=allow,
            desktop_factory=FakeFactory(desktop),
        )

    def call_cli(self, argv, factory):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(
            stderr
        ):
            code = cli_main(argv, desktop_factory=factory)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_live_audit_is_read_only_and_releases_once(self):
        desktop = FakeDesktop()
        result = self.execute("audit", desktop)
        self.assertEqual(result["status"], "active_configuration_read_back")
        self.assertFalse(result["mutation_performed"])
        self.assertFalse(result["content_readback_supported"])
        self.assertEqual(result["acf_sha256"], sha256_file(self.target))
        self.assertEqual(
            [call[0] for call in desktop.calls],
            ["Connect", "GetRegistryString", "Release"],
        )

    def test_config_binds_distinct_target_and_rollback_paths_and_hashes(self):
        candidate = sample_config(self.root / "contract")
        candidate["dso"]["target_acf"] = {
            "path": str(self.target.resolve()),
            "sha256": sha256_file(self.target),
        }
        candidate["dso"]["rollback_acf"] = {
            "path": str(self.rollback.resolve()),
            "sha256": sha256_file(self.rollback),
        }
        validated = validate_config(candidate)
        self.assertEqual(
            validated["dso"]["target_acf"]["sha256"],
            sha256_file(self.target),
        )
        same = copy.deepcopy(candidate)
        same["dso"]["rollback_acf"]["sha256"] = (
            same["dso"]["target_acf"]["sha256"]
        )
        with self.assertRaisesRegex(
            ValueError,
            "目标与回滚 ACF.*SHA256",
        ):
            validate_config(same)

    def test_unconfigured_path_and_hash_drift_are_rejected_before_connect(self):
        alternate = self.root / "alternate.acf"
        alternate.write_bytes(self.target.read_bytes())
        desktop = FakeDesktop()
        with self.assertRaisesRegex(ValueError, "路径未绑定"):
            execute_dso_action(
                "audit",
                self.config,
                alternate,
                self.identity,
                desktop_factory=FakeFactory(desktop),
            )
        self.assertEqual(desktop.calls, [])

        self.target.write_bytes(self.target.read_bytes() + b"drift\n")
        desktop = FakeDesktop()
        with self.assertRaisesRegex(ValueError, "SHA256.*不匹配"):
            execute_dso_action(
                "audit",
                self.config,
                self.target,
                self.identity,
                desktop_factory=FakeFactory(desktop),
            )
        self.assertEqual(desktop.calls, [])

    def test_same_target_and_rollback_hash_is_rejected_before_connect(self):
        invalid = copy.deepcopy(self.config)
        invalid["dso"]["rollback_acf"]["sha256"] = (
            invalid["dso"]["target_acf"]["sha256"]
        )
        desktop = FakeDesktop()
        with self.assertRaisesRegex(ValueError, "SHA256 必须不同"):
            execute_dso_action(
                "configure",
                invalid,
                self.target,
                self.identity,
                rollback_acf_path=self.rollback,
                allow_registry_mutation=True,
                desktop_factory=FakeFactory(desktop),
            )
        self.assertEqual(desktop.calls, [])

    def test_snapshot_o_excl_collision_is_rejected_without_overwrite_or_connect(self):
        token = "a1" * 8
        snapshot_root = self.receipt_dir / "dso_snapshots"
        snapshot_root.mkdir(parents=True)
        collision = snapshot_root / (
            "dso-configure-target-%s-%s.acf"
            % (sha256_file(self.target)[:16].lower(), token)
        )
        collision.write_bytes(b"existing evidence\n")
        desktop = FakeDesktop()
        with mock.patch.object(
            dso_live.secrets,
            "token_hex",
            return_value=token,
        ):
            with self.assertRaisesRegex(ValueError, "O_EXCL"):
                self.execute("configure", desktop)
        self.assertEqual(collision.read_bytes(), b"existing evidence\n")
        self.assertEqual(desktop.calls, [])

    def test_production_module_uses_only_three_registry_vendor_calls(self):
        module_path = Path(__file__).with_name(
            "hfss_sbr_dso_desktopplugin.py"
        )
        tree = ast.parse(module_path.read_text(encoding="utf-8"))
        registry_calls = {
            node.func.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr.startswith(
                ("SetRegistry", "GetRegistry", "DoesRegistry")
            )
        }
        self.assertEqual(
            registry_calls,
            {
                "SetRegistryFromFile",
                "GetRegistryString",
                "SetRegistryString",
            },
        )

    def test_configure_imports_switches_and_exactly_reads_back(self):
        desktop = FakeDesktop()
        desktop.import_returns = [True]
        result = self.execute("configure", desktop)
        self.assertEqual(
            result["status"],
            "applied_active_configuration_readback_verified",
        )
        self.assertEqual(result["target_acf_sha256"], sha256_file(self.target))
        self.assertEqual(
            result["rollback_acf_sha256"],
            sha256_file(self.rollback),
        )
        self.assertEqual(
            result["target_import_return"],
            {"python_type": "bool", "value": True},
        )
        self.assertFalse(result["content_readback_supported"])
        self.assertFalse(result["after_acf_hash_read_back"])
        self.assertIn(
            "complete active ACF content readback is unsupported",
            result["verification_scope"],
        )
        target_snapshot = Path(
            result["target_acf_snapshot"]["snapshot_path"]
        )
        rollback_snapshot = Path(
            result["rollback_acf_snapshot"]["snapshot_path"]
        )
        self.assertTrue(target_snapshot.is_file())
        self.assertTrue(rollback_snapshot.is_file())
        self.assertNotEqual(target_snapshot, self.target)
        self.assertNotEqual(rollback_snapshot, self.rollback)
        self.assertTrue(
            os.path.samefile(
                target_snapshot.parent,
                self.receipt_dir / "dso_snapshots",
            ),
            "snapshot parent must identify the configured DSO snapshot root",
        )
        self.assertFalse(target_snapshot.stat().st_mode & stat.S_IWUSR)
        self.assertFalse(rollback_snapshot.stat().st_mode & stat.S_IWUSR)
        self.assertTrue(result["snapshots_created_before_desktop_connection"])
        self.assertTrue(result["snapshot_import_only"])
        import_evidence = result["target_import_snapshot_evidence"]
        self.assertEqual(
            import_evidence["sha256_before_vendor_call"],
            sha256_file(self.target),
        )
        self.assertEqual(
            import_evidence["sha256_after_vendor_call"],
            sha256_file(self.target),
        )
        self.assertEqual(
            result["after_active_configuration"],
            self.config["dso"]["desired_active_configuration"],
        )
        self.assertEqual(
            [call[0] for call in desktop.calls],
            [
                "Connect",
                "GetRegistryString",
                "SetRegistryFromFile",
                "SetRegistryString",
                "GetRegistryString",
                "Release",
            ],
        )
        import_call = next(
            call
            for call in desktop.calls
            if call[0] == "SetRegistryFromFile"
        )
        self.assertEqual(Path(import_call[1]), target_snapshot)

    def test_restore_uses_restore_active_configuration(self):
        desktop = FakeDesktop()
        desktop.active_configuration = "PublicParallel"
        result = self.execute("restore", desktop)
        self.assertEqual(
            result["target_active_configuration"],
            self.config["dso"]["restore_active_configuration"],
        )
        self.assertEqual(
            result["after_active_configuration"],
            "PublicDefault",
        )

    def test_failed_target_readback_imports_explicit_rollback_and_restores_active(self):
        desktop = FakeDesktop()
        desktop.target_readback_mismatch_once = True
        with self.assertRaises(LiveExecutionError) as caught:
            self.execute("configure", desktop)
        receipt = caught.exception.receipt
        self.assertEqual(receipt["status"], "rolled_back_after_failure")
        self.assertTrue(receipt["rollback"]["attempted"])
        self.assertTrue(receipt["rollback"]["verified"])
        self.assertIn(
            "active_name_readback_only",
            receipt["rollback"]["verification_scope"],
        )
        self.assertEqual(
            receipt["rollback"]["active_configuration_readback"],
            "PublicDefault",
        )
        imports = [
            call for call in desktop.calls if call[0] == "SetRegistryFromFile"
        ]
        self.assertEqual(len(imports), 2)
        self.assertTrue(
            all(
                os.path.samefile(
                    Path(call[1]).parent,
                    self.receipt_dir / "dso_snapshots",
                )
                for call in imports
            )
        )
        self.assertNotIn(self.target, [Path(call[1]) for call in imports])
        self.assertNotIn(self.rollback, [Path(call[1]) for call in imports])
        self.assertEqual(desktop.active_configuration, "PublicDefault")
        self.assertEqual(desktop.calls[-1], ("Release",))

    def test_snapshot_hash_drift_after_vendor_call_triggers_verified_rollback(self):
        desktop = FakeDesktop()
        desktop.tamper_snapshot_after_import_once = True
        with self.assertRaises(LiveExecutionError) as caught:
            self.execute("configure", desktop)
        receipt = caught.exception.receipt
        self.assertEqual(receipt["status"], "rolled_back_after_failure")
        target_evidence = receipt["target_import_snapshot_evidence"]
        self.assertEqual(
            target_evidence["sha256_before_vendor_call"],
            sha256_file(self.target),
        )
        self.assertNotEqual(
            target_evidence["sha256_after_vendor_call"],
            sha256_file(self.target),
        )
        self.assertTrue(receipt["rollback"]["verified"])
        self.assertEqual(
            receipt["rollback"]["import_snapshot_evidence"][
                "sha256_after_vendor_call"
            ],
            sha256_file(self.rollback),
        )

    def test_rollback_import_failure_is_reported_without_false_verification(self):
        desktop = FakeDesktop()
        desktop.target_readback_mismatch_once = True
        desktop.rollback_import_fails = True
        with self.assertRaises(LiveExecutionError) as caught:
            self.execute("configure", desktop)
        receipt = caught.exception.receipt
        self.assertEqual(receipt["status"], "rollback_failed")
        self.assertTrue(receipt["rollback"]["attempted"])
        self.assertFalse(receipt["rollback"]["verified"])
        self.assertIn("RuntimeError", receipt["rollback"]["error_type"])
        self.assertEqual(desktop.calls[-1], ("Release",))

    def test_disabled_config_or_cli_gate_never_connects(self):
        desktop = FakeDesktop()
        factory = FakeFactory(desktop)
        disabled = copy.deepcopy(self.config)
        disabled["safety"]["allow_registry_mutation"] = False
        with self.assertRaises(PermissionError):
            execute_dso_action(
                "configure",
                disabled,
                self.target,
                self.identity,
                rollback_acf_path=self.rollback,
                allow_registry_mutation=True,
                desktop_factory=factory,
            )
        self.assertEqual(desktop.calls, [])
        with self.assertRaises(PermissionError):
            self.execute("configure", desktop, allow=False)
        self.assertEqual(desktop.calls, [])

    def test_identity_drift_connects_but_never_reads_or_mutates_registry(self):
        desktop = FakeDesktop()
        desktop.pid = 9999
        with self.assertRaises(LiveExecutionError) as caught:
            self.execute("configure", desktop)
        self.assertEqual(
            caught.exception.receipt["status"],
            "rejected_before_registry_action",
        )
        self.assertEqual(
            [call[0] for call in desktop.calls],
            ["Connect", "Release"],
        )

    def test_cli_stays_offline_without_execute(self):
        desktop = FakeDesktop()
        code, _, _ = self.call_cli(
            [
                "dso-configure",
                "--config",
                str(self.config_path),
                "--acf",
                str(self.target),
                "--allow-registry-mutation",
            ],
            FakeFactory(desktop),
        )
        self.assertEqual(code, 0)
        self.assertEqual(desktop.calls, [])

    def test_cli_live_requires_receipt_identity_and_rollback_before_connect(self):
        combinations = (
            ["--identity-evidence", str(self.identity), "--rollback-acf", str(self.rollback)],
            ["--receipt", str(self.receipt_dir / "missing_identity.json"), "--rollback-acf", str(self.rollback)],
            ["--receipt", str(self.receipt_dir / "missing_rollback.json"), "--identity-evidence", str(self.identity)],
        )
        for index, extras in enumerate(combinations):
            desktop = FakeDesktop()
            base = [
                "dso-configure",
                "--config",
                str(self.config_path),
                "--acf",
                str(self.target),
                "--allow-registry-mutation",
                "--execute",
            ]
            code, _, _ = self.call_cli(base + list(extras), FakeFactory(desktop))
            self.assertEqual(code, 2, index)
            self.assertEqual(desktop.calls, [], index)

    def test_cli_success_persists_raw_receipt(self):
        desktop = FakeDesktop()
        receipt = self.receipt_dir / "dso-configure-live.json"
        code, _, stderr = self.call_cli(
            [
                "dso-configure",
                "--config",
                str(self.config_path),
                "--acf",
                str(self.target),
                "--rollback-acf",
                str(self.rollback),
                "--allow-registry-mutation",
                "--execute",
                "--identity-evidence",
                str(self.identity),
                "--receipt",
                str(receipt),
            ],
            FakeFactory(desktop),
        )
        self.assertEqual((code, stderr), (0, ""))
        stored = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual(
            stored["status"],
            "applied_active_configuration_readback_verified",
        )
        self.assertEqual(stored["artifact_scope"], "local_traceable")
        self.assertEqual(desktop.calls[-1], ("Release",))

    def test_cli_audit_execute_is_read_only_and_persists_receipt(self):
        desktop = FakeDesktop()
        receipt = self.receipt_dir / "dso-audit-live.json"
        code, _, stderr = self.call_cli(
            [
                "dso-audit",
                "--config",
                str(self.config_path),
                "--acf",
                str(self.target),
                "--execute",
                "--identity-evidence",
                str(self.identity),
                "--receipt",
                str(receipt),
            ],
            FakeFactory(desktop),
        )
        self.assertEqual((code, stderr), (0, ""))
        stored = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual(stored["status"], "active_configuration_read_back")
        self.assertFalse(stored["mutation_performed"])
        self.assertFalse(
            any(
                call[0] in {"SetRegistryFromFile", "SetRegistryString"}
                for call in desktop.calls
            )
        )


if __name__ == "__main__":
    unittest.main()
