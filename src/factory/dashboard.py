"""Live Mission Control: multi-repo state collector, terminal board, static HTML snapshot, and tailnet web server.

Zero external dependencies (pure Python stdlib + self-contained HTML/CSS/JS).
On-demand caching ensures 0 GitHub API calls when no dashboard tab is open.
"""

from __future__ import annotations

import json
import platform
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__
from .config import FactoryConfig, RepoConfig, load_factory_config, load_repo_configs, state_home
from .dispatcher import branch_for_issue, worker_title
from .drivers import BaseDriver, WorkerStatus, get_driver
from .github import GitHubClient
from .telemetry import TelemetryStore, utc_now_iso
from .usage import collect_model_usage, collect_quota, lookup_issue_usage
from .watcher import WATCH_CACHE_FILE, read_watch_cache


def resolve_bind_host(bind: str) -> str:
    """Resolve 'tailscale' to the local Tailscale IPv4 address, or return bind as-is."""
    raw = (bind or "127.0.0.1").strip()
    if raw.lower() != "tailscale":
        return raw
    ts_bin = shutil.which("tailscale")
    if not ts_bin:
        raise RuntimeError("tailscale binary not found in PATH; use --bind 127.0.0.1 or an explicit IP.")
    res = subprocess.run([ts_bin, "ip", "-4"], capture_output=True, text=True, check=False)
    ip = res.stdout.strip().splitlines()[0].strip() if res.returncode == 0 and res.stdout.strip() else ""
    if not ip:
        raise RuntimeError(f"Could not determine Tailscale IPv4 address: {res.stderr.strip()}")
    return ip


def _extract_issue_num(branch: str) -> int | None:
    prefix = "factory/issue-"
    if branch.startswith(prefix) and branch[len(prefix) :].isdigit():
        return int(branch[len(prefix) :])
    return None


