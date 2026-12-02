"""Structural tests for the principles library, trigger index, schema, and CLI."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from factory.config import factory_root  # noqa: E402


class TestPrinciples(unittest.TestCase):
    def test_rules_trigger_index_matches_principles_directory(self) -> None:
        root = factory_root()
        rules_text = (root / "prompts" / "rules.md").read_text(encoding="utf-8")
        referenced = set(re.findall(r"`prompts/principles/([a-z0-9\-]+\.md)`", rules_text))
        on_disk = {p.name for p in (root / "prompts" / "principles").glob("*.md")}

        self.assertTrue(on_disk, "prompts/principles/ must not be empty")
        self.assertEqual(
            referenced,
            on_disk,
            "prompts/rules.md trigger index and prompts/principles/*.md must stay in 1:1 sync",
        )

    def test_each_principle_file_has_heading_and_litmus_test(self) -> None:
        principles_dir = factory_root() / "prompts" / "principles"
        for path in sorted(principles_dir.glob("*.md")):
            text = path.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("# "), f"{path.name} should start with an H1 title")
            self.assertIn("**Litmus test:**", text, f"{path.name} must include a concrete litmus test")

    def test_review_schema_supports_comments_and_prose_categories(self) -> None:
        schema = json.loads((factory_root() / "schemas" / "review-verdict.json").read_text(encoding="utf-8"))
        categories = schema["properties"]["findings"]["items"]["properties"]["category"]["enum"]
        self.assertIn("comments", categories)
        self.assertIn("prose", categories)
        self.assertIn("bloat", categories)

    def test_cli_principles_list_and_show(self) -> None:
        bin_path = factory_root() / "bin" / "factory"
        res_list = subprocess.run([str(bin_path), "principles"], capture_output=True, text=True, check=False)
        self.assertEqual(res_list.returncode, 0, res_list.stderr)
        self.assertIn("minimal-diff", res_list.stdout)
        self.assertIn("validate-at-boundaries", res_list.stdout)

        res_show = subprocess.run(
            [str(bin_path), "principles", "minimal-diff"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_show.returncode, 0, res_show.stderr)
        self.assertIn("# Minimal Diff", res_show.stdout)


if __name__ == "__main__":
    unittest.main()
