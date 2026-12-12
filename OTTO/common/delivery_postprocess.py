"""Recompute only delivery_availability from preserved target raw text."""
from __future__ import annotations

import os
import tempfile
from collections import Counter
from pathlib import Path

from common.delivery_translation import VERSION, translate
from common.io_util import category_output_root, read_csv, write_csv, write_json
from common.parsers import ensure_variation_query

FIELD = "delivery_availability"


def prepare(full: list[dict], targets: list[dict]) -> tuple[list[dict], list[dict]]:
    index = {}
    for target in targets:
        key = (target.get("product_id"), ensure_variation_query(target.get("product_url"), target.get("variation_id")))
        if not all(key) or key in index:
            raise ValueError("Missing/duplicate target identity; delivery postprocess stopped")
        index[key] = target
    output, audit, seen = [], [], set()
    for row in full:
        key = (row.get("item"), row.get("product_url"))
        if key in seen or key not in index or FIELD not in row:
            raise ValueError("Missing/duplicate full-to-target match; delivery postprocess stopped")
        seen.add(key)
        target = index[key]
        if "delivery_availability_raw" not in target:
            raise ValueError("Raw delivery column missing; recollection or original targets required")
        raw = target["delivery_availability_raw"] or ""
        result = translate(raw)
        # Missing raw cannot justify deleting an existing delivery value.
        proposed = result.text if raw.strip() else row[FIELD]
        if FIELD in target and row[FIELD] not in (target[FIELD], proposed):
            raise ValueError("Targets/full delivery values belong to different snapshots")
        output.append(dict(row, **{FIELD: proposed}))
        audit.append({"batch_id": row.get("batch_id"), "item": key[0], "product_url": key[1],
                      "raw": raw, "before": row[FIELD], "after": proposed, "status": result.status})
    return output, audit


def run(cfg) -> dict:
    if cfg.PRODUCT not in {"TV", "REF", "LDY"}:
        raise ValueError("Delivery postprocess supports TV/REF/LDY only")
    out = category_output_root(cfg.PRODUCT.lower())
    path = out / "otto_full_output.csv"
    original = read_csv(path)
    if not original:
        raise ValueError("Empty full output; delivery postprocess stopped")
    updated, audit = prepare(original, read_csv(out / "otto_final_targets.csv"))
    counts = Counter(row["status"] for row in audit)
    manifest = {"version": VERSION, "rows": len(audit),
                "changed": sum(r["before"] != r["after"] for r in audit),
                "unique_phrases": len({r["raw"] for r in audit}), "statuses": dict(counts)}
    write_csv(out / "delivery_translation_audit.csv", audit)
    write_json(out / "delivery_translation_manifest.json", manifest)
    # Same columns, values and order except FIELD. Atomic replace avoids half-written CSVs.
    if manifest["changed"]:
        fd, temporary = tempfile.mkstemp(dir=out, suffix=".csv")
        os.close(fd)
        try:
            write_csv(Path(temporary), updated)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    print(f"[delivery/{cfg.PRODUCT}] rows={len(audit)} changed={manifest['changed']} "
          f"review_required={counts['review_required']} empty_raw={counts['empty']}", flush=True)
    return manifest
