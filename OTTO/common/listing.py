"""Step01 (shared): collect the OTTO Topseller tiles, then hydrate their attributes.

Category-driven: the suchbegriff comes from cfg.SUCHBEGRIFF (umlauts
transliterated). All crocotile topInfos are stored generically as a top_infos JSON
column so each category can pick its spec fields (TV diagonal, REF/LDY capacity).
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import time
import zlib
from collections import Counter
from datetime import datetime
from http.client import HTTPException
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

from common import column_evidence, translate
from common.parsers import ensure_variation_query, parse_topseller_page
from common.discount_stickers import (
    apply_campaign_title, campaign_title, pdp_sticker_title, sticker_diagnostics, sticker_fields,
)
from common.io_util import REFERENCES_ROOT, category_output_root, ensure_dirs, write_csv, write_json

EVERGLADES_URL = "https://www.otto.de/everglades/products"
TILELIST_URL = "https://www.otto.de/dundee/tilelist"
CROCOTILE_URL = "https://www.otto.de/crocotile/tile/data"
OTTO_BASE_URL = "https://www.otto.de"

LISTING_PAGES_TO_COLLECT = int(os.getenv("OTTO_LISTING_PAGES_TO_COLLECT", "5"))
LISTING_POSITIONS_PER_PAGE = int(os.getenv("OTTO_LISTING_POSITIONS_PER_PAGE", "120"))
DEFAULT_TIMEOUT = int(os.getenv("OTTO_LISTING_TIMEOUT", "45"))
REQUEST_SLEEP = float(os.getenv("OTTO_LISTING_REQUEST_SLEEP", "0.25"))
CROCOTILE_BATCH_SIZE = int(os.getenv("OTTO_CROCOTILE_BATCH_SIZE", "80"))
CROCOTILE_SINGLETON_FAILURE_LIMIT = int(os.getenv("OTTO_CROCOTILE_SINGLETON_FAILURE_LIMIT", "3"))
ERROR_BODY_EXCERPT_CHARS = int(os.getenv("OTTO_ERROR_BODY_EXCERPT_CHARS", "2000"))
CROCOTILE_HEADERS = {
    "crocotile-version": "2",
    "otto-feature": "tilelist@RepTile-Dundee",
}
SPONSORED_SLOT_POSITIONS = tuple(
    int(v) for v in os.getenv("OTTO_SPONSORED_SLOT_POSITIONS", "1,2,8,16,24,32,40,48,56,64,72").split(",") if v.strip()
)
LABEL_TRANSLATIONS = {"Sehr beliebt": "Very popular", "Gesponsert": "Sponsored", "Deal des Monats": "Deal of the month", "nur für kurze Zeit": "Only for a short time"}


class ListingFetchError(RuntimeError):
    """Structured listing request failure with a bounded response-body excerpt."""

    def __init__(
        self,
        url: str,
        *,
        status: int | None = None,
        body: bytes | str = b"",
        headers: dict[str, str] | None = None,
        cause: BaseException | None = None,
        attempts: int = 1,
    ) -> None:
        raw_body = body.encode("utf-8", errors="replace") if isinstance(body, str) else body
        self.url = url
        self.endpoint = urlsplit(url)._replace(query="", fragment="").geturl()
        self.status = status
        self.headers = headers or {}
        self.cause = cause
        self.attempts = attempts
        self.body_excerpt = raw_body.decode("utf-8", errors="replace")[:ERROR_BODY_EXCERPT_CHARS]
        self.body_bytes = len(raw_body)
        self.body_sha1 = hashlib.sha1(raw_body).hexdigest() if raw_body else None
        detail = f"listing fetch failed status={status!r} endpoint={self.endpoint} attempts={attempts}"
        if self.body_excerpt:
            detail += f" response={self.body_excerpt!r}"
        elif cause is not None:
            detail += f" error={cause!r}"
        super().__init__(detail)

    def as_dict(self) -> dict[str, Any]:
        return {
            "http_status": self.status,
            "endpoint": self.endpoint,
            "url_length": len(self.url),
            "attempts": self.attempts,
            "error_type": type(self.cause).__name__ if self.cause is not None else type(self).__name__,
            "error": str(self.cause) if self.cause is not None else str(self),
            "response_content_type": self.headers.get("Content-Type") or self.headers.get("content-type"),
            "response_body_bytes": self.body_bytes,
            "response_body_sha1": self.body_sha1,
            "response_body_excerpt": self.body_excerpt or None,
        }


def _headers(referer: str) -> dict[str, str]:
    return {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": referer,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    }


def _text(value: Any) -> str | None:
    if value in (None, ""):
        return None
    s = str(value).strip()
    return s or None


def _euro(value: Any) -> str | None:
    s = _text(value)
    if not s:
        return None
    return s if ("EUR" in s or "€" in s) else f"{s} €"


def _translate(value: Any) -> str | None:
    s = _text(value)
    return LABEL_TRANSLATIONS.get(s, s) if s else None


def _abs_url(path: Any) -> str | None:
    if not path:
        return None
    s = str(path)
    return s if s.startswith("http") else urljoin(OTTO_BASE_URL, s)


def fetch_json(
    url: str,
    referer: str,
    timeout: int = DEFAULT_TIMEOUT,
    retries: int = 2,
    *,
    extra_headers: dict[str, str] | None = None,
) -> tuple[Any, dict[str, Any]]:
    return _fetch(url, referer, json.loads, timeout, retries, extra_headers=extra_headers)


def _fetch(
    url: str, referer: str, parse: Callable[[bytes], Any],
    timeout: int = DEFAULT_TIMEOUT, retries: int = 2,
    *, extra_headers: dict[str, str] | None = None,
) -> tuple[Any, dict[str, Any]]:
    last_failure: ListingFetchError | None = None
    for attempt in range(retries + 1):
        started = time.perf_counter()
        body = b""
        status: int | None = None
        response_headers: dict[str, str] = {}
        try:
            request_headers = {**_headers(referer), **(extra_headers or {})}
            with urlopen(Request(url, headers=request_headers, method="GET"), timeout=timeout) as resp:
                body = resp.read()
                status = resp.status
                final_url = resp.geturl()
                response_headers = dict(resp.headers.items())
                compressed = resp.headers.get("Content-Encoding", "").casefold() == "gzip"
        except HTTPError as exc:
            try:
                body = exc.read()
            except OSError:
                body = b""
            status = exc.code
            response_headers = dict(exc.headers.items()) if exc.headers else {}
            last_failure = ListingFetchError(
                url,
                status=status,
                body=body,
                headers=response_headers,
                cause=exc,
                attempts=attempt + 1,
            )
        except (URLError, TimeoutError) as exc:
            last_failure = ListingFetchError(url, cause=exc, attempts=attempt + 1)
        else:
            decoded = body
            try:
                if compressed:
                    decoded = gzip.decompress(body)
                payload = parse(decoded)
            except (ValueError, gzip.BadGzipFile, EOFError, zlib.error) as exc:
                last_failure = ListingFetchError(
                    url,
                    status=status,
                    body=decoded,
                    headers=response_headers,
                    cause=exc,
                    attempts=attempt + 1,
                )
            else:
                meta = {
                    "http_status": status,
                    "final_url": final_url,
                    "body_bytes": len(body),
                    "body_sha1": hashlib.sha1(body).hexdigest(),
                    "elapsed_seconds": round(time.perf_counter() - started, 3),
                }
                return payload, meta

        assert last_failure is not None
        retryable = (
            last_failure.status is None
            or last_failure.status in (408, 425, 429)
            or last_failure.status >= 500
            or isinstance(last_failure.cause, (ValueError, gzip.BadGzipFile, EOFError, zlib.error))
        )
        if attempt >= retries or not retryable:
            break
        time.sleep(2 * (attempt + 1))

    assert last_failure is not None
    raise last_failure from last_failure.cause


def fetch_topseller_page(suchbegriff: str, offset: int, referer: str) -> tuple[tuple[list[dict[str, Any]], bool], dict[str, Any]]:
    # The storefront response provides the actual order and sponsored placements.
    rule = f"(und.(suchbegriff.{suchbegriff}).(~.(v.1)))"
    url = TILELIST_URL + "?" + urlencode({
        "rule": rule, "entryRule": rule, "sortiertnach": "topseller", "o": offset,
    })
    return _fetch(url, referer, lambda body: parse_topseller_page(body, offset),
                  extra_headers={"Accept": "text/html", "Accept-Encoding": "gzip"})


def fetch_discount_title(row: dict[str, Any], suchbegriff: str, referer: str) -> tuple[str | None, str | None, str | None]:
    variation_id = _text(row.get("variation_id")) or ""
    deal_id = _text(row.get("discount_type_deal_id")) or ""
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+", value) for value in (variation_id, deal_id)):
        return None, None, "missing_or_invalid_campaign_identity"

    path = f"/benefit-sheet/sheet/listProductCampaignFlag/{deal_id}"
    params = urlencode({
        "variationId": variation_id,
        "contextDreson": f"(und.(suchbegriff.{suchbegriff}).(~.(v.1)))",
    })
    candidates = [(OTTO_BASE_URL + path + "?" + params, campaign_title, "campaign_sheet")]
    try:
        product = urlsplit(row.get("product_url") or "")
    except ValueError:
        product = None
    if product and product.scheme == "https" and product.netloc == "www.otto.de" and product.path.startswith("/p/"):
        product_url = ensure_variation_query(product.geturl(), variation_id)
        candidates.append((product_url, lambda body: pdp_sticker_title(body, variation_id, deal_id), "pdp_sticker"))

    errors = []
    for url, parse, source in candidates:
        if REQUEST_SLEEP > 0:
            time.sleep(REQUEST_SLEEP)
        try:
            title, meta = _fetch(url, referer, parse, timeout=8, retries=0,
                                 extra_headers={"Accept": "text/html", "Accept-Encoding": "gzip"})
        except (ListingFetchError, HTTPException, OSError) as exc:
            status = getattr(exc, "status", None)
            errors.append(f"{source}:HTTP {status}" if status else f"{source}:{type(exc).__name__}")
            continue
        final = urlsplit(meta["final_url"])
        origin_valid = final.scheme == "https" and final.netloc == "www.otto.de"
        identity_valid = (
            final.path == path and parse_qs(final.query).get("variationId") == [variation_id]
            if source == "campaign_sheet" else final.path.startswith("/p/")
        )
        if meta["http_status"] == 200 and origin_valid and identity_valid and title:
            return title, source, None
        errors.append(f"{source}:title_missing_or_unverified")
    return None, None, ", ".join(errors)


def build_everglades_url(suchbegriff: str, offset: int) -> str:
    rule = f"(und.(suchbegriff.{suchbegriff}).(~.(v.1)))"
    params = [("rule", rule), ("intents", "ranked"), ("intents", "sponsored"), ("intents", "context"), ("ranked.offset", str(offset))]
    return EVERGLADES_URL + "?" + urlencode(params)


def products_for_intent(data: Any, intent: str) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        return []
    for it in data.get("intents") or []:
        if isinstance(it, dict) and it.get("intent") == intent:
            return [p for p in (it.get("products") or []) if isinstance(p, dict)]
    return []


def compose_rows(page: int, offset: int, data: Any) -> list[dict[str, Any]]:
    ranked = products_for_intent(data, "ranked")
    sponsored = products_for_intent(data, "sponsored")
    sponsored_by_pos = {pos: sponsored[i] for i, pos in enumerate(SPONSORED_SLOT_POSITIONS) if i < len(sponsored)}
    rows: list[dict[str, Any]] = []
    ri = 0
    for local in range(1, LISTING_POSITIONS_PER_PAGE + 1):
        if local in sponsored_by_pos:
            product, exposure = sponsored_by_pos[local], "sponsored"
        else:
            if ri >= len(ranked):
                break
            product, exposure = ranked[ri], "organic"
            ri += 1
        vid = _text(product.get("bestVariationId") or product.get("id"))
        gpos = (page - 1) * LISTING_POSITIONS_PER_PAGE + local
        rows.append({
            "source": "topseller_api", "page_number": page, "page_offset": offset,
            "display_rank": gpos, "list_position": gpos, "row_index": gpos, "target_rank": gpos,
            "exposure_type": exposure, "is_listing_target": True,
            "product_id": _text(product.get("id")), "variation_id": vid,
            "origin": "sponsored" if exposure == "sponsored" else None,
            "product_url": ensure_variation_query(_abs_url(product.get("variationPath")), vid),
            "retailer_sku_name": _text(product.get("name")),
        })
    return rows


def _crocotile_url(variation_ids: list[str]) -> str:
    return f"{CROCOTILE_URL}?variationIds=" + ",".join(quote(v, safe="") for v in variation_ids)


def fetch_crocotile_batch(
    variation_ids: list[str],
    referer: str,
    diagnostics: list[dict[str, Any]],
    *,
    _split_depth: int = 0,
    _state: dict[str, int] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Fetch one Crocotile batch, bisecting HTTP 400 batches to isolate the cause.

    A reduced server-side batch limit recovers as two successful child requests. A
    single rejected variation ID is skipped and reported so other products remain
    collectable. Repeated singleton failures abort to avoid amplifying a systemic
    endpoint/header change into hundreds of requests.
    """
    ids = [str(v) for v in variation_ids if str(v)]
    if not ids:
        return [], []
    state = _state if _state is not None else {"singleton_400s": 0}
    url = _crocotile_url(ids)
    attempted_at = datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        data, meta = fetch_json(url, referer, extra_headers=CROCOTILE_HEADERS)
    except ListingFetchError as exc:
        diagnostic = {
            "attempted_at": attempted_at,
            "variation_ids": ids,
            "requested": len(ids),
            "returned": 0,
            "split_depth": _split_depth,
            **exc.as_dict(),
        }
        if exc.status != 400:
            diagnostic["outcome"] = "failed"
            diagnostics.append(diagnostic)
            raise
        if len(ids) > 1:
            diagnostic["outcome"] = "split"
            diagnostics.append(diagnostic)
            midpoint = len(ids) // 2
            print(
                f"[listing/crocotile][WARN] HTTP 400 requested={len(ids)} "
                f"split={midpoint}+{len(ids) - midpoint} depth={_split_depth}",
                flush=True,
            )
            left_items, left_failed = fetch_crocotile_batch(
                ids[:midpoint], referer, diagnostics, _split_depth=_split_depth + 1, _state=state
            )
            right_items, right_failed = fetch_crocotile_batch(
                ids[midpoint:], referer, diagnostics, _split_depth=_split_depth + 1, _state=state
            )
            return left_items + right_items, left_failed + right_failed

        state["singleton_400s"] += 1
        diagnostic["outcome"] = "skipped_id"
        diagnostics.append(diagnostic)
        print(
            f"[listing/crocotile][WARN] HTTP 400 isolated variation_id={ids[0]} "
            f"response={exc.body_excerpt[:200]!r}",
            flush=True,
        )
        if state["singleton_400s"] >= CROCOTILE_SINGLETON_FAILURE_LIMIT:
            diagnostic["outcome"] = "aborted_systemic_400"
            raise ListingFetchError(
                url,
                status=400,
                body=(
                    f"aborted after {state['singleton_400s']} singleton HTTP 400 responses; "
                    "the Crocotile endpoint or request contract may have changed. "
                    f"Last response: {exc.body_excerpt}"
                ),
                cause=exc,
            ) from exc
        return [], ids

    items = data if isinstance(data, list) else []
    returned_ids = [_text(item.get("variationId")) if isinstance(item, dict) else None for item in items]
    counts = Counter(returned_ids)
    duplicate_ids = [vid for vid, count in counts.items() if vid and vid in ids and count > 1]
    unexpected_ids = list(dict.fromkeys(vid for vid in returned_ids if vid and vid not in ids))
    invalid_rows = sum(1 for vid in returned_ids if not vid) + (0 if isinstance(data, list) else 1)
    valid_items = [item for item, vid in zip(items, returned_ids) if vid in ids]
    if os.getenv("DX_COLUMN_EVIDENCE_DIR") and meta.get("http_status") == 200 and meta.get("final_url") == url:
        valid_items = [dict(item, _column_price_source=column_evidence.capture_prices(item))
                       if counts[_text(item.get("variationId"))] == 1 else item for item in valid_items]
    valid_ids = {_text(item.get("variationId")) for item in valid_items}
    failed_ids = [vid for vid in ids if vid not in valid_ids]
    diagnostics.append({
        "attempted_at": attempted_at,
        "variation_ids": ids,
        "requested": len(ids),
        "returned": len(items),
        "split_depth": _split_depth,
        "outcome": "incomplete" if failed_ids or unexpected_ids or invalid_rows or duplicate_ids else "success",
        "failed_ids": failed_ids,
        "unexpected_ids": unexpected_ids,
        "duplicate_ids": duplicate_ids,
        "invalid_rows": invalid_rows,
        **{k: meta.get(k) for k in ("http_status", "body_bytes", "body_sha1", "elapsed_seconds")},
    })
    return valid_items, failed_ids


