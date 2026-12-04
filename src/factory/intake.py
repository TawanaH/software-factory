"""Fast codebase-grounded issue drafting (`factory queue`) using retro_model (0 worker quota)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import FactoryConfig, RepoConfig
from .drivers import BaseDriver
from .github import GitHubClient


@dataclass
class DraftedIssue:
    title: str
    body: str
    labels: list[str]


def _gather_repo_context(repo: RepoConfig) -> str:
    sections: list[str] = []
    if repo.body:
        sections.append(f"## Repo Config Notes\n{repo.body[:2000]}")
    if repo.local_clone and repo.local_clone.exists():
        entries = sorted(
            p.name + ("/" if p.is_dir() else "")
            for p in repo.local_clone.iterdir()
            if not p.name.startswith(".")
        )[:40]
        if entries:
            sections.append("## Top-Level Files\n" + ", ".join(entries))
        for doc_name in ("AGENTS.md", "CLAUDE.md", "README.md"):
            doc = repo.local_clone / doc_name
            if doc.exists():
                text = doc.read_text(encoding="utf-8", errors="replace")[:2500]
                sections.append(f"## {doc_name} (excerpt)\n{text}")
                break
    return "\n\n".join(sections) if sections else "(no local clone context)"


def draft_issue(
    request_text: str,
    repo: RepoConfig,
    config: FactoryConfig,
    driver: BaseDriver,
    extra_labels: list[str] | None = None,
) -> DraftedIssue:
    context = _gather_repo_context(repo)
    prompt = (
        "Turn the user's brief request into a crisp, human-readable GitHub issue for an autonomous coding worker.\n"
        "Write for a 10-second human scan first: use plain English in `## Problem`, `## Change`, and `## Done when` "
        "focused on observable behavior, not a wall of internal symbol names or implementation steps (the worker reads the codebase).\n"
        "Add a brief optional `## Notes for the worker` section ONLY for non-obvious pointers or constraints, and an optional "
        "`## Out of scope` section if needed.\n"
        "Return ONLY valid JSON with keys `title` (plain imperative outcome, <= 72 chars) and `body` (concise Markdown).\n"
        "Do NOT include AI attribution footers or filler prose.\n\n"
        f"Target repository: {repo.name}\n\n"
        f"{context}\n\n"
        f"User request:\n{request_text}\n"
    )
    cwd = repo.local_clone if (repo.local_clone and repo.local_clone.exists()) else Path.cwd()
    raw = driver.run_one_shot(
        cwd=cwd,
        prompt=prompt,
        model=config.retro_model,
        title=f"factory draft {repo.short_name}",
        project=repo.t3_project or None,
    )
    data = _parse_json(raw)
    if isinstance(data, dict) and data.get("title") and data.get("body"):
        title = str(data["title"]).strip()
        body = str(data["body"]).strip()
    else:
        title = request_text.strip().splitlines()[0][:72]
        body = f"## Request\n{request_text.strip()}\n\n## Done when\n- [ ] Implemented and verified with tests\n"

    labels = [config.labels["queue"]]
    for lbl in extra_labels or []:
        if lbl and lbl not in labels:
            labels.append(lbl)
    return DraftedIssue(title=title, body=body, labels=labels)


def post_drafted_issue(gh: GitHubClient, repo: RepoConfig, draft: DraftedIssue) -> str:
    return gh.create_issue(repo.name, title=draft.title, body=draft.body, labels=draft.labels)


def _parse_json(text: str) -> Any:
    s = text.strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", s, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    start, end = s.find("{"), s.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(s[start : end + 1])
        except json.JSONDecodeError:
            pass
    return None
