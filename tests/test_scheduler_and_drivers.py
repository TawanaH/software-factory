"""Tests for cross-platform schedulers, ADE drivers, and CLI smoke checks."""

from __future__ import annotations

import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from factory.config import FactoryConfig, ModelConfig, RepoConfig, factory_root  # noqa: E402
from factory.drivers.command import CommandDriver  # noqa: E402
from factory.drivers.t3 import T3Driver, _extract_one_shot_output, _extract_thread_id  # noqa: E402
from factory.scheduler import render_launchd_plists, render_systemd_units  # noqa: E402


class TestSchedulerAndDrivers(unittest.TestCase):
    def test_render_systemd_units(self) -> None:
        cfg = FactoryConfig()
        units = render_systemd_units(Path("/opt/software-factory/bin/factory"), cfg)
        self.assertIn("software-factory-watch.service", units)
        self.assertNotIn("software-factory-watch.timer", units)
        self.assertIn("software-factory-retro.service", units)
        self.assertIn("software-factory-retro.timer", units)
        self.assertIn("ExecStart=/opt/software-factory/bin/factory watch --daemon", units["software-factory-watch.service"])
        self.assertIn("Restart=always", units["software-factory-watch.service"])
        self.assertIn("ExecStart=/opt/software-factory/bin/factory self-update", units["software-factory-update.service"])
        self.assertIn("OnUnitActiveSec=15min", units["software-factory-update.timer"])

    def test_render_launchd_plists(self) -> None:
        cfg = FactoryConfig()
        plists = render_launchd_plists(Path("/opt/software-factory/bin/factory"), cfg, Path("/tmp/logs"))
        self.assertEqual(len(plists), 4)
        update = plistlib.loads(plists["dev.software-factory.update.plist"])
        self.assertEqual(update["StartInterval"], 900)
        watch = plistlib.loads(plists["dev.software-factory.watch.plist"])
        self.assertTrue(watch["KeepAlive"])
        self.assertTrue(watch["RunAtLoad"])
        self.assertEqual(watch["ProgramArguments"], ["/opt/software-factory/bin/factory", "watch", "--daemon"])
        retro = plistlib.loads(plists["dev.software-factory.retro.plist"])
        self.assertEqual(retro["StartCalendarInterval"], {"Hour": 21, "Minute": 0})
        dash = plistlib.loads(plists["dev.software-factory.dashboard.plist"])
        self.assertTrue(dash["KeepAlive"])

    def test_t3_driver_helpers(self) -> None:
        drv = T3Driver(FactoryConfig())
        flags = drv._model_flags(ModelConfig(provider="claudeAgent", model="claude-sonnet-4-6", options={"effort": "medium"}))
        self.assertEqual(
            flags,
            ["--provider", "claudeAgent", "--model", "claude-sonnet-4-6", "--option", "effort=medium"],
        )
        self.assertEqual(_extract_thread_id('{"threadId":"thr_123"}'), "thr_123")
        self.assertEqual(_extract_one_shot_output('{"output":{"verdict":"clean"}}'), '{"verdict": "clean"}')

    def test_t3_driver_archives_matching_worker_and_review_threads(self) -> None:
        calls: list[tuple[list[str], str | None]] = []

        class FakeT3(T3Driver):
            def _run(self, args: list[str], stdin_text: str | None = None, check: bool = True):
                calls.append((args, stdin_text))
                if args[:2] == ["thread", "list"]:
                    out = (
                        '[{"threadId":"t-worker","title":"factory acme/app#7","archived":false},'
                        '{"threadId":"t-rev","title":"factory review acme/app#7","archived":false},'
                        '{"threadId":"t-other","title":"factory acme/app#8","archived":false},'
                        '{"threadId":"t-old","title":"factory acme/app#7","archived":true}]'
                    )
                    return subprocess.CompletedProcess(args, 0, out, "")
                return subprocess.CompletedProcess(args, 0, '{"threadId":"t-archiver"}', "")

        cfg = FactoryConfig(
            retro_model=ModelConfig(provider="antigravity", model="gemini-4-neon", options={"thought_level": "medium"})
        )
        repo = RepoConfig(name="acme/app", file_path=Path("/tmp/app.md"), t3_project="proj-1")
        drv = FakeT3(cfg)

        archived = drv.archive_issue_threads(repo, 7)
        self.assertEqual(archived, ["t-worker", "t-rev"])
        self.assertEqual(len(calls), 2)
        start_args, start_prompt = calls[1]
        self.assertEqual(start_args[:4], ["thread", "start", "--title", "factory archive acme/app#7"])
        self.assertIn("gemini-4-neon", start_args)
        self.assertIn("t-worker", start_prompt or "")
        self.assertIn("t-rev", start_prompt or "")
        self.assertNotIn("t-other", start_prompt or "")

        # No matching threads -> 0 tokens (only thread list, no thread start)
        calls.clear()
        self.assertEqual(drv.archive_issue_threads(repo, 99), [])
        self.assertEqual(len(calls), 1)

    def test_command_driver_one_shot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = FactoryConfig(
                driver="command",
                driver_options={
                    "launch_cmd": "true",
                    "one_shot_cmd": 'cat "$FACTORY_PROMPT_FILE"',
                },
            )
            drv = CommandDriver(cfg, state_dir=Path(tmp))
            ok, _ = drv.is_available()
            self.assertTrue(ok)
            out = drv.run_one_shot(
                cwd=Path(tmp),
                prompt="hello-custom-ade",
                model=ModelConfig(model="custom-1"),
                title="test",
            )
            self.assertEqual(out, "hello-custom-ade")

    def test_cli_init_and_status_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bin_path = factory_root() / "bin" / "factory"
            env = {
                "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
                "SOFTWARE_FACTORY_HOME": f"{tmp}/cfg",
                "SOFTWARE_FACTORY_STATE": f"{tmp}/state",
            }
            res_init = subprocess.run(
                [str(bin_path), "init", "--preset", "claude-gemini"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_init.returncode, 0, res_init.stderr)
            self.assertTrue((Path(tmp) / "cfg" / "config.json").exists())

            res_status = subprocess.run(
                [str(bin_path), "status", "--offline"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_status.returncode, 0, res_status.stderr)
            self.assertIn("software-factory v3.0.0", res_status.stdout)


if __name__ == "__main__":
    unittest.main()
