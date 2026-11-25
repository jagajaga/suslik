# SPDX-License-Identifier: AGPL-3.0-only
"""How well does the voice bank recognise people? Leave-one-out over what the user told us.

Labels (no voice model decides them):

* gold - what the user confirmed: the owner's Telegram voice notes, samples marked confirmed, every
  sample of a person the user named, and "not X" answers (split-off samples, stored negatives);
* silver - owner-centred and independent of the person being scored: meeting speakers the bank put
  on the owner with a high score (>= SILVER_OWNER, well above the 0.54 ceiling of other people in the
  original calibration) are the owner; anyone who holds a conversation with a labelled speaker
  (A-B-A turn exchanges, see voices.conversation) is not that person.

Each labelled sample is matched against the bank with that sample removed - and, against leakage,
every other sample of the same meeting (same room, same microphone, often a fragment of the same
speaker) and the same voice note. Matching is the production rule (VoiceBank.ranked + decide).

Outcomes per query:
  correct        assigned to the right person
  false accept   assigned to a person it is not (any other person for a known identity; a "not" person)
  false reject   a known person with samples left in the bank, but not assigned to anyone
  open-set       its person has nothing left in the bank (a single-sample person): correct when unmatched

EER over trials: genuine = query vs its own person, impostor = query vs every other person with a
voiceprint (for "not"-only queries: vs the people it is not).

`replay=True` is the prequential protocol for learning from answers: queries in time order, and
whenever the bank falsely accepts one, a simulated user answers "not <that person>" (a stored negative
that later queries see, except those of the same meeting) - as the owner would in the app/Telegram.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np

from . import voices
from .transcript import build_turns

SILVER_OWNER = 0.75
TALK_EXCHANGES = 0.5  # voices.EXCHANGES: they talk to each other


@dataclass
class Query:
    source: str                 # "meeting:<job>:<n>" or "telegram:<file>"
    group: str                  # leakage group: the meeting (or the note itself)
    clips: list                 # packed clip voiceprints
    vector: dict
    truth: str | None = None    # the person it is, if known
    not_: set[str] = field(default_factory=set)  # people it is not
    tier: str = "gold"
    order: str = ""             # time order key


def _group(source: str) -> str:
    parts = source.split(":")
    if parts[0] in ("meeting", "retranscribed") and len(parts) == 3:
        return "meeting:" + parts[1]
    return source


def load_jobs(jobs_dir: Path, people: dict | None = None) -> dict[str, dict]:
    """{job: {"voices": voices.json with int speaker keys, "turns": [...]|None, "start": str}}. people: the
    bank's people, for the names the summarizer was given by voice."""
    out = {}
    for d in sorted(p for p in jobs_dir.iterdir() if p.is_dir()):
        vp = d / "voices.json"
        if not vp.exists():
            continue
        v = json.loads(vp.read_text())
        v["speakers"] = {int(k): s for k, s in v.get("speakers", {}).items()}
        turns = build_turns(json.loads((d / "scribe.json").read_text())) if (d / "scribe.json").exists() else None
        meta = json.loads((d / "meta.json").read_text()) if (d / "meta.json").exists() else {}
        summary = json.loads((d / "summary.json").read_text()) if (d / "summary.json").exists() else {}
        out[d.name] = {"voices": v, "turns": turns, "start": meta.get("meeting_start") or d.name,
                       "named": text_names(summary, given_by_voice(summary, v, people or {}))}
    return out


def given_by_voice(summary: dict, v: dict, people: dict) -> dict[int, str]:
    """Speaker -> the name the summarizer was given by voice: as the summary recorded it (_by_voice), else, for
    a summary from before that, the name the voice bank gives the voice now."""
    if isinstance(summary.get("_by_voice"), dict):
        return {int(n): name for n, name in summary["_by_voice"].items()}
    return voice_names(v, people)


def voice_names(v: dict, people: dict) -> dict[int, str]:
    """Speaker -> the name the voice bank gives its voice (what the summarizer is shown as "recognised by voice")."""
    out = {}
    for n, s in v.get("speakers", {}).items():
        name = (people.get(s.get("person") or "") or {}).get("name")
        if name:
            out[int(n)] = name
    return out


def text_names(summary: dict, by_voice: dict[int, str] | None = None) -> dict[int, str]:
    """Speaker -> name the summarizer read from what was said ("Никита, а кстати..." and he answers),
    not the voice bank's label it was given for that speaker (by_voice) repeated back."""
    from .suggest import same_name  # noqa: PLC0415 - heavy import
    by_voice = by_voice or {}
    out = {}
    for sp in summary.get("speakers") or []:
        name, evidence, n = (sp.get("name") or "").strip(), (sp.get("evidence") or "").strip(), sp.get("speaker")
        if name and evidence and isinstance(n, int) and not (n in by_voice and same_name(name, by_voice[n])):
            out[n] = name
    return out


