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
    sha256_file,
    utc_now,
    validate_config,
)
from hfss_sbr_attach import attachment_contract
from hfss_sbr_batch import _nfd_evidence_reference
from hfss_sbr_dso import transaction_intent
from hfss_sbr_dso_desktopplugin import execute_dso_action
from hfss_sbr_csv import parse_csv_from_config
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

    def _nfd_provenance(
        self,
        config,
        profile,
        nfd: Path,
    ) -> dict:
        return {
            "schema_version": "hfss_sbr_agent/nfd_provenance/v2",
            "created_utc": utc_now(),
            "producer": "synthetic_profile_fixture",
            "profile": profile,
            "content_sha256": sha256_file(nfd),
            "solution": {
                "project_name": config["model"]["project_name"],
                "design_name": config["model"]["design_name"],
                "analysis_setup": config["sbr"]["setup_name"],
                "solution_name": (
                    "%s : Sweep" % config["sbr"]["setup_name"]
                ),
                "field_type": "ScatteredFields",
                "variation": "target_angle=0deg",
            },
            "data": {
                "frequency_hz": 1.0,
                "rows": 3,
                "columns": 16,
                "coordinates": [
                    [0.0, 0.0, 2.0],
                    [1.0, 0.0, 2.0],
                    [2.0, 0.0, 2.0],
                ],
            },
        }

    def _csv_text(self, ez_values: list[complex]) -> str:
        lines = [
            (
                "x_m,y_m,z_m,Ex_real,Ex_imag,Ey_real,Ey_imag,"
                "Ez_real,Ez_imag,frequency_hz"
            )
        ]
        for x_value, ez_value in zip((0.0, 1.0, 2.0), ez_values):
            lines.append(
                ",".join(
                    "%.12g" % value
                    for value in (
                        x_value,
                        0.0,
                        2.0,
                        0.0,
                        0.0,
                        0.0,
                        0.0,
                        ez_value.real,
                        ez_value.imag,
                        1.0,
                    )
                )
            )
        return "\n".join(lines) + "\n"

    def _csv_provenance(
        self,
        config,
        profile,
        csv_path: Path,
    ) -> dict:
        return {
            "schema_version": (
                "hfss_sbr_agent/csv_complex_provenance/v2"
            ),
            "created_utc": utc_now(),
            "producer": "synthetic_historical_csv_fixture",
            "profile": profile,
            "content_sha256": sha256_file(csv_path),
            "solution": {
                "project_name": config["model"]["project_name"],
                "design_name": config["model"]["design_name"],
                "analysis_setup": config["sbr"]["setup_name"],
                "solution_name": (
                    "%s : Sweep" % config["sbr"]["setup_name"]
                ),
                "field_type": "ScatteredFields",
                "variation": "target_angle=0deg",
            },
            "data": {
                "frequency_hz": 1.0,
                "rows": 3,
                "columns": 10,
                "coordinates": [
                    [0.0, 0.0, 2.0],
                    [1.0, 0.0, 2.0],
                    [2.0, 0.0, 2.0],
                ],
                "components": ["Ex", "Ey", "Ez"],
            },
        }

    def test_old_persistent_nfd_and_csv_provenance_remains_valid(
        self,
    ) -> None:
        profile = self._profile_binding(self.legacy)
        nfd = self.root / "old-bound.nfd"
        csv_path = self.root / "old-bound.csv"
        nfd.write_text(nfd_text(), encoding="utf-8")
        csv_path.write_text(
            self._csv_text([3 + 4j, 5 + 6j, 7 + 8j]),
            encoding="utf-8",
        )
        nfd_evidence = self._nfd_provenance(
            self.legacy,
            profile,
            nfd,
        )
        csv_evidence = self._csv_provenance(
            self.legacy,
            profile,
            csv_path,
        )
        nfd_evidence["created_utc"] = "2000-01-01T00:00:00Z"
        csv_evidence["created_utc"] = "2000-01-01T00:00:00Z"

        nfd_audit = parse_nfd_from_config(
            nfd,
            self.legacy,
            nfd_evidence,
        )
        csv_audit = parse_csv_from_config(
            csv_path,
            self.legacy,
            csv_evidence,
        )

        self.assertEqual(nfd_audit["binding"]["profile"], profile)
        self.assertEqual(csv_audit["binding"]["profile"], profile)

    def test_persistent_provenance_rejects_future_and_malformed_time(
        self,
    ) -> None:
        profile = self._profile_binding(self.legacy)
        nfd = self.root / "timestamp-bound.nfd"
        csv_path = self.root / "timestamp-bound.csv"
        nfd.write_text(nfd_text(), encoding="utf-8")
        csv_path.write_text(
            self._csv_text([3 + 4j, 5 + 6j, 7 + 8j]),
            encoding="utf-8",
        )

        for name, timestamp in (
            ("future", "2999-01-01T00:00:00Z"),
            ("malformed", "not-a-time"),
        ):
            with self.subTest(kind="nfd", timestamp=name):
                evidence = self._nfd_provenance(
                    self.legacy,
                    profile,
                    nfd,
                )
                evidence["created_utc"] = timestamp
                with self.assertRaises(ContractError):
                    parse_nfd_from_config(
                        nfd,
                        self.legacy,
                        evidence,
                    )
            with self.subTest(kind="csv", timestamp=name):
                evidence = self._csv_provenance(
                    self.legacy,
                    profile,
                    csv_path,
                )
                evidence["created_utc"] = timestamp
                with self.assertRaises(ContractError):
                    parse_csv_from_config(
                        csv_path,
                        self.legacy,
                        evidence,
                    )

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
        parsed = parse_nfd_from_config(
            nfd,
            self.legacy,
            self._nfd_provenance(
                self.legacy,
                expected,
                nfd,
            ),
        )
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

    def test_public_legacy_preflight_versions_are_internally_consistent(
        self,
    ) -> None:
        config_path = self.root / "legacy-preflight-config.json"
        atomic_json(config_path, self.legacy)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            result = hfss_sbr.main(
                ["preflight", "--config", str(config_path)]
            )
        self.assertEqual(result, 0)
        receipt = json.loads(stdout.getvalue())
        self.assertEqual(receipt["toolchain_version"], "2023.1")
        self.assertEqual(receipt["host"], "localhost")
        self.assertEqual(
            receipt["binding"]["profile"],
            {
                "profile_id": "hfss-2023.1-legacy",
                "configured_product_version": "2023.1",
                "actual_product_version": None,
                "host_adapter_id": (
                    "hfss-2023.1-com-ironpython-historical"
                ),
                "frozen_sbr_contract_sha256": (
                    "3ECD347B410B5BF5C57020BC20EA360B"
                    "DDFB8C44B37396FD8FA312E52E2FCB08"
                ),
                "capability_state": "historical_offline_contract",
            },
        )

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

        expired = copy.deepcopy(identity)
        expired["created_utc"] = "2000-01-01T00:00:00Z"
        expired_path = receipt_root / "expired-identity.json"
        atomic_json(expired_path, expired)
        with self.assertRaises(ContractError):
            attachment_contract(expired_path)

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

    def test_unbound_raw_nfd_is_rejected_in_profile_scoped_parsing(
        self,
    ) -> None:
        nfd = self.root / "unbound.nfd"
        nfd.write_text(nfd_text(), encoding="utf-8")
        with self.assertRaisesRegex(ContractError, "provenance"):
            parse_nfd_from_config(nfd, self.legacy)
        with self.assertRaisesRegex(ContractError, "provenance"):
            parse_nfd_from_config(nfd, self.current)

    def test_nfd_v2_provenance_binds_same_bytes_to_exact_profile(
        self,
    ) -> None:
        nfd = self.root / "same-bytes.nfd"
        nfd.write_text(nfd_text(), encoding="utf-8")
        legacy_evidence = self.root / "legacy-nfd-provenance.json"
        current_evidence = self.root / "current-nfd-provenance.json"
        atomic_json(
            legacy_evidence,
            self._nfd_provenance(
                self.legacy,
                {
                    "profile_id": "hfss-2023.1-legacy",
                    "configured_product_version": "2023.1",
                    "actual_product_version": None,
                    "host_adapter_id": (
                        "hfss-2023.1-com-ironpython-historical"
                    ),
                    "frozen_sbr_contract_sha256": (
                        "3ECD347B410B5BF5C57020BC20EA360B"
                        "DDFB8C44B37396FD8FA312E52E2FCB08"
                    ),
                    "capability_state": "historical_offline_contract",
                },
                nfd,
            ),
        )
        atomic_json(
            current_evidence,
            self._nfd_provenance(
                self.current,
                {
                    "profile_id": "hfss-2026.1-live",
                    "configured_product_version": "2026.1",
                    "actual_product_version": "2026.1",
                    "host_adapter_id": (
                        "hfss-2026.1-bundled-cpython-desktopplugin"
                    ),
                    "frozen_sbr_contract_sha256": (
                        "34A78FBBB3CFE97BD8C4E1D372C5872B"
                        "D36EC1146C464A7185F81B0870726661"
                    ),
                    "capability_state": "current_live_contract",
                },
                nfd,
            ),
        )

        legacy_audit = parse_nfd_from_config(
            nfd,
            self.legacy,
            legacy_evidence,
        )
        current_audit = parse_nfd_from_config(
            nfd,
            self.current,
            current_evidence,
        )
        self.assertEqual(
            legacy_audit["schema_version"],
            "hfss_sbr_agent/nfd_audit/v2",
        )
        self.assertEqual(
            current_audit["schema_version"],
            "hfss_sbr_agent/nfd_audit/v2",
        )
        self.assertEqual(
            legacy_audit["binding"]["profile"]["profile_id"],
            "hfss-2023.1-legacy",
        )
        self.assertEqual(
            current_audit["binding"]["profile"]["profile_id"],
            "hfss-2026.1-live",
        )
        with self.assertRaisesRegex(ContractError, "profile binding"):
            parse_nfd_from_config(
                nfd,
                self.current,
                legacy_evidence,
            )
        with self.assertRaisesRegex(ContractError, "profile binding"):
            parse_nfd_from_config(
                nfd,
                self.legacy,
                current_evidence,
            )

    def test_nfd_v2_provenance_rejects_tampered_sidecar_contract(
        self,
    ) -> None:
        nfd = self.root / "sidecar-bound.nfd"
        nfd.write_text(nfd_text(), encoding="utf-8")
        valid = self._nfd_provenance(
            self.legacy,
            {
                "profile_id": "hfss-2023.1-legacy",
                "configured_product_version": "2023.1",
                "actual_product_version": None,
                "host_adapter_id": (
                    "hfss-2023.1-com-ironpython-historical"
                ),
                "frozen_sbr_contract_sha256": (
                    "3ECD347B410B5BF5C57020BC20EA360B"
                    "DDFB8C44B37396FD8FA312E52E2FCB08"
                ),
                "capability_state": "historical_offline_contract",
            },
            nfd,
        )
        cases = {}
        cases["schema"] = copy.deepcopy(valid)
        cases["schema"]["schema_version"] = "hfss_sbr_agent/nfd_provenance/v1"
        cases["producer"] = copy.deepcopy(valid)
        cases["producer"]["producer"] = ""
        cases["adapter"] = copy.deepcopy(valid)
        cases["adapter"]["profile"]["host_adapter_id"] = "wrong-adapter"
        cases["content"] = copy.deepcopy(valid)
        cases["content"]["content_sha256"] = "0" * 64
        cases["solution"] = copy.deepcopy(valid)
        cases["solution"]["solution"]["solution_name"] += " ScatteredFields"
        cases["frequency"] = copy.deepcopy(valid)
        cases["frequency"]["data"]["frequency_hz"] = 2.0
        cases["rows"] = copy.deepcopy(valid)
        cases["rows"]["data"]["rows"] = 4
        cases["columns"] = copy.deepcopy(valid)
        cases["columns"]["data"]["columns"] = 15
        cases["coordinates"] = copy.deepcopy(valid)
        cases["coordinates"]["data"]["coordinates"][1][0] = 1.5
        cases["unknown"] = copy.deepcopy(valid)
        cases["unknown"]["unbound"] = True

        evidence_path = self.root / "tampered-nfd-provenance.json"
        for name, evidence in cases.items():
            with self.subTest(name=name):
                atomic_json(evidence_path, evidence)
                with self.assertRaises(ContractError):
                    parse_nfd_from_config(
                        nfd,
                        self.legacy,
                        evidence_path,
                    )

    def test_nfd_v2_provenance_rejects_content_tamper(self) -> None:
        nfd = self.root / "content-bound.nfd"
        nfd.write_text(nfd_text(), encoding="utf-8")
        evidence_path = self.root / "content-nfd-provenance.json"
        atomic_json(
            evidence_path,
            self._nfd_provenance(
                self.legacy,
                self._profile_binding(self.legacy),
                nfd,
            ),
        )
        nfd.write_text(nfd_text() + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ContractError, "content SHA256"):
            parse_nfd_from_config(
                nfd,
                self.legacy,
                evidence_path,
            )

    def test_public_validate_requires_and_accepts_bound_nfd_evidence(
        self,
    ) -> None:
        nfd = self.root / "validate-bound.nfd"
        nfd.write_text(nfd_text(), encoding="utf-8")
        evidence_path = self.root / "validate-nfd-provenance.json"
        atomic_json(
            evidence_path,
            self._nfd_provenance(
                self.legacy,
                self._profile_binding(self.legacy),
                nfd,
            ),
        )
        config_path = self.root / "legacy-validate-config.json"
        atomic_json(config_path, self.legacy)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(
            stderr
        ):
            try:
                result = hfss_sbr.main(
                    [
                        "validate",
                        "--config",
                        str(config_path),
                        "--nfd",
                        str(nfd),
                        "--nfd-evidence",
                        str(evidence_path),
                    ]
                )
            except SystemExit as exc:
                result = int(exc.code)
        self.assertEqual((result, stderr.getvalue()), (0, ""))
        receipt = json.loads(stdout.getvalue())
        self.assertEqual(
            receipt["result"]["nfd"][0]["binding"]["profile"]["profile_id"],
            "hfss-2023.1-legacy",
        )

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = hfss_sbr.main(
                [
                    "validate",
                    "--config",
                    str(config_path),
                    "--nfd",
                    str(nfd),
                ]
            )
        self.assertEqual(result, 2)
        self.assertIn("provenance", stderr.getvalue())

    def test_public_postprocess_requires_and_accepts_bound_nfd_evidence(
        self,
    ) -> None:
        measured = self.root / "measured-bound.nfd"
        background = self.root / "background-bound.nfd"
        measured.write_text(nfd_text(), encoding="utf-8")
        background.write_text(nfd_text(), encoding="utf-8")
        measured_evidence = self.root / "measured-nfd-provenance.json"
        background_evidence = self.root / "background-nfd-provenance.json"
        for nfd, evidence_path in (
            (measured, measured_evidence),
            (background, background_evidence),
        ):
            atomic_json(
                evidence_path,
                self._nfd_provenance(
                    self.legacy,
                    self._profile_binding(self.legacy),
                    nfd,
                ),
            )
        config_path = self.root / "legacy-postprocess-config.json"
        atomic_json(config_path, self.legacy)
        argv = [
            "postprocess",
            "--config",
            str(config_path),
            "--measured-nfd",
            str(measured),
            "--measured-nfd-evidence",
            str(measured_evidence),
            "--background-nfd",
            str(background),
            "--background-nfd-evidence",
            str(background_evidence),
            "--component",
            "Ez",
        ]
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(
            stderr
        ):
            try:
                result = hfss_sbr.main(argv)
            except SystemExit as exc:
                result = int(exc.code)
        self.assertEqual((result, stderr.getvalue()), (0, ""))
        receipt = json.loads(stdout.getvalue())
        self.assertEqual(receipt["input_mode"], "validated_nfd_component")
        self.assertEqual(
            receipt["measured_nfd"]["binding"]["profile"]["profile_id"],
            "hfss-2023.1-legacy",
        )

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = hfss_sbr.main(
                [
                    "postprocess",
                    "--config",
                    str(config_path),
                    "--measured-nfd",
                    str(measured),
                    "--background-nfd",
                    str(background),
                    "--component",
                    "Ez",
                ]
            )
        self.assertEqual(result, 2)
        self.assertIn("provenance", stderr.getvalue())

    def test_public_validate_accepts_strict_bound_historical_csv(
        self,
    ) -> None:
        csv_path = self.root / "historical-fields.csv"
        csv_path.write_text(
            self._csv_text([3 + 4j, 5 + 6j, 7 + 8j]),
            encoding="utf-8",
        )
        evidence_path = self.root / "historical-csv-provenance.json"
        atomic_json(
            evidence_path,
            self._csv_provenance(
                self.legacy,
                self._profile_binding(self.legacy),
                csv_path,
            ),
        )
        config_path = self.root / "legacy-csv-validate-config.json"
        atomic_json(config_path, self.legacy)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(
            stderr
        ):
            try:
                result = hfss_sbr.main(
                    [
                        "validate",
                        "--config",
                        str(config_path),
                        "--csv",
                        str(csv_path),
                        "--csv-evidence",
                        str(evidence_path),
                    ]
                )
            except SystemExit as exc:
                result = int(exc.code)
        self.assertEqual((result, stderr.getvalue()), (0, ""))
        receipt = json.loads(stdout.getvalue())
        audit = receipt["result"]["csv"][0]
        self.assertEqual(
            audit["schema_version"],
            "hfss_sbr_agent/csv_complex_audit/v2",
        )
        self.assertEqual(audit["rows"], 3)
        self.assertEqual(audit["columns"], 10)
        self.assertEqual(
            audit["binding"]["profile"]["profile_id"],
            "hfss-2023.1-legacy",
        )

    def test_historical_csv_rejects_invalid_cross_profile_and_tamper(
        self,
    ) -> None:
        valid_path = self.root / "strict-historical.csv"
        valid_path.write_text(
            self._csv_text([3 + 4j, 5 + 6j, 7 + 8j]),
            encoding="utf-8",
        )
        valid_evidence = self._csv_provenance(
            self.legacy,
            self._profile_binding(self.legacy),
            valid_path,
        )
        evidence_path = self.root / "strict-historical-provenance.json"
        atomic_json(evidence_path, valid_evidence)

        with self.assertRaisesRegex(ContractError, "provenance"):
            parse_csv_from_config(valid_path, self.legacy)
        with self.assertRaises(ContractError):
            parse_csv_from_config(
                valid_path,
                self.current,
                evidence_path,
            )
        current_evidence = self._csv_provenance(
            self.current,
            self._profile_binding(
                self.current,
                actual_product_version="2026.1",
            ),
            valid_path,
        )
        with self.assertRaises(ContractError):
            parse_csv_from_config(
                valid_path,
                self.legacy,
                current_evidence,
            )

        invalid_texts = {
            "coordinate": self._csv_text(
                [3 + 4j, 5 + 6j, 7 + 8j]
            ).replace("1,0,2,", "1.5,0,2,", 1),
            "frequency": self._csv_text(
                [3 + 4j, 5 + 6j, 7 + 8j]
            ).replace(",1\n", ",2\n"),
            "sample_count": "\n".join(
                self._csv_text([3 + 4j, 5 + 6j, 7 + 8j])
                .splitlines()[:-1]
            )
            + "\n",
            "required_nonzero": self._csv_text([0j, 0j, 0j]),
            "nan": self._csv_text(
                [3 + 4j, 5 + 6j, 7 + 8j]
            ).replace(",3,4,1", ",nan,4,1", 1),
        }
        for name, text in invalid_texts.items():
            with self.subTest(name=name):
                invalid_path = self.root / ("%s.csv" % name)
                invalid_path.write_text(text, encoding="utf-8")
                invalid_evidence = self._csv_provenance(
                    self.legacy,
                    self._profile_binding(self.legacy),
                    invalid_path,
                )
                with self.assertRaises(ContractError):
                    parse_csv_from_config(
                        invalid_path,
                        self.legacy,
                        invalid_evidence,
                    )

        sidecar_cases = {}
        sidecar_cases["schema"] = copy.deepcopy(valid_evidence)
        sidecar_cases["schema"]["schema_version"] = (
            "hfss_sbr_agent/csv_complex_provenance/v1"
        )
        sidecar_cases["content"] = copy.deepcopy(valid_evidence)
        sidecar_cases["content"]["content_sha256"] = "0" * 64
        sidecar_cases["solution"] = copy.deepcopy(valid_evidence)
        sidecar_cases["solution"]["solution"]["field_type"] = "TotalFields"
        sidecar_cases["data"] = copy.deepcopy(valid_evidence)
        sidecar_cases["data"]["data"]["components"] = ["Ez", "Ey", "Ex"]
        sidecar_cases["unknown"] = copy.deepcopy(valid_evidence)
        sidecar_cases["unknown"]["unbound"] = True
        for name, tampered_sidecar in sidecar_cases.items():
            with self.subTest(sidecar=name):
                with self.assertRaises(ContractError):
                    parse_csv_from_config(
                        valid_path,
                        self.legacy,
                        tampered_sidecar,
                    )

        valid_path.write_text(
            self._csv_text(
                [3 + 4j, 5 + 6j, 7 + 8j]
            ).replace("0,0,2,", "0.0,0,2,", 1),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ContractError, "content SHA256"):
            parse_csv_from_config(
                valid_path,
                self.legacy,
                evidence_path,
            )

    def test_public_postprocess_accepts_bound_historical_csv_pair(
        self,
    ) -> None:
        measured = self.root / "measured-historical.csv"
        background = self.root / "background-historical.csv"
        measured.write_text(
            self._csv_text([3 + 4j, 5 + 6j, 7 + 8j]),
            encoding="utf-8",
        )
        background.write_text(
            self._csv_text([1 + 1j, 1 + 2j, 3 + 3j]),
            encoding="utf-8",
        )
        measured_evidence = self.root / "measured-csv-provenance.json"
        background_evidence = self.root / "background-csv-provenance.json"
        for csv_path, evidence_path in (
            (measured, measured_evidence),
            (background, background_evidence),
        ):
            atomic_json(
                evidence_path,
                self._csv_provenance(
                    self.legacy,
                    self._profile_binding(self.legacy),
                    csv_path,
                ),
            )
        config_path = self.root / "legacy-csv-postprocess-config.json"
        atomic_json(config_path, self.legacy)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(
            stderr
        ):
            try:
                result = hfss_sbr.main(
                    [
                        "postprocess",
                        "--config",
                        str(config_path),
                        "--measured-csv",
                        str(measured),
                        "--measured-csv-evidence",
                        str(measured_evidence),
                        "--background-csv",
                        str(background),
                        "--background-csv-evidence",
                        str(background_evidence),
                        "--component",
                        "Ez",
                    ]
                )
            except SystemExit as exc:
                result = int(exc.code)
        self.assertEqual((result, stderr.getvalue()), (0, ""))
        receipt = json.loads(stdout.getvalue())
        self.assertEqual(
            receipt["input_mode"],
            "validated_historical_csv_component",
        )
        self.assertEqual(
            receipt["background_subtracted"],
            [[2.0, 3.0], [4.0, 4.0], [4.0, 5.0]],
        )
        self.assertEqual(
            receipt["measured_csv"]["binding"]["profile"]["profile_id"],
            "hfss-2023.1-legacy",
        )

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = hfss_sbr.main(
                [
                    "postprocess",
                    "--config",
                    str(config_path),
                    "--measured-csv",
                    str(measured),
                    "--background-csv",
                    str(background),
                    "--component",
                    "Ez",
                ]
            )
        self.assertEqual(result, 2)
        self.assertIn("provenance", stderr.getvalue())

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
