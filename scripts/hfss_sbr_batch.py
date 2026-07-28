"""Optimetrics intent, checkpoint, and evidence reconciliation."""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from _common import (
    ContractError,
    RECEIPT_SCHEMA,
    atomic_create_bytes,
    atomic_json,
    config_binding,
    make_receipt,
    optimetrics_step_count,
    parse_utc,
    require_not_future_utc,
    sha256_bytes,
    sha256_file,
)
from hfss_sbr_nfd import (
    NFD_PROVENANCE_SCHEMA,
    line_coordinates,
    parse_nfd_from_config,
)
from hfss_sbr_profiles import validate_profile_binding
from hfss_sbr_source_contract import configured_scattered_source_contract

CHECKPOINT_SCHEMA = "hfss_sbr_agent/checkpoint/v1"
ALLOCATION_EVIDENCE_SCHEMA = (
    "hfss_sbr_agent/batch_allocation_evidence/v1"
)
SWEEP_EVIDENCE_SCHEMA = "hfss_sbr_agent/batch_sweep_evidence/v1"
PROFILE_EVIDENCE_SCHEMA = (
    "hfss_sbr_agent/variation_profile_evidence/v1"
)
_HEX_SHA256 = re.compile(r"[0-9A-Fa-f]{64}", re.ASCII)
_FORBIDDEN_DIAGNOSTICS = (
    "crash",
    "cancel",
    "traceback",
    "fatal",
    "abnormal termination",
    "controller timeout",
    "controller_timeout",
)


def expected_variations(config: dict[str, Any]) -> list[str]:
    opt = config["optimetrics"]
    start = float(opt["start_deg"])
    stop = float(opt["stop_deg"])
    step = float(opt["step_deg"])
    interval_count = optimetrics_step_count(start, stop, step)
    values = [start + index * step for index in range(interval_count + 1)]
    # Canonicalize the final point to the configured stop value.  This prevents
    # a rounded endpoint such as 0.30000000000000004 from becoming a distinct
    # or out-of-range variation label.
    values[-1] = stop
    return ["%s=%.12gdeg" % (opt["variable"], value) for value in values]


def execution_intent(
    config: dict[str, Any],
    kind: str,
    variations: list[str],
) -> dict[str, Any]:
    return make_receipt(
        kind,
        config,
        submission_state="not_submitted",
        solver_started=False,
        attached=False,
        optimetrics_setup=config["optimetrics"]["setup_name"],
        variations=variations,
        completion_contract={
            "batch_allocation_required": True,
            "batch_sweep_completion_required": True,
            "profile_evidence_required": True,
            "nfd_evidence_required": True,
            "variation_normal_message_required": False,
            "controller_timeout_means_solver_stopped": False,
            "resume_requires_independent_idle_evidence": True,
            "blind_process_termination_allowed": False,
        },
    )


def new_checkpoint(config: dict[str, Any], receipt_paths: list[Any]) -> dict[str, Any]:
    return {
        "schema_version": CHECKPOINT_SCHEMA,
        "created_utc": make_receipt("timestamp")["created_utc"],
        "binding": config_binding(config),
        "receipt_paths": list(receipt_paths),
    }