def labelled_queries(people: dict[str, dict], jobs: dict[str, dict], silver: bool = True) -> list[Query]:
    """Every labelled sample, gold (user-confirmed) first; silver only adds samples gold lacks.

    Silver "not the owner" also comes from the summarizer naming a speaker someone else from what was
    said (evidence that is not "recognised by voice")."""
    from .suggest import same_name  # noqa: PLC0415 - heavy import, only for the silver labels

    owner = people.get(voices.OWNER_ID, {})
    owner_names = [n for n in [owner.get("name")] + list(owner.get("aliases", [])) if n]
    qs: dict[str, Query] = {}

    def speaker_info(source: str) -> dict | None:
        parts = source.split(":")
        if len(parts) != 3 or parts[0] not in ("meeting", "retranscribed"):
            return None
        job = jobs.get(parts[1])
        return (job or {}).get("voices", {}).get("speakers", {}).get(int(parts[2])) if job else None

    def order(source: str) -> str:
        parts = source.split(":")
        if len(parts) == 3 and parts[1] in jobs:
            return f"1 {jobs[parts[1]]['start']} {parts[1]} {int(parts[2]):03d}"
        return "0 " + source  # voice notes predate the meetings they are matched against

    def add(source: str, sample: dict | None, truth: str | None, not_: set[str], tier: str) -> None:
        q = qs.get(source)
        if q is not None:
            if q.truth is None and truth is not None and truth not in q.not_:
                q.truth = truth
            q.not_ |= not_ - ({q.truth} if q.truth else set())
            return
        info = speaker_info(source) or {}
        clips = (sample or {}).get("clips") or info.get("clips") or []
        vector = (sample or {}).get("vector") or info.get("vector")
        if not vector:
            return
        qs[source] = Query(source, _group(source), list(clips), vector, truth, set(not_) - {truth}, tier, order(source))

    for pid, p in people.items():
        named_by_user = bool(p.get("name")) and not p.get("owner")
        for s in p.get("samples", []):
            if s["source"].startswith("telegram:") or s.get("confirmed") or named_by_user:
                add(s["source"], s, pid, set(p.get("not", [])) if s.get("confirmed") else set(), "gold")
        for neg in p.get("negatives", []):
            add(neg["source"], neg, None, {pid}, "gold")
    if silver:
        for job, j in sorted(jobs.items()):
            for n, s in sorted(j["voices"]["speakers"].items()):
                if s.get("person") == voices.OWNER_ID and (s.get("score") or 0) >= SILVER_OWNER:
                    add(f"meeting:{job}:{n}", None, voices.OWNER_ID, set(), "silver")
        for job, j in sorted(jobs.items()):
            for n, name in sorted(j.get("named", {}).items()):
                if n in j["voices"]["speakers"] and not any(same_name(name, o) for o in owner_names):
                    add(f"meeting:{job}:{n}", None, None, {voices.OWNER_ID}, "silver")
        for job, j in sorted(jobs.items()):
            if not j["turns"]:
                continue
            labelled = {n: qs[f"meeting:{job}:{n}"].truth for n in j["voices"]["speakers"]
                        if f"meeting:{job}:{n}" in qs and qs[f"meeting:{job}:{n}"].truth}
            for a, who in sorted(labelled.items()):
                for b in sorted(j["voices"]["speakers"]):
                    if b == a or labelled.get(b) == who:
                        continue
                    exchanges, _ = voices.conversation(j["turns"], [a], [b])
                    if exchanges >= TALK_EXCHANGES:
                        add(f"meeting:{job}:{b}", None, None, {who}, "silver")
    return sorted(qs.values(), key=lambda q: q.order)


# --------------------------------------------------------------------------- evaluation


