"""Step14: load mmkt_full_output.csv into dx_seg.dx_seg_tv_retail_com (PostgreSQL).

INSERT-ONLY: this step NEVER deletes or updates existing DB rows. Each run
appends the current crawl (distinguished by its batch_id). Any deletion or
edit of existing rows must be done manually by the user — the pipeline is not
permitted to remove DB data automatically. Only columns that exist in the target
table are written; empty strings become SQL NULL. DB credentials come from
DB_CONFIG in the project .env and are never printed.

  python MMKT/step14_db_save.py --dry-run   # map + report, no DB connection
  python MMKT/step14_db_save.py             # actually load (insert-only)
"""
from __future__ import annotations

import argparse
import csv
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import importlib

from common.config import ACCOUNT_NAME, db_config, read_csv, write_json
from common.discount_types import normalize_discount_rows, translate_discount_type
from common.last_known_db import safe_backfill_from_retail_history
from common.listing_policy import filter_listing_rows
from common.ref_type_policy import apply_ref_type_policy


def load_cfg(product: str):
    return importlib.import_module(f"{product}.config")



INT_COLUMNS = {"main_rank", "bsr_rank"}


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Load MMKT full output into the SEG TV retail.com table.")
    p.add_argument("--product", required=True, choices=["tv", "ref", "ldy"])
    p.add_argument("--input", default="")
    p.add_argument(
        "--dry-run",
        action="store_true",
        default=os.getenv("MMKT_DB_DRY_RUN", "0").strip().lower() in {"1", "true", "yes", "y"},
        help="Map rows and report, but do not connect/write.",
    )
    p.add_argument("--receipt-attempt", help=argparse.SUPPRESS)
    return p.parse_args()


def quote_ident(value: str) -> str:
    return '"' + str(value).replace('"', '""') + '"'


def as_int(value):
    try:
        if value in ("", None):
            return None
        return int(float(str(value).replace(",", "").strip()))
    except (TypeError, ValueError):
        return None


def empty_to_none(value, column: str):
    if column == "discount_type":
        return translate_discount_type(value)[0]
    if column in INT_COLUMNS:
        return as_int(value)
    return None if value in ("", None) else value


def _truthy(value: Any) -> bool:
    return str(value or "").strip().casefold() in {"1", "true", "yes", "y", "on"}


def _has_value(value: Any) -> bool:
    return bool(str(value or "").strip())


def _policy_null_ids(cfg) -> set[str]:
    path = cfg.OUTPUT_ROOT / "mmkt_pdp_detail.csv"
    if not path.exists():
        return set()
    rows = read_csv(path)
    return {
        (row.get("sku_id") or "").strip()
        for row in rows
        if _truthy(row.get("_primary_spec_expected_null"))
    }


def _gefrierbox_ids(cfg) -> set[str]:
    path = cfg.OUTPUT_ROOT / "mmkt_pdp_detail.csv"
    return {
        str(row.get("sku_id") or "").strip()
        for row in read_csv(path)
        if _truthy(row.get("_ref_type_gefrierbox"))
        or str(row.get("ref_refrigerator_type") or "").strip().casefold() == "gefrierbox"
    } if path.exists() else set()


def table_columns(cur, schema: str, table: str) -> list[str]:
    cur.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
        (schema, table),
    )
    return [row[0] for row in cur.fetchall()]


def _write_backfilled_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    """Keep the final CSV identical to the rows sent to PostgreSQL."""
    fields = list(rows[0].keys())
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temporary, path)


