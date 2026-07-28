"""Offline CLI integration tests for explicit DesktopPlugin execution."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from _common import atomic_json, read_config, sha256_file, utc_now
from hfss_sbr import main as cli_main
from hfss_sbr_batch import expected_variations, new_checkpoint
from hfss_sbr_build_ironpython import (
    MODEL_FINGERPRINT_VARIABLE,
    generate,
    model_contract_fingerprint,
)
from hfss_sbr_selfcheck import sample_config
from hfss_sbr_profiles import profile_binding


class _Optimetrics:
    def __init__(self, calls):
        self.calls = calls

    def GetSetupNames(self):
        return ["AngleSweep"]

    def SolveSetup(self, name):
        self.calls.append(("SolveSetup", name))


class _Analysis:
    def GetSetups(self):
        return ["SBRSetup"]


class _Design:
    model_fingerprint = ""

    def __init__(self, calls):
        self.calls = calls
        self.value = "0deg"
        self.optimetrics = _Optimetrics(calls)

    def GetName(self):
        return "RotatingFinitePlate"

    def GetModule(self, name):
        if name == "Optimetrics":
            return self.optimetrics
        return _Analysis()

    def ChangeProperty(self, value):
        self.value = value[1][2][1][2]
        self.calls.append(("ChangeProperty", self.value))

    def GetVariableValue(self, name):
        if name == MODEL_FINGERPRINT_VARIABLE:
            return '"' + self.model_fingerprint + '"'
        return self.value

    def GetNominalVariation(self):
        return "target_angle=" + self.value

    def Analyze(self, setup):
        self.calls.append(("Analyze", setup, self.value))


class _Project:
    def __init__(self, calls, path):
        self.design = _Design(calls)
        self.path = path

    def GetName(self):
        return "PublicSbrExample"

    def GetPath(self):
        return str(self.path)

    def GetActiveDesign(self):
        return self.design


class _Desktop:
    def __init__(self, calls, path):
        self.calls = calls
        self.project = _Project(calls, path)

    def GetVersion(self):
        return "2026.1.0"

    def GetProcessID(self):
        return 4242

    def GetDesktopConfiguration(self):
        return "All"

    def AreThereSimulationsRunning(self):
        self.calls.append(("AreThereSimulationsRunning", False))
        return False

    def GetActiveProject(self):
        return self.project

    def RunScript(self, path):
        self.calls.append(("RunScript", path))


class _Connection:
    def __init__(self, calls, desktop):
        self.calls = calls
        self.desktop = desktop

    def release(self):
        self.calls.append(("Release",))


class _Factory:
    def __init__(self, calls, project_path):
        self.calls = calls
        self.desktop = _Desktop(calls, project_path)

    def connect(self, host, port):
        self.calls.append(("Connect", host, port))
        return _Connection(self.calls, self.desktop)


class CliLiveTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.config = sample_config(self.root)
        _Design.model_fingerprint = model_contract_fingerprint(self.config)
        self.config_path = self.root / "config.json"
        atomic_json(self.config_path, self.config)
        receipt_dir = Path(self.config["exports"]["receipt_dir"])
        receipt_dir.mkdir(parents=True)
        self.identity = receipt_dir / "identity.json"
        atomic_json(
            self.identity,
            {
                "schema_version": (
                    "hfss_sbr_agent/desktop_identity_evidence/v1"
                ),
                "created_utc": utc_now(),
                "host": "localhost",
                "transport": "DesktopPlugin",
                "version": "2026.1",
                "pid": 4242,
                "port": 50123,
                "user": "PUBLIC\\operator",
                "session": 1,
                "creation_time": "2026-01-01T00:00:00Z",
                "desktop_configuration": "All",
                "source_wrapper": "invoke_attached_aedt.ps1",
                "profile": profile_binding(
                    self.config,
                    actual_product_version="2026.1",
                ),
            },
        )

    def tearDown(self):
        self.temporary.cleanup()

    def call(self, argv, factory):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
            io.StringIO()
        ):
            return cli_main(
                argv,
                desktop_factory=factory,
                compile_probe_runner=self.compile_probe_runner,
            )

    def compile_probe_runner(self, **kwargs):
        live = kwargs["live_identity"]
        return {
            "schema_version": "hfss_sbr_agent/ironpython_compile_probe/v2",
            "created_utc": utc_now(),
            "interpreter": "IronPython",
            "version": "2.7.12 (IronPython 2.7 synthetic)",
            "source_role": "payload_with_embedded_source_adapter",
            "source_sha256": kwargs["payload_sha256"],
            "expected_sha256": kwargs["payload_sha256"],
            "source_adapter_sha256": kwargs["source_adapter_sha256"],
            "identity_evidence_sha256": kwargs[
                "identity_evidence_sha256"
            ],
            "desktop_pid": live["pid"],
            "desktop_version": live["version"],
            "compiled": True,
            "pass": True,
            "error_type": "",
            "error": "",
        }

    def test_build_stays_offline_without_execute_then_runs_explicitly(self):
        calls = []
        factory = _Factory(calls, self.config["project_path"])
        payload_one = Path(self.config["exports"]["payload_dir"]) / "offline.py"
        self.assertEqual(
            self.call(
                [
                    "build",
                    "--config",
                    str(self.config_path),
                    "--output",
                    str(payload_one),
                ],
                factory,
            ),
            0,
        )
        self.assertEqual(calls, [])
        payload_two = Path(self.config["exports"]["payload_dir"]) / "live.py"
        self.assertEqual(
            self.call(
                [
                    "build",
                    "--config",
                    str(self.config_path),
                    "--output",
                    str(payload_two),
                    "--execute",
                    "--identity-evidence",
                    str(self.identity),
                    "--receipt",
                    str(
                        Path(self.config["exports"]["receipt_dir"])
                        / "build_live.json"
                    ),
                ],
                factory,
            ),
            0,
        )
        self.assertEqual(calls[0], ("Connect", "localhost", 50123))
        self.assertEqual(calls[-1], ("Release",))
        self.assertEqual(sum(call[0] == "RunScript" for call in calls), 1)

    def test_run_requires_dual_gate_and_calls_solve_setup_once(self):
        self.config["safety"]["allow_solve"] = True
        atomic_json(self.config_path, self.config)
        payload = Path(self.config["exports"]["payload_dir"]) / "model.py"
        payload.parent.mkdir(parents=True, exist_ok=True)
        generate(read_config(self.config_path), payload)
        calls = []
        factory = _Factory(calls, self.config["project_path"])
        rejected_output = payload.parent / "rejected.json"
        self.assertEqual(
            self.call(
                [
                    "run",
                    "--config",
                    str(self.config_path),
                    "--output",
                    str(rejected_output),
                    "--execute",
                    "--identity-evidence",
                    str(self.identity),
                    "--payload",
                    str(payload),
                    "--receipt",
                    str(
                        Path(self.config["exports"]["receipt_dir"])
                        / "run_rejected.json"
                    ),
                ],
                factory,
            ),
            2,
        )
        self.assertEqual(calls, [])
        intent = payload.parent / "run_intent.json"
        self.assertEqual(
            self.call(
                [
                    "run",
                    "--config",
                    str(self.config_path),
                    "--output",
                    str(intent),
                    "--allow-solve",
                    "--execute",
                    "--identity-evidence",
                    str(self.identity),
                    "--payload",
                    str(payload),
                    "--receipt",
                    str(
                        Path(self.config["exports"]["receipt_dir"])
                        / "run_live.json"
                    ),
                ],
                factory,
            ),
            0,
        )
        self.assertEqual(
            [call for call in calls if call[0] == "SolveSetup"],
            [("SolveSetup", "AngleSweep")],
        )
        self.assertEqual(sum(call[0] == "Release" for call in calls), 1)

    def test_live_receipt_is_preflighted_before_any_connection_or_shareable_copy(self):
        self.config["safety"]["allow_solve"] = True
        atomic_json(self.config_path, self.config)
        payload = Path(self.config["exports"]["payload_dir"]) / "model.py"
        payload.parent.mkdir(parents=True, exist_ok=True)
        generate(read_config(self.config_path), payload)
        calls = []
        factory = _Factory(calls, self.config["project_path"])
        outside = self.root / "outside" / "live.json"
        intent = payload.parent / "outside_intent.json"
        common = [
            "run",
            "--config",
            str(self.config_path),
            "--output",
            str(intent),
            "--allow-solve",
            "--execute",
            "--identity-evidence",
            str(self.identity),
            "--payload",
            str(payload),
        ]
        self.assertEqual(
            self.call(common + ["--receipt", str(outside)], factory),
            2,
        )
        self.assertEqual(calls, [])
        self.assertFalse(outside.exists())
        self.assertFalse(outside.parent.exists())
        self.assertFalse(intent.exists())

        receipt_dir = Path(self.config["exports"]["receipt_dir"])
        occupied = receipt_dir / "occupied.json"
        occupied.write_text("do not replace", encoding="utf-8")
        self.assertEqual(
            self.call(common + ["--receipt", str(occupied)], factory),
            2,
        )
        self.assertEqual(calls, [])
        self.assertEqual(
            occupied.read_text(encoding="utf-8"),
            "do not replace",
        )

        shareable_receipt = receipt_dir / "shareable-live.json"
        self.assertEqual(
            self.call(
                common
                + [
                    "--shareable",
                    "--receipt",
                    str(shareable_receipt),
                ],
                factory,
            ),
            2,
        )
        self.assertEqual(calls, [])
        self.assertFalse(shareable_receipt.exists())

    def test_resume_executes_only_reconciled_missing_variations(self):
        self.config["safety"]["allow_solve"] = True
        atomic_json(self.config_path, self.config)
        payload = Path(self.config["exports"]["payload_dir"]) / "model.py"
        payload.parent.mkdir(parents=True, exist_ok=True)
        generate(read_config(self.config_path), payload)
        receipt_dir = Path(self.config["exports"]["receipt_dir"])
        receipt_dir.mkdir(parents=True, exist_ok=True)
        checkpoint = receipt_dir / "checkpoint.json"
        atomic_json(checkpoint, new_checkpoint(self.config, []))
        calls = []
        factory = _Factory(calls, self.config["project_path"])
        self.assertEqual(
            self.call(
                [
                    "resume",
                    "--config",
                    str(self.config_path),
                    "--checkpoint",
                    str(checkpoint),
                    "--allow-solve",
                    "--execute",
                    "--identity-evidence",
                    str(self.identity),
                    "--payload",
                    str(payload),
                    "--receipt",
                    str(
                        Path(self.config["exports"]["receipt_dir"])
                        / "resume_live.json"
                    ),
                ],
                factory,
            ),
            0,
        )
        analyzed = [call[2] for call in calls if call[0] == "Analyze"]
        expected = [
            value.split("=", 1)[1] for value in expected_variations(self.config)
        ]
        self.assertEqual(analyzed, expected)
        self.assertEqual(sum(call[0] == "Release" for call in calls), 1)

    def test_user_interrupt_writes_unknown_solver_state_receipt(self):
        self.config["safety"]["allow_solve"] = True
        atomic_json(self.config_path, self.config)
        payload = Path(self.config["exports"]["payload_dir"]) / "model.py"
        payload.parent.mkdir(parents=True, exist_ok=True)
        generate(read_config(self.config_path), payload)
        calls = []
        factory = _Factory(calls, self.config["project_path"])

        def interrupt(_):
            raise KeyboardInterrupt()

        factory.desktop.project.design.Analyze = interrupt
        receipt_dir = Path(self.config["exports"]["receipt_dir"])
        receipt_dir.mkdir(parents=True, exist_ok=True)
        receipt = receipt_dir / "user_interrupt.json"
        intent = payload.parent / "pilot_interrupt_intent.json"
        self.assertEqual(
            self.call(
                [
                    "pilot",
                    "--config",
                    str(self.config_path),
                    "--output",
                    str(intent),
                    "--allow-solve",
                    "--execute",
                    "--identity-evidence",
                    str(self.identity),
                    "--payload",
                    str(payload),
                    "--receipt",
                    str(receipt),
                ],
                factory,
            ),
            130,
        )
        recorded = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual(
            recorded["status"], "user_interrupted_solver_state_unknown"
        )
        self.assertFalse(recorded["solver_state_confirmed_stopped"])
        self.assertFalse(recorded["resume_allowed"])
        self.assertEqual(sum(call[0] == "Release" for call in calls), 1)


if __name__ == "__main__":
    unittest.main()
