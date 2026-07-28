"""Offline FakeDesktop tests for the bounded live runtime."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from _common import (
    ContractError,
    atomic_json,
    read_config,
    sha256_file,
    utc_now,
)
from hfss_sbr_build_ironpython import (
    MODEL_FINGERPRINT_VARIABLE,
    generate,
    model_contract_fingerprint,
)
from hfss_sbr_batch import expected_variations, new_checkpoint
from hfss_sbr_live_runner import (
    LiveExecutionError,
    create_live_request,
    execute_live_request,
    validate_live_request,
)
from hfss_sbr_selfcheck import sample_config
from hfss_sbr_profiles import profile_binding


class FakeOptimetrics:
    def __init__(self, calls):
        self.calls = calls

    def GetSetupNames(self):
        return ["AngleSweep"]

    def SolveSetup(self, name):
        self.calls.append(("SolveSetup", name))


class FakeAnalysis:
    def GetSetups(self):
        return ["SBRSetup"]


class FakeDesign:
    model_fingerprint = ""

    def __init__(self, calls):
        self.calls = calls
        self.value = "0deg"
        self.optimetrics = FakeOptimetrics(calls)

    def GetName(self):
        return "RotatingFinitePlate"

    def GetModule(self, name):
        return self.optimetrics if name == "Optimetrics" else FakeAnalysis()

    def ChangeProperty(self, payload):
        self.value = payload[1][2][1][2]
        self.calls.append(("ChangeProperty", self.value))

    def GetVariableValue(self, name):
        if name == MODEL_FINGERPRINT_VARIABLE:
            return '"' + self.model_fingerprint + '"'
        return self.value

    def GetNominalVariation(self):
        return "target_angle=" + self.value

    def Analyze(self, setup):
        self.calls.append(("Analyze", setup, self.value))


class FakeProject:
    def __init__(self, design, project_path):
        self.design = design
        self.project_path = project_path

    def GetName(self):
        return "PublicSbrExample"

    def GetActiveDesign(self):
        return self.design

    def GetPath(self):
        return str(self.project_path)


class FakeDesktop:
    def __init__(self, calls, project_path=None, simulations_running=False):
        self.calls = calls
        self.simulations_running = simulations_running
        self.design = FakeDesign(calls)
        self.project = FakeProject(
            self.design,
            project_path or (Path(tempfile.gettempdir()) / "PublicSbrExample.aedt"),
        )

    def GetVersion(self):
        return "2026.1.0"

    def GetProcessID(self):
        return 4242

    def GetDesktopConfiguration(self):
        return "All"

    def AreThereSimulationsRunning(self):
        self.calls.append(
            ("AreThereSimulationsRunning", self.simulations_running)
        )
        return self.simulations_running

    def GetActiveProject(self):
        return self.project

    def RunScript(self, path):
        self.calls.append(("RunScript", path))


class FakeConnection:
    def __init__(self, calls, desktop):
        self.calls = calls
        self.desktop = desktop

    def release(self):
        self.calls.append(("Release",))


class FakeFactory:
    def __init__(
        self, calls, desktop=None, project_path=None, simulations_running=False
    ):
        self.calls = calls
        self.desktop = desktop or FakeDesktop(
            calls, project_path, simulations_running
        )

    def connect(self, host, port):
        self.calls.append(("Connect", host, port))
        return FakeConnection(self.calls, self.desktop)


class LiveRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = sample_config(self.root)
        FakeDesign.model_fingerprint = model_contract_fingerprint(self.config)
        self.config["safety"]["allow_solve"] = True
        self.config_path = self.root / "config.json"
        atomic_json(self.config_path, self.config)
        payload_dir = Path(self.config["exports"]["payload_dir"])
        payload_dir.mkdir(parents=True)
        self.payload = payload_dir / "build.py"
        generate(read_config(self.config_path), self.payload)
        receipt_dir = Path(self.config["exports"]["receipt_dir"])
        receipt_dir.mkdir(parents=True)
        self.identity = receipt_dir / "identity.json"
        atomic_json(
            self.identity,
            {
                "schema_version": (
                    "hfss_sbr_agent/desktop_identity_evidence/v1"
                ),
                "created_utc": __import__("_common").utc_now(),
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
        self.checkpoint = receipt_dir / "checkpoint.json"
        atomic_json(self.checkpoint, new_checkpoint(self.config, []))

    def tearDown(self):
        self.temp.cleanup()

    def request(self, action, **kwargs):
        if action == "resume" and "checkpoint_path" not in kwargs:
            kwargs["checkpoint_path"] = self.checkpoint
        return create_live_request(
            action,
            self.config_path,
            self.payload,
            self.identity,
            **kwargs,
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

    def test_live_request_authorization_remains_freshness_bound(self):
        request = self.request("build")
        request["created_utc"] = "2000-01-01T00:00:00Z"
        with self.assertRaises(ContractError):
            validate_live_request(request)

    def test_build_exact_sequence_and_release(self):
        calls = []
        receipt = execute_live_request(
            self.request("build"),
            desktop_factory=FakeFactory(
                calls, project_path=self.config["project_path"]
            ),
            compile_probe_runner=self.compile_probe_runner,
        )
        self.assertEqual(calls[0], ("Connect", "localhost", 50123))
        self.assertEqual(calls[-1], ("Release",))
        self.assertEqual(sum(call[0] == "Release" for call in calls), 1)
        self.assertEqual(sum(call[0] == "RunScript" for call in calls), 1)
        self.assertEqual(receipt["status"], "model_built_and_read_back")
        self.assertFalse(receipt["completion_claimed"])
        self.assertFalse(receipt["formal_completion_created"])
        self.assertEqual(
            receipt["compile_probe"]["profile"],
            receipt["identity_readback"]["profile"],
        )

    def test_run_calls_solve_setup_exactly_once(self):
        calls = []
        receipt = execute_live_request(
            self.request("run"),
            allow_solve=True,
            desktop_factory=FakeFactory(
                calls, project_path=self.config["project_path"]
            ),
        )
        self.assertEqual(
            [call for call in calls if call[0] == "SolveSetup"],
            [("SolveSetup", "AngleSweep")],
        )
        self.assertEqual(receipt["release"]["count"], 1)
        self.assertEqual(
            receipt["status"], "solver_call_returned_evidence_pending"
        )
        self.assertFalse(receipt["completion_claimed"])
        self.assertIn(
            "ScatteredFields_NFD",
            receipt["post_action_evidence_required"],
        )

    def test_resume_only_exact_missing(self):
        missing = expected_variations(self.config)
        calls = []
        execute_live_request(
            self.request("resume", missing_variations=missing),
            allow_solve=True,
            desktop_factory=FakeFactory(
                calls, project_path=self.config["project_path"]
            ),
        )
        analyzed = [call[2] for call in calls if call[0] == "Analyze"]
        self.assertEqual(analyzed, [item.split("=", 1)[1] for item in missing])

    def test_resume_requires_exact_checkpoint_reconciliation_binding(self):
        missing = expected_variations(self.config)
        with self.assertRaisesRegex(ContractError, "checkpoint"):
            create_live_request(
                "resume",
                self.config_path,
                self.payload,
                self.identity,
                missing_variations=missing,
            )
        with self.assertRaisesRegex(ContractError, "精确一致"):
            create_live_request(
                "resume",
                self.config_path,
                self.payload,
                self.identity,
                missing_variations=missing[1:],
                checkpoint_path=self.checkpoint,
            )

        request = self.request("resume", missing_variations=missing)
        self.assertEqual(
            request["resume"]["checkpoint"]["sha256"],
            sha256_file(self.checkpoint),
        )
        drifted = json.loads(self.checkpoint.read_text(encoding="utf-8"))
        drifted["completed_variations"] = [missing[0]]
        atomic_json(self.checkpoint, drifted)
        with self.assertRaisesRegex(ContractError, "漂移"):
            validate_live_request(request)

    def test_exception_releases_once(self):
        calls = []
        desktop = FakeDesktop(calls, self.config["project_path"])

        def fail(_):
            raise RuntimeError("synthetic failure")

        desktop.RunScript = fail
        with self.assertRaises(LiveExecutionError) as context:
            execute_live_request(
                self.request("build"),
                desktop_factory=FakeFactory(calls, desktop),
                compile_probe_runner=self.compile_probe_runner,
            )
        self.assertEqual(sum(call[0] == "Release" for call in calls), 1)
        self.assertEqual(context.exception.receipt["status"], "failed")

    def test_default_production_and_solve_gates_refuse(self):
        with self.assertRaises(PermissionError):
            execute_live_request(self.request("build"))
        with self.assertRaises(PermissionError):
            execute_live_request(
                self.request("pilot"),
                desktop_factory=FakeFactory(
                    [], project_path=self.config["project_path"]
                ),
            )

    def test_identity_and_hash_drift_refuse_before_connect(self):
        request = self.request("build")
        request["identity"]["pid"] += 1
        calls = []
        with self.assertRaises(Exception):
            execute_live_request(
                request,
                desktop_factory=FakeFactory(
                    calls, project_path=self.config["project_path"]
                ),
            )
        self.assertEqual(calls, [])

    def test_build_rejects_non_ironpython_or_hash_drifted_probe(self):
        cases = (
            {"interpreter": "CPython"},
            {"source_sha256": "0" * 64},
            {"pass": False},
            {"error": "synthetic error"},
        )
        for patch in cases:
            with self.subTest(patch=patch):
                calls = []
                def bad_probe(**kwargs):
                    value = self.compile_probe_runner(**kwargs)
                    value.update(patch)
                    return value

                with self.assertRaises(LiveExecutionError):
                    execute_live_request(
                        self.request("build"),
                        desktop_factory=FakeFactory(
                            calls, project_path=self.config["project_path"]
                        ),
                        compile_probe_runner=bad_probe,
                    )
                self.assertFalse(any(call[0] == "RunScript" for call in calls))
        request = self.request("build")
        calls = []
        self.payload.write_text("# drift\n", encoding="utf-8")
        with self.assertRaises(Exception):
            execute_live_request(
                request,
                desktop_factory=FakeFactory(
                    calls, project_path=self.config["project_path"]
                ),
                compile_probe_runner=self.compile_probe_runner,
            )
        self.assertEqual(calls, [])

    def test_live_artifacts_must_stay_in_configured_roots(self):
        outside_payload = self.root / "outside_payload.py"
        outside_payload.write_bytes(self.payload.read_bytes())
        outside_identity = self.root / "outside_identity.json"
        outside_identity.write_bytes(self.identity.read_bytes())
        cases = (
            (outside_payload, self.identity),
            (self.payload, outside_identity),
        )
        for payload, identity in cases:
            with self.subTest(
                payload=payload.name,
                identity=identity.name,
            ):
                with self.assertRaisesRegex(ContractError, "受控目录"):
                    create_live_request(
                        "build",
                        self.config_path,
                        payload,
                        identity,
                    )

    def test_live_identity_drift_releases_once(self):
        calls = []
        desktop = FakeDesktop(calls, self.config["project_path"])
        desktop.GetProcessID = lambda: 9999
        with self.assertRaises(LiveExecutionError):
            execute_live_request(
                self.request("build"),
                desktop_factory=FakeFactory(calls, desktop),
                compile_probe_runner=self.compile_probe_runner,
            )
        self.assertEqual(sum(call[0] == "Release" for call in calls), 1)
        self.assertFalse(any(call[0] == "RunScript" for call in calls))

    def test_live_project_path_drift_releases_before_solver(self):
        calls = []
        wrong = self.root / "wrong" / "PublicSbrExample.aedt"
        with self.assertRaises(LiveExecutionError):
            execute_live_request(
                self.request("run"),
                allow_solve=True,
                desktop_factory=FakeFactory(calls, project_path=wrong),
            )
        self.assertEqual(sum(call[0] == "Release" for call in calls), 1)
        self.assertFalse(any(call[0] == "SolveSetup" for call in calls))

    def test_live_model_fingerprint_drift_refuses_before_solver(self):
        calls = []
        original = FakeDesign.model_fingerprint
        FakeDesign.model_fingerprint = "0" * 64
        try:
            with self.assertRaises(LiveExecutionError):
                execute_live_request(
                    self.request("run"),
                    allow_solve=True,
                    desktop_factory=FakeFactory(
                        calls,
                        project_path=self.config["project_path"],
                    ),
                )
        finally:
            FakeDesign.model_fingerprint = original
        self.assertFalse(any(call[0] == "SolveSetup" for call in calls))
        self.assertEqual(sum(call[0] == "Release" for call in calls), 1)

    def test_resume_busy_is_refused_before_analyze(self):
        missing = expected_variations(self.config)
        calls = []
        with self.assertRaises(LiveExecutionError) as context:
            execute_live_request(
                self.request("resume", missing_variations=missing),
                allow_solve=True,
                desktop_factory=FakeFactory(
                    calls,
                    project_path=self.config["project_path"],
                    simulations_running=True,
                ),
            )
        self.assertEqual(
            context.exception.receipt["pre_resume_idle_audit"]["state"],
            "busy",
        )
        self.assertFalse(any(call[0] == "Analyze" for call in calls))

    def test_resume_idle_audit_precedes_analyze(self):
        missing = expected_variations(self.config)
        calls = []
        receipt = execute_live_request(
            self.request("resume", missing_variations=missing),
            allow_solve=True,
            desktop_factory=FakeFactory(
                calls,
                project_path=self.config["project_path"],
                simulations_running=False,
            ),
        )
        self.assertEqual(receipt["pre_resume_idle_audit"]["state"], "idle")
        audit_index = next(
            i
            for i, call in enumerate(calls)
            if call[0] == "AreThereSimulationsRunning"
        )
        analyze_index = next(
            i for i, call in enumerate(calls) if call[0] == "Analyze"
        )
        self.assertLess(audit_index, analyze_index)

    def test_deterministic_request_rejects_arbitrary_model_payload(self):
        self.payload.write_text(
            "oDesktop.CloseProject('PublicSbrExample')\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(
            ContractError, "deterministic builder output"
        ):
            self.request("build")

    def test_user_interrupt_is_not_reported_as_solver_crash_or_stop(self):
        calls = []
        desktop = FakeDesktop(calls, self.config["project_path"])

        def interrupt(_):
            raise KeyboardInterrupt()

        desktop.design.Analyze = interrupt
        with self.assertRaises(LiveExecutionError) as context:
            execute_live_request(
                self.request("pilot"),
                allow_solve=True,
                desktop_factory=FakeFactory(calls, desktop),
            )
        receipt = context.exception.receipt
        self.assertEqual(
            receipt["status"], "user_interrupted_solver_state_unknown"
        )
        self.assertFalse(receipt["solver_state_confirmed_stopped"])
        self.assertFalse(receipt["resume_allowed"])
        self.assertEqual(sum(call[0] == "Release" for call in calls), 1)

    def test_controller_error_after_solver_invocation_keeps_state_unknown(self):
        calls = []
        desktop = FakeDesktop(calls, self.config["project_path"])

        def timeout(_):
            raise TimeoutError("synthetic controller timeout")

        desktop.design.Analyze = timeout
        with self.assertRaises(LiveExecutionError) as context:
            execute_live_request(
                self.request("pilot"),
                allow_solve=True,
                desktop_factory=FakeFactory(calls, desktop),
            )
        receipt = context.exception.receipt
        self.assertEqual(
            receipt["status"],
            "solver_state_unknown_after_controller_error",
        )
        self.assertFalse(receipt["solver_state_confirmed_stopped"])
        self.assertFalse(receipt["resume_allowed"])
        self.assertEqual(len(receipt["solver_calls"]), 1)
        self.assertFalse(receipt["solver_calls"][0]["returned"])
        self.assertIsNone(receipt["solver_calls"][0]["returned_utc"])
        self.assertEqual(sum(call[0] == "Release" for call in calls), 1)


if __name__ == "__main__":
    unittest.main()
