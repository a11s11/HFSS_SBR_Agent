"""Generate a reviewable IronPython 2.7 AEDT modeling payload; never execute it."""
from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any

from _common import (
    ContractError,
    PROFILE_2023,
    PROFILE_2026,
    atomic_json,
    atomic_text,
    canonical_json_hash,
    config_binding,
    make_receipt,
    resolve_output,
    sha256_bytes,
    sha256_file,
)
from example_rotating_plate_builder import model_parameters
from hfss_sbr_profiles import load_profile_sbr_contract


PAYLOAD_SCHEMA = "hfss_sbr_agent/ironpython_payload/v1"
FROZEN_CONTRACT_SCHEMA = "hfss_sbr_agent/hfss2026_1_sbr_contract/v1"
FROZEN_CONTRACT_PROVENANCE = (
    "sanitized from locally validated HFSS 2026.1 builder"
)
FROZEN_CONTRACT_SHA256 = (
    "34A78FBBB3CFE97BD8C4E1D372C5872BD36EC1146C464A7185F81B0870726661"
)
FROZEN_CONTRACT_PATH = Path(__file__).with_name(
    "hfss2026_1_sbr_contract.json"
)
FROZEN_CONTRACT_SHA_PATH = Path(__file__).with_name(
    "hfss2026_1_sbr_contract.sha256"
)
MODEL_FINGERPRINT_VARIABLE = "hfss_sbr_agent_contract_fingerprint"
_CONTRACT_METHODS = {
    "near_field_line": "RadField.InsertNearFieldLineSetup",
    "sbr_setup": "AnalysisSetup.InsertSetup",
    "sbr_wedge_settings": "BoundarySetup.SetSBRWedgeSettings",
    "optimetrics": "Optimetrics.InsertSetup",
}
_PLACEHOLDER_TYPES = {
    "name_string", "string", "decimal_string", "unit_string",
    "float", "int", "bool", "string_list",
}


def load_frozen_contract(profile_id: str = PROFILE_2026) -> dict[str, Any]:
    fixture = load_profile_sbr_contract(profile_id)["document"]
    product_version = (
        "2023.1" if profile_id == PROFILE_2023 else "2026.1"
    )
    if (
        fixture.get("schema_version")
        != "hfss_sbr_agent/hfss%s_sbr_contract/v1"
        % product_version.replace(".", "_")
        or fixture.get("toolchain") != "HFSS " + product_version
    ):
        raise ContractError("HFSS frozen API fixture metadata drift")
    contracts = fixture.get("contracts")
    if not isinstance(contracts, dict) or set(contracts) != set(
        _CONTRACT_METHODS
    ):
        raise ContractError("HFSS 2026.1 冻结 API fixture 合同集合漂移")
    for name, method in _CONTRACT_METHODS.items():
        entry = contracts[name]
        if (
            not isinstance(entry, dict)
            or set(entry) != {"method", "positional_args"}
            or entry["method"] != method
            or not isinstance(entry["positional_args"], list)
        ):
            raise ContractError("冻结 API fixture 方法或参数结构漂移: %s" % name)
    for node in _walk_contract(fixture["contracts"]):
        if isinstance(node, dict) and "$placeholder" in node:
            if (
                set(node) != {"$placeholder", "value_type"}
                or node["value_type"] not in _PLACEHOLDER_TYPES
            ):
                raise ContractError("冻结 API fixture 占位符类型漂移")
    return fixture


def _walk_contract(value: Any):
    yield value
    if isinstance(value, list):
        for item in value:
            for child in _walk_contract(item):
                yield child
    elif isinstance(value, dict):
        for item in value.values():
            for child in _walk_contract(item):
                yield child


