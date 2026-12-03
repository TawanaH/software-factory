"""Tests for `factory self-update` against real local git repositories."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from factory.config import SelfUpdateConfig  # noqa: E402
from factory.updater import UpdateError, self_update  # noqa: E402

PASSING_TEST = "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n"
FAILING_TEST = "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.fail('boom')\n"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


class TestSelfUpdate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.origin = base / "origin.git"
        self.dev = base / "dev"
        self.live = base / "live"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.dev)], check=True)
        for repo_cfg in (("user.name", "t"), ("user.email", "t@example.com")):
            git(self.dev, "config", *repo_cfg)
        self.push_commit(PASSING_TEST, "initial")
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.live)], check=True)
        self.state = base / "state"
        self.marker = base / "post-update-ran"
        self.post_update = [[sys.executable, "-c", f"open({str(self.marker)!r}, 'w').close()"]]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def push_commit(self, test_source: str, message: str) -> str:
        (self.dev / "tests").mkdir(exist_ok=True)
        (self.dev / "tests" / "test_sample.py").write_text(test_source)
        git(self.dev, "add", "-A")
        git(self.dev, "commit", "-q", "-m", message)
        git(self.dev, "push", "-q", "origin", "HEAD:main")
        return git(self.dev, "rev-parse", "HEAD")

    def update(self) -> list[str]:
        return self_update(self.live, SelfUpdateConfig(), self.post_update, self.state)

    def test_fast_forwards_to_a_passing_commit_and_runs_post_update(self) -> None:
        target = self.push_commit(PASSING_TEST + "# change\n", "passing change")
        logs = self.update()
        self.assertEqual(git(self.live, "rev-parse", "HEAD"), target)
        self.assertTrue(self.marker.exists())
        self.assertIn(f"-> {target[:7]}", logs[0])
        self.assertEqual(len(git(self.live, "worktree", "list").splitlines()), 1)

    def test_second_run_after_applying_does_nothing(self) -> None:
        self.update()
        self.marker.unlink()
        self.assertTrue(self.update()[0].startswith("up to date"))
        self.assertFalse(self.marker.exists())

    def test_failing_tests_keep_the_old_commit_and_alert_once(self) -> None:
        head = git(self.live, "rev-parse", "HEAD")
        self.push_commit(FAILING_TEST, "broken change")
        with self.assertRaisesRegex(UpdateError, "tests failed"):
            self.update()
        self.assertEqual(git(self.live, "rev-parse", "HEAD"), head)
        self.assertFalse(self.marker.exists())
        self.assertEqual(len(git(self.live, "worktree", "list").splitlines()), 1)
        self.assertIn("waiting for a new commit", self.update()[0])
        fixed = self.push_commit(PASSING_TEST + "# fixed\n", "fix")
        self.update()
        self.assertEqual(git(self.live, "rev-parse", "HEAD"), fixed)

    def test_uncommitted_changes_block_the_update(self) -> None:
        head = git(self.live, "rev-parse", "HEAD")
        self.push_commit(PASSING_TEST + "# change\n", "passing change")
        (self.live / "tests" / "test_sample.py").write_text(PASSING_TEST + "# local edit\n")
        with self.assertRaisesRegex(UpdateError, "uncommitted changes"):
            self.update()
        self.assertEqual(git(self.live, "rev-parse", "HEAD"), head)

    def test_other_branch_blocks_the_update(self) -> None:
        git(self.live, "switch", "-q", "-c", "feature")
        with self.assertRaisesRegex(UpdateError, "not 'main'"):
            self.update()

    def test_diverged_branch_blocks_the_update(self) -> None:
        self.push_commit(PASSING_TEST + "# remote\n", "remote change")
        git(self.live, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "local")
        head = git(self.live, "rev-parse", "HEAD")
        with self.assertRaisesRegex(UpdateError, "diverged"):
            self.update()
        self.assertEqual(git(self.live, "rev-parse", "HEAD"), head)

    def test_failed_post_update_is_reported_and_retried(self) -> None:
        target = self.push_commit(PASSING_TEST + "# change\n", "passing change")
        good = self.post_update
        self.post_update = [[sys.executable, "-c", "raise SystemExit(1)"]]
        with self.assertRaisesRegex(UpdateError, "will retry"):
            self.update()
        self.assertEqual(git(self.live, "rev-parse", "HEAD"), target)
        self.post_update = good
        self.update()
        self.assertTrue(self.marker.exists())


if __name__ == "__main__":
    unittest.main()
