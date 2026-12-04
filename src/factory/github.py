"""GitHub CLI (`gh`) client wrapper for deterministic watcher & dispatcher operations."""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import urllib.parse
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

_WATCH_REPO_FIELDS = """
    issues(states: OPEN, first: 50, labels: $labels) {
      nodes {
        number
        title
        url
        createdAt
        updatedAt
        author { login }
        labels(first: 15) { nodes { name } }
        comments(last: 1) { nodes { id body author { login } } }
      }
    }
    pullRequests(states: OPEN, first: 50, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number
        title
        url
        headRefName
        baseRefName
        updatedAt
        mergeable
        isDraft
        comments(last: 1) { nodes { id body author { login } } }
        commits(last: 1) {
          nodes {
            commit {
              oid
              committedDate
              statusCheckRollup { state }
            }
          }
        }
      }
    }
""".strip()

WATCH_GRAPHQL = f"""
query($owner: String!, $name: String!, $labels: [String!]) {{
  rateLimit {{ remaining resetAt }}
  repository(owner: $owner, name: $name) {{
    {_WATCH_REPO_FIELDS}
  }}
}}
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


_NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')


class GitHubClient:
    def __init__(self, gh_bin: str = "gh", use_http: bool = True) -> None:
        self.gh_bin = gh_bin
        self._use_http_pref = use_http
        self._token: str | None = None
        self._token_checked = False
        self._conn: http.client.HTTPSConnection | None = None

    def _can_use_http(self) -> bool:
        """Use direct keep-alive HTTPS when running real GitHub API calls against github.com.

        Subclasses overriding `_run` or `_json` (e.g. unit-test fakes) stay on the CLI path.
        """
        if not self._use_http_pref or self.gh_bin != "gh" or os.environ.get("GH_HOST"):
            return False
        if type(self)._run is not GitHubClient._run or type(self)._json is not GitHubClient._json:
            return False
        return self._get_token() is not None

    def _get_token(self, refresh: bool = False) -> str | None:
        if self._token_checked and not refresh:
            return self._token
        self._token_checked = True
        env_tok = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if env_tok and not refresh:
            self._token = env_tok.strip()
            return self._token
        res = subprocess.run(
            [self.gh_bin, "auth", "token"],
            capture_output=True,
            text=True,
            check=False,
        )
        tok = res.stdout.strip() if res.returncode == 0 else ""
        self._token = tok or None
        return self._token

    def close(self) -> None:
        self._close_conn()

    def __del__(self) -> None:
        self._close_conn()

    def _close_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None

    def _http_request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        check: bool = True,
    ) -> tuple[int, dict[str, str], str]:
        token = self._get_token()
        if not token:
            raise GitHubError("GitHub token unavailable")
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        req_path = path if path.startswith("/") else f"/{path}"

        for attempt in range(2):
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "software-factory",
                "X-GitHub-Api-Version": "2022-11-28",
            }
            if payload is not None:
                headers["Content-Type"] = "application/json"
            try:
                if self._conn is None:
                    self._conn = http.client.HTTPSConnection("api.github.com", timeout=20)
                self._conn.request(method, req_path, body=payload, headers=headers)
                resp = self._conn.getresponse()
                raw = resp.read().decode("utf-8", errors="replace")
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                status = resp.status
            except (http.client.HTTPException, OSError):
                self._close_conn()
                if attempt == 0:
                    continue
                raise GitHubError(f"GitHub HTTP {method} {req_path} connection failed")

            if status == 401 and attempt == 0:
                self._close_conn()
                refreshed = self._get_token(refresh=True)
                if refreshed and refreshed != token:
                    token = refreshed
                    continue
            if check and status >= 400:
                raise GitHubError(f"GitHub HTTP {method} {req_path} failed ({status}): {raw[:300]}")
            return status, resp_headers, raw

        raise GitHubError(f"GitHub HTTP {method} {req_path} failed")

    def _graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if self._can_use_http():
            _, _, raw = self._http_request("POST", "/graphql", {"query": query, "variables": variables})
            data = json.loads(raw) if raw.strip() else {}
            if isinstance(data, dict) and data.get("errors") and not data.get("data"):
                raise GitHubError(f"GraphQL error: {data['errors']}")
            return data if isinstance(data, dict) else {}

        args = ["api", "graphql", "-f", f"query={query}"]
        for key, val in variables.items():
            if isinstance(val, list):
                for item in val:
                    args.extend(["-f", f"{key}[]={item}"])
            else:
                args.extend(["-F", f"{key}={val}"])
        return self._json(args) or {}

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
        if self._can_use_http():
            sep = "&" if "?" in path else "?"
            next_path: str | None = f"/{path.lstrip('/')}{sep}per_page=100"
            out: list[dict[str, Any]] = []
            while next_path:
                _, headers, raw = self._http_request("GET", next_path)
                page = json.loads(raw) if raw.strip() else []
                if not isinstance(page, list):
                    raise ValueError(f"gh api {path} returned {type(page).__name__}, expected a list")
                out.extend(x for x in page if isinstance(x, dict))
                match = _NEXT_LINK_RE.search(headers.get("link", ""))
                if match:
                    parsed = urllib.parse.urlparse(match.group(1))
                    next_path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
                else:
                    next_path = None
            return out

        text = self._run(["api", "--paginate", path]).stdout
        decoder = json.JSONDecoder()
        out = []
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
        if self._can_use_http():
            _, _, raw = self._http_request("GET", "/user")
            data = json.loads(raw) if raw.strip() else {}
            return str(data.get("login") or "").strip()
        res = self._run(["api", "user", "--jq", ".login"])
        return res.stdout.strip()

    def get_repo_info(self, repo: str) -> dict[str, Any]:
        if self._can_use_http():
            _, _, raw = self._http_request("GET", f"/repos/{repo}")
            return json.loads(raw) if raw.strip() else {}
        return self._json(["api", f"repos/{repo}"]) or {}

    def watch_snapshot(self, repo: str, labels: list[str]) -> dict[str, Any]:
        owner, name = repo.split("/", 1)
        return self._graphql(WATCH_GRAPHQL, {"owner": owner, "name": name, "labels": labels})

    def watch_snapshots_batch(
        self, repos: list[str], labels: list[str]
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        """Fetch watch snapshots for all repos in a single GraphQL request.

        Returns (snapshots_by_repo, rate_limit_dict).
        """
        if not repos:
            return {}, {}
        if len(repos) == 1:
            snap = self.watch_snapshot(repos[0], labels)
            rl = (snap.get("data") or {}).get("rateLimit") or {}
            return {repos[0]: snap}, rl

        var_defs = ["$labels: [String!]"]
        variables: dict[str, Any] = {"labels": labels}
        blocks = ["rateLimit { remaining resetAt }"]
        for idx, repo in enumerate(repos):
            owner, name = repo.split("/", 1)
            var_defs.extend([f"$o{idx}: String!", f"$n{idx}: String!"])
            variables[f"o{idx}"] = owner
            variables[f"n{idx}"] = name
            blocks.append(f"r{idx}: repository(owner: $o{idx}, name: $n{idx}) {{\n{_WATCH_REPO_FIELDS}\n}}")

        query = f"query({', '.join(var_defs)}) {{\n" + "\n".join(blocks) + "\n}"
        raw = self._graphql(query, variables)
        data = raw.get("data") or {}
        rate_limit = data.get("rateLimit") or {}
        snapshots: dict[str, dict[str, Any]] = {}
        for idx, repo in enumerate(repos):
            snapshots[repo] = {"data": {"repository": data.get(f"r{idx}") or {}}}
        return snapshots, rate_limit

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
        data = self._graphql(
            LIST_ISSUES_GRAPHQL,
            {"owner": owner, "name": name, "label": label, "states": states},
        )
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
        if self._can_use_http():
            _, _, raw = self._http_request("GET", f"/repos/{repo}/issues/{issue_num}")
            return json.loads(raw) if raw.strip() else {}
        return self._json(["api", f"repos/{repo}/issues/{issue_num}"]) or {}

    def list_issue_comments(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        return self._paginate(f"repos/{repo}/issues/{issue_num}/comments")

    def list_issue_timeline(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        return self._paginate(f"repos/{repo}/issues/{issue_num}/timeline")

    def list_blocked_by(self, repo: str, issue_num: int) -> list[dict[str, Any]]:
        if self._can_use_http():
            status, _, raw = self._http_request(
                "GET", f"/repos/{repo}/issues/{issue_num}/dependencies/blocked_by", check=False
            )
            if status >= 400 or not raw.strip():
                return []
            data = json.loads(raw)
            return data if isinstance(data, list) else []
        res = self._run(
            ["api", f"repos/{repo}/issues/{issue_num}/dependencies/blocked_by"],
            check=False,
        )
        if res.returncode != 0:
            return []
        text = res.stdout.strip()
        return json.loads(text) if text else []

    def branch_exists(self, repo: str, branch: str) -> bool:
        if self._can_use_http():
            quoted = urllib.parse.quote(branch, safe="")
            status, _, _ = self._http_request("GET", f"/repos/{repo}/branches/{quoted}", check=False)
            return status == 200
        res = self._run(["api", f"repos/{repo}/branches/{branch}"], check=False)
        return res.returncode == 0

    def delete_remote_branch(self, repo: str, branch: str) -> bool:
        if self._can_use_http():
            quoted = urllib.parse.quote(branch, safe="/")
            status, _, _ = self._http_request("DELETE", f"/repos/{repo}/git/refs/heads/{quoted}", check=False)
            return status in {200, 204}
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
        if self._can_use_http():
            self._http_request("POST", f"/{path}", {"content": content})
            return
        self._run(["api", "-X", "POST", path, "-f", f"content={content}", "--silent"])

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
        if self._can_use_http():
            self._http_request("PATCH", f"/repos/{repo}/pulls/{pr_num}", {"base": base})
            return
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