def _placeholder_values(config: dict[str, Any]) -> dict[str, Any]:
    near = config["near_field"]
    sbr = config["sbr"]
    opt = config["optimetrics"]
    units = config["model"]["units"]
    return {
        "near_field.name": "NAME:" + near["name"],
        "near_field.name_plain": near["name"],
        "near_field.line_object": "NearFieldLine",
        "near_field.points": str(int(near["points"])),
        "sbr.setup_name": "NAME:" + sbr["setup_name"],
        "sbr.ray_density_per_wavelength": float(
            sbr["ray_density_per_wavelength"]
        ),
        "sbr.max_number_of_bounces": int(sbr["max_number_of_bounces"]),
        "sbr.ptd_simulation_settings": sbr["ptd_simulation_settings"],
        "sbr.ptd_edge_density": int(sbr["ptd_edge_density"]),
        "sbr.frequency": str(sbr["frequency_hz"]) + "Hz",
        "sbr.frequency_step": "1Hz",
        "sbr.max_wedge_angle": str(sbr["max_wedge_angle_deg"]) + "deg",
        "sbr.include_sheet_edges": bool(sbr["include_sheet_edges"]),
        "sbr.source_x": float(sbr["source_filter_center"][0]),
        "sbr.source_y": float(sbr["source_filter_center"][1]),
        "sbr.source_z": float(sbr["source_filter_center"][2]),
        "sbr.source_distance": str(sbr["source_filter_radius"]) + units,
        "optimetrics.setup_name": "NAME:" + opt["setup_name"],
        "optimetrics.variable_assignment": opt["variable"] + ":=",
        "optimetrics.initial_value": (
            str(config["target"]["initial_angle_deg"]) + "deg"
        ),
        "optimetrics.sim_setups": [sbr["setup_name"]],
        "optimetrics.variable": opt["variable"],
        "optimetrics.data": "LIN %sdeg %sdeg %sdeg" % (
            opt["start_deg"], opt["stop_deg"], opt["step_deg"]
        ),
    }


def _type_matches(value: Any, value_type: str) -> bool:
    if value_type == "bool":
        return type(value) is bool
    if value_type == "int":
        return type(value) is int
    if value_type == "float":
        return type(value) is float
    if value_type == "string_list":
        return (
            isinstance(value, list)
            and all(isinstance(item, str) for item in value)
        )
    if value_type in {
        "name_string", "string", "decimal_string", "unit_string"
    }:
        return isinstance(value, str)
    return False


def _resolve_contract_node(node: Any, values: dict[str, Any]) -> Any:
    if isinstance(node, list):
        return [_resolve_contract_node(item, values) for item in node]
    if isinstance(node, dict) and "$placeholder" in node:
        key = node["$placeholder"]
        if key not in values:
            raise ContractError("冻结 API fixture 含未知占位符: %s" % key)
        value = values[key]
        if not _type_matches(value, node["value_type"]):
            raise ContractError("冻结 API fixture 占位符类型不匹配: %s" % key)
        return value
    if isinstance(node, dict):
        return {
            key: _resolve_contract_node(value, values)
            for key, value in node.items()
        }
    return node


def resolve_api_contract(config: dict[str, Any]) -> dict[str, list[Any]]:
    fixture = load_frozen_contract(config["toolchain"]["profile_id"])
    values = _placeholder_values(config)
    return {
        name: _resolve_contract_node(entry["positional_args"], values)
        for name, entry in fixture["contracts"].items()
    }


def model_contract_fingerprint(config: dict[str, Any]) -> str:
    """Bind the persisted model to the deterministic public build contract."""
    return canonical_json_hash(
        {
            "config_semantic_sha256": config_binding(config)[
                "config_semantic_sha256"
            ],
            "frozen_contract_sha256": load_profile_sbr_contract(
                config["toolchain"]["profile_id"]
            )["sha256"],
            "payload_schema": PAYLOAD_SCHEMA,
            "source_adapter_sha256": config["model"]["source_adapter"][
                "sha256"
            ].upper(),
        }
    )


