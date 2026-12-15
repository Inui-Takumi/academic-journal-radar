from scripts import report_validator as validator, common as io
from tests import OfflineCase

REPORT = """# 学术周报
## 本期概览
Alpha 与 Beta
## 核心趋势
## 分类精读
## 全部索引表
[DOI](https://doi.org/10.1234/A)
10.1234/b  暂无完整摘要
"""
BUNDLE = {"papers": [
    dict(journal="Alpha", doi="10.1234/a", evidence_level="abstract"),
    dict(journal="Beta", doi="10.1234/b", evidence_level="metadata_only")]}


class Validator(OfflineCase):
    def check(self, text):
        return validator.validate_text(text, BUNDLE)

    def test_pass_bilingual(self):
        self.assertTrue(self.check(REPORT)["passed"])
        self.assertTrue(self.check("# H\n## Overview\n## Trends\n## Deep Dive\n## Index\n"
                                   "Alpha Beta 10.1234/a 10.1234/b metadata only")["passed"])

    def test_missing_and_prefix_doi(self):
        for wrong in ("", "10.1234/abc", "10.1234/a.1"):
            result = self.check(REPORT.replace("10.1234/A", wrong))
            self.assertFalse(result["passed"])
            self.assertEqual(result["missing_dois"], ["10.1234/a"])

    def test_missing_journal(self):
        result = self.check(REPORT.replace("Beta", ""))
        self.assertEqual(result["missing_journals"], ["Beta"])
        self.assertFalse(result["passed"])

    def test_metadata_boundary(self):
        self.assertFalse(self.check(REPORT.replace("暂无完整摘要", "研究证明"))["passed"])
        self.assertTrue(self.check(REPORT.replace("暂无完整摘要", "仅基于标题"))["passed"])

    def test_missing_sections(self):
        for part in ("# 学术周报", "本期概览", "核心趋势", "分类精读", "全部索引表"):
            self.assertFalse(self.check(REPORT.replace(part, ""))["passed"])

    def test_cli_empty_invalid_missing(self):
        path = self.root / "周报.md"
        papers = self.data / "papers.json"
        io.save(papers, BUNDLE)
        for body in (None, "", "# 周报"):
            if body is not None:
                path.write_text(body, "utf-8")
            result = self.call(validator, "--report", path, "--papers", papers, code=1)
            self.assertFalse(result["passed"])
