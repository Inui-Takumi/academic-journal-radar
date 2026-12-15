"""Create private defaults once. No network, external delivery or scheduling."""
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import common as io
from scripts.manage_journals import parse_lines


def initialize():
    root = io.ROOT
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    config = root / "config"
    for folder in (config, root / "data", root / "reports"):
        folder.mkdir(mode=0o700, exist_ok=True)
    created = []
    for name in ("journals.md", "interests.md", "authors.md"):
        path = config / name
        if not path.exists():
            content = (io.CODE / "assets" / name).read_bytes()
            try:
                with path.open("xb") as stream:
                    stream.write(content)
                created.append(name)
            except FileExistsError:
                pass
    rows, errors = parse_lines((config / "journals.md").read_text("utf-8-sig").splitlines())
    enabled = sum(row["enabled"] for row in rows)
    if not enabled:
        errors.append("请在 journals.md 中启用至少一本期刊")
    return dict(home=str(root), config=str(config), reports=str(root / "reports"),
                created=created, enabled_journals=enabled, errors=errors, ready=not errors)


def main():
    io.Parser(description=__doc__).parse_args()
    result = initialize()
    io.emit(result)
    return int(not result["ready"])


if __name__ == "__main__":
    sys.exit(io.cli(main))
