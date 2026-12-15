"""Agent-as-Reader transaction entry point."""
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import common as io

import hashlib
import json
from datetime import date

from scripts import delivery, fetch_journals as fetch, identity, report_validator


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def prepare(args):
    rid = io.run_id(args.run_id)
    directory = io.DATA / "runs" / rid
    if directory.exists():
        raise ValueError("run_id 已存在，请用 status 恢复")
    if args.from_papers:
        bundle = io.read(args.from_papers)
        meta = bundle["meta"]
        stats = meta.setdefault("per_journal_stats", {})
        for entry in meta["journals"]:
            name = entry["name"]
            papers = [p for p in bundle["papers"] if p["journal"] == name]
            stats.setdefault(name, {
                "raw_records": sum(v["fetched"] for k, v in meta.get("source_stats", {}).items()
                                   if k.startswith(name + " (")),
                "unique_papers": len(papers), "new_papers": len(papers),
                "with_full_abstract": sum(p.get("evidence_level") == "abstract" for p in papers),
                "errors": [e for e in meta.get("errors", []) if e["journal"] == name],
            })
        fetch.stage(bundle, rid)
    else:
        opts = fetch.build_parser().parse_args([])
        opts.days, opts.journal, opts.mailto = args.days, args.journal, args.mailto
        opts.run_id, opts.stage_only, opts.ignore_seen = rid, True, args.ignore_seen
        opts.output, opts.seen_file = io.DATA / "latest_papers.json", io.DATA / "seen_papers.json"
        bundle = fetch.run_fetch(opts)
        meta = bundle["meta"]
    demo = bool(meta.get("demo"))
    report_name = f"demo-{rid}.md" if demo else f"weekly-{date.today()}.md"
    state = dict(
        run_id=rid, status="prepared", created_at=io.now(), committed=False,
        replay=bool(args.from_papers), new_papers_count=len(bundle["papers"]),
        per_journal_stats=meta["per_journal_stats"],
        papers_sha256=digest((directory / "papers.json").read_bytes()),
        agent_input_path=str(directory / "agent_input.json"),
        suggested_report_path=str(io.ROOT / "reports" / report_name),
        resolved_user_email_masked=None, smtp_ready=False, callback_configured=False,
    )
    try:
        user, agent, config, error = delivery.resolve(args.user_email)
        state.update(resolved_user_email_masked=identity.masked(user.email),
                     email_source=user.email_source, email_error=error,
                     smtp_ready=all(delivery.smtp_settings(config).values()),
                     callback_configured=bool(agent.callback_url))
    except Exception as exc:
        state["config_error"] = type(exc).__name__
    io.save(directory / "state.json", state)
    return state


def history(limit):
    if limit < 1:
        raise ValueError("limit 必须大于零")
    states = [io.read(path) for path in (io.DATA / "runs").glob("*/state.json")]
    return sorted(states, key=lambda s: s["created_at"], reverse=True)[:limit]


def transition(args, state, directory):
    raw = (directory / "papers.json").read_bytes()
    if digest(raw) != state["papers_sha256"]:
        raise ValueError("暂存论文包已改变，请重新 prepare")
    bundle = json.loads(raw)
    command = args.command
    if bundle.get("meta", {}).get("demo") and command in ("commit", "deliver"):
        raise ValueError("模拟数据仅供本地预览和校验")
    if command == "validate-report":
        report = args.report.resolve()
        result = report_validator.validate_report(report, directory / "papers.json")
        fingerprint = digest(report.read_bytes()) if result["passed"] else None
        if state.get("sent_sha256") and fingerprint != state["sent_sha256"]:
            raise ValueError("已有通道送达，修改内容请创建新批次")
        state.update(validation=result, report_path=str(report), report_sha256=fingerprint)
        if not state["committed"]:
            state["status"] = "validated" if result["passed"] else "validation_failed"
        return result, result["passed"]

    if command == "commit" and state["committed"]:
        return state, True
    if command == "deliver" or not args.force:
        if not state.get("validation", {}).get("passed"):
            raise ValueError("请先通过 validate-report")
        path = Path(state["report_path"])
        if command == "deliver" and args.report.resolve() != path:
            raise ValueError("投递路径与已校验周报不一致")
        content = path.read_bytes()
        if digest(content) != state["report_sha256"]:
            raise ValueError("周报已变化，请重新 validate-report")
        if not report_validator.validate_text(content.decode("utf-8-sig"), bundle)["passed"]:
            raise ValueError("周报复核失败，请重新 validate-report")

    if command == "deliver":
        opts = vars(args).copy()
        opts.pop("command")
        result = delivery.deliver(**opts, bundle=bundle, markdown=content.decode("utf-8"))
        if args.dry_run:
            state["preview"] = result
        else:
            state["delivery"] = result
            state.setdefault("channels", {}).update(result["results"])
            if any(r["status"] in ("delivered", "skipped_already_delivered")
                   for r in result["results"].values()):
                state["sent_sha256"] = state["report_sha256"]
            if not state["committed"]:
                state["status"] = "delivered" if result["ok"] else "delivery_failed"
        return result, result["ok"]

    if not args.force:
        if not state.get("delivery", {}).get("ok") or not state.get("sent_sha256"):
            raise ValueError("需要成功的正式投递，预览或仅校验不计入已报台账")
    count = fetch.mark_seen(io.DATA / "seen_papers.json", bundle["papers"])
    state.update(status="committed", committed=True, committed_at=io.now(),
                 forced=args.force, added_to_ledger=count)
    return state, True


def execute(args):
    # A fixed spelling permits exact command grants in unattended schedulers.
    if getattr(args, "run_id", None) == "weekly-today":
        args.run_id = f"weekly-{date.today()}"
        if getattr(args, "report", None) == Path("weekly-today"):
            args.report = io.ROOT / "reports" / (args.run_id + ".md")
    if args.command == "prepare":
        return prepare(args), True
    if args.command == "history":
        return {"runs": history(args.limit)}, True
    if args.command == "status" and not args.run_id:
        states = history(1)
        if not states:
            raise ValueError("暂无运行记录")
        return states[0], True
    directory = io.DATA / "runs" / io.run_id(args.run_id)
    path = directory / "state.json"
    if not path.is_file():
        raise ValueError("未找到该 run_id 对应的 state.json")
    if args.command == "status":
        return io.read(path), True
    with io.locked(path):
        state = io.read(path)
        result, ok = transition(args, state, directory)
        io.save(path, state)
        return result, ok


def main():
    parser = io.Parser()
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare")
    prep.add_argument("--days", type=int, default=7)
    prep.add_argument("--journal", action="append")
    prep.add_argument("--mailto")
    prep.add_argument("--ignore-seen", action="store_true")
    prep.add_argument("--user-email")
    prep.add_argument("--run-id")
    prep.add_argument("--from-papers", type=Path, help="离线回放已有快照，保留 latest_papers.json")
    check = sub.add_parser("validate-report")
    send = sub.add_parser("deliver")
    commit = sub.add_parser("commit")
    for command in (check, send, commit):
        command.add_argument("--run-id", required=True)
    for command in (check, send):
        command.add_argument("--report", type=Path, required=True)
    send.add_argument("--channels", default="agent_inbox")
    delivery.options(send)
    commit.add_argument("--force", action="store_true")
    sub.add_parser("status").add_argument("--run-id")
    sub.add_parser("history").add_argument("--limit", type=int, default=10)
    result, ok = execute(parser.parse_args())
    io.emit(result)
    return int(not ok)


if __name__ == "__main__":
    sys.exit(io.cli(main))
