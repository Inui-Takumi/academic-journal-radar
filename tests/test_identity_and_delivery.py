import email
import hashlib
import hmac
import json
import os
import smtplib
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from scripts import common as io, identity, delivery, notify
from tests import OfflineCase


class Login(OfflineCase):
    def setUp(self):
        super().setUp()
        self.db = self.root / "登录记录.db"
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE users(email TEXT)")
            db.execute("INSERT INTO users VALUES ('sql@test.org')")
            db.commit()
        self.hook = {"db_path": str(self.db), "query": "SELECT email FROM users LIMIT 1"}
        self.cfg = {"user_email_sqlite": self.hook, "email": {"default_to": "fallback@test.org"}}
        io.save(self.root / "config/delivery.json", self.cfg)

    def test_priority(self):
        custom = self.root / "context.json"
        io.save(custom, {"user": {"id": "123", "email": "host@test.org", "name": "王"}})
        os.environ["AGENT_CONTEXT_FILE"] = str(custom)
        names = ["AGENT_USER_EMAIL", "LOGIN_USER_EMAIL", "USER_EMAIL", "EMAIL_TO"]
        for name in names:
            os.environ[name] = name + "@test.org"
        resolve = identity.resolve_user_identity
        self.assertEqual(resolve("cli@test.org").email_source, "cli")
        for name in names:
            user = resolve()
            self.assertEqual(user.email_source, "env")
            self.assertEqual(user.email, os.environ.pop(name))
        self.assertEqual(resolve(), identity.UserIdentity("host@test.org", "agent_context", "123", "王"))
        del os.environ["AGENT_CONTEXT_FILE"]
        self.assertEqual(resolve().email_source, "sqlite_hook")
        self.hook["query"] += " OFFSET 1"
        self.assertEqual(resolve(config=self.cfg).email_source, "delivery_config")
        self.assertIsNone(resolve(config={}).email)

    def test_read_only(self):
        original = self.db.read_bytes()
        for query in ("DELETE FROM users", "SELECT 1; DELETE FROM users", "PRAGMA journal_mode=WAL"):
            with self.assertRaisesRegex(ValueError, "sqlite_hook"):
                identity.sqlite_lookup(dict(self.hook, query=query))
        with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
            self.assertEqual(identity.sqlite_lookup(self.hook), "sql@test.org")
            self.assertIn("?mode=ro", connect.call_args.args[0])
        self.assertEqual(original, self.db.read_bytes())

    def test_invalid_and_multiple_recipients(self):
        for bad in ("no-address", "a..b@test.org", "x@test.org, bad", "x@test.org\nBcc:a@test.org", ""):
            with self.assertRaisesRegex(ValueError, "cli"):
                identity.resolve_user_identity(bad)
        self.assertEqual(identity.resolve_user_identity("a@a.org, b@b.org").email, "a@a.org,b@b.org")
        os.environ["AGENT_USER_EMAIL"] = "bad"
        with self.assertRaisesRegex(ValueError, "AGENT_USER_EMAIL"):
            identity.resolve_user_identity()

    def test_callback_priority(self):
        cfg = {"agent": {"callback_url": "default"}}
        host = {"agent": {"callback_url": "host", "agent_id": "id", "session_id": "session"}}
        resolve = identity.resolve_agent_target
        self.assertEqual(resolve(config=cfg).callback_url, "default")
        target = resolve(config=cfg, context=host)
        self.assertEqual((target.callback_url, target.agent_id, target.session_id), ("host", "id", "session"))
        os.environ["AGENT_CALLBACK_URL"] = "env"
        self.assertEqual(resolve(config=cfg, context=host).callback_url, "env")
        self.assertEqual(resolve("cli", config=cfg, context=host).callback_url, "cli")


