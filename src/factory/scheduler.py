"""Cross-platform scheduler installer: Linux systemd --user & macOS launchd.

Manages:
  - adaptive persistent watcher daemon (`factory watch --daemon`)
  - daily retro timer/agent (when retro.enabled)
  - self-update timer/agent (when self_update.enabled)
  - lightweight Mission Control dashboard service (when dashboard.enabled)
"""

from __future__ import annotations

import os
import platform
import plistlib
import subprocess
import sys
from pathlib import Path

from .config import FactoryConfig, factory_root, state_home

MAC_WATCH_LABEL = "dev.software-factory.watch"
MAC_RETRO_LABEL = "dev.software-factory.retro"
MAC_DASHBOARD_LABEL = "dev.software-factory.dashboard"
MAC_UPDATE_LABEL = "dev.software-factory.update"


def default_path_env() -> str:
    home = str(Path.home())
    parts = [
        f"{home}/.local/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    return ":".join(parts)


def render_systemd_units(
    factory_bin: Path,
    config: FactoryConfig,
) -> dict[str, str]:
    path_env = default_path_env()
    units: dict[str, str] = {
        "software-factory-watch.service": (
            "[Unit]\n"
            "Description=Software factory adaptive watcher daemon\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f"Environment=PATH={path_env}\n"
            f"ExecStart={factory_bin} watch --daemon\n"
            "Restart=always\n"
            "RestartSec=5\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        ),
    }
    if config.retro.enabled:
        hh = f"{config.retro.hour:02d}"
        mm = f"{config.retro.minute:02d}"
        units["software-factory-retro.service"] = (
            "[Unit]\n"
            "Description=Software factory daily self-improving retro\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"Environment=PATH={path_env}\n"
            f"ExecStart={factory_bin} retro\n"
            "TimeoutStartSec=300\n"
        )
        units["software-factory-retro.timer"] = (
            "[Unit]\n"
            "Description=Run software factory daily retro\n\n"
            "[Timer]\n"
            f"OnCalendar=*-*-* {hh}:{mm}:00\n"
            "Persistent=true\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n"
        )
    if config.self_update.enabled:
        units["software-factory-update.service"] = (
            "[Unit]\n"
            "Description=Software factory self-update: pull the tested latest code\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"Environment=PATH={path_env}\n"
            f"ExecStart={factory_bin} self-update\n"
            "TimeoutStartSec=1800\n"
        )
        units["software-factory-update.timer"] = (
            "[Unit]\n"
            "Description=Run software factory self-update periodically\n\n"
            "[Timer]\n"
            "OnBootSec=5min\n"
            f"OnUnitActiveSec={config.self_update.interval_minutes}min\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n"
        )
    if config.dashboard.enabled:
        units["software-factory-dashboard.service"] = (
            "[Unit]\n"
            "Description=Software factory Mission Control live web UI\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f"Environment=PATH={path_env}\n"
            f"ExecStart={factory_bin} dashboard --serve --bind {config.dashboard.bind} "
            f"--port {config.dashboard.port} --poll {config.dashboard.poll_seconds}\n"
            "Restart=on-failure\n"
            "RestartSec=5\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )
    return units


def render_launchd_plists(
    factory_bin: Path,
    config: FactoryConfig,
    log_dir: Path,
) -> dict[str, bytes]:
    env = {"PATH": default_path_env()}
    watch_plist = {
        "Label": MAC_WATCH_LABEL,
        "ProgramArguments": [str(factory_bin), "watch", "--daemon"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "EnvironmentVariables": env,
        "StandardOutPath": str(log_dir / "watch.stdout.log"),
        "StandardErrorPath": str(log_dir / "watch.stderr.log"),
    }
    plists: dict[str, bytes] = {
        f"{MAC_WATCH_LABEL}.plist": plistlib.dumps(watch_plist),
    }
    if config.retro.enabled:
        retro_plist = {
            "Label": MAC_RETRO_LABEL,
            "ProgramArguments": [str(factory_bin), "retro"],
            "StartCalendarInterval": {
                "Hour": config.retro.hour,
                "Minute": config.retro.minute,
            },
            "EnvironmentVariables": env,
            "StandardOutPath": str(log_dir / "retro.stdout.log"),
            "StandardErrorPath": str(log_dir / "retro.stderr.log"),
        }
        plists[f"{MAC_RETRO_LABEL}.plist"] = plistlib.dumps(retro_plist)
    if config.self_update.enabled:
        update_plist = {
            "Label": MAC_UPDATE_LABEL,
            "ProgramArguments": [str(factory_bin), "self-update"],
            "StartInterval": config.self_update.interval_minutes * 60,
            "EnvironmentVariables": env,
            "StandardOutPath": str(log_dir / "update.stdout.log"),
            "StandardErrorPath": str(log_dir / "update.stderr.log"),
        }
        plists[f"{MAC_UPDATE_LABEL}.plist"] = plistlib.dumps(update_plist)
    if config.dashboard.enabled:
        dash_plist = {
            "Label": MAC_DASHBOARD_LABEL,
            "ProgramArguments": [
                str(factory_bin),
                "dashboard",
                "--serve",
                "--bind",
                config.dashboard.bind,
                "--port",
                str(config.dashboard.port),
                "--poll",
                str(config.dashboard.poll_seconds),
            ],
            "RunAtLoad": True,
            "KeepAlive": True,
            "EnvironmentVariables": env,
            "StandardOutPath": str(log_dir / "dashboard.stdout.log"),
            "StandardErrorPath": str(log_dir / "dashboard.stderr.log"),
        }
        plists[f"{MAC_DASHBOARD_LABEL}.plist"] = plistlib.dumps(dash_plist)
    return plists


def install_schedule(
    config: FactoryConfig,
    dry_run: bool = False,
    os_name: str | None = None,
) -> list[str]:
    system = (os_name or platform.system()).lower()
    factory_bin = factory_root() / "bin" / "factory"
    logs: list[str] = []

    if system == "linux":
        dest = Path.home() / ".config" / "systemd" / "user"
        units = render_systemd_units(factory_bin, config)
        if dry_run:
            for name in sorted(units):
                logs.append(f"[dry-run] would write {dest / name}")
            return logs
        dest.mkdir(parents=True, exist_ok=True)
        for name, content in units.items():
            (dest / name).write_text(content, encoding="utf-8")
            logs.append(f"wrote {dest / name}")
        # Remove legacy 1-minute timer if upgrading from an older install.
        subprocess.run(
            ["systemctl", "--user", "disable", "--now", "software-factory-watch.timer"],
            capture_output=True,
            check=False,
        )
        (dest / "software-factory-watch.timer").unlink(missing_ok=True)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(
            ["systemctl", "--user", "enable", "--now", "software-factory-watch.service"],
            check=True,
        )
        subprocess.run(
            ["systemctl", "--user", "restart", "software-factory-watch.service"],
            check=True,
        )
        logs.append("enabled software-factory-watch.service")
        if config.retro.enabled:
            subprocess.run(
                ["systemctl", "--user", "enable", "--now", "software-factory-retro.timer"],
                check=True,
            )
            logs.append("enabled software-factory-retro.timer")
        if config.self_update.enabled:
            subprocess.run(
                ["systemctl", "--user", "enable", "--now", "software-factory-update.timer"],
                check=True,
            )
            logs.append("enabled software-factory-update.timer")
        else:
            subprocess.run(
                ["systemctl", "--user", "disable", "--now", "software-factory-update.timer"],
                capture_output=True,
                check=False,
            )
            for name in ("software-factory-update.service", "software-factory-update.timer"):
                (dest / name).unlink(missing_ok=True)
            logs.append("disabled software-factory-update.timer")
        if config.dashboard.enabled:
            subprocess.run(
                ["systemctl", "--user", "enable", "--now", "software-factory-dashboard.service"],
                check=True,
            )
            subprocess.run(
                ["systemctl", "--user", "restart", "software-factory-dashboard.service"],
                check=True,
            )
            logs.append("enabled software-factory-dashboard.service")
        return logs

    if system == "darwin":
        dest = Path.home() / "Library" / "LaunchAgents"
        log_dir = state_home() / "logs"
        plists = render_launchd_plists(factory_bin, config, log_dir)
        if dry_run:
            for name in sorted(plists):
                logs.append(f"[dry-run] would write {dest / name}")
            return logs
        dest.mkdir(parents=True, exist_ok=True)
        log_dir.mkdir(parents=True, exist_ok=True)
        uid = str(os.getuid())
        if not config.self_update.enabled:
            subprocess.run(
                ["launchctl", "bootout", f"gui/{uid}/{MAC_UPDATE_LABEL}"], capture_output=True, check=False
            )
            (dest / f"{MAC_UPDATE_LABEL}.plist").unlink(missing_ok=True)
        # launchd sets XPC_SERVICE_NAME to the job's label; booting out our own job would kill this run.
        running_in = os.environ.get("XPC_SERVICE_NAME", "")
        for name, data in plists.items():
            plist_path = dest / name
            plist_path.write_bytes(data)
            label = name.removesuffix(".plist")
            if label == running_in:
                logs.append(f"wrote {plist_path} (reloads on next login)")
                continue
            subprocess.run(
                ["launchctl", "bootout", f"gui/{uid}/{label}"],
                capture_output=True,
                check=False,
            )
            res = subprocess.run(
                ["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                subprocess.run(["launchctl", "load", "-w", str(plist_path)], check=True)
            logs.append(f"loaded {plist_path}")
        return logs

    raise RuntimeError(
        f"Unsupported OS for schedule install: {system}. Use cron to run '{factory_bin} watch' every minute."
    )


def uninstall_schedule(os_name: str | None = None) -> list[str]:
    system = (os_name or platform.system()).lower()
    logs: list[str] = []

    if system == "linux":
        dest = Path.home() / ".config" / "systemd" / "user"
        for unit in (
            "software-factory-watch.service",
            "software-factory-watch.timer",
            "software-factory-retro.timer",
            "software-factory-update.timer",
            "software-factory-dashboard.service",
        ):
            subprocess.run(["systemctl", "--user", "disable", "--now", unit], check=False)
        for name in (
            "software-factory-watch.service",
            "software-factory-watch.timer",
            "software-factory-retro.service",
            "software-factory-retro.timer",
            "software-factory-update.service",
            "software-factory-update.timer",
            "software-factory-dashboard.service",
        ):
            p = dest / name
            if p.exists():
                p.unlink()
                logs.append(f"removed {p}")
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        return logs

    if system == "darwin":
        dest = Path.home() / "Library" / "LaunchAgents"
        uid = str(os.getuid())
        for label in (MAC_WATCH_LABEL, MAC_RETRO_LABEL, MAC_UPDATE_LABEL, MAC_DASHBOARD_LABEL):
            plist_path = dest / f"{label}.plist"
            subprocess.run(
                ["launchctl", "bootout", f"gui/{uid}/{label}"],
                capture_output=True,
                check=False,
            )
            if plist_path.exists():
                plist_path.unlink()
                logs.append(f"removed {plist_path}")
        return logs

    return [f"No managed scheduler for {system} (python {sys.version.split()[0]})"]
