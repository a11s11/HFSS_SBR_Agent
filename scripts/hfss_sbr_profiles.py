"""Frozen, hash-verified HFSS version profiles for offline routing."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from _common import ContractError, PROFILE_2023, PROFILE_2026, sha256_file

COMPATIBILITY_SCHEMA = "hfss_sbr_agent/compatibility/v2"
PROFILE_SCHEMA = "hfss_sbr_agent/profile_descriptor/v2"
SBR_CONTRACT_SCHEMA = "hfss_sbr_agent/sbr_contract/v2"
PROFILE_IDS = (PROFILE_2023, PROFILE_2026)

_PROFILE_DATA = {
    PROFILE_2023: {
        "product_version": "2023.1",
        "stem": "hfss2023_1",
        "profile_sha256": (
            "96C07CA1519FE91FF2F0778D8FA062512A377A24FC341C285A1F051409F89C85"
        ),
        "sbr_sha256": (
            "3ECD347B410B5BF5C57020BC20EA360BDDFB8C44B37396FD8FA312E52E2FCB08"
        ),
    },
    PROFILE_2026: {
        "product_version": "2026.1",
        "stem": "hfss2026_1",
        "profile_sha256": (
            "30122D5CA9B8B3073355BEE41C1B307A4D5137BEE2816D315433211CB674CC59"
        ),
        "sbr_sha256": (
            "34A78FBBB3CFE97BD8C4E1D372C5872BD36EC1146C464A7185F81B0870726661"
        ),
    },
}


def _profile_record(profile_id: str) -> dict[str, str]:
    try:
        return _PROFILE_DATA[profile_id]
    except (KeyError, TypeError) as exc:
        raise ContractError("unsupported exact HFSS profile: %s" % profile_id) from exc


def _load_hashed_json(
    path: Path,
    sidecar_path: Path,
    expected_sha256: str,
) -> dict[str, Any]:
    if sha256_file(path) != expected_sha256:
        raise ContractError("frozen profile artifact SHA256 drift: %s" % path.name)
    try:
        sidecar = sidecar_path.read_text(encoding="ascii").split()
    except (OSError, UnicodeError) as exc:
        raise ContractError(
            "frozen profile SHA256 sidecar cannot be read: %s"
            % sidecar_path.name
        ) from exc
    if (
        len(sidecar) != 2
        or sidecar[0].upper() != expected_sha256
        or sidecar[1] != path.name
    ):
        raise ContractError(
            "frozen profile SHA256 sidecar mismatch: %s"
            % sidecar_path.name
        )
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError(
            "frozen profile artifact cannot be parsed: %s" % path.name
        ) from exc
    if not isinstance(document, dict):
        raise ContractError("frozen profile artifact root must be an object")
    return document


def load_profile_sbr_contract(profile_id: str) -> dict[str, Any]:
    record = _profile_record(profile_id)
    root = Path(__file__).resolve().parent
    path = root / (record["stem"] + "_sbr_contract.json")
    document = _load_hashed_json(
        path,
        path.with_suffix(".sha256"),
        record["sbr_sha256"],
    )
    if (
        document.get("schema") != SBR_CONTRACT_SCHEMA
        or document.get("profile_id") != profile_id
        or document.get("product_version") != record["product_version"]
        or not isinstance(document.get("new_design"), dict)
        or not isinstance(document.get("contracts"), dict)
    ):
        raise ContractError("frozen SBR contract metadata drift: %s" % profile_id)
    return {
        "document": document,
        "sha256": record["sbr_sha256"],
    }


def load_profile_descriptor(profile_id: str) -> dict[str, Any]:
    record = _profile_record(profile_id)
    root = Path(__file__).resolve().parent
    path = root / (record["stem"] + "_profile.json")
    document = _load_hashed_json(
        path,
        path.with_suffix(".sha256"),
        record["profile_sha256"],
    )
    required = {
        "schema",
        "profile_id",
        "product_version",
        "host",
        "host_adapter_id",
        "supported_commands",
        "sbr_contract_sha256",
        "source_adapter_capabilities",
        "nfd_contract",
        "dso_capabilities",
        "evidence_level",
    }
    if (
        set(document) != required
        or document.get("schema") != PROFILE_SCHEMA
        or document.get("profile_id") != profile_id
        or document.get("product_version") != record["product_version"]
        or document.get("host") != "localhost"
        or document.get("sbr_contract_sha256") != record["sbr_sha256"]
    ):
        raise ContractError(
            "frozen profile descriptor metadata drift: %s" % profile_id
        )
    load_profile_sbr_contract(profile_id)
    return document


def compatibility_matrix() -> dict[str, Any]:
    profiles: dict[str, Any] = {}
    for profile_id in PROFILE_IDS:
        descriptor = copy.deepcopy(load_profile_descriptor(profile_id))
        descriptor.pop("schema")
        descriptor["profile_descriptor_sha256"] = _PROFILE_DATA[profile_id][
            "profile_sha256"
        ]
        profiles[profile_id] = descriptor
    return {
        "schema": COMPATIBILITY_SCHEMA,
        "profiles": profiles,
    }
