"""Lossless, reviewed German delivery grammar (no network/model dependency).

Only complete supported phrases are translated. Unknown text is returned verbatim
for review, never partially replaced with "Available". Numbers and dates are
parsed as data instead of asking a language model to guess their meaning.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from functools import lru_cache

VERSION = "otto-delivery-v1"
WEEKDAYS = dict(zip(
    ("montag", "dienstag", "mittwoch", "donnerstag", "freitag", "samstag", "sonntag"),
    ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
))
WEEKDAYS.update({short: WEEKDAYS[long] for short, long in zip(
    ("mo", "di", "mi", "do", "fr", "sa", "so"), tuple(WEEKDAYS))})
WEEKDAYS.update(heute="today", morgen="tomorrow")
MONTHS = {}
for number, (aliases, english) in enumerate((
    ("jan januar", "January"), ("feb februar", "February"),
    ("mär mrz märz", "March"), ("apr april", "April"), ("mai", "May"),
    ("jun juni", "June"), ("jul juli", "July"), ("aug august", "August"),
    ("sep sept september", "September"), ("okt oktober", "October"),
    ("nov november", "November"), ("dez dezember", "December"),
), 1):
    MONTHS.update({alias: (number, english) for alias in aliases.split()})


@dataclass(frozen=True)
class Translation:
    text: str
    status: str


def _period(value: str) -> str | None:
    parts = re.split(r"\s*[-–]\s*", value)
    if len(parts) == 2 and int(parts[0]) > int(parts[1]):
        return None
    return "-".join(parts)


@lru_cache(maxsize=4096)
def translate(raw: str) -> Translation:
    s = re.sub(r"\s+", " ", raw).strip().casefold()
    if not s:
        return Translation(raw, "empty")
    fixed = {
        "lieferbar": "Available", "sofort lieferbar": "Immediately available",
        "ausverkauft": "Sold out", "nicht lieferbar": "Unavailable",
        "nicht verfügbar": "Unavailable",
        "lieferbar - am nächsten werktag bei dir": "Available - at your door the next working day",
        "am nächsten werktag bei dir": "At your door the next working day",
    }
    if s in fixed:
        return Translation(fixed[s], "verified")
    m = re.fullmatch(r"bis ([a-zä]+)\.?, (\d{1,2})\. ([a-zä]+)\.? bei dir", s)
    if m:
        weekday, day, month = m.groups()
        if weekday in WEEKDAYS and month in MONTHS:
            number, english = MONTHS[month]
            try:
                date(2000, number, int(day))  # Source has no year; permit leap day.
            except ValueError:
                return Translation(raw, "review_required")
            return Translation(f"At your door by {WEEKDAYS[weekday]}, {english} {int(day)}", "verified")
    quantity = r"([1-9][0-9]*(?:\s*[-–]\s*[1-9][0-9]*)?)"
    m = re.fullmatch(r"lieferbar in " + quantity + r" wochen?", s)
    if m and (period := _period(m[1])):
        return Translation(f"Available in {period} week" + ("" if period == "1" else "s"), "verified")
    m = re.fullmatch(
        r"(?:(lieferbar(?: bis weihnachten)?) [-–] )?in " + quantity
        + r" werktag(?:en)? bei dir( \(nach weihnachten\))?", s,
    )
    if m and (period := _period(m[2])):
        prefix, _, after = m.groups()
        if prefix == "lieferbar bis weihnachten" and after:
            return Translation(raw, "review_required")
        lead = "Available for delivery by Christmas - at your door" if prefix == "lieferbar bis weihnachten" else (
            "Available - at your door" if prefix or ("-" in period and not after) else "At your door")
        text = f"{lead} in {period} working day" + ("" if period == "1" else "s")
        return Translation(text + (" (after Christmas)" if after else ""), "verified")
    return Translation(raw, "review_required")
