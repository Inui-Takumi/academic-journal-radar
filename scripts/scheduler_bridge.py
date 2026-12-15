import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import common as io
import re
from scripts.delivery import parse_channels

DAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")


def generate(target, day="sun", hour=20, minute=0, timezone="Asia/Shanghai",
             channels="agent_inbox", output=None):
    if day not in DAYS or not 0 <= hour < 24 or not 0 <= minute < 60:
        raise ValueError("星期或时间超出范围")
    if not re.fullmatch(r"[A-Za-z][\w+-]*(?:/[\w+-]+)*", timezone):
        raise ValueError("时区格式错误")
    channels = ",".join(parse_channels(channels))
    cron = f"{minute} {hour} * * {DAYS.index(day)}"
    zoned = f"CRON_TZ={timezone} {cron}"
    prefix = "python scripts/orchestrator.py "
    commands = [
        "python scripts/manage_journals.py validate",
        prefix + "prepare --days 7 --run-id weekly-today",
        prefix + "validate-report --run-id weekly-today --report weekly-today",
        prefix + f"deliver --run-id weekly-today --report weekly-today --channels {channels} --strict",
        prefix + "commit --run-id weekly-today",
        prefix + "status --run-id weekly-today",
    ]
    prompt = (
        f"使用 {io.CODE} 下的 SKILL.md，工作数据目录为 {io.ROOT}。在 Skill 目录按顺序执行下列命令。"
        "prepare 后阅读 agent_input_path，亲自撰稿至 suggested_report_path，已存在的周报禁止覆盖。"
        "若批次已存在，先查 status，已提交则退出，否则从未完成步骤继续。"
        "校验失败则修正复检，投递失败则停止，成功后才 commit，最后在会话展示摘要和回执。\n"
        + "\n".join(commands))
    if target == "antigravity":
        result = {
            "display_name": "每周学术前沿周报", "description": "academic-journal-radar v2.0",
            "builtin": "schedule", "args": [zoned, "agentapi", "new-conversation", "--", prompt],
            "agent_permissions": {"workspace_uris": [io.CODE.as_uri(), io.ROOT.as_uri()],
                                  "access_grants": [f"command({c})" for c in commands]},
        }
    elif target == "windows-codex":
        path = Path(output) if output and Path(output).suffix.lower() == ".ps1" else (
            io.ROOT / "scripts/run_weekly_codex.ps1")
        root = str(io.CODE).replace("'", "''")
        home = str(io.ROOT).replace("'", "''")
        script = f"""# {zoned} (Task Scheduler uses local time)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath '{root}'
$env:PYTHONUTF8 = '1'
$env:ACADEMIC_RADAR_HOME = '{home}'
$prompt = @'
{prompt}
'@
if ($env:AGENT_CLI) {{
    & $env:AGENT_CLI $prompt
}} else {{
    $codex = (Get-Command codex.exe -ErrorAction Stop).Source
    & $codex exec --sandbox workspace-write --add-dir $env:ACADEMIC_RADAR_HOME --skip-git-repo-check $prompt
}}
exit $LASTEXITCODE
"""
        io.atomic(path, script.encode("utf-8-sig"))
        result = {"cron": zoned, "script": str(path.resolve()),
                  "schtasks": (f'schtasks /Create /SC WEEKLY /D {day.upper()} /ST {hour:02}:{minute:02} '
                               '/TN "AcademicJournalRadar" /TR "powershell.exe -NoProfile -NonInteractive '
                               f'-File \\"{path.resolve()}\\""'),
                  "note": "按 Windows 本机时间执行，请确认本机时区匹配 " + timezone}
        if output and Path(output) == path:
            output = None
    elif target == "webhook-cron":
        result = {
            "cron": cron, "timezone": timezone, "crontab": f"CRON_TZ={timezone}\n{cron} "
            'curl --fail --silent --show-error -H "Authorization: Bearer $AGENT_TRIGGER_TOKEN" '
            '-H "Content-Type: application/json" --data-binary @trigger.json "$AGENT_TRIGGER_URL"',
            "http": {"method": "POST", "url": "$AGENT_TRIGGER_URL",
                     "headers": {"Content-Type": "application/json",
                                 "Authorization": "Bearer $AGENT_TRIGGER_TOKEN"},
                     "body": {"skill": "academic-journal-radar", "event": "weekly.trigger",
                              "channels": channels, "prompt": prompt}},
        }
    else:
        raise ValueError("不支持的调度目标")
    if output:
        io.save(output, result)
    return result


def main():
    parser = io.Parser()
    sub = parser.add_subparsers(required=True).add_parser("generate-schedule")
    sub.add_argument("--target", choices=["antigravity", "windows-codex", "webhook-cron"], required=True)
    sub.add_argument("--day", choices=DAYS, default="sun")
    sub.add_argument("--hour", type=int, default=20)
    sub.add_argument("--minute", type=int, default=0)
    sub.add_argument("--timezone", default="Asia/Shanghai")
    sub.add_argument("--channels", default="agent_inbox")
    sub.add_argument("--output", type=Path)
    io.emit(generate(**vars(parser.parse_args())))
    return 0


if __name__ == "__main__":
    sys.exit(io.cli(main))