def _payload_source(
    parameters: dict[str, Any],
    adapter_source: str,
    profile_id: str,
) -> str:
    # Preserve the frozen fixture's contract order; nested AEDT arrays are
    # order-sensitive and must not be re-sorted during payload serialization.
    encoded = json.dumps(parameters, ensure_ascii=True, sort_keys=False)
    template = r'''# -*- coding: utf-8 -*-
"""Generated HFSS __PRODUCT_VERSION__ SBR+ modeling payload.

This payload creates and saves a model.  It intentionally contains no solve,
analyze, shutdown, or application-quit operation.
"""
import json
import ScriptEnv
import System.IO

PAYLOAD_SCHEMA = "hfss_sbr_agent/ironpython_payload/v1"
P = json.loads(__PAYLOAD_JSON__)


def q(value):
    return str(value) + P["units"]


def vector(values):
    return [q(values[0]), q(values[1]), q(values[2])]

__SOURCE_ADAPTER_CODE__

ScriptEnv.Initialize("Ansoft.ElectronicsDesktop")
project_path = P["project_path"]
results_path = project_path + "results"
if (
    System.IO.File.Exists(project_path)
    or System.IO.Directory.Exists(results_path)
):
    raise RuntimeError(
        "Refusing to overwrite an existing AEDT project or results directory"
    )
oDesktop.NewProject()
oProject = oDesktop.GetActiveProject()
oProject.SaveAs(P["project_path"], False)
__NEW_DESIGN_CONTRACT__
oEditor = oDesign.SetActiveEditor("3D Modeler")
oEditor.SetModelUnits([
    "NAME:Units Parameter",
    "Units:=", P["units"],
    "Rescale:=", False
])

angle_name = P["target"]["angle_variable"]
oDesign.ChangeProperty([
    "NAME:AllTabs",
    [
        "NAME:LocalVariableTab",
        ["NAME:PropServers", "LocalVariables"],
        [
            "NAME:NewProps",
            [
                "NAME:" + angle_name,
                "PropType:=", "VariableProp",
                "UserDef:=", True,
                "Value:=", str(P["target"]["initial_angle_deg"]) + "deg"
            ]
        ]
    ]
])

fingerprint = P["model_fingerprint"]
oDesign.ChangeProperty([
    "NAME:AllTabs",
    [
        "NAME:LocalVariableTab",
        ["NAME:PropServers", "LocalVariables"],
        [
            "NAME:NewProps",
            [
                "NAME:" + fingerprint["variable"],
                "PropType:=", "VariableProp",
                "UserDef:=", True,
                "Value:=", "\"" + fingerprint["sha256"] + "\""
            ]
        ]
    ]
])

plate = P["plate"]
center = plate["center"]
half_width = plate["width"] / 2.0
half_height = plate["height"] / 2.0
x_minus = q(center[0]) + "-" + q(half_width) + "*sin(" + angle_name + ")"
x_plus = q(center[0]) + "+" + q(half_width) + "*sin(" + angle_name + ")"
y_plus = q(center[1]) + "+" + q(half_width) + "*cos(" + angle_name + ")"
y_minus = q(center[1]) + "-" + q(half_width) + "*cos(" + angle_name + ")"
z_minus = q(center[2] - half_height)
z_plus = q(center[2] + half_height)
oEditor.CreatePolyline([
    "NAME:PolylineParameters",
    "IsPolylineCovered:=", True,
    "IsPolylineClosed:=", True,
    [
        "NAME:PolylinePoints",
        ["NAME:PLPoint", "X:=", x_minus, "Y:=", y_plus, "Z:=", z_minus],
        ["NAME:PLPoint", "X:=", x_plus, "Y:=", y_minus, "Z:=", z_minus],
        ["NAME:PLPoint", "X:=", x_plus, "Y:=", y_minus, "Z:=", z_plus],
        ["NAME:PLPoint", "X:=", x_minus, "Y:=", y_plus, "Z:=", z_plus]
    ],
    [
        "NAME:PolylineSegments",
        ["NAME:PLSegment", "SegmentType:=", "Line", "StartIndex:=", 0, "NoOfPoints:=", 2],
        ["NAME:PLSegment", "SegmentType:=", "Line", "StartIndex:=", 1, "NoOfPoints:=", 2],
        ["NAME:PLSegment", "SegmentType:=", "Line", "StartIndex:=", 2, "NoOfPoints:=", 2],
        ["NAME:PLSegment", "SegmentType:=", "Line", "StartIndex:=", 3, "NoOfPoints:=", 2]
    ],
    [
        "NAME:PolylineXSection",
        "XSectionType:=", "None",
        "XSectionOrient:=", "Auto",
        "XSectionWidth:=", q(0),
        "XSectionTopWidth:=", q(0),
        "XSectionHeight:=", q(0),
        "XSectionNumSegments:=", "0",
        "XSectionBendType:=", "Corner"
    ]
], [
    "NAME:Attributes",
    "Name:=", "RotatingFinitePECPlate",
    "Flags:=", "",
    "Color:=", "(160 160 180)",
    "Transparency:=", 0,
    "PartCoordinateSystem:=", "Global",
    "UDMId:=", "",
    "MaterialValue:=", "\"pec\"",
    "SurfaceMaterialValue:=", "\"\"",
    "SolveInside:=", False,
    "ShellElement:=", False,
    "ShellElementThickness:=", "0mm",
    "IsMaterialEditable:=", True,
    "UseMaterialAppearance:=", False,
    "IsLightweight:=", False
])

oBoundary = oDesign.GetModule("BoundarySetup")
oBoundary.AssignPerfectE([
    "NAME:PlatePEC",
    "Objects:=", ["RotatingFinitePECPlate"],
    "InfGroundPlane:=", False
])

ground = P["ground"]
if ground["enabled"]:
    ground_center = ground["center"]
    oEditor.CreateRectangle([
        "NAME:RectangleParameters",
        "IsCovered:=", True,
        "XStart:=", q(ground_center[0] - ground["width"] / 2.0),
        "YStart:=", q(ground_center[1] - ground["height"] / 2.0),
        "ZStart:=", q(ground_center[2]),
        "Width:=", q(ground["width"]),
        "Height:=", q(ground["height"]),
        "WhichAxis:=", "Z"
    ], [
        "NAME:Attributes",
        "Name:=", "FinitePECground",
        "Flags:=", "",
        "Color:=", "(120 120 120)",
        "Transparency:=", 0,
        "PartCoordinateSystem:=", "Global",
        "UDMId:=", "",
        "MaterialValue:=", "\"pec\"",
        "SurfaceMaterialValue:=", "\"\"",
        "SolveInside:=", False,
        "ShellElement:=", False,
        "ShellElementThickness:=", "0mm",
        "IsMaterialEditable:=", True,
        "UseMaterialAppearance:=", False,
        "IsLightweight:=", False
    ])
    oBoundary.AssignPerfectE([
        "NAME:FiniteGroundPEC",
        "Objects:=", ["FinitePECground"],
        "InfGroundPlane:=", False
    ])

near = P["near_field"]
oEditor.CreatePolyline([
    "NAME:PolylineParameters",
    "IsPolylineCovered:=", False,
    "IsPolylineClosed:=", False,
    [
        "NAME:PolylinePoints",
        ["NAME:PLPoint", "X:=", q(near["line_start"][0]), "Y:=", q(near["line_start"][1]), "Z:=", q(near["line_start"][2])],
        ["NAME:PLPoint", "X:=", q(near["line_stop"][0]), "Y:=", q(near["line_stop"][1]), "Z:=", q(near["line_stop"][2])]
    ],
    [
        "NAME:PolylineSegments",
        ["NAME:PLSegment", "SegmentType:=", "Line", "StartIndex:=", 0, "NoOfPoints:=", 2]
    ],
    [
        "NAME:PolylineXSection",
        "XSectionType:=", "None",
        "XSectionOrient:=", "Auto",
        "XSectionWidth:=", "0mm",
        "XSectionTopWidth:=", "0mm",
        "XSectionHeight:=", "0mm",
        "XSectionNumSegments:=", "0",
        "XSectionBendType:=", "Corner"
    ]
], [
    "NAME:Attributes",
    "Name:=", "NearFieldLine",
    "Flags:=", "NonModel#",
    "Color:=", "(0 255 255)",
    "Transparency:=", 0,
    "PartCoordinateSystem:=", "Global",
    "UDMId:=", "",
    "MaterialValue:=", "\"vacuum\"",
    "SurfaceMaterialValue:=", "\"\"",
    "SolveInside:=", True,
    "ShellElement:=", False,
    "ShellElementThickness:=", "0mm",
    "IsMaterialEditable:=", True,
    "UseMaterialAppearance:=", False,
    "IsLightweight:=", False
])
oRadField = oDesign.GetModule("RadField")
oRadField.InsertNearFieldLineSetup(
    P["api_contract"]["near_field_line"][0]
)

sbr = P["sbr"]
oAnalysis = oDesign.GetModule("AnalysisSetup")
oAnalysis.InsertSetup(
    P["api_contract"]["sbr_setup"][0],
    P["api_contract"]["sbr_setup"][1]
)
oBoundary.SetSBRWedgeSettings(
    P["api_contract"]["sbr_wedge_settings"][0]
)

opt = P["optimetrics"]
oOptimetrics = oDesign.GetModule("Optimetrics")
oOptimetrics.InsertSetup(
    P["api_contract"]["optimetrics"][0],
    P["api_contract"]["optimetrics"][1]
)
optimetrics_child = oDesign.GetChildObject(
    "Optimetrics"
).GetChildObject(opt["setup_name"])
if not bool(optimetrics_child.GetPropValue("SaveFields")):
    optimetrics_child.SetPropValue("SaveFields", True)
if not bool(optimetrics_child.GetPropValue("SaveFields")):
    raise RuntimeError("AEDT did not retain Optimetrics SaveFields=true")

create_source(
    oDesktop,
    oProject,
    oDesign,
    P["source_adapter"]["parameters"]
)

oProject.Save()
ScriptEnv.Release()
'''
    rendered = (
        template.replace("__PAYLOAD_JSON__", repr(encoded))
        .replace("__SOURCE_ADAPTER_CODE__", adapter_source.rstrip())
        .replace(
            "__NEW_DESIGN_CONTRACT__",
            _new_design_source(profile_id),
        )
        .replace(
            "__PRODUCT_VERSION__",
            "2023.1" if profile_id == PROFILE_2023 else "2026.1",
        )
    )
    initialize = 'ScriptEnv.Initialize("Ansoft.ElectronicsDesktop")\n'
    release = "\nScriptEnv.Release()\n"
    try:
        prefix, remainder = rendered.split(initialize, 1)
        model_body, suffix = remainder.rsplit(release, 1)
    except ValueError as exc:
        raise ContractError("IronPython 载荷生命周期标记缺失或重复") from exc
    if not model_body.strip():
        raise ContractError("IronPython 载荷建模主体为空")
    guarded = (
        initialize
        + "try:\n"
        + textwrap.indent(model_body.rstrip() + "\n", "    ")
        + "finally:\n"
        + "    ScriptEnv.Release()\n"
    )
    return prefix + guarded + suffix


