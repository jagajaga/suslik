# SPDX-License-Identifier: AGPL-3.0-only
"""The parser's closed schema (docs/CIRCLES.md §6.3). The model can output only this; anything else becomes the
fallback parse. Checked by desk-llm-proxy before it signs, and again by desk-core and the app."""
from __future__ import annotations

import datetime as dt
import re

import render as R

INTENT_IDS = R.INTENTS
ABOUT_IDS = ("owner", "someone_else", "unclear")
MAX_PARTS, MAX_SPANS, MAX_SPAN = 3, 3, 80
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MINUTE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")


class SchemaError(ValueError):
    pass


def fallback(owner_lang: str) -> dict:
    return {"asks": [{"intent": "other", "range": None, "slot": None, "topic": None}], "about": "unclear",
            "lang": owner_lang}


def _day(s) -> dt.date:
    if not isinstance(s, str) or not _DAY.match(s):
        raise SchemaError("a day is YYYY-MM-DD")
    try:
        d = dt.date.fromisoformat(s)
    except ValueError as e:
        raise SchemaError("not a day") from e
    if not R.in_years(d):
        raise SchemaError("a day outside the years asked about")
    return d


def check(p, text_len: int, langs) -> dict:
    """Return the parse if it is exactly the schema (unknown fields refused, enums closed); else SchemaError."""
    if not isinstance(p, dict) or set(p) != {"asks", "about", "lang"}:
        raise SchemaError("top level")
    if p["about"] not in ABOUT_IDS:
        raise SchemaError("about")
    if not isinstance(p["lang"], str) or p["lang"] not in langs:
        raise SchemaError("lang")
    asks = p["asks"]
    if not isinstance(asks, list) or not 1 <= len(asks) <= MAX_PARTS:
        raise SchemaError("asks")
    for a in asks:
        if not isinstance(a, dict) or set(a) != {"intent", "range", "slot", "topic"}:
            raise SchemaError("part fields")
        if a["intent"] not in INTENT_IDS:
            raise SchemaError("intent")
        r = a["range"]
        if r is not None:
            if not isinstance(r, dict) or set(r) != {"from", "to"} or _day(r["from"]) > _day(r["to"]):
                raise SchemaError("range")
        s = a["slot"]
        if s is not None:
            if a["intent"] != "meeting_request" or not isinstance(s, dict) or set(s) != {"start", "minutes"} \
                    or not isinstance(s["start"], str) or not _MINUTE.match(s["start"]) \
                    or not isinstance(s["minutes"], int) or isinstance(s["minutes"], bool) \
                    or not 1 <= s["minutes"] <= 24 * 60:
                raise SchemaError("slot")
            try:
                start = dt.datetime.fromisoformat(s["start"])
            except ValueError as e:
                raise SchemaError("slot start") from e
            if not R.in_years(start.date()):
                raise SchemaError("slot outside the years asked about")
        t = a["topic"]
        if t is not None:
            if not isinstance(t, list) or not 1 <= len(t) <= MAX_SPANS:
                raise SchemaError("topic")
            for span in t:
                if not isinstance(span, list) or len(span) != 2 or \
                        not all(isinstance(x, int) and not isinstance(x, bool) for x in span) or \
                        not 0 <= span[0] < span[1] <= text_len or span[1] - span[0] > MAX_SPAN:
                    raise SchemaError("span")
    return p


def json_schema(langs) -> dict:
    """The same schema for the provider's structured output (the proxy still checks the result itself)."""
    day = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}
    part = {"type": "object", "additionalProperties": False, "required": ["intent", "range", "slot", "topic"],
            "properties": {
                "intent": {"type": "string", "enum": list(INTENT_IDS)},
                "range": {"anyOf": [{"type": "null"}, {"type": "object", "additionalProperties": False,
                                                       "required": ["from", "to"],
                                                       "properties": {"from": day, "to": day}}]},
                "slot": {"anyOf": [{"type": "null"}, {"type": "object", "additionalProperties": False,
                                                      "required": ["start", "minutes"],
                                                      "properties": {"start": {"type": "string"},
                                                                     "minutes": {"type": "integer"}}}]},
                "topic": {"anyOf": [{"type": "null"}, {"type": "array",
                                                       "items": {"type": "array", "items": {"type": "integer"}}}]}}}
    return {"type": "object", "additionalProperties": False, "required": ["asks", "about", "lang"],
            "properties": {"asks": {"type": "array", "items": part},
                           "about": {"type": "string", "enum": list(ABOUT_IDS)},
                           "lang": {"type": "string", "enum": sorted(langs)}}}


def clamp(rng: dict | None, today: dt.date) -> tuple[dict | None, str | None]:
    """Clamp a range to today .. today + 366 (§6.3). Returns (range, why): why is "past" when nothing is left."""
    if rng is None:
        return None, None
    a, b = _day(rng["from"]), _day(rng["to"])
    hi = today + dt.timedelta(days=366)
    if b < today or a > hi:
        return None, "past" if b < today else "past"
    a, b = max(a, today), min(b, hi)
    return {"from": a.isoformat(), "to": b.isoformat()}, None
