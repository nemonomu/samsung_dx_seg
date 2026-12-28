"""Run one Amazon category pipeline with SIEL-style JSONL merge."""
from __future__ import annotations

import argparse
import os
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any

from selenium.common.exceptions import WebDriverException

sys.path.append(str(Path(__file__).resolve().parents[2]))
from collection_receipt import collection_attempt

from common import detail, full_output, listing, merge_insert, notify, siel_logging as siel_log, targets
from common.config import BSR_TARGET, DEFAULT_SLEEP, LISTING_TARGET, run_meta
from common.io_util import category_output_root, write_json
from common.jsonl import append_jsonl


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run an Amazon.de SEG category pipeline.")
    parser.add_argument("--only", default="all", help="Comma list: listing/main,bsr,targets,detail,full,db,notify")
    parser.add_argument("--limit", type=int, default=0, help="detail: 0 = all targets")
    parser.add_argument("--max-detail", type=int, default=None, help="SIEL-compatible alias for detail limit")
    parser.add_argument("--start", type=int, default=1)
    parser.add_argument("--max-pages", type=int, default=30)
    parser.add_argument("--max-rank", type=int, default=LISTING_TARGET)
    parser.add_argument("--bsr-max-rank", type=int, default=BSR_TARGET)
    parser.add_argument("--bsr-retries", type=int, default=int(os.getenv("AMZN_BSR_RETRIES", "2")))
    parser.add_argument("--bsr-min-rank", type=int, help="Legacy option. BSR requires the full target.")
    parser.add_argument("--bsr-page-load-strategies", default=os.getenv("AMZN_BSR_PAGE_LOAD_STRATEGIES", "eager,none,eager"))
    parser.add_argument("--db-dry-run", action="store_true")
    parser.add_argument("--detail-sleep", type=float, default=DEFAULT_SLEEP)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--streaming-insert", action="store_true", help="legacy option; batch insert is used instead")
    parser.add_argument("--no-auto-insert", action="store_true", help="collect JSONL/CSV only; skip DB insert")
    parser.add_argument("--email-report", action="store_true", help="send report when email settings allow it")
    return parser.parse_args()


def _steps(value: str) -> set[str]:
    if value == "all":
        return {"listing", "bsr", "targets", "detail", "full", "db", "notify"}
    aliases = {"main": "listing"}
    return {aliases.get(s.strip(), s.strip()) for s in value.split(",") if s.strip()}


def _bsr_page_load_strategies(args: argparse.Namespace) -> list[str]:
    valid = {"normal", "eager", "none"}
    strategies = [s.strip().lower() for s in (args.bsr_page_load_strategies or "").split(",") if s.strip()]
    strategies = [s for s in strategies if s in valid]
    return strategies or ["eager", "none", "eager"]


def _require_complete_detail(manifest: dict[str, Any]) -> None:
    """Block downstream output/DB work unless every selected PDP completed."""
    rows = manifest.get("rows")
    targets_count = manifest.get("targets")
    if (
        manifest.get("success") is not True
        or not isinstance(targets_count, int)
        or isinstance(targets_count, bool)
        or targets_count <= 0
        or rows != targets_count
    ):
        raise RuntimeError(
            "detail completeness gate failed: "
            f"success={manifest.get('success')} rows={rows} targets={targets_count}"
        )


