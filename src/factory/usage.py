"""Local, zero-token usage telemetry read from T3 Code state.

* ``collect_model_usage``: per-model token usage (and per-factory-issue token
  totals) read from T3's SQLite DB opened with ``mode=ro`` so it never writes
  to or locks T3 state.
* ``collect_quota``: the latest subscription rate-limit windows (e.g. 5-hour and
  7-day) that providers report in T3's provider event logs.

Any missing file, table, or column degrades to ``{"available": False, ...}``
instead of raising.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

WINDOWS: tuple[tuple[str, timedelta | None], ...] = (
    ("24h", timedelta(hours=24)),
    ("7d", timedelta(days=7)),
    ("30d", timedelta(days=30)),
    ("all", None),
)
SCOPES = ("all", "factory")
FACTORY_TITLE_PREFIX = "factory "

_NUM_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_creation_tokens",
    "output_tokens",
    "reasoning_tokens",
    "other_input_tokens",
    "other_output_tokens",
)

# Bucket 0 = last 24h, 1 = 24h..7d, 2 = 7d..30d, 3 = older. A window of index i
# includes every bucket <= i, so a single grouped scan serves all four windows.
_QUERY = """
SELECT
  COALESCE(json_extract(r.payload_json, '$.modelSelection.model'), 'unknown') AS model,
  COALESCE(r.provider, ra.provider, '') AS provider_id,
  pt.thread_id AS thread_id,
  COALESCE(t.title, '') AS title,
  CASE WHEN t.title LIKE :factory_like THEN 1 ELSE 0 END AS is_factory,
  CASE
    WHEN COALESCE(pt.started_at, pt.completed_at, '') >= :c24h THEN 0
    WHEN COALESCE(pt.started_at, pt.completed_at, '') >= :c7d THEN 1
    WHEN COALESCE(pt.started_at, pt.completed_at, '') >= :c30d THEN 2
    ELSE 3
  END AS bucket,
  COUNT(*) AS turns,
  SUM(COALESCE(json_extract(pt.payload_json, '$.turnTokenUsage.inputTokens'), 0)) AS input_tokens,
  SUM(COALESCE(json_extract(pt.payload_json, '$.turnTokenUsage.cachedInputTokens'), 0)) AS cached_input_tokens,
  SUM(COALESCE(json_extract(pt.payload_json, '$.turnTokenUsage.cacheCreationTokens'), 0)) AS cache_creation_tokens,
  SUM(COALESCE(json_extract(pt.payload_json, '$.turnTokenUsage.outputTokens'), 0)) AS output_tokens,
  SUM(COALESCE(json_extract(pt.payload_json, '$.turnTokenUsage.reasoningTokens'), 0)) AS reasoning_tokens,
  SUM(COALESCE(json_extract(pt.payload_json, '$.turnTokenUsage.otherUsage.inputTokens'), 0)) AS other_input_tokens,
  SUM(COALESCE(json_extract(pt.payload_json, '$.turnTokenUsage.otherUsage.outputTokens'), 0)) AS other_output_tokens,
  MAX(COALESCE(pt.completed_at, pt.started_at)) AS last_used_at
FROM orchestration_v2_projection_provider_turns pt
JOIN orchestration_v2_projection_run_attempts ra ON ra.attempt_id = pt.run_attempt_id
JOIN orchestration_v2_projection_runs r ON r.run_id = ra.run_id
LEFT JOIN orchestration_v2_projection_threads t ON t.thread_id = pt.thread_id
WHERE json_extract(pt.payload_json, '$.turnTokenUsage') IS NOT NULL
GROUP BY 1, 2, 3, 4, 5, 6
"""


# Factory thread titles: "factory <owner/repo>#<n>" (worker), "factory review ..." and "factory archive ...".
_ISSUE_TITLE_RE = re.compile(r"^factory (?:(review|archive) )?(\S+/\S+)#(\d+)$")


def t3_home() -> Path:
    home = os.environ.get("T3CODE_HOME", "").strip()
    return Path(home).expanduser() if home else Path.home() / ".t3"


def default_t3_db_path() -> Path:
    """Resolve T3 Code's state DB: ``$T3CODE_HOME/userdata/statev2.sqlite`` or ``~/.t3/userdata/statev2.sqlite``."""
    return t3_home() / "userdata" / "statev2.sqlite"


def default_provider_logs_dir() -> Path:
    return t3_home() / "userdata" / "logs" / "provider"


