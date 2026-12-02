"""Zero-token deterministic dispatcher.

Executes the 6-step orchestration pass across all configured repos:
  1. Merge LGTM-approved PRs (respecting chains, protected paths, branch protection, CI)
  2. Clean up merged/closed PRs (retarget stacked children + wake for rebase if needed,
     delete remote branch, remove local worktree, close issue)
  3. Sweep stuck workers (> stuck_timeout_hours in factory:in-progress)
  4. Unblock answered factory:blocked issues
  5. Route unhandled PR review feedback back to workers
  6. Pick up new factory-labeled issues (with sub-issue & blocked_by chain support)
"""

from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .config import FactoryConfig, ModelConfig, RepoConfig, factory_root
from .drivers import BaseDriver, worktree_path_for
from .github import (
    BOT_PREFIX,
    GitHubClient,
    extract_base_branch,
    is_bot_comment,
    is_lgtm,
    parse_iso,
)
from .telemetry import TelemetryStore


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


class Dispatcher:
    def __init__(
        self,
        config: FactoryConfig,
        repos: list[RepoConfig],
        gh: GitHubClient,
        driver: BaseDriver,
        telemetry: TelemetryStore | None = None,
        now_fn: Callable[[], datetime] | None = None,
        factory_dir: Path | None = None,
    ) -> None:
        self.config = config
        self.repos = repos
        self.gh = gh
        self.driver = driver
        self.telemetry = telemetry or TelemetryStore()
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self.factory_dir = factory_dir or factory_root()
        self.labels = config.labels

    def run(self) -> list[str]:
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
            in_progress_count = self._run_step_with_count(
                actions,
                errors,
                f"{repo.name}:pickup",
                lambda r=repo, c=in_progress_count: self._pickup_new_issues(r, owner, c),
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

    # ------------------------------------------------------------------
    # 1. Merge approved PRs
    # ------------------------------------------------------------------
    def _merge_approved_prs(self, repo: RepoConfig, owner: str) -> list[str]:
        actions: list[str] = []
        pr_open_issues = self.gh.list_issues(repo.name, self.labels["pr_open"], state="open")
        for issue in pr_open_issues:
            num = int(issue["number"])
            branch = branch_for_issue(num)
            prs = self.gh.list_prs(repo.name, state="open", head=branch)
            if not prs:
                continue
            pr = self.gh.get_pr(repo.name, int(prs[0]["number"]))
            pr_num = int(pr["number"])
            sha, latest_commit_dt = _latest_commit_info(pr)
            if not sha or latest_commit_dt is None:
                continue

            approval = self._find_unanswered_lgtm(repo.name, pr_num, owner, latest_commit_dt)
            if approval is None:
                continue

            # Chain link waiting for parent PR below it to merge.
            if str(pr.get("baseRefName") or "").startswith("factory/issue-"):
                continue

            # Repo explicitly disables auto-merge on LGTM.
            if not repo.auto_merge_on_lgtm:
                self.gh.comment_pr(
                    repo.name,
                    pr_num,
                    f"{BOT_PREFIX} Not merging: auto_merge_on_lgtm is disabled for this repo. Please merge manually.",
                )
                actions.append(f"merge-blocked-policy {repo.name}#{pr_num}")
                continue

            # Protected path check.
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
                actions.append(f"merge-blocked-paths {repo.name}#{pr_num}")
                continue

            # Branch protection / required human approval check.
            if repo.require_human_approval and str(pr.get("reviewDecision") or "") != "APPROVED":
                self.gh.comment_pr(
                    repo.name,
                    pr_num,
                    f"{BOT_PREFIX} Not merging: repo config requires an approved GitHub review first. Comment LGTM again once approved.",
                )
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
                actions.append(f"merge-blocked-ci {repo.name}#{pr_num}")
                continue

            if mergeable == "CONFLICTING":
                self.gh.comment_pr(
                    repo.name,
                    pr_num,
                    f"{BOT_PREFIX} Not merging: PR has merge conflicts. Comment LGTM again once resolved.",
                )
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
                    actions.append(f"merge-ci-timeout {repo.name}#{pr_num}")
                continue

            self.gh.merge_pr(repo.name, pr_num, repo.merge_method, sha)
            self.gh.comment_pr(repo.name, pr_num, f"{BOT_PREFIX} Merged on your LGTM.")
            self.telemetry.record(
                "pr_merged",
                repo=repo.name,
                issue=num,
                pr=pr_num,
                merge_method=repo.merge_method,
            )
            actions.append(f"merged {repo.name}#{pr_num} (issue #{num})")

        return actions

    def _find_unanswered_lgtm(
        self,
        repo_name: str,
        pr_num: int,
        owner: str,
        latest_commit_dt: datetime,
    ) -> dict[str, Any] | None:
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
                }
            )

        events.sort(key=lambda e: (e["created_at"], e["id"]))

        latest_lgtm: dict[str, Any] | None = None
        for ev in events:
            if (
                ev["author"] == owner
                and is_lgtm(ev["body"])
                and ev["created_at"] >= latest_commit_dt
            ):
                latest_lgtm = ev

        if latest_lgtm is None:
            return None

        # Check if dispatcher already responded after that LGTM.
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
    # 2. Clean up merged/closed PRs & retarget/rebase stacked chains
    # ------------------------------------------------------------------
    def _cleanup_finished_prs(
        self, repo: RepoConfig, in_progress_count: int
    ) -> tuple[list[str], int]:
        actions: list[str] = []
        pr_open_issues = self.gh.list_issues(repo.name, self.labels["pr_open"], state="all")
        for issue in pr_open_issues:
            num = int(issue["number"])
            branch = branch_for_issue(num)
            all_prs = self.gh.list_prs(repo.name, state="all", head=branch)
            if not all_prs:
                continue
            # If any PR on this branch is still open, don't clean up yet.
            if any(str(p.get("state") or "").upper() == "OPEN" for p in all_prs):
                continue

            pr = all_prs[0]
            pr_num = int(pr["number"])
            pr_state = str(pr.get("state") or "").upper()
            pr_base = str(pr.get("baseRefName") or repo.base_branch)
            was_merged = pr_state == "MERGED" or bool(pr.get("mergedAt"))

            # Retarget stacked child PRs if merged.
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
                    # If parent was squash/rebase-merged, stacked child branches usually need
                    # `git rebase --onto origin/<pr_base> origin/<branch>` to avoid duplicate commits/conflicts.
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
            self.gh.edit_issue_labels(repo.name, num, remove=[self.labels["pr_open"]])

            if was_merged and str(issue.get("state") or "").upper() == "OPEN":
                self.gh.close_issue(
                    repo.name,
                    num,
                    f"{BOT_PREFIX} Merged in #{pr_num} into `{pr_base}`.",
                )

            archived = self.driver.archive_issue_threads(repo, num)
            if archived:
                actions.append(f"archived-threads {repo.name}#{num} ({len(archived)})")

            actions.append(f"cleaned {repo.name}#{num} (PR #{pr_num} {pr_state.lower()})")

        return actions, in_progress_count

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
        self.gh.edit_issue_labels(
            repo.name,
            child_issue,
            add=[self.labels["in_progress"]],
            remove=[self.labels["pr_open"]],
        )
        msg = (
            f"Follow the Stacked PR rebase section of {self.factory_dir}/prompts/worker.md.\n"
            f"REPO={repo.name} ISSUE={child_issue} PR={child_pr} "
            f"OLD_BASE={old_base} START={new_base} FACTORY={self.factory_dir}\n"
            f"The parent PR on `{old_base}` was {repo.merge_method}-merged into `{new_base}` "
            f"and this PR has been retargeted onto `{new_base}`. Rebase cleanly onto `origin/{new_base}`, "
            f"verify preflight/CI, and return to `{self.labels['pr_open']}`."
        )
        ref = self._wake_worker(repo, child_issue, new_base, msg, self.config.worker_model)
        actions.append(f"rebase-woke {repo.name}#{child_issue} -> {ref}")
        return in_progress_count + 1

    def _remove_local_worktree(self, repo: RepoConfig, issue_num: int, branch: str) -> None:
        if not repo.local_clone or not repo.local_clone.exists():
            return
        # Check git worktree list for any worktree on this branch.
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
    # 3. Sweep stuck workers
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
                f"{BOT_PREFIX} Worker timed out after {hours} hours. Reply on this issue to resume.",
            )
            self.gh.edit_issue_labels(
                repo.name,
                num,
                add=[self.labels["blocked"]],
                remove=[self.labels["in_progress"]],
            )
            self.telemetry.record("worker_timed_out", repo=repo.name, issue=num)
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
    # 4. Unblock answered issues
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
            if in_progress_count >= self.config.max_workers:
                break
            issue_author = ((issue.get("author") or {}).get("login")) or owner
            if repo.allowed_authors and issue_author not in trusted:
                continue
            num = int(issue["number"])
            comments = self.gh.list_issue_comments(repo.name, num)
            if not self._has_owner_reply_after_bot(comments, trusted):
                continue

            start_branch = self._resolve_start_for_existing(repo, issue)
            if not start_branch:
                continue

            model = self._model_for_issue(issue)
            self.gh.edit_issue_labels(
                repo.name,
                num,
                add=[self.labels["in_progress"]],
                remove=[self.labels["blocked"]],
            )
            msg = (
                f"The author replied on the issue. Read the new comments and carry on "
                f"following {self.factory_dir}/prompts/worker.md from where you stopped.\n"
                f"REPO={repo.name} ISSUE={num} START={start_branch} FACTORY={self.factory_dir}"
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
            self.telemetry.record("issue_unblocked", repo=repo.name, issue=num)
            actions.append(f"unblocked {repo.name}#{num} -> {ref}")

        return actions, in_progress_count

    @staticmethod
    def _has_owner_reply_after_bot(comments: list[dict[str, Any]], trusted_authors: set[str] | str) -> bool:
        allowed = {trusted_authors} if isinstance(trusted_authors, str) else trusted_authors
        ordered = sorted(comments, key=lambda c: int(c.get("id", 0)))
        last_bot_idx = -1
        for idx, c in enumerate(ordered):
            if is_bot_comment(c.get("body")):
                last_bot_idx = idx
        for c in ordered[last_bot_idx + 1 :]:
            author = ((c.get("user") or {}).get("login")) or ""
            if author in allowed and not is_bot_comment(c.get("body")):
                return True
        return False

    def _resolve_start_for_existing(self, repo: RepoConfig, issue: dict[str, Any]) -> str | None:
        num = int(issue["number"])
        open_prs = self.gh.list_prs(repo.name, state="open", head=branch_for_issue(num))
        if open_prs:
            return str(open_prs[0].get("baseRefName") or repo.base_branch)
        return self._resolve_start_branch(repo, issue, notify_missing=False)

    # ------------------------------------------------------------------
    # 5. Route PR review feedback
    # ------------------------------------------------------------------
    def _route_review_feedback(
        self, repo: RepoConfig, owner: str, in_progress_count: int
    ) -> tuple[list[str], int]:
        actions: list[str] = []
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

            unhandled = self._find_unhandled_review_feedback(repo.name, pr_num, owner)
            if not unhandled:
                continue

            model = self._model_for_issue(issue)
            self.gh.edit_issue_labels(
                repo.name,
                num,
                add=[self.labels["in_progress"]],
                remove=[self.labels["pr_open"]],
            )
            links_block = "\n".join(f"- {url}" for url in unhandled)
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
            self.telemetry.record(
                "review_feedback_routed",
                repo=repo.name,
                issue=num,
                pr=pr_num,
                comment_count=len(unhandled),
            )
            actions.append(f"feedback {repo.name}#{num} (PR #{pr_num}, {len(unhandled)} comments) -> {ref}")

        return actions, in_progress_count

    def _find_unhandled_review_feedback(
        self, repo_name: str, pr_num: int, owner: str
    ) -> list[str]:
        unhandled: list[str] = []

        # 1. Inline review comments grouped by thread root id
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
                if author == owner and not is_bot_comment(body) and not is_lgtm(body):
                    url = c.get("html_url") or f"inline:{c.get('id')}"
                    unhandled.append(str(url))

        # 2. Review summaries and general PR comments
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
            if not body or author != owner or is_bot_comment(body) or is_lgtm(body) or not submitted:
                continue
            url = str(r.get("html_url") or "")
            if not _is_linked_by_later_bot(url, parse_iso(submitted)):
                unhandled.append(url or f"review:{r.get('id')}")

        for c in general:
            author = ((c.get("user") or {}).get("login")) or ""
            body = (c.get("body") or "").strip()
            created = c.get("created_at")
            if not body or author != owner or is_bot_comment(body) or is_lgtm(body) or not created:
                continue
            url = str(c.get("html_url") or "")
            if not _is_linked_by_later_bot(url, parse_iso(created)):
                unhandled.append(url or f"comment:{c.get('id')}")

        return unhandled

    # ------------------------------------------------------------------
    # 6. Pick up new issues
    # ------------------------------------------------------------------
    def _pickup_new_issues(
        self, repo: RepoConfig, owner: str, in_progress_count: int
    ) -> tuple[list[str], int]:
        actions: list[str] = []
        trusted = self._trusted_authors(repo, owner)
        author_filter = None if repo.allowed_authors else owner
        candidates = self.gh.list_issues(
            repo.name, self.labels["queue"], state="open", author=author_filter
        )
        for issue in sorted(candidates, key=lambda i: int(i["number"])):
            if in_progress_count >= self.config.max_workers:
                break
            issue_author = ((issue.get("author") or {}).get("login")) or ""
            if repo.allowed_authors and issue_author not in trusted:
                continue
            num = int(issue["number"])

            # Skip parent issues (those with sub-issues).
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
                continue

            start_branch = self._resolve_start_branch(repo, issue, notify_missing=True)
            if not start_branch:
                continue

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
            self.telemetry.record(
                "issue_claimed",
                repo=repo.name,
                issue=num,
                start_branch=start_branch,
                model=model.model,
                provider=model.provider,
            )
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

    def _wake_worker(
        self,
        repo: RepoConfig,
        issue_num: int,
        start_branch: str,
        prompt: str,
        model: ModelConfig,
    ) -> str:
        title = worker_title(repo.name, issue_num)
        existing = self.driver.find_worker(repo, title)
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
