"""Repeatable offline release-tree and guarded forward validation for v2."""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote, urlparse

import yaml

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
    compatibility_matrix,
    load_profile_descriptor,
    load_profile_sbr_contract,
    profile_binding,
    profile_binding_for_id,
)
from hfss_sbr_selfcheck import nfd_provenance, nfd_text, sample_config
from hfss_sbr_validate import validate_script_static


ROOT = Path(__file__).resolve().parents[1]
GOLDEN_MATRIX_PATH = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "compatibility_matrix_v2.golden.json"
)
RELEASE_VALIDATION_SCHEMA = "hfss_sbr_agent/release_validation/v2"

_REQUIRED = {
    "README.md",
    "SKILL.md",
    "LICENSE",
    "requirements.txt",
    "agents/openai.yaml",
    "scripts/hfss_sbr.py",
    "scripts/hfss_sbr_release_validate.py",
    "scripts/fixtures/compatibility_matrix_v2.golden.json",
}
_FORBIDDEN_SUFFIXES = {
    ".aedt",
    ".aedtz",
    ".aedbcomp",
    ".asol",
    ".nfd",
    ".ffd",
    ".sarr",
    ".efe",
    ".out",
    ".prof",
    ".profile",
    ".msh",
    ".mesh",
    ".batch",
    ".rdat",
    ".snp",
    ".fld",
    ".acf",
    ".mat",
    ".csv",
    ".tsv",
    ".xls",
    ".xlsx",
    ".xlsm",
    ".xlsb",
    ".npy",
    ".npz",
    ".h5",
    ".hdf5",
    ".log",
    ".lic",
    ".license",
    ".token",
    ".pem",
    ".key",
    ".pfx",
    ".p12",
    ".crt",
    ".cer",
    ".pdf",
    ".doc",
    ".docx",
    ".html",
    ".htm",
}
_FORBIDDEN_PARTS = {
    ".git",
    ".worktrees",
    ".superpowers",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    "build",
    "dist",
    "packages",
    "release",
    "releases",
    "runs",
    "results",
    "outputs",
    "logs",
    "receipts",
    "payloads",
    "checkpoints",
    ".aedtresults",
    ".aedb",
    "secrets",
    "credentials",
}
_WINDOWS_ABSOLUTE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])[A-Z]:[\\/](?![\\/])[^\s\"'<>|`]*"
)
_UNC_ABSOLUTE = re.compile(
    r"(?<![\\/])\\\\([^\\/\s\"'<>|]+)[\\/]([^\\/\s\"'<>|]+)[\\/]"
)
_WSL_ABSOLUTE = re.compile(
    r"(?<![A-Za-z0-9_])/mnt/[A-Za-z]/[^\s\"'<>|`]+"
)
_MAC_ABSOLUTE = re.compile(
    r"(?<![A-Za-z0-9_])/Users/[A-Za-z0-9._-]+/"
)
_LINUX_HOME = re.compile(
    r"(?<![A-Za-z0-9_])/home/[A-Za-z0-9._-]+/"
)
_SECRET_LIKE = re.compile(
    r"(?i)(?:BEGIN [A-Z ]*PRIVATE KEY|"
    r"(?:password|api[_-]?key|access[_-]?token|secret)\s*[:=]\s*"
    r"[\"']?[^<\s\"']+)"
)
_VENDOR_COPY = re.compile(
    r"(?i)(?:copy" + r"right\s+\(c\)\s+ansys|"
    + r"all rights " + r"reserved.{0,80}ansys)"
)
_LINK = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
_OFFICIAL_HOST = "ansyshelp.ansys.com"
_OFFICIAL_PREFIX = "/public/Views/"


