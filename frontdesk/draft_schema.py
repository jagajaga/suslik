# SPDX-License-Identifier: AGPL-3.0-only
"""The drafter's closed output (frontdesk/PROTOCOL.md §9 "draft"). The model can output only this; desk-llm-proxy
checks it before it signs, and desk-core checks the signed draft again before a card shows it.

A draft is a suggestion the owner reads, never an answer: it leaves only as his own words (`kind: "owner"`), which he
signs over its exact text and the senders check again. What is checked here is what no signature can make safe:
the text is in canonical form (no links, contact URIs, controls or hidden characters, only the two languages'
scripts), it is short, it names only facts it was given, and "what was not shared" is the code's own list."""
from __future__ import annotations

import re

import canonical as CN

KINDS = ("answer", "holding", "decline")
MISSING = ("calendar", "travel", "own_parts")       # the data parts a circle may leave unticked
WHY = ("paused", "no_ai", "unsafe_text", "model")   # why no draft (suggestion.failed.<why>; desk-core adds "changed")
MAX_TEXT = 1200
FIELDS = {"kind", "text", "preview", "used", "missing"}
SIGNED_FIELDS = {"v", "k", "ask_sha256", "asker", "context_sha256", "dropped", "kind", "why", "text", "preview",
                 "lang", "used", "missing", "model", "at"}


class SchemaError(ValueError):
    """Not the schema: the model answered, and not with a draft."""


class Unsafe(SchemaError):
    """The schema, but a text or a reference that may not be shown as his words."""


FRESHNESS = ("export_seq", "heads", "not_after", "at")     # what a signer's every run changes, not what it says


def context_sha256(rows, hisdays, unticked) -> str:
    """The facts a draft is written from, by what they say: the rows' and the his-days statement's objects without
    their freshness fields, and the parts not shared. The proxy's served record and desk-core's "draft again?" both
    key on it, so a signer's run that says nothing new costs no draft."""
    import proto as P
    return P.dhash({"rows": sorted(said_sha256(o) for o in rows), "hisdays": said_sha256(hisdays) if hisdays else None,
                    "unticked": list(unticked)})


def said_sha256(o: dict) -> str:
    """What a signed object says, without when it was signed or how long it is good for."""
    import proto as P
    return P.dhash({k: v for k, v in o.items() if k not in FRESHNESS})


def not_ticked(policy: dict) -> list:
    """The data parts a person's circles do not share, from the policy recomputed from log/release/ (sender's
    policy_for): calendar (no day intent), travel (no circle that tells where he is), own_parts (no circle with both
    a contour and a quotable intent). Each is read one circle at a time (`each`), as the senders release it, so a
    part is never called shared where it goes to no one: a quote goes only through one circle with the part and a
    quotable intent. Travel is shared where one circle tells where he is, as for someone in one circle: a trip of a
    part that circle has off is plain busy there, whatever another circle that tells nothing of where he is has on.
    Someone on a list that blocks (policy_for's `blocked`) is told nothing is shared."""
    import render as R
    each = policy.get("each") or [policy]
    out = []
    if not any(one["intents"].get(i, "none") != "none" for one in each for i in R.DAY_INTENTS):
        out.append("calendar")
    if not any(one["where"] != "none" for one in each):
        out.append("travel")
    if not any(one.get("parts") or one["contours"] and any(one["intents"].get(i, "none") != "none"
                                                            for i in R.QUOTE_INTENTS) for one in each):
        out.append("own_parts")
    return out


def json_schema() -> dict:
    """The same shape for the provider's structured output (the proxy still checks the result itself)."""
    return {"type": "object", "additionalProperties": False, "required": sorted(FIELDS),
            "properties": {"kind": {"type": "string", "enum": list(KINDS)},
                           "text": {"type": "string"},
                           "preview": {"type": "string"},
                           "used": {"type": "array", "items": {"type": "string"}},
                           "missing": {"type": "array", "items": {"type": "string", "enum": list(MISSING)}}}}


