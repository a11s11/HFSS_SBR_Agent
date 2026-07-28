"""Unified offline-safe command line for the HFSS SBR+ public skill."""
from __future__ import annotations

import argparse
import json
import math
import os
import secrets
import sys
from pathlib import Path
from typing import Any

from _common import (
    ContractError,
    assert_preflight_paths,
    atomic_create_json,
    atomic_json,
    canonical_json_hash,
    gate_registry,
    gate_solve,
    make_receipt,
    read_config,
    read_v1_config_for_migration,
    resolve_output,
    sha256_file,
    utc_now,
)
from hfss_sbr_attach import attachment_contract
from hfss_sbr_batch import (
    execution_intent,
    expected_variations,
    reconcile_checkpoint,
)
from hfss_sbr_build_ironpython import generate
from hfss_sbr_dso import approved_acf_input, transaction_intent
from hfss_sbr_dso_desktopplugin import execute_dso_action
from hfss_sbr_live_runner import (
    LiveExecutionError,
    create_live_request,
    execute_live_request,
)
from hfss_sbr_postprocess import (
    process_csv_pair,
    process_nfd_pair,
    subtract_background,
    synthesize,
)
from hfss_sbr_profiles import (
    assert_profile_command,
    compatibility_matrix,
    load_profile_descriptor,
    load_profile_sbr_contract,
    profile_binding,
)
from hfss_sbr_receipts import make_shareable_artifact, read_json_object
from hfss_sbr_validate import validate
from hfss_sbr_validate import validate_source_adapter

LIVE_DISPATCH_SCHEMA = "hfss_sbr_agent/live_dispatch_reservation/v1"


