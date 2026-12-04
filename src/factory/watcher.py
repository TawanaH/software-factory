"""Zero-token GitHub change-detection watcher & adaptive daemon.

Runs either as a one-shot pass (`factory watch`) or a lightweight persistent
daemon (`factory watch --daemon`) with adaptive polling (fast while work is
active, slower when idle, and automatically rate-limit aware). Computes a
SHA-256 fingerprint of actionable GitHub state, invokes the deterministic
dispatcher only on changes, and publishes fresh snapshots to `watch_cache.json`
so Mission Control updates immediately without double-polling GitHub.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .config import FactoryConfig, RepoConfig, state_home
from .dispatcher import worker_title
from .drivers import BaseDriver, WorkerStatus
from .github import GitHubClient, is_bot_comment, parse_iso

SWEEP_INTERVAL_SECONDS = 15 * 60
WATCH_CACHE_FILE = "watch_cache.json"


@dataclass
class WatchResult:
    dispatched: bool
    reason: str
    actions: list[str]


def _latest_human_comment_id(node: dict[str, Any]) -> str | None:
    """Return the latest non-bot comment ID on an issue/PR node, if present in the snapshot."""
    comments = ((node.get("comments") or {}).get("nodes")) or []
    for c in reversed(comments):
        if not isinstance(c, dict):
            continue
        if is_bot_comment(c.get("body")):
            continue
        cid = c.get("id")
        if cid is not None:
            return str(cid)
    return None


def compute_repo_digest_payload(
    snapshot: dict[str, Any],
    labels: dict[str, str],
    finished: set[int] | dict[int, tuple[str, str]] | None = None,
    now_ts: float | None = None,
    ci_grace_seconds: int = 0,
    has_ci: bool = True,
) -> tuple[list[Any], list[Any], bool]:
    """Normalize a repo's GraphQL snapshot into a stable structure for hashing.

    Returns (issues_payload, prs_payload, has_time_sensitive_work).
    Churn on `factory:in-progress` issues/PRs is masked so active worker pushes
    don't trigger needless dispatch passes. `finished` holds in-progress issues
    whose worker has settled, gone idle, or failed (as a set of issue numbers
    or a map of issue_num -> (state, updated_at)): a settle/crash wakes the
    dispatcher immediately, and their PR's CI state is unmasked so a late green
    or failing check wakes too. Non-bot comments on in-progress issues/PRs are
    also unmasked so slash commands (/pause, /cancel, /escalate) take effect on
    the very next tick.
    """
    finished_map: dict[int, Any]
    if isinstance(finished, dict):
        finished_map = finished
    elif finished:
        finished_map = {n: True for n in finished}
    else:
        finished_map = {}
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
            human_cid = _latest_human_comment_id(node)
            fin_marker = finished_map.get(num, False)
            entry: list[Any] = [num, node_labels, list(fin_marker) if isinstance(fin_marker, tuple) else fin_marker]
            if human_cid is not None:
                entry.append(human_cid)
            issues_payload.append(entry)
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
            human_cid = _latest_human_comment_id(pr)
            pr_entry: list[Any] = [pr.get("number"), base, rollup if issue_num in finished_map else None]
            if (
                issue_num in finished_map
                and rollup is None
                and has_ci
                and ci_grace_seconds > 0
                and now_ts is not None
                and commit.get("committedDate")
            ):
                try:
                    committed_ts = parse_iso(str(commit["committedDate"])).timestamp()
                    pr_entry.append((now_ts - committed_ts) >= ci_grace_seconds)
                except ValueError:
                    pass
            if human_cid is not None:
                pr_entry.append(human_cid)
            prs_payload.append(pr_entry)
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
        self.last_has_active: bool = False
        self.last_rate_limit: dict[str, Any] = {}
        self._last_change_ts: float = 0.0

    def _fetch_snapshots(self, watch_labels: list[str]) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        batch_fn = getattr(self.gh, "watch_snapshots_batch", None)
        if callable(batch_fn) and len(self.repos) > 1:
            return batch_fn([r.name for r in self.repos], watch_labels)
        snaps: dict[str, dict[str, Any]] = {}
        rate_limit: dict[str, Any] = {}
        for repo in self.repos:
            snap = self.gh.watch_snapshot(repo.name, watch_labels)
            snaps[repo.name] = snap
            rl = (snap.get("data") or {}).get("rateLimit") or {}
            if rl:
                rate_limit = rl
        return snaps, rate_limit

    def _collect_workers_map(self) -> dict[str, list[WorkerStatus]]:
        workers_by_repo: dict[str, list[WorkerStatus]] = {}
        for repo in self.repos:
            try:
                workers_by_repo[repo.name] = list(self.driver.list_workers(repo))
            except Exception:  # noqa: BLE001
                workers_by_repo[repo.name] = []
        return workers_by_repo

    def _write_watch_cache(
        self,
        now: float,
        snapshots: dict[str, dict[str, Any]],
        workers_by_repo: dict[str, list[WorkerStatus]],
        active: bool,
    ) -> None:
        """Atomically publish the latest GitHub + driver state for Mission Control."""
        cache_path = self.state_dir / WATCH_CACHE_FILE
        tmp_path = self.state_dir / f".{WATCH_CACHE_FILE}.{os.getpid()}.tmp"
        payload = {
            "updated_at": now,
            "active": active,
            "snapshots": snapshots,
            "workers": {
                rname: [
                    {
                        "ref": w.ref,
                        "title": w.title,
                        "state": w.state,
                        "model": w.model,
                        "provider": w.provider,
                        "settled": w.settled,
                        "link": w.link,
                        "updated_at": w.updated_at,
                    }
                    for w in wlist
                ]
                for rname, wlist in workers_by_repo.items()
            },
        }
        try:
            tmp_path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp_path, cache_path)
        except OSError:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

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

        snapshots, rate_limit = self._fetch_snapshots(watch_labels)
        self.last_rate_limit = rate_limit

        all_payloads: list[Any] = []
        has_time_sensitive = False
        has_active = False
        workers_by_repo: dict[str, list[WorkerStatus]] = {}
        now = self.now_fn()
        for repo in self.repos:
            snap = snapshots.get(repo.name) or {}
            busy = _labelled_issue_numbers(snap, self.config.labels["in_progress"])
            if busy:
                try:
                    workers_by_repo[repo.name] = list(self.driver.list_workers(repo))
                except Exception:  # noqa: BLE001
                    workers_by_repo[repo.name] = []
                finished: dict[int, tuple[str, str]] = self._finished_from_workers(repo, busy, workers_by_repo[repo.name])
            else:
                workers_by_repo[repo.name] = []
                finished = {}
            issues_p, prs_p, ts_flag = compute_repo_digest_payload(
                snap,
                self.config.labels,
                finished,
                now_ts=now,
                ci_grace_seconds=self.config.ci_grace_seconds,
                has_ci=repo.has_ci_workflows(),
            )
            all_payloads.append([repo.name, issues_p, prs_p])
            has_time_sensitive = has_time_sensitive or ts_flag
            if issues_p or prs_p:
                has_active = True

        self.last_has_active = has_active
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
            self._write_watch_cache(now, snapshots, workers_by_repo, has_active)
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
            self._write_watch_cache(now, snapshots, workers_by_repo, has_active)
            return WatchResult(True, f"{reason} (with errors)", actions)

        if actions:
            self._last_change_ts = now
        fp_file.write_text(fingerprint, encoding="utf-8")
        last_sweep_file.write_text(str(now), encoding="utf-8")
        failed_fp_file.unlink(missing_ok=True)
        retries_file.unlink(missing_ok=True)

        # If dispatch mutated GitHub, refresh the shared dashboard cache immediately
        # without altering prev_fp (so concurrent human comments are never swallowed).
        if actions:
            try:
                fresh_snaps, _ = self._fetch_snapshots(watch_labels)
                fresh_workers = self._collect_workers_map()
                fresh_active = any(
                    bool((((s.get("data") or {}).get("repository") or {}).get("issues") or {}).get("nodes"))
                    or bool((((s.get("data") or {}).get("repository") or {}).get("pullRequests") or {}).get("nodes"))
                    for s in fresh_snaps.values()
                )
                self.last_has_active = fresh_active
                self._write_watch_cache(self.now_fn(), fresh_snaps, fresh_workers, fresh_active)
            except Exception:  # noqa: BLE001
                self._write_watch_cache(now, snapshots, workers_by_repo, has_active)
        else:
            self._write_watch_cache(now, snapshots, workers_by_repo, has_active)

        return WatchResult(True, reason, actions)

    def next_sleep_seconds(self) -> int:
        """Compute adaptive sleep duration, automatically backing off if GitHub quota gets low."""
        wcfg = self.config.watch
        now = self.now_fn()
        in_cooldown = self._last_change_ts > 0 and (now - self._last_change_ts) < wcfg.cooldown_seconds
        base = wcfg.active_seconds if (self.last_has_active or in_cooldown) else wcfg.idle_seconds

        remaining = self.last_rate_limit.get("remaining")
        if isinstance(remaining, int):
            if remaining < 200:
                return max(base, 120)
            if remaining < 500:
                return max(base, 60)
            if remaining < 1000:
                return max(base, 20)
        return base

    def serve(
        self,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_ticks: int | None = None,
        on_tick: Callable[[WatchResult], None] | None = None,
    ) -> None:
        """Run the adaptive watcher loop until interrupted (or `max_ticks` reached)."""
        stop = False

        def _handle_stop(_signum: int, _frame: Any) -> None:
            nonlocal stop
            stop = True

        prev_sigterm = None
        if max_ticks is None:
            try:
                prev_sigterm = signal.signal(signal.SIGTERM, _handle_stop)
            except ValueError:
                prev_sigterm = None

        ticks = 0
        try:
            while not stop:
                try:
                    res = self.run()
                    if on_tick is not None:
                        on_tick(res)
                except Exception as exc:  # noqa: BLE001
                    print(f"watch error: {exc}", file=sys.stderr, flush=True)
                ticks += 1
                if max_ticks is not None and ticks >= max_ticks:
                    break
                delay = self.next_sleep_seconds()
                if max_ticks is not None:
                    sleep_fn(delay)
                else:
                    # Sleep in 1s slices so SIGTERM stops promptly.
                    end = time.monotonic() + delay
                    while not stop and time.monotonic() < end:
                        sleep_fn(min(1.0, max(0.0, end - time.monotonic())))
        except KeyboardInterrupt:
            pass
        finally:
            if prev_sigterm is not None:
                try:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                except ValueError:
                    pass

    @staticmethod
    def _finished_from_workers(
        repo: RepoConfig, busy: set[int], workers: list[WorkerStatus]
    ) -> dict[int, tuple[str, str]]:
        """Issue numbers whose worker has settled, gone idle, or failed -> (state, updated_at)."""
        done_by_title = {
            w.title: (w.state, w.updated_at or "")
            for w in workers
            if w.state in {"settled", "idle", "failed"}
        }
        return {
            n: done_by_title[worker_title(repo.name, n)]
            for n in busy
            if worker_title(repo.name, n) in done_by_title
        }

    def _finished_workers(self, repo: RepoConfig, busy: set[int]) -> set[int]:
        try:
            workers = self.driver.list_workers(repo)
        except Exception:  # noqa: BLE001
            return set()
        return set(self._finished_from_workers(repo, busy, workers))

    def _record_failure(
        self, failed_fp_file: Path, retries_file: Path, fingerprint: str, retries: int
    ) -> None:
        failed_fp_file.write_text(fingerprint, encoding="utf-8")
        next_retry = retries + 1
        retries_file.write_text(str(next_retry), encoding="utf-8")


def read_watch_cache(state_dir: Path | None = None) -> dict[str, Any] | None:
    path = (state_dir or state_home()) / WATCH_CACHE_FILE
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None
