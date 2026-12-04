"""Zero-token deterministic dispatcher.

Executes the self-healing orchestration pass across all configured repos:
  0. Execute GitHub comment slash commands (/rebase, /escalate, /retry, /pause, /cancel, /split)
  1. Reconcile desynced labels, crashed workers, conflicting PRs, and late CI failures
  2. Merge LGTM-approved or opt-in auto-merge PRs (respecting chains, protected paths, CI, safety)
  3. Clean up merged/closed PRs across all factory states + run declarative post-merge hooks
  4. Sweep stuck workers (> stuck_timeout_hours in factory:in-progress)
  5. Unblock answered factory:blocked issues
  6. Route unhandled PR review feedback back to workers
  7. Pick up new factory-labeled issues using urgent priority + cross-repo fair-share round-robin
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .config import FactoryConfig, ModelConfig, PostMergeHook, RepoConfig, factory_root
from .drivers import BaseDriver, WorkerStatus, worktree_path_for
from .github import (
    BOT_PREFIX,
    GitHubClient,
    extract_base_branch,
    is_bot_comment,
    is_lgtm,
    parse_iso,
    parse_slash_command,
)
from .notify import Notifier
from .telemetry import TelemetryStore

AUTO_HEAL_MARKER = f"{BOT_PREFIX} Auto-heal"
CRASH_RETRY_MARKER = f"{BOT_PREFIX} Auto-heal (crash retry)"
AUTO_MERGE_BLOCKED_MARKER = f"{BOT_PREFIX} Not auto-merging:"
QUESTION_NOTIFY_WINDOW = timedelta(hours=24)
SLASH_HANDLED_MARKER = f"{BOT_PREFIX} Command"


def worker_title(repo_name: str, issue_num: int) -> str:
    return f"factory {repo_name}#{issue_num}"


def branch_for_issue(issue_num: int) -> str:
    return f"factory/issue-{issue_num}"


def _issue_num_from_branch(branch: str) -> int | None:
    prefix = "factory/issue-"
    if branch.startswith(prefix) and branch[len(prefix) :].isdigit():
        return int(branch[len(prefix) :])
    return None


def _label_names(issue: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for lbl in issue.get("labels") or []:
        if isinstance(lbl, dict) and lbl.get("name"):
            names.add(str(lbl["name"]))
        elif isinstance(lbl, str):
            names.add(lbl)
    return names


def _check_rollup_status(pr: dict[str, Any]) -> str:
    """Return 'success', 'failure', 'pending', or 'none'."""
    rollup = pr.get("statusCheckRollup") or []
    if not rollup:
        return "none"
    has_pending = False
    for check in rollup:
        conclusion = str(check.get("conclusion") or "").upper()
        status = str(check.get("status") or "").upper()
        state = str(check.get("state") or "").upper()

        if state in {"FAILURE", "ERROR"} or conclusion in {
            "FAILURE",
            "TIMED_OUT",
            "CANCELLED",
            "ACTION_REQUIRED",
            "STARTUP_FAILURE",
            "STALE",
        }:
            return "failure"
        if state in {"PENDING", "EXPECTED"} or status in {
            "QUEUED",
            "IN_PROGRESS",
            "WAITING",
            "PENDING",
            "REQUESTED",
        }:
            has_pending = True
    return "pending" if has_pending else "success"


def _latest_commit_info(pr: dict[str, Any]) -> tuple[str | None, datetime | None]:
    commits = pr.get("commits") or []
    if not commits:
        return None, None
    last = commits[-1]
    sha = last.get("oid")
    raw_date = last.get("committedDate")
    dt = parse_iso(raw_date) if raw_date else None
    return sha, dt


def _pr_body_has_high_risk(body: str) -> bool:
    low = (body or "").lower()
    return bool(re.search(r"risk\s*:?\s*\*?\*?high\b", low))


class _PassCache:
    """Per-dispatch-pass read-through cache over GitHubClient.

    Eliminates duplicate gh/HTTP round-trips across steps 0–7 and invalidates
    affected entries immediately whenever the dispatcher mutates GitHub state.
    """

    def __init__(self, gh: GitHubClient) -> None:
        self._gh = gh
        self._issues: dict[tuple[str, str, str, str | None], list[dict[str, Any]]] = {}
        self._prs: dict[tuple[str, str, str | None, str | None, int], list[dict[str, Any]]] = {}
        self._pr_detail: dict[tuple[str, int], dict[str, Any]] = {}
        self._issue_comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self._pr_issue_comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self._pr_review_comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self._pr_reviews: dict[tuple[str, int], list[dict[str, Any]]] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._gh, name)

    def _invalidate_repo_issues(self, repo: str) -> None:
        for k in [k for k in self._issues if k[0] == repo]:
            del self._issues[k]

    def _invalidate_repo_prs(self, repo: str, pr_num: int | None = None) -> None:
        for k in [k for k in self._prs if k[0] == repo]:
            del self._prs[k]
        if pr_num is None:
            for k in [k for k in self._pr_detail if k[0] == repo]:
                del self._pr_detail[k]
        else:
            self._pr_detail.pop((repo, pr_num), None)

    def list_issues(
        self, repo: str, label: str, state: str = "open", author: str | None = None
    ) -> list[dict[str, Any]]:
        key = (repo, label, state, author)
        if key not in self._issues:
            self._issues[key] = self._gh.list_issues(repo, label, state=state, author=author)
        return list(self._issues[key])

    def list_prs(
        self,
        repo: str,
        state: str = "all",
        head: str | None = None,
        base: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        key = (repo, state, head, base, limit)
        if key not in self._prs:
            kwargs: dict[str, Any] = {"state": state, "head": head, "base": base}
            if limit != 100:
                kwargs["limit"] = limit
            self._prs[key] = self._gh.list_prs(repo, **kwargs)
        return list(self._prs[key])

    def get_pr(self, repo: str, pr_num: int) -> dict[str, Any]:
        key = (repo, pr_num)
        if key not in self._pr_detail:
            self._pr_detail[key] = self._gh.get_pr(repo, pr_num)
        return self._pr_detail[key]

    def list_issue_comments(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        key = (repo, issue_num)
        if key not in self._issue_comments:
            self._issue_comments[key] = self._gh.list_issue_comments(repo, issue_num)
        return list(self._issue_comments[key])

    def list_pr_issue_comments(self, repo: str, pr_num: int) -> list[dict[str, Any]]:
        key = (repo, pr_num)
        if key not in self._pr_issue_comments:
            self._pr_issue_comments[key] = self._gh.list_pr_issue_comments(repo, pr_num)
        return list(self._pr_issue_comments[key])

    def list_pr_review_comments(self, repo: str, pr_num: int) -> list[dict[str, Any]]:
        key = (repo, pr_num)
        if key not in self._pr_review_comments:
            self._pr_review_comments[key] = self._gh.list_pr_review_comments(repo, pr_num)
        return list(self._pr_review_comments[key])

    def list_pr_reviews(self, repo: str, pr_num: int) -> list[dict[str, Any]]:
        key = (repo, pr_num)
        if key not in self._pr_reviews:
            self._pr_reviews[key] = self._gh.list_pr_reviews(repo, pr_num)
        return list(self._pr_reviews[key])

    def edit_issue_labels(
        self,
        repo: str,
        issue_num: int,
        add: list[str] | None = None,
        remove: list[str] | None = None,
    ) -> None:
        self._gh.edit_issue_labels(repo, issue_num, add=add, remove=remove)
        self._invalidate_repo_issues(repo)

    def comment_issue(self, repo: str, issue_num: int, body: str) -> None:
        self._gh.comment_issue(repo, issue_num, body)
        self._issue_comments.pop((repo, issue_num), None)

    def close_issue(self, repo: str, issue_num: int, comment: str) -> None:
        self._gh.close_issue(repo, issue_num, comment)
        self._invalidate_repo_issues(repo)
        self._issue_comments.pop((repo, issue_num), None)

    def comment_pr(self, repo: str, pr_num: int, body: str) -> None:
        self._gh.comment_pr(repo, pr_num, body)
        self._pr_issue_comments.pop((repo, pr_num), None)

    def edit_pr_base(self, repo: str, pr_num: int, base: str) -> None:
        self._gh.edit_pr_base(repo, pr_num, base)
        self._invalidate_repo_prs(repo, pr_num)

    def merge_pr(self, repo: str, pr_num: int, method: str, head_sha: str) -> None:
        self._gh.merge_pr(repo, pr_num, method, head_sha)
        self._invalidate_repo_prs(repo, pr_num)

    def create_issue(
        self, repo: str, title: str, body: str, labels: list[str] | None = None
    ) -> str:
        url = self._gh.create_issue(repo, title=title, body=body, labels=labels)
        self._invalidate_repo_issues(repo)
        return url


class Dispatcher:
    def __init__(
        self,
        config: FactoryConfig,
        repos: list[RepoConfig],
        gh: GitHubClient,
        driver: BaseDriver,
        telemetry: TelemetryStore | None = None,
        notifier: Notifier | None = None,
        now_fn: Callable[[], datetime] | None = None,
        factory_dir: Path | None = None,
    ) -> None:
        self.config = config
        self.repos = repos
        self.gh: Any = gh
        self.driver = driver
        self.telemetry = telemetry or TelemetryStore()
        self.notifier = notifier or Notifier(config.notifications)
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self.factory_dir = factory_dir or factory_root()
        self.labels = config.labels
        self._events_cache: list[dict[str, Any]] | None = None

    def _events(self) -> list[dict[str, Any]]:
        if self._events_cache is None:
            self._events_cache = self.telemetry.read_events()
        return self._events_cache

    def _record_event(self, event_type: str, repo: str = "", issue: int | None = None, **fields: Any) -> None:
        self.telemetry.record(event_type, repo=repo, issue=issue, **fields)
        if self._events_cache is not None:
            entry: dict[str, Any] = {"event": event_type, **fields}
            if repo:
                entry["repo"] = repo
            if issue is not None:
                entry["issue"] = issue
            self._events_cache.append(entry)

    def run(self) -> list[str]:
        raw_gh = self.gh
        self.gh = _PassCache(raw_gh)
        self._events_cache = None
        self._routed: set[tuple[str, str, int]] | None = None
        self._notified: set[tuple[str, str, int]] | None = None
        try:
            return self._run_cached()
        finally:
            self.gh = raw_gh
            self._events_cache = None

    def _run_cached(self) -> list[str]:
        owner = self.gh.get_owner()
        actions: list[str] = []
        errors: list[str] = []

        # Count global in-progress issues across all repos up front.
        in_progress_count = 0
        for repo in self.repos:
            try:
                in_progress_count += len(
                    self.gh.list_issues(repo.name, self.labels["in_progress"], state="open")
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"count in-progress {repo.name}: {exc}")

        for repo in self.repos:
            in_progress_count = self._run_step_with_count(
                actions,
                errors,
                f"{repo.name}:commands",
                lambda r=repo, c=in_progress_count: self._handle_slash_commands(r, owner, c),
                in_progress_count,
            )
            in_progress_count = self._run_step_with_count(
                actions,
                errors,
                f"{repo.name}:reconcile",
                lambda r=repo, c=in_progress_count: self._reconcile_states(r, owner, c),
                in_progress_count,
            )
            self._run_step(
                actions, errors, f"{repo.name}:merge", lambda r=repo: self._merge_approved_prs(r, owner)
            )
            in_progress_count = self._run_step_with_count(
                actions,
                errors,
                f"{repo.name}:cleanup",
                lambda r=repo, c=in_progress_count: self._cleanup_finished_prs(r, c),
                in_progress_count,
            )
            in_progress_count = self._run_step_with_count(
                actions,
                errors,
                f"{repo.name}:sweep",
                lambda r=repo, c=in_progress_count: self._sweep_stuck_workers(r, c),
                in_progress_count,
            )
            in_progress_count = self._run_step_with_count(
                actions,
                errors,
                f"{repo.name}:unblock",
                lambda r=repo, c=in_progress_count: self._unblock_answered(r, owner, c),
                in_progress_count,
            )
            in_progress_count = self._run_step_with_count(
                actions,
                errors,
                f"{repo.name}:feedback",
                lambda r=repo, c=in_progress_count: self._route_review_feedback(r, owner, c),
                in_progress_count,
            )

        # Fair-share round-robin + urgent priority lane across all repos.
        in_progress_count = self._run_step_with_count(
            actions,
            errors,
            "global:pickup",
            lambda c=in_progress_count: self._pickup_new_issues_fair_share(owner, c),
            in_progress_count,
        )

        if errors:
            for err in errors:
                actions.append(f"ERROR {err}")
        return actions

    def _run_step(
        self,
        actions: list[str],
        errors: list[str],
        label: str,
        fn: Callable[[], list[str]],
    ) -> None:
        try:
            actions.extend(fn())
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{label}: {exc}")

    def _run_step_with_count(
        self,
        actions: list[str],
        errors: list[str],
        label: str,
        fn: Callable[[], tuple[list[str], int]],
        current_count: int,
    ) -> int:
        try:
            step_actions, new_count = fn()
            actions.extend(step_actions)
            return new_count
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{label}: {exc}")
            return current_count

    def _react(self, repo_name: str, kind: str, target_id: int, content: str) -> None:
        """Status for the human on GitHub. Purely cosmetic: a failure is logged, never raised."""
        if kind not in {"issue", "comment", "review_comment"}:
            return  # GitHub has no reactions on review summaries.
        try:
            self.gh.add_reaction(repo_name, kind, target_id, content)
        except Exception as exc:  # noqa: BLE001
            print(f"warning: no {content} reaction on {repo_name} {kind} {target_id}: {exc}", file=sys.stderr)

    def _already_routed(self, repo_name: str, kind: str, comment: dict[str, Any]) -> bool:
        """Each comment goes to a worker once. The record is ours alone, unlike a reaction the human can add."""
        if self._routed is None:
            self._routed = {
                (str(ev.get("repo")), str(ev.get("kind")), int(ev.get("comment_id") or 0))
                for ev in self._events()
                if ev.get("event") == "comment_routed"
            }
        return (repo_name, kind, int(comment.get("id", 0))) in self._routed

    def _mark_routed(self, repo_name: str, issue_num: int, items: list[dict[str, Any]]) -> None:
        """Call only after the worker was woken, so a failed wake leaves the comments to route again."""
        for item in items:
            self._record_event(
                "comment_routed", repo=repo_name, issue=issue_num, kind=item["kind"], comment_id=item["id"], url=item["url"]
            )
            if self._routed is not None:
                self._routed.add((repo_name, item["kind"], int(item["id"])))
            self._react(repo_name, item["kind"], int(item["id"]), "eyes")

    def _get_worker_status(self, repo: RepoConfig, title: str) -> WorkerStatus | None:
        fn = getattr(self.driver, "get_worker_status", None)
        if not callable(fn):
            return None
        try:
            return fn(repo, title)
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------
    # 0. GitHub Slash Commands (/rebase, /escalate, /retry, /pause, /cancel, /split)
    # ------------------------------------------------------------------
    def _handle_slash_commands(
        self, repo: RepoConfig, owner: str, in_progress_count: int
    ) -> tuple[list[str], int]:
        actions: list[str] = []
        trusted = self._trusted_authors(repo, owner)

        seen_nums: set[int] = set()
        active_issues: list[dict[str, Any]] = []
        for key in ("in_progress", "pr_open", "blocked"):
            for issue in self.gh.list_issues(repo.name, self.labels[key], state="open"):
                num = int(issue["number"])
                if num not in seen_nums:
                    seen_nums.add(num)
                    active_issues.append(issue)

        for issue in sorted(active_issues, key=lambda i: int(i["number"])):
            num = int(issue["number"])
            labels = _label_names(issue)
            open_prs = self.gh.list_prs(repo.name, state="open", head=branch_for_issue(num))
            pr = open_prs[0] if open_prs else None
            pr_num = int(pr["number"]) if pr else None

            cmd_info = self._find_unhandled_slash_command(repo.name, num, pr_num, trusted)
            if cmd_info is None:
                continue

            cmd, arg, source, comment_id = cmd_info
            tag = f"[cmd:{source}:{comment_id}]"
            self._react(repo.name, "comment", comment_id, "eyes")

            if cmd == "pause":
                if self.labels["in_progress"] in labels:
                    in_progress_count = max(0, in_progress_count - 1)
                self.gh.edit_issue_labels(
                    repo.name,
                    num,
                    add=[self.labels["blocked"]],
                    remove=[self.labels["in_progress"], self.labels["pr_open"], self.labels["queue"]],
                )
                self._reply_command(repo.name, num, pr_num, source, f"{SLASH_HANDLED_MARKER} `/pause` applied {tag}. Reply here to resume.")
                self._record_event("slash_command", repo=repo.name, issue=num, command=cmd)
                actions.append(f"cmd-pause {repo.name}#{num}")
                continue

            if cmd == "cancel":
                if self.labels["in_progress"] in labels:
                    in_progress_count = max(0, in_progress_count - 1)
                remove_labels = [
                    lbl for lbl in self.labels.values() if lbl in labels
                ]
                self.gh.edit_issue_labels(repo.name, num, remove=remove_labels)
                self._remove_local_worktree(repo, num, branch_for_issue(num))
                self.driver.archive_issue_threads(repo, num)
                self._reply_command(
                    repo.name,
                    num,
                    pr_num,
                    source,
                    f"{SLASH_HANDLED_MARKER} `/cancel` applied {tag}. Removed factory labels, worktree, and archived threads.",
                )
                self._record_event("slash_command", repo=repo.name, issue=num, command=cmd)
                actions.append(f"cmd-cancel {repo.name}#{num}")
                continue

            # Commands below wake a worker; respect global max_workers if not already in-progress.
            already_in_progress = self.labels["in_progress"] in labels
            if not already_in_progress and in_progress_count >= self.config.max_workers:
                continue

            start_branch = (
                str(pr.get("baseRefName") or repo.base_branch)
                if pr
                else (self._resolve_start_for_existing(repo, issue) or repo.base_branch)
            )

            if cmd == "rebase":
                if pr_num is None:
                    self._reply_command(repo.name, num, None, source, f"{SLASH_HANDLED_MARKER} `/rebase` ignored {tag}: no open PR for this issue.")
                    continue
                msg = (
                    f"Follow the Conflict & CI-Heal Mode section of {self.factory_dir}/prompts/worker.md.\n"
                    f"REPO={repo.name} ISSUE={num} PR={pr_num} START={start_branch} FACTORY={self.factory_dir}\n"
                    f"Reason: Author requested `/rebase` onto `origin/{start_branch}`."
                    + (f" Extra note: {arg}" if arg else "")
                )
                ref = self._transition_and_wake(
                    repo,
                    num,
                    start_branch,
                    msg,
                    self._model_for_issue(issue),
                    current_labels=labels,
                    add_labels=[self.labels["in_progress"]],
                    remove_labels=[self.labels["pr_open"], self.labels["blocked"]],
                )
                if not already_in_progress:
                    in_progress_count += 1
                self._reply_command(repo.name, num, pr_num, source, f"{SLASH_HANDLED_MARKER} `/rebase` started {tag} on `origin/{start_branch}`.")
                self._record_event("slash_command", repo=repo.name, issue=num, pr=pr_num, command=cmd)
                actions.append(f"cmd-rebase {repo.name}#{num} -> {ref}")

            elif cmd == "escalate":
                msg = (
                    f"Follow {self.factory_dir}/prompts/worker.md.\n"
                    f"REPO={repo.name} ISSUE={num} START={start_branch} FACTORY={self.factory_dir}\n"
                    f"Escalated to `{self.config.worker_complex_model.model}` via `/escalate`. "
                    f"Pull latest `origin/{branch_for_issue(num)}` if it exists and complete the task cleanly."
                    + (f" Extra guidance: {arg}" if arg else "")
                )
                ref = self._transition_and_wake(
                    repo,
                    num,
                    start_branch,
                    msg,
                    self.config.worker_complex_model,
                    current_labels=labels,
                    add_labels=[self.labels["in_progress"], self.labels["complex"]],
                    remove_labels=[self.labels["pr_open"], self.labels["blocked"], self.labels["queue"]],
                    force_fresh_if_model_differs=True,
                )
                if not already_in_progress:
                    in_progress_count += 1
                self._reply_command(
                    repo.name,
                    num,
                    pr_num,
                    source,
                    f"{SLASH_HANDLED_MARKER} `/escalate` started {tag} using `{self.config.worker_complex_model.model}`.",
                )
                self._record_event(
                    "escalated",
                    repo=repo.name,
                    issue=num,
                    model=self.config.worker_complex_model.model,
                    reason="slash_command",
                )
                actions.append(f"cmd-escalate {repo.name}#{num} -> {ref}")

            elif cmd == "retry":
                model = self.config.worker_complex_model if self.labels["blocked"] in labels else self._model_for_issue(issue)
                msg = (
                    f"Follow {self.factory_dir}/prompts/worker.md.\n"
                    f"REPO={repo.name} ISSUE={num} START={start_branch} FACTORY={self.factory_dir}\n"
                    f"Retrying per author `/retry` command. Check latest comments, branch state, and CI."
                    + (f" Note: {arg}" if arg else "")
                )
                ref = self._transition_and_wake(
                    repo,
                    num,
                    start_branch,
                    msg,
                    model,
                    current_labels=labels,
                    add_labels=[self.labels["in_progress"]],
                    remove_labels=[self.labels["pr_open"], self.labels["blocked"], self.labels["queue"]],
                    force_fresh_if_model_differs=True,
                )
                if not already_in_progress:
                    in_progress_count += 1
                self._reply_command(repo.name, num, pr_num, source, f"{SLASH_HANDLED_MARKER} `/retry` started {tag} using `{model.model}`.")
                self._record_event("slash_command", repo=repo.name, issue=num, command=cmd)
                actions.append(f"cmd-retry {repo.name}#{num} -> {ref}")

            elif cmd == "split":
                msg = (
                    f"Follow the Split Mode section of {self.factory_dir}/prompts/worker.md.\n"
                    f"REPO={repo.name} ISSUE={num} START={start_branch} FACTORY={self.factory_dir}\n"
                    f"Author requested `/split`: break this issue into small, focused `blocked_by`-linked sub-issues."
                    + (f" Guidance: {arg}" if arg else "")
                )
                ref = self._transition_and_wake(
                    repo,
                    num,
                    start_branch,
                    msg,
                    self._model_for_issue(issue),
                    current_labels=labels,
                    add_labels=[self.labels["in_progress"]],
                    remove_labels=[self.labels["pr_open"], self.labels["blocked"], self.labels["queue"]],
                )
                if not already_in_progress:
                    in_progress_count += 1
                self._reply_command(repo.name, num, pr_num, source, f"{SLASH_HANDLED_MARKER} `/split` started {tag}.")
                self._record_event("slash_command", repo=repo.name, issue=num, command=cmd)
                actions.append(f"cmd-split {repo.name}#{num} -> {ref}")

        return actions, in_progress_count

    def _find_unhandled_slash_command(
        self,
        repo_name: str,
        issue_num: int,
        pr_num: int | None,
        trusted: set[str],
    ) -> tuple[str, str, str, int] | None:
        sources: list[tuple[str, list[dict[str, Any]]]] = [
            ("issue", self.gh.list_issue_comments(repo_name, issue_num))
        ]
        if pr_num is not None:
            sources.append(("pr", self.gh.list_pr_issue_comments(repo_name, pr_num)))

        for source, comments in sources:
            ordered = sorted(comments, key=lambda c: int(c.get("id", 0)))
            bot_bodies = [str(c.get("body") or "") for c in ordered if is_bot_comment(c.get("body"))]
            for c in reversed(ordered):
                author = ((c.get("user") or {}).get("login")) or ""
                if author not in trusted:
                    continue
                parsed = parse_slash_command(c.get("body"))
                if parsed is None:
                    continue
                cid = int(c.get("id", 0))
                marker = f"[cmd:{source}:{cid}]"
                if any(marker in b for b in bot_bodies):
                    continue
                return parsed[0], parsed[1], source, cid
        return None

    def _reply_command(
        self, repo_name: str, issue_num: int, pr_num: int | None, source: str, body: str
    ) -> None:
        if source == "pr" and pr_num is not None:
            self.gh.comment_pr(repo_name, pr_num, body)
        else:
            self.gh.comment_issue(repo_name, issue_num, body)

    def _ci_in_grace_period(self, repo: RepoConfig, pr: dict[str, Any]) -> bool:
        """True when a repo has CI and the PR's latest commit is too fresh to treat `none` as no CI."""
        if self.config.ci_grace_seconds <= 0 or not repo.has_ci_workflows():
            return False
        _, latest_commit_dt = _latest_commit_info(pr)
        if latest_commit_dt is None:
            return False
        return (self.now_fn() - latest_commit_dt) < timedelta(seconds=self.config.ci_grace_seconds)

    def _trigger_pr_auto_heal(
        self,
        repo: RepoConfig,
        issue: dict[str, Any],
        pr: dict[str, Any],
        heal_kind: str,
        already_in_progress: bool,
    ) -> str | None:
        """Wake a worker to heal merge conflicts or failing CI, returning an action string or None if capped."""
        num = int(issue["number"])
        pr_num = int(pr["number"])
        pr_base = str(pr.get("baseRefName") or repo.base_branch)
        pr_comments = self.gh.list_pr_issue_comments(repo.name, pr_num)
        prior_heals = sum(
            1 for c in pr_comments if str(c.get("body") or "").lstrip().startswith(AUTO_HEAL_MARKER)
        )
        if prior_heals >= self.config.max_auto_heals:
            return None

        attempt = prior_heals + 1
        escalate = attempt >= 2
        model = self.config.worker_complex_model if escalate else self._model_for_issue(issue)
        reason_text = (
            f"merge conflicts against `{pr_base}`"
            if heal_kind == "conflict"
            else "failing CI checks"
        )
        labels = _label_names(issue)
        add_labels = [self.labels["in_progress"]] + ([self.labels["complex"]] if escalate else [])
        remove_labels = [] if already_in_progress else [self.labels["pr_open"]]
        msg = (
            f"Follow the Conflict & CI-Heal Mode section of {self.factory_dir}/prompts/worker.md.\n"
            f"REPO={repo.name} ISSUE={num} PR={pr_num} START={pr_base} FACTORY={self.factory_dir}\n"
            f"Auto-heal attempt {attempt}/{self.config.max_auto_heals}: {reason_text}."
        )
        ref = self._transition_and_wake(
            repo,
            num,
            pr_base,
            msg,
            model,
            current_labels=labels,
            add_labels=add_labels,
            remove_labels=remove_labels,
            force_fresh_if_model_differs=escalate,
        )
        self.gh.comment_pr(
            repo.name,
            pr_num,
            f"{AUTO_HEAL_MARKER} ({attempt}/{self.config.max_auto_heals}): detected {reason_text}; "
            f"waking worker (`{model.model}`) to fix.",
        )
        self._record_event(
            "auto_healed",
            repo=repo.name,
            issue=num,
            pr=pr_num,
            kind=heal_kind,
            attempt=attempt,
            escalated=escalate,
        )
        if escalate:
            self._record_event(
                "escalated",
                repo=repo.name,
                issue=num,
                pr=pr_num,
                model=model.model,
                reason=heal_kind,
            )
        return f"auto-heal-{heal_kind} {repo.name}#{num} (PR #{pr_num}, {attempt}/{self.config.max_auto_heals}) -> {ref}"

    # ------------------------------------------------------------------
    # 1. Self-Healing State Reconciliation (0 LLM tokens to detect)
    # ------------------------------------------------------------------
    def _reconcile_states(
        self, repo: RepoConfig, owner: str, in_progress_count: int
    ) -> tuple[list[str], int]:
        actions: list[str] = []

        # 1a. Move finished in-progress issues to pr-open, heal failing CI, and catch crashed workers.
        in_prog = self.gh.list_issues(repo.name, self.labels["in_progress"], state="open")
        for issue in sorted(in_prog, key=lambda i: int(i["number"])):
            num = int(issue["number"])
            status = self._get_worker_status(repo, worker_title(repo.name, num))
            if status is None:
                continue

            open_prs = self.gh.list_prs(repo.name, state="open", head=branch_for_issue(num))
            pr = self.gh.get_pr(repo.name, int(open_prs[0]["number"])) if open_prs else None
            if pr is not None and status.state in {"settled", "idle"}:
                pr_num = int(pr["number"])
                ci_state = _check_rollup_status(pr)
                if ci_state == "success" or (ci_state == "none" and not self._ci_in_grace_period(repo, pr)):
                    issue_labels = _label_names(issue)
                    self.gh.edit_issue_labels(
                        repo.name,
                        num,
                        add=[self.labels["pr_open"]],
                        remove=[self.labels["in_progress"]],
                    )
                    # The dispatcher is the only owner of this transition; workers never swap the label.
                    seen_before = any(
                        ev.get("event") == "pr_opened"
                        and ev.get("repo") == repo.name
                        and ev.get("issue") == num
                        and ev.get("pr") == pr_num
                        for ev in self._events()
                    )
                    self._record_event(
                        "pr_updated" if seen_before else "pr_opened", repo=repo.name, issue=num, pr=pr_num
                    )
                    will_try_auto_merge = (
                        repo.allow_auto_merge
                        and self.labels.get("auto_merge", "factory:auto-merge") in issue_labels
                    )
                    if not will_try_auto_merge:
                        self.notifier.send(
                            "pr_ready",
                            title=f"PR Ready: {repo.name}#{pr_num}",
                            message=f"Issue #{num} is ready for review/LGTM.",
                            url=str(pr.get("url") or ""),
                            repo=repo.name,
                            issue=num,
                            pr=pr_num,
                        )
                    in_progress_count = max(0, in_progress_count - 1)
                    actions.append(f"pr-open {repo.name}#{num} (PR #{pr_num})")
                elif ci_state == "failure":
                    pr_base = str(pr.get("baseRefName") or repo.base_branch)
                    healed = (
                        self._trigger_pr_auto_heal(repo, issue, pr, "ci_failure", already_in_progress=True)
                        if self.config.max_auto_heals > 0 and not pr_base.startswith("factory/issue-")
                        else None
                    )
                    if healed:
                        actions.append(healed)
                    else:
                        self.gh.comment_pr(
                            repo.name,
                            pr_num,
                            f"{BOT_PREFIX} Worker finished with failing CI checks after auto-heal attempts. Reply here or comment `/retry`.",
                        )
                        self.gh.edit_issue_labels(
                            repo.name,
                            num,
                            add=[self.labels["blocked"]],
                            remove=[self.labels["in_progress"]],
                        )
                        self._record_event("issue_blocked", repo=repo.name, issue=num, pr=pr_num, reason="ci_failure")
                        self.notifier.send(
                            "blocked",
                            title=f"CI failed: {repo.short_name}#{pr_num}",
                            message=f"Issue #{num} stopped with failing CI checks.",
                            url=str(pr.get("url") or ""),
                            repo=repo.name,
                            issue=num,
                            pr=pr_num,
                        )
                        in_progress_count = max(0, in_progress_count - 1)
                        actions.append(f"ci-blocked {repo.name}#{num} (PR #{pr_num})")
                continue

            # Detect crashed workers (with or without an open PR) or silently stalled workers without a PR.
            is_dead = status.state == "failed"
            if pr is None and not is_dead and status.state in {"idle", "settled"} and status.updated_at:
                try:
                    updated_dt = parse_iso(status.updated_at)
                    if (self.now_fn() - updated_dt) >= timedelta(minutes=self.config.crash_timeout_minutes):
                        is_dead = True
                except ValueError:
                    pass
            if not is_dead:
                continue

            comments = self.gh.list_issue_comments(repo.name, num)
            prior_retries = sum(
                1 for c in comments if str(c.get("body") or "").lstrip().startswith(CRASH_RETRY_MARKER)
            )
            if prior_retries == 0:
                start_branch = (
                    str(pr.get("baseRefName") or repo.base_branch)
                    if pr is not None
                    else (self._resolve_start_for_existing(repo, issue) or repo.base_branch)
                )
                self.driver.archive_issue_threads(repo, num)
                pr_note = f" (PR #{pr['number']} is open)" if pr is not None else " without opening a PR"
                msg = (
                    f"Follow {self.factory_dir}/prompts/worker.md.\n"
                    f"REPO={repo.name} ISSUE={num} START={start_branch} FACTORY={self.factory_dir}\n"
                    f"Previous worker stopped unexpectedly{pr_note}. Inspect any existing commits on "
                    f"`origin/{branch_for_issue(num)}` and finish cleanly."
                )
                ref = self._transition_and_wake(
                    repo,
                    num,
                    start_branch,
                    msg,
                    self.config.worker_complex_model,
                    current_labels=_label_names(issue),
                    add_labels=[self.labels["complex"]],
                    remove_labels=[],
                    force_fresh_if_model_differs=True,
                )
                self.gh.comment_issue(
                    repo.name,
                    num,
                    f"{CRASH_RETRY_MARKER}: worker stopped{pr_note}; retrying on `{self.config.worker_complex_model.model}`.",
                )
                self._record_event("auto_healed", repo=repo.name, issue=num, kind="crash_retry")
                self._record_event(
                    "escalated",
                    repo=repo.name,
                    issue=num,
                    model=self.config.worker_complex_model.model,
                    reason="crash_retry",
                )
                actions.append(f"crash-retried {repo.name}#{num} -> {ref}")
            else:
                self.gh.comment_issue(
                    repo.name,
                    num,
                    f"{BOT_PREFIX} Worker stopped repeatedly. Reply here to resume or comment `/cancel`.",
                )
                self.gh.edit_issue_labels(
                    repo.name,
                    num,
                    add=[self.labels["blocked"]],
                    remove=[self.labels["in_progress"]],
                )
                self._record_event("issue_blocked", repo=repo.name, issue=num, reason="crash_limit")
                self.notifier.send(
                    "blocked",
                    title=f"Worker crashed: {repo.short_name}#{num}",
                    message="Worker stopped repeatedly and needs your input.",
                    url=str(issue.get("url") or ""),
                    repo=repo.name,
                    issue=num,
                )
                in_progress_count = max(0, in_progress_count - 1)
                actions.append(f"crash-blocked {repo.name}#{num}")

        # 1b. Auto-heal conflicting or late-CI-failed factory:pr-open PRs.
        if self.config.max_auto_heals > 0:
            pr_open_issues = self.gh.list_issues(repo.name, self.labels["pr_open"], state="open")
            for issue in sorted(pr_open_issues, key=lambda i: int(i["number"])):
                if in_progress_count >= self.config.max_workers:
                    break
                num = int(issue["number"])
                open_prs = self.gh.list_prs(repo.name, state="open", head=branch_for_issue(num))
                if not open_prs:
                    continue
                pr = self.gh.get_pr(repo.name, int(open_prs[0]["number"]))
                pr_base = str(pr.get("baseRefName") or repo.base_branch)

                # Don't auto-heal stacked child PRs until parent merges & retargets them.
                if pr_base.startswith("factory/issue-"):
                    continue

                mergeable = str(pr.get("mergeable") or "UNKNOWN").upper()
                ci_state = _check_rollup_status(pr)
                if mergeable == "CONFLICTING":
                    heal_kind = "conflict"
                elif ci_state == "failure":
                    heal_kind = "ci_failure"
                else:
                    continue

                healed = self._trigger_pr_auto_heal(repo, issue, pr, heal_kind, already_in_progress=False)
                if healed:
                    in_progress_count += 1
                    actions.append(healed)

        return actions, in_progress_count

    # ------------------------------------------------------------------
    # 2. Merge approved PRs (trusted LGTM + sticky LGTM + opt-in auto-merge)
    # ------------------------------------------------------------------
    def _merge_approved_prs(self, repo: RepoConfig, owner: str) -> list[str]:
        actions: list[str] = []
        trusted = self._trusted_authors(repo, owner)
        pr_open_issues = self.gh.list_issues(repo.name, self.labels["pr_open"], state="open")
        for issue in pr_open_issues:
            num = int(issue["number"])
            issue_labels = _label_names(issue)
            branch = branch_for_issue(num)
            prs = self.gh.list_prs(repo.name, state="open", head=branch)
            if not prs:
                continue
            pr = self.gh.get_pr(repo.name, int(prs[0]["number"]))
            pr_num = int(pr["number"])
            sha, latest_commit_dt = _latest_commit_info(pr)
            if not sha or latest_commit_dt is None:
                continue

            approval = self._find_unanswered_lgtm(repo.name, pr_num, trusted, latest_commit_dt)
            wants_auto_merge = (
                approval is None
                and repo.allow_auto_merge
                and self.labels.get("auto_merge", "factory:auto-merge") in issue_labels
            )
            if approval is None and not wants_auto_merge:
                continue

            # Chain link waiting for parent PR below it to merge.
            if str(pr.get("baseRefName") or "").startswith("factory/issue-"):
                continue

            if wants_auto_merge:
                act = self._try_auto_merge(repo, num, pr, sha)
                if act:
                    actions.append(act)
                continue

            # Manual LGTM merge path. Reactions on the LGTM show where it stands:
            # 👀 waiting on CI, 🚀 merged, 😕 refused (the reply says why).
            def react_lgtm(content: str, ev: dict[str, Any] = approval, pr_url: str = str(pr.get("url") or "")) -> None:
                self._react(repo.name, ev["kind"], ev["id"], content)
                if content == "confused":
                    self.notifier.send(
                        "merge_refused",
                        title=f"LGTM not merged: {repo.short_name}#{pr_num}",
                        message="The factory couldn't merge on your LGTM; its reply on the PR says why.",
                        url=pr_url,
                        repo=repo.name,
                        pr=pr_num,
                    )

            if not repo.auto_merge_on_lgtm:
                react_lgtm("confused")
                self.gh.comment_pr(
                    repo.name,
                    pr_num,
                    f"{BOT_PREFIX} Not merging: auto_merge_on_lgtm is disabled for this repo. Please merge manually.",
                )
                actions.append(f"merge-blocked-policy {repo.name}#{pr_num}")
                continue

            pr_files = [str(f.get("path") or "") for f in (pr.get("files") or [])]
            blocked_rules = self._matching_protected_paths(repo, pr_files)
            if blocked_rules:
                details = "; ".join(
                    f"`{rule.path_prefix}` ({rule.reviewer})" for rule in blocked_rules
                )
                self.gh.comment_pr(
                    repo.name,
                    pr_num,
                    f"{BOT_PREFIX} Not merging: this PR changes protected paths requiring another reviewer: {details}.",
                )
                react_lgtm("confused")
                actions.append(f"merge-blocked-paths {repo.name}#{pr_num}")
                continue

            if repo.require_human_approval and str(pr.get("reviewDecision") or "") != "APPROVED":
                self.gh.comment_pr(
                    repo.name,
                    pr_num,
                    f"{BOT_PREFIX} Not merging: repo config requires an approved GitHub review first. Comment LGTM again once approved.",
                )
                react_lgtm("confused")
                actions.append(f"merge-blocked-approval {repo.name}#{pr_num}")
                continue

            mergeable = str(pr.get("mergeable") or "UNKNOWN").upper()
            ci_state = _check_rollup_status(pr)

            if ci_state == "failure":
                self.gh.comment_pr(
                    repo.name,
                    pr_num,
                    f"{BOT_PREFIX} Not merging: CI checks failed. Comment LGTM again once it's fixed.",
                )
                react_lgtm("confused")
                actions.append(f"merge-blocked-ci {repo.name}#{pr_num}")
                continue

            if mergeable == "CONFLICTING":
                self.gh.comment_pr(
                    repo.name,
                    pr_num,
                    f"{BOT_PREFIX} Not merging: PR has merge conflicts. Comment LGTM again once resolved.",
                )
                react_lgtm("confused")
                actions.append(f"merge-blocked-conflict {repo.name}#{pr_num}")
                continue

            if ci_state == "pending" or mergeable == "UNKNOWN":
                elapsed = self.now_fn() - approval["created_at"]
                if elapsed >= timedelta(hours=self.config.lgtm_ci_wait_hours):
                    self.gh.comment_pr(
                        repo.name,
                        pr_num,
                        f"{BOT_PREFIX} CI still hasn't finished an hour after your LGTM. Comment LGTM again once it has.",
                    )
                    react_lgtm("confused")
                    actions.append(f"merge-ci-timeout {repo.name}#{pr_num}")
                else:
                    react_lgtm("eyes")
                continue

            self.gh.merge_pr(repo.name, pr_num, repo.merge_method, sha)
            note = (
                f"{BOT_PREFIX} Merged on your sticky LGTM after clean auto-rebase."
                if approval.get("sticky")
                else f"{BOT_PREFIX} Merged on your LGTM."
            )
            self.gh.comment_pr(repo.name, pr_num, note)
            react_lgtm("rocket")
            self._record_event(
                "pr_merged",
                repo=repo.name,
                issue=num,
                pr=pr_num,
                merge_method=repo.merge_method,
                auto_merged=False,
            )
            actions.append(f"merged {repo.name}#{pr_num} (issue #{num})")

        return actions

    def _try_auto_merge(self, repo: RepoConfig, issue_num: int, pr: dict[str, Any], sha: str) -> str | None:
        pr_num = int(pr["number"])
        mergeable = str(pr.get("mergeable") or "UNKNOWN").upper()
        ci_state = _check_rollup_status(pr)

        # Wait quietly while CI or mergeability is still computing (or checks haven't registered yet).
        if ci_state == "pending" or mergeable == "UNKNOWN" or (ci_state == "none" and self._ci_in_grace_period(repo, pr)):
            return None

        block_reason = ""
        if not repo.auto_merge_on_lgtm:
            block_reason = "auto_merge_on_lgtm is disabled for this repo"
        elif repo.require_human_approval and str(pr.get("reviewDecision") or "") != "APPROVED":
            block_reason = "repo requires an approved GitHub review"
        elif ci_state == "failure":
            block_reason = "CI checks failed"
        elif mergeable == "CONFLICTING":
            block_reason = "PR has merge conflicts"
        else:
            pr_files = [str(f.get("path") or "") for f in (pr.get("files") or [])]
            blocked_rules = self._matching_protected_paths(repo, pr_files)
            if blocked_rules:
                details = ", ".join(f"`{r.path_prefix}`" for r in blocked_rules)
                block_reason = f"touches protected paths ({details})"
            elif _pr_body_has_high_risk(str(pr.get("body") or "")):
                block_reason = "PR preflight risk scorecard is HIGH"
            elif self.config.review.enabled and not self._has_clean_review(repo.name, issue_num):
                block_reason = "no clean independent review recorded for this issue"

        if block_reason:
            existing = self.gh.list_pr_issue_comments(repo.name, pr_num)
            if not any(str(c.get("body") or "").lstrip().startswith(AUTO_MERGE_BLOCKED_MARKER) for c in existing):
                self.gh.comment_pr(
                    repo.name,
                    pr_num,
                    f"{AUTO_MERGE_BLOCKED_MARKER} {block_reason}. Comment `LGTM` to merge manually.",
                )
                self.notifier.send(
                    "merge_refused",
                    title=f"Auto-merge paused: {repo.short_name}#{pr_num}",
                    message=f"{block_reason}. Comment LGTM to merge.",
                    url=str(pr.get("url") or ""),
                    repo=repo.name,
                    pr=pr_num,
                )
                return f"auto-merge-paused {repo.name}#{pr_num} ({block_reason})"
            return None

        self.gh.merge_pr(repo.name, pr_num, repo.merge_method, sha)
        self.gh.comment_pr(
            repo.name,
            pr_num,
            f"{BOT_PREFIX} Auto-merged (`{self.labels['auto_merge']}`: all safety gates passed).",
        )
        self._record_event(
            "pr_merged",
            repo=repo.name,
            issue=issue_num,
            pr=pr_num,
            merge_method=repo.merge_method,
            auto_merged=True,
        )
        self.notifier.send(
            "auto_merged",
            title=f"Auto-Merged: {repo.name}#{pr_num}",
            message=f"Issue #{issue_num} passed all gates and was squash-merged.",
            url=str(pr.get("url") or ""),
            repo=repo.name,
            issue=issue_num,
            pr=pr_num,
        )
        return f"auto-merged {repo.name}#{pr_num} (issue #{issue_num})"

    def _has_clean_review(self, repo_name: str, issue_num: int) -> bool:
        """Only the reviewer's own recorded verdict counts, never text the worker wrote in the PR."""
        for ev in reversed(self._events()):
            if (
                ev.get("event") == "reviewer_verdict"
                and ev.get("repo") == repo_name
                and ev.get("issue") == issue_num
            ):
                return str(ev.get("verdict") or "").lower() in {"clean", "skipped"}
        return False

    def _find_unanswered_lgtm(
        self,
        repo_name: str,
        pr_num: int,
        trusted: set[str] | str,
        latest_commit_dt: datetime,
    ) -> dict[str, Any] | None:
        allowed = {trusted} if isinstance(trusted, str) else trusted
        issue_comments = self.gh.list_pr_issue_comments(repo_name, pr_num)
        reviews = self.gh.list_pr_reviews(repo_name, pr_num)

        events: list[dict[str, Any]] = []
        for c in issue_comments:
            created = c.get("created_at")
            if not created:
                continue
            events.append(
                {
                    "id": int(c.get("id", 0)),
                    "author": ((c.get("user") or {}).get("login")) or "",
                    "body": c.get("body") or "",
                    "created_at": parse_iso(created),
                    "kind": "comment",
                }
            )
        for r in reviews:
            submitted = r.get("submitted_at")
            if not submitted:
                continue
            events.append(
                {
                    "id": int(r.get("id", 0)),
                    "author": ((r.get("user") or {}).get("login")) or "",
                    "body": r.get("body") or "",
                    "created_at": parse_iso(submitted),
                    "kind": "review",
                }
            )

        events.sort(key=lambda e: (e["created_at"], e["id"]))

        latest_lgtm: dict[str, Any] | None = None
        for ev in events:
            if ev["author"] in allowed and is_lgtm(ev["body"]):
                if ev["created_at"] >= latest_commit_dt:
                    latest_lgtm = dict(ev, sticky=False)
                else:
                    # Sticky LGTM: valid if only an auto-heal rebase happened after LGTM
                    # and no non-LGTM human feedback arrived since.
                    later = [
                        x for x in events if (x["created_at"], x["id"]) > (ev["created_at"], ev["id"])
                    ]
                    had_auto_rebase = any(
                        str(x["body"]).lstrip().startswith(AUTO_HEAL_MARKER)
                        and "conflict" in str(x["body"]).lower()
                        for x in later
                    )
                    had_human_feedback = any(
                        x["author"] in allowed
                        and not is_bot_comment(x["body"])
                        and not is_lgtm(x["body"])
                        for x in later
                    )
                    if had_auto_rebase and not had_human_feedback:
                        latest_lgtm = dict(ev, sticky=True)

        if latest_lgtm is None:
            return None

        # Check if dispatcher already responded with a merge refusal after that LGTM.
        for ev in events:
            if (ev["created_at"], ev["id"]) <= (latest_lgtm["created_at"], latest_lgtm["id"]):
                continue
            body = ev["body"].lstrip()
            if body.startswith(f"{BOT_PREFIX} Not merging") or body.startswith(
                f"{BOT_PREFIX} CI still hasn't finished"
            ):
                return None

        return latest_lgtm

    @staticmethod
    def _matching_protected_paths(repo: RepoConfig, pr_files: list[str]) -> list[Any]:
        matched = []
        for rule in repo.protected_paths:
            prefix = rule.path_prefix.lstrip("/")
            if any(f.startswith(prefix) for f in pr_files):
                matched.append(rule)
        return matched

    # ------------------------------------------------------------------
    # 3. Clean up merged/closed PRs across ALL factory labels + post-merge hooks
    # ------------------------------------------------------------------
    def _cleanup_finished_prs(
        self, repo: RepoConfig, in_progress_count: int
    ) -> tuple[list[str], int]:
        actions: list[str] = []
        seen_issues: dict[int, dict[str, Any]] = {}
        for key in ("pr_open", "in_progress", "blocked"):
            for issue in self.gh.list_issues(repo.name, self.labels[key], state="all"):
                seen_issues.setdefault(int(issue["number"]), issue)

        for num, issue in sorted(seen_issues.items()):
            branch = branch_for_issue(num)
            all_prs = self.gh.list_prs(repo.name, state="all", head=branch)
            if not all_prs:
                continue
            if any(str(p.get("state") or "").upper() == "OPEN" for p in all_prs):
                continue

            pr = all_prs[0]
            pr_num = int(pr["number"])
            pr_state = str(pr.get("state") or "").upper()
            pr_base = str(pr.get("baseRefName") or repo.base_branch)
            was_merged = pr_state == "MERGED" or bool(pr.get("mergedAt"))
            issue_labels = _label_names(issue)
            if self.labels["in_progress"] in issue_labels:
                in_progress_count = max(0, in_progress_count - 1)

            child_prs = self.gh.list_prs(repo.name, state="open", base=branch)
            still_referenced = False
            if was_merged:
                for child in child_prs:
                    child_pr_num = int(child["number"])
                    child_head = str(child.get("headRefName") or "")
                    self.gh.edit_pr_base(repo.name, child_pr_num, pr_base)
                    actions.append(
                        f"retargeted {repo.name}#{child_pr_num} base {branch} -> {pr_base}"
                    )
                    child_issue = _issue_num_from_branch(child_head)
                    if (
                        child_issue is not None
                        and repo.merge_method in {"squash", "rebase"}
                        and in_progress_count < self.config.max_workers
                    ):
                        in_progress_count = self._wake_child_for_rebase(
                            repo,
                            child_issue,
                            child_pr_num,
                            old_base=branch,
                            new_base=pr_base,
                            in_progress_count=in_progress_count,
                            actions=actions,
                        )
            else:
                still_referenced = bool(child_prs)

            if not still_referenced:
                self.gh.delete_remote_branch(repo.name, branch)

            self._remove_local_worktree(repo, num, branch)

            removable = [
                lbl
                for key in ("pr_open", "in_progress", "blocked", "auto_merge", "urgent")
                if (lbl := self.labels.get(key)) and lbl in issue_labels
            ]
            if removable:
                self.gh.edit_issue_labels(repo.name, num, remove=removable)

            if was_merged and str(issue.get("state") or "").upper() == "OPEN":
                self.gh.close_issue(
                    repo.name,
                    num,
                    f"{BOT_PREFIX} Merged in #{pr_num} into `{pr_base}`.",
                )

            if was_merged:
                already_recorded = any(
                    ev.get("event") == "pr_merged"
                    and ev.get("repo") == repo.name
                    and ev.get("issue") == num
                    for ev in self._events()
                )
                if not already_recorded:
                    self._record_event(
                        "pr_merged",
                        repo=repo.name,
                        issue=num,
                        pr=pr_num,
                        merge_method="manual",
                        auto_merged=False,
                        manual=True,
                    )

            if was_merged and repo.post_merge_hooks:
                actions.extend(self._run_post_merge_hooks(repo, num, pr))

            archived = self.driver.archive_issue_threads(repo, num)
            if archived:
                actions.append(f"archived-threads {repo.name}#{num} ({len(archived)})")

            actions.append(f"cleaned {repo.name}#{num} (PR #{pr_num} {pr_state.lower()})")

        return actions, in_progress_count

    def _run_post_merge_hooks(
        self, repo: RepoConfig, issue_num: int, pr: dict[str, Any]
    ) -> list[str]:
        actions: list[str] = []
        pr_num = int(pr["number"])
        pr_base = str(pr.get("baseRefName") or repo.base_branch)
        merge_commit = pr.get("mergeCommit") or {}
        sha = str(merge_commit.get("oid") or "") if isinstance(merge_commit, dict) else ""
        ctx = {
            "repo": repo.name,
            "short_repo": repo.short_name,
            "issue": str(issue_num),
            "pr": str(pr_num),
            "pr_title": str(pr.get("title") or f"PR #{pr_num}"),
            "pr_url": str(pr.get("url") or f"https://github.com/{repo.name}/pull/{pr_num}"),
            "base": pr_base,
            "sha": sha or pr_base,
            "short_sha": (sha[:10] if sha else pr_base),
        }

        for hook in repo.post_merge_hooks:
            if hook.kind == "issue" and hook.target_repo:
                title = _safe_format(hook.title, ctx)
                body = _safe_format(hook.body, ctx)
                # Dedupe against open issues with the same exact title in target_repo.
                existing_titles: set[str] = set()
                for lbl in hook.labels[:1]:
                    for iss in self.gh.list_issues(hook.target_repo, lbl, state="open"):
                        existing_titles.add(str(iss.get("title") or "").strip())
                if title.strip() in existing_titles:
                    actions.append(f"post-merge-skip-dup {hook.target_repo} ({title})")
                    continue
                url = self.gh.create_issue(hook.target_repo, title=title, body=body, labels=hook.labels)
                actions.append(f"post-merge-issue {hook.target_repo} -> {url}")
            elif hook.kind == "command" and hook.command:
                cmd = _safe_format(hook.command, ctx)
                env = dict(os.environ)
                env.update(
                    {
                        "FACTORY_REPO": repo.name,
                        "FACTORY_ISSUE": str(issue_num),
                        "FACTORY_PR": str(pr_num),
                        "FACTORY_SHA": sha,
                        "FACTORY_BASE": pr_base,
                    }
                )
                cwd = str(repo.local_clone) if (repo.local_clone and repo.local_clone.exists()) else None
                res = subprocess.run(cmd, shell=True, cwd=cwd, env=env, capture_output=True, text=True, check=False)
                actions.append(f"post-merge-cmd rc={res.returncode} ({cmd[:60]})")
        return actions

    def _wake_child_for_rebase(
        self,
        repo: RepoConfig,
        child_issue: int,
        child_pr: int,
        old_base: str,
        new_base: str,
        in_progress_count: int,
        actions: list[str],
    ) -> int:
        msg = (
            f"Follow the Stacked PR rebase section of {self.factory_dir}/prompts/worker.md.\n"
            f"REPO={repo.name} ISSUE={child_issue} PR={child_pr} "
            f"OLD_BASE={old_base} START={new_base} FACTORY={self.factory_dir}\n"
            f"The parent PR on `{old_base}` was {repo.merge_method}-merged into `{new_base}` "
            f"and this PR has been retargeted onto `{new_base}`. Rebase cleanly onto `origin/{new_base}`, "
            f"verify preflight/CI, and settle when ready."
        )
        ref = self._transition_and_wake(
            repo,
            child_issue,
            new_base,
            msg,
            self.config.worker_model,
            current_labels={self.labels["pr_open"]},
            add_labels=[self.labels["in_progress"]],
            remove_labels=[self.labels["pr_open"]],
        )
        actions.append(f"rebase-woke {repo.name}#{child_issue} -> {ref}")
        return in_progress_count + 1

    def _remove_local_worktree(self, repo: RepoConfig, issue_num: int, branch: str) -> None:
        if not repo.local_clone or not repo.local_clone.exists():
            return
        res = subprocess.run(
            ["git", "-C", str(repo.local_clone), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
        )
        target_paths: list[Path] = []
        if res.returncode == 0:
            current_wt: Path | None = None
            for line in res.stdout.splitlines():
                if line.startswith("worktree "):
                    current_wt = Path(line[len("worktree ") :].strip())
                elif line.startswith("branch ") and current_wt is not None:
                    ref = line[len("branch ") :].strip()
                    if ref == f"refs/heads/{branch}":
                        target_paths.append(current_wt)
        managed_wt = worktree_path_for(self.driver.state_dir, repo, issue_num)
        if managed_wt.exists() and managed_wt not in target_paths:
            target_paths.append(managed_wt)

        for wt_path in target_paths:
            subprocess.run(
                ["git", "-C", str(repo.local_clone), "worktree", "remove", "--force", str(wt_path)],
                capture_output=True,
                text=True,
                check=False,
            )

    # ------------------------------------------------------------------
    # 4. Sweep stuck workers
    # ------------------------------------------------------------------
    def _sweep_stuck_workers(
        self, repo: RepoConfig, in_progress_count: int
    ) -> tuple[list[str], int]:
        actions: list[str] = []
        in_prog = self.gh.list_issues(repo.name, self.labels["in_progress"], state="open")
        cutoff = self.now_fn() - timedelta(hours=self.config.stuck_timeout_hours)

        for issue in in_prog:
            num = int(issue["number"])
            labeled_at = self._last_label_time(repo.name, num, self.labels["in_progress"])
            if labeled_at is None or labeled_at > cutoff:
                continue

            hours = int(self.config.stuck_timeout_hours)
            self.gh.comment_issue(
                repo.name,
                num,
                f"{BOT_PREFIX} Worker timed out after {hours} hours. Reply on this issue to resume (or comment `/escalate`).",
            )
            self.gh.edit_issue_labels(
                repo.name,
                num,
                add=[self.labels["blocked"]],
                remove=[self.labels["in_progress"]],
            )
            self._record_event("worker_timed_out", repo=repo.name, issue=num)
            self._record_event("issue_blocked", repo=repo.name, issue=num, reason="timeout")
            in_progress_count = max(0, in_progress_count - 1)
            actions.append(f"timed-out {repo.name}#{num}")

        return actions, in_progress_count

    def _last_label_time(self, repo_name: str, issue_num: int, label_name: str) -> datetime | None:
        timeline = self.gh.list_issue_timeline(repo_name, issue_num)
        latest: datetime | None = None
        for ev in timeline:
            if ev.get("event") != "labeled":
                continue
            lbl = (ev.get("label") or {}).get("name")
            if lbl != label_name:
                continue
            created = ev.get("created_at")
            if not created:
                continue
            dt = parse_iso(created)
            if latest is None or dt > latest:
                latest = dt
        return latest

    # ------------------------------------------------------------------
    # 5. Unblock answered issues
    # ------------------------------------------------------------------
    @staticmethod
    def _trusted_authors(repo: RepoConfig, owner: str) -> set[str]:
        return {owner, *repo.allowed_authors}

    def _unblock_answered(
        self, repo: RepoConfig, owner: str, in_progress_count: int
    ) -> tuple[list[str], int]:
        actions: list[str] = []
        trusted = self._trusted_authors(repo, owner)
        author_filter = None if repo.allowed_authors else owner
        blocked = self.gh.list_issues(
            repo.name, self.labels["blocked"], state="open", author=author_filter
        )
        for issue in sorted(blocked, key=lambda i: int(i["number"])):
            issue_author = ((issue.get("author") or {}).get("login")) or owner
            if repo.allowed_authors and issue_author not in trusted:
                continue
            num = int(issue["number"])
            try:
                answers, pr, question = self._unrouted_answers(repo.name, num, trusted)
            except Exception as exc:  # noqa: BLE001 - one unreadable issue must not stall the others
                print(f"warning: skipping unblock check for {repo.name}#{num}: {exc}", file=sys.stderr)
                continue
            if not answers:
                if question is not None:
                    self._notify_question(repo.name, num, question)
                continue
            if in_progress_count >= self.config.max_workers:
                continue

            start_branch = (
                str(pr.get("baseRefName") or repo.base_branch)
                if pr is not None
                else self._resolve_start_branch(repo, issue, notify_missing=False)
            )
            if not start_branch:
                continue

            model = self._model_for_issue(issue)
            self.gh.edit_issue_labels(
                repo.name,
                num,
                add=[self.labels["in_progress"]],
                remove=[self.labels["blocked"]],
            )
            answer_links = "\n".join(f"- {a['url']}" for a in answers)
            msg = (
                f"The author replied to your question. Read their reply and carry on "
                f"following {self.factory_dir}/prompts/worker.md from where you stopped. If the reply "
                f"includes review feedback, handle it as the Review Feedback section describes.\n"
                f"REPO={repo.name} ISSUE={num} START={start_branch} FACTORY={self.factory_dir}\n"
                f"Reply:\n{answer_links}"
                + self._open_feedback_note(repo.name, num)
            )
            try:
                ref = self._wake_worker(repo, num, start_branch, msg, model)
            except Exception:
                self.gh.edit_issue_labels(
                    repo.name,
                    num,
                    add=[self.labels["blocked"]],
                    remove=[self.labels["in_progress"]],
                )
                raise
            in_progress_count += 1
            self._mark_routed(repo.name, num, answers)
            self._record_event("issue_unblocked", repo=repo.name, issue=num)
            actions.append(f"unblocked {repo.name}#{num} -> {ref}")

        return actions, in_progress_count

    def _unrouted_answers(
        self, repo_name: str, issue_num: int, trusted: set[str]
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dict[str, Any] | None]:
        """Owner replies posted after the factory's latest 🏭 comment (its question), wherever they are:
        issue comments, PR conversation, inline comments or review bodies.
        Returns (answers, open PR, question as {kind, comment})."""
        items: list[tuple[str, dict[str, Any], str]] = [
            ("comment", c, str(c.get("created_at") or "")) for c in self.gh.list_issue_comments(repo_name, issue_num)
        ]
        open_prs = self.gh.list_prs(repo_name, state="open", head=branch_for_issue(issue_num))
        pr = open_prs[0] if open_prs else None
        if pr is not None:
            pr_num = int(pr["number"])
            items += [("comment", c, str(c.get("created_at") or "")) for c in self.gh.list_pr_issue_comments(repo_name, pr_num)]
            items += [
                ("review_comment", c, str(c.get("created_at") or ""))
                for c in self.gh.list_pr_review_comments(repo_name, pr_num)
            ]
            items += [("review", r, str(r.get("submitted_at") or "")) for r in self.gh.list_pr_reviews(repo_name, pr_num)]
        dated = [(kind, c, parse_iso(ts)) for kind, c, ts in items if ts]
        bot_items = [(ts, kind, c) for kind, c, ts in dated if is_bot_comment(c.get("body"))]
        latest = max(bot_items, key=lambda x: x[0]) if bot_items else None
        question_at = latest[0] if latest else None
        question = {"kind": latest[1], "comment": latest[2]} if latest else None
        answers = []
        for kind, c, ts in sorted(dated, key=lambda x: x[2]):
            body = (c.get("body") or "").strip()
            if (
                (question_at is not None and ts <= question_at)
                or not body
                or (((c.get("user") or {}).get("login")) or "") not in trusted
                or is_bot_comment(body)
                or parse_slash_command(body) is not None
                or self._already_routed(repo_name, kind, c)
            ):
                continue
            url = str(c.get("html_url") or f"{kind}:{c.get('id')}")
            answers.append({"url": url, "kind": kind, "id": int(c.get("id", 0))})
        return answers, pr, question

    def _notify_question(self, repo_name: str, issue_num: int, question: dict[str, Any]) -> None:
        """Tell the human once per question: the factory posts as them, so GitHub never notifies them."""
        c = question["comment"]
        body = str(c.get("body") or "").lstrip()
        if body.startswith(SLASH_HANDLED_MARKER):
            return  # The human paused it themselves.
        created = str(c.get("created_at") or c.get("submitted_at") or "")
        if not created or self.now_fn() - parse_iso(created) > QUESTION_NOTIFY_WINDOW:
            return  # Old questions predate notifications; don't flood the human with them.
        key = (repo_name, question["kind"], int(c.get("id", 0)))
        if self._notified is None:
            self._notified = {
                (str(ev.get("repo")), str(ev.get("kind")), int(ev.get("comment_id") or 0))
                for ev in self._events()
                if ev.get("event") == "question_notified"
            }
        if key in self._notified:
            return
        lines = body.removeprefix(BOT_PREFIX.strip()).strip().splitlines()
        delivered = self.notifier.send(
            "blocked",
            title=f"Needs you: {repo_name.split('/')[-1]}#{issue_num}",
            message=lines[0][:200] if lines else "A worker has a question.",
            url=str(c.get("html_url") or ""),
            repo=repo_name,
            issue=issue_num,
        )
        if not delivered and self.notifier.wants("blocked"):
            return  # Transient failure: try again next pass.
        self._notified.add(key)
        self._record_event("question_notified", repo=repo_name, issue=issue_num, kind=key[1], comment_id=key[2])

    def _open_feedback_note(self, repo_name: str, issue_num: int) -> str:
        """Links from the issue's last feedback round if that round never finished, so a resumed worker sees them."""
        last_round: dict[str, Any] | None = None
        finished = False
        for ev in self._events():
            if ev.get("repo") != repo_name or ev.get("issue") != issue_num:
                continue
            if ev.get("event") == "review_feedback_routed":
                last_round, finished = ev, False
            elif ev.get("event") in {"pr_opened", "pr_updated"} and last_round is not None:
                finished = True
        if last_round is None or finished or not last_round.get("urls"):
            return ""
        links = "\n".join(f"- {u}" for u in last_round["urls"])
        return f"\nReview comments from the last round, still yours to answer if they have no 🏭 reply:\n{links}"

    @staticmethod
    def _owner_replies_after_bot(
        comments: list[dict[str, Any]], trusted_authors: set[str] | str
    ) -> list[dict[str, Any]]:
        allowed = {trusted_authors} if isinstance(trusted_authors, str) else trusted_authors
        ordered = sorted(comments, key=lambda c: int(c.get("id", 0)))
        last_bot_idx = -1
        for idx, c in enumerate(ordered):
            if is_bot_comment(c.get("body")):
                last_bot_idx = idx
        return [
            c
            for c in ordered[last_bot_idx + 1 :]
            if (((c.get("user") or {}).get("login")) or "") in allowed
            and not is_bot_comment(c.get("body") or "")
            and parse_slash_command(c.get("body") or "") is None
        ]

    def _resolve_start_for_existing(self, repo: RepoConfig, issue: dict[str, Any]) -> str | None:
        num = int(issue["number"])
        open_prs = self.gh.list_prs(repo.name, state="open", head=branch_for_issue(num))
        if open_prs:
            return str(open_prs[0].get("baseRefName") or repo.base_branch)
        return self._resolve_start_branch(repo, issue, notify_missing=False)

    # ------------------------------------------------------------------
    # 6. Route PR review feedback (respects allowed_authors!)
    # ------------------------------------------------------------------
    def _route_review_feedback(
        self, repo: RepoConfig, owner: str, in_progress_count: int
    ) -> tuple[list[str], int]:
        actions: list[str] = []
        trusted = self._trusted_authors(repo, owner)
        pr_open_issues = self.gh.list_issues(repo.name, self.labels["pr_open"], state="open")
        for issue in sorted(pr_open_issues, key=lambda i: int(i["number"])):
            if in_progress_count >= self.config.max_workers:
                break
            num = int(issue["number"])
            open_prs = self.gh.list_prs(repo.name, state="open", head=branch_for_issue(num))
            if not open_prs:
                continue
            pr = open_prs[0]
            pr_num = int(pr["number"])
            pr_base = str(pr.get("baseRefName") or repo.base_branch)

            unhandled = self._find_unhandled_review_feedback(repo.name, pr_num, trusted)
            if not unhandled:
                continue

            model = self._model_for_issue(issue)
            self.gh.edit_issue_labels(
                repo.name,
                num,
                add=[self.labels["in_progress"]],
                remove=[self.labels["pr_open"]],
            )
            links_block = "\n".join(f"- {item['url']}" for item in unhandled)
            msg = (
                f"Follow the Review feedback section of {self.factory_dir}/prompts/worker.md.\n"
                f"REPO={repo.name} ISSUE={num} PR={pr_num} START={pr_base} FACTORY={self.factory_dir}\n"
                f"Comments:\n{links_block}"
            )
            try:
                ref = self._wake_worker(repo, num, pr_base, msg, model)
            except Exception:
                self.gh.edit_issue_labels(
                    repo.name,
                    num,
                    add=[self.labels["pr_open"]],
                    remove=[self.labels["in_progress"]],
                )
                raise
            in_progress_count += 1
            self._mark_routed(repo.name, num, unhandled)
            self._record_event(
                "review_feedback_routed",
                repo=repo.name,
                issue=num,
                pr=pr_num,
                comment_count=len(unhandled),
                urls=[item["url"] for item in unhandled],
            )
            actions.append(f"feedback {repo.name}#{num} (PR #{pr_num}, {len(unhandled)} comments) -> {ref}")

        return actions, in_progress_count

    def _find_unhandled_review_feedback(
        self, repo_name: str, pr_num: int, trusted: set[str] | str
    ) -> list[dict[str, Any]]:
        """Owner comments with no 🏭 reply that were never routed, as {url, kind, id}."""
        allowed = {trusted} if isinstance(trusted, str) else trusted
        unhandled: list[dict[str, Any]] = []

        inline = sorted(
            self.gh.list_pr_review_comments(repo_name, pr_num),
            key=lambda c: int(c.get("id", 0)),
        )
        threads: dict[int, list[dict[str, Any]]] = {}
        for c in inline:
            root_id = int(c.get("in_reply_to_id") or c.get("id", 0))
            threads.setdefault(root_id, []).append(c)

        for thread_comments in threads.values():
            last_bot_idx = -1
            for idx, c in enumerate(thread_comments):
                if is_bot_comment(c.get("body")):
                    last_bot_idx = idx
            for c in thread_comments[last_bot_idx + 1 :]:
                author = ((c.get("user") or {}).get("login")) or ""
                body = c.get("body") or ""
                if (
                    author in allowed
                    and not is_bot_comment(body)
                    and not is_lgtm(body)
                    and parse_slash_command(body) is None
                    and not self._already_routed(repo_name, "review_comment", c)
                ):
                    url = c.get("html_url") or f"inline:{c.get('id')}"
                    unhandled.append({"url": str(url), "kind": "review_comment", "id": int(c.get("id", 0))})

        general = sorted(
            self.gh.list_pr_issue_comments(repo_name, pr_num),
            key=lambda c: int(c.get("id", 0)),
        )
        reviews = sorted(
            self.gh.list_pr_reviews(repo_name, pr_num),
            key=lambda r: int(r.get("id", 0)),
        )

        bot_general = [c for c in general if is_bot_comment(c.get("body"))]

        def _is_linked_by_later_bot(url: str, created_dt: datetime) -> bool:
            if not url:
                return False
            for bc in bot_general:
                bc_created = bc.get("created_at")
                if not bc_created:
                    continue
                if parse_iso(bc_created) >= created_dt and url in (bc.get("body") or ""):
                    return True
            return False

        for r in reviews:
            author = ((r.get("user") or {}).get("login")) or ""
            body = (r.get("body") or "").strip()
            submitted = r.get("submitted_at")
            if (
                not body
                or author not in allowed
                or is_bot_comment(body)
                or is_lgtm(body)
                or parse_slash_command(body) is not None
                or not submitted
            ):
                continue
            url = str(r.get("html_url") or "")
            if not _is_linked_by_later_bot(url, parse_iso(submitted)) and not self._already_routed(
                repo_name, "review", r
            ):
                unhandled.append({"url": url or f"review:{r.get('id')}", "kind": "review", "id": int(r.get("id", 0))})

        for c in general:
            author = ((c.get("user") or {}).get("login")) or ""
            body = (c.get("body") or "").strip()
            created = c.get("created_at")
            if (
                not body
                or author not in allowed
                or is_bot_comment(body)
                or is_lgtm(body)
                or parse_slash_command(body) is not None
                or not created
            ):
                continue
            url = str(c.get("html_url") or "")
            if not _is_linked_by_later_bot(url, parse_iso(created)) and not self._already_routed(
                repo_name, "comment", c
            ):
                unhandled.append({"url": url or f"comment:{c.get('id')}", "kind": "comment", "id": int(c.get("id", 0))})

        return unhandled

    # ------------------------------------------------------------------
    # 7. Fair-Share Round-Robin + Urgent Priority Lane Pickup
    # ------------------------------------------------------------------
    def _pickup_new_issues_fair_share(
        self, owner: str, in_progress_count: int
    ) -> tuple[list[str], int]:
        actions: list[str] = []
        if in_progress_count >= self.config.max_workers:
            return actions, in_progress_count

        urgent_label = self.labels.get("urgent", "factory:urgent")
        urgent_buckets: list[list[tuple[RepoConfig, dict[str, Any]]]] = []
        normal_buckets: list[list[tuple[RepoConfig, dict[str, Any]]]] = []

        for repo in self.repos:
            trusted = self._trusted_authors(repo, owner)
            author_filter = None if repo.allowed_authors else owner
            candidates = self.gh.list_issues(
                repo.name, self.labels["queue"], state="open", author=author_filter
            )
            repo_urgent: list[tuple[RepoConfig, dict[str, Any]]] = []
            repo_normal: list[tuple[RepoConfig, dict[str, Any]]] = []
            for issue in sorted(candidates, key=lambda i: int(i["number"])):
                issue_author = ((issue.get("author") or {}).get("login")) or ""
                if repo.allowed_authors and issue_author not in trusted:
                    continue
                if urgent_label in _label_names(issue):
                    repo_urgent.append((repo, issue))
                else:
                    repo_normal.append((repo, issue))
            if repo_urgent:
                urgent_buckets.append(repo_urgent)
            if repo_normal:
                normal_buckets.append(repo_normal)

        ordered_queue = _interleave_round_robin(urgent_buckets) + _interleave_round_robin(normal_buckets)

        for repo, issue in ordered_queue:
            if in_progress_count >= self.config.max_workers:
                break
            claimed_actions, in_progress_count = self._claim_single_issue(repo, issue, in_progress_count)
            actions.extend(claimed_actions)

        return actions, in_progress_count

    def _claim_single_issue(
        self, repo: RepoConfig, issue: dict[str, Any], in_progress_count: int
    ) -> tuple[list[str], int]:
        actions: list[str] = []
        num = int(issue["number"])

        api_issue = self.gh.get_issue_api(repo.name, num)
        sub_total = int(((api_issue.get("sub_issues_summary") or {}).get("total")) or 0)
        if sub_total > 0:
            self.gh.comment_issue(
                repo.name,
                num,
                f"{BOT_PREFIX} Parent issues aren't worked. Label its sub-issues instead.",
            )
            self.gh.edit_issue_labels(repo.name, num, remove=[self.labels["queue"]])
            actions.append(f"skipped-parent {repo.name}#{num}")
            return actions, in_progress_count

        start_branch = self._resolve_start_branch(repo, issue, notify_missing=True)
        if not start_branch:
            return actions, in_progress_count

        model = self._model_for_issue(issue)
        self.gh.edit_issue_labels(
            repo.name,
            num,
            add=[self.labels["in_progress"]],
            remove=[self.labels["queue"], self.labels["blocked"]],
        )
        msg = (
            f"Follow {self.factory_dir}/prompts/worker.md.\n"
            f"REPO={repo.name} ISSUE={num} START={start_branch} FACTORY={self.factory_dir}"
        )
        try:
            ref = self._wake_worker(repo, num, start_branch, msg, model)
        except Exception:
            self.gh.edit_issue_labels(
                repo.name,
                num,
                add=[self.labels["queue"]],
                remove=[self.labels["in_progress"]],
            )
            raise

        in_progress_count += 1
        self._record_event(
            "issue_claimed",
            repo=repo.name,
            issue=num,
            start_branch=start_branch,
            model=model.model,
            provider=model.provider,
            urgent=self.labels.get("urgent", "factory:urgent") in _label_names(issue),
            auto_merge=self.labels.get("auto_merge", "factory:auto-merge") in _label_names(issue),
        )
        self._react(repo.name, "issue", num, "eyes")
        actions.append(f"claimed {repo.name}#{num} (base={start_branch}, model={model.model}) -> {ref}")
        return actions, in_progress_count

    def _resolve_start_branch(
        self, repo: RepoConfig, issue: dict[str, Any], notify_missing: bool
    ) -> str | None:
        num = int(issue["number"])
        blockers = self.gh.list_blocked_by(repo.name, num)
        open_blockers = [b for b in blockers if str(b.get("state") or "").lower() == "open"]

        if not open_blockers:
            custom_base = extract_base_branch(issue.get("body"))
            target = custom_base or repo.base_branch
            if custom_base and not self.gh.branch_exists(repo.name, custom_base):
                if notify_missing:
                    self.gh.comment_issue(
                        repo.name,
                        num,
                        f"{BOT_PREFIX} Branch `{custom_base}` doesn't exist. Fix the `Base:` line and reply here to resume.",
                    )
                    self.gh.edit_issue_labels(
                        repo.name,
                        num,
                        add=[self.labels["blocked"]],
                        remove=[self.labels["queue"]],
                    )
                return None
            return target

        if len(open_blockers) == 1:
            blocker = open_blockers[0]
            blocker_num = int(blocker["number"])
            blocker_labels = _label_names(blocker)
            if self.labels["pr_open"] in blocker_labels:
                blocker_branch = branch_for_issue(blocker_num)
                if self.gh.list_prs(repo.name, state="open", head=blocker_branch):
                    return blocker_branch
        return None

    def _model_for_issue(self, issue: dict[str, Any]) -> ModelConfig:
        if self.labels["complex"] in _label_names(issue):
            return self.config.worker_complex_model
        return self.config.worker_model

    def _transition_and_wake(
        self,
        repo: RepoConfig,
        issue_num: int,
        start_branch: str,
        prompt: str,
        model: ModelConfig,
        current_labels: set[str],
        add_labels: list[str],
        remove_labels: list[str],
        force_fresh_if_model_differs: bool = False,
    ) -> str:
        """Apply label edits before waking a worker and roll back the exact diff if wake fails."""
        actual_add = [lbl for lbl in add_labels if lbl not in current_labels]
        actual_remove = [lbl for lbl in remove_labels if lbl in current_labels]
        if actual_add or actual_remove:
            self.gh.edit_issue_labels(
                repo.name, issue_num, add=actual_add or None, remove=actual_remove or None
            )
        try:
            return self._wake_worker(
                repo,
                issue_num,
                start_branch,
                prompt,
                model,
                force_fresh_if_model_differs=force_fresh_if_model_differs,
            )
        except Exception:
            if actual_add or actual_remove:
                self.gh.edit_issue_labels(
                    repo.name, issue_num, add=actual_remove or None, remove=actual_add or None
                )
            raise

    def _wake_worker(
        self,
        repo: RepoConfig,
        issue_num: int,
        start_branch: str,
        prompt: str,
        model: ModelConfig,
        force_fresh_if_model_differs: bool = False,
    ) -> str:
        title = worker_title(repo.name, issue_num)
        existing = self.driver.find_worker(repo, title)
        if existing:
            if force_fresh_if_model_differs:
                status = self._get_worker_status(repo, title)
                if status and status.model and status.model != model.model:
                    self.driver.archive_issue_threads(repo, issue_num)
                    existing = None
        if existing:
            return self.driver.send_to_worker(repo, existing, prompt, model)
        return self.driver.launch_worker(
            repo=repo,
            issue_num=issue_num,
            start_branch=start_branch,
            branch_name=branch_for_issue(issue_num),
            title=title,
            prompt=prompt,
            model=model,
        )


def _interleave_round_robin(
    buckets: list[list[tuple[RepoConfig, dict[str, Any]]]]
) -> list[tuple[RepoConfig, dict[str, Any]]]:
    out: list[tuple[RepoConfig, dict[str, Any]]] = []
    max_len = max((len(b) for b in buckets), default=0)
    for idx in range(max_len):
        for bucket in buckets:
            if idx < len(bucket):
                out.append(bucket[idx])
    return out


def _safe_format(template: str, ctx: dict[str, str]) -> str:
    result = template
    for key, val in ctx.items():
        result = result.replace("{" + key + "}", val)
    return result
