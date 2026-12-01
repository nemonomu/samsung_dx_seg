"""Step15 (shared): build the per-product crawl report and optionally email it.

Mirrors OTTO common/notify.py. Reads mmkt_full_output.csv + the step14 manifest,
summarizes rank coverage + null fields + issues, writes mmkt_email_report.txt, and
emails it via the SEG_* SMTP settings when SEG_EMAIL_NOTIFY is truthy (and not
SEG_EMAIL_DRY_RUN). Product-aware via cfg.SPEC_FIELDS / cfg.OUTPUT_ROOT.

  python -m common.notify --product tv
"""
from __future__ import annotations

import argparse
import importlib
import json
import re
import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from common.config import ACCOUNT_NAME, env_value, read_csv, write_json
from common.listing_policy import is_banner_ad

# Fields whose all-null state is worth flagging (MMKT set — excludes OTTO-only
# sku_popularity / recommendation_intent which MMKT never collects).
NULL_BASE = [
    "item", "product_url", "retailer_sku_name", "final_sku_price", "original_sku_price",
    "savings", "discount_type",
    "delivery_availability", "pick_up_availability", "sku",
]
NULL_TAIL = [
    "retailer_sku_name_similar", "star_rating", "count_of_star_ratings",
    "count_of_reviews", "summarized_review_content", "detailed_review_content",
]


def load_cfg(product: str):
    return importlib.import_module(f"{product}.config")


def _truthy(v) -> bool:
    return str(v or "").strip().lower() in {"1", "true", "yes", "y", "on"}


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


# A row "got its PDP detail" if a comparison/PDP-only field came back. Ratings
# are deliberately excluded because step09 may recover them from listing JSON-LD;
# counting those would hide a Cloudflare-blocked detail run.
def _detail_present(r: dict, spec_fields: list[str]) -> bool:
    keys = ["sku", "delivery_availability", *spec_fields]
    return any((r.get(k) or "").strip() for k in keys)


