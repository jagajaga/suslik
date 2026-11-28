# SPDX-License-Identifier: AGPL-3.0-only
"""Connector templates: `{path.to.field}` with an optional `|filter`, and nothing else.

No conditionals, no loops, no code: a definition says how to phrase what was fetched, it cannot
compute. A field that is missing (or a value a filter cannot read) renders as "unknown", so an
episode never says "None" or crashes on a source that dropped a field."""
from __future__ import annotations

import datetime as dt
import json
import math
import re

PLACEHOLDER = re.compile(r"\{([a-zA-Z0-9_.]+)(\|[a-z0-9]+)?\}")
UNKNOWN = "unknown"
_ISO_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _number(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(v) else None
    if isinstance(v, str):
        try:
            x = float(v)
        except ValueError:
            return None
        return x if math.isfinite(x) else None
    return None


def _half_up(x: float, places: int = 0) -> float:
    """Round halves away from zero, as people do (Python's round() rounds 2.5 to 2). The scaled
    value is first cleaned of binary noise, so 0.825 * 100 is the 82.5 it is written as."""
    scale = 10 ** places
    return math.copysign(math.floor(round(abs(x) * scale, 9) + 0.5) / scale, x)


class Filters:
    """The filters a template may name; `{x|name}` calls the method `name`. Each returns the text,
    or None when the value is not something it can read."""

    def round(self, v):
        x = _number(v)
        return None if x is None else str(int(_half_up(x)))

    def round1(self, v):
        x = _number(v)
        return None if x is None else f"{_half_up(x, 1):.1f}"

    def minutes(self, v):
        """Seconds as hours and minutes: 25920 → "7 h 12 min"."""
        x = _number(v)
        if x is None:
            return None
        h, m = divmod(int(_half_up(x / 60)), 60)
        return f"{h} h {m} min" if h else f"{m} min"

    def date(self, v):
        """The calendar date of an ISO timestamp (as written, in its own offset) or of Unix seconds (UTC)."""
        if isinstance(v, str) and _ISO_DATE.match(v):
            return v[:10]
        x = _number(v)
        if x is None:
            return None
        return dt.datetime.fromtimestamp(x, dt.timezone.utc).date().isoformat()

    def percent(self, v):
        """A fraction as a percentage: 0.825 → "83%"."""
        x = _number(v)
        return None if x is None else f"{int(_half_up(x * 100))}%"


_FILTERS = Filters()


def has_filter(name: str) -> bool:
    """Whether templates have the filter `name` (a method of Filters, not an inherited one)."""
    return not name.startswith("_") and callable(vars(Filters).get(name))


def filter_names(tpl: str) -> list[str]:
    return [m.group(2)[1:] for m in PLACEHOLDER.finditer(tpl) if m.group(2)]


def lookup(data, path: str):
    """The value at a dotted path (`contributors.deep_sleep`, `items.0.id`), or None."""
    cur = data
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


def _plain(v) -> str:
    if v is None:
        return UNKNOWN
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else repr(v)
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, separators=(", ", ": "))
    return str(v)


def render(tpl: str, data: dict) -> str:
    def one(m: re.Match) -> str:
        value = lookup(data, m.group(1))
        if value is None:
            return UNKNOWN
        if not m.group(2):
            return _plain(value)
        name = m.group(2)[1:]
        if not has_filter(name):
            return UNKNOWN
        out = getattr(_FILTERS, name)(value)
        return UNKNOWN if out is None else out
    return PLACEHOLDER.sub(one, tpl)
