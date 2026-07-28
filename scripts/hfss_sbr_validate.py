"""Offline validation for configuration, receipts, scripts, and NFD evidence."""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any

from _common import (
    ContractError,
    RECEIPT_SCHEMA,
    config_binding,
    read_config,
    require_not_future_utc,
    sha256_file,
)
from hfss_sbr_nfd import parse_nfd_from_config
from hfss_sbr_csv import parse_csv_from_config
from hfss_sbr_source_contract import configured_scattered_source_contract

DYNAMIC_EXECUTION_PRIMITIVES = {
    "eval", "exec", "compile", "execfile",
}
REGISTRY_MUTATION_CALLS = {
    "SetRegistryString", "SetRegistryInt", "SetRegistryFromFile",
    "ImportRegistry",
}
DYNAMIC_IMPORT_CALLS = {
    "__import__", "import_module", "load_module", "load_source",
    "exec_module",
}
MODEL_FORBIDDEN = {
    "Solve", "SolveSetup", "Analyze", "AnalyzeAll", "Simulate",
    "SimulateAll", "SolveAllSetup", "AnalyzeAllNominal",
    "RunToolkit", "CloseProject", "DeleteProject",
    "Shutdown", "Quit", "QuitApplication",
} | DYNAMIC_EXECUTION_PRIMITIVES | REGISTRY_MUTATION_CALLS
STRICT_FORBIDDEN = MODEL_FORBIDDEN | {
    "Initialize", "InitializeNew", "Attach", "RunScript", "RunScriptAndExit",
    "Dispatch", "Popen", "system", "check_call", "check_output",
} | DYNAMIC_IMPORT_CALLS
REFLECTION_NAMES = {
    "globals", "locals", "vars", "__builtins__", "getattr", "setattr",
    "delattr", "hasattr", "dir",
}
REFLECTION_ATTRIBUTES = {
    "GetType", "GetMethod", "GetMethods", "GetProperty", "GetProperties",
    "Invoke", "InvokeMember",
}
SAFE_BUILTIN_CALLS = {
    "Exception", "RuntimeError", "ValueError",
    "abs", "all", "any", "bool", "complex", "dict", "enumerate", "float",
    "int", "len", "list", "max", "min", "open", "range", "round", "set",
    "str", "sum", "tuple", "zip",
}
STRICT_SAFE_IMPORTS = {"cmath", "hashlib", "json", "math"}
MODEL_SAFE_IMPORTS = STRICT_SAFE_IMPORTS | {"imp", "ScriptEnv", "System.IO"}
SOURCE_ADAPTER_POLICY = "hfss_sbr_agent/source_adapter_capabilities/v1"
SOURCE_ADAPTER_PURE_ATTRIBUTES = {
    # Pure-Python container/string helpers used to assemble AEDT argument
    # blocks. Privileged AEDT proxies are handled by receiver-specific rules.
    "append",
    "extend",
    "format",
    "join",
    "items",
    "keys",
    "values",
    "get",
    "copy",
    "lower",
    "upper",
    "strip",
    "replace",
    "startswith",
    "endswith",
}
SOURCE_ADAPTER_NAME_CALLS = {
    "Exception",
    "RuntimeError",
    "ValueError",
    "abs",
    "all",
    "any",
    "bool",
    "dict",
    "enumerate",
    "float",
    "int",
    "len",
    "list",
    "max",
    "min",
    "range",
    "round",
    "set",
    "str",
    "sum",
    "tuple",
    "zip",
}
SOURCE_ADAPTER_FORBIDDEN_ARGUMENT_OBJECTS = {"oDesktop", "oProject"}


def _is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


IRONPYTHON27_UNSUPPORTED_NODE_NAMES = {
    "AnnAssign",
    "AsyncFor",
    "AsyncFunctionDef",
    "AsyncWith",
    "Await",
    "FormattedValue",
    "JoinedStr",
    "Match",
    "MatMult",
    "NamedExpr",
    "Nonlocal",
    "Starred",
    "TryStar",
    "TypeAlias",
    "YieldFrom",
}


