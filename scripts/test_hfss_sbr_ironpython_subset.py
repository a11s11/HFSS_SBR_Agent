"""Regression tests for the conservative IronPython 2.7 syntax subset."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import hfss_sbr_validate as validator
from _common import ContractError, sha256_file
from hfss_sbr_build_ironpython import generate
from test_hfss_sbr import sample_config


PROBE_PATH = Path(__file__).with_name("ironpython_compile_probe.py")


class IronPythonSubsetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hfss_ironpython_subset_")
        self.root = Path(self.temp.name)
        self.config = sample_config(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def _write(self, name, source):
        path = self.root / name
        path.write_text(source, encoding="utf-8")
        return path

    def _adapter_config(self, path):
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

    def test_python3_only_constructs_are_rejected_in_both_modes(self):
        variants = {
            "f_string": "value = f'{1}'\n",
            "named_expression": "if (value := 1):\n    pass\n",
            "async_function": "async def work():\n    return None\n",
            "await": "async def work():\n    await task()\n",
            "async_for": (
                "async def work(items):\n"
                "    async for item in items:\n"
                "        pass\n"
            ),
            "async_with": (
                "async def work(manager):\n"
                "    async with manager:\n"
                "        pass\n"
            ),
            "annotated_assignment": "value: int = 1\n",
            "function_annotations": (
                "def work(value: int, *items: str, **named: bytes) -> bool:\n"
                "    return True\n"
            ),
            "keyword_only": "def work(*, value):\n    return value\n",
            "positional_only": "def work(value, /):\n    return value\n",
            "nonlocal": (
                "def outer():\n"
                "    value = 1\n"
                "    def inner():\n"
                "        nonlocal value\n"
                "        return value\n"
            ),
            "yield_from": "def work(items):\n    yield from items\n",
            "matrix_multiply": "value = left @ right\n",
            "raise_from": (
                "try:\n"
                "    pass\n"
                "except Exception as exc:\n"
                "    raise RuntimeError('x') from exc\n"
            ),
            "starred_unpacking": "values = [*items]\n",
            "dict_unpacking": "values = {**items}\n",
            "class_keywords": "class Item(object, metaclass=type):\n    pass\n",
            "match": "match value:\n    case 1:\n        pass\n",
            "try_star": (
                "try:\n"
                "    pass\n"
                "except* Exception:\n"
                "    pass\n"
            ),
        }
        if hasattr(ast, "TypeAlias"):
            variants["type_alias"] = "type ItemId = int\n"
        for name, source in variants.items():
            path = self._write(name + ".py", source)
            for mode in ("strict", "model_payload"):
                with self.subTest(name=name, mode=mode), self.assertRaisesRegex(
                    ContractError,
                    "IronPython 2\\.7",
                ):
                    validator.validate_script_static(path, mode=mode)

    def test_host_parse_error_preserves_ironpython27_boundary(self):
        path = self._write("host_parse_error.py", "value = (\n")
        for mode in ("strict", "model_payload"):
            with self.subTest(mode=mode), self.assertRaisesRegex(
                ContractError,
                "IronPython 2\\.7",
            ):
                validator.validate_script_static(path, mode=mode)

    def test_f_string_exact_signature_adapter_is_rejected(self):
        adapter = self._write(
            "fstring_adapter.py",
            "def create_source(oDesktop, oProject, oDesign, parameters):\n"
            "    label = f\"source={parameters}\"\n"
            "    return label\n",
        )
        with self.assertRaisesRegex(ContractError, "IronPython 2\\.7"):
            validator.validate_source_adapter(self._adapter_config(adapter))

    def test_compatible_adapter_and_generated_payload_pass_subset_gate(self):
        adapter = self._write(
            "compatible_adapter.py",
            "def create_source(oDesktop, oProject, oDesign, parameters):\n"
            "    editor = oDesign.SetActiveEditor(\"3D Modeler\")\n"
            "    editor.InsertNativeComponent(parameters.get(\"native\", []))\n"
            "    solutions = oDesign.GetModule(\"Solutions\")\n"
            "    solutions.EditSources(parameters.get(\"sources\", []))\n"
            "    return None\n",
        )
        config = self._adapter_config(adapter)
        adapter_audit = validator.validate_source_adapter(config)
        self.assertTrue(adapter_audit["ironpython27_subset_pass"])
        payload = Path(config["exports"]["payload_dir"]) / "payload.py"
        generate(config, payload)
        audit = validator.validate_script_static(
            payload,
            mode="model_payload",
        )
        self.assertTrue(audit["ironpython27_subset_pass"])

    def test_compile_probe_structure_and_behavior(self):
        self.assertTrue(PROBE_PATH.is_file(), "compile probe is missing")
        subset_checker = getattr(
            validator,
            "_ironpython27_subset_violations",
            None,
        )
        self.assertIsNotNone(subset_checker)
        probe_source = PROBE_PATH.read_text(encoding="utf-8")
        probe_tree = ast.parse(probe_source, filename=str(PROBE_PATH))
        self.assertEqual(
            subset_checker(probe_tree),
            [],
        )
        name_calls = [
            node
            for node in ast.walk(probe_tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        ]
        self.assertFalse(
            any(node.func.id in {"exec", "eval"} for node in name_calls)
        )
        compile_calls = [
            node for node in name_calls if node.func.id == "compile"
        ]
        self.assertEqual(len(compile_calls), 1)
        self.assertEqual(len(compile_calls[0].args), 3)
        self.assertEqual(compile_calls[0].args[2].value, "exec")
        open_calls = [node for node in name_calls if node.func.id == "open"]
        self.assertEqual(len(open_calls), 1)
        self.assertEqual(open_calls[0].args[1].value, "rb")

        valid = self._write("valid_payload.py", "value = 1\n")
        adapter_hash = "A" * 64
        identity_hash = "B" * 64
        before = {path.name for path in self.root.iterdir()}
        success = subprocess.run(
            [
                sys.executable,
                str(PROBE_PATH),
                str(valid),
                sha256_file(valid),
                adapter_hash,
                identity_hash,
                "4242",
                "2026.1.0",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(success.returncode, 0, success.stderr)
        success_receipt = json.loads(success.stdout)
        self.assertTrue(success_receipt["pass"])
        self.assertTrue(success_receipt["compiled"])
        self.assertEqual(
            success_receipt["source_sha256"],
            sha256_file(valid),
        )
        self.assertTrue(success_receipt["interpreter"])
        self.assertTrue(success_receipt["version"])
        self.assertEqual(
            success_receipt["schema_version"],
            "hfss_sbr_agent/ironpython_compile_probe/v2",
        )
        self.assertEqual(success_receipt["source_adapter_sha256"], adapter_hash)
        self.assertEqual(
            success_receipt["identity_evidence_sha256"], identity_hash
        )
        self.assertEqual(success_receipt["desktop_pid"], 4242)
        self.assertEqual(success_receipt["desktop_version"], "2026.1.0")
        self.assertEqual(before, {path.name for path in self.root.iterdir()})

        wrong_hash = subprocess.run(
            [
                sys.executable,
                str(PROBE_PATH),
                str(valid),
                "0" * 64,
                adapter_hash,
                identity_hash,
                "4242",
                "2026.1.0",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(wrong_hash.returncode, 0)
        wrong_receipt = json.loads(wrong_hash.stdout)
        self.assertFalse(wrong_receipt["pass"])
        self.assertFalse(wrong_receipt["compiled"])

        invalid = self._write("invalid_payload.py", "value = (\n")
        invalid_result = subprocess.run(
            [
                sys.executable,
                str(PROBE_PATH),
                str(invalid),
                sha256_file(invalid),
                adapter_hash,
                identity_hash,
                "4242",
                "2026.1.0",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(invalid_result.returncode, 0)
        invalid_receipt = json.loads(invalid_result.stdout)
        self.assertFalse(invalid_receipt["pass"])
        self.assertFalse(invalid_receipt["compiled"])
        self.assertEqual(invalid_receipt["error_type"], "SyntaxError")


if __name__ == "__main__":
    unittest.main()
