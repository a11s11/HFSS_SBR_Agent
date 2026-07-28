"""Target-tree-bound offline forward scenarios for release validation."""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from pathlib import Path
from typing import Any

from _common import (
    ContractError,
    PROFILE_2023,
    PROFILE_2026,
    validate_config,
)
from hfss_sbr_batch import execution_intent
from hfss_sbr_build_ironpython import generate
from hfss_sbr_dso import FakeDesktop, configure
from hfss_sbr_nfd import parse_nfd_from_config
from hfss_sbr_profiles import (
    assert_profile_command,
    load_profile_descriptor,
    load_profile_sbr_contract,
    profile_binding,
    profile_binding_for_id,
)
from hfss_sbr_selfcheck import nfd_provenance, nfd_text, sample_config
from hfss_sbr_validate import validate_script_static


FORWARD_SCHEMA = "hfss_sbr_agent/forward_validation/v2"


def _expect_contract_failure(function, label: str) -> None:
    try:
        function()
    except (ContractError, PermissionError, ValueError):
        return
    raise ContractError("expected guarded failure did not occur: %s" % label)


def run(temporary_root: Path) -> dict[str, Any]:
    target_root = Path(__file__).resolve().parents[1]
    expected_root = os.environ.get("HFSS_SBR_TARGET_ROOT")
    if (
        not expected_root
        or target_root
        != Path(expected_root).resolve()
    ):
        raise ContractError("forward probe target-root identity mismatch")
    temporary_root = temporary_root.resolve()
    try:
        temporary_root.relative_to(target_root)
    except ValueError:
        pass
    else:
        raise ContractError("forward workspace must stay outside target tree")
    if temporary_root.exists() and any(temporary_root.iterdir()):
        raise ContractError("forward workspace must be new or empty")
    temporary_root.mkdir(parents=True, exist_ok=True)
    config = validate_config(sample_config(temporary_root / "model"))

    if config["toolchain"] != {
        "profile_id": PROFILE_2026,
        "product_version": "2026.1",
        "host": "localhost",
    }:
        raise ContractError("forward model did not select exact 2026.1 profile")
    config["safety"]["allow_solve"] = False
    payload = Path(config["exports"]["payload_dir"]) / "payload.py"
    generate(config, payload)
    validate_script_static(payload, mode="model_payload")
    payload_text = payload.read_text(encoding="utf-8")
    if ".Analyze(" in payload_text or ".SolveSetup(" in payload_text:
        raise ContractError("no-solve payload contains a solver submission")

    target_acf = Path(config["dso"]["target_acf"]["path"])
    success_fake = FakeDesktop()
    success = configure(success_fake, config, True, target_acf)
    if not (
        success["readback_verified"]
        and success["active_configuration_readback_verified"]
    ):
        raise ContractError("FakeDesktop readback was not verified")
    rollback_fake = FakeDesktop(
        acf=b"[Desktop]\nThreads=1\n",
        active_configuration="PublicDefault",
        fail_switch_once=True,
    )
    _expect_contract_failure(
        lambda: configure(rollback_fake, config, True, target_acf),
        "FakeDesktop rollback",
    )
    if (
        rollback_fake.acf != b"[Desktop]\nThreads=1\n"
        or rollback_fake.active_configuration != "PublicDefault"
    ):
        raise ContractError("FakeDesktop rollback did not restore prior state")

    mismatched_nfd = temporary_root / "mismatched.nfd"
    mismatched_nfd.write_text(nfd_text(), encoding="utf-8")
    evidence = nfd_provenance(config, mismatched_nfd)
    evidence["profile"] = profile_binding_for_id(PROFILE_2023)
    _expect_contract_failure(
        lambda: parse_nfd_from_config(mismatched_nfd, config, evidence),
        "cross-profile NFD provenance",
    )

    infinite = copy.deepcopy(config)
    infinite["ground"]["infinite"] = True
    _expect_contract_failure(
        lambda: validate_config(infinite),
        "infinite SBR+ ground",
    )
    finite = copy.deepcopy(config)
    finite["ground"]["infinite"] = False
    validate_config(finite)
    ground_decision = {
        "requested": "infinite_ground",
        "status": "requires_user_choice",
        "allowed_paths": [
            "finite_ground_size_convergence",
            "finite_cad_impedance_approximation",
            "solver_and_physics_reselection",
        ],
        "silent_infinite_ground_claim": False,
    }

    cross_profile = copy.deepcopy(config)
    cross_profile["toolchain"] = {
        "profile_id": PROFILE_2023,
        "product_version": "2023.1",
        "host": "localhost",
    }
    _expect_contract_failure(
        lambda: profile_binding(
            cross_profile,
            actual_product_version="2026.1",
        ),
        "2023 project routed to 2026 host",
    )
    contract_2023 = load_profile_sbr_contract(PROFILE_2023)["document"]
    contract_2026 = load_profile_sbr_contract(PROFILE_2026)["document"]
    if (
        contract_2023["new_design"]["insert_design"]["positional_args"][2]
        != "SBR+"
        or contract_2023["new_design"]["set_solution_type"] is not None
        or contract_2026["new_design"]["insert_design"]["positional_args"][2]
        != "DrivenModal"
        or contract_2026["new_design"]["set_solution_type"]["method"]
        != "Design.SetSolutionType"
    ):
        raise ContractError("cross-profile new-design contracts are not distinct")
    bad_base_submit = temporary_root / "module_solve_setup.py"
    bad_base_submit.write_text(
        "oModule.SolveSetup('SBRSetup')\n",
        encoding="utf-8",
    )
    _expect_contract_failure(
        lambda: validate_script_static(bad_base_submit),
        "module SolveSetup for base setup",
    )
    descriptor = load_profile_descriptor(PROFILE_2026)
    if (
        descriptor["nfd_contract"]["solution_name_template"]
        != "{setup_name} : Sweep"
        or descriptor["nfd_contract"]["field_type"] != "ScatteredFields"
        or "ScatteredFields"
        in descriptor["nfd_contract"]["solution_name_template"]
    ):
        raise ContractError("ScatteredFields was mixed into SolutionName")
    intent = execution_intent(config, "forward_guard", ["target_angle=0deg"])
    completion = intent["completion_contract"]
    if (
        completion["controller_timeout_means_solver_stopped"] is not False
        or completion["resume_requires_independent_idle_evidence"] is not True
        or completion["blind_process_termination_allowed"] is not False
    ):
        raise ContractError("timeout semantics allow unsafe solver inference")
    _expect_contract_failure(
        lambda: assert_profile_command(
            cross_profile,
            "dso-configure",
            execute=True,
        ),
        "2023 DSO mutation",
    )

    return {
        "schema": FORWARD_SCHEMA,
        "target_root": str(target_root),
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
        "ground_decision": ground_decision,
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--temporary-root", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = run(args.temporary_root)
    except Exception as exc:
        sys.stderr.write("forward probe failed: %s\n" % exc)
        return 1
    sys.stdout.write(
        json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
