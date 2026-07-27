"""Create explicitly non-operational, redacted copies of local CLI artifacts."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from _common import ContractError, canonical_json_hash, sha256_bytes

SHAREABLE_RECEIPT_SCHEMA = "hfss_sbr_agent/shareable_receipt/v1"

_CONSTANT_REDACTIONS = {
    "pid": "process-id",
    "process_id": "process-id",
    "desktop_pid": "process-id",
    "port": "local-port",
    "local_port": "local-port",
    "endpoint_port": "local-port",
    "desktopplugin_endpoint_port": "local-port",
    "grpc_port": "local-port",
    "native_grpc_port": "local-port",
    "session": "session-id",
    "session_id": "session-id",
    "user": "user",
    "username": "user",
    "owner": "user",
    "owner_name": "user",
    "process_owner": "user",
    "computer_name": "machine-name",
    "machine_name": "machine-name",
    "hostname": "machine-name",
    "project_name": "project-name",
    "design_name": "design-name",
    "run_id": "run-id",
    "creation_time": "process-creation-time",
    "desktop_configuration": "desktop-configuration",
    "active_configuration": "active-configuration",
    "target_active_configuration": "active-configuration",
    "before_active_configuration": "active-configuration",
    "desired_active_configuration": "active-configuration",
    "after_active_configuration": "active-configuration",
    "restore_active_configuration": "active-configuration",
    "module": "adapter-module",
    "function": "adapter-function",
}
_HIGH_RISK_TEXT_KEYS = {
    "command",
    "command_line",
    "diagnostic",
    "diagnostics",
    "environment",
    "error",
    "error_message",
    "license",
    "log",
    "message",
    "stderr",
    "stdout",
    "traceback",
}
_DERIVED_TEXT_KEYS = {
    "user",
    "username",
    "owner",
    "owner_name",
    "process_owner",
    "computer_name",
    "machine_name",
    "hostname",
    "project_name",
    "design_name",
    "desktop_configuration",
    "active_configuration",
    "target_active_configuration",
    "before_active_configuration",
    "desired_active_configuration",
    "after_active_configuration",
    "restore_active_configuration",
    "module",
    "function",
}
_PATH_KEY_RE = re.compile(
    r"(?:^path$|_path$|_paths$|^paths$|_dir$|_directory$)",
    re.IGNORECASE,
)
_WINDOWS_DRIVE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])[A-Z]:[\\/](?![\\/])"
)
_UNC_ABSOLUTE_RE = re.compile(
    r"(?<![\\/])\\\\[^\\/\s\"'<>|]+[\\/]"
)
_POSIX_ABSOLUTE_RE = re.compile(r"(?<![A-Za-z0-9_/])/(?!/)")


def _stable_token(label: str, value: Any) -> str:
    digest = sha256_bytes(str(value).encode("utf-8"))
    return "<redacted:%s:sha256:%s>" % (label, digest)


def _path_token(value: Any) -> str:
    return _stable_token("path", value)


def _constant_token(label: str) -> str:
    return "<redacted:%s>" % label


def _contains_absolute_path(value: str) -> bool:
    """Conservatively classify strings that contain a local absolute path."""
    if _WINDOWS_DRIVE_RE.search(value) or _UNC_ABSOLUTE_RE.search(value):
        return True
    if _POSIX_ABSOLUTE_RE.search(value):
        return True
    try:
        return Path(value).expanduser().is_absolute()
    except (OSError, ValueError):
        return False


def _collect_local_literals(value: Any) -> set[str]:
    literals: set[str] = set()
    if isinstance(value, dict):
        for key, child in value.items():
            if (
                str(key).lower() in _DERIVED_TEXT_KEYS
                and isinstance(child, str)
                and child
            ):
                literals.add(child)
            literals.update(_collect_local_literals(child))
    elif isinstance(value, list):
        for item in value:
            literals.update(_collect_local_literals(item))
    return literals


def _redact(
    value: Any,
    key: str = "",
    local_literals: set[str] | None = None,
) -> tuple[Any, int]:
    local_literals = local_literals or set()
    lowered = key.lower()
    label = _CONSTANT_REDACTIONS.get(lowered)
    if label is None and lowered.endswith(("_pid", "_process_id")):
        label = "process-id"
    if label is None and lowered.endswith(("_port", "_endpoint")):
        label = "local-port"
    if label is None and lowered.endswith(("_session", "_session_id")):
        label = "session-id"
    if lowered in _HIGH_RISK_TEXT_KEYS and value is not None:
        return _stable_token("sensitive-text", value), 1
    path_key = bool(_PATH_KEY_RE.search(lowered)) and not lowered.endswith(
        "_sha256"
    )

    if isinstance(value, dict):
        result: dict[str, Any] = {}
        count = 0
        for child_key, child_value in value.items():
            public_key = str(child_key)
            if _contains_absolute_path(public_key):
                public_key = _path_token(public_key)
                count += 1
            elif any(literal in public_key for literal in local_literals):
                public_key = _stable_token("local-key", public_key)
                count += 1
            if public_key in result:
                raise ContractError("脱敏后的 JSON 键发生冲突")
            sanitized, child_count = _redact(
                child_value,
                str(child_key),
                local_literals,
            )
            result[public_key] = sanitized
            count += child_count
        return result, count

    if isinstance(value, list):
        result_list: list[Any] = []
        count = 0
        for item in value:
            if isinstance(item, (dict, list)):
                sanitized, child_count = _redact(
                    item,
                    local_literals=local_literals,
                )
            elif label:
                sanitized, child_count = _constant_token(label), 1
            elif path_key:
                sanitized, child_count = _path_token(item), 1
            else:
                sanitized, child_count = _redact(
                    item,
                    local_literals=local_literals,
                )
            result_list.append(sanitized)
            count += child_count
        return result_list, count

    if label and value is not None:
        return _constant_token(label), 1
    if path_key and value is not None:
        return _path_token(value), 1
    if isinstance(value, str) and _contains_absolute_path(value):
        return _path_token(value), 1
    if isinstance(value, str) and any(
        literal in value for literal in local_literals
    ):
        return _constant_token("derived-local-text"), 1
    return value, 0


def _assert_no_absolute_paths(value: Any, location: str = "$") -> None:
    """Fail closed if a redacted artifact still contains a local path."""
    if isinstance(value, dict):
        for key, child in value.items():
            _assert_no_absolute_paths(child, "%s.%s" % (location, key))
        return
    if isinstance(value, list):
        for index, child in enumerate(value):
            _assert_no_absolute_paths(child, "%s[%d]" % (location, index))
        return
    if isinstance(value, str) and _contains_absolute_path(value):
        raise ContractError("可分享回执脱敏后仍含绝对路径: %s" % location)


def make_shareable_artifact(value: dict[str, Any]) -> dict[str, Any]:
    """Return a redacted copy that operational validators must reject.

    The source object is never modified.  Stable SHA-256 values remain available
    for correlation, while raw local paths and identity values are removed.
    """
    if not isinstance(value, dict):
        raise ContractError("可分享回执源必须是 JSON 对象")
    if value.get("schema_version") == SHAREABLE_RECEIPT_SCHEMA:
        raise ContractError("输入已经是可分享回执，拒绝重复包装")
    source_schema = value.get("schema_version")
    sanitized, redacted_count = _redact(
        value,
        local_literals=_collect_local_literals(value),
    )
    sanitized["schema_version"] = SHAREABLE_RECEIPT_SCHEMA
    sanitized["source_schema_version"] = source_schema
    sanitized["artifact_scope"] = "shareable_redacted"
    sanitized["operational_evidence"] = False
    sanitized["source_artifact_sha256"] = canonical_json_hash(value)
    sanitized["redaction"] = {
        "policy": "hfss_sbr_agent/shareable_redaction/v1",
        "redacted_value_count": redacted_count,
        "local_paths_removed": True,
        "local_identity_removed": True,
        "operational_reuse_forbidden": True,
    }
    _assert_no_absolute_paths(sanitized)
    return sanitized


def read_json_object(path: str | Path) -> dict[str, Any]:
    source = Path(path)
    try:
        value = json.loads(source.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError("待脱敏 JSON 无法读取: %s" % exc) from exc
    if not isinstance(value, dict):
        raise ContractError("待脱敏 JSON 根节点必须是对象")
    return value
