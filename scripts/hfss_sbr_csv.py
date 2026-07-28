"""Strict synthetic historical complex-field CSV parsing.

The public offline CSV schema is intentionally fixed and narrow.  The first
row must exactly equal ``CSV_HEADER``; every following row contains one ordered
XYZ sample, the real/imaginary parts of Ex/Ey/Ez, and the sample frequency in
Hz.  No live HFSS capability is implied by accepting this historical format.
"""
from __future__ import annotations

import csv
import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from _common import (
    ContractError,
    PROFILE_2023,
    config_binding,
    optimetrics_step_count,
    require_fresh_utc,
    sha256_bytes,
)
from hfss_sbr_nfd import line_coordinates
from hfss_sbr_profiles import validate_profile_binding

CSV_HEADER = (
    "x_m",
    "y_m",
    "z_m",
    "Ex_real",
    "Ex_imag",
    "Ey_real",
    "Ey_imag",
    "Ez_real",
    "Ez_imag",
    "frequency_hz",
)
CSV_PROVENANCE_SCHEMA = "hfss_sbr_agent/csv_complex_provenance/v2"


def _read_csv_table(
    path: str | Path,
) -> tuple[Path, str, list[list[float]]]:
    source = Path(path)
    try:
        raw = source.read_bytes()
        text = raw.decode("utf-8-sig", errors="strict")
        parsed = list(csv.reader(text.splitlines(), strict=True))
    except (OSError, UnicodeError, csv.Error) as exc:
        raise ContractError(
            "historical complex CSV cannot be read: %s" % exc
        ) from exc
    if not parsed or tuple(parsed[0]) != CSV_HEADER:
        raise ContractError("historical complex CSV header mismatch")
    rows: list[list[float]] = []
    for line_number, row in enumerate(parsed[1:], 2):
        if len(row) != len(CSV_HEADER):
            raise ContractError(
                "historical complex CSV row %d has invalid columns"
                % line_number
            )
        try:
            values = [float(item) for item in row]
        except ValueError as exc:
            raise ContractError(
                "historical complex CSV row %d is nonnumeric"
                % line_number
            ) from exc
        if not all(math.isfinite(item) for item in values):
            raise ContractError(
                "historical complex CSV row %d contains NaN/Inf"
                % line_number
            )
        rows.append(values)
    return source, sha256_bytes(raw), rows


