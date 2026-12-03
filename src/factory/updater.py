"""Self-update (`factory self-update`): keep the live checkout on the latest tested commit.

Fetches the tracked branch, runs the test suite on the new commit in a throwaway
worktree, fast-forwards the checkout only if the tests pass, then re-applies the
schedule and runs doctor with the new code. Any failure raises UpdateError so the
caller can alert. A commit that failed its tests is not retried or re-alerted until
the branch moves, and post-update steps are retried until they succeed once.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .config import SelfUpdateConfig

TEST_COMMAND = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"]
# Together these stay under the systemd unit's TimeoutStartSec (1800s).
FETCH_TIMEOUT_SECONDS = 120
TEST_TIMEOUT_SECONDS = 600
LOCK_WAIT_SECONDS = 150
POST_UPDATE_TIMEOUT_SECONDS = 300


class UpdateError(RuntimeError):
    pass


def _git(root: Path, *args: str, env: dict[str, str] | None = None, timeout: float | None = None) -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise UpdateError(f"git {' '.join(args)} timed out after {timeout}s") from exc
    if res.returncode != 0:
        raise UpdateError(f"git {' '.join(args)} failed: {(res.stderr or res.stdout).strip()}")
    return res.stdout.strip()


def _fetch_env(gh_user: str) -> dict[str, str] | None:
    """Authenticate the fetch as `gh_user` without changing the active gh account."""
    if not gh_user:
        return None
    res = subprocess.run(
        ["gh", "auth", "token", "--hostname", "github.com", "--user", gh_user],
        capture_output=True,
        text=True,
        check=False,
    )
    token = res.stdout.strip()
    if res.returncode != 0 or not token:
        raise UpdateError(f"no gh token for {gh_user}: run `gh auth login` for that account")
    env = dict(os.environ)
    env.update(
        {
            "FACTORY_UPDATE_TOKEN": token,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": "credential.helper",
            "GIT_CONFIG_VALUE_1": '!f() { echo username=x-access-token; echo "password=$FACTORY_UPDATE_TOKEN"; }; f',
        }
    )
    return env


def _run_tests(root: Path, sha: str, test_command: list[str]) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="factory-update-"))
    worktree = tmp / "candidate"
    try:
        _git(root, "worktree", "add", "--detach", str(worktree), sha)
        env = dict(os.environ, PYTHONPATH=str(worktree / "src"))
        try:
            res = subprocess.run(
                test_command,
                cwd=str(worktree),
                env=env,
                capture_output=True,
                text=True,
                timeout=TEST_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise UpdateError(f"tests on {sha[:7]} timed out after {TEST_TIMEOUT_SECONDS}s") from exc
        if res.returncode != 0:
            tail = "\n".join((res.stdout + res.stderr).strip().splitlines()[-15:])
            raise UpdateError(f"tests failed on {sha[:7]}; not updating\n{tail}")
    finally:
        subprocess.run(
            ["git", "-C", str(root), "worktree", "remove", "--force", str(worktree)],
            capture_output=True,
            check=False,
        )
        shutil.rmtree(tmp, ignore_errors=True)
        subprocess.run(["git", "-C", str(root), "worktree", "prune"], capture_output=True, check=False)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def _fast_forward(root: Path, target: str, lock_path: Path) -> bool:
    """Fast-forward while holding the watcher's lock, so no pass sees half-updated files."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w", encoding="utf-8") as fh:
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(2)
        _git(root, "merge", "--ff-only", "--quiet", target)
        return True


def self_update(
    root: Path,
    config: SelfUpdateConfig,
    post_update: list[list[str]],
    state_dir: Path,
    test_command: list[str] = TEST_COMMAND,
) -> list[str]:
    """Update `root` to the tested tip of `config.branch`. Returns log lines."""
    failed_file = state_dir / "update_failed_sha"
    applied_file = state_dir / "update_applied_sha"
    branch = config.branch
    current = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if current != branch:
        raise UpdateError(f"{root} is on '{current}', not '{branch}'; switch it back to update")
    if _git(root, "status", "--porcelain"):
        raise UpdateError(f"{root} has uncommitted changes; commit or discard them to update")

    _git(
        root, "fetch", "--quiet", "origin", branch, env=_fetch_env(config.gh_user), timeout=FETCH_TIMEOUT_SECONDS
    )
    head = _git(root, "rev-parse", "HEAD")
    target = _git(root, "rev-parse", f"origin/{branch}")
    logs: list[str] = []
    if head != target:
        if _read(failed_file) == target:
            return [f"origin/{branch} is still at {target[:7]}, which failed its tests; waiting for a new commit"]
        ancestor = subprocess.run(
            ["git", "-C", str(root), "merge-base", "--is-ancestor", head, target], check=False
        )
        if ancestor.returncode != 0:
            raise UpdateError(f"local {branch} has diverged from origin/{branch}; fix it by hand")
        try:
            _run_tests(root, target, test_command)
        except UpdateError:
            state_dir.mkdir(parents=True, exist_ok=True)
            failed_file.write_text(target, encoding="utf-8")
            raise
        if not _fast_forward(root, target, state_dir / "watch.lock"):
            return [f"watcher busy for {LOCK_WAIT_SECONDS}s; will update to {target[:7]} next run"]
        logs.append(f"updated {head[:7]} -> {target[:7]}")

    current = _git(root, "rev-parse", "HEAD")
    if _read(applied_file) == current:
        return logs or [f"up to date at {current[:7]}"]
    # Run with the new code: this process still has the old modules loaded.
    for cmd in post_update:
        try:
            res = subprocess.run(
                cmd, cwd=str(root), capture_output=True, text=True, timeout=POST_UPDATE_TIMEOUT_SECONDS, check=False
            )
        except subprocess.TimeoutExpired as exc:
            raise UpdateError(f"at {current[:7]}, `{' '.join(cmd[1:])}` timed out; will retry next run") from exc
        if res.returncode != 0:
            out = (res.stdout + res.stderr).strip()
            raise UpdateError(f"at {current[:7]}, `{' '.join(cmd[1:])}` failed; will retry next run:\n{out}")
        logs.append(f"ran {' '.join(cmd[1:])}")
    state_dir.mkdir(parents=True, exist_ok=True)
    applied_file.write_text(current, encoding="utf-8")
    return logs


def notify_desktop(title: str, message: str) -> None:
    """Best-effort desktop alert; the journal/log keeps the full error either way."""
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "--urgency=critical", title, message], capture_output=True, check=False)
    elif shutil.which("osascript"):
        script = f"display notification {_applescript_str(message)} with title {_applescript_str(title)}"
        subprocess.run(["osascript", "-e", script], capture_output=True, check=False)


def _applescript_str(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