def _ironpython27_subset_violations(tree: ast.AST) -> list[str]:
    """Return conservative Python-3-only syntax found in a parsed tree.

    The host parser is CPython, so this is deliberately a deny-list subset
    check rather than a claim that IronPython 2.7 parsed the source.
    """
    violations: list[str] = []
    for node in ast.walk(tree):
        node_name = type(node).__name__
        line = getattr(node, "lineno", 0)
        if node_name in IRONPYTHON27_UNSUPPORTED_NODE_NAMES:
            violations.append("%s@%d" % (node_name, line))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.returns is not None:
                violations.append("function_return_annotation@%d" % line)
            if getattr(node, "type_params", None):
                violations.append("function_type_parameters@%d" % line)
        if isinstance(node, ast.arg) and node.annotation is not None:
            violations.append("argument_annotation_%s@%d" % (node.arg, line))
        if isinstance(node, ast.arguments):
            if getattr(node, "posonlyargs", []):
                violations.append("positional_only_arguments@%d" % line)
            if node.kwonlyargs:
                violations.append("keyword_only_arguments@%d" % line)
        if isinstance(node, ast.Raise) and node.cause is not None:
            violations.append("raise_from@%d" % line)
        if isinstance(node, ast.Dict) and any(
            key is None for key in node.keys
        ):
            violations.append("dict_unpacking@%d" % line)
        if isinstance(node, ast.ClassDef):
            if node.keywords:
                violations.append("class_keywords@%d" % line)
            if getattr(node, "type_params", None):
                violations.append("class_type_parameters@%d" % line)
        if isinstance(node, ast.comprehension) and node.is_async:
            violations.append("async_comprehension@%d" % line)
    return sorted(set(violations))