@dataclass
class Report:
    rows: list[dict]
    genuine: list[float]
    impostor: list[float]

    def summary(self, tier: str | None = None) -> dict:
        rows = [r for r in self.rows if tier is None or r["tier"] == tier]
        known = [r for r in rows if r["kind"] == "known"]
        n = len(rows)
        out = {
            "queries": n, "known": len(known),
            "accuracy": _rate(sum(r["outcome"] == "correct" for r in known), len(known)),
            "false_accepts": sum(r["outcome"] == "false accept" for r in rows),
            "false_accept_rate": _rate(sum(r["outcome"] == "false accept" for r in rows), n),
            "false_rejects": sum(r["outcome"] == "false reject" for r in known),
            "false_reject_rate": _rate(sum(r["outcome"] == "false reject" for r in known), len(known)),
            "open_set": sum(r["kind"] == "open" for r in rows),
            "open_set_correct": sum(r["kind"] == "open" and r["outcome"] == "correct" for r in rows),
            "not_only": sum(r["kind"] == "not" for r in rows),
            "not_only_false_accepts": sum(r["kind"] == "not" and r["outcome"] == "false accept" for r in rows),
            "answers": sum("cleaned" in r for r in rows),
            "cleaned": sum(len(r.get("cleaned", ())) for r in rows),
        }
        g = [x for r in rows for x in r["genuine"]]
        i = [x for r in rows for x in r["impostor"]]
        out["eer"] = eer(g, i)
        out["trials"] = {"genuine": len(g), "impostor": len(i)}
        return out


def _rate(a: int, b: int) -> float | None:
    return round(a / b, 4) if b else None


def eer(genuine: list[float], impostor: list[float]) -> float | None:
    """Equal error rate: the point where the false-accept and false-reject rates meet."""
    if not genuine or not impostor:
        return None
    g, i = np.sort(np.asarray(genuine)), np.sort(np.asarray(impostor))
    best = (2.0, 1.0)
    for t in np.unique(np.concatenate([g, i])):
        frr = np.searchsorted(g, t, side="left") / len(g)        # genuine below t: rejected
        far = 1 - np.searchsorted(i, t, side="left") / len(i)    # impostors at or above t: accepted
        if abs(frr - far) < best[0]:
            best = (abs(frr - far), (frr + far) / 2)
    return round(float(best[1]), 4)


def gallery(people: dict[str, dict], drop: Callable[[str], bool], owner_name: str = "Me",
            cache: dict | None = None, configure: Callable[[voices.VoiceBank], None] | None = None) -> voices.VoiceBank:
    """An in-memory bank (never saved) without the samples/negatives `drop` selects."""
    bank = voices.VoiceBank(Path("/nonexistent/voice-eval/bank.json"), owner_name)
    bank.save = lambda: None  # type: ignore[method-assign]
    ppl = {}
    for pid, p in people.items():
        q = dict(p)
        q["samples"] = [s for s in p.get("samples", []) if not drop(s["source"])]
        if p.get("negatives"):
            q["negatives"] = [x for x in p["negatives"] if not drop(x["source"])]
        ppl[pid] = q
    bank.people = ppl
    if cache is not None:
        bank._matrix = cache
    if configure:
        configure(bank)
    return bank


def evaluate(people: dict[str, dict], queries: list[Query], owner_name: str = "Me",
             configure: Callable[[voices.VoiceBank], None] | None = None, replay: bool = False,
             clean: bool = True) -> Report:
    """Leave-one-out (and same-meeting-out) matching of every query. Never modifies `people`.

    replay: answer every false accept with "not <person>" (a negative on that person, and - with
    `clean` - dropping that person's auto-learned samples that sound more like it), seen by later queries."""
    people = copy.deepcopy(people) if replay else people
    cache: dict = {}
    rows, genuine, impostor = [], [], []
    for q in queries:
        bank = gallery(people, lambda src, g=q.group, s=q.source: src == s or _group(src) == g, owner_name, cache, configure)
        query = {"vector": q.vector, "clips": q.clips}
        scored = bank.ranked(query)
        by = {pid: sc for sc, pid in scored}
        m = bank.decide(scored)
        got = m.person if m else None
        if q.truth is not None and q.truth in by:
            kind = "known"
            outcome = "correct" if got == q.truth else ("false reject" if got is None else "false accept")
            g = [by[q.truth]]
            imp = [sc for pid, sc in by.items() if pid != q.truth]
        elif q.truth is not None:
            kind = "open"
            outcome = "correct" if got is None else "false accept"
            g, imp = [], [sc for sc in by.values()]
        else:
            kind = "not"
            outcome = "false accept" if got in q.not_ else "ok"
            g, imp = [], [by[p] for p in q.not_ if p in by]
        genuine += g
        impostor += imp
        row = {"source": q.source, "tier": q.tier, "kind": kind, "truth": q.truth, "not": sorted(q.not_),
               "got": got, "score": m.score if m else None, "outcome": outcome, "genuine": g, "impostor": imp,
               "top": [(pid, round(sc, 3)) for sc, pid in scored[:3]]}
        rows.append(row)
        if replay and outcome == "false accept" and got in people:
            full = gallery(people, lambda src: False, owner_name, None, configure)
            full.people = people  # answer on the real (copied) data, not on the leave-one-out view
            full.remove_sample(q.source)
            row["cleaned"] = []
            if hasattr(full, "add_negative"):  # banks before negatives only split it off
                full.add_negative(got, q.source, q.vector, q.clips)
                row["cleaned"] = [s["source"] for s in (full.clean(got) if clean else [])]
            cache.pop(got, None)
    return Report(rows, genuine, impostor)


