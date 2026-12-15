"""Small, escaping Markdown renderer for weekly digests."""
import html
import re
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

CSS = """
body{margin:0;padding:24px;background:#eff4f8;color:#20344c;font:16px/1.7 Arial,'Microsoft YaHei',sans-serif}
main{max-width:930px;margin:auto;border-top:6px solid #14796f;border-radius:12px;background:white;padding:32px}
h1,h2,h3,h4{line-height:1.4;color:#113653}h1{font-size:26px}h2{font-size:21px;margin-top:32px}
h3{color:#137168}h4{margin-bottom:8px}p,li{margin:7px 0}a{color:#076c96}
blockquote{border-left:4px solid #259388;padding:10px 14px;background:#edf9f6;margin:10px 0}
code{border-radius:4px;padding:2px 5px;background:#e9f1f7}
div{overflow-x:auto}table{width:100%;border-collapse:collapse;font-size:14px}
td,th{padding:9px;text-align:left;border:1px solid #d9e5ee;vertical-align:top;overflow-wrap:anywhere}
th{background:#153f5b;color:white}tr:nth-child(even){background:#f5f9fb}
hr{border:none;border-top:1px solid #d9e5ee;margin:26px 0}
@media(max-width:620px){body{padding:4px}main{padding:14px}h1{font-size:21px}td,th{padding:5px}table{min-width:480px}}
"""
INLINE = re.compile(r"`([^`]+)`|\[([^\]]+)\]\((https?://(?:[^()\s]|\([^()\s]*\))+)\)"
                    r"|\*\*(.+?)\*\*|\*([^*]+)\*|(?<!\w)_([^_]+)_(?!\w)")


def inline(text):
    def render(m):
        code, label, link, strong, italic, underscore = m.groups()
        if code:
            return f"<code>{code}</code>"
        if link:
            return f'<a href="{link}">{label}</a>'
        if strong:
            return f"<strong>{strong}</strong>"
        return f"<em>{italic or underscore}</em>"
    return INLINE.sub(render, html.escape(text))


def cells(line):
    return [v.strip().replace(r"\|", "|") for v in re.split(r"(?<!\\)\|", line.strip("|"))]


def table_row(line, tag):
    return "<tr>" + "".join(f"<{tag}>{inline(v)}</{tag}>" for v in cells(line)) + "</tr>"


def markdown_to_html(markdown):
    raw_lines = markdown.removeprefix("\ufeff").expandtabs(4).splitlines()
    lines = [line.strip() for line in raw_lines]
    out = []
    i = 0
    lists = []
    while i < len(lines):
        line = lines[i]
        indent = len(raw_lines[i]) - len(raw_lines[i].lstrip())
        i += 1
        item = re.match(r"([-*+]|\d+[.)])\s+(.+)", line)
        kind = ("ol" if item[1][0].isdigit() else "ul") if item else None
        while lists and (not item or lists[-1][0] > indent or
                         (lists[-1][0] == indent and lists[-1][1] != kind)):
            out.append(f"</li></{lists.pop()[1]}>")
        if not line:
            continue
        if item:
            if lists and lists[-1][0] == indent:
                out.append("</li>")
            else:
                lists.append((indent, kind))
                out.append(f"<{kind}>")
            out.append(f"<li>{inline(item[2])}")
        elif ("|" in line and i < len(lines) and "|" in lines[i] and
              all(re.fullmatch(r":?-{3,}:?", v) for v in cells(lines[i]))):
            out.append("<div><table><thead>" + table_row(line, "th") + "</thead><tbody>")
            i += 1
            while i < len(lines) and "|" in lines[i]:
                out.append(table_row(lines[i], "td"))
                i += 1
            out.append("</tbody></table></div>")
        elif head := re.match(r"^(#{1,4})\s+(.+)", line):
            level = len(head[1])
            out.append(f"<h{level}>{inline(head[2])}</h{level}>")
        elif line.startswith(">"):
            out.append(f"<blockquote>{inline(line[1:].strip())}</blockquote>")
        elif line == "---":
            out.append("<hr>")
        else:
            out.append(f"<p>{inline(line)}</p>")
    while lists:
        out.append(f"</li></{lists.pop()[1]}>")
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<style>{CSS}</style></head><body><main>' + "\n".join(out) + "</main></body></html>")


def build_email(title, markdown, filename, sender, recipients):
    message = MIMEMultipart("mixed")
    message["Subject"] = title
    message["To"] = recipients
    if sender:
        message["From"] = sender
    body = MIMEMultipart("alternative")
    body.attach(MIMEText(markdown, "plain", "utf-8"))
    body.attach(MIMEText(markdown_to_html(markdown), "html", "utf-8"))
    message.attach(body)
    attachment = MIMEText(markdown, "markdown", "utf-8")
    attachment.add_header("Content-Disposition", "attachment", filename=filename)
    message.attach(attachment)
    return message
