"""UTF-8 JSON, atomic file replacement and cross-process serialization."""
import argparse
import json
import os
import re
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
_home = os.getenv("ACADEMIC_RADAR_HOME", "").strip()
ROOT = Path(_home).expanduser() if _home else Path.home() / ".academic-journal-radar"
if not ROOT.is_absolute():
    raise SystemExit("ACADEMIC_RADAR_HOME must be an absolute path.")
ROOT = ROOT.resolve()
if ROOT.is_relative_to(CODE):
    raise SystemExit("Choose an ACADEMIC_RADAR_HOME outside the skill directory.")
DATA = ROOT / "data"


def now():
    return datetime.now(UTC).isoformat()


def run_id(value=None):
    if value is None:
        return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:10]
    if (not re.fullmatch(r"[\w-][\w.-]{0,119}", value) or value.endswith(".")
            or value.lower() == "latest" or Path(value).is_reserved()):
        raise ValueError("无效或保留的 run_id")
    return value


def writable(path):
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def atomic(path, content):
    path = writable(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as tmp:
        try:
            tmp.write(content if isinstance(content, bytes) else content.encode("utf-8"))
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(tmp.name, path)
        finally:
            tmp.close()
            Path(tmp.name).unlink(missing_ok=True)


def save(path, obj):
    atomic(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def read(path, default=None):
    try:
        return json.loads(Path(path).read_text("utf-8-sig"))
    except FileNotFoundError:
        if default is not None:
            return default
        raise


@contextmanager
def locked(path):
    """Lock a stable sidecar, since atomic replacement changes the data inode."""
    lock = writable(Path(path).with_name("." + Path(path).name + ".lock"))
    with lock.open("a+b") as f:
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + 180
            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("等待文件锁超时")
                    time.sleep(.05)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
        yield  # closing the file releases the lock, including on exceptions


def emit(value):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(value, ensure_ascii=False, indent=2))


class Parser(argparse.ArgumentParser):
    def error(self, message):
        emit({"error": "参数错误，请使用 --help 检查命令和必填参数", "command": self.prog})
        raise SystemExit(2)


def cli(main):
    try:
        return main()
    except Exception as exc:
        # Never serialize remote exceptions, which can contain URLs or credentials.
        detail = str(exc) if type(exc) is ValueError else type(exc).__name__
        if isinstance(exc, FileNotFoundError):
            detail = f"文件不存在 {exc.filename}"
        emit({"error": detail})
        return 1
