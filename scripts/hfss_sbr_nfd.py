"""Strict generic ASCII NFD parsing and evidence validation."""
from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Iterable

from _common import (
    ContractError,
    PROFILE_2023,
    PROFILE_2026,
    config_binding,
    optimetrics_step_count,
    require_fresh_utc,
    sha256_bytes,
)
from hfss_sbr_profiles import validate_profile_binding

NFD_PROVENANCE_SCHEMA = "hfss_sbr_agent/nfd_provenance/v2"
_NUMBER = re.compile(
    r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?",
    re.ASCII,
)
_FREQUENCY = re.compile(
    r"freq(?:uency)?[^-+\d]*"
    r"([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)"
    r"\s*(hz|khz|mhz|ghz)?",
    re.IGNORECASE | re.ASCII,
)
_UNITS = {None: 1.0, "hz": 1.0, "khz": 1e3, "mhz": 1e6, "ghz": 1e9}


def line_coordinates(start: Iterable[float], stop: Iterable[float], points: int) -> list[list[float]]:
    a = [float(value) for value in start]
    b = [float(value) for value in stop]
    if len(a) != 3 or len(b) != 3 or type(points) is not int or points < 2:
        raise ContractError("近场线坐标合同无效")
    return [
        [a[j] + (b[j] - a[j]) * i / float(points - 1) for j in range(3)]
        for i in range(points)
    ]


def _numeric_tokens(line: str) -> list[float] | None:
    stripped = line.strip()
    if not stripped or stripped.startswith(("#", "!", "//", "%")):
        return None
    pieces = [piece for piece in re.split(r"[\s,;]+", stripped) if piece]
    values: list[float] = []
    for piece in pieces:
        try:
            values.append(float(piece))
        except ValueError:
            if _NUMBER.search(line) or piece.lower() in ("nan", "+nan", "-nan", "inf", "+inf", "-inf"):
                raise ContractError("NFD 数字数据行混入非数值 token: %s" % piece)
            return None
    return values


def _read_nfd_table(
    path: str | Path,
    *,
    expected_columns: int,
    frequency_tolerance_hz: float,
) -> tuple[Path, str, float, list[list[float]]]:
    """Read one ASCII NFD table without weakening any content checks."""
    source = Path(path)
    try:
        raw = source.read_bytes()
        text = raw.decode("utf-8-sig", errors="strict")
    except (OSError, UnicodeError) as exc:
        raise ContractError("NFD 无法读取: %s" % exc) from exc
    lines = text.splitlines()
    if not lines:
        raise ContractError("NFD 文件为空")

    frequency: float | None = None
    rows: list[list[float]] = []
    for line_number, line in enumerate(lines, 1):
        frequency_match = _FREQUENCY.search(line)
        if frequency_match:
            candidate = float(frequency_match.group(1))
            unit = (
                frequency_match.group(2).lower()
                if frequency_match.group(2)
                else None
            )
            candidate *= _UNITS[unit]
            if (
                frequency is not None
                and abs(candidate - frequency) > frequency_tolerance_hz
            ):
                raise ContractError("NFD 头部含相互冲突的频率")
            frequency = candidate
            continue
        try:
            values = _numeric_tokens(line)
        except ContractError as exc:
            raise ContractError(
                "NFD 第 %d 行无效: %s" % (line_number, exc)
            ) from exc
        if values is None:
            continue
        if len(values) != expected_columns:
            raise ContractError(
                "NFD 第 %d 行列数错误: %d != %d"
                % (line_number, len(values), expected_columns)
            )
        if not all(math.isfinite(value) for value in values):
            raise ContractError("NFD 第 %d 行含 NaN/Inf" % line_number)
        rows.append(values)

    if frequency is None:
        raise ContractError("NFD 头部缺少可解析频率")
    return source, sha256_bytes(raw), frequency, rows


