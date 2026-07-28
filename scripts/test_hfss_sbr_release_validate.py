"""Offline tests for the repeatable v2 release validator."""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_ROOT = Path(__file__).resolve().parent
if str(SCRIPT_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPT_ROOT))

from _common import ContractError
from hfss_sbr_profiles import compatibility_matrix
from hfss_sbr_release_validate import (
    GOLDEN_MATRIX_PATH,
    release_tree_files,
    run_forward_scenarios,
    validate_release_tree,
)


ROOT = Path(__file__).resolve().parents[1]


class ReleaseValidationTests(unittest.TestCase):
    def test_golden_matrix_is_independent_and_exact(self) -> None:
        golden = json.loads(GOLDEN_MATRIX_PATH.read_text(encoding="utf-8"))
        self.assertEqual(golden, compatibility_matrix())

    def test_current_tracked_release_tree_passes(self) -> None:
        result = validate_release_tree(
            ROOT,
            use_git_index=(ROOT / ".git").exists(),
        )
        self.assertEqual(result["status"], "pass")
        self.assertGreater(result["file_count"], 60)
        self.assertEqual(result["compatibility_matrix"], "exact_golden_match")
        self.assertEqual(result["privacy_scan"], "pass")
        self.assertEqual(result["markdown_links"], "pass")
        self.assertEqual(result["utf8"], "pass")

    def test_archive_layout_excludes_private_and_transient_content(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            install_root = Path(name) / "hfss-sbr-agent"
            for relative in release_tree_files(
                ROOT,
                use_git_index=(ROOT / ".git").exists(),
            ):
                target = install_root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / relative, target)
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
