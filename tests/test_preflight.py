"""Tests for deterministic preflight anti-slop gate against a real git repo."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from factory.config import FactoryConfig, RepoConfig  # noqa: E402
from factory.preflight import run_preflight  # noqa: E402


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


class TestPreflight(unittest.TestCase):
    def _init_repo(self, path: Path) -> None:
        git(path, "init", "-b", "main")
        git(path, "config", "user.email", "test@example.com")
        git(path, "config", "user.name", "Test")
        (path / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        git(path, "add", ".")
        git(path, "commit", "-m", "initial")

    def test_preflight_blocks_stubs_and_command_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._init_repo(root)
            git(root, "checkout", "-b", "factory/issue-1")
            (root / "app.py").write_text(
                "def add(a, b):\n    # TODO: handle floats\n    return a + b\n",
                encoding="utf-8",
            )
            (root / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-m", "add stub")

            cfg = FactoryConfig()
            repo = RepoConfig(
                name="acme/demo",
                file_path=root / "demo.md",
                preflight_commands=["python3 -c 'import sys; sys.exit(0)'", "python3 -c 'import sys; sys.exit(1)'"],
            )
            report = run_preflight(root, "main", cfg, repo=repo)
            self.assertFalse(report.ok)
            self.assertEqual(len(report.stubs), 1)
            self.assertEqual(report.dependency_files_touched, ["package.json"])
            self.assertEqual(len(report.command_checks), 2)
            self.assertTrue(report.command_checks[0].passed)
            self.assertFalse(report.command_checks[1].passed)

    def test_preflight_passes_clean_minimal_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._init_repo(root)
            git(root, "checkout", "-b", "factory/issue-2")
            (root / "app.py").write_text("def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n")
            git(root, "add", ".")
            git(root, "commit", "-m", "add sub")

            cfg = FactoryConfig()
            repo = RepoConfig(name="acme/demo", file_path=root / "demo.md", preflight_commands=["true"])
            report = run_preflight(root, "main", cfg, repo=repo)
            self.assertTrue(report.ok)
            self.assertIn("PASS", report.render_markdown())

    def test_preflight_blocks_ai_attribution_in_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._init_repo(root)
            git(root, "checkout", "-b", "factory/issue-3")
            (root / "app.py").write_text("def add(a, b):\n    return a + b + 0\n")
            git(root, "add", ".")
            git(root, "commit", "-m", "Touch add\n\nCo-Authored-By: Claude <noreply@anthropic.com>")

            report = run_preflight(root, "main", FactoryConfig(), run_commands=False)
            self.assertFalse(report.ok)
            self.assertTrue(any("AI attribution" in e for e in report.errors))

    def test_preflight_warns_on_lint_and_type_suppressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._init_repo(root)
            git(root, "checkout", "-b", "factory/issue-4")
            (root / "app.py").write_text(
                "def add(a, b):\n    return a + b  # type: ignore\n",
                encoding="utf-8",
            )
            (root / "ui.ts").write_text(
                "// @ts-ignore\n// eslint-disable-next-line no-any\nexport const x: any = 1;\n",
                encoding="utf-8",
            )
            git(root, "add", ".")
            git(root, "commit", "-m", "Add suppressions")

            report = run_preflight(root, "main", FactoryConfig(), run_commands=False)
            self.assertTrue(report.ok)
            self.assertEqual(len(report.suppressions), 3)
            self.assertTrue(any("suppression" in w.lower() for w in report.warnings))
            self.assertIn("Lint/type suppressions added", report.render_markdown())

    def test_preflight_allows_large_clean_diff_without_line_cap_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._init_repo(root)
            git(root, "checkout", "-b", "factory/issue-5")
            (root / "big.py").write_text("\n".join(f"x_{i} = {i}" for i in range(500)) + "\n", encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-m", "Add large clean file")

            report = run_preflight(root, "main", FactoryConfig(), run_commands=False)
            self.assertTrue(report.ok)
            self.assertEqual(report.warnings, [])
            self.assertNotIn("budget", report.render_markdown().lower())


if __name__ == "__main__":
    unittest.main()
