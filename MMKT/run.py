"""MMKT pipeline orchestrator — run all steps for a product line, ZenRows-free.

  python run.py --product tv                       # full pipeline
  python run.py --product ref --concurrency 1
  python run.py --product tv --steps listing,bsr,detail,full,db
  python run.py --product ref --dry-db             # everything but the real DB write

Each step is a separate process (common.listing / pdp_detail / full_output /
db_save) so a crash in one PDP batch doesn't lose the rest. UC concurrency>1 in
threads is unreliable — default 1.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent))
from collection_receipt import collection_attempt


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run the MMKT pipeline for a product line.")
    p.add_argument("--product", required=True, choices=["tv", "ref", "ldy"])
    p.add_argument("--steps", default="listing,bsr,detail,full,db,notify",
                   help="comma list of: listing,bsr,detail,full,db,notify")
    p.add_argument("--target", type=int, default=0, help="main listing target (0 = product default)")
    p.add_argument("--bsr-target", type=int, default=100)
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument("--transport", choices=["uc", "zenrows"], default="uc")
    p.add_argument("--dry-db", action="store_true", help="db step runs --dry-run")
    p.add_argument("--resume", action="store_true", help="detail step keeps already-collected rows, fetches only the rest")
    return p.parse_args()


def run_step(mod: str, *args: str) -> int:
    cmd = [sys.executable, "-m", mod, *args]
    print(f"\n=== {' '.join(cmd)} ===", flush=True)
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}  # live (unbuffered) child output
    r = subprocess.run(cmd, env=env)
    if r.returncode != 0:
        print(f"!! step {mod} exited {r.returncode}", flush=True)
    return r.returncode


def main() -> int:
    args = parse_args()
    steps = [s.strip() for s in args.steps.split(",") if s.strip()]
    now = datetime.now()
    batch_id = now.strftime("m_%Y%m%d_%H%M%S")
    full = ({"listing", "bsr", "detail", "full", "db"}.issubset(steps)
            and not args.dry_db and not args.resume and not args.target and args.bsr_target == 100
            and os.getenv("MMKT_DB_DRY_RUN", "").strip().lower() not in {"1", "true", "yes", "y"})
    with collection_attempt("SEG", args.product, "Mediamarkt", now.date(), batch_id,
                            enabled=full) as attempt:
        return _run(args, steps, batch_id, attempt)


def _run(args, steps, batch_id, attempt):
    P = ["--product", args.product]
    T = args.transport
    # Main and BSR collected together belong to the same batch.
    batch = (["--batch-id", batch_id] if {"listing", "bsr"}.issubset(steps) else [])
    failures: list[tuple[str, int]] = []

    def run_selected(label: str, mod: str, *step_args: str) -> None:
        return_code = run_step(mod, *step_args)
        if return_code != 0:
            failures.append((label, return_code))

    if "listing" in steps:
        extra = ["--target", str(args.target)] if args.target else []
        run_selected("listing", "common.listing", *P, "--transport", T, "--sleep", "0", *batch, *extra)
    if "bsr" in steps:
        run_selected("bsr", "common.listing", *P, "--sort", "bsr", "--target", str(args.bsr_target),
                     "--transport", T, "--sleep", "0", *batch)
    if "detail" in steps:
        extra = ["--resume"] if args.resume else []
        run_selected("detail", "common.pdp_detail", *P, "--transport", T,
                     "--concurrency", str(args.concurrency), *extra)
    if "full" in steps:
        run_selected("full", "common.full_output", *P)
    listing_failed = any(label in {"listing", "bsr", "full"} for label, _ in failures)
    if "db" in steps and not listing_failed:
        # db_save is insert-only; it never deletes existing rows.
        db_args = ["--dry-run"] if args.dry_db else []
        receipt_args = ["--receipt-attempt", attempt.id] if attempt.root and not failures else []
        run_selected("db", "common.db_save", *P, *db_args, *receipt_args)
        if receipt_args and not failures:
            try:
                from common.db_save import load_cfg
                path = load_cfg(args.product).OUTPUT_ROOT / "step14_db_save_manifest.json"
                result = json.loads(path.read_text(encoding="utf-8"))
                if (result["receipt_attempt"] == attempt.id and result["receipt"]
                        and result["inserted"] == result["csv_rows"] and result["batch_ids"] == [batch_id]):
                    attempt.committed(*result["receipt"])
            except (ImportError, OSError, TypeError, KeyError, ValueError) as exc:
                print(f"[run] collection receipt unavailable: {type(exc).__name__}", flush=True)
    elif "db" in steps:
        print("[run] DB insert skipped because listing/BSR/full output failed.", flush=True)
    if "notify" in steps:
        failed_output = [(label, code) for label, code in failures if label in {"listing", "bsr", "full", "db"}]
        report_args = ["--pipeline-error", ", ".join(f"{label}={code}" for label, code in failed_output)] if failed_output else []
        run_selected("notify", "common.notify", *P, *report_args)

    if failures:
        summary = ", ".join(f"{label}={code}" for label, code in failures)
        print(f"\n[run] pipeline FAILED: {summary}", flush=True)
        return 1
    print("\n[run] pipeline done.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
