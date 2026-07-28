"""Validate fresh DesktopPlugin identity evidence without attaching to AEDT."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from _common import (
    ContractError,
    PROFILE_2026,
    TOOLCHAIN_VERSION,
    make_receipt,
    parse_utc,
    require_fresh_utc,
    sha256_file,
)
from hfss_sbr_profiles import profile_binding_for_id

IDENTITY_SCHEMA = "hfss_sbr_agent/desktop_identity_evidence/v1"


def attachment_contract(identity_evidence_path: str | Path) -> dict[str, Any]:
    path = Path(identity_evidence_path).resolve()
    try:
        evidence = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError("identity evidence 无法读取") from exc
    required = {
        "schema_version", "created_utc", "host", "transport", "version",
        "pid", "port", "user", "session", "creation_time",
        "desktop_configuration", "source_wrapper", "profile",
    }
    if not isinstance(evidence, dict) or set(evidence) != required:
        raise ContractError("identity evidence 结构不完整或含未知字段")
    if evidence["schema_version"] != IDENTITY_SCHEMA:
        raise ContractError("identity evidence schema 无效")
    require_fresh_utc(evidence["created_utc"], 60)
    if evidence["host"] != "localhost" or evidence["transport"] != "DesktopPlugin":
        raise ContractError("identity evidence 必须绑定 localhost DesktopPlugin")
    if evidence["version"] != TOOLCHAIN_VERSION:
        raise ContractError("DesktopPlugin 版本必须严格为 2026.1")
    if type(evidence["port"]) is not int or not 1 <= evidence["port"] <= 65535:
        raise ContractError("DesktopPlugin port 无效")
    if type(evidence["pid"]) is not int or evidence["pid"] <= 0:
        raise ContractError("DesktopPlugin PID 无效")
    if type(evidence["session"]) is not int or evidence["session"] < 0:
        raise ContractError("DesktopPlugin session 无效")
    for key in ("user", "desktop_configuration"):
        if not isinstance(evidence[key], str) or not evidence[key].strip():
            raise ContractError("identity evidence %s 不能为空" % key)
    parse_utc(evidence["creation_time"])
    if evidence["source_wrapper"] != "invoke_attached_aedt.ps1":
        raise ContractError("identity evidence 来源包装器无效")
    profile = evidence["profile"]
    if not isinstance(profile, dict):
        raise ContractError("identity evidence profile binding is invalid")
    actual_product_version = profile.get("actual_product_version")
    try:
        expected_profile = profile_binding_for_id(
            PROFILE_2026,
            actual_product_version=actual_product_version,
        )
    except ContractError as exc:
        raise ContractError(
            "identity evidence profile binding does not match 2026.1"
        ) from exc
    if profile != expected_profile:
        raise ContractError(
            "identity evidence profile binding does not match 2026.1"
        )
    return make_receipt(
        "attached_pre_identity",
        identity_evidence_path=str(path),
        identity_evidence_sha256=sha256_file(path),
        host=evidence["host"],
        transport=evidence["transport"],
        native_grpc=False,
        version=evidence["version"],
        profile=profile,
        pid=evidence["pid"],
        port=evidence["port"],
        user=evidence["user"],
        session=evidence["session"],
        creation_time=evidence["creation_time"],
        desktop_configuration=evidence["desktop_configuration"],
        wrapper_asserted_identity=True,
        identity_evidence_contract_verified=True,
        live_process_verified_by_cli=False,
        attached=False,
        operation="contract_only",
        lifecycle_semantics="release_only",
    )