def default_provider_caches_dir() -> Path:
    return t3_home() / "caches"


def parse_issue_title(title: str) -> tuple[str, str, int] | None:
    """Return ``(role, repo, issue)`` for factory issue threads, where role is worker/review/archive."""
    m = _ISSUE_TITLE_RE.match((title or "").strip())
    if not m:
        return None
    return (m.group(1) or "worker", m.group(2), int(m.group(3)))


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _empty_stats(model: str, provider: str) -> dict[str, Any]:
    stats: dict[str, Any] = {"model": model, "provider": provider, "turns": 0, "_threads": set(), "last_used_at": None}
    for f in _NUM_FIELDS:
        stats[f] = 0
    return stats


def _merge(dst: dict[str, Any], row: sqlite3.Row) -> None:
    dst["turns"] += int(row["turns"] or 0)
    dst["_threads"].add(row["thread_id"])
    for f in _NUM_FIELDS:
        dst[f] += int(row[f] or 0)
    last = row["last_used_at"]
    if last and (dst["last_used_at"] is None or last > dst["last_used_at"]):
        dst["last_used_at"] = last


def _finalize(stats: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in stats.items() if k != "_threads"}
    out["threads"] = len(stats["_threads"])
    # T3 reports inputTokens inclusive of cached + cache-creation tokens.
    out["total_tokens"] = out["input_tokens"] + out["output_tokens"]
    out["cache_hit_rate"] = (
        round(out["cached_input_tokens"] / out["input_tokens"], 4) if out["input_tokens"] > 0 else None
    )
    return out


def unavailable(reason: str) -> dict[str, Any]:
    return {"available": False, "reason": reason, "windows": {}, "by_issue": {}}


def _add_issue_usage(by_issue: dict[str, dict[str, Any]], parsed: tuple[str, str, int], row: sqlite3.Row) -> None:
    role, repo, num = parsed
    entry = by_issue.setdefault(
        f"{repo}#{num}",
        {
            "repo": repo,
            "issue": num,
            "turns": 0,
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "worker_tokens": 0,
            "review_tokens": 0,
            "other_tokens": 0,
            "_models": set(),
            "last_used_at": None,
        },
    )
    total = int(row["input_tokens"] or 0) + int(row["output_tokens"] or 0)
    entry["turns"] += int(row["turns"] or 0)
    for f in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens"):
        entry[f] += int(row[f] or 0)
    entry[{"worker": "worker_tokens", "review": "review_tokens"}.get(role, "other_tokens")] += total
    entry["_models"].add(row["model"])
    last = row["last_used_at"]
    if last and (entry["last_used_at"] is None or last > entry["last_used_at"]):
        entry["last_used_at"] = last


def _finalize_issue(entry: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in entry.items() if k != "_models"}
    out["models"] = sorted(entry["_models"])
    out["total_tokens"] = out["input_tokens"] + out["output_tokens"]
    out["cache_hit_rate"] = (
        round(out["cached_input_tokens"] / out["input_tokens"], 4) if out["input_tokens"] > 0 else None
    )
    return out


def lookup_issue_usage(usage: dict[str, Any], repo: str, issue: int | None) -> dict[str, Any] | None:
    """Find per-issue token usage, tolerating repo-name casing differences."""
    if issue is None:
        return None
    by_issue = usage.get("by_issue") or {}
    key = f"{repo}#{issue}"
    if key in by_issue:
        return by_issue[key]
    low = key.lower()
    for k, v in by_issue.items():
        if k.lower() == low:
            return v
    return None


