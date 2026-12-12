from __future__ import annotations

import copy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import delivery_postprocess as post, pipeline
from common.delivery_translation import translate
from common.io_util import read_csv, write_csv


@pytest.mark.parametrize("raw,english", [
    ("bis Mi., 16. Dez. bei dir", "At your door by Wednesday, December 16"),
    ("bis Mittwoch, 16. Dezember bei dir", "At your door by Wednesday, December 16"),
    ("bis Fr., 18. Dez. bei dir", "At your door by Friday, December 18"),
    ("bis Freitag, 18. Dezember bei dir", "At your door by Friday, December 18"),
    ("bis Di., 15. Dez. bei dir", "At your door by Tuesday, December 15"),
    ("bis Do., 17. Dez. bei dir", "At your door by Thursday, December 17"),
    ("bis Mo., 29. Feb. bei dir", "At your door by Monday, February 29"),
    ("lieferbar bis Weihnachten - in 4-6 Werktagen bei dir",
     "Available for delivery by Christmas - at your door in 4-6 working days"),
    ("lieferbar bis Weihnachten - in 5-6 Werktagen bei dir",
     "Available for delivery by Christmas - at your door in 5-6 working days"),
    ("lieferbar bis Weihnachten - in 6-7 Werktagen bei dir",
     "Available for delivery by Christmas - at your door in 6-7 working days"),
    ("lieferbar bis Weihnachten - in 6-8 Werktagen bei dir",
     "Available for delivery by Christmas - at your door in 6-8 working days"),
    ("lieferbar bis Weihnachten - in 7-9 Werktagen bei dir",
     "Available for delivery by Christmas - at your door in 7-9 working days"),
    ("lieferbar bis Weihnachten - in 8-10 Werktagen bei dir",
     "Available for delivery by Christmas - at your door in 8-10 working days"),
    ("in 11 Werktagen bei dir (nach Weihnachten)", "At your door in 11 working days (after Christmas)"),
    ("lieferbar in 2 Wochen", "Available in 2 weeks"),
    ("lieferbar in 3 Wochen", "Available in 3 weeks"),
    ("lieferbar in 4 Wochen", "Available in 4 weeks"),
    ("lieferbar in 8 Wochen", "Available in 8 weeks"),
    ("lieferbar in 1 Woche", "Available in 1 week"),
    ("in 1 Werktag bei dir", "At your door in 1 working day"),
    ("in 7–9 Werktagen bei dir", "Available - at your door in 7-9 working days"),
])
def test_complete_delivery_meaning(raw, english):
    assert translate(raw).text == english
    assert translate(raw).status == "verified"


@pytest.mark.parametrize("raw", [
    "bis Fr., 31. Feb. bei dir", "bis Xxx., 18. Dez. bei dir",
    "lieferbar - in 8-6 Werktagen bei dir", "lieferbar in 0 Wochen",
    "lieferbar in 2 Wochen nur nach Zahlung", "sofort lieferbar außer Inseln",
    "lieferbar bis Ostern - in 4-6 Werktagen bei dir", "nicht lieferbar bis morgen",
    "lieferbar bis Weihnachten - in 4-6 Werktagen bei dir (nach Weihnachten)",
    "  neue Lieferbedingung - bitte lesen  ",
])
def test_unknown_or_invalid_keeps_entire_original(raw):
    assert translate(raw).text == raw
    assert translate(raw).status == "review_required"


def fixtures():
    raw = "lieferbar bis Weihnachten - in 5-6 Werktagen bei dir"
    url = "https://www.otto.de/p/test/?variationId=v1"
    full = [{"item": "p1", "product_url": url, "batch_id": "o_20261212_002341",
             "crawl_strdatetime": "2026-12-12 00:23:41", "price": "012.30",
             "review": "line 1\nline 2, comma", "delivery_availability": "Available - in 5-6 Werktagen bei dir"}]
    targets = [{"product_id": "p1", "variation_id": "v1", "product_url": url,
                "delivery_availability_raw": raw, "delivery_availability": full[0][post.FIELD]}]
    return full, targets


def test_csv_postprocess_changes_only_delivery_and_is_idempotent(tmp_path):
    full, targets = fixtures()
    write_csv(tmp_path / "otto_full_output.csv", full)
    write_csv(tmp_path / "otto_final_targets.csv", targets)
    raw_bytes = (tmp_path / "otto_final_targets.csv").read_bytes()
    with patch.object(post, "category_output_root", return_value=tmp_path):
        assert post.run(SimpleNamespace(PRODUCT="TV"))["changed"] == 1
        output = read_csv(tmp_path / "otto_full_output.csv")
        for key in full[0]:
            if key != post.FIELD:
                assert output[0][key] == full[0][key]
        assert list(output[0]) == list(full[0])
        assert output[0][post.FIELD] == translate(targets[0]["delivery_availability_raw"]).text
        first_bytes = (tmp_path / "otto_full_output.csv").read_bytes()
        assert post.run(SimpleNamespace(PRODUCT="TV"))["changed"] == 0
        assert first_bytes == (tmp_path / "otto_full_output.csv").read_bytes()
    assert raw_bytes == (tmp_path / "otto_final_targets.csv").read_bytes()


@pytest.mark.parametrize("problem", ["duplicate_target", "duplicate_full", "missing_target", "missing_raw", "stale"])
def test_ambiguous_or_stale_input_never_mutates_source(problem):
    full, targets = fixtures()
    if problem == "duplicate_target":
        targets *= 2
    elif problem == "duplicate_full":
        full *= 2
    elif problem == "missing_target":
        targets = []
    elif problem == "missing_raw":
        del targets[0]["delivery_availability_raw"]
    else:
        targets[0][post.FIELD] = "Different collection"
    saved = copy.deepcopy((full, targets))
    with pytest.raises(ValueError):
        post.prepare(full, targets)
    assert (full, targets) == saved


def test_missing_raw_value_preserves_existing_and_unknown_is_reported():
    full, targets = fixtures()
    targets[0]["delivery_availability_raw"] = ""
    output, audit = post.prepare(full, targets)
    assert output == full and audit[0]["status"] == "empty"
    targets[0]["delivery_availability_raw"] = "lieferbar bis Ostern - neue Bedingung"
    output, audit = post.prepare(full, targets)
    assert output[0][post.FIELD] == targets[0]["delivery_availability_raw"]
    assert audit[0]["status"] == "review_required"


def test_pipeline_orders_postprocess_before_db_and_stops_on_postprocess_failure():
    args = SimpleNamespace(only="full,db", limit=0, start=1, pdp_supplement="none", detail_sleep=0,
                           db_dry_run=False, save_html=False)
    calls = []
    with patch.object(pipeline.full_output, "run", side_effect=lambda *a, **k: calls.append("full")), \
         patch.object(post, "run", side_effect=lambda *a: calls.append("delivery")), \
         patch.object(pipeline.db_save, "run", side_effect=lambda *a, **k: calls.append("db") or {"success": True}):
        assert pipeline._run(SimpleNamespace(PRODUCT="TV"), args, lambda *a: None)[0] == 0
    assert calls == ["full", "delivery", "db"]
    with patch.object(pipeline.full_output, "run"), \
         patch.object(post, "run", side_effect=ValueError("missing raw")), \
         patch.object(pipeline.db_save, "run") as db:
        with pytest.raises(ValueError):
            pipeline._run(SimpleNamespace(PRODUCT="TV"), args, lambda *a: None)
        db.assert_not_called()


def test_dry_is_excluded():
    with pytest.raises(ValueError):
        post.run(SimpleNamespace(PRODUCT="DRY"))
