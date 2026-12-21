"""Page snapshots for SEG Amazon listings, retained for five local calendar days."""
from __future__ import annotations

import logging
import re
import stat
from datetime import date, datetime, timedelta
from pathlib import Path

from common.io_util import AMZN_ROOT


KEEP_DAYS = 5
PRODUCTS = ("TV", "REF")
PAGE_FILE = re.compile(r"(?:main|bsr)_[0-9]{6}_[0-9]{6}_page_[0-9]{3,}_attempt_[123]\.html")


def _linked(path: Path) -> bool:
    # Junctions on Windows can redirect cleanup outside the archive.
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _remove_if_empty(path: Path) -> None:
    if not any(path.iterdir()):
        path.rmdir()


def _prune(root: Path, today: date, logger: logging.Logger) -> None:
    cutoff = today - timedelta(days=KEEP_DAYS - 1)
    for day in root.iterdir():
        if not re.fullmatch(r"[0-9]{8}", day.name):
            continue
        try:
            recorded = datetime.strptime(day.name, "%Y%m%d").date()
        except ValueError:
            continue
        if recorded >= cutoff:
            continue
        try:
            if _linked(day) or not day.is_dir():
                continue
            for product in PRODUCTS:
                folder = day / product
                if not folder.is_dir() or _linked(folder):
                    continue
                for page in folder.iterdir():
                    if PAGE_FILE.fullmatch(page.name) and not _linked(page) and page.is_file():
                        page.unlink()
                _remove_if_empty(folder)
            _remove_if_empty(day)
        except FileNotFoundError:
            # The other product's batch may have cleaned up concurrently.
            continue
        except OSError as exc:
            logger.warning("listing HTML cleanup failed for %s: %s", day, exc)


class ListingArchive:
    def __init__(self, product: str, sort: str, logger: logging.Logger):
        self.logger = logger
        self.folder: Path | None = None
        if product not in PRODUCTS or sort not in ("main", "bsr"):
            return
        now = datetime.now()
        self.prefix = f"{sort}_{now:%H%M%S_%f}"
        root = AMZN_ROOT / "logs" / "raw_html"
        day = root / now.strftime("%Y%m%d")
        try:
            for folder in (root.parent, root, day, day / product):
                folder.mkdir(exist_ok=True)
                if _linked(folder):
                    raise OSError(f"refusing linked archive directory {folder}")
            self.folder = day / product
            _prune(root, now.date(), logger)
        except OSError as exc:
            logger.warning("listing HTML archive setup or cleanup failed: %s", exc)

    def save(self, page: int, attempt: int, html: str) -> str:
        if self.folder is None:
            return ""
        if not html:
            self.logger.warning("empty listing HTML page=%d attempt=%d", page, attempt)
            return ""
        path = self.folder / f"{self.prefix}_page_{page:03d}_attempt_{attempt}.html"
        try:
            with path.open("xb") as stream:
                stream.write(html.encode("utf-8", errors="replace"))
        except OSError as exc:
            self.logger.warning("listing HTML save failed for %s: %s", path, exc)
            return ""
        self.logger.info("listing HTML saved: %s", path)
        return str(path)
