"""Step01/BSR: collect Amazon listing pages into per-source CSVs/JSONL."""
from __future__ import annotations

import argparse
import os
import time
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
from selenium.common.exceptions import WebDriverException

from common import parsers, selectors as selector_api, siel_logging as siel_log
from common.config import BSR_TARGET, DEFAULT_SLEEP, DEFAULT_TIMEOUT, LISTING_TARGET
from common.http import add_query, save_text
from common.io_util import category_output_root, category_reference_root, ensure_dirs, write_csv, write_json
from common.listing_archive import ListingArchive


class MainListingUnavailableError(RuntimeError):
    """Raised when a main listing page cannot be recovered safely."""


def page_url(cfg, sort: str, page: int) -> str:
    if sort == "bsr":
        return cfg.BSR_URL if page <= 1 else add_query(cfg.BSR_URL, pg=page)
    return cfg.MAIN_URL if page <= 1 else add_query(cfg.MAIN_URL, page=page)


def _crawl_datetime() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "y", "on"}


def _env_float(name: str, default: float = 0.0) -> float:
    try:
        return float(os.getenv(name, str(default)) or default)
    except ValueError:
        return default


_LISTING_NORMALIZE_FIELDS = {
    "final_sku_price",
    "original_sku_price",
    "discount_type",
    "sku_popularity",
    "sku_status",
    "star_rating",
    "count_of_star_ratings",
    "number_of_units_purchased_past_month",
    "available_quantity_for_purchase",
    "inventory_status",
}


def _main_page_failure_reason(resp: dict[str, Any], parsed: list[dict[str, Any]]) -> str | None:
    """Return why a main listing page is unsafe to accept."""
    error = str(resp.get("error") or "").strip()
    if error:
        return error
    if resp.get("status") != 200:
        return f"status_{resp.get('status')}"
    if not parsed:
        return "listing_cards_empty"
    return None


def _main_last_page(resp: dict[str, Any], parsed: list[dict[str, Any]]) -> bool:
    """Require valid cards and an explicitly disabled next-page control."""
    if _main_page_failure_reason(resp, parsed):
        return False
    soup = BeautifulSoup(resp.get("text") or "", "html.parser")
    disabled_next = soup.select_one(
        '.s-pagination-next.s-pagination-disabled, '
        '.s-pagination-next[aria-disabled="true"]'
    )
    enabled_next = soup.select_one(
        'a.s-pagination-next[href]:not(.s-pagination-disabled):not([aria-disabled="true"])'
    )
    return disabled_next is not None and enabled_next is None


def _bsr_page_error(resp: dict, requested: str, page: int) -> str | None:
    """Require the requested best-seller category, page and a rendered BSR grid."""
    if resp.get("error") or resp.get("status") != 200:
        return resp.get("error") or f"status_{resp.get('status')}"
    expected = urlsplit(requested)
    actual = urlsplit(resp["url"])
    category = expected.path.split("/ref=")[0].rstrip("/")
    if (actual.hostname != expected.hostname
            or actual.path.split("/ref=")[0].rstrip("/") != category):
        return "wrong_bsr_category"
    if parse_qs(actual.query, keep_blank_values=True).get("pg", ["1"]) != [str(page)]:
        return "wrong_bsr_page"
    soup = BeautifulSoup(resp["text"], "lxml")
    active = soup.select_one(".a-pagination .a-selected, .s-pagination-selected")
    selected = active.get_text(strip=True) if active else ""
    if selected.isdecimal() and int(selected) != page:
        return "wrong_bsr_page"
    if not soup.select_one('[id^="gridItemRoot"], .zg-grid-general-faceout, .p13n-gridRow, #zg-center-div, #zg-right-col'):
        return "missing_bsr_grid"
    return None


