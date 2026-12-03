"""Tests for the zero-token fingerprint watcher."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from factory.config import FactoryConfig, RepoConfig  # noqa: E402
from factory.drivers import WorkerStatus  # noqa: E402
from factory.watcher import SWEEP_INTERVAL_SECONDS, Watcher  # noqa: E402


class FakeDriver:
    name = "fake"

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.workers: list[WorkerStatus] = []

    def is_available(self) -> tuple[bool, str]:
        return (self.ok, "ready" if self.ok else "closed")

    def list_workers(self, repo: RepoConfig) -> list[WorkerStatus]:
        return list(self.workers)


class FakeGH:
    def __init__(self) -> None:
        self.snapshot: dict[str, Any] = {}

    def watch_snapshot(self, repo: str, labels: list[str]) -> dict[str, Any]:
        return self.snapshot


def make_snapshot(label: str, issue_at: str, pr_at: str, rollup: str = "SUCCESS") -> dict[str, Any]:
    return {
        "data": {
            "repository": {
                "issues": {
                    "nodes": [
                        {
                            "number": 5,
                            "updatedAt": issue_at,
                            "labels": {"nodes": [{"name": label}]},
                        }
                    ]
                },
                "pullRequests": {
                    "nodes": [
                        {
                            "number": 50,
                            "headRefName": "factory/issue-5",
                            "baseRefName": "main",
                            "updatedAt": pr_at,
                            "mergeable": "MERGEABLE",
                            "commits": {
                                "nodes": [
                                    {"commit": {"oid": "abc", "statusCheckRollup": {"state": rollup}}}
                                ]
                            },
                        }
                    ]
                },
            }
        }
    }


class TestWatcher(unittest.TestCase):
    def test_change_detection_and_in_progress_muting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg = FactoryConfig()
            repo = RepoConfig(name="acme/widgets", file_path=state / "widgets.md")
            gh = FakeGH()
            driver = FakeDriver(ok=True)
            now = [1000.0]
            wakes = [0]

            def dispatch() -> list[str]:
                wakes[0] += 1
                return ["ok"]

            w = Watcher(cfg, [repo], gh, driver, dispatch, state_dir=state, now_fn=lambda: now[0])

            # 1. First run wakes
            gh.snapshot = make_snapshot("factory:pr-open", "t1", "t1")
            res = w.run()
            self.assertTrue(res.dispatched)
            self.assertEqual(wakes[0], 1)

            # 2. Unchanged stays quiet
            res = w.run()
            self.assertFalse(res.dispatched)
            self.assertEqual(wakes[0], 1)

            # 3. Owner comment on pr-open PR wakes
            gh.snapshot = make_snapshot("factory:pr-open", "t1", "t2")
            res = w.run()
            self.assertTrue(res.dispatched)
            self.assertEqual(wakes[0], 2)

            # 4. Moving to in-progress wakes once, then worker churn stays quiet
            gh.snapshot = make_snapshot("factory:in-progress", "t3", "t3")
            self.assertTrue(w.run().dispatched)
            gh.snapshot = make_snapshot("factory:in-progress", "t4", "t4")
            self.assertFalse(w.run().dispatched)

            # 5. Periodic sweep triggers after SWEEP_INTERVAL_SECONDS while in-progress
            now[0] += SWEEP_INTERVAL_SECONDS + 1
            res = w.run()
            self.assertTrue(res.dispatched)
            self.assertIn("sweep", res.reason)

            # 6. Driver unavailable stays quiet
            driver.ok = False
            gh.snapshot = make_snapshot("factory:pr-open", "t5", "t5")
            res = w.run()
            self.assertFalse(res.dispatched)

    def test_worker_settle_wakes_dispatch_without_github_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            repo = RepoConfig(name="acme/widgets", file_path=state / "widgets.md")
            gh = FakeGH()
            driver = FakeDriver(ok=True)
            wakes = [0]

            def dispatch() -> list[str]:
                wakes[0] += 1
                return ["ok"]

            w = Watcher(FactoryConfig(), [repo], gh, driver, dispatch, state_dir=state, now_fn=lambda: 1000.0)
            title = "factory acme/widgets#5"
            gh.snapshot = make_snapshot("factory:in-progress", "t1", "t1", rollup="PENDING")
            driver.workers = [WorkerStatus(ref="r", title=title, state="running")]
            self.assertTrue(w.run().dispatched)
            self.assertFalse(w.run().dispatched)

            # The worker settles; GitHub is unchanged, but the issue is now ready to move.
            driver.workers = [WorkerStatus(ref="r", title=title, state="settled")]
            self.assertTrue(w.run().dispatched)
            self.assertFalse(w.run().dispatched)

            # CI going green after the settle wakes again.
            gh.snapshot = make_snapshot("factory:in-progress", "t1", "t1", rollup="SUCCESS")
            self.assertTrue(w.run().dispatched)
            self.assertEqual(wakes[0], 3)

    def test_retries_cap_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg = FactoryConfig(max_watch_retries=2)
            repo = RepoConfig(name="acme/widgets", file_path=state / "widgets.md")
            gh = FakeGH()
            gh.snapshot = make_snapshot("factory", "t1", "t1")
            driver = FakeDriver(ok=True)
            fail = [True]

            def dispatch() -> list[str]:
                if fail[0]:
                    raise RuntimeError("boom")
                return ["recovered"]

            w = Watcher(cfg, [repo], gh, driver, dispatch, state_dir=state, now_fn=lambda: 100.0)

            # Initial attempt + 2 retries = 3 failing runs, then pauses on 4th
            for _ in range(3):
                with self.assertRaises(RuntimeError):
                    w.run()

            quiet_after_cap = w.run()
            self.assertFalse(quiet_after_cap.dispatched)

            # New GitHub state resets backoff and recovers cleanly
            fail[0] = False
            gh.snapshot = make_snapshot("factory", "t2", "t1")
            res = w.run()
            self.assertTrue(res.dispatched)
            self.assertFalse((state / "retries").exists())

    def test_step_errors_do_not_advance_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg = FactoryConfig(max_watch_retries=2)
            repo = RepoConfig(name="acme/widgets", file_path=state / "widgets.md")
            gh = FakeGH()
            gh.snapshot = make_snapshot("factory:pr-open", "t1", "t1")
            driver = FakeDriver(ok=True)
            calls = [0]

            def dispatch() -> list[str]:
                calls[0] += 1
                if calls[0] == 1:
                    return ["ERROR acme/widgets:merge: graphql limit"]
                return ["merged acme/widgets#50"]

            w = Watcher(cfg, [repo], gh, driver, dispatch, state_dir=state, now_fn=lambda: 100.0)
            res1 = w.run()
            self.assertTrue(res1.dispatched)
            self.assertFalse((state / "fingerprint").exists())
            self.assertEqual((state / "retries").read_text().strip(), "1")

            # Next tick retries automatically even with identical GitHub snapshot
            res2 = w.run()
            self.assertTrue(res2.dispatched)
            self.assertTrue((state / "fingerprint").exists())
            self.assertFalse((state / "retries").exists())

    def test_list_issues_uses_graphql_and_filters_author(self) -> None:
        from factory.github import GitHubClient

        calls: list[list[str]] = []

        class FakeGHClient(GitHubClient):
            def _json(self, args: list[str]):
                calls.append(args)
                return {
                    "data": {
                        "repository": {
                            "issues": {
                                "nodes": [
                                    {
                                        "number": 354,
                                        "title": "Speed up CI",
                                        "body": "Body",
                                        "author": {"login": "alice"},
                                        "labels": {"nodes": [{"name": "factory:pr-open"}]},
                                        "url": "https://github.com/org/repo/issues/354",
                                        "updatedAt": "2026-12-02T17:00:00Z",
                                        "state": "OPEN",
                                    },
                                    {
                                        "number": 355,
                                        "title": "Other",
                                        "body": "",
                                        "author": {"login": "bob"},
                                        "labels": {"nodes": [{"name": "factory:pr-open"}]},
                                        "url": "https://github.com/org/repo/issues/355",
                                        "updatedAt": "2026-12-02T16:00:00Z",
                                        "state": "OPEN",
                                    },
                                ]
                            }
                        }
                    }
                }

        gh = FakeGHClient()
        issues = gh.list_issues("org/repo", "factory:pr-open", state="all", author="alice")
        self.assertEqual([i["number"] for i in issues], [354])
        self.assertEqual(issues[0]["labels"], [{"name": "factory:pr-open"}])
        self.assertIn("graphql", calls[0])
        self.assertIn("states[]=OPEN", calls[0])
        self.assertIn("states[]=CLOSED", calls[0])


if __name__ == "__main__":
    unittest.main()
