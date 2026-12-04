"""First-class T3 Code CLI driver (works on macOS & Linux, desktop & headless)."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from ..config import FactoryConfig, ModelConfig, RepoConfig, factory_root
from . import BaseDriver, DriverError, WorkerStatus

_RUNNING_STATES = {"running", "starting", "queued", "preparing"}
_FAILED_STATES = {"failed", "interrupted", "cancelled", "rolled_back"}


def _normalize_t3_state(thread: dict[str, Any]) -> str:
    if thread.get("settled"):
        return "settled"
    raw = str(thread.get("status") or "").lower()
    if raw in _RUNNING_STATES:
        return "running"
    if raw in _FAILED_STATES:
        return "failed"
    if raw in {"idle", "completed", "waiting"}:
        return "idle"
    return "unknown"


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
        self._avail_ok_until: float = 0.0
        self._avail_msg: str = ""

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
        if res.returncode != 0:
            self._avail_ok_until = 0.0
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
        if time.monotonic() < self._avail_ok_until:
            return True, self._avail_msg
        if not shutil.which(self.t3_bin):
            return False, f"'{self.t3_bin}' binary not found in PATH"
        probe_project = str(self.config.driver_options.get("t3_probe_project") or factory_root())
        res = self._run(["thread", "list", "--project", probe_project, "--json"], check=False)
        if res.returncode == 0:
            self._avail_ok_until = time.monotonic() + 60.0
            self._avail_msg = "T3 Code server reachable"
            return True, self._avail_msg
        status_res = self._run(["status"], check=False)
        stderr = (res.stderr or res.stdout).strip()
        if "not found" in stderr.lower() and "project" in stderr.lower():
            self._avail_ok_until = time.monotonic() + 60.0
            self._avail_msg = "T3 Code server reachable (probe project not registered yet)"
            return True, self._avail_msg
        if status_res.returncode == 0 and "running" in status_res.stdout.lower():
            self._avail_ok_until = time.monotonic() + 60.0
            self._avail_msg = "T3 Code service running"
            return True, self._avail_msg
        return False, stderr or "T3 Code server is not running"

    def _list_raw_threads(self, repo: RepoConfig) -> list[dict[str, Any]]:
        project = self._project_arg(repo)
        res = self._run(["thread", "list", "--project", project, "--json"], check=False)
        if res.returncode != 0 or not res.stdout.strip():
            return []
        try:
            threads = json.loads(res.stdout)
        except json.JSONDecodeError:
            return []
        if not isinstance(threads, list):
            return []
        return [t for t in threads if isinstance(t, dict) and not t.get("archived")]

    def list_workers(self, repo: RepoConfig) -> list[WorkerStatus]:
        workers: list[WorkerStatus] = []
        for thread in self._list_raw_threads(repo):
            title = str(thread.get("title") or "")
            if not title.startswith("factory "):
                continue
            tid = str(thread.get("threadId") or thread.get("id") or "")
            if not tid:
                continue
            workers.append(
                WorkerStatus(
                    ref=tid,
                    title=title,
                    state=_normalize_t3_state(thread),
                    model=str(thread.get("model") or ""),
                    provider=str(thread.get("providerInstanceId") or ""),
                    settled=bool(thread.get("settled", False)),
                    link=str(thread.get("link") or ""),
                    updated_at=str(thread.get("updatedAt") or ""),
                )
            )
        return workers

    def find_worker(self, repo: RepoConfig, title: str) -> str | None:
        matches = self._find_threads_by_titles(repo, {title})
        return matches[0] if matches else None

    def _find_threads_by_titles(self, repo: RepoConfig, titles: set[str]) -> list[str]:
        found: list[str] = []
        for thread in self._list_raw_threads(repo):
            if thread.get("title") in titles:
                tid = thread.get("threadId") or thread.get("id")
                if tid:
                    found.append(str(tid))
        return found

    def archive_threads_by_ids(self, repo: RepoConfig, thread_ids: list[str], label: str = "cleanup") -> list[str]:
        if not thread_ids:
            return []
        project = self._project_arg(repo)
        id_lines = "\n".join(f"- {tid}" for tid in thread_ids)
        prompt = (
            f"Archive each T3 thread below by calling `t3_thread_organize` with `action: \"archive\"` "
            "and the exact `threadId`, then archive this cleanup thread itself "
            "(`t3_thread_organize` with `action: \"archive\"`, omitting `threadId`), and reply `DONE`.\n\n"
            f"Thread IDs to archive:\n{id_lines}\n"
        )
        args = [
            "thread",
            "start",
            "--title",
            f"factory archive {label}",
            *self._model_flags(self.config.retro_model),
            "--json",
            project,
            "-",
        ]
        res = self._run(args, stdin_text=prompt, check=False)
        return thread_ids if res.returncode == 0 else []

    def archive_issue_threads(self, repo: RepoConfig, issue_num: int) -> list[str]:
        titles = {f"factory {repo.name}#{issue_num}", f"factory review {repo.name}#{issue_num}"}
        thread_ids = self._find_threads_by_titles(repo, titles)
        return self.archive_threads_by_ids(repo, thread_ids, label=f"{repo.name}#{issue_num}")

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