def build_report(cfg, rows: list[dict]) -> tuple[str, str]:
    out = cfg.OUTPUT_ROOT
    listing = _read_json(out / "mmkt_step01_listing_main_manifest.json")
    bsr_listing = _read_json(out / "mmkt_step01_listing_bsr_manifest.json")
    step02 = _read_json(out / "mmkt_step02_pdp_detail_manifest.json")
    full = _read_json(out / "step09_full_output_manifest.json")
    db = _read_json(out / "step14_db_save_manifest.json")
    total = len(rows)
    main_expected = listing.get("target", cfg.MAIN_TARGET_UNIQUE)
    bsr_expected = bsr_listing.get("target", cfg.BSR_TARGET_RANK)
    main_present = sum(1 for r in rows if (r.get("main_rank") or "").strip())
    bsr_present = sum(1 for r in rows if (r.get("bsr_rank") or "").strip())

    spec_fields = list(cfg.SPEC_FIELDS)
    detail_present = sum(1 for r in rows if _detail_present(r, spec_fields))
    detail_ratio = (detail_present / total) if total else 0.0
    min_ratio = float(env_value("SEG_DETAIL_MIN_RATIO", "0.90") or "0.90")

    null_fields_check = NULL_BASE + spec_fields + NULL_TAIL
    null_fields = [f for f in null_fields_check if not any((r.get(f) or "").strip() for r in rows)]

    has_review_collection = "review_collection" in step02
    review_collection = step02.get("review_collection") or {}
    review_partial = int(review_collection.get("partial") or 0)
    review_complete = int(review_collection.get("complete") or max(0, total - review_partial))
    review_recovered = int(review_collection.get("recovered_after_retry") or 0)
    partial_items = list(step02.get("review_partial_items") or [])

    sponsored_monitoring = listing.get("sponsored_monitoring") or {}
    raw_gesponsert = int(sponsored_monitoring.get("raw_gesponsert_occurrences") or 0)
    visible_sponsored_labels = int(sponsored_monitoring.get("visible_label_occurrences") or 0)
    unmapped_sponsored_labels = int(sponsored_monitoring.get("unmapped_label_occurrences") or 0)
    mapped_sponsored_ids = int(sponsored_monitoring.get("mapped_product_id_count") or 0)
    unmatched_sponsored_ids = int(sponsored_monitoring.get("unmatched_product_id_count") or 0)
    final_sponsored_rows = sum(
        1 for row in rows if (row.get("sku_status") or "").strip() == "Sponsored"
    )

    # Step09 retains the raw labels; step14 also covers standalone legacy loads.
    # Report only SKUs present in this output, and do not count both steps twice.
    output_ids = {str(row.get("item") or "").strip() for row in rows}
    output_batches = {str(row.get("batch_id") or "").strip() for row in rows} - {""}
    discount_items_by_id = {}
    for manifest in (full, db):
        manifest_batches = set(manifest.get("batch_ids") or [])
        if output_batches and manifest_batches and output_batches != manifest_batches:
            continue
        for item in (manifest.get("discount_translation") or {}).get("items", []):
            sku_id = str(item.get("sku_id") or "").strip()
            if sku_id and sku_id in output_ids:
                discount_items_by_id[sku_id] = item
    discount_items = list(discount_items_by_id.values())
    discount_all_unknown = sum(bool(item.get("all_untranslated")) for item in discount_items)

    issues = []
    if discount_all_unknown:
        issues.append(f"discount_type all untranslated -> NULL: {discount_all_unknown} SKU(s)")
    main_complete_count = (listing.get("written_rows")
                           if listing.get("success") and listing.get("stop_reason") == "last_page"
                           else main_expected)
    bsr_complete_count = (bsr_listing.get("written_rows")
                          if bsr_listing.get("success") and bsr_listing.get("stop_reason") == "last_page"
                          else bsr_expected)
    if main_present != main_complete_count:
        issues.append(f"main_rank {main_present}/{main_expected}")
    if bsr_present != bsr_complete_count:
        issues.append(f"bsr_rank {bsr_present}/{bsr_expected}")
    if total and detail_ratio < min_ratio:
        issues.append(f"detail collection low {detail_present}/{total} ({detail_ratio:.0%})")
    if review_partial:
        issues.append(f"review_partial {review_partial}/{total}")
    for name, manifest in (("main", listing), ("bsr", bsr_listing)):
        if manifest.get("success") is False:
            issues.append(f"{name} listing failed: {manifest.get('stop_reason') or 'unknown'}")
    final_banner_rows = sum(is_banner_ad(row) for row in rows)
    if final_banner_rows:
        issues.append(f"banner advertisements remain in final output: {final_banner_rows}")
    for name, manifest in (("main", listing), ("bsr", bsr_listing)):
        count = int((manifest.get("sponsored_monitoring") or {}).get("final_banner_ad_rows") or 0)
        if count:
            issues.append(f"{name} listing contains banner advertisements: {count}")
    if unmatched_sponsored_ids:
        issues.append(
            f"sponsored product-id mapping mismatch {unmatched_sponsored_ids} id(s)"
        )
    if unmapped_sponsored_labels:
        issues.append(
            f"sponsored labels without one product id {unmapped_sponsored_labels} label(s)"
        )
    for source, mf in (("step02", step02), ("full", full)):
        missing_primary = int(mf.get("rows_missing_primary_spec") or 0)
        if missing_primary:
            issues.append(f"{source} primary spec NULL {missing_primary}/{total}")
        fetch_errors = int(mf.get("rows_with_fetch_error") or 0)
        if fetch_errors:
            issues.append(f"{source} fetch_error {fetch_errors}/{total}")
    for field, count in (full.get("spec_missing_counts") or {}).items():
        if count:
            issues.append(f"{field} NULL {count}/{total}")
    if db.get("success") is False:
        issues.append(f"DB issue: {db.get('reason') or 'unknown'}")
    if db.get("dry_run") is False and db.get("inserted", 0) != total:
        issues.append(f"DB inserted {db.get('inserted', 0)}/{total}")
    elif db.get("dry_run"):
        issues.append("DB dry-run/skipped")

    base_subject = f"[SEG] MediaMarkt {cfg.PRODUCT} crawled"
    subject = base_subject if not issues else f"[CHECK] {base_subject}"
    review_lines = []
    if has_review_collection:
        review_lines = [
            "Review collection",
            f"  complete - {review_complete}/{total}",
            f"  partial - {review_partial}/{total}",
            f"  recovered after retry - {review_recovered}",
        ]
    if has_review_collection and partial_items:
        review_lines.append("  Partial items")
        for item in partial_items[:20]:
            review_lines.append(
                "    - sku_id={sku_id} sku={sku} total={total_reviews} "
                "collected={collected} failed_page={failed_page} reason={reason}".format(
                    sku_id=item.get("sku_id") or "-",
                    sku=item.get("sku") or "-",
                    total_reviews=item.get("count_of_reviews", 0),
                    collected=item.get("collected", 0),
                    failed_page=item.get("failed_page") or "-",
                    reason=item.get("stop_reason") or "unknown",
                )
            )
        if len(partial_items) > 20:
            review_lines.append(f"    ... and {len(partial_items) - 20} more")

    discount_lines = []
    if discount_items:
        discount_lines = [
            "Discount type translation / 할인 문구 미번역",
            f"  미번역 항목 포함 SKU - {len(discount_items)}",
            f"  전부 미번역으로 discount_type=NULL - {discount_all_unknown}",
        ]
        for item in discount_items:
            status = "NULL (전부 미번역)" if item.get("all_untranslated") else "일부 미번역 제외"
            labels = " ||| ".join(item.get("untranslated") or [])
            discount_lines.append(f"  - SKU={item['sku_id']} / {status} / 미번역 원문: {labels}")
            if item.get("product_url"):
                discount_lines.append(f"    {item['product_url']}")

    lines = [
        subject, "",
        f"Total collected: {total} sku", "",
        "Rank coverage",
        f"  main_rank - {main_present}/{main_expected}",
        f"  bsr_rank - {bsr_present}/{bsr_expected}",
        f"  detail(PDP) - {detail_present}/{total} ({detail_ratio:.0%})", "",
        "Listing completion",
        f"  main - {listing.get('stop_reason') or 'legacy/unknown'}",
        f"  bsr - {bsr_listing.get('stop_reason') or 'legacy/unknown'}", "",
        "Banner advertisement exclusions (standard Sponsored products retained)",
        f"  main excluded - {sponsored_monitoring.get('excluded_rows', 0)}",
        f"  bsr excluded - {(bsr_listing.get('sponsored_monitoring') or {}).get('excluded_rows', 0)}",
        f"  excluded product types (main/bsr) - {listing.get('excluded_product_rows', 0)}/{bsr_listing.get('excluded_product_rows', 0)}",
        f"  raw Gesponsert occurrences - {raw_gesponsert}",
        f"  product-list labels - {visible_sponsored_labels}",
        f"  unmapped product-list labels - {unmapped_sponsored_labels}",
        f"  mapped product ids - {mapped_sponsored_ids}",
        f"  unmatched product ids - {unmatched_sponsored_ids}",
        f"  final sku_status=Sponsored - {final_sponsored_rows}/{total}", "",
        "All-null fields",
        *([f"  {f}" for f in null_fields] if null_fields else ["  none"]), "",
        *review_lines,
        *([""] if review_lines else []),
        *discount_lines,
        *([""] if discount_lines else []),
        ("Issues: none" if not issues else "Issues\n" + "\n".join(f"  - {i}" for i in issues)),
    ]
    return subject, "\n".join(lines) + "\n"


