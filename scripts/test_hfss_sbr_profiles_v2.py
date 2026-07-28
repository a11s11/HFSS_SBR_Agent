"""Behavior tests for the public v2 profile and compatibility contracts."""
from __future__ import annotations

import contextlib
import copy
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _common
import hfss_sbr
import hfss_sbr_profiles
from _common import ContractError, validate_config
from hfss_sbr_build_ironpython import generate
from hfss_sbr_selfcheck import sample_config


PROFILE_2023 = "hfss-2023.1-legacy"
PROFILE_2026 = "hfss-2026.1-live"
GOLDEN_COMPATIBILITY_MATRIX = {
    "schema": "hfss_sbr_agent/compatibility/v2",
    "profiles": {
        PROFILE_2023: {
            "profile_id": PROFILE_2023,
            "product_version": "2023.1",
            "host": "localhost",
            "host_adapter_id": "hfss-2023.1-com-ironpython-historical",
            "supported_commands": [
                "audit",
                "preflight",
                "build",
                "dso-audit",
                "validate",
                "postprocess",
            ],
            "sbr_contract_sha256": (
                "3ECD347B410B5BF5C57020BC20EA360B"
                "DDFB8C44B37396FD8FA312E52E2FCB08"
            ),
            "source_adapter_capabilities": {
                "offline_validation": True,
                "offline_payload_embedding": True,
                "live_execution": False,
            },
            "nfd_contract": {
                "solution_name_template": "{setup_name} : Sweep",
                "field_type": "ScatteredFields",
                "coordinate_columns_source": "near_field.coordinate_columns",
                "component_columns_source": "near_field.component_columns",
                "complex_pair_order": ["real", "imag"],
            },
            "dso_capabilities": {
                "file_audit": True,
                "live_audit": False,
                "configure": False,
                "restore": False,
            },
            "evidence_level": "historical_offline_contract",
            "profile_descriptor_sha256": (
                "52F8DFDF79477D820BB5AFC054DD7828"
                "7432FAA41F3CD2D0994D1B29408840BC"
            ),
        },
        PROFILE_2026: {
            "profile_id": PROFILE_2026,
            "product_version": "2026.1",
            "host": "localhost",
            "host_adapter_id": (
                "hfss-2026.1-bundled-cpython-desktopplugin"
            ),
            "supported_commands": [
                "audit",
                "preflight",
                "status",
                "build",
                "dso-audit",
                "dso-configure",
                "dso-restore",
                "pilot",
                "run",
                "resume",
                "postprocess",
                "validate",
            ],
            "sbr_contract_sha256": (
                "34A78FBBB3CFE97BD8C4E1D372C5872B"
                "D36EC1146C464A7185F81B0870726661"
            ),
            "source_adapter_capabilities": {
                "offline_validation": True,
                "offline_payload_embedding": True,
                "live_execution": True,
            },
            "nfd_contract": {
                "solution_name_template": "{setup_name} : Sweep",
                "field_type": "ScatteredFields",
                "coordinate_columns_source": "near_field.coordinate_columns",
                "component_columns_source": "near_field.component_columns",
                "complex_pair_order": ["real", "imag"],
            },
            "dso_capabilities": {
                "file_audit": True,
                "live_audit": True,
                "configure": True,
                "restore": True,
            },
            "evidence_level": "current_live_contract",
            "profile_descriptor_sha256": (
                "30122D5CA9B8B3073355BEE41C1B307A"
                "4D5137BEE2816D315433211CB674CC59"
            ),
        },
    },
}


