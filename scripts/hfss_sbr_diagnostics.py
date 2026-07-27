"""Offline helpers for Windows diagnostic evidence.

These helpers do not launch performance sampling and do not inspect AEDT.
They only normalize already-captured bytes and describe a directory without
conflating an empty directory with a missing path.
"""
from __future__ import annotations

import locale
from pathlib import Path
from typing import Any

from _common import ContractError


def decode_typeperf_output(data: bytes) -> dict[str, str]:
    """Decode captured ``typeperf`` output without assuming one code page."""
    if not isinstance(data, bytes) or not data:
        raise ContractError("typeperf 输出必须是非空 bytes")

    candidates: list[tuple[str, str]] = []
    if data.startswith(b"\xef\xbb\xbf"):
        candidates.append(("utf-8-sig", "utf-8-sig"))
    elif data.startswith((b"\xff\xfe", b"\xfe\xff")):
        candidates.append(("utf-16", "utf-16"))
    else:
        candidates.append(("utf-8", "utf-8"))
        even_nuls = data[0::2].count(0)
        odd_nuls = data[1::2].count(0)
        if even_nuls or odd_nuls:
            if odd_nuls >= even_nuls:
                candidates.append(("utf-16-le", "utf-16-le"))
            else:
                candidates.append(("utf-16-be", "utf-16-be"))
        # Chinese Windows typeperf commonly emits the active GBK-family code
        # page without a BOM.  Try its superset before permissive Western
        # single-byte codecs, which can otherwise "decode" the bytes as mojibake.
        candidates.append(("gb18030", "gb18030"))
        preferred = locale.getpreferredencoding(False) or ""
        if preferred:
            candidates.append((preferred, "locale:" + preferred))
        candidates.append(("cp1252", "cp1252"))

    attempted: set[str] = set()
    for codec, label in candidates:
        normalized_codec = codec.casefold()
        if normalized_codec in attempted:
            continue
        attempted.add(normalized_codec)
        try:
            text = data.decode(codec, errors="strict")
        except (LookupError, UnicodeDecodeError):
            continue
        text = text.lstrip("\ufeff")
        if text.strip() and "\x00" not in text:
            return {
                "encoding": label,
                "text": text,
            }
    raise ContractError("typeperf 输出编码无法可靠识别")


def snapshot_directory(path: str | Path) -> dict[str, Any]:
    """Return a read-only snapshot that distinguishes missing and empty."""
    resolved = Path(path).resolve()
    if not resolved.exists():
        return {
            "exists": False,
            "is_directory": False,
            "empty": False,
            "entry_count": 0,
            "entries": [],
        }
    if not resolved.is_dir():
        raise ContractError("目录快照目标不是目录")
    entries = sorted(item.name for item in resolved.iterdir())
    return {
        "exists": True,
        "is_directory": True,
        "empty": not entries,
        "entry_count": len(entries),
        "entries": entries,
    }