def parse_nfd(
    path: str | Path,
    *,
    expected_frequency_hz: float,
    expected_coordinates: Iterable[Iterable[float]],
    expected_rows: int,
    expected_columns: int = 16,
    coordinate_columns: Iterable[int] = (0, 1, 2),
    component_columns: dict[str, list[int]] | None = None,
    nonzero_components: Iterable[str] = (),
    frequency_tolerance_hz: float = 1.0,
    coordinate_tolerance: float = 1e-9,
) -> dict[str, Any]:
    source, digest, frequency, rows = _read_nfd_table(
        path,
        expected_columns=expected_columns,
        frequency_tolerance_hz=frequency_tolerance_hz,
    )

    if not math.isfinite(frequency) or abs(frequency - expected_frequency_hz) > frequency_tolerance_hz:
        raise ContractError(
            "NFD 频率不匹配: %.17g != %.17g"
            % (frequency, expected_frequency_hz)
        )
    if len(rows) != expected_rows:
        raise ContractError("NFD 行数不匹配: %d != %d" % (len(rows), expected_rows))

    coordinates = [list(map(float, row)) for row in expected_coordinates]
    if len(coordinates) != expected_rows or any(len(row) != 3 for row in coordinates):
        raise ContractError("期望坐标数量或维度与 expected_rows 不一致")
    coord_indexes = list(coordinate_columns)
    if len(coord_indexes) != 3:
        raise ContractError("coordinate_columns 必须含 3 个索引")
    for index, (actual_row, expected_coord) in enumerate(zip(rows, coordinates)):
        actual_coord = [actual_row[column] for column in coord_indexes]
        if any(
            abs(actual - expected) > coordinate_tolerance
            for actual, expected in zip(actual_coord, expected_coord)
        ):
            raise ContractError("NFD 第 %d 个坐标点不匹配" % index)

    mapping = component_columns or {
        "Ex": [3, 4],
        "Ey": [5, 6],
        "Ez": [7, 8],
    }
    component_max: dict[str, float] = {}
    for name, pair in mapping.items():
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or min(pair) < 0
            or max(pair) >= expected_columns
        ):
            raise ContractError("NFD 分量 %s 的列映射无效" % name)
        magnitudes = [
            abs(complex(row[pair[0]], row[pair[1]]))
            for row in rows
        ]
        if not all(math.isfinite(value) for value in magnitudes):
            raise ContractError("NFD 分量 %s 含非有限复数" % name)
        component_max[name] = max(magnitudes)
    required = list(nonzero_components)
    for name in required:
        if name not in component_max:
            raise ContractError("指定非零分量 %s 没有列映射" % name)
        if component_max[name] == 0.0:
            raise ContractError("NFD 指定分量 %s 全为零" % name)

    return {
        "schema_version": "hfss_sbr_agent/nfd_audit/v1",
        "path": str(source.resolve()),
        "sha256": digest,
        "frequency_hz": frequency,
        "rows": len(rows),
        "columns": expected_columns,
        "component_max": component_max,
        "nonzero_components": required,
    }