def _read_provenance(
    value: str | Path | Mapping[str, Any],
) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    try:
        parsed = json.loads(Path(value).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError(
            "historical CSV provenance cannot be read: %s" % exc
        ) from exc
    if not isinstance(parsed, dict):
        raise ContractError("historical CSV provenance must be an object")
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


def _validate_csv_content(
    rows: list[list[float]],
    config: dict[str, Any],
) -> tuple[float, list[list[float]], dict[str, list[complex]]]:
    near = config["near_field"]
    validation = config["validation"]
    if len(rows) != near["points"]:
        raise ContractError("historical complex CSV sample count mismatch")
    expected_coordinates = line_coordinates(
        near["line_start"],
        near["line_stop"],
        near["points"],
    )
    coordinates = [row[:3] for row in rows]
    tolerance = float(validation["coordinate_tolerance"])
    for actual, expected in zip(coordinates, expected_coordinates):
        if any(
            abs(item - expected_item) > tolerance
            for item, expected_item in zip(actual, expected)
        ):
            raise ContractError(
                "historical complex CSV coordinates mismatch"
            )
    expected_frequency = float(near["expected_frequency_hz"])
    frequency_tolerance = float(validation["frequency_tolerance_hz"])
    frequencies = [row[9] for row in rows]
    if any(
        abs(item - expected_frequency) > frequency_tolerance
        for item in frequencies
    ):
        raise ContractError(
            "historical complex CSV frequency mismatch"
        )
    components = {
        "Ex": [complex(row[3], row[4]) for row in rows],
        "Ey": [complex(row[5], row[6]) for row in rows],
        "Ez": [complex(row[7], row[8]) for row in rows],
    }
    for name in near["nonzero_components"]:
        values = components.get(name)
        if values is None or max((abs(item) for item in values), default=0.0) == 0:
            raise ContractError(
                "historical complex CSV required component %s is zero"
                % name
            )
    return expected_frequency, coordinates, components


def _validate_csv_provenance(
    evidence: dict[str, Any],
    *,
    digest: str,
    frequency: float,
    coordinates: list[list[float]],
    rows: int,
    config: dict[str, Any],
) -> dict[str, Any]:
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
            "historical CSV provenance fields are incomplete or unknown"
        )
    if evidence["schema_version"] != CSV_PROVENANCE_SCHEMA:
        raise ContractError("historical CSV provenance schema mismatch")
    require_fresh_utc(
        evidence["created_utc"],
        int(config["validation"]["receipt_max_age_seconds"]),
    )
    if (
        not isinstance(evidence["producer"], str)
        or not evidence["producer"].strip()
    ):
        raise ContractError("historical CSV provenance producer is invalid")
    try:
        profile = validate_profile_binding(
            evidence["profile"],
            config,
            require_actual=False,
        )
    except ContractError as exc:
        raise ContractError(
            "historical CSV provenance profile binding mismatch: %s" % exc
        ) from exc
    if profile["actual_product_version"] is not None:
        raise ContractError(
            "historical CSV provenance must not claim an observed product"
        )
    if (
        not isinstance(evidence["content_sha256"], str)
        or evidence["content_sha256"].upper() != digest
    ):
        raise ContractError(
            "historical CSV provenance content SHA256 mismatch"
        )

    solution = evidence["solution"]
    if (
        not isinstance(solution, Mapping)
        or set(solution) != {
            "project_name",
            "design_name",
            "analysis_setup",
            "solution_name",
            "field_type",
            "variation",
        }
        or solution["project_name"] != config["model"]["project_name"]
        or solution["design_name"] != config["model"]["design_name"]
        or solution["analysis_setup"] != config["sbr"]["setup_name"]
        or solution["solution_name"]
        != "%s : Sweep" % config["sbr"]["setup_name"]
        or solution["field_type"] != "ScatteredFields"
        or solution["variation"] not in _configured_variations(config)
    ):
        raise ContractError(
            "historical CSV provenance solution identity mismatch"
        )

    data = evidence["data"]
    if (
        not isinstance(data, Mapping)
        or set(data) != {
            "frequency_hz",
            "rows",
            "columns",
            "coordinates",
            "components",
        }
        or type(data["rows"]) is not int
        or data["rows"] != rows
        or type(data["columns"]) is not int
        or data["columns"] != len(CSV_HEADER)
        or data["components"] != ["Ex", "Ey", "Ez"]
        or data["coordinates"] != coordinates
    ):
        raise ContractError(
            "historical CSV provenance data contract mismatch"
        )
    try:
        evidence_frequency = float(data["frequency_hz"])
    except (TypeError, ValueError) as exc:
        raise ContractError(
            "historical CSV provenance frequency mismatch"
        ) from exc
    if (
        not math.isfinite(evidence_frequency)
        or abs(evidence_frequency - frequency)
        > float(config["validation"]["frequency_tolerance_hz"])
    ):
        raise ContractError(
            "historical CSV provenance frequency mismatch"
        )
    return evidence


def parse_csv_from_config(
    path: str | Path,
    config: dict[str, Any],
    provenance: str | Path | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if provenance is None:
        raise ContractError(
            "profile-scoped historical CSV requires provenance evidence"
        )
    if config["toolchain"]["profile_id"] != PROFILE_2023:
        raise ContractError(
            "historical CSV parsing is offline-only for the 2023.1 profile"
        )
    source, digest, rows = _read_csv_table(path)
    evidence = _read_provenance(provenance)
    frequency, coordinates, components = _validate_csv_content(
        rows,
        config,
    )
    normalized_provenance = _validate_csv_provenance(
        evidence,
        digest=digest,
        frequency=frequency,
        coordinates=coordinates,
        rows=len(rows),
        config=config,
    )
    return {
        "schema_version": "hfss_sbr_agent/csv_complex_audit/v2",
        "path": str(source.resolve()),
        "sha256": digest,
        "frequency_hz": frequency,
        "rows": len(rows),
        "columns": len(CSV_HEADER),
        "component_max": {
            name: max((abs(item) for item in values), default=0.0)
            for name, values in components.items()
        },
        "binding": config_binding(config),
        "provenance": normalized_provenance,
    }


def load_csv_complex_fields(
    path: str | Path,
    config: dict[str, Any],
    provenance: str | Path | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    audit = parse_csv_from_config(path, config, provenance)
    _, digest, rows = _read_csv_table(path)
    if digest != audit["sha256"]:
        raise ContractError(
            "historical CSV changed between audit and complex-field load"
        )
    return {
        "schema_version": "hfss_sbr_agent/csv_complex_fields/v2",
        "binding": audit["binding"],
        "path": audit["path"],
        "sha256": audit["sha256"],
        "frequency_hz": audit["frequency_hz"],
        "rows": audit["rows"],
        "columns": audit["columns"],
        "coordinates": [row[:3] for row in rows],
        "components": {
            "Ex": [complex(row[3], row[4]) for row in rows],
            "Ey": [complex(row[5], row[6]) for row in rows],
            "Ez": [complex(row[7], row[8]) for row in rows],
        },
        "audit": audit,
    }
