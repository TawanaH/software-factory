"""Tests for the independent minimalist reviewer and daily retro."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from factory.config import FactoryConfig, ModelConfig, RepoConfig  # noqa: E402
from factory.retro import extract_factory_wide_section, run_retro  # noqa: E402
from factory.reviewer import parse_review_verdict, run_review  # noqa: E402
from factory.telemetry import TelemetryStore  # noqa: E402


class FakeOneShotDriver:
    name = "fake"

    def __init__(self, response: str) -> None:
        self.response = response
        self.calls: list[dict] = []

    def is_available(self) -> tuple[bool, str]:
        return True, "ok"

    def run_one_shot(
        self,
        cwd: Path,
        prompt: str,
        model: ModelConfig,
        title: str,
        output_schema_path: Path | None = None,
        project: str | None = None,
    ) -> str:
        self.calls.append({"title": title, "model": model.model, "prompt": prompt})
        return self.response


class TestReviewerAndRetro(unittest.TestCase):
    def test_parse_fenced_json_verdict(self) -> None:
        raw = '```json\n{"verdict":"revise","summary":"Has bloat","findings":[{"severity":"blocking","category":"bloat","file":"a.py","line":4,"message":"unused helper","suggestion":"delete"}]}\n```'
        res = parse_review_verdict(raw, model="gemini-2.5-pro")
        self.assertEqual(res.verdict, "revise")
        self.assertFalse(res.is_clean)
        self.assertEqual(len(res.findings), 1)

    def test_reviewer_skips_tiny_diff_and_runs_on_larger_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "-C", str(root), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
            (root / "x.py").write_text("x = 1\n")
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(root), "checkout", "-b", "factory/issue-1"], check=True, capture_output=True)

            # Tiny 1-line change -> skipped (0 tokens)
            (root / "x.py").write_text("x = 2\n")
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-m", "tiny"], check=True, capture_output=True)

            cfg = FactoryConfig()
            drv = FakeOneShotDriver(json.dumps({"verdict": "clean", "summary": "solid", "findings": []}))
            tel = TelemetryStore(root / "state")
            res_small = run_review(root, "main", cfg, drv, telemetry=tel)
            self.assertTrue(res_small.skipped)
            self.assertEqual(len(drv.calls), 0)
            skip_events = [e for e in tel.read_events() if e.get("event") == "reviewer_verdict"]
            self.assertEqual([(e["verdict"], e["reason"]) for e in skip_events], [("skipped", "small_diff")])

            # Larger diff with a lint suppression -> calls reviewer and includes preflight static signal
            lines = [f"line_{i} = {i}" for i in range(40)]
            lines[5] = "line_5 = 5  # type: ignore"
            (root / "x.py").write_text("\n".join(lines) + "\n")
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-m", "bigger"], check=True, capture_output=True)
            res_big = run_review(root, "main", cfg, drv, telemetry=tel)
            self.assertFalse(res_big.skipped)
            self.assertTrue(res_big.is_clean)
            self.assertEqual(len(drv.calls), 1)
            self.assertIn("Lint/type suppressions added", drv.calls[0]["prompt"])

    def test_retro_skips_quiet_day_and_sanitizes_factory_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg = FactoryConfig()
            tel = TelemetryStore(state)
            drv = FakeOneShotDriver(
                "# Factory Retro\n\n"
                "## Repo-local suggestions (private)\n"
                "- Secret work repo hint\n\n"
                "## Factory-wide proposals\n"
                "- Add preflight check for unused imports.\n"
            )

            # Quiet day -> 0 LLM calls
            quiet = run_retro(cfg, [], drv, telemetry=tel, state_dir=state)
            self.assertFalse(quiet.ran)
            self.assertEqual(len(drv.calls), 0)

            # Active day -> writes report & extracts only sanitized factory-wide section
            tel.record("pr_merged", repo="acme/secret", issue=1, pr=10)
            active = run_retro(cfg, [RepoConfig(name="acme/secret", file_path=state / "s.md")], drv, telemetry=tel, state_dir=state)
            self.assertTrue(active.ran)
            self.assertIsNotNone(active.report_path)
            content = active.report_path.read_text(encoding="utf-8")
            section = extract_factory_wide_section(content)
            self.assertIn("unused imports", section)
            self.assertNotIn("Secret work repo", section)


if __name__ == "__main__":
    unittest.main()
