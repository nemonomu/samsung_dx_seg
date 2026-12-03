"""Archive rendered listing prices with the matching MediaMarkt output batch."""
import hashlib
import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit


def bind(source, output, *, presence=False):
    captured = source.get("_column_price_source")
    if not captured:
        return []
    try:
        if isinstance(captured, str):
            captured = json.loads(captured)
        raw_url = urlsplit(captured["url"])
        url = urlsplit(output.get("product_url") or "")
        prices = captured["prices"]
    except (KeyError, TypeError, ValueError):
        return []
    item = output.get("item")
    if (not item or item != source.get("sku_id") or url.scheme != "https" or raw_url.scheme != "https"
            or url.netloc != raw_url.netloc or url.netloc not in {"www.mediamarkt.de", "mediamarkt.de"}
            or url.path != raw_url.path or not url.path.startswith("/de/product/")
            or not url.path.endswith(f"-{item}.html") or not isinstance(prices, list)):
        return []
    return [dict(observation, stage="captured_field", item=item, product_url=output["product_url"],
                 **({"comparison": "presence"} if presence else {})) for observation in prices
            if isinstance(observation, dict)]


def publish(product, crawl_datetime, batch_id, output_csv, observations):
    root = os.getenv("DX_COLUMN_EVIDENCE_DIR")
    day = (crawl_datetime or "")[:10]
    if (not root or not observations or not re.fullmatch(r"m_\d{8}_\d{6}", batch_id or "")
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day)):
        return
    retailer = "Mediamarkt" if product == "LDY_DRYER" else "MediaMarkt"
    path = Path(root) / "SEG" / product / "mediamarkt" / day / f"{batch_id}.json"
    temporary = None
    try:
        payload = dict(country="SEG", product=product, retailer=retailer, data_date=day, batch_id=batch_id,
                       output_sha256=hashlib.sha256(output_csv.read_bytes()).hexdigest(), observations=observations)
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
