"""Shared contracts for the public, offline-first HFSS SBR+ skill."""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Iterable

CONFIG_SCHEMA = "hfss_sbr_agent/v2"
LEGACY_CONFIG_SCHEMA = "hfss_sbr_agent/v1"
RECEIPT_SCHEMA = "hfss_sbr_agent/receipt/v1"
PROFILE_2023 = "hfss-2023.1-legacy"
PROFILE_2026 = "hfss-2026.1-live"
PROFILE_VERSIONS = {
    PROFILE_2023: "2023.1",
    PROFILE_2026: "2026.1",
}
TOOLCHAIN_VERSION = "2026.1"
LOCAL_HOST = "localhost"
DEFAULT_MAX_PATH = 220


class ContractError(ValueError):
    """A user-facing contract violation."""


def utc_now() -> str:
    return (
        dt.datetime.now(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def parse_utc(value: str) -> dt.datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ContractError("时间戳必须是以 Z 结尾的 ISO-8601 UTC 字符串")
    # Reject .NET's seven fractional digits: Python datetime supports at most six.
    match = re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.(\d+))?Z", value
    )
    if not match or (match.group(1) and len(match.group(1)) > 6):
        raise ContractError("时间戳格式无效或小数秒超过 6 位")
    try:
        parsed = dt.datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ContractError("时间戳不是有效 UTC 时间") from exc
    if parsed.utcoffset() != dt.timedelta(0):
        raise ContractError("时间戳必须是 UTC")
    return parsed


def require_fresh_utc(value: str, max_age_seconds: int, now: dt.datetime | None = None) -> dt.datetime:
    parsed = parse_utc(value)
    current = now or dt.datetime.now(dt.timezone.utc)
    age = (current - parsed).total_seconds()
    if age < -5:
        raise ContractError("回执时间戳位于未来")
    if age > max_age_seconds:
        raise ContractError("回执已过期")
    return parsed


def require_not_future_utc(
    value: str,
    now: dt.datetime | None = None,
) -> dt.datetime:
    """Validate persistent evidence time without expiring old run artifacts."""
    parsed = parse_utc(value)
    current = now or dt.datetime.now(dt.timezone.utc)
    if (parsed - current).total_seconds() > 5:
        raise ContractError("证据时间戳位于未来")
    return parsed


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest().upper()


def canonical_json_hash(value: Any) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return sha256_bytes(encoded)


