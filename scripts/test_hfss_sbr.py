"""Unit tests for public HFSS SBR+ offline contracts."""
from __future__ import annotations

import ast
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from _common import (
    ContractError,
    atomic_json,
    config_binding,
    gate_solve,
    make_receipt,
    sha256_file,
    validate_config,
)
from hfss_sbr_attach import attachment_contract
from hfss_sbr_profiles import profile_binding
from hfss_sbr_batch import (
    execution_intent,
    expected_variations,
    new_checkpoint,
    reconcile_checkpoint,
)
from hfss_sbr_build_ironpython import (
    FROZEN_CONTRACT_PATH,
    FROZEN_CONTRACT_PROVENANCE,
    FROZEN_CONTRACT_SHA256,
    FROZEN_CONTRACT_SHA_PATH,
    generate,
    load_frozen_contract,
    resolve_api_contract,
)
from hfss_sbr import main as cli_main
from hfss_sbr_dso import FakeDesktop, configure
from hfss_sbr_nfd import parse_nfd_from_config
from hfss_sbr_postprocess import subtract_background, synthesize
from hfss_sbr_selfcheck import (
    assert_clean_process_status,
    nfd_provenance,
    nfd_text,
    sample_config,
)
from hfss_sbr_validate import validate_script_static, validate_source_adapter


class SbrContractTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="hfss_sbr_test_")
        self.root = Path(self.temporary.name)
        self.config = validate_config(sample_config(self.root))

    def tearDown(self):
        self.temporary.cleanup()

    def test_config_rejects_structure_and_infinite_ground_bypass(self):
        bad = json.loads(json.dumps(self.config))
        bad["ground"]["infinite"] = 1
        with self.assertRaises(ContractError):
            validate_config(bad)
        bad = json.loads(json.dumps(self.config))
        bad["sbr"]["ptd_simulation_settings"] = "UTD Correction"
        with self.assertRaises(ContractError):
            validate_config(bad)
        bad = json.loads(json.dumps(self.config))
        bad["model"]["plate"]["rotation_axis"] = "X"
        with self.assertRaises(ContractError):
            validate_config(bad)
        bad = json.loads(json.dumps(self.config))
        bad["model"]["plate"]["thickness"] = 0.01
        with self.assertRaises(ContractError):
            validate_config(bad)
        bad = json.loads(json.dumps(self.config))
        bad["near_field"]["component_columns"]["Ex"] = [1, 4]
        with self.assertRaises(ContractError):
            validate_config(bad)
        bad = json.loads(json.dumps(self.config))
        bad["near_field"]["component_columns"]["Ey"] = [4, 6]
        with self.assertRaises(ContractError):
            validate_config(bad)
        bad = json.loads(json.dumps(self.config))
        bad["toolchain"]["product_version"] = "2026.2"
        with self.assertRaises(ContractError):
            validate_config(bad)
        bad = json.loads(json.dumps(self.config))
        bad["model"] = []
        with self.assertRaises(ContractError):
            validate_config(bad)

    def test_asymmetric_ground_center_is_rendered_into_sheet_origin(self):
        config = json.loads(json.dumps(self.config))
        config["ground"]["width"] = 3.0
        config["ground"]["height"] = 5.0
        config["ground"]["center"] = [1.0, -2.0, -0.25]
        payload = Path(config["exports"]["payload_dir"]) / "asymmetric.py"
        generate(config, payload)
        text = payload.read_text(encoding="utf-8")
        self.assertIn('"center": [1.0, -2.0, -0.25]', text)
        self.assertIn(
            '"XStart:=", q(ground_center[0] - ground["width"] / 2.0)',
            text,
        )
        self.assertIn(
            '"YStart:=", q(ground_center[1] - ground["height"] / 2.0)',
            text,
        )
        self.assertIn('"ZStart:=", q(ground_center[2])', text)

    def test_dual_solve_gate(self):
        with self.assertRaises(PermissionError):
            gate_solve(self.config, True)
        enabled = json.loads(json.dumps(self.config))
        enabled["safety"]["allow_solve"] = True
        with self.assertRaises(PermissionError):
            gate_solve(enabled, False)
        gate_solve(enabled, True)
        intent = execution_intent(
            enabled,
            "pilot_intent",
            expected_variations(enabled)[:1],
        )
        policy = intent["completion_contract"]
        self.assertFalse(policy["controller_timeout_means_solver_stopped"])
        self.assertTrue(policy["resume_requires_independent_idle_evidence"])
        self.assertFalse(policy["blind_process_termination_allowed"])

    def test_generated_payload_is_real_modeling_and_statically_safe(self):
        payload = Path(self.config["exports"]["payload_dir"]) / "model_payload.py"
        result = generate(self.config, payload)
        text = payload.read_text(encoding="utf-8")
        for marker in (
            "NewProject",
            "SaveAs",
            "InsertDesign",
            "DrivenModal",
            "SetSolutionType(",
            "EnableAutoOpen",
            "IsPolylineCovered",
            "*sin(",
            "*cos(",
            "InfGroundPlane",
            "NearFieldLine",
            "InsertNearFieldLineSetup",
            "NumPts",
            "oAnalysis.InsertSetup(",
            "HfssDriven",
            "RayDensityPerWavelength",
            "MaxNumberOfBounces",
            "PTDUTDSimulationSettings",
            "PTDEdgeDensity",
            "UseSBRAdvOptionsWedges",
            "SetSBRWedgeSettings",
            "IncludeSheetEdges",
            "DistFromSource",
            "oOptimetrics.InsertSetup(",
            "OptiParametric",
            "SaveFields",
            'GetPropValue("SaveFields")',
            "SetPropValue",
            "create_source(",
        ):
            self.assertIn(marker, text)
        for forbidden in (
            "TODO",
            "CreateBox",
            "oEditor.Rotate",
            "InsertNearFieldSetup",
            "NumPoints",
            '"MaxBounce:="',
            '"UsePTD:="',
            "RestoreWindow",
            "getattr(",
            "P.get(",
        ):
            self.assertNotIn(forbidden, text)
        self.assertIn(
            'project_path = P["project_path"]',
            text,
        )
        self.assertIn(
            'results_path = project_path + "results"',
            text,
        )
        self.assertIn(
            "System.IO.File.Exists(project_path)",
            text,
        )
        self.assertIn(
            "System.IO.Directory.Exists(results_path)",
            text,
        )
        self.assertIn(
            'oProject.SaveAs(P["project_path"], False)',
            text,
        )
        self.assertFalse(result["executed"])
        validate_script_static(payload, mode="model_payload")
        tree = ast.parse(text)
        lifecycle_guards = [
            node for node in tree.body if isinstance(node, ast.Try)
        ]
        self.assertEqual(len(lifecycle_guards), 1)
        lifecycle_guard = lifecycle_guards[0]
        self.assertTrue(lifecycle_guard.finalbody)
        release_calls = [
            node
            for statement in lifecycle_guard.finalbody
            for node in ast.walk(statement)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "Release"
            )
        ]
        self.assertEqual(len(release_calls), 1)
        self.assertTrue(
            any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "create_source"
                for statement in lifecycle_guard.body
                for node in ast.walk(statement)
            )
        )
        self.assertNotIn("Shutdown", text)
        self.assertNotIn("QuitApplication", text)

    def test_frozen_hfss_contract_hash_and_full_generated_structure(self):
        self.assertEqual(sha256_file(FROZEN_CONTRACT_PATH), FROZEN_CONTRACT_SHA256)
        self.assertEqual(
            FROZEN_CONTRACT_SHA_PATH.read_text(encoding="ascii").split()[0],
            FROZEN_CONTRACT_SHA256,
        )
        fixture = load_frozen_contract()
        self.assertEqual(
            fixture["provenance"], FROZEN_CONTRACT_PROVENANCE
        )
        serialized = json.dumps(fixture, sort_keys=True)
        self.assertNotIn("PRIVATE_STUDY_ROOT", serialized)
        self.assertNotIn("PRIVATE_RESULT_SERIES", serialized)
        self.assertNotIn(":\\\\", serialized)

        payload = Path(self.config["exports"]["payload_dir"]) / "frozen.py"
        generate(self.config, payload)
        tree = ast.parse(payload.read_text(encoding="utf-8"))
        embedded = None
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and any(
                    isinstance(target, ast.Name) and target.id == "P"
                    for target in node.targets
                )
                and isinstance(node.value, ast.Call)
                and node.value.args
                and isinstance(node.value.args[0], ast.Constant)
            ):
                embedded = json.loads(node.value.args[0].value)
                break
        self.assertIsNotNone(embedded)
        self.assertEqual(
            embedded["api_contract"],
            resolve_api_contract(self.config),
        )
        self.assertEqual(
            list(embedded["api_contract"]),
            [
                "near_field_line",
                "sbr_setup",
                "sbr_wedge_settings",
                "optimetrics",
            ],
        )

    def test_static_validator_catches_direct_alias_and_getattr(self):
        variants = {
            "direct.py": "oDesign.Analyze('Setup')\n",
            "alias.py": "f = oDesign.SolveSetup\nf('Setup')\n",
            "getattr.py": "f = getattr(oDesign, 'Analyze')\nf('Setup')\n",
            "getattr_alias.py": "g = getattr\nf = g(oDesign, 'Analyze')\nf('Setup')\n",
            "nested.py": "getattr(oDesign, 'Shutdown')()\n",
            "dunder.py": "oDesign.__getattribute__('Analyze')('Setup')\n",
            "builtins.py": "__builtins__['getattr'](oDesign, 'Analyze')('Setup')\n",
            "dict.py": "d = {'f': oDesign.Analyze}\nd['f']('Setup')\n",
            "default.py": "def f(cb=oDesign.Analyze):\n    cb('Setup')\nf()\n",
            "danger_os.py": "import os\nos.system('x')\n",
            "danger_subprocess.py": "import subprocess\nsubprocess.Popen(['x'])\n",
            "danger_socket.py": "import socket\nsocket.socket()\n",
            "danger_ctypes.py": "import ctypes\nctypes.CDLL('x')\n",
            "danger_winreg.py": "import winreg\nwinreg.OpenKey(None, 'x')\n",
            "dynamic_import.py": "__import__('os').system('x')\n",
            "lambda_default.py": "f = lambda cb=oDesign.Analyze: cb('Setup')\nf()\n",
            "registry.py": "oDesktop.SetRegistryString('Desktop/Settings', 'x')\n",
        }
        for name, source in variants.items():
            path = self.root / name
            path.write_text(source, encoding="utf-8")
            with self.subTest(name=name), self.assertRaises(ContractError):
                validate_script_static(path)
            with self.subTest(name=name + "_model"), self.assertRaises(ContractError):
                validate_script_static(path, mode="model_payload")

    def test_static_validator_rejects_dynamic_execution_primitives(self):
        variants = {
            "eval_direct.py": "eval('1 + 1')\n",
            "exec_direct.py": "exec('value = 1')\n",
            "compile_direct.py": "compile('1 + 1', '<adapter>', 'eval')\n",
            "eval_alias.py": "runner = eval\nrunner('1 + 1')\n",
            "exec_alias.py": "runner = exec\nrunner('value = 1')\n",
            "compile_alias.py": (
                "runner = compile\nrunner('1 + 1', '<adapter>', 'eval')\n"
            ),
            "eval_getattr.py": "getattr(__builtins__, 'eval')('1 + 1')\n",
            "exec_getattr_alias.py": (
                "resolver = getattr\n"
                "runner = resolver(__builtins__, 'exec')\n"
                "runner('value = 1')\n"
            ),
            "compile_subscript.py": (
                "__builtins__['compile']('1 + 1', '<adapter>', 'eval')\n"
            ),
        }
        for name, source in variants.items():
            path = self.root / name
            path.write_text(source, encoding="utf-8")
            with self.subTest(name=name), self.assertRaises(ContractError):
                validate_script_static(path, mode="strict")
            with self.subTest(name=name + "_model"), self.assertRaises(ContractError):
                validate_script_static(path, mode="model_payload")

    def test_static_validator_rejects_reported_callable_provenance_bypasses(self):
        variants = (
            (
                "strict_globals_get.py",
                "fn = globals().get('eval')\n"
                "fn(\"oDesign.Analyze('Setup')\")\n",
                "strict",
            ),
            (
                "strict_container_get.py",
                "fn = {'submit': oDesign.Analyze}.get('submit')\n"
                "fn('Setup')\n",
                "strict",
            ),
            (
                "model_registry_container_get.py",
                "fn = {'write': oDesktop.SetRegistryString}.get('write')\n"
                "fn('k', 'v')\n",
                "model_payload",
            ),
            (
                "model_globals_compile.py",
                "fn = globals().get('compile')\n"
                "fn('1+1', '<x>', 'eval')\n",
                "model_payload",
            ),
        )
        for name, source, mode in variants:
            path = self.root / name
            path.write_text(source, encoding="utf-8")
            with self.subTest(name=name), self.assertRaises(ContractError):
                validate_script_static(path, mode=mode)

    def test_static_validator_rejects_references_reflection_and_unknown_calls(self):
        variants = {
            "solve_reference.py": "f = oDesign.Analyze\n",
            "registry_reference.py": "f = oDesktop.SetRegistryString\n",
            "unknown_name_call.py": "factory('value')\n",
            "call_return.py": "factory()('value')\n",
            "subscript_call.py": "callbacks['run']()\n",
            "lambda_call.py": "(lambda: None)()\n",
            "locals_namespace.py": "fn = locals().get('safe')\nfn()\n",
            "vars_namespace.py": "fn = vars(oDesign).get('safe')\nfn()\n",
            "builtins_reference.py": "namespace = __builtins__\n",
            "dunder_introspection.py": "kind = oDesign.__class__\n",
            "dotnet_reflection.py": (
                "method = oDesign.GetType().GetMethod('Analyze')\n"
                "method.Invoke(oDesign, ['Setup'])\n"
            ),
            "dynamic_getattr_reference.py": "resolver = getattr\n",
            "container_callable_alias.py": (
                "def safe():\n"
                "    return None\n"
                "fn = {'safe': safe}.get('safe')\n"
                "fn()\n"
            ),
        }
        for name, source in variants.items():
            path = self.root / name
            path.write_text(source, encoding="utf-8")
            for mode in ("strict", "model_payload"):
                with self.subTest(name=name, mode=mode), self.assertRaises(
                    ContractError
                ):
                    validate_script_static(path, mode=mode)

    def test_static_validator_accepts_explicit_local_and_direct_safe_calls(self):
        source = (
            "def helper(value):\n"
            "    return str(value)\n"
            "class Token(object):\n"
            "    pass\n"
            "helper(1)\n"
            "Token()\n"
            "oDesign.InsertDesign('HFSS', 'D', 'DrivenModal', '')\n"
        )
        path = self.root / "explicit_safe.py"
        path.write_text(source, encoding="utf-8")
        self.assertTrue(validate_script_static(path, mode="strict")["ast_pass"])
        self.assertTrue(
            validate_script_static(path, mode="model_payload")["ast_pass"]
        )

    def test_strict_validator_rejects_dynamic_import_bypasses(self):
        variants = {
            "dunder_import.py": "__import__('math')\n",
            "dunder_import_alias.py": (
                "loader = __import__\nloader('math')\n"
            ),
            "dunder_import_getattr.py": (
                "getattr(__builtins__, '__import__')('math')\n"
            ),
            "importlib.py": (
                "import importlib\nimportlib.import_module('math')\n"
            ),
            "importlib_from.py": (
                "from importlib import import_module as loader\nloader('math')\n"
            ),
            "imp_load_source.py": (
                "import imp\nimp.load_source('module', 'adapter.py')\n"
            ),
            "builtin_import_alias.py": (
                "from builtins import eval as runner\nrunner('1 + 1')\n"
            ),
        }
        for name, source in variants.items():
            path = self.root / name
            path.write_text(source, encoding="utf-8")
            with self.subTest(name=name), self.assertRaises(ContractError):
                validate_script_static(path, mode="strict")

    def test_source_adapter_requires_exact_top_level_signature(self):
        valid = self.root / "valid_adapter.py"
        valid.write_text(
            "def create_source(oDesktop, oProject, oDesign, parameters):\n"
            "    editor = oDesign.SetActiveEditor(\"3D Modeler\")\n"
            "    editor.InsertNativeComponent(parameters.get(\"native\", []))\n"
            "    solutions = oDesign.GetModule(\"Solutions\")\n"
            "    solutions.EditSources(parameters.get(\"sources\", []))\n"
            "    return None\n",
            encoding="utf-8",
        )

        def adapter_config(path, function="create_source"):
            config = json.loads(json.dumps(self.config))
            config["model"]["source_adapter"].update(
                {
                    "adapter_path": str(path),
                    "sha256": sha256_file(path),
                    "module": path.stem,
                    "function": function,
                }
            )
            return config

        self.assertTrue(
            validate_source_adapter(adapter_config(valid))["strict_ast"]
        )
        variants = {
            "missing.py": (
                "def create_source(oDesktop, oProject, oDesign):\n"
                "    return None\n"
            ),
            "default.py": (
                "def create_source(oDesktop, oProject, oDesign, parameters=None):\n"
                "    return None\n"
            ),
            "varargs.py": (
                "def create_source(oDesktop, oProject, oDesign, parameters, *args):\n"
                "    return None\n"
            ),
            "kwargs.py": (
                "def create_source(oDesktop, oProject, oDesign, parameters, **kwargs):\n"
                "    return None\n"
            ),
            "kwonly.py": (
                "def create_source(oDesktop, oProject, oDesign, parameters, *, extra):\n"
                "    return None\n"
            ),
            "renamed_parameter.py": (
                "def create_source(desktop, oProject, oDesign, parameters):\n"
                "    return None\n"
            ),
            "async_adapter.py": (
                "async def create_source(oDesktop, oProject, oDesign, parameters):\n"
                "    return None\n"
            ),
            "duplicate.py": (
                "def create_source(oDesktop, oProject, oDesign, parameters):\n"
                "    return None\n"
                "def create_source(oDesktop, oProject, oDesign, parameters):\n"
                "    return None\n"
            ),
        }
        for name, source in variants.items():
            path = self.root / name
            path.write_text(source, encoding="utf-8")
            with self.subTest(name=name), self.assertRaises(ContractError):
                validate_source_adapter(adapter_config(path))

        renamed = self.root / "renamed_entry.py"
        renamed.write_text(
            "def factory(oDesktop, oProject, oDesign, parameters):\n"
            "    return None\n",
            encoding="utf-8",
        )
        with self.assertRaises(ContractError):
            validate_source_adapter(adapter_config(renamed, function="factory"))

    def test_source_adapter_capability_allowlist_rejects_side_effects(self):
        def adapter_config(path):
            config = json.loads(json.dumps(self.config))
            config["model"]["source_adapter"].update(
                {
                    "adapter_path": str(path),
                    "sha256": sha256_file(path),
                    "module": path.stem,
                    "function": "create_source",
                }
            )
            return config

        bodies = {
            "top_level_open.py": (
                "open('model.bin', 'wb')\n"
                "def create_source(oDesktop, oProject, oDesign, parameters):\n"
                "    return None\n"
            ),
            "helper.py": (
                "def helper():\n"
                "    return None\n"
                "def create_source(oDesktop, oProject, oDesign, parameters):\n"
                "    helper()\n"
            ),
            "simulate_all.py": (
                "def create_source(oDesktop, oProject, oDesign, parameters):\n"
                "    oProject.SimulateAll()\n"
            ),
            "solve_all.py": (
                "def create_source(oDesktop, oProject, oDesign, parameters):\n"
                "    oDesign.SolveAllSetup()\n"
            ),
            "analyze_all.py": (
                "def create_source(oDesktop, oProject, oDesign, parameters):\n"
                "    oDesign.AnalyzeAllNominal()\n"
            ),
            "close_project.py": (
                "def create_source(oDesktop, oProject, oDesign, parameters):\n"
                "    oDesktop.CloseProject('PublicSbrExample')\n"
            ),
            "delete_project.py": (
                "def create_source(oDesktop, oProject, oDesign, parameters):\n"
                "    oDesktop.DeleteProject('PublicSbrExample')\n"
            ),
            "run_toolkit.py": (
                "def create_source(oDesktop, oProject, oDesign, parameters):\n"
                "    oDesktop.RunToolkit('unsafe')\n"
            ),
            "model_write.py": (
                "def create_source(oDesktop, oProject, oDesign, parameters):\n"
                "    stream = open(parameters.get('path', ''), 'wb')\n"
                "    stream.write('unsafe')\n"
            ),
        }
        for name, source in bodies.items():
            path = self.root / name
            path.write_text(source, encoding="utf-8")
            with self.subTest(name=name), self.assertRaises(ContractError):
                validate_source_adapter(adapter_config(path))

    def test_nfd_rejects_bad_mixed_row_wrong_frequency_coordinates_and_zero(self):
        good = self.root / "good.nfd"
        good.write_text(nfd_text(), encoding="utf-8")
        self.assertEqual(
            parse_nfd_from_config(
                good,
                self.config,
                nfd_provenance(self.config, good),
            )["rows"],
            3,
        )
        fixtures = {
            "empty_header.nfd": "\n".join(nfd_text().splitlines()[2:]) + "\n",
            "bad_columns.nfd": nfd_text(bad_columns=True),
            "wrong_frequency.nfd": nfd_text(frequency=2.0),
            "zero.nfd": nfd_text(zero_ez=True),
            "bad_coordinate.nfd": nfd_text().replace(
                "1 0 2 ", "1.5 0 2 ", 1
            ),
        }
        for name, content in fixtures.items():
            path = self.root / name
            path.write_text(content, encoding="utf-8")
            with self.subTest(name=name), self.assertRaises(ContractError):
                parse_nfd_from_config(
                    path,
                    self.config,
                    nfd_provenance(self.config, path),
                )

    def test_cli_build_validate_forward_path(self):
        config_path = self.root / "config.json"
        atomic_json(config_path, self.config)
        payload = Path(self.config["exports"]["payload_dir"]) / "cli_payload.py"
        nfd = self.root / "cli.nfd"
        nfd.write_text(nfd_text(), encoding="utf-8")
        nfd_evidence = self.root / "cli-nfd-provenance.json"
        atomic_json(
            nfd_evidence,
            nfd_provenance(self.config, nfd),
        )
        self.assertEqual(
            cli_main(["preflight", "--config", str(config_path)]),
            0,
        )
        self.assertEqual(
            cli_main(
                [
                    "build",
                    "--config",
                    str(config_path),
                    "--output",
                    str(payload),
                ]
            ),
            0,
        )
        self.assertEqual(
            cli_main(
                [
                    "postprocess",
                    "--config",
                    str(config_path),
                    "--measured",
                    "[[2,3]]",
                    "--background",
                    "[[1,1]]",
                    "--weights",
                    "[[3,4]]",
                ]
            ),
            0,
        )
        self.assertEqual(
            cli_main(
                [
                    "validate",
                    "--config",
                    str(config_path),
                    "--script",
                    str(payload),
                    "--script-mode",
                    "model_payload",
                    "--nfd",
                    str(nfd),
                    "--nfd-evidence",
                    str(nfd_evidence),
                ]
            ),
            0,
        )

    def test_postprocess_finite_nonempty_and_hermitian(self):
        fields = subtract_background([2 + 3j], [1 + 1j])
        self.assertEqual(fields, [1 + 2j])
        self.assertEqual(
            synthesize(fields, [3 + 4j]),
            (3 - 4j) * (1 + 2j),
        )
        for values in ([], [complex(float("nan"), 0)], [complex(0, float("inf"))]):
            with self.assertRaises(ValueError):
                synthesize(values)
        with self.assertRaises(ValueError):
            synthesize(
                [1 + 0j],
                [complex(float("nan"), 0)],
                combiner=lambda fields, weights: 1 + 0j,
            )
        with self.assertRaises(ValueError):
            synthesize(
                [1e308 + 0j, 1e308 + 0j],
                [1e308 + 0j, 1e308 + 0j],
            )
        with self.assertRaises(ValueError):
            synthesize(
                [1 + 0j],
                [1 + 0j],
                combiner=lambda fields, weights: complex(float("inf"), 0),
            )
        with self.assertRaises(ValueError):
            subtract_background([1e308 + 0j], [-1e308 + 0j])

    def test_dso_noop_is_rejected_and_receipt_has_no_acf_body(self):
        acf = Path(self.config["dso"]["target_acf"]["path"])
        with self.assertRaises(ContractError):
            configure(FakeDesktop(no_op=True), self.config, True, acf)
        result = configure(FakeDesktop(), self.config, True, acf)
        self.assertFalse(any("Threads=" in str(value) for value in result.values()))
        self.assertTrue(result["readback_verified"])
        self.assertTrue(result["active_configuration_readback_verified"])
        self.assertEqual(
            result["after_active_configuration"],
            self.config["dso"]["desired_active_configuration"],
        )

    def test_dso_exception_rolls_back_acf_and_active_configuration(self):
        acf = Path(self.config["dso"]["target_acf"]["path"])
        before_acf = b"[Desktop]\nThreads=1\n"
        before_active = "PublicDefault"
        fake = FakeDesktop(
            acf=before_acf,
            active_configuration=before_active,
            fail_switch_once=True,
        )
        with self.assertRaisesRegex(ContractError, "已验证回滚"):
            configure(fake, self.config, True, acf)
        self.assertEqual(fake.acf, before_acf)
        self.assertEqual(fake.active_configuration, before_active)
        self.assertGreaterEqual(len(fake.imports), 2)
        self.assertGreaterEqual(len(fake.switches), 2)

    def test_attach_contract_is_locked_and_complete(self):
        creation = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        evidence = {
            "schema_version": "hfss_sbr_agent/desktop_identity_evidence/v1",
            "created_utc": creation,
            "host": "localhost",
            "transport": "DesktopPlugin",
            "version": "2026.1",
            "pid": 1234,
            "port": 50000,
            "user": "DOMAIN\\user",
            "session": 1,
            "creation_time": creation,
            "desktop_configuration": "DesktopPlugin-local",
            "source_wrapper": "invoke_attached_aedt.ps1",
            "profile": profile_binding(
                self.config,
                actual_product_version="2026.1",
            ),
        }
        evidence_path = self.root / "identity.json"
        atomic_json(evidence_path, evidence)
        result = attachment_contract(evidence_path)
        self.assertEqual(result["lifecycle_semantics"], "release_only")
        self.assertTrue(result["wrapper_asserted_identity"])
        self.assertTrue(result["identity_evidence_contract_verified"])
        self.assertFalse(result["live_process_verified_by_cli"])
        evidence["version"] = "2026.2"
        atomic_json(evidence_path, evidence)
        with self.assertRaises(ContractError):
            attachment_contract(evidence_path)

    def test_exit_zero_plus_traceback_is_rejected(self):
        with self.assertRaises(ContractError):
            assert_clean_process_status(
                0, "Traceback (most recent call last): synthetic"
            )

    def test_resume_ignores_completed_list_and_validates_evidence(self):
        receipt_root = Path(self.config["exports"]["receipt_dir"])
        receipt_root.mkdir(parents=True)
        checkpoint_path = receipt_root / "checkpoint.json"
        checkpoint = new_checkpoint(self.config, [])
        checkpoint["completed_variations"] = expected_variations(self.config)
        atomic_json(checkpoint_path, checkpoint)
        result = reconcile_checkpoint(checkpoint_path, self.config)
        self.assertEqual(result["result_present_variations"], [])
        self.assertEqual(result["missing_variations"], expected_variations(self.config))

    def test_resume_rejects_future_timestamp_or_wrong_binding(self):
        receipt_root = Path(self.config["exports"]["receipt_dir"])
        receipt_root.mkdir(parents=True)
        checkpoint = new_checkpoint(self.config, [])
        checkpoint["created_utc"] = "2999-01-01T00:00:00Z"
        path = receipt_root / "future.json"
        atomic_json(path, checkpoint)
        with self.assertRaises(ContractError):
            reconcile_checkpoint(path, self.config)

    def test_config_semantic_binding_rejects_changed_plate_width(self):
        receipt = make_receipt("bound", self.config)
        changed = json.loads(json.dumps(self.config))
        changed["model"]["plate"]["width"] += 0.25
        self.assertNotEqual(
            receipt["binding"]["config_semantic_sha256"],
            config_binding(changed)["config_semantic_sha256"],
        )
        from hfss_sbr_validate import validate_receipt

        with self.assertRaises(ContractError):
            validate_receipt(receipt, changed)

    def test_build_rejects_missing_or_hash_mismatched_adapter(self):
        bad = json.loads(json.dumps(self.config))
        bad["model"]["source_adapter"]["adapter_path"] = str(
            self.root / "missing_adapter.py"
        )
        with self.assertRaises(ContractError):
            generate(
                bad,
                Path(bad["exports"]["payload_dir"]) / "missing.py",
            )
        bad = json.loads(json.dumps(self.config))
        bad["model"]["source_adapter"]["sha256"] = "0" * 64
        with self.assertRaises(ContractError):
            generate(
                bad,
                Path(bad["exports"]["payload_dir"]) / "wrong_hash.py",
            )
        checkpoint = new_checkpoint(self.config, [])
        checkpoint["binding"] = dict(config_binding(self.config))
        checkpoint["binding"]["run_id"] = "wrong"
        receipt_root = Path(self.config["exports"]["receipt_dir"])
        receipt_root.mkdir(parents=True, exist_ok=True)
        path = receipt_root / "wrong.json"
        atomic_json(path, checkpoint)
        with self.assertRaises(ContractError):
            reconcile_checkpoint(path, self.config)


if __name__ == "__main__":
    unittest.main()