# --------------------------------------------------------------------------- drift: wrong auto-learned samples


def identities(people: dict[str, dict], min_meetings: int = 3) -> dict[str, list[str]]:
    """Recurring anonymous voices (bank clusters, not user labels): person -> meeting sample sources,
    one per meeting."""
    out = {}
    for pid, p in people.items():
        if p.get("name") or p.get("owner"):
            continue
        per: dict[str, str] = {}
        for s in p.get("samples", []):
            if s["source"].startswith("meeting:") and s.get("clips"):
                per.setdefault(_group(s["source"]), s["source"])
        if len(per) >= min_meetings:
            out[pid] = sorted(per.values())
    return out


def drift(people: dict[str, dict], target: str = voices.OWNER_ID, owner_name: str = "Me",
          configure: Callable[[voices.VoiceBank], None] | None = None, clean: bool = True,
          truth: dict[str, str | None] | None = None) -> list[dict]:
    """Simulated drift and correction, per recurring anonymous voice X:
      1. X's samples except the last are wrongly auto-learned into `target`;
      2. X's held-out sample is matched (does the drift make it a false accept?);
      3. the user says the first injected sample is "not <target>" (a negative; cleaning if `clean`);
      4. the held-out sample is matched again.
    Reports per X: false accept before/after, injected samples cleaned, and how many of target's own
    samples were cleaned (with `truth`: how many of those were labelled target - wrongly removed)."""
    out = []
    for pid, sources in identities(people).items():
        *inject, held = sources
        ppl = copy.deepcopy({k: v for k, v in people.items() if k in (pid, target)})
        ppl.update({k: v for k, v in people.items() if k not in ppl})
        moved = [s for s in ppl[pid]["samples"] if s["source"] in inject]
        ppl[pid] = {**ppl[pid], "samples": [s for s in ppl[pid]["samples"] if s["source"] not in inject]}
        ppl[target]["samples"] += [{**s, "confirmed": False} for s in moved]
        heldq = next(s for s in people[pid]["samples"] if s["source"] == held)
        query = {"vector": heldq["vector"], "clips": heldq.get("clips")}
        hg = _group(held)

        def decide() -> str | None:
            bank = gallery(ppl, lambda src: src == held or _group(src) == hg, owner_name, None, configure)
            m = bank.decide(bank.ranked(query))
            return m.person if m else None
        before = decide()
        full = gallery(ppl, lambda src: False, owner_name, None, configure)
        full.people = ppl
        first = moved[0]
        full.remove_sample(first["source"])  # the answered sample leaves the person (a split)
        removed = []
        if hasattr(full, "add_negative"):  # banks before negatives only split it off
            full.add_negative(target, first["source"], first["vector"], first.get("clips"))
            removed = [s["source"] for s in full.clean(target)] if clean else []
        after = decide()
        own = [s for s in removed if s not in inject]
        out.append({"voice": pid, "injected": len(inject), "before": before, "after": after,
                    "cleaned_injected": len([s for s in removed if s in inject]),
                    "cleaned_own": len(own),
                    "cleaned_own_labelled": len([s for s in own if truth and truth.get(s) == target])})
    return out


def linking(people: dict[str, dict], owner_name: str = "Me",
            configure: Callable[[voices.VoiceBank], None] | None = None) -> dict:
    """Do recurring anonymous voices still find themselves? Each meeting sample of a recurring voice,
    left out with its meeting, matched against the rest (labels are the bank's own clusters: this
    guards against a change that stops linking voices, it does not prove the clusters right)."""
    cache: dict = {}
    same = other = none = 0
    for pid, sources in identities(people, min_meetings=2).items():
        for src in sources:
            g = _group(src)
            smp = next(s for s in people[pid]["samples"] if s["source"] == src)
            bank = gallery(people, lambda x, g=g: _group(x) == g, owner_name, cache, configure)
            m = bank.decide(bank.ranked({"vector": smp["vector"], "clips": smp.get("clips")}))
            if m is None:
                none += 1
            elif m.person == pid:
                same += 1
            else:
                other += 1
    n = same + other + none
    return {"samples": n, "same": same, "other": other, "unmatched": none, "linked": _rate(same, n)}
