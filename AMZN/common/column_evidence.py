"""Bind an explicit Amazon.de PDP savings label to the inserted offer."""
import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from common import parsers


def capture(pdp, asin, product_url):
    if pdp.get("status") != 200 or pdp.get("error") or not pdp.get("text"):
        return None
    try:
        for url in (pdp.get("url"), product_url):
            parts = urlsplit(url or "")
            if parts.scheme != "https" or parts.netloc != "www.amazon.de" or parsers.asin_from_url(url) != asin:
                return None
    except ValueError:
        return None
    soup = BeautifulSoup(pdp["text"], "lxml")
    if {node["value"] for node in soup.select("input#ASIN[value]")} != {asin}:
        return None
    labels = dict(parsers.visible_savings_labels(soup))
    if not labels or len(set(labels.values())) != 1:
        return None
    quote, value = next(iter(labels.items()))
    return dict(stage="captured_field", field="savings", item=asin, product_url=product_url,
                item_option=asin, quote=quote, value=value,
                observed_at=datetime.now().astimezone().isoformat(timespec="seconds"))


def invalidate_existing(product, batch_ids):
    root = os.getenv("DX_COLUMN_EVIDENCE_DIR")
    if not root:
        return
    folder = Path(root) / "SEG" / product / "amazon"
    for batch_id in batch_ids:
        if not re.fullmatch(r"a_\d{8}_\d{6}", batch_id):
            continue
        try:
            for existing in folder.glob(f"*/{batch_id}.json"):
                existing.with_suffix(".invalid").touch(exist_ok=True)
        except OSError as exc:
            print(f"[{product}][WARN] column evidence invalidation {batch_id}: {type(exc).__name__}", flush=True)


def publish(product, preview_path, rows):
    root = os.getenv("DX_COLUMN_EVIDENCE_DIR")
    if not root:
        return
    grouped = defaultdict(list)
    for row in rows:
        observation = row.get("_column_evidence")
        batch_id = row.get("batch_id", "")
        day = (row.get("crawl_strdatetime") or "")[:10]
        if (observation and re.fullmatch(r"a_\d{8}_\d{6}", batch_id or "")
                and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day)):
            grouped[day, batch_id].append(observation)
    if not grouped:
        return
    try:
        digest = hashlib.sha256(preview_path.read_bytes()).hexdigest()
    except OSError as exc:
        print(f"[{product}][WARN] column evidence CSV: {type(exc).__name__}", flush=True)
        return
    for (day, batch_id), observations in grouped.items():
        counts = Counter((entry["item"], entry["product_url"]) for entry in observations)
        unique = [entry for entry in observations if counts[entry["item"], entry["product_url"]] == 1]
        if not unique:
            continue
        path = Path(root) / "SEG" / product / "amazon" / day / f"{batch_id}.json"
        payload = dict(country="SEG", product=product, retailer="Amazon", data_date=day,
                       batch_id=batch_id, output_sha256=digest, observations=unique)
        temporary = None
        try:
            if path.with_suffix(".invalid").exists():
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            os.link(temporary, path)
        except OSError as exc:
            print(f"[{product}][WARN] column evidence {batch_id}: {type(exc).__name__}", flush=True)
        finally:
            if temporary:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
