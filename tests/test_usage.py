"""Tests for the read-only per-model T3 Code usage collector and its Mission Control wiring."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from factory.config import FactoryConfig, RepoConfig  # noqa: E402
from factory.dashboard import collect_live_state, format_terminal_status, render_dashboard_html  # noqa: E402
from factory.telemetry import TelemetryStore  # noqa: E402
from factory.usage import (  # noqa: E402
    collect_model_usage,
    collect_quota,
    default_provider_logs_dir,
    default_t3_db_path,
    parse_issue_title,
    window_label,
)

NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)

SCHEMA = """
CREATE TABLE orchestration_v2_projection_threads (
  thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, default_provider TEXT, runtime_mode TEXT,
  interaction_mode TEXT, active_provider_thread_id TEXT, created_at TEXT, updated_at TEXT,
  archived_at TEXT, deleted_at TEXT, payload_json TEXT, provider_instance_id TEXT, fork_run_ids_json TEXT
);
CREATE TABLE orchestration_v2_projection_runs (
  run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, provider TEXT, provider_thread_id TEXT,
  status TEXT, requested_at TEXT, completed_at TEXT, payload_json TEXT, provider_instance_id TEXT
);
CREATE TABLE orchestration_v2_projection_run_attempts (
  attempt_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, attempt_ordinal INTEGER, root_node_id TEXT,
  provider TEXT, provider_thread_id TEXT, provider_turn_id TEXT, status TEXT, payload_json TEXT,
  provider_instance_id TEXT
);
CREATE TABLE orchestration_v2_projection_provider_turns (
  provider_turn_id TEXT PRIMARY KEY, thread_id TEXT, provider_thread_id TEXT, node_id TEXT,
  run_attempt_id TEXT, ordinal INTEGER, status TEXT, started_at TEXT, completed_at TEXT, payload_json TEXT
);
"""


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


class T3DbBuilder:
    def __init__(self, path: Path) -> None:
        self.conn = sqlite3.connect(path)
        self.conn.executescript(SCHEMA)
        self.n = 0

    def thread(self, thread_id: str, title: str) -> None:
        self.conn.execute(
            "INSERT INTO orchestration_v2_projection_threads (thread_id, title) VALUES (?, ?)", (thread_id, title)
        )

    def turn(
        self,
        thread_id: str,
        model: str,
        provider: str,
        age: timedelta,
        inp: int,
        cached: int,
        out: int,
        reasoning: int = 0,
        creation: int = 0,
        other: tuple[int, int] | None = None,
        usage: bool = True,
    ) -> None:
        self.n += 1
        run_id, attempt_id = f"run-{self.n}", f"att-{self.n}"
        self.conn.execute(
            "INSERT INTO orchestration_v2_projection_runs (run_id, thread_id, provider, provider_instance_id, payload_json)"
            " VALUES (?, ?, ?, ?, ?)",
            (run_id, thread_id, provider, provider, json.dumps({"modelSelection": {"instanceId": provider, "model": model}})),
        )
        self.conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts (attempt_id, thread_id, run_id, provider)"
            " VALUES (?, ?, ?, ?)",
            (attempt_id, thread_id, run_id, provider),
        )
        tu: dict = {
            "usageScope": "main_agent",
            "inputTokens": inp,
            "cachedInputTokens": cached,
            "cacheCreationTokens": creation,
            "outputTokens": out,
            "reasoningTokens": reasoning,
            "usageStatus": "complete",
        }
        if other:
            tu["otherUsage"] = {"inputTokens": other[0], "outputTokens": other[1]}
        started = NOW - age
        self.conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_turns"
            " (provider_turn_id, thread_id, run_attempt_id, status, started_at, completed_at, payload_json)"
            " VALUES (?, ?, ?, 'completed', ?, ?, ?)",
            (
                f"turn-{self.n}",
                thread_id,
                attempt_id,
                _iso(started),
                _iso(started + timedelta(seconds=30)),
                json.dumps({"turnTokenUsage": tu} if usage else {}),
            ),
        )

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()


def _rl_line(ts: str, five: float, seven: float, five_reset: int, seven_reset: int, provider: str = "claudeAgent") -> str:
    info = {
        "status": "allowed",
        "resetsAt": five_reset,
        "rateLimitType": "five_hour",
        "overageStatus": "rejected",
        "isUsingOverage": False,
        "unifiedWindows": {
            "five_hour": {"utilization": five, "resetsAt": five_reset, "status": "allowed"},
            "seven_day": {"utilization": seven, "resetsAt": seven_reset, "status": "allowed"},
        },
    }
    doc = {
        "provider": provider,
        "kind": "protocol",
        "event": {"direction": "incoming", "stage": "decoded", "payload": {"type": "rate_limit_event", "rate_limit_info": info}},
    }
    return f"[{ts}] NTIVE: {json.dumps(doc, separators=(',', ':'))}"


def _models(usage: dict, window: str, scope: str) -> dict[str, dict]:
    return {m["model"]: m for m in usage["windows"][window][scope]["models"]}


class ModelUsageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "statev2.sqlite"
        b = T3DbBuilder(self.db)
        b.thread("t-fac", "factory acme/app#7")
        b.thread("t-rev", "factory review acme/app#7")
        b.thread("t-chat", "Refactor the parser")
        b.thread("t-arc", "factory archive acme/app#7")
        b.thread("t-fac9", "factory acme/app#9")
        # 1h ago: factory worker on sonnet + ad-hoc chat on sonnet
        b.turn("t-fac", "claude-sonnet-5-5", "claudeAgent", timedelta(hours=1), 1000, 800, 100, reasoning=10, creation=150)
        b.turn("t-chat", "claude-sonnet-5-5", "claudeAgent", timedelta(hours=2), 500, 0, 50, other=(40, 4))
        # 3d ago: factory reviewer on haiku
        b.turn("t-rev", "claude-haiku-5-5", "claudeAgent", timedelta(days=3), 2000, 1500, 200)
        # 10d ago: chat on gemini
        b.turn("t-chat", "gemini-4-neon", "antigravity", timedelta(days=10), 4000, 3000, 400, reasoning=40)
        # 90d ago: factory on opus
        b.turn("t-fac", "claude-opus-5-5", "claudeAgent", timedelta(days=90), 100, 50, 10)
        # issue 7 archive step (counts toward the issue, not worker/review) and an unreviewed issue 9
        b.turn("t-arc", "claude-haiku-5-5", "claudeAgent", timedelta(days=200), 10, 0, 2)
        b.turn("t-fac9", "claude-sonnet-5-5", "claudeAgent", timedelta(days=200), 300, 100, 30)
        # turn with no usage payload must be ignored
        b.turn("t-chat", "claude-sonnet-5-5", "claudeAgent", timedelta(hours=1), 9, 9, 9, usage=False)
        b.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_window_filtering(self) -> None:
        u = collect_model_usage(t3_db_path=self.db, now=NOW)
        self.assertTrue(u["available"])
        self.assertEqual(set(_models(u, "24h", "all")), {"claude-sonnet-5-5"})
        self.assertEqual(set(_models(u, "7d", "all")), {"claude-sonnet-5-5", "claude-haiku-5-5"})
        self.assertEqual(set(_models(u, "30d", "all")), {"claude-sonnet-5-5", "claude-haiku-5-5", "gemini-4-neon"})
        self.assertEqual(
            set(_models(u, "all", "all")),
            {"claude-sonnet-5-5", "claude-haiku-5-5", "gemini-4-neon", "claude-opus-5-5"},
        )
        sonnet = _models(u, "24h", "all")["claude-sonnet-5-5"]
        self.assertEqual(sonnet["turns"], 2)
        self.assertEqual(sonnet["threads"], 2)
        self.assertEqual(sonnet["input_tokens"], 1500)
        self.assertEqual(sonnet["output_tokens"], 150)
        self.assertEqual(sonnet["reasoning_tokens"], 10)
        self.assertEqual(sonnet["cache_creation_tokens"], 150)
        self.assertEqual(sonnet["other_input_tokens"], 40)
        self.assertEqual(sonnet["other_output_tokens"], 4)
        self.assertEqual(sonnet["total_tokens"], 1650)
        self.assertEqual(sonnet["provider"], "claudeAgent")
        self.assertEqual(sonnet["last_used_at"], "2026-12-02T11:00:30.000Z")

        totals = u["windows"]["all"]["all"]["totals"]
        self.assertEqual(totals["turns"], 7)
        self.assertEqual(totals["threads"], 5)
        self.assertEqual(totals["models"], 4)
        self.assertEqual(totals["input_tokens"], 1000 + 500 + 2000 + 4000 + 100 + 10 + 300)
        # Models are sorted by total tokens, descending.
        self.assertEqual(u["windows"]["all"]["all"]["models"][0]["model"], "gemini-4-neon")

    def test_scope_filtering(self) -> None:
        u = collect_model_usage(t3_db_path=self.db, now=NOW)
        fac24 = _models(u, "24h", "factory")
        self.assertEqual(set(fac24), {"claude-sonnet-5-5"})
        self.assertEqual(fac24["claude-sonnet-5-5"]["turns"], 1)
        self.assertEqual(fac24["claude-sonnet-5-5"]["input_tokens"], 1000)
        self.assertEqual(set(_models(u, "30d", "factory")), {"claude-sonnet-5-5", "claude-haiku-5-5"})
        self.assertEqual(set(_models(u, "all", "factory")), {"claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5-5"})
        self.assertEqual(u["windows"]["all"]["factory"]["totals"]["threads"], 4)
        self.assertEqual(u["windows"]["30d"]["factory"]["totals"]["threads"], 2)

    def test_tokens_by_issue(self) -> None:
        u = collect_model_usage(t3_db_path=self.db, now=NOW)
        self.assertEqual(set(u["by_issue"]), {"acme/app#7", "acme/app#9"})
        i7 = u["by_issue"]["acme/app#7"]
        # worker: sonnet (1000 in / 100 out) + opus (100 / 10); reviewer: haiku (2000 / 200); archive: haiku (10 / 2)
        self.assertEqual(i7["worker_tokens"], 1100 + 110)
        self.assertEqual(i7["review_tokens"], 2200)
        self.assertEqual(i7["other_tokens"], 12)
        self.assertEqual(i7["total_tokens"], 1100 + 110 + 2200 + 12)
        self.assertEqual(i7["input_tokens"], 1000 + 100 + 2000 + 10)
        self.assertEqual(i7["output_tokens"], 100 + 10 + 200 + 2)
        self.assertEqual(i7["reasoning_tokens"], 10)
        self.assertEqual(i7["turns"], 4)
        self.assertEqual(i7["models"], ["claude-haiku-5-5", "claude-opus-5-5", "claude-sonnet-5-5"])
        self.assertAlmostEqual(i7["cache_hit_rate"], (800 + 1500 + 50) / 3110, places=4)
        self.assertEqual(u["by_issue"]["acme/app#9"]["review_tokens"], 0)
        # Only reviewed issues (reached a PR) feed the average.
        self.assertEqual(u["pr_sample"], 1)
        self.assertEqual(u["avg_tokens_per_pr"], i7["total_tokens"])

    def test_parse_issue_title(self) -> None:
        self.assertEqual(parse_issue_title("factory acme/app#7"), ("worker", "acme/app", 7))
        self.assertEqual(parse_issue_title("factory review org/my.repo#12"), ("review", "org/my.repo", 12))
        self.assertEqual(parse_issue_title("factory archive a/b#3"), ("archive", "a/b", 3))
        self.assertIsNone(parse_issue_title("factory retro 2026-12-02"))
        self.assertIsNone(parse_issue_title("factory draft app"))
        self.assertIsNone(parse_issue_title("Refactor the parser"))

    def test_cache_hit_rate_math(self) -> None:
        u = collect_model_usage(t3_db_path=self.db, now=NOW)
        self.assertAlmostEqual(_models(u, "24h", "all")["claude-sonnet-5-5"]["cache_hit_rate"], 800 / 1500, places=4)
        self.assertEqual(_models(u, "24h", "factory")["claude-sonnet-5-5"]["cache_hit_rate"], 0.8)
        self.assertEqual(_models(u, "7d", "all")["claude-haiku-5-5"]["cache_hit_rate"], 0.75)
        tot = u["windows"]["7d"]["all"]["totals"]
        self.assertAlmostEqual(tot["cache_hit_rate"], (800 + 1500) / 3500, places=4)
        # Empty window -> null rate, zero totals.
        empty_db = Path(self.tmp.name) / "empty.sqlite"
        T3DbBuilder(empty_db).close()
        e = collect_model_usage(t3_db_path=empty_db, now=NOW)
        self.assertTrue(e["available"])
        self.assertEqual(e["windows"]["24h"]["all"]["models"], [])
        self.assertIsNone(e["windows"]["24h"]["all"]["totals"]["cache_hit_rate"])

    def test_graceful_degradation(self) -> None:
        missing = collect_model_usage(t3_db_path=Path(self.tmp.name) / "nope.sqlite")
        self.assertEqual((missing["available"], missing["windows"]), (False, {}))
        other_driver = collect_model_usage(driver="codex", t3_db_path=self.db)
        self.assertFalse(other_driver["available"])
        bare = Path(self.tmp.name) / "bare.sqlite"
        sqlite3.connect(bare).close()
        no_tables = collect_model_usage(t3_db_path=bare)
        self.assertEqual((no_tables["available"], no_tables["windows"]), (False, {}))

    def test_read_only_does_not_modify_db(self) -> None:
        before = self.db.read_bytes()
        collect_model_usage(t3_db_path=self.db, now=NOW)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertFalse(Path(str(self.db) + "-journal").exists())

    def _write_logs(self, *files: list[str]) -> Path:
        logs = Path(self.tmp.name) / "logs" / "provider"
        logs.mkdir(parents=True, exist_ok=True)
        for i, lines in enumerate(files):
            path = logs / f"events.thread-{i}.log"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.utime(path, (1_000_000 + i, 1_000_000 + i))
        return logs

    def test_quota_parses_latest_rate_limit_event(self) -> None:
        five_reset = int((NOW + timedelta(hours=2)).timestamp())
        seven_reset = int((NOW + timedelta(days=3)).timestamp())
        noise = '[2026-12-02T11:59:00.000Z] NTIVE: {"provider":"claudeAgent","event":{"payload":{"type":"prompt.offer","text":"\\"type\\":\\"rate_limit_event\\""}}}'
        logs = self._write_logs(
            [_rl_line("2026-12-02T09:00:00.000Z", 0.05, 0.10, five_reset, seven_reset)],
            [
                _rl_line("2026-12-02T10:00:00.000Z", 0.20, 0.15, five_reset, seven_reset),
                _rl_line("2026-12-02T11:30:00.000Z", 0.37, 0.19, five_reset, seven_reset),
                noise,
                "garbage line without json",
            ],
        )
        q = collect_quota(logs_dir=logs, now=NOW)
        self.assertTrue(q["available"])
        self.assertEqual(len(q["providers"]), 1)
        p = q["providers"][0]
        self.assertEqual(p["provider"], "claudeAgent")
        self.assertEqual(p["observed_at"], "2026-12-02T11:30:00.000Z")
        self.assertEqual(p["overage_status"], "rejected")
        self.assertFalse(p["is_using_overage"])
        five, seven = p["windows"]
        self.assertEqual((five["key"], five["label"]), ("five_hour", "5-hour"))
        self.assertEqual((five["used_pct"], five["remaining_pct"]), (37.0, 63.0))
        self.assertEqual(five["resets_at"], "2026-12-02T14:00:00Z")
        self.assertFalse(five["reset"])
        self.assertEqual((seven["key"], seven["label"], seven["used_pct"], seven["remaining_pct"]), ("seven_day", "7-day", 19.0, 81.0))

    def test_quota_marks_elapsed_windows_as_reset(self) -> None:
        past = int((NOW - timedelta(minutes=5)).timestamp())
        future = int((NOW + timedelta(days=2)).timestamp())
        logs = self._write_logs([_rl_line("2026-12-02T06:00:00.000Z", 0.91, 0.5, past, future)])
        q = collect_quota(logs_dir=logs, now=NOW)
        five, seven = q["providers"][0]["windows"]
        self.assertTrue(five["reset"])
        self.assertEqual(five["used_pct"], 91.0)
        self.assertFalse(seven["reset"])

    def test_quota_multiple_providers_and_degradation(self) -> None:
        r = int((NOW + timedelta(hours=1)).timestamp())
        logs = self._write_logs(
            [_rl_line("2026-12-02T10:00:00.000Z", 0.3, 0.3, r, r, provider="codex")],
            [_rl_line("2026-12-02T11:00:00.000Z", 0.1, 0.1, r, r)],
        )
        q = collect_quota(logs_dir=logs, now=NOW)
        self.assertEqual([p["provider"] for p in q["providers"]], ["claudeAgent", "codex"])

        missing = collect_quota(logs_dir=Path(self.tmp.name) / "missing")
        self.assertEqual((missing["available"], missing["providers"]), (False, []))
        empty_dir = Path(self.tmp.name) / "empty-logs"
        empty_dir.mkdir()
        self.assertFalse(collect_quota(logs_dir=empty_dir)["available"])
        self.assertFalse(collect_quota(driver="codex", logs_dir=logs)["available"])

    def test_window_label(self) -> None:
        self.assertEqual(window_label("five_hour"), "5-hour")
        self.assertEqual(window_label("seven_day"), "7-day")
        self.assertEqual(window_label("seven_day_opus"), "7-day opus")
        self.assertEqual(window_label("monthly"), "monthly")

    def test_default_db_path_discovery(self) -> None:
        with patch.dict(os.environ, {"T3CODE_HOME": "/opt/t3home"}):
            self.assertEqual(default_t3_db_path(), Path("/opt/t3home/userdata/statev2.sqlite"))
            self.assertEqual(default_provider_logs_dir(), Path("/opt/t3home/userdata/logs/provider"))
        env = {k: v for k, v in os.environ.items() if k != "T3CODE_HOME"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(default_t3_db_path(), Path.home() / ".t3" / "userdata" / "statev2.sqlite")

    def test_dashboard_state_and_html_include_model_usage(self) -> None:
        from test_v3_features import MultiRepoMockDriver, MultiRepoMockGH

        state_dir = Path(self.tmp.name) / "state"
        state_dir.mkdir()
        cfg = FactoryConfig()
        cfg.driver = "t3"
        repo = RepoConfig(name="acme/app", file_path=state_dir / "app.md")
        gh = MultiRepoMockGH()
        gh.issues_by_repo_label[("acme/app", "factory:pr-open")] = [
            {"number": 7, "title": "Add rate limiter", "labels": [{"name": "factory:pr-open"}]}
        ]
        gh.issues_by_repo_label[("acme/app", "factory")] = [
            {"number": 8, "title": "Queued thing", "labels": [{"name": "factory"}]}
        ]
        logs = self._write_logs([_rl_line("2026-12-02T11:00:00.000Z", 0.42, 0.2, 1796265000, 1796421600)])
        st = collect_live_state(
            cfg, [repo], gh, MultiRepoMockDriver(state_dir), TelemetryStore(state_dir),
            live=True, t3_db_path=self.db, t3_logs_dir=logs,
        )
        pr_item = st["repos"][0]["pr_open"][0]
        self.assertEqual(pr_item["token_usage"]["total_tokens"], 3422)
        self.assertNotIn("token_usage", st["repos"][0]["queued"][0])
        self.assertTrue(st["quota"]["available"])
        self.assertIn("5-hour 42% used", format_terminal_status(st))
        mu = st["model_usage"]
        self.assertTrue(mu["available"])
        self.assertEqual(mu["window_keys"], ["24h", "7d", "30d", "all"])
        self.assertIn("claude-opus-5-5", {m["model"] for m in mu["windows"]["all"]["all"]["models"]})
        json.dumps(st)  # must stay JSON-serializable (no sets leak through)

        html = render_dashboard_html(st, live_mode=False)
        self.assertIn("Model usage", html)
        self.assertIn("Subscription quota", html)
        self.assertIn("Avg tokens / PR", html)
        self.assertIn('"model_usage"', html)
        self.assertIn("claude-opus-5-5", html)
        self.assertIn('window.location.pathname.replace(/\\/index\\.html$/, "")', html)

        cfg.driver = "codex"
        st2 = collect_live_state(
            cfg, [repo], MultiRepoMockGH(), MultiRepoMockDriver(state_dir), TelemetryStore(state_dir),
            live=False, t3_db_path=self.db,
        )
        self.assertFalse(st2["model_usage"]["available"])
        self.assertIn("acme/app", format_terminal_status(st2))

    def test_collect_quota_merges_dynamic_provider_caches_and_log_fallback(self) -> None:
        caches = Path(self.tmp.name) / "caches"
        logs = Path(self.tmp.name) / "merge_logs"
        caches.mkdir()
        logs.mkdir()
        now = datetime(2026, 12, 3, 2, 30, 0, tzinfo=timezone.utc)

        (caches / "antigravity.json").write_text(
            json.dumps(
                {
                    "displayName": "Antigravity",
                    "driver": "antigravity",
                    "instanceId": "antigravity",
                    "enabled": True,
                    "auth": {"label": "Google account"},
                    "usageLimits": {
                        "checkedAt": "2026-12-03T02:23:43.767Z",
                        "windows": [
                            {
                                "id": "gemini-5h",
                                "kind": "session",
                                "label": "Gemini Models · 5-hour",
                                "usedPercent": 42.3,
                                "resetsAt": "2026-12-03T03:22:31.000Z",
                            },
                            {
                                "id": "gemini-weekly",
                                "kind": "weekly",
                                "label": "Gemini Models · Weekly",
                                "usedPercent": 49.6,
                                "resetsAt": "2026-12-08T21:08:13.000Z",
                            },
                        ],
                    },
                }
            ),
            encoding="utf-8",
        )
        (caches / "claudeAgent.json").write_text(
            json.dumps(
                {
                    "displayName": "Claude",
                    "driver": "claudeAgent",
                    "instanceId": "claudeAgent",
                    "enabled": True,
                    "auth": {"label": "Claude Pro Subscription"},
                    "usageLimits": {"checkedAt": "2026-12-03T02:23:44.082Z", "windows": []},
                }
            ),
            encoding="utf-8",
        )
        (caches / "codex.json").write_text(
            json.dumps(
                {
                    "displayName": "Codex",
                    "enabled": False,
                    "usageLimits": {"windows": [{"id": "5h", "usedPercent": 50}]},
                }
            ),
            encoding="utf-8",
        )
        (logs / "events.test.log").write_text(
            _rl_line("2026-12-03T02:24:00.000Z", 0.13, 0.2, int((now + timedelta(hours=2)).timestamp()), int((now + timedelta(days=2)).timestamp()))
            + "\n",
            encoding="utf-8",
        )

        q = collect_quota(driver="t3", logs_dir=logs, caches_dir=caches, now=now)
        self.assertTrue(q["available"])
        by_id = {p["provider"]: p for p in q["providers"]}
        self.assertEqual(set(by_id.keys()), {"antigravity", "claudeAgent"})
        self.assertEqual(by_id["antigravity"]["display_name"], "Antigravity")
        self.assertEqual(len(by_id["antigravity"]["windows"]), 2)
        self.assertEqual(by_id["antigravity"]["windows"][0]["remaining_pct"], 57.7)
        self.assertEqual(by_id["claudeAgent"]["display_name"], "Claude")
        self.assertEqual(by_id["claudeAgent"]["plan_label"], "Claude Pro Subscription")
        self.assertEqual(by_id["claudeAgent"]["windows"][0]["remaining_pct"], 87.0)


if __name__ == "__main__":
    unittest.main()
