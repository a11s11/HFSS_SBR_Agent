"""Offline structural tests for persistent attached identity evidence."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("invoke_attached_aedt.ps1").resolve()


@unittest.skipUnless(
    os.name == "nt",
    "attached wrapper contract is Windows PowerShell specific",
)
class AttachedWrapperTests(unittest.TestCase):
    def _invoke_with_persist_path(self, value: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(SCRIPT),
                "-Port",
                "1",
                "-Pid",
                "1",
                "-SessionId",
                "0",
                "-DesktopConfiguration",
                "PublicTest",
                "-PersistIdentityEvidencePath",
                value,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )

    def test_powershell_ast_is_valid(self):
        command = (
            "$errors=$null;$tokens=$null;"
            "[Management.Automation.Language.Parser]::ParseFile("
            "$env:HFSS_WRAPPER,[ref]$tokens,[ref]$errors)|Out-Null;"
            "if($errors.Count -ne 0){"
            "$errors|ForEach-Object{$_.Message};exit 1}"
        )
        environment = os.environ.copy()
        environment["HFSS_WRAPPER"] = str(SCRIPT)
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                command,
            ],
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_relative_missing_parent_and_existing_paths_fail_early(self):
        relative = self._invoke_with_persist_path("relative_identity.json")
        self.assertNotEqual(relative.returncode, 0)
        self.assertIn(
            "absolute", (relative.stdout + relative.stderr).lower()
        )

        with tempfile.TemporaryDirectory(
            prefix="hfss_attached_wrapper_"
        ) as raw_root:
            root = Path(raw_root)
            missing = root / "missing" / "identity.json"
            missing_parent = self._invoke_with_persist_path(str(missing))
            self.assertNotEqual(missing_parent.returncode, 0)
            self.assertIn(
                "parent", (missing_parent.stdout + missing_parent.stderr).lower()
            )

            existing = root / "identity.json"
            existing.write_text("do not replace\n", encoding="utf-8")
            collision = self._invoke_with_persist_path(str(existing))
            self.assertNotEqual(collision.returncode, 0)
            self.assertIn(
                "overwrite", (collision.stdout + collision.stderr).lower()
            )
            self.assertEqual(
                existing.read_text(encoding="utf-8"), "do not replace\n"
            )

    def test_persistence_is_explicit_success_only_and_default_cleanup_remains(self):
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("[string]$PersistIdentityEvidencePath", text)
        self.assertIn("$PersistIdentityEvidence", text)
        self.assertIn("$PersistentEvidenceCommitted", text)
        self.assertIn("SENSITIVE", text)
        self.assertIn("[IO.File]::Move(", text)
        self.assertIn("Remove-Item -LiteralPath $EvidencePath -Force", text)

        verification = text.index(
            "The attached-pre receipt identity does not match"
        )
        commit = text.index("[IO.File]::Move(")
        output = text.rindex("$Receipt")
        self.assertLess(verification, commit)
        self.assertLess(commit, output)

        for forbidden in (
            "OpenProject(",
            ".Analyze(",
            "SolveSetup(",
            "ScriptEnv.Initialize",
            "Set-ItemProperty",
            "New-ItemProperty",
        ):
            self.assertNotIn(forbidden, text)


if __name__ == "__main__":
    unittest.main()
