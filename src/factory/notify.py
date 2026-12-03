"""Zero-spam stdlib webhook notifier (Discord, Slack, ntfy, or generic JSON).

Fires only on actionable state transitions configured under `notifications.events`.
Failures never crash the dispatcher.
"""

from __future__ import annotations

import json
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
        return bool(self.config.webhook_url)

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

        webhook = self.config.webhook_url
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
                return 200 <= resp.status < 300
        except (urllib.error.URLError, OSError, ValueError):
            return False
