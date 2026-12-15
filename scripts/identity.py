"""Resolve identity from trusted host inputs. Never log raw credentials."""
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from scripts import common as io


@dataclass(frozen=True)
class UserIdentity:
    email: str | None
    email_source: str
    user_id: str | None = None
    display_name: str | None = None


@dataclass(frozen=True)
class AgentTarget:
    callback_url: str | None = field(default=None, repr=False)
    callback_token: str | None = field(default=None, repr=False)
    callback_secret: str | None = field(default=None, repr=False)
    agent_id: str | None = None
    session_id: str | None = None
    inbox_dir: Path = field(default_factory=lambda: io.DATA / "agent_inbox")


def settings():
    config = io.read(io.ROOT / "config/delivery.json", {})
    custom = os.getenv("AGENT_CONTEXT_FILE")
    context = io.read(Path(custom)) if custom else io.read(io.ROOT / "config/agent_context.json", {})
    if not isinstance(config, dict) or not isinstance(context, dict):
        raise ValueError("delivery 或 agent_context 配置必须为 JSON 对象")
    return config, context


def resolve_agent_target(callback_url=None, *, config=None, context=None):
    if config is None and context is None:
        config, context = settings()
    host = (context or {}).get("agent", {})
    defaults = (config or {}).get("agent", {})

    def get(key, env):
        return os.getenv(env) or host.get(key) or defaults.get(key) or None

    directory = defaults.get("inbox_dir")
    return AgentTarget(
        callback_url or get("callback_url", "AGENT_CALLBACK_URL"),
        get("callback_token", "AGENT_CALLBACK_TOKEN"),
        get("callback_secret", "AGENT_CALLBACK_SECRET"),
        get("agent_id", "AGENT_ID"), get("session_id", "AGENT_SESSION_ID"),
        io.ROOT / directory if directory else io.DATA / "agent_inbox",
    )


ADDRESS = re.compile(
    r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*@"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", re.ASCII | re.I)


def validate_email(value, source):
    if isinstance(value, str) and not re.search(r"[\r\n]", value):
        addresses = [x.strip() for x in value.split(",")]
        if all(ADDRESS.fullmatch(a) and len(a) <= 254 and len(a.split("@")[0]) <= 64
               for a in addresses):
            return ",".join(dict.fromkeys(addresses))
    raise ValueError(f"{source} 邮箱格式非法，请逐个检查收件人")


def masked(value):
    return ",".join(a[:1] + "***@" + a.split("@")[1] for a in value.split(",")) if value else None


def sqlite_lookup(hook):
    query = hook.get("query", "").strip()
    if not re.match(r"SELECT\b", query, re.I) or not hook.get("db_path"):
        raise ValueError("sqlite_hook 需要 db_path 和只读 SELECT")
    uri = (io.ROOT / hook["db_path"]).resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            row = db.execute(query).fetchone()
            return row[0] if row else None
    except sqlite3.Error:
        raise ValueError("sqlite_hook 只读查询失败，请检查路径与单条 SELECT") from None


def resolve_user_identity(user_email=None, *, config=None, context=None):
    if config is None and context is None:
        config, context = settings()
    config = config or {}
    user = (context or {}).get("user", {})

    def result(value, source, label=None):
        return UserIdentity(validate_email(value, label or source), source,
                            user.get("id"), user.get("name"))

    if user_email is not None:
        return result(user_email, "cli")
    for var in ("AGENT_USER_EMAIL", "LOGIN_USER_EMAIL", "USER_EMAIL", "EMAIL_TO"):
        if os.getenv(var):
            return result(os.environ[var], "env", "env " + var)
    if user.get("email"):
        return result(user["email"], "agent_context")
    if hook := config.get("user_email_sqlite"):
        if email := sqlite_lookup(hook):
            return result(email, "sqlite_hook")
    if fallback := config.get("email", {}).get("default_to"):
        return result(fallback, "delivery_config")
    return UserIdentity(None, "none", user.get("id"), user.get("name"))


MISSING_EMAIL = "none 未找到邮箱，请检查 CLI、环境变量、agent_context、SQLite 和 email.default_to"
