"""Deterministic preflight & anti-slop diff gate (0 LLM tokens).

Workers run `factory preflight` before invoking the independent reviewer or
opening a PR. It enforces mechanical constraints:
  - newly added secret / credential leaks and .env files
  - newly added stub markers (TODO, FIXME, NotImplementedError, etc.)
  - test-integrity checks (added skip markers, deleted test files, protected test patterns)
  - lint/type suppression callouts and AI attribution checks
  - dependency manifest change callouts
  - 10-second deterministic PR risk scorecard (LOW / MEDIUM / HIGH)
  - repo-configured lint, typecheck, and test commands
And prints a clean Markdown Evidence block ready for the PR description.
"""

from __future__ import annotations

import fnmatch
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

SECRET_PATTERNS = [
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("api-secret-key", re.compile(r"\b(?:sk-(?:ant-|proj-|live_)[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{35})\b")),
    ("private-key-pem", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
]

TEST_SKIP_PATTERNS = [
    re.compile(r"@pytest\.mark\.skip(?:if)?\b"),
    re.compile(r"\bpytest\.skip\s*\("),
    re.compile(r"@unittest\.skip(?:If|Unless)?\b"),
    re.compile(r"\b(?:it|test|describe)\.skip\s*\("),
    re.compile(r"\bx(?:it|test|describe)\s*\("),
    re.compile(r"#\[ignore\b"),
    re.compile(r"\bt\.Skip(?:f|Now)?\s*\("),
]

WORKFLOW_INJECTION_RE = re.compile(
    r"\$\{\{\s*(?:github\.head_ref|github\.event\.(?:issue|pull_request|comment|review|discussion|commits|head_commit|pages|workflow_run)\.[A-Za-z0-9_.\[\]]+)\s*\}\}"
)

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

SENSITIVE_PATH_TOKENS = (
    ".github/workflows/",
    "auth",
    "security",
    "permission",
    "migration",
    "alembic",
    "schema",
    "deploy",
    "infra",
    "terraform",
    "dockerfile",
)


def _is_test_file(path: str) -> bool:
    low = path.lower()
    name = Path(low).name
    return (
        "/tests/" in f"/{low}"
        or "/test/" in f"/{low}"
        or "/__tests__/" in f"/{low}"
        or name.startswith("test_")
        or name.endswith(("_test.py", "_test.go", ".test.ts", ".test.tsx", ".test.js", ".spec.ts", ".spec.js"))
    )


def _is_env_secret_file(path: str) -> bool:
    name = Path(path).name.lower()
    if name in {".env.example", ".env.sample", ".env.template", ".env.dist"}:
        return False
    return name == ".env" or name.startswith(".env.")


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
class RiskScore:
    level: str  # "LOW" | "MEDIUM" | "HIGH"
    score: int
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"level": self.level, "score": self.score, "reasons": self.reasons}


