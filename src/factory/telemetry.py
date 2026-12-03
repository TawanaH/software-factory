"""Lightweight append-only JSONL telemetry for zero-token daily metrics, dashboard & retro."""

from __future__ import annotations

import json
import statistics
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import state_home


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_ts(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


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
                ts = _parse_ts(str(ev.get("ts") or ""))
                if ts is None or ts < since:
                    continue
            out.append(ev)
        return out

    def summarize(self, days: int = 1) -> dict[str, Any]:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        all_events = self.read_events()
        events = [
            ev
            for ev in all_events
            if (ts := _parse_ts(str(ev.get("ts") or ""))) is not None and ts >= since
        ]
        counts = Counter(e.get("event", "unknown") for e in events)

        # Track earliest claim timestamp per (repo, issue) across full history for accurate cycle times.
        claim_times: dict[tuple[str, int], datetime] = {}
        for ev in all_events:
            if ev.get("event") == "issue_claimed":
                key = (str(ev.get("repo") or ""), int(ev.get("issue") or 0))
                ts = _parse_ts(str(ev.get("ts") or ""))
                if ts is not None and key not in claim_times:
                    claim_times[key] = ts

        merged_issues: set[tuple[str, int]] = set()
        auto_merged_issues: set[tuple[str, int]] = set()
        human_feedback_issues: set[tuple[str, int]] = set()
        blocked_issues: set[tuple[str, int]] = set()
        reviewer_categories: Counter[str] = Counter()
        cycle_minutes: list[float] = []
        per_repo_merges: Counter[str] = Counter()
        per_repo_catches: Counter[str] = Counter()

        for ev in events:
            repo_name = str(ev.get("repo") or "")
            key = (repo_name, int(ev.get("issue") or 0))
            etype = ev.get("event")
            if etype == "pr_merged":
                merged_issues.add(key)
                if repo_name:
                    per_repo_merges[repo_name] += 1
                if ev.get("auto_merged"):
                    auto_merged_issues.add(key)
                merge_ts = _parse_ts(str(ev.get("ts") or ""))
                claim_ts = claim_times.get(key)
                if merge_ts and claim_ts and merge_ts >= claim_ts:
                    cycle_minutes.append(round((merge_ts - claim_ts).total_seconds() / 60.0, 1))
            elif etype == "review_feedback_routed":
                human_feedback_issues.add(key)
            elif etype in {"issue_blocked", "issue_unblocked", "worker_timed_out"}:
                blocked_issues.add(key)
            elif etype == "reviewer_verdict":
                cats = ev.get("categories") or []
                for cat in cats:
                    reviewer_categories[str(cat)] += 1
                if cats and repo_name:
                    per_repo_catches[repo_name] += len(cats)

        first_pass_merges = len(merged_issues - human_feedback_issues)
        autonomous_merges = len(merged_issues - human_feedback_issues - blocked_issues)
        total_merges = len(merged_issues)
        median_cycle = round(statistics.median(cycle_minutes), 1) if cycle_minutes else None

        return {
            "window_days": days,
            "total_events": len(events),
            "counts": dict(counts),
            "total_merges": total_merges,
            "first_pass_merges": first_pass_merges,
            "first_pass_lgtm_rate": (
                round(first_pass_merges / total_merges, 3) if total_merges else None
            ),
            "autonomous_merges": autonomous_merges,
            "autonomy_rate": (
                round(autonomous_merges / total_merges, 3) if total_merges else None
            ),
            "auto_merged_count": len(auto_merged_issues),
            "auto_healed_count": counts.get("auto_healed", 0),
            "escalated_count": counts.get("escalated", 0),
            "median_cycle_minutes": median_cycle,
            "per_repo_merges": dict(per_repo_merges),
            "per_repo_catches": dict(per_repo_catches),
            "reviewer_categories": dict(reviewer_categories),
            "events": events,
        }
