"""Shared validation for the exact ScatteredFields source payload."""
from __future__ import annotations

import re
from typing import Any, Mapping

from _common import ContractError, canonical_json_hash

CONFIG_KEY = "scattered_field_source_contract"
_HEX_SHA256 = re.compile(r"[0-9A-Fa-f]{64}", re.ASCII)


def validate_scattered_source_payload(payload: Any) -> tuple[list[list[Any]], str]:
    if (
        not isinstance(payload, list)
        or len(payload) < 2
        or any(not isinstance(row, list) for row in payload)
    ):
        raise ContractError(
            "ScatteredFields source payload must contain global and source rows"
        )
    expected_global: list[Any] = [
        "FieldType:=",
        "ScatteredFields",
        "IncludePortPostProcessing:=",
        False,
        "SpecifySystemPower:=",
        False,
        "UsePerElementArrayPower:=",
        True,
    ]
    if payload[0] != expected_global:
        raise ContractError(
            "ScatteredFields source global row does not match the fixed contract"
        )
    names: list[str] = []
    for row in payload[1:]:
        if (
            len(row) != 6
            or row[0] != "Name:="
            or row[2] != "Magnitude:="
            or row[4] != "Phase:="
            or any(
                not isinstance(row[index], str)
                or not row[index].strip()
                for index in (1, 3, 5)
            )
        ):
            raise ContractError("ScatteredFields source row is invalid")
        names.append(row[1])
    if len(set(names)) != len(names):
        raise ContractError("ScatteredFields source names must be unique")
    normalized = [list(row) for row in payload]
    return normalized, canonical_json_hash(normalized)


def configured_scattered_source_contract(
    config: Mapping[str, Any],
    *,
    required: bool,
) -> dict[str, Any] | None:
    try:
        parameters = config["model"]["source_adapter"]["parameters"]
    except (KeyError, TypeError) as exc:
        raise ContractError("source adapter parameters are unavailable") from exc
    contract = parameters.get(CONFIG_KEY)
    if contract is None:
        if required:
            raise ContractError(
                "config is missing the expected ScatteredFields source contract"
            )
        return None
    if not isinstance(contract, Mapping) or set(contract) != {
        "payload",
        "sha256",
    }:
        raise ContractError(
            "ScatteredFields source contract requires payload and sha256"
        )
    payload, actual_hash = validate_scattered_source_payload(
        contract["payload"]
    )
    declared_hash = contract["sha256"]
    if (
        not isinstance(declared_hash, str)
        or _HEX_SHA256.fullmatch(declared_hash) is None
        or declared_hash.upper() != actual_hash
    ):
        raise ContractError(
            "configured ScatteredFields source payload SHA256 mismatch"
        )
    return {"payload": payload, "sha256": actual_hash}