def atomic_text(path: str | Path, text: str, encoding: str = "utf-8") -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        prefix=target.name + ".",
        suffix=".tmp",
        dir=str(target.parent),
        delete=False,
    ) as stream:
        temporary = Path(stream.name)
    try:
        temporary.write_text(text, encoding=encoding, newline="\n")
        temporary.replace(target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return target


def atomic_json(path: str | Path, value: Any) -> Path:
    return atomic_text(
        path,
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )


def atomic_create_bytes(path: str | Path, data: bytes) -> Path:
    """Create a complete file atomically without ever replacing a target."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        prefix=target.name + ".",
        suffix=".tmp",
        dir=str(target.parent),
        delete=False,
    ) as stream:
        temporary = Path(stream.name)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        try:
            os.link(str(temporary), str(target))
        except FileExistsError as exc:
            raise ContractError(
                "输出路径已存在，拒绝碰撞: %s" % target
            ) from exc
    finally:
        if temporary.exists():
            temporary.unlink()
    return target


def atomic_create_text(
    path: str | Path,
    text: str,
    encoding: str = "utf-8",
) -> Path:
    return atomic_create_bytes(path, text.encode(encoding))


def atomic_create_json(path: str | Path, value: Any) -> Path:
    return atomic_create_text(
        path,
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )


def _object(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ContractError("%s 必须是对象" % name)
    return value


def _exact_keys(value: dict[str, Any], name: str, required: Iterable[str], optional: Iterable[str] = ()) -> None:
    required_set = set(required)
    allowed = required_set | set(optional)
    missing = sorted(required_set - set(value))
    extra = sorted(set(value) - allowed)
    if missing:
        raise ContractError("%s 缺少字段: %s" % (name, ", ".join(missing)))
    if extra:
        raise ContractError("%s 含未知字段: %s" % (name, ", ".join(extra)))


def _strict_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise ContractError("%s 必须是布尔值" % name)
    return value


def _strict_int(value: Any, name: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ContractError("%s 必须是大于等于 %d 的整数" % (name, minimum))
    return value


def _finite_number(value: Any, name: str, positive: bool = False) -> float:
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise ContractError("%s 必须是有限数值" % name)
    result = float(value)
    if positive and result <= 0:
        raise ContractError("%s 必须大于 0" % name)
    return result


def optimetrics_step_count(start: float, stop: float, step: float) -> int:
    """Return an integral Optimetrics interval count or fail closed.

    The endpoint comparison is performed in the scan variable's units.  This
    accepts ordinary binary floating-point roundoff such as 0:0.1:0.3, while
    rejecting a genuinely non-integral span instead of rounding it into an
    out-of-range variation.
    """
    start_value = float(start)
    stop_value = float(stop)
    step_value = float(step)
    if (
        not all(
            math.isfinite(value)
            for value in (start_value, stop_value, step_value)
        )
        or step_value <= 0.0
        or stop_value < start_value
    ):
        raise ContractError("Optimetrics 扫描范围无效")
    ratio = (stop_value - start_value) / step_value
    interval_count = int(round(ratio))
    endpoint = start_value + interval_count * step_value
    tolerance = max(
        1.0e-12,
        1.0e-12
        * max(
            1.0,
            abs(start_value),
            abs(stop_value),
            abs(step_value),
            abs(endpoint),
        ),
    )
    if abs(endpoint - stop_value) > tolerance:
        raise ContractError(
            "Optimetrics 扫描区间必须被 step_deg 整除（允许浮点舍入误差）"
        )
    if interval_count > 100000:
        raise ContractError("Optimetrics 扫描点数过大")
    return interval_count


def _vector3(value: Any, name: str) -> list[float]:
    if not isinstance(value, list) or len(value) != 3:
        raise ContractError("%s 必须是 3 元数组" % name)
    return [_finite_number(item, "%s[%d]" % (name, index)) for index, item in enumerate(value)]


def _nonempty_string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContractError("%s 必须是非空字符串" % name)
    return value


def _absolute_path(value: Any, name: str, max_length: int) -> Path:
    text = _nonempty_string(value, name)
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise ContractError("%s 必须是绝对路径" % name)
    resolved = path.resolve()
    if len(str(resolved)) > max_length:
        raise ContractError("%s 路径过长 (%d>%d)" % (name, len(str(resolved)), max_length))
    return resolved


def _is_relative_to(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _validate_component_columns(value: Any, expected_columns: int) -> dict[str, list[int]]:
    mapping = _object(value, "near_field.component_columns")
    if not mapping:
        raise ContractError("near_field.component_columns 不能为空")
    result: dict[str, list[int]] = {}
    for name, indexes in mapping.items():
        _nonempty_string(name, "component name")
        if not isinstance(indexes, list) or len(indexes) != 2:
            raise ContractError("分量 %s 必须给出 [real_col, imag_col]" % name)
        pair = [
            _strict_int(indexes[0], "%s real column" % name),
            _strict_int(indexes[1], "%s imag column" % name),
        ]
        if pair[0] == pair[1] or max(pair) >= expected_columns:
            raise ContractError("分量 %s 的列索引越界或重复" % name)
        result[name] = pair
    return result


def validate_config(config: dict[str, Any]) -> dict[str, Any]:
    config = _object(config, "配置根节点")
    top = (
        "schema", "workspace", "run_root", "project_path", "toolchain",
        "model", "sbr", "target", "ground", "near_field", "optimetrics",
        "compute", "dso", "exports", "validation", "safety",
    )
    _exact_keys(config, "配置根节点", top)
    if config["schema"] != CONFIG_SCHEMA:
        raise ContractError("schema 必须严格为 %s" % CONFIG_SCHEMA)

    validation = _object(config["validation"], "validation")
    _exact_keys(
        validation,
        "validation",
        (
            "max_path_length", "receipt_max_age_seconds",
            "frequency_tolerance_hz", "coordinate_tolerance",
        ),
    )
    max_path = _strict_int(validation["max_path_length"], "validation.max_path_length", 80)
    _strict_int(validation["receipt_max_age_seconds"], "validation.receipt_max_age_seconds", 1)
    _finite_number(validation["frequency_tolerance_hz"], "validation.frequency_tolerance_hz", True)
    _finite_number(validation["coordinate_tolerance"], "validation.coordinate_tolerance", True)

    workspace = _absolute_path(config["workspace"], "workspace", max_path)
    run_root = _absolute_path(config["run_root"], "run_root", max_path)
    project_path = _absolute_path(config["project_path"], "project_path", max_path)
    if run_root == workspace or not _is_relative_to(run_root, workspace):
        raise ContractError("run_root 必须位于 workspace 的独立子目录")
    if not _is_relative_to(project_path, run_root) or project_path.suffix.lower() != ".aedt":
        raise ContractError("project_path 必须是 run_root 内的 .aedt 文件")

    toolchain = _object(config["toolchain"], "toolchain")
    _exact_keys(
        toolchain,
        "toolchain",
        ("profile_id", "product_version", "host"),
    )
    profile_id = toolchain["profile_id"]
    product_version = toolchain["product_version"]
    if (
        type(profile_id) is not str
        or type(product_version) is not str
        or profile_id not in PROFILE_VERSIONS
        or PROFILE_VERSIONS[profile_id] != product_version
        or toolchain["host"] != LOCAL_HOST
    ):
        raise ContractError(
            "toolchain must be one exact supported profile/product pair "
            "on host=localhost"
        )

    model = _object(config["model"], "model")
    _exact_keys(
        model,
        "model",
        ("project_name", "design_name", "units", "plate", "source_adapter"),
    )
    project_name = _nonempty_string(model["project_name"], "model.project_name")
    if project_name != project_path.stem:
        raise ContractError(
            "model.project_name 必须与 project_path 的文件名（不含 .aedt）完全一致"
        )
    _nonempty_string(model["design_name"], "model.design_name")
    _nonempty_string(model["units"], "model.units")
    plate = _object(model["plate"], "model.plate")
    _exact_keys(plate, "model.plate", ("width", "height", "thickness", "center", "rotation_axis"))
    for key in ("width", "height"):
        _finite_number(plate[key], "model.plate." + key, True)
    if type(plate["thickness"]) not in (int, float) or float(plate["thickness"]) != 0.0:
        raise ContractError("model.plate.thickness 必须严格为 0（零厚度 covered sheet）")
    _vector3(plate["center"], "model.plate.center")
    axis = _nonempty_string(plate["rotation_axis"], "model.plate.rotation_axis").upper()
    if axis != "Z":
        raise ContractError("model.plate.rotation_axis 仅支持 Z")
    adapter = _object(model["source_adapter"], "model.source_adapter")
    _exact_keys(
        adapter,
        "model.source_adapter",
        ("adapter_path", "sha256", "module", "function", "parameters"),
    )
    _absolute_path(adapter["adapter_path"], "model.source_adapter.adapter_path", max_path)
    digest = _nonempty_string(adapter["sha256"], "model.source_adapter.sha256").upper()
    if not re.fullmatch(r"[A-F0-9]{64}", digest):
        raise ContractError("model.source_adapter.sha256 必须是 64 位十六进制")
    module_name = _nonempty_string(adapter["module"], "model.source_adapter.module")
    function_name = _nonempty_string(adapter["function"], "model.source_adapter.function")
    if not all(part.isidentifier() for part in module_name.split(".")):
        raise ContractError("model.source_adapter.module 必须是 Python 模块标识符")
    if not function_name.isidentifier():
        raise ContractError("model.source_adapter.function 必须是 Python 标识符")
    _object(adapter["parameters"], "model.source_adapter.parameters")
    try:
        json.dumps(adapter["parameters"], sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise ContractError("model.source_adapter.parameters 必须可 JSON 序列化") from exc

    sbr = _object(config["sbr"], "sbr")
    _exact_keys(
        sbr,
        "sbr",
        (
            "solution_type", "setup_name", "frequency_hz",
            "ray_density_per_wavelength", "max_number_of_bounces",
            "ptd_simulation_settings", "ptd_edge_density",
            "include_sheet_edges", "max_wedge_angle_deg",
            "source_filter_center",
            "source_filter_radius",
        ),
    )
    if sbr["solution_type"] != "SBR+":
        raise ContractError("sbr.solution_type 必须为 SBR+")
    _nonempty_string(sbr["setup_name"], "sbr.setup_name")
    _finite_number(sbr["frequency_hz"], "sbr.frequency_hz", True)
    _finite_number(
        sbr["ray_density_per_wavelength"],
        "sbr.ray_density_per_wavelength",
        True,
    )
    _strict_int(sbr["max_number_of_bounces"], "sbr.max_number_of_bounces", 1)
    if sbr["ptd_simulation_settings"] != "PTD Correction":
        raise ContractError(
            "sbr.ptd_simulation_settings 必须精确为 PTD Correction"
        )
    _strict_int(sbr["ptd_edge_density"], "sbr.ptd_edge_density", 1)
    _strict_bool(sbr["include_sheet_edges"], "sbr.include_sheet_edges")
    wedge_angle = _finite_number(
        sbr["max_wedge_angle_deg"], "sbr.max_wedge_angle_deg", True
    )
    if wedge_angle >= 180:
        raise ContractError("sbr.max_wedge_angle_deg 必须小于 180")
    _vector3(sbr["source_filter_center"], "sbr.source_filter_center")
    _finite_number(
        sbr["source_filter_radius"], "sbr.source_filter_radius", True
    )

    target = _object(config["target"], "target")
    _exact_keys(target, "target", ("angle_variable", "initial_angle_deg"))
    _nonempty_string(target["angle_variable"], "target.angle_variable")
    _finite_number(target["initial_angle_deg"], "target.initial_angle_deg")

    ground = _object(config["ground"], "ground")
    _exact_keys(
        ground,
        "ground",
        ("enabled", "infinite", "width", "height", "center"),
    )
    _strict_bool(ground["enabled"], "ground.enabled")
    if type(ground["infinite"]) is not bool or ground["infinite"] is not False:
        raise ContractError("ground.infinite 必须严格为 false；数值 0/1 也不允许")
    for key in ("width", "height"):
        _finite_number(ground[key], "ground." + key, True)
    _vector3(ground["center"], "ground.center")

    near = _object(config["near_field"], "near_field")
    _exact_keys(
        near,
        "near_field",
        (
            "name", "line_start", "line_stop", "points", "expected_frequency_hz",
            "expected_columns", "coordinate_columns", "component_columns",
            "nonzero_components",
        ),
    )
    _nonempty_string(near["name"], "near_field.name")
    _vector3(near["line_start"], "near_field.line_start")
    _vector3(near["line_stop"], "near_field.line_stop")
    _strict_int(near["points"], "near_field.points", 2)
    _finite_number(near["expected_frequency_hz"], "near_field.expected_frequency_hz", True)
    columns = _strict_int(near["expected_columns"], "near_field.expected_columns", 4)
    coord_columns = near["coordinate_columns"]
    if not isinstance(coord_columns, list) or len(coord_columns) != 3:
        raise ContractError("near_field.coordinate_columns 必须是 3 个列索引")
    coord_columns = [_strict_int(x, "coordinate column") for x in coord_columns]
    if len(set(coord_columns)) != 3 or max(coord_columns) >= columns:
        raise ContractError("near_field.coordinate_columns 无效")
    components = _validate_component_columns(near["component_columns"], columns)
    occupied = set(coord_columns)
    for name, pair in components.items():
        if occupied.intersection(pair):
            raise ContractError("near_field 分量列与坐标列或其他分量列重叠: %s" % name)
        occupied.update(pair)
    nonzero = near["nonzero_components"]
    if not isinstance(nonzero, list) or not nonzero:
        raise ContractError("near_field.nonzero_components 必须是非空数组")
    if any(name not in components for name in nonzero):
        raise ContractError("near_field.nonzero_components 引用了未知分量")

    opt = _object(config["optimetrics"], "optimetrics")
    _exact_keys(opt, "optimetrics", ("setup_name", "variable", "start_deg", "stop_deg", "step_deg", "save_fields"))
    _nonempty_string(opt["setup_name"], "optimetrics.setup_name")
    _nonempty_string(opt["variable"], "optimetrics.variable")
    start = _finite_number(opt["start_deg"], "optimetrics.start_deg")
    stop = _finite_number(opt["stop_deg"], "optimetrics.stop_deg")
    step = _finite_number(opt["step_deg"], "optimetrics.step_deg", True)
    optimetrics_step_count(start, stop, step)
    if opt["variable"] != target["angle_variable"]:
        raise ContractError("optimetrics.variable 必须绑定 target.angle_variable")
    if _strict_bool(opt["save_fields"], "optimetrics.save_fields") is not True:
        raise ContractError("optimetrics.save_fields 必须为 true")

    compute = _object(config["compute"], "compute")
    _exact_keys(compute, "compute", ("cores", "gpus"))
    _strict_int(compute["cores"], "compute.cores", 1)
    _strict_int(compute["gpus"], "compute.gpus", 0)

    dso = _object(config["dso"], "dso")
    _exact_keys(
        dso,
        "dso",
        (
            "desired_active_configuration",
            "restore_active_configuration",
            "mutation_mode",
            "target_acf",
            "rollback_acf",
        ),
    )
    _nonempty_string(
        dso["desired_active_configuration"],
        "dso.desired_active_configuration",
    )
    _nonempty_string(
        dso["restore_active_configuration"],
        "dso.restore_active_configuration",
    )
    if dso["mutation_mode"] != "import_acf_then_switch_active":
        raise ContractError(
            "dso.mutation_mode 必须为 import_acf_then_switch_active"
        )
    acf_contracts: dict[str, tuple[Path, str]] = {}
    for role in ("target_acf", "rollback_acf"):
        contract = _object(dso[role], "dso." + role)
        _exact_keys(contract, "dso." + role, ("path", "sha256"))
        path = _absolute_path(
            contract["path"],
            "dso.%s.path" % role,
            max_path,
        )
        digest = _nonempty_string(
            contract["sha256"],
            "dso.%s.sha256" % role,
        ).upper()
        if not re.fullmatch(r"[A-F0-9]{64}", digest):
            raise ContractError(
                "dso.%s.sha256 必须是 64 位十六进制" % role
            )
        acf_contracts[role] = (path, digest)
    if acf_contracts["target_acf"][0] == acf_contracts["rollback_acf"][0]:
        raise ContractError("DSO 目标与回滚 ACF 路径必须不同")
    if acf_contracts["target_acf"][1] == acf_contracts["rollback_acf"][1]:
        raise ContractError("DSO 目标与回滚 ACF 的 SHA256 必须不同")

    exports = _object(config["exports"], "exports")
    _exact_keys(exports, "exports", ("nfd_dir", "receipt_dir", "payload_dir"))
    for key in exports:
        export_path = _absolute_path(exports[key], "exports." + key, max_path)
        if not _is_relative_to(export_path, run_root):
            raise ContractError("exports.%s 必须位于 run_root 内" % key)

    safety = _object(config["safety"], "safety")
    _exact_keys(safety, "safety", ("allow_solve", "allow_registry_mutation"))
    _strict_bool(safety["allow_solve"], "safety.allow_solve")
    _strict_bool(safety["allow_registry_mutation"], "safety.allow_registry_mutation")
    if (
        abs(near["expected_frequency_hz"] - sbr["frequency_hz"])
        > validation["frequency_tolerance_hz"]
    ):
        raise ContractError("near_field.expected_frequency_hz 与 SBR 频率不一致")
    return config


def _read_config_document(path: str | Path) -> dict[str, Any]:
    source = Path(path)
    if not source.is_file():
        raise ContractError("配置文件不存在: %s" % source)
    try:
        if source.suffix.lower() in (".yaml", ".yml"):
            try:
                import yaml
            except ImportError as exc:
                raise ContractError("YAML 配置需要 PyYAML：python -m pip install PyYAML") from exc
            data = yaml.safe_load(source.read_text(encoding="utf-8"))
        else:
            data = json.loads(source.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError("配置无法读取或解析: %s" % exc) from exc
    if not isinstance(data, dict):
        raise ContractError("配置根节点必须是对象")
    return data


def read_config(path: str | Path) -> dict[str, Any]:
    return validate_config(_read_config_document(path))


def migrate_v1_config(config: dict[str, Any]) -> dict[str, Any]:
    """Convert the released v1 shape to the exact v2 2026.1 profile."""
    source = _object(config, "legacy configuration root")
    legacy_top = (
        "schema_version", "workspace", "run_root", "project_path", "toolchain",
        "model", "sbr", "target", "ground", "near_field", "optimetrics",
        "compute", "dso", "exports", "validation", "safety",
    )
    _exact_keys(source, "legacy configuration root", legacy_top)
    if source["schema_version"] != LEGACY_CONFIG_SCHEMA:
        raise ContractError(
            "migrate-config accepts only %s input" % LEGACY_CONFIG_SCHEMA
        )
    legacy_toolchain = _object(source["toolchain"], "legacy toolchain")
    _exact_keys(legacy_toolchain, "legacy toolchain", ("version", "host"))
    if (
        legacy_toolchain["version"] != "2026.1"
        or legacy_toolchain["host"] != LOCAL_HOST
    ):
        raise ContractError(
            "legacy toolchain must be exactly version=2026.1, host=localhost"
        )
    migrated = copy.deepcopy(source)
    migrated.pop("schema_version")
    migrated["schema"] = CONFIG_SCHEMA
    migrated["toolchain"] = {
        "profile_id": PROFILE_2026,
        "product_version": "2026.1",
        "host": LOCAL_HOST,
    }
    return validate_config(migrated)


def read_v1_config_for_migration(path: str | Path) -> dict[str, Any]:
    """Read v1 only through the explicit migration boundary."""
    return migrate_v1_config(_read_config_document(path))


def resolve_output(path: str | Path, overwrite: bool = False, max_len: int = DEFAULT_MAX_PATH) -> Path:
    output = Path(path).expanduser().resolve()
    if len(str(output)) > max_len:
        raise ContractError("输出路径过长 (%d>%d)" % (len(str(output)), max_len))
    if output.exists() and not overwrite:
        raise ContractError("输出路径已存在，拒绝碰撞: %s" % output)
    return output


def assert_preflight_paths(config: dict[str, Any]) -> dict[str, Any]:
    workspace = Path(config["workspace"]).resolve()
    run_root = Path(config["run_root"]).resolve()
    project = Path(config["project_path"]).resolve()
    if not workspace.is_dir():
        raise ContractError("workspace 不存在或不是目录")
    if project.exists():
        raise ContractError("project_path 已存在，拒绝覆盖")
    if run_root.exists() and any(run_root.iterdir()):
        raise ContractError("run_root 已存在且非空，拒绝输出碰撞")
    return {
        "workspace_exists": True,
        "run_root_available": not run_root.exists() or not any(run_root.iterdir()),
        "project_path_available": True,
    }


def gate_solve(config: dict[str, Any], cli_flag: bool) -> None:
    if config["safety"]["allow_solve"] is not True or cli_flag is not True:
        raise PermissionError(
            "求解被安全双门拒绝：配置 allow_solve=true 与 --allow-solve 缺一不可"
        )


def gate_registry(config: dict[str, Any], cli_flag: bool) -> None:
    if (
        config["safety"]["allow_registry_mutation"] is not True
        or cli_flag is not True
    ):
        raise PermissionError(
            "DSO 修改被安全双门拒绝：配置 allow_registry_mutation=true "
            "与 --allow-registry-mutation 缺一不可"
        )


def config_binding(config: dict[str, Any]) -> dict[str, Any]:
    from hfss_sbr_profiles import profile_binding

    semantic = {
        key: value for key, value in config.items() if key != "safety"
    }
    return {
        "run_id": Path(config["run_root"]).name,
        "project_name": config["model"]["project_name"],
        "project_path_sha256": sha256_bytes(
            str(Path(config["project_path"]).resolve()).lower().encode("utf-8")
        ),
        "config_semantic_sha256": canonical_json_hash(semantic),
        "profile": profile_binding(config),
    }


def make_receipt(kind: str, config: dict[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA,
        "kind": kind,
        "created_utc": utc_now(),
        "artifact_scope": "local_traceable",
    }
    if config is not None:
        value["binding"] = config_binding(config)
    value.update(fields)
    return value
