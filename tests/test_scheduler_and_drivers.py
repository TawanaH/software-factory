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
        self.assertIn("software-factory-watch.timer", units)
        self.assertIn("software-factory-retro.service", units)
        self.assertIn("software-factory-retro.timer", units)
        self.assertIn("ExecStart=/opt/software-factory/bin/factory watch", units["software-factory-watch.service"])

    def test_render_launchd_plists(self) -> None:
        cfg = FactoryConfig()
        plists = render_launchd_plists(Path("/opt/software-factory/bin/factory"), cfg, Path("/tmp/logs"))
        self.assertEqual(len(plists), 2)
        watch = plistlib.loads(plists["dev.software-factory.watch.plist"])
        self.assertEqual(watch["StartInterval"], 60)
        self.assertEqual(watch["ProgramArguments"], ["/opt/software-factory/bin/factory", "watch"])
        retro = plistlib.loads(plists["dev.software-factory.retro.plist"])
        self.assertEqual(retro["StartCalendarInterval"], {"Hour": 21, "Minute": 0})

    def test_t3_driver_helpers(self) -> None:
        drv = T3Driver(FactoryConfig())
        flags = drv._model_flags(ModelConfig(provider="claudeAgent", model="claude-sonnet-4-6", options={"effort": "medium"}))
        self.assertEqual(
            flags,
            ["--provider", "claudeAgent", "--model", "claude-sonnet-4-6", "--option", "effort=medium"],
        )
        self.assertEqual(_extract_thread_id('{"threadId":"thr_123"}'), "thr_123")
        self.assertEqual(_extract_one_shot_output('{"output":{"verdict":"clean"}}'), '{"verdict": "clean"}')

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
                [str(bin_path), "status"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_status.returncode, 0, res_status.stderr)
            self.assertIn("software-factory v2.0.0", res_status.stdout)


if __name__ == "__main__":
    unittest.main()
