from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import repair_delivery as repair
from common.delivery_translation import VERSION, translate
from common.io_util import write_csv


class FakeDB:
    """Transactional DB double: rollback restores rows; SQL writes are allowlisted."""
    def __init__(self, rows):
        self.rows = copy.deepcopy(rows)
        self.commits = self.rollbacks = 0
        self.writes = []
        self.trigger = False
        self.deferred_trigger = False
        self.fail_at = None
        self.bad_rowcount = False

    def __enter__(self):
        self.snapshot = copy.deepcopy(self.rows)
        return self

    def __exit__(self, kind, *_):
        if kind:
            self.rows = self.snapshot
            self.rollbacks += 1
        else:
            self.commits += 1

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        pass


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def execute(self, sql, params=()):
        if sql.startswith("SET "):
            if sql == "SET CONSTRAINTS ALL IMMEDIATE" and self.conn.deferred_trigger:
                self.conn.rows[0]["price"] = "999.99"
            return
        if sql.startswith("SELECT *"):
            batch, account, product, country = params
            rows = [r for r in self.conn.rows if (r["batch_id"], r["account_name"], r["product"], r["country"])
                    == (batch, account, product, country)]
            self.description = [(k,) for k in self.conn.rows[0]]
            self.values = [tuple(r[k[0]] for k in self.description) for r in rows]
            return
        assert sql.startswith("UPDATE ")
        assert sql.split(" SET ")[1].split(" WHERE ")[0] == "delivery_availability=%s"
        self.conn.writes.append((sql, params))
        if len(self.conn.writes) == self.conn.fail_at:
            raise RuntimeError("simulated DB failure")
        after, rid, batch, account, product, country, item, url, before = params
        matched = [r for r in self.conn.rows if (r["id"], r["batch_id"], r["account_name"], r["product"],
                   r["country"], r["item"], r["product_url"], r[repair.FIELD])
                   == (rid, batch, account, product, country, item, url, before)]
        self.rowcount = 0 if self.conn.bad_rowcount else len(matched)
        for row in matched:
            row[repair.FIELD] = after
            if self.conn.trigger:
                row["crawl_strdatetime"] = "2026-12-13 00:00:00"

    def fetchall(self):
        return self.values


def fixture():
    rows, scopes = [], []
    for number, (category, table) in enumerate(repair.TABLES.items(), 1):
        batch = f"o_20261212_0{number}0000"
        records = []
        for i in range(2):
            raw = "lieferbar bis Weihnachten - in 5-6 Werktagen bei dir" if i == 0 else "bis Mi., 16. Dez. bei dir"
            after = translate(raw).text
            before = "Available - in 5-6 Werktagen bei dir" if i == 0 else after
            identity = {"batch_id": batch, "account_name": "OTTO", "product": category.upper(), "country": "SEG",
                        "item": f"p{number}_{i}", "product_url": f"https://www.otto.de/p/{number}_{i}/",
                        "crawl_strdatetime": f"2026-12-12 0{number}:00:00"}
            rows.append(dict(identity, id=number * 10 + i, delivery_availability=before,
                             price="12.30", calendar_week="w50", main_rank=i + 1, bsr_rank=None))
            records.append(dict(identity=identity, raw=raw, status="verified", csv_before=before, after=after))
        scopes.append(dict(category=category, table=table, batch_id=batch, records=records))
    db = FakeDB(rows)
    with db.cursor() as cur:
        repair.bind_preview(cur, scopes)
    return db, {"mode": "db_preview", "date": "2026-12-12", "version": VERSION, "scopes": scopes}


def test_only_delivery_changes_all_scopes_and_repeat_is_noop():
    db, plan = fixture()
    original = copy.deepcopy(db.rows)
    result = repair.apply_transaction(db, plan, 3)
    assert result["updated"] == 3 and result["other_columns_unchanged"]
    assert db.commits == 1
    for before, after in zip(original, db.rows):
        assert {k: v for k, v in before.items() if k != repair.FIELD} == {
            k: v for k, v in after.items() if k != repair.FIELD}
    assert repair.apply_transaction(db, plan, 3)["updated"] == 0
    assert len(db.writes) == 3


@pytest.mark.parametrize("failure", ["missing", "duplicate", "other_column", "delivery", "wrong_id", "date"])
def test_stale_or_ambiguous_db_aborts_before_any_update(failure):
    db, plan = fixture()
    if failure == "missing":
        db.rows.pop()
    elif failure == "duplicate":
        db.rows.append(copy.deepcopy(db.rows[0]))
    elif failure == "other_column":
        db.rows[-1]["price"] = "100.00"
    elif failure == "delivery":
        db.rows[-1][repair.FIELD] = "Unexpected manual correction"
    elif failure == "wrong_id":
        db.rows[-1]["id"] = 1000
    else:
        db.rows[-1]["crawl_strdatetime"] = "2026-12-13 01:00:00"
    before = copy.deepcopy(db.rows)
    with pytest.raises(ValueError):
        repair.apply_transaction(db, plan, 3)
    assert db.rows == before and not db.writes and db.rollbacks == 1


