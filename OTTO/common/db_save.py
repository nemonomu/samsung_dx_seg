"""Step14 (shared): load a category's full output into its DB table (PostgreSQL).

Insert rows using columns present in the table; empty values become NULL.
Missing tables are reported as skipped; existing rows are never deleted.
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any

from common.io_util import category_output_root, db_config, read_csv, split_table, write_csv, write_json
from common.last_known_db import safe_backfill_from_retail_history
from common.ref_type_policy import apply_ref_type_policy

INT_COLUMNS = {"main_rank", "bsr_rank"}


def _quote(ident: str) -> str:
    return '"' + str(ident).replace('"', '""') + '"'


def _as_int(value):
    try:
        if value in ("", None):
            return None
        return int(float(str(value).replace(",", "").strip()))
    except (TypeError, ValueError, OverflowError):
        return None


def _empty_to_none(value, column: str):
    if column in INT_COLUMNS:
        return _as_int(value)
    return None if value in ("", None) else value

def _has_value(value) -> bool:
    return bool(str(value or "").strip())


def _missing_spec_counts(rows: list[dict[str, Any]], fields: list[str]) -> dict[str, int]:
    return {field: sum(1 for row in rows if not _has_value(row.get(field))) for field in fields}


def run(cfg, *, dry_run: bool | None = None) -> dict[str, Any]:
    out = category_output_root(cfg.PRODUCT.lower())
    input_csv = out / "otto_full_output.csv"
    rows = read_csv(input_csv) if input_csv.exists() else []
    for row in rows:
        apply_ref_type_policy(row)
    schema, table = split_table(cfg.DB_TABLE)
    if dry_run is None:
        dry_run = os.getenv("OTTO_DB_DRY_RUN", "0").strip().lower() in {"1", "true", "yes", "y"}
    batch_ids = sorted({(r.get("batch_id") or "").strip() for r in rows if (r.get("batch_id") or "").strip()})
    # Completion-event counts must not stop loading when a rank is invalid.
    ranks = {name: [_as_int(r.get(name)) for r in rows] for name in ("main_rank", "bsr_rank")}
    manifest: dict[str, Any] = {
        "run_type": "db_save", "product": cfg.PRODUCT, "schema": schema, "table": table,
        "account_name": cfg.ACCOUNT_NAME, "csv_rows": len(rows), "batch_ids": batch_ids,
        "missing_batch_rows": sum(not str(r.get("batch_id") or "").strip() for r in rows),
        "scope_mismatch_rows": sum(str(r.get("account_name") or "").strip() != cfg.ACCOUNT_NAME
                                   or str(r.get("product") or "").strip() != cfg.PRODUCT
                                   or str(r.get("country") or "").strip() != getattr(cfg, "COUNTRY", None) for r in rows),
        "main_ranked_rows": sum(isinstance(rank, int) and rank > 0 for rank in ranks["main_rank"]),
        "bsr_ranked_rows": sum(isinstance(rank, int) and rank > 0 for rank in ranks["bsr_rank"]),
        "main_unique_ranks": len({rank for rank in ranks["main_rank"] if isinstance(rank, int) and rank > 0}),
        "bsr_unique_ranks": len({rank for rank in ranks["bsr_rank"] if isinstance(rank, int) and rank > 0}),
        "main_ranks": sorted({rank for rank in ranks["main_rank"] if isinstance(rank, int) and rank > 0}),
        "bsr_ranks": sorted({rank for rank in ranks["bsr_rank"] if isinstance(rank, int) and rank > 0}),
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }

    if not rows:
        manifest.update(success=False, reason="no input rows")
        write_json(out / "step14_db_save_manifest.json", manifest)
        print(f"[db/{cfg.PRODUCT}] no rows; skip")
        return manifest
    spec_fields = list(getattr(cfg, "SPEC_FIELDS", []) or [])
    missing_spec_counts = _missing_spec_counts(rows, spec_fields)
    rows_with_missing_specs = sum(
        1 for row in rows if any(not _has_value(row.get(field)) for field in spec_fields)
    )
    manifest.update(
        missing_spec_counts=missing_spec_counts,
        rows_with_missing_specs=rows_with_missing_specs,
        missing_spec_policy="warn_only",
    )
    if dry_run:
        manifest.update(success=True, dry_run=True, skipped=True)
        write_json(out / "step14_db_save_manifest.json", manifest)
        print(f"[db/{cfg.PRODUCT}] dry_run rows={len(rows)} target={schema}.{table}")
        return manifest
    config = db_config()
    if not config:
        raise RuntimeError("DB_CONFIG missing from .env")
    import psycopg2

    conn = psycopg2.connect(host=config.get("host"), port=int(config.get("port") or 5432),
                            user=config.get("user"), password=config.get("password"),
                            dbname=config.get("database"), connect_timeout=10)
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("SELECT column_name, is_nullable FROM information_schema.columns WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position", (schema, table))
                columns = cur.fetchall()
                existing = [r[0] for r in columns]
                if not existing:
                    manifest.update(success=True, dry_run=True, skipped=True, reason=f"table {schema}.{table} not found")
                    write_json(out / "step14_db_save_manifest.json", manifest)
                    print(f"[db/{cfg.PRODUCT}] table {schema}.{table} not found -> skipped (dry-run)")
                    return manifest
                rating_fields = {"star_rating", "count_of_star_ratings", "count_of_reviews"}
                null_rating_fields = {field for field in rating_fields
                                      if any(_empty_to_none(row.get(field), field) is None for row in rows)}
                nullable = {r[0]: r[1] for r in columns}
                blocked = sorted(field for field in null_rating_fields
                                 if field not in nullable or nullable[field] != "YES")
                manifest["rating_null_columns"] = sorted(null_rating_fields)
                if blocked:
                    # Check before any insert. Never fabricate zero to bypass a constraint.
                    reason = "rating_null_not_supported:" + ",".join(blocked)
                    manifest.update(success=False, inserted=0, reason=reason,
                                    blocked_reason=reason, rating_null_blocked_columns=blocked)
                    write_json(out / "step14_db_save_manifest.json", manifest)
                    raise RuntimeError(reason)
                last_known = safe_backfill_from_retail_history(
                    conn,
                    schema=schema,
                    table=table,
                    rows=rows,
                    account_names=(cfg.ACCOUNT_NAME,),
                    product=cfg.PRODUCT,
                    fields=("sku", *cfg.SPEC_FIELDS),
                )
                manifest["last_known_db_backfill"] = last_known
                manifest.update(
                    missing_spec_counts_before_backfill=missing_spec_counts,
                    rows_with_missing_specs_before_backfill=rows_with_missing_specs,
                )
                missing_spec_counts = _missing_spec_counts(rows, spec_fields)
                rows_with_missing_specs = sum(
                    1
                    for row in rows
                    if any(not _has_value(row.get(field)) for field in spec_fields)
                )
                manifest.update(
                    missing_spec_counts=missing_spec_counts,
                    rows_with_missing_specs=rows_with_missing_specs,
                )
                write_csv(input_csv, rows)
                print(
                    f"[db/{cfg.PRODUCT}] last-known DB backfill "
                    f"recovered_rows={last_known['recovered_rows']} "
                    f"recovered_fields={last_known['recovered_fields']} "
                    f"error={last_known['error'] or 'none'}"
                )
                if rows_with_missing_specs:
                    print(
                        f"[db/{cfg.PRODUCT}][WARN] missing specs "
                        f"rows={rows_with_missing_specs} counts={missing_spec_counts}; "
                        "continuing DB insert"
                    )
                csv_fields = list(rows[0].keys())
                insert_cols = [c for c in existing if c != "id" and c in csv_fields]
                # NOTE: insert-only. This step NEVER deletes/updates existing DB rows.
                # Any row removal must be done manually by the user (explicit permission).
                col_sql = ", ".join(_quote(c) for c in insert_cols)
                ph = ", ".join(["%s"] * len(insert_cols))
                cur.executemany(
                    f"INSERT INTO {_quote(schema)}.{_quote(table)} ({col_sql}) VALUES ({ph})",
                    [tuple(_empty_to_none(r.get(c), c) for c in insert_cols) for r in rows],
                )
                inserted = len(rows)
    finally:
        conn.close()

    manifest.update(success=True, dry_run=False, inserted=inserted, inserted_columns=insert_cols)
    write_json(out / "step14_db_save_manifest.json", manifest)
    print(f"[db/{cfg.PRODUCT}] target={schema}.{table} inserted={inserted} cols={len(insert_cols)} (insert-only, no delete)")
    return manifest