def _send(subject: str, body: str) -> tuple[bool, int, str | None]:
    server = env_value("SEG_SMTP_SERVER")
    port = int(env_value("SEG_SMTP_PORT", "587") or "587")
    sender = env_value("SEG_EMAIL_FROM")
    password = env_value("SEG_EMAIL_PASSWORD")
    recipients = [a.strip() for a in re.split(r"[,;]", env_value("SEG_EMAIL_TO", "") or "") if a.strip()]
    if not (server and sender and password and recipients):
        return False, len(recipients), "missing SMTP settings"
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)
    try:
        with smtplib.SMTP(server, port, timeout=30) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(sender, password)
            s.send_message(msg)
        return True, len(recipients), None
    except Exception as exc:
        return False, len(recipients), type(exc).__name__ + ": " + str(exc)


def run(cfg, *, pipeline_error: str = "") -> dict[str, Any]:
    out = cfg.OUTPUT_ROOT
    if pipeline_error:
        # A failed pipeline must not report a previous run's CSV as current.
        out.mkdir(parents=True, exist_ok=True)
        subject = f"[CHECK] [SEG] MediaMarkt {cfg.PRODUCT} crawl failed"
        report = f"MediaMarkt {cfg.PRODUCT} failed steps: {pipeline_error}\n"
    else:
        rows = read_csv(out / "mmkt_full_output.csv")
        subject, report = build_report(cfg, rows)
    (out / "mmkt_email_report.txt").write_text(report, encoding="utf-8")

    notify = _truthy(env_value("SEG_EMAIL_NOTIFY", "0"))
    dry = _truthy(env_value("SEG_EMAIL_DRY_RUN", "0"))
    sent, n_to, error = (False, 0, None)
    if notify and not dry:
        sent, n_to, error = _send(subject, report)
    manifest = {"run_type": "email_notify", "product": cfg.PRODUCT, "account_name": ACCOUNT_NAME,
                "notify": notify, "dry_run": dry, "sent": sent, "recipients_count": n_to,
                "error": error, "report": str(out / "mmkt_email_report.txt")}
    if pipeline_error:
        manifest["pipeline_error"] = pipeline_error
    write_json(out / "step15_email_notify_manifest.json", manifest)
    print(f"[notify/{cfg.PRODUCT}] sent={sent} dry_run={dry} recipients={n_to} error={error}")
    return manifest


def main() -> int:
    p = argparse.ArgumentParser(description="Email the MMKT crawl report for a product.")
    p.add_argument("--product", required=True, choices=["tv", "ref", "ldy"])
    p.add_argument("--pipeline-error", default="")
    args = p.parse_args()
    run(load_cfg(args.product), pipeline_error=args.pipeline_error)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
