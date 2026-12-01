"""Zero-token GitHub change-detection watcher.

Runs on a 1-minute OS timer (systemd on Linux, launchd on macOS), computes a
SHA-256 fingerprint of actionable GitHub state, and invokes the deterministic
dispatcher only when something changed, retries are needed, or a periodic
timeout sweep is due.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .config import FactoryConfig, RepoConfig, state_home
from .drivers import BaseDriver
from .github import GitHubClient

SWEEP_INTERVAL_SECONDS = 15 * 60


@dataclass
class WatchResult:
    dispatched: bool
    reason: str
    actions: list[str]


def compute_repo_digest_payload(
    snapshot: dict[str, Any],
    labels: dict[str, str],
) -> tuple[list[Any], list[Any], bool]:
    """Normalize a repo's GraphQL snapshot into a stable structure for hashing.

    Returns (issues_payload, prs_payload, has_time_sensitive_work).
    Churn on `factory:in-progress` issues/PRs is masked so active worker pushes
    don't trigger needless dispatch passes.
    """
    repo_data = (snapshot.get("data") or {}).get("repository") or {}
    issue_nodes = ((repo_data.get("issues") or {}).get("nodes")) or []
    pr_nodes = ((repo_data.get("pullRequests") or {}).get("nodes")) or []

    in_progress_label = labels["in_progress"]
    pr_open_label = labels["pr_open"]
    factory_label_set = set(labels.values())

    busy_issues: set[int] = set()
    has_time_sensitive = False
    issues_payload: list[Any] = []

    for node in sorted(issue_nodes, key=lambda x: x.get("number", 0)):
        num = int(node.get("number", 0))
        node_labels = sorted(
            l.get("name", "")
            for l in ((node.get("labels") or {}).get("nodes") or [])
            if l.get("name") in factory_label_set or str(l.get("name", "")).startswith("factory")
        )
        if in_progress_label in node_labels:
            busy_issues.add(num)
            has_time_sensitive = True
            issues_payload.append([num, node_labels])
        else:
            if pr_open_label in node_labels:
                has_time_sensitive = True
            issues_payload.append([num, node_labels, node.get("updatedAt")])

    prs_payload: list[Any] = []
    for pr in sorted(pr_nodes, key=lambda x: x.get("number", 0)):
        head = str(pr.get("headRefName") or "")
        if not head.startswith("factory/"):
            continue
        issue_num = _issue_num_from_branch(head)
        base = pr.get("baseRefName")
        if issue_num is not None and issue_num in busy_issues:
            prs_payload.append([pr.get("number"), base])
        else:
            commit_nodes = ((pr.get("commits") or {}).get("nodes")) or []
            commit = (commit_nodes[0].get("commit") if commit_nodes else {}) or {}
            rollup = (commit.get("statusCheckRollup") or {}).get("state")
            prs_payload.append(
                [
                    pr.get("number"),
                    base,
                    pr.get("updatedAt"),
                    pr.get("mergeable"),
                    commit.get("oid"),
                    rollup,
                ]
            )

    return issues_payload, prs_payload, has_time_sensitive


def _issue_num_from_branch(branch: str) -> int | None:
    prefix = "factory/issue-"
    if not branch.startswith(prefix):
        return None
    tail = branch[len(prefix) :]
    return int(tail) if tail.isdigit() else None


class Watcher:
    def __init__(
        self,
        config: FactoryConfig,
        repos: list[RepoConfig],
        gh: GitHubClient,
        driver: BaseDriver,
        dispatch_fn: Callable[[], list[str]],
        state_dir: Path | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.config = config
        self.repos = repos
        self.gh = gh
        self.driver = driver
        self.dispatch_fn = dispatch_fn
        self.state_dir = state_dir or state_home()
        self.now_fn = now_fn or time.time

    def run(self, force: bool = False) -> WatchResult:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.state_dir / "watch.lock"
        with lock_path.open("w", encoding="utf-8") as lock_fh:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return WatchResult(False, "another watch/dispatch pass is already running", [])

            return self._run_locked(force=force)

    def _run_locked(self, force: bool) -> WatchResult:
        if not self.repos:
            return WatchResult(False, "no repos configured", [])

        ok, msg = self.driver.is_available()
        if not ok:
            return WatchResult(False, f"driver '{self.driver.name}' unavailable: {msg}", [])

        watch_labels = [
            self.config.labels["queue"],
            self.config.labels["in_progress"],
            self.config.labels["pr_open"],
            self.config.labels["blocked"],
        ]

        all_payloads: list[Any] = []
        has_time_sensitive = False
        for repo in self.repos:
            snap = self.gh.watch_snapshot(repo.name, watch_labels)
            issues_p, prs_p, ts_flag = compute_repo_digest_payload(snap, self.config.labels)
            all_payloads.append([repo.name, issues_p, prs_p])
            has_time_sensitive = has_time_sensitive or ts_flag

        raw = json.dumps(all_payloads, separators=(",", ":"), sort_keys=True)
        fingerprint = hashlib.sha256(raw.encode("utf-8")).hexdigest()

        fp_file = self.state_dir / "fingerprint"
        retries_file = self.state_dir / "retries"
        last_sweep_file = self.state_dir / "last_dispatch_ts"

        prev_fp = fp_file.read_text(encoding="utf-8").strip() if fp_file.exists() else ""
        retries = int(retries_file.read_text(encoding="utf-8").strip()) if retries_file.exists() else 0
        last_ts = float(last_sweep_file.read_text(encoding="utf-8").strip()) if last_sweep_file.exists() else 0.0
        now = self.now_fn()

        reason = ""
        if force:
            reason = "forced"
        elif fingerprint != prev_fp:
            reason = "github state changed"
        elif retries > 0 and retries <= self.config.max_watch_retries:
            reason = f"retry {retries} of {self.config.max_watch_retries}"
        elif has_time_sensitive and (now - last_ts) >= SWEEP_INTERVAL_SECONDS:
            reason = "periodic timeout/CI sweep"

        if not reason:
            return WatchResult(False, "no changes", [])

        try:
            actions = self.dispatch_fn()
        except Exception as exc:  # noqa: BLE001
            next_retry = retries + 1
            if next_retry <= self.config.max_watch_retries:
                retries_file.write_text(str(next_retry), encoding="utf-8")
            else:
                retries_file.write_text(str(self.config.max_watch_retries + 1), encoding="utf-8")
            raise RuntimeError(f"dispatch failed ({reason}): {exc}") from exc

        fp_file.write_text(fingerprint, encoding="utf-8")
        last_sweep_file.write_text(str(now), encoding="utf-8")
        retries_file.unlink(missing_ok=True)
        return WatchResult(True, reason, actions)
