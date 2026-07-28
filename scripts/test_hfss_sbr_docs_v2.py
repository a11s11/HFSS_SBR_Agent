from __future__ import annotations

import argparse
import re
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlparse

import yaml

SCRIPT_ROOT = Path(__file__).resolve().parent
if str(SCRIPT_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPT_ROOT))
import hfss_sbr


ROOT = Path(__file__).resolve().parents[1]
COMMAND_OPTIONS = {
    "audit": {"--config", "--receipt", "--shareable"},
    "preflight": {"--config", "--receipt", "--shareable"},
    "status": {"--config", "--receipt", "--shareable", "--checkpoint"},
    "build": {
        "--config", "--receipt", "--shareable", "--output", "--overwrite",
        "--execute", "--identity-evidence",
    },
    "attached-pre": {"--identity-evidence", "--receipt", "--shareable"},
    "dso-audit": {
        "--config", "--receipt", "--shareable", "--acf", "--execute",
        "--identity-evidence",
    },
    "dso-configure": {
        "--config", "--receipt", "--shareable", "--acf", "--execute",
        "--identity-evidence", "--allow-registry-mutation", "--rollback-acf",
    },
    "dso-restore": {
        "--config", "--receipt", "--shareable", "--acf", "--execute",
        "--identity-evidence", "--allow-registry-mutation", "--rollback-acf",
    },
    "pilot": {
        "--config", "--receipt", "--shareable", "--allow-solve", "--output",
        "--execute", "--identity-evidence", "--payload",
    },
    "run": {
        "--config", "--receipt", "--shareable", "--allow-solve", "--output",
        "--execute", "--identity-evidence", "--payload",
    },
    "resume": {
        "--config", "--receipt", "--shareable", "--checkpoint",
        "--allow-solve", "--execute", "--identity-evidence", "--payload",
        "--controller-timeout-observed",
    },
    "postprocess": {
        "--config", "--receipt", "--shareable", "--measured", "--background",
        "--measured-nfd", "--measured-nfd-evidence", "--background-nfd",
        "--background-nfd-evidence", "--measured-csv",
        "--measured-csv-evidence", "--background-csv",
        "--background-csv-evidence", "--component", "--weights",
        "--non-hermitian",
    },
    "validate": {
        "--config", "--receipt", "--shareable", "--nfd", "--nfd-evidence",
        "--csv", "--csv-evidence", "--input-receipt", "--script",
        "--script-mode",
    },
    "redact-receipt": {"--input", "--output"},
    "compatibility": set(),
    "migrate-config": {"--config", "--output"},
    "selfcheck": set(),
}
STRUCTURED_FIELDS = (
    "版本", "现象", "证据", "原因或边界", "修复", "防复发", "验收方法",
)


def public_markdown_paths(root: Path) -> tuple[Path, ...]:
    return (
        root / "README.md",
        root / "SKILL.md",
        *sorted((root / "references").glob("*.md")),
    )


def external_url_violations(paths: tuple[Path, ...]) -> list[str]:
    violations = []
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for url in re.findall(r"https?://[^\s)<>\]]+", text):
            parsed = urlparse(url)
            if (
                parsed.scheme != "https"
                or parsed.hostname != "ansyshelp.ansys.com"
                or not parsed.path.startswith("/public/Views/")
            ):
                violations.append(f"{path}: {url}")
        if re.search(r"(?i)(?:file|vscode)://", text):
            violations.append(f"{path}: local URI")
    return violations


