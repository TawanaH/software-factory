"""Generic Bring-Your-Own-ADE command driver configured via config.json."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from ..config import FactoryConfig, ModelConfig, RepoConfig
from . import (
    BaseDriver,
    DriverError,
    SessionRegistry,
    ensure_git_worktree,
    worktree_path_for,
)


class CommandDriver(BaseDriver):
    """Pluggable driver for any external ADE/orchestrator (OpenCode, Cursor CLI, etc.).

    Configured via config.json `driver_options`:
      - check_cmd (optional): shell command exiting 0 when ADE is ready
      - launch_cmd (required): shell command to launch a worker asynchronously
      - send_cmd (optional): shell command to send a follow-up (defaults to launch_cmd)
      - one_shot_cmd (optional): synchronous shell command printing agent output to stdout
    """

    name = "command"

    def __init__(self, config: FactoryConfig, state_dir: Path | None = None) -> None:
        super().__init__(config, state_dir=state_dir)
        self.sessions = SessionRegistry(self.state_dir)

    def _opt(self, key: str) -> str:
        return str(self.config.driver_options.get(key) or "").strip()

    def is_available(self) -> tuple[bool, str]:
        if not self._opt("launch_cmd"):
            return False, "driver_options.launch_cmd is required for the 'command' driver"
        check_cmd = self._opt("check_cmd")
        if not check_cmd:
            return True, "Custom command driver configured"
        res = subprocess.run(check_cmd, shell=True, capture_output=True, text=True, check=False)
        if res.returncode == 0:
            return True, "Custom ADE check passed"
        return False, res.stderr.strip() or f"check_cmd exited {res.returncode}"

    def find_worker(self, repo: RepoConfig, title: str) -> str | None:
        return title if self.sessions.get(title) else None

    def _env(
        self,
        *,
        title: str,
        cwd: Path,
        prompt_file: Path,
        model: ModelConfig,
        repo: RepoConfig | None = None,
        issue_num: int | None = None,
        start_branch: str = "",
        branch_name: str = "",
        schema_file: Path | None = None,
    ) -> dict[str, str]:
        env = dict(os.environ)
        env.update(
            {
                "FACTORY_TITLE": title,
                "FACTORY_WORKTREE": str(cwd),
                "FACTORY_PROMPT_FILE": str(prompt_file),
                "FACTORY_PROVIDER": model.provider,
                "FACTORY_MODEL": model.model,
                "FACTORY_REPO": repo.name if repo else "",
                "FACTORY_ISSUE": str(issue_num) if issue_num is not None else "",
                "FACTORY_START": start_branch,
                "FACTORY_BRANCH": branch_name,
                "FACTORY_SCHEMA_FILE": str(schema_file) if schema_file else "",
            }
        )
        return env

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
        launch_cmd = self._opt("launch_cmd")
        if not launch_cmd:
            raise DriverError("driver_options.launch_cmd is not configured")
        if not repo.local_clone:
            raise DriverError(f"Repo {repo.name} requires local_clone for command driver")

        wt = ensure_git_worktree(
            repo.local_clone,
            worktree_path_for(self.state_dir, repo, issue_num),
            start_branch,
            branch_name,
        )
        logs_dir = self.state_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in title)
        prompt_path = logs_dir / f"{safe}.prompt.txt"
        prompt_path.write_text(prompt, encoding="utf-8")

        env = self._env(
            title=title,
            cwd=wt,
            prompt_file=prompt_path,
            model=model,
            repo=repo,
            issue_num=issue_num,
            start_branch=start_branch,
            branch_name=branch_name,
        )
        res = subprocess.run(
            launch_cmd, shell=True, cwd=str(wt), env=env, capture_output=True, text=True, check=False
        )
        if res.returncode != 0:
            raise DriverError(f"launch_cmd failed ({res.returncode}): {res.stderr.strip()}")
        self.sessions.set(title, {"title": title, "worktree": str(wt), "branch": branch_name})
        return title

    def send_to_worker(
        self,
        repo: RepoConfig,
        worker_ref: str,
        prompt: str,
        model: ModelConfig,
    ) -> str:
        send_cmd = self._opt("send_cmd") or self._opt("launch_cmd")
        if not send_cmd:
            raise DriverError("driver_options.send_cmd / launch_cmd is not configured")
        entry = self.sessions.get(worker_ref)
        if not entry or not entry.get("worktree"):
            raise DriverError(f"No tracked worktree for worker '{worker_ref}'")
        wt = Path(entry["worktree"])

        logs_dir = self.state_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in worker_ref)
        prompt_path = logs_dir / f"{safe}.prompt.txt"
        prompt_path.write_text(prompt, encoding="utf-8")

        env = self._env(
            title=worker_ref,
            cwd=wt,
            prompt_file=prompt_path,
            model=model,
            repo=repo,
            branch_name=str(entry.get("branch") or ""),
        )
        res = subprocess.run(
            send_cmd, shell=True, cwd=str(wt), env=env, capture_output=True, text=True, check=False
        )
        if res.returncode != 0:
            raise DriverError(f"send_cmd failed ({res.returncode}): {res.stderr.strip()}")
        return worker_ref

    def run_one_shot(
        self,
        cwd: Path,
        prompt: str,
        model: ModelConfig,
        title: str,
        output_schema_path: Path | None = None,
        project: str | None = None,
    ) -> str:
        one_shot_cmd = self._opt("one_shot_cmd")
        if not one_shot_cmd:
            raise DriverError("driver_options.one_shot_cmd is required for review/retro")
        with tempfile.NamedTemporaryFile("w", suffix=".prompt.txt", delete=False, encoding="utf-8") as tf:
            tf.write(prompt)
            prompt_path = Path(tf.name)
        try:
            env = self._env(
                title=title,
                cwd=cwd,
                prompt_file=prompt_path,
                model=model,
                schema_file=output_schema_path,
            )
            res = subprocess.run(
                one_shot_cmd,
                shell=True,
                cwd=str(cwd),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                raise DriverError(f"one_shot_cmd failed ({res.returncode}): {res.stderr.strip()}")
            return res.stdout.strip()
        finally:
            prompt_path.unlink(missing_ok=True)
