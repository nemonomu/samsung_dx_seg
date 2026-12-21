import csv
import hashlib
import json
import tempfile
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_dry as base
from common import full_output, listing, pipeline, targets
from dry import client, pipeline as dry_pipeline


class ColumnEvidenceTests(base.Offline):
    def test_original_crocotile_input_joins_three_current_csv_batches(self):
        raw = {"variationId": "v1", "name": "Test Television",
               "price": {"retailPrice": "599,99", "suggestedRetailPrice": "899,99 €"}}
        duplicate = dict(raw, variationId="v2")
        first, second = base.target(1), base.target(2)
        for row in (first, second):
            row.update(display_rank=1, source="topseller_tilelist", exposure_type="organic",
                       delivery_availability_raw="sofort lieferbar", delivery_availability="lieferbar")
        args = Namespace(only="listing,targets,full", limit=0, start=1,
                         pdp_supplement="none", detail_sleep=0)
        for product in ("TV", "REF", "LDY"):
            with self.subTest(product=product), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                cfg = SimpleNamespace(PRODUCT=product, ACCOUNT_NAME="OTTO", COUNTRY="SEG",
                                      SUCHBEGRIFF="test", WARMUP_LISTING_URL="https://www.otto.de/suche/test/",
                                      classify=lambda _: (True, "eligible"), SPEC_FIELDS=[], USE_DATASHEET=False,
                                      extract_spec=lambda *_args, **_kwargs: {})
                with patch.dict("os.environ", {"DX_COLUMN_EVIDENCE_DIR": str(root / "evidence"),
                                               "OTTO_OUTPUT_ROOT": str(root)}), \
                     patch.object(listing, "ensure_dirs", return_value=root), \
                     patch.object(listing, "fetch_topseller_page", return_value=(([dict(first), dict(second)], False), {})), \
                     patch.object(listing, "fetch_json", side_effect=lambda url, *_args, **_kwargs:
                                  ([raw, duplicate, duplicate], {"http_status": 200, "final_url": url})), \
                     patch.object(listing, "REQUEST_SLEEP", 0), \
                     patch.object(full_output, "fetch_similar_product_names", return_value={}), \
                     patch.object(full_output, "collect_review", return_value={}):
                    self.assertEqual(pipeline.run(cfg, args), 0)
                    outputs = list((root / "evidence" / "SEG" / product / "otto").glob("*/*.json"))
                    self.assertEqual(len(outputs), 1)
                    archive = json.loads(outputs[0].read_bytes())
                    csv_path = root / "otto_full_output.csv"
                    self.assertEqual(archive["output_sha256"], hashlib.sha256(csv_path.read_bytes()).hexdigest())
                    with csv_path.open(encoding="utf-8-sig", newline="") as handle:
                        rows = list(csv.DictReader(handle))
                    self.assertEqual({row["batch_id"] for row in rows}, {archive["batch_id"]})
                    self.assertEqual({row["delivery_availability"] for row in rows}, {"Immediately available"})
                    self.assertEqual({row["field"]: row["value"] for row in archive["observations"]},
                                     {"final_sku_price": "599,99 €", "original_sku_price": "899,99 €"})
                    self.assertTrue(all(obs["item"] == rows[0]["item"] and obs["item_option"] == "v1"
                                        and obs["product_url"] == rows[0]["product_url"]
                                        for obs in archive["observations"]))
                    # Full-only resume must never promote yesterday's listing proof to a new acquisition.
                    with patch.object(full_output.column_evidence, "publish") as publish:
                        self.assertEqual(pipeline.run(cfg, Namespace(**(vars(args) | {"only": "full"}))), 0)
                        publish.assert_not_called()

    def test_dryer_uses_current_response_and_output_with_presence_semantics(self):
        item = base.target(1)
        source = base.Source([[item]])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.dict("os.environ", {"DX_COLUMN_EVIDENCE_DIR": str(root / "evidence")}):
                tiles = client.Client(base.Log())
                with patch.object(tiles, "fetch", side_effect=lambda url, *_args, **_kwargs:
                                  ([{"variationId": "v1", "name": item["retailer_sku_name"],
                                     "price": {"retailPrice": "699,00"}}],
                                   {"status": 200, "final_url": url})):
                    with patch.object(source, "tiles", side_effect=tiles.tiles):
                        result, report = dry_pipeline.execute(
                            limit=1, output_root=root, client_factory=lambda _events: source,
                            database=lambda *_: {"status": "loaded"}, backfill=lambda *_: {},
                            notifier=lambda *_: {"status": "skipped"},
                        )
                self.assertEqual(result, 0)
                archive_path = root / "evidence" / "SEG" / "LDY_DRYER" / "otto"
                archive = json.loads(next(archive_path.glob("*/*.json")).read_bytes())
            self.assertEqual(archive["batch_id"], report["batch_id"])
            self.assertEqual(archive["output_sha256"], hashlib.sha256(Path(report["csv"]).read_bytes()).hexdigest())
            self.assertEqual([(obs["comparison"], obs["value"], obs["item_option"]) for obs in archive["observations"]],
                             [("presence", "699,00 €", "v1")])