def _text(t, langs) -> str:
    """The text as it will be shown and signed: trimmed, and then exactly its canonical form, or Unsafe."""
    t = t.strip()
    if not t or len(t) > MAX_TEXT or not CN.is_canonical(t, langs):
        raise Unsafe("text")
    return t


LATIN = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя", (
    "a b v g d e yo zh z i y k l m n o p r s t u f kh ts ch sh shch - y - e yu ya").replace("-", "").split(" "),
    strict=True))


def latin(word: str) -> str:
    """A Russian word in Latin letters; one in any other letters is left out ("…")."""
    out = "".join(LATIN.get(c, c) for c in word.lower())
    if not (out.isascii() and out):
        return "…"
    return out.capitalize() if word[0].isupper() else out


def other_letters(out, owner_lang: str, reply_lang: str) -> list:
    """The words of the model's reply that are in neither language's letters (at most 8), for one more try without
    them; [] for anything that is not a reply."""
    if not isinstance(out, dict):
        return []
    langs = tuple(dict.fromkeys((owner_lang, reply_lang)))
    said = " ".join(x for x in (out.get("text"), out.get("preview")) if isinstance(x, str))
    words = re.findall(r"[^\W\d_]{1,40}", said)
    return [w for w in dict.fromkeys(words) if not CN.is_canonical(w, langs)][:8]


def check(out, refs: dict, owner_lang: str, reply_lang: str, unticked) -> dict:
    """{kind, text, preview, used, missing} from the model's output, or SchemaError / Unsafe.

    - `refs`: the references the facts block gave ("d1" -> row id); `used` may name only those, and is signed as
      the row ids. An "answer" that tells no fact is a "holding".
    - `preview` is the same reply in the owner's language, there exactly when the reply's language is not his.
    - `missing` is what the model says it lacked, kept only where the circle really has not ticked that part, so a
      card that says "Travel isn't shared with this circle" is always true."""
    if not isinstance(out, dict) or set(out) != FIELDS:
        raise SchemaError("fields")
    kind, text, preview, used, missing = (out[k] for k in ("kind", "text", "preview", "used", "missing"))
    if kind not in KINDS or not isinstance(text, str) or not isinstance(preview, str):
        raise SchemaError("kind")
    if not isinstance(used, list) or not isinstance(missing, list) or len(used) > 64 or len(missing) > 8 \
            or not all(isinstance(x, str) for x in used + missing):
        raise SchemaError("lists")
    langs = tuple(dict.fromkeys((owner_lang, reply_lang)))
    text = _text(text, langs)
    if reply_lang != owner_lang:
        preview = _text(preview, langs)
    elif preview.strip():
        raise SchemaError("preview")
    else:
        preview = None
    if any(u not in refs for u in used):
        raise Unsafe("used")
    used = sorted({refs[u] for u in used})
    if kind == "answer" and not used:
        kind = "holding"
    return {"kind": kind, "text": text, "preview": preview, "used": used,
            "missing": [m for m in MISSING if m in missing and m in unticked]}


def verify(signed, pub: str, ask_sha256: str, asker: str, owner_lang: str) -> dict | None:
    """desk-core's check of a draft desk-llm-proxy signed: its key, this very ask and asker, the closed fields, and
    the text in canonical form again. The object, or None."""
    import compkey
    if not pub or not compkey.verify_obj(signed, "desk-llm-proxy", "draft", pub):
        return None
    o = signed["obj"]
    if not isinstance(o, dict) or set(o) != SIGNED_FIELDS or o["v"] != 1 or o["k"] != "draft" \
            or o["ask_sha256"] != ask_sha256 or o["asker"] != asker:
        return None
    if o["kind"] is None:
        return o if o["why"] in WHY and o["text"] is None and o["preview"] is None else None
    if o["kind"] not in KINDS or not isinstance(o["lang"], str):
        return None
    langs = tuple(dict.fromkeys((owner_lang, o["lang"])))
    try:
        if _text(o["text"], langs) != o["text"] or \
                (o["preview"] is not None and _text(o["preview"], langs) != o["preview"]):
            return None
    except (Unsafe, AttributeError):
        return None
    return o