def main() -> int:
    args = parse_args()
    cfg = load_cfg(args.product)
    schema, table = cfg.DB_TABLE
    input_path = Path(args.input or (cfg.OUTPUT_ROOT / "mmkt_full_output.csv"))
    input_rows = read_csv(input_path)
    rows = filter_listing_rows(input_rows, args.product)
    discount_translation = normalize_discount_rows(rows)
    gefrierbox_ids = {
        str(row.get("item") or "").strip() for row in rows
        if _truthy(row.get("_ref_type_gefrierbox"))
        or str(row.get("ref_refrigerator_type") or "").strip().casefold() == "gefrierbox"
    }
    if cfg.PRODUCT == "REF" and rows and "_ref_type_gefrierbox" not in rows[0] and not args.input:
        gefrierbox_ids.update(_gefrierbox_ids(cfg))
    for row in rows:
        if str(row.get("item") or "").strip() in gefrierbox_ids:
            row["ref_refrigerator_type"] = None
    excluded_ref_type_ids = {
        str(row.get("item") or "").strip() for row in rows if apply_ref_type_policy(row)
    }
    csv_fields = list(rows[0].keys()) if rows else []
    batch_ids = sorted({(r.get("batch_id") or "").strip() for r in rows if (r.get("batch_id") or "").strip()})

    manifest: dict[str, Any] = {
        "run_type": "mmkt_step14_db_save",
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "input_csv": str(input_path),
        "schema": schema,
        "table": table,
        "account_name": ACCOUNT_NAME,
        "csv_rows": len(rows),
        "excluded_rows": len(input_rows) - len(rows),
        "batch_ids": batch_ids,
        "dry_run": args.dry_run,
        "discount_translation": discount_translation,
    }

    if not rows:
        success = input_path.is_file()
        manifest.update(success=success, skipped=True, inserted=0,
                        reason="no eligible input rows" if success else "missing input CSV (run step09 first)")
        write_json(cfg.OUTPUT_ROOT / "step14_db_save_manifest.json", manifest)
        print(f"[step14] no rows in {input_path}; nothing to load.")
        return 0 if success else 1

    spec_fields = list(getattr(cfg, "SPEC_FIELDS", []) or [])
    policy_null_ids = _policy_null_ids(cfg) | excluded_ref_type_ids | gefrierbox_ids
    spec_missing_counts = {field: sum(1 for row in rows if not _has_value(row.get(field))) for field in spec_fields}
    primary = spec_fields[0] if spec_fields else None
    rows_missing_primary_spec = sum(
        1 for row in rows
        if primary and not _has_value(row.get(primary)) and (row.get("item") or "").strip() not in policy_null_ids
    )
    weak_detail_rows = sum(
        1 for row in rows
        if not any(_has_value(row.get(field)) for field in ["sku", "delivery_availability", "pick_up_availability", *spec_fields])
    )
    manifest.update(
        spec_missing_counts=spec_missing_counts,
        rows_missing_primary_spec=rows_missing_primary_spec,
        weak_detail_rows=weak_detail_rows,
    )
    if args.dry_run:
        manifest["success"] = True
        manifest["skipped"] = True
        write_json(cfg.OUTPUT_ROOT / "step14_db_save_manifest.json", manifest)
        print(f"[step14] dry_run rows={len(rows)} target={schema}.{table} "
              f"account={ACCOUNT_NAME} batch_ids={batch_ids}")
        return 0
    config = db_config()
    if not config:
        raise RuntimeError("DB_CONFIG is missing from .env")

    import psycopg2

    conn = psycopg2.connect(
        host=config.get("host"),
        port=int(config.get("port") or 5432),
        user=config.get("user"),
        password=config.get("password"),
        dbname=config.get("database"),
        connect_timeout=10,
    )
    try:
        with conn:
            with conn.cursor() as cur:
                existing = table_columns(cur, schema, table)
                if not existing:
                    raise RuntimeError(f"DB table not found: {schema}.{table}")
                last_known = safe_backfill_from_retail_history(
                    conn,
                    schema=schema,
                    table=table,
                    rows=rows,
                    account_names=(ACCOUNT_NAME,),
                    product=cfg.PRODUCT,
                    fields=("sku", *cfg.SPEC_FIELDS),
                    skip_ref_type_items=gefrierbox_ids,
                )
                manifest["last_known_db_backfill"] = last_known
                manifest.update(
                    spec_missing_counts_before_backfill=spec_missing_counts,
                    rows_missing_primary_spec_before_backfill=rows_missing_primary_spec,
                    weak_detail_rows_before_backfill=weak_detail_rows,
                )
                spec_missing_counts = {
                    field: sum(1 for row in rows if not _has_value(row.get(field)))
                    for field in spec_fields
                }
                rows_missing_primary_spec = sum(
                    1
                    for row in rows
                    if primary
                    and not _has_value(row.get(primary))
                    and (row.get("item") or "").strip() not in policy_null_ids
                )
                weak_detail_rows = sum(
                    1
                    for row in rows
                    if not any(
                        _has_value(row.get(field))
                        for field in [
                            "sku",
                            "delivery_availability",
                            "pick_up_availability",
                            *spec_fields,
                        ]
                    )
                )
                manifest.update(
                    spec_missing_counts=spec_missing_counts,
                    rows_missing_primary_spec=rows_missing_primary_spec,
                    weak_detail_rows=weak_detail_rows,
                )
                _write_backfilled_csv(input_path, rows)
                print(
                    "[step14] last-known DB backfill "
                    f"recovered_rows={last_known['recovered_rows']} "
                    f"recovered_fields={last_known['recovered_fields']} "
                    f"error={last_known['error'] or 'none'}"
                )
                if rows_missing_primary_spec or weak_detail_rows:
                    print(
                        f"[step14][WARN] missing primary spec rows={rows_missing_primary_spec} "
                        f"weak_detail={weak_detail_rows} counts={spec_missing_counts}; "
                        "continuing DB insert"
                    )
                insert_columns = [c for c in existing if c not in {"id", "_ref_type_gefrierbox"} and c in csv_fields]

                # INSERT-ONLY: never delete/update existing rows. Each run appends
                # the current crawl (its own batch_id). Removing DB rows is a manual,
                # user-authorized action only — the pipeline must not do it.
                column_sql = ", ".join(quote_ident(c) for c in insert_columns)
                placeholders = ", ".join(["%s"] * len(insert_columns))
                sql = (
                    f"INSERT INTO {quote_ident(schema)}.{quote_ident(table)} "
                    f"({column_sql}) VALUES ({placeholders})"
                )
                values = [tuple(empty_to_none(r.get(c), c) for c in insert_columns) for r in rows]
                cur.executemany(sql, values)
                inserted = len(values)
    finally:
        conn.close()

    manifest.update(
        {
            "success": True,
            "skipped": False,
            "inserted_columns": insert_columns,
            "inserted": inserted,
        }
    )
    if (args.receipt_attempt and os.getenv("DX_DDAY_RECEIPTS_DIR")
            and schema == "dx_seg" and table == f"dx_seg_{args.product}_retail_com"
            and {"batch_id", "crawl_strdatetime", "main_rank", "bsr_rank"} <= set(insert_columns)):
        manifest["receipt_attempt"] = args.receipt_attempt
        dates = {str(row.get("crawl_strdatetime") or "")[:10] for row in rows}
        scoped = [row for row in rows if str(row.get("page_type") or "").strip().lower() in {"main", "bsr"}]
        if (len(dates) == 1 and len(batch_ids) == 1 and len(scoped) == inserted
                and {"main_rank", "bsr_rank", "batch_id", "crawl_strdatetime"} <= set(insert_columns)):
            manifest["receipt"] = [
                next(iter(dates)), batch_ids[0], inserted,
                sum(_has_value(row.get("main_rank")) for row in scoped),
                sum(_has_value(row.get("bsr_rank")) for row in scoped),
            ]
    write_json(cfg.OUTPUT_ROOT / "step14_db_save_manifest.json", manifest)
    print(f"[step14] target={schema}.{table} account={ACCOUNT_NAME} "
          f"inserted={inserted} columns={len(insert_columns)} (insert-only, no delete)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
