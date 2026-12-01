"""Headless Claude Code CLI driver (works on Linux servers & macOS without T3)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..config import FactoryConfig, ModelConfig, RepoConfig
from . import (
    BaseDriver,
    DriverError,
    SessionRegistry,
    ensure_git_worktree,
    worktree_path_for,
)


class ClaudeCliDriver(BaseDriver):
    name = "claude-cli"

    def __init__(
        self,
        config: FactoryConfig,
        state_dir: Path | None = None,
        claude_bin: str = "claude",
    ) -> None:
        super().__init__(config, state_dir=state_dir)
        self.claude_bin = claude_bin
        self.sessions = SessionRegistry(self.state_dir)

    def is_available(self) -> tuple[bool, str]:
        if not shutil.which(self.claude_bin):
            return False, f"'{self.claude_bin}' CLI not found in PATH"
        return True, "Claude Code CLI available"

    def find_worker(self, repo: RepoConfig, title: str) -> str | None:
        entry = self.sessions.get(title)
        if not entry:
            return None
        return str(entry.get("title") or title)

    def _base_cmd(
        self,
        model: ModelConfig,
        output_schema_path: Path | None = None,
        session_id: str | None = None,
    ) -> list[str]:
        cmd = [
            self.claude_bin,
            "-p",
            "--dangerously-skip-permissions",
            "--output-format",
            "json",
        ]
        if model.model:
            cmd.extend(["--model", model.model])
        if session_id:
            cmd.extend(["--resume", session_id])
        if output_schema_path is not None:
            schema_text = output_schema_path.read_text(encoding="utf-8")
            cmd.extend(["--json-schema", schema_text])
        return cmd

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
            raise DriverError(f"Repo {repo.name} requires local_clone for claude-cli driver")
        wt = ensure_git_worktree(
            repo.local_clone,
            worktree_path_for(self.state_dir, repo, issue_num),
            start_branch,
            branch_name,
        )
        self._spawn_async(title, wt, prompt, model, session_id=None)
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
        wt = Path(entry["worktree"])
        session_id = entry.get("session_id")
        self._spawn_async(worker_ref, wt, prompt, model, session_id=session_id)
        return worker_ref

    def _spawn_async(
        self,
        title: str,
        cwd: Path,
        prompt: str,
        model: ModelConfig,
        session_id: str | None,
    ) -> None:
        logs_dir = self.state_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in title)
        log_path = logs_dir / f"{safe}.log"
        prompt_path = logs_dir / f"{safe}.prompt.txt"
        prompt_path.write_text(prompt, encoding="utf-8")

        cmd = self._base_cmd(model, session_id=session_id)
        with prompt_path.open("r", encoding="utf-8") as stdin_fh, log_path.open(
            "ab"
        ) as log_fh:
            subprocess.Popen(
                cmd,
                cwd=str(cwd),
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
        cmd = self._base_cmd(model, output_schema_path=output_schema_path)
        res = subprocess.run(
            cmd,
            cwd=str(cwd),
            input=prompt,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise DriverError(f"claude -p failed ({res.returncode}): {res.stderr.strip()}")
        return _extract_claude_output(res.stdout)


def _extract_claude_output(stdout: str) -> str:
    text = stdout.strip()
    if not text:
        return ""
    try:
        data: Any = json.loads(text)
    except json.JSONDecodeError:
        return text
    if isinstance(data, dict):
        if "structured_output" in data and data["structured_output"] is not None:
            return json.dumps(data["structured_output"])
        if "result" in data and data["result"] is not None:
            val = data["result"]
            return val if isinstance(val, str) else json.dumps(val)
    return text
