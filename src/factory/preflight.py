"""Deterministic preflight & anti-slop diff gate (0 LLM tokens).

Workers run `factory preflight` before invoking the independent reviewer or
opening a PR. It enforces mechanical constraints:
  - diff line budget (warns/fails on bloated diffs)
  - newly added stub markers (TODO, FIXME, NotImplementedError, etc.)
  - dependency manifest change callouts
  - repo-configured lint, typecheck, and test commands
And prints a clean Markdown Evidence block ready for the PR description.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import FactoryConfig, RepoConfig

STUB_PATTERNS = [
    re.compile(r"\b(?:TODO|FIXME|XXX)\b"),
    re.compile(r"\bNotImplementedError\b"),
    re.compile(r"\b(?:todo|unimplemented)!\s*\("),
    re.compile(r"throw\s+new\s+Error\s*\(\s*['\"][^'\"]*not\s+implemented", re.IGNORECASE),
    re.compile(r"^\s*pass\s*#\s*(?:todo|stub|implement)", re.IGNORECASE),
]

AI_ATTRIBUTION_PATTERNS = [
    re.compile(r"generated\s+with\s+\[?(?:claude|anthropic|codex|openai|gemini|copilot)", re.IGNORECASE),
    re.compile(r"co-authored-by:.*(?:claude|anthropic|noreply@anthropic|codex|openai|gemini|copilot)", re.IGNORECASE),
]

LINT_SUPPRESSION_PATTERNS = [
    re.compile(r"@ts-ignore\b"),
    re.compile(r"@ts-expect-error\b"),
    re.compile(r"\beslint-disable(?:-next-line|-line)?\b"),
    re.compile(r"#\s*type:\s*ignore\b"),
    re.compile(r"#\s*noqa\b"),
    re.compile(r"#\s*pylint:\s*disable="),
    re.compile(r"#\[allow\("),
    re.compile(r"//\s*nolint\b"),
]

DEPENDENCY_FILES = {
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    "pyproject.toml",
    "requirements.txt",
    "poetry.lock",
    "uv.lock",
    "Cargo.toml",
    "Cargo.lock",
    "go.mod",
    "go.sum",
    "Gemfile",
    "Gemfile.lock",
}


@dataclass
class CommandCheck:
    command: str
    passed: bool
    returncode: int
    tail: str


@dataclass
class StubFinding:
    file: str
    line_preview: str


@dataclass
class PreflightReport:
    base_ref: str
    files_changed: list[str]
    lines_added: int
    lines_deleted: int
    max_diff_lines: int
    stubs: list[StubFinding] = field(default_factory=list)
    suppressions: list[StubFinding] = field(default_factory=list)
    dependency_files_touched: list[str] = field(default_factory=list)
    command_checks: list[CommandCheck] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def total_changed_lines(self) -> int:
        return self.lines_added + self.lines_deleted

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "base_ref": self.base_ref,
            "files_changed": self.files_changed,
            "lines_added": self.lines_added,
            "lines_deleted": self.lines_deleted,
            "total_changed_lines": self.total_changed_lines,
            "max_diff_lines": self.max_diff_lines,
            "stubs": [{"file": s.file, "line": s.line_preview} for s in self.stubs],
            "suppressions": [{"file": s.file, "line": s.line_preview} for s in self.suppressions],
            "dependency_files_touched": self.dependency_files_touched,
            "command_checks": [
                {
                    "command": c.command,
                    "passed": c.passed,
                    "returncode": c.returncode,
                    "tail": c.tail,
                }
                for c in self.command_checks
            ],
            "errors": self.errors,
            "warnings": self.warnings,
        }

    def render_markdown(self) -> str:
        lines = [
            "### Verification & Diff Summary",
            f"- **Diff:** `{len(self.files_changed)}` files, `+{self.lines_added} / -{self.lines_deleted}` lines (budget: {self.max_diff_lines})",
        ]
        if self.command_checks:
            for chk in self.command_checks:
                mark = "PASS" if chk.passed else f"FAIL (exit {chk.returncode})"
                lines.append(f"- `{chk.command}`: **{mark}**")
        else:
            lines.append("- No repo `preflight_commands` configured.")
        if self.dependency_files_touched:
            lines.append(
                f"- **Dependencies touched:** {', '.join(f'`{f}`' for f in self.dependency_files_touched)}"
            )
        if self.stubs:
            lines.append(f"- **Stub markers detected:** {len(self.stubs)}")
            for s in self.stubs[:10]:
                lines.append(f"  - `{s.file}`: `{s.line_preview}`")
        if self.suppressions:
            lines.append(f"- **Lint/type suppressions added:** {len(self.suppressions)}")
            for s in self.suppressions[:10]:
                lines.append(f"  - `{s.file}`: `{s.line_preview}`")
        if self.warnings:
            for w in self.warnings:
                lines.append(f"- **Warning:** {w}")
        if self.errors:
            for e in self.errors:
                lines.append(f"- **Blocking:** {e}")
        return "\n".join(lines)


def resolve_base_ref(cwd: Path, base: str) -> str:
    for candidate in (f"origin/{base}", base):
        res = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--verify", "--quiet", candidate],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            return candidate
    return base


def compute_diff_stats(cwd: Path, base_ref: str) -> tuple[list[str], int, int]:
    res = subprocess.run(
        ["git", "-C", str(cwd), "diff", "--numstat", f"{base_ref}...HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    files: list[str] = []
    added = 0
    deleted = 0
    for line in res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        a, d, path = parts[0], parts[1], parts[2]
        files.append(path)
        if a.isdigit():
            added += int(a)
        if d.isdigit():
            deleted += int(d)
    return files, added, deleted


def _scan_added_diff_lines(
    cwd: Path, base_ref: str, patterns: list[re.Pattern[str]]
) -> list[StubFinding]:
    res = subprocess.run(
        ["git", "-C", str(cwd), "diff", "-U0", f"{base_ref}...HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    findings: list[StubFinding] = []
    current_file = ""
    for line in res.stdout.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        content = line[1:]
        if any(pat.search(content) for pat in patterns):
            findings.append(StubFinding(file=current_file, line_preview=content.strip()[:120]))
    return findings


def scan_added_stubs(cwd: Path, base_ref: str) -> list[StubFinding]:
    return _scan_added_diff_lines(cwd, base_ref, STUB_PATTERNS)


def scan_lint_suppressions(cwd: Path, base_ref: str) -> list[StubFinding]:
    return _scan_added_diff_lines(cwd, base_ref, LINT_SUPPRESSION_PATTERNS)


def scan_commit_attributions(cwd: Path, base_ref: str) -> list[str]:
    res = subprocess.run(
        ["git", "-C", str(cwd), "log", "--format=%h %B%x1e", f"{base_ref}..HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    flagged: list[str] = []
    for entry in res.stdout.split("\x1e"):
        text = entry.strip()
        if not text:
            continue
        if any(pat.search(text) for pat in AI_ATTRIBUTION_PATTERNS):
            sha = text.split()[0]
            flagged.append(sha)
    return flagged


def run_preflight(
    cwd: Path,
    base: str,
    config: FactoryConfig,
    repo: RepoConfig | None = None,
    run_commands: bool = True,
) -> PreflightReport:
    base_ref = resolve_base_ref(cwd, base)
    files, added, deleted = compute_diff_stats(cwd, base_ref)
    max_lines = (
        repo.max_diff_lines
        if (repo and repo.max_diff_lines is not None)
        else config.review.max_diff_lines
    )

    stubs = scan_added_stubs(cwd, base_ref)
    suppressions = scan_lint_suppressions(cwd, base_ref)
    dep_files = [f for f in files if Path(f).name in DEPENDENCY_FILES]
    attribution_commits = scan_commit_attributions(cwd, base_ref)

    errors: list[str] = []
    warnings: list[str] = []

    if added + deleted == 0:
        warnings.append(f"Diff against {base_ref} is empty.")
    elif added + deleted > max_lines:
        warnings.append(
            f"Diff is {added + deleted} changed lines, exceeding the {max_lines}-line minimal-PR budget. "
            "Trim unnecessary edits or split into sub-issues."
        )

    if stubs:
        msg = f"Found {len(stubs)} newly added stub/TODO marker(s) in the diff."
        if config.review.block_on_stubs:
            errors.append(msg)
        else:
            warnings.append(msg)

    if suppressions:
        warnings.append(
            f"Added {len(suppressions)} lint/type suppression(s). "
            "Keep only style-only ignores; fix correctness or safety warnings at the root cause."
        )

    if attribution_commits:
        errors.append(
            f"AI attribution trailer found in commit(s): {', '.join(attribution_commits)}. "
            "Remove AI attribution from commit messages."
        )

    checks: list[CommandCheck] = []
    if run_commands and repo and repo.preflight_commands:
        for cmd in repo.preflight_commands:
            res = subprocess.run(
                cmd,
                shell=True,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                check=False,
            )
            combined = (res.stdout + "\n" + res.stderr).strip()
            tail = "\n".join(combined.splitlines()[-20:])
            passed = res.returncode == 0
            checks.append(
                CommandCheck(command=cmd, passed=passed, returncode=res.returncode, tail=tail)
            )
            if not passed:
                errors.append(f"Preflight command failed ({res.returncode}): `{cmd}`")

    return PreflightReport(
        base_ref=base_ref,
        files_changed=files,
        lines_added=added,
        lines_deleted=deleted,
        max_diff_lines=max_lines,
        stubs=stubs,
        suppressions=suppressions,
        dependency_files_touched=dep_files,
        command_checks=checks,
        errors=errors,
        warnings=warnings,
    )


def format_preflight(report: PreflightReport, as_json: bool = False) -> str:
    if as_json:
        return json.dumps(report.to_dict(), indent=2)
    return report.render_markdown()