@pytest.mark.parametrize("failure", ["trigger", "deferred_trigger", "sql", "rowcount"])
def test_all_categories_rollback_on_failure_or_trigger_changes(failure):
    db, plan = fixture()
    before = copy.deepcopy(db.rows)
    if failure == "sql":
        db.fail_at = 3
    elif failure == "rowcount":
        db.bad_rowcount = True
    else:
        setattr(db, failure, True)
    with pytest.raises((ValueError, RuntimeError)):
        repair.apply_transaction(db, plan, 3)
    assert db.rows == before and db.commits == 0 and db.rollbacks == 1


@pytest.mark.parametrize("failure", ["offline", "unverified", "wrong_translation", "table", "count"])
def test_unreviewed_or_wrong_plan_cannot_apply(failure):
    db, plan = fixture()
    if failure == "offline":
        plan["mode"] = "offline"
    elif failure == "unverified":
        plan["scopes"][0]["records"][0]["status"] = "review_required"
    elif failure == "wrong_translation":
        plan["scopes"][0]["records"][1]["after"] = "Until May 16th with you"
    elif failure == "table":
        plan["scopes"][0]["table"] = "other.table"
    with pytest.raises(ValueError):
        repair.apply_transaction(db, plan, 4 if failure == "count" else 3)
    assert not db.writes and db.commits == 0


def test_default_cli_is_readonly_preview_and_apply_uses_reviewed_plan(tmp_path):
    db, plan = fixture()
    preview, applied = tmp_path / "preview", tmp_path / "applied"
    batches = [part for s in plan["scopes"] for part in ("--batch", s["category"] + "=" + s["batch_id"])]
    with patch.object(repair, "sources", return_value=plan["scopes"]), \
         patch.object(repair, "connect_db", return_value=db) as connect:
        assert repair.main(["--date", "2026-12-12", *batches, "--out", str(preview)]) == 0
        connect.assert_called_once_with(readonly=True)
        assert not db.writes
    with patch.object(repair, "connect_db", return_value=db) as connect:
        assert repair.main(["--apply", str(preview / "plan.json"), "--expect-changes", "3", "--out", str(applied)]) == 0
        connect.assert_called_once_with(readonly=False)
    assert json.loads((applied / "result.json").read_text())["updated"] == 3


def test_tampered_preview_is_rejected_without_db_connection(tmp_path):
    _, plan = fixture()
    repair.save_plan(tmp_path, plan)
    path = tmp_path / "plan.json"
    envelope = json.loads(path.read_text(encoding="utf-8"))
    envelope["plan"]["scopes"][0]["records"][0]["after"] = "tampered"
    path.write_text(json.dumps(envelope), encoding="utf-8")
    with patch.object(repair, "connect_db") as connect:
        assert repair.main(["--apply", str(path), "--expect-changes", "3", "--out", str(tmp_path / "rejected")]) == 1
        connect.assert_not_called()


def test_driver_configuration_error_text_is_not_written_to_reports(tmp_path, capsys):
    _, plan = fixture()
    repair.save_plan(tmp_path, plan)
    with patch.object(repair, "connect_db", side_effect=ValueError("FAKE_PRIVATE_CONNECTION_VALUE")):
        assert repair.main(["--apply", str(tmp_path / "plan.json"), "--expect-changes", "3",
                            "--out", str(tmp_path / "failed")]) == 1
    assert "FAKE_PRIVATE_CONNECTION_VALUE" not in capsys.readouterr().out
    assert "FAKE_PRIVATE_CONNECTION_VALUE" not in (tmp_path / "failed" / "error.json").read_text()


def test_offline_source_validation_preserves_files_and_does_not_connect(tmp_path):
    db, plan = fixture()
    batches = {}
    hashes = {}
    for scope in plan["scopes"]:
        category = scope["category"]
        batches[category] = scope["batch_id"]
        folder = tmp_path / category / "data" / "output"
        full = [dict(r) for r in db.rows if r["product"] == category.upper()]
        targets = [{"product_id": r["identity"]["item"], "product_url": r["identity"]["product_url"],
                    "delivery_availability_raw": r["raw"], repair.FIELD: r["csv_before"]} for r in scope["records"]]
        for name, rows in (("otto_full_output.csv", full), ("otto_final_targets.csv", targets)):
            path = folder / name
            write_csv(path, rows)
            hashes[path] = path.read_bytes()
    with patch.object(repair, "connect_db") as connect:
        cli_batches = [p for key, value in batches.items() for p in ("--batch", key + "=" + value)]
        assert repair.main(["--offline", "--root", str(tmp_path), "--date", "2026-12-12", "--expected-rows", "2",
                            *cli_batches, "--out", str(tmp_path / "preview")]) == 0
        connect.assert_not_called()
    assert all(p.read_bytes() == content for p, content in hashes.items())
    with pytest.raises(ValueError):
        repair.sources(tmp_path, batches, "2026-12-13", 2)
    with pytest.raises(ValueError):
        repair.sources(tmp_path, batches, "2026-12-12", 300)
