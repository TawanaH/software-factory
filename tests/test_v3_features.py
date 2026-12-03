"""Tests for software-factory v3 features: self-healing, auto-merge, slash commands,
fair-share scheduling, post-merge hooks, notifications, live Mission Control UI,
onboard, intake, and upgraded telemetry/scheduler.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from factory.config import (  # noqa: E402
    FactoryConfig,
    ModelConfig,
    NotificationConfig,
    PathReviewerRule,
    PostMergeHook,
    RepoConfig,
    parse_post_merge_hook,
)
from factory.dashboard import (  # noqa: E402
    collect_live_state,
    format_terminal_status,
    make_dashboard_server,
    render_dashboard_html,
)
from factory.dispatcher import Dispatcher  # noqa: E402
from factory.drivers import WorkerStatus  # noqa: E402
from factory.drivers.t3 import T3Driver  # noqa: E402
from factory.github import parse_slash_command  # noqa: E402
from factory.intake import draft_issue  # noqa: E402
from factory.notify import Notifier  # noqa: E402
from factory.onboard import detect_preflight_commands, detect_protected_paths, onboard_repo  # noqa: E402
from factory.scheduler import render_launchd_plists, render_systemd_units  # noqa: E402
from factory.telemetry import TelemetryStore  # noqa: E402


class MultiRepoMockDriver:
    name = "mock"

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.existing: dict[str, str] = {}
        self.statuses: dict[str, WorkerStatus] = {}
        self.launched: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self.archived: list[tuple[str, int]] = []

    def is_available(self) -> tuple[bool, str]:
        return True, "ok"

    def find_worker(self, repo: RepoConfig, title: str) -> str | None:
        return self.existing.get(title)

    def list_workers(self, repo: RepoConfig) -> list[WorkerStatus]:
        return [w for w in self.statuses.values() if repo.name in w.title]

    def get_worker_status(self, repo: RepoConfig, title: str) -> WorkerStatus | None:
        return self.statuses.get(title)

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
        self.launched.append(
            {"repo": repo.name, "issue": issue_num, "start": start_branch, "model": model.model, "prompt": prompt}
        )
        tid = f"t-{repo.short_name}-{issue_num}-{len(self.launched)}"
        self.existing[title] = tid
        self.statuses[title] = WorkerStatus(ref=tid, title=title, state="running", model=model.model)
        return tid

    def send_to_worker(self, repo: RepoConfig, worker_ref: str, prompt: str, model: ModelConfig) -> str:
        self.sent.append({"repo": repo.name, "ref": worker_ref, "prompt": prompt, "model": model.model})
        return worker_ref

    def run_one_shot(self, cwd: Path, prompt: str, model: ModelConfig, title: str, **_: Any) -> str:
        return json.dumps({"title": "Add health check endpoint", "body": "## Done when\n- [ ] GET /health returns 200"})

    def archive_issue_threads(self, repo: RepoConfig, issue_num: int) -> list[str]:
        self.archived.append((repo.name, issue_num))
        title = f"factory {repo.name}#{issue_num}"
        self.existing.pop(title, None)
        self.statuses.pop(title, None)
        return [f"t-{issue_num}"]


class MultiRepoMockGH:
    def __init__(self, owner: str = "tawana") -> None:
        self.owner = owner
        self.issues_by_repo_label: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.issue_comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.prs_by_repo: dict[str, list[dict[str, Any]]] = {}
        self.pr_issue_comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.pr_reviews: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.pr_review_comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.created_issues: list[tuple[str, str, str, list[str]]] = []
        self.merged: list[tuple[str, int, str, str]] = []
        self.pr_comments_posted: list[tuple[str, int, str]] = []
        self.issue_comments_posted: list[tuple[str, int, str]] = []
        self.label_edits: list[tuple[str, int, list[str], list[str]]] = []
        self.closed_issues: list[tuple[str, int]] = []
        self.labels_ensured: list[tuple[str, str]] = []
        self.reactions: list[tuple[str, str, int, str, str]] = []  # repo, kind, id, content, user

    def get_owner(self) -> str:
        return self.owner

    def _comment_store(self, kind: str) -> list[dict[str, Any]]:
        stores = (
            [self.pr_review_comments]
            if kind == "review_comment"
            else [self.issue_comments, self.pr_issue_comments]
        )
        return [c for store in stores for comments in store.values() for c in comments]

    def add_reaction(self, repo: str, kind: str, target_id: int, content: str) -> None:
        # Like GitHub: one reaction per user and content, reflected in the comment's summary counts.
        if (repo, kind, target_id, content, self.owner) in self.reactions:
            return
        self.reactions.append((repo, kind, target_id, content, self.owner))
        if kind != "issue":
            for c in self._comment_store(kind):
                if int(c.get("id", 0)) == target_id:
                    summary = c.setdefault("reactions", {})
                    summary[content] = int(summary.get(content, 0)) + 1

    def reactions_on(self, kind: str, target_id: int) -> list[str]:
        return [r[3] for r in self.reactions if r[1] == kind and r[2] == target_id]

    def get_repo_info(self, repo: str) -> dict[str, Any]:
        return {"default_branch": "main"}

    def watch_snapshot(self, repo: str, labels: list[str]) -> dict[str, Any]:
        issues = []
        seen: set[int] = set()
        for lbl in labels:
            for iss in self.issues_by_repo_label.get((repo, lbl), []):
                if iss["number"] not in seen:
                    seen.add(iss["number"])
                    issues.append(
                        {
                            "number": iss["number"],
                            "title": iss.get("title", f"Issue #{iss['number']}"),
                            "url": f"https://github.com/{repo}/issues/{iss['number']}",
                            "createdAt": "2026-12-01T10:00:00Z",
                            "updatedAt": "2026-12-01T11:00:00Z",
                            "author": iss.get("author") or {"login": self.owner},
                            "labels": {"nodes": iss.get("labels", [])},
                        }
                    )
        prs = [
            {
                "number": p["number"],
                "title": p.get("title", f"PR #{p['number']}"),
                "url": p.get("url", f"https://github.com/{repo}/pull/{p['number']}"),
                "headRefName": p["headRefName"],
                "baseRefName": p.get("baseRefName", "main"),
                "updatedAt": "2026-12-01T11:00:00Z",
                "mergeable": p.get("mergeable", "MERGEABLE"),
                "isDraft": False,
                "commits": {"nodes": [{"commit": {"oid": "abc123", "statusCheckRollup": {"state": "SUCCESS"}}}]},
            }
            for p in self.prs_by_repo.get(repo, [])
            if p.get("state", "OPEN").upper() == "OPEN"
        ]
        return {"data": {"repository": {"issues": {"nodes": issues}, "pullRequests": {"nodes": prs}}}}

    def list_issues(self, repo: str, label: str, state: str = "open", author: str | None = None) -> list[dict[str, Any]]:
        return list(self.issues_by_repo_label.get((repo, label), []))

    def get_issue_api(self, repo: str, issue_num: int) -> dict[str, Any]:
        return {"number": issue_num, "sub_issues_summary": {"total": 0}}

    def list_issue_comments(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        return list(self.issue_comments.get((repo, issue_num), []))

    def list_issue_timeline(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        return []

    def list_blocked_by(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        return []

    def branch_exists(self, repo: str, branch: str) -> bool:
        return True

    def delete_remote_branch(self, repo: str, branch: str) -> bool:
        return True

    def edit_issue_labels(self, repo: str, issue_num: int, add: list[str] | None = None, remove: list[str] | None = None) -> None:
        self.label_edits.append((repo, issue_num, list(add or []), list(remove or [])))

    def comment_issue(self, repo: str, issue_num: int, body: str) -> None:
        self.issue_comments_posted.append((repo, issue_num, body))

    def close_issue(self, repo: str, issue_num: int, comment: str) -> None:
        self.closed_issues.append((repo, issue_num))

    def list_prs(self, repo: str, state: str = "all", head: str | None = None, base: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        out = []
        for p in self.prs_by_repo.get(repo, []):
            if state != "all" and p.get("state", "").lower() != state.lower():
                continue
            if head and p.get("headRefName") != head:
                continue
            if base and p.get("baseRefName") != base:
                continue
            out.append(p)
        return out[:limit]

    def get_pr(self, repo: str, pr_num: int) -> dict[str, Any]:
        for p in self.prs_by_repo.get(repo, []):
            if p["number"] == pr_num:
                return p
        return {}

    def list_pr_review_comments(self, repo: str, pr_num: int) -> list[dict[str, Any]]:
        return list(self.pr_review_comments.get((repo, pr_num), []))

    def list_pr_reviews(self, repo: str, pr_num: int) -> list[dict[str, Any]]:
        return list(self.pr_reviews.get((repo, pr_num), []))

    def list_pr_issue_comments(self, repo: str, pr_num: int) -> list[dict[str, Any]]:
        return list(self.pr_issue_comments.get((repo, pr_num), []))

    def comment_pr(self, repo: str, pr_num: int, body: str) -> None:
        self.pr_comments_posted.append((repo, pr_num, body))

    def edit_pr_base(self, repo: str, pr_num: int, base: str) -> None:
        pass

    def merge_pr(self, repo: str, pr_num: int, method: str, head_sha: str) -> None:
        self.merged.append((repo, pr_num, method, head_sha))

    def create_issue(self, repo: str, title: str, body: str, labels: list[str] | None = None) -> str:
        self.created_issues.append((repo, title, body, list(labels or [])))
        return f"https://github.com/{repo}/issues/{len(self.created_issues) + 100}"

    def ensure_label(self, repo: str, name: str, color: str, description: str) -> None:
        self.labels_ensured.append((repo, name))


class TestV3Features(unittest.TestCase):
    def test_slash_command_parser(self) -> None:
        self.assertEqual(parse_slash_command("/rebase"), ("rebase", ""))
        self.assertEqual(parse_slash_command("/opus try a cleaner design"), ("escalate", "try a cleaner design"))
        self.assertEqual(parse_slash_command("/split break by module"), ("split", "break by module"))
        self.assertIsNone(parse_slash_command("🏭 /rebase"))
        self.assertIsNone(parse_slash_command("Looks good to me"))

    def test_desync_recovery_and_conflict_auto_heal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg = FactoryConfig()
            repo = RepoConfig(name="acme/app", file_path=state / "app.md")
            gh = MultiRepoMockGH()
            drv = MultiRepoMockDriver(state)
            now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)

            # Issue 1: stuck in factory:in-progress even though worker settled with green PR
            gh.issues_by_repo_label[("acme/app", "factory:in-progress")] = [
                {"number": 1, "labels": [{"name": "factory:in-progress"}]}
            ]
            drv.statuses["factory acme/app#1"] = WorkerStatus(
                ref="t-1", title="factory acme/app#1", state="settled", model="claude-sonnet-5-5", settled=True
            )
            # Issue 2: PR open with merge conflicts -> auto-heal wakes worker
            gh.issues_by_repo_label[("acme/app", "factory:pr-open")] = [
                {"number": 2, "labels": [{"name": "factory:pr-open"}]}
            ]
            gh.prs_by_repo["acme/app"] = [
                {
                    "number": 10,
                    "state": "OPEN",
                    "headRefName": "factory/issue-1",
                    "baseRefName": "main",
                    "mergeable": "MERGEABLE",
                    "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
                    "commits": [{"oid": "sha1", "committedDate": "2026-12-01T11:00:00Z"}],
                },
                {
                    "number": 20,
                    "state": "OPEN",
                    "headRefName": "factory/issue-2",
                    "baseRefName": "main",
                    "mergeable": "CONFLICTING",
                    "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
                    "commits": [{"oid": "sha2", "committedDate": "2026-12-01T11:00:00Z"}],
                },
            ]

            tel = TelemetryStore(state)
            d = Dispatcher(cfg, [repo], gh, drv, telemetry=tel, now_fn=lambda: now)
            actions = d.run()
            self.assertTrue(any("pr-open acme/app#1 (PR #10)" in a for a in actions))
            events = [e["event"] for e in tel.read_events() if e.get("issue") == 1]
            self.assertEqual(events.count("pr_opened"), 1)
            self.assertNotIn("auto_healed", events)
            # A later round on the same PR (after review feedback) is an update, not a new PR.
            Dispatcher(cfg, [repo], gh, drv, telemetry=tel, now_fn=lambda: now).run()
            events = [e["event"] for e in tel.read_events() if e.get("issue") == 1]
            self.assertEqual((events.count("pr_opened"), events.count("pr_updated")), (1, 1))
            self.assertTrue(any("auto-heal-conflict acme/app#2" in a for a in actions))
            self.assertEqual(len(drv.launched), 1)
            self.assertEqual(drv.launched[0]["issue"], 2)

    def test_auto_merge_and_sticky_lgtm_and_allowed_authors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg = FactoryConfig()
            repo = RepoConfig(
                name="acme/app",
                file_path=state / "app.md",
                allowed_authors=["teammate"],
                protected_paths=[PathReviewerRule("infra/", "@ops")],
            )
            gh = MultiRepoMockGH()
            drv = MultiRepoMockDriver(state)
            now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)

            gh.issues_by_repo_label[("acme/app", "factory:pr-open")] = [
                # Issue 1: safe auto-merge -> merges automatically
                {"number": 1, "labels": [{"name": "factory:pr-open"}, {"name": "factory:auto-merge"}]},
                # Issue 2: auto-merge touching protected path -> pauses cleanly
                {"number": 2, "labels": [{"name": "factory:pr-open"}, {"name": "factory:auto-merge"}]},
                # Issue 3: teammate LGTM before auto-rebase commit -> sticky LGTM merges!
                {"number": 3, "labels": [{"name": "factory:pr-open"}]},
            ]
            gh.prs_by_repo["acme/app"] = [
                {
                    "number": 10,
                    "state": "OPEN",
                    "headRefName": "factory/issue-1",
                    "baseRefName": "main",
                    "mergeable": "MERGEABLE",
                    "body": "### Verification\n- **Risk:** **LOW**\n- Independent review: clean",
                    "files": [{"path": "src/util.py"}],
                    "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
                    "commits": [{"oid": "sha1", "committedDate": "2026-12-01T11:00:00Z"}],
                },
                {
                    "number": 20,
                    "state": "OPEN",
                    "headRefName": "factory/issue-2",
                    "baseRefName": "main",
                    "mergeable": "MERGEABLE",
                    "body": "Independent review: clean",
                    "files": [{"path": "infra/vpc.tf"}],
                    "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
                    "commits": [{"oid": "sha2", "committedDate": "2026-12-01T11:00:00Z"}],
                },
                {
                    "number": 30,
                    "state": "OPEN",
                    "headRefName": "factory/issue-3",
                    "baseRefName": "main",
                    "mergeable": "MERGEABLE",
                    "files": [{"path": "src/api.py"}],
                    "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
                    "commits": [{"oid": "sha3-rebased", "committedDate": "2026-12-01T11:30:00Z"}],
                },
            ]
            gh.pr_issue_comments[("acme/app", 30)] = [
                {"id": 1, "user": {"login": "teammate"}, "body": "LGTM", "created_at": "2026-12-01T11:00:00Z"},
                {"id": 2, "user": {"login": "tawana"}, "body": "🏭 Auto-heal (1/2): detected merge conflicts against `main`; waking worker.", "created_at": "2026-12-01T11:10:00Z"},
            ]

            tel = TelemetryStore(state)
            tel.record("reviewer_verdict", repo="acme/app", issue=1, verdict="clean")
            d = Dispatcher(cfg, [repo], gh, drv, telemetry=tel, now_fn=lambda: now)
            d.run()
            self.assertIn(("acme/app", 10, "squash", "sha1"), gh.merged)
            self.assertIn(("acme/app", 30, "squash", "sha3-rebased"), gh.merged)
            self.assertNotIn(("acme/app", 20, "squash", "sha2"), gh.merged)
            self.assertTrue(any(p == 20 and "Not auto-merging" in b for _, p, b in gh.pr_comments_posted))

    def test_auto_merge_needs_a_recorded_review_not_pr_text(self) -> None:
        cases = [
            ("no verdict recorded", [], False),
            ("latest verdict is revise", ["clean", "revise"], False),
            ("reviewer skipped a small diff", ["skipped"], True),
            ("revised then clean", ["revise", "clean"], True),
        ]
        for name, verdicts, should_merge in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                repo = RepoConfig(name="acme/app", file_path=state / "app.md")
                gh = MultiRepoMockGH()
                gh.issues_by_repo_label[("acme/app", "factory:pr-open")] = [
                    {"number": 1, "labels": [{"name": "factory:pr-open"}, {"name": "factory:auto-merge"}]},
                ]
                gh.prs_by_repo["acme/app"] = [
                    {
                        "number": 10,
                        "state": "OPEN",
                        "headRefName": "factory/issue-1",
                        "baseRefName": "main",
                        "mergeable": "MERGEABLE",
                        "body": "Independent review: skipped",
                        "files": [{"path": "src/util.py"}],
                        "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
                        "commits": [{"oid": "sha1", "committedDate": "2026-12-01T11:00:00Z"}],
                    }
                ]
                tel = TelemetryStore(state)
                for verdict in verdicts:
                    tel.record("reviewer_verdict", repo="acme/app", issue=1, verdict=verdict)
                Dispatcher(FactoryConfig(), [repo], gh, MultiRepoMockDriver(state), telemetry=tel).run()
                merged = ("acme/app", 10, "squash", "sha1") in gh.merged
                self.assertEqual(merged, should_merge)

    def _feedback_fixture(self, state: Path) -> tuple[RepoConfig, MultiRepoMockGH, MultiRepoMockDriver]:
        repo = RepoConfig(name="acme/app", file_path=state / "app.md")
        gh = MultiRepoMockGH()
        drv = MultiRepoMockDriver(state)
        gh.issues_by_repo_label[("acme/app", "factory:pr-open")] = [
            {"number": 1, "labels": [{"name": "factory:pr-open"}]},
        ]
        gh.prs_by_repo["acme/app"] = [
            {
                "number": 10,
                "state": "OPEN",
                "headRefName": "factory/issue-1",
                "baseRefName": "main",
                "mergeable": "MERGEABLE",
                "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
                "commits": [{"oid": "sha1", "committedDate": "2026-12-01T11:00:00Z"}],
            }
        ]
        gh.pr_issue_comments[("acme/app", 10)] = [
            {"id": 5, "user": {"login": "tawana"}, "body": "Rename x to y", "created_at": "2026-12-01T11:30:00Z",
             "html_url": "https://github.com/acme/app/pull/10#issuecomment-5"},
        ]
        gh.pr_review_comments[("acme/app", 10)] = [
            {"id": 7, "user": {"login": "tawana"}, "body": "Inline nit", "created_at": "2026-12-01T11:31:00Z",
             "html_url": "https://github.com/acme/app/pull/10#discussion_r7"},
        ]
        return repo, gh, drv

    def test_feedback_comments_get_eyes_and_are_routed_only_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            repo, gh, drv = self._feedback_fixture(state)
            tel = TelemetryStore(state)
            actions = Dispatcher(FactoryConfig(), [repo], gh, drv, telemetry=tel).run()
            self.assertTrue(any(a.startswith("feedback acme/app#1") for a in actions))
            self.assertEqual(gh.reactions_on("comment", 5), ["eyes"])
            self.assertEqual(gh.reactions_on("review_comment", 7), ["eyes"])
            # The worker finished without a reply that links the comments (Raven #118's double wake).
            actions = Dispatcher(FactoryConfig(), [repo], gh, drv, telemetry=tel).run()
            self.assertFalse(any(a.startswith("feedback") for a in actions))

    def test_a_hand_added_eyes_reaction_does_not_hide_a_comment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            repo, gh, drv = self._feedback_fixture(state)
            gh.pr_issue_comments[("acme/app", 10)][0]["reactions"] = {"eyes": 1}
            gh.reactions.append(("acme/app", "comment", 5, "eyes", "tawana"))
            actions = Dispatcher(FactoryConfig(), [repo], gh, drv, telemetry=TelemetryStore(state)).run()
            self.assertTrue(any(a.startswith("feedback acme/app#1 (PR #10, 2 comments)") for a in actions))

    def test_unblock_reminds_the_worker_of_unanswered_feedback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            repo, gh, drv = self._feedback_fixture(state)
            tel = TelemetryStore(state)
            Dispatcher(FactoryConfig(), [repo], gh, drv, telemetry=tel).run()
            # The worker blocked mid-round with a question; the author answers on the issue.
            gh.issues_by_repo_label[("acme/app", "factory:pr-open")] = []
            gh.issues_by_repo_label[("acme/app", "factory:blocked")] = [
                {"number": 1, "body": "", "labels": [{"name": "factory:blocked"}]},
            ]
            gh.issue_comments[("acme/app", 1)] = [
                {"id": 20, "user": {"login": "tawana"}, "body": "🏭 Question?", "created_at": "2026-12-01T12:00:00Z"},
                {"id": 21, "user": {"login": "tawana"}, "body": "Answer", "created_at": "2026-12-01T12:05:00Z"},
            ]
            Dispatcher(FactoryConfig(), [repo], gh, drv, telemetry=tel).run()
            prompts = [w["prompt"] for w in drv.launched + drv.sent if "replied to your question" in w["prompt"]]
            self.assertEqual(len(prompts), 1)
            self.assertIn("https://github.com/acme/app/pull/10#discussion_r7", prompts[0])

    def test_unblock_answer_gets_eyes_and_wakes_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            repo = RepoConfig(name="acme/app", file_path=state / "app.md")
            gh = MultiRepoMockGH()
            drv = MultiRepoMockDriver(state)
            gh.issues_by_repo_label[("acme/app", "factory:blocked")] = [
                {"number": 2, "body": "", "labels": [{"name": "factory:blocked"}]},
            ]
            gh.issue_comments[("acme/app", 2)] = [
                {"id": 1, "user": {"login": "tawana"}, "body": "🏭 Question: A or B?", "created_at": "2026-12-01T12:00:00Z"},
                {"id": 2, "user": {"login": "tawana"}, "body": "B", "created_at": "2026-12-01T12:05:00Z"},
            ]
            tel = TelemetryStore(state)
            actions = Dispatcher(FactoryConfig(), [repo], gh, drv, telemetry=tel).run()
            self.assertTrue(any(a.startswith("unblocked acme/app#2") for a in actions))
            self.assertEqual(gh.reactions_on("comment", 2), ["eyes"])
            actions = Dispatcher(FactoryConfig(), [repo], gh, drv, telemetry=tel).run()
            self.assertFalse(any(a.startswith("unblocked") for a in actions))

    def test_answer_on_the_pr_unblocks_a_blocked_issue(self) -> None:
        for where in ("conversation", "inline"):
            with self.subTest(where), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                repo, gh, drv = self._feedback_fixture(state)
                gh.issues_by_repo_label[("acme/app", "factory:pr-open")] = []
                gh.issues_by_repo_label[("acme/app", "factory:blocked")] = [
                    {"number": 1, "body": "", "labels": [{"name": "factory:blocked"}]},
                ]
                if where == "conversation":
                    gh.pr_issue_comments[("acme/app", 10)] = [
                        {"id": 30, "user": {"login": "tawana"}, "body": "🏭 Editable schema or fixed? I'd go editable.", "created_at": "2026-12-01T12:00:00Z"},
                        {"id": 31, "user": {"login": "tawana"}, "body": "Editable", "created_at": "2026-12-01T12:05:00Z", "html_url": "https://github.com/acme/app/pull/10#issuecomment-31"},
                    ]
                    gh.pr_review_comments[("acme/app", 10)] = []
                    kind, answer_id, url = "comment", 31, "#issuecomment-31"
                else:
                    gh.pr_issue_comments[("acme/app", 10)] = []
                    gh.pr_review_comments[("acme/app", 10)] = [
                        {"id": 40, "user": {"login": "tawana"}, "body": "Why this default?", "created_at": "2026-12-01T11:50:00Z"},
                        {"id": 41, "in_reply_to_id": 40, "user": {"login": "tawana"}, "body": "🏭 Should it be 5 or 10?", "created_at": "2026-12-01T12:00:00Z"},
                        {"id": 42, "in_reply_to_id": 40, "user": {"login": "tawana"}, "body": "10", "created_at": "2026-12-01T12:05:00Z", "html_url": "https://github.com/acme/app/pull/10#discussion_r42"},
                    ]
                    kind, answer_id, url = "review_comment", 42, "#discussion_r42"
                tel = TelemetryStore(state)
                actions = Dispatcher(FactoryConfig(), [repo], gh, drv, telemetry=tel).run()
                self.assertTrue(any(a.startswith("unblocked acme/app#1") for a in actions))
                self.assertEqual(gh.reactions_on(kind, answer_id), ["eyes"])
                prompts = [w["prompt"] for w in drv.launched + drv.sent if "replied to your question" in w["prompt"]]
                self.assertIn(url, prompts[0])
                actions = Dispatcher(FactoryConfig(), [repo], gh, drv, telemetry=tel).run()
                self.assertFalse(any(a.startswith("unblocked") for a in actions))

    def test_only_replies_after_the_question_unblock(self) -> None:
        cases = [
            ("comment before the question", {"pr_comment": ("Rename x", "2026-12-01T11:00:00Z")}, False),
            ("lgtm after the question", {"issue_comment": ("LGTM", "2026-12-01T12:05:00Z")}, True),
            ("review summary after the question", {"review": ("Go with B", "2026-12-01T12:05:00Z")}, True),
        ]
        for name, extra, should_unblock in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                repo, gh, drv = self._feedback_fixture(state)
                gh.issues_by_repo_label[("acme/app", "factory:pr-open")] = []
                gh.issues_by_repo_label[("acme/app", "factory:blocked")] = [
                    {"number": 1, "body": "", "labels": [{"name": "factory:blocked"}]},
                ]
                gh.pr_review_comments[("acme/app", 10)] = []
                gh.pr_issue_comments[("acme/app", 10)] = []
                gh.issue_comments[("acme/app", 1)] = [
                    {"id": 50, "user": {"login": "tawana"}, "body": "🏭 A or B? I'd pick B.", "created_at": "2026-12-01T12:00:00Z"},
                ]
                if "pr_comment" in extra:
                    body, ts = extra["pr_comment"]
                    gh.pr_issue_comments[("acme/app", 10)] = [{"id": 51, "user": {"login": "tawana"}, "body": body, "created_at": ts}]
                if "issue_comment" in extra:
                    body, ts = extra["issue_comment"]
                    gh.issue_comments[("acme/app", 1)].append({"id": 52, "user": {"login": "tawana"}, "body": body, "created_at": ts})
                if "review" in extra:
                    body, ts = extra["review"]
                    gh.pr_reviews[("acme/app", 10)] = [{"id": 53, "user": {"login": "tawana"}, "body": body, "submitted_at": ts}]
                actions = Dispatcher(FactoryConfig(), [repo], gh, drv, telemetry=TelemetryStore(state)).run()
                self.assertEqual(any(a.startswith("unblocked acme/app#1") for a in actions), should_unblock)

    def test_new_question_notifies_once_and_answered_or_paused_ones_do_not(self) -> None:
        class RecordingNotifier(Notifier):
            def __init__(self) -> None:
                super().__init__(NotificationConfig(desktop=True))
                self.sent: list[tuple[str, str]] = []

            def send(self, event: str, title: str, message: str, **_: Any) -> bool:
                self.sent.append((event, message))
                return True

        cases = [
            ("unanswered question", "🏭 A or B? I'd pick B.", [], 1),
            ("already answered", "🏭 A or B? I'd pick B.", [{"id": 61, "user": {"login": "tawana"}, "body": "B", "created_at": "2026-12-01T12:05:00Z"}], 0),
            ("paused by the human", "🏭 Command `/pause` applied [cmd:issue:9]. Reply here to resume.", [], 0),
            ("bare marker", "🏭", [], 1),
        ]
        for name, question, replies, expected in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                repo = RepoConfig(name="acme/app", file_path=state / "app.md")
                gh = MultiRepoMockGH()
                gh.issues_by_repo_label[("acme/app", "factory:blocked")] = [
                    {"number": 4, "body": "", "labels": [{"name": "factory:blocked"}]},
                ]
                gh.issue_comments[("acme/app", 4)] = [
                    {"id": 60, "user": {"login": "tawana"}, "body": question, "created_at": "2026-12-01T12:00:00Z"},
                    *replies,
                ]
                notifier = RecordingNotifier()
                tel = TelemetryStore(state)
                # Two passes for the unanswered case prove "once"; an answered issue leaves the blocked label on GitHub.
                now = datetime(2026, 12, 1, 12, 30, 0, tzinfo=timezone.utc)
                for _ in range(2 if expected else 1):
                    Dispatcher(FactoryConfig(), [repo], gh, MultiRepoMockDriver(state), telemetry=tel, notifier=notifier, now_fn=lambda: now).run()
                blocked = [m for e, m in notifier.sent if e == "blocked"]
                self.assertEqual(len(blocked), expected)
                if name == "unanswered question":
                    self.assertEqual(blocked[0], "A or B? I'd pick B.")

    def test_question_notification_retries_after_a_failed_send_and_skips_stale_ones(self) -> None:
        class FlakyNotifier(Notifier):
            def __init__(self) -> None:
                super().__init__(NotificationConfig(desktop=True))
                self.results = [False, True]
                self.calls = 0

            def send(self, event: str, title: str, message: str, **_: Any) -> bool:
                self.calls += 1
                return self.results.pop(0)

        for name, created, expected_calls in [("fresh", "2026-12-01T12:00:00Z", 2), ("stale", "2026-11-20T12:00:00Z", 0)]:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                repo = RepoConfig(name="acme/app", file_path=state / "app.md")
                gh = MultiRepoMockGH()
                gh.issues_by_repo_label[("acme/app", "factory:blocked")] = [
                    {"number": 4, "body": "", "labels": [{"name": "factory:blocked"}]},
                ]
                gh.issue_comments[("acme/app", 4)] = [
                    {"id": 60, "user": {"login": "tawana"}, "body": "🏭 A or B?", "created_at": created},
                ]
                notifier = FlakyNotifier()
                tel = TelemetryStore(state)
                now = datetime(2026, 12, 1, 12, 30, 0, tzinfo=timezone.utc)
                for _ in range(3):
                    Dispatcher(FactoryConfig(), [repo], gh, MultiRepoMockDriver(state), telemetry=tel, notifier=notifier, now_fn=lambda: now).run()
                self.assertEqual(notifier.calls, expected_calls)

    def test_notifier_shows_a_desktop_popup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp)
            log = bin_dir / "calls"
            fake = bin_dir / "notify-send"
            fake.write_text(f"#!/bin/sh\nprintf '%s|' \"$@\" >> {log}\n")
            fake.chmod(0o755)
            old_path = os.environ["PATH"]
            os.environ["PATH"] = f"{bin_dir}:{old_path}"
            try:
                n = Notifier(NotificationConfig(desktop=True, events=["blocked"]))
                self.assertTrue(n.send("blocked", "Needs you: app#4", "A or B?", url="https://x/4"))
                self.assertFalse(n.send("pr_ready", "ignored", "not in events"))
            finally:
                os.environ["PATH"] = old_path
            self.assertEqual(log.read_text(), "--app-name=Software factory|--urgency=normal|--|Needs you: app#4|A or B?\nhttps://x/4|")

    def test_lgtm_reactions_show_merged_or_refused(self) -> None:
        for name, rollup, expected in [
            ("merged", [{"conclusion": "SUCCESS", "status": "COMPLETED"}], "rocket"),
            ("ci failed", [{"conclusion": "FAILURE", "status": "COMPLETED"}], "confused"),
            ("ci running", [{"status": "IN_PROGRESS"}], "eyes"),
        ]:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                repo, gh, drv = self._feedback_fixture(state)
                gh.prs_by_repo["acme/app"][0]["statusCheckRollup"] = rollup
                gh.pr_issue_comments[("acme/app", 10)] = [
                    {"id": 9, "user": {"login": "tawana"}, "body": "LGTM", "created_at": "2026-12-01T11:30:00Z"},
                ]
                gh.pr_review_comments[("acme/app", 10)] = []
                now = datetime(2026, 12, 1, 11, 40, 0, tzinfo=timezone.utc)
                Dispatcher(FactoryConfig(), [repo], gh, drv, telemetry=TelemetryStore(state), now_fn=lambda: now).run()
                self.assertEqual(gh.reactions_on("comment", 9), [expected])

    def test_claimed_issue_gets_eyes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            repo = RepoConfig(name="acme/app", file_path=state / "app.md")
            gh = MultiRepoMockGH()
            gh.issues_by_repo_label[("acme/app", "factory")] = [
                {"number": 3, "body": "", "labels": [{"name": "factory"}]},
            ]
            Dispatcher(FactoryConfig(), [repo], gh, MultiRepoMockDriver(state), telemetry=TelemetryStore(state)).run()
            self.assertEqual(gh.reactions_on("issue", 3), ["eyes"])

    def test_fair_share_round_robin_and_urgent_lane(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg = FactoryConfig(max_workers=3)
            r1 = RepoConfig(name="acme/alpha", file_path=state / "alpha.md")
            r2 = RepoConfig(name="acme/beta", file_path=state / "beta.md")
            gh = MultiRepoMockGH()
            drv = MultiRepoMockDriver(state)

            gh.issues_by_repo_label[("acme/alpha", "factory")] = [
                {"number": 1, "body": "", "labels": [{"name": "factory"}]},
                {"number": 2, "body": "", "labels": [{"name": "factory"}]},
                {"number": 3, "body": "", "labels": [{"name": "factory"}]},
            ]
            gh.issues_by_repo_label[("acme/beta", "factory")] = [
                {"number": 10, "body": "", "labels": [{"name": "factory"}]},
                {"number": 11, "body": "", "labels": [{"name": "factory"}, {"name": "factory:urgent"}]},
            ]

            d = Dispatcher(cfg, [r1, r2], gh, drv, telemetry=TelemetryStore(state))
            d.run()
            # Expected order: beta#11 (urgent first), then alpha#1, then beta#10 (fair-share!)
            self.assertEqual([(x["repo"], x["issue"]) for x in drv.launched], [
                ("acme/beta", 11),
                ("acme/alpha", 1),
                ("acme/beta", 10),
            ])

    def test_slash_commands_and_post_merge_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg = FactoryConfig()
            hook = parse_post_merge_hook("issue: acme/downstream | Sync {short_repo}@{short_sha} | From {pr_url} | factory")
            assert hook is not None
            repo = RepoConfig(name="acme/upstream", file_path=state / "up.md", post_merge_hooks=[hook])
            gh = MultiRepoMockGH()
            drv = MultiRepoMockDriver(state)

            # Issue 5: /cancel via comment
            gh.issues_by_repo_label[("acme/upstream", "factory:blocked")] = [
                {"number": 5, "labels": [{"name": "factory:blocked"}]}
            ]
            gh.issue_comments[("acme/upstream", 5)] = [
                {"id": 99, "user": {"login": "tawana"}, "body": "/cancel"}
            ]
            # Issue 6: merged while still labeled factory:in-progress -> cleanup + post_merge_hook fires!
            gh.issues_by_repo_label[("acme/upstream", "factory:in-progress")] = [
                {"number": 6, "state": "OPEN", "labels": [{"name": "factory:in-progress"}]}
            ]
            gh.prs_by_repo["acme/upstream"] = [
                {
                    "number": 60,
                    "state": "MERGED",
                    "mergedAt": "2026-12-01T11:30:00Z",
                    "mergeCommit": {"oid": "deadbeef1234567890"},
                    "headRefName": "factory/issue-6",
                    "baseRefName": "main",
                    "url": "https://github.com/acme/upstream/pull/60",
                }
            ]

            d = Dispatcher(cfg, [repo], gh, drv, telemetry=TelemetryStore(state))
            d.run()
            self.assertIn(("acme/upstream", 5), drv.archived)
            self.assertIn(("acme/upstream", 6), gh.closed_issues)
            self.assertEqual(len(gh.created_issues), 1)
            self.assertEqual(gh.created_issues[0][0], "acme/downstream")
            self.assertIn("upstream@deadbeef12", gh.created_issues[0][1])

    def test_telemetry_cycle_time_and_autonomy_rate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TelemetryStore(Path(tmp))
            t0 = datetime.now(timezone.utc) - timedelta(minutes=20)
            t1 = t0 + timedelta(minutes=10)
            with store.events_path.open("w", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": t0.isoformat().replace("+00:00", "Z"), "event": "issue_claimed", "repo": "a/b", "issue": 1}) + "\n")
                fh.write(json.dumps({"ts": t1.isoformat().replace("+00:00", "Z"), "event": "pr_merged", "repo": "a/b", "issue": 1, "auto_merged": True}) + "\n")
                fh.write(json.dumps({"ts": t1.isoformat().replace("+00:00", "Z"), "event": "auto_healed", "repo": "a/b", "issue": 1}) + "\n")
            s = store.summarize(days=1)
            self.assertEqual(s["total_merges"], 1)
            self.assertEqual(s["auto_merged_count"], 1)
            self.assertEqual(s["auto_healed_count"], 1)
            self.assertEqual(s["autonomy_rate"], 1.0)
            self.assertEqual(s["median_cycle_minutes"], 10.0)

    def test_dashboard_state_html_and_live_http_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            cfg = FactoryConfig()
            repo = RepoConfig(name="acme/app", file_path=state_dir / "app.md")
            gh = MultiRepoMockGH()
            drv = MultiRepoMockDriver(state_dir)
            gh.issues_by_repo_label[("acme/app", "factory")] = [
                {"number": 7, "title": "Add rate limiter", "labels": [{"name": "factory"}, {"name": "factory:urgent"}]}
            ]
            st = collect_live_state(cfg, [repo], gh, drv, TelemetryStore(state_dir), days=7, live=True)
            self.assertEqual(st["totals"]["queued"], 1)
            term = format_terminal_status(st)
            self.assertIn("acme/app", term)
            self.assertIn("URGENT", term)

            html = render_dashboard_html(st, live_mode=False)
            self.assertIn("Software Factory", html)
            self.assertIn("Add rate limiter", html)

            server = make_dashboard_server("127.0.0.1", 0, poll_seconds=15)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(json.loads(resp.read().decode()), {"ok": True})
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("Mission Control", resp.read().decode())
            finally:
                server.shutdown()
                server.server_close()

    def test_scheduler_includes_dashboard_service(self) -> None:
        cfg = FactoryConfig()
        cfg.dashboard.enabled = True
        cfg.dashboard.bind = "tailscale"
        cfg.dashboard.port = 8765
        units = render_systemd_units(Path("/opt/factory/bin/factory"), cfg)
        self.assertIn("software-factory-dashboard.service", units)
        self.assertIn("--bind tailscale", units["software-factory-dashboard.service"])

        plists = render_launchd_plists(Path("/opt/factory/bin/factory"), cfg, Path("/tmp/logs"))
        self.assertIn("dev.software-factory.dashboard.plist", plists)

    def test_onboard_detects_toolchains_and_writes_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clone = root / "repo"
            clone.mkdir()
            (clone / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
            (clone / "uv.lock").write_text("", encoding="utf-8")
            (clone / "migrations").mkdir()

            self.assertEqual(detect_preflight_commands(clone), ["uv run pytest -q"])
            self.assertEqual(detect_protected_paths(clone), ["migrations/: a human reviewer"])

            gh = MultiRepoMockGH()
            res = onboard_repo("acme/demo", FactoryConfig(), gh, local_clone=clone, home=root / "cfg")
            self.assertTrue(res.config_path.exists())
            self.assertEqual(len(res.labels_created), 7)

    def test_intake_draft_and_notifier_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = RepoConfig(name="acme/demo", file_path=Path(tmp) / "demo.md")
            draft = draft_issue("Add health endpoint", repo, FactoryConfig(), MultiRepoMockDriver(Path(tmp)), extra_labels=["factory:urgent"])
            self.assertEqual(draft.title, "Add health endpoint" if False else "Add health check endpoint")
            self.assertIn("factory", draft.labels)
            self.assertIn("factory:urgent", draft.labels)

            n = Notifier(NotificationConfig(webhook_url="", events=["blocked"]))
            self.assertFalse(n.send("blocked", "t", "m"))

    def test_t3_driver_parses_live_worker_statuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            drv = T3Driver(FactoryConfig(), state_dir=Path(tmp))
            repo = RepoConfig(name="acme/demo", file_path=Path(tmp) / "demo.md", t3_project="proj-1")
            payload = json.dumps([
                {
                    "threadId": "tid-1",
                    "title": "factory acme/demo#42",
                    "status": "running",
                    "model": "claude-sonnet-5-5",
                    "providerInstanceId": "claudeAgent",
                    "settled": False,
                    "link": "https://app.t3.codes/threads/1",
                    "updatedAt": "2026-12-01T12:00:00Z",
                },
                {
                    "threadId": "tid-2",
                    "title": "Unrelated chat",
                    "status": "completed",
                },
            ])
            with patch.object(drv, "_run") as mrun:
                mrun.return_value.returncode = 0
                mrun.return_value.stdout = payload
                workers = drv.list_workers(repo)
                self.assertEqual(len(workers), 1)
                self.assertEqual(workers[0].state, "running")
                self.assertEqual(workers[0].link, "https://app.t3.codes/threads/1")


if __name__ == "__main__":
    unittest.main()
