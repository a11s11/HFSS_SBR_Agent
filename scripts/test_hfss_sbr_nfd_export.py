"""Offline Fake AEDT tests for the live profile/NFD export transaction."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _common import (
    ContractError,
    atomic_json,
    canonical_json_hash,
    config_binding,
    sha256_bytes,
    sha256_file,
    utc_now,
    validate_config,
)
from hfss_sbr_build_ironpython import (
    MODEL_FINGERPRINT_VARIABLE,
    model_contract_fingerprint,
)
import hfss_sbr_nfd_export as nfd_export_module
from hfss_sbr_nfd_export import export_profile_and_nfd
from hfss_sbr_profiles import profile_binding
from hfss_sbr_selfcheck import nfd_text, sample_config


class FakeSolutions:
    def __init__(self, variations=None):
        self.variations = list(
            variations
            if variations is not None
            else ["target_angle='0deg'", "target_angle='1deg'"]
        )
        self.queries = []
        self.edit_calls = []

    def EditSources(self, payload):
        self.edit_calls.append(payload)

    def GetAvailableVariations(self, solution_name):
        self.queries.append(solution_name)
        return list(self.variations)


class FakeRadField:
    def __init__(self, mode="good"):
        self.mode = mode
        self.calls = []

    def ExportRadiationFieldsToFile(self, payload):
        self.calls.append(payload)
        values = dict(zip(payload[0::2], payload[1::2]))
        destination = Path(values["ExportFileName:="])
        text = nfd_text()
        if self.mode == "empty_header":
            text = "# Public synthetic NFD\n"
        elif self.mode == "wrong_frequency":
            text = nfd_text(frequency=2.0)
        elif self.mode == "wrong_coordinate":
            lines = nfd_text().splitlines()
            values_row = lines[2].split()
            values_row[1] = "9"
            lines[2] = " ".join(values_row)
            text = "\n".join(lines) + "\n"
        elif self.mode == "wrong_columns":
            text = nfd_text(bad_columns=True)
        elif self.mode == "zero_field":
            text = nfd_text(zero_ez=True)
        destination.write_text(text, encoding="utf-8")

class FakeAnalysis:
    def GetSetups(self):
        return ["SBRSetup"]


class FakeOptimetrics:
    def GetSetupNames(self):
        return ["AngleSweep"]


class FakeDesign:
    def __init__(
        self,
        *,
        variations=None,
        nfd_mode="good",
        model_fingerprint=None,
    ):
        self.solutions = FakeSolutions(variations)
        self.rad_field = FakeRadField(nfd_mode)
        self.profile_calls = []
        self.model_fingerprint = model_fingerprint

    def GetModule(self, name):
        if name == "Solutions":
            return self.solutions
        if name == "RadField":
            return self.rad_field
        if name == "AnalysisSetup":
            return FakeAnalysis()
        if name == "Optimetrics":
            return FakeOptimetrics()
        raise AssertionError("unexpected module: %s" % name)

    def GetName(self):
        return "RotatingFinitePlate"

    def GetVariableValue(self, name):
        if name != MODEL_FINGERPRINT_VARIABLE:
            raise AssertionError("unexpected variable: %s" % name)
        return '"' + str(self.model_fingerprint) + '"'

    def ExportProfile(self, setup_name, variation_key, path, include_children):
        self.profile_calls.append(
            (setup_name, variation_key, path, include_children)
        )
        Path(path).write_text(
            "Public synthetic strict profile\nNormal Completion\n",
            encoding="utf-8",
        )

class FakeProject:
    def __init__(self, design, project_path):
        self.design = design
        self.project_path = project_path

    def GetName(self):
        return "PublicSbrExample"

    def GetPath(self):
        return str(self.project_path)

    def GetActiveDesign(self):
        return self.design


class FakeDesktop:
    def __init__(self, design, project_path):
        self.project = FakeProject(design, project_path)

    def GetVersion(self):
        return "2026.1.0"

    def GetProcessID(self):
        return 4321

    def GetDesktopConfiguration(self):
        return "All"

    def GetActiveProject(self):
        return self.project


class FakeConnection:
    def __init__(self, design, project_path):
        self.host = "localhost"
        self.port = 50051
        self.desktop = FakeDesktop(design, project_path)


def strict_profile_auditor(path, config, variation_key):
    text = Path(path).read_text(encoding="utf-8")
    if "Normal Completion" not in text:
        raise ContractError("profile lacks strict completion marker")
    return {
        "schema_version": "public_test/strict_profile_audit/v1",
        "sha256": sha256_file(path),
        "variation_key": variation_key,
        "integrity_scope": "raw_profile_only",
    }


class LiveNfdExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="hfss_live_nfd_export_"
        )
        self.root = Path(self.temporary.name)
        self.source_payload = [
            [
                "FieldType:=",
                "ScatteredFields",
                "IncludePortPostProcessing:=",
                False,
                "SpecifySystemPower:=",
                False,
                "UsePerElementArrayPower:=",
                True,
            ],
            [
                "Name:=",
                "PublicArraySource",
                "Magnitude:=",
                "1W",
                "Phase:=",
                "0deg",
            ],
        ]
        raw_config = sample_config(self.root)
        raw_config["model"]["source_adapter"]["parameters"][
            "scattered_field_source_contract"
        ] = {
            "sha256": canonical_json_hash(self.source_payload),
            "payload": self.source_payload,
        }
        self.config = validate_config(raw_config)
        self.profile_path = (
            Path(self.config["exports"]["receipt_dir"]) / "angle_000.prof"
        )
        self.nfd_path = (
            Path(self.config["exports"]["nfd_dir"]) / "angle_000.nfd"
        )
        self.export_receipt_path = (
            Path(self.config["exports"]["receipt_dir"])
            / "angle_000_export.json"
        )
        self.source_contract = {
            "schema_version": (
                "hfss_sbr_agent/scattered_source_payload/v1"
            ),
            "config_semantic_sha256": config_binding(self.config)[
                "config_semantic_sha256"
            ],
            "profile": profile_binding(self.config),
            "payload_sha256": canonical_json_hash(self.source_payload),
            "payload": self.source_payload,
        }
        self.identity_binding = {
            "schema_version": "hfss_sbr_agent/live_design_identity/v1",
            "host": "localhost",
            "transport": "DesktopPlugin",
            "version": "2026.1",
            "pid": 4321,
            "endpoint_port": 50051,
            "desktop_configuration": "All",
            "project_path": str(
                Path(self.config["project_path"]).resolve()
            ),
            "project_name": self.config["model"]["project_name"],
            "design_name": self.config["model"]["design_name"],
            "profile": profile_binding(
                self.config,
                actual_product_version="2026.1",
            ),
        }
        self.parent_live_execution = (
            Path(self.config["exports"]["receipt_dir"])
            / "parent_live_execution.json"
        )
        self.parent_live_execution.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(
            self.parent_live_execution,
            {
                "schema_version": "hfss_sbr_agent/live_execution/v1",
                "started_utc": utc_now(),
                "created_utc": utc_now(),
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
                            str(
                                Path(
                                    self.config["project_path"]
                                ).resolve()
                            )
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
                    "expected_variations": [
                        "target_angle=0deg",
                        "target_angle=1deg",
                        "target_angle=2deg",
                    ],
                    "model_fingerprint_variable": (
                        MODEL_FINGERPRINT_VARIABLE
                    ),
                    "model_contract_fingerprint": (
                        model_contract_fingerprint(self.config)
                    ),
                    "profile": profile_binding(self.config),
                },
                "identity_readback": {
                    "host": "localhost",
                    "transport": "DesktopPlugin",
                    "version": "2026.1.0",
                    "pid": 4321,
                    "endpoint_port": 50051,
                    "endpoint_verified_by_connect": True,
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
                        "setup": "AngleSweep",
                        "invocation_started_utc": utc_now(),
                        "returned": True,
                        "returned_utc": utc_now(),
                    }
                ],
                "release": {
                    "attempted": True,
                    "count": 1,
                    "succeeded": True,
                },
            },
        )

    def tearDown(self):
        self.temporary.cleanup()

    def _run(self, design=None):
        design = design or FakeDesign()
        if design.model_fingerprint is None:
            design.model_fingerprint = model_contract_fingerprint(self.config)
        return export_profile_and_nfd(
            FakeConnection(design, self.config["project_path"]),
            self.config,
            requested_variation="target_angle=0deg",
            parent_live_execution=self.parent_live_execution,
            profile_output=self.profile_path,
            nfd_output=self.nfd_path,
            export_receipt_output=self.export_receipt_path,
            profile_auditor=strict_profile_auditor,
            source_contract=self.source_contract,
            identity_binding=self.identity_binding,
        )

    def _connection(self, design):
        if design.model_fingerprint is None:
            design.model_fingerprint = model_contract_fingerprint(self.config)
        return FakeConnection(design, self.config["project_path"])

    def _assert_no_artifacts(self):
        self.assertFalse(self.profile_path.exists())
        self.assertFalse(self.nfd_path.exists())
        self.assertFalse(self.export_receipt_path.exists())
        for root in (
            Path(self.config["exports"]["receipt_dir"]),
            Path(self.config["exports"]["nfd_dir"]),
        ):
            if root.exists():
                self.assertEqual(
                    [path for path in root.iterdir() if ".tmp-" in path.name],
                    [],
                )

    def test_exact_aedt_api_shape_and_atomic_commit(self):
        design = FakeDesign()
        result = self._run(design)

        self.assertEqual(
            design.solutions.queries, ["SBRSetup : Sweep"]
        )
        self.assertEqual(len(design.solutions.edit_calls), 1)
        self.assertEqual(
            design.solutions.edit_calls[0],
            self.source_payload,
        )
        self.assertEqual(
            design.profile_calls[0][0:2],
            ("SBRSetup", "target_angle='0deg'"),
        )
        self.assertTrue(design.profile_calls[0][3])

        payload = design.rad_field.calls[0]
        values = dict(zip(payload[0::2], payload[1::2]))
        self.assertEqual(values["SetupName:="], "ReceiveLine")
        self.assertEqual(values["IntrinsicVariationKey:="], "Freq='1Hz'")
        self.assertEqual(
            values["DesignVariationKey:="], "target_angle='0deg'"
        )
        self.assertEqual(values["SolutionName:="], "SBRSetup : Sweep")
        self.assertNotIn("ScatteredFields", values["SolutionName:="])

        self.assertTrue(self.profile_path.is_file())
        self.assertTrue(self.nfd_path.is_file())
        self.assertEqual(result["field_type"], "ScatteredFields")
        self.assertEqual(
            result["design_variation_key"], "target_angle='0deg'"
        )
        self.assertEqual(result["solution_name"], "SBRSetup : Sweep")
        self.assertFalse(result["formal_completion_created"])
        self.assertEqual(
            result["source_payload_sha256"],
            canonical_json_hash(self.source_payload),
        )
        self.assertEqual(
            result["identity_binding"]["pid"],
            self.identity_binding["pid"],
        )
        self.assertEqual(
            result["identity_binding"]["project_path"],
            self.identity_binding["project_path"],
        )
        self.assertEqual(
            result["profile"]["sha256"], sha256_file(self.profile_path)
        )
        self.assertEqual(result["nfd"]["sha256"], sha256_file(self.nfd_path))
        self.assertEqual(
            result["live_identity_readback"]["model_contract_fingerprint"],
            model_contract_fingerprint(self.config),
        )

    def test_all_three_outputs_are_reserved_with_one_variation_bound_token(self):
        paths = (
            self.profile_path,
            self.nfd_path,
            self.export_receipt_path,
        )

        class ReservationInspectingDesign(FakeDesign):
            inspected = False

            def GetVariableValue(inner_self, name):
                markers = [
                    json.loads(path.read_text(encoding="utf-8"))
                    for path in paths
                ]
                self.assertEqual(
                    len(
                        {
                            marker["reservation_token"]
                            for marker in markers
                        }
                    ),
                    1,
                )
                self.assertTrue(
                    all(
                        marker["requested_variation"]
                        == "target_angle=0deg"
                        for marker in markers
                    )
                )
                self.assertTrue(
                    all(
                        marker["status"]
                        == "reserved_before_live_export"
                        for marker in markers
                    )
                )
                inner_self.inspected = True
                return super().GetVariableValue(name)

        design = ReservationInspectingDesign()
        self._run(design)
        self.assertTrue(design.inspected)
        self.assertNotEqual(
            self.profile_path.read_bytes(),
            self.nfd_path.read_bytes(),
        )
        self.assertEqual(
            json.loads(
                self.export_receipt_path.read_text(encoding="utf-8")
            )["requested_variation"],
            "target_angle=0deg",
        )

    def test_parent_receipt_hash_uses_same_bytes_snapshot_as_parse(self):
        original = nfd_export_module.sha256_file
        parent = self.parent_live_execution.resolve()

        def reject_second_parent_read(path):
            if Path(path).resolve() == parent:
                raise AssertionError(
                    "parent receipt must not be reopened for hashing"
                )
            return original(path)

        with mock.patch.object(
            nfd_export_module,
            "sha256_file",
            side_effect=reject_second_parent_read,
        ):
            result = self._run()
        self.assertEqual(
            result["parent_live_execution"]["sha256"],
            sha256_bytes(self.parent_live_execution.read_bytes()),
        )

    def test_model_fingerprint_drift_fails_before_source_or_export_calls(self):
        design = FakeDesign(model_fingerprint="0" * 64)
        with self.assertRaisesRegex(ContractError, "fingerprint"):
            self._run(design)
        self.assertEqual(design.solutions.queries, [])
        self.assertEqual(design.solutions.edit_calls, [])
        self.assertEqual(design.profile_calls, [])
        self.assertEqual(design.rad_field.calls, [])
        self._assert_no_artifacts()

    def test_unreturned_or_malformed_solver_call_is_not_export_eligible(self):
        receipt = json.loads(
            self.parent_live_execution.read_text(encoding="utf-8")
        )
        receipt["solver_calls"][0]["returned"] = False
        receipt["solver_calls"][0]["returned_utc"] = None
        atomic_json(self.parent_live_execution, receipt)
        with self.assertRaisesRegex(ContractError, "did not return"):
            self._run()
        self._assert_no_artifacts()

    def test_resume_parent_requires_bound_idle_audit(self):
        receipt = json.loads(
            self.parent_live_execution.read_text(encoding="utf-8")
        )
        receipt["action"] = "resume"
        receipt["solver_calls"] = [
            {
                "method": "Design.Analyze",
                "variation": "target_angle=0deg",
                "invocation_started_utc": utc_now(),
                "returned": True,
                "returned_utc": utc_now(),
            }
        ]
        atomic_json(self.parent_live_execution, receipt)
        with self.assertRaisesRegex(ContractError, "idle audit"):
            self._run()
        self._assert_no_artifacts()

    def test_preexisting_output_is_preserved_and_no_live_call_occurs(self):
        original = b"preexisting public fixture"
        self.nfd_path.parent.mkdir(parents=True, exist_ok=True)
        self.nfd_path.write_bytes(original)
        design = FakeDesign()
        with self.assertRaisesRegex(ContractError, "覆盖"):
            self._run(design)
        self.assertEqual(self.nfd_path.read_bytes(), original)
        self.assertEqual(design.solutions.queries, [])
        self.assertFalse(self.profile_path.exists())
        self.assertFalse(self.export_receipt_path.exists())

    def test_partial_reservation_write_is_cleaned_without_live_calls(self):
        design = FakeDesign()
        with mock.patch.object(
            nfd_export_module.os,
            "write",
            return_value=0,
        ):
            with self.assertRaisesRegex(OSError, "zero bytes"):
                self._run(design)
        self.assertEqual(design.solutions.queries, [])
        self._assert_no_artifacts()

    def test_reservation_drift_is_rejected_without_deleting_foreign_file(self):
        foreign = b"foreign replacement"

        class DriftDesign(FakeDesign):
            def GetVariableValue(inner_self, name):
                self.profile_path.write_bytes(foreign)
                return super().GetVariableValue(name)

        design = DriftDesign()
        with self.assertRaisesRegex(ContractError, "预留.*漂移"):
            self._run(design)
        self.assertEqual(self.profile_path.read_bytes(), foreign)
        self.assertFalse(self.nfd_path.exists())
        self.assertFalse(self.export_receipt_path.exists())
        self.assertEqual(len(design.solutions.edit_calls), 1)

    def test_profile_auditor_is_mandatory_and_default_fails_closed(self):
        design = FakeDesign()
        with self.assertRaisesRegex(ContractError, "profile_auditor"):
            export_profile_and_nfd(
                self._connection(design),
                self.config,
                requested_variation="target_angle=0deg",
                parent_live_execution=self.parent_live_execution,
                profile_output=self.profile_path,
                nfd_output=self.nfd_path,
                export_receipt_output=self.export_receipt_path,
                profile_auditor=None,
                source_contract=self.source_contract,
                identity_binding=self.identity_binding,
            )
        self.assertEqual(design.solutions.edit_calls, [])
        self._assert_no_artifacts()

    def test_identity_binding_drift_fails_before_aedt_calls(self):
        cases = (
            ("project_path", str(self.root / "other.aedt")),
            ("project_name", "OtherProject"),
            ("design_name", "OtherDesign"),
            ("version", "2026.2"),
            ("pid", 0),
            ("endpoint_port", 70000),
        )
        for key, value in cases:
            with self.subTest(key=key):
                design = FakeDesign()
                identity = dict(self.identity_binding)
                identity[key] = value
                with self.assertRaisesRegex(ContractError, "identity"):
                    export_profile_and_nfd(
                        self._connection(design),
                        self.config,
                        requested_variation="target_angle=0deg",
                        parent_live_execution=self.parent_live_execution,
                        profile_output=self.profile_path,
                        nfd_output=self.nfd_path,
                        export_receipt_output=self.export_receipt_path,
                        profile_auditor=strict_profile_auditor,
                        source_contract=self.source_contract,
                        identity_binding=identity,
                    )
                self.assertEqual(design.solutions.queries, [])
                self.assertEqual(design.solutions.edit_calls, [])
                self._assert_no_artifacts()

    def test_output_roots_fail_before_aedt_calls(self):
        design = FakeDesign()
        outside = self.root / "outside.nfd"
        with self.assertRaisesRegex(ContractError, "受控"):
            export_profile_and_nfd(
                self._connection(design),
                self.config,
                requested_variation="target_angle=0deg",
                parent_live_execution=self.parent_live_execution,
                profile_output=self.profile_path,
                nfd_output=outside,
                export_receipt_output=self.export_receipt_path,
                profile_auditor=strict_profile_auditor,
                source_contract=self.source_contract,
                identity_binding=self.identity_binding,
            )
        self.assertEqual(design.solutions.edit_calls, [])
        self._assert_no_artifacts()

    def test_source_contract_hash_or_shape_fails_before_aedt_calls(self):
        cases = []
        wrong_hash = dict(self.source_contract)
        wrong_hash["payload_sha256"] = "0" * 64
        cases.append(wrong_hash)
        wrong_field = dict(self.source_contract)
        wrong_field["payload"] = [
            list(self.source_payload[0]),
            list(self.source_payload[1]),
        ]
        wrong_field["payload"][0][1] = "TotalFields"
        wrong_field["payload_sha256"] = canonical_json_hash(
            wrong_field["payload"]
        )
        cases.append(wrong_field)
        wrong_binding = dict(self.source_contract)
        wrong_binding["config_semantic_sha256"] = "0" * 64
        cases.append(wrong_binding)
        wrong_profile = dict(self.source_contract)
        wrong_profile["profile"] = profile_binding(
            validate_config(
                {
                    **sample_config(self.root / "legacy"),
                    "toolchain": {
                        "profile_id": "hfss-2023.1-legacy",
                        "product_version": "2023.1",
                        "host": "localhost",
                    },
                }
            )
        )
        cases.append(wrong_profile)
        for index, source_contract in enumerate(cases):
            with self.subTest(index=index):
                design = FakeDesign()
                with self.assertRaisesRegex(
                    ContractError,
                    "source|profile binding",
                ):
                    export_profile_and_nfd(
                        self._connection(design),
                        self.config,
                        requested_variation="target_angle=0deg",
                        parent_live_execution=self.parent_live_execution,
                        profile_output=self.profile_path,
                        nfd_output=self.nfd_path,
                        export_receipt_output=self.export_receipt_path,
                        profile_auditor=strict_profile_auditor,
                        source_contract=source_contract,
                        identity_binding=self.identity_binding,
                    )
                self.assertEqual(design.solutions.queries, [])
                self.assertEqual(design.solutions.edit_calls, [])
                self._assert_no_artifacts()

    def test_missing_or_ambiguous_exact_variation_is_rejected(self):
        cases = (
            ["target_angle='1deg'"],
            ["target_angle='0deg'", "target_angle='0.0deg'"],
            ["unrelated='0deg'"],
        )
        for index, variations in enumerate(cases):
            with self.subTest(index=index):
                design = FakeDesign(variations=variations)
                with self.assertRaisesRegex(ContractError, "variation"):
                    self._run(design)
                self._assert_no_artifacts()

    def test_invalid_profile_callback_prevents_nfd_export_and_commit(self):
        design = FakeDesign()

        def reject_profile(path, config, variation_key):
            raise ContractError("strict profile rejected")

        with self.assertRaisesRegex(ContractError, "profile"):
            export_profile_and_nfd(
                self._connection(design),
                self.config,
                requested_variation="target_angle=0deg",
                parent_live_execution=self.parent_live_execution,
                profile_output=self.profile_path,
                nfd_output=self.nfd_path,
                export_receipt_output=self.export_receipt_path,
                profile_auditor=reject_profile,
                source_contract=self.source_contract,
                identity_binding=self.identity_binding,
            )
        self.assertEqual(design.rad_field.calls, [])
        self._assert_no_artifacts()

    def test_invalid_nfd_never_commits_profile_or_nfd(self):
        modes = (
            "empty_header",
            "wrong_frequency",
            "wrong_coordinate",
            "wrong_columns",
            "zero_field",
        )
        for mode in modes:
            with self.subTest(mode=mode):
                design = FakeDesign(nfd_mode=mode)
                with self.assertRaises(ContractError):
                    self._run(design)
                self._assert_no_artifacts()


if __name__ == "__main__":
    unittest.main()
