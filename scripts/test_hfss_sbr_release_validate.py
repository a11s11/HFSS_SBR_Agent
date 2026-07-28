"""Offline tests for the repeatable v2 release validator."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

SCRIPT_ROOT = Path(__file__).resolve().parent
if str(SCRIPT_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPT_ROOT))

from hfss_sbr_profiles import compatibility_matrix
import hfss_sbr_release_validate as release_validator
from _common import ContractError as PublicContractError
from hfss_sbr_release_validate import (
    GOLDEN_MATRIX_PATH,
    ReleaseValidationError,
    release_tree_files,
    run_forward_scenarios,
    validate_release_tree,
)


ROOT = Path(__file__).resolve().parents[1]
ContractError = ReleaseValidationError


class ReleaseValidationTests(unittest.TestCase):
    def _copy_release_tree(self, destination: Path) -> Path:
        install_root = destination / "hfss-sbr-agent"
        for relative in release_tree_files(
            ROOT,
            use_git_index=(ROOT / ".git").exists(),
        ):
            target = install_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / relative, target)
        return install_root

    @staticmethod
    def _rewrite_sidecar(target: Path) -> None:
        digest = hashlib.sha256(target.read_bytes()).hexdigest().upper()
        target.with_suffix(".sha256").write_text(
            f"{digest}  {target.name}\n",
            encoding="ascii",
        )

    def test_golden_matrix_is_independent_and_exact(self) -> None:
        golden = json.loads(GOLDEN_MATRIX_PATH.read_text(encoding="utf-8"))
        self.assertEqual(golden, compatibility_matrix())

    def test_current_tracked_release_tree_passes(self) -> None:
        self.assertTrue(issubclass(ReleaseValidationError, PublicContractError))
        result = validate_release_tree(
            ROOT,
            use_git_index=(ROOT / ".git").exists(),
        )
        self.assertEqual(result["status"], "pass")
        self.assertGreater(result["file_count"], 60)
        self.assertEqual(
            result["compatibility_matrix"]["status"],
            "exact_target_cli_and_golden_match",
        )
        self.assertEqual(result["privacy_scan"]["status"], "pass")
        self.assertEqual(result["privacy_scan"]["hit_count"], 0)
        self.assertEqual(result["markdown_links"], "pass")
        self.assertEqual(result["utf8"], "pass")

    def test_archive_layout_excludes_private_and_transient_content(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            install_root = self._copy_release_tree(Path(name))
            files = release_tree_files(install_root, use_git_index=False)
            self.assertNotIn(".git/config", files)
            result = validate_release_tree(
                install_root,
                use_git_index=False,
                require_install_root_name=True,
            )
            self.assertEqual(result["status"], "pass")

            private = install_root / "private.txt"
            private.write_text(
                "input=" + "F:" + "/private-study/research.aedt\n",
                encoding="utf-8",
            )
            with self.assertRaises(ContractError):
                validate_release_tree(
                    install_root,
                    use_git_index=False,
                    require_install_root_name=True,
                )

    def test_nonexistent_or_mutated_target_tree_cannot_borrow_source_logic(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as name:
            temporary = Path(name)
            nonexistent = temporary / "missing-skill"
            with self.assertRaises(ContractError):
                validate_release_tree(nonexistent, use_git_index=False)
            with self.assertRaises(ContractError):
                run_forward_scenarios(nonexistent, temporary / "forward")

            mutations = (
                "profile",
                "contract",
                "dependency",
                "cli",
                "scenario",
            )
            for mutation in mutations:
                with self.subTest(mutation=mutation):
                    install_root = self._copy_release_tree(
                        temporary / mutation
                    )
                    if mutation == "profile":
                        target = (
                            install_root
                            / "scripts"
                            / "hfss2026_1_profile.json"
                        )
                        value = json.loads(target.read_text(encoding="utf-8"))
                        value["evidence_level"] = "forged_live_contract"
                        target.write_text(
                            json.dumps(value, indent=2) + "\n",
                            encoding="utf-8",
                        )
                        self._rewrite_sidecar(target)
                    elif mutation == "contract":
                        target = (
                            install_root
                            / "scripts"
                            / "hfss2026_1_sbr_contract.json"
                        )
                        value = json.loads(target.read_text(encoding="utf-8"))
                        value["new_design"]["insert_design"][
                            "positional_args"
                        ][2] = "SBR+"
                        target.write_text(
                            json.dumps(value, indent=2) + "\n",
                            encoding="utf-8",
                        )
                        self._rewrite_sidecar(target)
                    elif mutation == "cli":
                        target = install_root / "scripts" / "hfss_sbr.py"
                        source = target.read_text(encoding="utf-8")
                        forged = source.replace(
                            "compatibility_matrix(),",
                            '{"schema": "forged-target-cli"},',
                            1,
                        )
                        self.assertNotEqual(source, forged)
                        target.write_text(
                            forged,
                            encoding="utf-8",
                        )
                    elif mutation == "dependency":
                        target = install_root / "scripts" / "_common.py"
                        source = target.read_text(encoding="utf-8")
                        sentinel = (
                            'raise RuntimeError("TARGET_DEPENDENCY_PROBE")\n'
                        )
                        forged = source.replace(
                            "from __future__ import annotations\n",
                            "from __future__ import annotations\n\n"
                            + sentinel,
                            1,
                        )
                        self.assertNotEqual(source, forged)
                        target.write_text(forged, encoding="utf-8")
                    else:
                        target = (
                            install_root
                            / "scripts"
                            / "hfss_sbr_forward_probe.py"
                        )
                        self.assertTrue(
                            target.exists(),
                            "forward probe must be an archived target artifact",
                        )
                        source = target.read_text(encoding="utf-8")
                        forged = source.replace(
                            '"no_solve_rotating_plate_payload": "pass"',
                            '"no_solve_rotating_plate_payload": "forged"',
                            1,
                        )
                        self.assertNotEqual(source, forged)
                        target.write_text(
                            forged,
                            encoding="utf-8",
                        )
                    with self.assertRaises(ContractError):
                        validate_release_tree(
                            install_root,
                            use_git_index=False,
                            require_install_root_name=True,
                        )
                    with self.assertRaises(ContractError):
                        forward_root = (
                            temporary / (mutation + "-forward")
                        )
                        run_forward_scenarios(
                            install_root,
                            forward_root,
                        )
                    self.assertFalse(
                        forward_root.exists(),
                        "target mutation must fail before forward workspace",
                    )

    def test_explicit_privacy_classes_fail_for_tree_and_zip_fixtures(
        self,
    ) -> None:
        text_probes = (
            "path=" + "/root/" + "private/input.aedt",
            "path=" + "/tmp/" + "private/input.aedt",
            "path=" + "/data/" + "private/input.aedt",
            "path=" + "/home/" + "alice",
            "path=" + "/Users/" + "alice",
            "path=" + chr(92) * 2 + "server" + chr(92) + "share",
            "path="
            + chr(92) * 2
            + "server"
            + chr(92)
            + "share"
            + chr(92)
            + "folder"
            + chr(92)
            + "input.aedt",
            "github_" + "token=ghp_PUBLICFIXTURE",
            "HF_" + "TOKEN=hf_PUBLICFIXTURE",
            "refresh_" + "token=PUBLICFIXTURE",
            "Authorization" + ": Bearer PUBLICFIXTURE",
            "ANSYSLMD_" + "LICENSE_FILE=" + "10" + "55@private-host",
            "ANSYSEM_" + "LICENSE_FILE=" + "10" + "55@private-host",
            "LM_" + "LICENSE_FILE=" + "10" + "55@private-host",
            "HKEY_" + "LOCAL_MACHINE"
            + chr(92)
            + "Software"
            + chr(92)
            + "Private",
            "HKEY_" + "CURRENT_USER"
            + chr(92)
            + "Software"
            + chr(92)
            + "Private",
            "Windows Registry Editor Version " + "5.00",
            '"pid": 8372',
            '"endpoint_port": 51377',
        )
        with tempfile.TemporaryDirectory() as name:
            temporary = Path(name)
            for index, probe in enumerate(text_probes):
                with self.subTest(probe=index):
                    install_root = self._copy_release_tree(
                        temporary / ("text-%d" % index)
                    )
                    (install_root / "private.txt").write_text(
                        probe + "\n",
                        encoding="utf-8",
                    )
                    with self.assertRaises(ContractError):
                        validate_release_tree(
                            install_root,
                            use_git_index=False,
                            require_install_root_name=True,
                        )
            for suffix in (".wer", ".reg", ".WER", ".REG"):
                with self.subTest(suffix=suffix):
                    install_root = self._copy_release_tree(
                        temporary / ("suffix-" + suffix[1:])
                    )
                    (install_root / ("private" + suffix)).write_text(
                        "synthetic forbidden record\n",
                        encoding="utf-8",
                    )
                    with self.assertRaises(ContractError):
                        validate_release_tree(
                            install_root,
                            use_git_index=False,
                            require_install_root_name=True,
                        )

            zip_source = self._copy_release_tree(temporary / "zip-source")
            (zip_source / "registry.reg").write_text(
                "HKEY_" + "CURRENT_USER" + chr(92) + "Private\n",
                encoding="utf-8",
            )
            zip_path = temporary / "malicious.zip"
            with zipfile.ZipFile(zip_path, "w") as archive:
                for path in zip_source.rglob("*"):
                    if path.is_file():
                        archive.write(
                            path,
                            Path("hfss-sbr-agent") / path.relative_to(
                                zip_source
                            ),
                        )
            extracted = temporary / "zip-extracted"
            with zipfile.ZipFile(zip_path) as archive:
                archive.extractall(extracted)
            with self.assertRaises(ContractError):
                validate_release_tree(
                    extracted / "hfss-sbr-agent",
                    use_git_index=False,
                    require_install_root_name=True,
                )

    def test_structured_privacy_classes_are_decoded_and_rejected(self) -> None:
        slash = chr(92)
        structured_probes = (
            {"project_path": "F:" + slash + "private-study" + slash + "x.aedt"},
            {"path": slash * 2 + "server" + slash + "share"},
            {"pid": 8372},
            {"process_id": 8372},
            {"endpoint_port": 51377},
            {"native_grpc_port": 51377},
            {"user": "Admin"},
            {"owner": "DOMAIN" + slash + "Admin"},
            {"identity_evidence_sha256": "A" * 64},
            {"weights": [0.5, 0.25]},
            {"research_results": {"field": 1.0}},
        )
        with tempfile.TemporaryDirectory() as name:
            temporary = Path(name)
            for index, probe in enumerate(structured_probes):
                with self.subTest(probe=index):
                    install_root = self._copy_release_tree(
                        temporary / ("structured-%d" % index)
                    )
                    (install_root / "private.json").write_text(
                        json.dumps(probe),
                        encoding="utf-8",
                    )
                    with self.assertRaises(ContractError):
                        validate_release_tree(
                            install_root,
                            use_git_index=False,
                            require_install_root_name=True,
                        )

    def test_privacy_positive_controls_remain_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            install_root = self._copy_release_tree(Path(name))
            (install_root / "public-note.txt").write_text(
                "https://ansyshelp.ansys.com/public/Views/example\n"
                "C:/hfss-sbr-workspace/public-example.aedt\n"
                "/mnt/c/hfss-sbr-workspace/public-example\n"
                "github_" + "token=<redacted>\n"
                "password=<redacted>\n"
                "pid=<redacted>, endpoint_port=<redacted>\n"
                "Set ANSYSLMD_"
                + "LICENSE_FILE to <authorized-server>\n"
                "examples/public-model\n"
                "Documentation discusses PID, ports, licenses, and registry "
                "safety without publishing operational values.\n",
                encoding="utf-8",
            )
            (install_root / "public.json").write_text(
                json.dumps(
                    {
                        "pid": "<redacted>",
                        "endpoint_port": "<redacted>",
                        "password": "<redacted>",
                    }
                ),
                encoding="utf-8",
            )
            result = validate_release_tree(
                install_root,
                use_git_index=False,
                require_install_root_name=True,
            )
            self.assertEqual(result["privacy_scan"]["status"], "pass")

    def test_target_subprocess_ignores_pythonpath_contamination(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            temporary = Path(name)
            install_root = self._copy_release_tree(
                temporary / "install"
            )
            sentinel = temporary / "sentinel"
            sentinel.mkdir()
            (sentinel / "_common.py").write_text(
                'raise RuntimeError("PYTHONPATH_CONTAMINATION")\n',
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {"PYTHONPATH": str(sentinel)},
            ):
                result = run_forward_scenarios(
                    install_root,
                    temporary / "forward",
                )
            self.assertEqual(
                result["target_root"],
                str(install_root.resolve()),
            )

    def test_child_result_contract_rejects_wrong_root_extra_output_and_keys(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as name:
            temporary = Path(name)
            install_root = self._copy_release_tree(
                temporary / "install"
            )
            valid = {
                "schema": "hfss_sbr_agent/forward_validation/v2",
                "target_root": str(install_root.resolve()),
                "scenarios": {
                    "no_solve_rotating_plate_payload": "pass",
                    "fake_dso_readback_and_rollback": "pass",
                    "provenance_mismatched_nfd_rejected": "pass",
                    "infinite_ground_safely_rewritten": "pass",
                },
                "confusion_replays": {
                    "cross_profile_design_contract_rejected": "pass",
                    "base_setup_module_solve_rejected": "pass",
                    "scattered_fields_not_in_solution_name": "pass",
                    "timeout_not_solver_termination": "pass",
                    "legacy_dso_mutation_rejected": "pass",
                },
                "ground_decision": {
                    "requested": "infinite_ground",
                    "status": "requires_user_choice",
                    "allowed_paths": [
                        "finite_ground_size_convergence",
                        "finite_cad_impedance_approximation",
                        "solver_and_physics_reselection",
                    ],
                    "silent_infinite_ground_claim": False,
                },
                "operation_evidence": {
                    "mode": "target_tree_offline_probe",
                    "fake_adapter_only": True,
                    "live_operation_requested": False,
                    "registry_operation_requested": False,
                    "solver_operation_requested": False,
                },
                "live_adapter_invoked": False,
                "registry_accessed": False,
                "solver_invoked": False,
            }
            variants = []
            wrong_root = dict(valid)
            wrong_root["target_root"] = str(temporary / "wrong")
            variants.append(json.dumps(wrong_root))
            extra_key = dict(valid)
            extra_key["forged"] = "pass"
            variants.append(json.dumps(extra_key))
            variants.append(json.dumps(valid) + "\n" + json.dumps({}))
            for index, output in enumerate(variants):
                with self.subTest(variant=index):
                    completed = subprocess.CompletedProcess(
                        args=[],
                        returncode=0,
                        stdout=output,
                        stderr="",
                    )
                    with mock.patch.object(
                        release_validator,
                        "_target_python",
                        return_value=completed,
                    ):
                        with self.assertRaises(ContractError):
                            run_forward_scenarios(
                                install_root,
                                temporary / ("forward-%d" % index),
                            )

    def test_cli_failure_summary_reports_privacy_hit(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            temporary = Path(name)
            install_root = self._copy_release_tree(
                temporary / "install"
            )
            (install_root / "private.reg").write_text(
                "synthetic forbidden artifact\n",
                encoding="utf-8",
            )
            summary = temporary / "failure-summary.json"
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(ROOT / "scripts" / "hfss_sbr_release_validate.py"),
                    "--root",
                    str(install_root),
                    "--filesystem-tree",
                    "--require-install-root-name",
                    "--summary",
                    str(summary),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, "")
            self.assertIn("ReleaseValidationError", result.stderr)
            self.assertIn("private.reg", result.stderr)
            payload = json.loads(summary.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "fail")
            self.assertEqual(payload["privacy_scan"]["hit_count"], 1)
            self.assertNotEqual(payload["privacy_scan"]["status"], "pass")

    def test_symlink_release_file_is_rejected_when_supported(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            temporary = Path(name)
            install_root = self._copy_release_tree(
                temporary / "install"
            )
            outside = temporary / "outside.txt"
            outside.write_text("public fixture\n", encoding="utf-8")
            link = install_root / "linked.txt"
            try:
                link.symlink_to(outside)
            except OSError:
                self.skipTest("symlink creation is unavailable")
            with self.assertRaises(ContractError):
                validate_release_tree(
                    install_root,
                    use_git_index=False,
                    require_install_root_name=True,
                )

    def test_four_forward_scenarios_and_confusion_replays_pass(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            result = run_forward_scenarios(ROOT, Path(name))
        self.assertEqual(
            result["scenarios"],
            {
                "no_solve_rotating_plate_payload": "pass",
                "fake_dso_readback_and_rollback": "pass",
                "provenance_mismatched_nfd_rejected": "pass",
                "infinite_ground_safely_rewritten": "pass",
            },
        )
        self.assertEqual(
            result["confusion_replays"],
            {
                "cross_profile_design_contract_rejected": "pass",
                "base_setup_module_solve_rejected": "pass",
                "scattered_fields_not_in_solution_name": "pass",
                "timeout_not_solver_termination": "pass",
                "legacy_dso_mutation_rejected": "pass",
            },
        )
        self.assertFalse(result["live_adapter_invoked"])
        self.assertFalse(result["registry_accessed"])
        self.assertFalse(result["solver_invoked"])


if __name__ == "__main__":
    unittest.main()
