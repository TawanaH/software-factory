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
from .dispatcher import worker_title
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
    finished: set[int] | None = None,
) -> tuple[list[Any], list[Any], bool]:
    """Normalize a repo's GraphQL snapshot into a stable structure for hashing.

    Returns (issues_payload, prs_payload, has_time_sensitive_work).
    Churn on `factory:in-progress` issues/PRs is masked so active worker pushes
    don't trigger needless dispatch passes. `finished` holds in-progress issues
    whose worker has settled or gone idle: a settle wakes the dispatcher to move
    the issue to pr-open, and their PR's CI state is unmasked so a late green
    check does too.
    """
    finished = finished or set()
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
            issues_payload.append([num, node_labels, num in finished])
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
        commit_nodes = ((pr.get("commits") or {}).get("nodes")) or []
        commit = (commit_nodes[0].get("commit") if commit_nodes else {}) or {}
        rollup = (commit.get("statusCheckRollup") or {}).get("state")
        if issue_num is not None and issue_num in busy_issues:
            prs_payload.append([pr.get("number"), base, rollup if issue_num in finished else None])
        else:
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


def _labelled_issue_numbers(snapshot: dict[str, Any], label: str) -> set[int]:
    repo_data = (snapshot.get("data") or {}).get("repository") or {}
    return {
        int(node.get("number", 0))
        for node in ((repo_data.get("issues") or {}).get("nodes")) or []
        if any(l.get("name") == label for l in ((node.get("labels") or {}).get("nodes") or []))
    }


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
            busy = _labelled_issue_numbers(snap, self.config.labels["in_progress"])
            finished = self._finished_workers(repo, busy) if busy else set()
            issues_p, prs_p, ts_flag = compute_repo_digest_payload(snap, self.config.labels, finished)
            all_payloads.append([repo.name, issues_p, prs_p])
            has_time_sensitive = has_time_sensitive or ts_flag

        raw = json.dumps(all_payloads, separators=(",", ":"), sort_keys=True)
        fingerprint = hashlib.sha256(raw.encode("utf-8")).hexdigest()

        fp_file = self.state_dir / "fingerprint"
        failed_fp_file = self.state_dir / "failed_fingerprint"
        retries_file = self.state_dir / "retries"
        last_sweep_file = self.state_dir / "last_dispatch_ts"

        prev_fp = fp_file.read_text(encoding="utf-8").strip() if fp_file.exists() else ""
        failed_fp = failed_fp_file.read_text(encoding="utf-8").strip() if failed_fp_file.exists() else ""
        retries = int(retries_file.read_text(encoding="utf-8").strip()) if retries_file.exists() else 0
        last_ts = float(last_sweep_file.read_text(encoding="utf-8").strip()) if last_sweep_file.exists() else 0.0
        now = self.now_fn()

        # New GitHub state resets any previous failure backoff.
        if failed_fp and fingerprint != failed_fp:
            retries = 0
            failed_fp = ""

        reason = ""
        if force:
            reason = "forced"
        elif fingerprint != prev_fp and fingerprint != failed_fp:
            reason = "github state changed"
        elif failed_fp and retries > 0 and retries <= self.config.max_watch_retries:
            reason = f"retry {retries} of {self.config.max_watch_retries}"
        elif has_time_sensitive and (now - last_ts) >= SWEEP_INTERVAL_SECONDS:
            reason = "periodic timeout/CI sweep"

        if not reason:
            return WatchResult(False, "no changes", [])

        try:
            actions = self.dispatch_fn()
        except Exception as exc:  # noqa: BLE001
            self._record_failure(failed_fp_file, retries_file, fingerprint, retries)
            raise RuntimeError(f"dispatch failed ({reason}): {exc}") from exc

        has_errors = any(str(a).startswith("ERROR ") for a in actions)
        if has_errors:
            # Keep previous fingerprint so failed steps retry up to max_watch_retries.
            self._record_failure(failed_fp_file, retries_file, fingerprint, retries)
            last_sweep_file.write_text(str(now), encoding="utf-8")
            return WatchResult(True, f"{reason} (with errors)", actions)

        fp_file.write_text(fingerprint, encoding="utf-8")
        last_sweep_file.write_text(str(now), encoding="utf-8")
        failed_fp_file.unlink(missing_ok=True)
        retries_file.unlink(missing_ok=True)
        return WatchResult(True, reason, actions)

    def _finished_workers(self, repo: RepoConfig, busy: set[int]) -> set[int]:
        """Issue numbers whose worker thread has settled or gone idle (0 tokens).

        A failed listing returns an empty set: the fingerprint then looks like
        "all running", and the periodic sweep still catches any settle.
        """
        try:
            workers = self.driver.list_workers(repo)
        except Exception:  # noqa: BLE001
            return set()
        done_titles = {w.title for w in workers if w.state in {"settled", "idle"}}
        return {n for n in busy if worker_title(repo.name, n) in done_titles}

    def _record_failure(
        self, failed_fp_file: Path, retries_file: Path, fingerprint: str, retries: int
    ) -> None:
        failed_fp_file.write_text(fingerprint, encoding="utf-8")
        next_retry = retries + 1
        retries_file.write_text(str(next_retry), encoding="utf-8")