def validate_script_static(path: str | Path, mode: str = "strict") -> dict[str, Any]:
    """Apply a fail-closed AST policy before any external execution.

    This is defense in depth, not a Python sandbox.  It proves only that the
    reviewed source uses the small callable/import surface described here.
    Callers must still review the exact, hashed payload before AEDT executes it.
    """
    source_path = Path(path)
    try:
        source = source_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise ContractError("脚本无法静态解析: %s" % exc) from exc
    try:
        tree = ast.parse(source, filename=str(source_path))
    except SyntaxError as exc:
        raise ContractError(
            "脚本不满足保守 IronPython 2.7 语法子集: 主机解析失败: %s"
            % exc
        ) from exc
    if mode not in ("strict", "model_payload"):
        raise ContractError("静态验证 mode 仅允许 strict/model_payload")
    ironpython_violations = _ironpython27_subset_violations(tree)
    if ironpython_violations:
        raise ContractError(
            "脚本不满足保守 IronPython 2.7 语法子集: %s"
            % ", ".join(ironpython_violations)
        )
    forbidden = set(
        MODEL_FORBIDDEN if mode == "model_payload" else STRICT_FORBIDDEN
    )
    forbidden.update(
        {
            "__getattribute__", "system", "popen", "Popen", "check_call",
            "check_output",
        }
    )
    safe_imports = (
        MODEL_SAFE_IMPORTS if mode == "model_payload" else STRICT_SAFE_IMPORTS
    )
    violations: list[str] = []

    local_callables = {
        node.name
        for node in ast.walk(tree)
        if isinstance(
            node,
            (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
        )
    }
    imported_callables: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in safe_imports:
                    violations.append(
                        "unapproved_import_%s@%d" % (alias.name, node.lineno)
                    )
                if (
                    alias.asname in forbidden
                    or alias.asname in REFLECTION_NAMES
                    or (alias.asname is not None and _is_dunder(alias.asname))
                ):
                    violations.append(
                        "forbidden_import_alias_%s@%d" % (
                            alias.asname,
                            node.lineno,
                        )
                    )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module not in safe_imports or any(
                alias.name == "*" for alias in node.names
            ):
                violations.append(
                    "unapproved_import_%s@%d" % (module, node.lineno)
                )
            else:
                for alias in node.names:
                    bound_name = alias.asname or alias.name
                    if (
                        alias.name in forbidden
                        or alias.name in REFLECTION_NAMES
                        or _is_dunder(alias.name)
                        or bound_name in forbidden
                        or bound_name in REFLECTION_NAMES
                        or _is_dunder(bound_name)
                    ):
                        violations.append(
                            "forbidden_import_name_%s@%d" % (
                                bound_name,
                                node.lineno,
                            )
                        )
                    else:
                        imported_callables.add(bound_name)

    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            if (
                node.id in forbidden
                or node.id in REFLECTION_NAMES
                or _is_dunder(node.id)
                or (mode == "model_payload" and node.id == "open")
            ):
                violations.append(
                    "forbidden_reference_%s@%d" % (
                        node.id,
                        getattr(node, "lineno", 0),
                    )
                )
        elif isinstance(node, ast.Attribute):
            if (
                node.attr in forbidden
                or node.attr in REFLECTION_NAMES
                or node.attr in REFLECTION_ATTRIBUTES
                or _is_dunder(node.attr)
            ):
                violations.append(
                    "forbidden_reference_%s@%d" % (
                        node.attr,
                        getattr(node, "lineno", 0),
                    )
                )
        elif isinstance(node, ast.Lambda):
            violations.append(
                "lambda_callable@%d" % getattr(node, "lineno", 0)
            )

    allowed_name_calls = (
        SAFE_BUILTIN_CALLS | local_callables | imported_callables
    )
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            if node.func.id not in allowed_name_calls:
                violations.append(
                    "unknown_name_call_%s@%d" % (
                        node.func.id,
                        getattr(node, "lineno", 0),
                    )
                )
        elif isinstance(node.func, ast.Attribute):
            # Direct, statically named non-forbidden object-model calls are
            # permitted.  Attribute references were checked above.
            pass
        elif isinstance(node.func, ast.Call):
            violations.append(
                "call_return_callable@%d" % getattr(node, "lineno", 0)
            )
        elif isinstance(node.func, ast.Subscript):
            violations.append(
                "subscript_callable@%d" % getattr(node, "lineno", 0)
            )
        elif isinstance(node.func, ast.Lambda):
            violations.append(
                "lambda_callable@%d" % getattr(node, "lineno", 0)
            )
        else:
            violations.append(
                "unproven_callable_%s@%d" % (
                    type(node.func).__name__,
                    getattr(node, "lineno", 0),
                )
            )
    if violations:
        raise ContractError("脚本含禁用或不可静态证明安全的调用: %s" % ", ".join(sorted(set(violations))))
    return {
        "path": str(source_path.resolve()),
        "sha256": sha256_file(source_path),
        "mode": mode,
        "ast_pass": True,
        "ironpython27_subset_pass": True,
        "forbidden_calls": [],
    }


def validate_source_adapter(config: dict[str, Any]) -> dict[str, Any]:
    """Validate the exact, deliberately tiny source-adapter capability.

    The adapter is embedded into the generated IronPython execution unit.  Its
    module may therefore contain only an optional docstring and one synchronous
    ``create_source`` function.  This avoids module-import side effects and
    prevents helper indirection from bypassing the solve/registry safety gates.
    """
    adapter = config["model"]["source_adapter"]
    parameters = adapter["parameters"]
    declared_inputs = parameters.get("input_files")
    input_audits: list[dict[str, Any]] = []
    if declared_inputs is not None:
        if not isinstance(declared_inputs, dict) or not declared_inputs:
            raise ContractError(
                "source adapter parameters.input_files must be a non-empty object"
            )
        for role, entry in sorted(declared_inputs.items()):
            if (
                not isinstance(role, str)
                or not role.strip()
                or not isinstance(entry, dict)
                or set(entry) != {"path", "sha256"}
            ):
                raise ContractError(
                    "each source adapter input file requires role, path, and sha256"
                )
            raw_path = entry["path"]
            expected_hash = entry["sha256"]
            if (
                not isinstance(raw_path, str)
                or not Path(raw_path).is_absolute()
                or not isinstance(expected_hash, str)
                or not re.fullmatch(r"[0-9A-Fa-f]{64}", expected_hash)
            ):
                raise ContractError(
                    "source adapter input path/hash contract is invalid"
                )
            input_path = Path(raw_path).resolve()
            if (
                len(str(input_path))
                > int(config["validation"]["max_path_length"])
                or not input_path.is_file()
                or input_path.stat().st_size == 0
            ):
                raise ContractError(
                    "source adapter declared input is missing, empty, or too long"
                )
            actual_input_hash = sha256_file(input_path)
            if actual_input_hash != expected_hash.upper():
                raise ContractError(
                    "source adapter declared input SHA256 mismatch: %s" % role
                )
            input_audits.append(
                {
                    "role": role,
                    "path": str(input_path),
                    "sha256": actual_input_hash,
                    "size": input_path.stat().st_size,
                }
            )

    def _reject_unbound_path_keys(value: Any, *, inside_input: bool = False) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                lowered = str(key).lower()
                child_inside = inside_input or key == "input_files"
                if (
                    (lowered == "path" or lowered.endswith("_path"))
                    and not inside_input
                ):
                    raise ContractError(
                        "source adapter path parameters must be declared under "
                        "parameters.input_files with SHA256"
                    )
                _reject_unbound_path_keys(child, inside_input=child_inside)
        elif isinstance(value, list):
            for child in value:
                _reject_unbound_path_keys(child, inside_input=inside_input)

    _reject_unbound_path_keys(parameters)
    scattered_source_contract = configured_scattered_source_contract(
        config,
        required=False,
    )
    path = Path(adapter["adapter_path"]).resolve()
    if not path.is_file() or path.suffix.lower() != ".py":
        raise ContractError("source adapter must be an existing .py file")
    if path.stem != adapter["module"].split(".")[-1]:
        raise ContractError("source adapter filename and module do not match")
    actual_hash = sha256_file(path)
    if actual_hash != adapter["sha256"].upper():
        raise ContractError("source adapter SHA256 mismatch")
    static = validate_script_static(path, mode="strict")
    try:
        adapter_tree = ast.parse(
            path.read_text(encoding="utf-8-sig"),
            filename=str(path),
        )
    except (OSError, UnicodeError, SyntaxError) as exc:
        raise ContractError("source adapter cannot be parsed") from exc

    function_name = adapter["function"]
    if function_name != "create_source":
        raise ContractError("source adapter entry must be create_source")
    definitions: list[ast.FunctionDef] = []
    for index, node in enumerate(adapter_tree.body):
        is_docstring = (
            index == 0
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
        if is_docstring:
            continue
        if isinstance(node, ast.FunctionDef) and node.name == function_name:
            definitions.append(node)
            continue
        raise ContractError(
            "source adapter top level permits only a docstring and one "
            "create_source function; imports, helpers, classes, and executable "
            "statements are forbidden"
        )
    if len(definitions) != 1:
        raise ContractError(
            "source adapter must define exactly one synchronous create_source"
        )
    definition = definitions[0]
    arguments = definition.args
    positional = list(arguments.posonlyargs) + list(arguments.args)
    expected_arguments = ["oDesktop", "oProject", "oDesign", "parameters"]
    signature_is_exact = (
        not arguments.posonlyargs
        and [argument.arg for argument in positional] == expected_arguments
        and not arguments.defaults
        and arguments.vararg is None
        and not arguments.kwonlyargs
        and not arguments.kw_defaults
        and arguments.kwarg is None
        and not definition.decorator_list
        and definition.returns is None
        and all(argument.annotation is None for argument in positional)
    )
    if not signature_is_exact:
        raise ContractError(
            "source adapter signature must be exactly "
            "create_source(oDesktop, oProject, oDesign, parameters)"
        )

    editor_names: set[str] = set()
    solution_names: set[str] = set()
    for node in ast.walk(definition):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        value = node.value
        if (
            not isinstance(target, ast.Name)
            or not isinstance(value, ast.Call)
            or not isinstance(value.func, ast.Attribute)
            or not isinstance(value.func.value, ast.Name)
            or value.func.value.id != "oDesign"
            or len(value.args) != 1
            or value.keywords
            or not isinstance(value.args[0], ast.Constant)
        ):
            continue
        if (
            value.func.attr == "SetActiveEditor"
            and value.args[0].value == "3D Modeler"
        ):
            editor_names.add(target.id)
        elif (
            value.func.attr == "GetModule"
            and value.args[0].value == "Solutions"
        ):
            solution_names.add(target.id)

    direct_call_attributes = {
        id(node.func)
        for node in ast.walk(adapter_tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    locally_bound_names = set(expected_arguments)
    for node in ast.walk(definition):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            locally_bound_names.add(node.id)
    violations: list[str] = []
    for node in ast.walk(adapter_tree):
        line = getattr(node, "lineno", 0)
        if (
            isinstance(node, ast.Name)
            and isinstance(node.ctx, ast.Store)
            and node.id in SOURCE_ADAPTER_NAME_CALLS
        ):
            violations.append(
                "builtin_shadow_%s@%d" % (node.id, line)
            )
        elif (
            isinstance(node, ast.ExceptHandler)
            and isinstance(node.name, str)
            and node.name in SOURCE_ADAPTER_NAME_CALLS
        ):
            violations.append(
                "builtin_shadow_%s@%d" % (node.name, line)
            )
        if (
            isinstance(node, ast.Name)
            and isinstance(node.ctx, ast.Load)
            and node.id in SOURCE_ADAPTER_FORBIDDEN_ARGUMENT_OBJECTS
        ):
            violations.append("forbidden_object_%s@%d" % (node.id, line))
        elif isinstance(node, ast.Name) and node.id == "open":
            violations.append("file_io_open@%d" % line)
        elif (
            isinstance(node, ast.Name)
            and isinstance(node.ctx, ast.Load)
            and node.id not in locally_bound_names
            and node.id not in SOURCE_ADAPTER_NAME_CALLS
        ):
            violations.append(
                "unproven_name_load_%s@%d" % (node.id, line)
            )
        elif isinstance(node, ast.FunctionDef) and node is not definition:
            violations.append("nested_function@%d" % line)
        elif isinstance(
            node,
            (
                ast.Import,
                ast.ImportFrom,
                ast.ClassDef,
                ast.AsyncFunctionDef,
                ast.Lambda,
                ast.Global,
                ast.Nonlocal,
                ast.Yield,
                ast.YieldFrom,
                ast.Await,
            ),
        ):
            violations.append(
                "unapproved_node_%s@%d" % (type(node).__name__, line)
            )
        elif isinstance(node, ast.Attribute) and id(node) not in direct_call_attributes:
            violations.append(
                "unapproved_attribute_reference_%s@%d" % (node.attr, line)
            )
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                if node.func.id not in SOURCE_ADAPTER_NAME_CALLS:
                    violations.append(
                        "unapproved_name_call_%s@%d" % (node.func.id, line)
                    )
                continue
            if not isinstance(node.func, ast.Attribute):
                violations.append(
                    "unapproved_callable_%s@%d"
                    % (type(node.func).__name__, line)
                )
                continue
            receiver = node.func.value
            method = node.func.attr
            if isinstance(receiver, ast.Name) and receiver.id == "oDesign":
                if method == "SetActiveEditor":
                    expected_argument = "3D Modeler"
                elif method == "GetModule":
                    expected_argument = "Solutions"
                else:
                    violations.append(
                        "unapproved_oDesign_method_%s@%d" % (method, line)
                    )
                    continue
                if (
                    len(node.args) != 1
                    or node.keywords
                    or not isinstance(node.args[0], ast.Constant)
                    or node.args[0].value != expected_argument
                ):
                    violations.append(
                        "invalid_%s_argument@%d" % (method, line)
                    )
            elif isinstance(receiver, ast.Name) and receiver.id in editor_names:
                if method != "InsertNativeComponent":
                    violations.append(
                        "unapproved_editor_method_%s@%d" % (method, line)
                    )
            elif (
                isinstance(receiver, ast.Name)
                and receiver.id in solution_names
            ):
                if method != "EditSources":
                    violations.append(
                        "unapproved_solutions_method_%s@%d" % (method, line)
                    )
            elif method not in SOURCE_ADAPTER_PURE_ATTRIBUTES:
                violations.append(
                    "unapproved_attribute_call_%s@%d" % (method, line)
                )
    if violations:
        raise ContractError(
            "source adapter exceeds the dedicated capability allowlist: %s"
            % ", ".join(sorted(set(violations)))
        )
    return {
        "path": str(path),
        "sha256": actual_hash,
        "module": adapter["module"],
        "function": adapter["function"],
        "strict_ast": static["ast_pass"],
        "ironpython27_subset_pass": static["ironpython27_subset_pass"],
        "capability_policy": SOURCE_ADAPTER_POLICY,
        "capability_allowlist_pass": True,
        "embedded_in_execution_unit": True,
        "declared_input_files": input_audits,
        "scattered_field_source_contract": scattered_source_contract,
    }


def validate_receipt(
    receipt: dict[str, Any],
    config: dict[str, Any],
    *,
    kind: str | None = None,
) -> bool:
    if not isinstance(receipt, dict) or receipt.get("schema_version") != RECEIPT_SCHEMA:
        raise ContractError("旧回执或 schema_version 不受支持")
    require_not_future_utc(receipt.get("created_utc"))
    if receipt.get("binding") != config_binding(config):
        raise ContractError("receipt profile/run/project binding mismatch")
    if kind is not None and receipt.get("kind") != kind:
        raise ContractError("回执 kind 不匹配")
    return True


def read_receipt(path: str | Path) -> dict[str, Any]:
    source = Path(path)
    try:
        value = json.loads(source.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError("回执无法读取: %s" % exc) from exc
    if not isinstance(value, dict):
        raise ContractError("回执根节点必须是对象")
    return value


def validate(
    *,
    config_path: str | Path,
    receipt_paths: list[str] | None = None,
    nfd_paths: list[str] | None = None,
    nfd_evidence_paths: list[str] | None = None,
    csv_paths: list[str] | None = None,
    csv_evidence_paths: list[str] | None = None,
    script_paths: list[str] | None = None,
    script_mode: str = "strict",
) -> dict[str, Any]:
    config = read_config(config_path)
    result: dict[str, Any] = {
        "config_schema": config["schema"],
        "config_pass": True,
    }
    result["source_adapter"] = validate_source_adapter(config)
    receipts = []
    for path in receipt_paths or []:
        value = read_receipt(path)
        validate_receipt(value, config)
        receipts.append({"path": str(Path(path).resolve()), "sha256": sha256_file(path)})
    result["receipts"] = receipts
    selected_nfd = nfd_paths or []
    selected_evidence = nfd_evidence_paths or []
    if len(selected_nfd) != len(selected_evidence):
        raise ContractError(
            "each profile-scoped NFD requires one provenance evidence input"
        )
    result["nfd"] = [
        parse_nfd_from_config(path, config, evidence)
        for path, evidence in zip(selected_nfd, selected_evidence)
    ]
    selected_csv = csv_paths or []
    selected_csv_evidence = csv_evidence_paths or []
    if len(selected_csv) != len(selected_csv_evidence):
        raise ContractError(
            "each historical CSV requires one provenance evidence input"
        )
    result["csv"] = [
        parse_csv_from_config(path, config, evidence)
        for path, evidence in zip(selected_csv, selected_csv_evidence)
    ]
    result["scripts"] = [
        validate_script_static(path, mode=script_mode)
        for path in (script_paths or [])
    ]
    return result