def collect_model_usage(
    driver: str = "t3",
    t3_db_path: str | Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Aggregate per-model T3 token usage for windows 24h/7d/30d/all and scopes all/factory.

    Returns ``{"available": True, "windows": {win: {scope: {"models": [...], "totals": {...}}}}, ...}``.
    """
    if driver != "t3":
        return unavailable(f"driver '{driver}' does not expose T3 usage")
    db_path = Path(t3_db_path) if t3_db_path else default_t3_db_path()
    if not db_path.is_file():
        return unavailable(f"T3 state DB not found at {db_path}")

    now = now or datetime.now(timezone.utc)
    cutoffs = {name: _iso(now - delta) for name, delta in WINDOWS if delta is not None}
    started = time.monotonic()
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error as exc:
        return unavailable(f"cannot open T3 state DB: {exc}")
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            _QUERY,
            {
                "factory_like": FACTORY_TITLE_PREFIX + "%",
                "c24h": cutoffs["24h"],
                "c7d": cutoffs["7d"],
                "c30d": cutoffs["30d"],
            },
        ).fetchall()
    except sqlite3.Error as exc:
        return unavailable(f"T3 usage query failed: {exc}")
    finally:
        conn.close()

    # acc[window][scope][(provider, model)] -> stats
    acc: dict[str, dict[str, dict[tuple[str, str], dict[str, Any]]]] = {
        name: {scope: {} for scope in SCOPES} for name, _ in WINDOWS
    }
    by_issue: dict[str, dict[str, Any]] = {}
    for row in rows:
        parsed = parse_issue_title(row["title"])
        if parsed:
            _add_issue_usage(by_issue, parsed, row)
        key = (row["provider_id"], row["model"])
        scopes = ("all", "factory") if row["is_factory"] else ("all",)
        for idx, (name, _) in enumerate(WINDOWS):
            if row["bucket"] > idx:
                continue
            for scope in scopes:
                bucket = acc[name][scope]
                if key not in bucket:
                    bucket[key] = _empty_stats(model=key[1], provider=key[0])
                _merge(bucket[key], row)

    windows: dict[str, Any] = {}
    for name, _ in WINDOWS:
        windows[name] = {}
        for scope in SCOPES:
            per_model = acc[name][scope]
            total = _empty_stats(model="*", provider="*")
            for stats in per_model.values():
                total["turns"] += stats["turns"]
                total["_threads"] |= stats["_threads"]
                for f in _NUM_FIELDS:
                    total[f] += stats[f]
                if stats["last_used_at"] and (
                    total["last_used_at"] is None or stats["last_used_at"] > total["last_used_at"]
                ):
                    total["last_used_at"] = stats["last_used_at"]
            models = sorted(
                (_finalize(s) for s in per_model.values()),
                key=lambda m: (-m["total_tokens"], m["model"]),
            )
            totals = _finalize(total)
            totals.pop("model", None)
            totals.pop("provider", None)
            totals["models"] = len(models)
            windows[name][scope] = {"models": models, "totals": totals}

    issues = {k: _finalize_issue(v) for k, v in by_issue.items()}
    reviewed = [v["total_tokens"] for v in issues.values() if v["review_tokens"] > 0]
    return {
        "available": True,
        "source": "t3",
        "by_issue": issues,
        "avg_tokens_per_pr": round(sum(reviewed) / len(reviewed)) if reviewed else None,
        "pr_sample": len(reviewed),
        "generated_at": _iso(now),
        "query_ms": round((time.monotonic() - started) * 1000, 1),
        "window_keys": [name for name, _ in WINDOWS],
        "scope_keys": list(SCOPES),
        "windows": windows,
    }


# ---------------------------------------------------------------------------
# Subscription quota (rate-limit windows) from T3 provider event logs
# ---------------------------------------------------------------------------

_RATE_LIMIT_MARKER = b'"type":"rate_limit_event"'
_LOG_TS_RE = re.compile(rb"^\[(\d{4}-\d{2}-\d{2}T[0-9:.]+Z)\]")
_NUM_WORDS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7",
              "eight": "8", "nine": "9", "ten": "10", "twelve": "12", "thirty": "30"}


def window_label(key: str) -> str:
    """'five_hour' -> '5-hour', 'seven_day' -> '7-day', 'seven_day_opus' -> '7-day opus'."""
    parts = [p for p in str(key).split("_") if p]
    if len(parts) >= 2 and parts[0] in _NUM_WORDS:
        head = f"{_NUM_WORDS[parts[0]]}-{parts[1]}"
        return " ".join([head, *parts[2:]])
    return " ".join(parts) or str(key)


def _reverse_lines(path: Path, block: int = 65536, max_bytes: int = 8 * 1024 * 1024):
    """Yield lines from the end of a file backwards, reading at most ``max_bytes``."""
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        floor = max(0, pos - max_bytes)
        tail = b""
        while pos > floor:
            step = min(block, pos - floor)
            pos -= step
            fh.seek(pos)
            buf = fh.read(step) + tail
            lines = buf.split(b"\n")
            tail = lines[0]
            for line in reversed(lines[1:]):
                yield line
        if tail and floor == 0:
            yield tail


def _parse_rate_limit_line(line: bytes) -> dict[str, Any] | None:
    if _RATE_LIMIT_MARKER not in line:
        return None
    m = _LOG_TS_RE.match(line)
    start = line.find(b"{")
    if not m or start < 0:
        return None
    try:
        doc = json.loads(line[start:])
    except ValueError:
        return None
    payload = ((doc.get("event") or {}).get("payload")) or {}
    info = payload.get("rate_limit_info") if isinstance(payload, dict) else None
    if payload.get("type") != "rate_limit_event" or not isinstance(info, dict):
        return None
    return {"provider": str(doc.get("provider") or "unknown"), "observed_at": m.group(1).decode(), "info": info}


def _epoch_iso(value: Any) -> str | None:
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _build_quota_entry(hit: dict[str, Any], now: datetime) -> dict[str, Any]:
    info = hit["info"]
    raw_windows = info.get("unifiedWindows")
    if not isinstance(raw_windows, dict) or not raw_windows:
        # Older payloads only describe the single active window.
        raw_windows = {}
        if info.get("rateLimitType"):
            raw_windows[str(info["rateLimitType"])] = {
                "utilization": info.get("utilization"),
                "resetsAt": info.get("resetsAt"),
                "status": info.get("status"),
            }
    windows: list[dict[str, Any]] = []
    for key, w in raw_windows.items():
        if not isinstance(w, dict):
            continue
        util = w.get("utilization")
        try:
            util_f = max(0.0, min(1.0, float(util))) if util is not None else None
        except (TypeError, ValueError):
            util_f = None
        resets_at = _epoch_iso(w.get("resetsAt"))
        reset = False
        if w.get("resetsAt") is not None:
            try:
                reset = float(w["resetsAt"]) <= now.timestamp()
            except (TypeError, ValueError):
                reset = False
        windows.append(
            {
                "key": str(key),
                "label": window_label(str(key)),
                "utilization": util_f,
                "used_pct": round(util_f * 100, 1) if util_f is not None else None,
                "remaining_pct": round((1 - util_f) * 100, 1) if util_f is not None else None,
                "resets_at": resets_at,
                "status": w.get("status"),
                # The window rolled over after we last observed it: the reported utilization is stale.
                "reset": reset,
            }
        )
    order = {"five_hour": 0, "seven_day": 1}
    windows.sort(key=lambda x: (order.get(x["key"], 2), x["key"]))
    return {
        "provider": hit["provider"],
        "observed_at": hit["observed_at"],
        "status": info.get("status"),
        "rate_limit_type": info.get("rateLimitType"),
        "overage_status": info.get("overageStatus"),
        "is_using_overage": bool(info.get("isUsingOverage")),
        "windows": windows,
    }


def _parse_iso_ts(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _read_provider_caches(caches_root: Path, now: datetime) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, str]]]:
    """Read enabled provider usageLimits & metadata dynamically from ``<T3CODE_HOME>/caches/*.json``."""
    entries: dict[str, dict[str, Any]] = {}
    meta_by_provider: dict[str, dict[str, str]] = {}
    if not caches_root.is_dir():
        return entries, meta_by_provider

    for path in sorted(caches_root.glob("*.json")):
        if not path.is_file():
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue

        provider_id = str(doc.get("instanceId") or doc.get("driver") or path.stem)
        display_name = str(doc.get("displayName") or provider_id)
        plan_label = str(((doc.get("auth") or {}).get("label")) or "")
        meta_by_provider[provider_id] = {"display_name": display_name, "plan_label": plan_label}

        if not doc.get("enabled", False):
            continue

        limits = doc.get("usageLimits")
        if not isinstance(limits, dict):
            continue
        raw_windows = limits.get("windows")
        if not isinstance(raw_windows, list) or not raw_windows:
            continue

        observed_at = str(limits.get("checkedAt") or doc.get("checkedAt") or "")
        windows: list[dict[str, Any]] = []
        for w in raw_windows:
            if not isinstance(w, dict):
                continue
            used_raw = w.get("usedPercent")
            if used_raw is None:
                util_raw = w.get("utilization")
                if util_raw is not None:
                    try:
                        used_raw = float(util_raw) * 100.0
                    except (TypeError, ValueError):
                        used_raw = None
            try:
                used_pct = round(max(0.0, min(100.0, float(used_raw))), 1) if used_raw is not None else None
            except (TypeError, ValueError):
                used_pct = None
            util_f = round(used_pct / 100.0, 4) if used_pct is not None else None
            resets_at = w.get("resetsAt")
            if isinstance(resets_at, (int, float)):
                resets_at = _epoch_iso(resets_at)
            elif not isinstance(resets_at, str):
                resets_at = None
            reset_dt = _parse_iso_ts(resets_at)
            reset = bool(reset_dt is not None and reset_dt <= now)
            status = str(w.get("status") or ("limit_reached" if (used_pct is not None and used_pct >= 100.0) else "allowed"))
            key = str(w.get("id") or w.get("key") or w.get("kind") or f"w{len(windows)}")
            label = str(w.get("label") or window_label(key))
            windows.append(
                {
                    "key": key,
                    "kind": str(w.get("kind") or ""),
                    "label": label,
                    "utilization": util_f,
                    "used_pct": used_pct,
                    "remaining_pct": round(100.0 - used_pct, 1) if used_pct is not None else None,
                    "resets_at": resets_at,
                    "status": status,
                    "reset": reset,
                }
            )
        if windows:
            entries[provider_id] = {
                "provider": provider_id,
                "display_name": display_name,
                "plan_label": plan_label,
                "source": "cache",
                "observed_at": observed_at,
                "status": "limit_reached" if any(w["status"] != "allowed" for w in windows) else "allowed",
                "rate_limit_type": None,
                "overage_status": None,
                "is_using_overage": False,
                "windows": windows,
            }
    return entries, meta_by_provider


def collect_quota(
    driver: str = "t3",
    logs_dir: str | Path | None = None,
    caches_dir: str | Path | None = None,
    now: datetime | None = None,
    max_files: int = 20,
) -> dict[str, Any]:
    """Latest subscription rate-limit windows per provider, dynamically merged from:
      1. T3 provider cache files (``<T3CODE_HOME>/caches/*.json`` — ``usageLimits.windows``)
      2. T3 provider event logs (``<T3CODE_HOME>/userdata/logs/provider/events.*.log``)
    """
    if driver != "t3":
        return {"available": False, "reason": f"driver '{driver}' does not expose quota", "providers": []}

    now = now or datetime.now(timezone.utc)
    started = time.monotonic()

    # 1. Dynamic provider caches (covers Antigravity/Gemini, Claude, Codex, OpenCode, etc.)
    caches_root = (
        Path(caches_dir)
        if caches_dir is not None
        else (None if logs_dir is not None else default_provider_caches_dir())
    )
    merged: dict[str, dict[str, Any]] = {}
    meta_by_provider: dict[str, dict[str, str]] = {}
    if caches_root is not None:
        merged, meta_by_provider = _read_provider_caches(caches_root, now)

    # 2. Real-time provider event logs (fills in or freshens providers like Claude when cache probe fails)
    logs_root = Path(logs_dir) if logs_dir is not None else default_provider_logs_dir()
    if logs_root.is_dir():
        try:
            files = sorted(
                ((p.stat().st_mtime, p) for p in logs_root.glob("events.*.log") if p.is_file()),
                key=lambda x: x[0],
                reverse=True,
            )[: max(1, max_files)]
        except OSError:
            files = []

        latest: dict[str, dict[str, Any]] = {}
        for _mtime, path in files:
            try:
                for line in _reverse_lines(path):
                    hit = _parse_rate_limit_line(line)
                    if not hit:
                        continue
                    prev = latest.get(hit["provider"])
                    if prev is None or hit["observed_at"] > prev["observed_at"]:
                        latest[hit["provider"]] = hit
                    break
            except OSError:
                continue

        for prov_id, hit in latest.items():
            entry = _build_quota_entry(hit, now)
            entry["source"] = "logs"
            meta = meta_by_provider.get(prov_id) or {}
            entry["display_name"] = meta.get("display_name") or prov_id
            entry["plan_label"] = meta.get("plan_label") or ""
            existing = merged.get(prov_id)
            if existing is None or (entry["observed_at"] and entry["observed_at"] > existing.get("observed_at", "")):
                merged[prov_id] = entry

    providers = sorted(merged.values(), key=lambda e: (e.get("display_name") or e["provider"]).lower())
    return {
        "available": bool(providers),
        "reason": "" if providers else "no provider usage limits found in local T3 caches or logs",
        "providers": providers,
        "scan_ms": round((time.monotonic() - started) * 1000, 1),
    }
