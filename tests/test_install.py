import os
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import subprocess
import sys
import unittest
from scripts import common as io


class Install(unittest.TestCase):
    def test_clean_install_repeated_init_and_schedule(self):
        with TemporaryDirectory(prefix="journal radar 用户 ") as d:
            home = Path(d) / "个人配置"
            env = dict(os.environ, ACADEMIC_RADAR_HOME=str(home), PYTHONUTF8="1")
            def run(script, *args):
                p = subprocess.run([sys.executable, "-B", "-S", str(io.CODE / "scripts" / script), *args],
                                   cwd=d, env=env, capture_output=True, check=True)
                return json.loads(p.stdout)
            first = run("setup_radar.py")
            self.assertTrue(first["ready"])
            self.assertEqual(first["enabled_journals"], 1)
            self.assertEqual(len(first["created"]), 3)
            interests = home / "config/interests.md"
            interests.write_text("个人兴趣", "utf-8")
            self.assertEqual(run("setup_radar.py")["created"], [])
            self.assertEqual(interests.read_text("utf-8"), "个人兴趣")
            self.assertTrue(run("manage_journals.py", "validate")["passed"])
            schedule = run("scheduler_bridge.py", "generate-schedule", "--target", "windows-codex")
            script = Path(schedule["script"])
            self.assertTrue(script.is_relative_to(home.resolve()))
            command = script.read_text("utf-8-sig")
            self.assertIn("--channels agent_inbox --strict", command)
            self.assertNotIn("agent,email", command)
            self.assertFalse((home / "data/seen_papers.json").exists())