class Channels(OfflineCase):
    def setUp(self):
        super().setUp()
        self.path = self.root / "weekly-2026-12-14.md"
        self.md = ("# 中文周报\n## 趋势\n1. **热点**\n2. *趋势*\n### 小节\n#### 详情\n"
                   "> 引述\n- [链接](https://example.org)\n- \x60code\x60 <script>\n\n"
                   "| 题名 | 证据 |\n| :--- | ---: |\n| 甲 | 摘要 |")
        self.path.write_bytes(self.md.encode())
        self.log = self.data / "delivery_log.json"
        self.inbox = self.data / "agent_inbox"

    def send(self, channels="agent", **kwargs):
        return delivery.deliver("batch", self.path, channels=channels, **kwargs)

    def test_signed_webhook_retry(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                received.append((self.headers, body))
                self.send_response(500 if len(received) == 1 else 200)
                self.end_headers()

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            os.environ.update(AGENT_CALLBACK_TOKEN="bearer-test", AGENT_CALLBACK_SECRET="signing-test",
                              AGENT_CALLBACK_URL=f"http://127.0.0.1:{server.server_port}/private")
            bundle = {"meta": {"window_since": "2026-01-01"}, "papers": [
                {"doi": "10.1/a", "journal": "AAP", "evidence_level": "metadata_only"}]}
            try:
                with patch.object(delivery.time, "sleep") as sleep:
                    result = self.send(bundle=bundle)
                    sleep.assert_called_once_with(1)
                    self.send(bundle=bundle)
            finally:
                server.shutdown()
                thread.join()
        self.assertTrue(result["ok"])
        self.assertEqual(result["results"]["agent_webhook"]["attempts"], 2)
        self.assertEqual(len(received), 2)
        for headers, body in received:
            self.assertEqual(headers["Authorization"], "Bearer bearer-test")
            raw = headers["X-Skill-Timestamp"].encode() + b"." + body
            expected = "sha256=" + hmac.new(b"signing-test", raw, hashlib.sha256).hexdigest()
            self.assertTrue(hmac.compare_digest(headers["X-Skill-Signature"], expected))
            payload = json.loads(body)
            self.assertEqual(payload, io.read(self.inbox / "batch.json"))
            self.assertEqual(payload["stats"]["metadata_only"], 1)
            self.assertEqual(payload["event"], "academic_weekly_digest.ready")
            self.assertEqual(payload["report"]["highlights"], ["热点", "趋势"])
            self.assertEqual(payload["papers"][0]["doi"], "10.1/a")
            self.assertEqual(payload["schema_version"], "2.0")
        for token in ("signing-test", "bearer-test", "private"):
            self.assertNotIn(token, self.log.read_text("utf-8"))

    def test_atomic_inbox(self):
        with patch.object(os, "replace", wraps=os.replace) as replace:
            result = self.send()
            writes = [call.args for call in replace.call_args_list if Path(call.args[1]).parent == self.inbox]
            self.assertEqual(len(writes), 2)
            self.assertTrue(all(str(src).endswith(".tmp") for src, _ in writes))
        self.assertEqual(result["results"]["agent_webhook"]["status"], "skipped")
        self.assertEqual(io.read(self.inbox / "latest.json"), io.read(self.inbox / "batch.json"))
        delivery.deliver("second", self.path, channels="agent")
        self.assertEqual(io.read(self.inbox / "latest.json")["run_id"], "second")

    def test_http_retry_limit_and_permanent_error(self):
        os.environ["AGENT_CALLBACK_URL"] = "https://example.org/secret-path"
        for code, count in ((429, 3), (503, 3), (400, 1)):
            err = HTTPError(os.environ["AGENT_CALLBACK_URL"], code, "internal", {}, None)
            with patch.object(delivery, "post", side_effect=err) as post, patch("time.sleep"):
                result = self.send("agent_webhook")
            self.assertFalse(result["ok"])
            self.assertEqual(post.call_count, count)
            self.assertNotIn("secret-path", str(result))

    def test_mime_retry_and_idempotency(self):
        os.environ.update(SMTP_HOST="smtp.test.org", SMTP_PASSWORD="sensitive",
                          SMTP_USER="sender@test.org", EMAIL_TO="fulladdress@test.org")
        with patch.object(smtplib, "SMTP_SSL") as smtp, patch.object(delivery.time, "sleep"):
            server = smtp.return_value.__enter__.return_value
            server.sendmail.side_effect = [smtplib.SMTPServerDisconnected("sensitive"), {}, {}]
            first = self.send("email")
            self.assertEqual(first["results"]["email"]["attempts"], 2)
            self.assertTrue(first["ok"])
            self.assertEqual(self.send("email")["results"]["email"]["status"], "skipped_already_delivered")
            self.assertTrue(self.send("email", force=True)["ok"])
            self.assertEqual(server.sendmail.call_count, 3)
        msg = email.message_from_string(server.sendmail.call_args.args[2])
        self.assertEqual(msg.get_content_type(), "multipart/mixed")
        both, attachment = msg.get_payload()
        self.assertEqual(both.get_content_type(), "multipart/alternative")
        plain, html = both.get_payload()
        self.assertEqual(plain.get_payload(decode=True).decode(), self.md)
        self.assertEqual(attachment.get_filename(), self.path.name)
        self.assertEqual(attachment.get_payload(decode=True), self.path.read_bytes())
        rendered = html.get_payload(decode=True).decode()
        for tag in ("table", "th", "td", "h1", "h2", "h3", "h4", "blockquote", "ol", "ul",
                    "strong", "em", "code", "a href="):
            self.assertIn("<" + tag, rendered)
        self.assertNotIn("<script>", rendered)
        for private in ("sensitive", "fulladdress"):
            self.assertNotIn(private, self.log.read_text("utf-8"))

    def test_nested_lists_preserve_numbering(self):
        html = delivery.markdown_to_html("1. 趋势甲\n   - 论文甲\n2. 趋势乙\n   - 论文乙")
        self.assertEqual(html.count("<ol>"), 1)
        self.assertEqual(html.count("<ul>"), 2)
        self.assertIn("</ul>\n</li>\n<li>趋势乙", html)

    def test_concurrent_idempotency(self):
        os.environ["EMAIL_TO"] = "a@b.org"
        with patch.object(delivery, "send_smtp") as send, ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.send, ("email", "email")))
            self.assertTrue(all(r["ok"] for r in results))
            send.assert_called_once()

    def test_preview_and_legacy_notify(self):
        with patch.object(smtplib, "SMTP_SSL") as smtp, patch.object(delivery, "post") as post:
            result = self.send("agent,email", user_email="valid@test.org", dry_run=True, preview_dir=self.root)
            self.assertTrue(result["ok"])
            self.assertIn("<table>", self.path.with_suffix(".html").read_text("utf-8"))
            for channel in ("email", "feishu"):
                self.call(notify, "--channel", channel, "--title", "测试", "--report", self.path,
                          "--dry-run", "--user-email", "valid@test.org")
            self.assertFalse(self.send("email", user_email="bad", dry_run=True)["ok"])
            smtp.assert_not_called()
            post.assert_not_called()
        self.assertFalse(self.inbox.exists())
        self.assertFalse(self.log.exists())

    def test_isolation_strict_and_missing_email(self):
        self.assertTrue(self.send("agent,email")["ok"])
        self.assertFalse(self.send("agent,email", strict=True)["ok"])
        self.assertFalse(self.send("email")["ok"])
        self.assertIn("none", self.send("email")["results"]["email"]["error"])

    def test_feishu_sign_truncate_error(self):
        os.environ.update(FEISHU_WEBHOOK_URL="https://test.org/private", FEISHU_WEBHOOK_SECRET="key")
        with patch.object(delivery, "post", return_value=b'{"code":100}') as api:
            result = self.send("feishu", markdown="测" * 25000)
            self.assertFalse(result["ok"])
            card = api.call_args.args[1]
            self.assertIn("sign", card)
            self.assertLess(len(card["card"]["elements"][0]["content"].encode()), 20000)
