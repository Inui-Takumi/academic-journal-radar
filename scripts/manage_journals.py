import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import common as io
import re
from scripts.fetch_journals import (DEFAULT_JOURNALS_PATH, normalize_issn,
                                    parse_journal_line, resolve_cached)


def key(name):
    return " ".join(name.casefold().split())


def parse_lines(lines):
    rows, errors = [], []
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        disabled = line.startswith("#")
        if disabled:
            line = line[1:].strip()
            # Ordinary prose is never edited. Mark disabled name-only entries explicitly.
            if line.startswith("[journal] "):
                line = line[10:].strip()
            elif not re.fullmatch(r"(?:[^|#]+\|\s*)?[\dXx,; \t-]+", line):
                continue
        try:
            if line.startswith("|"):
                raise ValueError("缺少期刊名")
            item = parse_journal_line(line, resolve=False)
            if not item:
                continue
            row = dict(line=number, name=item.name, issns=list(item.issns), enabled=not disabled)
            if not disabled and any(r["enabled"] and matches(r, item.name, item.issns) for r in rows):
                errors.append(f"第 {number} 行期刊名或 ISSN 重复")
            rows.append(row)
        except ValueError as exc:
            if not disabled:
                errors.append(f"第 {number} 行 {exc}")
            elif "|" in line:
                name, ids = line.split("|")
                rows.append(dict(line=number, name=name.strip(), enabled=False,
                                 issns=[v.strip() for v in re.split("[,;]", ids)], error=str(exc)))
    return rows, errors


def matches(row, name, ids):
    return key(row["name"]) == key(name) or bool(set(row["issns"]).intersection(ids))


def edit(lines, rows, command, value, issn=None):
    value = value.strip()
    if not value or value.startswith("#") or any(c in value for c in "|\r\n"):
        raise ValueError("期刊名或标识无效")
    # Unmarked, commented names are indistinguishable from prose unless the
    # caller explicitly names the entire line. Never infer names from notes.
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if (line.startswith("#") and key(line[1:]) == key(value)
                and not any(row["line"] == number for row in rows)):
            rows.append(dict(line=number, name=value, issns=[], enabled=False))
    ids = ()
    if command == "add":
        if issn is not None:
            if "\n" in issn or "\r" in issn:
                raise ValueError("ISSN 必须在同一行")
            ids = parse_journal_line(value + "|" + issn).issns
        elif not any(matches(row, value, ()) for row in rows):
            ids = resolve_cached(value)[:1]
    else:
        try:
            ids = (normalize_issn(value),)
        except ValueError:
            pass
    found = [row for row in rows if matches(row, value, ids)]
    if len(found) > 1:
        raise ValueError("匹配多条记录，请按唯一名称操作")
    if not found:
        if command != "add":
            raise ValueError("未找到目标期刊")
        newline = "\r\n" if any(x.endswith("\r\n") for x in lines) else "\n"
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += newline
        lines.append(value + " | " + ", ".join(ids) + newline)
        return
    row = found[0]
    index = row["line"] - 1
    if command == "remove":
        del lines[index]
    elif command == "disable" and row["enabled"]:
        prefix = "# " if row["issns"] else "# [journal] "
        lines[index] = re.sub(r"^([ \t]*)", r"\1" + prefix, lines[index], count=1)
    elif command in ("add", "enable") and not row["enabled"]:
        lines[index] = re.sub(r"^([ \t]*)#[ \t]*(?:\[journal\] )?", r"\1", lines[index])
        if command == "add" and ids and not row["issns"]:
            lines[index] = lines[index].replace(value, value + " | " + ", ".join(ids), 1)
    elif command == "add":
        raise ValueError("期刊名或 ISSN 已启用")


def main():
    parser = io.Parser()
    commands = parser.add_subparsers(dest="command", required=True)
    for cmd in ("list", "validate", "add", "enable", "disable", "remove"):
        sub = commands.add_parser(cmd)
        sub.add_argument("--config", type=Path, default=DEFAULT_JOURNALS_PATH)
        if cmd == "add":
            sub.add_argument("--name", required=True)
            sub.add_argument("--issn")
        elif cmd == "list":
            sub.add_argument("--json", action="store_true")
        elif cmd != "validate":
            sub.add_argument("name")
    args = parser.parse_args()
    path = args.config
    if args.command in ("list", "validate"):
        rows, errors = parse_lines(path.read_text("utf-8-sig").splitlines())
        if args.command == "validate":
            io.emit({"passed": not errors, "errors": errors})
            return int(bool(errors))
        if args.json:
            io.emit(rows)
        else:
            for row in rows:
                print("+" if row["enabled"] else "-", row["name"], ", ".join(row["issns"]))
            for error in errors:
                print(error)
        return 0

    with io.locked(path):
        raw = path.read_bytes() if path.exists() else b""
        lines = raw.decode("utf-8-sig").splitlines(keepends=True)
        rows, _ = parse_lines(lines)
        edit(lines, rows, args.command, args.name, getattr(args, "issn", None))
        rows, errors = parse_lines(lines)
        if errors:
            raise ValueError("；".join(errors))
        io.atomic(path, ("\ufeff" if raw.startswith(b"\xef\xbb\xbf") else "") + "".join(lines))
    io.emit(rows)
    return 0


if __name__ == "__main__":
    sys.exit(io.cli(main))
