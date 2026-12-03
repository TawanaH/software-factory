"""One-command universal repository onboarding (`factory onboard`).

Inspects a repository's default branch, standard language/test toolchains,
common sensitive paths, and GitHub labels, then writes a ready-to-use repo
config under ~/.config/software-factory/repos/<name>.md.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .config import DEFAULT_LABELS, FactoryConfig, config_home
from .github import GitHubClient

LABEL_SPECS = [
    ("queue", "0e8a16", "Queue this issue for the software factory"),
    ("in_progress", "fbca04", "A factory worker is actively working on this issue"),
    ("pr_open", "1d76db", "Factory PR is open with green CI, waiting for review / LGTM"),
    ("blocked", "b60205", "Factory needs your input: reply on this issue to resume"),
    ("complex", "5319e7", "Opt-in to the stronger worker_complex model for this issue"),
    ("urgent", "d93f0b", "Prioritize this issue ahead of normal queue across all repos"),
    ("auto_merge", "006b75", "Auto-merge once preflight, independent review, CI, and safety gates pass"),
]

COMMON_PROTECTED_DIRS = (
    "migrations",
    "alembic",
    "deploy",
    "infra",
    "terraform",
    "k8s",
)


@dataclass
class OnboardResult:
    repo: str
    config_path: Path
    base_branch: str
    detected_commands: list[str] = field(default_factory=list)
    detected_protected: list[str] = field(default_factory=list)
    labels_created: list[str] = field(default_factory=list)


def detect_preflight_commands(local_clone: Path | None) -> list[str]:
    if not local_clone or not local_clone.exists():
        return []

    cmds: list[str] = []

    # Node / TypeScript
    pkg_json = local_clone / "package.json"
    if pkg_json.exists():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pkg = {}
        scripts = pkg.get("scripts") if isinstance(pkg, dict) else {}
        if isinstance(scripts, dict):
            runner = "npm run"
            if (local_clone / "pnpm-lock.yaml").exists():
                runner = "pnpm"
            elif (local_clone / "yarn.lock").exists():
                runner = "yarn"
            elif (local_clone / "bun.lock").exists() or (local_clone / "bun.lockb").exists():
                runner = "bun run"
            for script_name in ("typecheck", "lint", "test"):
                if script_name in scripts:
                    cmds.append(f"{runner} {script_name}")

    # Python
    pyproject = local_clone / "pyproject.toml"
    if pyproject.exists() or (local_clone / "pytest.ini").exists():
        if (local_clone / "uv.lock").exists():
            cmds.append("uv run pytest -q")
        else:
            cmds.append("pytest -q")
    elif (local_clone / "tests").is_dir() and any((local_clone / "tests").glob("test_*.py")):
        cmds.append("python3 -m unittest discover -s tests -q")

    # Rust
    if (local_clone / "Cargo.toml").exists():
        cmds.append("cargo test")

    # Go
    if (local_clone / "go.mod").exists():
        cmds.append("go test ./...")

    # Preserve order while deduplicating.
    seen: set[str] = set()
    unique: list[str] = []
    for c in cmds:
        if c not in seen:
            seen.add(c)
            unique.append(c)
    return unique


def detect_protected_paths(local_clone: Path | None) -> list[str]:
    if not local_clone or not local_clone.exists():
        return []
    found: list[str] = []
    for name in COMMON_PROTECTED_DIRS:
        if (local_clone / name).is_dir():
            found.append(f"{name}/: a human reviewer")
    return found


def render_repo_config_md(
    repo: str,
    base_branch: str,
    local_clone: Path | None,
    t3_project: str,
    preflight_commands: list[str],
    protected_paths: list[str],
    allowed_authors: list[str],
) -> str:
    lines = [
        "---",
        f"repo: {repo}",
        f"base_branch: {base_branch}",
        f"local_clone: {local_clone or ''}",
        f't3_project: "{t3_project}"',
        "merge_method: squash",
        "branch_protection: false",
        "require_human_approval: false",
        "auto_merge_on_lgtm: true",
        "allow_auto_merge: true",
    ]
    if allowed_authors:
        lines.append("allowed_authors:")
        for a in allowed_authors:
            lines.append(f"  - {a}")
    else:
        lines.append("allowed_authors: []")

    if protected_paths:
        lines.append("protected_paths:")
        for p in protected_paths:
            lines.append(f"  - {p}")
    else:
        lines.append("protected_paths: []")

    if preflight_commands:
        lines.append("preflight_commands:")
        for c in preflight_commands:
            lines.append(f"  - {c}")
    else:
        lines.append("preflight_commands: []")

    lines.extend(
        [
            "---",
            "",
            f"# {repo}",
            "",
            "## Architecture & Conventions",
            "- Follow existing project structure and style conventions.",
            "",
            "## Escalation Rules (Block & Ask)",
            "- Breaking public API changes, destructive data migrations, paid external services, or production deploys require `factory:blocked` and author approval.",
            "",
        ]
    )
    return "\n".join(lines)


def onboard_repo(
    repo: str,
    config: FactoryConfig,
    gh: GitHubClient,
    local_clone: Path | None = None,
    t3_project: str = "",
    allowed_authors: list[str] | None = None,
    setup_labels: bool = True,
    force: bool = False,
    home: Path | None = None,
) -> OnboardResult:
    if "/" not in repo:
        raise ValueError("repo must be in 'owner/name' format")

    short_name = repo.split("/", 1)[1]
    base_branch = "main"
    try:
        info = gh.get_repo_info(repo)
        if info.get("default_branch"):
            base_branch = str(info["default_branch"])
    except Exception:  # noqa: BLE001
        pass

    clone_path = local_clone.expanduser().resolve() if local_clone else None
    commands = detect_preflight_commands(clone_path)
    protected = detect_protected_paths(clone_path)

    cfg_dir = home or config_home()
    repos_dir = cfg_dir / "repos"
    repos_dir.mkdir(parents=True, exist_ok=True)
    target = repos_dir / f"{short_name}.md"
    if target.exists() and not force:
        raise FileExistsError(f"{target} already exists (pass --force to overwrite)")

    content = render_repo_config_md(
        repo=repo,
        base_branch=base_branch,
        local_clone=clone_path,
        t3_project=t3_project,
        preflight_commands=commands,
        protected_paths=protected,
        allowed_authors=allowed_authors or [],
    )
    target.write_text(content, encoding="utf-8")

    created_labels: list[str] = []
    if setup_labels:
        for key, color, desc in LABEL_SPECS:
            name = config.labels.get(key, DEFAULT_LABELS[key])
            gh.ensure_label(repo, name, color, desc)
            created_labels.append(name)

    return OnboardResult(
        repo=repo,
        config_path=target,
        base_branch=base_branch,
        detected_commands=commands,
        detected_protected=protected,
        labels_created=created_labels,
    )
