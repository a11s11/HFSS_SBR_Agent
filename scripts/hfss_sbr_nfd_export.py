"""Fail-closed live profile/NFD export core for an attached AEDT design.

This module never attaches to Desktop, opens a project, starts a solve, writes
completion receipts, or changes DSO/registry state.  The caller must supply an
already attached and identity-verified design object plus a validated config.
"""
from __future__ import annotations

import json
import math
import os
import re
import secrets
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from _common import (
    ContractError,
    atomic_json,
    canonical_json_hash,
    config_binding,
    require_not_future_utc,
    sha256_bytes,
    sha256_file,
    utc_now,
    validate_config,
)
from hfss_sbr_batch import expected_variations
from hfss_sbr_build_ironpython import (
    MODEL_FINGERPRINT_VARIABLE,
    model_contract_fingerprint,
)
from hfss_sbr_nfd import (
    NFD_PROVENANCE_SCHEMA,
    line_coordinates,
    parse_nfd_from_config,
)
from hfss_sbr_profiles import (
    assert_profile_command,
    profile_binding,
    validate_profile_binding,
)
from hfss_sbr_source_contract import configured_scattered_source_contract

EXPORT_SCHEMA = "hfss_sbr_agent/live_profile_nfd_export/v1"
SOURCE_PAYLOAD_SCHEMA = "hfss_sbr_agent/scattered_source_payload/v1"
LIVE_IDENTITY_SCHEMA = "hfss_sbr_agent/live_design_identity/v1"
LIVE_EXECUTION_SCHEMA = "hfss_sbr_agent/live_execution/v1"
OUTPUT_RESERVATION_SCHEMA = "hfss_sbr_agent/export_reservation/v1"
_HEX_SHA256 = re.compile(r"[0-9A-Fa-f]{64}", re.ASCII)
_ANGLE = re.compile(
    r"^\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)"
    r"\s*deg\s*$",
    re.IGNORECASE | re.ASCII,
)


def _under_root(path: str | Path, root: str | Path, label: str) -> Path:
    destination = Path(path).resolve()
    boundary = Path(root).resolve()
    try:
        destination.relative_to(boundary)
    except ValueError as exc:
        raise ContractError("%s 必须位于配置的受控输出目录内" % label) from exc
    return destination


