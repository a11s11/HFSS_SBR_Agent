"""Fixed HFSS 2026.1 DesktopPlugin DSO transaction boundary.

Only three vendor methods are used:

* ``oDesktop.SetRegistryFromFile``
* ``oDesktop.GetRegistryString``
* ``oDesktop.SetRegistryString``

HFSS scripting does not provide a verified complete-ACF content readback in
this contract.  A successful receipt therefore records the input hashes,
vendor return values, and exact active-configuration-name readback without
inventing an ``after`` ACF hash.  Mutating actions require an explicit,
pre-validated rollback ACF and restore the pre-transaction active name on any
transaction failure.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import secrets
import stat
from pathlib import Path
from typing import Any

from _common import (
    ContractError,
    gate_registry,
    make_receipt,
    sha256_file,
    validate_config,
)
from hfss_sbr_attach import attachment_contract
from hfss_sbr_dso import approved_acf_input
from hfss_sbr_live_runner import LiveExecutionError
from hfss_sbr_receipts import make_shareable_artifact
from hfss_sbr_profiles import (
    assert_profile_command,
    profile_binding,
    validate_profile_binding,
)


ACTIVE_DSO_CONFIGURATION_KEY = "Desktop/ActiveDSOConfigurations/HFSS"
PRODUCTION_BINDING_CONFIRMED = True
PRODUCTION_BINDING_SCOPE = (
    "approved source/snapshot hashes + SetRegistryFromFile return + exact "
    "active-name readback; complete active ACF content readback is unsupported"
)


def production_binding_evidence() -> dict[str, Any]:
    """Return the public, path-free production binding boundary."""
    return {
        "schema_version": (
            "hfss_sbr_agent/desktopplugin_dso_binding_evidence/v2"
        ),
        "artifact_scope": "public_non_operational",
        "decision": "fixed_binding_enabled_with_explicit_rollback_acf",
        "production_binding_confirmed": True,
        "fixed_calls": [
            "oDesktop.SetRegistryFromFile",
            "oDesktop.GetRegistryString",
            "oDesktop.SetRegistryString",
        ],
        "active_configuration_key": ACTIVE_DSO_CONFIGURATION_KEY,
        "content_readback_supported": False,
        "after_acf_hash_read_back": False,
        "success_scope": PRODUCTION_BINDING_SCOPE,
        "snapshot_contract": (
            "configuration-bound target/rollback inputs are copied with "
            "O_EXCL into receipt_dir, sealed read-only, and hashed before and "
            "after each SetRegistryFromFile call"
        ),
        "rollback_contract": (
            "caller supplies a separate approved rollback ACF; failure imports "
            "it, restores the pre-transaction active name, and reads that name "
            "back exactly; verified does not mean full ACF content readback"
        ),
        "prohibited_inference": (
            "input ACF hashes and vendor return values are not an after-content "
            "readback and must not be presented as one"
        ),
    }


def _nonempty_name(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContractError("%s 必须是非空字符串" % label)
    if value != value.strip() or re.search(r"[\x00-\x1f\x7f]", value):
        raise ContractError("%s 含前后空白或控制字符" % label)
    return value


def _require_under(path: Path, root: str | Path, label: str) -> None:
    try:
        path.resolve().relative_to(Path(root).resolve())
    except ValueError as exc:
        raise ContractError("%s 必须位于 exports.receipt_dir 内" % label) from exc


def _snapshot_root(config: dict[str, Any]) -> Path:
    receipt_root = Path(config["exports"]["receipt_dir"]).resolve()
    snapshot_root = receipt_root / "dso_snapshots"
    snapshot_root.mkdir(parents=True, exist_ok=True)
    resolved = snapshot_root.resolve()
    _require_under(resolved, receipt_root, "DSO snapshot directory")
    return resolved


def _remove_incomplete_snapshot(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    except OSError:
        pass
    try:
        path.unlink()
    except OSError:
        pass


def _copy_to_immutable_snapshot(
    approved: dict[str, Any],
    config: dict[str, Any],
    operation: str,
    transaction_role: str,
) -> dict[str, Any]:
    """Copy an approved ACF into an O_EXCL, read-only evidence snapshot."""
    source = Path(approved["path"]).resolve()
    expected_sha256 = str(approved["sha256"]).upper()
    source_before = sha256_file(source)
    if source_before != expected_sha256:
        raise ContractError(
            "ACF source changed before snapshot: expected=%s actual=%s"
            % (expected_sha256, source_before)
        )

    snapshot_root = _snapshot_root(config)
    token = secrets.token_hex(8)
    destination = snapshot_root / (
        "dso-%s-%s-%s-%s.acf"
        % (
            operation,
            transaction_role,
            expected_sha256[:16].lower(),
            token,
        )
    )
    if len(str(destination)) > int(config["validation"]["max_path_length"]):
        raise ContractError("DSO snapshot 路径超过 validation.max_path_length")

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    try:
        descriptor = os.open(str(destination), flags, stat.S_IREAD)
    except FileExistsError as exc:
        raise ContractError(
            "DSO snapshot O_EXCL 路径已存在，拒绝覆盖: %s" % destination
        ) from exc

    copied = hashlib.sha256()
    copied_size = 0
    try:
        with source.open("rb") as stream:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                copied.update(chunk)
                copied_size += len(chunk)
                view = memoryview(chunk)
                while view:
                    written = os.write(descriptor, view)
                    if written <= 0:
                        raise OSError("DSO snapshot write returned zero bytes")
                    view = view[written:]
        os.fsync(descriptor)
    except Exception:
        os.close(descriptor)
        _remove_incomplete_snapshot(destination)
        raise
    else:
        os.close(descriptor)

    copied_sha256 = copied.hexdigest().upper()
    source_after = sha256_file(source)
    snapshot_sha256 = sha256_file(destination)
    if (
        copied_size <= 0
        or copied_sha256 != expected_sha256
        or source_after != expected_sha256
        or snapshot_sha256 != expected_sha256
    ):
        _remove_incomplete_snapshot(destination)
        raise ContractError(
            "ACF source/snapshot hash drift detected before Desktop connection"
        )

    os.chmod(destination, stat.S_IREAD)
    final_sha256 = sha256_file(destination)
    if final_sha256 != expected_sha256:
        _remove_incomplete_snapshot(destination)
        raise ContractError("DSO snapshot became invalid after read-only sealing")
    read_only = not bool(destination.stat().st_mode & stat.S_IWUSR)
    if not read_only:
        _remove_incomplete_snapshot(destination)
        raise ContractError("DSO snapshot 无法设置为只读")

    return {
        "transaction_role": transaction_role,
        "config_role": approved["config_role"],
        "original_path": str(source),
        "configured_sha256": expected_sha256,
        "original_sha256_before_copy": source_before,
        "original_sha256_after_copy": source_after,
        "snapshot_path": str(destination.resolve()),
        "snapshot_sha256": final_sha256,
        "size_bytes": copied_size,
        "created_with_o_excl": True,
        "read_only": True,
    }


def _vendor_return(value: Any, label: str) -> dict[str, Any]:
    """Record a bounded JSON representation without inferring success."""
    kind = type(value).__name__
    if value is None or type(value) in (bool, int, str):
        return {"python_type": kind, "value": value}
    if type(value) is float:
        if not math.isfinite(value):
            raise ContractError("%s 返回非有限浮点数" % label)
        return {"python_type": kind, "value": value}
    return {
        "python_type": kind,
        "value": None,
        "value_recorded": False,
    }


class DesktopPluginDsoAdapter:
    """Narrow wrapper around the three approved Desktop API calls."""

    def __init__(self, desktop: Any, snapshot_root: str | Path) -> None:
        self._desktop = desktop
        self._snapshot_root = Path(snapshot_root).resolve()
        self.import_evidence: list[dict[str, Any]] = []
        required = (
            "SetRegistryFromFile",
            "GetRegistryString",
            "SetRegistryString",
        )
        missing = [
            name for name in required
            if not callable(getattr(desktop, name, None))
        ]
        if missing:
            raise ContractError(
                "DesktopPlugin DSO 对象缺少固定方法: %s"
                % ", ".join(missing)
            )

    def read_active_configuration(self) -> str:
        return _nonempty_name(
            self._desktop.GetRegistryString(
                ACTIVE_DSO_CONFIGURATION_KEY
            ),
            "Desktop active DSO configuration",
        )

    def import_acf(
        self,
        path: Path,
        expected_sha256: str,
    ) -> dict[str, Any]:
        snapshot = path.resolve()
        _require_under(snapshot, self._snapshot_root, "SetRegistryFromFile input")
        expected = str(expected_sha256).upper()
        evidence: dict[str, Any] = {
            "snapshot_path": str(snapshot),
            "expected_sha256": expected,
            "sha256_before_vendor_call": None,
            "sha256_after_vendor_call": None,
            "vendor_return": None,
            "vendor_error_type": "",
            "vendor_error_message": "",
        }
        before = sha256_file(snapshot)
        evidence["sha256_before_vendor_call"] = before
        if before != expected:
            self.import_evidence.append(evidence)
            raise ContractError(
                "DSO snapshot hash drift before SetRegistryFromFile"
            )
        try:
            value = self._desktop.SetRegistryFromFile(str(snapshot))
            evidence["vendor_return"] = _vendor_return(
                value,
                "SetRegistryFromFile",
            )
        except Exception as exc:
            evidence["vendor_error_type"] = type(exc).__name__
            evidence["vendor_error_message"] = str(exc)
            raise
        finally:
            after = sha256_file(snapshot)
            evidence["sha256_after_vendor_call"] = after
            self.import_evidence.append(evidence)
        if after != expected:
            raise ContractError(
                "DSO snapshot hash drift after SetRegistryFromFile"
            )
        return evidence["vendor_return"]

    def switch_active_configuration(self, name: str) -> dict[str, Any]:
        target = _nonempty_name(name, "target active DSO configuration")
        value = self._desktop.SetRegistryString(
            ACTIVE_DSO_CONFIGURATION_KEY,
            target,
        )
        return _vendor_return(value, "SetRegistryString")


def build_production_adapter(
    desktop: Any,
    snapshot_root: str | Path,
) -> DesktopPluginDsoAdapter:
    """Build the only production DSO adapter; no dynamic module is accepted."""
    return DesktopPluginDsoAdapter(desktop, snapshot_root)


def _desktop_identity(
    desktop: Any,
    endpoint_port: int,
    config: dict[str, Any],
) -> dict[str, Any]:
    actual_product_version = str(desktop.GetVersion())
    return {
        "host": "localhost",
        "transport": "DesktopPlugin",
        "version": actual_product_version,
        "pid": int(desktop.GetProcessID()),
        "endpoint_port": int(endpoint_port),
        "endpoint_verified_by_connect": True,
        "desktop_configuration": str(desktop.GetDesktopConfiguration()),
        "profile": profile_binding(
            config,
            actual_product_version=actual_product_version,
        ),
    }


def _assert_identity(
    actual: dict[str, Any],
    expected: dict[str, Any],
    config: dict[str, Any],
) -> None:
    validate_profile_binding(actual.get("profile"), config, require_actual=True)
    validate_profile_binding(
        expected.get("profile"),
        config,
        require_actual=True,
    )
    if (
        actual["host"] != expected["host"]
        or actual["transport"] != expected["transport"]
        or actual["endpoint_verified_by_connect"] is not True
    ):
        raise ContractError("DesktopPlugin endpoint identity 漂移")
    if not actual["version"].startswith(str(expected["version"])):
        raise ContractError("Desktop version 漂移")
    comparisons = {
        "pid": expected["pid"],
        "endpoint_port": expected["port"],
        "desktop_configuration": expected["desktop_configuration"],
    }
    for key, expected_value in comparisons.items():
        if actual[key] != expected_value:
            raise ContractError("Desktop identity %s 漂移" % key)


def _identity_contract(
    identity_evidence_path: str | Path,
    config: dict[str, Any],
) -> dict[str, Any]:
    path = Path(identity_evidence_path).resolve()
    _require_under(
        path,
        config["exports"]["receipt_dir"],
        "identity evidence",
    )
    contract = attachment_contract(path)
    return {
        "path": path,
        "sha256": contract["identity_evidence_sha256"],
        "host": contract["host"],
        "transport": contract["transport"],
        "version": contract["version"],
        "pid": contract["pid"],
        "port": contract["port"],
        "desktop_configuration": contract["desktop_configuration"],
        "profile": contract["profile"],
    }


def _target_active(config: dict[str, Any], operation: str) -> str:
    key = (
        "desired_active_configuration"
        if operation == "configure"
        else "restore_active_configuration"
    )
    try:
        value = config["dso"][key]
    except (KeyError, TypeError) as exc:
        raise ContractError("配置缺少 DSO 活动配置合同") from exc
    return _nonempty_name(value, "dso.%s" % key)


def _rollback_transaction(
    adapter: DesktopPluginDsoAdapter,
    rollback_path: Path,
    rollback_sha256: str,
    before_active: str,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "attempted": True,
        "rollback_acf_path": str(rollback_path),
        "rollback_acf_sha256": rollback_sha256,
        "import_return": None,
        "import_snapshot_evidence": None,
        "active_switch_return": None,
        "active_configuration_readback": None,
        "verified": False,
        "verification_scope": (
            "rollback_snapshot_integrity_vendor_call_and_exact_active_name_"
            "readback_only"
        ),
        "error_type": "",
        "error_message": "",
    }
    errors: list[BaseException] = []
    try:
        result["import_return"] = adapter.import_acf(
            rollback_path,
            rollback_sha256,
        )
        result["import_snapshot_evidence"] = adapter.import_evidence[-1]
    except Exception as exc:  # preserve rollback evidence and continue active restore
        if adapter.import_evidence:
            result["import_snapshot_evidence"] = adapter.import_evidence[-1]
        errors.append(exc)
    try:
        result["active_switch_return"] = (
            adapter.switch_active_configuration(before_active)
        )
    except Exception as exc:
        errors.append(exc)
    try:
        readback = adapter.read_active_configuration()
        result["active_configuration_readback"] = readback
        if readback != before_active:
            errors.append(
                ContractError(
                    "DSO 回滚活动配置读回不匹配: expected=%r actual=%r"
                    % (before_active, readback)
                )
            )
    except Exception as exc:
        errors.append(exc)
    if errors:
        result["error_type"] = "+".join(
            type(error).__name__ for error in errors
        )
        result["error_message"] = " / ".join(str(error) for error in errors)
    else:
        result["verified"] = True
    return result


def execute_dso_action(
    operation: str,
    config: dict[str, Any],
    acf_path: str | Path,
    identity_evidence_path: str | Path,
    *,
    rollback_acf_path: str | Path | None = None,
    allow_registry_mutation: bool = False,
    allow_production: bool = False,
    desktop_factory: Any | None = None,
) -> dict[str, Any]:
    """Execute one bounded audit/configure/restore against an attached desktop."""
    if operation not in {"audit", "configure", "restore"}:
        raise ContractError("DSO live operation 无效")
    validate_config(config)
    assert_profile_command(config, "dso-" + operation, execute=True)

    if operation != "audit":
        gate_registry(config, allow_registry_mutation)
    elif rollback_acf_path is not None:
        raise ContractError("dso-audit --execute 不接受 rollback ACF")

    target_approved = approved_acf_input(
        config,
        operation,
        acf_path,
    )
    rollback_approved: dict[str, Any] | None = None
    if operation != "audit":
        if rollback_acf_path is None:
            raise ContractError(
                "DSO 实时修改必须显式提供 --rollback-acf"
            )
        rollback_approved = approved_acf_input(
            config,
            operation,
            rollback_acf_path,
            rollback=True,
        )
        if rollback_approved["path"] == target_approved["path"]:
            raise ContractError("目标 ACF 与 rollback ACF 必须是不同文件")
        if rollback_approved["sha256"] == target_approved["sha256"]:
            raise ContractError("目标 ACF 与 rollback ACF 的 SHA256 必须不同")

    identity = _identity_contract(identity_evidence_path, config)

    if desktop_factory is None:
        if allow_production is not True:
            raise PermissionError(
                "生产 DesktopPlugin DSO 执行默认关闭，需显式授权"
            )

    target_snapshot = _copy_to_immutable_snapshot(
        target_approved,
        config,
        operation,
        "target",
    )
    rollback_snapshot: dict[str, Any] | None = None
    if rollback_approved is not None:
        rollback_snapshot = _copy_to_immutable_snapshot(
            rollback_approved,
            config,
            operation,
            "rollback",
        )

    if desktop_factory is None:
        from hfss_sbr_desktopplugin import production_factory

        desktop_factory = production_factory()

    target_path = Path(target_approved["path"])
    target_sha256 = str(target_approved["sha256"])
    target_snapshot_path = Path(target_snapshot["snapshot_path"])
    rollback_path = (
        None
        if rollback_approved is None
        else Path(rollback_approved["path"])
    )
    rollback_sha256 = (
        None
        if rollback_approved is None
        else str(rollback_approved["sha256"])
    )
    rollback_snapshot_path = (
        None
        if rollback_snapshot is None
        else Path(rollback_snapshot["snapshot_path"])
    )

    receipt = make_receipt(
        "dso_live_%s" % operation,
        config,
        status="started",
        operation=operation,
        identity_evidence_path=str(identity["path"]),
        identity_evidence_sha256=identity["sha256"],
        identity_readback=None,
        active_configuration_key=ACTIVE_DSO_CONFIGURATION_KEY,
        acf_path=str(target_path),
        acf_sha256=target_sha256 if operation == "audit" else None,
        acf_config_role=target_approved["config_role"],
        acf_snapshot=target_snapshot if operation == "audit" else None,
        target_acf_path=(
            str(target_path) if operation != "audit" else None
        ),
        target_acf_sha256=(
            target_sha256 if operation != "audit" else None
        ),
        rollback_acf_path=(
            str(rollback_path) if rollback_path is not None else None
        ),
        rollback_acf_sha256=rollback_sha256,
        target_acf_snapshot=(
            target_snapshot if operation != "audit" else None
        ),
        rollback_acf_snapshot=rollback_snapshot,
        snapshots_created_before_desktop_connection=True,
        snapshot_import_only=True,
        content_readback_supported=False,
        after_acf_hash_read_back=False,
        verification_scope=PRODUCTION_BINDING_SCOPE,
        acf_content_in_receipt=False,
        target_import_return=None,
        target_import_snapshot_evidence=None,
        target_active_switch_return=None,
        before_active_configuration=None,
        target_active_configuration=None,
        after_active_configuration=None,
        active_configuration_readback_verified=False,
        registry_accessed=False,
        mutation_attempted=False,
        mutation_performed=False,
        mutation_scope=(
            "none"
            if operation == "audit"
            else "vendor_calls_and_active_name_readback_only"
        ),
        rollback={
            "attempted": False,
            "verified": False,
        },
        release={
            "attempted": False,
            "count": 0,
            "succeeded": False,
        },
        formal_completion_created=False,
    )

    connection = None
    error: BaseException | None = None
    mutation_started = False
    try:
        connection = desktop_factory.connect(
            identity["host"],
            identity["port"],
        )
        desktop = connection.desktop
        live_identity = _desktop_identity(desktop, identity["port"], config)
        receipt["identity_readback"] = live_identity
        _assert_identity(live_identity, identity, config)
        adapter = build_production_adapter(
            desktop,
            target_snapshot_path.parent,
        )

        receipt["registry_accessed"] = True
        before_active = adapter.read_active_configuration()
        receipt["before_active_configuration"] = before_active
        if operation == "audit":
            receipt["after_active_configuration"] = before_active
            receipt["active_configuration_readback_verified"] = True
            receipt["status"] = "active_configuration_read_back"
        else:
            target_active = _target_active(config, operation)
            receipt["target_active_configuration"] = target_active
            mutation_started = True
            receipt["mutation_attempted"] = True
            try:
                receipt["target_import_return"] = adapter.import_acf(
                    target_snapshot_path,
                    target_sha256,
                )
                receipt["target_import_snapshot_evidence"] = (
                    adapter.import_evidence[-1]
                )
                receipt["target_active_switch_return"] = (
                    adapter.switch_active_configuration(target_active)
                )
                after_active = adapter.read_active_configuration()
                receipt["after_active_configuration"] = after_active
                if after_active != target_active:
                    raise ContractError(
                        "DSO 活动配置切换后读回不匹配: "
                        "expected=%r actual=%r"
                        % (target_active, after_active)
                    )
                receipt["active_configuration_readback_verified"] = True
                receipt["mutation_performed"] = True
                receipt["status"] = (
                    "applied_active_configuration_readback_verified"
                    )
            except Exception as transaction_error:
                if adapter.import_evidence:
                    receipt["target_import_snapshot_evidence"] = (
                        adapter.import_evidence[0]
                    )
                assert rollback_snapshot_path is not None
                assert rollback_sha256 is not None
                receipt["rollback"] = _rollback_transaction(
                    adapter,
                    rollback_snapshot_path,
                    rollback_sha256,
                    before_active,
                )
                receipt["status"] = (
                    "rolled_back_after_failure"
                    if receipt["rollback"]["verified"]
                    else "rollback_failed"
                )
                receipt["error_type"] = type(transaction_error).__name__
                receipt["error_message"] = str(transaction_error)
                error = transaction_error
    except Exception as exc:
        if error is None:
            error = exc
            receipt["error_type"] = type(exc).__name__
            receipt["error_message"] = str(exc)
            receipt["status"] = (
                "failed_before_transaction"
                if receipt["registry_accessed"]
                else "rejected_before_registry_action"
            )
            if mutation_started and receipt["rollback"]["attempted"] is False:
                receipt["status"] = "rollback_not_completed"
    finally:
        if connection is not None:
            receipt["release"]["attempted"] = True
            receipt["release"]["count"] += 1
            try:
                connection.release()
                receipt["release"]["succeeded"] = True
            except Exception as release_error:
                receipt["release"]["error_type"] = type(
                    release_error
                ).__name__
                receipt["release"]["error_message"] = str(release_error)
                if error is None:
                    error = release_error
                    receipt["error_type"] = type(release_error).__name__
                    receipt["error_message"] = str(release_error)
                    receipt["status"] = "release_failed_after_action"
    if error is not None:
        if receipt["status"] == "rollback_failed":
            rollback_error = receipt["rollback"].get("error_message", "")
            message = "%s；DSO rollback failed: %s" % (
                receipt.get("error_message", str(error)),
                rollback_error,
            )
        else:
            message = str(receipt.get("error_message") or str(error))
        raise LiveExecutionError(message, receipt) from error
    return receipt


def make_external_receipt(
    local_receipt: dict[str, Any],
) -> dict[str, Any]:
    """Return the non-operational shareable redacted artifact."""
    return make_shareable_artifact(local_receipt)
