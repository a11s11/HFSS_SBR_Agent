"""Shared DSO contracts plus an in-memory content-readback test adapter."""
from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from _common import (
    ContractError,
    gate_registry,
    make_receipt,
    sha256_bytes,
    sha256_file,
    validate_config,
)
from hfss_sbr_profiles import assert_profile_command


class DesktopAdapter(Protocol):
    """Protocol for the offline full-content transaction model."""

    def export_acf_bytes(self) -> bytes:
        ...

    def import_acf_file(self, path: Path) -> None:
        ...

    def get_active_configuration(self) -> str:
        ...

    def set_active_configuration(self, name: str) -> None:
        ...


@dataclass
class FakeDesktop:
    acf: bytes = b"[Desktop]\nThreads=1\n"
    active_configuration: str = "PublicDefault"
    imports: list[str] = field(default_factory=list)
    switches: list[str] = field(default_factory=list)
    no_op: bool = False
    fail_import: bool = False
    fail_import_once: bool = False
    fail_switch: bool = False
    fail_switch_once: bool = False

    def export_acf_bytes(self) -> bytes:
        return bytes(self.acf)

    def import_acf_file(self, path: Path) -> None:
        self.imports.append(str(path))
        if self.fail_import_once:
            self.fail_import_once = False
            raise RuntimeError("synthetic one-shot import failure")
        if self.fail_import:
            raise RuntimeError("synthetic import failure")
        if not self.no_op:
            self.acf = path.read_bytes()

    def get_active_configuration(self) -> str:
        return self.active_configuration

    def set_active_configuration(self, name: str) -> None:
        self.switches.append(name)
        if self.fail_switch_once:
            self.fail_switch_once = False
            raise RuntimeError(
                "synthetic one-shot active-configuration switch failure"
            )
        if self.fail_switch:
            raise RuntimeError("synthetic active-configuration switch failure")
        self.active_configuration = name


def approved_acf_input(
    config: dict[str, Any],
    operation: str,
    acf_path: str | Path,
    *,
    rollback: bool = False,
) -> dict[str, Any]:
    """Bind a CLI ACF path to the versioned configuration contract.

    ``configure`` imports ``dso.target_acf`` and rolls back with
    ``dso.rollback_acf``.  ``restore`` reverses those roles.  ``audit`` may
    inspect either approved file but never an arbitrary third ACF.
    """
    validate_config(config)
    if operation not in {"audit", "configure", "restore"}:
        raise ContractError("DSO operation 仅允许 audit/configure/restore")

    source = Path(acf_path).resolve()
    if operation == "audit":
        roles = ("target_acf", "rollback_acf")
    else:
        primary_role = "target_acf" if operation == "configure" else "rollback_acf"
        roles = (
            ("rollback_acf" if primary_role == "target_acf" else "target_acf",)
            if rollback
            else (primary_role,)
        )

    matched_role: str | None = None
    expected_sha256: str | None = None
    for role in roles:
        contract = config["dso"][role]
        if source == Path(contract["path"]).resolve():
            matched_role = role
            expected_sha256 = str(contract["sha256"]).upper()
            break
    if matched_role is None or expected_sha256 is None:
        label = "rollback ACF" if rollback else "ACF"
        raise ContractError("%s 路径未绑定到当前配置合同" % label)
    if not source.is_file() or source.stat().st_size == 0:
        raise ContractError("ACF 文件不存在或为空")
    actual_sha256 = sha256_file(source)
    if actual_sha256 != expected_sha256:
        raise ContractError(
            "ACF SHA256 与当前配置合同不匹配: expected=%s actual=%s"
            % (expected_sha256, actual_sha256)
        )
    return {
        "config_role": matched_role,
        "path": source,
        "sha256": actual_sha256,
    }


def audit(adapter: DesktopAdapter, config: dict[str, Any] | None = None) -> dict[str, Any]:
    data = adapter.export_acf_bytes()
    if not isinstance(data, bytes) or not data:
        raise ContractError("DSO adapter 导出的 ACF 必须是非空 bytes")
    active = adapter.get_active_configuration()
    if not isinstance(active, str) or not active.strip():
        raise ContractError("DSO adapter 活动配置读回无效")
    return make_receipt(
        "dso_audit",
        config,
        acf_sha256=sha256_bytes(data),
        acf_size=len(data),
        active_configuration=active,
        acf_content_in_receipt=False,
        mutated=False,
    )


