"""First-class T3 Code CLI driver (works on macOS & Linux, desktop & headless)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..config import FactoryConfig, ModelConfig, RepoConfig, factory_root
from . import BaseDriver, DriverError


class T3Driver(BaseDriver):
    name = "t3"

    def __init__(
        self,
        config: FactoryConfig,
        state_dir: Path | None = None,
        t3_bin: str = "t3",
    ) -> None:
        super().__init__(config, state_dir=state_dir)
        self.t3_bin = t3_bin

    def _run(
        self,
        args: list[str],
        stdin_text: str | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            [self.t3_bin, *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            check=False,
        )
        if check and res.returncode != 0:
            raise DriverError(
                f"t3 {' '.join(args[:3])} failed ({res.returncode}): {res.stderr.strip() or res.stdout.strip()}"
            )
        return res

    def _project_arg(self, repo: RepoConfig) -> str:
        if repo.t3_project:
            return repo.t3_project
        if repo.local_clone:
            return str(repo.local_clone)
        raise DriverError(f"Repo {repo.name} needs either t3_project or local_clone")

    def is_available(self) -> tuple[bool, str]:
        if not shutil.which(self.t3_bin):
            return False, f"'{self.t3_bin}' binary not found in PATH"
        probe_project = str(self.config.driver_options.get("t3_probe_project") or factory_root())
        res = self._run(["thread", "list", "--project", probe_project, "--json"], check=False)
        if res.returncode == 0:
            return True, "T3 Code server reachable"
        # Fall back to checking whether `t3 status` reports a running server/service
        status_res = self._run(["status"], check=False)
        stderr = (res.stderr or res.stdout).strip()
        if "not found" in stderr.lower() and "project" in stderr.lower():
            return True, "T3 Code server reachable (probe project not registered yet)"
        if status_res.returncode == 0 and "running" in status_res.stdout.lower():
            return True, "T3 Code service running"
        return False, stderr or "T3 Code server is not running"

    def find_worker(self, repo: RepoConfig, title: str) -> str | None:
        project = self._project_arg(repo)
        res = self._run(["thread", "list", "--project", project, "--json"], check=False)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        try:
            threads = json.loads(res.stdout)
        except json.JSONDecodeError:
            return None
        if not isinstance(threads, list):
            return None
        for thread in threads:
            if isinstance(thread, dict) and thread.get("title") == title:
                tid = thread.get("threadId") or thread.get("id")
                if tid:
                    return str(tid)
        return None

    def _model_flags(self, model: ModelConfig) -> list[str]:
        flags: list[str] = []
        if model.provider and model.model:
            flags.extend(["--provider", model.provider, "--model", model.model])
            for key, val in model.options.items():
                flags.extend(["--option", f"{key}={val}"])
        elif model.model:
            flags.extend(["--model", model.model])
        return flags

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
        project = self._project_arg(repo)
        # Ensure origin/<start_branch> is fresh in local_clone if configured.
        if repo.local_clone and repo.local_clone.exists():
            subprocess.run(
                ["git", "-C", str(repo.local_clone), "fetch", "origin", start_branch],
                capture_output=True,
                text=True,
                check=False,
            )

        args = [
            "thread",
            "start",
            "--title",
            title,
            *self._model_flags(model),
            "--worktree",
            f"origin/{start_branch}",
            "--branch",
            branch_name,
            "--json",
            project,
            "-",
        ]
        res = self._run(args, stdin_text=prompt)
        return _extract_thread_id(res.stdout)

    def send_to_worker(
        self,
        repo: RepoConfig,
        worker_ref: str,
        prompt: str,
        model: ModelConfig,
    ) -> str:
        self._run(["thread", "send", worker_ref, "-"], stdin_text=prompt)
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
        target = project or str(cwd)
        args = [
            "thread",
            "start",
            "--title",
            title,
            *self._model_flags(model),
            "--wait",
            "--json",
        ]
        if output_schema_path is not None:
            args.extend(["--output-schema", str(output_schema_path)])
        args.extend([target, "-"])

        res = self._run(args, stdin_text=prompt)
        return _extract_one_shot_output(res.stdout)


def _extract_thread_id(stdout: str) -> str:
    text = stdout.strip()
    if not text:
        return ""
    try:
        data: Any = json.loads(text)
    except json.JSONDecodeError:
        return text.splitlines()[-1].strip()
    if isinstance(data, dict):
        return str(data.get("threadId") or data.get("id") or text)
    return text


def _extract_one_shot_output(stdout: str) -> str:
    text = stdout.strip()
    if not text:
        return ""
    try:
        data: Any = json.loads(text)
    except json.JSONDecodeError:
        return text
    if isinstance(data, dict):
        if "output" in data and data["output"] is not None:
            out = data["output"]
            return out if isinstance(out, str) else json.dumps(out)
        for key in ("reply", "text", "message", "content"):
            if key in data and data[key]:
                val = data[key]
                return val if isinstance(val, str) else json.dumps(val)
    return text
