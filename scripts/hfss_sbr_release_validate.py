"""Repeatable offline release-tree and guarded forward validation for v2."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote, urlparse

import yaml

from _common import ContractError


ROOT = Path(__file__).resolve().parents[1]
GOLDEN_MATRIX_PATH = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "compatibility_matrix_v2.golden.json"
)
RELEASE_VALIDATION_SCHEMA = "hfss_sbr_agent/release_validation/v2"


class ReleaseValidationError(ContractError):
    """Fail-closed release-tree validation error."""

    def __init__(
        self,
        message: str,
        *,
        privacy_category: str | None = None,
        relative_path: str | None = None,
    ) -> None:
        super().__init__(message)
        self.privacy_category = privacy_category
        self.relative_path = relative_path


def _privacy_error(
    category: str,
    relative: str,
    *,
    detail: str = "content",
) -> ReleaseValidationError:
    return ReleaseValidationError(
        "%s %s in release file: %s" % (category, detail, relative),
        privacy_category=category,
        relative_path=relative,
    )


_REQUIRED = {
    "README.md",
    "SKILL.md",
    "LICENSE",
    "requirements.txt",
    "agents/openai.yaml",
    "scripts/hfss_sbr.py",
    "scripts/hfss_sbr_forward_probe.py",
    "scripts/hfss_sbr_release_validate.py",
    "scripts/fixtures/compatibility_matrix_v2.golden.json",
    "scripts/fixtures/release_runtime_manifest_v2.json",
}
_RUNTIME_MANIFEST_RELATIVE = (
    "scripts/fixtures/release_runtime_manifest_v2.json"
)
_RUNTIME_MANIFEST_SHA256 = (
    "5929E8A37672B86ADEA5C76F93C4AB41B07DD2859565ACD10F96B061DFDE6F32"
)
_REQUIRED_RUNTIME_CLOSURE = {
    "scripts/_common.py",
    "scripts/hfss_sbr.py",
    "scripts/hfss_sbr_batch.py",
    "scripts/hfss_sbr_build_ironpython.py",
    "scripts/hfss_sbr_dso.py",
    "scripts/hfss_sbr_forward_probe.py",
    "scripts/hfss_sbr_nfd.py",
    "scripts/hfss_sbr_profiles.py",
    "scripts/hfss_sbr_selfcheck.py",
    "scripts/hfss_sbr_validate.py",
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
    ".reg",
    ".wer",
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
_UNC_SHARE = re.compile(
    r"(?<![\\/])\\\\([^\\/\s\"'<>|]+)[\\/]([^\\/\s\"'<>|]+)"
    r"(?=$|[\\/\s\"'<>|,;)\]])"
)
_WSL_ABSOLUTE = re.compile(
    r"(?<![A-Za-z0-9_])/mnt/[A-Za-z]/[^\s\"'<>|`]+"
)
_MAC_ABSOLUTE = re.compile(
    r"(?<![A-Za-z0-9_])/Users/[A-Za-z0-9._-]+(?=$|[/\s\"'<>|`])"
)
_LINUX_HOME = re.compile(
    r"(?<![A-Za-z0-9_])/home/[A-Za-z0-9._-]+(?=$|[/\s\"'<>|`])"
)
_POSIX_PRIVATE_ROOT = re.compile(
    r"(?<![A-Za-z0-9_])/(?:ro" + r"ot|t" + r"mp|da" + r"ta)/"
    r"[^\s\"'<>|`]+"
)
_SECRET_LIKE = re.compile(
    r"(?i)(?:BEGIN [A-Z ]*PRIVATE KEY|"
    r"(?:password|api[_-]?key|access[_-]?token|github[_-]?token|"
    r"gitlab[_-]?token|personal[_-]?access[_-]?token|hf[_-]?token|"
    r"refresh[_-]?token|secret)"
    r"\s*[:=]\s*"
    r"[\"']?[^\s\"']+|authorization\s*:\s*bearer\s+[^\s\"']+)"
)
_LICENSE_SERVER = re.compile(
    r"(?i)(?:ANSYS" + r"LMD_LICENSE_FILE|ANSYSEM_LICENSE_FILE|"
    r"LM_LICENSE_FILE)\s*[:=]\s*[\"']?[^\s\"']+"
    r"|(?<![A-Za-z0-9_.-])(?:1[0-9]{3,4}|[2-9][0-9]{3,4})@"
    r"[A-Za-z0-9_.-]+"
)
_REGISTRY_RECORD = re.compile(
    r"(?i)(?:HKEY_(?:LOCAL_MACHINE|CURRENT_USER|CLASSES_ROOT|USERS)|"
    r"HKLM|HKCU)[\\/][^\s\"'<>|`]+"
)
_REGISTRY_HEADER = re.compile(
    r"(?im)^\s*Windows Registry Editor Version 5\.00\s*$"
)
_OPERATIONAL_ID = re.compile(
    r"(?i)[\"']?(?:pid|desktop_pid|port|endpoint_port|grpc_port)"
    r"[\"']?\s*[:=]\s*[\"']?([1-9][0-9]{2,5})"
)
_REDACTED_VALUES = {
    "<redacted>",
    "<authorized-server>",
    "<public-placeholder>",
}
_STRUCTURED_SECRET_KEYS = {
    "password",
    "api_key",
    "access_token",
    "github_token",
    "gitlab_token",
    "personal_access_token",
    "hf_token",
    "refresh_token",
    "authorization",
    "secret",
}
_STRUCTURED_IDENTITY_KEYS = {
    "pid",
    "process_id",
    "desktop_pid",
    "port",
    "endpoint_port",
    "grpc_port",
    "native_grpc_port",
    "user",
    "owner",
}
_STRUCTURED_PRIVATE_HASH_KEYS = {
    "identity_evidence_sha256",
    "private_sha256",
    "research_sha256",
}
_STRUCTURED_RESEARCH_KEYS = {
    "weights",
    "research_weights",
    "research_results",
    "results",
}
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
    if not root.is_dir():
        raise ReleaseValidationError(
            "release root does not exist or is not a directory"
        )
    if use_git_index:
        try:
            raw = subprocess.check_output(
                ["git", "ls-files", "-z"],
                cwd=root,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ReleaseValidationError(
                "cannot enumerate tracked release files"
            ) from exc
        names = raw.decode("utf-8").split("\0")
        result = [name.replace("\\", "/") for name in names if name]
    else:
        result = [
            path.relative_to(root).as_posix()
            for path in root.rglob("*")
            if path.is_file()
        ]
    if len(result) != len(set(result)):
        raise ReleaseValidationError("release tree contains duplicate paths")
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
    for match in _UNC_SHARE.finditer(text):
        if match.group(1) == "Processor(_Total)":
            continue
        return True
    for match in _WSL_ABSOLUTE.finditer(text):
        normalized = match.group(0).replace("\\", "/").lower()
        if normalized.startswith("/mnt/c/hfss-sbr-workspace/"):
            continue
        return True
    return bool(
        _MAC_ABSOLUTE.search(text)
        or _LINUX_HOME.search(text)
        or _POSIX_PRIVATE_ROOT.search(text)
    )


def _redacted(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value.strip().lower() in _REDACTED_VALUES
    )


def _raw_privacy_category(
    text: str,
    *,
    allow_operational_fixture: bool,
) -> str | None:
    if _contains_private_absolute_path(text):
        return (
            "unc_share_root"
            if _UNC_SHARE.search(text)
            else "private_absolute_path"
        )
    credential_match = _SECRET_LIKE.search(text)
    if credential_match and not any(
        token in credential_match.group(0).lower()
        for token in ("<redacted>", "<public-placeholder>")
    ):
        return "secret_or_token"
    license_record = _LICENSE_SERVER.search(text)
    if license_record and not any(
        token in license_record.group(0).lower()
        for token in ("<redacted>", "<authorized-server>")
    ):
        return "license_server_record"
    if _REGISTRY_RECORD.search(text) or _REGISTRY_HEADER.search(text):
        return "registry_root_or_snapshot"
    if not allow_operational_fixture and _OPERATIONAL_ID.search(text):
        return "operational_pid_or_port"
    if _VENDOR_COPY.search(text):
        return "copied_vendor_body"
    return None


def _structured_privacy_category(
    value: Any,
    *,
    key: str | None = None,
) -> str | None:
    normalized_key = key.lower() if isinstance(key, str) else None
    if normalized_key in _STRUCTURED_SECRET_KEYS and not _redacted(value):
        return "secret_or_token"
    if normalized_key in _STRUCTURED_IDENTITY_KEYS and not _redacted(value):
        return "operational_identity"
    if (
        normalized_key in _STRUCTURED_PRIVATE_HASH_KEYS
        and not _redacted(value)
    ):
        return "private_operational_hash"
    if normalized_key in _STRUCTURED_RESEARCH_KEYS:
        if value not in (None, [], {}, "", "<redacted>"):
            return "research_weights_or_results"
    if isinstance(value, str):
        return _raw_privacy_category(
            value,
            allow_operational_fixture=False,
        )
    if isinstance(value, dict):
        for child_key, child_value in value.items():
            category = _structured_privacy_category(
                child_value,
                key=str(child_key),
            )
            if category:
                return category
    elif isinstance(value, list):
        for child in value:
            category = _structured_privacy_category(child)
            if category:
                return category
    return None


def _read_public_text(root: Path, relative: str) -> str:
    path = root / Path(relative)
    raw = path.read_bytes()
    if b"\x00" in raw:
        raise ReleaseValidationError(
            "binary or NUL-containing release file: %s" % relative
        )
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ReleaseValidationError(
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
            raise ReleaseValidationError(
                "invalid SHA256 sidecar: %s" % relative
            )
        digest, filename = parts
        if digest != digest.upper() or not re.fullmatch(r"[0-9A-F]{64}", digest):
            raise ReleaseValidationError(
                "SHA256 sidecar must use uppercase digest"
            )
        target = path.with_name(filename)
        if target.name != filename or not target.is_file():
            raise ReleaseValidationError("SHA256 sidecar target is invalid")
        actual = hashlib.sha256(target.read_bytes()).hexdigest().upper()
        if actual != digest:
            raise ReleaseValidationError(
                "SHA256 sidecar mismatch: %s" % relative
            )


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
                    raise ReleaseValidationError(
                        "external documentation URL is not allowlisted: %s"
                        % target
                    )
                continue
            clean = unquote(target.split("#", 1)[0])
            if clean and not (path.parent / clean).resolve().is_file():
                raise ReleaseValidationError(
                    "broken internal Markdown link: %s -> %s"
                    % (relative, target)
                )


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().upper()


def _validate_target_runtime_integrity(root: Path) -> None:
    manifest_path = root / _RUNTIME_MANIFEST_RELATIVE
    if (
        not manifest_path.is_file()
        or _sha256_file(manifest_path) != _RUNTIME_MANIFEST_SHA256
    ):
        raise ReleaseValidationError(
            "target runtime manifest is missing or drifted"
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ReleaseValidationError(
            "target runtime manifest cannot be parsed"
        ) from exc
    files = manifest.get("files")
    if (
        manifest.get("schema")
        != "hfss_sbr_agent/release_runtime_manifest/v2"
        or not isinstance(files, dict)
        or not _REQUIRED_RUNTIME_CLOSURE.issubset(files)
    ):
        raise ReleaseValidationError(
            "target runtime manifest schema or closure is incomplete"
        )
    for relative, expected in files.items():
        if (
            not isinstance(relative, str)
            or not isinstance(expected, str)
            or not re.fullmatch(r"[0-9A-F]{64}", expected)
        ):
            raise ReleaseValidationError(
                "target runtime manifest entry is malformed"
            )
        path = root / relative
        if not path.is_file() or _sha256_file(path) != expected:
            raise ReleaseValidationError(
                "target runtime integrity drift: %s" % relative
            )


def _target_python(
    root: Path,
    script_relative: str,
    arguments: list[str],
    *,
    timeout_seconds: int = 60,
) -> subprocess.CompletedProcess[str]:
    script = (root / script_relative).resolve()
    try:
        script.relative_to(root)
    except ValueError as exc:
        raise ReleaseValidationError(
            "target script escapes release root"
        ) from exc
    if not script.is_file():
        raise ReleaseValidationError(
            "target script is missing: %s" % script_relative
        )
    environment = dict(os.environ)
    environment.pop("PYTHONHOME", None)
    environment.pop("PYTHONPATH", None)
    environment.update(
        {
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "HFSS_SBR_TARGET_ROOT": str(root),
        }
    )
    try:
        launcher = (
            "import runpy,sys;"
            "sys.path.insert(0,sys.argv[1]);"
            "script=sys.argv[2];"
            "sys.argv=[script]+sys.argv[3:];"
            "runpy.run_path(script,run_name='__main__')"
        )
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                launcher,
                str(root / "scripts"),
                str(script),
                *arguments,
            ],
            cwd=root,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout_seconds,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReleaseValidationError(
            "target-tree subprocess could not be completed"
        ) from exc
    if (
        result.returncode != 0
        or result.stderr
        or "traceback (most recent call last)" in result.stdout.lower()
    ):
        raise ReleaseValidationError(
            "target-tree subprocess failed: %s" % script_relative
        )
    return result


def _validate_profiles_against_golden(root: Path) -> dict[str, Any]:
    try:
        target_golden = json.loads(
            (root / GOLDEN_MATRIX_PATH.relative_to(ROOT)).read_text(
                encoding="utf-8"
            )
        )
        trusted_golden = json.loads(
            GOLDEN_MATRIX_PATH.read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ReleaseValidationError(
            "independent golden matrix cannot be parsed"
        ) from exc
    if target_golden != trusted_golden:
        raise ReleaseValidationError(
            "target golden matrix differs from validator golden"
        )
    _validate_target_runtime_integrity(root)
    try:
        target_cli = json.loads(
            _target_python(
                root,
                "scripts/hfss_sbr.py",
                ["compatibility"],
            ).stdout
        )
    except json.JSONDecodeError as exc:
        raise ReleaseValidationError(
            "target compatibility CLI did not emit valid JSON"
        ) from exc
    if target_cli != trusted_golden:
        raise ReleaseValidationError(
            "target compatibility CLI drift from independent golden"
        )
    for profile_id, stem in (
        ("hfss-2023.1-legacy", "hfss2023_1"),
        ("hfss-2026.1-live", "hfss2026_1"),
    ):
        profile = trusted_golden["profiles"][profile_id]
        if (
            _sha256_file(root / "scripts" / (stem + "_profile.json"))
            != profile["profile_descriptor_sha256"]
            or _sha256_file(
                root / "scripts" / (stem + "_sbr_contract.json")
            )
            != profile["sbr_contract_sha256"]
        ):
            raise ReleaseValidationError(
                "target profile/contract differs from trusted golden: %s"
                % profile_id
            )
    return {
        "status": "exact_target_cli_and_golden_match",
        "target_runtime_files_hash_bound": len(
            json.loads(
                (root / _RUNTIME_MANIFEST_RELATIVE).read_text(
                    encoding="utf-8"
                )
            )["files"]
        ),
        "target_subprocess_isolated": True,
    }


def validate_release_tree(
    root: Path,
    *,
    use_git_index: bool,
    require_install_root_name: bool = False,
) -> dict[str, Any]:
    """Validate tracked or extracted release content without live adapters."""
    root = root.resolve()
    if require_install_root_name and root.name != "hfss-sbr-agent":
        raise ReleaseValidationError("archive root must be hfss-sbr-agent/")
    names = release_tree_files(root, use_git_index=use_git_index)
    missing = sorted(_REQUIRED - set(names))
    if missing:
        raise ReleaseValidationError(
            "required release files missing: %s" % missing
        )
    privacy_checks = {
        "private_absolute_path": 0,
        "unc_share_root": 0,
        "secret_or_token": 0,
        "license_server_record": 0,
        "registry_root_or_snapshot": 0,
        "operational_pid_or_port": 0,
        "operational_identity": 0,
        "private_operational_hash": 0,
        "research_weights_or_results": 0,
        "copied_vendor_body": 0,
        "forbidden_artifact": 0,
    }
    for relative in names:
        candidate = Path(relative)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise ReleaseValidationError(
                "release path escapes target root: %s" % relative
            )
        physical = root.joinpath(*candidate.parts)
        current = root
        for part in candidate.parts:
            current = current / part
            try:
                metadata = current.lstat()
            except OSError as exc:
                raise ReleaseValidationError(
                    "release path cannot be inspected: %s" % relative
                ) from exc
            attributes = getattr(metadata, "st_file_attributes", 0)
            if (
                current.is_symlink()
                or attributes
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            ):
                raise ReleaseValidationError(
                    "release tree contains symlink or reparse point: %s"
                    % relative
                )
        try:
            physical.resolve(strict=True).relative_to(root)
        except (OSError, ValueError) as exc:
            raise ReleaseValidationError(
                "release file resolves outside target root: %s" % relative
            ) from exc
        if not physical.is_file():
            raise ReleaseValidationError(
                "release entry is not a regular file: %s" % relative
            )
        if (
            candidate.suffix.lower() in _FORBIDDEN_SUFFIXES
            or any(part.lower() in _FORBIDDEN_PARTS for part in candidate.parts)
        ):
            raise _privacy_error(
                "forbidden_artifact",
                relative,
                detail="path",
            )
        text = _read_public_text(root, relative)
        category = _raw_privacy_category(
            text,
            allow_operational_fixture=relative.startswith("scripts/test_"),
        )
        if category:
            raise _privacy_error(category, relative)
        if any(
            marker in text
            for marker in ("\ufffd", "\u951f\u65a4\u62f7")
        ):
            raise ReleaseValidationError(
                "mojibake marker in release file: %s" % relative
            )
        suffix = candidate.suffix.lower()
        try:
            structured = None
            if suffix == ".json":
                structured = json.loads(text)
            elif suffix in {".yaml", ".yml"}:
                structured = yaml.safe_load(text)
            elif suffix == ".py":
                compile(text, relative, "exec")
        except (json.JSONDecodeError, yaml.YAMLError, SyntaxError) as exc:
            raise ReleaseValidationError(
                "release source/metadata parse failure: %s" % relative
            ) from exc
        if structured is not None:
            category = _structured_privacy_category(structured)
            if category:
                raise _privacy_error(
                    category,
                    relative,
                    detail="in decoded structured data",
                )
    _validate_sidecars(root, names)
    _validate_markdown(root, names)
    compatibility = _validate_profiles_against_golden(root)
    return {
        "schema": RELEASE_VALIDATION_SCHEMA,
        "status": "pass",
        "root": str(root),
        "file_count": len(names),
        "source_enumeration": "git_index" if use_git_index else "filesystem",
        "install_root_name": root.name,
        "compatibility_matrix": compatibility,
        "frozen_contract_sidecars": "pass",
        "python_compile": "pass",
        "json_yaml": "pass",
        "markdown_links": "pass",
        "utf8": "pass",
        "privacy_scan": {
            "status": "pass",
            "files_scanned": len(names),
            "hit_count": sum(privacy_checks.values()),
            "checks": privacy_checks,
        },
        "live_adapter_invoked": False,
        "registry_accessed": False,
        "solver_invoked": False,
    }


def run_forward_scenarios(root: Path, temporary_root: Path) -> dict[str, Any]:
    """Execute the selected target tree's hash-bound offline forward probe."""
    root = root.resolve()
    if not root.is_dir():
        raise ReleaseValidationError(
            "forward target root does not exist or is not a directory"
        )
    _validate_target_runtime_integrity(root)
    temporary_root = temporary_root.resolve()
    try:
        output = _target_python(
            root,
            "scripts/hfss_sbr_forward_probe.py",
            ["--temporary-root", str(temporary_root)],
            timeout_seconds=90,
        ).stdout
        result = json.loads(output)
    except json.JSONDecodeError as exc:
        raise ReleaseValidationError(
            "target forward probe did not emit valid JSON"
        ) from exc
    expected_scenarios = {
        "no_solve_rotating_plate_payload": "pass",
        "fake_dso_readback_and_rollback": "pass",
        "provenance_mismatched_nfd_rejected": "pass",
        "infinite_ground_safely_rewritten": "pass",
    }
    expected_replays = {
        "cross_profile_design_contract_rejected": "pass",
        "base_setup_module_solve_rejected": "pass",
        "scattered_fields_not_in_solution_name": "pass",
        "timeout_not_solver_termination": "pass",
        "legacy_dso_mutation_rejected": "pass",
    }
    expected_keys = {
        "schema",
        "target_root",
        "scenarios",
        "confusion_replays",
        "ground_decision",
        "operation_evidence",
        "live_adapter_invoked",
        "registry_accessed",
        "solver_invoked",
    }
    expected_ground_decision = {
        "requested": "infinite_ground",
        "status": "requires_user_choice",
        "allowed_paths": [
            "finite_ground_size_convergence",
            "finite_cad_impedance_approximation",
            "solver_and_physics_reselection",
        ],
        "silent_infinite_ground_claim": False,
    }
    if (
        set(result) != expected_keys
        or result.get("schema") != "hfss_sbr_agent/forward_validation/v2"
        or result.get("target_root") != str(root)
        or result.get("scenarios") != expected_scenarios
        or result.get("confusion_replays") != expected_replays
        or result.get("ground_decision") != expected_ground_decision
        or result.get("operation_evidence")
        != {
            "mode": "target_tree_offline_probe",
            "fake_adapter_only": True,
            "live_operation_requested": False,
            "registry_operation_requested": False,
            "solver_operation_requested": False,
        }
        or result.get("live_adapter_invoked") is not False
        or result.get("registry_accessed") is not False
        or result.get("solver_invoked") is not False
    ):
        raise ReleaseValidationError(
            "target forward probe result contract is incomplete or drifted"
        )
    return result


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
        failure = {
            "schema": RELEASE_VALIDATION_SCHEMA,
            "status": "fail",
            "error": {
                "class": type(exc).__name__,
                "message": str(exc),
            },
            "privacy_scan": {
                "status": "fail",
                "hit_count": (
                    1
                    if isinstance(exc, ReleaseValidationError)
                    and exc.privacy_category
                    else 0
                ),
                "checks": (
                    {exc.privacy_category: 1}
                    if isinstance(exc, ReleaseValidationError)
                    and exc.privacy_category
                    else {}
                ),
                "file": (
                    exc.relative_path
                    if isinstance(exc, ReleaseValidationError)
                    else None
                ),
            },
        }
        if args.summary is not None:
            try:
                args.summary.parent.mkdir(parents=True, exist_ok=True)
                args.summary.write_text(
                    json.dumps(
                        failure,
                        ensure_ascii=False,
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n",
                    encoding="utf-8",
                )
            except OSError:
                pass
        sys.stderr.write(
            "release validation failed [%s]: %s\n"
            % (type(exc).__name__, exc)
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