def crocotile_fields(tile: dict[str, Any], fallback_name: Any) -> dict[str, Any]:
    price = tile.get("price") if isinstance(tile.get("price"), dict) else {}
    sale = tile.get("saleTags") if isinstance(tile.get("saleTags"), dict) else {}
    deal = tile.get("deal") if isinstance(tile.get("deal"), dict) else {}
    social = tile.get("socialProof") if isinstance(tile.get("socialProof"), dict) else {}
    reviews = tile.get("customerReviews") if isinstance(tile.get("customerReviews"), dict) else {}
    availability = tile.get("availability") if isinstance(tile.get("availability"), dict) else {}
    title = tile.get("title") if isinstance(tile.get("title"), dict) else {}
    energy = (tile.get("energyLabels") or [{}])[0] if isinstance(tile.get("energyLabels"), list) and tile.get("energyLabels") else {}
    top_infos = {i.get("label"): i.get("value") for i in (tile.get("topInfos") or []) if isinstance(i, dict) and i.get("label")}
    # title.shortened = clean "model type" without the trailing spec parenthetical
    # (e.g. "GU65U7099FU LED-Fernseher"); prepend the brand for the displayed name.
    name = _text(title.get("shortened")) or _text(tile.get("name")) or _text(fallback_name)
    brand = _text(tile.get("brand"))
    if name and brand and not name.casefold().startswith(brand.casefold()):
        name = f"{brand} {name}"
    popularity_raw = "Sehr beliebt" if social.get("popular") is True else None
    image = deal.get("image") if isinstance(deal.get("image"), dict) else {}
    return {
        "retailer_sku_name": name,
        "brand": brand,
        "final_sku_price": _euro(price.get("retailPrice")),
        # original price = UVP (suggestedRetailPrice) or, when absent, the former/
        # comparison price (comparativePrice) that the discount is computed against.
        "original_sku_price": _euro(price.get("suggestedRetailPrice") or price.get("comparativePrice")),
        "savings": _text(sale.get("discount")),
        "sku_popularity_raw": popularity_raw,
        "sku_popularity": translate.translate_popularity(popularity_raw),
        **sticker_fields(image.get("src"), deal.get("dealId")),
        "delivery_availability_raw": _text(availability.get("detail")),
        "delivery_availability": translate.translate_delivery(availability.get("detail")),
        "count_of_reviews_listing": reviews.get("amount"),
        "average_rating_listing": reviews.get("averageRating"),
        "energy_efficiency_class": _text(energy.get("category")),
        "energy_label_uri": _text(energy.get("labelUri")),
        "energy_datasheet_uri": _text(energy.get("datasheetUri")),
        "top_infos": json.dumps(top_infos, ensure_ascii=False) if top_infos else None,
    }