def _reserve_live_receipt(
    config_path: str,
    receipt_path: str,
    command: str,
) -> dict[str, Any]:
    """Atomically reserve the final receipt before any live attachment."""
    config = read_config(config_path)
    max_length = int(config["validation"]["max_path_length"])
    output = resolve_output(receipt_path, max_len=max_length)
    receipt_root = Path(config["exports"]["receipt_dir"]).resolve()
    try:
        output.relative_to(receipt_root)
    except ValueError as exc:
        raise ContractError(
            "live receipt must be inside exports.receipt_dir"
        ) from exc
    receipt_root.mkdir(parents=True, exist_ok=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    output = output.resolve()
    try:
        output.relative_to(receipt_root.resolve())
    except ValueError as exc:
        raise ContractError(
            "live receipt parent escaped exports.receipt_dir"
        ) from exc
    token = secrets.token_hex(32)
    marker = {
        "schema_version": LIVE_DISPATCH_SCHEMA,
        "created_utc": utc_now(),
        "status": "reserved_before_live_attachment",
        "command": command,
        "reservation_token": token,
        "config_semantic_sha256": canonical_json_hash(config),
        "profile": profile_binding(config),
        "formal_completion_created": False,
    }
    encoded = (
        json.dumps(marker, ensure_ascii=False, indent=2, sort_keys=True)
        + "\n"
    ).encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    try:
        descriptor = os.open(str(output), flags, 0o600)
    except FileExistsError as exc:
        raise ContractError(
            "live receipt already exists; refusing to overwrite"
        ) from exc
    try:
        view = memoryview(encoded)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("receipt reservation write returned zero bytes")
            view = view[written:]
        os.fsync(descriptor)
    except Exception:
        os.close(descriptor)
        try:
            output.unlink()
        except OSError:
            pass
        raise
    else:
        os.close(descriptor)
    return {
        "path": str(output),
        "token": token,
        "profile": marker["profile"],
    }


def _assert_live_reservation(
    output: Path,
    reservation: dict[str, Any],
) -> None:
    if output != Path(reservation["path"]).resolve():
        raise ContractError("live receipt reservation path mismatch")
    try:
        marker = json.loads(output.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError("live receipt reservation cannot be verified") from exc
    if (
        not isinstance(marker, dict)
        or marker.get("schema_version") != LIVE_DISPATCH_SCHEMA
        or marker.get("reservation_token") != reservation["token"]
        or marker.get("status") != "reserved_before_live_attachment"
    ):
        raise ContractError("live receipt reservation changed before commit")
    if marker.get("profile") != reservation["profile"]:
        raise ContractError(
            "live receipt reservation profile binding changed before commit"
        )


def _emit(
    result: dict[str, Any],
    receipt_path: str | None,
    *,
    shareable: bool = False,
    config_path: str | None = None,
    local_receipt_root: str | Path | None = None,
    live_reservation: dict[str, Any] | None = None,
) -> int:
    emitted = make_shareable_artifact(result) if shareable else result
    if receipt_path:
        if live_reservation is not None:
            if shareable:
                raise ContractError(
                    "live execution receipts cannot be emitted as shareable"
                )
            output = Path(receipt_path).resolve()
            _assert_live_reservation(output, live_reservation)
        else:
            output = resolve_output(receipt_path)
        if not shareable:
            if config_path is not None:
                config = read_config(config_path)
                receipt_root = Path(config["exports"]["receipt_dir"]).resolve()
                boundary_label = "exports.receipt_dir"
            elif local_receipt_root is not None:
                receipt_root = Path(local_receipt_root).resolve()
                boundary_label = "identity evidence 所在目录"
            else:
                raise ContractError(
                    "本地回执缺少受约束的输出根；外发副本请使用 --shareable"
                )
            try:
                if config_path is None:
                    if output.parent != receipt_root:
                        raise ValueError("attached receipt parent mismatch")
                else:
                    output.relative_to(receipt_root)
            except ValueError as exc:
                raise ContractError(
                    "本地可追溯回执必须位于 %s 内；外发副本请使用 --shareable"
                    % boundary_label
                ) from exc
        atomic_json(output, emitted)
    print(json.dumps(emitted, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def _add_config(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", required=True)
    parser.add_argument("--receipt")
    parser.add_argument(
        "--shareable",
        action="store_true",
        help="redact stdout and --receipt into a non-operational shareable artifact",
    )


def _read_complex_json(value: str, name: str) -> list[complex]:
    try:
        raw = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ContractError("%s 必须是 JSON 数组" % name) from exc
    if not isinstance(raw, list):
        raise ContractError("%s 必须是 JSON 数组" % name)
    result: list[complex] = []
    for index, item in enumerate(raw):
        try:
            if isinstance(item, list) and len(item) == 2:
                value_complex = complex(float(item[0]), float(item[1]))
            else:
                value_complex = complex(item)
        except (TypeError, ValueError) as exc:
            raise ContractError("%s[%d] 不是复数" % (name, index)) from exc
        if not math.isfinite(value_complex.real) or not math.isfinite(value_complex.imag):
            raise ContractError("%s[%d] 含 NaN/Inf" % (name, index))
        result.append(value_complex)
    return result


def _audit(config_path: str) -> dict[str, Any]:
    config = read_config(config_path)
    workspace = Path(config["workspace"]).resolve()
    run_root = Path(config["run_root"]).resolve()
    project = Path(config["project_path"]).resolve()
    return make_receipt(
        "audit",
        config,
        config_path=str(Path(config_path).resolve()),
        config_sha256=sha256_file(config_path),
        config_semantic_sha256=canonical_json_hash(config),
        schema_pass=True,
        toolchain_contract_pass=True,
        path_relationship_pass=True,
        filesystem_observation={
            "workspace_exists": workspace.is_dir(),
            "run_root_exists": run_root.exists(),
            "project_exists": project.exists(),
        },
        mutation_performed=False,
    )


def _preflight(config_path: str) -> dict[str, Any]:
    config = read_config(config_path)
    paths = assert_preflight_paths(config)
    adapter = validate_source_adapter(config)
    return make_receipt(
        "preflight",
        config,
        config_sha256=sha256_file(config_path),
        toolchain_version=config["toolchain"]["product_version"],
        host=config["toolchain"]["host"],
        path_gates=paths,
        source_adapter=adapter,
        solver_started=False,
        registry_accessed=False,
        **{"pass": True},
    )


def _status(config_path: str, checkpoint: str | None) -> dict[str, Any]:
    config = read_config(config_path)
    if checkpoint:
        return reconcile_checkpoint(checkpoint, config)
    project = Path(config["project_path"]).resolve()
    run_root = Path(config["run_root"]).resolve()
    return make_receipt(
        "status",
        config,
        state="no_checkpoint_supplied",
        run_root_exists=run_root.exists(),
        project_exists=project.exists(),
        expected_variations=expected_variations(config),
        result_present_variations=[],
        validated_result_artifacts=[],
        missing_variations=expected_variations(config),
        all_results_present=False,
        completion_claimed=False,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hfss_sbr.py",
        description="Version-profiled HFSS SBR+ offline-safe workflow",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    for name in ("audit", "preflight"):
        sub = commands.add_parser(name)
        _add_config(sub)
    status = commands.add_parser("status")
    _add_config(status)
    status.add_argument("--checkpoint")

    build = commands.add_parser("build")
    _add_config(build)
    build.add_argument("--output", required=True)
    build.add_argument("--overwrite", action="store_true")
    build.add_argument("--execute", action="store_true")
    build.add_argument("--identity-evidence")

    attached = commands.add_parser("attached-pre")
    attached.add_argument("--identity-evidence", required=True)
    attached.add_argument("--receipt")
    attached.add_argument(
        "--shareable",
        action="store_true",
        help="redact stdout and --receipt into a non-operational shareable artifact",
    )

    for name in ("dso-audit", "dso-configure", "dso-restore"):
        sub = commands.add_parser(name)
        _add_config(sub)
        sub.add_argument("--acf", required=True)
        sub.add_argument("--execute", action="store_true")
        sub.add_argument("--identity-evidence")
        if name != "dso-audit":
            sub.add_argument("--allow-registry-mutation", action="store_true")
            sub.add_argument("--rollback-acf")

    for name in ("pilot", "run"):
        sub = commands.add_parser(name)
        _add_config(sub)
        sub.add_argument("--allow-solve", action="store_true")
        sub.add_argument("--output", required=True)
        sub.add_argument("--execute", action="store_true")
        sub.add_argument("--identity-evidence")
        sub.add_argument("--payload")

    resume = commands.add_parser("resume")
    _add_config(resume)
    resume.add_argument("--checkpoint", required=True)
    resume.add_argument("--allow-solve", action="store_true")
    resume.add_argument("--execute", action="store_true")
    resume.add_argument("--identity-evidence")
    resume.add_argument("--payload")
    resume.add_argument(
        "--controller-timeout-observed",
        action="store_true",
    )

    post = commands.add_parser("postprocess")
    _add_config(post)
    post.add_argument("--measured")
    post.add_argument("--background")
    post.add_argument("--measured-nfd")
    post.add_argument("--measured-nfd-evidence")
    post.add_argument("--background-nfd")
    post.add_argument("--background-nfd-evidence")
    post.add_argument("--measured-csv")
    post.add_argument("--measured-csv-evidence")
    post.add_argument("--background-csv")
    post.add_argument("--background-csv-evidence")
    post.add_argument("--component")
    post.add_argument("--weights")
    post.add_argument("--non-hermitian", action="store_true")

    validator = commands.add_parser("validate")
    _add_config(validator)
    validator.add_argument("--nfd", action="append", default=[])
    validator.add_argument(
        "--nfd-evidence",
        action="append",
        default=[],
    )
    validator.add_argument("--csv", action="append", default=[])
    validator.add_argument(
        "--csv-evidence",
        action="append",
        default=[],
    )
    validator.add_argument("--input-receipt", action="append", default=[])
    validator.add_argument("--script", action="append", default=[])
    validator.add_argument(
        "--script-mode",
        choices=("strict", "model_payload"),
        default="strict",
    )

    redactor = commands.add_parser("redact-receipt")
    redactor.add_argument("--input", required=True)
    redactor.add_argument("--output", required=True)

    commands.add_parser("compatibility")
    migration = commands.add_parser("migrate-config")
    migration.add_argument("--config", required=True)
    migration.add_argument("--output", required=True)

    commands.add_parser("selfcheck")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    desktop_factory: Any | None = None,
    compile_probe_runner: Any | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    live_reservation: dict[str, Any] | None = None

    def emit(
        result: dict[str, Any],
        receipt_path: str | None,
        **kwargs: Any,
    ) -> int:
        return _emit(
            result,
            receipt_path,
            live_reservation=live_reservation,
            **kwargs,
        )

    try:
        if args.command == "compatibility":
            print(
                json.dumps(
                    compatibility_matrix(),
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0
        if args.command == "migrate-config":
            migrated = read_v1_config_for_migration(args.config)
            output = resolve_output(args.output)
            atomic_create_json(output, migrated)
            print(
                json.dumps(
                    migrated,
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0
        if getattr(args, "config", None):
            command_config = read_config(args.config)
            assert_profile_command(
                command_config,
                args.command,
                execute=bool(getattr(args, "execute", False)),
            )
        if getattr(args, "execute", False):
            if not getattr(args, "receipt", None):
                raise ContractError(
                    "all live --execute commands require a persistent --receipt "
                    "inside exports.receipt_dir"
                )
            if getattr(args, "shareable", False):
                raise ContractError(
                    "live --execute refuses --shareable; redact a separate copy "
                    "after preserving the local operational receipt"
                )
            live_reservation = _reserve_live_receipt(
                args.config,
                args.receipt,
                args.command,
            )
        if args.command == "audit":
            return emit(
                _audit(args.config),
                args.receipt,
                shareable=args.shareable,
                config_path=args.config,
            )
        if args.command == "preflight":
            return emit(
                _preflight(args.config),
                args.receipt,
                shareable=args.shareable,
                config_path=args.config,
            )
        if args.command == "status":
            return emit(
                _status(args.config, args.checkpoint),
                args.receipt,
                shareable=args.shareable,
                config_path=args.config,
            )
        if args.command == "build":
            if args.execute and not args.identity_evidence:
                raise ContractError(
                    "build --execute 必须提供 --identity-evidence"
                )
            if not args.execute and args.identity_evidence:
                raise ContractError(
                    "--identity-evidence 仅在显式 --execute 时使用"
                )
            config = read_config(args.config)
            result = generate(config, args.output, overwrite=args.overwrite)
            if args.execute:
                request = create_live_request(
                    "build",
                    args.config,
                    args.output,
                    args.identity_evidence,
                )
                result = execute_live_request(
                    request,
                    allow_production=True,
                    desktop_factory=desktop_factory,
                    compile_probe_runner=compile_probe_runner,
                )
            return emit(
                result,
                args.receipt,
                shareable=args.shareable,
                config_path=args.config,
            )
        if args.command == "attached-pre":
            result = attachment_contract(args.identity_evidence)
            return emit(
                result,
                args.receipt,
                shareable=args.shareable,
                local_receipt_root=Path(args.identity_evidence).resolve().parent,
            )
        if args.command.startswith("dso-"):
            config = read_config(args.config)
            operation = args.command.removeprefix("dso-")
            identity_evidence = getattr(args, "identity_evidence", None)
            rollback_acf = getattr(args, "rollback_acf", None)
            if args.execute and not identity_evidence:
                raise ContractError(
                    "%s --execute 必须提供 --identity-evidence"
                    % args.command
                )
            if (
                args.execute
                and operation != "audit"
                and not rollback_acf
            ):
                raise ContractError(
                    "%s --execute 必须显式提供 --rollback-acf"
                    % args.command
                )
            if not args.execute and (identity_evidence or rollback_acf):
                raise ContractError(
                    "DSO 实时参数仅在显式 --execute 时使用"
                )
            if args.execute:
                result = execute_dso_action(
                    operation,
                    config,
                    args.acf,
                    identity_evidence,
                    rollback_acf_path=rollback_acf,
                    allow_registry_mutation=getattr(
                        args,
                        "allow_registry_mutation",
                        False,
                    ),
                    allow_production=True,
                    desktop_factory=desktop_factory,
                )
            elif operation == "audit":
                approved = approved_acf_input(
                    config,
                    "audit",
                    args.acf,
                )
                result = make_receipt(
                    "dso_audit_file",
                    config,
                    acf_sha256=approved["sha256"],
                    acf_config_role=approved["config_role"],
                    acf_content_in_receipt=False,
                    mutation_performed=False,
                )
            else:
                gate_registry(config, args.allow_registry_mutation)
                result = transaction_intent(config, operation, args.acf)
            return emit(
                result,
                args.receipt,
                shareable=args.shareable,
                config_path=args.config,
            )
        if args.command in ("pilot", "run"):
            if args.execute and (
                not args.identity_evidence or not args.payload
            ):
                raise ContractError(
                    "%s --execute 必须同时提供 --identity-evidence 和 --payload"
                    % args.command
                )
            if not args.execute and (args.identity_evidence or args.payload):
                raise ContractError(
                    "--identity-evidence/--payload 仅在显式 --execute 时使用"
                )
            config = read_config(args.config)
            gate_solve(config, args.allow_solve)
            variations = expected_variations(config)
            selected = variations[:1] if args.command == "pilot" else variations
            result = execution_intent(
                config, "%s_execution_payload" % args.command, selected
            )
            output = resolve_output(
                args.output, max_len=config["validation"]["max_path_length"]
            )
            try:
                output.relative_to(Path(config["exports"]["payload_dir"]).resolve())
            except ValueError as exc:
                raise ContractError(
                    "pilot/run 输出必须位于 exports.payload_dir 内"
                ) from exc
            atomic_json(output, result)
            if args.execute:
                request = create_live_request(
                    args.command,
                    args.config,
                    args.payload,
                    args.identity_evidence,
                )
                result = execute_live_request(
                    request,
                    allow_solve=args.allow_solve,
                    allow_production=True,
                    desktop_factory=desktop_factory,
                )
            return emit(
                result,
                args.receipt,
                shareable=args.shareable,
                config_path=args.config,
            )
        if args.command == "resume":
            live_options = (
                args.identity_evidence
                or args.payload
                or args.controller_timeout_observed
                or args.allow_solve
            )
            if args.execute and (
                not args.identity_evidence or not args.payload
            ):
                raise ContractError(
                    "resume --execute 必须同时提供 --identity-evidence 和 --payload"
                )
            if not args.execute and live_options:
                raise ContractError(
                    "resume 实时参数仅在显式 --execute 时使用"
                )
            config = read_config(args.config)
            result = reconcile_checkpoint(args.checkpoint, config)
            if args.execute:
                gate_solve(config, args.allow_solve)
                missing = result["missing_variations"]
                if missing:
                    request = create_live_request(
                        "resume",
                        args.config,
                        args.payload,
                        args.identity_evidence,
                        missing_variations=missing,
                        controller_timeout_observed=(
                            args.controller_timeout_observed
                        ),
                        checkpoint_path=args.checkpoint,
                    )
                    result = execute_live_request(
                        request,
                        allow_solve=args.allow_solve,
                        allow_production=True,
                        desktop_factory=desktop_factory,
                    )
            return emit(
                result,
                args.receipt,
                shareable=args.shareable,
                config_path=args.config,
            )
        if args.command == "postprocess":
            config = read_config(args.config)
            weights = (
                None
                if args.weights is None
                else _read_complex_json(args.weights, "weights")
            )
            json_requested = (
                args.measured is not None or args.background is not None
            )
            nfd_requested = (
                args.measured_nfd is not None
                or args.background_nfd is not None
                or args.measured_nfd_evidence is not None
                or args.background_nfd_evidence is not None
            )
            csv_requested = (
                args.measured_csv is not None
                or args.background_csv is not None
                or args.measured_csv_evidence is not None
                or args.background_csv_evidence is not None
            )
            if sum(
                bool(item)
                for item in (
                    json_requested,
                    nfd_requested,
                    csv_requested,
                )
            ) != 1:
                raise ContractError(
                    "postprocess must select exactly one input mode: "
                    "JSON, profile-bound NFD, or historical CSV"
                )
            if json_requested:
                if args.measured is None or args.background is None:
                    raise ContractError(
                        "JSON 模式必须同时提供 --measured 和 --background"
                    )
                if args.component is not None:
                    raise ContractError(
                        "--component 仅用于 NFD 输入模式"
                    )
                measured = _read_complex_json(args.measured, "measured")
                background = _read_complex_json(
                    args.background,
                    "background",
                )
                fields = subtract_background(measured, background)
                combined = synthesize(
                    fields,
                    weights,
                    hermitian=not args.non_hermitian,
                )
                input_fields: dict[str, Any] = {
                    "input_mode": "json_complex_vectors",
                }
            elif nfd_requested:
                if (
                    args.measured_nfd_evidence is None
                    or args.background_nfd_evidence is None
                ):
                    raise ContractError(
                        "NFD mode requires measured/background provenance "
                        "evidence"
                    )
                if (
                    args.measured_nfd is None
                    or args.background_nfd is None
                    or args.component is None
                ):
                    raise ContractError(
                        "NFD 模式必须同时提供 --measured-nfd、"
                        "--background-nfd 和 --component"
                    )
                processed = process_nfd_pair(
                    args.measured_nfd,
                    args.background_nfd,
                    config,
                    measured_provenance=args.measured_nfd_evidence,
                    background_provenance=args.background_nfd_evidence,
                    component=args.component,
                    weights=weights,
                    hermitian=not args.non_hermitian,
                )
                fields = processed["background_subtracted"]
                combined = processed["synthesized"]
                input_fields = {
                    "input_mode": "validated_nfd_component",
                    "component": processed["component"],
                    "coordinates": processed["coordinates"],
                    "measured_nfd": processed["measured_audit"],
                    "background_nfd": processed["background_audit"],
                }
            else:
                if (
                    args.measured_csv_evidence is None
                    or args.background_csv_evidence is None
                ):
                    raise ContractError(
                        "historical CSV mode requires measured/background "
                        "provenance evidence"
                    )
                if (
                    args.measured_csv is None
                    or args.background_csv is None
                    or args.component is None
                ):
                    raise ContractError(
                        "historical CSV mode requires measured/background "
                        "CSV paths and --component"
                    )
                processed = process_csv_pair(
                    args.measured_csv,
                    args.background_csv,
                    config,
                    measured_provenance=args.measured_csv_evidence,
                    background_provenance=args.background_csv_evidence,
                    component=args.component,
                    weights=weights,
                    hermitian=not args.non_hermitian,
                )
                fields = processed["background_subtracted"]
                combined = processed["synthesized"]
                input_fields = {
                    "input_mode": (
                        "validated_historical_csv_component"
                    ),
                    "component": processed["component"],
                    "coordinates": processed["coordinates"],
                    "measured_csv": processed["measured_audit"],
                    "background_csv": processed["background_audit"],
                }
            result = make_receipt(
                "postprocess",
                config,
                background_subtracted=[
                    [value.real, value.imag] for value in fields
                ],
                synthesized=[combined.real, combined.imag],
                synthesis="u^H E" if not args.non_hermitian else "u^T E",
                **input_fields,
            )
            return emit(
                result,
                args.receipt,
                shareable=args.shareable,
                config_path=args.config,
            )
        if args.command == "validate":
            result = validate(
                config_path=args.config,
                receipt_paths=args.input_receipt,
                nfd_paths=args.nfd,
                nfd_evidence_paths=args.nfd_evidence,
                csv_paths=args.csv,
                csv_evidence_paths=args.csv_evidence,
                script_paths=args.script,
                script_mode=args.script_mode,
            )
            config = read_config(args.config)
            return emit(
                make_receipt("validate", config, result=result, **{"pass": True}),
                args.receipt,
                shareable=args.shareable,
                config_path=args.config,
            )
        if args.command == "redact-receipt":
            result = make_shareable_artifact(read_json_object(args.input))
            output = resolve_output(args.output)
            atomic_json(output, result)
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        if args.command == "selfcheck":
            import hfss_sbr_selfcheck

            return hfss_sbr_selfcheck.main()
        raise ContractError("未知命令")
    except LiveExecutionError as exc:
        try:
            emit(
                exc.receipt,
                getattr(args, "receipt", None),
                shareable=getattr(args, "shareable", False),
                config_path=getattr(args, "config", None),
            )
        except (ContractError, PermissionError, ValueError, OSError) as emit_error:
            print(
                "ERROR: live receipt commit failed; reservation was retained: %s"
                % emit_error,
                file=sys.stderr,
            )
        print("ERROR: %s" % exc, file=sys.stderr)
        if exc.receipt.get("status") == "user_interrupted_solver_state_unknown":
            return 130
        return 2
    except (
        ContractError,
        PermissionError,
        ValueError,
        TypeError,
        OSError,
        KeyError,
    ) as exc:
        if live_reservation is not None:
            try:
                config = read_config(getattr(args, "config"))
                emit(
                    make_receipt(
                        "live_dispatch_failure",
                        config,
                        status="rejected_before_live_action",
                        command=getattr(args, "command", "unknown"),
                        error_type=type(exc).__name__,
                        error_message=str(exc),
                        formal_completion_created=False,
                    ),
                    getattr(args, "receipt", None),
                    config_path=getattr(args, "config", None),
                )
            except (ContractError, PermissionError, ValueError, OSError) as emit_error:
                print(
                    "ERROR: live failure receipt commit failed; "
                    "reservation was retained: %s" % emit_error,
                    file=sys.stderr,
                )
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