def _read_json_snapshot(
    path: Path,
    label: str,
    *,
    expected_sha256: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Read, hash, and parse one immutable byte snapshot.

    JSON evidence must not be hashed through one file open and parsed through a
    later file open.  Returning the digest of the exact parsed bytes closes
    that check/use gap while still allowing persistent evidence to remain valid
    across restarts.
    """
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ContractError("%s 无法读取: %s" % (label, exc)) from exc
    if not raw:
        raise ContractError("%s 证据文件为空" % label)
    digest = sha256_bytes(raw)
    if expected_sha256 is not None and digest != expected_sha256.upper():
        raise ContractError("%s SHA256 不匹配" % label)
    try:
        value = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError("%s 无法读取: %s" % (label, exc)) from exc
    if not isinstance(value, dict):
        raise ContractError("%s 根节点必须是对象" % label)
    return value, digest


def _read_json(path: Path, label: str) -> dict[str, Any]:
    value, _ = _read_json_snapshot(path, label)
    return value


def _bound(receipt: dict[str, Any], config: dict[str, Any]) -> None:
    if receipt.get("binding") != config_binding(config):
        raise ContractError("receipt profile/run/project binding mismatch")


def _exact_keys(value: Any, label: str, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ContractError("%s 必须是 JSON 对象" % label)
    actual = set(value)
    missing = sorted(keys - actual)
    unknown = sorted(actual - keys)
    if missing:
        raise ContractError("%s 缺少字段: %s" % (label, ", ".join(missing)))
    if unknown:
        raise ContractError("%s 含未知字段: %s" % (label, ", ".join(unknown)))
    return value


def _strict_int(value: Any, label: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ContractError("%s 必须是大于等于 %d 的整数" % (label, minimum))
    return value


def _finite(value: Any, label: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise ContractError("%s 必须是有限数值" % label)
    return float(value)


def _nonempty(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContractError("%s 必须是非空字符串" % label)
    return value


def _string_list(value: Any, label: str, *, nonempty: bool = False) -> list[str]:
    if not isinstance(value, list) or (nonempty and not value):
        raise ContractError("%s 必须是%s字符串数组" % (
            label, "非空" if nonempty else "",
        ))
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise ContractError("%s 只能包含非空字符串" % label)
    return list(value)


def _evidence_reference(
    value: Any,
    label: str,
    *,
    root: str | Path | None = None,
) -> tuple[Path, str]:
    reference = _exact_keys(value, label, {"path", "sha256"})
    raw_path = _nonempty(reference["path"], label + ".path")
    digest = _nonempty(reference["sha256"], label + ".sha256").upper()
    if not _HEX_SHA256.fullmatch(digest):
        raise ContractError("%s.sha256 必须是 64 位十六进制" % label)
    path = Path(raw_path).resolve()
    if root is not None:
        _require_under(path, root, label)
    if not path.is_file() or path.stat().st_size == 0:
        raise ContractError("%s 证据文件缺失或为空" % label)
    return path, digest


def _require_under(path: Path, root: str | Path, label: str) -> None:
    boundary = Path(root).resolve()
    try:
        path.relative_to(boundary)
    except ValueError as exc:
        raise ContractError(
            "%s 必须位于受控目录 %s 内" % (label, boundary.name)
        ) from exc


def _nfd_evidence_reference(
    value: Any,
    label: str,
    config: dict[str, Any],
    receipt_variation: str,
) -> tuple[Path, str, dict[str, Any]]:
    reference = _exact_keys(
        value,
        label,
        {
            "path",
            "sha256",
            "binding",
            "variation",
            "field_type",
            "solution_name",
            "analysis_setup",
            "frequency_hz",
        },
    )
    if reference["binding"] != config_binding(config):
        raise ContractError("NFD profile/config binding mismatch")
    variation = _nonempty(reference["variation"], label + ".variation")
    if variation != receipt_variation:
        raise ContractError("NFD variation 与 completion 回执不匹配")
    field_type = _nonempty(reference["field_type"], label + ".field_type")
    if field_type != "ScatteredFields":
        raise ContractError("NFD field_type 必须为 ScatteredFields")
    solution_name = _nonempty(
        reference["solution_name"], label + ".solution_name"
    )
    analysis_setup = _nonempty(
        reference["analysis_setup"], label + ".analysis_setup"
    )
    if analysis_setup != config["sbr"]["setup_name"]:
        raise ContractError("NFD analysis_setup 与 SBR setup 不匹配")
    expected_solution_name = "%s : Sweep" % analysis_setup
    if solution_name != expected_solution_name:
        raise ContractError(
            "NFD solution_name 必须精确为 <analysis_setup> : Sweep"
        )
    frequency_hz = _finite(reference["frequency_hz"], label + ".frequency_hz")
    if frequency_hz <= 0.0:
        raise ContractError("NFD frequency_hz 必须大于 0")
    if (
        abs(frequency_hz - float(config["near_field"]["expected_frequency_hz"]))
        > float(config["validation"]["frequency_tolerance_hz"])
    ):
        raise ContractError("NFD reference 频率与配置不匹配")
    path, digest = _evidence_reference(
        {"path": reference["path"], "sha256": reference["sha256"]},
        label,
        root=config["exports"]["nfd_dir"],
    )
    return path, digest, {
        "path": str(path),
        "sha256": digest,
        "binding": reference["binding"],
        "variation": variation,
        "field_type": field_type,
        "solution_name": solution_name,
        "analysis_setup": analysis_setup,
        "frequency_hz": frequency_hz,
    }


def _validate_common_evidence(
    evidence: dict[str, Any],
    config: dict[str, Any],
    label: str,
) -> Any:
    if evidence["binding"] != config_binding(config):
        raise ContractError("%s 配置绑定不匹配" % label)
    if evidence["optimetrics_setup"] != config["optimetrics"]["setup_name"]:
        raise ContractError("%s Optimetrics setup 不匹配" % label)
    return require_not_future_utc(evidence["created_utc"])


def _validate_diagnostics(value: Any, label: str) -> list[str]:
    diagnostics = _string_list(value, label)
    text = "\n".join(diagnostics).casefold()
    for token in _FORBIDDEN_DIAGNOSTICS:
        if token in text:
            raise ContractError(
                "%s 含崩溃、取消、超时、traceback 或 fatal 异常: %s"
                % (label, token)
            )
    return diagnostics


def _parse_interval(
    value: dict[str, Any],
    start_key: str,
    end_key: str,
    label: str,
) -> tuple[Any, Any]:
    start = parse_utc(value[start_key])
    end = parse_utc(value[end_key])
    if end <= start:
        raise ContractError("%s 的结束时间必须晚于开始时间" % label)
    return start, end


def _validate_allocation_evidence(
    path: Path,
    config: dict[str, Any],
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    label = "batch allocation evidence"
    raw_evidence, evidence_sha256 = _read_json_snapshot(
        path,
        label,
        expected_sha256=expected_sha256,
    )
    evidence = _exact_keys(
        raw_evidence,
        label,
        {
            "schema_version",
            "created_utc",
            "binding",
            "optimetrics_setup",
            "compute_budget_cores",
            "allocations",
            "concurrent_overlap_peak_cores",
        },
    )
    if evidence["schema_version"] != ALLOCATION_EVIDENCE_SCHEMA:
        raise ContractError("batch allocation evidence schema 无效")
    created = _validate_common_evidence(evidence, config, label)
    budget = _strict_int(
        evidence["compute_budget_cores"],
        "batch allocation compute_budget_cores",
        1,
    )
    if budget != config["compute"]["cores"]:
        raise ContractError("batch allocation 计算预算与配置不匹配")
    raw_allocations = evidence["allocations"]
    if not isinstance(raw_allocations, list) or not raw_allocations:
        raise ContractError("batch allocation allocations 必须是非空数组")

    allowed_variations = set(expected_variations(config))
    seen: set[str] = set()
    allocations: list[dict[str, Any]] = []
    events: list[tuple[Any, int, int]] = []
    for index, raw in enumerate(raw_allocations):
        entry_label = "batch allocation allocations[%d]" % index
        entry = _exact_keys(
            raw,
            entry_label,
            {
                "variation",
                "start_utc",
                "end_utc",
                "allocated_cores",
                "mpi_ranks",
            },
        )
        variation = _nonempty(entry["variation"], entry_label + ".variation")
        if variation not in allowed_variations:
            raise ContractError("batch allocation 含配置外 variation")
        if variation in seen:
            raise ContractError("batch allocation 含重复 variation")
        seen.add(variation)
        start, end = _parse_interval(
            entry, "start_utc", "end_utc", entry_label
        )
        if end > created:
            raise ContractError("batch allocation 创建时间早于任务结束时间")
        cores = _strict_int(
            entry["allocated_cores"], entry_label + ".allocated_cores", 1
        )
        ranks = _strict_int(entry["mpi_ranks"], entry_label + ".mpi_ranks", 1)
        if cores > budget:
            raise ContractError("单任务分配核数超出计算预算")
        if ranks > cores:
            raise ContractError("MPI ranks 不得超过 allocated cores")
        allocations.append(
            {
                "variation": variation,
                "start_utc": entry["start_utc"],
                "end_utc": entry["end_utc"],
                "allocated_cores": cores,
                "mpi_ranks": ranks,
            }
        )
        # End events sort before start events at an identical timestamp, so
        # touching half-open intervals do not count as concurrent.
        events.append((start, 1, cores))
        events.append((end, 0, -cores))

    active_cores = 0
    calculated_peak = 0
    for _, _, delta in sorted(events, key=lambda item: (item[0], item[1])):
        active_cores += delta
        if active_cores < 0:
            raise ContractError("batch allocation 时间区间无法对账")
        calculated_peak = max(calculated_peak, active_cores)
    declared_peak = _strict_int(
        evidence["concurrent_overlap_peak_cores"],
        "batch allocation concurrent_overlap_peak_cores",
        1,
    )
    if declared_peak != calculated_peak:
        raise ContractError("batch allocation overlap 峰值与时间区间不一致")
    if calculated_peak > budget:
        raise ContractError("batch allocation 并发 overlap 超出计算预算")
    return {
        "schema_version": ALLOCATION_EVIDENCE_SCHEMA,
        "path": str(path),
        "sha256": evidence_sha256,
        "compute_budget_cores": budget,
        "concurrent_overlap_peak_cores": calculated_peak,
        "allocations": allocations,
        "claim_scope": "local_non_attested_diagnostic",
        "formal_completion_eligible": False,
        "tamper_resistance": "none",
    }


def _validate_sweep_evidence(
    path: Path,
    config: dict[str, Any],
    allocation: dict[str, Any],
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    label = "batch sweep evidence"
    raw_evidence, evidence_sha256 = _read_json_snapshot(
        path,
        label,
        expected_sha256=expected_sha256,
    )
    evidence = _exact_keys(
        raw_evidence,
        label,
        {
            "schema_version",
            "created_utc",
            "binding",
            "optimetrics_setup",
            "expected_frequency_hz",
            "expected_variations",
            "completed_variations",
            "point_count",
            "submission_mode",
            "blocking_call",
            "diagnostics",
        },
    )
    if evidence["schema_version"] != SWEEP_EVIDENCE_SCHEMA:
        raise ContractError("batch sweep evidence schema 无效")
    created = _validate_common_evidence(evidence, config, label)
    frequency = _finite(
        evidence["expected_frequency_hz"],
        "batch sweep expected_frequency_hz",
    )
    tolerance = float(config["validation"]["frequency_tolerance_hz"])
    if abs(frequency - float(config["sbr"]["frequency_hz"])) > tolerance:
        raise ContractError("batch sweep 频率与配置不匹配")

    expected = _string_list(
        evidence["expected_variations"],
        "batch sweep expected_variations",
        nonempty=True,
    )
    completed = _string_list(
        evidence["completed_variations"],
        "batch sweep completed_variations",
        nonempty=True,
    )
    if len(expected) != len(set(expected)):
        raise ContractError("batch sweep expected_variations 含重复项")
    if len(completed) != len(set(completed)):
        raise ContractError("batch sweep completed_variations 含重复项")
    configured = set(expected_variations(config))
    if not set(expected).issubset(configured):
        raise ContractError("batch sweep 含配置外 variation")
    point_count = _strict_int(
        evidence["point_count"], "batch sweep point_count", 1
    )
    if point_count != len(expected):
        raise ContractError("batch sweep point_count 与期望集合不一致")
    if set(completed) != set(expected) or len(completed) != point_count:
        raise ContractError("batch sweep 完成集合或点数不完整")
    submission_mode = evidence["submission_mode"]
    if submission_mode not in ("optimetrics_batch", "single_variation"):
        raise ContractError("batch sweep submission_mode 无效")
    if submission_mode == "single_variation" and (
        point_count != 1 or len(expected) != 1 or len(completed) != 1
    ):
        raise ContractError(
            "single_variation 必须恰好包含一个 expected/completed variation"
        )

    allocation_variations = {
        entry["variation"] for entry in allocation["allocations"]
    }
    if allocation_variations != set(expected):
        raise ContractError("batch sweep 与 allocation variation 集合不一致")

    blocking = _exact_keys(
        evidence["blocking_call"],
        "batch sweep blocking_call",
        {
            "method",
            "start_utc",
            "end_utc",
            "return_state",
            "return_code",
        },
    )
    expected_method = (
        "Optimetrics.SolveSetup"
        if submission_mode == "optimetrics_batch"
        else "Design.Analyze"
    )
    if blocking["method"] != expected_method:
        raise ContractError("batch sweep 阻塞调用方法无效")
    blocking_start, blocking_end = _parse_interval(
        blocking, "start_utc", "end_utc", "batch sweep blocking_call"
    )
    if blocking_end > created:
        raise ContractError("batch sweep 创建时间早于阻塞调用返回时间")
    if blocking["return_state"] != "returned":
        raise ContractError("batch sweep 阻塞调用未正常返回")
    if type(blocking["return_code"]) is not int or blocking["return_code"] != 0:
        raise ContractError("batch sweep 阻塞调用返回码非零")
    for entry in allocation["allocations"]:
        start = parse_utc(entry["start_utc"])
        end = parse_utc(entry["end_utc"])
        if start < blocking_start or end > blocking_end:
            raise ContractError("allocation 时间区间超出阻塞调用区间")
    diagnostics = _validate_diagnostics(
        evidence["diagnostics"], "batch sweep diagnostics"
    )
    return {
        "schema_version": SWEEP_EVIDENCE_SCHEMA,
        "path": str(path),
        "sha256": evidence_sha256,
        "expected_frequency_hz": frequency,
        "expected_variations": expected,
        "completed_variations": completed,
        "point_count": point_count,
        "submission_mode": submission_mode,
        "blocking_call": dict(blocking),
        "diagnostics": diagnostics,
        "claim_scope": "local_non_attested_diagnostic",
        "formal_completion_eligible": False,
        "tamper_resistance": "none",
    }


def _validate_profile_evidence(
    path: Path,
    config: dict[str, Any],
    receipt_variation: str,
    allocation: dict[str, Any],
    sweep: dict[str, Any],
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    label = "variation profile evidence"
    raw_evidence, evidence_sha256 = _read_json_snapshot(
        path,
        label,
        expected_sha256=expected_sha256,
    )
    evidence = _exact_keys(
        raw_evidence,
        label,
        {
            "schema_version",
            "created_utc",
            "binding",
            "optimetrics_setup",
            "variation",
            "start_utc",
            "end_utc",
            "frequency_hz",
            "allocated_cores",
            "mpi_ranks",
            "execution_mode",
            "serial_fallback_reason",
            "completion_events",
            "diagnostics",
        },
    )
    if evidence["schema_version"] != PROFILE_EVIDENCE_SCHEMA:
        raise ContractError("variation profile evidence schema 无效")
    created = _validate_common_evidence(evidence, config, label)
    variation = _nonempty(evidence["variation"], "profile variation")
    if variation != receipt_variation:
        raise ContractError("profile variation 与 completion 回执不匹配")
    if variation not in set(sweep["completed_variations"]):
        raise ContractError("profile variation 不属于已完成 sweep 集合")
    start, end = _parse_interval(
        evidence, "start_utc", "end_utc", "variation profile"
    )
    if end > created:
        raise ContractError("profile 创建时间早于求解结束时间")
    frequency = _finite(evidence["frequency_hz"], "profile frequency_hz")
    tolerance = float(config["validation"]["frequency_tolerance_hz"])
    if (
        abs(frequency - float(config["sbr"]["frequency_hz"])) > tolerance
        or abs(frequency - sweep["expected_frequency_hz"]) > tolerance
    ):
        raise ContractError("profile 频率与配置或 sweep 不匹配")

    by_variation = {
        entry["variation"]: entry for entry in allocation["allocations"]
    }
    allocation_entry = by_variation.get(variation)
    if allocation_entry is None:
        raise ContractError("profile variation 缺少 allocation")
    cores = _strict_int(
        evidence["allocated_cores"], "profile allocated_cores", 1
    )
    ranks = _strict_int(evidence["mpi_ranks"], "profile mpi_ranks", 1)
    if cores != allocation_entry["allocated_cores"]:
        raise ContractError("profile allocated cores 与 allocation 不一致")
    if ranks != allocation_entry["mpi_ranks"]:
        raise ContractError("profile MPI ranks 与 allocation 不一致")
    if ranks > cores:
        raise ContractError("profile MPI ranks 不得超过 allocated cores")
    if (
        evidence["start_utc"] != allocation_entry["start_utc"]
        or evidence["end_utc"] != allocation_entry["end_utc"]
    ):
        raise ContractError("profile 时间区间与 allocation 不一致")

    mode = _nonempty(evidence["execution_mode"], "profile execution_mode")
    reason = evidence["serial_fallback_reason"]
    if ranks > 1:
        if mode != "mpi" or reason is not None:
            raise ContractError("MPI profile 的执行模式或 fallback 字段无效")
    elif cores == 1:
        if mode != "serial" or reason is not None:
            raise ContractError("单核 profile 的执行模式无效")
    else:
        if mode != "serial_fallback":
            raise ContractError("多核分配下的单 rank 必须标记串行 fallback")
        reason_text = _nonempty(reason, "profile serial_fallback_reason")
        if reason_text.casefold() in {
            "unknown",
            "none",
            "n/a",
            "na",
            "unexplained",
        }:
            raise ContractError("profile 串行 fallback 原因不可为空泛占位")

    events = _string_list(
        evidence["completion_events"],
        "profile completion_events",
        nonempty=True,
    )
    if events != ["solve_completed", "profile_finalized"]:
        raise ContractError("profile 完成事件不完整或顺序无效")
    diagnostics = _validate_diagnostics(
        evidence["diagnostics"], "profile diagnostics"
    )
    return {
        "schema_version": PROFILE_EVIDENCE_SCHEMA,
        "path": str(path),
        "sha256": evidence_sha256,
        "variation": variation,
        "start_utc": evidence["start_utc"],
        "end_utc": evidence["end_utc"],
        "frequency_hz": frequency,
        "allocated_cores": cores,
        "mpi_ranks": ranks,
        "execution_mode": mode,
        "serial_fallback_reason": reason,
        "completion_events": events,
        "diagnostics": diagnostics,
        "claim_scope": "local_non_attested_diagnostic",
        "formal_completion_eligible": False,
        "tamper_resistance": "none",
    }


def _validate_export_receipt(
    path: Path,
    config: dict[str, Any],
    variation: str,
    nfd_path: Path,
    nfd_hash: str,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    label = "live profile/NFD export receipt"
    raw_receipt, receipt_sha256 = _read_json_snapshot(
        path,
        label,
        expected_sha256=expected_sha256,
    )
    receipt = _exact_keys(
        raw_receipt,
        label,
        {
            "schema_version",
            "created_utc",
            "artifact_scope",
            "status",
            "completion_scope",
            "solver_completion_attested",
            "requested_variation",
            "design_variation_key",
            "available_variations_snapshot",
            "field_type",
            "solution_name",
            "intrinsic_variation_key",
            "source_payload_sha256",
            "parent_live_execution",
            "identity_binding",
            "live_identity_readback",
            "profile",
            "nfd",
            "formal_completion_created",
        },
    )
    if (
        receipt["schema_version"]
        != "hfss_sbr_agent/live_profile_nfd_export/v1"
        or receipt["artifact_scope"] != "local_traceable"
        or receipt["status"] != "validated_result_artifact"
        or receipt["completion_scope"]
        != "validated_export_artifact_only"
        or receipt["solver_completion_attested"] is not False
        or receipt["formal_completion_created"] is not False
        or receipt["requested_variation"] != variation
        or receipt["field_type"] != "ScatteredFields"
        or receipt["solution_name"]
        != "%s : Sweep" % config["sbr"]["setup_name"]
    ):
        raise ContractError("live export receipt status or binding is invalid")
    expected_source = configured_scattered_source_contract(
        config,
        required=True,
    )
    if receipt["source_payload_sha256"] != expected_source["sha256"]:
        raise ContractError(
            "live export source payload does not match the configured contract"
        )
    try:
        from hfss_sbr_nfd_export import (
            _angle_from_available_key,
            _frequency_expression,
        )
    except ImportError as exc:  # pragma: no cover - packaging corruption.
        raise ContractError(
            "live export variation validator is unavailable"
        ) from exc
    variable = str(config["optimetrics"]["variable"])
    requested_angle = _angle_from_available_key(variation, variable)
    design_key = receipt["design_variation_key"]
    design_angle = (
        _angle_from_available_key(design_key, variable)
        if isinstance(design_key, str)
        else None
    )
    snapshot = receipt["available_variations_snapshot"]
    if (
        requested_angle is None
        or design_angle is None
        or not isinstance(snapshot, list)
        or not snapshot
        or any(not isinstance(item, str) or not item for item in snapshot)
    ):
        raise ContractError("live export variation metadata is invalid")
    tolerance = 1.0e-10 * max(1.0, abs(requested_angle))
    matching_keys: list[str] = []
    for item in snapshot:
        angle = _angle_from_available_key(item, variable)
        if (
            angle is not None
            and abs(angle - requested_angle) <= tolerance
            and item not in matching_keys
        ):
            matching_keys.append(item)
    if (
        abs(design_angle - requested_angle) > tolerance
        or design_key not in snapshot
        or matching_keys != [design_key]
    ):
        raise ContractError(
            "live export design variation does not uniquely match request"
        )
    expected_intrinsic = "Freq='%s'" % _frequency_expression(
        config["near_field"]["expected_frequency_hz"],
        config["validation"]["frequency_tolerance_hz"],
    )
    if receipt["intrinsic_variation_key"] != expected_intrinsic:
        raise ContractError(
            "live export intrinsic frequency key does not match config"
        )
    require_not_future_utc(receipt["created_utc"])
    profile = _exact_keys(
        receipt["profile"],
        "live export raw profile",
        {
            "path",
            "sha256",
            "auditor_schema_version",
            "claim_scope",
        },
    )
    profile_path = Path(str(profile["path"])).resolve()
    _require_under(
        profile_path,
        config["exports"]["receipt_dir"],
        "live export raw profile",
    )
    if (
        not profile_path.is_file()
        or sha256_file(profile_path) != str(profile["sha256"]).upper()
        or profile["claim_scope"] != "raw_profile_integrity_only"
    ):
        raise ContractError("live export raw profile evidence is invalid")
    exported_nfd = receipt["nfd"]
    if (
        not isinstance(exported_nfd, dict)
        or os.path.normcase(
            str(Path(str(exported_nfd.get("path", ""))).resolve())
        )
        != os.path.normcase(str(nfd_path.resolve()))
        or str(exported_nfd.get("sha256", "")).upper() != nfd_hash.upper()
        or exported_nfd.get("binding") != config_binding(config)
    ):
        raise ContractError("live export NFD reference mismatch")
    live_identity = receipt["live_identity_readback"]
    identity_binding = receipt["identity_binding"]
    if not isinstance(live_identity, dict) or not isinstance(
        identity_binding,
        dict,
    ):
        raise ContractError("live export identity readback mismatch")
    validate_profile_binding(
        live_identity.get("profile"),
        config,
        require_actual=True,
    )
    validate_profile_binding(
        identity_binding.get("profile"),
        config,
        require_actual=True,
    )
    if (
        live_identity.get("project_name")
        != config["model"]["project_name"]
        or live_identity.get("design_name")
        != config["model"]["design_name"]
        or live_identity.get("analysis_setup") != config["sbr"]["setup_name"]
        or live_identity.get("optimetrics_setup")
        != config["optimetrics"]["setup_name"]
        or live_identity.get("pid") != identity_binding.get("pid")
        or live_identity.get("endpoint_port")
        != identity_binding.get("endpoint_port")
    ):
        raise ContractError("live export identity readback mismatch")
    nfd_provenance = exported_nfd.get("provenance")
    if not isinstance(nfd_provenance, dict):
        nfd_provenance = {
            "schema_version": NFD_PROVENANCE_SCHEMA,
            "created_utc": receipt["created_utc"],
            "producer": "live_profile_nfd_export_receipt",
            "profile": live_identity["profile"],
            "content_sha256": nfd_hash,
            "solution": {
                "project_name": config["model"]["project_name"],
                "design_name": config["model"]["design_name"],
                "analysis_setup": config["sbr"]["setup_name"],
                "solution_name": receipt["solution_name"],
                "field_type": receipt["field_type"],
                "variation": variation,
            },
            "data": {
                "frequency_hz": config["near_field"][
                    "expected_frequency_hz"
                ],
                "rows": config["near_field"]["points"],
                "columns": config["near_field"]["expected_columns"],
                "coordinates": line_coordinates(
                    config["near_field"]["line_start"],
                    config["near_field"]["line_stop"],
                    config["near_field"]["points"],
                ),
            },
        }
    parent = receipt["parent_live_execution"]
    if not isinstance(parent, dict):
        raise ContractError("live export parent execution reference is invalid")
    try:
        from hfss_sbr_nfd_export import _validate_parent_live_execution

        parent_audit = _validate_parent_live_execution(
            parent["path"],
            config,
            identity_binding,
            variation,
        )
    except (KeyError, TypeError) as exc:
        raise ContractError(
            "live export parent execution reference is incomplete"
        ) from exc
    if (
        parent_audit["sha256"] != parent.get("sha256")
        or parent_audit["request_sha256"] != parent.get("request_sha256")
        or parse_utc(parent_audit["created_utc"])
        > parse_utc(receipt["created_utc"])
    ):
        raise ContractError("live export parent execution hash mismatch")
    return {
        "schema_version": receipt["schema_version"],
        "path": str(path),
        "sha256": receipt_sha256,
        "status": receipt["status"],
        "completion_scope": receipt["completion_scope"],
        "solver_completion_attested": False,
        "parent_live_execution": parent_audit,
        "profile": {
            "path": str(profile_path),
            "sha256": profile["sha256"],
            "claim_scope": profile["claim_scope"],
        },
        "nfd_provenance": nfd_provenance,
    }


def validate_completion_receipt(
    receipt_path: str | Path,
    config: dict[str, Any],
    expected_variation: str | None = None,
    expected_receipt_hash: str | None = None,
) -> dict[str, Any]:
    path = Path(receipt_path).resolve()
    _require_under(
        path,
        config["exports"]["receipt_dir"],
        "completion 回执",
    )
    if not path.is_file() or path.stat().st_size == 0:
        raise ContractError("completion 回执文件缺失或为空")
    raw_receipt, receipt_sha256 = _read_json_snapshot(
        path,
        "completion 回执",
        expected_sha256=expected_receipt_hash,
    )
    receipt = _exact_keys(
        raw_receipt,
        "completion 回执",
        {
            "schema_version",
            "created_utc",
            "kind",
            "artifact_scope",
            "binding",
            "status",
            "completion_scope",
            "solver_completion_attested",
            "variation",
            "evidence",
        },
    )
    if receipt.get("schema_version") != RECEIPT_SCHEMA:
        raise ContractError("completion 回执 schema 无效")
    if receipt["artifact_scope"] != "local_traceable":
        raise ContractError("completion 回执 artifact_scope 无效")
    require_not_future_utc(receipt.get("created_utc"))
    _bound(receipt, config)
    if (
        receipt.get("kind") != "variation_completion"
        or receipt.get("status") != "validated_result_artifact"
        or receipt.get("completion_scope")
        != "validated_export_artifact_only"
        or receipt.get("solver_completion_attested") is not False
    ):
        raise ContractError("completion 回执状态无效")
    variation = receipt.get("variation")
    if not isinstance(variation, str) or (
        expected_variation is not None and variation != expected_variation
    ):
        raise ContractError("completion 回执 variation 绑定不匹配")

    evidence = _exact_keys(
        receipt.get("evidence"),
        "completion 回执 evidence",
        {
            "batch_allocation",
            "batch_sweep",
            "profile",
            "nfd",
            "live_export",
        },
    )
    allocation_path, allocation_sha256 = _evidence_reference(
        evidence["batch_allocation"],
        "batch_allocation",
        root=config["exports"]["receipt_dir"],
    )
    sweep_path, sweep_sha256 = _evidence_reference(
        evidence["batch_sweep"],
        "batch_sweep",
        root=config["exports"]["receipt_dir"],
    )
    profile_path, profile_sha256 = _evidence_reference(
        evidence["profile"],
        "profile",
        root=config["exports"]["receipt_dir"],
    )
    nfd_path, nfd_hash, nfd_reference = _nfd_evidence_reference(
        evidence["nfd"], "nfd", config, variation
    )
    export_path, export_sha256 = _evidence_reference(
        evidence["live_export"],
        "live_export",
        root=config["exports"]["receipt_dir"],
    )
    referenced_paths = {
        allocation_path,
        sweep_path,
        profile_path,
        nfd_path,
        export_path,
    }
    if len(referenced_paths) != 5:
        raise ContractError("completion 回执的证据路径必须彼此独立")

    allocation = _validate_allocation_evidence(
        allocation_path,
        config,
        expected_sha256=allocation_sha256,
    )
    sweep = _validate_sweep_evidence(
        sweep_path,
        config,
        allocation,
        expected_sha256=sweep_sha256,
    )
    profile = _validate_profile_evidence(
        profile_path,
        config,
        variation,
        allocation,
        sweep,
        expected_sha256=profile_sha256,
    )
    live_export = _validate_export_receipt(
        export_path,
        config,
        variation,
        nfd_path,
        nfd_hash,
        expected_sha256=export_sha256,
    )
    nfd_audit = parse_nfd_from_config(
        nfd_path,
        config,
        live_export["nfd_provenance"],
    )
    if (
        nfd_audit["sha256"] != nfd_hash
        or sha256_file(nfd_path) != nfd_hash
    ):
        raise ContractError("NFD SHA256 不匹配")
    parent_action = live_export["parent_live_execution"]["action"]
    configured_variations = expected_variations(config)
    sweep_variations = sweep["expected_variations"]
    if parent_action == "run":
        if (
            sweep["submission_mode"] != "optimetrics_batch"
            or sweep_variations != configured_variations
        ):
            raise ContractError(
                "run completion requires one full Optimetrics batch"
            )
    elif parent_action == "pilot":
        if (
            sweep["submission_mode"] != "single_variation"
            or sweep_variations != [variation]
            or variation != configured_variations[0]
        ):
            raise ContractError(
                "pilot completion requires only the first configured variation"
            )
    elif parent_action == "resume":
        if (
            sweep["submission_mode"] != "single_variation"
            or sweep_variations != [variation]
        ):
            raise ContractError(
                "resume completion requires one explicitly requested variation"
            )
    else:  # pragma: no cover - parent validator already rejects this.
        raise ContractError("live parent action is unsupported")
    return {
        "variation": variation,
        "status": "validated_result_artifact",
        "completion_scope": "validated_export_artifact_only",
        "solver_completion_attested": False,
        "receipt_path": str(path),
        "receipt_sha256": receipt_sha256,
        "profile": profile,
        "batch_allocation": allocation,
        "batch_sweep": sweep,
        "nfd_reference": nfd_reference,
        "nfd": nfd_audit,
        "live_export": live_export,
    }


def create_result_artifact_receipt(
    output_path: str | Path,
    config: dict[str, Any],
    variation: str,
    evidence_paths: dict[str, str | Path],
) -> dict[str, Any]:
    """Validate five evidence inputs and atomically create one result receipt."""
    if variation not in expected_variations(config):
        raise ContractError("result artifact variation is outside the config")
    required = {
        "batch_allocation",
        "batch_sweep",
        "profile",
        "nfd",
        "live_export",
    }
    if set(evidence_paths) != required:
        raise ContractError(
            "result artifact requires allocation, sweep, profile, NFD, and "
            "live export evidence"
        )
    receipt_root = Path(config["exports"]["receipt_dir"]).resolve()
    nfd_root = Path(config["exports"]["nfd_dir"]).resolve()
    output = Path(output_path).resolve()
    try:
        output.relative_to(receipt_root)
    except ValueError as exc:
        raise ContractError(
            "result artifact receipt must be inside exports.receipt_dir"
        ) from exc
    if output.exists():
        raise ContractError("result artifact receipt already exists")

    resolved: dict[str, Path] = {}
    for key, raw_path in evidence_paths.items():
        path = Path(raw_path).resolve()
        boundary = nfd_root if key == "nfd" else receipt_root
        _require_under(path, boundary, "result artifact %s" % key)
        if not path.is_file() or path.stat().st_size == 0:
            raise ContractError("result artifact evidence is missing: %s" % key)
        resolved[key] = path

    receipt = make_receipt(
        "variation_completion",
        config,
        status="validated_result_artifact",
        completion_scope="validated_export_artifact_only",
        solver_completion_attested=False,
        variation=variation,
        evidence={
            "batch_allocation": {
                "path": str(resolved["batch_allocation"]),
                "sha256": sha256_file(resolved["batch_allocation"]),
            },
            "batch_sweep": {
                "path": str(resolved["batch_sweep"]),
                "sha256": sha256_file(resolved["batch_sweep"]),
            },
            "profile": {
                "path": str(resolved["profile"]),
                "sha256": sha256_file(resolved["profile"]),
            },
            "nfd": {
                "path": str(resolved["nfd"]),
                "sha256": sha256_file(resolved["nfd"]),
                "binding": config_binding(config),
                "variation": variation,
                "field_type": "ScatteredFields",
                "solution_name": "%s : Sweep" % config["sbr"]["setup_name"],
                "analysis_setup": config["sbr"]["setup_name"],
                "frequency_hz": config["near_field"][
                    "expected_frequency_hz"
                ],
            },
            "live_export": {
                "path": str(resolved["live_export"]),
                "sha256": sha256_file(resolved["live_export"]),
            },
        },
    )
    receipt_root.mkdir(parents=True, exist_ok=True)
    descriptor, candidate_name = tempfile.mkstemp(
        prefix=".hfss-sbr-completion-",
        suffix=".json",
        dir=str(receipt_root),
    )
    os.close(descriptor)
    candidate = Path(candidate_name)
    try:
        atomic_json(candidate, receipt)
        candidate_audit = validate_completion_receipt(
            candidate,
            config,
            expected_variation=variation,
        )
        candidate_bytes = candidate.read_bytes()
        candidate_hash = sha256_bytes(candidate_bytes)
        if candidate_hash != candidate_audit["receipt_sha256"]:
            raise ContractError(
                "validated completion candidate changed before commit"
            )
        atomic_create_bytes(output, candidate_bytes)
        return validate_completion_receipt(
            output,
            config,
            expected_variation=variation,
            expected_receipt_hash=candidate_hash,
        )
    finally:
        if candidate.exists():
            candidate.unlink()


def reconcile_checkpoint(
    checkpoint_path: str | Path,
    config: dict[str, Any],
) -> dict[str, Any]:
    path = Path(checkpoint_path).resolve()
    _require_under(path, config["exports"]["receipt_dir"], "checkpoint")
    checkpoint, checkpoint_sha256 = _read_json_snapshot(path, "checkpoint")
    required_checkpoint_keys = {
        "schema_version",
        "created_utc",
        "binding",
        "receipt_paths",
    }
    allowed_checkpoint_keys = required_checkpoint_keys | {
        "completed_variations",
    }
    missing_checkpoint_keys = sorted(
        required_checkpoint_keys - set(checkpoint)
    )
    unknown_checkpoint_keys = sorted(
        set(checkpoint) - allowed_checkpoint_keys
    )
    if missing_checkpoint_keys:
        raise ContractError(
            "checkpoint 缺少字段: %s" % ", ".join(missing_checkpoint_keys)
        )
    if unknown_checkpoint_keys:
        raise ContractError(
            "checkpoint 含未知或自报状态字段: %s"
            % ", ".join(unknown_checkpoint_keys)
        )
    if "completed_variations" in checkpoint:
        _string_list(
            checkpoint["completed_variations"],
            "checkpoint.completed_variations",
        )
    if checkpoint.get("schema_version") != CHECKPOINT_SCHEMA:
        raise ContractError("checkpoint schema 无效")
    require_not_future_utc(checkpoint.get("created_utc"))
    if checkpoint.get("binding") != config_binding(config):
        raise ContractError("checkpoint run/project 绑定不匹配")
    refs = checkpoint.get("receipt_paths")
    if not isinstance(refs, list):
        raise ContractError("checkpoint.receipt_paths 必须是数组")

    expected = expected_variations(config)
    expected_set = set(expected)
    completed: dict[str, dict[str, Any]] = {}
    nfd_paths: dict[str, str] = {}
    nfd_hashes: dict[str, list[dict[str, str]]] = {}
    for index, ref in enumerate(refs):
        if isinstance(ref, dict):
            strict_ref = _exact_keys(
                ref,
                "checkpoint.receipt_paths[%d]" % index,
                {"path", "sha256"},
            )
            receipt_path = strict_ref["path"]
            receipt_hash = strict_ref["sha256"]
        else:
            raise ContractError("checkpoint 回执引用必须是 {path,sha256}")
        if not isinstance(receipt_path, str) or not isinstance(receipt_hash, str):
            raise ContractError("checkpoint 回执引用缺少 path/sha256")
        audit = validate_completion_receipt(
            receipt_path, config, expected_receipt_hash=receipt_hash
        )
        variation = audit["variation"]
        if variation not in expected_set:
            raise ContractError("回执 variation 不属于当前 Optimetrics 扫描")
        if variation in completed:
            raise ContractError("checkpoint 含重复 variation 回执")
        nfd_path_key = os.path.normcase(
            str(Path(audit["nfd"]["path"]).resolve())
        )
        nfd_hash = audit["nfd"]["sha256"].upper()
        if nfd_path_key in nfd_paths:
            raise ContractError(
                "checkpoint 的多个 variation 复用了同一 NFD 路径"
            )
        nfd_paths[nfd_path_key] = variation
        nfd_hashes.setdefault(nfd_hash, []).append(
            {
                "variation": variation,
                "path": str(Path(audit["nfd"]["path"]).resolve()),
            }
        )
        completed[variation] = audit

    missing = [variation for variation in expected if variation not in completed]
    duplicate_nfd_content_groups = [
        {
            "sha256": digest,
            "variations": [entry["variation"] for entry in entries],
            "paths": [entry["path"] for entry in entries],
            "classification": "identical_content_distinct_paths",
            "completion_impact": "diagnostic_only",
        }
        for digest, entries in nfd_hashes.items()
        if len(entries) > 1
    ]
    return make_receipt(
        "checkpoint_status",
        config,
        checkpoint_path=str(path),
        checkpoint_sha256=checkpoint_sha256,
        expected_variations=expected,
        result_present_variations=[v for v in expected if v in completed],
        missing_variations=missing,
        validated_result_artifacts=[
            completed[v] for v in expected if v in completed
        ],
        duplicate_nfd_content_groups=duplicate_nfd_content_groups,
        all_results_present=not missing,
        trusted_completed_list=False,
        solver_completion_attested=False,
        variation_normal_message_required=False,
    )
