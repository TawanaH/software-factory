"""Daily self-improving retro loop.

Design principles:
  - Quiet day = 0 LLM tokens.
  - Analyzes structured telemetry + concrete human friction points (PR review
    comments, blocked issues, timeouts, repeated reviewer catches).
  - Enforces mechanical-first fixes and anti-rule-bloat pruning.
  - Strictly separates private repo-local suggestions (kept locally) from
    sanitized factory-wide proposals (optionally filed as a GitHub issue,
    never auto-merged).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import FactoryConfig, RepoConfig, factory_root, state_home
from .drivers import BaseDriver
from .github import GitHubClient
from .telemetry import TelemetryStore

ACTIVITY_EVENTS = {
    "pr_merged",
    "review_feedback_routed",
    "worker_timed_out",
    "issue_unblocked",
    "reviewer_verdict",
}


@dataclass
class RetroResult:
    ran: bool
    reason: str
    report_path: Path | None = None
    issue_url: str = ""


def run_retro(
    config: FactoryConfig,
    repos: list[RepoConfig],
    driver: BaseDriver,
    telemetry: TelemetryStore | None = None,
    gh: GitHubClient | None = None,
    days: int = 1,
    dry_run: bool = False,
    open_issue: bool = False,
    state_dir: Path | None = None,
    factory_dir: Path | None = None,
) -> RetroResult:
    sdir = state_dir or state_home()
    fdir = factory_dir or factory_root()
    store = telemetry or TelemetryStore(sdir)
    summary = store.summarize(days=days)

    counts: dict[str, int] = summary.get("counts") or {}
    relevant_count = sum(counts.get(k, 0) for k in ACTIVITY_EVENTS)
    if relevant_count == 0:
        return RetroResult(ran=False, reason=f"no factory activity in last {days} day(s); skipped (0 tokens)")

    ok, msg = driver.is_available()
    if not ok:
        return RetroResult(ran=False, reason=f"driver '{driver.name}' unavailable: {msg}")

    retro_prompt_text = (fdir / "prompts" / "retro.md").read_text(encoding="utf-8")
    rules_text = (fdir / "prompts" / "rules.md").read_text(encoding="utf-8")

    friction_context = _collect_friction_context(summary, repos, gh)
    payload = {
        "window_days": days,
        "metrics": {
            "total_merges": summary["total_merges"],
            "first_pass_merges": summary["first_pass_merges"],
            "first_pass_lgtm_rate": summary["first_pass_lgtm_rate"],
            "autonomy_rate": summary.get("autonomy_rate"),
            "auto_merged_count": summary.get("auto_merged_count", 0),
            "auto_healed_count": summary.get("auto_healed_count", 0),
            "escalated_count": summary.get("escalated_count", 0),
            "median_cycle_minutes": summary.get("median_cycle_minutes"),
            "event_counts": counts,
            "reviewer_categories": summary["reviewer_categories"],
        },
        "events": summary["events"][-100:],
        "friction_samples": friction_context,
    }

    prompt = (
        f"{retro_prompt_text}\n\n"
        f"---\n## Current Global Rules (`prompts/rules.md`)\n{rules_text}\n\n"
        f"---\n## Activity Telemetry (last {days} day(s))\n"
        f"```json\n{json.dumps(payload, indent=2)}\n```\n"
    )

    if dry_run:
        return RetroResult(ran=False, reason="dry-run: telemetry present, skipped LLM call")

    output = driver.run_one_shot(
        cwd=fdir,
        prompt=prompt,
        model=config.retro_model,
        title=f"factory retro {datetime.now(timezone.utc).strftime('%Y-%m-%d')}",
    )

    retros_dir = sdir / "retros"
    retros_dir.mkdir(parents=True, exist_ok=True)
    day_slug = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    report_path = retros_dir / f"{day_slug}.md"
    report_path.write_text(output.strip() + "\n", encoding="utf-8")

    issue_url = ""
    should_open = (open_issue or config.retro.open_factory_issues) and bool(config.retro.factory_repo)
    if should_open and gh is not None:
        factory_section = extract_factory_wide_section(output)
        if factory_section:
            issue_labels = [config.labels["queue"]] if config.retro.auto_queue else None
            issue_url = gh.create_issue(
                config.retro.factory_repo,
                title=f"Daily factory retro proposals ({day_slug})",
                body=factory_section,
                labels=issue_labels,
            )

    store.record(
        "retro_completed",
        days=days,
        report=str(report_path),
        opened_issue=bool(issue_url),
    )
    return RetroResult(ran=True, reason="retro completed", report_path=report_path, issue_url=issue_url)


def _collect_friction_context(
    summary: dict[str, Any],
    repos: list[RepoConfig],
    gh: GitHubClient | None,
) -> list[dict[str, Any]]:
    if gh is None:
        return []
    repo_names = {r.name for r in repos}
    samples: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()

    for ev in summary.get("events") or []:
        if ev.get("event") not in {"review_feedback_routed", "worker_timed_out"}:
            continue
        rname = str(ev.get("repo") or "")
        pr_num = ev.get("pr")
        if rname not in repo_names or not isinstance(pr_num, int):
            continue
        key = (rname, pr_num)
        if key in seen or len(samples) >= 5:
            continue
        seen.add(key)
        try:
            inline = gh.list_pr_review_comments(rname, pr_num)
            snippets = [
                str(c.get("body") or "")[:300]
                for c in inline
                if not str(c.get("body") or "").lstrip().startswith("🏭")
            ][:5]
            if snippets:
                samples.append({"repo": rname, "pr": pr_num, "human_comments": snippets})
        except Exception:  # noqa: BLE001
            continue
    return samples


def extract_factory_wide_section(markdown: str) -> str:
    """Extract only the sanitized '## Factory-wide proposals' section (never repo-local notes)."""
    match = re.search(
        r"^##\s+Factory-wide proposals\s*$(.*?)(?=^##\s+|\Z)",
        markdown,
        re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    if not match:
        return ""
    body = match.group(1).strip()
    if not body or body.lower() in {"none", "none.", "- none", "nothing to propose."}:
        return ""
    return f"## Factory-wide proposals\n\n{body}\n"
