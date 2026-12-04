"""SIEL-style JSONL merge and retail_com insert for SEG Amazon."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from common import column_evidence, item_mst, parsers, siel_logging as siel_log
from common.config import run_meta
from common.full_output import BASE_FIELDS
from common.io_util import ACCOUNT_NAME, COUNTRY, RETAILER, category_output_root, db_config, split_table, write_csv, write_json
from common.jsonl import read_jsonl
from common.last_known_db import empty_stats, safe_backfill_from_retail_history
from common.translations import normalize_discount_type, translate_record_fields
from common.ref_type_policy import apply_ref_type_policy

INT_COLUMNS = {"main_rank", "bsr_rank"}
BOOL_COLUMNS = {"redirect"}


def _account_delete_names() -> list[str]:
    return list(dict.fromkeys([ACCOUNT_NAME, RETAILER]))


def _quote(ident: str) -> str:
    return '"' + str(ident).replace('"', '""') + '"'


def _as_int(value: Any) -> int | None:
    try:
        if value in ("", None):
            return None
        return int(float(str(value).replace(",", "").strip()))
    except (TypeError, ValueError):
        return None


def _as_bool(value: Any) -> bool | None:
    if value in ("", None):
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return None


def _db_value(value: Any, column: str) -> Any:
    if column == "savings":
        return parsers.normalize_savings_percentage(value)
    if column in INT_COLUMNS:
        return _as_int(value)
    if column in BOOL_COLUMNS:
        return _as_bool(value)
    if column == "discount_type":
        # Final write-boundary guard for callers that bypass make_row().
        return normalize_discount_type(value)
    return None if value in ("", None) else value


def _record_key(rec: dict[str, Any] | None) -> str:
    if not rec:
        return ""
    return str(rec.get("asin") or rec.get("item") or "").strip()


def _first(*values: Any) -> Any:
    for value in values:
        if value not in (None, ""):
            return value
    return None


def _calendar_week(value: str | None = None) -> str:
    if value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return "w" + str(dt.isocalendar().week)
        except ValueError:
            pass
    return run_meta("a")["calendar_week"]



def _normalize_count(value: Any) -> str | None:
    parsed = siel_log.parse_count_of_ratings(value)
    return parsed



def _normalize_merged_row(row: dict[str, Any]) -> dict[str, Any]:
    for field in ("final_sku_price", "original_sku_price"):
        if row.get(field) not in (None, ""):
            row[field] = siel_log.parse_amzn_apex_price(row.get(field))
    siel_log.apply_price_relationship(row)
    if row.get("star_rating") not in (None, ""):
        row["star_rating"] = siel_log.parse_star_rating(row.get("star_rating"))
    if row.get("count_of_star_ratings") not in (None, ""):
        row["count_of_star_ratings"] = _normalize_count(row.get("count_of_star_ratings"))
    if row.get("model_year") not in (None, ""):
        row["model_year"] = siel_log.parse_model_year(row.get("model_year"))
    if row.get("sku_assurance") not in (None, ""):
        row["sku_assurance"] = siel_log.parse_sku_assurance(row.get("sku_assurance"))
    return row

def split_records(records: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    main: dict[str, dict[str, Any]] = {}
    bsr: dict[str, dict[str, Any]] = {}
    details: list[dict[str, Any]] = []
    for rec in records:
        stage = rec.get("stage")
        key = _record_key(rec)
        if stage == "main" and key:
            main.setdefault(key, rec)
        elif stage == "bsr" and key:
            bsr.setdefault(key, rec)
        elif stage == "detail":
            details.append(rec)
    return main, bsr, details


def make_row(cfg, main_rec: dict[str, Any] | None, bsr_rec: dict[str, Any] | None,
             detail_rec: dict[str, Any] | None) -> dict[str, Any] | None:
    detail_rec = detail_rec or {}
    detail_skip = detail_rec.get("_detail_skip")
    redirect_listing_only = detail_skip in {"asin_mismatch", "url_mismatch_name_mismatch"} and detail_rec.get("redirect") is True
    if detail_skip and not redirect_listing_only:
        return None

    primary = main_rec or bsr_rec or detail_rec
    if not primary:
        return None
    redirect_use_landing = detail_rec.get("_redirect_use_landing") is True and detail_rec.get("redirect") is True
    detail_first = redirect_use_landing
    detail_values = {} if redirect_listing_only else detail_rec
    # Filter each source before choosing priority. An invalid listing coupon
    # must not hide a valid deal label collected from the detail page.
    discount_type = _first(
        normalize_discount_type(primary.get("discount_type")),
        normalize_discount_type(detail_values.get("discount_type")),
    )
    crawl_dt = _first(detail_rec.get("crawl_datetime"), primary.get("crawl_datetime"), detail_rec.get("crawl_strdatetime"))
    item = _first(detail_rec.get("item"), detail_rec.get("landing_asin"), primary.get("item"), primary.get("asin"))
    if redirect_listing_only:
        item = _first(primary.get("item"), primary.get("asin"), detail_rec.get("asin"))
    row = {
        "account_name": ACCOUNT_NAME,
        "product": getattr(cfg, "PRODUCT", "").upper(),
        "country": COUNTRY,
        "page_type": "main" if main_rec else "bsr",
        "crawl_strdatetime": crawl_dt,
        "calendar_week": _first(detail_rec.get("calendar_week"), primary.get("calendar_week"), _calendar_week(crawl_dt)),
        "batch_id": _first(detail_rec.get("batch_id"), primary.get("batch_id")),
        "main_rank": (main_rec or {}).get("main_rank"),
        "bsr_rank": (bsr_rec or {}).get("bsr_rank"),
        "item": item,
        "product_url": _first(primary.get("product_url"), detail_rec.get("product_url")),
        "redirect": detail_rec.get("redirect") if detail_rec.get("redirect") is not None else False,
        "retailer_sku_name": _first(
            primary.get("retailer_sku_name") if detail_first else None,
            detail_values.get("retailer_sku_name"),
            primary.get("retailer_sku_name"),
        ),
        "final_sku_price": _first(
            detail_values.get("final_sku_price"),
            primary.get("final_sku_price"),
        ),
        "original_sku_price": _first(
            detail_values.get("original_sku_price"),
            primary.get("original_sku_price"),
        ),
        "savings": detail_values.get("savings"),
        "sku_popularity": _first(primary.get("sku_popularity"), detail_values.get("sku_popularity")),
        "number_of_units_purchased_past_month": _first(
            detail_values.get("number_of_units_purchased_past_month"),
            primary.get("number_of_units_purchased_past_month"),
        ),
        "sku_status": _first(primary.get("sku_status"), detail_values.get("sku_status")),
        "available_quantity_for_purchase": parsers.normalize_available_quantity(
            (main_rec or {}).get("available_quantity_for_purchase")
        ),
        "discount_type": discount_type,
    }
    detail_fields = [
        "delivery_availability", "fastest_delivery",
        "inventory_status", "screen_size", "model_year", "sku",
        "sku_assurance", "estimated_annual_electricity_use", "retailer_sku_name_similar",
        "star_rating", "count_of_star_ratings",
        "summarized_review_content", "detailed_review_content",
        "ref_refrigerator_type", "ref_capacity",
    ]
    for field in detail_fields:
        row[field] = _first(detail_values.get(field), primary.get(field))
    if redirect_listing_only:
        row["_redirect_listing_only"] = True
    observation = detail_rec.get("_column_evidence")
    if (isinstance(observation, dict) and not row["redirect"] and not detail_skip
            and observation.get("item") == row["item"] and observation.get("product_url") == row["product_url"]):
        row["_column_evidence"] = observation
    _normalize_merged_row(row)
    translate_record_fields(row)
    return row


def merge_jsonl(cfg, jsonl_path: str | Path) -> list[dict[str, Any]]:
    records = read_jsonl(jsonl_path)
    main, bsr, details = split_records(records)
    rows: list[dict[str, Any]] = []
    detail_keys = set()
    for detail in details:
        key = _record_key(detail)
        if not key:
            continue
        detail_keys.add(key)
        row = make_row(cfg, main.get(key), bsr.get(key), detail)
        if row:
            rows.append(row)
    return rows


def _connect():
    config = db_config()
    if not config:
        raise RuntimeError("config.DB_CONFIG missing")
    import psycopg2

    return psycopg2.connect(
        host=config.get("host"),
        port=int(config.get("port") or 5432),
        user=config.get("user"),
        password=config.get("password"),
        dbname=config.get("database"),
        connect_timeout=10,
    )


def _existing_columns(conn, schema: str, table: str) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
            (schema, table),
        )
        return [r[0] for r in cur.fetchall()]


def _safe_item_mst_upsert(conn, schema: str, product_lower: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    try:
        with conn.cursor() as cur:
            cur.execute("SAVEPOINT seg_item_mst_upsert")
        result = item_mst.upsert_item_mst_batch(conn, schema, product_lower, rows)
        with conn.cursor() as cur:
            cur.execute("RELEASE SAVEPOINT seg_item_mst_upsert")
        return result
    except Exception as exc:  # noqa: BLE001
        with conn.cursor() as cur:
            cur.execute("ROLLBACK TO SAVEPOINT seg_item_mst_upsert")
        return {"attempted": 0, "upserted": 0, "skipped": True, "reason": f"{type(exc).__name__}: {exc}"}


def insert_rows(cfg, rows: list[dict[str, Any]], *, dry_run: bool = False,
                manifest_name: str = "step14_jsonl_db_save_manifest.json", attempt=None) -> dict[str, Any]:
    for row in rows:
        apply_ref_type_policy(row)
        if "savings" in row:
            row["savings"] = parsers.normalize_savings_percentage(row["savings"])
    out = category_output_root(cfg.PRODUCT)
    schema, table = split_table(cfg.DB_TABLE)
    batch_ids = sorted({str(r.get("batch_id") or "").strip() for r in rows if r.get("batch_id")})
    product_lower = getattr(cfg, "PRODUCT", "").lower()
    production_table = cfg.DB_TABLE == f"dx_seg.dx_seg_{product_lower}_retail_com"
    manifest: dict[str, Any] = {
        "run_type": "jsonl_db_save",
        "product": cfg.PRODUCT,
        "schema": schema,
        "table": table,
        "rows_full": len(rows),
        "batch_ids": batch_ids,
        "dry_run": dry_run,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    preview_path = out / "amzn_full_output.csv"
    preview_fields = [f for f in BASE_FIELDS if any(f in row for row in rows)]
    preview_rows = [
        {field: row.get(field) for field in preview_fields}
        for row in rows
    ]
    write_csv(preview_path, preview_rows, preview_fields)
    manifest["preview_csv"] = str(preview_path)
    if not rows:
        manifest.update(success=False, inserted_total=0, message="no merged rows")
        write_json(out / manifest_name, manifest)
        return manifest
    if dry_run:
        manifest.update(success=True, skipped=True, inserted_total=0)
        write_json(out / manifest_name, manifest)
        return manifest

    conn = _connect()
    try:
        with conn:
            existing = _existing_columns(conn, schema, table)
            if not existing:
                manifest.update(success=True, skipped=True, inserted_total=0, message=f"table {schema}.{table} not found")
                write_json(out / manifest_name, manifest)
                return manifest
            # retail.com history is the source of truth for backfill. The old
            # item_mst fill matched item+account only and could cross product
            # title changes, so it is intentionally not called here.
            last_known = safe_backfill_from_retail_history(
                conn,
                schema=schema,
                table=table,
                rows=rows,
                account_names=_account_delete_names(),
                product=cfg.PRODUCT,
                fields=("sku", *item_mst.SPEC_COLS.get(product_lower, ())),
            )
            manifest["last_known_db_backfill"] = last_known
            preview_rows = [
                {field: row.get(field) for field in preview_fields}
                for row in rows
            ]
            write_csv(preview_path, preview_rows, preview_fields)
            print(
                f"[db/{cfg.PRODUCT}] last-known DB backfill "
                f"recovered_rows={last_known['recovered_rows']} "
                f"recovered_fields={last_known['recovered_fields']} "
                f"error={last_known['error'] or 'none'}",
                flush=True,
            )
            insert_cols = [c for c in existing if c != "id" and any(c in r for r in rows)]
            deleted = 0
            with conn.cursor() as cur:
                if batch_ids:
                    if production_table:
                        column_evidence.invalidate_existing(cfg.PRODUCT.upper(), batch_ids)
                    cur.execute(
                        f"DELETE FROM {_quote(schema)}.{_quote(table)} WHERE batch_id = ANY(%s) AND account_name = ANY(%s)",
                        (batch_ids, _account_delete_names()),
                    )
                    deleted = cur.rowcount
                col_sql = ", ".join(_quote(c) for c in insert_cols)
                placeholders = ", ".join(["%s"] * len(insert_cols))
                cur.executemany(
                    f"INSERT INTO {_quote(schema)}.{_quote(table)} ({col_sql}) VALUES ({placeholders})",
                    [tuple(_db_value(r.get(c), c) for c in insert_cols) for r in rows],
                )
            mst = _safe_item_mst_upsert(conn, schema, product_lower, [r for r in rows if not r.get("_redirect_listing_only")])
    finally:
        conn.close()

    if attempt and production_table and {"batch_id", "crawl_strdatetime", "main_rank", "bsr_rank"} <= set(insert_cols):
        attempt.committed_rows(rows, "crawl_strdatetime")

    manifest.update(
        success=True,
        skipped=False,
        deleted_existing=deleted,
        inserted_total=len(rows),
        inserted_columns=insert_cols,
        item_mst=mst,
    )
    write_json(out / manifest_name, manifest)
    if production_table and "savings" in insert_cols:
        column_evidence.publish(cfg.PRODUCT.upper(), preview_path, rows)
    return manifest


def insert_jsonl(cfg, jsonl_path: str | Path, *, dry_run: bool = False,
                 expected_rows: int | None = None, attempt=None) -> dict[str, Any]:
    rows = merge_jsonl(cfg, jsonl_path)
    if expected_rows is not None and len(rows) != expected_rows:
        raise RuntimeError(
            "JSONL completeness gate failed before DB insert: "
            f"merged_rows={len(rows)} expected_rows={expected_rows}"
        )
    manifest = insert_rows(cfg, rows, dry_run=dry_run, **({"attempt": attempt} if attempt else {}))
    manifest["jsonl_path"] = str(jsonl_path)
    write_json(category_output_root(cfg.PRODUCT) / "step14_jsonl_db_save_manifest.json", manifest)
    return manifest


class StreamingRetailInserter:
    """Streaming retail_com inserter. Product_list is intentionally excluded."""

    def __init__(self, cfg, *, batch_id: str, dry_run: bool = False):
        self.cfg = cfg
        self.batch_id = batch_id
        self.dry_run = dry_run
        self.schema, self.table = split_table(cfg.DB_TABLE)
        self.product_lower = getattr(cfg, "PRODUCT", "").lower()
        self.main: dict[str, dict[str, Any]] = {}
        self.bsr: dict[str, dict[str, Any]] = {}
        self.inserted = 0
        self.deleted = 0
        self.errors: list[str] = []
        self.last_known = empty_stats()
        self.conn = None
        self.insert_cols: list[str] = []
        if not dry_run:
            self.conn = _connect()
            existing = _existing_columns(self.conn, self.schema, self.table)
            self.insert_cols = [c for c in existing if c != "id"]
            if self.insert_cols:
                with self.conn:
                    with self.conn.cursor() as cur:
                        cur.execute(
                            f"DELETE FROM {_quote(self.schema)}.{_quote(self.table)} WHERE batch_id = %s AND account_name = ANY(%s)",
                            (batch_id, _account_delete_names()),
                        )
                        self.deleted = cur.rowcount

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def handle(self, rec: dict[str, Any]) -> None:
        stage = rec.get("stage")
        key = _record_key(rec)
        if stage == "main" and key:
            self.main.setdefault(key, rec)
            return
        if stage == "bsr" and key:
            self.bsr.setdefault(key, rec)
            return
        if stage == "detail" and key:
            row = make_row(self.cfg, self.main.get(key), self.bsr.get(key), rec)
            if row:
                self.insert_row(row)

    def insert_row(self, row: dict[str, Any]) -> None:
        apply_ref_type_policy(row)
        if self.dry_run:
            self.inserted += 1
            return
        if self.conn is None or not self.insert_cols:
            return
        insert_cols = [c for c in self.insert_cols if c in row]
        if not insert_cols:
            return
        try:
            with self.conn:
                backfill = safe_backfill_from_retail_history(
                    self.conn,
                    schema=self.schema,
                    table=self.table,
                    rows=[row],
                    account_names=_account_delete_names(),
                    product=self.cfg.PRODUCT,
                    fields=("sku", *item_mst.SPEC_COLS.get(self.product_lower, ())),
                )
                self.last_known["eligible_rows"] += backfill["eligible_rows"]
                self.last_known["queried_items"] += backfill["queried_items"]
                self.last_known["history_rows"] += backfill["history_rows"]
                self.last_known["matched_history_rows"] += backfill["matched_history_rows"]
                self.last_known["recovered_rows"] += backfill["recovered_rows"]
                for field, count in backfill["recovered_fields"].items():
                    self.last_known["recovered_fields"][field] = (
                        self.last_known["recovered_fields"].get(field, 0) + count
                    )
                if backfill["error"]:
                    self.last_known["error"] = backfill["error"]
                with self.conn.cursor() as cur:
                    col_sql = ", ".join(_quote(c) for c in insert_cols)
                    placeholders = ", ".join(["%s"] * len(insert_cols))
                    cur.execute(
                        f"INSERT INTO {_quote(self.schema)}.{_quote(self.table)} ({col_sql}) VALUES ({placeholders})",
                        tuple(_db_value(row.get(c), c) for c in insert_cols),
                    )
                if not row.get("_redirect_listing_only"):
                    _safe_item_mst_upsert(self.conn, self.schema, self.product_lower, [row])
            self.inserted += 1
        except Exception as exc:  # noqa: BLE001
            self.errors.append(f"{type(exc).__name__}: {exc}")

    def summary(self) -> dict[str, Any]:
        return {
            "stage": "db_insert_summary",
            "inserted_total": self.inserted,
            "deleted_existing": self.deleted,
            "rows_full": self.inserted,
            "errors": self.errors[:20],
            "last_known_db_backfill": self.last_known,
        }
