"""Focused Task 3 tests for profile-bound offline and live behavior."""
from __future__ import annotations

import copy
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import hfss_sbr
import hfss_sbr_live_runner
import hfss_sbr_nfd_export
import hfss_sbr_profiles
from _common import (
    ContractError,
    atomic_json,
    config_binding,
    make_receipt,
    utc_now,
    validate_config,
)
from hfss_sbr_attach import attachment_contract
from hfss_sbr_batch import _nfd_evidence_reference
from hfss_sbr_dso import transaction_intent
from hfss_sbr_dso_desktopplugin import execute_dso_action
from hfss_sbr_nfd import parse_nfd_from_config
from hfss_sbr_selfcheck import nfd_text, sample_config
from hfss_sbr_validate import validate_receipt


PROFILE_2023 = "hfss-2023.1-legacy"
PROFILE_2026 = "hfss-2026.1-live"


class _ForbiddenFactory:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def connect(self, host: str, port: int):
        self.calls.append((host, port))
        raise AssertionError("historical profile reached a live factory")


class _IdentityDesktop:
    def GetVersion(self):
        return "2026.1.3"

    def GetProcessID(self):
        return 4242

    def GetDesktopConfiguration(self):
        return "All"


class ProfileBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(
            prefix="hfss_sbr_task3_binding_"
        )
        self.root = Path(self.temporary.name)
        self.current = validate_config(sample_config(self.root / "current"))
        legacy_raw = sample_config(self.root / "legacy")
        legacy_raw["toolchain"] = {
            "profile_id": PROFILE_2023,
            "product_version": "2023.1",
            "host": "localhost",
        }
        self.legacy = validate_config(legacy_raw)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _profile_binding(self, config, **kwargs):
        function = getattr(hfss_sbr_profiles, "profile_binding", None)
        self.assertIsNotNone(function, "central profile_binding is missing")
        return function(config, **kwargs)

    def test_config_backed_receipts_and_nfd_include_frozen_profile_binding(
        self,
    ) -> None:
        expected = {
            "profile_id": PROFILE_2023,
            "configured_product_version": "2023.1",
            "actual_product_version": None,
            "host_adapter_id": "hfss-2023.1-com-ironpython-historical",
            "frozen_sbr_contract_sha256": (
                "3ECD347B410B5BF5C57020BC20EA360B"
                "DDFB8C44B37396FD8FA312E52E2FCB08"
            ),
            "capability_state": "historical_offline_contract",
        }
        self.assertEqual(self._profile_binding(self.legacy), expected)

        receipt = make_receipt("historical_validation", self.legacy)
        self.assertEqual(receipt["binding"]["profile"], expected)

        nfd = Path(self.legacy["exports"]["nfd_dir"]) / "historical.nfd"
        nfd.parent.mkdir(parents=True)
        nfd.write_text(nfd_text(), encoding="utf-8")
        parsed = parse_nfd_from_config(nfd, self.legacy)
        self.assertEqual(parsed["binding"]["profile"], expected)

    def test_live_dispatch_reservation_includes_profile_binding(self) -> None:
        config_path = self.root / "current-config.json"
        atomic_json(config_path, self.current)
        receipt = (
            Path(self.current["exports"]["receipt_dir"])
            / "live-reservation.json"
        )
        reservation = hfss_sbr._reserve_live_receipt(
            str(config_path),
            str(receipt),
            "build",
        )
        marker = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual(
            marker["profile"],
            self._profile_binding(self.current),
        )

        marker["profile"] = self._profile_binding(self.legacy)
        atomic_json(receipt, marker)
        with self.assertRaisesRegex(ContractError, "profile binding"):
            hfss_sbr._assert_live_reservation(
                receipt.resolve(),
                reservation,
            )

    def test_nfd_output_reservation_includes_profile_binding(self) -> None:
        marker = json.loads(
            hfss_sbr_nfd_export._reservation_bytes(
                token="A" * 64,
                requested_variation="target_angle=0deg",
                config=self.current,
            ).decode("utf-8")
        )
        self.assertEqual(
            marker["profile"],
            self._profile_binding(self.current),
        )

    def test_nfd_source_contract_requires_same_profile_binding(self) -> None:
        configured = self.current["model"]["source_adapter"]["parameters"][
            "scattered_field_source_contract"
        ]
        source_contract = {
            "schema_version": (
                "hfss_sbr_agent/scattered_source_payload/v1"
            ),
            "config_semantic_sha256": config_binding(self.current)[
                "config_semantic_sha256"
            ],
            "profile": self._profile_binding(self.current),
            "payload_sha256": configured["sha256"],
            "payload": configured["payload"],
        }
        payload, digest = hfss_sbr_nfd_export._validate_source_contract(
            source_contract,
            self.current,
        )
        self.assertEqual(payload, configured["payload"])
        self.assertEqual(digest, configured["sha256"])

        forged = copy.deepcopy(source_contract)
        forged["profile"] = self._profile_binding(self.legacy)
        with self.assertRaisesRegex(ContractError, "profile binding"):
            hfss_sbr_nfd_export._validate_source_contract(
                forged,
                self.current,
            )

    def test_actual_product_observation_is_exactly_profile_bound(self) -> None:
        observed = self._profile_binding(
            self.current,
            actual_product_version="2026.1.3",
        )
        self.assertEqual(observed["actual_product_version"], "2026.1.3")
        with self.assertRaisesRegex(ContractError, "actual product version"):
            self._profile_binding(
                self.current,
                actual_product_version="2023.1",
            )

    def test_cross_profile_receipt_is_rejected_by_config_binding(self) -> None:
        receipt = make_receipt("bound", self.current)
        with self.assertRaisesRegex(ContractError, "profile|binding"):
            validate_receipt(receipt, self.legacy)

        forged = copy.deepcopy(receipt)
        forged["binding"]["profile"] = self._profile_binding(self.legacy)
        with self.assertRaisesRegex(ContractError, "profile|binding"):
            validate_receipt(forged, self.current)

    def test_legacy_surface_is_offline_only_and_lists_required_commands(
        self,
    ) -> None:
        descriptor = hfss_sbr_profiles.load_profile_descriptor(PROFILE_2023)
        self.assertEqual(
            descriptor["supported_commands"],
            [
                "audit",
                "preflight",
                "build",
                "dso-audit",
                "validate",
                "postprocess",
            ],
        )
        gate = getattr(hfss_sbr_profiles, "assert_profile_command", None)
        self.assertIsNotNone(gate, "profile command gate is missing")
        for command in descriptor["supported_commands"]:
            gate(self.legacy, command, execute=False)

        for command in ("build", "pilot", "run", "resume"):
            with self.subTest(command=command):
                with self.assertRaisesRegex(
                    ContractError,
                    "当前环境未重新认证",
                ):
                    gate(self.legacy, command, execute=True)
        for command in ("dso-configure", "dso-restore"):
            with self.subTest(command=command):
                with self.assertRaisesRegex(
                    ContractError,
                    "positive ACF transaction evidence",
                ):
                    gate(self.legacy, command, execute=False)

    def test_legacy_dso_rejects_before_file_or_factory_access(self) -> None:
        factory = _ForbiddenFactory()
        with self.assertRaisesRegex(
            ContractError,
            "当前环境未重新认证",
        ):
            execute_dso_action(
                "audit",
                self.legacy,
                self.root / "missing.acf",
                self.root / "missing-identity.json",
                allow_production=True,
                desktop_factory=factory,
            )
        self.assertEqual(factory.calls, [])

        with self.assertRaisesRegex(
            ContractError,
            "positive ACF transaction evidence",
        ):
            transaction_intent(
                self.legacy,
                "configure",
                self.root / "missing.acf",
            )

    def test_identity_evidence_and_live_identity_require_profile_binding(
        self,
    ) -> None:
        receipt_root = Path(self.current["exports"]["receipt_dir"])
        receipt_root.mkdir(parents=True)
        actual_profile = self._profile_binding(
            self.current,
            actual_product_version="2026.1.3",
        )
        identity = {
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
            "profile": actual_profile,
        }
        identity_path = receipt_root / "identity.json"
        atomic_json(identity_path, identity)
        receipt = attachment_contract(identity_path)
        self.assertEqual(receipt["profile"], actual_profile)

        live_identity = hfss_sbr_live_runner._desktop_identity(
            _IdentityDesktop(),
            50123,
            self.current,
        )
        self.assertEqual(live_identity["profile"], actual_profile)

        forged = copy.deepcopy(identity)
        forged["profile"] = self._profile_binding(
            self.legacy,
            actual_product_version="2023.1",
        )
        forged_path = receipt_root / "forged-identity.json"
        atomic_json(forged_path, forged)
        with self.assertRaisesRegex(ContractError, "profile binding"):
            attachment_contract(forged_path)

    def test_nfd_reference_rejects_cross_profile_binding(self) -> None:
        nfd = Path(self.current["exports"]["nfd_dir"]) / "bound.nfd"
        nfd.parent.mkdir(parents=True)
        nfd.write_text(nfd_text(), encoding="utf-8")
        variation = "target_angle=0deg"
        reference = {
            "path": str(nfd),
            "sha256": __import__("_common").sha256_file(nfd),
            "binding": config_binding(self.current),
            "variation": variation,
            "field_type": "ScatteredFields",
            "solution_name": (
                "%s : Sweep" % self.current["sbr"]["setup_name"]
            ),
            "analysis_setup": self.current["sbr"]["setup_name"],
            "frequency_hz": self.current["near_field"][
                "expected_frequency_hz"
            ],
        }
        audit = _nfd_evidence_reference(
            reference,
            "NFD",
            self.current,
            variation,
        )[2]
        self.assertEqual(audit["binding"], config_binding(self.current))

        forged = copy.deepcopy(reference)
        forged["binding"] = config_binding(self.legacy)
        with self.assertRaisesRegex(ContractError, "profile|binding"):
            _nfd_evidence_reference(
                forged,
                "NFD",
                self.current,
                variation,
            )

    def test_live_nfd_identity_rejects_cross_profile_before_aedt_calls(
        self,
    ) -> None:
        value = {
            "schema_version": "hfss_sbr_agent/live_design_identity/v1",
            "host": "localhost",
            "transport": "DesktopPlugin",
            "version": "2026.1",
            "pid": 4242,
            "endpoint_port": 50123,
            "desktop_configuration": "All",
            "project_path": self.current["project_path"],
            "project_name": self.current["model"]["project_name"],
            "design_name": self.current["model"]["design_name"],
            "profile": self._profile_binding(
                self.current,
                actual_product_version="2026.1.3",
            ),
        }
        audit = hfss_sbr_nfd_export._validate_identity_binding(
            value,
            self.current,
        )
        self.assertEqual(audit["profile"], value["profile"])
        forged = copy.deepcopy(value)
        forged["profile"] = self._profile_binding(
            self.legacy,
            actual_product_version="2023.1",
        )
        with self.assertRaisesRegex(ContractError, "profile binding"):
            hfss_sbr_nfd_export._validate_identity_binding(
                forged,
                self.current,
            )

    def test_legacy_execute_cli_fails_before_reservation_build_or_factory(
        self,
    ) -> None:
        config_path = self.root / "legacy-config.json"
        atomic_json(config_path, self.legacy)
        receipt_root = Path(self.legacy["exports"]["receipt_dir"])
        receipt_root.mkdir(parents=True)
        receipt = receipt_root / "must-not-exist.json"
        payload = Path(self.legacy["exports"]["payload_dir"]) / "must-not-exist.py"
        factory = _ForbiddenFactory()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = hfss_sbr.main(
                [
                    "build",
                    "--config",
                    str(config_path),
                    "--output",
                    str(payload),
                    "--execute",
                    "--identity-evidence",
                    str(receipt_root / "missing-identity.json"),
                    "--receipt",
                    str(receipt),
                ],
                desktop_factory=factory,
            )
        self.assertEqual(result, 2)
        self.assertIn("当前环境未重新认证", stderr.getvalue())
        self.assertFalse(receipt.exists())
        self.assertFalse(payload.exists())
        self.assertEqual(factory.calls, [])


if __name__ == "__main__":
    unittest.main()
