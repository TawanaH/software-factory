"""Tests for configuration loading, templates, and frontmatter parsing."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from factory.config import (  # noqa: E402
    factory_root,
    load_factory_config,
    load_repo_config,
    load_repo_configs,
)


class TestConfig(unittest.TestCase):
    def test_shipped_presets_load_cleanly(self) -> None:
        tpl_dir = factory_root() / "templates"
        for name in ("config.claude-only.json", "config.claude-gemini.json"):
            with tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                (home / "config.json").write_text((tpl_dir / name).read_text(encoding="utf-8"))
                cfg = load_factory_config(home)
                self.assertEqual(cfg.driver, "t3")
                self.assertEqual(cfg.max_workers, 3)
                self.assertTrue(cfg.worker_model.model)
                self.assertTrue(cfg.reviewer_model.model)

    def test_claude_gemini_preset_uses_different_reviewer_provider(self) -> None:
        tpl = factory_root() / "templates" / "config.claude-gemini.json"
        data = json.loads(tpl.read_text(encoding="utf-8"))
        self.assertNotEqual(
            data["models"]["worker"]["provider"],
            data["models"]["reviewer"]["provider"],
        )

    def test_repo_template_parses_frontmatter(self) -> None:
        tpl = factory_root() / "templates" / "repo.example.md"
        repo = load_repo_config(tpl)
        self.assertEqual(repo.name, "owner/name")
        self.assertEqual(repo.base_branch, "main")
        self.assertEqual(repo.merge_method, "squash")
        self.assertFalse(repo.branch_protection)
        self.assertTrue(repo.auto_merge_on_lgtm)
        self.assertEqual(repo.max_diff_lines, 400)
        self.assertEqual(len(repo.protected_paths), 1)
        self.assertEqual(repo.protected_paths[0].path_prefix, "infra/")
        self.assertEqual(repo.protected_paths[0].reviewer, "@infra-team")
        self.assertEqual(repo.preflight_commands, ["npm run typecheck", "npm run lint", "npm test"])

    def test_load_repo_configs_ignores_examples(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repos_dir = home / "repos"
            repos_dir.mkdir()
            (repos_dir / "example.example.md").write_text("---\nrepo: a/b\n---\n")
            (repos_dir / "widgets.md").write_text("---\nrepo: acme/widgets\nbase_branch: dev\n---\n# acme/widgets\n")
            repos = load_repo_configs(home)
            self.assertEqual([r.name for r in repos], ["acme/widgets"])
            self.assertEqual(repos[0].base_branch, "dev")

    def test_frontmatter_parses_inline_lists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "team.md"
            p.write_text('---\nrepo: org/app\nallowed_authors: [alice, "bob", carol]\n---\n', encoding="utf-8")
            repo = load_repo_config(p)
            self.assertEqual(repo.allowed_authors, ["alice", "bob", "carol"])


if __name__ == "__main__":
    unittest.main()
