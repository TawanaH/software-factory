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
        res = subprocess.run(
            ["systemctl", "--user", "is-active", "software-factory-watch.timer"],
            capture_output=True,
            text=True,
            check=False,
        )
        active = res.returncode == 0
    return {"active": active, "last_dispatch_at": last_dispatch}


def collect_live_state(
    config: FactoryConfig,
    repos: list[RepoConfig],
    gh: GitHubClient,
    driver: BaseDriver,
    telemetry: TelemetryStore,
    days: int = 7,
    live: bool = True,
) -> dict[str, Any]:
    """Build a complete, JSON-serializable snapshot of all watched repos, workers, and metrics."""
    labels = config.labels
    watch_labels = [
        labels["queue"],
        labels["in_progress"],
        labels["pr_open"],
        labels["blocked"],
    ]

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
            try:
                for w in driver.list_workers(repo):
                    workers_by_title[w.title] = w
            except Exception:  # noqa: BLE001
                pass

            try:
                snap = gh.watch_snapshot(repo.name, watch_labels)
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

                # Recent merged factory PRs for the Done lane.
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
        "host": socket.gethostname(),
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
    }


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
    return "\n".join(lines)


def render_dashboard_html(
    initial_state: dict[str, Any] | None = None,
    live_mode: bool = False,
    poll_seconds: int = 15,
) -> str:
    """Render the self-contained Mission Control HTML page.

    In live_mode=True, polls /api/state every poll_seconds (30s when idle, paused when hidden).
    In live_mode=False, renders initial_state statically with zero network calls.
    """
    embedded = json.dumps(initial_state or {}, separators=(",", ":")).replace("</", "<\\/")
    live_flag = "true" if live_mode else "false"
    return _DASHBOARD_HTML_TEMPLATE.replace("__INITIAL_STATE__", embedded).replace(
        "__LIVE_MODE__", live_flag
    ).replace("__POLL_SECONDS__", str(max(5, int(poll_seconds))))


class _StateCache:
    """Thread-safe on-demand cache so idle tabs cost 0 GitHub API calls."""

    def __init__(self, ttl_seconds: int = 15, days: int = 7) -> None:
        self.ttl_seconds = max(5, ttl_seconds)
        self.days = days
        self._lock = threading.Lock()
        self._cached: dict[str, Any] | None = None
        self._fetched_at: float = 0.0

    def get(self, force: bool = False) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            min_interval = 3.0 if force else float(self.ttl_seconds)
            if self._cached is not None and (now - self._fetched_at) < min_interval:
                return self._cached

            config = load_factory_config()
            repos = load_repo_configs()
            gh = GitHubClient()
            driver = get_driver(config)
            telemetry = TelemetryStore()
            state = collect_live_state(
                config=config,
                repos=repos,
                gh=gh,
                driver=driver,
                telemetry=telemetry,
                days=self.days,
                live=True,
            )
            self._cached = state
            self._fetched_at = time.monotonic()
            return state