def _emit_error(emit, *, stage: str, product: str, message: str, **extra: Any) -> None:
    rec = {
        "stage": stage,
        "product": product,
        "_error": extra.pop("_error", stage + " failed"),
        "message": message,
        "crawl_datetime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    rec.update(extra)
    emit(rec)


def _run_bsr_with_retries(cfg, args: argparse.Namespace, *, batch_id: str, emit) -> list[dict[str, Any]]:
    expected = args.bsr_max_rank if args.bsr_max_rank > 0 else BSR_TARGET
    strategies = _bsr_page_load_strategies(args)
    attempts = min(3, max(1, args.bsr_retries + 1))
    if getattr(args, "bsr_min_rank", None) not in (None, expected):
        siel_log.run_log(f"stage=bsr ignoring legacy --bsr-min-rank, full target required={expected}", "WARNING")
    summaries = []
    accepted = []
    for attempt in range(1, attempts + 1):
        strategy = strategies[(attempt - 1) % len(strategies)]
        context = f"stage=bsr product={cfg.PRODUCT} attempt={attempt}/{attempts}"
        message = f"{context} isolated driver start expected={expected} page_load_strategy={strategy}"
        siel_log.run_log(message)
        print(message, file=sys.stderr, flush=True)
        try:
            manifest = listing.run(
                cfg, sort="bsr", target=expected, max_pages=args.max_pages,
                batch_id=batch_id, emit=None, headless=args.headless, page_load_strategy=strategy,
            )
        except WebDriverException as exc:
            # Startup and driver failures outside fetch() also consume a browser attempt.
            siel_log.run_log(f"{context} browser failed: {str(exc)[:240]}", "ERROR")
            manifest = {"success": False, "failure_reason": type(exc).__name__, "rows_data": [], "pages": []}
        rows = manifest["rows_data"]
        pages = manifest["pages"]
        page = pages[-1] if pages else {}
        checks = page.get("retry_attempts", [])
        check = checks[-1] if checks else {}
        reason = manifest.get("failure_reason")
        if not reason and (not manifest["success"] or len(rows) != expected):
            reason = "incomplete_bsr"
        summaries.append({
            "attempt": attempt, "strategy": strategy, "rows": len(rows),
            "failed_page": manifest.get("failed_page"), "reason": reason, "pages": pages,
        })
        siel_log.run_log(f"{context} isolated driver closed accepted_rows={len(rows)}")
        if not reason:
            accepted = rows
            break
        failure = (
            f"page={manifest.get('failed_page')} reason={reason} "
            f"page_expected={check.get('expected')} page_collected={check.get('rows')} "
            f"accepted_rows={len(rows)} target={expected}"
        )
        siel_log.run_log(f"{context} {failure}", "ERROR" if attempt == attempts else "WARNING")
        if attempt < attempts:
            time.sleep(min(10, 2 * attempt))

    out = category_output_root(cfg.PRODUCT)
    write_json(out / "step01_listing_bsr_retry_manifest.json", {
        "run_type": "bsr_retry", "product": cfg.PRODUCT,
        "required": expected, "expected": expected,
        "best_rows": max(summary["rows"] for summary in summaries),
        "attempts": summaries, "success": bool(accepted),
        "output": str(out / "amzn_listing_bsr.csv"),
    })
    if not accepted:
        message = f"BSR failed after {attempts} attempts: {failure}"
        _emit_error(emit, stage="listing_error", product=cfg.PRODUCT, message=message,
                    error_stage="bsr", page_no=manifest.get("failed_page"), source_url=page.get("url"),
                    _error="listing page load failed", batch_id=batch_id)
        raise RuntimeError(message)
    for row in accepted:
        emit(row)
    return accepted


def run(cfg, args: argparse.Namespace | None = None) -> int:
    args = args or parse_args()
    steps = _steps(args.only)
    if steps == {"notify"}:
        return _run(cfg, args, None, None)
    meta = run_meta("a")
    full = (args.only == "all" and not args.db_dry_run and not args.no_auto_insert
            and args.start == 1 and args.limit == 0 and args.max_detail is None
            and args.max_rank == LISTING_TARGET and args.bsr_max_rank == BSR_TARGET
            and args.max_pages == 30)
    with collection_attempt("SEG", cfg.PRODUCT, "Amazon", datetime.now().date(),
                            meta["batch_id"], enabled=full) as attempt:
        return _run(cfg, args, meta, attempt)


def _run(cfg, args, meta, attempt):
    steps = _steps(args.only)
    out = category_output_root(cfg.PRODUCT)
    out.mkdir(parents=True, exist_ok=True)
    if steps == {"notify"} and (out / "step00_run_manifest.json").exists():
        siel_log.setup_run(cfg.PRODUCT)
        siel_log.run_log(f"stage=notify product={cfg.PRODUCT} start")
        notify_manifest = notify.run(cfg)
        siel_log.run_log(
            f"stage=notify product={cfg.PRODUCT} done severity={notify_manifest.get('severity')} "
            f"sent={notify_manifest.get('sent')} error={notify_manifest.get('error')}"
        )
        return 0
    meta = meta or run_meta("a")
    batch_id = meta["batch_id"]
    jsonl_path = out / f"amzn_{cfg.PRODUCT.lower()}_run_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl"
    run_log_path = siel_log.setup_run(cfg.PRODUCT, jsonl_path)
    siel_log.run_log(f"product={cfg.PRODUCT.lower()} start stages={sorted(steps)}")
    run_manifest = {
        "run_type": "run",
        "product": cfg.PRODUCT,
        "batch_id": batch_id,
        "jsonl_path": str(jsonl_path),
        "run_log_path": str(run_log_path),
        "steps": sorted(steps),
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    write_json(out / "step00_run_manifest.json", run_manifest)

    if args.streaming_insert:
        siel_log.run_log(
            "streaming insert is disabled for safe all-or-nothing detail loads; using batch insert",
            "WARNING",
        )

    def emit(record: dict[str, Any]) -> None:
        if record.get("batch_id") in (None, "") and record.get("stage") in {"main", "bsr", "detail"}:
            record["batch_id"] = batch_id
        append_jsonl(jsonl_path, record)
        siel_log.log_record_event(record)

    status = 0
    fatal_error: Exception | None = None
    shared_session = None
    detail_manifest: dict[str, Any] | None = None

    def close_shared_session(reason: str) -> None:
        nonlocal shared_session
        if shared_session is None:
            return
        siel_log.run_log(f"shared driver close reason={reason}")
        shared_session.close()
        shared_session = None

    try:
        try:
            if "listing" in steps:
                from common.browser import AmazonBrowserSession
                if shared_session is None:
                    shared_session = AmazonBrowserSession(
                        postal_code=getattr(cfg, "POSTAL_CODE", "10117"),
                        sleep=DEFAULT_SLEEP,
                        headless=args.headless,
                    )
                siel_log.run_log(f"stage=main product={cfg.PRODUCT} start")
                main_manifest = listing.run(
                    cfg,
                    sort="main",
                    target=args.max_rank,
                    max_pages=args.max_pages,
                    batch_id=batch_id,
                    emit=emit,
                    headless=args.headless,
                    session=shared_session,
                )
                if main_manifest.get("success") is not True:
                    raise listing.MainListingUnavailableError(
                        f"main listing incomplete: page={main_manifest.get('failed_page')} "
                        f"reason={main_manifest.get('failure_reason')} rows={main_manifest.get('rows')}"
                    )
                siel_log.run_log(f"stage=main product={cfg.PRODUCT} done")
            if "bsr" in steps:
                close_shared_session("before_isolated_bsr")
                siel_log.run_log(f"stage=bsr product={cfg.PRODUCT} start")
                _run_bsr_with_retries(cfg, args, batch_id=batch_id, emit=emit)
                siel_log.run_log(f"stage=bsr product={cfg.PRODUCT} done")
            if "targets" in steps:
                siel_log.run_log(f"stage=targets product={cfg.PRODUCT} start")
                targets_manifest = targets.run(cfg)
                siel_log.run_log(f"stage=targets product={cfg.PRODUCT} done unique={targets_manifest.get('unique_targets')}")
            if "detail" in steps:
                from common.browser import AmazonBrowserSession
                if shared_session is None:
                    shared_session = AmazonBrowserSession(
                        postal_code=getattr(cfg, "POSTAL_CODE", "10117"),
                        sleep=args.detail_sleep,
                        headless=args.headless,
                    )
                detail_limit = args.limit
                if getattr(args, "max_detail", None) is not None:
                    detail_limit = args.max_detail or 0
                siel_log.run_log(f"stage=detail product={cfg.PRODUCT} start")
                detail_manifest = detail.run(
                    cfg,
                    limit=detail_limit,
                    start=args.start,
                    batch_id=batch_id,
                    emit=emit,
                    headless=args.headless,
                    sleep=args.detail_sleep,
                    session=shared_session,
                )
                _require_complete_detail(detail_manifest)
                siel_log.run_log(f"stage=detail product={cfg.PRODUCT} done records={detail_manifest.get('rows')}")
            if "full" in steps:
                siel_log.run_log(f"stage=full product={cfg.PRODUCT} start")
                full_manifest = full_output.run(cfg)
                siel_log.run_log(f"stage=full product={cfg.PRODUCT} done rows={full_manifest.get('output_rows')}")
            if "db" in steps and not args.no_auto_insert:
                siel_log.run_log(f"stage=db product={cfg.PRODUCT} start")
                expected_rows = detail_manifest.get("rows") if detail_manifest is not None else None
                manifest = merge_insert.insert_jsonl(
                    cfg,
                    jsonl_path,
                    dry_run=args.db_dry_run,
                    expected_rows=expected_rows,
                    **({"attempt": attempt} if attempt and attempt.root else {}),
                )
                manifest["stage"] = "db_insert_summary"
                manifest["run_log_path"] = str(run_log_path)
                emit(manifest)
                siel_log.run_log(f"stage=db product={cfg.PRODUCT} done")
        except Exception as exc:  # noqa: BLE001
            status = 1
            fatal_error = exc
            siel_log.run_log(f"product={cfg.PRODUCT} failed: {type(exc).__name__}: {exc}", "ERROR")
            siel_log.run_log(traceback.format_exc(), "ERROR")
            _emit_error(
                emit,
                stage="run_error",
                product=cfg.PRODUCT,
                message=repr(exc),
                _error="product run failed",
                _fatal=True,
            )
        if "notify" in steps or args.email_report:
            siel_log.run_log(f"stage=notify product={cfg.PRODUCT} start")
            notify_manifest = notify.run(cfg)
            siel_log.run_log(
                f"stage=notify product={cfg.PRODUCT} done severity={notify_manifest.get('severity')} "
                f"sent={notify_manifest.get('sent')} error={notify_manifest.get('error')}"
            )
    finally:
        close_shared_session("pipeline_done")
    if fatal_error:
        print(f"[run/{cfg.PRODUCT}] FAILED: {fatal_error!r}", file=sys.stderr, flush=True)
    else:
        siel_log.run_log(f"product={cfg.PRODUCT.lower()} done status={status}")
    return status
