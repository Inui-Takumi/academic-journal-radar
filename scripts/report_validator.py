import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import common as io
import html
import re
from urllib.parse import unquote


SECTIONS = {
    "概览": r"概览|速览|概况|总览|概述|overview|summary|at a glance",
    "趋势": r"趋势|动向|热点|trends?|directions?",
    "精读或分类": r"精读|分类|分组|解读|deep[ -]dives?|close reading|categor|highlights|paper reviews?",
    "索引表": r"索引|目录|清单|index|catalog|paper list|bibliography|table of papers",
}
NOTICE = re.compile(r"暂无(?:完整)?摘要|仅(?:有|含)?元数据|仅基于(?:论文)?标[题題]|无完整摘要|"
                    r"metadata[ -]only|title[ -]only|no (?:full )?abstract", re.I)


def validate_text(markdown, bundle):
    errors, warnings = [], []
    if not isinstance(bundle, dict) or not isinstance(bundle.get("papers"), list):
        raise ValueError("论文包缺少 papers 数组")
    papers = bundle["papers"]
    if not markdown.strip():
        errors.append("周报为空")
    text = html.unescape(re.sub(r"<!--.*?-->", "", markdown, flags=re.S))
    if not re.search(r"^#[ \t]+[^\s#]", text, re.M):
        errors.append("缺少一级标题")
    headings = "\n".join(line for line in text.splitlines()
                         if re.match(r"^\s*(?:#{2,6}\s+|\*\*)", line))
    for label, pattern in SECTIONS.items():
        if not re.search(pattern, headings, re.I):
            errors.append("缺少核心章节 " + label)

    normalized = " ".join(text.casefold().split())
    journals = sorted({p["journal"] for p in papers if p.get("journal")})
    missing_journals = [
        name for name in journals if not re.search(
            r"(?<![a-z0-9])" + re.escape(" ".join(name.casefold().split())) + r"(?![a-z0-9])",
            normalized)
    ]
    if missing_journals:
        errors.append("缺少期刊 " + "、".join(missing_journals))

    body = unquote(text)
    missing_dois, unmarked = [], []
    metadata = [p for p in papers if p.get("evidence_level") == "metadata_only"]
    blocks = re.split(r"\n(?=#{2,6}\s|\s*\|)|\n\s*\n", body)
    general = any(NOTICE.search(line) and re.search(r"所有|凡|均为|全部|all\b", line, re.I)
                  for line in body.splitlines())
    for paper in papers:
        doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "",
                     (paper.get("doi") or "").strip(), flags=re.I)
        token = re.compile(r"(?<![a-z0-9])" + re.escape(doi)
                           + r"(?![a-z0-9_/+-]|\.[a-z0-9])", re.I) if doi else None
        if token and not token.search(body):
            missing_dois.append(doi)
        if paper.get("evidence_level") == "metadata_only":
            title = (paper.get("title") or "").casefold()
            local = any(NOTICE.search(b) and ((token and token.search(b)) or
                        (title and title in b.casefold())) for b in blocks)
            if not (local or general or (len(metadata) == 1 and NOTICE.search(body))):
                unmarked.append(doi or title or paper.get("canonical_id", "未知论文"))
    if missing_dois:
        errors.append("缺少 DOI " + "、".join(missing_dois))
    if unmarked:
        errors.append("metadata_only 未声明证据边界 " + "、".join(unmarked))
    without_doi = sum(not p.get("doi") for p in papers)
    if without_doi:
        warnings.append(f"{without_doi} 篇无 DOI，请人工核对标题或 PMID")
    return dict(passed=not errors, errors=errors, warnings=warnings, missing_dois=missing_dois,
                missing_journals=missing_journals, unmarked_metadata=unmarked,
                stats=dict(new_papers_count=len(papers), journals=journals, metadata_only=len(metadata),
                           doi_count=len(papers) - without_doi, missing_dois=missing_dois))


def validate_report(report, papers):
    try:
        return validate_text(Path(report).read_text("utf-8-sig"), io.read(papers))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return dict(passed=False, errors=["周报或论文包不存在、不可读或格式错误 " + type(exc).__name__],
                    warnings=[], stats={}, missing_dois=[])


def main():
    parser = io.Parser()
    parser.add_argument("--report", required=True)
    parser.add_argument("--papers", required=True)
    args = parser.parse_args()
    result = validate_report(args.report, args.papers)
    io.emit(result)
    return int(not result["passed"])


if __name__ == "__main__":
    sys.exit(io.cli(main))
