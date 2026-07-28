"""Fail-closed live request generation and DesktopPlugin execution core.

The public CLI calls this module only after an explicit ``--execute`` flag.
Production attachment is additionally restricted to the fixed HFSS 2026.1
bundled-CPython boundary; offline tests inject a FakeDesktop factory.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping

from _common import (
    ContractError,
    canonical_json_hash,
    gate_solve,
    parse_utc,
    read_config,
    require_fresh_utc,
    sha256_bytes,
    sha256_file,
    utc_now,
)
from hfss_sbr_attach import IDENTITY_SCHEMA, attachment_contract
from hfss_sbr_batch import expected_variations, reconcile_checkpoint
from hfss_sbr_build_ironpython import (
    MODEL_FINGERPRINT_VARIABLE,
    model_contract_fingerprint,
    render_payload,
)
from hfss_sbr_profiles import (
    assert_profile_command,
    profile_binding,
    validate_profile_binding,
)
from hfss_sbr_validate import validate_script_static


LIVE_REQUEST_SCHEMA = "hfss_sbr_agent/live_request/v1"
LIVE_EXECUTION_SCHEMA = "hfss_sbr_agent/live_execution/v1"
COMPILE_PROBE_SCHEMA = "hfss_sbr_agent/ironpython_compile_probe/v2"
_ACTIONS = {"build", "pilot", "run", "resume"}


class LiveExecutionError(RuntimeError):
    """Live execution failed; ``receipt`` preserves the bounded evidence."""

    def __init__(self, message: str, receipt: dict[str, Any]):
        super().__init__(message)
        self.receipt = receipt


def _read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError("%s 无法读取" % label) from exc
    if not isinstance(value, dict):
        raise ContractError("%s 必须是 JSON 对象" % label)
    return value


def _exact_keys(value: Mapping[str, Any], required: set[str], label: str) -> None:
    if set(value) != required:
        raise ContractError("%s 字段集合不匹配" % label)


def _absolute_file(value: Any, label: str) -> Path:
    if not isinstance(value, str) or not value:
        raise ContractError("%s 必须是非空绝对路径" % label)
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise ContractError("%s 不存在或不是绝对文件路径" % label)
    return path.resolve()


def _require_under(path: Path, root: str | Path, label: str) -> None:
    boundary = Path(root).resolve()
    try:
        path.relative_to(boundary)
    except ValueError as exc:
        raise ContractError(
            "%s 必须位于受控目录 %s 内" % (label, boundary.name)
        ) from exc


def _identity_from_file(path: Path) -> dict[str, Any]:
    attachment_contract(path)
    identity = _read_json(path, "identity evidence")
    if identity.get("schema_version") != IDENTITY_SCHEMA:
        raise ContractError("identity evidence schema 不匹配")
    return identity


def _validate_deterministic_payload(
    path: Path,
    config: dict[str, Any],
) -> dict[str, Any]:
    """Reject any payload not reproduced byte-for-byte from current inputs."""
    expected_source, adapter_audit = render_payload(config)
    expected_bytes = expected_source.encode("utf-8")
    try:
        actual_bytes = path.read_bytes()
    except OSError as exc:
        raise ContractError("payload cannot be read") from exc
    if actual_bytes != expected_bytes:
        raise ContractError(
            "payload bytes do not match the deterministic builder output"
        )
    static = validate_script_static(path, mode="model_payload")
    return {
        "payload_sha256": sha256_bytes(actual_bytes),
        "source_adapter_sha256": adapter_audit["embedded_sha256"],
        "deterministic_builder_match": True,
        "static_ast_pass": static["ast_pass"],
    }


def _checkpoint_reconciliation_sha256(status: Mapping[str, Any]) -> str:
    """Hash the deterministic checkpoint reconciliation, excluding audit time."""
    if not isinstance(status, Mapping):
        raise ContractError("checkpoint reconciliation must be a mapping")
    required = {
        "schema_version",
        "kind",
        "created_utc",
        "artifact_scope",
        "binding",
        "checkpoint_path",
        "checkpoint_sha256",
        "expected_variations",
        "result_present_variations",
        "missing_variations",
        "validated_result_artifacts",
        "duplicate_nfd_content_groups",
        "all_results_present",
        "trusted_completed_list",
        "solver_completion_attested",
        "variation_normal_message_required",
    }
    _exact_keys(status, required, "checkpoint reconciliation")
    deterministic = {
        key: value
        for key, value in status.items()
        if key != "created_utc"
    }
    return canonical_json_hash(deterministic)


def _checkpoint_binding(
    checkpoint_path: str | Path,
    config: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    path = _absolute_file(
        str(Path(checkpoint_path).resolve()),
        "resume checkpoint",
    )
    _require_under(path, config["exports"]["receipt_dir"], "resume checkpoint")
    status = reconcile_checkpoint(path, config)
    return status, {
        "path": str(path),
        "sha256": status["checkpoint_sha256"],
        "reconciliation_sha256": _checkpoint_reconciliation_sha256(status),
    }


def _validate_compile_probe_result(
    probe: Mapping[str, Any],
    *,
    payload_sha256: str,
    source_adapter_sha256: str,
    identity_evidence_sha256: str,
    identity: Mapping[str, Any],
    max_age_seconds: int,
) -> dict[str, Any]:
    """Validate stdout from the fixed bundled-IronPython probe runner."""
    if not isinstance(probe, Mapping):
        raise ContractError("IronPython compile probe result must be a mapping")
    _exact_keys(
        probe,
        {
            "schema_version",
            "created_utc",
            "interpreter",
            "version",
            "source_role",
            "source_sha256",
            "expected_sha256",
            "source_adapter_sha256",
            "identity_evidence_sha256",
            "desktop_pid",
            "desktop_version",
            "compiled",
            "pass",
            "error_type",
            "error",
        },
        "IronPython compile probe",
    )
    if probe["schema_version"] != COMPILE_PROBE_SCHEMA:
        raise ContractError("IronPython compile probe schema mismatch")
    require_fresh_utc(probe["created_utc"], max_age_seconds)
    if (
        probe["interpreter"] != "IronPython"
        or not isinstance(probe["version"], str)
        or not probe["version"].startswith("2.7")
    ):
        raise ContractError("compile probe must use bundled IronPython 2.7")
    expected_payload = payload_sha256.upper()
    if (
        probe["source_role"] != "payload_with_embedded_source_adapter"
        or probe["source_sha256"] != expected_payload
        or probe["expected_sha256"] != expected_payload
    ):
        raise ContractError("compile probe execution-unit binding mismatch")
    if probe["source_adapter_sha256"] != source_adapter_sha256.upper():
        raise ContractError("compile probe source adapter SHA256 mismatch")
    if probe["identity_evidence_sha256"] != identity_evidence_sha256.upper():
        raise ContractError("compile probe identity evidence SHA256 mismatch")
    if probe["desktop_pid"] != identity["pid"]:
        raise ContractError("compile probe live Desktop PID mismatch")
    if (
        not isinstance(probe["desktop_version"], str)
        or not probe["desktop_version"].startswith(str(identity["version"]))
    ):
        raise ContractError("compile probe live Desktop version mismatch")
    if (
        probe["compiled"] is not True
        or probe["pass"] is not True
        or probe["error_type"] != ""
        or probe["error"] != ""
    ):
        raise ContractError("compile probe did not pass cleanly")
    normalized = dict(probe)
    normalized["receipt_sha256"] = canonical_json_hash(dict(probe))
    normalized["producer"] = (
        "fixed_desktopplugin_bundled_ironpython_runner"
    )
    normalized["identity_bound_after_live_readback"] = True
    normalized["profile"] = dict(identity["profile"])
    return normalized


def create_live_request(
    action: str,
    config_path: str | Path,
    payload_path: str | Path,
    identity_evidence_path: str | Path,
    *,
    missing_variations: list[str] | None = None,
    controller_timeout_observed: bool = False,
    checkpoint_path: str | Path | None = None,
) -> dict[str, Any]:
    """Create a fresh, hash-bound request without connecting to AEDT."""
    if action not in _ACTIONS:
        raise ContractError("live action 无效")
    config_file = _absolute_file(str(Path(config_path).resolve()), "config_path")
    config = read_config(config_file)
    assert_profile_command(config, action, execute=True)
    payload_file = _absolute_file(str(Path(payload_path).resolve()), "payload_path")
    identity_file = _absolute_file(
        str(Path(identity_evidence_path).resolve()), "identity_evidence_path"
    )
    _require_under(
        payload_file,
        config["exports"]["payload_dir"],
        "payload_path",
    )
    _require_under(
        identity_file,
        config["exports"]["receipt_dir"],
        "identity_evidence_path",
    )
    deterministic_payload = _validate_deterministic_payload(
        payload_file,
        config,
    )
    identity = _identity_from_file(identity_file)
    identity_evidence_sha256 = sha256_file(identity_file)
    payload_sha256 = deterministic_payload["payload_sha256"]
    configured = expected_variations(config)
    missing = list(missing_variations or [])
    checkpoint: dict[str, Any] | None = None
    if action == "resume":
        if checkpoint_path is None:
            raise ContractError("resume 必须绑定 checkpoint")
        reconciliation, checkpoint = _checkpoint_binding(
            checkpoint_path,
            config,
        )
        reconciled_missing = list(reconciliation["missing_variations"])
        if not missing or len(set(missing)) != len(missing):
            raise ContractError("resume 必须给出非空且不重复的 missing variations")
        if any(item not in configured for item in missing):
            raise ContractError("resume 含配置外 variation")
        if missing != reconciled_missing:
            raise ContractError(
                "resume missing variations 必须与 checkpoint 对账结果精确一致"
            )
    elif missing:
        raise ContractError("仅 resume 可以携带 missing variations")
    elif checkpoint_path is not None:
        raise ContractError("仅 resume 可以绑定 checkpoint")
    if type(controller_timeout_observed) is not bool:
        raise ContractError("controller_timeout_observed 必须是布尔值")
    if controller_timeout_observed and action != "resume":
        raise ContractError("controller timeout 仅允许在 resume 中声明")
    request = {
        "schema_version": LIVE_REQUEST_SCHEMA,
        "created_utc": utc_now(),
        "max_age_seconds": min(
            60, int(config["validation"]["receipt_max_age_seconds"])
        ),
        "action": action,
        "identity": {
            "evidence_path": str(identity_file),
            "evidence_sha256": identity_evidence_sha256,
            "host": identity["host"],
            "transport": identity["transport"],
            "version": identity["version"],
            "pid": identity["pid"],
            "port": identity["port"],
            "desktop_configuration": identity["desktop_configuration"],
            "profile": identity["profile"],
        },
        "artifacts": {
            "config_path": str(config_file),
            "config_sha256": sha256_file(config_file),
            "payload_path": str(payload_file),
            "payload_sha256": payload_sha256,
        },
        "binding": {
            "project_name": config["model"]["project_name"],
            "project_path": str(Path(config["project_path"]).resolve()),
            "project_path_sha256": sha256_bytes(
                os.path.normcase(
                    str(Path(config["project_path"]).resolve())
                ).encode("utf-8")
            ),
            "design_name": config["model"]["design_name"],
            "analysis_setup": config["sbr"]["setup_name"],
            "optimetrics_setup": config["optimetrics"]["setup_name"],
            "variation_variable": config["optimetrics"]["variable"],
            "expected_variations": configured,
            "model_fingerprint_variable": MODEL_FINGERPRINT_VARIABLE,
            "model_contract_fingerprint": model_contract_fingerprint(config),
            "profile": profile_binding(config),
        },
        "resume": {
            "missing_variations": missing,
            "controller_timeout_observed": bool(controller_timeout_observed),
            "requires_live_idle_audit": action == "resume",
            "checkpoint": checkpoint,
        },
    }
    validate_live_request(request)
    return request


def validate_live_request(request: Mapping[str, Any]) -> dict[str, Any]:
    """Validate freshness, exact schemas, hashes, and all static bindings."""
    _exact_keys(
        request,
        {
            "schema_version",
            "created_utc",
            "max_age_seconds",
            "action",
            "identity",
            "artifacts",
            "binding",
            "resume",
        },
        "live request",
    )
    if request["schema_version"] != LIVE_REQUEST_SCHEMA:
        raise ContractError("live request schema 无效")
    if request["action"] not in _ACTIONS:
        raise ContractError("live action 无效")
    max_age = request["max_age_seconds"]
    if type(max_age) is not int or not 1 <= max_age <= 60:
        raise ContractError("live request max_age_seconds 无效")
    require_fresh_utc(request["created_utc"], max_age)
    identity = request["identity"]
    _exact_keys(
        identity,
        {
            "evidence_path",
            "evidence_sha256",
            "host",
            "transport",
            "version",
            "pid",
            "port",
            "desktop_configuration",
            "profile",
        },
        "live request identity",
    )
    identity_path = _absolute_file(identity["evidence_path"], "identity evidence")
    if sha256_file(identity_path) != identity["evidence_sha256"]:
        raise ContractError("identity evidence SHA256 漂移")
    evidence = _identity_from_file(identity_path)
    for key in ("host", "transport", "version", "pid", "port", "desktop_configuration"):
        if identity[key] != evidence[key]:
            raise ContractError("identity evidence %s 绑定漂移" % key)
    artifacts = request["artifacts"]
    _exact_keys(
        artifacts,
        {
            "config_path",
            "config_sha256",
            "payload_path",
            "payload_sha256",
        },
        "live request artifacts",
    )
    config_path = _absolute_file(artifacts["config_path"], "config_path")
    payload_path = _absolute_file(artifacts["payload_path"], "payload_path")
    if sha256_file(config_path) != artifacts["config_sha256"]:
        raise ContractError("config SHA256 漂移")
    if sha256_file(payload_path) != artifacts["payload_sha256"]:
        raise ContractError("payload SHA256 漂移")
    config = read_config(config_path)
    assert_profile_command(config, request["action"], execute=True)
    validate_profile_binding(
        identity["profile"],
        config,
        require_actual=True,
    )
    _require_under(
        payload_path,
        config["exports"]["payload_dir"],
        "payload_path",
    )
    _require_under(
        identity_path,
        config["exports"]["receipt_dir"],
        "identity evidence",
    )
    deterministic_payload = _validate_deterministic_payload(
        payload_path,
        config,
    )
    if deterministic_payload["payload_sha256"] != artifacts["payload_sha256"]:
        raise ContractError("deterministic payload SHA256 漂移")
    binding = request["binding"]
    _exact_keys(
        binding,
        {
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
        },
        "live request binding",
    )
    expected = {
        "project_name": config["model"]["project_name"],
        "project_path": str(Path(config["project_path"]).resolve()),
        "project_path_sha256": sha256_bytes(
            os.path.normcase(
                str(Path(config["project_path"]).resolve())
            ).encode("utf-8")
        ),
        "design_name": config["model"]["design_name"],
        "analysis_setup": config["sbr"]["setup_name"],
        "optimetrics_setup": config["optimetrics"]["setup_name"],
        "variation_variable": config["optimetrics"]["variable"],
        "expected_variations": expected_variations(config),
        "model_fingerprint_variable": MODEL_FINGERPRINT_VARIABLE,
        "model_contract_fingerprint": model_contract_fingerprint(config),
        "profile": profile_binding(config),
    }
    if dict(binding) != expected:
        raise ContractError("project/design/setup/variation 绑定漂移")
    resume = request["resume"]
    _exact_keys(
        resume,
        {
            "missing_variations",
            "controller_timeout_observed",
            "requires_live_idle_audit",
            "checkpoint",
        },
        "live request resume",
    )
    missing = resume["missing_variations"]
    if not isinstance(missing, list) or any(not isinstance(v, str) for v in missing):
        raise ContractError("missing variations 类型无效")
    if request["action"] == "resume":
        if not missing or len(set(missing)) != len(missing):
            raise ContractError("resume missing variations 无效")
        if any(item not in expected["expected_variations"] for item in missing):
            raise ContractError("resume 含配置外 variation")
        checkpoint = resume["checkpoint"]
        if not isinstance(checkpoint, Mapping):
            raise ContractError("resume checkpoint 绑定缺失")
        _exact_keys(
            checkpoint,
            {"path", "sha256", "reconciliation_sha256"},
            "resume checkpoint binding",
        )
        checkpoint_path = _absolute_file(
            checkpoint["path"],
            "resume checkpoint",
        )
        _require_under(
            checkpoint_path,
            config["exports"]["receipt_dir"],
            "resume checkpoint",
        )
        reconciliation = reconcile_checkpoint(checkpoint_path, config)
        actual_checkpoint = {
            "path": str(checkpoint_path),
            "sha256": reconciliation["checkpoint_sha256"],
            "reconciliation_sha256": (
                _checkpoint_reconciliation_sha256(reconciliation)
            ),
        }
        if dict(checkpoint) != actual_checkpoint:
            raise ContractError("resume checkpoint 或对账结果发生漂移")
        if missing != list(reconciliation["missing_variations"]):
            raise ContractError(
                "resume missing variations 与 checkpoint 对账结果不一致"
            )
    elif missing:
        raise ContractError("非 resume 请求不得携带 missing variations")
    elif resume["checkpoint"] is not None:
        raise ContractError("非 resume 请求不得绑定 checkpoint")
    if type(resume["controller_timeout_observed"]) is not bool:
        raise ContractError("controller_timeout_observed 必须是布尔值")
    if type(resume["requires_live_idle_audit"]) is not bool:
        raise ContractError("requires_live_idle_audit 必须是布尔值")
    if resume["requires_live_idle_audit"] is not (
        request["action"] == "resume"
    ):
        raise ContractError("live idle audit 标志与 action 不匹配")
    return {"config": config, "payload_path": payload_path}


def _desktop_identity(
    desktop: Any,
    endpoint_port: int,
    config: Mapping[str, Any],
) -> dict[str, Any]:
    actual_product_version = str(desktop.GetVersion())
    return {
        "host": "localhost",
        "transport": "DesktopPlugin",
        "version": actual_product_version,
        "pid": int(desktop.GetProcessID()),
        "endpoint_port": int(endpoint_port),
        "endpoint_verified_by_connect": True,
        "desktop_configuration": str(desktop.GetDesktopConfiguration()),
        "profile": profile_binding(
            config,
            actual_product_version=actual_product_version,
        ),
    }


def _assert_identity(
    actual: Mapping[str, Any],
    expected: Mapping[str, Any],
    config: Mapping[str, Any],
) -> None:
    validate_profile_binding(actual.get("profile"), config, require_actual=True)
    validate_profile_binding(
        expected.get("profile"),
        config,
        require_actual=True,
    )
    if (
        actual["host"] != expected["host"]
        or actual["transport"] != expected["transport"]
        or actual["endpoint_verified_by_connect"] is not True
    ):
        raise ContractError("DesktopPlugin endpoint identity 漂移")
    if not actual["version"].startswith(str(expected["version"])):
        raise ContractError("Desktop version 漂移")
    comparisons = {
        "pid": expected["pid"],
        "endpoint_port": expected["port"],
        "desktop_configuration": expected["desktop_configuration"],
    }
    for key, expected_value in comparisons.items():
        if actual[key] != expected_value:
            raise ContractError("Desktop %s 漂移" % key)


def _bound_objects(desktop: Any, binding: Mapping[str, Any]) -> tuple[Any, Any]:
    project = desktop.GetActiveProject()
    if project is None or str(project.GetName()) != binding["project_name"]:
        raise ContractError("active project 绑定漂移")
    project_path = Path(str(project.GetPath()))
    if not project_path.is_absolute():
        raise ContractError("active project 路径不是绝对路径")
    if project_path.suffix.lower() != ".aedt":
        project_path = project_path / (str(project.GetName()) + ".aedt")
    resolved_project = project_path.resolve()
    expected_project = Path(binding["project_path"]).resolve()
    if os.path.normcase(str(resolved_project)) != os.path.normcase(
        str(expected_project)
    ):
        raise ContractError("active project 路径绑定漂移")
    actual_path_sha256 = sha256_bytes(
        os.path.normcase(str(resolved_project)).encode("utf-8")
    )
    if actual_path_sha256 != binding["project_path_sha256"]:
        raise ContractError("active project 路径 SHA256 绑定漂移")
    design = project.GetActiveDesign()
    if design is None or str(design.GetName()) != binding["design_name"]:
        raise ContractError("active design 绑定漂移")
    try:
        raw_fingerprint = str(
            design.GetVariableValue(binding["model_fingerprint_variable"])
        )
    except Exception as exc:
        raise ContractError(
            "live model fingerprint readback failed: %s" % exc
        ) from exc
    normalized_fingerprint = raw_fingerprint.strip().strip('"').strip("'")
    if normalized_fingerprint.upper() != str(
        binding["model_contract_fingerprint"]
    ).upper():
        raise ContractError("live model fingerprint does not match config")
    setups = [str(v) for v in design.GetModule("AnalysisSetup").GetSetups()]
    if binding["analysis_setup"] not in setups:
        raise ContractError("analysis setup 绑定漂移")
    optimetrics = design.GetModule("Optimetrics")
    opt_names = [str(v) for v in optimetrics.GetSetupNames()]
    if binding["optimetrics_setup"] not in opt_names:
        raise ContractError("Optimetrics setup 绑定漂移")
    return design, optimetrics


def _set_variation(design: Any, variable: str, variation: str) -> str:
    prefix = variable + "="
    if not variation.startswith(prefix):
        raise ContractError("variation 标签与变量不匹配")
    value = variation[len(prefix):]
    design.ChangeProperty(
        [
            "NAME:AllTabs",
            [
                "NAME:LocalVariableTab",
                ["NAME:PropServers", "LocalVariables"],
                ["NAME:ChangedProps", ["NAME:" + variable, "Value:=", value]],
            ],
        ]
    )
    if str(design.GetVariableValue(variable)).replace(" ", "") != value:
        raise ContractError("variation 写入读回不一致")
    nominal = str(design.GetNominalVariation())
    if variation.replace(" ", "") not in nominal.replace(" ", ""):
        raise ContractError("nominal variation 未绑定请求 variation")
    return nominal


def execute_live_request(
    request: Mapping[str, Any],
    *,
    allow_solve: bool = False,
    allow_production: bool = False,
    desktop_factory: Any | None = None,
    compile_probe_runner: Any | None = None,
) -> dict[str, Any]:
    """Execute one validated request; production attachment is opt-in."""
    validated = validate_live_request(request)
    config = validated["config"]
    action = request["action"]
    if action in {"pilot", "run", "resume"}:
        gate_solve(config, allow_solve)
    if desktop_factory is None:
        if allow_production is not True:
            raise PermissionError("生产 DesktopPlugin 执行默认关闭，需显式授权")
        from hfss_sbr_desktopplugin import (
            production_factory,
            run_bundled_ironpython_compile_probe,
        )

        desktop_factory = production_factory()
        compile_probe_runner = run_bundled_ironpython_compile_probe
    elif action == "build" and compile_probe_runner is None:
        raise PermissionError(
            "injected build runtime requires an explicit compile-probe runner"
        )
    if action != "build" and compile_probe_runner is not None:
        raise ContractError("compile-probe runner is valid only for build")
    receipt = {
        "schema_version": LIVE_EXECUTION_SCHEMA,
        "started_utc": utc_now(),
        "created_utc": None,
        "request_sha256": canonical_json_hash(dict(request)),
        "config_sha256": request["artifacts"]["config_sha256"],
        "payload_sha256": request["artifacts"]["payload_sha256"],
        "compile_probe": None,
        "identity_evidence_sha256": request["identity"]["evidence_sha256"],
        "action": action,
        "status": "started",
        "completion_claimed": False,
        "formal_completion_created": False,
        "post_action_evidence_required": [],
        "binding": dict(request["binding"]),
        "identity_readback": None,
        "pre_resume_idle_audit": None,
        "solver_calls": [],
        "release": {"attempted": False, "count": 0, "succeeded": False},
    }
    connection = None
    error = None
    solver_call_in_progress = False
    try:
        connection = desktop_factory.connect(
            request["identity"]["host"], request["identity"]["port"]
        )
        desktop = connection.desktop
        identity = _desktop_identity(
            desktop,
            request["identity"]["port"],
            config,
        )
        receipt["identity_readback"] = identity
        _assert_identity(identity, request["identity"], config)
        if action == "build":
            raw_probe = compile_probe_runner(
                payload_path=validated["payload_path"],
                payload_sha256=request["artifacts"]["payload_sha256"],
                source_adapter_sha256=config["model"]["source_adapter"][
                    "sha256"
                ],
                identity_evidence_sha256=request["identity"][
                    "evidence_sha256"
                ],
                live_identity=identity,
            )
            receipt["compile_probe"] = _validate_compile_probe_result(
                raw_probe,
                payload_sha256=request["artifacts"]["payload_sha256"],
                source_adapter_sha256=config["model"]["source_adapter"][
                    "sha256"
                ],
                identity_evidence_sha256=request["identity"][
                    "evidence_sha256"
                ],
                identity=identity,
                max_age_seconds=request["max_age_seconds"],
            )
            final_payload = _validate_deterministic_payload(
                validated["payload_path"],
                config,
            )
            if (
                final_payload["payload_sha256"]
                != request["artifacts"]["payload_sha256"]
            ):
                raise ContractError(
                    "payload changed after compile probe and before RunScript"
                )
            desktop.RunScript(str(validated["payload_path"]))
            _bound_objects(desktop, request["binding"])
            receipt["status"] = "model_built_and_read_back"
        else:
            design, optimetrics = _bound_objects(desktop, request["binding"])
            if action == "resume":
                try:
                    raw_running = desktop.AreThereSimulationsRunning()
                except Exception as exc:
                    raise ContractError(
                        "Desktop live solver-state audit failed: %s" % exc
                    ) from exc
                if type(raw_running) not in (bool, int) or int(raw_running) not in (
                    0,
                    1,
                ):
                    raise ContractError(
                        "Desktop live solver-state audit returned invalid data"
                    )
                is_running = bool(raw_running)
                receipt["pre_resume_idle_audit"] = {
                    "source": "fixed_desktopplugin_live_auditor",
                    "method": "oDesktop.AreThereSimulationsRunning",
                    "created_utc": utc_now(),
                    "pid": identity["pid"],
                    "endpoint_port": identity["endpoint_port"],
                    "project_name": request["binding"]["project_name"],
                    "design_name": request["binding"]["design_name"],
                    "analysis_setup": request["binding"]["analysis_setup"],
                    "simulations_running": is_running,
                    "state": "busy" if is_running else "idle",
                }
                if is_running:
                    raise ContractError(
                        "Desktop still reports a running simulation; resume is refused"
                    )
            if action == "pilot":
                variation = request["binding"]["expected_variations"][0]
                _set_variation(
                    design, request["binding"]["variation_variable"], variation
                )
                call_record = {
                    "method": "Design.Analyze",
                    "variation": variation,
                    "invocation_started_utc": utc_now(),
                    "returned": False,
                    "returned_utc": None,
                }
                receipt["solver_calls"].append(call_record)
                solver_call_in_progress = True
                design.Analyze(request["binding"]["analysis_setup"])
                solver_call_in_progress = False
                call_record["returned"] = True
                call_record["returned_utc"] = utc_now()
            elif action == "run":
                call_record = {
                    "method": "Optimetrics.SolveSetup",
                    "setup": request["binding"]["optimetrics_setup"],
                    "invocation_started_utc": utc_now(),
                    "returned": False,
                    "returned_utc": None,
                }
                receipt["solver_calls"].append(call_record)
                solver_call_in_progress = True
                optimetrics.SolveSetup(
                    request["binding"]["optimetrics_setup"]
                )
                solver_call_in_progress = False
                call_record["returned"] = True
                call_record["returned_utc"] = utc_now()
            else:
                for variation in request["resume"]["missing_variations"]:
                    _set_variation(
                        design,
                        request["binding"]["variation_variable"],
                        variation,
                    )
                    call_record = {
                        "method": "Design.Analyze",
                        "variation": variation,
                        "invocation_started_utc": utc_now(),
                        "returned": False,
                        "returned_utc": None,
                    }
                    receipt["solver_calls"].append(call_record)
                    solver_call_in_progress = True
                    design.Analyze(request["binding"]["analysis_setup"])
                    solver_call_in_progress = False
                    call_record["returned"] = True
                    call_record["returned_utc"] = utc_now()
            receipt["status"] = "solver_call_returned_evidence_pending"
            receipt["post_action_evidence_required"] = [
                "batch_allocation",
                "batch_sweep",
                "variation_profile",
                "ScatteredFields_NFD",
                "live_profile_nfd_export_receipt",
            ]
    except KeyboardInterrupt as exc:
        error = exc
        receipt["status"] = "user_interrupted_solver_state_unknown"
        receipt["error_type"] = "KeyboardInterrupt"
        receipt["error_message"] = (
            "用户中止了控制器；该事件不证明 HFSS/Savant 已停止"
        )
        receipt["solver_state_confirmed_stopped"] = False
        receipt["resume_allowed"] = False
    except Exception as exc:
        error = exc
        if solver_call_in_progress:
            receipt["status"] = (
                "solver_state_unknown_after_controller_error"
            )
            receipt["solver_state_confirmed_stopped"] = False
            receipt["resume_allowed"] = False
        else:
            receipt["status"] = "failed"
        receipt["error_type"] = type(exc).__name__
        receipt["error_message"] = str(exc)
    finally:
        if connection is not None:
            receipt["release"]["attempted"] = True
            receipt["release"]["count"] += 1
            try:
                connection.release()
                receipt["release"]["succeeded"] = True
            except Exception as release_error:
                receipt["release"]["error_type"] = type(release_error).__name__
                receipt["release"]["error_message"] = str(release_error)
                if error is None:
                    error = release_error
                    receipt["status"] = "failed"
    receipt["created_utc"] = utc_now()
    if error is not None:
        message = str(receipt.get("error_message") or str(error))
        raise LiveExecutionError(message, receipt) from error
    return receipt


def load_live_request(path: str | Path) -> dict[str, Any]:
    """Read and validate a request file for later CLI integration."""
    request = _read_json(Path(path).resolve(), "live request")
    validate_live_request(request)
    return request
