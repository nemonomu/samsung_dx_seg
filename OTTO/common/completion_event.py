"""Record the result of one full OTTO pipeline without using the operating DB."""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from common.io_util import category_output_root


def full_run(args) -> bool:
    return args.only == "all" and args.limit == 0 and args.start == 1 and not args.db_dry_run


def completed_batch(cfg, evidence):
    listing, targets, full, saved = (evidence.get(name) or {} for name in ("listing", "targets", "full", "db"))
    batch = full.get("batch_id")
    total = targets.get("final_target_rows")
    main = targets.get("main_target_unique")
    bsr = targets.get("bsr_rank_limit")
    if (getattr(cfg, "COUNTRY", None) != "SEG" or getattr(cfg, "ACCOUNT_NAME", None) != "OTTO"
            or getattr(cfg, "PRODUCT", None) not in {"TV", "REF", "LDY"}
            or listing.get("success") is not True or listing.get("status") != "completed"
            or listing.get("crocotile_complete") is not True
            or type(total) is not int or type(main) is not int or type(bsr) is not int
            or total < 1 or main < 1 or bsr < 1 or total < main
            or type(targets.get("bsr_ranked_rows")) is not int or targets["bsr_ranked_rows"] < bsr
            or type(targets.get("bsr_tagged_rows")) is not int or targets["bsr_tagged_rows"] < bsr
            or full.get("product") != cfg.PRODUCT or full.get("output_rows") != total
            or not isinstance(batch, str) or not batch.strip()
            or saved.get("success") is not True or saved.get("dry_run") is not False
            or saved.get("batch_ids") != [batch] or saved.get("csv_rows") != total
            or saved.get("missing_batch_rows") != 0 or saved.get("scope_mismatch_rows") != 0
            or saved.get("inserted") != total or not isinstance(saved.get("inserted_columns"), list)
            or not {"batch_id", "main_rank", "bsr_rank", "account_name", "product", "country",
                    "item", "product_url", "crawl_strdatetime"}.issubset(saved["inserted_columns"])
            or any(type(saved.get(name)) is not int or saved[name] < minimum for name, minimum in (
                ("main_ranked_rows", main), ("main_unique_ranks", main),
                ("bsr_ranked_rows", bsr), ("bsr_unique_ranks", bsr)))
            or any(not isinstance(saved.get(name), list) or not set(range(1, minimum + 1)).issubset(saved[name])
                   for name, minimum in (("main_ranks", main), ("bsr_ranks", bsr)))
            or saved.get("product") != cfg.PRODUCT or saved.get("account_name") != cfg.ACCOUNT_NAME
            or f"{saved.get('schema')}.{saved.get('table')}" != cfg.DB_TABLE):
        return None
    return batch


def record(cfg, started_at, status, batch=None, counts=None):
    """Persist one immutable event atomically; no data-date inference or secrets."""
    root = os.environ.get("DX_COLLECTION_EVENTS_DIR")
    directory = Path(root) if root else category_output_root(cfg.PRODUCT.lower()) / "completion_events"
    directory.mkdir(parents=True, exist_ok=True)
    identity = uuid.uuid4().hex
    final = directory / f"otto-{identity}.json"
    temporary = directory / f".otto-{identity}.tmp"
    observed_at = datetime.now(timezone.utc).isoformat()
    event = {"version": 1, "source": "otto_full_pipeline", "country": "SEG", "retailer": "OTTO",
             "product_line": cfg.PRODUCT, "batch_id": batch, "data_date": None,
             "run_mode": "unknown", "started_at": started_at,
             "finished_at": observed_at, "db_commit_observed_at": observed_at if status == "completed" else None,
             "status": status, "counts": counts if status == "completed" else None}
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(event, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, final)
    finally:
        if temporary.exists():
            temporary.unlink()
    return final
