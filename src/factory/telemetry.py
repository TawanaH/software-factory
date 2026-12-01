"""Lightweight append-only JSONL telemetry for zero-token daily metrics & retro."""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import state_home


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class TelemetryStore:
    def __init__(self, state_dir: Path | None = None) -> None:
        self.state_dir = state_dir or state_home()
        self.events_path = self.state_dir / "events.jsonl"

    def record(self, event_type: str, repo: str = "", issue: int | None = None, **fields: Any) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        entry: dict[str, Any] = {
            "ts": utc_now_iso(),
            "event": event_type,
        }
        if repo:
            entry["repo"] = repo
        if issue is not None:
            entry["issue"] = issue
        entry.update(fields)
        with self.events_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")

    def read_events(self, since: datetime | None = None) -> list[dict[str, Any]]:
        if not self.events_path.exists():
            return []
        out: list[dict[str, Any]] = []
        for line in self.events_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if since is not None:
                ts_raw = ev.get("ts", "")
                try:
                    ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if ts < since:
                    continue
            out.append(ev)
        return out

    def summarize(self, days: int = 1) -> dict[str, Any]:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        events = self.read_events(since=since)
        counts = Counter(e.get("event", "unknown") for e in events)

        merged_issues: set[tuple[str, int]] = set()
        human_feedback_issues: set[tuple[str, int]] = set()
        reviewer_categories: Counter[str] = Counter()

        for ev in events:
            key = (ev.get("repo", ""), ev.get("issue") or 0)
            etype = ev.get("event")
            if etype == "pr_merged":
                merged_issues.add(key)
            elif etype == "review_feedback_routed":
                human_feedback_issues.add(key)
            elif etype == "reviewer_verdict":
                for cat in ev.get("categories") or []:
                    reviewer_categories[str(cat)] += 1

        first_pass_merges = len(merged_issues - human_feedback_issues)
        total_merges = len(merged_issues)

        return {
            "window_days": days,
            "total_events": len(events),
            "counts": dict(counts),
            "total_merges": total_merges,
            "first_pass_merges": first_pass_merges,
            "first_pass_lgtm_rate": (
                round(first_pass_merges / total_merges, 3) if total_merges else None
            ),
            "reviewer_categories": dict(reviewer_categories),
            "events": events,
        }
