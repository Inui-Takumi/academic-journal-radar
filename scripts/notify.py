"""Standalone v1 CLI using the v2 delivery engine."""
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import common as io

import hashlib
from scripts import delivery, report_validator


def main():
    parser = io.Parser(description="发送 Markdown 周报或离线预览")
    parser.add_argument("--report", required=True, type=Path)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--channel", dest="channels", choices=sorted(delivery.CHANNELS))
    group.add_argument("--channels")
    parser.add_argument("--title")
    parser.add_argument("--run-id")
    parser.add_argument("--papers", type=Path)
    delivery.options(parser)
    params = vars(parser.parse_args())
    raw = params["report"].read_bytes()
    if not params["run_id"]:
        params["run_id"] = "notify-" + hashlib.sha256(raw).hexdigest()[:20]
    path = params.pop("papers")
    bundle = io.read(path) if path else {}
    if path:
        validation = report_validator.validate_text(raw.decode("utf-8-sig"), bundle)
        if not validation["passed"]:
            io.emit(validation)
            return 1
    result = delivery.deliver(**params, bundle=bundle,
                              markdown=raw.decode("utf-8"))
    io.emit(result)
    return int(not result["ok"])


if __name__ == "__main__":
    sys.exit(io.cli(main))