def _new_design_source(profile_id: str) -> str:
    design = load_profile_sbr_contract(profile_id)["document"]["new_design"]
    if profile_id == PROFILE_2023:
        expected = [
            "HFSS",
            {"$placeholder": "model.design_name"},
            "SBR+",
            "",
        ]
        if (
            design.get("insert_design", {}).get("positional_args")
            != expected
            or design.get("set_solution_type") is not None
        ):
            raise ContractError("HFSS 2023.1 new-design contract drift")
        return (
            'oProject.InsertDesign("HFSS", P["design_name"], "SBR+", "")\n'
            'oDesign = oProject.SetActiveDesign(P["design_name"])'
        )
    if profile_id == PROFILE_2026:
        expected = [
            "HFSS",
            {"$placeholder": "model.design_name"},
            "DrivenModal",
            "",
        ]
        solution = design.get("set_solution_type")
        if (
            design.get("insert_design", {}).get("positional_args")
            != expected
            or not isinstance(solution, dict)
            or solution.get("positional_args")
            != [
                "SBR+",
                ["NAME:Options", "EnableAutoOpen:=", False],
            ]
        ):
            raise ContractError("HFSS 2026.1 new-design contract drift")
        return (
            'oProject.InsertDesign("HFSS", P["design_name"], '
            '"DrivenModal", "")\n'
            'oDesign = oProject.SetActiveDesign(P["design_name"])\n'
            'oDesign.SetSolutionType(\n'
            '    "SBR+",\n'
            '    ["NAME:Options", "EnableAutoOpen:=", False]\n'
            ')'
        )
    raise ContractError("unsupported exact HFSS profile: %s" % profile_id)