def _watch_timer_info() -> dict[str, Any]:
    sdir = state_home()
    last_ts_file = sdir / "last_dispatch_ts"
    last_dispatch = None
    if last_ts_file.exists():
        try:
            ts = float(last_ts_file.read_text(encoding="utf-8").strip())
            last_dispatch = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        except ValueError:
            pass

    active = None
    system = platform.system().lower()
    if system == "linux":
        for unit in ("software-factory-watch.service", "software-factory-watch.timer"):
            res = subprocess.run(
                ["systemctl", "--user", "is-active", unit],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0:
                active = True
                break
        else:
            active = False
    return {"active": active, "last_dispatch_at": last_dispatch}


def collect_live_state(
    config: FactoryConfig,
    repos: list[RepoConfig],
    gh: GitHubClient,
    driver: BaseDriver,
    telemetry: TelemetryStore,
    days: int = 7,
    live: bool = True,
    t3_db_path: str | Path | None = None,
    t3_logs_dir: str | Path | None = None,
    use_watch_cache: bool = True,
    cached_merged: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Build a complete, JSON-serializable snapshot of all watched repos, workers, and metrics."""
    labels = config.labels
    watch_labels = [
        labels["queue"],
        labels["in_progress"],
        labels["pr_open"],
        labels["blocked"],
    ]

    watch_cache: dict[str, Any] | None = None
    if live and use_watch_cache:
        candidate = read_watch_cache(telemetry.state_dir)
        if candidate is not None:
            age = time.time() - float(candidate.get("updated_at") or 0.0)
            max_age = max(20.0, float(config.watch.idle_seconds) + 10.0)
            if 0.0 <= age <= max_age:
                watch_cache = candidate

    model_usage = _safe_model_usage(config.driver, t3_db_path)
    quota = _safe_quota(config.driver, t3_logs_dir)

    summary = telemetry.summarize(days=days)
    recent_events = list(reversed(summary.get("events", [])[-30:]))
    summary_clean = {k: v for k, v in summary.items() if k != "events"}

    repo_cards: list[dict[str, Any]] = []
    action_needed: list[dict[str, Any]] = []
    total_in_progress = 0
    total_queued = 0
    total_blocked = 0
    total_pr_open = 0

    for repo in repos:
        queued: list[dict[str, Any]] = []
        in_progress: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        pr_open: list[dict[str, Any]] = []
        merged: list[dict[str, Any]] = []
        repo_error = ""

        workers_by_title: dict[str, WorkerStatus] = {}
        if live:
            cached_workers = ((watch_cache or {}).get("workers") or {}).get(repo.name)
            if isinstance(cached_workers, list):
                for raw_w in cached_workers:
                    if isinstance(raw_w, dict) and raw_w.get("title"):
                        w = WorkerStatus(
                            ref=str(raw_w.get("ref") or ""),
                            title=str(raw_w.get("title") or ""),
                            state=str(raw_w.get("state") or "unknown"),
                            model=str(raw_w.get("model") or ""),
                            provider=str(raw_w.get("provider") or ""),
                            settled=bool(raw_w.get("settled", False)),
                            link=str(raw_w.get("link") or ""),
                            updated_at=str(raw_w.get("updated_at") or ""),
                        )
                        workers_by_title[w.title] = w
            else:
                try:
                    for w in driver.list_workers(repo):
                        workers_by_title[w.title] = w
                except Exception:  # noqa: BLE001
                    pass

            try:
                cached_snaps = (watch_cache or {}).get("snapshots") or {}
                snap = (
                    cached_snaps[repo.name]
                    if isinstance(cached_snaps, dict) and repo.name in cached_snaps
                    else gh.watch_snapshot(repo.name, watch_labels)
                )
                repo_data = (snap.get("data") or {}).get("repository") or {}
                issue_nodes = ((repo_data.get("issues") or {}).get("nodes")) or []
                pr_nodes = ((repo_data.get("pullRequests") or {}).get("nodes")) or []

                prs_by_issue: dict[int, dict[str, Any]] = {}
                for pr in pr_nodes:
                    head = str(pr.get("headRefName") or "")
                    inum = _extract_issue_num(head)
                    if inum is not None:
                        commits = ((pr.get("commits") or {}).get("nodes")) or []
                        commit = (commits[0].get("commit") if commits else {}) or {}
                        ci = ((commit.get("statusCheckRollup") or {}).get("state") or "NONE").upper()
                        prs_by_issue[inum] = {
                            "number": pr.get("number"),
                            "title": pr.get("title") or "",
                            "url": pr.get("url") or f"https://github.com/{repo.name}/pull/{pr.get('number')}",
                            "base": pr.get("baseRefName") or repo.base_branch,
                            "mergeable": str(pr.get("mergeable") or "UNKNOWN").upper(),
                            "ci": ci,
                            "updated_at": pr.get("updatedAt") or "",
                        }

                for node in sorted(issue_nodes, key=lambda n: int(n.get("number", 0))):
                    inum = int(node.get("number", 0))
                    lbl_list = [
                        str(l.get("name") or "")
                        for l in ((node.get("labels") or {}).get("nodes") or [])
                        if isinstance(l, dict)
                    ]
                    lbl_set = set(lbl_list)
                    w = workers_by_title.get(worker_title(repo.name, inum))
                    pr_info = prs_by_issue.get(inum)

                    is_complex = labels["complex"] in lbl_set
                    is_urgent = labels.get("urgent", "factory:urgent") in lbl_set
                    is_auto = labels.get("auto_merge", "factory:auto-merge") in lbl_set
                    assigned_model = (
                        w.model
                        if (w and w.model)
                        else (config.worker_complex_model.model if is_complex else config.worker_model.model)
                    )

                    item = {
                        "repo": repo.name,
                        "number": inum,
                        "title": node.get("title") or f"Issue #{inum}",
                        "url": node.get("url") or f"https://github.com/{repo.name}/issues/{inum}",
                        "author": ((node.get("author") or {}).get("login")) or "",
                        "labels": lbl_list,
                        "urgent": is_urgent,
                        "complex": is_complex,
                        "auto_merge": is_auto,
                        "model": assigned_model,
                        "created_at": node.get("createdAt") or "",
                        "updated_at": node.get("updatedAt") or "",
                        "pr": pr_info,
                        "worker": (
                            {
                                "ref": w.ref,
                                "state": w.state,
                                "model": w.model,
                                "provider": w.provider,
                                "settled": w.settled,
                                "link": w.link,
                                "updated_at": w.updated_at,
                            }
                            if w
                            else None
                        ),
                    }

                    if labels["in_progress"] in lbl_set:
                        in_progress.append(item)
                    elif labels["blocked"] in lbl_set:
                        blocked.append(item)
                        action_needed.append(
                            {
                                "kind": "blocked",
                                "repo": repo.name,
                                "number": inum,
                                "title": item["title"],
                                "url": item["url"],
                                "detail": "Waiting for your reply on the issue",
                                "updated_at": item["updated_at"],
                            }
                        )
                    elif labels["pr_open"] in lbl_set:
                        pr_open.append(item)
                        if pr_info:
                            action_needed.append(
                                {
                                    "kind": "pr_ready",
                                    "repo": repo.name,
                                    "number": pr_info["number"],
                                    "issue": inum,
                                    "title": pr_info["title"] or item["title"],
                                    "url": pr_info["url"],
                                    "ci": pr_info["ci"],
                                    "mergeable": pr_info["mergeable"],
                                    "auto_merge": is_auto,
                                    "detail": "Ready for review / LGTM",
                                    "updated_at": pr_info["updated_at"] or item["updated_at"],
                                }
                            )
                    elif labels["queue"] in lbl_set:
                        queued.append(item)

                # Recent merged factory PRs for the Done lane (reused from cache between dispatches).
                if cached_merged is not None and repo.name in cached_merged:
                    merged = [dict(m) for m in cached_merged[repo.name]]
                else:
                    for p in gh.list_prs(repo.name, state="merged", limit=20):
                        head = str(p.get("headRefName") or "")
                        if not head.startswith("factory/"):
                            continue
                        merged.append(
                            {
                                "repo": repo.name,
                                "number": p.get("number"),
                                "issue": _extract_issue_num(head),
                                "title": p.get("title") or f"PR #{p.get('number')}",
                                "url": p.get("url") or f"https://github.com/{repo.name}/pull/{p.get('number')}",
                                "base": p.get("baseRefName") or repo.base_branch,
                                "merged_at": p.get("mergedAt") or p.get("updatedAt") or "",
                            }
                        )
                        if len(merged) >= 5:
                            break
            except Exception as exc:  # noqa: BLE001
                repo_error = str(exc)

        for lane_items in (in_progress, blocked, pr_open):
            for it in lane_items:
                it["token_usage"] = lookup_issue_usage(model_usage, repo.name, it["number"])
        for it in merged:
            it["token_usage"] = lookup_issue_usage(model_usage, repo.name, it.get("issue"))

        total_queued += len(queued)
        total_in_progress += len(in_progress)
        total_blocked += len(blocked)
        total_pr_open += len(pr_open)

        repo_cards.append(
            {
                "name": repo.name,
                "short_name": repo.short_name,
                "base_branch": repo.base_branch,
                "merge_method": repo.merge_method,
                "auto_merge_on_lgtm": repo.auto_merge_on_lgtm,
                "allow_auto_merge": repo.allow_auto_merge,
                "allowed_authors": repo.allowed_authors,
                "error": repo_error,
                "counts": {
                    "queued": len(queued),
                    "in_progress": len(in_progress),
                    "blocked": len(blocked),
                    "pr_open": len(pr_open),
                    "merged": len(merged),
                },
                "queued": queued,
                "in_progress": in_progress,
                "blocked": blocked,
                "pr_open": pr_open,
                "merged": merged,
            }
        )

    return {
        "generated_at": utc_now_iso(),
        "version": __version__,
        "host": config.dashboard.host_label or socket.gethostname(),
        "driver": config.driver,
        "max_workers": config.max_workers,
        "active_workers": total_in_progress,
        "poll_seconds": config.dashboard.poll_seconds,
        "watcher": _watch_timer_info(),
        "models": {
            "worker": config.worker_model.model,
            "worker_complex": config.worker_complex_model.model,
            "reviewer": config.reviewer_model.model,
            "retro": config.retro_model.model,
        },
        "totals": {
            "repos": len(repos),
            "queued": total_queued,
            "in_progress": total_in_progress,
            "blocked": total_blocked,
            "pr_open": total_pr_open,
            "action_needed": len(action_needed),
        },
        "action_needed": action_needed,
        "repos": repo_cards,
        "telemetry": summary_clean,
        "recent_events": recent_events,
        "model_usage": model_usage,
        "quota": quota,
    }


def _safe_model_usage(driver: str, t3_db_path: str | Path | None) -> dict[str, Any]:
    try:
        return collect_model_usage(driver=driver, t3_db_path=t3_db_path)
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": str(exc), "windows": {}, "by_issue": {}}


def _safe_quota(driver: str, logs_dir: str | Path | None) -> dict[str, Any]:
    try:
        return collect_quota(driver=driver, logs_dir=logs_dir)
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": str(exc), "providers": []}


def _fmt_tokens(n: int) -> str:
    for div, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "k")):
        if n >= div:
            return f"{n / div:.1f}{suffix}"
    return str(n)


def format_terminal_status(state: dict[str, Any]) -> str:
    lines: list[str] = []
    totals = state["totals"]
    models = state["models"]
    tel = state["telemetry"]

    lines.append(
        f"software-factory v{state['version']}  |  host={state['host']}  |  "
        f"driver={state['driver']}  |  workers={state['active_workers']}/{state['max_workers']}"
    )
    lines.append(
        f"  models: worker={models['worker']}  complex={models['worker_complex']}  "
        f"reviewer={models['reviewer']}  retro={models['retro']}"
    )
    lines.append(
        f"  repos ({totals['repos']}): "
        f"queued={totals['queued']}  in-progress={totals['in_progress']}  "
        f"blocked={totals['blocked']}  pr-open={totals['pr_open']}"
    )

    if state["action_needed"]:
        lines.append("\nAction Needed (Your Turn):")
        for act in state["action_needed"]:
            if act["kind"] == "blocked":
                lines.append(f"  [BLOCKED] {act['repo']}#{act['number']}  {act['title']}  ({act['url']})")
            else:
                ci = act.get("ci", "NONE")
                lines.append(
                    f"  [PR-OPEN] {act['repo']}#{act['number']}  CI={ci}  {act['title']}  ({act['url']})"
                )

    for r in state["repos"]:
        c = r["counts"]
        err = f"  ERROR: {r['error']}" if r["error"] else ""
        lines.append(
            f"\n{r['name']}  (q={c['queued']} run={c['in_progress']} blk={c['blocked']} pr={c['pr_open']}){err}"
        )
        for item in r["in_progress"]:
            wstate = (item.get("worker") or {}).get("state", "running")
            lines.append(f"  [RUN ] #{item['number']}  {item['model']} ({wstate})  {item['title']}")
        for item in r["blocked"]:
            lines.append(f"  [BLK ] #{item['number']}  {item['title']}  {item['url']}")
        for item in r["pr_open"]:
            pr = item.get("pr") or {}
            lines.append(
                f"  [PR  ] #{item['number']} -> PR #{pr.get('number', '?')} "
                f"(CI={pr.get('ci', '?')}, {pr.get('mergeable', '?')})  {item['title']}"
            )
        for item in r["queued"]:
            tags = []
            if item["urgent"]:
                tags.append("URGENT")
            if item["complex"]:
                tags.append("COMPLEX")
            if item["auto_merge"]:
                tags.append("AUTO")
            tag_str = f" [{','.join(tags)}]" if tags else ""
            lines.append(f"  [QUE ] #{item['number']}{tag_str}  {item['title']}")
        if not (r["in_progress"] or r["blocked"] or r["pr_open"] or r["queued"]):
            lines.append("  (idle)")

    rate = tel.get("first_pass_lgtm_rate")
    auto_rate = tel.get("autonomy_rate")
    cyc = tel.get("median_cycle_minutes")
    lines.append(f"\nLast {tel.get('window_days', 7)} day(s) telemetry:")
    lines.append(
        f"  merged={tel.get('total_merges', 0)}  "
        f"first-pass={f'{rate*100:.0f}%' if rate is not None else 'n/a'}  "
        f"autonomy={f'{auto_rate*100:.0f}%' if auto_rate is not None else 'n/a'}  "
        f"median-cycle={f'{cyc:.1f}m' if cyc is not None else 'n/a'}  "
        f"auto-heals={tel.get('auto_healed_count', 0)}"
    )
    if tel.get("reviewer_categories"):
        lines.append(f"  reviewer flags: {tel['reviewer_categories']}")

    quota = state.get("quota") or {}
    for prov in quota.get("providers") or []:
        parts = [
            f"{w['label']} {w['used_pct']:.0f}% used" + (" (reset since)" if w.get("reset") else "")
            for w in prov.get("windows", [])
            if w.get("used_pct") is not None
        ]
        if parts:
            lines.append(f"  quota[{prov['provider']}]: " + ", ".join(parts))

    usage = state.get("model_usage") or {}
    day = ((usage.get("windows") or {}).get("24h") or {}).get("all") if usage.get("available") else None
    if day and day.get("models"):
        lines.append("\nT3 model usage (24h, all threads):")
        for m in day["models"]:
            hit = m.get("cache_hit_rate")
            lines.append(
                f"  {m['model']:<32} turns={m['turns']:<5} total={_fmt_tokens(m['total_tokens']):<7} "
                f"out={_fmt_tokens(m['output_tokens']):<7} cache={f'{hit*100:.0f}%' if hit is not None else 'n/a'}"
            )
    return "\n".join(lines)


def render_dashboard_html(
    initial_state: dict[str, Any] | None = None,
    live_mode: bool = False,
    poll_seconds: int = 5,
) -> str:
    """Render the self-contained Mission Control HTML page.

    In live_mode=True, polls /api/state every poll_seconds (slower when all lanes idle, paused when hidden).
    In live_mode=False, renders initial_state statically with zero network calls.
    """
    embedded = json.dumps(initial_state or {}, separators=(",", ":")).replace("</", "<\\/")
    live_flag = "true" if live_mode else "false"
    return _DASHBOARD_HTML_TEMPLATE.replace("__INITIAL_STATE__", embedded).replace(
        "__LIVE_MODE__", live_flag
    ).replace("__POLL_SECONDS__", str(max(2, int(poll_seconds))))


class _StateCache:
    """Thread-safe on-demand cache so idle tabs cost 0 GitHub API calls.

    Automatically invalidates whenever the watcher daemon publishes a newer
    `watch_cache.json` so PR/issue lane moves show up immediately.
    """

    def __init__(self, ttl_seconds: int = 5, days: int = 7, state_dir: Path | None = None) -> None:
        self.ttl_seconds = max(2, ttl_seconds)
        self.days = days
        self.state_dir = state_dir
        self._lock = threading.Lock()
        self._cached: dict[str, Any] | None = None
        self._fetched_at: float = 0.0
        self._watch_cache_mtime: float = 0.0
        self._merged_by_repo: dict[str, list[dict[str, Any]]] = {}
        self._merged_fetched_at: float = 0.0
        self._dispatch_mtime: float = 0.0

    def _file_mtime(self, name: str) -> float:
        p = (self.state_dir or state_home()) / name
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    def get(self, force: bool = False) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            watch_mtime = self._file_mtime(WATCH_CACHE_FILE)
            watch_advanced = watch_mtime > self._watch_cache_mtime
            min_interval = 2.0 if force else float(self.ttl_seconds)
            if self._cached is not None and not watch_advanced and (now - self._fetched_at) < min_interval:
                return self._cached

            dispatch_mtime = self._file_mtime("last_dispatch_ts")
            merged_stale = (
                force
                or not self._merged_by_repo
                or dispatch_mtime > self._dispatch_mtime
                or (now - self._merged_fetched_at) >= 60.0
            )
            merged_arg = None if merged_stale else self._merged_by_repo

            config = load_factory_config()
            repos = load_repo_configs()
            gh = GitHubClient()
            driver = get_driver(config)
            telemetry = TelemetryStore(self.state_dir)
            state = collect_live_state(
                config=config,
                repos=repos,
                gh=gh,
                driver=driver,
                telemetry=telemetry,
                days=self.days,
                live=True,
                use_watch_cache=not force,
                cached_merged=merged_arg,
            )
            if merged_stale:
                self._merged_by_repo = {
                    r["name"]: list(r.get("merged") or []) for r in state.get("repos") or []
                }
                self._merged_fetched_at = time.monotonic()
                self._dispatch_mtime = dispatch_mtime
            self._cached = state
            self._fetched_at = time.monotonic()
            self._watch_cache_mtime = watch_mtime
            return state


def make_dashboard_server(
    host: str,
    port: int,
    poll_seconds: int = 5,
    days: int = 7,
) -> ThreadingHTTPServer:
    cache = _StateCache(ttl_seconds=poll_seconds, days=days)
    page_bytes = render_dashboard_html(initial_state=None, live_mode=True, poll_seconds=poll_seconds).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, code: int, content_type: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            if path == "/healthz" or path.endswith("/healthz"):
                self._send(HTTPStatus.OK, "application/json", b'{"ok":true}')
                return
            if path == "/api/state" or path.endswith("/api/state"):
                force = "refresh=1" in query
                try:
                    data = cache.get(force=force)
                    payload = json.dumps(data, separators=(",", ":")).encode("utf-8")
                    self._send(HTTPStatus.OK, "application/json; charset=utf-8", payload)
                except Exception as exc:  # noqa: BLE001
                    err = json.dumps({"error": str(exc)}).encode("utf-8")
                    self._send(HTTPStatus.INTERNAL_SERVER_ERROR, "application/json", err)
                return
            if path in ("/", "/index.html") or not path.endswith((".ico", ".png", ".js", ".css")):
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", page_bytes)
                return
            self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")

    class ReusableServer(ThreadingHTTPServer):
        allow_reuse_address = True

    return ReusableServer((host, port), Handler)


def serve_dashboard(
    bind: str = "127.0.0.1",
    port: int = 8765,
    poll_seconds: int = 15,
    days: int = 7,
) -> None:
    host = resolve_bind_host(bind)
    server = make_dashboard_server(host=host, port=port, poll_seconds=poll_seconds, days=days)
    print(f"software-factory Mission Control listening on http://{host}:{port} (poll={poll_seconds}s)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


_DASHBOARD_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en" data-theme="light">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<meta name="color-scheme" content="light dark" />
<title>Software Factory · Mission Control</title>
<style>
  :root, html[data-theme="light"] {
    --canvas: #f7f7f4;
    --surface: #ffffff;
    --soft: #fafaf7;
    --surface-2: #fafaf7;
    --surface-3: #efeee8;
    --strong: #e6e5e0;
    --fg: #26251e;
    --fg-2: #5a5852;
    --muted: #807d72;
    --faint: #a09c92;
    --line: #e6e5e0;
    --line-soft: #efeee8;
    --line-2: #cfcdc4;
    --accent: #26251e;
    --accent-2: #3d3b32;
    --on-accent: #ffffff;
    --ok: #1f8a65;
    --err: #cf2d56;
    --warn: #a86f22;
    --info: #3f6ea6;
    --purple: #7657a3;
    --t-think: #dfa88f;
    --t-grep: #9fc9a2;
    --t-read: #9fbbe0;
    --t-edit: #c0a8dd;
    --t-done: #c08532;
    --topbar: rgba(247, 247, 244, 0.86);
    --r-xl: 16px;
    --r-lg: 12px;
    --r-md: 8px;
    --r-sm: 6px;
    --r-xs: 4px;
    --sans: "CursorGothic", "Inter", system-ui, -apple-system, "Helvetica Neue", Helvetica, Arial, sans-serif;
    --mono: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    color-scheme: light;
  }
  html[data-theme="dark"] {
    --canvas: #14120b;
    --surface: #1b1912;
    --soft: #232018;
    --surface-2: #232018;
    --surface-3: #2e2b22;
    --strong: #2e2b22;
    --fg: #f3f2ed;
    --fg-2: #cbc8bd;
    --muted: #a39f94;
    --faint: #7a766b;
    --line: #2e2b22;
    --line-soft: #26231b;
    --line-2: #3d392e;
    --accent: #f3f2ed;
    --accent-2: #d8d5cb;
    --on-accent: #14120b;
    --ok: #4fb88f;
    --err: #e8577a;
    --warn: #d9a352;
    --info: #9fbbe0;
    --purple: #c0a8dd;
    --topbar: rgba(20, 18, 11, 0.86);
    color-scheme: dark;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; }
  body {
    background: var(--canvas);
    color: var(--fg-2);
    font-family: var(--sans);
    font-size: 14px;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
    font-feature-settings: "cv11", "ss01";
    transition: background-color .2s ease, color .2s ease;
  }
  body.embedded { background: transparent; }
  body.embedded .shell { padding: 0; }
  body.embedded .topbar { position: static; margin: 0 0 28px; border-radius: var(--r-lg); border: 1px solid var(--line); background: var(--surface); }
  body.embedded .hero { padding-top: 0; }
  a { color: inherit; text-decoration: none; }
  a:hover { color: var(--fg); }
  button { font: inherit; color: inherit; }
  b, strong { color: var(--fg); }
  .num { font-family: var(--mono); font-variant-numeric: tabular-nums; letter-spacing: 0; }
  .muted { color: var(--muted); }
  .faint { color: var(--faint); }

  /* ---------- Top bar ---------- */
  .topbar {
    position: sticky; top: 0; z-index: 10;
    background: var(--topbar);
    backdrop-filter: saturate(140%) blur(12px);
    -webkit-backdrop-filter: saturate(140%) blur(12px);
    border-bottom: 1px solid var(--line);
  }
  .topbar-inner {
    max-width: 1280px; margin: 0 auto; padding: 0 32px; min-height: 64px;
    display: flex; align-items: center; justify-content: space-between; gap: 16px 24px; flex-wrap: wrap;
  }
  .brand { display: flex; align-items: center; gap: 12px; min-width: 0; padding: 10px 0; }
  .logo { width: 26px; height: 26px; border-radius: var(--r-sm); flex: none; background: var(--accent); display: grid; place-items: center; }
  .logo svg { width: 14px; height: 14px; color: var(--on-accent); }
  .brand-text { min-width: 0; }
  .brand-title { font-size: 15px; font-weight: 500; color: var(--fg); letter-spacing: -0.01em; display: flex; align-items: center; gap: 8px; }
  .brand-title .sep { color: var(--line-2); font-weight: 400; }
  .brand-title .page { color: var(--muted); font-weight: 400; }
  .brand-meta { display: flex; flex-wrap: wrap; gap: 2px 14px; font-size: 12px; color: var(--muted); margin-top: 1px; }
  .brand-meta span { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
  .brand-meta .num { font-size: 11.5px; color: var(--fg-2); }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--faint); display: inline-block; flex: none; }
  .dot.ok { background: var(--ok); }
  .dot.warn { background: var(--t-done); }
  .dot.err { background: var(--err); }
  .dot.info, .dot.read { background: var(--t-read); }
  .dot.think { background: var(--t-think); }
  .dot.grep { background: var(--t-grep); }
  .dot.edit { background: var(--t-edit); }
  .dot.done { background: var(--t-done); }
  .dot.accent { background: var(--accent); }
  .pulse { position: relative; width: 8px; height: 8px; border-radius: 50%; background: var(--ok); flex: none; }
  .pulse::after {
    content: ""; position: absolute; inset: -4px; border-radius: 50%;
    border: 1.5px solid var(--ok); opacity: 0; animation: ring 2.4s cubic-bezier(.2,.7,.3,1) infinite;
  }
  .pulse.err { background: var(--err); }
  .pulse.err::after { display: none; }
  .pulse.idle { background: var(--faint); }
  .pulse.idle::after { display: none; }
  @keyframes ring { 0% { transform: scale(.6); opacity: .75; } 100% { transform: scale(1.8); opacity: 0; } }
  @media (prefers-reduced-motion: reduce) { .pulse::after { animation: none; } body { transition: none; } }

  .controls { display: flex; align-items: center; gap: 8px; padding: 10px 0; }
  .live-pill {
    display: inline-flex; align-items: center; gap: 9px; height: 34px; padding: 0 12px 0 11px;
    border: 1px solid var(--line); border-radius: 9999px; background: var(--surface);
    font-family: var(--mono); font-variant-numeric: tabular-nums; font-size: 11.5px; color: var(--fg-2); white-space: nowrap;
  }
  .live-track { width: 36px; height: 3px; border-radius: 3px; background: var(--surface-3); overflow: hidden; }
  .live-fill { height: 100%; width: 100%; background: var(--accent); border-radius: 3px; transition: width 1s linear; }
  .icon-btn {
    height: 34px; min-width: 34px; padding: 0 13px; display: inline-flex; align-items: center; justify-content: center; gap: 7px;
    border: 1px solid var(--line-2); background: var(--surface); border-radius: var(--r-md);
    font-size: 13px; font-weight: 500; color: var(--fg); cursor: pointer; line-height: 1;
    transition: background .15s, border-color .15s, color .15s;
  }
  .icon-btn:hover { background: var(--soft); border-color: var(--muted); }
  .icon-btn.primary { background: var(--accent); border-color: var(--accent); color: var(--on-accent); }
  .icon-btn.primary:hover { background: var(--accent-2); border-color: var(--accent-2); color: var(--on-accent); }
  .icon-btn:focus-visible, .seg button:focus-visible, .tab:focus-visible, a:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  .icon-btn svg { width: 14px; height: 14px; }
  .icon-btn.spin svg { animation: spin .8s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .kbd { font-family: var(--mono); font-size: 10px; opacity: .7; border: 1px solid currentColor; border-radius: var(--r-xs); padding: 0 4px; line-height: 14px; }

  /* ---------- Layout ---------- */
  .shell { max-width: 1280px; margin: 0 auto; padding: 0 32px 80px; }
  .hero { padding: 48px 0 32px; display: flex; align-items: flex-end; justify-content: space-between; gap: 16px 32px; flex-wrap: wrap; }
  .hero h1 { margin: 6px 0 0; font-size: 44px; font-weight: 400; line-height: 1.1; letter-spacing: -1.2px; color: var(--fg); }
  .hero p { margin: 10px 0 0; font-size: 16px; color: var(--muted); max-width: 560px; letter-spacing: 0.08px; }
  #content { display: flex; flex-direction: column; gap: 32px; }
  .panel { background: var(--surface); border: 1px solid var(--line); border-radius: var(--r-lg); }
  .panel-hd {
    display: flex; align-items: flex-end; justify-content: space-between; gap: 12px 16px; flex-wrap: wrap;
    padding: 20px 24px 16px; border-bottom: 1px solid var(--line);
  }
  .panel-bd { padding: 20px 24px; }
  .h { margin: 0; font-size: 22px; font-weight: 400; line-height: 1.3; letter-spacing: -0.3px; color: var(--fg); display: flex; align-items: center; gap: 10px; }
  .h .count { font-family: var(--mono); font-size: 12px; font-weight: 400; letter-spacing: 0; color: var(--muted); font-variant-numeric: tabular-nums; }
  .sub { font-size: 13px; color: var(--muted); }
  .panel-hd .sub { margin-top: 2px; }
  .eyebrow { font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.88px; color: var(--muted); }

  /* ---------- KPI strip ---------- */
  .kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; }
  .kpi { padding: 18px 20px 17px; min-width: 0; background: var(--surface); border: 1px solid var(--line); border-radius: var(--r-lg); }
  .kpi-l { font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.88px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .kpi-v { font-family: var(--mono); font-size: 28px; font-weight: 400; letter-spacing: -0.04em; line-height: 1.2; margin-top: 10px; color: var(--fg); font-variant-numeric: tabular-nums; }
  .kpi-v small { font-size: 14px; color: var(--faint); font-weight: 400; letter-spacing: 0; }
  .kpi-f { font-size: 12.5px; color: var(--muted); margin-top: 4px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .gauge { display: flex; gap: 4px; margin-top: 10px; }
  .gauge i { flex: 1; height: 4px; border-radius: 2px; background: var(--surface-3); }
  .gauge i.on { background: var(--accent); }
  .tone-ok { color: var(--ok) !important; }
  .tone-warn { color: var(--warn) !important; }
  .tone-err { color: var(--err) !important; }
  .tone-info { color: var(--info) !important; }
  .tone-accent { color: var(--accent) !important; }
  @media (max-width: 560px) { .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } }

  /* ---------- Roles ---------- */
  .roles { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 12px; padding: 16px 24px; }
  .role { display: inline-flex; align-items: center; height: 28px; border: 1px solid var(--line); border-radius: var(--r-md); background: var(--soft); overflow: hidden; font-size: 12.5px; }
  .role b { font-weight: 500; color: var(--muted); padding: 0 10px; border-right: 1px solid var(--line); height: 100%; display: inline-flex; align-items: center; }
  .role span { font-family: var(--mono); font-size: 12px; padding: 0 10px; color: var(--fg); }

  /* ---------- Badges ---------- */
  .badge {
    display: inline-flex; align-items: center; gap: 5px; height: 21px; padding: 0 9px; border-radius: 9999px;
    font-size: 11.5px; font-weight: 500; white-space: nowrap; border: 1px solid transparent;
    color: var(--fg); background: var(--strong); line-height: 1;
  }
  .badge::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: currentColor; display: none; }
  .badge.dotted::before { display: inline-block; }
  .b-ok { color: var(--ok); background: color-mix(in srgb, var(--ok) 10%, transparent); border-color: color-mix(in srgb, var(--ok) 22%, transparent); }
  .b-warn { color: var(--warn); background: color-mix(in srgb, var(--t-done) 13%, transparent); border-color: color-mix(in srgb, var(--t-done) 30%, transparent); }
  .b-err { color: var(--err); background: color-mix(in srgb, var(--err) 9%, transparent); border-color: color-mix(in srgb, var(--err) 22%, transparent); }
  .b-info { color: var(--info); background: color-mix(in srgb, var(--t-read) 22%, transparent); border-color: color-mix(in srgb, var(--t-read) 45%, transparent); }
  .b-purp { color: var(--purple); background: color-mix(in srgb, var(--t-edit) 22%, transparent); border-color: color-mix(in srgb, var(--t-edit) 45%, transparent); }
  .b-mono { font-family: var(--mono); font-size: 11px; font-weight: 400; border-radius: var(--r-xs); background: var(--soft); border-color: var(--line); color: var(--fg-2); }
  a.badge:hover { border-color: currentColor; }

  /* ---------- Action needed ---------- */
  .action { border-color: var(--line-2); }
  .action .panel-hd .h .dot { width: 8px; height: 8px; background: var(--accent); }
  .rows { display: flex; flex-direction: column; }
  .row {
    display: grid; grid-template-columns: 96px minmax(0, 1fr) auto; align-items: center; gap: 16px;
    padding: 14px 24px; border-top: 1px solid var(--line-soft);
  }
  .row:first-child { border-top: 0; }
  .row:hover { background: var(--soft); }
  .row > .badge { justify-self: start; }
  .row-title { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--fg); }
  .row-title .ref { font-family: var(--mono); font-size: 12.5px; color: var(--muted); margin-right: 8px; font-variant-numeric: tabular-nums; }
  .row-badges { display: flex; gap: 6px; flex-wrap: wrap; justify-content: flex-end; align-items: center; }

  /* ---------- Segmented controls ---------- */
  .seg { display: inline-flex; padding: 3px; gap: 2px; background: var(--soft); border: 1px solid var(--line); border-radius: var(--r-md); }
  .seg button {
    border: 1px solid transparent; background: transparent; height: 26px; padding: 0 11px; border-radius: var(--r-sm);
    font-size: 12.5px; font-weight: 500; color: var(--muted); cursor: pointer; white-space: nowrap;
    transition: color .15s, background .15s, border-color .15s;
  }
  .seg button:hover { color: var(--fg); }
  .seg button[aria-pressed="true"] { background: var(--surface); color: var(--fg); border-color: var(--line-2); }
  .seg-group { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }

  /* ---------- Model usage ---------- */
  .usage-summary { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 12px; padding: 20px 24px 4px; }
  .usage-summary > div { padding: 12px 14px; min-width: 0; background: var(--soft); border: 1px solid var(--line-soft); border-radius: var(--r-md); }
  .usage-summary .v { font-family: var(--mono); font-size: 18px; font-weight: 400; letter-spacing: -0.03em; margin-top: 4px; color: var(--fg); font-variant-numeric: tabular-nums; }
  .usage-summary .l { font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.7px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  @media (max-width: 1100px) { .usage-summary { grid-template-columns: repeat(4, minmax(0, 1fr)); } }
  @media (max-width: 640px) { .usage-summary { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  .share { padding: 20px 24px 8px; }
  .share-bar { display: flex; height: 10px; border-radius: 9999px; overflow: hidden; gap: 2px; background: var(--surface-3); }
  .share-bar i { display: block; height: 100%; min-width: 2px; }
  .legend { display: flex; flex-wrap: wrap; gap: 8px 20px; margin-top: 14px; font-size: 12.5px; color: var(--fg-2); }
  .legend span { display: inline-flex; align-items: center; gap: 7px; font-family: var(--mono); font-size: 12px; }
  .legend i { width: 9px; height: 9px; border-radius: 50%; display: inline-block; }
  .legend em { font-style: normal; color: var(--muted); font-variant-numeric: tabular-nums; }

  .utable { width: 100%; padding: 12px 0 8px; }
  .urow {
    display: grid;
    grid-template-columns: minmax(180px, 2.1fr) 0.7fr 0.6fr 1fr 1.5fr 1fr 0.9fr 0.9fr;
    gap: 16px; align-items: center; padding: 12px 24px; border-top: 1px solid var(--line-soft);
  }
  .urow.head { border-top: 0; padding-top: 8px; padding-bottom: 10px; font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.7px; color: var(--muted); border-bottom: 1px solid var(--line); }
  .urow.head + .urow { border-top: 0; }
  .urow.head > div:not(:first-child), .urow .r { text-align: right; }
  .urow:not(.head):hover { background: var(--soft); }
  .mname { display: flex; align-items: center; gap: 10px; min-width: 0; }
  .mname .sw { width: 10px; height: 10px; border-radius: 50%; flex: none; }
  .mname .nm { font-family: var(--mono); font-size: 12.5px; color: var(--fg); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .mname .meta { display: flex; gap: 6px; align-items: center; margin-top: 4px; }
  .mname .meta .badge { height: 19px; font-size: 10.5px; padding: 0 8px; }
  .cell-main { font-family: var(--mono); font-size: 12.5px; color: var(--fg); font-variant-numeric: tabular-nums; }
  .cell-sub { font-size: 11px; color: var(--faint); font-family: var(--mono); margin-top: 1px; white-space: nowrap; }
  .mini { height: 4px; border-radius: 2px; background: var(--surface-3); overflow: hidden; margin-top: 7px; }
  .mini i { display: block; height: 100%; border-radius: 2px; }
  .split { display: flex; height: 4px; border-radius: 2px; overflow: hidden; background: var(--surface-3); margin-top: 7px; }
  .split i { display: block; height: 100%; }
  .lbl-m { display: none; }
  @media (max-width: 900px) {
    .urow.head { display: none; }
    .urow { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px 16px; padding: 16px 20px; }
    .urow > div:first-child { grid-column: 1 / -1; }
    .urow .r { text-align: left; }
    .lbl-m { display: block; font-size: 10.5px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.6px; color: var(--muted); margin-bottom: 2px; }
  }

  /* ---------- Quota ---------- */
  .qgroups { display: flex; flex-direction: column; gap: 8px; padding: 8px 0 4px; }
  .qgroup-hd { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 14px 24px 0; font-size: 13px; }
  .qgroup-hd .prov { display: inline-flex; align-items: center; gap: 10px; color: var(--fg); }
  .qgroup-hd .prov .pname { font-size: 16px; font-weight: 400; letter-spacing: -0.1px; }
  .quota { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 16px; padding: 14px 24px 16px; }
  .qwin { padding: 16px 18px 16px; border: 1px solid var(--line); border-radius: var(--r-lg); background: var(--soft); min-width: 0; }
  .qwin-hd { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 13px; color: var(--fg-2); }
  .qwin-hd .prov { display: inline-flex; align-items: center; gap: 7px; font-weight: 500; color: var(--fg); min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .qwin-v { display: flex; align-items: baseline; gap: 8px; margin-top: 10px; }
  .qwin-v .big { font-family: var(--mono); font-size: 28px; font-weight: 400; letter-spacing: -0.04em; font-variant-numeric: tabular-nums; line-height: 1.1; }
  .qwin-v .unit { font-size: 13px; color: var(--muted); }
  .qbar { position: relative; height: 6px; border-radius: 9999px; background: var(--surface-3); overflow: hidden; margin-top: 12px; }
  .qbar i { position: absolute; left: 0; top: 0; bottom: 0; border-radius: 9999px; transition: width .4s ease; }
  .qbar.reset i { opacity: .35; }
  .qticks { display: flex; justify-content: space-between; margin-top: 10px; font-size: 12px; color: var(--muted); gap: 8px; flex-wrap: wrap; }
  .qticks [data-until] { font-family: var(--mono); font-size: 11.5px; font-variant-numeric: tabular-nums; }
  .qticks .num { color: var(--fg); }
  .quota-foot { padding: 12px 24px; border-top: 1px solid var(--line); font-size: 12px; color: var(--muted); display: flex; gap: 12px; flex-wrap: wrap; justify-content: space-between; }
  .tok {
    display: inline-flex; align-items: center; gap: 5px; height: 21px; padding: 0 8px; border-radius: 9999px;
    font-family: var(--mono); font-size: 11px; color: var(--fg); white-space: nowrap; cursor: default; font-variant-numeric: tabular-nums;
    background: var(--soft); border: 1px solid var(--line);
  }
  .tok svg { width: 10px; height: 10px; color: var(--t-done); }
  .tok .o { color: var(--muted); }
  .empty-state { padding: 40px 24px; text-align: center; color: var(--muted); font-size: 13.5px; }
  .empty-state b { display: block; color: var(--fg); font-weight: 400; font-size: 18px; letter-spacing: -0.1px; margin-bottom: 4px; }

  /* ---------- Repos ---------- */
  .tabs { display: flex; gap: 4px; flex-wrap: wrap; align-items: center; border-bottom: 1px solid var(--line); }
  .tab {
    position: relative; border: 0; background: transparent; cursor: pointer;
    padding: 10px 14px 13px; font-size: 14px; font-weight: 500; color: var(--muted);
    display: inline-flex; align-items: center; gap: 8px;
  }
  .tab:hover { color: var(--fg); }
  .tab .c { font-family: var(--mono); font-size: 11px; font-weight: 400; color: var(--muted); background: var(--strong); border-radius: 9999px; padding: 0 7px; line-height: 18px; font-variant-numeric: tabular-nums; }
  .tab.active { color: var(--fg); }
  .tab.active::after { content: ""; position: absolute; left: 12px; right: 12px; bottom: -1px; height: 2px; border-radius: 2px; background: var(--accent); }
  .tab.active .c { color: var(--fg); }

  .repo-hd { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; padding: 20px 24px 16px; border-bottom: 1px solid var(--line); }
  .repo-name { font-size: 22px; font-weight: 400; letter-spacing: -0.3px; color: var(--fg); display: flex; align-items: center; gap: 8px; }
  .repo-name .owner { color: var(--muted); }
  .repo-meta { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
  .lanes { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 12px; padding: 16px; }
  .lane { background: var(--soft); border: 1px solid var(--line-soft); border-radius: var(--r-lg); padding: 14px 12px 12px; min-width: 0; display: flex; flex-direction: column; gap: 12px; min-height: 150px; }
  .lane-hd { display: flex; align-items: center; justify-content: space-between; padding: 0 4px 2px; }
  .lane-hd .t { display: inline-flex; align-items: center; gap: 8px; font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.88px; color: var(--fg-2); }
  .lane-hd .n { font-family: var(--mono); font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }
  .card {
    background: var(--surface); border: 1px solid var(--line); border-radius: var(--r-md);
    padding: 12px 13px; display: flex; flex-direction: column; gap: 10px; transition: border-color .15s;
  }
  .card:hover { border-color: var(--line-2); }
  .card-title { font-size: 13.5px; font-weight: 400; color: var(--fg); line-height: 1.45; word-break: break-word; display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }
  .card-title .ref { font-family: var(--mono); font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }
  .card-foot { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
  .card-foot .ts { margin-left: auto; font-family: var(--mono); font-size: 11px; color: var(--muted); white-space: nowrap; font-variant-numeric: tabular-nums; }
  .none { font-size: 12.5px; color: var(--faint); padding: 14px 4px; border: 1px dashed var(--line-2); border-radius: var(--r-md); text-align: center; }
  @media (max-width: 1100px) { .lanes { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (max-width: 620px) { .lanes { grid-template-columns: 1fr; padding: 12px; } .lane { min-height: 0; } }
  .repo-error { margin: 16px 16px 0; padding: 12px 16px; border-radius: var(--r-md); color: var(--err); font-size: 12.5px; font-family: var(--mono); background: color-mix(in srgb, var(--err) 7%, transparent); border: 1px solid color-mix(in srgb, var(--err) 20%, transparent); }

  /* ---------- Bottom analytics ---------- */
  .grid3 { display: grid; grid-template-columns: 1fr 1fr 1.25fr; gap: 24px; }
  @media (max-width: 1000px) { .grid3 { grid-template-columns: 1fr 1fr; } .grid3 > :last-child { grid-column: 1 / -1; } }
  @media (max-width: 640px) { .grid3 { grid-template-columns: 1fr; } }
  .bars { display: flex; flex-direction: column; gap: 14px; }
  .bar-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 6px 10px; font-size: 13px; }
  .bar-row .k { font-family: var(--mono); font-size: 12.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--fg); }
  .bar-row .v { font-family: var(--mono); font-size: 12.5px; color: var(--muted); font-variant-numeric: tabular-nums; }
  .bar-row .track { grid-column: 1 / -1; height: 6px; border-radius: 9999px; background: var(--surface-3); overflow: hidden; }
  .bar-row .fill { height: 100%; border-radius: 9999px; background: var(--t-grep); }
  .bar-row .fill.cat { background: var(--t-edit); }
  .feed { display: flex; flex-direction: column; max-height: 340px; overflow-y: auto; margin: -20px -24px; }
  .ev { display: grid; grid-template-columns: 8px minmax(0, 1fr) auto; gap: 12px; align-items: center; padding: 11px 24px; border-top: 1px solid var(--line-soft); font-size: 13px; }
  .ev:first-child { border-top: 0; }
  .ev .what { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .ev .what b { font-weight: 500; color: var(--fg); }
  .ev .what .who { font-family: var(--mono); color: var(--muted); margin-left: 8px; font-size: 12px; }
  .ev .ts { font-size: 11.5px; color: var(--muted); white-space: nowrap; font-family: var(--mono); font-variant-numeric: tabular-nums; }
  .quiet { font-size: 13px; color: var(--faint); padding: 6px 0; }
  .foot { text-align: center; font-family: var(--mono); font-size: 11.5px; color: var(--faint); padding-top: 8px; }

  @media (max-width: 640px) {
    .topbar-inner, .shell { padding-left: 16px; padding-right: 16px; }
    .hero { padding: 28px 0 24px; }
    .hero h1 { font-size: 32px; letter-spacing: -0.8px; }
    #content { gap: 28px; }
    .panel-hd, .panel-bd, .roles, .qgroup-hd, .quota, .usage-summary, .share, .quota-foot, .repo-hd { padding-left: 16px; padding-right: 16px; }
    .feed { margin: -20px -16px; }
    .ev { padding-left: 16px; padding-right: 16px; }
    .row { grid-template-columns: minmax(0, 1fr); gap: 8px; padding: 14px 16px; }
    .row-badges { justify-content: flex-start; }
    .kpi { padding: 14px 16px; }
    .kpi-v { font-size: 22px; }
    .h, .repo-name { font-size: 19px; }
    .hide-sm { display: none !important; }
  }
  .skeleton { padding: 96px 0; text-align: center; color: var(--muted); font-size: 16px; }
</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <div class="logo" aria-hidden="true">
        <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M2 13V6l4 2.5V6l4 2.5V3h4v10z"/></svg>
      </div>
      <div class="brand-text">
        <div class="brand-title">Software Factory <span class="sep">/</span> <span class="page">Mission Control</span></div>
        <div class="brand-meta" id="subtitle"><span>Loading state…</span></div>
      </div>
    </div>
    <div class="controls">
      <div class="live-pill" id="live-pill" title="Auto-refresh status">
        <span class="pulse idle" id="pulse"></span>
        <span id="refresh-pill">snapshot</span>
        <span class="live-track hide-sm" id="live-track" style="display:none"><span class="live-fill" id="live-fill"></span></span>
      </div>
      <button class="icon-btn primary" id="refresh-btn" style="display:none" title="Refresh now (R)" aria-label="Refresh now">
        <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M13.5 8a5.5 5.5 0 1 1-1.6-3.9"/><path d="M13.5 2.5v3h-3"/></svg>
        <span class="hide-sm">Refresh</span><span class="kbd hide-sm">R</span>
      </button>
      <button class="icon-btn" id="theme-btn" title="Toggle theme (T)" aria-label="Toggle theme">
        <svg id="theme-ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><circle cx="8" cy="8" r="3"/><path d="M8 1.5v1.5M8 13v1.5M1.5 8H3M13 8h1.5M3.4 3.4l1 1M11.6 11.6l1 1M3.4 12.6l1-1M11.6 4.4l1-1"/></svg>
        <span class="hide-sm" id="theme-lbl">Dark</span><span class="kbd hide-sm">T</span>
      </button>
    </div>
  </div>
</header>
<main class="shell" id="app">
  <div class="hero">
    <div>
      <div class="eyebrow">Software Factory</div>
      <h1>Mission Control</h1>
      <p>Labeled issues in, reviewed and CI-passing pull requests out. Live state of every worker, queue and model.</p>
    </div>
  </div>
  <div id="content"><div class="skeleton">Loading Mission Control…</div></div>
</main>
<script>
const LIVE_MODE = __LIVE_MODE__;
const POLL_SECONDS = __POLL_SECONDS__;
const INITIAL_STATE = __INITIAL_STATE__;

const PALETTE = ["#dfa88f", "#9fc9a2", "#9fbbe0", "#c0a8dd", "#c08532", "#e3c59a", "#8fbfb6", "#d4a0b6", "#b4c08c", "#b9ab98"];
const PROVIDERS = {
  claudeagent: "Claude", claude: "Claude", anthropic: "Claude", codex: "Codex", openai: "OpenAI",
  antigravity: "Antigravity", gemini: "Gemini", google: "Gemini", cursor: "Cursor", opencode: "OpenCode",
};
const WINDOW_LABELS = {"24h": "24h", "7d": "7d", "30d": "30d", "all": "All"};
const SCOPE_LABELS = {"all": "All T3", "factory": "Factory only"};

function store(key, val) {
  try {
    if (val === undefined) return window.localStorage.getItem("sf-mc:" + key);
    window.localStorage.setItem("sf-mc:" + key, val);
  } catch (e) { /* storage blocked (sandboxed iframe) */ }
  return null;
}

let currentState = INITIAL_STATE && INITIAL_STATE.generated_at ? INITIAL_STATE : null;
let selectedRepo = store("repo") || "ALL";
let usageScope = store("scope") || "all";
let usageWindow = store("window") || "24h";
let countdown = POLL_SECONDS;
let cycleLen = POLL_SECONDS;
let modelColors = {};

if (!LIVE_MODE) {
  document.body.classList.add("embedded");
  document.getElementById("theme-btn").style.display = "none";
} else {
  const saved = store("theme");
  if (saved === "light" || saved === "dark") document.documentElement.setAttribute("data-theme", saved);
}
syncThemeButton();

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
}
function relTime(iso) {
  if (!iso) return "";
  const ms = Date.now() - Date.parse(iso);
  if (isNaN(ms)) return "";
  const s = Math.max(0, Math.floor(ms / 1000));
  if (s < 45) return "just now";
  const m = Math.floor(s / 60);
  if (m < 1) return s + "s ago";
  if (m < 60) return m + "m ago";
  const h = Math.floor(m / 60);
  if (h < 48) return h + "h ago";
  return Math.floor(h / 24) + "d ago";
}
function fmtTok(n) {
  n = Number(n || 0);
  if (n >= 1e9) return (n / 1e9).toFixed(n >= 1e10 ? 1 : 2) + "B";
  if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e7 ? 1 : 2) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(n >= 1e4 ? 0 : 1) + "k";
  return String(n);
}
function fmtInt(n) { return Number(n || 0).toLocaleString("en-US"); }
function pct(x, digits = 0) { return x == null ? "—" : (x * 100).toFixed(digits) + "%"; }
function providerName(p) {
  const k = String(p || "").toLowerCase();
  return PROVIDERS[k] || (p ? String(p) : "unknown");
}
function hashColor(s) {
  let h = 0;
  for (const ch of String(s)) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return PALETTE[h % PALETTE.length];
}
function colorFor(model) { return modelColors[model] || hashColor(model); }

function untilText(iso) {
  const ms = Date.parse(iso) - Date.now();
  if (isNaN(ms)) return "";
  if (ms <= 0) return "now";
  const m = Math.floor(ms / 60000);
  const d = Math.floor(m / 1440), h = Math.floor((m % 1440) / 60), mm = m % 60;
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${String(mm).padStart(2, "0")}m`;
  return `${Math.max(1, mm)}m`;
}
function quotaTone(used) {
  if (used == null) return "var(--faint)";
  if (used >= 90) return "var(--err)";
  if (used >= 70) return "var(--warn)";
  return "var(--ok)";
}
function tokPill(u) {
  if (!u || !u.total_tokens) return "";
  const parts = [`${fmtInt(u.total_tokens)} tokens total`];
  if (u.worker_tokens) parts.push(`worker ${fmtTok(u.worker_tokens)}`);
  if (u.review_tokens) parts.push(`reviewer ${fmtTok(u.review_tokens)}`);
  if (u.other_tokens) parts.push(`other ${fmtTok(u.other_tokens)}`);
  parts.push(`output ${fmtTok(u.output_tokens)} · reasoning ${fmtTok(u.reasoning_tokens)}`);
  parts.push(`cache hit ${pct(u.cache_hit_rate, 1)} · ${fmtInt(u.turns)} turns`);
  if (u.models && u.models.length) parts.push(u.models.join(", "));
  return `<span class="tok" title="${esc(parts.join("\n"))}"><svg viewBox="0 0 12 12" fill="currentColor"><path d="M6 1l1.4 3.1L10.5 5 7.4 6.4 6 9.5 4.6 6.4 1.5 5l3.1-.9z"/></svg>${fmtTok(u.total_tokens)} <span class="o">· ${fmtTok(u.output_tokens)} out</span></span>`;
}
function tickCountdowns() {
  document.querySelectorAll("[data-until]").forEach(el => {
    const t = untilText(el.dataset.until);
    el.textContent = t === "now" ? "resetting…" : "resets in " + t;
  });
}

function ciBadge(ci) {
  const c = String(ci || "NONE").toUpperCase();
  if (c === "SUCCESS") return '<span class="badge dotted b-ok">CI passing</span>';
  if (c === "FAILURE" || c === "ERROR") return '<span class="badge dotted b-err">CI failing</span>';
  if (c === "PENDING" || c === "EXPECTED") return '<span class="badge dotted b-warn">CI running</span>';
  return '<span class="badge">no CI</span>';
}
function mergeBadge(m) {
  const v = String(m || "").toUpperCase();
  if (v === "CONFLICTING") return '<span class="badge b-err">Conflict</span>';
  if (v === "MERGEABLE") return '<span class="badge">Mergeable</span>';
  return "";
}

/* ---------------- Sections ---------------- */

function renderSubtitle(st) {
  const w = st.watcher || {};
  const watcher = w.active === true
    ? '<span><i class="dot ok"></i>watcher active</span>'
    : (w.active === false ? '<span><i class="dot err"></i>watcher stopped</span>' : "");
  const last = w.last_dispatch_at ? `<span class="hide-sm">dispatch ${esc(relTime(w.last_dispatch_at))}</span>` : "";
  document.getElementById("subtitle").innerHTML =
    `<span class="num">${esc(st.host || "local")}</span>` +
    `<span>driver <b style="font-weight:500;color:var(--fg-2)">${esc(st.driver || "?")}</b></span>` +
    `<span class="num hide-sm">v${esc(st.version || "")}</span>` +
    watcher + last +
    `<span class="hide-sm">updated ${esc(relTime(st.generated_at) || "now")}</span>`;
}

function renderKpis(st) {
  const t = st.totals || {};
  const tel = st.telemetry || {};
  const maxW = Math.max(1, st.max_workers || 1);
  const act = st.active_workers || 0;
  const gauge = Array.from({length: maxW}, (_, i) => `<i class="${i < act ? "on" : ""}"></i>`).join("");
  const cyc = tel.median_cycle_minutes;
  const cycTxt = cyc == null ? "—" : (cyc >= 120 ? (cyc / 60).toFixed(1) + "<small>h</small>" : Math.round(cyc) + "<small>m</small>");
  const tile = (label, value, foot, tone = "", extra = "") =>
    `<div class="kpi"><div class="kpi-l">${label}</div><div class="kpi-v ${tone}">${value}</div>${extra}${foot ? `<div class="kpi-f">${foot}</div>` : ""}</div>`;
  return `<section class="kpis" aria-label="Key metrics">
    ${tile("Active workers", `${act}<small> / ${maxW}</small>`, "", act > 0 ? "tone-accent" : "", `<div class="gauge">${gauge}</div>`)}
    ${tile("PRs ready", fmtInt(t.pr_open), "awaiting LGTM", (t.pr_open || 0) > 0 ? "tone-info" : "")}
    ${tile("Blocked", fmtInt(t.blocked), "need your reply", (t.blocked || 0) > 0 ? "tone-err" : "")}
    ${tile(`Merged · ${tel.window_days || 7}d`, fmtInt(tel.total_merges), `${fmtInt(t.queued)} queued`, (tel.total_merges || 0) > 0 ? "tone-ok" : "")}
    ${tile("First-pass LGTM", pct(tel.first_pass_lgtm_rate), "no rework needed")}
    ${tile("Autonomy", pct(tel.autonomy_rate), `${fmtInt(tel.auto_merged_count)} auto-merged`)}
    ${tile("Median cycle", cycTxt, "claim → merge")}
    ${tile("Auto-heals", fmtInt(tel.auto_healed_count), "recovered workers")}
  </section>`;
}

function renderRoles(st) {
  const m = st.models || {};
  const roles = [["worker", m.worker], ["complex", m.worker_complex], ["reviewer", m.reviewer], ["retro", m.retro]];
  return `<section class="panel"><div class="roles">
    <span class="eyebrow" style="margin-right:4px">Model roles</span>
    ${roles.map(([k, v]) => `<span class="role"><b>${k}</b><span>${esc(v || "—")}</span></span>`).join("")}
  </div></section>`;
}

function renderActions(st) {
  const acts = st.action_needed || [];
  if (!acts.length) return "";
  const rows = acts.map(a => {
    const isBlk = a.kind === "blocked";
    const kind = isBlk ? '<span class="badge dotted b-err">Blocked</span>' : '<span class="badge dotted b-info">PR ready</span>';
    const right = isBlk
      ? `<span class="sub">${esc(a.detail || "")}</span>`
      : `${ciBadge(a.ci)}${mergeBadge(a.mergeable)}${a.auto_merge ? '<span class="badge b-ok">Auto-merge</span>' : ""}`;
    return `<div class="row">
      ${kind}
      <a class="row-title" href="${esc(a.url)}" target="_blank" rel="noopener"><span class="ref">${esc(String(a.repo || "").split("/").pop())}#${esc(a.number)}</span>${esc(a.title)}</a>
      <div class="row-badges">${right}<span class="sub num" style="min-width:56px;text-align:right">${esc(relTime(a.updated_at))}</span></div>
    </div>`;
  }).join("");
  return `<section class="panel action">
    <div class="panel-hd"><h2 class="h"><span class="dot accent"></span>Action needed <span class="count">${acts.length}</span></h2><span class="sub">Your turn — these are waiting on a human</span></div>
    <div class="rows">${rows}</div>
  </section>`;
}

function renderQuota(st) {
  const q = st.quota || {};
  const provs = (q.providers || []).filter(p => (p.windows || []).length);
  if (!q.available || !provs.length) return "";
  const groups = [];
  let observed = "";
  for (const p of provs) {
    if (!observed || (p.observed_at && p.observed_at > observed)) observed = p.observed_at;
    const pname = p.display_name || providerName(p.provider);
    const plan = p.plan_label ? `<span class="sub">${esc(p.plan_label)}</span>` : "";
    const cells = [];
    for (const w of p.windows) {
      const used = w.used_pct;
      const tone = quotaTone(used);
      const status = String(w.status || "").toLowerCase();
      const badge = w.reset
        ? '<span class="badge b-ok">Reset</span>'
        : (status && status !== "allowed" ? `<span class="badge dotted b-err">${esc(w.status)}</span>` : `<span class="badge dotted b-ok">OK</span>`);
      const big = w.reset ? "100" : (w.remaining_pct == null ? "—" : String(Math.round(w.remaining_pct)));
      const foot = w.reset
        ? `<span>was <span class="num">${used == null ? "—" : Math.round(used) + "%"}</span> used · rolled over</span><span>reset ${esc(relTime(w.resets_at))}</span>`
        : `<span><span class="num">${used == null ? "—" : used.toFixed(used % 1 ? 1 : 0) + "%"}</span> used</span>${w.resets_at ? `<span data-until="${esc(w.resets_at)}" title="${esc(w.resets_at)}">resets in ${esc(untilText(w.resets_at))}</span>` : '<span class="faint">full window</span>'}`;
      const wTitle = /window/i.test(w.label || "") || /·/.test(w.label || "") ? w.label : `${w.label} window`;
      cells.push(`<div class="qwin">
        <div class="qwin-hd"><span class="prov" title="${esc(wTitle)}">${esc(wTitle)}</span>${badge}</div>
        <div class="qwin-v"><span class="big" style="color:${w.reset ? "var(--fg)" : tone}">${big}${big === "—" ? "" : "%"}</span><span class="unit">remaining</span></div>
        <div class="qbar ${w.reset ? "reset" : ""}"><i style="width:${w.reset ? 0 : Math.max(used || 0, used ? 1 : 0)}%;background:${tone}"></i></div>
        <div class="qticks">${foot}</div>
      </div>`);
    }
    groups.push(`<div class="qgroup">
      <div class="qgroup-hd">
        <span class="prov"><span class="pname">${esc(pname)}</span>${plan ? `<span class="badge">${esc(p.plan_label)}</span>` : ""}</span>
        <span class="sub">${esc(relTime(p.observed_at) ? "updated " + relTime(p.observed_at) : "")}</span>
      </div>
      <div class="quota">${cells.join("")}</div>
    </div>`);
  }
  const overage = provs.filter(p => p.is_using_overage).map(p => p.display_name || providerName(p.provider));
  return `<section class="panel">
    <div class="panel-hd"><div><h2 class="h">Subscription quota <span class="count">${provs.length} provider${provs.length === 1 ? "" : "s"}</span></h2><div class="sub">Dynamic rate-limit windows across all enabled T3 providers</div></div>
      ${overage.length ? `<span class="badge dotted b-warn">Using overage · ${esc(overage.join(", "))}</span>` : ""}</div>
    <div class="qgroups">${groups.join("")}</div>
    <div class="quota-foot"><span>Read dynamically from local T3 provider caches &amp; logs · 0 tokens, 0 API calls</span><span>as of ${esc(relTime(observed) || "—")}</span></div>
  </section>`;
}

function assignModelColors(usage) {
  const ref = (((usage.windows || {}).all || {}).all || {}).models || [];
  ref.forEach((m, i) => { if (!modelColors[m.model]) modelColors[m.model] = PALETTE[i % PALETTE.length]; });
}

function renderUsage(st) {
  const usage = st.model_usage || {};
  const seg = (name, cur, opts, labels) =>
    `<div class="seg" role="group" aria-label="${name}">${opts.map(o =>
      `<button type="button" data-${name}="${esc(o)}" aria-pressed="${o === cur}">${esc(labels[o] || o)}</button>`).join("")}</div>`;
  const windows = usage.window_keys || ["24h", "7d", "30d", "all"];
  const scopes = usage.scope_keys || ["all", "factory"];
  if (!windows.includes(usageWindow)) usageWindow = windows[0];
  if (!scopes.includes(usageScope)) usageScope = scopes[0];
  const hd = `<div class="panel-hd">
      <div><h2 class="h">Model usage</h2><div class="sub">Per-model tokens from local T3 Code state · zero LLM cost</div></div>
      <div class="seg-group">${seg("scope", usageScope, scopes, SCOPE_LABELS)}${seg("window", usageWindow, windows, WINDOW_LABELS)}</div>
    </div>`;
  if (!usage.available) {
    return `<section class="panel">${hd}<div class="empty-state"><b>Usage data unavailable</b>${esc(usage.reason || "No T3 usage data in this snapshot.")}</div></section>`;
  }
  assignModelColors(usage);
  const data = ((usage.windows || {})[usageWindow] || {})[usageScope] || {models: [], totals: {}};
  const models = data.models || [];
  const tot = data.totals || {};
  const summary = `<div class="usage-summary">
    <div><div class="l">Total tokens</div><div class="v">${fmtTok(tot.total_tokens)}</div></div>
    <div><div class="l">Turns</div><div class="v">${fmtInt(tot.turns)}</div></div>
    <div><div class="l">Threads</div><div class="v">${fmtInt(tot.threads)}</div></div>
    <div><div class="l">Cache hit</div><div class="v tone-ok">${pct(tot.cache_hit_rate, 1)}</div></div>
    <div><div class="l">Output</div><div class="v">${fmtTok(tot.output_tokens)}</div></div>
    <div><div class="l">Reasoning</div><div class="v">${fmtTok(tot.reasoning_tokens)}</div></div>
    <div title="${usage.pr_sample ? `Mean worker + reviewer tokens across ${usage.pr_sample} reviewed factory issues (all time)` : "No reviewed factory issues yet"}"><div class="l">Avg tokens / PR</div><div class="v">${usage.avg_tokens_per_pr != null ? fmtTok(usage.avg_tokens_per_pr) : "—"}</div></div>
  </div>`;
  if (!models.length) {
    return `<section class="panel">${hd}${summary}<div class="empty-state"><b>No turns in this window</b>Try a wider window or switch scope.</div></section>`;
  }
  const totalTok = Math.max(1, tot.total_tokens || 0);
  const maxTok = Math.max(1, ...models.map(m => m.total_tokens || 0));
  const shareBar = `<div class="share">
    <div class="share-bar">${models.map(m =>
      `<i style="width:${((m.total_tokens || 0) / totalTok * 100).toFixed(2)}%;background:${colorFor(m.model)}" title="${esc(m.model)} · ${fmtTok(m.total_tokens)}"></i>`).join("")}</div>
    <div class="legend">${models.map(m =>
      `<span><i style="background:${colorFor(m.model)}"></i>${esc(m.model)} <em>${pct((m.total_tokens || 0) / totalTok)}</em></span>`).join("")}</div>
  </div>`;
  const head = `<div class="urow head"><div>Model</div><div>Turns</div><div>Threads</div><div>Total</div><div>Input · cached</div><div>Output</div><div>Reasoning</div><div>Last used</div></div>`;
  const rows = models.map(m => {
    const c = colorFor(m.model);
    const inp = m.input_tokens || 0;
    const cached = m.cached_input_tokens || 0;
    const created = m.cache_creation_tokens || 0;
    const fresh = Math.max(0, inp - cached - created);
    const seg3 = inp > 0
      ? `<div class="split" title="cached ${fmtTok(cached)} · cache write ${fmtTok(created)} · uncached ${fmtTok(fresh)}">
          <i style="width:${(cached / inp * 100).toFixed(2)}%;background:var(--t-grep)"></i>
          <i style="width:${(created / inp * 100).toFixed(2)}%;background:var(--t-done)"></i>
          <i style="width:${(fresh / inp * 100).toFixed(2)}%;background:var(--faint)"></i></div>`
      : "";
    const other = (m.other_input_tokens || 0) + (m.other_output_tokens || 0);
    return `<div class="urow">
      <div class="mname"><span class="sw" style="background:${c}"></span><div style="min-width:0">
        <div class="nm" title="${esc(m.model)}">${esc(m.model)}</div>
        <div class="meta"><span class="badge">${esc(providerName(m.provider))}</span>${other ? `<span class="cell-sub" title="sub-agent / auxiliary usage">+${fmtTok(other)} aux</span>` : ""}</div>
      </div></div>
      <div class="r"><span class="lbl-m">Turns</span><div class="cell-main">${fmtInt(m.turns)}</div></div>
      <div class="r"><span class="lbl-m">Threads</span><div class="cell-main">${fmtInt(m.threads)}</div></div>
      <div class="r"><span class="lbl-m">Total</span><div class="cell-main">${fmtTok(m.total_tokens)}</div>
        <div class="mini"><i style="width:${((m.total_tokens || 0) / maxTok * 100).toFixed(2)}%;background:${c}"></i></div></div>
      <div class="r"><span class="lbl-m">Input · cached</span><div class="cell-main">${fmtTok(inp)} <span class="faint">·</span> <span class="tone-ok">${pct(m.cache_hit_rate)}</span></div>${seg3}</div>
      <div class="r"><span class="lbl-m">Output</span><div class="cell-main">${fmtTok(m.output_tokens)}</div></div>
      <div class="r"><span class="lbl-m">Reasoning</span><div class="cell-main">${fmtTok(m.reasoning_tokens)}</div></div>
      <div class="r"><span class="lbl-m">Last used</span><div class="cell-main muted" style="font-size:11.5px">${esc(relTime(m.last_used_at) || "—")}</div></div>
    </div>`;
  }).join("");
  return `<section class="panel">${hd}${summary}${shareBar}<div class="utable">${head}${rows}</div></section>`;
}

function card(item, cls, title, foot) {
  return `<div class="card ${cls}"><a class="card-title" href="${esc(item.href)}" target="_blank" rel="noopener">${title}</a><div class="card-foot">${foot}</div></div>`;
}
function lane(name, tone, items, fn) {
  const arr = items || [];
  return `<div class="lane">
    <div class="lane-hd"><span class="t"><span class="dot ${tone}"></span>${name}</span><span class="n">${arr.length}</span></div>
    ${arr.length ? arr.map(fn).join("") : '<div class="none">Empty</div>'}
  </div>`;
}

function renderRepos(st) {
  const repos = st.repos || [];
  if (!repos.length) {
    return `<section class="panel"><div class="empty-state"><b>No repos onboarded</b>Run <span class="num">factory onboard owner/repo</span> to add one.</div></section>`;
  }
  if (selectedRepo !== "ALL" && !repos.some(r => r.name === selectedRepo)) selectedRepo = "ALL";
  const activeOf = r => (r.counts.queued + r.counts.in_progress + r.counts.blocked + r.counts.pr_open);
  const tabs = `<nav class="tabs" role="tablist">
    <button class="tab ${selectedRepo === "ALL" ? "active" : ""}" data-repo="ALL" role="tab">All repos <span class="c">${repos.length}</span></button>
    ${repos.map(r => `<button class="tab ${selectedRepo === r.name ? "active" : ""}" data-repo="${esc(r.name)}" role="tab" title="${esc(r.name)}">${esc(r.short_name || r.name)} <span class="c">${activeOf(r)}</span></button>`).join("")}
  </nav>`;
  const visible = selectedRepo === "ALL" ? repos : repos.filter(r => r.name === selectedRepo);
  const ref = n => `<span class="ref">#${esc(n)}</span> `;
  const cards = visible.map(r => {
    const [owner, name] = r.name.includes("/") ? [r.name.split("/")[0] + "/", r.name.split("/").slice(1).join("/")] : ["", r.name];
    const authors = (r.allowed_authors && r.allowed_authors.length) ? `authors: ${r.allowed_authors.join(", ")}` : "owner only";
    return `<section class="panel">
      <div class="repo-hd">
        <a class="repo-name" href="https://github.com/${esc(r.name)}" target="_blank" rel="noopener"><span><span class="owner">${esc(owner)}</span>${esc(name)}</span></a>
        <div class="repo-meta">
          <span class="badge b-mono">${esc(r.base_branch)}</span>
          <span class="badge">${esc(r.merge_method)}</span>
          ${r.auto_merge_on_lgtm ? '<span class="badge b-ok">auto-merge on LGTM</span>' : ""}
          <span class="badge hide-sm">${esc(authors)}</span>
        </div>
      </div>
      ${r.error ? `<div class="repo-error">${esc(r.error)}</div>` : ""}
      <div class="lanes">
        ${lane("Queued", "", r.queued, it => card({href: it.url}, "", ref(it.number) + esc(it.title),
          `${it.urgent ? '<span class="badge b-err">Urgent</span>' : ""}${it.complex ? '<span class="badge b-purp">Complex</span>' : ""}${it.auto_merge ? '<span class="badge b-ok">Auto</span>' : ""}<span class="ts">${esc(relTime(it.created_at))}</span>`))}
        ${lane("In progress", "think", r.in_progress, it => {
          const w = it.worker;
          const state = w ? `<span class="badge dotted ${w.settled ? "" : "b-warn"}">${esc(w.state)}</span>` : "";
          const link = w && w.link ? `<a class="badge b-info" href="${esc(w.link)}" target="_blank" rel="noopener">Thread ↗</a>` : "";
          return card({href: it.url}, "", ref(it.number) + esc(it.title),
            `<span class="badge b-mono">${esc(it.model)}</span>${state}${link}${tokPill(it.token_usage)}<span class="ts">${esc(relTime(it.updated_at))}</span>`);
        })}
        ${lane("Blocked", "err", r.blocked, it => card({href: it.url}, "", ref(it.number) + esc(it.title),
          `<span class="badge b-err">Needs reply</span>${tokPill(it.token_usage)}<span class="ts">${esc(relTime(it.updated_at))}</span>`))}
        ${lane("PR open", "read", r.pr_open, it => {
          const pr = it.pr || {};
          return card({href: pr.url || it.url}, "", `<span class="ref">PR #${esc(pr.number || "?")}</span> ` + esc(pr.title || it.title),
            `${ciBadge(pr.ci)}${mergeBadge(pr.mergeable)}${it.auto_merge ? '<span class="badge b-ok">Auto</span>' : ""}${tokPill(it.token_usage)}<span class="ts">#${esc(it.number)}</span>`);
        })}
        ${lane("Recently merged", "grep", r.merged, it => card({href: it.url}, "", `<span class="ref">PR #${esc(it.number)}</span> ` + esc(it.title),
          `<span class="badge dotted b-ok">Merged</span>${tokPill(it.token_usage)}<span class="ts">${esc(relTime(it.merged_at))}</span>`))}
      </div>
    </section>`;
  }).join("");
  return tabs + cards;
}

function barList(entries, cls, emptyText, labelFn) {
  if (!entries.length) return `<div class="quiet">${emptyText}</div>`;
  const max = Math.max(1, ...entries.map(e => e[1]));
  return `<div class="bars">${entries.sort((a, b) => b[1] - a[1]).map(([k, v]) => `
    <div class="bar-row"><span class="k" title="${esc(k)}">${esc(labelFn ? labelFn(k) : k)}</span><span class="v">${fmtInt(v)}</span>
      <div class="track"><div class="fill ${cls}" style="width:${(v / max * 100).toFixed(1)}%"></div></div></div>`).join("")}</div>`;
}

function eventTone(name) {
  const n = String(name || "");
  if (/merged|lgtm|approved|healed|done/.test(n)) return "ok";
  if (/fail|error|blocked|cancel|stale/.test(n)) return "err";
  if (/claim|launch|dispatch|start|review/.test(n)) return "warn";
  return "";
}

function renderBottom(st) {
  const tel = st.telemetry || {};
  const events = st.recent_events || [];
  const feed = events.length
    ? events.map(ev => {
        const who = ev.repo ? `${String(ev.repo).split("/").pop()}${ev.issue ? "#" + ev.issue : ""}` : "";
        const extra = ev.verdict ? ` · ${ev.verdict}` : (ev.kind ? ` · ${ev.kind}` : (ev.command ? ` · /${ev.command}` : ""));
        return `<div class="ev"><span class="dot ${eventTone(ev.event)}"></span><span class="what"><b>${esc(String(ev.event || "").replace(/_/g, " "))}</b><span class="who">${esc(who)}${esc(extra)}</span></span><span class="ts">${esc(relTime(ev.ts))}</span></div>`;
      }).join("")
    : '<div class="quiet" style="padding:20px 24px">No telemetry events yet.</div>';
  return `<div class="grid3">
    <section class="panel"><div class="panel-hd"><h2 class="h">Merges by repo</h2><span class="sub">${tel.window_days || 7}d</span></div>
      <div class="panel-bd">${barList(Object.entries(tel.per_repo_merges || {}), "", "No merges in this window yet.", k => k.split("/").pop())}</div></section>
    <section class="panel"><div class="panel-hd"><h2 class="h">Reviewer catches</h2><span class="sub">by category</span></div>
      <div class="panel-bd">${barList(Object.entries(tel.reviewer_categories || {}), "cat", "No reviewer findings in this window.")}</div></section>
    <section class="panel"><div class="panel-hd"><h2 class="h">Recent events</h2><span class="sub">${events.length} latest</span></div>
      <div class="panel-bd"><div class="feed">${feed}</div></div></section>
  </div>`;
}

function render(st) {
  if (!st) return;
  currentState = st;
  renderSubtitle(st);
  document.getElementById("content").innerHTML = [
    renderKpis(st),
    renderActions(st),
    renderQuota(st),
    renderUsage(st),
    renderRoles(st),
    renderRepos(st),
    renderBottom(st),
    `<div class="foot">software-factory v${esc(st.version || "")} · generated ${esc(st.generated_at || "")}</div>`,
  ].join("");
  tickCountdowns();
}

/* ---------------- Interaction ---------------- */

document.getElementById("content").addEventListener("click", ev => {
  const el = ev.target.closest("[data-repo],[data-scope],[data-window]");
  if (!el) return;
  if (el.dataset.repo !== undefined) { selectedRepo = el.dataset.repo; store("repo", selectedRepo); }
  if (el.dataset.scope !== undefined) { usageScope = el.dataset.scope; store("scope", usageScope); }
  if (el.dataset.window !== undefined) { usageWindow = el.dataset.window; store("window", usageWindow); }
  render(currentState);
});

function syncThemeButton() {
  const dark = document.documentElement.getAttribute("data-theme") === "dark";
  document.getElementById("theme-lbl").textContent = dark ? "Light" : "Dark";
  document.getElementById("theme-ico").innerHTML = dark
    ? '<circle cx="8" cy="8" r="3"/><path d="M8 1.5v1.5M8 13v1.5M1.5 8H3M13 8h1.5M3.4 3.4l1 1M11.6 11.6l1 1M3.4 12.6l1-1M11.6 4.4l1-1"/>'
    : '<path d="M13.5 9.5A5.5 5.5 0 0 1 6.5 2.5a5.5 5.5 0 1 0 7 7z"/>';
}
function toggleTheme() {
  const root = document.documentElement;
  const next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
  root.setAttribute("data-theme", next);
  store("theme", next);
  syncThemeButton();
}
document.getElementById("theme-btn").addEventListener("click", toggleTheme);

function setPill(text, frac) {
  document.getElementById("refresh-pill").textContent = text;
  const fill = document.getElementById("live-fill");
  if (fill && frac != null) fill.style.width = Math.max(0, Math.min(1, frac)) * 100 + "%";
}

let inFlight = false;
async function fetchLive(force = false) {
  if (inFlight) return;
  inFlight = true;
  const pulse = document.getElementById("pulse");
  const rbtn = document.getElementById("refresh-btn");
  rbtn.classList.add("spin");
  setPill("syncing…", 0);
  try {
    const base = window.location.pathname.replace(/\/index\.html$/, "").replace(/\/+$/, "");
    const resp = await fetch(base + "/api/state" + (force ? "?refresh=1" : ""), {cache: "no-store"});
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const data = await resp.json();
    if (data && data.error) throw new Error(data.error);
    pulse.classList.remove("err", "idle");
    render(data);
    countdown = POLL_SECONDS;
    cycleLen = countdown;
    setPill(`Live · ${countdown}s`, 1);
  } catch (e) {
    pulse.classList.add("err");
    countdown = POLL_SECONDS;
    cycleLen = countdown;
    setPill("Offline · retrying", 0);
  } finally {
    inFlight = false;
    rbtn.classList.remove("spin");
  }
}

if (LIVE_MODE) {
  const rbtn = document.getElementById("refresh-btn");
  rbtn.style.display = "inline-flex";
  document.getElementById("live-track").style.display = "";
  rbtn.addEventListener("click", () => fetchLive(true));
  document.addEventListener("keydown", e => {
    if (e.metaKey || e.ctrlKey || e.altKey || /input|textarea|select/i.test((e.target && e.target.tagName) || "")) return;
    const k = String(e.key || "").toLowerCase();
    if (k === "r") fetchLive(true);
    if (k === "t") toggleTheme();
  });
  fetchLive(false);
  setInterval(() => {
    if (inFlight) return;
    if (document.hidden) { setPill("Paused · tab hidden", null); return; }
    countdown -= 1;
    if (countdown % 15 === 0) tickCountdowns();
    if (countdown <= 0) fetchLive(false);
    else setPill(`Live · ${countdown}s`, countdown / Math.max(1, cycleLen));
  }, 1000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) fetchLive(false); });
} else if (currentState) {
  setInterval(tickCountdowns, 30000);
  setPill("Snapshot · " + (relTime(currentState.generated_at) || "now"), null);
  render(currentState);
} else {
  document.getElementById("content").innerHTML = '<div class="skeleton">No state embedded in this snapshot.</div>';
}
</script>
</body>
</html>
"""