def _temporary_export_path(destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, raw_path = tempfile.mkstemp(
        prefix=destination.name + ".tmp-",
        suffix=destination.suffix,
        dir=str(destination.parent),
    )
    os.close(descriptor)
    temporary = Path(raw_path)
    temporary.unlink()
    return temporary


def _reservation_bytes(
    *,
    token: str,
    requested_variation: str,
    config: dict[str, Any],
) -> bytes:
    marker = {
        "schema_version": OUTPUT_RESERVATION_SCHEMA,
        "created_utc": utc_now(),
        "status": "reserved_before_live_export",
        "reservation_token": token,
        "requested_variation": requested_variation,
        "config_semantic_sha256": config_binding(config)[
            "config_semantic_sha256"
        ],
        "profile": profile_binding(config),
    }
    return (
        json.dumps(marker, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")


def _reserve_output_set(
    destinations: tuple[Path, ...],
    *,
    requested_variation: str,
    config: dict[str, Any],
) -> dict[Path, bytes]:
    """Reserve every final output with one transaction token and O_EXCL.

    The final paths themselves are reserved, rather than adjacent lock files,
    so a second process cannot claim a profile, NFD, or receipt filename while
    AEDT is exporting to temporary files.
    """
    token = secrets.token_hex(32)
    marker = _reservation_bytes(
        token=token,
        requested_variation=requested_variation,
        config=config,
    )
    reservations: dict[Path, bytes] = {}
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    try:
        for destination in destinations:
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                descriptor = os.open(str(destination), flags, 0o600)
            except FileExistsError as exc:
                raise ContractError(
                    "拒绝覆盖已有导出文件: %s" % destination.name
                ) from exc
            reservations[destination] = marker
            try:
                view = memoryview(marker)
                while view:
                    written = os.write(descriptor, view)
                    if written <= 0:
                        raise OSError(
                            "export reservation write returned zero bytes"
                        )
                    view = view[written:]
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    except Exception:
        _remove_owned_outputs(reservations, {})
        raise
    return reservations


def _assert_owned_reservation(path: Path, marker: bytes) -> None:
    try:
        observed = path.read_bytes()
    except OSError as exc:
        raise ContractError(
            "导出预留在提交前丢失: %s" % path.name
        ) from exc
    if observed != marker:
        raise ContractError(
            "导出预留在提交前发生漂移: %s" % path.name
        )


def _remove_owned_outputs(
    reservations: Mapping[Path, bytes],
    committed_sha256: Mapping[Path, str],
) -> None:
    """Remove only markers or artifacts still proven to belong to this call."""
    for destination, marker in reversed(list(reservations.items())):
        try:
            if not destination.exists():
                continue
            observed = destination.read_bytes()
            expected_digest = committed_sha256.get(destination)
            marker_owned = (
                observed == marker
                or (
                    len(observed) < len(marker)
                    and marker.startswith(observed)
                )
            )
            artifact_owned = (
                expected_digest is not None
                and sha256_bytes(observed) == expected_digest
            )
            if not marker_owned and not artifact_owned:
                continue
            destination.unlink()
        except OSError:
            pass


def _frequency_expression(frequency_hz: Any, tolerance_hz: Any) -> str:
    try:
        frequency = float(frequency_hz)
        tolerance = float(tolerance_hz)
    except (TypeError, ValueError) as exc:
        raise ContractError("配置频率或频率容差不是数值") from exc
    if (
        not math.isfinite(frequency)
        or frequency <= 0.0
        or not math.isfinite(tolerance)
        or tolerance <= 0.0
    ):
        raise ContractError("配置频率与频率容差必须为有限正数")
    units = (
        ("GHz", 1.0e9),
        ("MHz", 1.0e6),
        ("kHz", 1.0e3),
        ("Hz", 1.0),
    )
    for unit, factor in units:
        scaled = frequency / factor
        if scaled < 1.0 and factor != 1.0:
            continue
        token = format(scaled, ".15g")
        reconstructed = float(token) * factor
        if abs(reconstructed - frequency) <= tolerance:
            return "%s%s" % (token, unit)
    return "%sHz" % format(frequency, ".17g")


def _requested_angle(config: dict[str, Any], requested: str) -> float:
    if not isinstance(requested, str) or requested not in expected_variations(
        config
    ):
        raise ContractError("requested variation 不属于配置的 Optimetrics 扫描")
    variable = re.escape(str(config["optimetrics"]["variable"]))
    match = re.fullmatch(
        variable + r"\s*=\s*(.+)",
        requested,
        flags=re.IGNORECASE | re.ASCII,
    )
    if match is None:
        raise ContractError("requested variation 格式无效")
    angle = _ANGLE.fullmatch(match.group(1))
    if angle is None:
        raise ContractError("requested variation 必须使用 deg")
    return float(angle.group(1))


def _angle_from_available_key(key: str, variable: str) -> float | None:
    pattern = re.compile(
        r"(?<![A-Za-z0-9_])"
        + re.escape(variable)
        + r"\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|([^\s;]+))",
        flags=re.IGNORECASE | re.ASCII,
    )
    matches = list(pattern.finditer(key))
    if len(matches) != 1:
        return None
    value = next(
        (
            group
            for group in matches[0].groups()
            if group is not None
        ),
        None,
    )
    if value is None:
        return None
    angle = _ANGLE.fullmatch(value)
    if angle is None:
        return None
    return float(angle.group(1))


def _resolve_exact_variation(
    solutions: Any,
    config: dict[str, Any],
    solution_name: str,
    requested: str,
) -> tuple[str, list[str]]:
    requested_angle = _requested_angle(config, requested)
    try:
        raw_values = solutions.GetAvailableVariations(solution_name)
    except Exception as exc:
        raise ContractError(
            "Solutions.GetAvailableVariations 调用失败: %s" % exc
        ) from exc
    if raw_values is None:
        raise ContractError("GetAvailableVariations 未返回 variation")
    values = [str(value) for value in raw_values]
    variable = str(config["optimetrics"]["variable"])
    tolerance = 1.0e-10 * max(1.0, abs(requested_angle))
    matches: list[str] = []
    for value in values:
        angle = _angle_from_available_key(value, variable)
        if angle is not None and abs(angle - requested_angle) <= tolerance:
            if value not in matches:
                matches.append(value)
    if len(matches) != 1:
        raise ContractError(
            "无法从 GetAvailableVariations 唯一解析 requested variation"
        )
    return matches[0], values


def _validate_source_contract(
    value: Any,
    config: dict[str, Any],
) -> tuple[list[list[Any]], str]:
    if not isinstance(value, Mapping):
        raise ContractError("source_contract 必须是映射")
    required = {
        "schema_version",
        "config_semantic_sha256",
        "profile",
        "payload_sha256",
        "payload",
    }
    if set(value) != required:
        raise ContractError("source_contract 字段不完整或含未知字段")
    if value["schema_version"] != SOURCE_PAYLOAD_SCHEMA:
        raise ContractError("source_contract schema 无效")
    semantic_hash = config_binding(config)["config_semantic_sha256"]
    if value["config_semantic_sha256"] != semantic_hash:
        raise ContractError("source_contract 与配置语义哈希不匹配")
    validate_profile_binding(
        value["profile"],
        config,
        require_actual=False,
    )
    payload = value["payload"]
    if (
        not isinstance(payload, list)
        or len(payload) < 2
        or any(not isinstance(row, list) for row in payload)
    ):
        raise ContractError("source_contract payload 必须含全局行和源行")
    expected_global: list[Any] = [
        "FieldType:=", "ScatteredFields",
        "IncludePortPostProcessing:=", False,
        "SpecifySystemPower:=", False,
        "UsePerElementArrayPower:=", True,
    ]
    if payload[0] != expected_global:
        raise ContractError(
            "source_contract 全局行必须严格设置 ScatteredFields"
        )
    names: list[str] = []
    for row in payload[1:]:
        if (
            len(row) != 6
            or row[0] != "Name:="
            or row[2] != "Magnitude:="
            or row[4] != "Phase:="
            or any(
                not isinstance(row[index], str)
                or not row[index].strip()
                for index in (1, 3, 5)
            )
        ):
            raise ContractError("source_contract 源行格式无效")
        names.append(row[1])
    if len(set(names)) != len(names):
        raise ContractError("source_contract 源名称重复")
    digest = value["payload_sha256"]
    if (
        not isinstance(digest, str)
        or _HEX_SHA256.fullmatch(digest) is None
        or digest.upper() != canonical_json_hash(payload)
    ):
        raise ContractError("source_contract payload SHA256 不匹配")
    configured = configured_scattered_source_contract(
        config,
        required=True,
    )
    if configured is None:  # pragma: no cover - required=True is fail-closed.
        raise ContractError("配置缺少固定 scattered_field_source_contract")
    if (
        payload != configured["payload"]
        or digest.upper() != configured["sha256"]
    ):
        raise ContractError(
            "source_contract 与配置固定的 payload/hash 不一致"
        )
    return [list(row) for row in payload], digest.upper()


def _validate_identity_binding(
    value: Any,
    config: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ContractError("identity_binding 必须是映射")
    required = {
        "schema_version",
        "host",
        "transport",
        "version",
        "pid",
        "endpoint_port",
        "desktop_configuration",
        "project_path",
        "project_name",
        "design_name",
        "profile",
    }
    if set(value) != required:
        raise ContractError("identity_binding 字段不完整或含未知字段")
    validate_profile_binding(value["profile"], config, require_actual=True)
    if (
        value["schema_version"] != LIVE_IDENTITY_SCHEMA
        or value["host"] != "localhost"
        or value["transport"] != "DesktopPlugin"
        or value["version"] != config["toolchain"]["product_version"]
    ):
        raise ContractError("identity_binding 宿主、传输或版本不匹配")
    if type(value["pid"]) is not int or value["pid"] <= 0:
        raise ContractError("identity_binding PID 无效")
    if (
        type(value["endpoint_port"]) is not int
        or value["endpoint_port"] < 1
        or value["endpoint_port"] > 65535
    ):
        raise ContractError("identity_binding DesktopPlugin endpoint port 无效")
    if (
        not isinstance(value["desktop_configuration"], str)
        or not value["desktop_configuration"]
    ):
        raise ContractError("identity_binding desktop_configuration 无效")
    raw_project_path = value["project_path"]
    if (
        not isinstance(raw_project_path, str)
        or not raw_project_path.strip()
        or not Path(raw_project_path).is_absolute()
    ):
        raise ContractError("identity_binding project_path 必须是绝对路径")
    actual_project_path = Path(raw_project_path).resolve()
    expected_project_path = Path(config["project_path"]).resolve()
    if os.path.normcase(str(actual_project_path)) != os.path.normcase(
        str(expected_project_path)
    ):
        raise ContractError("identity_binding project_path 与配置不匹配")
    if value["project_name"] != config["model"]["project_name"]:
        raise ContractError("identity_binding project_name 与配置不匹配")
    if value["design_name"] != config["model"]["design_name"]:
        raise ContractError("identity_binding design_name 与配置不匹配")
    result = dict(value)
    result["project_path"] = str(actual_project_path)
    result["binding_sha256"] = canonical_json_hash(dict(value))
    return result


def _live_design_from_connection(
    connection: Any,
    config: dict[str, Any],
    identity: Mapping[str, Any],
) -> tuple[Any, dict[str, Any]]:
    """Read the active model from the same attached Desktop before mutation."""
    desktop = getattr(connection, "desktop", None)
    endpoint_host = getattr(connection, "host", None)
    endpoint_port = getattr(connection, "port", None)
    if (
        desktop is None
        or endpoint_host != "localhost"
        or type(endpoint_port) is not int
        or not 1 <= endpoint_port <= 65535
        or endpoint_port != identity["endpoint_port"]
    ):
        raise ContractError("live DesktopPlugin endpoint port 绑定漂移")
    try:
        version = str(desktop.GetVersion())
        pid = int(desktop.GetProcessID())
        desktop_configuration = str(desktop.GetDesktopConfiguration())
        project = desktop.GetActiveProject()
    except Exception as exc:
        raise ContractError("live Desktop 身份读回失败: %s" % exc) from exc
    if (
        not version.startswith(str(identity["version"]))
        or pid != identity["pid"]
        or desktop_configuration != identity["desktop_configuration"]
        or project is None
    ):
        raise ContractError("live Desktop 身份与 identity_binding 不匹配")
    try:
        project_name = str(project.GetName())
        raw_project_path = Path(str(project.GetPath()))
        if raw_project_path.suffix.lower() != ".aedt":
            raw_project_path = raw_project_path / (project_name + ".aedt")
        project_path = raw_project_path.resolve()
        design = project.GetActiveDesign()
        design_name = "" if design is None else str(design.GetName())
        raw_model_fingerprint = str(
            design.GetVariableValue(MODEL_FINGERPRINT_VARIABLE)
        )
    except Exception as exc:
        raise ContractError("live project/design 读回失败: %s" % exc) from exc
    live_model_fingerprint = (
        raw_model_fingerprint.strip().strip('"').strip("'").upper()
    )
    expected_model_fingerprint = model_contract_fingerprint(config).upper()
    expected_project_path = Path(config["project_path"]).resolve()
    if (
        project_name != identity["project_name"]
        or os.path.normcase(str(project_path))
        != os.path.normcase(str(expected_project_path))
        or os.path.normcase(str(project_path))
        != os.path.normcase(str(Path(identity["project_path"]).resolve()))
        or design_name != identity["design_name"]
        or live_model_fingerprint != expected_model_fingerprint
    ):
        raise ContractError(
            "live project/design/model fingerprint 与配置绑定不匹配"
        )
    try:
        analysis_setups = [
            str(item)
            for item in design.GetModule("AnalysisSetup").GetSetups()
        ]
        optimetrics_setups = [
            str(item)
            for item in design.GetModule("Optimetrics").GetSetupNames()
        ]
    except Exception as exc:
        raise ContractError("live setup 读回失败: %s" % exc) from exc
    if (
        config["sbr"]["setup_name"] not in analysis_setups
        or config["optimetrics"]["setup_name"] not in optimetrics_setups
    ):
        raise ContractError("live analysis/Optimetrics setup 绑定漂移")
    return design, {
        "host": "localhost",
        "transport": "DesktopPlugin",
        "version": version,
        "pid": pid,
        "endpoint_port": endpoint_port,
        "endpoint_verified_by_connection_context": True,
        "desktop_configuration": desktop_configuration,
        "project_path": str(project_path),
        "project_name": project_name,
        "design_name": design_name,
        "analysis_setup": config["sbr"]["setup_name"],
        "optimetrics_setup": config["optimetrics"]["setup_name"],
        "model_fingerprint_variable": MODEL_FINGERPRINT_VARIABLE,
        "model_contract_fingerprint": live_model_fingerprint,
        "profile": profile_binding(
            config,
            actual_product_version=version,
        ),
    }


def _audit_profile_with_callback(
    auditor: Callable[[Path, dict[str, Any], str], Mapping[str, Any]],
    path: Path,
    config: dict[str, Any],
    variation_key: str,
) -> dict[str, str]:
    try:
        result = auditor(path, config, variation_key)
    except ContractError:
        raise
    except Exception as exc:
        raise ContractError("profile_auditor 拒绝或解析失败: %s" % exc) from exc
    if not isinstance(result, Mapping):
        raise ContractError("profile_auditor 必须返回映射")
    schema = result.get("schema_version")
    digest = result.get("sha256")
    if not isinstance(schema, str) or not schema.strip():
        raise ContractError("profile_auditor 缺少 schema_version")
    if (
        not isinstance(digest, str)
        or _HEX_SHA256.fullmatch(digest) is None
        or digest.upper() != sha256_file(path)
    ):
        raise ContractError("profile_auditor SHA256 与临时 profile 不一致")
    return {
        "auditor_schema_version": schema,
        "sha256": digest.upper(),
        "claim_scope": "raw_profile_integrity_only",
    }


def _validate_parent_live_execution(
    path_value: str | Path,
    config: dict[str, Any],
    identity: Mapping[str, Any],
    requested_variation: str,
) -> dict[str, Any]:
    path = _under_root(
        path_value,
        config["exports"]["receipt_dir"],
        "parent_live_execution",
    )
    if not path.is_file() or path.stat().st_size == 0:
        raise ContractError("parent live execution receipt is missing or empty")
    try:
        raw_receipt = path.read_bytes()
        receipt_sha256 = sha256_bytes(raw_receipt)
        receipt = json.loads(raw_receipt.decode("utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ContractError(
            "parent live execution receipt cannot be parsed"
        ) from exc
    if not isinstance(receipt, Mapping):
        raise ContractError("parent live execution receipt must be an object")
    required = {
        "schema_version",
        "started_utc",
        "created_utc",
        "request_sha256",
        "config_sha256",
        "payload_sha256",
        "compile_probe",
        "identity_evidence_sha256",
        "action",
        "status",
        "completion_claimed",
        "formal_completion_created",
        "post_action_evidence_required",
        "binding",
        "identity_readback",
        "pre_resume_idle_audit",
        "solver_calls",
        "release",
    }
    if set(receipt) != required:
        raise ContractError("parent live execution receipt fields mismatch")
    if (
        receipt["schema_version"] != LIVE_EXECUTION_SCHEMA
        or receipt["action"] not in {"pilot", "run", "resume"}
        or receipt["status"] != "solver_call_returned_evidence_pending"
        or receipt["completion_claimed"] is not False
        or receipt["formal_completion_created"] is not False
        or receipt["compile_probe"] is not None
    ):
        raise ContractError("parent live execution status is not export-eligible")
    started_utc = require_not_future_utc(receipt["started_utc"])
    created_utc = require_not_future_utc(receipt["created_utc"])
    if created_utc < started_utc:
        raise ContractError("parent live execution timestamps are reversed")
    for field in (
        "request_sha256",
        "config_sha256",
        "payload_sha256",
        "identity_evidence_sha256",
    ):
        if (
            not isinstance(receipt[field], str)
            or _HEX_SHA256.fullmatch(receipt[field]) is None
        ):
            raise ContractError(
                "parent live execution %s is not SHA256" % field
            )
    required_post_action = {
        "batch_allocation",
        "batch_sweep",
        "variation_profile",
        "ScatteredFields_NFD",
        "live_profile_nfd_export_receipt",
    }
    post_action = receipt["post_action_evidence_required"]
    if (
        not isinstance(post_action, list)
        or len(post_action) != len(set(post_action))
        or set(post_action) != required_post_action
    ):
        raise ContractError(
            "parent live execution post-action evidence contract mismatch"
        )
    binding = receipt["binding"]
    required_binding = {
        "project_name",
        "project_path",
        "project_path_sha256",
        "design_name",
        "analysis_setup",
        "optimetrics_setup",
        "variation_variable",
        "expected_variations",
        "model_fingerprint_variable",
        "model_contract_fingerprint",
        "profile",
    }
    expected_project_path = Path(config["project_path"]).resolve()
    expected_project_digest = sha256_bytes(
        os.path.normcase(str(expected_project_path)).encode("utf-8")
    )
    if (
        not isinstance(binding, Mapping)
        or set(binding) != required_binding
        or binding.get("project_name") != config["model"]["project_name"]
        or Path(str(binding.get("project_path", ""))).resolve()
        != expected_project_path
        or binding.get("project_path_sha256") != expected_project_digest
        or binding.get("design_name") != config["model"]["design_name"]
        or binding.get("analysis_setup") != config["sbr"]["setup_name"]
        or binding.get("optimetrics_setup")
        != config["optimetrics"]["setup_name"]
        or binding.get("variation_variable")
        != config["optimetrics"]["variable"]
        or binding.get("expected_variations") != expected_variations(config)
        or binding.get("model_fingerprint_variable")
        != MODEL_FINGERPRINT_VARIABLE
        or str(binding.get("model_contract_fingerprint", "")).upper()
        != model_contract_fingerprint(config).upper()
        or binding.get("profile") != profile_binding(config)
        or requested_variation not in binding.get("expected_variations", [])
    ):
        raise ContractError("parent live execution model binding mismatch")
    readback = receipt["identity_readback"]
    if isinstance(readback, Mapping):
        validate_profile_binding(
            readback.get("profile"),
            config,
            require_actual=True,
        )
    if (
        not isinstance(readback, Mapping)
        or readback.get("transport") != "DesktopPlugin"
        or readback.get("pid") != identity["pid"]
        or readback.get("endpoint_port") != identity["endpoint_port"]
        or not str(readback.get("version", "")).startswith(
            str(identity["version"])
        )
        or readback.get("desktop_configuration")
        != identity["desktop_configuration"]
    ):
        raise ContractError("parent live execution identity binding mismatch")
    release = receipt["release"]
    if (
        not isinstance(release, Mapping)
        or release.get("attempted") is not True
        or release.get("count") != 1
        or release.get("succeeded") is not True
    ):
        raise ContractError("parent live execution was not cleanly released")
    idle_audit = receipt["pre_resume_idle_audit"]
    if receipt["action"] == "resume":
        required_idle_fields = {
            "source",
            "method",
            "created_utc",
            "pid",
            "endpoint_port",
            "project_name",
            "design_name",
            "analysis_setup",
            "simulations_running",
            "state",
        }
        if (
            not isinstance(idle_audit, Mapping)
            or set(idle_audit) != required_idle_fields
            or idle_audit.get("source")
            != "fixed_desktopplugin_live_auditor"
            or idle_audit.get("method")
            != "oDesktop.AreThereSimulationsRunning"
            or idle_audit.get("pid") != identity["pid"]
            or idle_audit.get("endpoint_port")
            != identity["endpoint_port"]
            or idle_audit.get("project_name")
            != config["model"]["project_name"]
            or idle_audit.get("design_name")
            != config["model"]["design_name"]
            or idle_audit.get("analysis_setup")
            != config["sbr"]["setup_name"]
            or idle_audit.get("simulations_running") is not False
            or idle_audit.get("state") != "idle"
        ):
            raise ContractError(
                "parent resume idle audit is missing or mismatched"
            )
        require_not_future_utc(idle_audit["created_utc"])
    elif idle_audit is not None:
        raise ContractError(
            "non-resume parent receipt must not contain resume idle audit"
        )
    solver_calls = receipt["solver_calls"]
    if not isinstance(solver_calls, list) or not solver_calls:
        raise ContractError("parent live execution has no solver call evidence")
    expected_variation_set = set(expected_variations(config))
    observed_variations: list[str] = []
    for item in solver_calls:
        if not isinstance(item, Mapping):
            raise ContractError(
                "parent live execution solver call is not an object"
            )
        method = item.get("method")
        if method == "Design.Analyze":
            if set(item) != {
                "method",
                "variation",
                "invocation_started_utc",
                "returned",
                "returned_utc",
            }:
                raise ContractError(
                    "parent Design.Analyze call fields mismatch"
                )
            variation = item["variation"]
            if variation not in expected_variation_set:
                raise ContractError(
                    "parent Design.Analyze variation is outside config"
                )
            observed_variations.append(variation)
        elif method == "Optimetrics.SolveSetup":
            if (
                set(item)
                != {
                    "method",
                    "setup",
                    "invocation_started_utc",
                    "returned",
                    "returned_utc",
                }
                or item["setup"] != config["optimetrics"]["setup_name"]
            ):
                raise ContractError(
                    "parent Optimetrics solver call fields mismatch"
                )
        else:
            raise ContractError(
                "parent live execution solver call method mismatch"
            )
        if item["returned"] is not True:
            raise ContractError(
                "parent live execution solver call did not return"
            )
        invoked = require_not_future_utc(item["invocation_started_utc"])
        returned = require_not_future_utc(item["returned_utc"])
        if returned < invoked:
            raise ContractError(
                "parent live execution solver call timestamps are reversed"
            )
    if receipt["action"] == "pilot":
        if (
            len(solver_calls) != 1
            or solver_calls[0]["method"] != "Design.Analyze"
            or observed_variations != [requested_variation]
            or requested_variation
            != expected_variations(config)[0]
        ):
            raise ContractError(
                "parent live execution does not bind the requested variation"
            )
    elif receipt["action"] == "run":
        if (
            len(solver_calls) != 1
            or solver_calls[0]["method"] != "Optimetrics.SolveSetup"
        ):
            raise ContractError(
                "parent Optimetrics solver call evidence mismatch"
            )
    else:
        if (
            any(item["method"] != "Design.Analyze" for item in solver_calls)
            or len(observed_variations) != len(set(observed_variations))
            or requested_variation not in observed_variations
        ):
            raise ContractError(
                "parent resume solver calls do not bind requested variation"
            )
    return {
        "path": str(path),
        "sha256": receipt_sha256,
        "request_sha256": receipt["request_sha256"],
        "created_utc": receipt["created_utc"],
        "action": receipt["action"],
        "status": receipt["status"],
        "solver_completion_attested": False,
    }


def export_profile_and_nfd(
    connection: Any,
    config: dict[str, Any],
    *,
    requested_variation: str,
    parent_live_execution: str | Path,
    profile_output: str | Path,
    nfd_output: str | Path,
    export_receipt_output: str | Path,
    profile_auditor: (
        Callable[[Path, dict[str, Any], str], Mapping[str, Any]] | None
    ),
    source_contract: Mapping[str, Any],
    identity_binding: Mapping[str, Any],
) -> dict[str, Any]:
    """Export one solved variation without creating completion evidence.

    ``profile_auditor`` is mandatory because the public skill does not assume a
    universal HFSS profile grammar.  It must parse the temporary profile,
    reject invalid evidence, and return its own schema plus the exact SHA-256.
    ``source_contract`` supplies a fixed, hash-bound ``EditSources`` payload;
    this core never infers or rewrites excitations through unverified getters.
    """
    checked = validate_config(config)
    assert_profile_command(checked, "run", execute=True)
    identity_audit = _validate_identity_binding(identity_binding, checked)
    if profile_auditor is None or not callable(profile_auditor):
        raise ContractError(
            "profile_auditor is mandatory and defaults to fail closed"
        )
    source_payload, source_payload_hash = _validate_source_contract(
        source_contract,
        checked,
    )
    parent_execution = _validate_parent_live_execution(
        parent_live_execution,
        checked,
        identity_audit,
        requested_variation,
    )

    profile_destination = _under_root(
        profile_output,
        checked["exports"]["receipt_dir"],
        "profile_output",
    )
    nfd_destination = _under_root(
        nfd_output,
        checked["exports"]["nfd_dir"],
        "nfd_output",
    )
    export_receipt_destination = _under_root(
        export_receipt_output,
        checked["exports"]["receipt_dir"],
        "export_receipt_output",
    )
    if len(
        {
            profile_destination,
            nfd_destination,
            export_receipt_destination,
        }
    ) != 3:
        raise ContractError("profile、NFD 和 export receipt 路径必须不同")
    destinations = (
        profile_destination,
        nfd_destination,
        export_receipt_destination,
    )
    reservations = _reserve_output_set(
        destinations,
        requested_variation=requested_variation,
        config=checked,
    )
    committed_sha256: dict[Path, str] = {}
    profile_temporary: Path | None = None
    nfd_temporary: Path | None = None
    try:
        design, live_identity = _live_design_from_connection(
            connection,
            checked,
            identity_audit,
        )
        solution_name = "%s : Sweep" % checked["sbr"]["setup_name"]
        try:
            solutions = design.GetModule("Solutions")
            rad_field = design.GetModule("RadField")
        except Exception as exc:
            raise ContractError(
                "无法取得 AEDT Solutions/RadField 模块: %s" % exc
            ) from exc

        exact_variation, available = _resolve_exact_variation(
            solutions,
            checked,
            solution_name,
            requested_variation,
        )
        try:
            solutions.EditSources(source_payload)
        except Exception as exc:
            raise ContractError(
                "Solutions.EditSources(ScatteredFields) 调用失败: %s" % exc
            ) from exc

        profile_temporary = _temporary_export_path(profile_destination)
        nfd_temporary = _temporary_export_path(nfd_destination)
        try:
            design.ExportProfile(
                str(checked["sbr"]["setup_name"]),
                exact_variation,
                str(profile_temporary),
                True,
            )
        except Exception as exc:
            raise ContractError(
                "Design.ExportProfile 调用失败: %s" % exc
            ) from exc
        if (
            not profile_temporary.is_file()
            or profile_temporary.stat().st_size == 0
        ):
            raise ContractError("ExportProfile 未产生非空临时文件")
        profile_audit = _audit_profile_with_callback(
            profile_auditor,
            profile_temporary,
            checked,
            exact_variation,
        )

        intrinsic_key = "Freq='%s'" % _frequency_expression(
            checked["near_field"]["expected_frequency_hz"],
            checked["validation"]["frequency_tolerance_hz"],
        )
        export_parameters = [
            "ExportFileName:=",
            str(nfd_temporary),
            "SetupName:=",
            str(checked["near_field"]["name"]),
            "IntrinsicVariationKey:=",
            intrinsic_key,
            "DesignVariationKey:=",
            exact_variation,
            "SolutionName:=",
            solution_name,
            "Quantity:=",
            "",
        ]
        try:
            rad_field.ExportRadiationFieldsToFile(export_parameters)
        except Exception as exc:
            raise ContractError(
                "RadField.ExportRadiationFieldsToFile 调用失败: %s" % exc
            ) from exc
        nfd_provenance = {
            "schema_version": NFD_PROVENANCE_SCHEMA,
            "created_utc": utc_now(),
            "producer": "live_profile_nfd_export",
            "profile": live_identity["profile"],
            "content_sha256": sha256_file(nfd_temporary),
            "solution": {
                "project_name": checked["model"]["project_name"],
                "design_name": checked["model"]["design_name"],
                "analysis_setup": checked["sbr"]["setup_name"],
                "solution_name": solution_name,
                "field_type": "ScatteredFields",
                "variation": requested_variation,
            },
            "data": {
                "frequency_hz": checked["near_field"][
                    "expected_frequency_hz"
                ],
                "rows": checked["near_field"]["points"],
                "columns": checked["near_field"]["expected_columns"],
                "coordinates": line_coordinates(
                    checked["near_field"]["line_start"],
                    checked["near_field"]["line_stop"],
                    checked["near_field"]["points"],
                ),
            },
        }
        nfd_audit = parse_nfd_from_config(
            nfd_temporary,
            checked,
            nfd_provenance,
        )

        _assert_owned_reservation(
            profile_destination, reservations[profile_destination]
        )
        committed_sha256[profile_destination] = profile_audit["sha256"]
        os.replace(str(profile_temporary), str(profile_destination))
        profile_temporary = None
        if sha256_file(profile_destination) != profile_audit["sha256"]:
            raise ContractError("profile 在原子提交期间发生变化")

        _assert_owned_reservation(
            nfd_destination, reservations[nfd_destination]
        )
        committed_sha256[nfd_destination] = nfd_audit["sha256"]
        os.replace(str(nfd_temporary), str(nfd_destination))
        nfd_temporary = None
        committed_nfd = parse_nfd_from_config(
            nfd_destination,
            checked,
            nfd_provenance,
        )
        if committed_nfd["sha256"] != nfd_audit["sha256"]:
            raise ContractError("NFD 在原子提交期间发生变化")

        result = {
            "schema_version": EXPORT_SCHEMA,
            "created_utc": utc_now(),
            "artifact_scope": "local_traceable",
            "status": "validated_result_artifact",
            "completion_scope": "validated_export_artifact_only",
            "solver_completion_attested": False,
            "requested_variation": requested_variation,
            "design_variation_key": exact_variation,
            "available_variations_snapshot": available,
            "field_type": "ScatteredFields",
            "solution_name": solution_name,
            "intrinsic_variation_key": intrinsic_key,
            "source_payload_sha256": source_payload_hash,
            "parent_live_execution": parent_execution,
            "identity_binding": identity_audit,
            "live_identity_readback": live_identity,
            "profile": {
                "path": str(profile_destination),
                "sha256": profile_audit["sha256"],
                "auditor_schema_version": profile_audit[
                    "auditor_schema_version"
                ],
                "claim_scope": profile_audit["claim_scope"],
            },
            "nfd": committed_nfd,
            "formal_completion_created": False,
        }
        _assert_owned_reservation(
            export_receipt_destination,
            reservations[export_receipt_destination],
        )
        expected_receipt_bytes = (
            json.dumps(
                result,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        committed_sha256[export_receipt_destination] = sha256_bytes(
            expected_receipt_bytes
        )
        atomic_json(export_receipt_destination, result)
        if (
            sha256_file(export_receipt_destination)
            != committed_sha256[export_receipt_destination]
        ):
            raise ContractError(
                "export receipt 在原子提交期间发生变化"
            )
        return result
    except Exception:
        _remove_owned_outputs(reservations, committed_sha256)
        raise
    finally:
        for temporary in (profile_temporary, nfd_temporary):
            if temporary is not None and temporary.exists():
                try:
                    temporary.unlink()
                except OSError:
                    pass