def render_payload(config: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Deterministically render the only payload accepted by live execution."""
    from hfss_sbr_validate import validate_script_static, validate_source_adapter

    adapter_audit = validate_source_adapter(config)
    adapter_path = Path(adapter_audit["path"])
    try:
        adapter_bytes = adapter_path.read_bytes()
        embedded_adapter_sha256 = sha256_bytes(adapter_bytes)
        adapter_source = adapter_bytes.decode("utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise ContractError(
            "source adapter could not be read for embedding"
        ) from exc
    if embedded_adapter_sha256 != adapter_audit["sha256"]:
        raise ContractError(
            "source adapter changed between validation and embedding"
        )
    adapter_audit = dict(adapter_audit)
    adapter_audit["embedded_sha256"] = embedded_adapter_sha256
    parameters = model_parameters(config)
    parameters["model_fingerprint"] = {
        "variable": MODEL_FINGERPRINT_VARIABLE,
        "sha256": model_contract_fingerprint(config),
    }
    parameters["api_contract"] = resolve_api_contract(config)
    source = _payload_source(
        parameters,
        adapter_source,
        config["toolchain"]["profile_id"],
    )
    try:
        compile(source, "<deterministic_hfss_payload>", "exec")
    except SyntaxError as exc:
        raise ContractError("生成的 IronPython 载荷无法静态解析: %s" % exc) from exc
    # The in-memory source is checked through the same AST policy after writing
    # by ``generate``. Live requests additionally compare exact UTF-8 bytes
    # against a fresh call to this deterministic renderer.
    return source, adapter_audit


def generate(
    config: dict[str, Any],
    output: str | Path,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Atomically write a model-building payload and immutable receipt."""
    from hfss_sbr_validate import validate_script_static

    max_length = config["validation"]["max_path_length"]
    if overwrite:
        raise ContractError("安全发布模式不支持覆盖已有建模载荷")
    target = resolve_output(output, overwrite=False, max_len=max_length)
    payload_root = Path(config["exports"]["payload_dir"]).resolve()
    try:
        target.relative_to(payload_root)
    except ValueError as exc:
        raise ContractError("build 输出必须位于 exports.payload_dir 内") from exc
    if Path(config["project_path"]).resolve().exists():
        raise ContractError("project_path 已存在，生成载荷将造成工程碰撞")
    receipt_path = resolve_output(
        str(target) + ".receipt.json", overwrite=False, max_len=max_length
    )
    source, adapter_audit = render_payload(config)
    result = make_receipt(
        "build_payload",
        config,
        payload_schema=PAYLOAD_SCHEMA,
        payload_path=str(target),
        payload_sha256=sha256_bytes(source.encode("utf-8")),
        state="generated_not_executed",
        executed=False,
        source_adapter=adapter_audit,
        frozen_contract_sha256=load_profile_sbr_contract(
            config["toolchain"]["profile_id"]
        )["sha256"],
        model_contract_fingerprint=model_contract_fingerprint(config),
        model_fingerprint_variable=MODEL_FINGERPRINT_VARIABLE,
    )
    try:
        atomic_text(target, source)
        validate_script_static(target, mode="model_payload")
        if sha256_file(target) != result["payload_sha256"]:
            raise ContractError("建模载荷落盘后 SHA256 不一致")
        atomic_json(receipt_path, result)
    except Exception:
        # Both targets were proven absent above; remove only the file created by
        # this failed bundle so callers never observe a payload without receipt.
        if target.exists() and not receipt_path.exists():
            target.unlink()
        raise
    return result
