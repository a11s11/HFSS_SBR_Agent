"""Validated complex background subtraction and weight synthesis."""
from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any
from typing import Callable, Iterable

from hfss_sbr_csv import load_csv_complex_fields
from hfss_sbr_nfd import load_nfd_complex_fields


def _finite_complex(values: Iterable[complex], name: str) -> list[complex]:
    result: list[complex] = []
    for index, value in enumerate(values):
        try:
            item = complex(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("%s[%d] 不是复数" % (name, index)) from exc
        if not math.isfinite(item.real) or not math.isfinite(item.imag):
            raise ValueError("%s[%d] 含 NaN/Inf" % (name, index))
        result.append(item)
    if not result:
        raise ValueError("%s 不能为空" % name)
    return result


def subtract_background(
    measured: Iterable[complex],
    background: Iterable[complex],
) -> list[complex]:
    actual = _finite_complex(measured, "measured")
    reference = _finite_complex(background, "background")
    if len(actual) != len(reference):
        raise ValueError("测量与背景长度不一致")
    result: list[complex] = []
    for index, (value, base) in enumerate(zip(actual, reference)):
        difference = value - base
        if (
            not math.isfinite(difference.real)
            or not math.isfinite(difference.imag)
        ):
            raise ValueError("背景相减第 %d 项溢出或产生 NaN/Inf" % index)
        result.append(difference)
    return result


def synthesize(
    fields: Iterable[complex],
    weights: Iterable[complex] | None = None,
    *,
    hermitian: bool = True,
    combiner: Callable[[list[complex], list[complex] | None], complex] | None = None,
) -> complex:
    values = _finite_complex(fields, "fields")
    vector = (
        None if weights is None else _finite_complex(weights, "weights")
    )
    if vector is not None and len(values) != len(vector):
        raise ValueError("场与权重长度不一致")
    if combiner is not None:
        result = complex(combiner(values, vector))
        if not math.isfinite(result.real) or not math.isfinite(result.imag):
            raise ValueError("自定义合成器返回 NaN/Inf")
        return result
    if vector is None:
        vector = [1.0 + 0.0j] * len(values)
    if hermitian:
        # u^H E
        result = sum(
            weight.conjugate() * field
            for weight, field in zip(vector, values)
        )
    else:
        result = sum(weight * field for weight, field in zip(vector, values))
    if not math.isfinite(result.real) or not math.isfinite(result.imag):
        raise ValueError("复数合成发生溢出或产生 NaN/Inf")
    return result


def process_nfd_pair(
    measured_nfd: str | Path,
    background_nfd: str | Path,
    config: dict[str, Any],
    *,
    measured_provenance: str | Path | dict[str, Any] | None = None,
    background_provenance: str | Path | dict[str, Any] | None = None,
    component: str,
    weights: Iterable[complex] | None = None,
    hermitian: bool = True,
    combiner: (
        Callable[[list[complex], list[complex] | None], complex] | None
    ) = None,
) -> dict[str, Any]:
    """Validate two NFDs, subtract one complex component, then synthesize.

    Coordinates are independently validated against the same versioned
    configuration before subtraction.  ``combiner`` preserves the script-level
    plug-in point while the CLI uses the deterministic ``u^H E``/``u^T E``
    implementation from :func:`synthesize`.
    """
    if not isinstance(component, str) or not component.strip():
        raise ValueError("component 必须是非空字符串")
    measured_path = Path(measured_nfd).resolve()
    background_path = Path(background_nfd).resolve()
    if os.path.normcase(str(measured_path)) == os.path.normcase(
        str(background_path)
    ):
        raise ValueError("测量与背景 NFD 不得指向同一文件")
    measured = load_nfd_complex_fields(
        measured_path,
        config,
        measured_provenance,
    )
    background = load_nfd_complex_fields(
        background_path,
        config,
        background_provenance,
    )
    if component not in measured["components"]:
        raise ValueError("NFD 未配置分量 %s" % component)
    if component not in background["components"]:
        raise ValueError("背景 NFD 未配置分量 %s" % component)
    if measured["coordinates"] != background["coordinates"]:
        raise ValueError("测量与背景 NFD 坐标顺序不一致")
    difference = subtract_background(
        measured["components"][component],
        background["components"][component],
    )
    combined = synthesize(
        difference,
        weights,
        hermitian=hermitian,
        combiner=combiner,
    )
    return {
        "schema_version": "hfss_sbr_agent/nfd_pair_postprocess/v1",
        "component": component,
        "coordinates": measured["coordinates"],
        "measured_audit": measured["audit"],
        "background_audit": background["audit"],
        "identical_content_distinct_paths": (
            measured["sha256"] == background["sha256"]
        ),
        "background_subtracted": difference,
        "synthesized": combined,
        "synthesis": (
            "custom"
            if combiner is not None
            else ("u^H E" if hermitian else "u^T E")
        ),
    }


def process_csv_pair(
    measured_csv: str | Path,
    background_csv: str | Path,
    config: dict[str, Any],
    *,
    measured_provenance: str | Path | dict[str, Any] | None = None,
    background_provenance: str | Path | dict[str, Any] | None = None,
    component: str,
    weights: Iterable[complex] | None = None,
    hermitian: bool = True,
    combiner: (
        Callable[[list[complex], list[complex] | None], complex] | None
    ) = None,
) -> dict[str, Any]:
    """Postprocess two strictly validated historical complex-field CSVs."""
    if not isinstance(component, str) or not component.strip():
        raise ValueError("component must be a non-empty string")
    measured_path = Path(measured_csv).resolve()
    background_path = Path(background_csv).resolve()
    if os.path.normcase(str(measured_path)) == os.path.normcase(
        str(background_path)
    ):
        raise ValueError(
            "measured and background CSV must be distinct files"
        )
    measured = load_csv_complex_fields(
        measured_path,
        config,
        measured_provenance,
    )
    background = load_csv_complex_fields(
        background_path,
        config,
        background_provenance,
    )
    if component not in measured["components"]:
        raise ValueError("historical CSV component is not configured")
    if component not in background["components"]:
        raise ValueError("background CSV component is not configured")
    if measured["coordinates"] != background["coordinates"]:
        raise ValueError(
            "measured/background historical CSV coordinates differ"
        )
    difference = subtract_background(
        measured["components"][component],
        background["components"][component],
    )
    combined = synthesize(
        difference,
        weights,
        hermitian=hermitian,
        combiner=combiner,
    )
    return {
        "schema_version": (
            "hfss_sbr_agent/historical_csv_pair_postprocess/v2"
        ),
        "component": component,
        "coordinates": measured["coordinates"],
        "measured_audit": measured["audit"],
        "background_audit": background["audit"],
        "background_subtracted": difference,
        "synthesized": combined,
        "synthesis": (
            "custom"
            if combiner is not None
            else ("u^H E" if hermitian else "u^T E")
        ),
    }