def transaction_intent(
    config: dict[str, Any],
    operation: str,
    acf_path: str | Path,
) -> dict[str, Any]:
    if operation not in ("configure", "restore"):
        raise ContractError("DSO operation 仅允许 configure/restore")
    assert_profile_command(config, "dso-" + operation, execute=False)
    approved = approved_acf_input(config, operation, acf_path)
    path = approved["path"]
    active_key = (
        "desired_active_configuration"
        if operation == "configure"
        else "restore_active_configuration"
    )
    return make_receipt(
        "dso_%s_intent" % operation,
        config,
        acf_sha256=approved["sha256"],
        acf_config_role=approved["config_role"],
        target_active_configuration=config["dso"][active_key],
        mutation_mode=config["dso"]["mutation_mode"],
        state="not_submitted",
        adapter_invoked=False,
        registry_accessed=False,
        requires_external_audited_adapter=True,
        acf_content_in_receipt=False,
    )


def _rollback(
    adapter: DesktopAdapter,
    before: bytes,
    before_active_configuration: str,
) -> tuple[str, str]:
    with tempfile.NamedTemporaryFile(
        prefix="hfss_sbr_rollback_", suffix=".acf", delete=False
    ) as stream:
        path = Path(stream.name)
    try:
        path.write_bytes(before)
        adapter.import_acf_file(path)
        adapter.set_active_configuration(before_active_configuration)
        restored = adapter.export_acf_bytes()
        if sha256_bytes(restored) != sha256_bytes(before):
            raise ContractError("DSO 回滚读回校验失败")
        restored_active = adapter.get_active_configuration()
        if restored_active != before_active_configuration:
            raise ContractError("DSO 活动配置回滚读回校验失败")
        return sha256_bytes(restored), restored_active
    finally:
        if path.exists():
            path.unlink()


def _apply(
    adapter: DesktopAdapter,
    config: dict[str, Any],
    cli_flag: bool,
    acf_path: str | Path,
    operation: str,
) -> dict[str, Any]:
    assert_profile_command(config, "dso-" + operation, execute=True)
    gate_registry(config, cli_flag)
    approved = approved_acf_input(config, operation, acf_path)
    source = approved["path"]
    desired = source.read_bytes()
    before = adapter.export_acf_bytes()
    if not before:
        raise ContractError("DSO 修改前无法导出有效 ACF")
    before_active = adapter.get_active_configuration()
    if not isinstance(before_active, str) or not before_active.strip():
        raise ContractError("DSO 修改前活动配置读回无效")
    active_key = (
        "desired_active_configuration"
        if operation == "configure"
        else "restore_active_configuration"
    )
    desired_active = config["dso"][active_key]
    desired_hash = sha256_bytes(desired)
    before_hash = sha256_bytes(before)
    try:
        adapter.import_acf_file(source)
        adapter.set_active_configuration(desired_active)
        after = adapter.export_acf_bytes()
        after_hash = sha256_bytes(after)
        if after_hash != desired_hash:
            raise ContractError("DSO 导入后读回 SHA256 不匹配")
        after_active = adapter.get_active_configuration()
        if after_active != desired_active:
            raise ContractError("DSO 活动配置切换后读回不匹配")
    except Exception as exc:
        try:
            rollback_hash, rollback_active = _rollback(
                adapter,
                before,
                before_active,
            )
        except Exception as rollback_exc:
            raise ContractError(
                "DSO %s 失败且回滚验证失败: %s / %s"
                % (operation, exc, rollback_exc)
            ) from rollback_exc
        raise ContractError(
            "DSO %s 失败；已验证回滚至 %s / %s: %s"
            % (operation, rollback_hash, rollback_active, exc)
        ) from exc
    return make_receipt(
        "dso_%s" % operation,
        config,
        before_sha256=before_hash,
        desired_sha256=desired_hash,
        after_sha256=after_hash,
        before_active_configuration=before_active,
        desired_active_configuration=desired_active,
        after_active_configuration=after_active,
        active_configuration_readback_verified=True,
        readback_verified=True,
        rollback_required=False,
        source="acf_import",
        acf_content_in_receipt=False,
        mutated=before_hash != after_hash,
    )


def configure(
    adapter: DesktopAdapter,
    config: dict[str, Any],
    allow_registry_mutation: bool,
    acf_path: str | Path,
) -> dict[str, Any]:
    return _apply(adapter, config, allow_registry_mutation, acf_path, "configure")


def restore(
    adapter: DesktopAdapter,
    config: dict[str, Any],
    allow_registry_mutation: bool,
    backup_acf_path: str | Path,
) -> dict[str, Any]:
    return _apply(
        adapter, config, allow_registry_mutation, backup_acf_path, "restore"
    )
