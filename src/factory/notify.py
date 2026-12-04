"""Zero-spam notifier: desktop popups and/or a stdlib webhook (Discord, Slack, ntfy, or generic JSON).

Fires only on actionable state transitions configured under `notifications.events`.
Failures never crash the dispatcher. Desktop matters because the factory posts on GitHub as
the human, and GitHub never notifies people about their own comments.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .config import NotificationConfig


class Notifier:
    def __init__(self, config: NotificationConfig | None = None, timeout: float = 5.0) -> None:
        self.config = config or NotificationConfig()
        self.timeout = timeout

    @property
    def enabled(self) -> bool:
        return bool(self.config.webhook_url) or self.config.desktop

    def wants(self, event: str) -> bool:
        """Whether `send` would try to deliver this event (False means filtered out, not failed)."""
        return self.enabled and (not self.config.events or event in self.config.events)

    def send(
        self,
        event: str,
        title: str,
        message: str,
        url: str = "",
        repo: str = "",
        issue: int | None = None,
        pr: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> bool:
        if not self.enabled:
            return False
        if self.config.events and event not in self.config.events:
            return False

        sent = False
        if self.config.desktop:
            sent = notify_desktop(title, f"{message}\n{url}" if url else message)
        webhook = self.config.webhook_url
        if not webhook:
            return sent
        parsed = urllib.parse.urlparse(webhook)
        host = (parsed.hostname or "").lower()

        headers: dict[str, str] = {"User-Agent": "software-factory"}
        if "discord.com" in host or "discordapp.com" in host:
            body_text = f"**{title}**\n{message}" + (f"\n{url}" if url else "")
            data = json.dumps({"content": body_text}).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif "hooks.slack.com" in host:
            body_text = f"*{title}*\n{message}" + (f"\n<{url}|Open on GitHub>" if url else "")
            data = json.dumps({"text": body_text}).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif "ntfy" in host:
            data = message.encode("utf-8")
            headers["Title"] = title
            headers["Content-Type"] = "text/plain; charset=utf-8"
            if url:
                headers["Click"] = url
        else:
            payload: dict[str, Any] = {
                "event": event,
                "title": title,
                "message": message,
                "url": url,
                "repo": repo,
                "issue": issue,
                "pr": pr,
            }
            if extra:
                payload["extra"] = extra
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(webhook, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return sent or (200 <= resp.status < 300)
        except (urllib.error.URLError, OSError, ValueError):
            return sent


def notify_desktop(title: str, message: str, urgency: str = "normal") -> bool:
    """Best-effort desktop popup (notify-send on Linux, osascript on macOS)."""
    if shutil.which("notify-send"):
        # "--" so a message starting with "-" isn't read as an option.
        cmd = ["notify-send", "--app-name=Software factory", f"--urgency={urgency}", "--", title, message]
    elif shutil.which("osascript"):
        cmd = ["osascript", "-e", f"display notification {_applescript_str(message)} with title {_applescript_str(title)}"]
    else:
        return False
    try:
        return subprocess.run(cmd, capture_output=True, timeout=10, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _applescript_str(text: str) -> str:
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r\n", "\\n")
        .replace("\r", "\\n")
        .replace("\n", "\\n")
    )
    return f'"{escaped}"'
