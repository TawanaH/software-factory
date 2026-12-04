"""Configuration loading for software-factory.

Private repo configs and machine-specific model settings live outside the git
checkout (default: ~/.config/software-factory, override via SOFTWARE_FACTORY_HOME)
so the same repo can be shared publicly and pulled cleanly across personal and
work machines.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_LABELS = {
    "queue": "factory",
    "in_progress": "factory:in-progress",
    "pr_open": "factory:pr-open",
    "blocked": "factory:blocked",
    "complex": "factory:complex",
    "urgent": "factory:urgent",
    "auto_merge": "factory:auto-merge",
}


def factory_root() -> Path:
    return Path(__file__).resolve().parents[2]


def config_home() -> Path:
    env = os.environ.get("SOFTWARE_FACTORY_HOME")
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "software-factory"


def state_home() -> Path:
    env = os.environ.get("SOFTWARE_FACTORY_STATE")
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "software-factory"


@dataclass
class ModelConfig:
    provider: str = "claudeAgent"
    model: str = "claude-sonnet-5-5"
    options: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ModelConfig":
        if not data:
            return cls()
        return cls(
            provider=str(data.get("provider") or data.get("instanceId") or "claudeAgent"),
            model=str(data.get("model") or "claude-sonnet-5-5"),
            options={str(k): str(v) for k, v in (data.get("options") or {}).items()},
        )


@dataclass
class ReviewConfig:
    enabled: bool = True
    max_rounds: int = 2
    skip_max_lines: int = 25
    block_on_stubs: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ReviewConfig":
        if not data:
            return cls()
        return cls(
            enabled=bool(data.get("enabled", True)),
            max_rounds=int(data.get("max_rounds", 2)),
            skip_max_lines=int(data.get("skip_max_lines", 25)),
            block_on_stubs=bool(data.get("block_on_stubs", True)),
        )


@dataclass
class RetroConfig:
    enabled: bool = True
    hour: int = 21
    minute: int = 0
    open_factory_issues: bool = False
    auto_queue: bool = False
    factory_repo: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "RetroConfig":
        if not data:
            return cls()
        return cls(
            enabled=bool(data.get("enabled", True)),
            hour=int(data.get("hour", 21)),
            minute=int(data.get("minute", 0)),
            open_factory_issues=bool(data.get("open_factory_issues", False)),
            auto_queue=bool(data.get("auto_queue", False)),
            factory_repo=str(data.get("factory_repo", "")),
        )


@dataclass
class DashboardConfig:
    enabled: bool = True
    bind: str = "127.0.0.1"  # "127.0.0.1", "tailscale", or explicit host/IP
    port: int = 8765
    poll_seconds: int = 5
    host_label: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "DashboardConfig":
        if not data:
            return cls()
        return cls(
            enabled=bool(data.get("enabled", True)),
            bind=str(data.get("bind") or "127.0.0.1").strip(),
            port=int(data.get("port", 8765)),
            poll_seconds=max(2, int(data.get("poll_seconds", 5))),
            host_label=str(data.get("host_label") or "").strip(),
        )


@dataclass
class WatchConfig:
    active_seconds: int = 5
    idle_seconds: int = 30
    cooldown_seconds: int = 120

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "WatchConfig":
        if not data:
            return cls()
        active = max(3, int(data.get("active_seconds", 5)))
        idle = max(active, int(data.get("idle_seconds", 30)))
        cooldown = max(0, int(data.get("cooldown_seconds", 120)))
        return cls(active_seconds=active, idle_seconds=idle, cooldown_seconds=cooldown)


@dataclass
class SelfUpdateConfig:
    enabled: bool = True
    interval_minutes: int = 15
    branch: str = "main"
    gh_user: str = ""  # gh account to fetch as; empty uses git's own credentials

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "SelfUpdateConfig":
        if not data:
            return cls()
        return cls(
            enabled=bool(data.get("enabled", True)),
            interval_minutes=max(1, int(data.get("interval_minutes", 15))),
            branch=str(data.get("branch") or "main").strip(),
            gh_user=str(data.get("gh_user") or "").strip(),
        )


DEFAULT_NOTIFY_EVENTS = ["pr_ready", "blocked", "merge_refused", "escalated", "auto_merged"]


@dataclass
class NotificationConfig:
    webhook_url: str = ""
    desktop: bool = False  # templates turn it on; off here so library use and tests stay silent
    events: list[str] = field(default_factory=lambda: list(DEFAULT_NOTIFY_EVENTS))

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "NotificationConfig":
        if not data:
            return cls()
        events = data.get("events")
        return cls(
            webhook_url=str(data.get("webhook_url") or "").strip(),
            desktop=bool(data.get("desktop", False)),
            events=[str(e).strip() for e in events] if isinstance(events, list) else list(DEFAULT_NOTIFY_EVENTS),
        )


@dataclass
class FactoryConfig:
    driver: str = "t3"
    max_workers: int = 3
    stuck_timeout_hours: float = 4.0
    crash_timeout_minutes: float = 15.0
    lgtm_ci_wait_hours: float = 1.0
    ci_grace_seconds: int = 30
    max_watch_retries: int = 3
    max_auto_heals: int = 2
    worker_model: ModelConfig = field(
        default_factory=lambda: ModelConfig(
            provider="claudeAgent", model="claude-sonnet-5-5", options={"effort": "medium"}
        )
    )
    worker_complex_model: ModelConfig = field(
        default_factory=lambda: ModelConfig(
            provider="claudeAgent", model="claude-opus-5-5", options={"effort": "medium"}
        )
    )
    reviewer_model: ModelConfig = field(
        default_factory=lambda: ModelConfig(
            provider="claudeAgent", model="claude-sonnet-5-5", options={"effort": "high"}
        )
    )
    retro_model: ModelConfig = field(
        default_factory=lambda: ModelConfig(
            provider="claudeAgent", model="claude-haiku-5-5", options={"effort": "high"}
        )
    )
    labels: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_LABELS))
    review: ReviewConfig = field(default_factory=ReviewConfig)
    retro: RetroConfig = field(default_factory=RetroConfig)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    watch: WatchConfig = field(default_factory=WatchConfig)
    notifications: NotificationConfig = field(default_factory=NotificationConfig)
    self_update: SelfUpdateConfig = field(default_factory=SelfUpdateConfig)
    driver_options: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FactoryConfig":
        models = data.get("models") or {}
        labels = dict(DEFAULT_LABELS)
        labels.update({k: str(v) for k, v in (data.get("labels") or {}).items()})
        return cls(
            driver=str(data.get("driver", "t3")),
            max_workers=int(data.get("max_workers", 3)),
            stuck_timeout_hours=float(data.get("stuck_timeout_hours", 4.0)),
            crash_timeout_minutes=float(data.get("crash_timeout_minutes", 15.0)),
            lgtm_ci_wait_hours=float(data.get("lgtm_ci_wait_hours", 1.0)),
            ci_grace_seconds=max(0, int(data.get("ci_grace_seconds", 30))),
            max_watch_retries=int(data.get("max_watch_retries", 3)),
            max_auto_heals=int(data.get("max_auto_heals", 2)),
            worker_model=ModelConfig.from_dict(models.get("worker")),
            worker_complex_model=ModelConfig.from_dict(
                models.get("worker_complex") or models.get("worker")
            ),
            reviewer_model=ModelConfig.from_dict(models.get("reviewer") or models.get("worker")),
            retro_model=ModelConfig.from_dict(models.get("retro") or models.get("worker")),
            labels=labels,
            review=ReviewConfig.from_dict(data.get("review")),
            retro=RetroConfig.from_dict(data.get("retro")),
            dashboard=DashboardConfig.from_dict(data.get("dashboard")),
            watch=WatchConfig.from_dict(data.get("watch")),
            notifications=NotificationConfig.from_dict(data.get("notifications")),
            self_update=SelfUpdateConfig.from_dict(data.get("self_update")),
            driver_options=dict(data.get("driver_options") or {}),
        )


@dataclass
class PathReviewerRule:
    path_prefix: str
    reviewer: str


@dataclass
class PostMergeHook:
    """Declarative post-merge trigger configured per repo.

    Frontmatter formats supported under `post_merge_hooks:`:
      - issue: owner/target-repo | Title template | Body template | label1,label2
      - command: <shell command with {repo} {pr} {issue} {sha} {short_sha} {base} env/vars>
    """

    kind: str  # "issue" | "command"
    target_repo: str = ""
    title: str = ""
    body: str = ""
    labels: list[str] = field(default_factory=lambda: ["factory"])
    command: str = ""


def parse_post_merge_hook(entry: str) -> PostMergeHook | None:
    text = entry.strip()
    if not text:
        return None
    if text.startswith("command:"):
        cmd = text[len("command:") :].strip()
        return PostMergeHook(kind="command", command=cmd) if cmd else None
    if text.startswith("issue:"):
        rest = text[len("issue:") :].strip()
        parts = [p.strip() for p in rest.split("|")]
        if not parts or "/" not in parts[0]:
            return None
        target_repo = parts[0]
        title = parts[1] if len(parts) > 1 and parts[1] else "Follow-up after {repo}#{pr}"
        body = (
            parts[2]
            if len(parts) > 2 and parts[2]
            else "Triggered by merged PR {pr_url} (`{short_sha}` on `{base}`)."
        )
        labels = (
            [lbl.strip() for lbl in parts[3].split(",") if lbl.strip()]
            if len(parts) > 3 and parts[3]
            else ["factory"]
        )
        return PostMergeHook(
            kind="issue",
            target_repo=target_repo,
            title=title,
            body=body,
            labels=labels,
        )
    return None


@dataclass
class RepoConfig:
    name: str  # owner/repo
    file_path: Path
    base_branch: str = "main"
    local_clone: Path | None = None
    t3_project: str = ""
    merge_method: str = "squash"
    branch_protection: bool = False
    require_human_approval: bool = False
    auto_merge_on_lgtm: bool = True
    allow_auto_merge: bool = True
    preflight_commands: list[str] = field(default_factory=list)
    cleanup_commands: list[str] = field(default_factory=list)
    allowed_authors: list[str] = field(default_factory=list)
    protected_paths: list[PathReviewerRule] = field(default_factory=list)
    protected_test_patterns: list[str] = field(default_factory=list)
    post_merge_hooks: list[PostMergeHook] = field(default_factory=list)
    body: str = ""

    @property
    def short_name(self) -> str:
        return self.name.split("/", 1)[-1]

    def has_ci_workflows(self) -> bool:
        """True unless a local clone exists and clearly has no `.github/workflows` files."""
        if not self.local_clone or not self.local_clone.exists():
            return True
        wf_dir = self.local_clone / ".github" / "workflows"
        if not wf_dir.is_dir():
            return False
        return any(wf_dir.glob("*.yml")) or any(wf_dir.glob("*.yaml"))


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse a lightweight YAML-subset frontmatter block without third-party deps.

    Supports:
      key: value
      key:
        - item 1
        - item 2
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text

    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}, text

    data: dict[str, Any] = {}
    current_list_key: str | None = None

    for raw in lines[1:end_idx]:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_list_key is not None:
            item = _parse_scalar(stripped[2:].strip())
            data.setdefault(current_list_key, []).append(item)
            continue
        if ":" in raw:
            key, val = raw.split(":", 1)
            key = key.strip()
            val = val.strip()
            if val == "":
                data[key] = []
                current_list_key = key
            else:
                data[key] = _parse_scalar(val)
                current_list_key = None

    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    return data, body


def _parse_scalar(val: str) -> Any:
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part.strip()) for part in inner.split(",") if part.strip()]
    if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
        return val[1:-1]
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    return val


def load_factory_config(home: Path | None = None) -> FactoryConfig:
    home_dir = home or config_home()
    cfg_path = home_dir / "config.json"
    if not cfg_path.exists():
        return FactoryConfig()
    with cfg_path.open("r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        raise ValueError(f"{cfg_path} must contain a JSON object")
    return FactoryConfig.from_dict(raw)


def load_repo_config(path: Path) -> RepoConfig:
    text = path.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(text)

    repo_name = str(meta.get("repo") or "").strip()
    if not repo_name:
        for line in body.splitlines():
            m = re.match(r"^#\s+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\s*$", line.strip())
            if m:
                repo_name = m.group(1)
                break
    if "/" not in repo_name:
        raise ValueError(f"Missing valid 'repo: owner/name' in {path}")

    local_clone_raw = str(meta.get("local_clone") or "").strip()
    local_clone = Path(local_clone_raw).expanduser() if local_clone_raw else None

    protected_paths: list[PathReviewerRule] = []
    for entry in meta.get("protected_paths") or []:
        text_entry = str(entry)
        if ":" in text_entry:
            prefix, reviewer = text_entry.split(":", 1)
            protected_paths.append(
                PathReviewerRule(path_prefix=prefix.strip(), reviewer=reviewer.strip())
            )
        else:
            protected_paths.append(
                PathReviewerRule(path_prefix=text_entry.strip(), reviewer="a human reviewer")
            )

    post_merge_hooks: list[PostMergeHook] = []
    for entry in meta.get("post_merge_hooks") or []:
        hook = parse_post_merge_hook(str(entry))
        if hook is not None:
            post_merge_hooks.append(hook)

    merge_method = str(meta.get("merge_method") or "squash").strip().lower()
    if merge_method not in {"merge", "squash", "rebase"}:
        raise ValueError(f"Invalid merge_method '{merge_method}' in {path}")

    return RepoConfig(
        name=repo_name,
        file_path=path,
        base_branch=str(meta.get("base_branch") or "main").strip(),
        local_clone=local_clone,
        t3_project=str(meta.get("t3_project") or "").strip(),
        merge_method=merge_method,
        branch_protection=bool(meta.get("branch_protection", False)),
        require_human_approval=bool(meta.get("require_human_approval", False)),
        auto_merge_on_lgtm=bool(meta.get("auto_merge_on_lgtm", True)),
        allow_auto_merge=bool(meta.get("allow_auto_merge", True)),
        preflight_commands=[str(c) for c in (meta.get("preflight_commands") or [])],
        cleanup_commands=[str(c) for c in (meta.get("cleanup_commands") or [])],
        allowed_authors=[str(a).strip() for a in (meta.get("allowed_authors") or []) if str(a).strip()],
        protected_paths=protected_paths,
        protected_test_patterns=[
            str(p).strip() for p in (meta.get("protected_test_patterns") or []) if str(p).strip()
        ],
        post_merge_hooks=post_merge_hooks,
        body=body,
    )


def load_repo_configs(home: Path | None = None) -> list[RepoConfig]:
    home_dir = home or config_home()
    repos_dir = home_dir / "repos"
    if not repos_dir.exists():
        return []
    configs: list[RepoConfig] = []
    for md in sorted(repos_dir.glob("*.md")):
        if md.name.startswith(".") or md.name.endswith(".example.md"):
            continue
        configs.append(load_repo_config(md))
    return configs


def find_repo_config(repo_identifier: str, home: Path | None = None) -> RepoConfig | None:
    for cfg in load_repo_configs(home):
        if cfg.name == repo_identifier or cfg.short_name == repo_identifier:
            return cfg
    return None
