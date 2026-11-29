# SPDX-License-Identifier: AGPL-3.0-only
"""Periodic summaries of a fetched value: the weekly and monthly facts, and the brief's 7-day mean.

Rows are `{"day": "YYYY-MM-DD", "item": {...}}` (what store.Days keeps). A value is read from each
item by a dotted path; one value counts per day, and a day with several rows (a nap beside the
night) counts its largest, so a duration or a score describes the day's main record rather than
being dragged down by short ones.

Only complete periods produce facts (weeks Monday to Sunday that ended before today, months that
ended before today): a fact is said once and only changes when the data under it does. The trend
compares a period's mean with the period before it: "higher" or "lower" when it moved by more than
BAND of the earlier mean, else "about the same"."""
from __future__ import annotations

import datetime as dt
import math

from connectors.engine.template import lookup

BAND = 0.03


def number(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return v if math.isfinite(v) else None


def daily(rows: list[dict], value: str) -> dict[dt.date, float]:
    """One value per day: the largest of the day's rows; days without a number are absent."""
    per_day: dict[dt.date, float] = {}
    for row in rows:
        x = number(lookup(row.get("item"), value))
        try:
            day = dt.date.fromisoformat(str(row.get("day", ""))[:10])
        except ValueError:
            continue
        if x is not None and (day not in per_day or x > per_day[day]):
            per_day[day] = x
    return per_day


def summary(values: list[float]) -> dict | None:
    if not values:
        return None
    return {"mean": sum(values) / len(values), "min": min(values), "max": max(values), "count": len(values)}


def trend(mean: float | None, previous: float | None) -> str | None:
    if mean is None or previous is None:
        return None
    diff = mean - previous
    if abs(diff) <= abs(previous) * BAND:
        return "about the same"
    return "higher" if diff > 0 else "lower"


def _week_start(day: dt.date) -> dt.date:
    return day - dt.timedelta(days=day.weekday())


def _month_start(day: dt.date) -> dt.date:
    return day.replace(day=1)


def _next_month(start: dt.date) -> dt.date:
    return (start.replace(day=28) + dt.timedelta(days=4)).replace(day=1)


class _Week:
    name = "week"
    start = staticmethod(_week_start)

    @staticmethod
    def after(start: dt.date) -> dt.date:
        return start + dt.timedelta(days=7)

    @staticmethod
    def before(start: dt.date) -> dt.date:
        return start - dt.timedelta(days=7)

    @staticmethod
    def label(start: dt.date) -> str:
        return start.isoformat()


class _Month:
    name = "month"
    start = staticmethod(_month_start)
    after = staticmethod(_next_month)

    @staticmethod
    def before(start: dt.date) -> dt.date:
        return _month_start(start - dt.timedelta(days=1))

    @staticmethod
    def label(start: dt.date) -> str:
        return start.isoformat()[:7]


def _periods(rows, value, kind, today: dt.date | None, since: dt.date | None) -> list[dict]:
    today = today or dt.datetime.now(dt.timezone.utc).date()
    per_day = daily(rows, value)
    groups: dict[dt.date, list[float]] = {}
    for day, x in sorted(per_day.items()):
        groups.setdefault(kind.start(day), []).append(x)
    facts = []
    for start, values in sorted(groups.items()):
        end = kind.after(start) - dt.timedelta(days=1)
        if end >= today:
            continue                                    # not over yet
        prev_start = kind.before(start)
        if since is not None and prev_start < since:
            continue                                    # its previous period is no longer kept whole
        s = summary(values)
        prev = summary(groups.get(prev_start, []))
        facts.append({
            **s,
            "period": kind.label(start),
            kind.name: {"start": start.isoformat(), "end": end.isoformat()},
            "trend": trend(s["mean"], prev["mean"] if prev else None),
            "previous": prev,
        })
    return facts


def weekly(rows: list[dict], value: str, *, today: dt.date | None = None, since: dt.date | None = None) -> list[dict]:
    """A fact per complete week (Monday to Sunday) holding data: mean, min, max, count, trend,
    previous (the week before's summary, or None), period (the Monday) and week {start, end}."""
    return _periods(rows, value, _Week, today, since)


def monthly(rows: list[dict], value: str, *, today: dt.date | None = None, since: dt.date | None = None) -> list[dict]:
    """As weekly, per complete calendar month; period is YYYY-MM, month {start, end}."""
    return _periods(rows, value, _Month, today, since)


EVERY = {"week": weekly, "month": monthly}


def recent(rows: list[dict], value: str, today: dt.date, days: int = 7) -> dict:
    """The brief's aggregates: mean7 over the last `days` days up to today, and trend7 against the
    `days` before them."""
    per_day = daily(rows, value)
    first = today - dt.timedelta(days=days - 1)
    now = [x for d, x in per_day.items() if first <= d <= today]
    before = [x for d, x in per_day.items() if first - dt.timedelta(days=days) <= d < first]
    s, p = summary(now), summary(before)
    return {"mean7": s["mean"] if s else None,
            "trend7": trend(s["mean"] if s else None, p["mean"] if p else None)}
