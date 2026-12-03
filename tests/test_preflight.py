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

    def test_preflight_blocks_secrets_and_env_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._init_repo(root)
            git(root, "checkout", "-b", "factory/issue-6")
            (root / ".env").write_text("SECRET=123\n", encoding="utf-8")
            (root / ".env.example").write_text("SECRET=placeholder\n", encoding="utf-8")
            (root / "cfg.py").write_text('KEY = "AKIA' + '1234567890ABCDEF"\n', encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-m", "Add secrets")

            report = run_preflight(root, "main", FactoryConfig(), run_commands=False)
            self.assertFalse(report.ok)
            self.assertEqual(report.risk.level, "HIGH")
            secret_files = {s.file for s in report.secrets}
            self.assertIn(".env", secret_files)
            self.assertIn("cfg.py", secret_files)
            self.assertNotIn(".env.example", secret_files)

    def test_preflight_flags_test_skips_deleted_tests_and_protected_patterns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._init_repo(root)
            (root / "tests").mkdir()
            (root / "tests" / "test_old.py").write_text("def test_a(): assert True\n", encoding="utf-8")
            (root / "tests" / "test_invariant.py").write_text("def test_inv(): assert True\n", encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-m", "Add tests")

            git(root, "checkout", "-b", "factory/issue-7")
            (root / "tests" / "test_old.py").unlink()
            (root / "tests" / "test_invariant.py").write_text(
                "import pytest\n@pytest.mark.skip\ndef test_inv(): assert True\n",
                encoding="utf-8",
            )
            git(root, "add", "-A")
            git(root, "commit", "-m", "Weaken tests")

            repo = RepoConfig(
                name="acme/demo",
                file_path=root / "demo.md",
                protected_test_patterns=["tests/*invariant*.py"],
            )
            report = run_preflight(root, "main", FactoryConfig(), repo=repo, run_commands=False)
            self.assertFalse(report.ok)
            self.assertEqual(report.deleted_test_files, ["tests/test_old.py"])
            self.assertEqual(len(report.test_skips), 1)
            self.assertEqual(report.protected_tests_touched, ["tests/test_invariant.py"])
            self.assertEqual(report.risk.level, "HIGH")
            self.assertIn("Risk:", report.render_markdown())

    def test_preflight_blocks_workflow_expression_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._init_repo(root)
            git(root, "checkout", "-b", "factory/issue-8")
            wf_dir = root / ".github" / "workflows"
            wf_dir.mkdir(parents=True)
            (wf_dir / "ci.yml").write_text(
                "name: CI\non: pull_request\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - name: unsafe\n        run: |\n          echo ${{ github.event.pull_request.title }}\n",
                encoding="utf-8",
            )
            git(root, "add", ".")
            git(root, "commit", "-m", "Add unsafe workflow")

            report = run_preflight(root, "main", FactoryConfig(), run_commands=False)
            self.assertFalse(report.ok)
            self.assertEqual(len(report.workflow_injections), 1)
            self.assertEqual(report.risk.level, "HIGH")
            self.assertTrue(any("expression injection" in e.lower() for e in report.errors))


if __name__ == "__main__":
    unittest.main()
