import threading
from datetime import datetime, UTC, timedelta
from unittest.mock import patch

from scripts import common as io, fetch_journals as fetch, orchestrator as orch
from paper_radar.source_models import FetchPage, SourceRecord, ExternalIdentifier
from tests import OfflineCase


class Adapter:
    def __init__(self, source, barrier=None):
        self.source_name = source
        self.barrier = barrier

    def fetch_page(self, query, cursor=None):
        if self.barrier:
            self.barrier.wait(4)
        if self.source_name == "openalex":
            raise RuntimeError("429 api_key=NEVER_PRINT")
        name = query.journal.name
        records = tuple(SourceRecord(
            source=self.source_name, source_id=name + title, title=title,
            identifiers=(ExternalIdentifier("doi", "10.1234/" + name + suffix),),
            abstract="A" * (50 if self.source_name == "crossref" else 100),
        ) for suffix, title in [("", "Original"), ("-noise", "Correction to original")])
        return FetchPage(records, raw_count=2)


class Transactions(OfflineCase):
    def setUp(self):
        super().setUp()
        self.ledger = self.data / "seen_papers.json"
        self.report = self.root / "周报.md"
        self.report.write_text("# H\n## 概览\nAlpha Beta\n## 趋势\n## 精读\n## 索引表\n"
                               "10.1234/alpha 10.1234/beta\n", "utf-8")
        adapters = (Adapter("crossref", threading.Barrier(2)), Adapter("openalex"), Adapter("pubmed"))
        self.enterContext(patch.object(fetch, "build_paper_radar_fetchers", return_value=adapters))
        self.enterContext(patch.object(fetch, "_http_bytes", side_effect=AssertionError("network")))

    def prepare(self, rid="try1", code=0):
        return self.call(orch, "prepare", "--run-id", rid, "--journal", "Alpha|0001-4575",
                         "--journal", "Beta|0925-7535", code=code)

    def step(self, command, *args, code=0):
        return self.call(orch, command, "--run-id", "try1", *args, code=code)

    def test_parallel_staging_commit_and_dedup(self):
        summary = self.prepare()
        self.assertEqual(summary["new_papers_count"], 2)
        for row in summary["per_journal_stats"].values():
            self.assertEqual(row["raw_records"], 4)
            self.assertEqual(row["unique_papers"], 1)
            self.assertEqual(row["new_papers"], 1)
            self.assertEqual(row["with_full_abstract"], 1)
            self.assertEqual(row["errors"][0]["source"], "openalex")
        self.assertNotIn("NEVER_PRINT", str(summary))
        packet = io.read(summary["agent_input_path"])
        self.assertEqual(len(packet["papers_by_journal"]), 2)
        self.assertTrue(packet["interests"])
        latest = io.read(self.data / "latest_papers.json")
        self.assertEqual(latest["meta"]["noise_filtered"], 2)
        self.assertEqual(len(latest["papers"][0]["abstract"]), 100)
        self.assertFalse(self.ledger.exists())
        self.prepare(code=1)
        self.step("commit", code=1)
        self.step("deliver", "--report", self.report, code=1)
        self.step("validate-report", "--report", self.report)
        self.step("commit", code=1)
        self.assertFalse(self.ledger.exists())
        self.step("deliver", "--report", self.report, "--dry-run", "--user-email", "x@a.org")
        self.step("commit", code=1)
        self.assertFalse(self.ledger.exists())
        self.step("deliver", "--report", self.report, "--channels", "agent")
        self.assertEqual(self.step("commit")["added_to_ledger"], 2)
        self.assertTrue(self.step("commit")["committed"])
        self.assertEqual(set(io.read(self.ledger)), {"doi:10.1234/alpha", "doi:10.1234/beta"})
        self.assertEqual(self.prepare("try2")["new_papers_count"], 0)
        self.assertEqual(self.call(orch, "status")["run_id"], "try2")
        self.assertEqual(len(self.call(orch, "history", "--limit", "1")["runs"]), 1)

    def test_stale_validation_and_invalid_id(self):
        self.prepare("../bad", code=1)
        self.prepare()
        self.step("validate-report", "--report", self.report)
        self.report.write_text("# changed", "utf-8")
        self.step("deliver", "--report", self.report, code=1)
        self.step("commit", code=1)
        self.assertFalse(self.step("validate-report", "--report", self.report, code=1)["passed"])
        self.assertFalse(self.ledger.exists())

    def test_demo_is_preview_only(self):
        result = self.call(orch, "prepare", "--from-papers", io.CODE / "assets/demo-papers.json",
                           "--run-id", "try1")
        self.assertEqual(result["new_papers_count"], 1)
        self.assertTrue(result["suggested_report_path"].endswith("demo-try1.md"))
        self.report.write_text("# 模拟演示\n## 本期概览\nDemo Journal (模拟期刊)\n"
                               "## 核心趋势\n单篇证据不足。\n## 分类精读\n模拟过街等待时间比较。\n"
                               "## 完整新文索引表\nhttps://example.org/demo/001", "utf-8")
        self.step("validate-report", "--report", self.report)
        self.step("deliver", "--report", self.report, code=1)
        self.step("commit", "--force", code=1)
        self.assertFalse(self.ledger.exists())

    def test_failures_and_force_commit(self):
        self.prepare()
        self.step("validate-report", "--report", self.report)
        self.step("deliver", "--report", self.report, "--channels", "agent,email", "--strict", code=1)
        self.step("commit", code=1)
        self.assertTrue(self.step("commit", "--force")["forced"])

    def test_legacy_and_stage_only(self):
        self.enterContext(patch.object(fetch, "DEFAULT_OUTPUT_PATH", self.data / "latest_papers.json"))
        base = ["--output", self.data / "out.json", "--seen-file", self.ledger,
                "--journal", "Alpha|0001-4575", "--journal", "Beta|0925-7535",
                "--journal", "Broken|0001-4576"]
        self.call(fetch, *base, "--stage-only", "--run-id", "staged")
        self.assertTrue((self.data / "runs/staged/agent_input.json").exists())
        self.call(fetch, *base, "--no-mark-seen")
        self.assertFalse(self.ledger.exists())
        result = self.call(fetch, *base)
        self.assertTrue(result["per_journal_stats"]["Broken"]["errors"])
        self.assertEqual(len(io.read(self.ledger)), 2)
        self.assertEqual(self.call(fetch, *base, "--ignore-seen", "--include-editorial",
                                   "--no-mark-seen")["new_papers_count"], 4)

    def test_cache_expiry(self):
        with patch.object(fetch, "resolve_journal_issn_via_openalex", return_value=("0001-4575",)) as api:
            fetch.resolve_cached("Alpha")
            path = self.data / "resolved_journals.json"
            cache = io.read(path)
            for days, expected in ((29, 1), (30, 2)):
                cache["alpha"]["resolved_at"] = (datetime.now(UTC) - timedelta(days=days)).isoformat()
                io.save(path, cache)
                fetch.parse_journal_line("ALPHA")
                self.assertEqual(api.call_count, expected)

    def test_corrupt_ledger_fails_closed(self):
        self.ledger.write_bytes(b"not json")
        self.prepare(code=1)
        self.assertEqual(self.ledger.read_bytes(), b"not json")

    def test_prepared_bundle_is_immutable(self):
        self.prepare()
        self.step("validate-report", "--report", self.report)
        path = self.data / "runs/try1/papers.json"
        io.save(path, {"papers": []})
        self.step("deliver", "--report", self.report, code=1)
        self.step("commit", "--force", code=1)
        self.assertFalse(self.ledger.exists())

    def test_doi_enrichment(self):
        papers = [dict(doi="10.1/" + i, abstract="", sources=[], field_sources={}) for i in "abc"]
        xml = ("<root><PubmedArticle><MedlineCitation><PMID>123</PMID><Article><Abstract>"
               "<AbstractText>" + "p"*80 + "</AbstractText></Abstract></Article></MedlineCitation>"
               '<PubmedData><ArticleIdList><ArticleId IdType="doi">10.1/a</ArticleId>'
               "</ArticleIdList></PubmedData></PubmedArticle></root>")
        with patch.object(fetch, "_http_bytes", side_effect=[
            b'{"esearchresult":{"idlist":["123"]}}', xml.encode(),
            b'[{"abstract":"A complete detailed abstract containing at least forty characters",'
            b'"externalIds":{"PubMed":"998"}},{"tldr":{"text":"Short"}}]']):
            stats = fetch._enrich_missing_abstracts(papers, mailto=None)
        self.assertEqual(stats, {"pubmed_enriched": 1, "s2_enriched": 2})
        self.assertEqual(papers[0]["pmid"], "123")
        self.assertEqual(papers[1]["pmid"], "998")
        self.assertEqual(papers[0]["field_sources"]["abstract"], "pubmed_doi_enrich")
        self.assertEqual(papers[1]["field_sources"]["abstract"], "semanticscholar_enrich")
        self.assertEqual(papers[2]["evidence_level"], "tldr_only")

    def test_rate_intervals(self):
        limiter = fetch.PerSourceRateLimiter()
        with patch("time.monotonic", return_value=0), patch("time.sleep") as sleep:
            for source in ("crossref", "openalex", "pubmed"):
                limiter.wait(source)
                limiter.wait(source)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [.25, .6, .4])
