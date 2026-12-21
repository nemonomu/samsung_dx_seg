"""Preview, then explicitly apply a delivery-only correction to existing OTTO batches.

No crawler, INSERT, DELETE, schema changes, or source CSV writes. The saved preview
binds exact DB row IDs and every other column's fingerprint. Apply rechecks them,
updates only delivery_availability, and verifies all scoped rows before commit.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import date, datetime, timezone
from pathlib import Path

from common.delivery_postprocess import FIELD, prepare
from common.delivery_translation import VERSION, translate
from common.io_util import OTTO_ROOT, db_config, read_csv, write_csv, write_json

class ValidationError(ValueError):
    '''Safe validation message, independent of driver/config exception text.'''


TABLES = {category: f"dx_seg.dx_seg_{category}_retail_com" for category in ("tv", "ref", "ldy")}
IDENTITY = ("batch_id", "account_name", "product", "country", "item", "product_url", "crawl_strdatetime")


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     default=str, separators=(",", ":")).encode("utf-8")).hexdigest()


def other_digest(row: dict) -> str:
    return digest({key: value for key, value in row.items() if key != FIELD})


def sources(root: Path, batches: dict, day: str, expected_rows: int, log_layout=False) -> list[dict]:
    scopes = []
    for category, table in TABLES.items():
        out = root / category if log_layout else root / category / "data" / "output"
        full_path, raw_path = out / "otto_full_output.csv", out / "otto_final_targets.csv"
        full, raw = read_csv(full_path), read_csv(raw_path)
        if len(full) != expected_rows:
            raise ValidationError(f"{category}: expected {expected_rows} source rows, got {len(full)}")
        for row in full:
            if (row.get("batch_id") != batches[category] or row.get("account_name") != "OTTO"
                    or row.get("product") != category.upper() or row.get("country") != "SEG"
                    or str(row.get("crawl_strdatetime", ""))[:10] != day):
                raise ValidationError(f"{category}: source batch/date/scope mismatch")
        updated, audit = prepare(full, raw)
        records = []
        for row, after, change in zip(full, updated, audit):
            records.append({"identity": {key: row[key] for key in IDENTITY},
                            "raw": change["raw"], "status": change["status"],
                            "csv_before": row[FIELD], "after": after[FIELD]})
        scopes.append({"category": category, "table": table, "batch_id": batches[category],
                       "source_files": {str(p.resolve()): hashlib.sha256(p.read_bytes()).hexdigest()
                                        for p in (full_path, raw_path)}, "records": records})
    return scopes


def select_rows(cur, scope: dict, *, lock=False) -> list[dict]:
    table = TABLES.get(scope["category"])
    if scope["table"] != table:
        raise ValidationError("Unsupported table")
    # Table names come exclusively from the fixed allowlist, never user SQL.
    cur.execute(f"SELECT * FROM {table} WHERE batch_id=%s AND account_name=%s "
                "AND product=%s AND country=%s" + (" FOR UPDATE" if lock else ""),
                (scope["batch_id"], "OTTO", scope["category"].upper(), "SEG"))
    columns = [column[0] for column in cur.description]
    required = set(IDENTITY) | {"id", FIELD}
    if not required.issubset(columns):
        raise ValidationError("Required DB identity/delivery columns missing")
    return [dict(zip(columns, values)) for values in cur.fetchall()]


def match_rows(scope: dict, rows: list[dict]) -> list[tuple[dict, dict]]:
    if len(rows) != len(scope["records"]):
        raise ValidationError(f"{scope['category']}: DB/source row count differs")
    index, ids = {}, set()
    for row in rows:
        key = (str(row["item"]), row["product_url"])
        if key in index or row["id"] is None or str(row["id"]) in ids:
            raise ValidationError("Duplicate or missing DB row identity")
        index[key] = row
        ids.add(str(row["id"]))
    pairs, seen = [], set()
    for record in scope["records"]:
        identity = record["identity"]
        key = (str(identity["item"]), identity["product_url"])
        if key not in index or key in seen:
            raise ValidationError("Missing/duplicate DB match")
        seen.add(key)
        row = index[key]
        if any(str(row[key]) != str(identity[key]) for key in IDENTITY):
            raise ValidationError("DB batch/date/identity differs from source")
        pairs.append((record, row))
    return pairs


def bind_preview(cur, scopes: list[dict]) -> None:
    for scope in scopes:
        for record, row in match_rows(scope, select_rows(cur, scope)):
            if row[FIELD] not in (record["csv_before"], record["after"]):
                raise ValidationError("DB delivery differs from both source and proposed value; review required")
            record.update(db_id=row["id"], before=row[FIELD], other_columns_sha256=other_digest(row))


def validate_plan(plan: dict) -> None:
    if plan["mode"] != "db_preview" or plan["version"] != VERSION:
        raise ValidationError("Apply requires a DB preview produced by the current translator")
    if [s["category"] for s in plan["scopes"]] != list(TABLES):
        raise ValidationError("Exactly TV/REF/LDY scopes required")
    date.fromisoformat(plan["date"])
    for scope in plan["scopes"]:
        if scope["table"] != TABLES[scope["category"]] or not scope["records"]:
            raise ValidationError("Invalid preview scope")
        for record in scope["records"]:
            result = translate(record["raw"])
            if record["status"] != "verified" or result.status != "verified" or record["after"] != result.text:
                raise ValidationError("Unverified translation in preview; apply blocked")
            identity = record["identity"]
            if (identity["batch_id"] != scope["batch_id"] or identity["account_name"] != "OTTO"
                    or identity["country"] != "SEG" or identity["product"] != scope["category"].upper()
                    or identity["crawl_strdatetime"][:10] != plan["date"]):
                raise ValidationError("Preview identity mismatch")


def apply_transaction(conn, plan: dict, expect_changes: int) -> dict:
    validate_plan(plan)
    planned = sum(r["before"] != r["after"] for s in plan["scopes"] for r in s["records"])
    if planned != expect_changes:
        raise ValidationError(f"Expected {expect_changes} preview changes, got {planned}")
    changed = 0
    with conn:  # All three categories commit together, or all roll back.
        with conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute("SET LOCAL statement_timeout = '60s'")
            pending = []
            for scope in plan["scopes"]:
                for record, row in match_rows(scope, select_rows(cur, scope, lock=True)):
                    if (str(row["id"]) != str(record["db_id"])
                            or other_digest(row) != record["other_columns_sha256"]):
                        raise ValidationError("DB row or another column changed since preview; create a new preview")
                    if row[FIELD] == record["after"]:
                        continue  # Explicitly idempotent, including a retry after lost connection.
                    if row[FIELD] != record["before"]:
                        raise ValidationError("DB delivery changed since preview; create a new preview")
                    pending.append((scope, record))
            for scope, record in pending:
                identity = record["identity"]
                cur.execute(f"UPDATE {scope['table']} SET delivery_availability=%s "
                            "WHERE id=%s AND batch_id=%s AND account_name=%s AND product=%s AND country=%s "
                            "AND item=%s AND product_url=%s AND delivery_availability IS NOT DISTINCT FROM %s",
                            (record["after"], record["db_id"], scope["batch_id"], "OTTO",
                             scope["category"].upper(), "SEG", identity["item"], identity["product_url"], record["before"]))
                if cur.rowcount != 1:
                    raise ValidationError("UPDATE did not match exactly one row; rolling back all categories")
                changed += 1
            # Also execute deferred triggers before checking unchanged columns.
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
            for scope in plan["scopes"]:
                for record, row in match_rows(scope, select_rows(cur, scope)):
                    if row[FIELD] != record["after"] or other_digest(row) != record["other_columns_sha256"]:
                        raise ValidationError("Post-update verification failed (including other columns); rolling back")
    return {"status": "COMMITTED", "updated": changed, "planned_changes": planned,
            "already_correct": sum(len(s["records"]) for s in plan["scopes"]) - changed,
            "other_columns_unchanged": True}


def connect_db(*, readonly: bool):
    import psycopg2
    config = db_config()  # Used only on the operator's machine; never logged.
    if not config:
        raise ValidationError("DB configuration missing")
    conn = psycopg2.connect(host=config.get("host"), port=int(config.get("port") or 5432),
                            user=config.get("user"), password=config.get("password"),
                            dbname=config.get("database"), connect_timeout=10)
    try:
        conn.set_session(readonly=readonly, isolation_level="REPEATABLE READ" if readonly else "SERIALIZABLE")
    except Exception:
        conn.close()
        raise
    return conn


def save_plan(out: Path, plan: dict) -> None:
    write_json(out / "plan.json", {"sha256": digest(plan), "plan": plan})
    rows = []
    for scope in plan["scopes"]:
        for record in scope["records"]:
            before = record.get("before", record["csv_before"])
            rows.append(dict(category=scope["category"], **record["identity"], db_id=record.get("db_id"),
                             raw=record["raw"], before=before, after=record["after"],
                             changed=before != record["after"], status=record["status"]))
    write_csv(out / "comparison.csv", rows)
    write_csv(out / "changes.csv", [r for r in rows if r["changed"]])
    summary = {"mode": plan["mode"], "date": plan["date"], "rows": len(rows),
               "changed": sum(r["changed"] for r in rows),
               "review_required": sum(r["status"] != "verified" for r in rows),
               "categories": {s["category"]: {"batch_id": s["batch_id"], "rows": len(s["records"]),
                   "changed": sum(r.get("before", r["csv_before"]) != r["after"] for r in s["records"])}
                              for s in plan["scopes"]}}
    write_json(out / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", help="Exact source crawl date (YYYY-MM-DD); required for preview")
    parser.add_argument("--batch", action="append", default=[], help="Repeat tv=..., ref=..., ldy=...")
    parser.add_argument("--root", type=Path, default=OTTO_ROOT, help="OTTO root or archived log root")
    parser.add_argument("--log-layout", action="store_true", help="CSV files directly under root/tv, root/ref, root/ldy")
    parser.add_argument("--expected-rows", type=int, default=300, help="Required row count per category")
    parser.add_argument("--offline", action="store_true", help="Source-only preview; cannot be applied")
    parser.add_argument("--out", type=Path, help="New report directory (must not already exist)")
    parser.add_argument("--apply", type=Path, help="Explicitly apply a previously reviewed DB plan.json")
    parser.add_argument("--expect-changes", type=int, help="Required with --apply: changed count in reviewed preview")
    args = parser.parse_args(argv)
    if args.apply:
        if args.offline or args.batch or args.date or args.expect_changes is None:
            parser.error("--apply requires --expect-changes; omit --offline, --date and --batch")
    elif not args.date or args.expected_rows < 1 or args.expect_changes is not None:
        parser.error("Preview requires --date and a positive --expected-rows; omit --expect-changes")
    out = args.out or OTTO_ROOT.parent / "logs" / ("otto_delivery_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
    out.mkdir(parents=True, exist_ok=False)
    conn = None
    applying = False
    try:
        if args.apply:
            envelope = json.loads(args.apply.read_text(encoding="utf-8"))
            plan = envelope["plan"]
            if digest(plan) != envelope["sha256"]:
                raise ValidationError("Preview file changed; generate a new preview")
            validate_plan(plan)
            # Preserve the exact approved comparison in the apply audit directory.
            save_plan(out, plan)
            write_json(out / "result.json", {"status": "STARTED", "plan_sha256": envelope["sha256"]})
            conn = connect_db(readonly=False)
            applying = True
            result = apply_transaction(conn, plan, args.expect_changes)
            write_json(out / "result.json", result)
            print(json.dumps(result, indent=2))
        else:
            date.fromisoformat(args.date)
            batches = {}
            for entry in args.batch:
                category, separator, batch = entry.partition("=")
                if not separator or category not in TABLES or category in batches or not re.fullmatch(r"o_\d{8}_\d{6}", batch):
                    raise ValidationError("Use each of --batch tv=o_... --batch ref=o_... --batch ldy=o_... exactly once")
                batches[category] = batch
            if set(batches) != set(TABLES):
                raise ValidationError("Explicit TV/REF/LDY batch IDs required")
            scopes = sources(args.root, batches, args.date, args.expected_rows, args.log_layout)
            if not args.offline:
                conn = connect_db(readonly=True)
                with conn:
                    with conn.cursor() as cur:
                        cur.execute("SET LOCAL statement_timeout = '60s'")
                        bind_preview(cur, scopes)
            plan = {"version": VERSION, "mode": "offline" if args.offline else "db_preview", "date": args.date,
                    "created_at": datetime.now(timezone.utc).isoformat(), "scopes": scopes}
            save_plan(out, plan)
        print(f"LOG_FOLDER: {out.resolve()}")
        return 0
    except Exception as exc:
        # Driver exception messages can contain connection details. Log only safe validation errors.
        detail = str(exc) if isinstance(exc, ValidationError) else type(exc).__name__
        status = "FAILED_OR_COMMIT_UNKNOWN" if applying else "FAILED"
        write_json(out / "error.json", {"status": status, "error": detail})
        print(f"{status}: {detail}\nLOG_FOLDER: {out.resolve()}")
        return 1
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
