from scripts import scheduler_bridge as schedule, common as io
from tests import OfflineCase


class Templates(OfflineCase):
    def test_antigravity(self):
        path = self.root / "sidecar.json"
        result = self.call(schedule, "generate-schedule", "--target", "antigravity", "--output", path)
        self.assertEqual(io.read(path), result)
        self.assertEqual(result["args"][0], "CRON_TZ=Asia/Shanghai 0 20 * * 0")
        self.assertEqual(result["args"][1:3], ["agentapi", "new-conversation"])
        grants = result["agent_permissions"]["access_grants"]
        self.assertTrue(all("*" not in item and item.startswith("command(python scripts/") for item in grants))
        self.assertIn("deliver", str(grants))
        self.assertFalse((self.root / "user_config.json").exists())

    def test_windows(self):
        result = schedule.generate("windows-codex", "mon", 8, 5)
        self.assertIn("/D MON /ST 08:05", result["schtasks"])
        script = (self.root / "scripts/run_weekly_codex.ps1").read_text("utf-8-sig")
        for s in ("codex.exe", "AGENT_CLI", "exec", "validate-report", "commit", "5 8 * * 1"):
            self.assertIn(s, script)

    def test_webhook(self):
        result = schedule.generate("webhook-cron", "fri", 9, 30, "UTC", "agent")
        self.assertEqual(result["cron"], "30 9 * * 5")
        self.assertEqual(result["http"]["method"], "POST")
        self.assertIn("CRON_TZ=UTC", result["crontab"])
        self.assertIn("AGENT_TRIGGER_URL", result["http"]["url"])

    def test_invalid_inputs(self):
        for opts in (dict(hour=24), dict(minute=-1), dict(timezone="x\ny"), dict(channels="x")):
            with self.assertRaises(ValueError):
                schedule.generate("webhook-cron", **opts)
