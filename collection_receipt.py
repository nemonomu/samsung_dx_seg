"""Publish optional monitoring receipts without changing the collection result."""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import threading
import uuid


class Attempt:
    def __init__(self, country, product, retailer, source_date, batch_id):
        self.root = os.environ.get("DX_DDAY_RECEIPTS_DIR")
        self.id = uuid.uuid4().hex
        self.data = dict(country=country, product=product.upper(), retailer=retailer,
                         source_date=str(source_date), batch_id=batch_id,
                         started_at=datetime.now(timezone.utc).isoformat())

    def write(self, state, **fields):
        if not self.root:
            return
        country, product, retailer, day = (
            self.data[key] for key in ("country", "product", "retailer", "source_date")
        )
        name = f"{country}-{product}-{retailer.casefold().replace(' ', '')}.attempts"
        target = Path(self.root) / day / name / f"{self.id}.json"
        temp = target.with_suffix(".tmp")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(json.dumps(dict(self.data, state=state, **fields)), encoding="utf-8")
            os.replace(temp, target)
        except OSError as exc:
            print(f"DX_DDAY_RECEIPT_WRITE_FAILED {country} {product} {retailer} {type(exc).__name__}", flush=True)

    def heartbeat(self):
        self.write("running", expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat())

    def committed(self, source_date, batch_id, count, main_count, bsr_count):
        if not batch_id or type(count) is not int or count <= 0:
            return
        try:
            date.fromisoformat(str(source_date))
        except ValueError:
            return
        if (not isinstance(batch_id, str) or not batch_id.strip()
                or type(count) is not int or count <= 0
                or any(type(rank_count) is not int or not 0 <= rank_count <= count
                       for rank_count in (main_count, bsr_count))):
            return
        self.stop_running()
        if self.data["source_date"] != str(source_date):
            self.write("unverified")
        self.data.update(source_date=str(source_date), batch_id=batch_id)
        self.write("committed", outcome="loaded", count=count, main_count=main_count,
                   bsr_count=bsr_count, completed_at=datetime.now(timezone.utc).isoformat())
        self.finished = True

    def empty(self):
        if not self.root:
            return
        self.stop_running()
        self.write("committed", outcome="empty", count=0, main_count=0, bsr_count=0,
                   completed_at=datetime.now(timezone.utc).isoformat())
        self.finished = True

    def committed_rows(self, rows, date_column):
        if not self.root or not rows:
            return
        batch_ids = {row.get("batch_id") for row in rows}
        try:
            days = {date.fromisoformat(str(row.get(date_column))[:10]) for row in rows}
        except ValueError:
            return
        if len(days) != 1 or len(batch_ids) != 1:
            return
        batch_id = next(iter(batch_ids))
        if self.data["batch_id"] != batch_id:
            return
        self.committed(next(iter(days)), batch_id, len(rows),
                       sum(row.get("main_rank") not in (None, "") for row in rows),
                       sum(row.get("bsr_rank") not in (None, "") for row in rows))

    def stop_running(self):
        self.stop.set()
        if self.thread is not None:
            self.thread.join()


@contextmanager
def collection_attempt(country, product, retailer, source_date, batch_id=None, *, enabled=True):
    attempt = Attempt(country, product, retailer, source_date, batch_id)
    attempt.stop = threading.Event()
    attempt.thread = None
    attempt.finished = False
    if not enabled:
        attempt.root = None
    if attempt.root:
        attempt.data["batch_id"] = batch_id or attempt.id
        attempt.heartbeat()

        def renew():
            while not attempt.stop.wait(60):
                attempt.heartbeat()

        attempt.thread = threading.Thread(target=renew, daemon=True)
        attempt.thread.start()
    try:
        yield attempt
    finally:
        attempt.stop_running()
        if not attempt.finished:
            attempt.write("unverified")
