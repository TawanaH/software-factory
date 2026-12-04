"""Environment health check (`factory doctor`) and self-repair (`factory doctor --fix`)."""

from __future__ import annotations

import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import DEFAULT_LABELS, config_home, load_factory_config, load_repo_configs, state_home
from .drivers import get_driver
from .github import GitHubClient
from .onboard import LABEL_SPECS


@dataclass
class CheckItem:
    name: str
    ok: bool
    detail: str
    warn_only: bool = False


def run_doctor(home: Path | None = None) -> list[CheckItem]:
    checks: list[CheckItem] = []
    cfg_dir = home or config_home()

    # 1. Python version
    py_ok = sys.version_info >= (3, 10)
    checks.append(
        CheckItem("python", py_ok, f"Python {sys.version.split()[0]} (need >= 3.10)")
    )

    # 2. git
    git_bin = shutil.which("git")
    checks.append(CheckItem("git", bool(git_bin), git_bin or "git not found in PATH"))

    # 3. gh + auth
    gh_bin = shutil.which("gh")
    if not gh_bin:
        checks.append(CheckItem("gh", False, "gh CLI not found in PATH"))
    else:
        try:
            owner = GitHubClient().get_owner()
            checks.append(CheckItem("gh", bool(owner), f"authenticated as @{owner}"))
        except Exception as exc:  # noqa: BLE001
            checks.append(CheckItem("gh", False, f"not authenticated ({exc})"))

    # 4. Config file
    cfg_path = cfg_dir / "config.json"
    config = None
    if not cfg_path.exists():
        checks.append(
            CheckItem(
                "config",
                False,
                f"missing {cfg_path} — run `factory init`",
            )
        )
    else:
        try:
            config = load_factory_config(cfg_dir)
            checks.append(
                CheckItem(
                    "config",
                    True,
                    f"{cfg_path} (driver={config.driver}, max_workers={config.max_workers}, "
                    f"worker={config.worker_model.model}, reviewer={config.reviewer_model.model})",
                )
            )
        except Exception as exc:  # noqa: BLE001
            checks.append(CheckItem("config", False, f"invalid config: {exc}"))

    # 5. Repo configs
    try:
        repos = load_repo_configs(cfg_dir)
        if not repos:
            checks.append(
                CheckItem(
                    "repos",
                    False,
                    f"no repos in {cfg_dir / 'repos'} — run `factory onboard <owner/repo>`",
                )
            )
        else:
            missing_clones = [
                f"{r.name} ({r.local_clone})"
                for r in repos
                if r.local_clone and not r.local_clone.exists()
            ]
            if missing_clones:
                checks.append(
                    CheckItem("repos", False, f"missing local_clone: {', '.join(missing_clones)}")
                )
            else:
                checks.append(
                    CheckItem(
                        "repos",
                        True,
                        f"{len(repos)} configured: {', '.join(r.name for r in repos)}",
                    )
                )
    except Exception as exc:  # noqa: BLE001
        checks.append(CheckItem("repos", False, f"failed parsing repo configs: {exc}"))

    # 6. ADE driver availability
    if config is not None:
        try:
            driver = get_driver(config)
            ok, detail = driver.is_available()
            checks.append(CheckItem(f"driver:{driver.name}", ok, detail))
        except Exception as exc:  # noqa: BLE001
            checks.append(CheckItem("driver", False, str(exc)))

    # 7. OS scheduler & dashboard service status (warn-only)
    system = platform.system().lower()
    if system == "linux":
        active = False
        active_unit = "software-factory-watch.service"
        for unit in ("software-factory-watch.service", "software-factory-watch.timer"):
            res = subprocess.run(
                ["systemctl", "--user", "is-active", unit],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0:
                active = True
                active_unit = unit
                break
        checks.append(
            CheckItem(
                "scheduler",
                active,
                f"systemd {active_unit} active"
                if active
                else "watcher service not active (run `factory install-schedule`)",
                warn_only=True,
            )
        )
        if config is not None and config.dashboard.enabled:
            dres = subprocess.run(
                ["systemctl", "--user", "is-active", "software-factory-dashboard.service"],
                capture_output=True,
                text=True,
                check=False,
            )
            d_active = dres.returncode == 0
            checks.append(
                CheckItem(
                    "dashboard",
                    d_active,
                    f"active ({config.dashboard.bind}:{config.dashboard.port})"
                    if d_active
                    else "dashboard service not active (run `factory install-schedule`)",
                    warn_only=True,
                )
            )
    elif system == "darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / "dev.software-factory.watch.plist"
        checks.append(
            CheckItem(
                "scheduler",
                plist.exists(),
                f"launchd plist installed ({plist.name})"
                if plist.exists()
                else "launchd agent not installed (run `factory install-schedule`)",
                warn_only=True,
            )
        )

    # 8. State directory writable
    sdir = state_home()
    try:
        sdir.mkdir(parents=True, exist_ok=True)
        checks.append(CheckItem("state", True, str(sdir)))
    except OSError as exc:
        checks.append(CheckItem("state", False, f"cannot create {sdir}: {exc}"))

    return checks


def run_doctor_fix(home: Path | None = None) -> list[str]:
    """Deterministically repair common factory drift: labels, orphan worktrees, stale threads."""
    cfg_dir = home or config_home()
    config = load_factory_config(cfg_dir)
    repos = load_repo_configs(cfg_dir)
    gh = GitHubClient()
    driver = get_driver(config)
    fixes: list[str] = []

    for repo in repos:
        # 1. Ensure all configured factory labels exist on GitHub.
        for key, color, desc in LABEL_SPECS:
            name = config.labels.get(key, DEFAULT_LABELS[key])
            try:
                gh.ensure_label(repo.name, name, color, desc)
            except Exception as exc:  # noqa: BLE001
                fixes.append(f"WARN label {repo.name} {name}: {exc}")
        fixes.append(f"ensured {len(LABEL_SPECS)} labels on {repo.name}")

        # 2. Prune orphan local worktrees for factory/issue-* branches with no open PR.
        if repo.local_clone and repo.local_clone.exists():
            res = subprocess.run(
                ["git", "-C", str(repo.local_clone), "worktree", "list", "--porcelain"],
                capture_output=True,
                text=True,
                check=False,
            )
            open_heads = {
                str(p.get("headRefName") or "")
                for p in gh.list_prs(repo.name, state="open")
            }
            active_issues: set[int] = set()
            for key in ("in_progress", "pr_open", "blocked"):
                for iss in gh.list_issues(repo.name, config.labels[key], state="open"):
                    active_issues.add(int(iss["number"]))

            current_wt: Path | None = None
            for line in res.stdout.splitlines():
                if line.startswith("worktree "):
                    current_wt = Path(line[len("worktree ") :].strip())
                elif line.startswith("branch ") and current_wt is not None:
                    ref = line[len("branch ") :].strip()
                    prefix = "refs/heads/factory/issue-"
                    if ref.startswith(prefix):
                        tail = ref[len(prefix) :]
                        if tail.isdigit():
                            inum = int(tail)
                            branch = f"factory/issue-{inum}"
                            if branch not in open_heads and inum not in active_issues:
                                subprocess.run(
                                    ["git", "-C", str(repo.local_clone), "worktree", "remove", "--force", str(current_wt)],
                                    capture_output=True,
                                    text=True,
                                    check=False,
                                )
                                fixes.append(f"pruned orphan worktree {current_wt} ({repo.name}#{inum})")

            # 3. Archive stale finished ADE threads for issues no longer active.
            try:
                for w in driver.list_workers(repo):
                    if w.title.startswith(f"factory {repo.name}#"):
                        tail = w.title.split("#", 1)[1].strip()
                        if tail.isdigit() and int(tail) not in active_issues:
                            archived = driver.archive_issue_threads(repo, int(tail))
                            if archived:
                                fixes.append(f"archived stale thread(s) for {repo.name}#{tail}")
            except Exception:  # noqa: BLE001
                pass

    return fixes