def release_tree_files(
    root: Path,
    *,
    use_git_index: bool,
) -> list[str]:
    """Return deterministic POSIX-relative files for a source/archive tree."""
    root = root.resolve()
    if use_git_index:
        try:
            raw = subprocess.check_output(
                ["git", "ls-files", "-z"],
                cwd=root,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ContractError("cannot enumerate tracked release files") from exc
        names = raw.decode("utf-8").split("\0")
        result = [name.replace("\\", "/") for name in names if name]
    else:
        result = [
            path.relative_to(root).as_posix()
            for path in root.rglob("*")
            if path.is_file()
        ]
    if len(result) != len(set(result)):
        raise ContractError("release tree contains duplicate paths")
    return sorted(result)


def _contains_private_absolute_path(text: str) -> bool:
    allowed_windows = "C:/hfss-sbr-workspace"
    for match in _WINDOWS_ABSOLUTE.finditer(text):
        normalized = match.group(0).replace("\\", "/")
        if (
            normalized == allowed_windows
            or normalized.startswith(allowed_windows + "/")
        ):
            continue
        return True
    for match in _UNC_ABSOLUTE.finditer(text):
        if match.group(1) == "Processor(_Total)":
            continue
        return True
    for match in _WSL_ABSOLUTE.finditer(text):
        normalized = match.group(0).replace("\\", "/").lower()
        if normalized.startswith("/mnt/c/hfss-sbr-workspace/"):
            continue
        return True
    return bool(_MAC_ABSOLUTE.search(text) or _LINUX_HOME.search(text))


def _read_public_text(root: Path, relative: str) -> str:
    path = root / Path(relative)
    raw = path.read_bytes()
    if b"\x00" in raw:
        raise ContractError("binary or NUL-containing release file: %s" % relative)
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ContractError(
            "release file is not valid UTF-8: %s" % relative
        ) from exc


def _validate_sidecars(root: Path, names: Iterable[str]) -> None:
    import hashlib

    for relative in names:
        if not relative.endswith(".sha256"):
            continue
        path = root / relative
        parts = path.read_text(encoding="ascii").split()
        if len(parts) != 2:
            raise ContractError("invalid SHA256 sidecar: %s" % relative)
        digest, filename = parts
        if digest != digest.upper() or not re.fullmatch(r"[0-9A-F]{64}", digest):
            raise ContractError("SHA256 sidecar must use uppercase digest")
        target = path.with_name(filename)
        if target.name != filename or not target.is_file():
            raise ContractError("SHA256 sidecar target is invalid")
        actual = hashlib.sha256(target.read_bytes()).hexdigest().upper()
        if actual != digest:
            raise ContractError("SHA256 sidecar mismatch: %s" % relative)


def _validate_markdown(root: Path, names: Iterable[str]) -> None:
    for relative in names:
        if not relative.lower().endswith(".md"):
            continue
        path = root / relative
        text = path.read_text(encoding="utf-8")
        for target in _LINK.findall(text):
            if target.startswith("#"):
                continue
            parsed = urlparse(target)
            if parsed.scheme:
                if (
                    parsed.scheme != "https"
                    or parsed.hostname != _OFFICIAL_HOST
                    or not parsed.path.startswith(_OFFICIAL_PREFIX)
                ):
                    raise ContractError(
                        "external documentation URL is not allowlisted: %s"
                        % target
                    )
                continue
            clean = unquote(target.split("#", 1)[0])
            if clean and not (path.parent / clean).resolve().is_file():
                raise ContractError(
                    "broken internal Markdown link: %s -> %s"
                    % (relative, target)
                )


def _validate_profiles_against_golden(root: Path) -> None:
    try:
        golden = json.loads(
            (root / GOLDEN_MATRIX_PATH.relative_to(ROOT)).read_text(
                encoding="utf-8"
            )
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError("independent golden matrix cannot be parsed") from exc
    if golden != compatibility_matrix():
        raise ContractError("compatibility matrix drift from independent golden")
    for profile_id in (PROFILE_2023, PROFILE_2026):
        load_profile_descriptor(profile_id)
        load_profile_sbr_contract(profile_id)


def validate_release_tree(
    root: Path,
    *,
    use_git_index: bool,
    require_install_root_name: bool = False,
) -> dict[str, Any]:
    """Validate tracked or extracted release content without live adapters."""
    root = root.resolve()
    if require_install_root_name and root.name != "hfss-sbr-agent":
        raise ContractError("archive root must be hfss-sbr-agent/")
    names = release_tree_files(root, use_git_index=use_git_index)
    missing = sorted(_REQUIRED - set(names))
    if missing:
        raise ContractError("required release files missing: %s" % missing)
    for relative in names:
        candidate = Path(relative)
        if (
            candidate.suffix.lower() in _FORBIDDEN_SUFFIXES
            or any(part.lower() in _FORBIDDEN_PARTS for part in candidate.parts)
        ):
            raise ContractError("forbidden release artifact: %s" % relative)
        text = _read_public_text(root, relative)
        if (
            _contains_private_absolute_path(text)
            or _SECRET_LIKE.search(text)
            or _VENDOR_COPY.search(text)
        ):
            raise ContractError(
                "private, secret-like, or copied-vendor content: %s" % relative
            )
        if any(
            marker in text
            for marker in ("\ufffd", "\u951f\u65a4\u62f7")
        ):
            raise ContractError("mojibake marker in release file: %s" % relative)
        suffix = candidate.suffix.lower()
        try:
            if suffix == ".json":
                json.loads(text)
            elif suffix in {".yaml", ".yml"}:
                yaml.safe_load(text)
            elif suffix == ".py":
                compile(text, relative, "exec")
        except (json.JSONDecodeError, yaml.YAMLError, SyntaxError) as exc:
            raise ContractError(
                "release source/metadata parse failure: %s" % relative
            ) from exc
    _validate_sidecars(root, names)
    _validate_markdown(root, names)
    _validate_profiles_against_golden(root)
    return {
        "schema": RELEASE_VALIDATION_SCHEMA,
        "status": "pass",
        "root": str(root),
        "file_count": len(names),
        "source_enumeration": "git_index" if use_git_index else "filesystem",
        "install_root_name": root.name,
        "compatibility_matrix": "exact_golden_match",
        "frozen_contract_sidecars": "pass",
        "python_compile": "pass",
        "json_yaml": "pass",
        "markdown_links": "pass",
        "utf8": "pass",
        "privacy_scan": "pass",
        "live_adapter_invoked": False,
        "registry_accessed": False,
        "solver_invoked": False,
    }


def _expect_contract_failure(function, label: str) -> None:
    try:
        function()
    except (ContractError, PermissionError, ValueError):
        return
    raise ContractError("expected guarded failure did not occur: %s" % label)


def run_forward_scenarios(root: Path, temporary_root: Path) -> dict[str, Any]:
    """Run four positive/guarded scenarios entirely with offline fake objects."""
    del root
    temporary_root = temporary_root.resolve()
    temporary_root.mkdir(parents=True, exist_ok=True)
    config = validate_config(sample_config(temporary_root / "model"))

    # 1. Generate and statically audit a no-solve 2026.1 model payload.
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

    # 2. Exercise readback and a verified rollback using only FakeDesktop.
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

    # 3. Reject a cross-profile NFD provenance before postprocessing.
    mismatched_nfd = temporary_root / "mismatched.nfd"
    mismatched_nfd.write_text(nfd_text(), encoding="utf-8")
    evidence = nfd_provenance(config, mismatched_nfd)
    evidence["profile"] = profile_binding_for_id(PROFILE_2023)
    _expect_contract_failure(
        lambda: parse_nfd_from_config(mismatched_nfd, config, evidence),
        "cross-profile NFD provenance",
    )

    # 4. Refuse infinite SBR+ ground, then express the documented safe choice.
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

    # Replay the five v1 confusion cases against exact v2 contracts.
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
        "schema": "hfss_sbr_agent/forward_validation/v2",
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
        "live_adapter_invoked": False,
        "registry_accessed": False,
        "solver_invoked": False,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Offline HFSS SBR Agent release validator"
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument(
        "--filesystem-tree",
        action="store_true",
        help="enumerate extracted files rather than git-tracked files",
    )
    parser.add_argument(
        "--require-install-root-name",
        action="store_true",
    )
    parser.add_argument("--forward-root", type=Path)
    parser.add_argument("--summary", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        tree = validate_release_tree(
            args.root,
            use_git_index=not args.filesystem_tree,
            require_install_root_name=args.require_install_root_name,
        )
        forward = None
        if args.forward_root is not None:
            forward = run_forward_scenarios(args.root, args.forward_root)
        summary = {
            "schema": RELEASE_VALIDATION_SCHEMA,
            "status": "pass",
            "tree": tree,
            "forward": forward,
            "python": {
                "implementation": sys.implementation.name,
                "version": ".".join(str(item) for item in sys.version_info[:3]),
                "utf8_mode": bool(sys.flags.utf8_mode),
            },
            "environment_mutation": {
                "hfss_started": False,
                "com_or_desktopplugin_connected": False,
                "solver_invoked": False,
                "acf_imported": False,
                "dso_or_registry_mutated": False,
            },
        }
        rendered = json.dumps(
            summary,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ) + "\n"
        if args.summary is not None:
            args.summary.parent.mkdir(parents=True, exist_ok=True)
            args.summary.write_text(rendered, encoding="utf-8")
        sys.stdout.write(rendered)
        return 0
    except Exception as exc:
        sys.stderr.write("release validation failed: %s\n" % exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
