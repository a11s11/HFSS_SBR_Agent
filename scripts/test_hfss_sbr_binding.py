"""Regression tests for project, sweep, and variation-specific NFD binding."""
from __future__ import annotations

import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path

from _common import (
    ContractError,
    atomic_json,
    config_binding,
    make_receipt,
    sha256_bytes,
    sha256_file,
    validate_config,
)
from hfss_sbr_batch import (
    expected_variations,
    new_checkpoint,
    reconcile_checkpoint,
    validate_completion_receipt,
)
from hfss_sbr_selfcheck import nfd_text, sample_config
from hfss_sbr_build_ironpython import (
    MODEL_FINGERPRINT_VARIABLE,
    model_contract_fingerprint,
)
from hfss_sbr_profiles import profile_binding


ALLOCATION_SCHEMA = "hfss_sbr_agent/batch_allocation_evidence/v1"
SWEEP_SCHEMA = "hfss_sbr_agent/batch_sweep_evidence/v1"
PROFILE_SCHEMA = "hfss_sbr_agent/variation_profile_evidence/v1"


def _utc(value: dt.datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


class ConfigBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(
            prefix="hfss_config_binding_"
        )
        self.root = Path(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_project_name_must_equal_project_path_stem(self) -> None:
        raw = sample_config(self.root)
        raw["model"]["project_name"] = "DifferentProject"
        with self.assertRaisesRegex(ContractError, "project_name.*project_path"):
            validate_config(raw)

    def test_decimal_integral_span_is_accepted_and_stops_exactly(self) -> None:
        raw = sample_config(self.root)
        raw["optimetrics"].update(
            {"start_deg": 0.0, "stop_deg": 0.3, "step_deg": 0.1}
        )
        config = validate_config(raw)
        variations = expected_variations(config)
        self.assertEqual(
            variations,
            [
                "target_angle=0deg",
                "target_angle=0.1deg",
                "target_angle=0.2deg",
                "target_angle=0.3deg",
            ],
        )
        numeric = [
            float(item.split("=", 1)[1].removesuffix("deg"))
            for item in variations
        ]
        self.assertTrue(all(value <= 0.3 for value in numeric))

    def test_non_integral_span_is_rejected_in_config_validation(self) -> None:
        for stop, step in ((0.31, 0.1), (0.3, 0.2), (1.0, 0.3)):
            with self.subTest(stop=stop, step=step):
                raw = sample_config(self.root)
                raw["optimetrics"].update(
                    {"start_deg": 0.0, "stop_deg": stop, "step_deg": step}
                )
                with self.assertRaisesRegex(ContractError, "整除"):
                    validate_config(raw)


class NfdVariationBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(
            prefix="hfss_nfd_binding_"
        )
        self.root = Path(self.temporary.name)
        raw = sample_config(self.root)
        raw["optimetrics"].update(
            {"start_deg": 0.0, "stop_deg": 1.0, "step_deg": 1.0}
        )
        raw["compute"]["cores"] = 2
        self.config = validate_config(raw)
        self.receipt_root = Path(self.config["exports"]["receipt_dir"])
        self.nfd_root = Path(self.config["exports"]["nfd_dir"])
        self.receipt_root.mkdir(parents=True)
        self.nfd_root.mkdir(parents=True)
        self.variations = expected_variations(self.config)
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        self.t0 = now - dt.timedelta(seconds=40)
        self.t1 = now - dt.timedelta(seconds=30)
        self.created = now - dt.timedelta(seconds=20)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _allocation(self) -> dict:
        return {
            "schema_version": ALLOCATION_SCHEMA,
            "created_utc": _utc(self.created),
            "binding": config_binding(self.config),
            "optimetrics_setup": self.config["optimetrics"]["setup_name"],
            "compute_budget_cores": 2,
            "allocations": [
                {
                    "variation": variation,
                    "start_utc": _utc(self.t0),
                    "end_utc": _utc(self.t1),
                    "allocated_cores": 1,
                    "mpi_ranks": 1,
                }
                for variation in self.variations
            ],
            "concurrent_overlap_peak_cores": 2,
        }

    def _sweep(self) -> dict:
        return {
            "schema_version": SWEEP_SCHEMA,
            "created_utc": _utc(self.created),
            "binding": config_binding(self.config),
            "optimetrics_setup": self.config["optimetrics"]["setup_name"],
            "expected_frequency_hz": self.config["sbr"]["frequency_hz"],
            "expected_variations": list(self.variations),
            "completed_variations": list(self.variations),
            "point_count": len(self.variations),
            "submission_mode": "optimetrics_batch",
            "blocking_call": {
                "method": "Optimetrics.SolveSetup",
                "start_utc": _utc(self.t0 - dt.timedelta(seconds=1)),
                "end_utc": _utc(self.t1 + dt.timedelta(seconds=1)),
                "return_state": "returned",
                "return_code": 0,
            },
            "diagnostics": [],
        }

    def _profile(self, variation: str) -> dict:
        return {
            "schema_version": PROFILE_SCHEMA,
            "created_utc": _utc(self.created),
            "binding": config_binding(self.config),
            "optimetrics_setup": self.config["optimetrics"]["setup_name"],
            "variation": variation,
            "start_utc": _utc(self.t0),
            "end_utc": _utc(self.t1),
            "frequency_hz": self.config["sbr"]["frequency_hz"],
            "allocated_cores": 1,
            "mpi_ranks": 1,
            "execution_mode": "serial",
            "serial_fallback_reason": None,
            "completion_events": ["solve_completed", "profile_finalized"],
            "diagnostics": [],
        }

    def _nfd_reference(self, nfd: Path, variation: str) -> dict:
        return {
            "path": str(nfd),
            "sha256": sha256_file(nfd),
            "binding": config_binding(self.config),
            "variation": variation,
            "field_type": "ScatteredFields",
            "solution_name": "SBRSetup : Sweep",
            "analysis_setup": self.config["sbr"]["setup_name"],
            "frequency_hz": self.config["near_field"]["expected_frequency_hz"],
        }

    def _write_live_export(
        self, variation: str, index: str, nfd: Path
    ) -> Path:
        raw_profile = self.receipt_root / ("live_raw_%s.prof" % index)
        raw_profile.write_text("Normal Completion\n", encoding="utf-8")
        parent = self.receipt_root / ("parent_live_%s.json" % index)
        atomic_json(
            parent,
            {
                "schema_version": "hfss_sbr_agent/live_execution/v1",
                "started_utc": _utc(self.created),
                "created_utc": _utc(self.created),
                "request_sha256": "A" * 64,
                "config_sha256": "B" * 64,
                "payload_sha256": "C" * 64,
                "compile_probe": None,
                "identity_evidence_sha256": "D" * 64,
                "action": "run",
                "status": "solver_call_returned_evidence_pending",
                "completion_claimed": False,
                "formal_completion_created": False,
                "post_action_evidence_required": [
                    "batch_allocation",
                    "batch_sweep",
                    "variation_profile",
                    "ScatteredFields_NFD",
                    "live_profile_nfd_export_receipt",
                ],
                "binding": {
                    "project_name": self.config["model"]["project_name"],
                    "project_path": self.config["project_path"],
                    "project_path_sha256": sha256_bytes(
                        os.path.normcase(
                            str(Path(self.config["project_path"]).resolve())
                        ).encode("utf-8")
                    ),
                    "design_name": self.config["model"]["design_name"],
                    "analysis_setup": self.config["sbr"]["setup_name"],
                    "optimetrics_setup": self.config["optimetrics"][
                        "setup_name"
                    ],
                    "variation_variable": self.config["optimetrics"][
                        "variable"
                    ],
                    "expected_variations": self.variations,
                    "model_fingerprint_variable": (
                        MODEL_FINGERPRINT_VARIABLE
                    ),
                    "model_contract_fingerprint": (
                        model_contract_fingerprint(self.config)
                    ),
                    "profile": profile_binding(self.config),
                },
                "identity_readback": {
                    "transport": "DesktopPlugin",
                    "version": "2026.1.0",
                    "pid": 4321,
                    "endpoint_port": 50051,
                    "desktop_configuration": "All",
                    "profile": profile_binding(
                        self.config,
                        actual_product_version="2026.1.0",
                    ),
                },
                "pre_resume_idle_audit": None,
                "solver_calls": [
                    {
                        "method": "Optimetrics.SolveSetup",
                        "setup": self.config["optimetrics"]["setup_name"],
                        "invocation_started_utc": _utc(self.t0),
                        "returned": True,
                        "returned_utc": _utc(self.t1),
                    }
                ],
                "release": {
                    "attempted": True,
                    "count": 1,
                    "succeeded": True,
                },
            },
        )
        identity_binding = {
            "schema_version": "hfss_sbr_agent/live_design_identity/v1",
            "host": "localhost",
            "transport": "DesktopPlugin",
            "version": "2026.1",
            "pid": 4321,
            "endpoint_port": 50051,
            "desktop_configuration": "All",
            "project_path": self.config["project_path"],
            "project_name": self.config["model"]["project_name"],
            "design_name": self.config["model"]["design_name"],
            "profile": profile_binding(
                self.config,
                actual_product_version="2026.1",
            ),
        }
        live_export = self.receipt_root / ("live_export_%s.json" % index)
        atomic_json(
            live_export,
            {
                "schema_version": (
                    "hfss_sbr_agent/live_profile_nfd_export/v1"
                ),
                "created_utc": _utc(self.created),
                "artifact_scope": "local_traceable",
                "status": "validated_result_artifact",
                "completion_scope": "validated_export_artifact_only",
                "solver_completion_attested": False,
                "requested_variation": variation,
                "design_variation_key": variation,
                "available_variations_snapshot": self.variations,
                "field_type": "ScatteredFields",
                "solution_name": "SBRSetup : Sweep",
                "intrinsic_variation_key": "Freq='1Hz'",
                "source_payload_sha256": self.config["model"][
                    "source_adapter"
                ]["parameters"]["scattered_field_source_contract"][
                    "sha256"
                ],
                "parent_live_execution": {
                    "path": str(parent),
                    "sha256": sha256_file(parent),
                    "request_sha256": "A" * 64,
                    "action": "run",
                    "status": "solver_call_returned_evidence_pending",
                    "solver_completion_attested": False,
                },
                "identity_binding": identity_binding,
                "live_identity_readback": {
                    **identity_binding,
                    "analysis_setup": self.config["sbr"]["setup_name"],
                    "optimetrics_setup": self.config["optimetrics"][
                        "setup_name"
                    ],
                },
                "profile": {
                    "path": str(raw_profile),
                    "sha256": sha256_file(raw_profile),
                    "auditor_schema_version": "public_test/profile/v1",
                    "claim_scope": "raw_profile_integrity_only",
                },
                "nfd": {
                    "path": str(nfd),
                    "sha256": sha256_file(nfd),
                    "binding": config_binding(self.config),
                },
                "formal_completion_created": False,
            },
        )
        return live_export

    def _write_completion(
        self,
        variation: str,
        index: str,
        nfd: Path,
        *,
        nfd_overrides: dict | None = None,
        drop_nfd_key: str | None = None,
    ) -> Path:
        evidence_paths = {
            "batch_allocation": self.receipt_root
            / ("allocation_%s.json" % index),
            "batch_sweep": self.receipt_root / ("sweep_%s.json" % index),
            "profile": self.receipt_root / ("profile_%s.json" % index),
        }
        atomic_json(evidence_paths["batch_allocation"], self._allocation())
        atomic_json(evidence_paths["batch_sweep"], self._sweep())
        atomic_json(evidence_paths["profile"], self._profile(variation))
        nfd_reference = self._nfd_reference(nfd, variation)
        if nfd_overrides:
            nfd_reference.update(nfd_overrides)
        if drop_nfd_key:
            nfd_reference.pop(drop_nfd_key)
        live_export = self._write_live_export(variation, index, nfd)
        receipt = make_receipt(
            "variation_completion",
            self.config,
            status="validated_result_artifact",
            completion_scope="validated_export_artifact_only",
            solver_completion_attested=False,
            variation=variation,
            evidence={
                key: {"path": str(path), "sha256": sha256_file(path)}
                for key, path in evidence_paths.items()
            }
            | {
                "nfd": nfd_reference,
                "live_export": {
                    "path": str(live_export),
                    "sha256": sha256_file(live_export),
                },
            },
        )
        receipt_path = self.receipt_root / ("completion_%s.json" % index)
        atomic_json(receipt_path, receipt)
        return receipt_path

    def _checkpoint(self, name: str, receipts: list[Path]) -> Path:
        checkpoint = new_checkpoint(
            self.config,
            [
                {"path": str(path), "sha256": sha256_file(path)}
                for path in receipts
            ],
        )
        path = self.receipt_root / ("checkpoint_%s.json" % name)
        atomic_json(path, checkpoint)
        return path

    def test_nfd_reference_requires_matching_strict_metadata(self) -> None:
        cases = (
            ("variation", {"variation": self.variations[1]}, None, "variation"),
            ("field", {"field_type": "TotalFields"}, None, "ScatteredFields"),
            ("setup", {"analysis_setup": "OtherSetup"}, None, "setup"),
            (
                "solution_setup",
                {"solution_name": "OtherSetup : Sweep"},
                None,
                "solution_name",
            ),
            (
                "field_in_solution",
                {
                    "solution_name": (
                        "SBRSetup : Sweep : ScatteredFields"
                    )
                },
                None,
                "solution_name",
            ),
            (
                "frequency",
                {
                    "frequency_hz": (
                        self.config["near_field"]["expected_frequency_hz"]
                        + 2.0
                        * self.config["validation"]["frequency_tolerance_hz"]
                    )
                },
                None,
                "频率",
            ),
            ("missing_solution", {}, "solution_name", "缺少字段"),
        )
        for index, (name, overrides, drop_key, message) in enumerate(cases):
            with self.subTest(name=name):
                nfd = self.nfd_root / ("metadata_%d.nfd" % index)
                nfd.write_text(nfd_text(), encoding="utf-8")
                receipt = self._write_completion(
                    self.variations[0],
                    "metadata_%d" % index,
                    nfd,
                    nfd_overrides=overrides,
                    drop_nfd_key=drop_key,
                )
                with self.assertRaisesRegex(ContractError, message):
                    validate_completion_receipt(receipt, self.config)

    def test_checkpoint_rejects_two_variations_reusing_nfd_path(self) -> None:
        shared_nfd = self.nfd_root / "shared.nfd"
        shared_nfd.write_text(nfd_text(), encoding="utf-8")
        receipts = [
            self._write_completion(
                variation,
                "same_path_%d" % index,
                shared_nfd,
            )
            for index, variation in enumerate(self.variations)
        ]
        for variation, receipt in zip(self.variations, receipts):
            self.assertEqual(
                validate_completion_receipt(receipt, self.config)["variation"],
                variation,
            )
        with self.assertRaisesRegex(ContractError, "NFD 路径"):
            reconcile_checkpoint(
                self._checkpoint("same_path", receipts), self.config
            )

    def test_checkpoint_accepts_distinct_paths_with_same_sha_and_reports_it(
        self,
    ) -> None:
        receipts = []
        for index, variation in enumerate(self.variations):
            nfd = self.nfd_root / ("same_content_%d.nfd" % index)
            nfd.write_text(nfd_text(), encoding="utf-8")
            receipts.append(
                self._write_completion(
                    variation,
                    "same_sha_%d" % index,
                    nfd,
                )
            )
        result = reconcile_checkpoint(
            self._checkpoint("same_sha", receipts), self.config
        )
        self.assertTrue(result["all_results_present"])
        self.assertEqual(
            result["result_present_variations"], self.variations
        )
        groups = result["duplicate_nfd_content_groups"]
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["variations"], self.variations)
        self.assertEqual(
            groups[0]["classification"],
            "identical_content_distinct_paths",
        )
        self.assertEqual(groups[0]["completion_impact"], "diagnostic_only")
        self.assertEqual(len(set(groups[0]["paths"])), 2)


if __name__ == "__main__":
    unittest.main()
