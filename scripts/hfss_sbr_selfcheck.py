"""Fast dependency-free safety self-check."""
from __future__ import annotations

import datetime as dt
import json
import tempfile
import traceback
from pathlib import Path

from _common import (
    ContractError,
    PROFILE_2026,
    canonical_json_hash,
    make_receipt,
    parse_utc,
    sha256_file,
    utc_now,
    validate_config,
)
from hfss_sbr_build_ironpython import generate
from hfss_sbr_dso import FakeDesktop, configure, restore
from hfss_sbr_nfd import line_coordinates, parse_nfd_from_config
from hfss_sbr_postprocess import synthesize
from hfss_sbr_profiles import profile_binding
from hfss_sbr_validate import validate_receipt, validate_script_static


def sample_config(root: Path) -> dict:
    run = root / "run"
    adapter = Path(__file__).with_name("example_source_adapter.py").resolve()
    input_root = root / "synthetic_inputs"
    input_root.mkdir(parents=True, exist_ok=True)
    sarr = input_root / "public_placeholder.sarr"
    ffd = input_root / "public_placeholder.ffd"
    if not sarr.exists():
        sarr.write_text("synthetic public SARR fixture\n", encoding="utf-8")
    if not ffd.exists():
        ffd.write_text("synthetic public FFD fixture\n", encoding="utf-8")
    dso_target = input_root / "public_target.acf"
    dso_rollback = input_root / "public_rollback.acf"
    if not dso_target.exists():
        dso_target.write_text(
            "[synthetic target DSO]\n",
            encoding="utf-8",
        )
    if not dso_rollback.exists():
        dso_rollback.write_text(
            "[synthetic rollback DSO]\n",
            encoding="utf-8",
        )
    source_payload = [
        [
            "FieldType:=",
            "ScatteredFields",
            "IncludePortPostProcessing:=",
            False,
            "SpecifySystemPower:=",
            False,
            "UsePerElementArrayPower:=",
            True,
        ],
        [
            "Name:=",
            "PublicCustomArray_1",
            "Magnitude:=",
            "1W",
            "Phase:=",
            "0deg",
        ],
    ]
    return {
        "schema": "hfss_sbr_agent/v2",
        "workspace": str(root),
        "run_root": str(run),
        "project_path": str(run / "PublicSbrExample.aedt"),
        "toolchain": {
            "profile_id": "hfss-2026.1-live",
            "product_version": "2026.1",
            "host": "localhost",
        },
        "model": {
            "project_name": "PublicSbrExample",
            "design_name": "RotatingFinitePlate",
            "units": "m",
            "plate": {
                "width": 1.0,
                "height": 0.5,
                "thickness": 0.0,
                "center": [0.0, 0.0, 1.0],
                "rotation_axis": "Z",
            },
            "source_adapter": {
                "adapter_path": str(adapter),
                "sha256": sha256_file(adapter),
                "module": "example_source_adapter",
                "function": "create_source",
                "parameters": {
                    "component_name": "PublicCustomArray",
                    "design_frequency": "1GHz",
                    "scattered_field_source_contract": {
                        "payload": source_payload,
                        "sha256": canonical_json_hash(source_payload),
                    },
                    "input_files": {
                        "sarr": {
                            "path": str(sarr.resolve()),
                            "sha256": sha256_file(sarr),
                        },
                        "ffd": {
                            "path": str(ffd.resolve()),
                            "sha256": sha256_file(ffd),
                        },
                    },
                },
            },
        },
        "sbr": {
            "solution_type": "SBR+",
            "setup_name": "SBRSetup",
            "frequency_hz": 1.0,
            "ray_density_per_wavelength": 4.0,
            "max_number_of_bounces": 2,
            "ptd_simulation_settings": "PTD Correction",
            "ptd_edge_density": 4,
            "include_sheet_edges": True,
            "max_wedge_angle_deg": 135.0,
            "source_filter_center": [0.0, 0.0, 0.0],
            "source_filter_radius": 2.0,
        },
        "target": {
            "angle_variable": "target_angle",
            "initial_angle_deg": 0.0,
        },
        "ground": {
            "enabled": True,
            "infinite": False,
            "width": 3.0,
            "height": 3.0,
            "center": [0.0, 0.0, 0.0],
        },
        "near_field": {
            "name": "ReceiveLine",
            "line_start": [0.0, 0.0, 2.0],
            "line_stop": [2.0, 0.0, 2.0],
            "points": 3,
            "expected_frequency_hz": 1.0,
            "expected_columns": 16,
            "coordinate_columns": [1, 2, 3],
            "component_columns": {
                "Ex": [4, 5],
                "Ey": [6, 7],
                "Ez": [8, 9],
            },
            "nonzero_components": ["Ez"],
        },
        "optimetrics": {
            "setup_name": "AngleSweep",
            "variable": "target_angle",
            "start_deg": 0.0,
            "stop_deg": 2.0,
            "step_deg": 1.0,
            "save_fields": True,
        },
        "compute": {"cores": 1, "gpus": 0},
        "dso": {
            "desired_active_configuration": "PublicParallel",
            "restore_active_configuration": "PublicDefault",
            "mutation_mode": "import_acf_then_switch_active",
            "target_acf": {
                "path": str(dso_target.resolve()),
                "sha256": sha256_file(dso_target),
            },
            "rollback_acf": {
                "path": str(dso_rollback.resolve()),
                "sha256": sha256_file(dso_rollback),
            },
        },
        "exports": {
            "nfd_dir": str(run / "nfd"),
            "receipt_dir": str(run / "receipts"),
            "payload_dir": str(run / "payloads"),
        },
        "validation": {
            "max_path_length": 220,
            "receipt_max_age_seconds": 300,
            "frequency_tolerance_hz": 0.01,
            "coordinate_tolerance": 1e-9,
        },
        "safety": {
            "allow_solve": False,
            "allow_registry_mutation": True,
        },
    }


