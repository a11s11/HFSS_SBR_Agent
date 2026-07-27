"""Fixed HFSS 2026.1 DesktopPlugin production boundary.

This module deliberately has no configurable module or adapter path.  The
caller must already be running from the AEDT-bundled CPython environment with
the vendor DesktopPlugin modules on ``sys.path``.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any


class DesktopPluginRuntimeError(RuntimeError):
    """The fixed production DesktopPlugin boundary could not be established."""


def _ansysem_install_root() -> Path:
    executable = Path(sys.executable).resolve()
    for parent in (executable.parent, *executable.parents):
        if (
            parent.name.casefold() == "ansysem"
            and "v261" in str(parent).casefold()
        ):
            return parent.resolve()
    raise DesktopPluginRuntimeError(
        "cannot resolve the HFSS 2026.1 AnsysEM root from bundled CPython"
    )


def _bundled_ironpython_executable() -> Path:
    candidate = (
        _ansysem_install_root()
        / "common"
        / "IronPython"
        / "ipy64.exe"
    ).resolve()
    if not candidate.is_file():
        raise DesktopPluginRuntimeError(
            "the same HFSS installation has no bundled IronPython executable"
        )
    return candidate


def _module_is_under(module: Any, root: Path) -> bool:
    raw = getattr(module, "__file__", None)
    if not isinstance(raw, str) or not raw:
        return False
    try:
        Path(raw).resolve().relative_to(root)
    except (OSError, ValueError):
        return False
    return True


def _load_module_from_file(name: str, path: Path, root: Path) -> Any:
    existing = sys.modules.get(name)
    if existing is not None:
        if not _module_is_under(existing, root):
            raise DesktopPluginRuntimeError(
                "refusing shadowed DesktopPlugin module: %s" % name
            )
        return existing
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise DesktopPluginRuntimeError(
            "cannot create a fixed module spec for %s" % name
        )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    if not _module_is_under(module, root):
        sys.modules.pop(name, None)
        raise DesktopPluginRuntimeError(
            "loaded DesktopPlugin module escaped the fixed install root"
        )
    return module


def _load_fixed_script_env() -> Any:
    root = (
        _ansysem_install_root() / "PythonFiles" / "DesktopPlugin"
    ).resolve()
    script_env_path = root / "ScriptEnv.py"
    plugin_path = root / "PyDesktopPlugin.py"
    if not script_env_path.is_file() or not plugin_path.is_file():
        raise DesktopPluginRuntimeError(
            "fixed HFSS 2026.1 DesktopPlugin files are missing"
        )
    root_text = str(root)
    inserted = not sys.path or sys.path[0] != root_text
    if inserted:
        sys.path.insert(0, root_text)
    try:
        _load_module_from_file("PyDesktopPlugin", plugin_path, root)
        script_env = _load_module_from_file("ScriptEnv", script_env_path, root)
    finally:
        if inserted and sys.path and sys.path[0] == root_text:
            sys.path.pop(0)
    if not _module_is_under(script_env, root):
        raise DesktopPluginRuntimeError(
            "ScriptEnv provenance does not match the fixed installation"
        )
    plugin = sys.modules.get("PyDesktopPlugin")
    if plugin is None or not _module_is_under(plugin, root):
        raise DesktopPluginRuntimeError(
            "PyDesktopPlugin provenance does not match the fixed installation"
        )
    return script_env


def run_bundled_ironpython_compile_probe(
    *,
    payload_path: Path,
    payload_sha256: str,
    source_adapter_sha256: str,
    identity_evidence_sha256: str,
    live_identity: dict[str, Any],
) -> dict[str, Any]:
    """Compile the complete payload with the same AEDT installation's IPy 2.7.

    The caller invokes this only after DesktopPlugin connection and live
    identity readback.  No caller-supplied probe receipt is trusted.
    """
    _assert_bundled_cpython()
    payload = Path(payload_path).resolve()
    if not payload.is_file():
        raise DesktopPluginRuntimeError("compile-probe payload is missing")
    probe = Path(__file__).with_name("ironpython_compile_probe.py").resolve()
    if not probe.is_file():
        raise DesktopPluginRuntimeError("fixed compile-probe script is missing")
    command = [
        str(_bundled_ironpython_executable()),
        str(probe),
        str(payload),
        payload_sha256,
        source_adapter_sha256,
        identity_evidence_sha256,
        str(live_identity["pid"]),
        str(live_identity["version"]),
    ]
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(payload.parent),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DesktopPluginRuntimeError(
            "bundled IronPython compile probe failed to launch: %s" % exc
        ) from exc
    lines = [
        line for line in completed.stdout.splitlines() if line.strip()
    ]
    if completed.returncode != 0 or completed.stderr.strip() or len(lines) != 1:
        raise DesktopPluginRuntimeError(
            "bundled IronPython compile probe returned invalid process evidence"
        )
    try:
        result = json.loads(lines[0])
    except (TypeError, json.JSONDecodeError) as exc:
        raise DesktopPluginRuntimeError(
            "bundled IronPython compile probe did not return one JSON object"
        ) from exc
    if not isinstance(result, dict):
        raise DesktopPluginRuntimeError(
            "bundled IronPython compile probe root is not an object"
        )
    return result


def _assert_bundled_cpython() -> None:
    executable = str(Path(sys.executable).resolve()).lower()
    if (
        sys.implementation.name != "cpython"
        or "ansysem" not in executable
        or "v261" not in executable
    ):
        raise DesktopPluginRuntimeError(
            "实时执行只允许 HFSS 2026.1 自带 CPython；普通 CPython 默认拒绝"
        )


class DesktopPluginConnection:
    """One attached DesktopPlugin context with idempotence-forbidden release."""

    def __init__(
        self,
        script_env: Any,
        session_module: Any,
        desktop: Any,
        host: str,
        port: int,
    ):
        self.script_env = script_env
        self.session_module = session_module
        self.desktop = desktop
        self.host = host
        self.port = port
        self._released = False

    def release(self) -> None:
        if self._released:
            raise DesktopPluginRuntimeError(
                "ScriptEnv.Release 已调用，拒绝重复释放"
            )
        self._released = True
        self.script_env.Release(self.session_module)


class FixedDesktopPluginFactory:
    """Connect only through the fixed vendor ``ScriptEnv`` import."""

    adapter_id = "hfss2026.1-bundled-cpython-desktopplugin"

    def connect(self, host: str, port: int) -> DesktopPluginConnection:
        if host != "localhost":
            raise DesktopPluginRuntimeError("DesktopPlugin 仅允许 localhost")
        if type(port) is not int or not 1 <= port <= 65535:
            raise DesktopPluginRuntimeError("DesktopPlugin 端口无效")
        _assert_bundled_cpython()
        script_env = _load_fixed_script_env()
        session_module = sys.modules["__main__"]
        try:
            script_env.Connect("localhost", port)
        except Exception:
            proxy_names = (
                "oAnsoftApplication",
                "oDesktop",
                "oProject",
                "oDesign",
                "oEditor",
            )
            if any(
                getattr(session_module, name, None) is not None
                for name in proxy_names
            ):
                script_env.Release(session_module)
            raise
        desktop = getattr(session_module, "oDesktop", None)
        if desktop is None:
            script_env.Release(session_module)
            raise DesktopPluginRuntimeError(
                "ScriptEnv.Connect 返回后未取得 oDesktop"
            )
        return DesktopPluginConnection(
            script_env,
            session_module,
            desktop,
            host,
            port,
        )


def production_factory() -> FixedDesktopPluginFactory:
    """Return the only supported production connection factory."""
    return FixedDesktopPluginFactory()
