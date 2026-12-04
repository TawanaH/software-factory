"""Command-line interface for software-factory."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

from . import __version__
from .config import (
    DEFAULT_LABELS,
    config_home,
    factory_root,
    find_repo_config,
    load_factory_config,
    load_repo_configs,
    state_home,
)
from .dashboard import (
    collect_live_state,
    format_terminal_status,
    render_dashboard_html,
    serve_dashboard,
)
from .dispatcher import Dispatcher
from .doctor import run_doctor, run_doctor_fix
from .drivers import DriverError, get_driver
from .github import GitHubClient
from .intake import draft_issue, post_drafted_issue
from .notify import Notifier
from .onboard import LABEL_SPECS, onboard_repo
from .preflight import format_preflight, run_preflight
from .retro import run_retro
from .reviewer import run_review
from .scheduler import install_schedule, uninstall_schedule
from .telemetry import TelemetryStore
from .notify import notify_desktop
from .updater import UpdateError, self_update
from .watcher import Watcher


def cmd_watch(args: argparse.Namespace) -> int:
    config = load_factory_config()
    if getattr(args, "active_seconds", 0):
        config.watch.active_seconds = max(3, int(args.active_seconds))
    if getattr(args, "idle_seconds", 0):
        config.watch.idle_seconds = max(config.watch.active_seconds, int(args.idle_seconds))
    repos = load_repo_configs()
    gh = GitHubClient()
    driver = get_driver(config)
    telemetry = TelemetryStore()
    notifier = Notifier(config.notifications)
    dispatcher = Dispatcher(config, repos, gh, driver, telemetry=telemetry, notifier=notifier)
    watcher = Watcher(config, repos, gh, driver, dispatch_fn=dispatcher.run)

    if getattr(args, "daemon", False):
        print(
            f"software-factory watcher daemon started "
            f"(active={config.watch.active_seconds}s, idle={config.watch.idle_seconds}s)",
            flush=True,
        )

        def _log_tick(res: object) -> None:
            if getattr(res, "dispatched", False):
                print(f"dispatched ({getattr(res, 'reason', '')})", flush=True)
                for act in getattr(res, "actions", []) or []:
                    print(f"  {act}", flush=True)

        watcher.serve(on_tick=_log_tick)
        return 0

    res = watcher.run(force=args.force)
    if res.dispatched:
        print(f"dispatched ({res.reason})")
        for act in res.actions:
            print(f"  {act}")
        if not res.actions:
            print("  nothing to do")
        if any(a.startswith("ERROR ") for a in res.actions):
            return 1
    else:
        print(f"quiet ({res.reason})")
    return 0


def cmd_dispatch(args: argparse.Namespace) -> int:
    config = load_factory_config()
    repos = load_repo_configs()
    if not repos:
        print(f"No repo configs found in {config_home() / 'repos'}", file=sys.stderr)
        return 1
    gh = GitHubClient()
    driver = get_driver(config)
    ok, msg = driver.is_available()
    if not ok:
        print(f"Driver '{driver.name}' unavailable: {msg}", file=sys.stderr)
        return 1
    actions = Dispatcher(
        config,
        repos,
        gh,
        driver,
        telemetry=TelemetryStore(),
        notifier=Notifier(config.notifications),
    ).run()
    if not actions:
        print("nothing to do")
    else:
        for act in actions:
            print(act)
    return 1 if any(a.startswith("ERROR ") for a in actions) else 0


def cmd_preflight(args: argparse.Namespace) -> int:
    config = load_factory_config()
    repo = find_repo_config(args.repo) if args.repo else None
    cwd = Path(args.cwd).resolve()
    base = args.base or (repo.base_branch if repo else "main")
    report = run_preflight(
        cwd=cwd,
        base=base,
        config=config,
        repo=repo,
        run_commands=not args.no_commands,
    )
    print(format_preflight(report, as_json=args.json))
    return 0 if report.ok else 1


def cmd_review(args: argparse.Namespace) -> int:
    config = load_factory_config()
    repo = find_repo_config(args.repo) if args.repo else None
    cwd = Path(args.cwd).resolve()
    base = args.base or (repo.base_branch if repo else "main")
    driver = get_driver(config)
    gh = GitHubClient() if (repo and args.issue is not None) else None
    try:
        result = run_review(
            cwd=cwd,
            base=base,
            config=config,
            driver=driver,
            repo=repo,
            issue_num=args.issue,
            gh=gh,
            telemetry=TelemetryStore(),
            force=args.force,
        )
    except DriverError as exc:
        print(f"reviewer unavailable: {exc}", file=sys.stderr)
        return 3
    print(json.dumps(result.to_dict(), indent=2))
    return 0 if result.is_clean else 2


def cmd_retro(args: argparse.Namespace) -> int:
    config = load_factory_config()
    repos = load_repo_configs()
    driver = get_driver(config)
    gh = GitHubClient() if not args.no_github else None
    res = run_retro(
        config=config,
        repos=repos,
        driver=driver,
        telemetry=TelemetryStore(),
        gh=gh,
        days=args.days,
        dry_run=args.dry_run,
        open_issue=args.open_issue,
    )
    print(res.reason)
    if res.report_path:
        print(f"report: {res.report_path}")
    if res.issue_url:
        print(f"issue:  {res.issue_url}")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    cfg_dir = config_home()
    repos_dir = cfg_dir / "repos"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    repos_dir.mkdir(parents=True, exist_ok=True)

    preset_map = {
        "claude-only": "config.claude-only.json",
        "claude-gemini": "config.claude-gemini.json",
    }
    tpl_dir = factory_root() / "templates"
    src_cfg = tpl_dir / preset_map[args.preset]
    dst_cfg = cfg_dir / "config.json"

    if dst_cfg.exists() and not args.force:
        print(f"keeping existing {dst_cfg} (use --force to overwrite)")
    else:
        shutil.copyfile(src_cfg, dst_cfg)
        print(f"wrote {dst_cfg} (preset={args.preset})")

    example_dst = repos_dir / "example.example.md"
    shutil.copyfile(tpl_dir / "repo.example.md", example_dst)
    print(f"wrote template {example_dst}")
    print(
        "\nNext steps:\n"
        f"  1. Edit {dst_cfg} (driver, models, max_workers, dashboard.bind)\n"
        "  2. Run: factory onboard <owner/repo> --path /path/to/clone\n"
        "  3. Run: factory doctor\n"
        "  4. Run: factory install-schedule\n"
    )
    return 0


def cmd_setup_labels(args: argparse.Namespace) -> int:
    config = load_factory_config()
    gh = GitHubClient()
    for key, color, desc in LABEL_SPECS:
        name = config.labels.get(key, DEFAULT_LABELS[key])
        gh.ensure_label(args.repo, name, color, desc)
        print(f"ok  {name} ({args.repo})")
    return 0


def cmd_onboard(args: argparse.Namespace) -> int:
    config = load_factory_config()
    gh = GitHubClient()
    clone = Path(args.path) if args.path else None
    res = onboard_repo(
        repo=args.repo,
        config=config,
        gh=gh,
        local_clone=clone,
        t3_project=args.t3_project,
        allowed_authors=args.allow_author or [],
        setup_labels=not args.no_labels,
        force=args.force,
    )
    print(f"onboarded {res.repo} -> {res.config_path}")
    print(f"  base_branch:        {res.base_branch}")
    print(f"  preflight_commands: {res.detected_commands or '(none detected)'}")
    print(f"  protected_paths:    {res.detected_protected or '(none detected)'}")
    if res.labels_created:
        print(f"  labels ensured:     {', '.join(res.labels_created)}")
    return 0


def cmd_queue(args: argparse.Namespace) -> int:
    config = load_factory_config()
    repo = find_repo_config(args.repo)
    if repo is None:
        print(f"Repo '{args.repo}' not found in {config_home() / 'repos'}", file=sys.stderr)
        return 1
    driver = get_driver(config)
    extra: list[str] = []
    if args.urgent:
        extra.append(config.labels["urgent"])
    if args.complex:
        extra.append(config.labels["complex"])
    if args.auto_merge:
        extra.append(config.labels["auto_merge"])

    draft = draft_issue(args.request, repo, config, driver, extra_labels=extra)
    print(f"Repo:   {repo.name}")
    print(f"Labels: {', '.join(draft.labels)}")
    print(f"Title:  {draft.title}\n")
    print(draft.body)
    if args.dry_run:
        return 0
    if not args.yes:
        ans = input("\nCreate this GitHub issue? [y/N] ").strip().lower()
        if ans not in {"y", "yes"}:
            print("aborted")
            return 0
    url = post_drafted_issue(GitHubClient(), repo, draft)
    print(f"\ncreated: {url}")
    return 0


def cmd_install_schedule(args: argparse.Namespace) -> int:
    config = load_factory_config()
    for line in install_schedule(config, dry_run=args.dry_run):
        print(line)
    return 0


def cmd_self_update(args: argparse.Namespace) -> int:
    root = factory_root()
    factory_bin = str(root / "bin" / "factory")
    try:
        config = load_factory_config()
        post_update = [[factory_bin, "install-schedule"], [factory_bin, "doctor"]]
        for line in self_update(root, config.self_update, post_update, state_home()):
            print(line)
    except Exception as exc:  # noqa: BLE001 - every failure must reach the user
        detail = str(exc) or type(exc).__name__
        print(f"self-update failed: {detail}", file=sys.stderr)
        notify_desktop("Software factory update failed", detail.splitlines()[0], urgency="critical")
        return 1
    return 0


def cmd_uninstall_schedule(args: argparse.Namespace) -> int:
    for line in uninstall_schedule():
        print(line)
    return 0


def cmd_install_skills(args: argparse.Namespace) -> int:
    src_root = factory_root() / "skills"
    dest_root = Path(args.dest).expanduser()
    dest_root.mkdir(parents=True, exist_ok=True)
    for skill_dir in sorted(p for p in src_root.iterdir() if p.is_dir()):
        link = dest_root / skill_dir.name
        if link.exists() and not link.is_symlink():
            print(f"skip {link} (exists and is not a symlink)", file=sys.stderr)
            continue
        if link.is_symlink():
            link.unlink()
        link.symlink_to(skill_dir)
        print(f"installed {skill_dir.name} -> {skill_dir}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    if args.fix:
        for msg in run_doctor_fix():
            print(f"[FIX ] {msg}")
    checks = run_doctor()
    failed = False
    for chk in checks:
        if chk.ok:
            tag = "OK  "
        elif chk.warn_only:
            tag = "WARN"
        else:
            tag = "FAIL"
            failed = True
        print(f"[{tag}] {chk.name:16s} {chk.detail}")
    return 1 if failed else 0


def cmd_status(args: argparse.Namespace) -> int:
    config = load_factory_config()
    repos = load_repo_configs()
    gh = GitHubClient()
    driver = get_driver(config)
    telemetry = TelemetryStore()

    def _print_once() -> None:
        state = collect_live_state(
            config=config,
            repos=repos,
            gh=gh,
            driver=driver,
            telemetry=telemetry,
            days=args.days,
            live=not args.offline,
        )
        if args.json:
            print(json.dumps(state, indent=2))
        else:
            print(format_terminal_status(state))

    if not args.watch:
        _print_once()
        return 0

    interval = max(5, int(args.interval))
    try:
        while True:
            print("\033[2J\033[H", end="")
            _print_once()
            print(f"\n[refreshing every {interval}s — Ctrl-C to stop]", flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    config = load_factory_config()
    if args.serve:
        bind = args.bind or config.dashboard.bind
        port = args.port or config.dashboard.port
        poll = args.poll or config.dashboard.poll_seconds
        serve_dashboard(bind=bind, port=port, poll_seconds=poll, days=args.days)
        return 0

    repos = load_repo_configs()
    state = collect_live_state(
        config=config,
        repos=repos,
        gh=GitHubClient(),
        driver=get_driver(config),
        telemetry=TelemetryStore(),
        days=args.days,
        live=not args.offline,
    )
    if args.json:
        print(json.dumps(state, indent=2))
        return 0

    html = render_dashboard_html(
        initial_state=state,
        live_mode=False,
        poll_seconds=config.dashboard.poll_seconds,
    )
    out_path = Path(args.html).expanduser() if args.html else (state_home() / "dashboard.html")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    print(str(out_path))
    return 0


def cmd_principles(args: argparse.Namespace) -> int:
    principles_dir = factory_root() / "prompts" / "principles"
    if not principles_dir.exists():
        print("No principles directory found.", file=sys.stderr)
        return 1
    if args.name:
        slug = args.name.strip().lower().replace(" ", "-").removesuffix(".md")
        target = principles_dir / f"{slug}.md"
        if not target.exists():
            available = ", ".join(p.stem for p in sorted(principles_dir.glob("*.md")))
            print(f"Unknown principle '{args.name}'. Available: {available}", file=sys.stderr)
            return 1
        print(target.read_text(encoding="utf-8").rstrip())
        return 0

    for path in sorted(principles_dir.glob("*.md")):
        first_heading = path.stem
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("# "):
                first_heading = line[2:].strip()
                break
        print(f"{path.stem:32s} {first_heading}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="factory",
        description="software-factory: turn GitHub issues into minimal, CI-passing PRs.",
    )
    p.add_argument("--version", action="version", version=f"software-factory {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    w = sub.add_parser("watch", help="Check GitHub fingerprint and dispatch only on changes (0 LLM tokens)")
    w.add_argument("--force", action="store_true", help="Dispatch even if fingerprint is unchanged")
    w.add_argument("--daemon", action="store_true", help="Run continuously with adaptive fast polling")
    w.add_argument("--active-seconds", type=int, default=0, help="Override active poll interval in seconds")
    w.add_argument("--idle-seconds", type=int, default=0, help="Override idle poll interval in seconds")
    w.set_defaults(func=cmd_watch)

    d = sub.add_parser("dispatch", help="Run one deterministic dispatch pass across all configured repos")
    d.set_defaults(func=cmd_dispatch)

    pf = sub.add_parser("preflight", help="Run deterministic anti-slop, security, and risk diff gate")
    pf.add_argument("--repo", default="", help="Repo owner/name or short name")
    pf.add_argument("--base", default="", help="Base branch to diff against")
    pf.add_argument("--cwd", default=".", help="Working tree path (default: .)")
    pf.add_argument("--no-commands", action="store_true", help="Skip repo preflight_commands")
    pf.add_argument("--json", action="store_true", help="Output JSON")
    pf.set_defaults(func=cmd_preflight)

    rv = sub.add_parser("review", help="Run independent fresh-context / cross-model minimalist review")
    rv.add_argument("--repo", default="", help="Repo owner/name or short name")
    rv.add_argument("--issue", type=int, default=None, help="GitHub issue number")
    rv.add_argument("--base", default="", help="Base branch to diff against")
    rv.add_argument("--cwd", default=".", help="Working tree path (default: .)")
    rv.add_argument("--force", action="store_true", help="Review even if diff <= skip_max_lines")
    rv.set_defaults(func=cmd_review)

    rt = sub.add_parser("retro", help="Run daily self-improving retro (0 tokens on quiet days)")
    rt.add_argument("--days", type=int, default=1, help="Lookback window in days (default: 1)")
    rt.add_argument("--dry-run", action="store_true", help="Check activity without invoking LLM")
    rt.add_argument("--open-issue", action="store_true", help="Open sanitized factory-wide issue if proposals exist")
    rt.add_argument("--no-github", action="store_true", help="Skip fetching PR review comment samples")
    rt.set_defaults(func=cmd_retro)

    ini = sub.add_parser("init", help="Initialize private config in ~/.config/software-factory")
    ini.add_argument(
        "--preset",
        choices=["claude-only", "claude-gemini"],
        default="claude-only",
        help="Model tiering preset",
    )
    ini.add_argument("--force", action="store_true", help="Overwrite existing config.json")
    ini.set_defaults(func=cmd_init)

    ob = sub.add_parser("onboard", help="Auto-detect repo toolchain/CI, write repo config, and create labels")
    ob.add_argument("repo", help="GitHub repository in owner/name format")
    ob.add_argument("--path", default="", help="Path to local git clone")
    ob.add_argument("--t3-project", default="", help="Optional T3 project UUID")
    ob.add_argument("--allow-author", action="append", default=[], help="Additional trusted GitHub login (repeatable)")
    ob.add_argument("--no-labels", action="store_true", help="Skip creating GitHub labels")
    ob.add_argument("--force", action="store_true", help="Overwrite existing repo config")
    ob.set_defaults(func=cmd_onboard)

    q = sub.add_parser("queue", help="Draft a codebase-grounded GitHub issue via retro_model and queue it")
    q.add_argument("request", help="Plain-English description of what you want built or fixed")
    q.add_argument("--repo", required=True, help="Configured repo owner/name or short name")
    q.add_argument("--urgent", action="store_true", help="Add factory:urgent priority label")
    q.add_argument("--complex", action="store_true", help="Add factory:complex model label")
    q.add_argument("--auto-merge", action="store_true", help="Add factory:auto-merge label")
    q.add_argument("--dry-run", action="store_true", help="Print draft without creating GitHub issue")
    q.add_argument("--yes", "-y", action="store_true", help="Create issue without interactive prompt")
    q.set_defaults(func=cmd_queue)

    sl = sub.add_parser("setup-labels", help="Create or update factory labels on a GitHub repo")
    sl.add_argument("repo", help="GitHub repository in owner/name format")
    sl.set_defaults(func=cmd_setup_labels)

    ins = sub.add_parser("install-schedule", help="Install watcher timer, daily retro timer, and live dashboard service")
    ins.add_argument("--dry-run", action="store_true", help="Show files without installing")
    ins.set_defaults(func=cmd_install_schedule)

    su = sub.add_parser("self-update", help="Pull the latest factory code if its tests pass, then re-apply the schedule")
    su.set_defaults(func=cmd_self_update)

    uns = sub.add_parser("uninstall-schedule", help="Remove installed watcher, retro, and dashboard services")
    uns.set_defaults(func=cmd_uninstall_schedule)

    isk = sub.add_parser("install-skills", help="Symlink skills into ~/.claude/skills (or custom --dest)")
    isk.add_argument("--dest", default="~/.claude/skills", help="Destination skills directory")
    isk.set_defaults(func=cmd_install_skills)

    doc = sub.add_parser("doctor", help="Verify tools, config, repos, ADE driver, scheduler, and dashboard")
    doc.add_argument("--fix", action="store_true", help="Auto-repair missing labels, orphan worktrees, and stale threads")
    doc.set_defaults(func=cmd_doctor)

    st = sub.add_parser("status", help="Show live multi-repo factory board and telemetry")
    st.add_argument("--days", type=int, default=7, help="Telemetry lookback days (default: 7)")
    st.add_argument("--offline", action="store_true", help="Skip live GitHub/driver queries (local telemetry only)")
    st.add_argument("--watch", action="store_true", help="Refresh terminal live every --interval seconds")
    st.add_argument("--interval", type=int, default=15, help="Refresh interval for --watch (default: 15s)")
    st.add_argument("--json", action="store_true", help="Output raw JSON state")
    st.set_defaults(func=cmd_status)

    dash = sub.add_parser("dashboard", help="Render Mission Control HTML snapshot or serve live auto-refreshing UI")
    dash.add_argument("--serve", action="store_true", help="Start lightweight read-only live HTTP server")
    dash.add_argument("--bind", default="", help="Bind address: '127.0.0.1', 'tailscale', or explicit IP")
    dash.add_argument("--port", type=int, default=0, help="HTTP port (default from config: 8765)")
    dash.add_argument("--poll", type=int, default=0, help="Refresh interval & cache TTL in seconds (default: 15)")
    dash.add_argument("--html", default="", help="Output path for static HTML snapshot")
    dash.add_argument("--days", type=int, default=7, help="Telemetry lookback days (default: 7)")
    dash.add_argument("--offline", action="store_true", help="Skip live GitHub queries for static snapshot")
    dash.add_argument("--json", action="store_true", help="Print live state JSON instead of HTML")
    dash.set_defaults(func=cmd_dashboard)

    pr = sub.add_parser("principles", help="List built-in engineering principles or print one by slug")
    pr.add_argument("name", nargs="?", default="", help="Optional principle slug (e.g. minimal-diff)")
    pr.set_defaults(func=cmd_principles)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