def assign_exposure(rows: list[dict[str, Any]]) -> None:
    org = spo = 0
    for r in rows:
        if r.get("exposure_type") == "sponsored":
            spo += 1; r["sku_status_raw"] = "Gesponsert"; r["sku_status"] = "Sponsored"
        else:
            org += 1; r["sku_status_raw"] = None; r["sku_status"] = None


def run(cfg) -> dict[str, Any]:
    category = cfg.PRODUCT.lower()
    out = ensure_dirs(category)
    manifest_path = out / "step01_listing_manifest.json"
    diagnostics_path = out / "step01_listing_request_diagnostics.json"
    listing_csv = out / "otto_listing_topseller_rows.csv"
    started = datetime.now().astimezone()
    run_id = f"{cfg.PRODUCT.lower()}-listing-{started:%Y%m%dT%H%M%S%z}"
    base_manifest: dict[str, Any] = {
        "run_type": "listing",
        "run_id": run_id,
        "product": cfg.PRODUCT,
        "created_at": started.isoformat(timespec="seconds"),
        "suchbegriff": cfg.SUCHBEGRIFF,
        "listing_pages_requested": LISTING_PAGES_TO_COLLECT,
        "listing_source": "topseller_tilelist",
        "crocotile_batch_size": CROCOTILE_BATCH_SIZE,
        "output": str(listing_csv),
        "request_diagnostics": str(diagnostics_path),
    }
    write_json(manifest_path, {**base_manifest, "status": "running", "success": None})
    write_json(diagnostics_path, {"run_id": run_id, "status": "running", "attempts": []})

    rows: list[dict[str, Any]] = []
    vids: list[str] = []
    tiles: dict[str, dict[str, Any]] = {}
    failed_ids: list[str] = []
    tilelist_meta: list[dict[str, Any]] = []
    fallback_pages = 0
    listing_warnings: list[str] = []
    crocotile_diagnostics: list[dict[str, Any]] = []
    phase = "tilelist"
    initial_error = None
    try:
        offset = 0
        for page in range(1, LISTING_PAGES_TO_COLLECT + 1):
            try:
                (page_rows, has_next), meta = fetch_topseller_page(cfg.SUCHBEGRIFF, offset, cfg.WARMUP_LISTING_URL)
            except ListingFetchError as exc:
                if not rows:
                    initial_error = exc
                listing_warnings.append(f"page {page} request failed ({type(exc).__name__}, HTTP {exc.status}); retaining prior pages")
                print(f"[listing/{cfg.PRODUCT}][WARN] {listing_warnings[-1]}", flush=True)
                break
            positions = [row["display_rank"] for row in page_rows]
            if positions != list(range(len(rows) + 1, len(rows) + len(page_rows) + 1)):
                listing_warnings.append(f"page {page} has repeated, missing or out-of-order positions")
                print(f"[listing/{cfg.PRODUCT}][WARN] {listing_warnings[-1]}", flush=True)
            if not page_rows:
                listing_warnings.append(f"page {page} has no verifiable product cards")
            organic = sum(row["exposure_type"] == "organic" for row in page_rows)
            rows.extend(dict(row, page_number=page, page_offset=offset) for row in page_rows)
            tilelist_meta.append({
                "page": page,
                "offset": offset,
                "organic_rows": organic,
                "sponsored_rows": len(page_rows) - organic,
                **{k: meta.get(k) for k in ("http_status", "body_bytes", "elapsed_seconds")},
            })
            if has_next and not organic:
                listing_warnings.append(f"page {page} cannot advance the organic offset")
                print(f"[listing/{cfg.PRODUCT}][WARN] {listing_warnings[-1]}; retrying the current offset", flush=True)
            if not has_next:
                break
            # OTTO paginates the ranked stream; ads occupy display slots without consuming its offset.
            offset += organic
            if REQUEST_SLEEP > 0:
                time.sleep(REQUEST_SLEEP)
        if not rows:
            listing_warnings.append("screen listing unavailable; trying existing API as final fallback; screen ranks are unverified")
            print(f"[listing/{cfg.PRODUCT}][WARN] {listing_warnings[-1]}", flush=True)
            organic_offset = 0
            for page in range(1, LISTING_PAGES_TO_COLLECT + 1):
                try:
                    data, _ = fetch_json(build_everglades_url(cfg.SUCHBEGRIFF, organic_offset), cfg.WARMUP_LISTING_URL)
                except ListingFetchError as exc:
                    listing_warnings.append(f"fallback page {page} request failed (HTTP {exc.status}); retaining collected rows")
                    print(f"[listing/{cfg.PRODUCT}][WARN] {listing_warnings[-1]}", flush=True)
                    break
                ranked = products_for_intent(data, "ranked")
                sponsored = products_for_intent(data, "sponsored")
                fallback_rows = []
                for exposure, products in (("organic", ranked), ("sponsored", sponsored)):
                    for product in products:
                        vid = _text(product.get("bestVariationId"))
                        fallback_rows.append({
                            "source": "topseller_api_fallback", "page_number": page,
                            "page_offset": organic_offset, "exposure_type": exposure,
                            "product_id": _text(product.get("id")), "variation_id": vid,
                            "product_url": ensure_variation_query(_abs_url(product.get("variationPath")), vid),
                            "retailer_sku_name": _text(product.get("name")),
                        })
                if not fallback_rows:
                    listing_warnings.append(f"fallback page {page} returned no products")
                    print(f"[listing/{cfg.PRODUCT}][WARN] {listing_warnings[-1]}", flush=True)
                    break
                rows.extend(fallback_rows)
                fallback_pages += 1
                if not ranked:
                    listing_warnings.append(f"fallback page {page} has no organic products to advance the offset")
                    print(f"[listing/{cfg.PRODUCT}][WARN] {listing_warnings[-1]}", flush=True)
                    break
                organic_offset += len(ranked)
                if REQUEST_SLEEP > 0:
                    time.sleep(REQUEST_SLEEP)
            if not rows and initial_error:
                raise initial_error
        assign_exposure(rows)

        seen: set[str] = set()
        for row in rows:
            variation_id = _text(row.get("variation_id"))
            if variation_id and variation_id not in seen:
                seen.add(variation_id)
                vids.append(variation_id)

        phase = "crocotile"
        for i in range(0, len(vids), CROCOTILE_BATCH_SIZE):
            batch = vids[i:i + CROCOTILE_BATCH_SIZE]
            items, batch_failed_ids = fetch_crocotile_batch(
                batch, cfg.WARMUP_LISTING_URL, crocotile_diagnostics
            )
            failed_ids.extend(batch_failed_ids)
            for item in items:
                variation_id = _text(item.get("variationId"))
                if variation_id:
                    tiles[variation_id] = item
            if REQUEST_SLEEP > 0:
                time.sleep(REQUEST_SLEEP)

        phase = "discount_stickers"
        titles = {}
        for row in rows:
            row["discount_sticker_run_id"] = run_id
            tile = tiles.get(str(row.get("variation_id") or ""))
            if tile:
                if observations := tile.get("_column_price_source"):
                    row["_column_price_source"] = json.dumps(observations, ensure_ascii=False)
                row.update({key: value for key, value in crocotile_fields(tile, row.get("retailer_sku_name")).items()
                            if value not in (None, "") or key.startswith("discount_")})
            if not row.get("discount_type_image_url"):
                continue
            key = (row.get("variation_id"), row.get("discount_type_deal_id"))
            if key not in titles:
                titles[key] = fetch_discount_title(row, cfg.SUCHBEGRIFF, cfg.WARMUP_LISTING_URL)
                if titles[key][2]:
                    print(f"[WARN][discount_type] product={cfg.PRODUCT} variation_id={key[0]} "
                          f"deal_id={key[1]} lookup_error={titles[key][2]}", flush=True)
            raw, source, error = titles[key]
            if raw and source:
                apply_campaign_title(row, raw, source)
            if error:
                row["discount_sticker_lookup_error"] = error

        phase = "write_output"
        discount_stickers = sticker_diagnostics(
            rows, cache_dir=REFERENCES_ROOT / "discount_stickers", product=cfg.PRODUCT, log=True,
        )
        write_csv(listing_csv, rows)
        finished_at = datetime.now().astimezone().isoformat(timespec="seconds")
        anomalies = [attempt for attempt in crocotile_diagnostics
                     if attempt.get("unexpected_ids") or attempt.get("invalid_rows") or attempt.get("duplicate_ids")]
        status = "completed_with_warnings" if failed_ids or anomalies or listing_warnings or discount_stickers["unknown_image_count"] else "completed"
        write_json(diagnostics_path, {
            "run_id": run_id,
            "status": status,
            "attempts": crocotile_diagnostics,
        })
        successful_crocotile_requests = [
            {
                key: attempt.get(key)
                for key in ("requested", "returned", "http_status", "body_bytes", "elapsed_seconds", "split_depth")
            }
            for attempt in crocotile_diagnostics
            if attempt.get("outcome") == "success"
        ]
        manifest = {
            **base_manifest,
            "status": status,
            "success": bool(rows),
            "listing_warnings": listing_warnings,
            "finished_at": finished_at,
            "listing_source": "topseller_api_fallback" if fallback_pages else "topseller_tilelist",
            "listing_pages_collected": fallback_pages if fallback_pages else len(tilelist_meta),
            "listing_rows": len(rows),
            "unique_variation_ids": len(vids),
            "crocotile_returned": len(tiles),
            "crocotile_complete": not failed_ids,
            "crocotile_failed_ids": failed_ids,
            "crocotile_response_anomalies": anomalies,
            "crocotile_attempt_count": len(crocotile_diagnostics),
            "crocotile_http_400_count": sum(
                1 for attempt in crocotile_diagnostics if attempt.get("http_status") == 400
            ),
            "tilelist_requests": tilelist_meta,
            "crocotile_requests": successful_crocotile_requests,
            "discount_stickers": discount_stickers,
        }
        write_json(manifest_path, manifest)
        print(
            f"[listing/{cfg.PRODUCT}] status={status} rows={len(rows)} unique={len(vids)} "
            f"crocotile={len(tiles)} failed_ids={len(failed_ids)} output={listing_csv}",
            flush=True,
        )
        return manifest
    except Exception as exc:
        finished_at = datetime.now().astimezone().isoformat(timespec="seconds")
        write_json(diagnostics_path, {
            "run_id": run_id,
            "status": "failed",
            "phase": phase,
            "attempts": crocotile_diagnostics,
        })
        error_detail = exc.as_dict() if isinstance(exc, ListingFetchError) else {
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        failure_manifest = {
            **base_manifest,
            "status": "failed",
            "success": False,
            "finished_at": finished_at,
            "failed_phase": phase,
            "error": error_detail,
            "listing_pages_collected": len(tilelist_meta),
            "listing_rows_in_memory": len(rows),
            "unique_variation_ids": len(vids),
            "crocotile_returned": len(tiles),
            "crocotile_failed_ids": failed_ids,
            "crocotile_attempt_count": len(crocotile_diagnostics),
            "crocotile_http_400_count": sum(
                1 for attempt in crocotile_diagnostics if attempt.get("http_status") == 400
            ),
            "tilelist_requests": tilelist_meta,
        }
        write_json(manifest_path, failure_manifest)
        print(
            f"[listing/{cfg.PRODUCT}] FAILED phase={phase} error={type(exc).__name__}: {exc} "
            f"manifest={manifest_path}",
            flush=True,
        )
        raise
