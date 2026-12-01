"""Environment and configuration health check (`factory doctor`)."""

from __future__ import annotations

import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import config_home, load_factory_config, load_repo_configs, state_home
from .drivers import get_driver
from .github import GitHubClient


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
                    f"no repos in {cfg_dir / 'repos'} — copy templates/repo.example.md",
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

    # 7. OS scheduler status (warn-only)
    system = platform.system().lower()
    if system == "linux":
        res = subprocess.run(
            ["systemctl", "--user", "is-active", "software-factory-watch.timer"],
            capture_output=True,
            text=True,
            check=False,
        )
        active = res.returncode == 0
        checks.append(
            CheckItem(
                "scheduler",
                active,
                "systemd timer active" if active else "timer not active (run `factory install-schedule`)",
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
