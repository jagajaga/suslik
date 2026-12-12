# SPDX-License-Identifier: AGPL-3.0-only
"""The summary under the names the speakers have now.

A summary is written once, with the names the speakers had then: the names it was told by voice
(summary["_by_voice"]) and "Speaker N" for the others, plus the summarizer's own guess per speaker
(summary["speakers"][i]["name"]). When the owner later says a speaker is someone else, who did what in the summary
follows: the speaker's own entry, the owners of action items, and the names in the description, key points,
decisions and tasks. Every name changes at once from what the summary was written with, so swapping two speakers
swaps them here too, and changing a speaker back gives the summary as it was. summary.json itself is never rewritten
(the speaker matching in match.py reads the summarizer's guesses as they were given).

A name two speakers were written with (both guessed "Sasha") is left alone: nobody can tell whose it is.
"""

from __future__ import annotations

import re

PROSE = ("description", "key_points", "decisions")


def then_names(summary: dict, n: int) -> list[str]:
    """The names speaker n goes by in the summary as written: by voice (or "Speaker N"), and the guess."""
    by_voice = summary.get("_by_voice") if isinstance(summary.get("_by_voice"), dict) else {}
    out = [str(by_voice.get(str(n)) or "").strip() or f"Speaker {n}"]
    for sp in summary.get("speakers") or []:
        if isinstance(sp, dict) and _num(sp.get("speaker")) == n and str(sp.get("name") or "").strip():
            out.append(str(sp["name"]).strip())
    return list(dict.fromkeys(out))


def _num(x) -> int | None:
    try:
        return int(x)
    except (TypeError, ValueError):
        return None


def renames(summary: dict, names: dict[int, str], present) -> dict[str, str]:
    """{name the summary was written with: the name now}.

    names: speaker -> the name it has now (a voice the owner named, or the owner); present: every speaker of the
    meeting (one without a name now is "Speaker N" again)."""
    labels = {n: (names.get(n) or "").strip() or f"Speaker {n}" for n in present}
    by_voice = summary.get("_by_voice") if isinstance(summary.get("_by_voice"), dict) else {}
    claims: dict[str, set[int]] = {}
    for n in labels:
        for old in then_names(summary, n):
            claims.setdefault(old, set()).add(n)
    out: dict[str, str] = {}
    for n, label in labels.items():
        now = (names.get(n) or "").strip()
        olds = then_names(summary, n)
        if not now:
            # Named by voice when the summary was written, not any more (the owner said it is someone else or
            # nobody known): its voice name goes; a guess from the talk stays a guess.
            olds = [str(by_voice.get(str(n)) or "").strip()] if str(by_voice.get(str(n)) or "").strip() else []
            now = label
        for old in olds:
            if old and old != now and claims.get(old) == {n}:
                out[old] = now
    return out


def _replace(text: str, table: dict[str, str], pattern: re.Pattern | None) -> str:
    if not pattern or not isinstance(text, str):
        return text
    return pattern.sub(lambda m: table[m.group(0)], text)


def relabel(summary: dict, names: dict[int, str], present) -> dict:
    """A copy of the summary with its attributions under today's names (see the module's docstring).
    names and present as for renames()."""
    if not isinstance(summary, dict):
        return summary
    present = set(present)
    table = renames(summary, names, present)
    if not table:
        return summary
    # Longest first, and whole words only: "Speaker 1" is not the start of "Speaker 12".
    pattern = re.compile("|".join(rf"(?<!\w){re.escape(k)}(?!\w)" for k in sorted(table, key=len, reverse=True)))
    out = dict(summary)
    for key in PROSE:
        val = summary.get(key)
        if isinstance(val, list):
            out[key] = [_replace(x, table, pattern) for x in val]
        elif isinstance(val, str):
            out[key] = _replace(val, table, pattern)
    if isinstance(summary.get("action_items"), list):
        out["action_items"] = [{**a, "task": _replace(a.get("task", ""), table, pattern),
                                "owner": _replace(a.get("owner", ""), table, pattern)} if isinstance(a, dict) else a
                               for a in summary["action_items"]]
    if isinstance(summary.get("speakers"), list):
        rows = []
        for sp in summary["speakers"]:
            n = _num(sp.get("speaker")) if isinstance(sp, dict) else None
            if n is None or n not in present:
                rows.append(sp)
                continue
            now = (names.get(n) or "").strip()
            if now:
                rows.append({**sp, "name": now, "role": _replace(sp.get("role", ""), table, pattern)})
            elif str(sp.get("name") or "").strip() in table:  # its voice name was taken back: no name, no evidence
                rows.append({**sp, "name": "", "evidence": "", "role": _replace(sp.get("role", ""), table, pattern)})
            else:
                rows.append({**sp, "role": _replace(sp.get("role", ""), table, pattern)})
        out["speakers"] = rows
    return out
