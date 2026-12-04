import json
from datetime import datetime
from pathlib import Path

from collection_receipt import collection_attempt


def read_receipts(root):
    return {file.parents[1].name: json.loads(file.read_text()) for file in root.rglob("*.json")}


def test_running_and_commit_cross_midnight(tmp_path, monkeypatch):
    monkeypatch.setenv("DX_DDAY_RECEIPTS_DIR", str(tmp_path))
    with collection_attempt("SEG", "TV", "MediaMarkt", "2026-12-03", "test-batch") as attempt:
        running = read_receipts(tmp_path)["2026-12-03"]
        assert running["state"] == "running"
        assert datetime.fromisoformat(running["expires_at"]) > datetime.fromisoformat(running["started_at"])
        attempt.committed_rows([
            dict(crawl_strdatetime="2026-12-04 03:20:11", batch_id="test-batch", main_rank=1, bsr_rank=1),
            dict(crawl_strdatetime="2026-12-04 03:20:15", batch_id="test-batch", main_rank=2, bsr_rank=None),
        ], "crawl_strdatetime")
    receipts = read_receipts(tmp_path)
    assert receipts["2026-12-03"]["state"] == "unverified"
    assert (receipts["2026-12-04"]["state"], receipts["2026-12-04"]["count"],
            receipts["2026-12-04"]["main_count"], receipts["2026-12-04"]["bsr_count"]) == ("committed", 2, 2, 1)


def test_partial_dry_and_confirmed_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("DX_DDAY_RECEIPTS_DIR", str(tmp_path))
    with collection_attempt("SEG", "TV", "OTTO", "2026-12-01", enabled=False) as attempt:
        attempt.empty()
    with collection_attempt("SEG", "TV", "OTTO", "2026-12-02") as attempt:
        attempt.committed("bad-date", "batch", 2, 2, 1)
    with collection_attempt("SEG", "LDY_DRYER", "OTTO", "2026-12-03") as attempt:
        attempt.empty()
    receipts = read_receipts(tmp_path)
    assert "2026-12-01" not in receipts
    assert receipts["2026-12-02"]["state"] == "unverified"
    assert (receipts["2026-12-03"]["state"], receipts["2026-12-03"]["outcome"]) == ("committed", "empty")
