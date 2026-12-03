"""ADE driver abstraction: T3 Code first-class + pluggable CLI/custom drivers."""

from __future__ import annotations

import json
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import FactoryConfig, ModelConfig, RepoConfig, state_home


class DriverError(RuntimeError):
    pass


@dataclass
class WorkerStatus:
    ref: str
    title: str
    state: str = "unknown"  # "running" | "idle" | "settled" | "failed" | "unknown"
    model: str = ""
    provider: str = ""
    settled: bool = False
    link: str = ""
    updated_at: str = ""



class BaseDriver(ABC):
    name: str = "base"

    def __init__(self, config: FactoryConfig, state_dir: Path | None = None) -> None:
        self.config = config
        self.state_dir = state_dir or state_home()

    @abstractmethod
    def is_available(self) -> tuple[bool, str]:
        """Return (ok, message) describing whether the ADE runtime is ready."""

    @abstractmethod
    def find_worker(self, repo: RepoConfig, title: str) -> str | None:
        """Find an existing worker thread/session reference by exact title."""

    @abstractmethod
    def launch_worker(
        self,
        repo: RepoConfig,
        issue_num: int,
        start_branch: str,
        branch_name: str,
        title: str,
        prompt: str,
        model: ModelConfig,
    ) -> str:
        """Launch a new worker in an isolated worktree and return its reference/ID."""

    @abstractmethod
    def send_to_worker(
        self,
        repo: RepoConfig,
        worker_ref: str,
        prompt: str,
        model: ModelConfig,
    ) -> str:
        """Send a follow-up message to an existing worker and return its reference/ID."""

    @abstractmethod
    def run_one_shot(
        self,
        cwd: Path,
        prompt: str,
        model: ModelConfig,
        title: str,
        output_schema_path: Path | None = None,
        project: str | None = None,
    ) -> str:
        """Run a synchronous, fresh-context agent turn (used by reviewer and retro)."""

    def archive_issue_threads(self, repo: RepoConfig, issue_num: int) -> list[str]:
        """Archive finished ADE threads for an issue once its PR is merged or closed."""
        return []

    def list_workers(self, repo: RepoConfig) -> list[WorkerStatus]:
        """Return live worker thread/session statuses for a repo (best-effort, 0 tokens)."""
        return []

    def get_worker_status(self, repo: RepoConfig, title: str) -> WorkerStatus | None:
        """Return live status for a single worker by exact title, if available."""
        for worker in self.list_workers(repo):
            if worker.title == title:
                return worker
        return None



def worktree_path_for(state_dir: Path, repo: RepoConfig, issue_num: int) -> Path:
    slug = repo.name.replace("/", "-")
    return state_dir / "worktrees" / f"{slug}-issue-{issue_num}"


def ensure_git_worktree(
    local_clone: Path,
    worktree_dir: Path,
    start_branch: str,
    branch_name: str,
) -> Path:
    """Create or reuse an isolated git worktree on branch_name based on origin/start_branch."""
    if not local_clone.exists():
        raise DriverError(f"local_clone does not exist: {local_clone}")

    worktree_dir.parent.mkdir(parents=True, exist_ok=True)
    if worktree_dir.exists():
        return worktree_dir

    subprocess.run(
        ["git", "-C", str(local_clone), "fetch", "origin", start_branch],
        capture_output=True,
        text=True,
        check=False,
    )

    remote_branch = subprocess.run(
        ["git", "-C", str(local_clone), "ls-remote", "--heads", "origin", branch_name],
        capture_output=True,
        text=True,
        check=False,
    )
    if remote_branch.returncode == 0 and remote_branch.stdout.strip():
        subprocess.run(
            ["git", "-C", str(local_clone), "fetch", "origin", branch_name],
            capture_output=True,
            text=True,
            check=False,
        )
        cmd = [
            "git",
            "-C",
            str(local_clone),
            "worktree",
            "add",
            "-B",
            branch_name,
            str(worktree_dir),
            f"origin/{branch_name}",
        ]
    else:
        cmd = [
            "git",
            "-C",
            str(local_clone),
            "worktree",
            "add",
            "-B",
            branch_name,
            str(worktree_dir),
            f"origin/{start_branch}",
        ]

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise DriverError(f"git worktree add failed: {res.stderr.strip()}")
    return worktree_dir


class SessionRegistry:
    """Persists worker title -> metadata mapping for headless CLI drivers."""

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / "sessions.json"

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")

    def get(self, title: str) -> dict[str, Any] | None:
        return self._load().get(title)

    def set(self, title: str, entry: dict[str, Any]) -> None:
        data = self._load()
        data[title] = entry
        self._save(data)

    def delete(self, title: str) -> None:
        data = self._load()
        if title in data:
            del data[title]
            self._save(data)


def get_driver(config: FactoryConfig, state_dir: Path | None = None) -> BaseDriver:
    from .claude_cli import ClaudeCliDriver
    from .codex_cli import CodexCliDriver
    from .command import CommandDriver
    from .t3 import T3Driver

    drivers: dict[str, type[BaseDriver]] = {
        "t3": T3Driver,
        "claude-cli": ClaudeCliDriver,
        "codex-cli": CodexCliDriver,
        "command": CommandDriver,
    }
    cls = drivers.get(config.driver)
    if cls is None:
        raise DriverError(
            f"Unknown driver '{config.driver}'. Supported: {', '.join(sorted(drivers))}"
        )
    return cls(config, state_dir=state_dir)
