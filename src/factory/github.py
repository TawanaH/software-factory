"""GitHub CLI (`gh`) client wrapper for deterministic watcher & dispatcher operations."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime
from typing import Any

BOT_PREFIX = "🏭"

SLASH_COMMAND_ALIASES = {
    "rebase": "rebase",
    "escalate": "escalate",
    "opus": "escalate",
    "retry": "retry",
    "pause": "pause",
    "cancel": "cancel",
    "split": "split",
}

WATCH_GRAPHQL = """
query($owner: String!, $name: String!, $labels: [String!]) {
  repository(owner: $owner, name: $name) {
    issues(states: OPEN, first: 100, labels: $labels) {
      nodes {
        number
        title
        url
        createdAt
        updatedAt
        author { login }
        labels(first: 20) { nodes { name } }
      }
    }
    pullRequests(states: OPEN, first: 100, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number
        title
        url
        headRefName
        baseRefName
        updatedAt
        mergeable
        isDraft
        commits(last: 1) {
          nodes {
            commit {
              oid
              statusCheckRollup { state }
            }
          }
        }
      }
    }
  }
}
""".strip()

LIST_ISSUES_GRAPHQL = """
query($owner: String!, $name: String!, $label: String!, $states: [IssueState!]) {
  repository(owner: $owner, name: $name) {
    issues(states: $states, first: 100, labels: [$label], orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number
        title
        body
        author { login }
        labels(first: 20) { nodes { name } }
        url
        updatedAt
        state
      }
    }
  }
}
""".strip()


class GitHubError(RuntimeError):
    pass


def parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def is_bot_comment(body: str | None) -> bool:
    return (body or "").lstrip().startswith(BOT_PREFIX)


def is_lgtm(body: str | None) -> bool:
    if not body:
        return False
    cleaned = re.sub(r"[\s.!?,;:]+$", "", body.strip()).lower()
    # Any order of the four letters, so quick typos like "ltgm" or "lgmt" still approve.
    return len(cleaned) == 4 and sorted(cleaned) == sorted("lgtm")


def parse_slash_command(body: str | None) -> tuple[str, str] | None:
    """Parse a leading `/command [args]` from a human comment.

    Returns (canonical_command, arg_text) or None.
    """
    if not body or is_bot_comment(body):
        return None
    first_line = ""
    for line in body.splitlines():
        s = line.strip()
        if s:
            first_line = s
            break
    if not first_line.startswith("/"):
        return None
    m = re.match(r"^/([a-zA-Z0-9_-]+)(?:\s+(.*))?$", first_line)
    if not m:
        return None
    raw_cmd = m.group(1).lower()
    canonical = SLASH_COMMAND_ALIASES.get(raw_cmd)
    if not canonical:
        return None
    arg = (m.group(2) or "").strip()
    return canonical, arg


def extract_base_branch(issue_body: str | None) -> str | None:
    if not issue_body:
        return None
    for line in issue_body.splitlines():
        m = re.match(r"^\s*Base:\s*([A-Za-z0-9._/\-]+)\s*$", line)
        if m:
            return m.group(1)
    return None


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


class GitHubClient:
    def __init__(self, gh_bin: str = "gh") -> None:
        self.gh_bin = gh_bin

    def _run(self, args: list[str], check: bool = True) -> CommandResult:
        proc = subprocess.run(
            [self.gh_bin, *args],
            capture_output=True,
            text=True,
            check=False,
        )
        if check and proc.returncode != 0:
            raise GitHubError(
                f"gh {' '.join(args[:4])} failed ({proc.returncode}): {proc.stderr.strip()}"
            )
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)

    def _json(self, args: list[str]) -> Any:
        res = self._run(args)
        text = res.stdout.strip()
        if not text:
            return None
        return json.loads(text)

    def _paginate(self, path: str) -> list[dict[str, Any]]:
        """GET every page of a REST list. Without --slurp (gh >= 2.48), pages arrive as concatenated arrays."""
        text = self._run(["api", "--paginate", path]).stdout
        decoder = json.JSONDecoder()
        out: list[dict[str, Any]] = []
        pos = 0
        while True:
            while pos < len(text) and text[pos].isspace():
                pos += 1
            if pos == len(text):
                return out
            page, pos = decoder.raw_decode(text, pos)
            if not isinstance(page, list):
                raise ValueError(f"gh api {path} returned {type(page).__name__}, expected a list")
            out.extend(x for x in page if isinstance(x, dict))

    def get_owner(self) -> str:
        res = self._run(["api", "user", "--jq", ".login"])
        return res.stdout.strip()

    def get_repo_info(self, repo: str) -> dict[str, Any]:
        return self._json(["api", f"repos/{repo}"]) or {}

    def watch_snapshot(self, repo: str, labels: list[str]) -> dict[str, Any]:
        owner, name = repo.split("/", 1)
        args = [
            "api",
            "graphql",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={name}",
            "-f",
            f"query={WATCH_GRAPHQL}",
        ]
        for label in labels:
            args.extend(["-f", f"labels[]={label}"])
        return self._json(args) or {}

    def list_issues(
        self,
        repo: str,
        label: str,
        state: str = "open",
        author: str | None = None,
    ) -> list[dict[str, Any]]:
        owner, name = repo.split("/", 1)
        state_map = {
            "open": ["OPEN"],
            "closed": ["CLOSED"],
            "all": ["OPEN", "CLOSED"],
        }
        states = state_map.get(state.lower(), ["OPEN"])
        args = [
            "api",
            "graphql",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={name}",
            "-F",
            f"label={label}",
            "-f",
            f"query={LIST_ISSUES_GRAPHQL}",
        ]
        for st in states:
            args.extend(["-f", f"states[]={st}"])
        data = self._json(args) or {}
        nodes = ((((data.get("data") or {}).get("repository") or {}).get("issues") or {}).get("nodes")) or []
        out: list[dict[str, Any]] = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            login = ((node.get("author") or {}).get("login")) or ""
            if author and login != author:
                continue
            label_nodes = ((node.get("labels") or {}).get("nodes")) or []
            out.append(
                {
                    "number": node.get("number"),
                    "title": node.get("title") or "",
                    "body": node.get("body") or "",
                    "author": {"login": login} if login else None,
                    "labels": [{"name": str(l.get("name") or "")} for l in label_nodes if isinstance(l, dict)],
                    "url": node.get("url") or "",
                    "updatedAt": node.get("updatedAt") or "",
                    "state": node.get("state") or "",
                }
            )
        return out

    def get_issue_api(self, repo: str, issue_num: int) -> dict[str, Any]:
        return self._json(["api", f"repos/{repo}/issues/{issue_num}"]) or {}

    def list_issue_comments(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        return self._paginate(f"repos/{repo}/issues/{issue_num}/comments")

    def list_issue_timeline(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        return self._paginate(f"repos/{repo}/issues/{issue_num}/timeline")

    def list_blocked_by(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        res = self._run(
            ["api", f"repos/{repo}/issues/{issue_num}/dependencies/blocked_by"],
            check=False,
        )
        if res.returncode != 0:
            return []
        text = res.stdout.strip()
        return json.loads(text) if text else []

    def branch_exists(self, repo: str, branch: str) -> bool:
        res = self._run(["api", f"repos/{repo}/branches/{branch}"], check=False)
        return res.returncode == 0

    def delete_remote_branch(self, repo: str, branch: str) -> bool:
        res = self._run(["api", "-X", "DELETE", f"repos/{repo}/git/refs/heads/{branch}"], check=False)
        return res.returncode == 0

    def edit_issue_labels(
        self,
        repo: str,
        issue_num: int,
        add: list[str] | None = None,
        remove: list[str] | None = None,
    ) -> None:
        args = ["issue", "edit", str(issue_num), "--repo", repo]
        for label in add or []:
            args.extend(["--add-label", label])
        for label in remove or []:
            args.extend(["--remove-label", label])
        if len(args) > 5:
            self._run(args)

    # Reaction targets: "issue" (an issue or PR body), "comment" (an issue or PR conversation
    # comment), "review_comment" (an inline PR review comment). GitHub has no reactions on review summaries.
    _REACTION_PATHS = {
        "issue": "repos/{repo}/issues/{id}/reactions",
        "comment": "repos/{repo}/issues/comments/{id}/reactions",
        "review_comment": "repos/{repo}/pulls/comments/{id}/reactions",
    }

    def add_reaction(self, repo: str, kind: str, target_id: int, content: str) -> None:
        path = self._REACTION_PATHS[kind].format(repo=repo, id=target_id)
        self._run(["api", "-X", "POST", path, "-f", f"content={content}", "--silent"])

    def has_reaction(self, repo: str, kind: str, target_id: int, content: str, login: str) -> bool:
        path = self._REACTION_PATHS[kind].format(repo=repo, id=target_id)
        reactions = self._paginate(f"{path}?content={content}")
        return any(((r.get("user") or {}).get("login")) == login for r in reactions)

    def comment_issue(self, repo: str, issue_num: int, body: str) -> None:
        self._run(["issue", "comment", str(issue_num), "--repo", repo, "--body", body])

    def close_issue(self, repo: str, issue_num: int, comment: str) -> None:
        self._run(
            [
                "issue",
                "close",
                str(issue_num),
                "--repo",
                repo,
                "--reason",
                "completed",
                "--comment",
                comment,
            ]
        )

    def list_prs(
        self,
        repo: str,
        state: str = "all",
        head: str | None = None,
        base: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        args = [
            "pr",
            "list",
            "--repo",
            repo,
            "--state",
            state,
            "--limit",
            str(limit),
            "--json",
            "number,title,state,headRefName,baseRefName,url,mergedAt,mergeCommit,updatedAt",
        ]
        if head:
            args.extend(["--head", head])
        if base:
            args.extend(["--base", base])
        return self._json(args) or []

    def get_pr(self, repo: str, pr_num: int) -> dict[str, Any]:
        return (
            self._json(
                [
                    "pr",
                    "view",
                    str(pr_num),
                    "--repo",
                    repo,
                    "--json",
                    "number,title,body,state,headRefName,baseRefName,url,mergeable,commits,statusCheckRollup,files,reviewDecision,mergedAt,mergeCommit,updatedAt",
                ]
            )
            or {}
        )

    def list_pr_review_comments(self, repo: str, pr_num: int) -> list[dict[str, Any]]:
        return self._paginate(f"repos/{repo}/pulls/{pr_num}/comments")

    def list_pr_reviews(self, repo: str, pr_num: int) -> list[dict[str, Any]]:
        return self._paginate(f"repos/{repo}/pulls/{pr_num}/reviews")

    def list_pr_issue_comments(self, repo: str, pr_num: int) -> list[dict[str, Any]]:
        return self._paginate(f"repos/{repo}/issues/{pr_num}/comments")

    def comment_pr(self, repo: str, pr_num: int, body: str) -> None:
        self._run(["pr", "comment", str(pr_num), "--repo", repo, "--body", body])

    def edit_pr_base(self, repo: str, pr_num: int, base: str) -> None:
        # REST, not `gh pr edit`: older gh queries classic Projects there, which GitHub now rejects.
        self._run(["api", "-X", "PATCH", f"repos/{repo}/pulls/{pr_num}", "-f", f"base={base}", "--silent"])

    def merge_pr(self, repo: str, pr_num: int, method: str, head_sha: str) -> None:
        self._run(
            [
                "pr",
                "merge",
                str(pr_num),
                "--repo",
                repo,
                f"--{method}",
                "--match-head-commit",
                head_sha,
            ]
        )

    def create_issue(self, repo: str, title: str, body: str, labels: list[str] | None = None) -> str:
        args = ["issue", "create", "--repo", repo, "--title", title, "--body", body]
        for label in labels or []:
            args.extend(["--label", label])
        return self._run(args).stdout.strip()

    def ensure_label(self, repo: str, name: str, color: str, description: str) -> None:
        self._run(
            [
                "label",
                "create",
                name,
                "--repo",
                repo,
                "--color",
                color,
                "--description",
                description,
                "--force",
            ]
        )