def _collect_bsr_page(session, url: str, page: int, target: int, previous: list[dict],
                      selectors: dict, logger, archive: ListingArchive | None):
    """Allow one URL correction and one refresh before restarting the entire BSR run."""
    offset = (page - 1) * 50
    expected = min(50, target - offset)
    prior_asins = {row["asin"] for row in previous}
    options = dict(scroll_ratio=0.85, scroll_max_scrolls=10,
                   post_load_sleep=_env_float("AMZN_BSR_POST_GET_WAIT", 8.0))
    attempts = []
    mode = "initial"
    while True:
        if mode == "reopen":
            resp = session.refetch(url, **options)
        elif mode == "refresh":
            resp = session.fetch(url, refresh=True, **options)
        else:
            resp = session.fetch(url, **options)
        reason = _bsr_page_error(resp, url, page)
        parsed = []
        if not reason:
            parsed = selector_api.extract_bsr_cards_siel(
                session.driver, selectors, start_rank=offset + 1, expected_count=expected, logger=logger,
            )
            # Capture the final DOM after lazy loading, including redirects during scrolling.
            try:
                html = session.driver.page_source
                current_url = session.driver.current_url
                if html != resp["text"] or current_url != resp["url"]:
                    resp.update(url=current_url, text=html, bytes=len(html.encode("utf-8")))
                    reason = _bsr_page_error(resp, url, page)
            except WebDriverException as exc:
                reason = f"bsr_browser_error:{type(exc).__name__}"
        raw_html = archive.save(page, len(attempts) + 1, resp["text"]) if archive else ""
        if not reason:
            asins = {row.get("asin") for row in parsed}
            if len(parsed) < expected:
                reason = "insufficient_products"
            elif len(parsed) > 50:
                reason = "too_many_products"
            elif not all(asins) or len(asins) != len(parsed) or prior_asins.intersection(asins):
                reason = "duplicate_or_missing_asin"
        attempts.append(dict(attempt=len(attempts) + 1, mode=mode, url=resp["url"], status=resp["status"],
                             bytes=resp["bytes"], rows=len(parsed), expected=expected,
                             reason=reason, raw_html=raw_html))
        if not reason:
            if mode != "initial":
                logger.info("bsr page=%d recovered mode=%s records=%d", page, mode, len(parsed))
            return resp, parsed[:expected], raw_html, attempts, None
        action = "refresh" if reason in {
            "insufficient_products", "too_many_products", "duplicate_or_missing_asin"
        } else "reopen"
        if any(previous_attempt["mode"] == action for previous_attempt in attempts):
            action = "stop"
        logger.warning(
            "bsr page=%d mode=%s expected=%d collected=%d reason=%s loaded_url=%s next=%s",
            page, mode, expected, len(parsed), reason, resp["url"], action,
        )
        if action == "stop":
            resp["error"] = reason
            return resp, [], raw_html, attempts, reason
        mode = action


def _normalize_listing_row(row: dict[str, Any]) -> dict[str, Any]:
    for key in list(row.keys()):
        if key in _LISTING_NORMALIZE_FIELDS:
            row[key] = selector_api.normalize_field(key, row.get(key))
    return row


def _apply_record_meta(cfg, row: dict[str, Any], *, sort: str, page: int, source_url: str,
                       batch_id: str | None) -> dict[str, Any]:
    row.update({
        "account_name": getattr(cfg, "ACCOUNT_NAME", "Amazon.de"),
        "product": getattr(cfg, "PRODUCT", "").upper(),
        "stage": sort,
        "page_no": page,
        "source_url": source_url,
        "batch_id": batch_id,
        "crawl_datetime": _crawl_datetime(),
    })
    return row


