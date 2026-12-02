"""Command-line interface for software-factory."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from . import __version__
from .config import (
    DEFAULT_LABELS,
    config_home,
    factory_root,
    find_repo_config,
    load_factory_config,
    load_repo_configs,
)
from .dispatcher import Dispatcher
from .doctor import run_doctor
from .drivers import get_driver
from .github import GitHubClient
from .preflight import format_preflight, run_preflight
from .retro import run_retro
from .reviewer import run_review
from .scheduler import install_schedule, uninstall_schedule
from .telemetry import TelemetryStore
from .watcher import Watcher

LABEL_SPECS = [
    ("queue", "0e8a16", "Queue this issue for the software factory"),
    ("in_progress", "fbca04", "A factory worker is actively working on this issue"),
    ("pr_open", "1d76db", "Factory PR is open with green CI, waiting for review / LGTM"),
    ("blocked", "b60205", "Factory needs your input: reply on this issue to resume"),
    ("complex", "5319e7", "Opt-in to the stronger worker_complex model for this issue"),
]


def cmd_watch(args: argparse.Namespace) -> int:
    config = load_factory_config()
    repos = load_repo_configs()
    gh = GitHubClient()
    driver = get_driver(config)
    telemetry = TelemetryStore()
    dispatcher = Dispatcher(config, repos, gh, driver, telemetry=telemetry)
    watcher = Watcher(config, repos, gh, driver, dispatch_fn=dispatcher.run)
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
    actions = Dispatcher(config, repos, gh, driver, telemetry=TelemetryStore()).run()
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
        f"  1. Edit {dst_cfg} (driver, models, max_workers)\n"
        f"  2. Copy {example_dst} to {repos_dir}/<repo-name>.md and fill it in\n"
        "  3. Run: factory setup-labels <owner/repo>\n"
        "  4. Run: factory doctor\n"
        "  5. Run: factory install-schedule\n"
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


def cmd_install_schedule(args: argparse.Namespace) -> int:
    config = load_factory_config()
    for line in install_schedule(config, dry_run=args.dry_run):
        print(line)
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
    summary = TelemetryStore().summarize(days=args.days)
    print(f"software-factory v{__version__}")
    print(f"  config dir:  {config_home()}")
    print(f"  driver:      {config.driver}")
    print(f"  max workers: {config.max_workers}")
    print(f"  models:      worker={config.worker_model.model}, complex={config.worker_complex_model.model}, reviewer={config.reviewer_model.model}")
    print(f"  repos ({len(repos)}):   {', '.join(r.name for r in repos) or '(none)'}")
    print(f"\nLast {args.days} day(s) telemetry:")
    print(f"  merged PRs:      {summary['total_merges']}")
    rate = summary["first_pass_lgtm_rate"]
    rate_str = f"{rate * 100:.0f}%" if rate is not None else "n/a"
    print(f"  first-pass LGTM: {rate_str} ({summary['first_pass_merges']}/{summary['total_merges']})")
    if summary["counts"]:
        print(f"  events:          {summary['counts']}")
    if summary["reviewer_categories"]:
        print(f"  reviewer flags:  {summary['reviewer_categories']}")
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
    w.set_defaults(func=cmd_watch)

    d = sub.add_parser("dispatch", help="Run one deterministic dispatch pass across all configured repos")
    d.set_defaults(func=cmd_dispatch)

    pf = sub.add_parser("preflight", help="Run deterministic anti-slop diff audit and repo checks")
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

    sl = sub.add_parser("setup-labels", help="Create or update factory labels on a GitHub repo")
    sl.add_argument("repo", help="GitHub repository in owner/name format")
    sl.set_defaults(func=cmd_setup_labels)

    ins = sub.add_parser("install-schedule", help="Install 1-min watcher & daily retro schedule (Linux systemd / macOS launchd)")
    ins.add_argument("--dry-run", action="store_true", help="Show files without installing")
    ins.set_defaults(func=cmd_install_schedule)

    uns = sub.add_parser("uninstall-schedule", help="Remove installed watcher & retro schedules")
    uns.set_defaults(func=cmd_uninstall_schedule)

    isk = sub.add_parser("install-skills", help="Symlink skills into ~/.claude/skills (or custom --dest)")
    isk.add_argument("--dest", default="~/.claude/skills", help="Destination skills directory")
    isk.set_defaults(func=cmd_install_skills)

    doc = sub.add_parser("doctor", help="Verify tools, config, repos, ADE driver, and scheduler")
    doc.set_defaults(func=cmd_doctor)

    st = sub.add_parser("status", help="Show factory config and recent telemetry summary")
    st.add_argument("--days", type=int, default=7, help="Telemetry lookback days (default: 7)")
    st.set_defaults(func=cmd_status)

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
