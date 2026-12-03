"""Fresh-context / cross-model minimalist reviewer gate.

Breaks model monoculture and confirmation bias by sending ONLY the issue spec,
repo rules, and git diff to an independent reviewer session with a strict JSON
verdict schema. Skips tiny diffs automatically to save quota.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import FactoryConfig, RepoConfig, factory_root
from .drivers import BaseDriver
from .github import GitHubClient
from .preflight import compute_diff_stats, resolve_base_ref, run_preflight
from .telemetry import TelemetryStore

MAX_DIFF_CHARS = 80_000


@dataclass
class ReviewResult:
    verdict: str  # "clean" | "revise"
    summary: str
    findings: list[dict[str, Any]] = field(default_factory=list)
    skipped: bool = False
    model: str = ""

    @property
    def is_clean(self) -> bool:
        return self.verdict == "clean"

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "summary": self.summary,
            "findings": self.findings,
            "skipped": self.skipped,
            "model": self.model,
        }


def run_review(
    cwd: Path,
    base: str,
    config: FactoryConfig,
    driver: BaseDriver,
    repo: RepoConfig | None = None,
    issue_num: int | None = None,
    gh: GitHubClient | None = None,
    telemetry: TelemetryStore | None = None,
    force: bool = False,
    factory_dir: Path | None = None,
) -> ReviewResult:
    fdir = factory_dir or factory_root()
    base_ref = resolve_base_ref(cwd, base)
    files, added, deleted = compute_diff_stats(cwd, base_ref)
    total_changed = added + deleted

    def skipped(reason: str, summary: str) -> ReviewResult:
        if telemetry is not None:
            telemetry.record(
                "reviewer_verdict",
                repo=repo.name if repo else "",
                issue=issue_num,
                verdict="skipped",
                reason=reason,
                changed_lines=total_changed,
            )
        return ReviewResult(verdict="clean", summary=summary, skipped=True)

    if not config.review.enabled and not force:
        return skipped("disabled", "Independent review is disabled in config.")

    if total_changed == 0:
        return skipped("no_changes", f"No changes against {base_ref}.")

    if not force and total_changed <= config.review.skip_max_lines:
        return skipped(
            "small_diff",
            f"Skipped independent review: diff is {total_changed} lines "
            f"(<= skip_max_lines={config.review.skip_max_lines}).",
        )

    diff_res = subprocess.run(
        ["git", "-C", str(cwd), "diff", f"{base_ref}...HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    diff_text = diff_res.stdout
    if len(diff_text) > MAX_DIFF_CHARS:
        diff_text = (
            diff_text[:MAX_DIFF_CHARS]
            + f"\n\n... [diff truncated at {MAX_DIFF_CHARS} chars; total changed lines: {total_changed}]"
        )

    issue_section = "(No GitHub issue metadata provided.)"
    if repo and issue_num is not None and gh is not None:
        try:
            issue = gh.get_issue_api(repo.name, issue_num)
            issue_section = f"# Issue #{issue_num}: {issue.get('title', '')}\n\n{issue.get('body', '')}"
        except Exception as exc:  # noqa: BLE001
            issue_section = f"(Failed to load issue #{issue_num}: {exc})"

    reviewer_prompt_path = fdir / "prompts" / "reviewer.md"
    rules_path = fdir / "prompts" / "rules.md"
    schema_path = fdir / "schemas" / "review-verdict.json"

    reviewer_instructions = reviewer_prompt_path.read_text(encoding="utf-8")
    rules_text = rules_path.read_text(encoding="utf-8") if rules_path.exists() else ""
    repo_text = repo.body if repo else ""

    # Run zero-token static diff scan so the reviewer immediately sees flagged suppressions,
    # stubs, secrets, test skips, or dependency touches.
    preflight_report = run_preflight(cwd=cwd, base=base, config=config, repo=repo, run_commands=False)
    preflight_notes: list[str] = [
        f"Preflight risk scorecard: **{preflight_report.risk.level}** ({', '.join(preflight_report.risk.reasons)})"
    ]
    if preflight_report.secrets:
        preflight_notes.append(
            "Potential secrets detected (BLOCKING):\n"
            + "\n".join(f"- `{s.file}`: `{s.line_preview}`" for s in preflight_report.secrets[:10])
        )
    if preflight_report.test_skips:
        preflight_notes.append(
            "Test skip markers added (audit strictly — reject if silencing failing tests):\n"
            + "\n".join(f"- `{s.file}`: `{s.line_preview}`" for s in preflight_report.test_skips[:10])
        )
    if preflight_report.deleted_test_files:
        preflight_notes.append(
            "Deleted test files: " + ", ".join(f"`{f}`" for f in preflight_report.deleted_test_files)
        )
    if preflight_report.suppressions:
        preflight_notes.append(
            "Lint/type suppressions added (audit each against the keep-list):\n"
            + "\n".join(f"- `{s.file}`: `{s.line_preview}`" for s in preflight_report.suppressions[:15])
        )
    if preflight_report.dependency_files_touched:
        preflight_notes.append(
            "Dependency manifests touched: "
            + ", ".join(f"`{f}`" for f in preflight_report.dependency_files_touched)
        )
    if preflight_report.warnings:
        preflight_notes.append("Warnings:\n" + "\n".join(f"- {w}" for w in preflight_report.warnings))
    preflight_section = "\n\n".join(preflight_notes) if preflight_notes else "(none)"

    full_prompt = (
        f"{reviewer_instructions}\n\n"
        f"---\n## Global Factory Rules\n{rules_text}\n\n"
        f"---\n## Repo Conventions\n{repo_text or '(none)'}\n\n"
        f"---\n## Issue Spec\n{issue_section}\n\n"
        f"---\n## Preflight Static Signals\n{preflight_section}\n\n"
        f"---\n## Diff Stats\n"
        f"Base: `{base_ref}` | Files: {len(files)} | +{added} / -{deleted} lines\n\n"
        f"```diff\n{diff_text}\n```\n\n"
        "Respond ONLY with valid JSON matching the review-verdict schema."
    )

    title = (
        f"factory review {repo.name}#{issue_num}"
        if (repo and issue_num is not None)
        else f"factory review {cwd.name}"
    )
    raw = ""
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            raw = driver.run_one_shot(
                cwd=cwd,
                prompt=full_prompt,
                model=config.reviewer_model,
                title=title,
                output_schema_path=schema_path if schema_path.exists() else None,
                project=repo.t3_project if (repo and repo.t3_project) else None,
            )
            last_exc = None
            break
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt == 0:
                continue
    if last_exc is not None:
        if telemetry is not None:
            telemetry.record(
                "reviewer_error",
                repo=repo.name if repo else "",
                issue=issue_num,
                model=config.reviewer_model.model,
                error=str(last_exc)[:300],
            )
        raise last_exc
    result = parse_review_verdict(raw, model=config.reviewer_model.model)

    if telemetry is not None:
        categories = [str(f.get("category") or "other") for f in result.findings]
        telemetry.record(
            "reviewer_verdict",
            repo=repo.name if repo else "",
            issue=issue_num,
            verdict=result.verdict,
            model=config.reviewer_model.model,
            finding_count=len(result.findings),
            categories=categories,
            changed_lines=total_changed,
        )

    return result


def parse_review_verdict(raw: str, model: str = "") -> ReviewResult:
    data = _extract_json_object(raw)
    if not isinstance(data, dict):
        return ReviewResult(
            verdict="revise",
            summary="Reviewer returned non-JSON output; inspect manually.",
            findings=[
                {
                    "severity": "blocking",
                    "category": "other",
                    "file": "",
                    "line": 0,
                    "message": raw.strip()[:500],
                    "suggestion": "Re-run review or check reviewer model configuration.",
                }
            ],
            model=model,
        )

    findings = [f for f in (data.get("findings") or []) if isinstance(f, dict)]
    blocking = [f for f in findings if str(f.get("severity") or "").lower() == "blocking"]
    verdict = str(data.get("verdict") or "").lower()
    if verdict not in {"clean", "revise"}:
        verdict = "revise" if blocking else "clean"
    if verdict == "revise" and not blocking and not findings:
        verdict = "clean"

    return ReviewResult(
        verdict=verdict,
        summary=str(data.get("summary") or ("Looks clean." if verdict == "clean" else "Revisions needed.")),
        findings=findings,
        model=model,
    )


def _extract_json_object(text: str) -> Any:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    # Handle fenced JSON blocks if an adapter didn't enforce schema natively.
    match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", stripped, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            pass
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(stripped[start : end + 1])
        except json.JSONDecodeError:
            pass
    return None
