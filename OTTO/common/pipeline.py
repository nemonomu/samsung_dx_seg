"""Run the full pipeline for one category: schema -> listing -> targets -> full_output -> db_save -> notify."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from datetime import datetime, timezone

sys.path.append(str(Path(__file__).resolve().parents[2]))
from collection_receipt import collection_attempt

from common import completion_event, db_save, delivery_postprocess, full_output, listing, notify, schema, targets


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run an OTTO category pipeline (TV/REF/LDY).")
    p.add_argument("--only", default="all", help="Comma list of steps to run: schema,listing,targets,full,db,notify (default all).")
    p.add_argument("--limit", type=int, default=0, help="full_output: 0 = all targets.")
    p.add_argument("--start", type=int, default=1)
    p.add_argument("--pdp-supplement", choices=["none", "zenrows"], default="zenrows",
                   help="full_output: lazily supplement missing spec/PDP-only fields via ZenRows browser.")
    p.add_argument("--detail-sleep", type=float, default=1.0)
    p.add_argument("--save-html", action="store_true",
                   help="persist each fetched HTML page to <category>/data/output/raw_html/ for audit (also via OTTO_SAVE_HTML=1).")
    p.add_argument("--db-dry-run", action="store_true", help="db_save: never write to DB.")
    return p.parse_args()


def run(cfg, args: argparse.Namespace | None = None) -> int:
    if args is None:
        args = parse_args()
    db_dry_run = os.getenv("OTTO_DB_DRY_RUN", "").strip().lower() in {"1", "true", "yes", "y"}
    with collection_attempt("SEG", cfg.PRODUCT, "OTTO", datetime.now().date(),
                            enabled=completion_event.full_run(args) and not db_dry_run) as attempt:
        return _run_with_event(cfg, args, attempt)


def _run_with_event(cfg, args, attempt):
    started_at = datetime.now(timezone.utc).isoformat()
    event_emitted = False

    def emit(status, batch=None, counts=None):
        try:
            completion_event.record(cfg, started_at, status, batch, counts)
        except OSError as exc:
            # Collection may already be committed; do not retry it because event writing failed.
            print(f"DX_COMPLETION_EVENT_WRITE_FAILED product={cfg.PRODUCT} status={status} "
                  f"error={type(exc).__name__}", flush=True)

    def db_finished(evidence, failed, ambiguous):
        nonlocal event_emitted
        if completion_event.full_run(args):
            batch = completion_event.completed_batch(cfg, evidence) if not failed else None
            saved = evidence.get("db") or {}
            counts = {"MAIN": saved.get("main_ranked_rows"), "BSR": saved.get("bsr_ranked_rows"),
                      "total": saved.get("inserted")} if batch else None
            if batch:
                source_date = (evidence.get("full") or {}).get("source_date")
                if source_date:
                    attempt.committed(source_date, batch, counts["total"], counts["MAIN"], counts["BSR"])
            emit("completed" if batch else "unverified" if ambiguous or not failed else "failed", batch, counts)
            event_emitted = True

    try:
        result, evidence = _run(cfg, args, db_finished)
    except Exception:
        if completion_event.full_run(args) and not event_emitted:
            emit("failed")
        raise
    if completion_event.full_run(args) and not event_emitted:
        emit("failed" if result else "unverified")
    return result


def _run(cfg, args: argparse.Namespace, db_finished):
    if getattr(args, "save_html", False):
        os.environ["OTTO_SAVE_HTML"] = "1"
    steps = {"schema", "listing", "targets", "full", "db", "notify"} if args.only == "all" else {s.strip() for s in args.only.split(",")}
    failed_steps: list[str] = []
    evidence = {}
    if "schema" in steps:
        schema.run(cfg)
    if "listing" in steps:
        evidence["listing"] = listing.run(cfg)
    if "targets" in steps:
        evidence["targets"] = targets.run(cfg)
    if "full" in steps:
        listing_result = evidence.get("listing") or {}
        fresh_listing = (listing_result.get("run_id") if listing_result.get("success") is True
                         and "targets" in steps and not evidence["targets"].get("warnings") else None)
        pending_evidence = []
        evidence["full"] = full_output.run(cfg, limit=args.limit, start=args.start, pdp_supplement=args.pdp_supplement,
                                          detail_sleep=args.detail_sleep, listing_run_id=fresh_listing,
                                          pending_evidence=pending_evidence)
        evidence["delivery"] = delivery_postprocess.run(cfg)
        # The archived digest must describe the final CSV after delivery translation.
        for publication in pending_evidence:
            full_output.column_evidence.publish(**publication)
    if "db" in steps:
        # A DB failure (e.g. psycopg2 missing, connection error) must NOT skip the email:
        # log it loudly and continue so notify still runs.
        ambiguous = False
        try:
            manifest = db_save.run(cfg, dry_run=True if args.db_dry_run else None)
            evidence["db"] = manifest
            if manifest.get("success") is not True:
                print(f"[db/{cfg.PRODUCT}] FAILED: {manifest.get('reason', 'unknown')} -- continuing to notify", flush=True)
                failed_steps.append("db")
        except Exception as exc:
            print(f"[db/{cfg.PRODUCT}] FAILED: {exc!r} -- continuing to notify", flush=True)
            failed_steps.append("db")
            ambiguous = True
        db_finished(evidence, bool(failed_steps), ambiguous)
    if "notify" in steps:
        notify.run(cfg)
    if failed_steps:
        print(f"[run/{cfg.PRODUCT}] pipeline FAILED: {','.join(failed_steps)}", flush=True)
        return 1, evidence
    return 0, evidence
