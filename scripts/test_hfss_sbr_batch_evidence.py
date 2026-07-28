"""Regression tests for strict Optimetrics batch evidence contracts."""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import hfss_sbr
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
    _validate_allocation_evidence,
    create_result_artifact_receipt,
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


class OptimetricsEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="hfss_batch_evidence_")
        self.root = Path(self.temporary.name)
        raw = sample_config(self.root)
        raw["optimetrics"].update(
            {"start_deg": 0.0, "stop_deg": 6.0, "step_deg": 2.0}
        )
        raw["compute"]["cores"] = 8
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

    def _allocation(
        self,
        cores_per_task: int = 2,
        variations: list[str] | None = None,
    ) -> dict:
        selected_variations = variations or self.variations
        allocations = [
            {
                "variation": variation,
                "start_utc": _utc(self.t0),
                "end_utc": _utc(self.t1),
                "allocated_cores": cores_per_task,
                "mpi_ranks": cores_per_task,
            }
            for variation in selected_variations
        ]
        return {
            "schema_version": ALLOCATION_SCHEMA,
            "created_utc": _utc(self.created),
            "binding": config_binding(self.config),
            "optimetrics_setup": self.config["optimetrics"]["setup_name"],
            "compute_budget_cores": self.config["compute"]["cores"],
            "allocations": allocations,
            "concurrent_overlap_peak_cores": cores_per_task * len(allocations),
        }

    def _sweep(
        self,
        submission_mode: str = "optimetrics_batch",
        variation: str | None = None,
    ) -> dict:
        selected_variations = (
            [variation or self.variations[0]]
            if submission_mode == "single_variation"
            else list(self.variations)
        )
        return {
            "schema_version": SWEEP_SCHEMA,
            "created_utc": _utc(self.created),
            "binding": config_binding(self.config),
            "optimetrics_setup": self.config["optimetrics"]["setup_name"],
            "expected_frequency_hz": self.config["sbr"]["frequency_hz"],
            "expected_variations": selected_variations,
            "completed_variations": list(selected_variations),
            "point_count": len(selected_variations),
            "submission_mode": submission_mode,
            "blocking_call": {
                "method": (
                    "Design.Analyze"
                    if submission_mode == "single_variation"
                    else "Optimetrics.SolveSetup"
                ),
                "start_utc": _utc(self.t0 - dt.timedelta(seconds=1)),
                "end_utc": _utc(self.t1 + dt.timedelta(seconds=1)),
                "return_state": "returned",
                "return_code": 0,
            },
            "diagnostics": [],
        }

    def _profile(self, variation: str | None = None) -> dict:
        selected = variation or self.variations[0]
        return {
            "schema_version": PROFILE_SCHEMA,
            "created_utc": _utc(self.created),
            "binding": config_binding(self.config),
            "optimetrics_setup": self.config["optimetrics"]["setup_name"],
            "variation": selected,
            "start_utc": _utc(self.t0),
            "end_utc": _utc(self.t1),
            "frequency_hz": self.config["sbr"]["frequency_hz"],
            "allocated_cores": 2,
            "mpi_ranks": 2,
            "execution_mode": "mpi",
            "serial_fallback_reason": None,
            "completion_events": ["solve_completed", "profile_finalized"],
            "diagnostics": [],
        }

    def _write_bundle(
        self,
        *,
        allocation: dict | str | None = None,
        sweep: dict | str | None = None,
        profile: dict | str | None = None,
        variation: str | None = None,
        parent_action: str | None = None,
    ) -> tuple[Path, Path]:
        selected = variation or self.variations[0]
        paths = {
            "batch_allocation": self.receipt_root / "batch_allocation.json",
            "batch_sweep": self.receipt_root / "batch_sweep.json",
            "profile": self.receipt_root / "variation_profile.json",
        }
        values = {
            "batch_allocation": self._allocation()
            if allocation is None
            else allocation,
            "batch_sweep": self._sweep() if sweep is None else sweep,
            "profile": self._profile(selected) if profile is None else profile,
        }
        for key, path in paths.items():
            value = values[key]
            if isinstance(value, str):
                path.write_text(value, encoding="utf-8")
            else:
                atomic_json(path, value)

        nfd = self.nfd_root / "case.nfd"
        nfd.write_text(nfd_text(), encoding="utf-8")
        raw_profile = self.receipt_root / "live_raw.prof"
        raw_profile.write_text("Normal Completion\n", encoding="utf-8")
        selected_sweep = values["batch_sweep"]
        selected_mode = (
            selected_sweep.get("submission_mode")
            if isinstance(selected_sweep, dict)
            else None
        )
        action = parent_action or (
            "resume" if selected_mode == "single_variation" else "run"
        )
        if action == "run":
            pre_resume_idle_audit = None
            solver_calls = [
                {
                    "method": "Optimetrics.SolveSetup",
                    "setup": self.config["optimetrics"]["setup_name"],
                    "invocation_started_utc": _utc(self.t0),
                    "returned": True,
                    "returned_utc": _utc(self.t1),
                }
            ]
        else:
            pre_resume_idle_audit = (
                {
                    "source": "fixed_desktopplugin_live_auditor",
                    "method": "oDesktop.AreThereSimulationsRunning",
                    "created_utc": _utc(
                        self.t0 - dt.timedelta(seconds=1)
                    ),
                    "pid": 4321,
                    "endpoint_port": 50051,
                    "project_name": self.config["model"]["project_name"],
                    "design_name": self.config["model"]["design_name"],
                    "analysis_setup": self.config["sbr"]["setup_name"],
                    "simulations_running": False,
                    "state": "idle",
                }
                if action == "resume"
                else None
            )
            solver_calls = [
                {
                    "method": "Design.Analyze",
                    "variation": selected,
                    "invocation_started_utc": _utc(self.t0),
                    "returned": True,
                    "returned_utc": _utc(self.t1),
                }
            ]
        parent = self.receipt_root / "parent_live_execution.json"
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
                "action": action,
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
                "pre_resume_idle_audit": pre_resume_idle_audit,
                "solver_calls": solver_calls,
                "release": {
                    "attempted": True,
                    "count": 1,
                    "succeeded": True,
                },
            },
        )
        live_export = self.receipt_root / "live_export.json"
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
                "requested_variation": selected,
                "design_variation_key": selected,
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
                    "action": action,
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
        receipt = make_receipt(
            "variation_completion",
            self.config,
            status="validated_result_artifact",
            completion_scope="validated_export_artifact_only",
            solver_completion_attested=False,
            variation=selected,
            evidence={
                key: {"path": str(path), "sha256": sha256_file(path)}
                for key, path in paths.items()
            }
            | {
                "nfd": {
                    "path": str(nfd),
                    "sha256": sha256_file(nfd),
                    "binding": config_binding(self.config),
                    "variation": selected,
                    "field_type": "ScatteredFields",
                    "solution_name": "SBRSetup : Sweep",
                    "analysis_setup": self.config["sbr"]["setup_name"],
                    "frequency_hz": self.config["near_field"][
                        "expected_frequency_hz"
                    ],
                },
                "live_export": {
                    "path": str(live_export),
                    "sha256": sha256_file(live_export),
                },
            },
        )
        receipt_path = self.receipt_root / "completion.json"
        atomic_json(receipt_path, receipt)
        checkpoint = new_checkpoint(
            self.config,
            [{"path": str(receipt_path), "sha256": sha256_file(receipt_path)}],
        )
        checkpoint_path = self.receipt_root / "checkpoint.json"
        atomic_json(checkpoint_path, checkpoint)
        return receipt_path, checkpoint_path

    def _mutate_live_export(
        self,
        receipt_path: Path,
        mutation,
    ) -> None:
        export_path = self.receipt_root / "live_export.json"
        export = json.loads(export_path.read_text(encoding="utf-8"))
        mutation(export)
        atomic_json(export_path, export)
        completion = json.loads(receipt_path.read_text(encoding="utf-8"))
        completion["evidence"]["live_export"]["sha256"] = sha256_file(
            export_path
        )
        atomic_json(receipt_path, completion)

    def test_accepts_four_task_allocation_and_overlap_evidence(self) -> None:
        receipt_path, checkpoint_path = self._write_bundle()
        audit = validate_completion_receipt(receipt_path, self.config)
        self.assertEqual(audit["batch_allocation"]["compute_budget_cores"], 8)
        self.assertEqual(
            audit["batch_allocation"]["concurrent_overlap_peak_cores"], 8
        )
        self.assertEqual(audit["profile"]["mpi_ranks"], 2)
        self.assertEqual(
            audit["batch_sweep"]["submission_mode"],
            "optimetrics_batch",
        )

        checkpoint = reconcile_checkpoint(checkpoint_path, self.config)
        self.assertEqual(
            checkpoint["result_present_variations"],
            [self.variations[0]],
        )
        self.assertEqual(checkpoint["missing_variations"], self.variations[1:])

    def test_old_completion_remains_valid_for_checkpoint_status_and_resume(
        self,
    ) -> None:
        old = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)
        self.t0 = old
        self.t1 = old + dt.timedelta(seconds=10)
        self.created = old + dt.timedelta(seconds=20)
        receipt_path, checkpoint_path = self._write_bundle()

        completion = json.loads(receipt_path.read_text(encoding="utf-8"))
        completion["created_utc"] = _utc(
            old + dt.timedelta(seconds=30)
        )
        atomic_json(receipt_path, completion)
        checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        checkpoint["created_utc"] = _utc(
            old + dt.timedelta(seconds=40)
        )
        checkpoint["receipt_paths"][0]["sha256"] = sha256_file(
            receipt_path
        )
        atomic_json(checkpoint_path, checkpoint)

        audit = validate_completion_receipt(receipt_path, self.config)
        self.assertEqual(
            audit["live_export"]["nfd_provenance"]["created_utc"],
            _utc(self.created),
        )
        reconciled = reconcile_checkpoint(checkpoint_path, self.config)
        self.assertEqual(
            reconciled["result_present_variations"],
            [self.variations[0]],
        )

        config_path = self.root / "old-completion-config.json"
        atomic_json(config_path, self.config)
        for command in ("status", "resume"):
            with self.subTest(command=command):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    exit_code = hfss_sbr.main(
                        [
                            command,
                            "--config",
                            str(config_path),
                            "--checkpoint",
                            str(checkpoint_path),
                        ]
                    )
                self.assertEqual(exit_code, 0)
                result = json.loads(output.getvalue())
                self.assertEqual(
                    result["result_present_variations"],
                    [self.variations[0]],
                )

    def test_completion_producer_validates_then_creates_without_overwrite(self):
        existing, _ = self._write_bundle()
        existing.unlink()
        output = self.receipt_root / "created_completion.json"
        evidence = {
            "batch_allocation": self.receipt_root / "batch_allocation.json",
            "batch_sweep": self.receipt_root / "batch_sweep.json",
            "profile": self.receipt_root / "variation_profile.json",
            "nfd": self.nfd_root / "case.nfd",
            "live_export": self.receipt_root / "live_export.json",
        }
        audit = create_result_artifact_receipt(
            output,
            self.config,
            self.variations[0],
            evidence,
        )
        self.assertEqual(audit["variation"], self.variations[0])
        self.assertTrue(output.is_file())
        with self.assertRaises(ContractError):
            create_result_artifact_receipt(
                output,
                self.config,
                self.variations[0],
                evidence,
            )

    def test_json_evidence_hash_and_parse_use_one_byte_snapshot(self) -> None:
        path = self.receipt_root / "allocation_snapshot.json"
        atomic_json(path, self._allocation())
        expected_sha256 = sha256_file(path)
        original_read_bytes = Path.read_bytes
        reads = 0

        def counted_read_bytes(source: Path) -> bytes:
            nonlocal reads
            if source.resolve() == path.resolve():
                reads += 1
            return original_read_bytes(source)

        with (
            mock.patch.object(Path, "read_bytes", new=counted_read_bytes),
            mock.patch(
                "hfss_sbr_batch.sha256_file",
                side_effect=AssertionError(
                    "JSON evidence must not be reopened for hashing"
                ),
            ),
        ):
            audit = _validate_allocation_evidence(
                path,
                self.config,
                expected_sha256=expected_sha256,
            )

        self.assertEqual(reads, 1)
        self.assertEqual(audit["sha256"], expected_sha256)

    def test_accepts_strict_single_variation_design_analyze(self) -> None:
        selected = self.variations[1]
        allocation = self._allocation(variations=[selected])
        sweep = self._sweep("single_variation", selected)
        receipt_path, checkpoint_path = self._write_bundle(
            allocation=allocation,
            sweep=sweep,
            variation=selected,
        )
        audit = validate_completion_receipt(receipt_path, self.config)
        self.assertEqual(
            audit["batch_sweep"]["submission_mode"],
            "single_variation",
        )
        self.assertEqual(
            audit["batch_sweep"]["blocking_call"]["method"],
            "Design.Analyze",
        )
        checkpoint = reconcile_checkpoint(checkpoint_path, self.config)
        self.assertEqual(
            checkpoint["result_present_variations"], [selected]
        )

    def test_accepts_pilot_only_for_first_single_variation(self) -> None:
        selected = self.variations[0]
        receipt_path, _ = self._write_bundle(
            allocation=self._allocation(variations=[selected]),
            sweep=self._sweep("single_variation", selected),
            variation=selected,
            parent_action="pilot",
        )
        audit = validate_completion_receipt(receipt_path, self.config)
        self.assertEqual(
            audit["live_export"]["parent_live_execution"]["action"],
            "pilot",
        )

    def test_parent_action_is_bound_to_sweep_mode_and_cardinality(self) -> None:
        selected = self.variations[1]
        batch_subset = self._sweep()
        for field in ("expected_variations", "completed_variations"):
            batch_subset[field] = [selected]
        batch_subset["point_count"] = 1
        cases = (
            {
                "allocation": self._allocation(
                    variations=[selected]
                ),
                "sweep": self._sweep("single_variation", selected),
                "variation": selected,
                "parent_action": "run",
            },
            {
                "allocation": self._allocation(
                    variations=[selected]
                ),
                "sweep": batch_subset,
                "variation": selected,
                "parent_action": "run",
            },
            {
                "allocation": self._allocation(),
                "sweep": self._sweep(),
                "variation": self.variations[0],
                "parent_action": "resume",
            },
        )
        for index, arguments in enumerate(cases):
            with self.subTest(case=index):
                receipt_path, _ = self._write_bundle(**arguments)
                with self.assertRaisesRegex(
                    ContractError,
                    "completion requires",
                ):
                    validate_completion_receipt(
                        receipt_path,
                        self.config,
                    )

    def test_live_export_variation_and_intrinsic_metadata_are_exact(self) -> None:
        cases = (
            lambda value: value.__setitem__(
                "design_variation_key",
                self.variations[1],
            ),
            lambda value: value[
                "available_variations_snapshot"
            ].append("target_angle=0.0deg"),
            lambda value: value.__setitem__(
                "intrinsic_variation_key",
                "Freq='2Hz'",
            ),
        )
        for index, mutation in enumerate(cases):
            with self.subTest(case=index):
                receipt_path, _ = self._write_bundle()
                self._mutate_live_export(receipt_path, mutation)
                with self.assertRaisesRegex(
                    ContractError,
                    "variation|frequency",
                ):
                    validate_completion_receipt(
                        receipt_path,
                        self.config,
                    )

    def test_rejects_submission_mode_method_or_cardinality_mismatch(self) -> None:
        cases = []
        wrong_batch_method = self._sweep()
        wrong_batch_method["blocking_call"]["method"] = "Design.Analyze"
        cases.append(
            (
                self._allocation(),
                wrong_batch_method,
            )
        )
        selected = self.variations[0]
        wrong_single_method = self._sweep("single_variation", selected)
        wrong_single_method["blocking_call"]["method"] = (
            "Optimetrics.SolveSetup"
        )
        cases.append(
            (
                self._allocation(variations=[selected]),
                wrong_single_method,
            )
        )
        wrong_single_count = self._sweep("single_variation", selected)
        wrong_single_count["expected_variations"] = list(self.variations[:2])
        wrong_single_count["completed_variations"] = list(
            self.variations[:2]
        )
        wrong_single_count["point_count"] = 2
        cases.append(
            (
                self._allocation(variations=list(self.variations[:2])),
                wrong_single_count,
            )
        )
        for index, (allocation, sweep) in enumerate(cases):
            with self.subTest(case=index):
                receipt_path, _ = self._write_bundle(
                    allocation=allocation,
                    sweep=sweep,
                )
                with self.assertRaises(ContractError):
                    validate_completion_receipt(receipt_path, self.config)

    def test_rejects_oversubscribed_overlap(self) -> None:
        allocation = self._allocation(cores_per_task=3)
        receipt_path, _ = self._write_bundle(allocation=allocation)
        with self.assertRaisesRegex(ContractError, "超出|预算|overlap"):
            validate_completion_receipt(receipt_path, self.config)

    def test_rejects_wrong_variation_or_frequency(self) -> None:
        wrong_sweep = self._sweep()
        wrong_sweep["expected_variations"][0] = "target_angle=999deg"
        receipt_path, _ = self._write_bundle(sweep=wrong_sweep)
        with self.assertRaises(ContractError):
            validate_completion_receipt(receipt_path, self.config)

        wrong_profile = self._profile()
        wrong_profile["frequency_hz"] += (
            2.0 * self.config["validation"]["frequency_tolerance_hz"]
        )
        receipt_path, _ = self._write_bundle(profile=wrong_profile)
        with self.assertRaisesRegex(ContractError, "频率"):
            validate_completion_receipt(receipt_path, self.config)

    def test_rejects_crash_cancel_traceback_and_fatal_diagnostics(self) -> None:
        for token in (
            "solver crash detected",
            "user cancel requested",
            "Traceback (most recent call last)",
            "Fatal solver error",
            "controller timeout while SolveSetup is still blocking",
        ):
            with self.subTest(token=token):
                sweep = self._sweep()
                sweep["diagnostics"] = [token]
                receipt_path, _ = self._write_bundle(sweep=sweep)
                with self.assertRaisesRegex(
                    ContractError, "异常|取消|traceback|fatal|diagnostic"
                ):
                    validate_completion_receipt(receipt_path, self.config)

    def test_rejects_evidence_outside_configured_roots(self) -> None:
        receipt_path, checkpoint_path = self._write_bundle()
        original = json.loads(receipt_path.read_text(encoding="utf-8"))

        outside_completion = self.root / "outside_completion.json"
        atomic_json(outside_completion, original)
        with self.assertRaisesRegex(ContractError, "受控目录"):
            validate_completion_receipt(outside_completion, self.config)

        outside_allocation = self.root / "outside_allocation.json"
        source_allocation = Path(
            original["evidence"]["batch_allocation"]["path"]
        )
        outside_allocation.write_bytes(source_allocation.read_bytes())
        modified = json.loads(json.dumps(original))
        modified["evidence"]["batch_allocation"] = {
            "path": str(outside_allocation),
            "sha256": sha256_file(outside_allocation),
        }
        atomic_json(receipt_path, modified)
        with self.assertRaisesRegex(ContractError, "受控目录"):
            validate_completion_receipt(receipt_path, self.config)

        outside_checkpoint = self.root / "outside_checkpoint.json"
        outside_checkpoint.write_bytes(checkpoint_path.read_bytes())
        with self.assertRaisesRegex(ContractError, "受控目录"):
            reconcile_checkpoint(outside_checkpoint, self.config)

    def test_rejects_malformed_profile_json(self) -> None:
        receipt_path, _ = self._write_bundle(profile="{not-json")
        with self.assertRaisesRegex(ContractError, "profile.*读取|JSON"):
            validate_completion_receipt(receipt_path, self.config)

    def test_rejects_legacy_nonempty_text_and_self_reported_booleans(self) -> None:
        variation = self.variations[0]
        allocation = self.root / "allocation.log"
        allocation.write_text("synthetic allocation complete\n", encoding="utf-8")
        sweep = self.root / "sweep.log"
        sweep.write_text("synthetic sweep complete\n", encoding="utf-8")
        profile = self.root / "case.profile"
        profile.write_text("synthetic profile evidence\n", encoding="utf-8")
        nfd = self.root / "case.nfd"
        nfd.write_text(nfd_text(), encoding="utf-8")
        receipt = make_receipt(
            "variation_completion",
            self.config,
            status="completed",
            variation=variation,
            evidence={
                "batch_allocation": {
                    "complete": True,
                    "path": str(allocation),
                    "sha256": sha256_file(allocation),
                },
                "batch_sweep": {
                    "complete": True,
                    "path": str(sweep),
                    "sha256": sha256_file(sweep),
                },
                "variation_normal_message_required": False,
                "profile": {
                    "valid": True,
                    "path": str(profile),
                    "sha256": sha256_file(profile),
                },
                "nfd": {"path": str(nfd), "sha256": sha256_file(nfd)},
            },
        )
        receipt_path = self.root / "legacy_completion.json"
        atomic_json(receipt_path, receipt)
        with self.assertRaises(ContractError):
            validate_completion_receipt(receipt_path, self.config)

    def test_rejects_unexplained_serial_fallback(self) -> None:
        allocation = self._allocation()
        allocation["allocations"][0]["mpi_ranks"] = 1
        profile = self._profile()
        profile.update(
            {
                "mpi_ranks": 1,
                "execution_mode": "serial_fallback",
                "serial_fallback_reason": None,
            }
        )
        receipt_path, _ = self._write_bundle(
            allocation=allocation, profile=profile
        )
        with self.assertRaisesRegex(ContractError, "串行|fallback"):
            validate_completion_receipt(receipt_path, self.config)

    def test_checkpoint_rejects_self_reported_completion_booleans(self) -> None:
        _, checkpoint_path = self._write_bundle()
        checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        checkpoint["receipt_paths"][0]["complete"] = True
        atomic_json(checkpoint_path, checkpoint)
        with self.assertRaises(ContractError):
            reconcile_checkpoint(checkpoint_path, self.config)

        _, checkpoint_path = self._write_bundle()
        checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        checkpoint["complete"] = True
        atomic_json(checkpoint_path, checkpoint)
        with self.assertRaises(ContractError):
            reconcile_checkpoint(checkpoint_path, self.config)


if __name__ == "__main__":
    unittest.main()
