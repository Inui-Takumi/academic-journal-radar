"""Independent delivery transports, with per-run, per-channel idempotency."""
import base64
import hashlib
import hmac
import json
import os
import re
import smtplib
import ssl
import time
from contextlib import nullcontext
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from scripts import common as io
from scripts import identity
from scripts.mail_render import build_email, markdown_to_html

CHANNELS = {"agent", "agent_inbox", "agent_webhook", "email", "feishu"}


def parse_channels(value):
    requested = [s.strip() for s in value.split(",")]
    if not set(requested) <= CHANNELS:
        raise ValueError("未知通道，请选 agent、agent_inbox、agent_webhook、email 或 feishu")
    return list(dict.fromkeys(requested))


def resolve(user_email=None, callback_url=None):
    config, context = identity.settings()
    target = identity.resolve_agent_target(callback_url, config=config, context=context)
    try:
        user = identity.resolve_user_identity(user_email, config=config, context=context)
        error = None if user.email else identity.MISSING_EMAIL
    except ValueError as exc:
        host = context.get("user", {})
        user = identity.UserIdentity(None, "none", host.get("id"), host.get("name"))
        error = str(exc)
    return user, target, config, error


def smtp_settings(config):
    cfg = config.get("email", {})
    def get(name, fallback=""):
        short = name.lower().removeprefix("smtp_").removeprefix("email_")
        return os.getenv(name) or cfg.get(name.lower()) or cfg.get(short) or fallback

    port = get("SMTP_PORT", "465")
    return dict(host=get("SMTP_HOST"), port=port, user=get("SMTP_USER"),
                password=get("SMTP_PASSWORD"), sender=get("EMAIL_FROM", get("SMTP_USER")),
                security=get("SMTP_SECURITY", "ssl" if str(port) == "465" else "starttls"))


def build_payload(run_id, report, markdown, bundle, user, target, title=None):
    meta, papers = bundle.get("meta", {}), bundle.get("papers", [])
    heading = re.search(r"^# +(.+)$", markdown, re.M)
    title = title or (heading[1].strip() if heading else f"学术前沿周报 · {report.stem}")
    trends = re.search(r"^## +[^\n]*(?:趋势|trends?)[^\n]*\n(.*?)(?=^#{1,6} |\Z)",
                       markdown, re.M | re.S | re.I)
    highlights = []
    if trends:
        highlights = [re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", line).strip("*_ ")[:240]
                      for line in trends[1].splitlines() if line and not line[0].isspace()
                      and line != "---"][:5]
    journals = [j["name"] for j in meta.get("journals", [])]
    fields = ("title", "journal", "doi", "url", "published_at", "evidence_level")
    return {
        "event": "academic_weekly_digest.ready", "schema_version": "2.0",
        "skill": "academic-journal-radar", "run_id": run_id, "generated_at": io.now(),
        "window": {"since": meta.get("window_since"), "until": meta.get("window_until")},
        "agent": {"agent_id": target.agent_id, "session_id": target.session_id},
        "user": {"user_id": user.user_id, "display_name": user.display_name, "email": user.email},
        "stats": {
            "journals": journals or list(dict.fromkeys(p.get("journal") for p in papers)),
            "new_papers_count": len(papers),
            "with_full_abstract": sum(p.get("evidence_level") == "abstract" for p in papers),
            "metadata_only": sum(p.get("evidence_level") == "metadata_only" for p in papers),
        },
        "report": {"title": title, "file_path": str(report.resolve()),
                   "markdown": markdown, "highlights": highlights},
        "papers": [{k: p.get(k, "") for k in fields} for p in papers],
    }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class DeliveryError(Exception):
    """Safe, locally defined message suitable for an audit record."""


