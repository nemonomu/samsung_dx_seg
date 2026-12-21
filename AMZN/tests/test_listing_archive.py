from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from common import listing_archive


class ListingArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "logs" / "raw_html"
        self.logger = Mock()
        root = patch.object(listing_archive, "AMZN_ROOT", self.base)
        root.start()
        self.addCleanup(root.stop)

    def archive(self, at, product="TV", sort="main"):
        with patch.object(listing_archive, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat(at)
            return listing_archive.ListingArchive(product, sort, self.logger)

    def test_retention_is_inclusive_and_only_deletes_managed_pages(self):
        old = Path(self.archive("2026-12-29T23:59:59").save(1, 1, "old"))
        old_bsr = Path(self.archive("2026-12-29T23:59:59", "REF", "bsr").save(1, 1, "old"))
        boundary = Path(self.archive("2026-12-30T00:00:00").save(1, 1, "keep"))
        keep = [
            old.parent / "manual.html", old.parent / "batch.csv", old.parent / "records.jsonl",
            self.root.parent / "run.log", self.root / "20261229" / "OTHER" / old.name,
            self.root / "20260230" / "TV" / old.name, self.root / "20270104" / "TV" / old.name,
        ]
        for path in keep:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("preserve")
        self.archive("2027-01-03T00:00:00")
        self.assertFalse(old.exists())
        self.assertFalse(old_bsr.parent.exists())
        self.assertEqual(boundary.read_text(), "keep")
        self.assertTrue(all(p.read_text() == "preserve" for p in keep))
        self.archive("2027-01-04T00:00:00")
        self.assertFalse(boundary.parent.parent.exists())

    def test_run_and_attempt_names_keep_distinct_utf8_snapshots(self):
        first = self.archive("2026-12-21T01:02:03.000001")
        second = self.archive("2026-12-21T01:02:03.000002")
        source = "<div>Gesponsert · Kühlschrank</div>\r\n"
        paths = [first.save(1, 1, source), first.save(1, 2, "retry"), second.save(1, 1, "rerun")]
        self.assertEqual(len(set(paths)), 3)
        self.assertEqual(Path(paths[0]).read_bytes(), source.encode("utf-8"))
        self.assertEqual(Path(paths[0]).parent, self.root / "20261221" / "TV")
        self.assertEqual(first.save(1, 1, "collision"), "")
        self.assertEqual(Path(paths[0]).read_bytes(), source.encode("utf-8"))
        self.assertEqual(first.save(2, 1, ""), "")

    def test_unsupported_scope_cannot_create_or_prune(self):
        for product, sort in [("TV", "detail"), ("REF", "warmup"), ("LDY", "main")]:
            self.assertEqual(self.archive("2026-12-21", product, sort).save(1, 1, "x"), "")
        self.assertFalse(self.root.exists())

    def test_directory_and_cleanup_failures_are_nonfatal(self):
        with patch.object(Path, "mkdir", side_effect=PermissionError("denied")):
            self.assertEqual(self.archive("2026-12-21").save(1, 1, "x"), "")
        with patch.object(listing_archive, "_prune", side_effect=OSError("busy")):
            self.assertTrue(self.archive("2026-12-21").save(1, 1, "saved"))
        self.assertEqual(self.logger.warning.call_count, 2)

    def test_linked_date_is_never_cleaned(self):
        old = Path(self.archive("2026-12-01").save(1, 1, "keep"))
        with patch.object(listing_archive, "_linked", side_effect=lambda path: path == old.parent.parent):
            self.archive("2026-12-21")
        self.assertTrue(old.exists())
