# SPDX-License-Identifier: AGPL-3.0-only
"""The words an answer may be made of and the ladders a policy grants (docs/CIRCLES.md §6.3, frontdesk/PROTOCOL.md
§11): the intents a question's parts have, each intent's precisions (coarsest first), the language packs, the
refusal every sender renders again from the signed wording and refuses any byte of difference, and the date and slot
rules a reading is held to (check_parse). No template body is rendered any more: an answer is the owner's own words,
or the refusal.
"""
from __future__ import annotations

import datetime as dt
import functools
import glob
import json
import os
import re


HERE = os.path.dirname(os.path.abspath(__file__))
INTENTS = ("availability", "whereabouts", "plans", "recommendation", "preference", "status", "meeting_request",
           "other")
QUOTE_INTENTS = ("recommendation", "preference", "status")
DAY_INTENTS = ("availability", "plans", "meeting_request")
AVAIL = ("none", "free_busy_day", "free_busy_travel_day", "segments")     # coarsest first (§6.3)
WHERE = ("none", "country", "city")
QUOTE = ("none", "quotable")
SEGMENTS = ("morning", "afternoon", "evening")
HORIZON_DAYS = 366       # the days the day signer releases and a sender answers: today .. today + 365, home zone
LADDER = {**{i: AVAIL for i in DAY_INTENTS}, "whereabouts": WHERE, **{i: QUOTE for i in QUOTE_INTENTS},
          "other": ("none",)}
MAX_DAYS = 367
_PH = re.compile(r"\{([a-z_]+)\}")


class RenderError(ValueError):
    """The inputs cannot make a body. Fail closed: no draft, or a refused send."""


def languages() -> list[str]:
    """The languages there is a pack for, in order."""
    return sorted(os.path.basename(p)[:-5] for p in glob.glob(os.path.join(HERE, "lang", "*.json")))


@functools.lru_cache(maxsize=32)
def pack(lang: str) -> dict:
    if not isinstance(lang, str) or not re.fullmatch(r"[a-z]{2,3}", lang):
        raise RenderError("no language pack")
    path = os.path.join(HERE, "lang", f"{lang}.json")
    if not os.path.exists(path):
        raise RenderError("no language pack")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def has_pack(lang) -> bool:
    try:
        pack(lang)
        return True
    except RenderError:
        return False


def body_lang(asked: str | None, owner_lang: str) -> str:
    """The asker's language when a pack has it (also its base, "pt" for "pt-BR"), else the owner's."""
    for cand in (asked, (asked or "").split("-")[0]):
        if cand and has_pack(cand):
            return cand
    return owner_lang


def rank(intent: str, precision: str) -> int:
    ladder = LADDER.get(intent)
    if ladder is None or precision not in ladder:
        raise RenderError("unknown intent or precision")
    return ladder.index(precision)


class _T:
    """One language's templates with the owner's overrides. An override that names a placeholder the code does not
    supply for that key is ignored (both sides ignore it the same way)."""

    def __init__(self, lang: str, wording: dict | None):
        self.lang = lang
        self.p = pack(lang)
        self.over = (wording or {}).get(lang) or {}

    def __call__(self, key: str, /, **vals) -> str:     # a template may name {key} itself
        base = self.p["t"][key]
        tpl = self.over.get(key)
        if not isinstance(tpl, str) or any(m not in vals for m in _PH.findall(tpl)):
            tpl = base
        return _PH.sub(lambda m: str(vals[m.group(1)]) if m.group(1) in vals else m.group(0), tpl)


@functools.lru_cache(maxsize=1)
def _territories() -> dict:
    """CLDR's territory names per language (territories.json, written by make_territories.py)."""
    with open(os.path.join(HERE, "territories.json"), encoding="utf-8") as f:
        return json.load(f)["names"]


def _address_names() -> dict:
    """The other ways an address may end in a territory: its name in its own official languages and its alpha-3 code
    (territories.json "address", make_territories.py). Read, never shown."""
    with open(os.path.join(HERE, "territories.json"), encoding="utf-8") as f:
        return json.load(f)["address"]


# The years a question's dates may lie in. Nobody asks a calendar about others, and the his-days arithmetic (a day either
# side, his zone 14 hours away) must never run off the dates Python can hold: a reading of 9999-12-31 stopped the day
# signer for good. The proxy refuses such a reading (parse_schema), and the senders and the day signer refuse one signed
# before.
YEARS = (1900, 2999)


def in_years(d: dt.date) -> bool:
    return YEARS[0] <= d.year <= YEARS[1]


def _date(s) -> dt.date:
    if not isinstance(s, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        raise RenderError("not a date")
    try:
        d = dt.date.fromisoformat(s)
    except ValueError as e:
        raise RenderError("not a date") from e
    if not in_years(d):
        raise RenderError("a date outside the years a calendar is asked about")
    return d


def dates_of(rng: dict) -> list[dt.date]:
    if not isinstance(rng, dict) or set(rng) != {"from", "to"}:
        raise RenderError("a range is {from, to}")
    a, b = _date(rng["from"]), _date(rng["to"])
    if b < a or (b - a).days >= MAX_DAYS:
        raise RenderError("a range runs forward, at most a year")
    return [a + dt.timedelta(days=i) for i in range((b - a).days + 1)]


def hours_ok(where: str) -> bool:
    """Whether someone told `where` he is may be told clock hours of his day. Beside the asker's own clock they tell
    his time zone, and in a country with several zones that is finer than the country: so only with "city". The one
    rule for the day signer (which rows carry hours) and the row check a draft is read with (sender.hours_allowed)."""
    return rank("whereabouts", where) >= rank("whereabouts", "city")


def _slot(part: dict):
    s = part.get("slot")
    if not isinstance(s, dict) or set(s) != {"start", "minutes"} or not isinstance(s["minutes"], int) \
            or not 5 <= s["minutes"] <= 24 * 60 or not isinstance(s["start"], str) \
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", s["start"]):
        raise RenderError("a meeting has a slot")
    try:
        start = dt.datetime.fromisoformat(s["start"])
    except ValueError as e:
        raise RenderError("a meeting has a slot") from e
    if not in_years(start.date()):
        raise RenderError("a meeting outside the years a calendar is asked about")
    return start, s["minutes"]


def render_refusal(lang: str, wording: dict | None, owner_name: str, owner_lang: str) -> tuple[str, str]:
    """The polite no: a fixed sentence with no data in it."""
    if not owner_name:
        raise RenderError("the owner has no display name")
    return _T(lang, wording)("refusal", owner=owner_name), _T(owner_lang, wording)("refusal", owner=owner_name)