def post(url, payload, token=None, secret=None):
    raw = json.dumps(payload, ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if secret:
        ts = str(int(time.time()))
        headers["X-Skill-Timestamp"] = ts
        digest = hmac.new(secret.encode(), ts.encode() + b"." + raw, hashlib.sha256)
        headers["X-Skill-Signature"] = "sha256=" + digest.hexdigest()
    request = Request(url, raw, headers, method="POST")
    with build_opener(NoRedirect).open(request, timeout=20) as response:
        return response.read()


def feishu_card(title, markdown, secret):
    content = markdown
    if len(content.encode()) > 20000:
        content = content.encode()[:19800].decode("utf-8", "ignore") + "\n\n…内容较长，全文见本地 Markdown。"
    card = {"msg_type": "interactive", "card": {
        "header": {"title": {"tag": "plain_text", "content": title}, "template": "blue"},
        "elements": [{"tag": "markdown", "content": content}]}}
    if secret:
        ts = str(int(time.time()))
        digest = hmac.new(f"{ts}\n{secret}".encode(), b"", hashlib.sha256).digest()
        card.update(timestamp=ts, sign=base64.b64encode(digest).decode())
    return card


def send_smtp(cfg, recipients, message):
    if not all(cfg.values()):
        raise DeliveryError("缺少 SMTP_HOST、SMTP_USER、SMTP_PASSWORD 或 EMAIL_FROM")
    mode = cfg["security"].lower()
    if mode not in ("ssl", "starttls", "plain", "none"):
        raise DeliveryError("SMTP_SECURITY 无效")
    context = ssl.create_default_context()
    args = (cfg["host"], int(cfg["port"]))
    connection = (smtplib.SMTP_SSL(*args, timeout=25, context=context) if mode == "ssl"
                  else smtplib.SMTP(*args, timeout=25))
    with connection as server:
        if mode == "starttls":
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
        server.login(cfg["user"], cfg["password"])
        refused = server.sendmail(cfg["sender"], recipients.split(","), message.as_string())
        if isinstance(refused, dict) and refused:
            raise DeliveryError("部分收件人被拒收，请核对后仅重发失败地址")


def _deliver_one(channel, payload, target, config, email_error, dry_run, preview_dir, receipt):
    report = payload["report"]
    title, markdown = report["title"], report["markdown"]
    rid = payload["run_id"]
    if channel == "agent_inbox":
        if not dry_run:
            io.save(target.inbox_dir / (rid + ".json"), payload)
            io.save(target.inbox_dir / "latest.json", payload)
        return
    if channel == "email":
        if email_error:
            raise DeliveryError(email_error)
        recipients = payload["user"]["email"]
        cfg = smtp_settings(config)
        filename = Path(report["file_path"]).name
        message = build_email(title, markdown, filename, cfg["sender"], recipients)
        receipt["attachment"] = filename
        if dry_run:
            if preview_dir:
                path = Path(preview_dir) / (Path(filename).stem + ".html")
                io.atomic(path, markdown_to_html(markdown))
                receipt["preview"] = str(path.resolve())
        else:
            send_smtp(cfg, recipients, message)
        return

    feishu = config.get("feishu", {})
    if channel == "agent_webhook":
        url = target.callback_url
    else:
        url = os.getenv("FEISHU_WEBHOOK_URL") or feishu.get("webhook_url")
        secret = os.getenv("FEISHU_WEBHOOK_SECRET") or feishu.get("webhook_secret")
        card = feishu_card(title, markdown, secret)
        receipt["content_length"] = len(card["card"]["elements"][0]["content"])
        if dry_run and not url:
            return
    if not url or urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname:
        raise DeliveryError("缺少或无效的 Webhook URL")
    if dry_run:
        return
    if channel == "agent_webhook":
        post(url, payload, target.callback_token, target.callback_secret)
    else:
        result = json.loads(post(url, card))
        if any(result.get(k, 0) not in (0, "0") for k in ("code", "StatusCode")):
            raise DeliveryError("飞书机器人返回失败状态")


def attempt(channel, payload, target, config, error, dry_run, preview_dir, receipt):
    for index in range(3):
        receipt["attempts"] = 0 if dry_run else index + 1
        try:
            _deliver_one(channel, payload, target, config, error, dry_run, preview_dir, receipt)
            receipt.update(status="dry_run" if dry_run else "delivered", error=None)
            return
        except HTTPError as exc:
            retry = exc.code == 429 or 500 <= exc.code < 600
            message = f"HTTP {exc.code}"
            exc.close()
        except Exception as exc:
            retry = isinstance(exc, (OSError, HTTPException)) and channel != "agent_inbox"
            message = str(exc) if isinstance(exc, DeliveryError) else type(exc).__name__
        receipt.update(status="failed", error=message)
        if dry_run or not retry or index == 2:
            return
        time.sleep(2**index)


def deliver(run_id, report, bundle=None, *, channels="agent_inbox", user_email=None,
            callback_url=None, dry_run=False, preview_dir=None, force=False, strict=False,
            title=None, markdown=None):
    rid = io.run_id(run_id)
    report = Path(report)
    requested = parse_channels(channels)
    user, target, config, error = resolve(user_email, callback_url)
    if markdown is None:
        markdown = report.read_bytes().decode("utf-8")
    payload = build_payload(rid, report, markdown, bundle or {}, user, target, title)
    log = io.DATA / "delivery_log.json"
    results = {}
    expanded = []
    for channel in requested:
        expanded.extend(["agent_inbox", "agent_webhook"] if channel == "agent" else [channel])
    for channel in dict.fromkeys(expanded):
        address = identity.masked(user.email) if channel == "email" else (
            "local" if channel == "agent_inbox" else "***")
        receipt = dict(run_id=rid, channel=channel, target_masked=address, status="pending",
                       attempts=0, timestamp=io.now(), error=None)
        # Hold the lock through the check, send and append to prevent overlapping cron sends.
        with (nullcontext() if dry_run else io.locked(log)):
            records = [] if dry_run else io.read(log, [])
            already = any(r["run_id"] == rid and r["channel"] == channel and
                          r["status"] == "delivered" for r in records)
            if already and not force:
                receipt["status"] = "skipped_already_delivered"
            elif channel == "agent_webhook" and not target.callback_url and channel not in requested:
                receipt.update(status="skipped", reason="not configured")
            else:
                attempt(channel, payload, target, config, error, dry_run, preview_dir, receipt)
            receipt["timestamp"] = io.now()
            results[channel] = receipt
            if not dry_run:
                io.save(log, records + [receipt])
    statuses = [r["status"] for r in results.values() if r["status"] != "skipped"]
    ok = any(s != "failed" for s in statuses) and (not strict or "failed" not in statuses)
    return dict(run_id=rid, dry_run=dry_run, ok=ok, results=results, email_source=user.email_source)


def options(parser):
    parser.add_argument("--user-email")
    parser.add_argument("--agent-callback-url", dest="callback_url")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--preview-dir", type=Path)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--force", action="store_true")
