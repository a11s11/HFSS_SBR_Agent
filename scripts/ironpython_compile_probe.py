# -*- coding: utf-8 -*-
"""Portable IronPython 2.7 compile-only execution-unit probe.

The generated payload embeds the reviewed source adapter, so compiling the
payload compiles the complete build execution unit.  This script verifies exact
bytes and emits a fresh identity-bound receipt without executing the code
object or writing a file.
"""
import hashlib
import json
import platform
import sys
import time


SCHEMA_VERSION = "hfss_sbr_agent/ironpython_compile_probe/v2"


def utc_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def base_receipt():
    return {
        "schema_version": SCHEMA_VERSION,
        "created_utc": utc_now(),
        "interpreter": platform.python_implementation(),
        "version": sys.version.replace("\r", " ").replace("\n", " "),
        "source_role": "payload_with_embedded_source_adapter",
        "source_sha256": "",
        "expected_sha256": "",
        "source_adapter_sha256": "",
        "identity_evidence_sha256": "",
        "desktop_pid": 0,
        "desktop_version": "",
        "compiled": False,
        "pass": False,
        "error_type": "",
        "error": "",
    }


def valid_sha256(value):
    return (
        len(value) == 64
        and not any(
            character not in "0123456789ABCDEF"
            for character in value
        )
    )


def emit(receipt, exit_code):
    print(json.dumps(receipt, sort_keys=True, ensure_ascii=True))
    raise SystemExit(exit_code)


receipt = base_receipt()
if len(sys.argv) != 7:
    receipt["error_type"] = "ArgumentError"
    receipt["error"] = (
        "usage: ironpython_compile_probe.py SOURCE_PATH EXPECTED_SHA256 "
        "SOURCE_ADAPTER_SHA256 IDENTITY_EVIDENCE_SHA256 DESKTOP_PID "
        "DESKTOP_VERSION"
    )
    emit(receipt, 2)

source_path = sys.argv[1]
expected_sha256 = sys.argv[2].upper()
adapter_sha256 = sys.argv[3].upper()
identity_sha256 = sys.argv[4].upper()
try:
    desktop_pid = int(sys.argv[5])
except Exception:
    desktop_pid = 0
desktop_version = sys.argv[6]
receipt["expected_sha256"] = expected_sha256
receipt["source_adapter_sha256"] = adapter_sha256
receipt["identity_evidence_sha256"] = identity_sha256
receipt["desktop_pid"] = desktop_pid
receipt["desktop_version"] = desktop_version
if not all(
    valid_sha256(value)
    for value in (
        expected_sha256,
        adapter_sha256,
        identity_sha256,
    )
):
    receipt["error_type"] = "ArgumentError"
    receipt["error"] = "all SHA256 values must be 64 hexadecimal digits"
    emit(receipt, 2)
if desktop_pid <= 0 or not desktop_version:
    receipt["error_type"] = "ArgumentError"
    receipt["error"] = "DESKTOP_PID and DESKTOP_VERSION are required"
    emit(receipt, 2)

try:
    with open(source_path, "rb") as source_stream:
        source = source_stream.read()
except Exception as error:
    receipt["error_type"] = type(error).__name__
    receipt["error"] = str(error)
    emit(receipt, 2)

actual_sha256 = hashlib.sha256(source).hexdigest().upper()
receipt["source_sha256"] = actual_sha256
if actual_sha256 != expected_sha256:
    receipt["error_type"] = "HashMismatch"
    receipt["error"] = "source SHA256 does not match the approved hash"
    emit(receipt, 2)

try:
    compile(source, source_path, "exec")
except Exception as error:
    receipt["error_type"] = type(error).__name__
    receipt["error"] = str(error)
    emit(receipt, 2)

receipt["compiled"] = True
receipt["pass"] = True
emit(receipt, 0)
