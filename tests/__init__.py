"""Test resources live under the project, even when TEMP is on a different disk."""
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from scripts import common as io


class OfflineCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="离线-")))
        self.data = self.root / "data"
        self.data.mkdir()
        (self.root / "config").mkdir()
        (self.root / "config/interests.md").write_text("交通安全", encoding="utf-8")
        self.enterContext(patch.object(io, "ROOT", self.root))
        self.enterContext(patch.object(io, "DATA", self.data))
        from scripts import fetch_journals as fetch
        self.enterContext(patch.object(fetch, "DEFAULT_OUTPUT_PATH", self.data / "latest_papers.json"))
        self.enterContext(patch.object(fetch, "DEFAULT_SEEN_PATH", self.data / "seen_papers.json"))
        self.enterContext(patch.dict(os.environ, {"TEMP": str(self.root), "TMP": str(self.root),
                                                  "NO_PROXY": "*"}, clear=True))

    def call(self, module, *args, code=0):
        out = StringIO()
        with patch.object(sys, "argv", ["test", *map(str, args)]), redirect_stdout(out):
            rc = io.cli(module.main)
        self.assertEqual(rc, code, out.getvalue())
        return json.loads(out.getvalue())