def run(cfg, *, sort: str = "main", target: int | None = None, max_pages: int = 30,
        timeout: int = DEFAULT_TIMEOUT, sleep: float = DEFAULT_SLEEP, input_html: str = "",
        batch_id: str | None = None, emit=None, headless: bool | None = None,
        page_load_strategy: str | None = None, session: Any | None = None,
        save_html: bool | None = None) -> dict[str, Any]:
    del timeout  # Selenium session owns page timeouts.
    ensure_dirs(cfg.PRODUCT)
    out = category_output_root(cfg.PRODUCT)
    ref = category_reference_root(cfg.PRODUCT) / "listing" / f"{sort}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    target = target or (BSR_TARGET if sort == "bsr" else LISTING_TARGET)
    selector_map = selector_api.load_selectors(sort, domain=cfg.PRODUCT.lower())
    logger, _html_path = siel_log.setup(getattr(cfg, "ACCOUNT_NAME", "Amazon.de"), cfg.PRODUCT.lower(), sort)
    siel_log.log_selectors(logger, selector_map)
    if batch_id:
        logger.info("batch_id=%s", batch_id)
    rows: list[dict[str, Any]] = []
    pages = []
    fatal_main_reason: str | None = None
    listing_failure: str | None = None
    stop_reason = "page_limit_reached"
    warmup_summary: dict[str, Any] | None = None
    # Keep the optional reference dumps separate from the rolling listing archive.
    archive = ListingArchive(cfg.PRODUCT, sort, logger) if not input_html and save_html is not False else None
    save_html = _truthy(os.getenv("AMZN_SAVE_HTML")) if save_html is None else save_html

    def save_reference(path, html):
        try:
            save_text(path, html)
            return str(path)
        except OSError as exc:
            logger.warning("listing reference save failed for %s: %s", path, exc)
            return ""

    inter_page_sleep = _env_float("AMZN_INTER_PAGE_SLEEP", 0.0)
    own_session = False
    logger.info(
        "save_html=%s listing_archive=%s shared_session=%s inter_page_sleep=%s",
        save_html, archive.folder if archive else None, session is not None, inter_page_sleep,
    )

    try:
        if input_html:
            html = open(input_html, encoding="utf-8", errors="replace").read()
            rows = parsers.parse_bsr_html(html) if sort == "bsr" else parsers.parse_listing_html(html, page=1, sort=sort)
            rows = [_apply_record_meta(cfg, _normalize_listing_row(r), sort=sort, page=1, source_url=input_html, batch_id=batch_id) for r in rows]
            pages.append({"page": 1, "url": input_html, "status": "file", "parsed_rows": len(rows)})
            logger.info("page=%d file=%s records=%d", 1, input_html, len(rows))
        else:
            if session is None:
                from common.browser import AmazonBrowserSession
                session = AmazonBrowserSession(
                    postal_code=getattr(cfg, "POSTAL_CODE", "10117"),
                    sleep=sleep,
                    headless=headless,
                    page_load_strategy=page_load_strategy,
                )
                own_session = True
            if sort == "main":
                logger.info("main warmup start url=https://www.amazon.de/")
                warmup_result = session.warm_up("https://www.amazon.de/")
                warmup_summary = {
                    "url": warmup_result.get("url"),
                    "status": warmup_result.get("status"),
                    "bytes": warmup_result.get("bytes"),
                    "error": warmup_result.get("error"),
                }
                logger.info(
                    "main warmup done status=%s bytes=%s error=%s",
                    warmup_summary["status"], warmup_summary["bytes"], warmup_summary["error"],
                )
            page_limit = min(max_pages, max(1, (target + 49) // 50)) if sort == "bsr" else max_pages
            for page in range(1, page_limit + 1):
                url = page_url(cfg, sort, page)
                logger.info("page=%d url=%s", page, url)
                if sort == "bsr":
                    resp, parsed, raw_html, retry_attempts, listing_failure = _collect_bsr_page(
                        session, url, page, target, rows, selector_map, logger, archive,
                    )
                    if save_html:
                        save_reference(ref / f"page_{page:02d}.html", resp["text"])
                else:
                    resp = session.fetch(
                        url, scroll_ratio=1.0, scroll_max_scrolls=8, post_load_sleep=max(sleep, 3.0),
                    )
                    raw_html = archive.save(page, 1, resp.get("text")) if archive else ""
                    if save_html:
                        save_reference(ref / f"page_{page:02d}.html", resp["text"])
                    start_rank = len(rows) + 1
                    parsed = (
                        selector_api.extract_cards(session.driver, selector_map, sort=sort, start_rank=start_rank)
                        if session.driver is not None else []
                    )
                    retry_attempts = []
                    failure_reason = _main_page_failure_reason(resp, parsed)
                    if failure_reason:
                        first_diagnostic = ref / f"page_{page:02d}_attempt_1_error.html"
                        retry_attempts.append({
                            "attempt": 1,
                            "mode": "initial",
                            "status": resp.get("status"),
                            "bytes": resp.get("bytes"),
                            "rows": len(parsed),
                            "error": resp.get("error"),
                            "reason": failure_reason,
                            "diagnostic_html": save_reference(first_diagnostic, resp.get("text") or ""),
                        })
                        logger.warning(
                            "page=%d main retry requested attempt=1/3 mode=initial reason=%s "
                            "status=%s records=%d bytes=%s",
                            page, failure_reason, resp.get("status"), len(parsed), resp.get("bytes"),
                        )

                        resp = session.refetch(
                            url,
                            wait_range=(5.0, 10.0),
                            scroll_ratio=1.0,
                            scroll_max_scrolls=8,
                            post_load_sleep=max(sleep, 3.0),
                        )
                        raw_html = archive.save(page, 2, resp.get("text")) if archive else ""
                        parsed = (
                            selector_api.extract_cards(
                                session.driver, selector_map, sort=sort, start_rank=start_rank,
                            )
                            if session.driver is not None else []
                        )
                        failure_reason = _main_page_failure_reason(resp, parsed)
                        retry_attempts.append({
                            "attempt": 2,
                            "mode": "same_session",
                            "status": resp.get("status"),
                            "bytes": resp.get("bytes"),
                            "rows": len(parsed),
                            "error": resp.get("error"),
                            "reason": failure_reason,
                        })

                        if failure_reason:
                            second_diagnostic = ref / f"page_{page:02d}_attempt_2_error.html"
                            retry_attempts[-1]["diagnostic_html"] = save_reference(second_diagnostic, resp.get("text") or "")
                            logger.warning(
                                "page=%d main retry requested attempt=2/3 mode=same_session reason=%s "
                                "status=%s records=%d bytes=%s",
                                page, failure_reason, resp.get("status"), len(parsed), resp.get("bytes"),
                            )
                            session.restart("main_listing_recovery")
                            restart_warmup = session.warm_up("https://www.amazon.de/")
                            resp = session.fetch(
                                url,
                                scroll_ratio=1.0,
                                scroll_max_scrolls=8,
                                post_load_sleep=max(sleep, 3.0),
                            )
                            raw_html = archive.save(page, 3, resp.get("text")) if archive else ""
                            parsed = (
                                selector_api.extract_cards(
                                    session.driver, selector_map, sort=sort, start_rank=start_rank,
                                )
                                if session.driver is not None else []
                            )
                            failure_reason = _main_page_failure_reason(resp, parsed)
                            retry_attempts.append({
                                "attempt": 3,
                                "mode": "new_session",
                                "status": resp.get("status"),
                                "bytes": resp.get("bytes"),
                                "rows": len(parsed),
                                "error": resp.get("error"),
                                "reason": failure_reason,
                                "warmup": {
                                    "url": restart_warmup.get("url"),
                                    "status": restart_warmup.get("status"),
                                    "bytes": restart_warmup.get("bytes"),
                                    "error": restart_warmup.get("error"),
                                },
                            })
                            if failure_reason:
                                final_diagnostic = ref / f"page_{page:02d}_attempt_3_error.html"
                                retry_attempts[-1]["diagnostic_html"] = save_reference(final_diagnostic, resp.get("text") or "")
                                logger.error(
                                    "page=%d main recovery exhausted reason=%s status=%s records=%d bytes=%s",
                                    page, failure_reason, resp.get("status"), len(parsed), resp.get("bytes"),
                                )
                                listing_failure = failure_reason
                                if not rows:
                                    fatal_main_reason = failure_reason
                                parsed = []
                            else:
                                logger.info(
                                    "page=%d main recovered attempt=3/3 mode=new_session records=%d bytes=%s",
                                    page, len(parsed), resp.get("bytes"),
                                )
                        else:
                            logger.info(
                                "page=%d main recovered attempt=2/3 mode=same_session records=%d bytes=%s",
                                page, len(parsed), resp.get("bytes"),
                            )
                parsed = [
                    _apply_record_meta(cfg, _normalize_listing_row(r), sort=sort, page=page, source_url=resp["url"], batch_id=batch_id)
                    for r in parsed
                ]
                rows.extend(parsed)
                pages.append({
                    "page": page,
                    "url": resp["url"],
                    "status": resp["status"],
                    "bytes": resp["bytes"],
                    "parsed_rows": len(parsed),
                    "raw_html": raw_html,
                    "error": resp["error"],
                    "retry_attempts": retry_attempts,
                })
                logger.info("page=%d status=%s records=%d total=%d bytes=%s error=%s", page, resp["status"], len(parsed), len(rows), resp["bytes"], resp["error"])
                print(f"[listing/{cfg.PRODUCT}/{sort}] page={page} status={resp['status']} parsed={len(parsed)} total={len(rows)}", flush=True)
                if listing_failure:
                    stop_reason = "page_failed"
                    break
                if len(rows) >= target:
                    stop_reason = "target_reached"
                    break
                if sort == "main" and _main_last_page(resp, parsed):
                    stop_reason = "last_page"
                    break
                if inter_page_sleep > 0:
                    time.sleep(inter_page_sleep)
    finally:
        if own_session and session is not None:
            session.close()

    rows = rows[:target]
    if not input_html and stop_reason == "page_limit_reached":
        listing_failure = "page_limit_reached"
    if listing_failure and emit:
        last_page = pages[-1] if pages else {}
        emit({
            "stage": "listing_error",
            "error_stage": sort,
            "product": cfg.PRODUCT,
            "batch_id": batch_id,
            "page_no": last_page.get("page"),
            "source_url": last_page.get("url"),
            "_error": "listing page load failed",
            "message": (
                f"{sort} listing incomplete: page={last_page.get('page')} "
                f"reason={listing_failure}; collected={len(rows)} target={target}; "
                "remaining pages were not collected"
            ),
        })
    output_rows = [] if sort == "bsr" and listing_failure else rows
    for row in output_rows:
        siel_log.warn_price_logic(logger, row)
        siel_log.log_record_summary(logger, row)
        if emit:
            emit(row)
    path = out / f"amzn_listing_{sort}.csv"
    write_csv(path, output_rows)
    manifest = {
        "run_type": f"listing_{sort}",
        "product": cfg.PRODUCT,
        "target": target,
        "rows": len(rows),
        "output": str(path),
        "raw_dir": str(archive.folder) if archive and archive.folder else "",
        "raw_saved": bool(pages) and all(p.get("raw_html") for p in pages),
        "raw_pages_saved": sum(bool(p.get("raw_html")) for p in pages),
        "pages": pages,
        "success": listing_failure is None,
        "failure_reason": listing_failure,
        "stop_reason": "input_html" if input_html else stop_reason,
        "failed_page": pages[-1]["page"] if listing_failure and pages else None,
        "warmup": warmup_summary,
        "selector_source": "db_xpath",
    }
    write_json(out / f"step01_listing_{sort}_manifest.json", manifest)
    if listing_failure:
        logger.error(
            "=== incomplete: records=%d page=%s reason=%s batch_id=%s ===",
            len(rows), manifest["failed_page"], listing_failure, batch_id,
        )
    else:
        logger.info("=== done: records=%d batch_id=%s ===", len(rows), batch_id)
    manifest["rows_data"] = rows
    if fatal_main_reason:
        raise MainListingUnavailableError(
            f"main listing unavailable after 3 attempts: {fatal_main_reason}"
        )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--product", choices=["TV"], default="TV")
    parser.add_argument("--sort", choices=["main", "bsr"], default="main")
    parser.add_argument("--target", type=int, default=0)
    parser.add_argument("--max-pages", type=int, default=30)
    parser.add_argument("--input-html", default="")
    args = parser.parse_args()
    from TV import config
    result = run(config, sort=args.sort, target=args.target or None, max_pages=args.max_pages, input_html=args.input_html)
    return 0 if result["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