def make_dashboard_server(
    host: str,
    port: int,
    poll_seconds: int = 15,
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


_DASHBOARD_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Software Factory · Mission Control</title>
<style>
  :root {
    --bg: var(--background, #0b0d12);
    --surface: var(--card, #131720);
    --surface2: var(--secondary, #1a202c);
    --fg: var(--foreground, #eef2f8);
    --muted: var(--muted-foreground, #8e99ad);
    --bdr: var(--border, #262f40);
    --ok: var(--success, #22c55e);
    --warn: var(--warning, #f59e0b);
    --info-c: var(--info, #3b82f6);
    --err: var(--destructive, #ef4444);
    --purp: var(--chart-4, #a855f7);
    --code-bg: var(--code-background, #0f131b);
    --rad: var(--radius, 10px);
    --sans: var(--font-sans, -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif);
    --mono: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace);
  }
  html[data-theme="light"] {
    --bg: #f6f8fb;
    --surface: #ffffff;
    --surface2: #f1f4f9;
    --fg: #111827;
    --muted: #64748b;
    --bdr: #dde3ee;
    --code-bg: #eef2f7;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 18px;
    background: var(--bg);
    color: var(--fg);
    font-family: var(--sans);
    line-height: 1.45;
  }
  body.embedded {
    background: transparent;
    padding: 0;
  }
  .wrap { max-width: 1260px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }
  a { color: inherit; text-decoration: none; }
  a:hover { text-decoration: underline; }

  /* Header */
  .topbar {
    background: var(--surface);
    border: 1px solid var(--bdr);
    border-radius: var(--rad);
    padding: 14px 16px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .pulse {
    width: 10px; height: 10px; border-radius: 50%;
    background: var(--ok);
    box-shadow: 0 0 0 0 color-mix(in srgb, var(--ok) 60%, transparent);
    animation: pulse 2.2s infinite;
  }
  .pulse.err { background: var(--err); animation: none; }
  @keyframes pulse {
    0% { box-shadow: 0 0 0 0 color-mix(in srgb, var(--ok) 55%, transparent); }
    70% { box-shadow: 0 0 0 8px transparent; }
    100% { box-shadow: 0 0 0 0 transparent; }
  }
  .brand h1 { margin: 0; font-size: 16px; font-weight: 700; letter-spacing: -0.01em; }
  .brand-sub { font-family: var(--mono); font-size: 11px; color: var(--muted); }
  .controls { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .btn {
    background: var(--surface2);
    border: 1px solid var(--bdr);
    color: var(--fg);
    border-radius: 7px;
    padding: 5px 10px;
    font-size: 11.5px;
    font-weight: 600;
    cursor: pointer;
    font-family: var(--sans);
  }
  .btn:hover { border-color: var(--info-c); }
  .meta-pill {
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
    background: var(--surface2);
    border: 1px solid var(--bdr);
    border-radius: 999px;
    padding: 3px 9px;
  }

  /* Summary KPI + Models strip */
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(6, 1fr);
    gap: 10px;
  }
  @media (max-width: 900px) { .kpi-grid { grid-template-columns: repeat(3, 1fr); } }
  @media (max-width: 520px) { .kpi-grid { grid-template-columns: repeat(2, 1fr); } }
  .kpi {
    background: var(--surface);
    border: 1px solid var(--bdr);
    border-radius: var(--rad);
    padding: 11px 13px;
  }
  .kpi-v { font-family: var(--mono); font-size: 19px; font-weight: 700; line-height: 1.15; }
  .kpi-l { font-size: 11px; color: var(--muted); margin-top: 3px; }
  .slots { display: flex; gap: 4px; margin-top: 6px; }
  .slot { height: 5px; flex: 1; border-radius: 3px; background: var(--surface2); border: 1px solid var(--bdr); }
  .slot.on { background: var(--warn); border-color: var(--warn); }

  .models-bar {
    display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
    background: var(--surface); border: 1px solid var(--bdr); border-radius: var(--rad);
    padding: 9px 14px; font-size: 11.5px;
  }
  .models-lbl { font-family: var(--mono); font-size: 10.5px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); margin-right: 4px; }
  .mchip {
    font-family: var(--mono); font-size: 11px; padding: 2px 8px; border-radius: 6px;
    background: var(--surface2); border: 1px solid var(--bdr);
  }
  .mchip b { color: var(--muted); font-weight: 500; margin-right: 4px; }

  /* Action Needed */
  .action-box {
    background: color-mix(in srgb, var(--warn) 9%, var(--surface));
    border: 1px solid color-mix(in srgb, var(--warn) 45%, var(--bdr));
    border-radius: var(--rad);
    padding: 12px 14px;
  }
  .sec-hd {
    display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px;
  }
  .sec-title {
    margin: 0; font-size: 11.5px; font-weight: 700; text-transform: uppercase;
    letter-spacing: 0.06em; color: var(--muted);
  }
  .action-list { display: flex; flex-direction: column; gap: 7px; }
  .action-item {
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    background: var(--surface); border: 1px solid var(--bdr); border-radius: 8px; padding: 8px 11px;
    font-size: 12.5px;
  }

  /* Filter Tabs */
  .tabs { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
  .tab {
    background: var(--surface); border: 1px solid var(--bdr); color: var(--muted);
    border-radius: 999px; padding: 4px 11px; font-size: 11.5px; font-weight: 600; cursor: pointer;
    font-family: var(--mono);
  }
  .tab.active {
    background: color-mix(in srgb, var(--info-c) 16%, var(--surface));
    border-color: var(--info-c);
    color: var(--fg);
  }

  /* Repo Pipeline Card */
  .repo-card {
    background: var(--surface);
    border: 1px solid var(--bdr);
    border-radius: var(--rad);
    padding: 14px;
  }
  .repo-head {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
    margin-bottom: 12px;
  }
  .repo-name { font-size: 14px; font-weight: 700; font-family: var(--mono); }
  .repo-meta { font-family: var(--mono); font-size: 11px; color: var(--muted); display: flex; gap: 8px; flex-wrap: wrap; }

  .lanes {
    display: grid;
    grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 9px;
  }
  @media (max-width: 980px) { .lanes { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (max-width: 560px) { .lanes { grid-template-columns: 1fr; } }
  .lane {
    background: var(--surface2);
    border: 1px solid var(--bdr);
    border-radius: 8px;
    padding: 9px;
    min-height: 92px;
    display: flex; flex-direction: column; gap: 7px;
  }
  .lane-hd {
    display: flex; align-items: center; justify-content: space-between;
    font-family: var(--mono); font-size: 10.5px; font-weight: 700; text-transform: uppercase;
    letter-spacing: 0.05em; color: var(--muted); padding-bottom: 4px; border-bottom: 1px solid var(--bdr);
  }
  .lane-cnt {
    background: var(--surface); border: 1px solid var(--bdr); border-radius: 999px;
    padding: 0 6px; font-size: 10px; color: var(--fg);
  }
  .card {
    background: var(--surface);
    border: 1px solid var(--bdr);
    border-radius: 7px;
    padding: 8px 9px;
    font-size: 12px;
    display: flex; flex-direction: column; gap: 5px;
  }
  .card.run { border-left: 3px solid var(--warn); }
  .card.blk { border-left: 3px solid var(--err); }
  .card.pr  { border-left: 3px solid var(--info-c); }
  .card.ok  { border-left: 3px solid var(--ok); }
  .card.que { border-left: 3px solid var(--muted); }
  .card-title { font-weight: 600; word-break: break-word; }
  .card-sub { font-family: var(--mono); font-size: 10.5px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 5px; align-items: center; }
  .empty { font-size: 11px; color: var(--muted); font-style: italic; padding: 6px 2px; }

  .badge {
    display: inline-block; font-family: var(--mono); font-size: 10px; font-weight: 700;
    padding: 1px 6px; border-radius: 999px; border: 1px solid transparent;
  }
  .b-ok { background: color-mix(in srgb, var(--ok) 15%, transparent); color: var(--ok); border-color: color-mix(in srgb, var(--ok) 40%, transparent); }
  .b-warn { background: color-mix(in srgb, var(--warn) 15%, transparent); color: var(--warn); border-color: color-mix(in srgb, var(--warn) 40%, transparent); }
  .b-info { background: color-mix(in srgb, var(--info-c) 15%, transparent); color: var(--info-c); border-color: color-mix(in srgb, var(--info-c) 40%, transparent); }
  .b-err { background: color-mix(in srgb, var(--err) 15%, transparent); color: var(--err); border-color: color-mix(in srgb, var(--err) 40%, transparent); }
  .b-purp { background: color-mix(in srgb, var(--purp) 15%, transparent); color: var(--purp); border-color: color-mix(in srgb, var(--purp) 40%, transparent); }
  .b-mut { background: var(--code-bg); color: var(--muted); border-color: var(--bdr); }

  /* Bottom Analytics + Feed */
  .bottom { display: grid; grid-template-columns: 1fr 1.2fr; gap: 14px; }
  @media (max-width: 820px) { .bottom { grid-template-columns: 1fr; } }
  .panel {
    background: var(--surface); border: 1px solid var(--bdr); border-radius: var(--rad); padding: 14px;
  }
  .bar-row { display: grid; grid-template-columns: 140px 1fr 34px; gap: 8px; align-items: center; margin: 6px 0; font-size: 11.5px; }
  .bar-track { height: 8px; background: var(--surface2); border-radius: 999px; overflow: hidden; }
  .bar-fill { height: 100%; background: var(--ok); border-radius: 999px; }
  .bar-fill.cat { background: var(--info-c); }
  .feed { display: flex; flex-direction: column; gap: 6px; max-height: 260px; overflow-y: auto; }
  .ev {
    display: flex; justify-content: space-between; gap: 8px; font-size: 11.5px;
    padding: 5px 8px; background: var(--surface2); border-radius: 6px; font-family: var(--mono);
  }
  .ev-ts { color: var(--muted); white-space: nowrap; }
</style>
</head>
<body>
<div class="wrap" id="app">
  <div class="topbar">
    <div class="brand">
      <span class="pulse" id="pulse"></span>
      <div>
        <h1>Software Factory · Mission Control</h1>
        <div class="brand-sub" id="subtitle">Loading state…</div>
      </div>
    </div>
    <div class="controls">
      <span class="meta-pill" id="refresh-pill">snapshot</span>
      <button class="btn" id="refresh-btn" style="display:none">Refresh</button>
      <button class="btn" id="theme-btn">Light</button>
    </div>
  </div>
  <div id="content"></div>
</div>
<script>
const LIVE_MODE = __LIVE_MODE__;
const POLL_SECONDS = __POLL_SECONDS__;
const INITIAL_STATE = __INITIAL_STATE__;

let currentState = INITIAL_STATE && INITIAL_STATE.generated_at ? INITIAL_STATE : null;
let selectedRepo = "ALL";
let countdown = POLL_SECONDS;
let timerId = null;

if (!LIVE_MODE) {
  document.body.classList.add("embedded");
  document.getElementById("theme-btn").style.display = "none";
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({
    "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"
  }[c]));
}

function relTime(iso) {
  if (!iso) return "";
  const ms = Date.now() - Date.parse(iso);
  if (isNaN(ms)) return "";
  const s = Math.max(0, Math.floor(ms / 1000));
  if (s < 60) return s + "s ago";
  const m = Math.floor(s / 60);
  if (m < 60) return m + "m ago";
  const h = Math.floor(m / 60);
  if (h < 48) return h + "h ago";
  return Math.floor(h / 24) + "d ago";
}

function ciBadge(ci) {
  const c = String(ci || "NONE").toUpperCase();
  if (c === "SUCCESS") return '<span class="badge b-ok">CI green</span>';
  if (c === "FAILURE" || c === "ERROR") return '<span class="badge b-err">CI failed</span>';
  if (c === "PENDING" || c === "EXPECTED") return '<span class="badge b-warn">CI pending</span>';
  return '<span class="badge b-mut">no CI</span>';
}

function render(st) {
  if (!st) return;
  currentState = st;
  const t = st.totals || {};
  const tel = st.telemetry || {};
  const models = st.models || {};
  const wState = st.watcher || {};

  document.getElementById("subtitle").textContent =
    `${st.host || "local"} · driver:${st.driver || "t3"} · v${st.version || ""} · updated ${relTime(st.generated_at) || "now"}` +
    (wState.active === true ? " · watcher active" : (wState.active === false ? " · watcher stopped" : ""));

  const slotsHtml = Array.from({length: st.max_workers || 3}, (_, i) =>
    `<div class="slot ${i < (st.active_workers || 0) ? "on" : ""}"></div>`
  ).join("");

  const fpRate = tel.first_pass_lgtm_rate != null ? Math.round(tel.first_pass_lgtm_rate * 100) + "%" : "n/a";
  const autoRate = tel.autonomy_rate != null ? Math.round(tel.autonomy_rate * 100) + "%" : "n/a";
  const cyc = tel.median_cycle_minutes != null ? tel.median_cycle_minutes + "m" : "n/a";

  let html = `
    <div class="kpi-grid">
      <div class="kpi">
        <div class="kpi-v" style="color:var(--warn)">${st.active_workers || 0} / ${st.max_workers || 3}</div>
        <div class="kpi-l">Active Workers</div>
        <div class="slots">${slotsHtml}</div>
      </div>
      <div class="kpi">
        <div class="kpi-v" style="color:var(--info-c)">${t.pr_open || 0}</div>
        <div class="kpi-l">PRs Ready for LGTM</div>
      </div>
      <div class="kpi">
        <div class="kpi-v" style="color:${(t.blocked || 0) > 0 ? "var(--err)" : "var(--fg)"}">${t.blocked || 0}</div>
        <div class="kpi-l">Blocked Questions</div>
      </div>
      <div class="kpi">
        <div class="kpi-v" style="color:var(--ok)">${tel.total_merges || 0}</div>
        <div class="kpi-l">Merged (${tel.window_days || 7}d)</div>
      </div>
      <div class="kpi">
        <div class="kpi-v">${fpRate}</div>
        <div class="kpi-l">First-Pass LGTM · Auto ${autoRate}</div>
      </div>
      <div class="kpi">
        <div class="kpi-v">${cyc}</div>
        <div class="kpi-l">Median Cycle · Heals ${tel.auto_healed_count || 0}</div>
      </div>
    </div>

    <div class="models-bar">
      <span class="models-lbl">Models</span>
      <span class="mchip"><b>worker</b>${esc(models.worker)}</span>
      <span class="mchip"><b>complex</b>${esc(models.worker_complex)}</span>
      <span class="mchip"><b>reviewer</b>${esc(models.reviewer)}</span>
      <span class="mchip"><b>retro</b>${esc(models.retro)}</span>
    </div>
  `;

  if (st.action_needed && st.action_needed.length > 0) {
    html += `<div class="action-box">
      <div class="sec-hd"><h3 class="sec-title">Action Needed (${st.action_needed.length})</h3></div>
      <div class="action-list">` +
      st.action_needed.map(a => {
        const badge = a.kind === "blocked"
          ? '<span class="badge b-err">BLOCKED</span>'
          : '<span class="badge b-info">PR READY</span> ' + ciBadge(a.ci);
        const extra = a.mergeable === "CONFLICTING" ? ' <span class="badge b-warn">CONFLICT</span>' : "";
        return `<div class="action-item">
          <div>${badge}${extra} <a href="${esc(a.url)}" target="_blank" rel="noopener"><b>${esc(a.repo)}#${esc(a.number)}</b> ${esc(a.title)}</a></div>
          <span class="brand-sub">${relTime(a.updated_at)}</span>
        </div>`;
      }).join("") +
      `</div></div>`;
  }

  const repos = st.repos || [];
  html += `<div class="tabs">
    <button class="tab ${selectedRepo === "ALL" ? "active" : ""}" data-repo="ALL">All Repos (${repos.length})</button>` +
    repos.map(r => {
      const active = (r.counts.queued + r.counts.in_progress + r.counts.blocked + r.counts.pr_open);
      return `<button class="tab ${selectedRepo === r.name ? "active" : ""}" data-repo="${esc(r.name)}">${esc(r.short_name)} (${active})</button>`;
    }).join("") +
  `</div>`;

  const visibleRepos = selectedRepo === "ALL" ? repos : repos.filter(r => r.name === selectedRepo);
  for (const r of visibleRepos) {
    const authors = (r.allowed_authors && r.allowed_authors.length) ? `authors:${r.allowed_authors.join(",")}` : "owner-only";
    html += `<div class="repo-card">
      <div class="repo-head">
        <div class="repo-name">${esc(r.name)}</div>
        <div class="repo-meta">
          <span>base:${esc(r.base_branch)}</span>
          <span>merge:${esc(r.merge_method)}</span>
          <span>${esc(authors)}</span>
          ${r.error ? `<span class="badge b-err">${esc(r.error)}</span>` : ""}
        </div>
      </div>
      <div class="lanes">
        ${renderLane("Queued", r.queued, "que", item => `
          <div class="card-title"><a href="${esc(item.url)}" target="_blank" rel="noopener">#${item.number} ${esc(item.title)}</a></div>
          <div class="card-sub">
            ${item.urgent ? '<span class="badge b-err">URGENT</span>' : ""}
            ${item.complex ? '<span class="badge b-purp">COMPLEX</span>' : ""}
            ${item.auto_merge ? '<span class="badge b-ok">AUTO-MERGE</span>' : ""}
            <span>${relTime(item.created_at)}</span>
          </div>
        `)}
        ${renderLane("In Progress", r.in_progress, "run", item => {
          const w = item.worker;
          const tLink = w && w.link ? `<a class="badge b-info" href="${esc(w.link)}" target="_blank" rel="noopener">Thread ↗</a>` : "";
          const wState = w ? `<span class="badge b-warn">${esc(w.state)}</span>` : "";
          return `
            <div class="card-title"><a href="${esc(item.url)}" target="_blank" rel="noopener">#${item.number} ${esc(item.title)}</a></div>
            <div class="card-sub">
              <span class="badge b-mut">${esc(item.model)}</span>
              ${wState} ${tLink}
              <span>${relTime(item.updated_at)}</span>
            </div>
          `;
        })}
        ${renderLane("Blocked", r.blocked, "blk", item => `
          <div class="card-title"><a href="${esc(item.url)}" target="_blank" rel="noopener">#${item.number} ${esc(item.title)}</a></div>
          <div class="card-sub"><span class="badge b-err">needs reply</span><span>${relTime(item.updated_at)}</span></div>
        `)}
        ${renderLane("PR Open", r.pr_open, "pr", item => {
          const pr = item.pr || {};
          const url = pr.url || item.url;
          const conflict = pr.mergeable === "CONFLICTING" ? '<span class="badge b-err">CONFLICT</span>' : "";
          return `
            <div class="card-title"><a href="${esc(url)}" target="_blank" rel="noopener">PR #${esc(pr.number || "?")} ${esc(pr.title || item.title)}</a></div>
            <div class="card-sub">
              ${ciBadge(pr.ci)} ${conflict}
              ${item.auto_merge ? '<span class="badge b-ok">AUTO</span>' : ""}
              <span>issue #${item.number}</span>
            </div>
          `;
        })}
        ${renderLane("Recently Merged", r.merged, "ok", item => `
          <div class="card-title"><a href="${esc(item.url)}" target="_blank" rel="noopener">PR #${esc(item.number)} ${esc(item.title)}</a></div>
          <div class="card-sub"><span class="badge b-ok">merged</span><span>${relTime(item.merged_at)}</span></div>
        `)}
      </div>
    </div>`;
  }

  // Analytics & Recent Events
  const perRepo = tel.per_repo_merges || {};
  const maxMerges = Math.max(1, ...Object.values(perRepo));
  const repoBars = Object.entries(perRepo).length
    ? Object.entries(perRepo).map(([name, cnt]) => `
        <div class="bar-row">
          <span style="font-family:var(--mono);overflow:hidden;text-overflow:ellipsis">${esc(name.split("/").pop())}</span>
          <div class="bar-track"><div class="bar-fill" style="width:${Math.round(cnt / maxMerges * 100)}%"></div></div>
          <span style="font-family:var(--mono);text-align:right">${cnt}</span>
        </div>`).join("")
    : '<div class="empty">No merges recorded in window yet.</div>';

  const revCats = tel.reviewer_categories || {};
  const maxCats = Math.max(1, ...Object.values(revCats));
  const catBars = Object.entries(revCats).length
    ? Object.entries(revCats).map(([cat, cnt]) => `
        <div class="bar-row">
          <span style="font-family:var(--mono)">${esc(cat)}</span>
          <div class="bar-track"><div class="bar-fill cat" style="width:${Math.round(cnt / maxCats * 100)}%"></div></div>
          <span style="font-family:var(--mono);text-align:right">${cnt}</span>
        </div>`).join("")
    : '<div class="empty">Zero reviewer findings in window.</div>';

  const events = st.recent_events || [];
  const feedHtml = events.length
    ? events.map(ev => {
        const who = ev.repo ? `${ev.repo.split("/").pop()}${ev.issue ? "#" + ev.issue : ""}` : "";
        const extra = ev.verdict ? ` (${ev.verdict})` : (ev.kind ? ` (${ev.kind})` : (ev.command ? ` (/${ev.command})` : ""));
        return `<div class="ev"><span><b>${esc(ev.event)}</b> ${esc(who)}${esc(extra)}</span><span class="ev-ts">${relTime(ev.ts)}</span></div>`;
      }).join("")
    : '<div class="empty">No telemetry events yet.</div>';

  html += `
    <div class="bottom">
      <div class="panel">
        <div class="sec-hd"><h3 class="sec-title">Merges by Repo (${tel.window_days || 7}d)</h3></div>
        ${repoBars}
        <div class="sec-hd" style="margin-top:14px"><h3 class="sec-title">Reviewer Catch Categories</h3></div>
        ${catBars}
      </div>
      <div class="panel">
        <div class="sec-hd"><h3 class="sec-title">Recent Factory Events</h3></div>
        <div class="feed">${feedHtml}</div>
      </div>
    </div>
  `;

  document.getElementById("content").innerHTML = html;
  document.querySelectorAll(".tab").forEach(btn => {
    btn.addEventListener("click", () => {
      selectedRepo = btn.dataset.repo;
      render(currentState);
    });
  });
}

function renderLane(title, items, cls, cardFn) {
  const arr = items || [];
  const body = arr.length
    ? arr.map(item => `<div class="card ${cls}">${cardFn(item)}</div>`).join("")
    : '<div class="empty">none</div>';
  return `<div class="lane">
    <div class="lane-hd"><span>${title}</span><span class="lane-cnt">${arr.length}</span></div>
    ${body}
  </div>`;
}

async function fetchLive(force = false) {
  const pill = document.getElementById("refresh-pill");
  const pulse = document.getElementById("pulse");
  pill.textContent = "syncing…";
  try {
    const base = window.location.pathname.replace(/\/index\.html$/, "").replace(/\/+$/, "");
    const resp = await fetch(base + "/api/state" + (force ? "?refresh=1" : ""), {cache: "no-store"});
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const data = await resp.json();
    pulse.classList.remove("err");
    render(data);
    const busy = (data.totals && (data.totals.in_progress > 0 || data.totals.queued > 0));
    countdown = busy ? POLL_SECONDS : Math.max(POLL_SECONDS * 2, 30);
    pill.textContent = `next in ${countdown}s`;
  } catch (e) {
    pulse.classList.add("err");
    pill.textContent = "offline · retrying";
    countdown = POLL_SECONDS;
  }
}

document.getElementById("theme-btn").addEventListener("click", () => {
  const root = document.documentElement;
  const next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
  root.setAttribute("data-theme", next);
  document.getElementById("theme-btn").textContent = next === "dark" ? "Light" : "Dark";
});

if (LIVE_MODE) {
  const rbtn = document.getElementById("refresh-btn");
  rbtn.style.display = "inline-block";
  rbtn.addEventListener("click", () => fetchLive(true));
  fetchLive(false);
  timerId = setInterval(() => {
    if (document.hidden) {
      document.getElementById("refresh-pill").textContent = "paused (tab hidden)";
      return;
    }
    countdown -= 1;
    if (countdown <= 0) {
      fetchLive(false);
    } else {
      document.getElementById("refresh-pill").textContent = `next in ${countdown}s`;
    }
  }, 1000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) fetchLive(false);
  });
} else if (currentState) {
  render(currentState);
}
</script>
</body>
</html>
"""
