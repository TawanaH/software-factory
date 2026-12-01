"""Headless OpenAI Codex CLI driver."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from ..config import FactoryConfig, ModelConfig, RepoConfig
from . import (
    BaseDriver,
    DriverError,
    SessionRegistry,
    ensure_git_worktree,
    worktree_path_for,
)


class CodexCliDriver(BaseDriver):
    name = "codex-cli"

    def __init__(
        self,
        config: FactoryConfig,
        state_dir: Path | None = None,
        codex_bin: str = "codex",
    ) -> None:
        super().__init__(config, state_dir=state_dir)
        self.codex_bin = codex_bin
        self.sessions = SessionRegistry(self.state_dir)

    def is_available(self) -> tuple[bool, str]:
        if not shutil.which(self.codex_bin):
            return False, f"'{self.codex_bin}' CLI not found in PATH"
        return True, "Codex CLI available"

    def find_worker(self, repo: RepoConfig, title: str) -> str | None:
        return title if self.sessions.get(title) else None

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
        if not repo.local_clone:
            raise DriverError(f"Repo {repo.name} requires local_clone for codex-cli driver")
        wt = ensure_git_worktree(
            repo.local_clone,
            worktree_path_for(self.state_dir, repo, issue_num),
            start_branch,
            branch_name,
        )
        self._spawn_async(title, wt, prompt, model)
        self.sessions.set(title, {"title": title, "worktree": str(wt), "branch": branch_name})
        return title

    def send_to_worker(
        self,
        repo: RepoConfig,
        worker_ref: str,
        prompt: str,
        model: ModelConfig,
    ) -> str:
        entry = self.sessions.get(worker_ref)
        if not entry or not entry.get("worktree"):
            raise DriverError(f"No tracked worktree for worker '{worker_ref}'")
        self._spawn_async(worker_ref, Path(entry["worktree"]), prompt, model)
        return worker_ref

    def _spawn_async(self, title: str, cwd: Path, prompt: str, model: ModelConfig) -> None:
        logs_dir = self.state_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in title)
        log_path = logs_dir / f"{safe}.log"
        prompt_path = logs_dir / f"{safe}.prompt.txt"
        prompt_path.write_text(prompt, encoding="utf-8")

        cmd = [self.codex_bin, "exec", "--full-auto", "-C", str(cwd)]
        if model.model:
            cmd.extend(["-m", model.model])
        cmd.append("-")

        with prompt_path.open("r", encoding="utf-8") as stdin_fh, log_path.open("ab") as log_fh:
            subprocess.Popen(
                cmd,
                stdin=stdin_fh,
                stdout=log_fh,
                stderr=log_fh,
                start_new_session=True,
            )

    def run_one_shot(
        self,
        cwd: Path,
        prompt: str,
        model: ModelConfig,
        title: str,
        output_schema_path: Path | None = None,
        project: str | None = None,
    ) -> str:
        cmd = [self.codex_bin, "exec", "--sandbox", "read-only", "-C", str(cwd)]
        if model.model:
            cmd.extend(["-m", model.model])
        if output_schema_path is not None:
            cmd.extend(["--output-schema", str(output_schema_path)])
        cmd.append("-")

        res = subprocess.run(cmd, input=prompt, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise DriverError(f"codex exec failed ({res.returncode}): {res.stderr.strip()}")
        return res.stdout.strip()
