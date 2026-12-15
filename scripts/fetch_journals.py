#!/usr/bin/env python3
"""
Academic Journal Radar — Three-project synthesis orchestrator.

Architecture:
  1. Paper Radar vendored core (`vendor/paper_radar`, MIT):
     - CrossrefFetcher + OpenAlexFetcher + PubMedFetcher (pure Python stdlib)
     - discover_journal() concurrent querying with source-failure isolation
     - group_source_records() + fuse_source_group() deterministic multi-source fusion
       with field-level provenance (`field_sources`) & fullest-abstract selection
     - ISSN check-digit validation (`normalize_issn`) & editorial noise filtering
  2. SciArgus-inspired plain-text configuration (`config/journals.md`, `interests.md`, `authors.md`):
     - Track one or multiple journals by exact ISSN (or auto-resolve plain journal names)
     - Natural-language research interests & optional tracked authors highlight
  3. Enhancement layer for weekly Agent-as-Reader digest (iDeer SKILL.md style):
     - Secondary DOI-based abstract enrichment (PubMed batch + Semantic Scholar batch)
     - Cross-week deduplication ledger (`data/seen_papers.json`)
     - Evidence-level tagging (`abstract` / `tldr_only` / `metadata_only`)

Requires only Python 3.11+ standard library (zero third-party pip packages).
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from threading import Lock
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import common as io

BASE_DIR = io.ROOT
VENDOR_DIR = io.CODE / "vendor"
if str(VENDOR_DIR) not in sys.path:
    sys.path.insert(0, str(VENDOR_DIR))

from paper_radar.fetchers.base import SourceFetcher
from paper_radar.fetchers.crossref import CrossrefFetcher
from paper_radar.fetchers.openalex import OpenAlexFetcher
from paper_radar.fetchers.pubmed import PubMedFetcher
from paper_radar.filtering import DEFAULT_EXCLUDED_TITLE_PHRASES, _normalize_text
from paper_radar.ingestion import (
    MergedPaper,
    discover_journal,
    fuse_source_group,
    group_source_records,
)
from paper_radar.models import JournalConfig, normalize_doi, normalize_issn
from paper_radar.source_models import SourceQuery, SourceRecord

DEFAULT_JOURNALS_PATH = BASE_DIR / "config" / "journals.md"
DEFAULT_AUTHORS_PATH = BASE_DIR / "config" / "authors.md"
DEFAULT_SEEN_PATH = BASE_DIR / "data" / "seen_papers.json"
DEFAULT_OUTPUT_PATH = BASE_DIR / "data" / "latest_papers.json"

USER_AGENT = "AcademicJournalRadar/2.0 (+PaperRadar-Core)"
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

EXTRA_EXCLUDED_TITLE_PHRASES = DEFAULT_EXCLUDED_TITLE_PHRASES + (
    "corrigendum",
    "erratum",
    "retracted",
    "editorial board",
    "list of reviewers",
    "acknowledgement of reviewers",
    "acknowledgment of reviewers",
    "call for papers",
    "in memoriam",
)


@dataclass(frozen=True)
class JournalEntry:
    name: str
    issns: tuple[str, ...]


def clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    return WS_RE.sub(" ", html.unescape(TAG_RE.sub(" ", raw))).strip()


def clean_title(raw: str) -> str:
    text = clean_text(raw)
    if text.startswith("-") and len(text) > 2 and text[1].isalpha():
        text = text[1:].strip()
    if text.endswith(".") and not text.endswith("..."):
        text = text[:-1].strip()
    return text


def _http_bytes(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 20.0,
) -> bytes:
    if "api.openalex.org/" in url:
        LIMITER.wait("openalex")
    elif "eutils.ncbi.nlm.nih.gov/" in url:
        LIMITER.wait("pubmed")
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = Request(url, data=data, headers=req_headers)
    with urlopen(req, timeout=timeout) as resp:
        return resp.read()



class PerSourceRateLimiter:
    """Use independent clocks at the transport boundary, including retries."""

    def __init__(self):
        self.intervals = {
            "crossref": .25,
            "pubmed": .11 if os.getenv("NCBI_API_KEY", "").strip() else .4,
            "openalex": .12 if os.getenv("OPENALEX_API_KEY", "").strip() else .6,
        }
        self.locks = {key: Lock() for key in self.intervals}
        self.last = {}

    def wait(self, source):
        with self.locks[source]:
            if source in self.last:
                remaining = self.last[source] + self.intervals[source] - time.monotonic()
                if remaining > 0:
                    time.sleep(remaining)
            self.last[source] = time.monotonic()

    def transport(self, source, request):
        def limited(*args):
            self.wait(source)
            return request(*args)
        return limited


LIMITER = PerSourceRateLimiter()


def resolve_journal_issn_via_openalex(name: str) -> tuple[str, ...]:
    params = {
        "filter": f"display_name.search:{name}",
        "per-page": "10",
        "select": "id,display_name,issn_l,issn",
    }
    key = os.getenv("OPENALEX_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    payload = json.loads(_http_bytes("https://api.openalex.org/sources?" + urlencode(params),
                                     headers=headers))
    results = payload.get("results") or []
    if not results:
        raise ValueError("OpenAlex 未找到期刊")
    src = max(results, key=lambda item: SequenceMatcher(
        None, _normalize_text(name), _normalize_text(item.get("display_name") or "")
    ).ratio())
    valid = []
    for item in [src.get("issn_l"), *(src.get("issn") or [])]:
        try:
            norm = normalize_issn(str(item))
            if norm not in valid:
                valid.append(norm)
        except ValueError:
            continue
    if not valid:
        raise ValueError("OpenAlex 最匹配期刊无有效 ISSN")
    return tuple(valid)


def resolve_cached(name):
    path = io.DATA / "resolved_journals.json"
    key = " ".join(name.casefold().split())
    row = io.read(path, {}).get(key, {})
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row["resolved_at"])
        if timedelta() <= age < timedelta(days=30) and row["issns"]:
            return tuple(normalize_issn(v) for v in row["issns"])
    except (ValueError, TypeError, KeyError):
        pass
    issns = resolve_journal_issn_via_openalex(name)
    with io.locked(path):
        cache = io.read(path, {})
        cache[key] = {"resolved_at": io.now(), "issns": list(issns)}
        io.save(path, cache)
    return issns


def parse_journal_line(line: str, resolve=True) -> JournalEntry | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if "|" in line:
        name, raw = line.split("|", 1)
        issns = tuple(normalize_issn(v) for v in re.split("[,;]", raw))
        if len(set(issns)) < len(issns):
            raise ValueError("行内 ISSN 重复")
        return JournalEntry(name.strip() or issns[0], issns)
    if re.fullmatch(r"[\dXx-]+", line) or re.fullmatch(r"\d{4}-?\d{3}.", line):
        issn = normalize_issn(line)
        return JournalEntry(issn, (issn,))
    return JournalEntry(line, resolve_cached(line) if resolve else ())


def load_journals(config_path, cli_journals, errors=None):
    lines = cli_journals or config_path.read_text("utf-8-sig").splitlines()
    entries = []
    for line in lines:
        try:
            if entry := parse_journal_line(line):
                entries.append(entry)
        except Exception as exc:
            if errors is None:
                raise
            errors.append({"journal": line.split("|")[0].strip(), "source": "config/openalex",
                           "error": str(exc) if type(exc) is ValueError else type(exc).__name__})
    return entries


def load_tracked_authors(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8-sig").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def build_paper_radar_fetchers(
    *,
    mailto: str | None,
    max_per_source: int,
) -> tuple[SourceFetcher, ...]:
    """Instantiate vendored Paper Radar source adapters."""
    from paper_radar.fetchers import crossref, openalex, pubmed

    return (
        CrossrefFetcher(
            transport=LIMITER.transport("crossref", crossref._request_json),
            mailto=mailto,
            rows=min(max_per_source, 100),
            max_items=max_per_source,
        ),
        OpenAlexFetcher.from_env(per_page=min(max_per_source, 100),
                                 transport=LIMITER.transport("openalex", openalex._request_json)),
        PubMedFetcher(
            transport=LIMITER.transport("pubmed", pubmed._request_text),
            email=mailto,
            api_key=os.environ.get("NCBI_API_KEY"),
            retmax=min(max_per_source, 200),
        ),
    )


def _is_excluded_title(title: str) -> str | None:
    norm = _normalize_text(title)
    for phrase in EXTRA_EXCLUDED_TITLE_PHRASES:
        norm_phrase = _normalize_text(phrase)
        if norm_phrase and norm_phrase in norm:
            return phrase
    return None


def _matched_tracked_authors(authors: tuple[str, ...], tracked: list[str]) -> list[str]:
    if not tracked or not authors:
        return []
    norm_authors = [_normalize_text(a) for a in authors]
    hits: list[str] = []
    for target in tracked:
        nt = _normalize_text(target)
        if not nt:
            continue
        if any(nt in na or na in nt for na in norm_authors):
            hits.append(target)
    return hits


def _merged_to_dict(
    merged: MergedPaper,
    journal_display_name: str,
    tracked_authors: list[str],
) -> dict[str, Any]:
    p = merged.paper
    title = clean_title(p.title)
    doi = normalize_doi(p.doi) or ""
    pmid = p.pmid or ""
    abstract = clean_text(p.abstract)
    if len(abstract) < 40:
        abstract = ""

    affiliations: list[str] = []
    for auth in merged.authorships:
        for inst in auth.institutions:
            if inst.name and inst.name not in affiliations:
                affiliations.append(inst.name)

    canonical_id = (
        f"doi:{doi}"
        if doi
        else f"pmid:{pmid}"
        if pmid
        else f"src:{p.source}:{p.source_id}"
        if p.source and p.source_id
        else f"title:{NON_ALNUM_RE.sub(' ', title.casefold()).strip()[:80]}"
    )

    return {
        "canonical_id": canonical_id,
        "title": title,
        "journal": journal_display_name,
        "journal_raw": p.journal or journal_display_name,
        "authors": list(p.authors),
        "affiliations": affiliations[:6],
        "matched_authors": _matched_tracked_authors(p.authors, tracked_authors),
        "published_at": p.published_at.isoformat() if p.published_at else "",
        "doi": doi,
        "pmid": pmid,
        "url": p.url or (f"https://doi.org/{doi}" if doi else ""),
        "abstract": abstract,
        "tldr": "",
        "abstract_source": merged.field_sources.get("abstract", "") if abstract else "",
        "evidence_level": "abstract" if abstract else "metadata_only",
        "sources": list(merged.sources),
        "field_sources": {k: v for k, v in merged.field_sources.items() if k != "abstract" or abstract},
    }


def _enrich_missing_abstracts(
    papers: list[dict[str, Any]],
    *,
    mailto: str | None,
) -> dict[str, int]:
    """Secondary DOI lookup via PubMed + Semantic Scholar for closed-access papers."""
    stats = {"pubmed_enriched": 0, "s2_enriched": 0}
    missing = [p for p in papers if not p["abstract"] and p["doi"]]
    if not missing:
        return stats

    common: dict[str, str] = {"tool": "academic-journal-radar"}
    if mailto:
        common["email"] = mailto
    if os.environ.get("NCBI_API_KEY"):
        common["api_key"] = os.environ["NCBI_API_KEY"]

    doi_map = {p["doi"]: p for p in missing}
    dois = list(doi_map.keys())
    for i in range(0, len(dois), 20):
        batch = dois[i : i + 20]
        term = " OR ".join(f'"{d}"[DOI]' for d in batch)
        try:
            search_url = (
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?"
                + urlencode({**common, "db": "pubmed", "term": term, "retmode": "json", "retmax": "40"})
            )
            sp = json.loads(_http_bytes(search_url).decode("utf-8", errors="replace"))
            pmids = (sp.get("esearchresult") or {}).get("idlist") or []
            if not pmids:
                continue
            fetch_url = (
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?"
                + urlencode({**common, "db": "pubmed", "id": ",".join(pmids), "retmode": "xml"})
            )
            root = ElementTree.fromstring(_http_bytes(fetch_url))
            for art in root.findall(".//PubmedArticle"):
                found_doi = ""
                for aid in art.findall(".//PubmedData/ArticleIdList/ArticleId"):
                    if (aid.attrib.get("IdType") or "").lower() == "doi":
                        found_doi = normalize_doi("".join(aid.itertext())) or ""
                        break
                target = doi_map.get(found_doi)
                if not target:
                    continue
                pmid = art.findtext(".//MedlineCitation/PMID") or art.findtext(
                    ".//ArticleId[@IdType='pubmed']")
                if pmid:
                    target["pmid"] = pmid.strip()
                    target["field_sources"]["pmid"] = "pubmed_doi_enrich"
                parts = []
                for node in art.findall(".//Article/Abstract/AbstractText"):
                    text = clean_text("".join(node.itertext()))
                    if text:
                        lbl = (node.attrib.get("Label") or "").strip()
                        parts.append(f"{lbl}: {text}" if lbl else text)
                full_abs = " ".join(parts)
                if len(full_abs) >= 40:
                    target["abstract"] = full_abs
                    target["abstract_source"] = "pubmed_doi_enrich"
                    target["evidence_level"] = "abstract"
                    target["field_sources"]["abstract"] = "pubmed_doi_enrich"
                    if "pubmed" not in target["sources"]:
                        target["sources"].append("pubmed")
                    stats["pubmed_enriched"] += 1
        except (OSError, ElementTree.ParseError, ValueError, TypeError, AttributeError):
            pass

    still_missing = [p for p in missing if not p["abstract"] and p["doi"]]
    if still_missing:
        s2_key = os.environ.get("SEMANTIC_SCHOLAR_API_KEY")
        headers = {"Content-Type": "application/json"}
        if s2_key:
            headers["x-api-key"] = s2_key
        for i in range(0, len(still_missing), 25):
            batch = still_missing[i : i + 25]
            payload = json.dumps({"ids": [f"DOI:{p['doi']}" for p in batch]}).encode("utf-8")
            try:
                raw = _http_bytes(
                    "https://api.semanticscholar.org/graph/v1/paper/batch?fields=abstract,tldr,externalIds",
                    headers=headers,
                    data=payload,
                )
                items = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(items, list):
                    for p, item in zip(batch, items):
                        if not isinstance(item, dict):
                            continue
                        ids = item.get("externalIds") or {}
                        if ids.get("PubMed") and not p.get("pmid"):
                            p["pmid"] = str(ids["PubMed"])
                            p["field_sources"]["pmid"] = "semanticscholar_enrich"
                        abs_text = clean_text(item.get("abstract"))
                        tldr_obj = item.get("tldr")
                        tldr_text = clean_text(tldr_obj.get("text")) if isinstance(tldr_obj, dict) else ""
                        if len(abs_text) >= 40:
                            if "semanticscholar" not in p["sources"]:
                                p["sources"].append("semanticscholar")
                            p["abstract"] = abs_text
                            p["abstract_source"] = "semanticscholar_enrich"
                            p["evidence_level"] = "abstract"
                            p["field_sources"]["abstract"] = "semanticscholar_enrich"
                            stats["s2_enriched"] += 1
                        elif tldr_text:
                            if "semanticscholar" not in p["sources"]:
                                p["sources"].append("semanticscholar")
                            p["field_sources"]["tldr"] = "semanticscholar_enrich"
                            p["tldr"] = tldr_text
                            p["evidence_level"] = "tldr_only"
                            stats["s2_enriched"] += 1
            except (OSError, ValueError, TypeError, AttributeError):
                continue
    return stats



def load_seen(path):
    seen = io.read(path, {})
    if not isinstance(seen, dict):
        raise ValueError("台账格式错误，已停止写入")
    return seen


def mark_seen(path, papers):
    with io.locked(path):
        seen = load_seen(path)
        count = len(seen)
        for p in papers:
            seen.setdefault(p["canonical_id"], {
                "title": p["title"][:120], "journal": p["journal"], "first_seen": io.now()[:10],
            })
        if len(seen) > count:
            io.save(path, seen)
        return len(seen) - count


def stage(output, run_id, interests_path=None):
    directory = io.DATA / "runs" / io.run_id(run_id)
    meta = output["meta"]
    meta.update(run_id=run_id, marked_seen=False)
    groups = {j["name"]: [] for j in meta["journals"]}
    for paper in output["papers"]:
        groups.setdefault(paper["journal"], []).append(paper)
    interests = interests_path or io.ROOT / "config/interests.md"
    packet = {
        "run_id": run_id, "journals": meta["journals"],
        "window": [meta["window_since"], meta["window_until"]],
        "interests": interests.read_text("utf-8-sig") if interests.exists() else "",
        "authors": meta.get("tracked_authors", []),
        "evidence_stats": {k: meta.get(k, 0) for k in
                           ("with_full_abstract", "with_tldr_only", "metadata_only")},
        "per_journal_stats": meta.get("per_journal_stats", {}),
        "papers_by_journal": groups,
    }
    try:
        io.writable(directory).mkdir()
    except FileExistsError:
        raise ValueError("run_id 已存在，请使用 status 恢复或选择新 ID") from None
    io.save(directory / "papers.json", output)
    io.atomic(directory / "agent_input.json", json.dumps(packet, ensure_ascii=False, separators=(",", ":")))
    return directory


def _discover(entry, fetchers, since, today, limit, authors):
    records, papers, errors, stats = [], [], [], {}

    def failure(source, issn, error):
        errors.append(dict(journal=entry.name, issn=issn, source=source, error=error))

    for issn in entry.issns:
        try:
            query = SourceQuery(JournalConfig(entry.name, issn), since, today, limit)
            for outcome in discover_journal(fetchers, query).results:
                key = f"{entry.name} ({issn}) :: {outcome.source_name}"
                if outcome.error:
                    # Vendor messages may contain contact addresses or query credentials.
                    status = re.search(r"\b[45]\d\d\b|rate limit|timeout", outcome.error, re.I)
                    detail = status.group() if status else "source request failed"
                    stats[key] = dict(fetched=0, status="error", error=detail)
                    failure(outcome.source_name, issn, detail)
                else:
                    stats[key] = dict(fetched=len(outcome.records), status="ok")
                    records.extend(outcome.records)
        except Exception as exc:
            failure("discovery", issn, type(exc).__name__)
    try:
        for group in group_source_records(tuple(records)):
            papers.append(_merged_to_dict(fuse_source_group(group), entry.name, authors))
    except Exception as exc:
        failure("fusion", "", type(exc).__name__)
    return papers, errors, stats


def run_fetch(args: argparse.Namespace) -> dict[str, Any]:
    errors = []
    journals = load_journals(Path(args.config), args.journal, errors)
    if not journals:
        raise ValueError("没有可用期刊，请检查清单和名称解析 " + str(errors))
    if args.max_per_source < 1:
        raise ValueError("max-per-source 必须为正数")
    staging = getattr(args, "stage_only", False)
    rid = io.run_id(getattr(args, "run_id", None))
    tracked_authors = load_tracked_authors(Path(args.authors_config))

    today = date.today()
    since = today - timedelta(days=max(args.days, 1) - 1)
    mailto = args.mailto or os.environ.get("CROSSREF_MAILTO") or os.environ.get("NCBI_EMAIL")
    fetchers = build_paper_radar_fetchers(mailto=mailto, max_per_source=args.max_per_source)

    source_stats, all_papers = {}, []
    per_journal = {name: dict(raw_records=0, unique_papers=0, new_papers=0,
                              with_full_abstract=0, errors=[])
                   for name in [j.name for j in journals] + [e["journal"] for e in errors]}
    with ThreadPoolExecutor(max_workers=min(5, len(journals))) as pool:
        jobs = [pool.submit(_discover, j, fetchers, since, today, args.max_per_source,
                            tracked_authors) for j in journals]
        for j, job in zip(journals, jobs):
            papers, failures, stats = job.result()
            all_papers.extend(papers)
            source_stats.update(stats)
            errors.extend(failures)
            per_journal[j.name]["raw_records"] += sum(s["fetched"] for s in stats.values())
    for error in errors:
        per_journal[error["journal"]]["errors"].append(error)
    raw_records_total = sum(s["raw_records"] for s in per_journal.values())

    # Global deduplication across journals (in case two entries overlap)
    deduped_by_id: dict[str, dict[str, Any]] = {}
    for p in all_papers:
        cid = p["canonical_id"]
        if cid not in deduped_by_id or len(p["abstract"]) > len(deduped_by_id[cid]["abstract"]):
            deduped_by_id[cid] = p
    fused = list(deduped_by_id.values())

    # Filter editorial/correction noise using Paper Radar phrases + extensions
    noise_filtered = 0
    if not args.include_editorial:
        kept: list[dict[str, Any]] = []
        for p in fused:
            if _is_excluded_title(p["title"]):
                noise_filtered += 1
            else:
                kept.append(p)
        fused = kept

    for p in fused:
        per_journal[p["journal"]]["unique_papers"] += 1

    # Cross-week deduplication
    seen_path = Path(args.seen_file)
    seen = load_seen(seen_path)
    skipped_seen = 0
    if not args.ignore_seen:
        fresh: list[dict[str, Any]] = []
        for p in fused:
            if p["canonical_id"] in seen:
                skipped_seen += 1
            else:
                fresh.append(p)
        fused = fresh

    # Secondary DOI abstract enrichment for remaining closed-access papers
    enrich_stats = {"pubmed_enriched": 0, "s2_enriched": 0}
    if not args.skip_enrich:
        enrich_stats = _enrich_missing_abstracts(fused, mailto=mailto)

    fused.sort(
        key=lambda p: (
            1 if p["matched_authors"] else 0,
            1 if p["evidence_level"] == "abstract" else 0,
            p["published_at"],
            p["title"],
        ),
        reverse=True,
    )

    for p in fused:
        stats = per_journal[p["journal"]]
        stats["new_papers"] += 1
        stats["with_full_abstract"] += int(p["evidence_level"] == "abstract")
    with_abs = sum(1 for p in fused if p["evidence_level"] == "abstract")
    with_tldr = sum(1 for p in fused if p["evidence_level"] == "tldr_only")

    output = {
        "meta": {
            "engine": "paper-radar-vendored-core (Crossref + OpenAlex + PubMed)",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "window_since": since.isoformat(),
            "window_until": today.isoformat(),
            "days": args.days,
            "journals": [{"name": j.name, "issns": list(j.issns)} for j in journals],
            "tracked_authors": tracked_authors,
            "raw_records_total": raw_records_total,
            "unique_after_fusion": len(fused) + skipped_seen,
            "noise_filtered": noise_filtered,
            "skipped_already_seen": skipped_seen,
            "new_papers_count": len(fused),
            "with_full_abstract": with_abs,
            "with_tldr_only": with_tldr,
            "metadata_only": len(fused) - with_abs - with_tldr,
            "enrichment": enrich_stats,
            "marked_seen": not (args.no_mark_seen or staging),
            "run_id": rid,
            "per_journal_stats": per_journal,
            "source_stats": source_stats,
            "errors": errors,
        },
        "papers": fused,
    }

    if staging:
        stage(output, rid)
        latest = io.DATA / "latest_papers.json"
        if Path(args.output).resolve() != latest.resolve():
            io.save(latest, output)
    io.save(args.output, output)
    if output["meta"]["marked_seen"] and fused:
        mark_seen(seen_path, fused)
    return output


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Fetch and fuse recent journal papers using vendored Paper Radar core + SciArgus config."
    )
    p.add_argument("--config", default=str(DEFAULT_JOURNALS_PATH), help="Path to config/journals.md.")
    p.add_argument("--authors-config", default=str(DEFAULT_AUTHORS_PATH), help="Path to config/authors.md.")
    p.add_argument(
        "--journal",
        action="append",
        help='Override config with journal spec, e.g. "Accident Analysis & Prevention|0001-4575"',
    )
    p.add_argument("--days", type=int, default=7, help="Lookback window in days (default: 7).")
    p.add_argument("--max-per-source", type=int, default=100, help="Max records per ISSN per source.")
    p.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH), help="Output JSON path.")
    p.add_argument("--seen-file", default=str(DEFAULT_SEEN_PATH), help="Cross-week seen ledger path.")
    p.add_argument("--no-mark-seen", action="store_true", help="Do not update seen_papers.json.")
    p.add_argument("--ignore-seen", action="store_true", help="Include previously seen papers.")
    p.add_argument("--include-editorial", action="store_true", help="Keep corrections/errata/editorials.")
    p.add_argument("--skip-enrich", action="store_true", help="Skip secondary DOI abstract enrichment.")
    p.add_argument("--mailto", default=None, help="Contact email for Crossref/PubMed polite pool.")
    p.add_argument("--stage-only", action="store_true")
    p.add_argument("--run-id")
    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    result = run_fetch(args)
    meta = result["meta"]
    summary = {
        "run_id": meta["run_id"],
        "per_journal_stats": meta["per_journal_stats"],
        "engine": meta["engine"],
        "window": f"{meta['window_since']} ~ {meta['window_until']}",
        "journals": [j["name"] for j in meta["journals"]],
        "raw_records_total": meta["raw_records_total"],
        "new_papers_count": meta["new_papers_count"],
        "with_full_abstract": meta["with_full_abstract"],
        "with_tldr_only": meta["with_tldr_only"],
        "metadata_only": meta["metadata_only"],
        "noise_filtered": meta["noise_filtered"],
        "skipped_already_seen": meta["skipped_already_seen"],
        "enrichment": meta["enrichment"],
        "source_stats": meta["source_stats"],
        "errors": meta["errors"],
        "output_file": str(Path(args.output).resolve()),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(io.cli(main))
