"""Tests for the zero-token deterministic dispatcher."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from factory.config import FactoryConfig, ModelConfig, PathReviewerRule, RepoConfig  # noqa: E402
from factory.dispatcher import Dispatcher  # noqa: E402
from factory.telemetry import TelemetryStore  # noqa: E402


class MockDriver:
    name = "mock"

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.existing: dict[str, str] = {}
        self.launched: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self.archived: list[tuple[str, int]] = []
        self.fail_launch = False

    def is_available(self) -> tuple[bool, str]:
        return True, "ok"

    def find_worker(self, repo: RepoConfig, title: str) -> str | None:
        return self.existing.get(title)

    def launch_worker(
        self,
        repo: RepoConfig,
        issue_num: int,
        start_branch: str,
        branch_name: str,
        title: str,
        prompt: str,
        model: ModelConfig,
    ) -> str:
        if self.fail_launch:
            raise RuntimeError("launch error")
        self.launched.append(
            {
                "repo": repo.name,
                "issue": issue_num,
                "start": start_branch,
                "branch": branch_name,
                "title": title,
                "prompt": prompt,
                "model": model.model,
            }
        )
        tid = f"t-{issue_num}"
        self.existing[title] = tid
        return tid

    def send_to_worker(
        self,
        repo: RepoConfig,
        worker_ref: str,
        prompt: str,
        model: ModelConfig,
    ) -> str:
        self.sent.append({"ref": worker_ref, "prompt": prompt, "model": model.model})
        return worker_ref

    def archive_issue_threads(self, repo: RepoConfig, issue_num: int) -> list[str]:
        self.archived.append((repo.name, issue_num))
        return [f"t-{issue_num}"]


class MockGH:
    def __init__(self, owner: str = "tawana") -> None:
        self.owner = owner
        self.issues_by_label: dict[str, list[dict[str, Any]]] = {}
        self.issue_api: dict[int, dict[str, Any]] = {}
        self.issue_comments: dict[int, list[dict[str, Any]]] = {}
        self.issue_timeline: dict[int, list[dict[str, Any]]] = {}
        self.blocked_by: dict[int, list[dict[str, Any]]] = {}
        self.branches: set[str] = {"main", "dev"}
        self.prs: list[dict[str, Any]] = []
        self.pr_issue_comments: dict[int, list[dict[str, Any]]] = {}
        self.pr_reviews: dict[int, list[dict[str, Any]]] = {}
        self.pr_review_comments: dict[int, list[dict[str, Any]]] = {}

        self.merged: list[tuple[int, str, str]] = []
        self.pr_comments_posted: list[tuple[int, str]] = []
        self.issue_comments_posted: list[tuple[int, str]] = []
        self.label_edits: list[tuple[int, list[str], list[str]]] = []
        self.retargeted: list[tuple[int, str]] = []
        self.deleted_branches: list[str] = []
        self.closed_issues: list[int] = []
        self.reactions: list[tuple[str, str, int, str]] = []

    def get_owner(self) -> str:
        return self.owner

    def list_issues(self, repo: str, label: str, state: str = "open", author: str | None = None) -> list[dict[str, Any]]:
        return list(self.issues_by_label.get(label, []))

    def get_issue_api(self, repo: str, issue_num: int) -> dict[str, Any]:
        return self.issue_api.get(issue_num, {"number": issue_num, "sub_issues_summary": {"total": 0}})

    def list_issue_comments(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        return list(self.issue_comments.get(issue_num, []))

    def list_issue_timeline(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        return list(self.issue_timeline.get(issue_num, []))

    def list_blocked_by(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        return list(self.blocked_by.get(issue_num, []))

    def branch_exists(self, repo: str, branch: str) -> bool:
        return branch in self.branches

    def delete_remote_branch(self, repo: str, branch: str) -> bool:
        self.deleted_branches.append(branch)
        return True

    def edit_issue_labels(self, repo: str, issue_num: int, add: list[str] | None = None, remove: list[str] | None = None) -> None:
        self.label_edits.append((issue_num, list(add or []), list(remove or [])))

    def add_reaction(self, repo: str, kind: str, target_id: int, content: str) -> None:
        self.reactions.append((repo, kind, target_id, content))

    def comment_issue(self, repo: str, issue_num: int, body: str) -> None:
        self.issue_comments_posted.append((issue_num, body))

    def close_issue(self, repo: str, issue_num: int, comment: str) -> None:
        self.closed_issues.append(issue_num)
        self.issue_comments_posted.append((issue_num, comment))

    def list_prs(self, repo: str, state: str = "all", head: str | None = None, base: str | None = None) -> list[dict[str, Any]]:
        out = []
        for p in self.prs:
            if state != "all" and p.get("state", "").lower() != state.lower():
                continue
            if head and p.get("headRefName") != head:
                continue
            if base and p.get("baseRefName") != base:
                continue
            out.append(p)
        return out

    def get_pr(self, repo: str, pr_num: int) -> dict[str, Any]:
        for p in self.prs:
            if p["number"] == pr_num:
                return p
        return {}

    def list_pr_review_comments(self, repo: str, pr_num: int) -> list[dict[str, Any]]:
        return list(self.pr_review_comments.get(pr_num, []))

    def list_pr_reviews(self, repo: str, pr_num: int) -> list[dict[str, Any]]:
        return list(self.pr_reviews.get(pr_num, []))

    def list_pr_issue_comments(self, repo: str, pr_num: int) -> list[dict[str, Any]]:
        return list(self.pr_issue_comments.get(pr_num, []))

    def comment_pr(self, repo: str, pr_num: int, body: str) -> None:
        self.pr_comments_posted.append((pr_num, body))

    def edit_pr_base(self, repo: str, pr_num: int, base: str) -> None:
        self.retargeted.append((pr_num, base))

    def merge_pr(self, repo: str, pr_num: int, method: str, head_sha: str) -> None:
        self.merged.append((pr_num, method, head_sha))


class TestDispatcher(unittest.TestCase):
    def _make(self, tmp: str, repo: RepoConfig | None = None) -> tuple[Dispatcher, MockGH, MockDriver, TelemetryStore]:
        state = Path(tmp)
        cfg = FactoryConfig()
        r = repo or RepoConfig(name="acme/app", file_path=state / "app.md", merge_method="squash")
        gh = MockGH()
        drv = MockDriver(state)
        tel = TelemetryStore(state)
        now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        d = Dispatcher(cfg, [r], gh, drv, telemetry=tel, now_fn=lambda: now)
        return d, gh, drv, tel

    def test_lgtm_merges_and_protects_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = RepoConfig(
                name="acme/app",
                file_path=Path(tmp) / "app.md",
                merge_method="squash",
                protected_paths=[PathReviewerRule("infra/", "@ops")],
            )
            d, gh, _, tel = self._make(tmp, repo=repo)
            gh.issues_by_label["factory:pr-open"] = [
                {"number": 10, "state": "OPEN", "labels": [{"name": "factory:pr-open"}]},
                {"number": 11, "state": "OPEN", "labels": [{"name": "factory:pr-open"}]},
            ]
            gh.prs = [
                {
                    "number": 100,
                    "state": "OPEN",
                    "headRefName": "factory/issue-10",
                    "baseRefName": "main",
                    "mergeable": "MERGEABLE",
                    "commits": [{"oid": "sha10", "committedDate": "2026-12-01T10:00:00Z"}],
                    "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
                    "files": [{"path": "src/main.py"}],
                },
                {
                    "number": 101,
                    "state": "OPEN",
                    "headRefName": "factory/issue-11",
                    "baseRefName": "main",
                    "mergeable": "MERGEABLE",
                    "commits": [{"oid": "sha11", "committedDate": "2026-12-01T10:00:00Z"}],
                    "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
                    "files": [{"path": "infra/main.tf"}],
                },
            ]
            gh.pr_issue_comments[100] = [
                {"id": 1, "user": {"login": "tawana"}, "body": "LGTM!", "created_at": "2026-12-01T11:00:00Z"}
            ]
            gh.pr_issue_comments[101] = [
                {"id": 2, "user": {"login": "tawana"}, "body": "lgtm", "created_at": "2026-12-01T11:00:00Z"}
            ]

            d.run()
            self.assertEqual(gh.merged, [(100, "squash", "sha10")])
            self.assertTrue(any(p == 101 and "protected paths" in b for p, b in gh.pr_comments_posted))
            self.assertEqual(tel.summarize(days=1)["total_merges"], 1)

    def test_cleanup_retargets_and_wakes_stacked_child_for_rebase(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d, gh, drv, _ = self._make(tmp)
            gh.issues_by_label["factory:pr-open"] = [
                {"number": 20, "state": "OPEN", "labels": [{"name": "factory:pr-open"}]}
            ]
            gh.prs = [
                {
                    "number": 200,
                    "state": "MERGED",
                    "mergedAt": "2026-12-01T11:30:00Z",
                    "headRefName": "factory/issue-20",
                    "baseRefName": "main",
                },
                {
                    "number": 201,
                    "state": "OPEN",
                    "headRefName": "factory/issue-21",
                    "baseRefName": "factory/issue-20",
                },
            ]
            d.run()
            self.assertEqual(gh.retargeted, [(201, "main")])
            self.assertEqual(gh.deleted_branches, ["factory/issue-20"])
            self.assertEqual(gh.closed_issues, [20])
            self.assertEqual(drv.archived, [("acme/app", 20)])
            self.assertEqual(len(drv.launched), 1)
            self.assertEqual(drv.launched[0]["issue"], 21)
            self.assertIn("OLD_BASE=factory/issue-20", drv.launched[0]["prompt"])

    def test_pickup_respects_complex_model_and_chains(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d, gh, drv, _ = self._make(tmp)
            gh.issues_by_label["factory"] = [
                {"number": 1, "body": "Parent epic", "labels": [{"name": "factory"}]},
                {"number": 2, "body": "Normal task\nBase: dev", "labels": [{"name": "factory"}]},
                {"number": 3, "body": "Hard task", "labels": [{"name": "factory"}, {"name": "factory:complex"}]},
            ]
            gh.issue_api[1] = {"number": 1, "sub_issues_summary": {"total": 2}}
            gh.blocked_by[3] = [
                {"number": 9, "state": "open", "labels": [{"name": "factory:pr-open"}]}
            ]
            gh.prs = [
                {"number": 90, "state": "OPEN", "headRefName": "factory/issue-9", "baseRefName": "main"}
            ]

            d.run()
            # Issue 1 skipped as parent, issue 2 claimed on dev with default model, issue 3 stacked on issue-9 with complex model
            self.assertEqual([x["issue"] for x in drv.launched], [2, 3])
            self.assertEqual(drv.launched[0]["start"], "dev")
            self.assertEqual(drv.launched[0]["model"], d.config.worker_model.model)
            self.assertEqual(drv.launched[1]["start"], "factory/issue-9")
            self.assertEqual(drv.launched[1]["model"], d.config.worker_complex_model.model)

    def test_stuck_worker_sweep_and_unblock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d, gh, drv, _ = self._make(tmp)
            gh.issues_by_label["factory:in-progress"] = [{"number": 40, "labels": [{"name": "factory:in-progress"}]}]
            gh.issue_timeline[40] = [
                {"event": "labeled", "label": {"name": "factory:in-progress"}, "created_at": "2026-12-01T06:00:00Z"}
            ]
            gh.issues_by_label["factory:blocked"] = [{"number": 41, "body": "", "labels": [{"name": "factory:blocked"}]}]
            gh.issue_comments[41] = [
                {"id": 10, "user": {"login": "tawana"}, "body": "🏭 Should we use SQLite?", "created_at": "2026-12-01T10:00:00Z"},
                {"id": 11, "user": {"login": "tawana"}, "body": "Yes, use SQLite.", "created_at": "2026-12-01T10:05:00Z"},
            ]

            d.run()
            self.assertTrue(any(n == 40 and "timed out" in b for n, b in gh.issue_comments_posted))
            self.assertEqual(len(drv.launched), 1)
            self.assertEqual(drv.launched[0]["issue"], 41)

    def test_review_feedback_routes_only_unhandled_comments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d, gh, drv, _ = self._make(tmp)
            gh.issues_by_label["factory:pr-open"] = [{"number": 50, "labels": [{"name": "factory:pr-open"}]}]
            gh.prs = [
                {
                    "number": 500,
                    "state": "OPEN",
                    "headRefName": "factory/issue-50",
                    "baseRefName": "main",
                    "commits": [{"oid": "sha50", "committedDate": "2026-12-01T10:00:00Z"}],
                }
            ]
            gh.pr_review_comments[500] = [
                # Thread 1: already handled
                {"id": 1, "user": {"login": "tawana"}, "body": "Rename foo", "html_url": "https://gh/c1"},
                {"id": 2, "in_reply_to_id": 1, "user": {"login": "tawana"}, "body": "🏭 Fixed in abc123"},
                # Thread 2: unhandled
                {"id": 3, "user": {"login": "tawana"}, "body": "Delete unused helper", "html_url": "https://gh/c3"},
            ]
            d.run()
            self.assertEqual(len(drv.launched), 1)
            self.assertIn("https://gh/c3", drv.launched[0]["prompt"])
            self.assertNotIn("https://gh/c1", drv.launched[0]["prompt"])

    def test_pickup_respects_allowed_authors_for_team_repos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = RepoConfig(
                name="org/team-repo",
                file_path=Path(tmp) / "team.md",
                allowed_authors=["teammate"],
            )
            d, gh, drv, _ = self._make(tmp, repo=repo)
            gh.issues_by_label["factory"] = [
                {"number": 7, "body": "From teammate", "author": {"login": "teammate"}, "labels": [{"name": "factory"}]},
                {"number": 8, "body": "From stranger", "author": {"login": "stranger"}, "labels": [{"name": "factory"}]},
                {"number": 9, "body": "From owner", "author": {"login": "tawana"}, "labels": [{"name": "factory"}]},
            ]
            d.run()
            self.assertEqual([x["issue"] for x in drv.launched], [7, 9])


if __name__ == "__main__":
    unittest.main()
