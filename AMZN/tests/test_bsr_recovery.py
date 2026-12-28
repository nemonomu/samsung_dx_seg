from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import run
from common import listing, listing_archive, pipeline
from common.io_util import read_csv
from REF import config as ref
from TV import config as tv


GRID = '<div class="p13n-gridRow"><div id="gridItemRoot"></div></div>'


class Session:
    def __init__(self, *loads):
        self.loads = iter(loads)
        self.calls = []
        self.driver = SimpleNamespace()
        self.close = Mock()

    def fetch(self, url, *, refresh=False, **kwargs):
        return self.load(url, "refresh" if refresh else "get")

    def refetch(self, url, **kwargs):
        return self.load(url, "reopen")

    def load(self, url, action):
        self.calls.append((action, url))
        load = next(self.loads)
        if isinstance(load, Exception):
            raise load
        if isinstance(load, int):
            load = {"count": load}
        self.driver.current_url = load.get("url", url)
        self.driver.page_source = load.get("html", GRID)
        self.driver.count = load.get("count", 50)
        self.driver.duplicate = load.get("duplicate", False)
        return dict(status=load.get("status", 200), error=load.get("error"),
                    text=self.driver.page_source, url=self.driver.current_url,
                    bytes=len(self.driver.page_source))


def extract(driver, selectors, *, start_rank, **kwargs):
    start = 1 if driver.duplicate else start_rank
    return [{"asin": f"B{i:09d}", "bsr_rank": start_rank + i - start}
            for i in range(start, start + driver.count)]


class BsrRecoveryTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.args = run._pipeline_args(run.parse_args(["--product", "ref", "--bsr-min-rank", "97"]))
        self.events = []
        self.browser = Mock()
        stack.enter_context(patch.dict(sys.modules, {"common.browser": self.browser}))
        for module in (listing, pipeline):
            stack.enter_context(patch.object(module, "category_output_root", return_value=self.root))
        stack.enter_context(patch.object(listing_archive, "AMZN_ROOT", self.root))
        stack.enter_context(patch.object(listing, "category_reference_root", return_value=self.root))
        stack.enter_context(patch.object(listing, "ensure_dirs"))
        stack.enter_context(patch.object(listing.selector_api, "load_selectors", return_value={}))
        self.extract = stack.enter_context(patch.object(listing.selector_api, "extract_bsr_cards_siel", side_effect=extract))
        stack.enter_context(patch.object(listing, "siel_log", setup=Mock(return_value=(Mock(), None))))
        stack.enter_context(patch.object(pipeline, "siel_log", setup_run=Mock(return_value="test.log")))
        stack.enter_context(patch.object(pipeline.time, "sleep"))

    def collect(self, *sessions):
        self.browser.AmazonBrowserSession.side_effect = sessions
        return pipeline._run_bsr_with_retries(ref, self.args, batch_id="test", emit=self.events.append)

    def test_wrong_category_and_wrong_page_reopen_the_requested_url_before_extraction(self):
        first, second = ref.BSR_URL, listing.page_url(ref, "bsr", 2)
        session = Session({"url": tv.BSR_URL}, 50, {"url": first}, 50)
        rows = self.collect(session)
        self.assertEqual(session.calls, [("get", first), ("reopen", first), ("get", second), ("reopen", second)])
        self.assertEqual(self.extract.call_count, 2)
        self.assertEqual([r["bsr_rank"] for r in rows], list(range(1, 101)))
        self.assertEqual([r["source_url"] for r in rows], [first] * 50 + [second] * 50)

    def test_wrong_dom_and_selected_page_are_rejected_even_with_correct_url(self):
        url = listing.page_url(tv, "bsr", 2)
        for html, reason in [
            ('<div data-asin="B000000001"></div>', "missing_bsr_grid"),
            (GRID + '<ul class="a-pagination"><li class="a-selected">1</li></ul>', "wrong_bsr_page"),
        ]:
            with self.subTest(reason=reason):
                self.assertEqual(listing._bsr_page_error(dict(status=200, url=url, text=html), url, 2), reason)

    def test_empty_first_page_never_advances_until_new_session(self):
        failed, recovered = Session(0, 0), Session(50, 50)
        rows = self.collect(failed, recovered)
        self.assertEqual(failed.calls, [("get", ref.BSR_URL), ("refresh", ref.BSR_URL)])
        self.assertEqual(recovered.calls[0], ("get", ref.BSR_URL))
        failed.close.assert_called_once()
        recovered.close.assert_called_once()
        self.assertEqual(self.events, rows)
        self.assertEqual(len(rows), 100)

    def test_technical_error_reopens_and_short_page_refreshes_in_same_attempt(self):
        session = Session({"error": "amazon_technical_error", "status": 503}, 48, 50, 50)
        self.assertEqual(len(self.collect(session)), 100)
        self.assertEqual([mode for mode, _ in session.calls], ["get", "reopen", "refresh", "get"])

    def test_second_page_shortfall_restarts_at_one_without_merging_attempts(self):
        failed, recovered = Session(50, 49, 48), Session(50, 50)
        self.collect(failed, recovered)
        self.assertEqual(failed.calls[-1], ("refresh", listing.page_url(ref, "bsr", 2)))
        self.assertEqual(recovered.calls[0], ("get", ref.BSR_URL))
        self.assertEqual(len(self.events), 100)
        self.assertEqual(len(read_csv(self.root / "amzn_listing_bsr.csv")), 100)

    def test_second_page_repeating_first_page_products_is_rejected(self):
        failed, recovered = Session(50, {"duplicate": True}, {"duplicate": True}), Session(50, 50)
        self.collect(failed, recovered)
        self.assertEqual(len(self.events), 100)
        failed.close.assert_called_once()
        recovered.close.assert_called_once()

    def test_driver_failure_and_wrong_destination_use_fresh_sessions(self):
        crashed = Session(listing.WebDriverException("browser disconnected"))
        wrong = Session({"url": "https://www.amazon.de/"}, {"url": tv.BSR_URL})
        final = Session(50, 50)
        self.assertEqual(len(self.collect(crashed, wrong, final)), 100)
        self.assertEqual(wrong.calls, [("get", ref.BSR_URL), ("reopen", ref.BSR_URL)])
        self.assertEqual(self.extract.call_count, 2)
        for session in (crashed, wrong, final):
            session.close.assert_called_once()

    def test_three_incomplete_attempts_stop_detail_db_and_report_failure(self):
        sessions = [Session(50, 49, 49) for _ in range(3)]
        self.browser.AmazonBrowserSession.side_effect = sessions
        self.args.only = "bsr,targets,detail,full,db,notify"
        with (
            patch.object(pipeline, "append_jsonl", side_effect=lambda path, event: self.events.append(event)),
            patch.object(pipeline.targets, "run") as targets,
            patch.object(pipeline.detail, "run") as detail,
            patch.object(pipeline.full_output, "run") as full,
            patch.object(pipeline.merge_insert, "insert_jsonl") as db,
            patch.object(pipeline.notify, "run", return_value={}) as notify,
        ):
            status = pipeline.run(ref, self.args)
        self.assertEqual(status, 1)
        for stage in (targets, detail, full, db):
            stage.assert_not_called()
        notify.assert_called_once()
        for session in sessions:
            session.close.assert_called_once()
        self.assertEqual(read_csv(self.root / "amzn_listing_bsr.csv"), [])
        self.assertFalse(any(event["stage"] == "bsr" for event in self.events))
        fatal = next(event for event in self.events if event.get("_fatal"))
        self.assertIn("page=2 reason=insufficient_products", fatal["message"])
        self.assertIn("page_collected=49", fatal["message"])
        report = json.loads((self.root / "step01_listing_bsr_retry_manifest.json").read_text(encoding="utf-8"))
        self.assertFalse(report["success"])
        self.assertEqual(len(report["attempts"]), 3)
        self.assertEqual(report["required"], 100)
