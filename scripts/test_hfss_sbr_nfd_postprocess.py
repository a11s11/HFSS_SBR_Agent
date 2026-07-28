"""Offline NFD complex-field and postprocessing regression tests."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from _common import ContractError, atomic_json, validate_config
from hfss_sbr import main as cli_main
from hfss_sbr_nfd import load_nfd_complex_fields
from hfss_sbr_postprocess import process_nfd_pair
from hfss_sbr_selfcheck import nfd_provenance, sample_config


def _nfd_with_ez(values: list[complex]) -> str:
    lines = ["# Public synthetic NFD", "Frequency: 1 Hz"]
    for index, (x, value) in enumerate(zip((0.0, 1.0, 2.0), values)):
        row = [
            index,
            x,
            0.0,
            2.0,
            0.0,
            0.0,
            0.0,
            0.0,
            value.real,
            value.imag,
        ]
        row.extend([0.0] * 6)
        lines.append(" ".join("%.12g" % item for item in row))
    return "\n".join(lines) + "\n"


class NfdComplexPostprocessTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="hfss_sbr_nfd_postprocess_"
        )
        self.root = Path(self.temporary.name)
        self.config = validate_config(sample_config(self.root))
        self.nfd_root = Path(self.config["exports"]["nfd_dir"])
        self.nfd_root.mkdir(parents=True)
        self.receipt_root = Path(self.config["exports"]["receipt_dir"])
        self.receipt_root.mkdir(parents=True)
        self.config_path = self.root / "config.json"
        atomic_json(self.config_path, self.config)
        self.measured_values = [3 + 4j, 5 + 6j, 7 + 8j]
        self.background_values = [1 + 1j, 1 + 2j, 3 + 3j]
        self.measured = self.nfd_root / "measured.nfd"
        self.background = self.nfd_root / "background.nfd"
        self.measured.write_text(
            _nfd_with_ez(self.measured_values),
            encoding="utf-8",
        )
        self.background.write_text(
            _nfd_with_ez(self.background_values),
            encoding="utf-8",
        )
        self.measured_evidence = (
            self.receipt_root / "measured-nfd-provenance.json"
        )
        self.background_evidence = (
            self.receipt_root / "background-nfd-provenance.json"
        )
        atomic_json(
            self.measured_evidence,
            nfd_provenance(self.config, self.measured),
        )
        atomic_json(
            self.background_evidence,
            nfd_provenance(self.config, self.background),
        )

    def tearDown(self):
        self.temporary.cleanup()

    def _call(self, argv: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(
            stderr
        ):
            code = cli_main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_loader_returns_validated_coordinates_and_complex_components(self):
        loaded = load_nfd_complex_fields(
            self.measured,
            self.config,
            self.measured_evidence,
        )
        self.assertEqual(
            loaded["schema_version"],
            "hfss_sbr_agent/nfd_complex_fields/v1",
        )
        self.assertEqual(
            loaded["coordinates"],
            [[0.0, 0.0, 2.0], [1.0, 0.0, 2.0], [2.0, 0.0, 2.0]],
        )
        self.assertEqual(loaded["components"]["Ez"], self.measured_values)
        self.assertEqual(loaded["components"]["Ex"], [0j, 0j, 0j])
        self.assertEqual(loaded["audit"]["sha256"], loaded["sha256"])

    def test_pair_subtracts_complex_samples_and_supports_both_combiners(self):
        weights = [1 + 1j, 2 + 0j, 0 - 1j]
        expected = [
            value - base
            for value, base in zip(
                self.measured_values,
                self.background_values,
            )
        ]
        hermitian = process_nfd_pair(
            self.measured,
            self.background,
            self.config,
            measured_provenance=self.measured_evidence,
            background_provenance=self.background_evidence,
            component="Ez",
            weights=weights,
        )
        self.assertFalse(
            hermitian["identical_content_distinct_paths"]
        )
        self.assertEqual(hermitian["background_subtracted"], expected)
        self.assertEqual(
            hermitian["synthesized"],
            sum(
                weight.conjugate() * value
                for weight, value in zip(weights, expected)
            ),
        )
        non_hermitian = process_nfd_pair(
            self.measured,
            self.background,
            self.config,
            measured_provenance=self.measured_evidence,
            background_provenance=self.background_evidence,
            component="Ez",
            weights=weights,
            hermitian=False,
        )
        self.assertEqual(
            non_hermitian["synthesized"],
            sum(
                weight * value
                for weight, value in zip(weights, expected)
            ),
        )
        custom = process_nfd_pair(
            self.measured,
            self.background,
            self.config,
            measured_provenance=self.measured_evidence,
            background_provenance=self.background_evidence,
            component="Ez",
            combiner=lambda fields, _weights: fields[-1],
        )
        self.assertEqual(custom["synthesized"], expected[-1])
        self.assertEqual(custom["synthesis"], "custom")

    def test_same_path_is_rejected_but_distinct_identical_files_are_diagnostic(
        self,
    ):
        with self.assertRaisesRegex(ValueError, "同一文件"):
            process_nfd_pair(
                self.measured,
                self.measured,
                self.config,
                component="Ez",
            )
        identical_copy = self.nfd_root / "measured_copy.nfd"
        identical_copy.write_bytes(self.measured.read_bytes())
        identical_evidence = nfd_provenance(
            self.config,
            identical_copy,
        )
        result = process_nfd_pair(
            self.measured,
            identical_copy,
            self.config,
            measured_provenance=self.measured_evidence,
            background_provenance=identical_evidence,
            component="Ez",
        )
        self.assertTrue(result["identical_content_distinct_paths"])
        self.assertEqual(result["background_subtracted"], [0j, 0j, 0j])
        self.assertEqual(result["synthesized"], 0j)

    def test_invalid_component_and_malformed_nfd_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "未配置分量"):
            process_nfd_pair(
                self.measured,
                self.background,
                self.config,
                measured_provenance=self.measured_evidence,
                background_provenance=self.background_evidence,
                component="En",
            )
        malformed = self.nfd_root / "malformed.nfd"
        malformed.write_text(
            _nfd_with_ez(self.measured_values).replace(
                "1 1 0 2",
                "1 1.5 0 2",
                1,
            ),
            encoding="utf-8",
        )
        with self.assertRaises(ContractError):
            load_nfd_complex_fields(
                malformed,
                self.config,
                nfd_provenance(self.config, malformed),
            )

    def test_cli_nfd_mode_and_existing_json_mode(self):
        weights = json.dumps([[1, 1], [2, 0], [0, -1]])
        code, stdout, stderr = self._call(
            [
                "postprocess",
                "--config",
                str(self.config_path),
                "--measured-nfd",
                str(self.measured),
                "--measured-nfd-evidence",
                str(self.measured_evidence),
                "--background-nfd",
                str(self.background),
                "--background-nfd-evidence",
                str(self.background_evidence),
                "--component",
                "Ez",
                "--weights",
                weights,
            ]
        )
        self.assertEqual((code, stderr), (0, ""))
        result = json.loads(stdout)
        self.assertEqual(result["input_mode"], "validated_nfd_component")
        self.assertEqual(result["component"], "Ez")
        self.assertEqual(
            result["background_subtracted"],
            [[2.0, 3.0], [4.0, 4.0], [4.0, 5.0]],
        )
        self.assertEqual(result["measured_nfd"]["rows"], 3)

        code, stdout, stderr = self._call(
            [
                "postprocess",
                "--config",
                str(self.config_path),
                "--measured",
                "[[2,3],[4,5]]",
                "--background",
                "[[1,1],[1,2]]",
            ]
        )
        self.assertEqual((code, stderr), (0, ""))
        result = json.loads(stdout)
        self.assertEqual(result["input_mode"], "json_complex_vectors")
        self.assertEqual(
            result["background_subtracted"],
            [[1.0, 2.0], [3.0, 3.0]],
        )

    def test_cli_rejects_mixed_or_incomplete_modes(self):
        for argv in (
            [
                "--measured",
                "[[1,0]]",
                "--background-nfd",
                str(self.background),
                "--component",
                "Ez",
            ],
            [
                "--measured-nfd",
                str(self.measured),
                "--background-nfd",
                str(self.background),
            ],
        ):
            code, _, _ = self._call(
                [
                    "postprocess",
                    "--config",
                    str(self.config_path),
                    *argv,
                ]
            )
            self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