class ProfileV2Tests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="hfss_sbr_profile_v2_"
        )
        self.root = Path(self.temporary.name)
        current = sample_config(self.root)
        self.v1 = copy.deepcopy(current)
        self.v1["schema_version"] = "hfss_sbr_agent/v1"
        self.v1.pop("schema")
        self.v1["toolchain"] = {
            "version": "2026.1",
            "host": "localhost",
        }

    def tearDown(self):
        self.temporary.cleanup()

    def _v2(self, profile_id=PROFILE_2026, product_version="2026.1"):
        value = copy.deepcopy(self.v1)
        value["schema"] = "hfss_sbr_agent/v2"
        value.pop("schema_version")
        value["toolchain"] = {
            "profile_id": profile_id,
            "product_version": product_version,
            "host": "localhost",
        }
        return value

    def _validated_v2(self, profile_id=PROFILE_2026, product_version="2026.1"):
        try:
            return validate_config(self._v2(profile_id, product_version))
        except ContractError as exc:
            self.fail("v2 configuration behavior is missing: %s" % exc)

    def test_v2_accepts_only_the_two_exact_profile_version_pairs(self):
        for profile_id, product_version in (
            (PROFILE_2023, "2023.1"),
            (PROFILE_2026, "2026.1"),
        ):
            checked = self._validated_v2(profile_id, product_version)
            self.assertEqual(checked["toolchain"]["profile_id"], profile_id)
            self.assertEqual(
                checked["toolchain"]["product_version"],
                product_version,
            )

        for profile_id, product_version in (
            (PROFILE_2023, "2023"),
            (PROFILE_2026, "2026"),
            (PROFILE_2023, "2026.1"),
            (PROFILE_2026, "2023.1"),
            (PROFILE_2023, "2023.2"),
            (PROFILE_2026, "2026.2"),
            ("hfss-2024.1-nearest", "2024.1"),
        ):
            with self.subTest(
                profile_id=profile_id,
                product_version=product_version,
            ):
                with self.assertRaises(ContractError):
                    validate_config(self._v2(profile_id, product_version))

    def test_v1_is_migration_only_and_maps_deterministically_to_2026(self):
        with self.assertRaises(ContractError):
            validate_config(copy.deepcopy(self.v1))

        migrate = getattr(_common, "migrate_v1_config", None)
        self.assertIsNotNone(migrate, "v2 migration behavior is missing")
        original = copy.deepcopy(self.v1)
        first = migrate(copy.deepcopy(self.v1))
        second = migrate(copy.deepcopy(self.v1))
        self.assertEqual(first, second)
        self.assertEqual(self.v1, original)
        self.assertNotIn("schema_version", first)
        self.assertEqual(first["schema"], "hfss_sbr_agent/v2")
        self.assertEqual(
            first["toolchain"],
            {
                "profile_id": PROFILE_2026,
                "product_version": "2026.1",
                "host": "localhost",
            },
        )
        self.assertEqual(validate_config(first), first)
        with self.assertRaises(ContractError):
            migrate(first)

    def test_migrate_config_cli_preserves_input_and_refuses_collision(self):
        source = self.root / "v1.json"
        output = self.root / "v2.json"
        source.write_text(
            json.dumps(self.v1, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        original_bytes = source.read_bytes()

        stdout = io.StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                result = hfss_sbr.main(
                    [
                        "migrate-config",
                        "--config",
                        str(source),
                        "--output",
                        str(output),
                    ]
                )
        except SystemExit as exc:
            self.fail("migrate-config command is missing: %s" % exc)
        self.assertEqual(result, 0)
        self.assertEqual(source.read_bytes(), original_bytes)
        migrated = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(validate_config(migrated), migrated)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            collision_result = hfss_sbr.main(
                [
                    "migrate-config",
                    "--config",
                    str(source),
                    "--output",
                    str(output),
                ]
            )
        self.assertEqual(collision_result, 2)
        self.assertIn("拒绝碰撞", stderr.getvalue())

    def test_migrate_config_rejects_race_collision_without_changing_files(self):
        source = self.root / "race-v1.json"
        output = self.root / "race-v2.json"
        source.write_text(
            json.dumps(self.v1, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        input_bytes = source.read_bytes()
        collision_bytes = b"independent competing output\n"
        real_resolve_output = hfss_sbr.resolve_output

        def resolve_then_compete(path, *args, **kwargs):
            resolved = real_resolve_output(path, *args, **kwargs)
            resolved.write_bytes(collision_bytes)
            return resolved

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(
                hfss_sbr,
                "resolve_output",
                side_effect=resolve_then_compete,
            ),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            result = hfss_sbr.main(
                [
                    "migrate-config",
                    "--config",
                    str(source),
                    "--output",
                    str(output),
                ]
            )

        self.assertEqual(result, 2)
        self.assertEqual(source.read_bytes(), input_bytes)
        self.assertEqual(output.read_bytes(), collision_bytes)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("拒绝碰撞", stderr.getvalue())

    def test_compatibility_cli_emits_the_exact_verified_matrix(self):
        self.assertEqual(
            hfss_sbr.compatibility_matrix(),
            GOLDEN_COMPATIBILITY_MATRIX,
        )

        stdout = io.StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                result = hfss_sbr.main(["compatibility"])
        except SystemExit as exc:
            self.fail("compatibility command is missing: %s" % exc)
        self.assertEqual(result, 0)
        self.assertEqual(
            json.loads(stdout.getvalue()),
            GOLDEN_COMPATIBILITY_MATRIX,
        )

    def test_frozen_profile_and_sbr_artifacts_are_hash_verified(self):
        load_descriptor = getattr(
            hfss_sbr,
            "load_profile_descriptor",
            None,
        )
        load_contract = getattr(hfss_sbr, "load_profile_sbr_contract", None)
        self.assertIsNotNone(load_descriptor, "profile loader is missing")
        self.assertIsNotNone(load_contract, "profile contract loader is missing")
        for profile_id in (PROFILE_2023, PROFILE_2026):
            descriptor = load_descriptor(profile_id)
            contract = load_contract(profile_id)
            self.assertEqual(descriptor["profile_id"], profile_id)
            self.assertEqual(
                descriptor["sbr_contract_sha256"],
                contract["sha256"],
            )
            self.assertEqual(
                contract["document"]["schema"],
                "hfss_sbr_agent/sbr_contract/v2",
            )

        legacy_design = load_contract(PROFILE_2023)["document"]["new_design"]
        self.assertEqual(
            legacy_design,
            {
                "insert_design": {
                    "method": "Project.InsertDesign",
                    "positional_args": [
                        "HFSS",
                        {"$placeholder": "model.design_name"},
                        "SBR+",
                        "",
                    ],
                },
                "set_solution_type": None,
            },
        )
        current_design = load_contract(PROFILE_2026)["document"]["new_design"]
        self.assertEqual(
            current_design["insert_design"]["positional_args"][2],
            "DrivenModal",
        )
        self.assertEqual(
            current_design["set_solution_type"]["positional_args"][0],
            "SBR+",
        )

    def test_profile_and_sbr_artifact_drift_fail_closed(self):
        source_root = Path(hfss_sbr_profiles.__file__).resolve().parent
        stems = {
            PROFILE_2023: "hfss2023_1",
            PROFILE_2026: "hfss2026_1",
        }
        loaders = {
            "profile": hfss_sbr_profiles.load_profile_descriptor,
            "sbr_contract": hfss_sbr_profiles.load_profile_sbr_contract,
        }
        for profile_id, stem in stems.items():
            for artifact_class, loader in loaders.items():
                for drift in (
                    "artifact_bytes",
                    "sidecar_hash",
                    "sidecar_filename",
                ):
                    with self.subTest(
                        profile_id=profile_id,
                        artifact_class=artifact_class,
                        drift=drift,
                    ):
                        case_root = (
                            self.root
                            / profile_id
                            / artifact_class
                            / drift
                        )
                        case_root.mkdir(parents=True)
                        for suffix in (
                            "_profile.json",
                            "_profile.sha256",
                            "_sbr_contract.json",
                            "_sbr_contract.sha256",
                        ):
                            shutil.copyfile(
                                source_root / (stem + suffix),
                                case_root / (stem + suffix),
                            )
                        artifact = case_root / (
                            stem
                            + (
                                "_profile.json"
                                if artifact_class == "profile"
                                else "_sbr_contract.json"
                            )
                        )
                        sidecar = artifact.with_suffix(".sha256")
                        if drift == "artifact_bytes":
                            artifact.write_bytes(
                                artifact.read_bytes() + b" "
                            )
                        else:
                            fields = sidecar.read_text(
                                encoding="ascii"
                            ).split()
                            if drift == "sidecar_hash":
                                fields[0] = (
                                    ("0" if fields[0][0] != "0" else "1")
                                    + fields[0][1:]
                                )
                            else:
                                fields[1] = "wrong-" + fields[1]
                            sidecar.write_text(
                                "%s  %s\n" % (fields[0], fields[1]),
                                encoding="ascii",
                            )
                        with (
                            mock.patch.object(
                                hfss_sbr_profiles,
                                "__file__",
                                str(case_root / "hfss_sbr_profiles.py"),
                            ),
                            self.assertRaisesRegex(
                                ContractError,
                                (
                                    "SHA256 drift"
                                    if drift == "artifact_bytes"
                                    else "sidecar mismatch"
                                ),
                            ),
                        ):
                            loader(profile_id)

    def test_offline_builder_routes_new_design_shape_by_profile(self):
        for profile_id, version, insertion, set_solution in (
            (
                PROFILE_2023,
                "2023.1",
                'InsertDesign("HFSS", P["design_name"], "SBR+", "")',
                False,
            ),
            (
                PROFILE_2026,
                "2026.1",
                'InsertDesign("HFSS", P["design_name"], "DrivenModal", "")',
                True,
            ),
        ):
            with self.subTest(profile_id=profile_id):
                config = self._validated_v2(profile_id, version)
                output = (
                    Path(config["exports"]["payload_dir"])
                    / ("%s.py" % version)
                )
                result = generate(config, output)
                text = output.read_text(encoding="utf-8")
                self.assertIn(insertion, text)
                self.assertEqual(
                    'oDesign.SetSolutionType(' in text,
                    set_solution,
                )
                self.assertEqual(
                    result["frozen_contract_sha256"],
                    hfss_sbr.load_profile_sbr_contract(profile_id)["sha256"],
                )


if __name__ == "__main__":
    unittest.main()
