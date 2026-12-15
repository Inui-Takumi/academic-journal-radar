import json
from unittest.mock import patch
from scripts import fetch_journals as fetch, manage_journals as manage
from tests import OfflineCase


class Management(OfflineCase):
    def setUp(self):
        super().setUp()
        self.path = self.root / "中文清单.md"
        self.comment = "\ufeff# 手写说明 | 值\r\n# keep this note\r\n\r\n"
        self.path.write_bytes((self.comment + "# Safety Science | 0925-7535, 1879-1042\r\n").encode())

    def cli(self, *args, code=0):
        return self.call(manage, *args, "--config", self.path, code=code)

    def test_management_roundtrip(self):
        self.assertFalse(self.cli("list", "--json")[0]["enabled"])
        self.assertTrue(self.cli("add", "--name", "Safety Science")[0]["enabled"])
        self.assertFalse(self.cli("disable", "18791042")[0]["enabled"])
        self.assertTrue(self.cli("enable", "SAFETY SCIENCE")[0]["enabled"])
        self.cli("add", "--name", "AAP", "--issn", "0001-4575")
        self.assertTrue(self.cli("validate")["passed"])
        self.cli("remove", "AAP")
        self.cli("remove", "0925-7535")
        self.assertEqual(self.path.read_bytes(), self.comment.encode())

    def test_invalid_duplicate_and_no_mutations(self):
        self.cli("enable", "Safety Science")
        original = self.path.read_bytes()
        for name, issn in [("Another", "09257535"), ("Safety Science", "0001-4575"),
                           ("Bad", "0001-4576"), ("Bad", "0001-4575,")]:
            self.cli("add", "--name", name, "--issn", issn, code=1)
        self.assertEqual(original, self.path.read_bytes())
        self.path.write_text("A | 0001-4575\nB | 00014575\nC | 0001-4576\n", "utf-8")
        self.assertEqual(len(self.cli("validate", code=1)["errors"]), 2)

    def test_openalex_best_match_cached(self):
        results = [{"display_name": "Different", "issn_l": "0925-7535"},
                   {"display_name": "AAP", "issn_l": "0001-4575", "issn": ["0001-4575"]}]
        with patch.object(fetch, "_http_bytes", return_value=json.dumps({"results": results}).encode()) as api:
            self.assertEqual(self.cli("add", "--name", "AAP")[-1]["issns"], ["0001-4575"])
            self.assertEqual(fetch.parse_journal_line("aap").issns, ("0001-4575",))
            api.assert_called_once()
            self.assertIn("display_name.search", api.call_args.args[0])

    def test_plain_name_toggle(self):
        self.path.write_text("Plain Journal\n", "utf-8")
        self.cli("disable", "Plain Journal")
        self.assertTrue(self.cli("enable", "Plain Journal")[0]["enabled"])

    def test_reactivate_handwritten_name(self):
        self.path.write_bytes(b"# Leave me alone\n# Nature\n")
        self.cli("add", "--name", "Nature", "--issn", "0028-0836")
        self.assertEqual(self.path.read_bytes(), b"# Leave me alone\nNature | 0028-0836\n")