def nfd_provenance(config: dict, path: str | Path) -> dict:
    """Build synthetic, fresh NFD provenance for offline test fixtures."""
    profile_id = config["toolchain"]["profile_id"]
    actual_version = (
        config["toolchain"]["product_version"]
        if profile_id == PROFILE_2026
        else None
    )
    return {
        "schema_version": "hfss_sbr_agent/nfd_provenance/v2",
        "created_utc": utc_now(),
        "producer": "synthetic_selfcheck_fixture",
        "profile": profile_binding(
            config,
            actual_product_version=actual_version,
        ),
        "content_sha256": sha256_file(path),
        "solution": {
            "project_name": config["model"]["project_name"],
            "design_name": config["model"]["design_name"],
            "analysis_setup": config["sbr"]["setup_name"],
            "solution_name": (
                "%s : Sweep" % config["sbr"]["setup_name"]
            ),
            "field_type": "ScatteredFields",
            "variation": "%s=%.12gdeg"
            % (
                config["optimetrics"]["variable"],
                config["optimetrics"]["start_deg"],
            ),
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


def nfd_text(
    *,
    frequency: float = 1.0,
    bad_columns: bool = False,
    zero_ez: bool = False,
) -> str:
    lines = ["# Public synthetic NFD", "Frequency: %s Hz" % frequency]
    for index, x in enumerate((0.0, 1.0, 2.0)):
        row = [
            index,
            x,
            0.0,
            2.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0 if zero_ez else 1.0,
            0.0,
        ]
        row.extend([0.0] * 6)
        if bad_columns and x == 1.0:
            row.pop()
        lines.append(" ".join("%.12g" % value for value in row))
    return "\n".join(lines) + "\n"


def expect_failure(function) -> None:
    try:
        function()
    except (ContractError, ValueError, PermissionError):
        return
    raise AssertionError("expected contract failure")


def assert_clean_process_status(exit_code: int, stderr: str) -> None:
    if exit_code != 0:
        raise ContractError("子进程退出码非 0")
    if "traceback (most recent call last)" in stderr.lower():
        raise ContractError("检测到 exit 0 + traceback 假成功")


def run_checks(root: Path) -> None:
    config = validate_config(sample_config(root))
    parse_utc("2026-01-01T00:00:00.123456Z")
    expect_failure(lambda: parse_utc("2026-01-01T00:00:00.1234567Z"))
    expect_failure(
        lambda: assert_clean_process_status(
            0, "Traceback (most recent call last): synthetic"
        )
    )

    invalid = json.loads(json.dumps(config))
    invalid["ground"]["infinite"] = 1
    expect_failure(lambda: validate_config(invalid))
    invalid = json.loads(json.dumps(config))
    invalid["model"] = []
    expect_failure(lambda: validate_config(invalid))
    invalid = json.loads(json.dumps(config))
    invalid["near_field"]["component_columns"]["Ex"] = [4, 4]
    expect_failure(lambda: validate_config(invalid))

    stale = make_receipt("stale", config)
    stale["created_utc"] = (
        dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)
    ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    validate_receipt(stale, config)
    future = make_receipt("future", config)
    future["created_utc"] = (
        dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
    ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    expect_failure(lambda: validate_receipt(future, config))

    good_nfd = root / "good.nfd"
    good_nfd.write_text(nfd_text(), encoding="utf-8")
    parse_nfd_from_config(
        good_nfd,
        config,
        nfd_provenance(config, good_nfd),
    )
    bad_nfd = root / "bad_row.nfd"
    bad_nfd.write_text(nfd_text(bad_columns=True), encoding="utf-8")
    expect_failure(
        lambda: parse_nfd_from_config(
            bad_nfd,
            config,
            nfd_provenance(config, bad_nfd),
        )
    )
    empty_header = root / "empty_header.nfd"
    empty_header.write_text(
        "\n".join(nfd_text().splitlines()[2:]) + "\n", encoding="utf-8"
    )
    expect_failure(
        lambda: parse_nfd_from_config(
            empty_header,
            config,
            nfd_provenance(config, empty_header),
        )
    )
    wrong_frequency = root / "wrong_frequency.nfd"
    wrong_frequency.write_text(nfd_text(frequency=2.0), encoding="utf-8")
    expect_failure(
        lambda: parse_nfd_from_config(
            wrong_frequency,
            config,
            nfd_provenance(config, wrong_frequency),
        )
    )
    wrong_coordinate = root / "wrong_coordinate.nfd"
    wrong_coordinate.write_text(
        nfd_text().replace("1 0 2 ", "1.5 0 2 ", 1), encoding="utf-8"
    )
    expect_failure(
        lambda: parse_nfd_from_config(
            wrong_coordinate,
            config,
            nfd_provenance(config, wrong_coordinate),
        )
    )
    zero_nfd = root / "zero.nfd"
    zero_nfd.write_text(nfd_text(zero_ez=True), encoding="utf-8")
    expect_failure(
        lambda: parse_nfd_from_config(
            zero_nfd,
            config,
            nfd_provenance(config, zero_nfd),
        )
    )

    bypass = root / "bypass.py"
    bypass.write_text(
        'f = getattr(oDesign, "Analyze")\nf("Setup")\n', encoding="utf-8"
    )
    expect_failure(lambda: validate_script_static(bypass))
    alias = root / "alias.py"
    alias.write_text("f = oDesign.SolveSetup\nf('S')\n", encoding="utf-8")
    expect_failure(lambda: validate_script_static(alias))

    payload = Path(config["exports"]["payload_dir"]) / "payload.py"
    generate(config, payload)
    validate_script_static(payload, mode="model_payload")

    source_acf = Path(config["dso"]["target_acf"]["path"])
    backup_acf = Path(config["dso"]["rollback_acf"]["path"])
    fake = FakeDesktop(active_configuration="PublicDefault")
    configure(fake, config, True, source_acf)
    restore(fake, config, True, backup_acf)
    if fake.acf != backup_acf.read_bytes():
        raise AssertionError("DSO restore did not verify")
    if fake.active_configuration != "PublicDefault":
        raise AssertionError("DSO active configuration restore did not verify")
    expect_failure(lambda: configure(FakeDesktop(no_op=True), config, True, source_acf))

    value = synthesize([1 + 2j], [3 + 4j], hermitian=True)
    if value != (3 - 4j) * (1 + 2j):
        raise AssertionError("Hermitian synthesis mismatch")


def main() -> int:
    try:
        with tempfile.TemporaryDirectory(prefix="hfss_sbr_selfcheck_") as name:
            run_checks(Path(name))
    except Exception:
        traceback.print_exc()
        return 1
    print("SELFCHECK PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