class V2PublicDocumentationTests(unittest.TestCase):
    def _read(self, relative: str) -> str:
        return (ROOT / relative).read_text(encoding="utf-8")

    def test_skill_is_concise_explicit_and_routes_by_profile(self) -> None:
        text = self._read("SKILL.md")
        self.assertLess(len(text.splitlines()), 220)
        self.assertIn("仅在用户显式调用", text)
        self.assertIn("hfss-2023.1-legacy", text)
        self.assertIn("hfss-2026.1-live", text)
        self.assertIn("allow_solve", text)
        self.assertIn("allow_registry_mutation", text)
        self.assertIn("GUI 只用于必要的状态确认", text)
        self.assertIn("HFSS2023_1历史兼容与接口经验.md", text)
        self.assertIn("HFSS2026_1接口与宿主边界.md", text)

    def test_readme_covers_exact_profiles_commands_and_evidence_boundaries(self) -> None:
        text = self._read("README.md")
        required = (
            "hfss_sbr_agent/v2",
            "hfss-2023.1-legacy",
            "hfss-2026.1-live",
            "历史实机工件",
            "当前环境未重新认证",
            "当前实时执行档",
            "compatibility",
            "migrate-config",
            "Design.Analyze",
            "Optimetrics.SolveSetup",
            "ScatteredFields",
            "离线 CI",
            "隐私边界",
            "物理边界",
        )
        for token in required:
            with self.subTest(token=token):
                self.assertIn(token, text)
        self.assertIn("17 个命令", text)
        self.assertNotIn("自动选择最近版本", text)

    def test_parser_and_public_table_match_independent_17_command_contract(self) -> None:
        parser = hfss_sbr.build_parser()
        subparsers = next(
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        self.assertEqual(set(subparsers.choices), set(COMMAND_OPTIONS))
        for command, expected_options in COMMAND_OPTIONS.items():
            actual_options = {
                option
                for action in subparsers.choices[command]._actions
                for option in action.option_strings
                if option not in {"-h", "--help"}
            }
            with self.subTest(command=command, source="parser"):
                self.assertEqual(actual_options, expected_options)

        reference = self._read("references/配置合同与命令接口.md")
        command_table = reference.split("## 4. 17 个命令", 1)[1].split(
            "### 4.1", 1
        )[0]
        rows = {}
        for line in command_table.splitlines():
            match = re.match(r"^\| `([^`]+)` \|(.+)\|$", line)
            if match and match.group(1) in COMMAND_OPTIONS:
                rows[match.group(1)] = line
        self.assertEqual(set(rows), set(COMMAND_OPTIONS))
        for command, expected_options in COMMAND_OPTIONS.items():
            documented = set(re.findall(r"`(--[a-z0-9-]+)`", rows[command]))
            with self.subTest(command=command, source="public table"):
                self.assertEqual(documented, expected_options)

    def test_public_postprocess_and_validate_modes_match_handlers(self) -> None:
        reference = self._read("references/配置合同与命令接口.md")
        postprocess_contracts = (
            "--measured <json> --background <json>",
            "--measured-nfd <target.nfd>",
            "--measured-nfd-evidence <target.provenance.json>",
            "--background-nfd <background.nfd>",
            "--background-nfd-evidence <background.provenance.json>",
            "--measured-csv <target.csv>",
            "--measured-csv-evidence <target.provenance.json>",
            "--background-csv <background.csv>",
            "--background-csv-evidence <background.provenance.json>",
            "--component <name>",
            "--weights <json>",
            "--non-hermitian",
            "三个严格互斥",
            "仅限 `hfss-2023.1-legacy`",
            "process_nfd_pair(...)",
            "process_csv_pair(...)",
        )
        validate_contracts = (
            "可重复 `--nfd`",
            "可重复 `--nfd-evidence`",
            "按位置一一配对",
            "可重复 `--csv`",
            "可重复 `--csv-evidence`",
            "可重复 `--input-receipt`",
            "可重复 `--script`",
            "`--script-mode strict`",
            "`--script-mode model_payload`",
        )
        for token in (*postprocess_contracts, *validate_contracts):
            with self.subTest(token=token):
                self.assertIn(token, reference)

    def test_version_guides_and_structured_failure_entries_exist(self) -> None:
        legacy = self._read("references/HFSS2023_1历史兼容与接口经验.md")
        live = self._read("references/HFSS2026_1接口与宿主边界.md")
        faults = self._read("references/故障模式与回归防护.md")
        structured = "版本—现象—证据—原因或边界—修复—防复发—验收方法"
        self.assertIn(structured, legacy)
        self.assertIn(structured, faults)
        for token in (
            "COM 返回成功假阳性",
            "HFSSCOMENGINE",
            "ucrtbase",
            "Windows 11",
            "参考工程差分",
            "Save/Analyze",
            "隐式 false",
            "单位歧义",
            "91 点",
            "缺失点",
        ):
            with self.subTest(legacy_token=token):
                self.assertIn(token, legacy)
        for token in (
            "DesktopPlugin",
            "Native gRPC",
            "ScriptEnv.Release",
            "MAX_PATH",
            "typeperf",
            "marshal",
            "控制器超时",
            "用户中止",
        ):
            with self.subTest(live_token=token):
                self.assertIn(token, live)

    def test_every_structured_failure_entry_has_all_seven_fields(self) -> None:
        targets = (
            (
                "references/HFSS2023_1历史兼容与接口经验.md",
                "## 10. 结构化历史故障条目",
                "## 11.",
                6,
            ),
            (
                "references/HFSS2026_1接口与宿主边界.md",
                "## 9. 2026.1 调试经验与验收",
                "## 10.",
                7,
            ),
            (
                "references/故障模式与回归防护.md",
                "## 多版本优先故障条目",
                "## 完整故障矩阵",
                6,
            ),
        )
        checked = 0
        for path, start_token, end_token, expected_count in targets:
            text = self._read(path)
            section = text.split(start_token, 1)[1].split(end_token, 1)[0]
            blocks = re.split(r"(?m)^### ", section)[1:]
            self.assertEqual(len(blocks), expected_count, path)
            for block in blocks:
                title = block.splitlines()[0]
                for field in STRUCTURED_FIELDS:
                    with self.subTest(path=path, entry=title, field=field):
                        self.assertRegex(
                            block,
                            rf"(?m)^- \*\*{re.escape(field)}\*\*—",
                        )
                checked += 1
        self.assertEqual(checked, 19)

    def test_example_uses_v2_exact_profile(self) -> None:
        parsed = yaml.safe_load(
            self._read("references/rotating_plate.example.yaml")
        )
        self.assertEqual(parsed["schema"], "hfss_sbr_agent/v2")
        self.assertEqual(
            parsed["toolchain"],
            {
                "profile_id": "hfss-2026.1-live",
                "product_version": "2026.1",
                "host": "localhost",
            },
        )
        self.assertNotIn("schema_version", parsed)

    def test_openai_metadata_is_multiversion_and_explicit(self) -> None:
        parsed = yaml.safe_load(self._read("agents/openai.yaml"))
        interface = parsed["interface"]
        self.assertIn("2023.1", interface["short_description"])
        self.assertIn("2026.1", interface["short_description"])
        self.assertIn("$hfss-sbr-agent", interface["default_prompt"])
        self.assertEqual(
            parsed["policy"], {"allow_implicit_invocation": False}
        )

    def test_ci_matrix_and_utf8_gates(self) -> None:
        text = self._read(".github/workflows/offline-validation.yml")
        self.assertIn('python-version: "${{ matrix.python-version }}"', text)
        self.assertRegex(
            text,
            re.compile(
                r"python-version:\s*\n\s*-\s*\"3\.10\"\s*\n\s*-\s*\"3\.11\""
            ),
        )
        self.assertIn("PYTHONUTF8", text)
        self.assertIn("compatibility", text)
        self.assertIn("hfss_sbr_agent/v2", text)
        self.assertIn("test_hfss_sbr*.py", text)
        self.assertIn("hfss_sbr_release_validate.py", text)
        self.assertIn("PowerShell AST PASS", text)

    def test_every_external_url_uses_explicit_official_allowlist(self) -> None:
        paths = public_markdown_paths(ROOT)
        self.assertEqual(
            paths,
            (
                ROOT / "README.md",
                ROOT / "SKILL.md",
                *sorted((ROOT / "references").glob("*.md")),
            ),
        )
        self.assertTrue(any("https://" in path.read_text(encoding="utf-8")
                            for path in paths))
        self.assertEqual(external_url_violations(paths), [])

    def test_external_url_allowlist_rejects_synthetic_public_markdown(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_root = Path(temporary_directory)
            (temporary_root / "references").mkdir()
            (temporary_root / "README.md").write_text(
                "https://ansyshelp.ansys.com/public/Views/ok",
                encoding="utf-8",
            )
            (temporary_root / "SKILL.md").write_text(
                "https://example.com/not-official",
                encoding="utf-8",
            )
            (temporary_root / "references" / "extra.md").write_text(
                "file:///private/help.html",
                encoding="utf-8",
            )
            violations = external_url_violations(
                public_markdown_paths(temporary_root)
            )
            self.assertEqual(len(violations), 2)
            self.assertTrue(any("example.com" in item for item in violations))
            self.assertTrue(any("local URI" in item for item in violations))


if __name__ == "__main__":
    unittest.main()
