"""Publish positive OTTO Crocotile price evidence for the exact output batch."""
import hashlib
import json
import os
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qs, urlsplit


def capture_prices(tile):
    price = tile.get("price")
    if not isinstance(price, dict):
        return []
    observed_at = datetime.now().astimezone().isoformat(timespec="seconds")
    observations = []
    original_key = "suggestedRetailPrice" if price.get("suggestedRetailPrice") else "comparativePrice"
    for field, key in (("final_sku_price", "retailPrice"), ("original_sku_price", original_key)):
        raw = price.get(key)
        if type(raw) not in (str, int, float):
            continue
        quote = str(raw).strip()
        if not re.fullmatch(r"(?:\d+|\d{1,3}(?:\.\d{3})+)(?:,\d{2}|\.\d{2}|,[-–])?(?:\s*(?:EUR|€))?", quote):
            continue
        observations.append(dict(stage="captured_field", field=field, quote=quote,
                                 value=quote if quote.endswith(("EUR", "€")) else f"{quote} €",
                                 observed_at=observed_at, source=f"Crocotile.price.{key}"))
    return observations


def for_output(target, row, captured):
    item = row.get("item")
    url = row.get("product_url")
    variation = target.get("variation_id")
    if not item or not url or not variation:
        return []
    try:
        parts = urlsplit(url)
    except ValueError:
        return []
    if (parts.scheme != "https" or parts.netloc != "www.otto.de" or not parts.path.startswith("/p/")
            or parse_qs(parts.query).get("variationId") != [variation]):
        return []
    return [dict(observation, item=item, product_url=url, item_option=variation)
            for observation in captured if isinstance(observation, dict)]


def publish(product, crawl_datetime, batch_id, output_csv, observations):
    root = os.getenv("DX_COLUMN_EVIDENCE_DIR")
    if not root or not observations:
        return
    counts = Counter((entry["field"], entry["item"], entry["product_url"]) for entry in observations)
    observations = [entry for entry in observations
                    if counts[(entry["field"], entry["item"], entry["product_url"])] == 1]
    if not observations:
        return
    day = crawl_datetime[:10]
    destination = Path(root) / "SEG" / product / "otto" / day / f"{batch_id}.json"
    temporary = None
    try:
        payload = dict(country="SEG", product=product, retailer="OTTO", data_date=day, batch_id=batch_id,
                       output_sha256=hashlib.sha256(output_csv.read_bytes()).hexdigest(), observations=observations)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=destination.parent, suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        # The final name appears after the complete file exists. A repeated batch cannot replace it.
        os.link(temporary, destination)
    except OSError as error:
        print(f"[{product}][WARN] column evidence {batch_id}: {type(error).__name__}", flush=True)
    finally:
        if temporary:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
