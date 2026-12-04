"""Stateful end-to-end lifecycle tests coupling Watcher, Dispatcher, Dashboard, and Notifier.

Unlike snapshot mocks that only record calls, StatefulFakeGitHub and StatefulFakeDriver
mutate real in-memory issues, labels, PRs, comments, reviews, CI checks, and workers
across multiple ticks so multi-step interactions and regressions are caught directly.
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from factory import cli  # noqa: E402
from factory.config import FactoryConfig, ModelConfig, NotificationConfig, RepoConfig, WatchConfig  # noqa: E402
from factory.dashboard import collect_live_state  # noqa: E402
from factory.dispatcher import Dispatcher, branch_for_issue, worker_title  # noqa: E402
from factory.doctor import run_doctor  # noqa: E402
from factory.drivers import DriverError, WorkerStatus  # noqa: E402
from factory.github import GitHubClient  # noqa: E402
from factory.notify import Notifier, _applescript_str  # noqa: E402
from factory.reviewer import ReviewResult  # noqa: E402
from factory.telemetry import TelemetryStore  # noqa: E402
from factory.watcher import Watcher, read_watch_cache  # noqa: E402


class Clock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)

    def advance(self, seconds: int = 10) -> datetime:
        self.now += timedelta(seconds=seconds)
        return self.now

    def dt(self) -> datetime:
        return self.now

    def ts(self) -> float:
        return self.now.timestamp()

    def iso(self) -> str:
        return self.now.isoformat().replace("+00:00", "Z")


class RecordingNotifier(Notifier):
    def __init__(self) -> None:
        super().__init__(NotificationConfig(desktop=True))
        self.sent: list[dict[str, Any]] = []

    def send(self, event: str, title: str, message: str, **kwargs: Any) -> bool:
        if not self.wants(event):
            return False
        self.sent.append({"event": event, "title": title, "message": message, **kwargs})
        return True


class StatefulFakeDriver:
    name = "fake"

    def __init__(self, state_dir: Path, clock: Clock) -> None:
        self.state_dir = state_dir
        self.clock = clock
        self.available = True
        self.workers: dict[str, WorkerStatus] = {}
        self.launches: list[dict[str, Any]] = []
        self.messages: list[dict[str, Any]] = []
        self.archived: list[tuple[str, int]] = []
        self.fail_next_wake = False

    def is_available(self) -> tuple[bool, str]:
        return (self.available, "ok" if self.available else "down")

    def list_workers(self, repo: RepoConfig) -> list[WorkerStatus]:
        prefix = f"factory {repo.name}#"
        return [w for t, w in self.workers.items() if t.startswith(prefix)]

    def get_worker_status(self, repo: RepoConfig, title: str) -> WorkerStatus | None:
        return self.workers.get(title)

    def find_worker(self, repo: RepoConfig, title: str) -> str | None:
        w = self.workers.get(title)
        return w.ref if w else None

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
        if self.fail_next_wake:
            self.fail_next_wake = False
            raise RuntimeError("simulated driver launch failure")
        ref = f"thr-{repo.short_name}-{issue_num}-{len(self.launches) + 1}"
        self.launches.append(
            {
                "repo": repo.name,
                "issue": issue_num,
                "start": start_branch,
                "branch": branch_name,
                "model": model.model,
                "prompt": prompt,
                "ref": ref,
            }
        )
        self.workers[title] = WorkerStatus(
            ref=ref,
            title=title,
            state="running",
            model=model.model,
            provider=model.provider,
            settled=False,
            updated_at=self.clock.iso(),
        )
        return ref

    def send_to_worker(self, repo: RepoConfig, worker_ref: str, prompt: str, model: ModelConfig) -> str:
        if self.fail_next_wake:
            self.fail_next_wake = False
            raise RuntimeError("simulated driver send failure")
        self.messages.append({"repo": repo.name, "ref": worker_ref, "prompt": prompt, "model": model.model})
        for title, w in self.workers.items():
            if w.ref == worker_ref:
                self.workers[title] = WorkerStatus(
                    ref=w.ref,
                    title=w.title,
                    state="running",
                    model=model.model,
                    provider=model.provider,
                    settled=False,
                    updated_at=self.clock.iso(),
                )
        return worker_ref

    def archive_issue_threads(self, repo: RepoConfig, issue_num: int) -> list[str]:
        title = worker_title(repo.name, issue_num)
        self.archived.append((repo.name, issue_num))
        removed = self.workers.pop(title, None)
        return [removed.ref] if removed else []

    def set_worker_state(self, repo_name: str, issue_num: int, state: str) -> None:
        title = worker_title(repo_name, issue_num)
        w = self.workers[title]
        self.workers[title] = WorkerStatus(
            ref=w.ref,
            title=w.title,
            state=state,
            model=w.model,
            provider=w.provider,
            settled=(state == "settled"),
            updated_at=self.clock.iso(),
        )


class StatefulFakeGitHub:
    """In-memory mutating GitHub implementation supporting Watcher, Dispatcher, and Dashboard."""

    def __init__(self, clock: Clock, owner: str = "tawana") -> None:
        self.clock = clock
        self.owner = owner
        self.issues: dict[tuple[str, int], dict[str, Any]] = {}
        self.prs: dict[tuple[str, int], dict[str, Any]] = {}
        self.issue_comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.issue_timeline: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.blocked_by: dict[tuple[str, int], list[int]] = {}
        self.pr_issue_comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.pr_review_comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.pr_reviews: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.branches: dict[str, set[str]] = {}
        self.reactions: list[tuple[str, str, int, str]] = []
        self.rate_limit: dict[str, Any] = {"remaining": 4800, "resetAt": "2026-12-03T13:00:00Z"}
        self.call_counts: dict[str, int] = {}
        self._next_id = 100

    def _bump(self, name: str) -> None:
        self.call_counts[name] = self.call_counts.get(name, 0) + 1

    def _alloc_id(self) -> int:
        self._next_id += 1
        return self._next_id

    # --- Helpers to seed/simulate GitHub events ---
    def add_issue(
        self,
        repo: str,
        num: int,
        title: str = "",
        body: str = "",
        labels: list[str] | None = None,
        author: str | None = None,
        sub_issues: int = 0,
    ) -> dict[str, Any]:
        ts = self.clock.iso()
        issue = {
            "number": num,
            "title": title or f"Issue #{num}",
            "body": body,
            "author": {"login": author or self.owner},
            "labels": [{"name": l} for l in (labels or [])],
            "url": f"https://github.com/{repo}/issues/{num}",
            "createdAt": ts,
            "updatedAt": ts,
            "state": "OPEN",
            "sub_issues_summary": {"total": sub_issues},
        }
        self.issues[(repo, num)] = issue
        self.branches.setdefault(repo, {"main"})
        for lbl in labels or []:
            self.issue_timeline.setdefault((repo, num), []).append(
                {"event": "labeled", "label": {"name": lbl}, "created_at": ts}
            )
        return issue

    def open_pr(
        self,
        repo: str,
        pr_num: int,
        issue_num: int,
        base: str = "main",
        sha: str = "sha-1",
        ci_state: str = "PENDING",
        mergeable: str = "MERGEABLE",
        files: list[str] | None = None,
        body: str = "",
    ) -> dict[str, Any]:
        ts = self.clock.iso()
        branch = branch_for_issue(issue_num)
        self.branches.setdefault(repo, {"main"}).add(branch)
        pr = {
            "number": pr_num,
            "title": f"Fix #{issue_num}",
            "body": body,
            "state": "OPEN",
            "headRefName": branch,
            "baseRefName": base,
            "url": f"https://github.com/{repo}/pull/{pr_num}",
            "mergeable": mergeable,
            "isDraft": False,
            "commits": [{"oid": sha, "committedDate": ts}],
            "statusCheckRollup": self._rollup_for(ci_state),
            "files": [{"path": p} for p in (files or ["src/app.py"])],
            "reviewDecision": "",
            "mergedAt": None,
            "mergeCommit": None,
            "updatedAt": ts,
        }
        self.prs[(repo, pr_num)] = pr
        return pr

    @staticmethod
    def _rollup_for(ci_state: str) -> list[dict[str, Any]]:
        st = ci_state.upper()
        if st == "NONE":
            return []
        if st == "PENDING":
            return [{"status": "IN_PROGRESS", "conclusion": None}]
        if st == "FAILURE":
            return [{"status": "COMPLETED", "conclusion": "FAILURE"}]
        return [{"status": "COMPLETED", "conclusion": "SUCCESS"}]

    def set_pr_ci(self, repo: str, pr_num: int, ci_state: str) -> None:
        pr = self.prs[(repo, pr_num)]
        pr["statusCheckRollup"] = self._rollup_for(ci_state)
        pr["updatedAt"] = self.clock.iso()

    def push_pr_commit(self, repo: str, pr_num: int, sha: str, ci_state: str = "PENDING") -> None:
        pr = self.prs[(repo, pr_num)]
        ts = self.clock.iso()
        pr["commits"].append({"oid": sha, "committedDate": ts})
        pr["statusCheckRollup"] = self._rollup_for(ci_state)
        pr["updatedAt"] = ts

    def add_human_issue_comment(self, repo: str, issue_num: int, body: str, author: str | None = None) -> int:
        cid = self._alloc_id()
        ts = self.clock.iso()
        self.issue_comments.setdefault((repo, issue_num), []).append(
            {
                "id": cid,
                "user": {"login": author or self.owner},
                "body": body,
                "created_at": ts,
                "html_url": f"https://github.com/{repo}/issues/{issue_num}#issuecomment-{cid}",
            }
        )
        self.issues[(repo, issue_num)]["updatedAt"] = ts
        return cid

    def add_human_pr_comment(self, repo: str, pr_num: int, body: str, author: str | None = None) -> int:
        cid = self._alloc_id()
        ts = self.clock.iso()
        self.pr_issue_comments.setdefault((repo, pr_num), []).append(
            {
                "id": cid,
                "user": {"login": author or self.owner},
                "body": body,
                "created_at": ts,
                "html_url": f"https://github.com/{repo}/pull/{pr_num}#issuecomment-{cid}",
            }
        )
        self.prs[(repo, pr_num)]["updatedAt"] = ts
        return cid

    def add_pr_review(self, repo: str, pr_num: int, body: str, author: str | None = None) -> int:
        rid = self._alloc_id()
        ts = self.clock.iso()
        self.pr_reviews.setdefault((repo, pr_num), []).append(
            {
                "id": rid,
                "user": {"login": author or self.owner},
                "body": body,
                "submitted_at": ts,
                "html_url": f"https://github.com/{repo}/pull/{pr_num}#pullrequestreview-{rid}",
            }
        )
        self.prs[(repo, pr_num)]["updatedAt"] = ts
        return rid

    def issue_labels(self, repo: str, issue_num: int) -> set[str]:
        return {l["name"] for l in self.issues[(repo, issue_num)]["labels"]}

    # --- GitHubClient interface ---
    def get_owner(self) -> str:
        self._bump("get_owner")
        return self.owner

    def _rollup_summary_state(self, pr: dict[str, Any]) -> str | None:
        rollup = pr.get("statusCheckRollup") or []
        if not rollup:
            return None
        for c in rollup:
            if c.get("conclusion") == "FAILURE":
                return "FAILURE"
            if c.get("status") == "IN_PROGRESS":
                return "PENDING"
        return "SUCCESS"

    def _build_repo_snapshot(self, repo: str, labels: list[str]) -> dict[str, Any]:
        label_set = set(labels)
        issue_nodes = []
        for (r, num), iss in sorted(self.issues.items()):
            if r != repo or iss["state"] != "OPEN":
                continue
            names = {l["name"] for l in iss["labels"]}
            if not (names & label_set):
                continue
            comments = self.issue_comments.get((repo, num), [])
            last_comment = (
                [{"id": str(comments[-1]["id"]), "body": comments[-1]["body"], "author": {"login": comments[-1]["user"]["login"]}}]
                if comments
                else []
            )
            issue_nodes.append(
                {
                    "number": num,
                    "title": iss["title"],
                    "url": iss["url"],
                    "createdAt": iss["createdAt"],
                    "updatedAt": iss["updatedAt"],
                    "author": iss["author"],
                    "labels": {"nodes": list(iss["labels"])},
                    "comments": {"nodes": last_comment},
                }
            )
        pr_nodes = []
        for (r, pnum), pr in sorted(self.prs.items()):
            if r != repo or pr["state"] != "OPEN":
                continue
            comments = self.pr_issue_comments.get((repo, pnum), [])
            last_comment = (
                [{"id": str(comments[-1]["id"]), "body": comments[-1]["body"], "author": {"login": comments[-1]["user"]["login"]}}]
                if comments
                else []
            )
            last_commit = pr["commits"][-1] if pr["commits"] else {}
            last_sha = last_commit.get("oid", "")
            last_committed = last_commit.get("committedDate", "")
            rollup_state = self._rollup_summary_state(pr)
            pr_nodes.append(
                {
                    "number": pnum,
                    "title": pr["title"],
                    "url": pr["url"],
                    "headRefName": pr["headRefName"],
                    "baseRefName": pr["baseRefName"],
                    "updatedAt": pr["updatedAt"],
                    "mergeable": pr["mergeable"],
                    "isDraft": pr["isDraft"],
                    "comments": {"nodes": last_comment},
                    "commits": {
                        "nodes": [
                            {
                                "commit": {
                                    "oid": last_sha,
                                    "committedDate": last_committed,
                                    "statusCheckRollup": {"state": rollup_state} if rollup_state else None,
                                }
                            }
                        ]
                    },
                }
            )
        return {
            "data": {
                "rateLimit": dict(self.rate_limit),
                "repository": {"issues": {"nodes": issue_nodes}, "pullRequests": {"nodes": pr_nodes}},
            }
        }

    def watch_snapshot(self, repo: str, labels: list[str]) -> dict[str, Any]:
        self._bump("watch_snapshot")
        return self._build_repo_snapshot(repo, labels)

    def watch_snapshots_batch(
        self, repos: list[str], labels: list[str]
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        self._bump("watch_snapshots_batch")
        return {r: self._build_repo_snapshot(r, labels) for r in repos}, dict(self.rate_limit)

    def list_issues(
        self, repo: str, label: str, state: str = "open", author: str | None = None
    ) -> list[dict[str, Any]]:
        self._bump("list_issues")
        out = []
        for (r, _), iss in sorted(self.issues.items()):
            if r != repo:
                continue
            if state != "all" and iss["state"].lower() != state.lower():
                continue
            if not any(l["name"] == label for l in iss["labels"]):
                continue
            if author and ((iss.get("author") or {}).get("login") or "") != author:
                continue
            out.append(dict(iss, labels=list(iss["labels"])))
        return out

    def get_issue_api(self, repo: str, issue_num: int) -> dict[str, Any]:
        self._bump("get_issue_api")
        return dict(self.issues[(repo, issue_num)])

    def list_issue_comments(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        self._bump("list_issue_comments")
        return list(self.issue_comments.get((repo, issue_num), []))

    def list_issue_timeline(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        self._bump("list_issue_timeline")
        return list(self.issue_timeline.get((repo, issue_num), []))

    def list_blocked_by(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        self._bump("list_blocked_by")
        out = []
        for bnum in self.blocked_by.get((repo, issue_num), []):
            b = self.issues.get((repo, bnum))
            if b:
                out.append(
                    {
                        "number": b["number"],
                        "state": b["state"].lower(),
                        "labels": list(b["labels"]),
                    }
                )
        return out

    def branch_exists(self, repo: str, branch: str) -> bool:
        self._bump("branch_exists")
        return branch in self.branches.get(repo, {"main"})

    def delete_remote_branch(self, repo: str, branch: str) -> bool:
        self._bump("delete_remote_branch")
        self.branches.setdefault(repo, set()).discard(branch)
        return True

    def edit_issue_labels(
        self, repo: str, issue_num: int, add: list[str] | None = None, remove: list[str] | None = None
    ) -> None:
        self._bump("edit_issue_labels")
        iss = self.issues[(repo, issue_num)]
        current = [l["name"] for l in iss["labels"]]
        for lbl in remove or []:
            current = [x for x in current if x != lbl]
        ts = self.clock.iso()
        for lbl in add or []:
            if lbl not in current:
                current.append(lbl)
                self.issue_timeline.setdefault((repo, issue_num), []).append(
                    {"event": "labeled", "label": {"name": lbl}, "created_at": ts}
                )
        iss["labels"] = [{"name": l} for l in current]
        iss["updatedAt"] = ts

    def add_reaction(self, repo: str, kind: str, target_id: int, content: str) -> None:
        self._bump("add_reaction")
        rec = (repo, kind, target_id, content)
        if rec not in self.reactions:
            self.reactions.append(rec)

    def comment_issue(self, repo: str, issue_num: int, body: str) -> None:
        self._bump("comment_issue")
        self.add_human_issue_comment(repo, issue_num, body, author=self.owner)

    def close_issue(self, repo: str, issue_num: int, comment: str) -> None:
        self._bump("close_issue")
        self.comment_issue(repo, issue_num, comment)
        self.issues[(repo, issue_num)]["state"] = "CLOSED"
        self.issues[(repo, issue_num)]["updatedAt"] = self.clock.iso()

    def list_prs(
        self, repo: str, state: str = "all", head: str | None = None, base: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        self._bump("list_prs")
        out = []
        for (r, _), pr in sorted(self.prs.items()):
            if r != repo:
                continue
            if state != "all" and pr["state"].lower() != state.lower():
                continue
            if head and pr["headRefName"] != head:
                continue
            if base and pr["baseRefName"] != base:
                continue
            out.append(dict(pr))
        return out[:limit]

    def get_pr(self, repo: str, pr_num: int) -> dict[str, Any]:
        self._bump("get_pr")
        return dict(self.prs[(repo, pr_num)])

    def list_pr_review_comments(self, repo: str, pr_num: int) -> list[dict[str, Any]]:
        self._bump("list_pr_review_comments")
        return list(self.pr_review_comments.get((repo, pr_num), []))

    def list_pr_reviews(self, repo: str, pr_num: int) -> list[dict[str, Any]]:
        self._bump("list_pr_reviews")
        return list(self.pr_reviews.get((repo, pr_num), []))

    def list_pr_issue_comments(self, repo: str, pr_num: int) -> list[dict[str, Any]]:
        self._bump("list_pr_issue_comments")
        return list(self.pr_issue_comments.get((repo, pr_num), []))

    def comment_pr(self, repo: str, pr_num: int, body: str) -> None:
        self._bump("comment_pr")
        self.add_human_pr_comment(repo, pr_num, body, author=self.owner)

    def edit_pr_base(self, repo: str, pr_num: int, base: str) -> None:
        self._bump("edit_pr_base")
        self.prs[(repo, pr_num)]["baseRefName"] = base
        self.prs[(repo, pr_num)]["updatedAt"] = self.clock.iso()

    def merge_pr(self, repo: str, pr_num: int, method: str, head_sha: str) -> None:
        self._bump("merge_pr")
        pr = self.prs[(repo, pr_num)]
        if pr["commits"][-1]["oid"] != head_sha:
            raise RuntimeError("head sha mismatch")
        ts = self.clock.iso()
        pr["state"] = "MERGED"
        pr["mergedAt"] = ts
        pr["mergeCommit"] = {"oid": f"merged-{pr_num}"}
        pr["updatedAt"] = ts


class TestLifecycleEndToEnd(unittest.TestCase):
    def _harness(
        self, tmp: str, repo_names: list[str] | None = None, config: FactoryConfig | None = None
    ) -> tuple[FactoryConfig, list[RepoConfig], StatefulFakeGitHub, StatefulFakeDriver, TelemetryStore, RecordingNotifier, Dispatcher, Watcher, Clock]:
        state = Path(tmp)
        clock = Clock()
        cfg = config or FactoryConfig()
        repos = [
            RepoConfig(name=name, file_path=state / f"{name.split('/')[-1]}.md")
            for name in (repo_names or ["acme/app"])
        ]
        gh = StatefulFakeGitHub(clock)
        drv = StatefulFakeDriver(state, clock)
        tel = TelemetryStore(state)
        notifier = RecordingNotifier()
        disp = Dispatcher(cfg, repos, gh, drv, telemetry=tel, notifier=notifier, now_fn=clock.dt)
        watcher = Watcher(cfg, repos, gh, drv, dispatch_fn=disp.run, state_dir=state, now_fn=clock.ts)
        return cfg, repos, gh, drv, tel, notifier, disp, watcher, clock

    def test_full_happy_path_lifecycle_watch_to_merge_and_dashboard_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, repos, gh, drv, tel, notifier, _, watcher, clock = self._harness(tmp)
            gh.add_issue("acme/app", 1, title="Add health endpoint", labels=["factory"])

            # 1. Watcher detects queued issue and claims it.
            r1 = watcher.run()
            self.assertTrue(r1.dispatched)
            self.assertEqual(gh.issue_labels("acme/app", 1), {"factory:in-progress"})
            self.assertIn(("acme/app", "issue", 1, "eyes"), gh.reactions)

            # Shared watch_cache.json already reflects the post-dispatch in_progress lane for Mission Control.
            cached = read_watch_cache(Path(tmp))
            self.assertIsNotNone(cached)
            # Align cache timestamp with wall clock so collect_live_state reuses it with 0 extra watch_snapshot calls.
            cached["updated_at"] = datetime.now(timezone.utc).timestamp()
            (Path(tmp) / "watch_cache.json").write_text(json.dumps(cached), encoding="utf-8")
            snaps_before = gh.call_counts.get("watch_snapshot", 0)
            merged_before = gh.call_counts.get("list_prs", 0)
            dash_state = collect_live_state(
                cfg, repos, gh, drv, tel, live=True, cached_merged={"acme/app": []}
            )
            self.assertEqual(gh.call_counts.get("watch_snapshot", 0), snaps_before)
            self.assertEqual(gh.call_counts.get("list_prs", 0), merged_before)
            self.assertEqual(dash_state["totals"]["in_progress"], 1)

            # 2. Worker pushes commits while still running -> watcher stays quiet after settling the post-claim state.
            clock.advance(10)
            watcher.run()  # absorbs the post-claim fingerprint
            clock.advance(10)
            gh.open_pr("acme/app", 10, 1, sha="sha1", ci_state="PENDING")
            self.assertTrue(watcher.run().dispatched)  # PR appeared -> fingerprint changed once
            clock.advance(10)
            gh.push_pr_commit("acme/app", 10, sha="sha2", ci_state="PENDING")
            self.assertFalse(watcher.run().dispatched)  # active worker push churn stays muted!

            # 3. Worker settles while CI is still pending -> wakes watcher, waits for CI.
            clock.advance(10)
            drv.set_worker_state("acme/app", 1, "settled")
            self.assertTrue(watcher.run().dispatched)
            self.assertEqual(gh.issue_labels("acme/app", 1), {"factory:in-progress"})

            # 4. CI turns green -> watcher wakes -> dispatcher moves to pr_open and notifies.
            clock.advance(15)
            gh.set_pr_ci("acme/app", 10, "SUCCESS")
            res_green = watcher.run()
            self.assertTrue(res_green.dispatched)
            self.assertEqual(gh.issue_labels("acme/app", 1), {"factory:pr-open"})
            self.assertEqual([n["event"] for n in notifier.sent], ["pr_ready"])

            # 5. Human comments typo LGTM -> merges + cleans up in a single pass, no duplicate pr_merged!
            clock.advance(15)
            cid = gh.add_human_pr_comment("acme/app", 10, "ltgm!")
            res_merge = watcher.run()
            self.assertTrue(res_merge.dispatched)
            self.assertEqual(gh.prs[("acme/app", 10)]["state"], "MERGED")
            self.assertEqual(gh.issues[("acme/app", 1)]["state"], "CLOSED")
            self.assertEqual(gh.issue_labels("acme/app", 1), set())
            self.assertIn(("acme/app", "comment", cid, "rocket"), gh.reactions)
            self.assertIn(("acme/app", 1), drv.archived)
            merged_events = [e for e in tel.read_events() if e.get("event") == "pr_merged"]
            self.assertEqual(len(merged_events), 1)
            self.assertFalse(merged_events[0].get("manual", False))

    def test_settled_worker_with_failing_ci_auto_heals_then_blocks_instead_of_hanging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = FactoryConfig(max_auto_heals=2)
            _, _, gh, drv, _, notifier, _, watcher, clock = self._harness(tmp, config=cfg)
            gh.add_issue("acme/app", 2, labels=["factory"])
            watcher.run()  # claim

            # Worker opens PR with failing CI and settles -> attempt 1 wakes immediately.
            clock.advance(10)
            gh.open_pr("acme/app", 20, 2, sha="s1", ci_state="FAILURE")
            drv.set_worker_state("acme/app", 2, "settled")
            r1 = watcher.run()
            self.assertTrue(any("auto-heal-ci_failure" in a for a in r1.actions))
            self.assertEqual(gh.issue_labels("acme/app", 2), {"factory:in-progress"})

            # Worker settles again with failing CI -> attempt 2 escalates to worker_complex.
            clock.advance(10)
            drv.set_worker_state("acme/app", 2, "settled")
            r2 = watcher.run()
            self.assertTrue(any("auto-heal-ci_failure" in a and "2/2" in a for a in r2.actions))
            self.assertIn("factory:complex", gh.issue_labels("acme/app", 2))

            # Worker settles a 3rd time with failing CI -> auto-heals exhausted -> blocks & notifies (no 4h hang!).
            clock.advance(10)
            drv.set_worker_state("acme/app", 2, "settled")
            r3 = watcher.run()
            self.assertTrue(any("ci-blocked" in a for a in r3.actions))
            self.assertEqual(gh.issue_labels("acme/app", 2), {"factory:blocked", "factory:complex"})
            self.assertTrue(any(n["event"] == "blocked" for n in notifier.sent))

    def test_crashed_worker_wakes_watcher_immediately_with_or_without_open_pr(self) -> None:
        for with_pr in (False, True):
            with self.subTest(with_pr=with_pr), tempfile.TemporaryDirectory() as tmp:
                _, _, gh, drv, _, notifier, _, watcher, clock = self._harness(tmp)
                gh.add_issue("acme/app", 3, labels=["factory"])
                watcher.run()  # claim
                if with_pr:
                    clock.advance(5)
                    gh.open_pr("acme/app", 30, 3, sha="s1", ci_state="PENDING")
                clock.advance(5)
                watcher.run()  # stabilize fingerprint while running

                # Worker crashes -> watcher wakes on the very next tick (no 15-min wait!).
                clock.advance(5)
                drv.set_worker_state("acme/app", 3, "failed")
                r1 = watcher.run()
                self.assertTrue(r1.dispatched)
                self.assertTrue(any("crash-retried" in a for a in r1.actions))
                self.assertIn("factory:complex", gh.issue_labels("acme/app", 3))

                # Second crash -> blocks and notifies.
                clock.advance(5)
                watcher.run()  # stabilize while retry runs
                clock.advance(5)
                drv.set_worker_state("acme/app", 3, "failed")
                r2 = watcher.run()
                self.assertTrue(r2.dispatched)
                self.assertTrue(any("crash-blocked" in a for a in r2.actions))
                self.assertIn("factory:blocked", gh.issue_labels("acme/app", 3))
                self.assertTrue(any(n["event"] == "blocked" for n in notifier.sent))

    def test_slash_commands_on_in_progress_wake_watcher_and_rollback_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, gh, drv, _, _, _, watcher, clock = self._harness(tmp)
            gh.add_issue("acme/app", 4, labels=["factory"])
            watcher.run()  # claim
            clock.advance(5)
            watcher.run()  # stabilize fingerprint

            # /pause on an in-progress issue wakes watcher immediately!
            clock.advance(5)
            gh.add_human_issue_comment("acme/app", 4, "/pause")
            r_pause = watcher.run()
            self.assertTrue(r_pause.dispatched)
            self.assertTrue(any("cmd-pause" in a for a in r_pause.actions))
            self.assertEqual(gh.issue_labels("acme/app", 4), {"factory:blocked"})

            # Failed /escalate rolls back labels cleanly to factory:blocked instead of stranding in_progress.
            clock.advance(5)
            gh.add_human_issue_comment("acme/app", 4, "/escalate use simpler state machine")
            drv.fail_next_wake = True
            r_fail = watcher.run()
            self.assertTrue(any(a.startswith("ERROR ") for a in r_fail.actions))
            self.assertEqual(gh.issue_labels("acme/app", 4), {"factory:blocked"})

            # Next tick retries automatically and succeeds.
            clock.advance(5)
            r_esc = watcher.run()
            self.assertTrue(any("cmd-escalate" in a for a in r_esc.actions))
            self.assertEqual(gh.issue_labels("acme/app", 4), {"factory:in-progress", "factory:complex"})

            # /rebase with open PR, /split, and /cancel all work end-to-end.
            clock.advance(5)
            gh.open_pr("acme/app", 40, 4, sha="s4", ci_state="SUCCESS")
            drv.set_worker_state("acme/app", 4, "settled")
            watcher.run()  # moves to pr-open
            self.assertIn("factory:pr-open", gh.issue_labels("acme/app", 4))

            clock.advance(5)
            gh.add_human_pr_comment("acme/app", 40, "/rebase")
            r_reb = watcher.run()
            self.assertTrue(any("cmd-rebase" in a for a in r_reb.actions))
            self.assertIn("factory:in-progress", gh.issue_labels("acme/app", 4))

            clock.advance(5)
            gh.add_human_issue_comment("acme/app", 4, "/cancel")
            r_can = watcher.run()
            self.assertTrue(any("cmd-cancel" in a for a in r_can.actions))
            self.assertEqual(gh.issue_labels("acme/app", 4), set())

    def test_ci_grace_period_prevents_premature_pr_open_and_auto_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = FactoryConfig(ci_grace_seconds=60)
            _, _, gh, drv, tel, notifier, _, watcher, clock = self._harness(tmp, config=cfg)
            gh.add_issue("acme/app", 5, labels=["factory", "factory:auto-merge"])
            watcher.run()  # claim

            # Worker opens PR with no checks registered yet (NONE) and settles 10s later -> waits in grace period!
            clock.advance(5)
            gh.open_pr("acme/app", 50, 5, sha="s5", ci_state="NONE")
            tel.record("reviewer_verdict", repo="acme/app", issue=5, verdict="clean")
            clock.advance(10)
            drv.set_worker_state("acme/app", 5, "settled")
            watcher.run()
            self.assertEqual(gh.issue_labels("acme/app", 5), {"factory:in-progress", "factory:auto-merge"})
            self.assertEqual(gh.prs[("acme/app", 50)]["state"], "OPEN")

            # After grace period elapses, watcher wakes AUTOMATICALLY (no force=True!) and auto-merges without duplicate pr_ready.
            clock.advance(70)
            res = watcher.run()
            self.assertTrue(res.dispatched)
            self.assertEqual(gh.prs[("acme/app", 50)]["state"], "MERGED")
            events = [n["event"] for n in notifier.sent]
            self.assertIn("auto_merged", events)
            self.assertNotIn("pr_ready", events)

    def test_repo_without_ci_workflows_transitions_immediately_without_grace_wait(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clone = Path(tmp) / "no-ci-repo"
            clone.mkdir()
            cfg = FactoryConfig(ci_grace_seconds=60)
            _, repos, gh, drv, tel, _, _, watcher, clock = self._harness(tmp, config=cfg)
            repos[0].local_clone = clone
            gh.add_issue("acme/app", 7, labels=["factory", "factory:auto-merge"])
            watcher.run()  # claim

            # Even 5s after commit, repo has no .github/workflows so it transitions & auto-merges immediately!
            clock.advance(5)
            gh.open_pr("acme/app", 70, 7, sha="s7", ci_state="NONE")
            tel.record("reviewer_verdict", repo="acme/app", issue=7, verdict="skipped")
            clock.advance(5)
            drv.set_worker_state("acme/app", 7, "settled")
            res = watcher.run()
            self.assertTrue(res.dispatched)
            self.assertEqual(gh.prs[("acme/app", 70)]["state"], "MERGED")

    def test_pr_review_question_notifies_and_answer_resumes_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, gh, drv, _, notifier, _, watcher, clock = self._harness(tmp)
            gh.add_issue("acme/app", 6, labels=["factory:blocked"])
            gh.open_pr("acme/app", 60, 6, sha="s6", ci_state="SUCCESS")
            gh.add_pr_review("acme/app", 60, "🏭 Should we keep backward compat?")

            watcher.run()
            self.assertEqual([n["event"] for n in notifier.sent], ["blocked"])

            # Second tick does not re-notify.
            clock.advance(10)
            watcher.run(force=True)
            self.assertEqual([n["event"] for n in notifier.sent], ["blocked"])

            # Human answers on the PR -> wakes worker once and moves to in-progress.
            clock.advance(10)
            gh.add_human_pr_comment("acme/app", 60, "No, drop legacy compat.")
            r_unblock = watcher.run()
            self.assertTrue(any("unblocked acme/app#6" in a for a in r_unblock.actions))
            self.assertEqual(gh.issue_labels("acme/app", 6), {"factory:in-progress"})

    def test_stacked_pr_chain_retargets_and_rebases_without_worker_swapping_pr_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, gh, drv, _, _, _, watcher, clock = self._harness(tmp)
            gh.add_issue("acme/app", 1, title="Base schema", labels=["factory"])
            gh.add_issue("acme/app", 2, title="API on top of schema", labels=["factory"])
            gh.blocked_by[("acme/app", 2)] = [1]

            # Tick 1: only parent #1 is claimed (#2 is blocked by #1).
            watcher.run()
            self.assertEqual([l["issue"] for l in drv.launches], [1])

            # Parent #1 opens PR, CI green, settles -> moves to pr-open -> child #2 claimed stacked on issue-1!
            clock.advance(10)
            gh.open_pr("acme/app", 101, 1, base="main", sha="s1", ci_state="SUCCESS")
            drv.set_worker_state("acme/app", 1, "settled")
            watcher.run()
            self.assertEqual(gh.issue_labels("acme/app", 1), {"factory:pr-open"})
            self.assertEqual([l["issue"] for l in drv.launches], [1, 2])
            self.assertEqual(drv.launches[1]["start"], "factory/issue-1")

            # Child #2 opens stacked PR and settles.
            clock.advance(10)
            gh.open_pr("acme/app", 102, 2, base="factory/issue-1", sha="s2", ci_state="SUCCESS")
            drv.set_worker_state("acme/app", 2, "settled")
            watcher.run()
            self.assertEqual(gh.issue_labels("acme/app", 2), {"factory:pr-open"})

            # Human LGTMs parent #101 -> merges, retargets #102 to main, wakes #2 without telling it to swap pr-open.
            clock.advance(10)
            gh.add_human_pr_comment("acme/app", 101, "LGTM")
            watcher.run()
            self.assertEqual(gh.prs[("acme/app", 101)]["state"], "MERGED")
            self.assertEqual(gh.prs[("acme/app", 102)]["baseRefName"], "main")
            self.assertEqual(gh.issue_labels("acme/app", 2), {"factory:in-progress"})
            rebase_prompt = drv.messages[-1]["prompt"]
            self.assertNotIn("return to `factory:pr-open`", rebase_prompt)

    def test_batched_multi_repo_watch_and_adaptive_daemon_intervals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = FactoryConfig(watch=WatchConfig(active_seconds=5, idle_seconds=30, cooldown_seconds=120))
            _, _, gh, _, _, _, _, watcher, clock = self._harness(
                tmp, repo_names=["acme/alpha", "acme/beta", "acme/gamma"], config=cfg
            )

            # Empty repos -> 1 batched GraphQL call per tick, idle sleep interval between ticks.
            sleeps: list[float] = []
            watcher.serve(sleep_fn=sleeps.append, max_ticks=2)
            self.assertEqual(gh.call_counts.get("watch_snapshots_batch", 0), 2)
            self.assertEqual(gh.call_counts.get("watch_snapshot", 0), 0)
            self.assertEqual(sleeps, [30])

            # Active issue -> switches to 5s active interval.
            gh.add_issue("acme/beta", 9, labels=["factory"])
            sleeps.clear()
            watcher.serve(sleep_fn=sleeps.append, max_ticks=2)
            self.assertEqual(sleeps, [5])

            # Low GitHub GraphQL quota -> automatically throttles up!
            gh.rate_limit["remaining"] = 400
            watcher.run()
            self.assertEqual(watcher.next_sleep_seconds(), 60)
            gh.rate_limit["remaining"] = 100
            watcher.run()
            self.assertEqual(watcher.next_sleep_seconds(), 120)

    def test_pass_cache_deduplicates_github_reads_within_single_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, gh, _, _, _, disp, _, _ = self._harness(tmp)
            gh.add_issue("acme/app", 1, labels=["factory:pr-open"])
            gh.open_pr("acme/app", 10, 1, sha="s1", ci_state="SUCCESS")

            disp.run()
            # Without _PassCache, list_issues(pr_open) and list_prs(open) were each called 4+ times per pass.
            self.assertLessEqual(gh.call_counts.get("list_prs", 0), 2)
            self.assertLessEqual(gh.call_counts.get("get_pr", 0), 1)

    def test_github_batch_query_structure_via_graphql(self) -> None:
        calls: list[tuple[str, dict[str, Any]]] = []

        class StubGH(GitHubClient):
            def _graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
                calls.append((query, variables))
                return {
                    "data": {
                        "rateLimit": {"remaining": 4999, "resetAt": "2026-12-03T13:00:00Z"},
                        "r0": {"issues": {"nodes": [{"number": 1}]}, "pullRequests": {"nodes": []}},
                        "r1": {"issues": {"nodes": [{"number": 2}]}, "pullRequests": {"nodes": []}},
                    }
                }

        snaps, rl = StubGH().watch_snapshots_batch(["acme/a", "acme/b"], ["factory"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(rl["remaining"], 4999)
        self.assertEqual(snaps["acme/a"]["data"]["repository"]["issues"]["nodes"][0]["number"], 1)
        self.assertEqual(snaps["acme/b"]["data"]["repository"]["issues"]["nodes"][0]["number"], 2)

    def test_notifier_desktop_and_webhook_combined_and_applescript_escaping(self) -> None:
        self.assertEqual(_applescript_str('Line 1\n"Quote"'), '"Line 1\\n\\"Quote\\""')
        n = Notifier(NotificationConfig(desktop=True, webhook_url="http://127.0.0.1:1/dead"))
        with patch("factory.notify.notify_desktop", return_value=True):
            self.assertTrue(n.send("blocked", "Title", "Body"))

    def test_doctor_and_cli_review_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "config.json").write_text(json.dumps({"driver": "command"}), encoding="utf-8")
            with patch("factory.doctor.GitHubClient.get_owner", return_value="tawana"):
                checks = {c.name: c for c in run_doctor(home=cfg_dir)}
            self.assertTrue(checks["python"].ok)
            self.assertTrue(checks["config"].ok)
            self.assertFalse(checks["repos"].ok)

        args = argparse.Namespace(repo="", issue=None, base="main", cwd=".", force=False)
        for outcome, expected_rc in [
            (ReviewResult(verdict="clean", summary="ok"), 0),
            (ReviewResult(verdict="revise", summary="fix"), 2),
            (DriverError("offline"), 3),
        ]:
            with self.subTest(expected_rc=expected_rc):
                with (
                    patch("factory.cli.load_factory_config", return_value=FactoryConfig()),
                    patch("factory.cli.get_driver", return_value=object()),
                    patch(
                        "factory.cli.run_review",
                        side_effect=outcome if isinstance(outcome, Exception) else None,
                        return_value=None if isinstance(outcome, Exception) else outcome,
                    ),
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(io.StringIO()),
                ):
                    self.assertEqual(cli.cmd_review(args), expected_rc)


if __name__ == "__main__":
    unittest.main()
