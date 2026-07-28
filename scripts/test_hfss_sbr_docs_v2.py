from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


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
        self.assertIn("PowerShell AST PASS", text)

    def test_only_official_ansys_help_links_are_used_for_interface_claims(self) -> None:
        public_docs = "\n".join(
            self._read(path)
            for path in (
                "README.md",
                "references/HFSS2023_1历史兼容与接口经验.md",
                "references/HFSS2026_1接口与宿主边界.md",
                "references/HFSS_SBR自动化建模与调试指南.md",
                "references/故障模式与回归防护.md",
            )
            if (ROOT / path).exists()
        )
        official = (
            "https://ansyshelp.ansys.com/public/Views/Secured/Electronics/"
        )
        self.assertIn(official, public_docs)
        self.assertNotIn("file://", public_docs.lower())
        self.assertNotRegex(public_docs, r"(?i)https?://(?:www\.)?scribd\.")


if __name__ == "__main__":
    unittest.main()