@dataclass
class PreflightReport:
    base_ref: str
    files_changed: list[str]
    lines_added: int
    lines_deleted: int
    stubs: list[StubFinding] = field(default_factory=list)
    suppressions: list[StubFinding] = field(default_factory=list)
    secrets: list[StubFinding] = field(default_factory=list)
    workflow_injections: list[StubFinding] = field(default_factory=list)
    test_skips: list[StubFinding] = field(default_factory=list)
    deleted_test_files: list[str] = field(default_factory=list)
    protected_tests_touched: list[str] = field(default_factory=list)
    dependency_files_touched: list[str] = field(default_factory=list)
    risk: RiskScore = field(default_factory=lambda: RiskScore(level="LOW", score=0))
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
            "risk": self.risk.to_dict(),
            "stubs": [{"file": s.file, "line": s.line_preview} for s in self.stubs],
            "suppressions": [{"file": s.file, "line": s.line_preview} for s in self.suppressions],
            "secrets": [{"file": s.file, "line": s.line_preview} for s in self.secrets],
            "test_skips": [{"file": s.file, "line": s.line_preview} for s in self.test_skips],
            "deleted_test_files": self.deleted_test_files,
            "protected_tests_touched": self.protected_tests_touched,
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
        risk_reason = f" ({', '.join(self.risk.reasons)})" if self.risk.reasons else ""
        lines = [
            "### Verification & Diff Summary",
            f"- **Risk:** **{self.risk.level}**{risk_reason}",
            f"- **Diff:** `{len(self.files_changed)}` files, `+{self.lines_added} / -{self.lines_deleted}` lines",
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
        if self.secrets:
            lines.append(f"- **Potential secrets detected:** {len(self.secrets)}")
            for s in self.secrets[:10]:
                lines.append(f"  - `{s.file}`: `{s.line_preview}`")
        if self.test_skips:
            lines.append(f"- **Test skips added:** {len(self.test_skips)}")
            for s in self.test_skips[:10]:
                lines.append(f"  - `{s.file}`: `{s.line_preview}`")
        if self.deleted_test_files:
            lines.append(
                f"- **Deleted test files:** {', '.join(f'`{f}`' for f in self.deleted_test_files)}"
            )
        if self.protected_tests_touched:
            lines.append(
                f"- **Protected test files modified:** {', '.join(f'`{f}`' for f in self.protected_tests_touched)}"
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


def scan_added_secrets(cwd: Path, base_ref: str, files_changed: list[str]) -> list[StubFinding]:
    findings: list[StubFinding] = []
    for path in files_changed:
        if _is_env_secret_file(path):
            findings.append(StubFinding(file=path, line_preview="staged .env file"))

    res = subprocess.run(
        ["git", "-C", str(cwd), "diff", "-U0", f"{base_ref}...HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    current_file = ""
    for line in res.stdout.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        content = line[1:]
        for kind, pat in SECRET_PATTERNS:
            if pat.search(content):
                # Never echo raw secret values in logs or PR bodies.
                findings.append(StubFinding(file=current_file, line_preview=f"matched {kind} pattern (redacted)"))
                break
    return findings


def scan_test_skips(cwd: Path, base_ref: str) -> list[StubFinding]:
    raw = _scan_added_diff_lines(cwd, base_ref, TEST_SKIP_PATTERNS)
    return [f for f in raw if _is_test_file(f.file)]


def scan_workflow_injections(cwd: Path, base_ref: str) -> list[StubFinding]:
    """Flag untrusted GitHub Actions ${{ github.event.* }} / ${{ github.head_ref }} inside workflow diffs."""
    res = subprocess.run(
        ["git", "-C", str(cwd), "diff", "-U3", f"{base_ref}...HEAD", "--", ".github/workflows"],
        capture_output=True,
        text=True,
        check=False,
    )
    findings: list[StubFinding] = []
    current_file = ""
    in_run_block = False
    run_indent = 0
    for line in res.stdout.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            in_run_block = False
            continue
        if line.startswith("@@"):
            in_run_block = False
            continue
        if line.startswith("-"):
            continue
        is_added = line.startswith("+") and not line.startswith("+++")
        content = line[1:] if line and line[0] in {"+", " "} else line
        stripped = content.lstrip()
        indent = len(content) - len(stripped)

        if re.match(r"^-?\s*run\s*:\s*", stripped):
            rest = re.sub(r"^-?\s*run\s*:\s*", "", stripped)
            if rest in {"|", ">", "|-", ">-", "|+", ">+"} or rest == "":
                in_run_block = True
                run_indent = indent
            else:
                in_run_block = False
                if is_added and WORKFLOW_INJECTION_RE.search(rest):
                    findings.append(StubFinding(file=current_file, line_preview=stripped[:120]))
            continue

        if in_run_block:
            if stripped and indent <= run_indent:
                in_run_block = False
            elif is_added and WORKFLOW_INJECTION_RE.search(content):
                findings.append(StubFinding(file=current_file, line_preview=stripped[:120]))
    return findings


def scan_deleted_test_files(cwd: Path, base_ref: str) -> list[str]:
    res = subprocess.run(
        ["git", "-C", str(cwd), "diff", "--diff-filter=D", "--name-only", f"{base_ref}...HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return [p.strip() for p in res.stdout.splitlines() if p.strip() and _is_test_file(p.strip())]


def scan_protected_test_files(files_changed: list[str], patterns: list[str]) -> list[str]:
    if not patterns:
        return []
    matched: list[str] = []
    for path in files_changed:
        if any(fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(Path(path).name, pat) for pat in patterns):
            matched.append(path)
    return matched


def compute_risk_score(
    files_changed: list[str],
    total_changed_lines: int,
    dep_files: list[str],
    secrets: list[StubFinding],
    test_skips: list[StubFinding],
    deleted_test_files: list[str],
    protected_tests_touched: list[str],
    repo: RepoConfig | None = None,
    workflow_injections: list[StubFinding] | None = None,
) -> RiskScore:
    score = 0
    reasons: list[str] = []

    if secrets:
        score += 5
        reasons.append("potential secret detected")

    if workflow_injections:
        score += 5
        reasons.append("workflow expression injection")

    if repo and repo.protected_paths:
        for rule in repo.protected_paths:
            prefix = rule.path_prefix.lstrip("/")
            if any(f.startswith(prefix) for f in files_changed):
                score += 5
                reasons.append(f"protected path `{rule.path_prefix}`")
                break

    if protected_tests_touched:
        score += 4
        reasons.append("protected test modified")

    if test_skips or deleted_test_files:
        score += 3
        reasons.append("tests skipped or deleted")

    if dep_files:
        score += 2
        reasons.append("dependencies changed")

    sensitive_hits = [
        f for f in files_changed if any(tok in f.lower() for tok in SENSITIVE_PATH_TOKENS)
    ]
    if sensitive_hits:
        score += 2
        reasons.append("sensitive/CI/auth/infra paths")

    if len(files_changed) >= 15 or total_changed_lines >= 500:
        score += 2
        reasons.append("broad blast radius")
    elif len(files_changed) >= 8 or total_changed_lines >= 250:
        score += 1
        reasons.append("moderate diff size")

    non_doc_code = [
        f
        for f in files_changed
        if not _is_test_file(f) and not f.lower().endswith((".md", ".txt", ".rst"))
    ]
    tests_updated = any(_is_test_file(f) for f in files_changed)
    if non_doc_code and not tests_updated and total_changed_lines > 25:
        score += 2
        reasons.append("no tests updated")
    elif tests_updated and not reasons:
        reasons.append("tests updated")

    if score >= 5:
        level = "HIGH"
    elif score >= 2:
        level = "MEDIUM"
    else:
        level = "LOW"
        if not reasons:
            reasons.append("small scoped change")

    return RiskScore(level=level, score=score, reasons=reasons)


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

    stubs = scan_added_stubs(cwd, base_ref)
    suppressions = scan_lint_suppressions(cwd, base_ref)
    secrets = scan_added_secrets(cwd, base_ref, files)
    workflow_injections = scan_workflow_injections(cwd, base_ref)
    test_skips = scan_test_skips(cwd, base_ref)
    deleted_tests = scan_deleted_test_files(cwd, base_ref)
    protected_tests = scan_protected_test_files(files, repo.protected_test_patterns if repo else [])
    dep_files = [f for f in files if Path(f).name in DEPENDENCY_FILES]
    attribution_commits = scan_commit_attributions(cwd, base_ref)

    risk = compute_risk_score(
        files_changed=files,
        total_changed_lines=added + deleted,
        dep_files=dep_files,
        secrets=secrets,
        workflow_injections=workflow_injections,
        test_skips=test_skips,
        deleted_test_files=deleted_tests,
        protected_tests_touched=protected_tests,
        repo=repo,
    )

    errors: list[str] = []
    warnings: list[str] = []

    if added + deleted == 0:
        warnings.append(f"Diff against {base_ref} is empty.")

    if secrets:
        errors.append(
            f"Potential secret/credential leak detected in {len(secrets)} location(s). "
            "Remove secrets and .env files before pushing."
        )

    if workflow_injections:
        errors.append(
            f"GitHub Actions expression injection detected in {len(workflow_injections)} workflow run: line(s). "
            "Pass untrusted `${{ github.event.* }}` / `${{ github.head_ref }}` values via `env:` instead of inline interpolation."
        )

    if protected_tests:
        errors.append(
            f"Protected test file(s) modified: {', '.join(protected_tests)}. "
            "Fix the underlying code rather than loosening invariant tests."
        )

    if test_skips:
        warnings.append(
            f"Added {len(test_skips)} test skip marker(s). Do not silence failing tests."
        )

    if deleted_tests:
        warnings.append(
            f"Deleted {len(deleted_tests)} test file(s): {', '.join(deleted_tests)}. Verify coverage wasn't weakened."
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
        stubs=stubs,
        suppressions=suppressions,
        secrets=secrets,
        workflow_injections=workflow_injections,
        test_skips=test_skips,
        deleted_test_files=deleted_tests,
        protected_tests_touched=protected_tests,
        dependency_files_touched=dep_files,
        risk=risk,
        command_checks=checks,
        errors=errors,
        warnings=warnings,
    )


def format_preflight(report: PreflightReport, as_json: bool = False) -> str:
    if as_json:
        return json.dumps(report.to_dict(), indent=2)
    return report.render_markdown()