def parse_nfd_from_config(
    path: str | Path,
    config: dict[str, Any],
    provenance: str | Path | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if provenance is None:
        raise ContractError(
            "profile-scoped NFD parsing requires provenance evidence"
        )
    near = config["near_field"]
    validation = config["validation"]
    audit = parse_nfd(
        path,
        expected_frequency_hz=near["expected_frequency_hz"],
        expected_coordinates=line_coordinates(
            near["line_start"], near["line_stop"], near["points"]
        ),
        expected_rows=near["points"],
        expected_columns=near["expected_columns"],
        coordinate_columns=near["coordinate_columns"],
        component_columns=near["component_columns"],
        nonzero_components=near["nonzero_components"],
        frequency_tolerance_hz=validation["frequency_tolerance_hz"],
        coordinate_tolerance=validation["coordinate_tolerance"],
    )
    normalized_provenance = _validate_nfd_provenance(
        provenance,
        audit,
        config,
    )
    audit["schema_version"] = "hfss_sbr_agent/nfd_audit/v2"
    audit["binding"] = config_binding(config)
    audit["provenance"] = normalized_provenance
    return audit


def _read_provenance(
    value: str | Path | Mapping[str, Any],
) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    source = Path(value)
    try:
        raw = source.read_bytes()
        decoded = raw.decode("utf-8-sig", errors="strict")
        parsed = json.loads(decoded)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError(
            "NFD provenance evidence cannot be read: %s" % exc
        ) from exc
    if not isinstance(parsed, dict):
        raise ContractError("NFD provenance evidence must be an object")
    return parsed


def _configured_variations(config: Mapping[str, Any]) -> list[str]:
    opt = config["optimetrics"]
    start = float(opt["start_deg"])
    stop = float(opt["stop_deg"])
    step = float(opt["step_deg"])
    count = optimetrics_step_count(start, stop, step)
    values = [start + index * step for index in range(count + 1)]
    values[-1] = stop
    return [
        "%s=%.12gdeg" % (opt["variable"], value)
        for value in values
    ]


def _validate_nfd_provenance(
    value: str | Path | Mapping[str, Any],
    audit: Mapping[str, Any],
    config: dict[str, Any],
) -> dict[str, Any]:
    evidence = _read_provenance(value)
    required = {
        "schema_version",
        "created_utc",
        "producer",
        "profile",
        "content_sha256",
        "solution",
        "data",
    }
    if set(evidence) != required:
        raise ContractError(
            "NFD provenance fields are incomplete or contain unknown fields"
        )
    if evidence["schema_version"] != NFD_PROVENANCE_SCHEMA:
        raise ContractError("NFD provenance schema mismatch")
    require_fresh_utc(
        evidence["created_utc"],
        int(config["validation"]["receipt_max_age_seconds"]),
    )
    if (
        not isinstance(evidence["producer"], str)
        or not evidence["producer"].strip()
    ):
        raise ContractError("NFD provenance producer is invalid")

    selected_profile = config["toolchain"]["profile_id"]
    try:
        profile = validate_profile_binding(
            evidence["profile"],
            config,
            require_actual=selected_profile == PROFILE_2026,
        )
    except ContractError as exc:
        raise ContractError(
            "NFD provenance profile binding mismatch: %s" % exc
        ) from exc
    if (
        selected_profile == PROFILE_2023
        and profile["actual_product_version"] is not None
    ):
        raise ContractError(
            "historical NFD provenance must not claim an observed product"
        )
    content_hash = evidence["content_sha256"]
    if (
        not isinstance(content_hash, str)
        or content_hash.upper() != audit["sha256"]
    ):
        raise ContractError("NFD provenance content SHA256 mismatch")

    solution = evidence["solution"]
    solution_keys = {
        "project_name",
        "design_name",
        "analysis_setup",
        "solution_name",
        "field_type",
        "variation",
    }
    expected_solution_name = "%s : Sweep" % config["sbr"]["setup_name"]
    if (
        not isinstance(solution, Mapping)
        or set(solution) != solution_keys
        or solution["project_name"] != config["model"]["project_name"]
        or solution["design_name"] != config["model"]["design_name"]
        or solution["analysis_setup"] != config["sbr"]["setup_name"]
        or solution["solution_name"] != expected_solution_name
        or solution["field_type"] != "ScatteredFields"
        or solution["variation"] not in _configured_variations(config)
    ):
        raise ContractError("NFD provenance solution identity mismatch")

    data = evidence["data"]
    if not isinstance(data, Mapping) or set(data) != {
        "frequency_hz",
        "rows",
        "columns",
        "coordinates",
    }:
        raise ContractError("NFD provenance data contract is invalid")
    try:
        frequency = float(data["frequency_hz"])
    except (TypeError, ValueError) as exc:
        raise ContractError(
            "NFD provenance frequency is invalid"
        ) from exc
    if (
        not math.isfinite(frequency)
        or abs(frequency - float(audit["frequency_hz"]))
        > float(config["validation"]["frequency_tolerance_hz"])
        or type(data["rows"]) is not int
        or data["rows"] != audit["rows"]
        or type(data["columns"]) is not int
        or data["columns"] != audit["columns"]
    ):
        raise ContractError(
            "NFD provenance frequency/rows/columns mismatch"
        )
    expected_coordinates = line_coordinates(
        config["near_field"]["line_start"],
        config["near_field"]["line_stop"],
        config["near_field"]["points"],
    )
    coordinates = data["coordinates"]
    if (
        not isinstance(coordinates, list)
        or len(coordinates) != len(expected_coordinates)
    ):
        raise ContractError("NFD provenance coordinates mismatch")
    tolerance = float(config["validation"]["coordinate_tolerance"])
    for actual, expected in zip(coordinates, expected_coordinates):
        if not isinstance(actual, list) or len(actual) != 3:
            raise ContractError("NFD provenance coordinates mismatch")
        try:
            values = [float(item) for item in actual]
        except (TypeError, ValueError) as exc:
            raise ContractError(
                "NFD provenance coordinates mismatch"
            ) from exc
        if (
            not all(math.isfinite(item) for item in values)
            or any(
                abs(item - expected_item) > tolerance
                for item, expected_item in zip(values, expected)
            )
        ):
            raise ContractError("NFD provenance coordinates mismatch")
    return evidence


def load_nfd_complex_fields(
    path: str | Path,
    config: dict[str, Any],
    provenance: str | Path | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Load validated NFD coordinates and every configured complex component.

    The function first applies the complete NFD acceptance contract, including
    frequency, row/column count, ordered coordinates, finite values and required
    nonzero components.  Complex samples are returned only after that audit
    succeeds; malformed or header-only files therefore never reach downstream
    synthesis.
    """
    audit = parse_nfd_from_config(path, config, provenance)
    near = config["near_field"]
    validation = config["validation"]
    _, loaded_digest, frequency, rows = _read_nfd_table(
        path,
        expected_columns=near["expected_columns"],
        frequency_tolerance_hz=validation["frequency_tolerance_hz"],
    )
    if loaded_digest != audit["sha256"]:
        raise ContractError("NFD 在审计与复场加载之间发生变化")
    coordinate_columns = list(near["coordinate_columns"])
    coordinates = [
        [row[index] for index in coordinate_columns]
        for row in rows
    ]
    components: dict[str, list[complex]] = {}
    for name, pair in near["component_columns"].items():
        components[name] = [
            complex(row[pair[0]], row[pair[1]])
            for row in rows
        ]
    return {
        "schema_version": "hfss_sbr_agent/nfd_complex_fields/v1",
        "binding": config_binding(config),
        "path": audit["path"],
        "sha256": audit["sha256"],
        "frequency_hz": frequency,
        "rows": audit["rows"],
        "columns": audit["columns"],
        "coordinates": coordinates,
        "components": components,
        "audit": audit,
    }
