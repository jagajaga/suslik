# SPDX-License-Identifier: AGPL-3.0-only
"""Glue between meetings, the voice bank, and the Obsidian notes.

Per job, voices.json holds:
  speakers: {n: {"person", "score", "vector", "seconds"}}   link to the voice bank
  overrides: {n: name}                                      names for speakers without a voiceprint
  written: {n: name}                                        what the note's speaker_N said when we last wrote it
  line_overrides: [{"w0", "w1", "start", "end", "speaker", "from", "person", "by", "at"}]
                                                            who spoke single lines, set by the user (see lines.py);
                                                            a speaker created this way has "lines": true

The learner compares each note's speaker_N properties with `written`; any
difference is the user naming (or correcting) a voice.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from . import attribution, voice_tasks, lines, render, vault, voices
from .jobs import JobStore, recorded_epoch, start_with_offset
from .transcript import build_turns

log = logging.getLogger("suslik.meetings.speakers")

# The voice bank and meeting voice state are touched by the pipeline worker and the HTTP API.
VOICE_LOCK = threading.RLock()

_FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)
_SPEAKER_PROP = re.compile(r"^speaker_(\d+):[ \t]*(.*?)[ \t]*$", re.M)


# --------------------------------------------------------------------------- note front matter


def read_speaker_props(note: str) -> dict[int, str]:
    m = _FRONT.match(note)
    if not m:
        return {}
    out = {}
    for n, raw in _SPEAKER_PROP.findall(m.group(1)):
        value = raw.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if value in ("null", "~"):
            value = ""
        out[int(n)] = value.strip()
    return out


def set_front_props(note: str, props: dict[str, str], drop=lambda key: False) -> str:
    """Set front matter properties; `drop(key)` removes existing ones (e.g. speaker_N of a speaker who no
    longer speaks, so the notes sync does not read a stale name as the user naming them)."""
    m = _FRONT.match(note)
    if not m:
        return note
    lines = [l for l in m.group(1).split("\n") if not (":" in l and l.split(":", 1)[0] not in props and drop(l.split(":", 1)[0]))]
    for key, value in props.items():
        line = f"{key}: {value}"
        idx = next((i for i, l in enumerate(lines) if l.startswith(f"{key}:")), None)
        if idx is None:
            tags = next((i for i, l in enumerate(lines) if l.startswith("tags:")), len(lines))
            lines.insert(tags, line)
        else:
            lines[idx] = line
    return f"---\n" + "\n".join(lines) + "\n---\n" + note[m.end():]


def _q(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


# --------------------------------------------------------------------------- job state


def load_voices(job_dir: Path) -> dict | None:
    p = job_dir / "voices.json"
    if not p.exists():
        return None
    v = json.loads(p.read_text())
    for key in ("speakers", "overrides", "written"):
        v[key] = {int(k): val for k, val in v.get(key, {}).items()}
    return v


def save_voices(job_dir: Path, v: dict) -> None:
    out = {k: ({str(n): x for n, x in val.items()} if isinstance(val, dict) else val) for k, val in v.items()}
    tmp = job_dir / "voices.tmp"
    tmp.write_text(json.dumps(out, ensure_ascii=False))
    os.replace(tmp, job_dir / "voices.json")


def meeting_turns(job_dir: Path, v: dict | None = None, raw: dict | None = None):
    """The meeting's transcript as shown: Scribe's turns with the user's per-line corrections."""
    raw = raw if raw is not None else json.loads((job_dir / "scribe.json").read_text())
    return build_turns(raw, overrides=(v or {}).get("line_overrides"))


_SPEAKER_MAPS: dict[Path, tuple[dict, dict]] = {}  # jobs dir -> (per-file stamps, job -> speaker rows)
_SPEAKER_MAPS_LOCK = threading.Lock()


def speaker_map(store: JobStore) -> dict[str, list[tuple[int, str | None, float]]]:
    """job -> [(speaker number, person, seconds)] for every meeting, sorted by job and speaker. Read-only.

    Parsing every voices.json takes a fifth of a second and every People screen needs it, so each file is
    parsed again only when its stamp (inode, mtime, size: save_voices replaces the file) changed."""
    with _SPEAKER_MAPS_LOCK:
        old_stamps, old_rows = _SPEAKER_MAPS.get(store.jobs, ({}, {}))
        stamps, rows = {}, {}
        for d in sorted(store.jobs.iterdir()):
            try:
                st = (d / "voices.json").stat()
            except OSError:
                continue
            stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
            stamps[d.name] = stamp
            if old_stamps.get(d.name) == stamp:
                rows[d.name] = old_rows[d.name]
                continue
            try:
                v = load_voices(d) or {}
            except (OSError, ValueError):
                stamps.pop(d.name)  # being written: read it again next time
                continue
            rows[d.name] = [(n, s.get("person"), float(s.get("seconds") or 0))
                            for n, s in sorted(v.get("speakers", {}).items())]
        _SPEAKER_MAPS[store.jobs] = (stamps, rows)
        return rows


def meeting_counts(store: JobStore) -> dict[str, int]:
    counts: dict[str, int] = {}
    for found in speaker_map(store).values():
        for _n, person, _s in found:
            if person:
                counts[person] = counts.get(person, 0) + 1
    return counts


def resolve(bank: voices.VoiceBank | None, v: dict | None, counts: dict[str, int] | None = None,
            present: set[int] | None = None):
    """(names, info, others) for rendering: display names, per-speaker voice notes, non-owner names.
    present: the speakers who still say something (per-line corrections can empty a speaker)."""
    names: dict[int, str] = {}
    info: dict[int, str] = {}
    others: list[str] = []
    if not v:
        return names, info, others
    for n, s in sorted(v.get("speakers", {}).items()):
        if present is not None and n not in present:
            continue
        pid = s.get("person")
        name = bank.name(pid) if bank else None
        if name:
            names[n] = name
            if s.get("score") is not None:
                info[n] = f"voice match {round(s['score'] * 100)}%"
            if not bank.is_owner(pid):
                others.append(name)
        elif pid and bank:
            seen = (counts or {}).get(pid, 1)
            info[n] = f"unknown {bank.anon_label(pid)}" + (f", heard in {seen} meetings" if seen > 1 else "")
    for n, name in sorted(v.get("overrides", {}).items()):
        if name and (present is None or n in present):
            names[n] = name
            if not bank or name.casefold() != bank.owner_name.casefold():
                others.append(name)
    return names, info, others


def build_meeting(meta: dict, job_dir: Path, settings, bank, v: dict | None, placed: dict | None,
                  counts: dict[str, int] | None = None) -> tuple[render.Meeting, list[str]]:
    raw = json.loads((job_dir / "scribe.json").read_text())
    turns = meeting_turns(job_dir, v, raw)
    summary = json.loads((job_dir / "summary.json").read_text())
    names, info, others = resolve(bank, v, counts, {t.speaker for t in turns})
    summary = attribution.relabel(summary, names, {t.speaker for t in turns})  # who did what, as named now
    base = Path(placed["note"]).stem if placed else ""
    m = render.Meeting(
        start=datetime.fromisoformat(meta["meeting_start"]), duration_s=float(meta.get("duration_s") or 0),
        source_file=meta["filename"], audio_name=audio_name(meta, placed, base), pdf_name=f"{base}.pdf",
        summary=summary, turns=turns, language=raw.get("language_code") or "", meeting_id=meta["id"],
        names=names, voice_info=info, place=((meta.get("place") or {}).get("label") or ""), event=meta.get("calendar"),
        source=meta.get("source") or "",
    )
    return m, others


def audio_name(meta: dict, placed: dict | None, base: str) -> str:
    """The audio file name the note embeds; "" for a meeting without audio (a live transcript)."""
    if placed is not None and vault.audio_of(placed) is None:
        return ""
    return f"{base}{meta.get('audio_ext') or ''}" if meta.get("audio_ext") else ""


def rerender(store: JobStore, job_id: str, settings, bank, write_pdf=render.write_pdf,
             counts: dict[str, int] | None = None, force_pdf: bool = False, full: bool = False) -> bool:
    """Bring a finished meeting's files in line with current names. Returns True if anything changed.

    full: rewrite the whole note from the current transcript and summary (after a re-transcription);
    otherwise only the properties and the Speakers/Transcript sections, keeping anything above them."""
    d = store.dir(job_id)
    meta = store.read(job_id) or {}
    vpath = d / "vault.json"
    if meta.get("status") != "done" or not vpath.exists():
        return False
    placed = json.loads(vpath.read_text())
    note_path = Path(placed["note"])
    if not note_path.exists():
        return False
    v = load_voices(d) or {"speakers": {}, "overrides": {}, "written": {}}
    m, others = build_meeting(meta, d, settings, bank, v, placed, counts)
    changed = False

    stem = vault.base_name(m.start, m.summary.get("title") or "Meeting", others)
    current = note_path.stem
    folder = Path(settings.meetings_dir) / f"{m.start:%Y-%m-%d}"
    moved = folder != Path(placed["folder"])
    if moved or stem != re.sub(r" \(\d+\)$", "", current):
        new_base = vault.unique_base(folder, stem, meta.get("audio_ext") or "", None if moved else current)
        if moved or new_base != current:
            placed = vault.rename(placed, new_base, meta.get("audio_ext") or "", folder)
            vpath.write_text(json.dumps(placed, ensure_ascii=False))  # files moved: record it before anything else can fail
            note_path = Path(placed["note"])
            m.audio_name, m.pdf_name = audio_name(meta, placed, new_base), f"{new_base}.pdf"
            changed = True

    note = note_path.read_text(encoding="utf-8")
    props = {"date": f"{m.start:%Y-%m-%d}", "time": f'"{m.start:%H:%M}"', "meeting_id": m.meeting_id,
             **({"place": _q(m.place)} if m.place else {}),
             **({"event": _q(m.event.get("title", "")), "invited": "[" + ", ".join(_q(n) for n in m.invited) + "]"}
                if m.event else {}),
             **{f"speaker_{n}": _q(m.names.get(n, "")) for n in m.speakers}}
    gone = lambda k: k.startswith("speaker_") and k[8:].isdigit()  # noqa: E731 - speakers no longer in the transcript
    updated = render.note_markdown(m) if full else render.replace_generated_tail(set_front_props(note, props, gone), m)
    if updated != note:
        tmp = note_path.with_name(f".{note_path.name}.tmp")
        tmp.write_text(updated, encoding="utf-8")
        os.replace(tmp, note_path)
        changed = True
    written = {n: m.names.get(n, "") for n in m.speakers}
    if changed or force_pdf or v.get("written") != written:
        # temp file next to the destination: /data and the vault are different mounts in the container
        pdf_dest = Path(placed["pdf"])
        pdf_tmp = pdf_dest.with_name(f".{pdf_dest.name}.tmp")
        write_pdf(m, pdf_tmp)
        os.replace(pdf_tmp, pdf_dest)
        placed["caption"] = render.telegram_caption(m)
        vpath.write_text(json.dumps(placed, ensure_ascii=False))
        v["written"] = written
        v["note_mtime"] = note_path.stat().st_mtime
        save_voices(d, v)
    return changed


def note_state(placed: dict) -> dict:
    """{"written", "note_mtime"} of an existing note: its speaker_N values are taken as already known,
    so the notes sync does not read them as the user naming someone."""
    note = Path(placed["note"])
    if not note.exists():
        return {}
    return {"written": read_speaker_props(note.read_text(encoding="utf-8")), "note_mtime": note.stat().st_mtime}


def retranscribe(store: JobStore, bank: voices.VoiceBank | None, job_id: str, keep_transcript: bool = False) -> dict:
    """Queue a finished meeting to be transcribed again with the current Scribe settings.

    keep_transcript=True ("re-voice"): keep Scribe's transcript (no ElevenLabs call, no cost) and redo
    only what follows it - merging Scribe speakers that are one voice, recognising voices, summary,
    note and PDF.

    Drops its transcript (kept as scribe.prev.json), voices and summary, and this meeting's samples
    from the voice bank (a speaker of the old diarization may have been two people). A person the
    user named only from this meeting keeps that sample, so the name is not lost. The pipeline then
    rewrites the note (edits in its body are replaced) and PDF in place; Telegram is not sent again.
    """
    d = store.dir(job_id)
    meta = store.read(job_id)
    if meta is None:
        raise KeyError(job_id)
    if meta.get("status") != "done":
        raise ValueError(f"the meeting is {meta.get('status')}, not done")
    vpath = d / "vault.json"
    placed = json.loads(vpath.read_text()) if vpath.exists() else None
    if not placed or vault.audio_of(placed) is None:
        raise ValueError("the meeting has no audio (a live transcript): there is nothing to transcribe again")
    if not vault.audio_of(placed).exists():
        raise ValueError("the meeting's audio is not in the vault")
    with VOICE_LOCK:
        prefix = f"meeting:{job_id}:"
        if bank is not None:
            for p in bank.people.values():
                mine = [x for x in p["samples"] if x["source"].startswith(prefix)]
                if mine and p.get("name") and not p.get("owner") and len(mine) == len(p["samples"]):
                    for x in mine:  # under a source no new speaker of this meeting can overwrite
                        x["source"] = "retranscribed:" + x["source"][len("meeting:"):]
                elif mine:
                    p["samples"] = [x for x in p["samples"] if not x["source"].startswith(prefix)]
            bank._matrix.clear()
        keep_lines(d, load_voices(d), same_words=keep_transcript)
        if (d / "scribe.json").exists() and not keep_transcript:
            os.replace(d / "scribe.json", d / "scribe.prev.json")
            (d / lines.CACHE).unlink(missing_ok=True)  # cached line audio is keyed by word index
        for name in ("voices.json", "summary.json"):
            (d / name).unlink(missing_ok=True)
        if bank is not None:
            bank.prune(set(meeting_counts(store)))
            bank.save()
        meta = store.update(job_id, status="queued", stage="queued", attempts=0, next_attempt_at=0, error=None,
                            retranscribe=time.time())
    store.wake.set()
    log.info("job %s queued for %s", job_id, "voice recognition again" if keep_transcript else "re-transcription")
    return meta


# --------------------------------------------------------------------------- learning from the notes


def remap_persons(store: JobStore, remap: dict[str, str]) -> set[str]:
    """After merges, point every meeting at the surviving person. Returns affected job ids."""
    touched = set()
    if not remap:
        return touched
    for d in store.jobs.iterdir():
        v = load_voices(d) if d.is_dir() else None
        if not v:
            continue
        hit = False
        for s in v["speakers"].values():
            while s.get("person") in remap:
                s["person"] = remap[s["person"]]
                hit = True
        if hit:
            save_voices(d, v)
            touched.add(d.name)
    return touched


def apply_name(bank: voices.VoiceBank, job_id: str, v: dict, n: int, name: str) -> tuple[set[str], dict[str, str]]:
    """User typed `name` for speaker n. Returns (affected people, remap of merged people).

    What the user names is a confirmed sample (clips and all); naming a speaker away from the person it
    was matched to (another name, or clearing it) also tells that person "not this voice"."""
    info = v["speakers"].get(n)
    if not info or not info.get("vector"):
        if name:
            v["overrides"][n] = name
        else:
            v["overrides"].pop(n, None)
        return set(), {}
    source = f"meeting:{job_id}:{n}"
    vec, secs, clips = info["vector"], info.get("seconds", 1.0), info.get("clips")
    pid = info["person"]
    if pid not in bank.people:  # person vanished (pruned); re-seed
        pid = info["person"] = bank.new_person()

    def confirm(target: str) -> None:
        bank.add_sample(target, source, vec, secs, clips, confirmed=True)

    def reject(old: str) -> None:  # "not them": remember it, and drop what they learned from voices like it
        bank.add_negative(old, source, vec, clips)
        bank.clean(old)

    if not name:
        if bank.name(pid):  # "not them": detach this voice into a fresh anonymous person
            new = bank.new_person()
            bank.add_sample(new, source, vec, secs, clips)
            reject(pid)
            info["person"], info["score"] = new, None
            return {pid, new}, {}
        return set(), {}
    target = bank.find_by_name(name)
    if target == pid:
        confirm(pid)  # confirmation: learn from it
        return {pid}, {}
    if target is None:
        if not bank.name(pid):  # an anonymous voice gets its name everywhere
            bank.people[pid]["name"] = name
            confirm(pid)
            return {pid}, {}
        new = bank.new_person(name)  # was matched to someone else: correction
        confirm(new)
        reject(pid)
        info["person"], info["score"] = new, None
        return {pid, new}, {}
    if not bank.name(pid):  # anonymous voice is actually a known person: merge everything
        bank.merge(pid, target)
        confirm(target)
        info["person"] = target
        return {pid, target}, {pid: target}
    confirm(target)  # wrong known person -> right known person
    reject(pid)
    info["person"], info["score"] = target, None
    return {pid, target}, {}


def sync_notes(store: JobStore, settings, bank: voices.VoiceBank, write_pdf=render.write_pdf) -> list[str]:
    """Pick up names typed into notes, update the voice bank, and relabel every affected meeting."""
    affected_people: set[str] = set()
    remap: dict[str, str] = {}
    dirty_jobs: set[str] = set()
    for d in sorted(store.jobs.iterdir()):
        v = load_voices(d) if d.is_dir() else None
        vpath = d / "vault.json"
        if not v or not vpath.exists():
            continue
        note = Path(json.loads(vpath.read_text())["note"])
        if not note.exists() or note.stat().st_mtime == v.get("note_mtime"):
            continue
        props = read_speaker_props(note.read_text(encoding="utf-8"))
        changes = {n: val for n, val in props.items() if val != v.get("written", {}).get(n, "")}
        for n, val in sorted(changes.items()):
            log.info("note %s: speaker_%d -> %r", d.name, n, val)
            people, rm = apply_name(bank, d.name, v, n, val)
            affected_people |= people
            remap.update(rm)
        v["note_mtime"] = note.stat().st_mtime
        if changes:
            v["written"] = {**v.get("written", {}), **changes}
            dirty_jobs.add(d.name)
        save_voices(d, v)
    return relabel(store, settings, bank, affected_people, remap, dirty_jobs, write_pdf)


def reassign_cleaned(store: JobStore, bank: voices.VoiceBank) -> tuple[set[str], set[str]]:
    """Meeting speakers whose auto-learned sample a correction removed from a person (VoiceBank.clean):
    match them again - to someone else, or a new anonymous voice. Returns (affected people, jobs)."""
    people: set[str] = set()
    jobs: set[str] = set()
    cleaned, bank.cleaned = bank.cleaned, []
    for item in cleaned:
        parts = item["source"].split(":")
        if len(parts) != 3 or parts[0] != "meeting":
            continue
        d = store.dir(parts[1])
        v = load_voices(d) if d.is_dir() else None
        info = (v or {}).get("speakers", {}).get(int(parts[2]))
        if not info or info.get("person") != item["person"] or not info.get("vector"):
            continue
        m = bank.decide(bank.ranked(info))
        if m is not None and m.person == item["person"]:
            continue  # still sounds like them: stays labelled, just no longer part of their voiceprint
        if m is None:
            pid, sc = bank.new_person(), None
            bank.add_sample(pid, item["source"], info["vector"], info.get("seconds", 1.0), info.get("clips"))
        else:
            pid, sc = m.person, m.score
            if m.learn:
                bank.add_sample(pid, item["source"], info["vector"], info.get("seconds", 1.0), info.get("clips"))
        log.info("meeting %s speaker %s: %s -> %s after a correction", parts[1], parts[2], item["person"], pid)
        info["person"], info["score"] = pid, sc
        save_voices(d, v)
        people |= {item["person"], pid}
        jobs.add(parts[1])
    return people, jobs


def relabel(store: JobStore, settings, bank: voices.VoiceBank, affected_people: set[str], remap: dict[str, str],
            dirty_jobs: set[str], write_pdf=render.write_pdf) -> list[str]:
    """Re-render every meeting touched by a voice change (plus any earlier failed re-renders)."""
    dirty_jobs = set(dirty_jobs)
    task = voice_tasks.current()
    if task is not None:  # the answer is stored: rebuild the voiceprint from its samples
        subject = bank.resolve_id(remap.get(task.subject, task.subject)) if task.subject else None
        task.begin("learning", len(bank.people.get(subject, {}).get("samples", [])) if subject else 0)
    moved_people, moved_jobs = reassign_cleaned(store, bank)
    affected_people = set(affected_people) | moved_people
    dirty_jobs |= moved_jobs
    # meetings whose last re-render failed are retried until it succeeds
    for d in store.jobs.iterdir():
        v = load_voices(d) if d.is_dir() else None
        if v and v.get("needs_render"):
            dirty_jobs.add(d.name)
    if not (affected_people or dirty_jobs or remap):
        return []
    merged = voices.consolidate(bank)
    for src, dst in merged:
        remap[src] = dst
        affected_people |= {src, dst}
    bank.save()
    dirty_jobs |= remap_persons(store, remap)
    if task is not None:
        search_similar(store, bank, task, remap, merged)
    for d in store.jobs.iterdir():
        v = load_voices(d) if d.is_dir() else None
        if v and any(s.get("person") in affected_people for s in v["speakers"].values()):
            dirty_jobs.add(d.name)
    counts = meeting_counts(store)
    bank.prune(set(counts))
    notify(bank, affected_people, remap)
    bank.save()
    if task is not None:
        task.begin("relabelling", len(dirty_jobs))
    for i, job_id in enumerate(sorted(dirty_jobs), 1):
        mark_render(store, job_id, True)
        try:
            rerender(store, job_id, settings, bank, write_pdf, counts, force_pdf=True)
            mark_render(store, job_id, False)
        except Exception:  # noqa: BLE001 - one bad note must not stop the rest; retried next sync
            log.exception("could not re-render %s", job_id)
        if task is not None:
            task.advance("relabelling", i)
    return sorted(dirty_jobs)


def search_similar(store: JobStore, bank: voices.VoiceBank, task, remap: dict[str, str],
                   merged: list[tuple[str, str]]) -> None:
    """The progress sheet's "searching other recordings for similar voices": compare the task's voice with every
    other voice that has samples (k of N) and list the close ones (and the ones merged into it on their own) with
    their similarity and the meetings they speak in. Read-only: nothing here changes the bank."""
    subject = task.subject
    while subject in remap:
        subject = remap[subject]
    subject = bank.resolve_id(subject) if subject else None
    if not subject or not bank.people.get(subject, {}).get("samples"):
        return
    voice_tasks.set_subject(subject)
    others = [o for o, p in bank.people.items() if o != subject and p.get("samples")]
    task.begin("searching", len(others))
    meetings: dict[str, list[str]] = {}
    for d in sorted(store.jobs.iterdir()):
        v = load_voices(d) if d.is_dir() else None
        for s in (v or {}).get("speakers", {}).values():
            if s.get("person") and d.name not in meetings.setdefault(s["person"], []):
                meetings[s["person"]].append(d.name)

    def recordings(pid: str) -> list[dict]:
        # newest first by the instant, each date said with its offset (an app shows it in its own zone)
        metas = sorted(((job, store.read(job) or {}) for job in meetings.get(pid, [])),
                       key=lambda jm: (bool(jm[1].get("meeting_start")), recorded_epoch(jm[1])), reverse=True)
        return [{"id": job, "title": (meta.get("result") or {}).get("title"), "date": start_with_offset(meta)}
                for job, meta in metas[:3]]

    def row(pid: str, sc: float | None, state: str, label: str | None = None) -> dict:
        return {"id": pid, "label": label or bank.name(pid) or bank.anon_label(pid), "named": bool(bank.name(pid)),
                "owner": bank.is_owner(pid), "score": None if sc is None else round(sc, 3), "state": state,
                "meetings": len(meetings.get(pid, [])), "recordings": recordings(pid)}

    for src, dst in merged:  # already the same voice: say so first, with the meetings it brought
        if dst == subject:
            task.add_match({"id": src, "label": bank.anon_label(src), "named": False, "owner": False, "score": None,
                            "state": "merged", "meetings": None, "recordings": []})
    said_not = set(bank.people[subject].get("not", []))
    found = []
    for i, o in enumerate(others, 1):
        sc = bank.similarity(subject, o)
        if sc >= voice_tasks.MATCH_MIN and o not in said_not and subject not in bank.people[o].get("not", []):
            found.append((sc, o))
        task.advance("searching", i)
    for sc, o in sorted(found, reverse=True)[:voice_tasks.MAX_MATCHES]:
        task.add_match(row(o, sc, "suggested"))


def notify(bank: voices.VoiceBank, affected_people: set[str], remap: dict[str, str]) -> None:
    """Tell listeners (the people registry) which voices changed; they must never break relabelling."""
    for listener in list(bank.listeners):
        try:
            listener(bank, set(affected_people), dict(remap))
        except Exception:  # noqa: BLE001
            log.exception("voice listener failed")


def mark_render(store: JobStore, job_id: str, needed: bool) -> None:
    v = load_voices(store.dir(job_id))
    if v is not None and bool(v.get("needs_render")) != needed:
        v["needs_render"] = needed
        save_voices(store.dir(job_id), v)


def backfill(store: JobStore, settings, bank: voices.VoiceBank, embedders, write_pdf=render.write_pdf,
             loader=None) -> list[str]:
    """Give meetings processed before voice recognition existed their speakers (from the vault audio)."""
    done = []
    loader = loader or voices.load_audio
    for d in sorted(store.jobs.iterdir()):
        meta = store.read(d.name) if d.is_dir() else None
        if not meta or meta.get("status") != "done" or (d / "voices.json").exists():
            continue
        placed = json.loads((d / "vault.json").read_text()) if (d / "vault.json").exists() else None
        audio = vault.audio_of(placed)
        if audio is None or not audio.exists() or not (d / "scribe.json").exists():
            continue
        turns = meeting_turns(d)
        vectors = voices.speaker_vectors(loader(audio), turns, embedders)
        assigned = voices.assign_speakers(bank, d.name, vectors)
        save_voices(d, {"speakers": assigned, "overrides": {}, "written": {}})
        rerender(store, d.name, settings, bank, write_pdf, meeting_counts(store))
        done.append(d.name)
    return done


def meetings_of(store: JobStore, pid: str) -> list[tuple[str, int]]:
    """(job_id, speaker number) for every meeting where this person speaks, oldest first."""
    return [(job, n) for job, found in speaker_map(store).items() for n, person, _s in found if person == pid]


def name_person(store: JobStore, settings, bank: voices.VoiceBank, pid: str, name: str,
                write_pdf=render.write_pdf) -> dict:
    """Name a whole voice (from the Telegram question flow). "me" means the owner.

    Returns {"person", "name", "meetings", "merged_into", "relabelled"} (relabelled: meetings whose note and
    PDF were rewritten, before this returns).
    """
    name = name.strip()
    if pid not in bank.people:
        raise KeyError(pid)
    if not name:
        raise ValueError("empty name")
    target = voices.OWNER_ID if is_me(bank, name) else bank.find_by_name(name)
    remap: dict[str, str] = {}
    if target and target != pid:
        if pid == voices.OWNER_ID:
            raise ValueError("the owner's voice cannot be merged into someone else")
        bank.merge(pid, target)
        remap[pid] = target
        final = target
    else:
        if not bank.is_owner(pid):
            bank.people[pid]["name"] = name
        final = pid
    bank.people[final].pop("skip_until", None)
    bank.save()
    remap_persons(store, remap)
    jobs = {j for j, _ in meetings_of(store, final)}
    relabelled = len(relabel(store, settings, bank, {pid, final}, remap, jobs, write_pdf))
    return {"person": final, "name": bank.name(final), "meetings": len(jobs), "merged_into": final if remap else None,
            "relabelled": relabelled}


def unname_person(store: JobStore, settings, bank: voices.VoiceBank, pid: str, write_pdf=render.write_pdf) -> dict:
    """Forget a voice's name ("this is not who I said"): it becomes an anonymous voice again in every
    meeting, keeps its samples and constraints, and its people-registry link is removed.
    Returns {"person", "was", "meetings", "relabelled"}."""
    if pid not in bank.people:
        raise KeyError(pid)
    if bank.is_owner(pid):
        raise ValueError("the owner's voice always has a name")
    was = bank.people[pid].get("name")
    if not was:
        raise ValueError("this voice has no name")
    bank.people[pid]["name"] = None
    bank.people[pid].pop("aliases", None)
    bank.save()
    jobs = {j for j, _ in meetings_of(store, pid)}
    relabelled = len(relabel(store, settings, bank, {pid}, {}, jobs, write_pdf))
    return {"person": pid, "was": was, "meetings": len(jobs), "relabelled": relabelled}


def name_speaker(store: JobStore, settings, bank: voices.VoiceBank, job_id: str, n: int, name: str,
                 write_pdf=render.write_pdf) -> dict:
    """Name (or correct, or clear with "") one speaker in one meeting - same as editing speaker_N in the note."""
    d = store.dir(job_id)
    v = load_voices(d)
    if v is None:
        v = {"speakers": {}, "overrides": {}, "written": {}}
    name = name.strip()
    if name.casefold() == ME:
        name = bank.owner_name
    people, remap = apply_name(bank, job_id, v, n, name)
    voice_tasks.set_subject(v.get("speakers", {}).get(n, {}).get("person"))
    v["written"] = {**v.get("written", {}), n: name}
    save_voices(d, v)
    bank.save()
    remap_persons(store, remap)
    relabelled = len(relabel(store, settings, bank, people, remap, {job_id}, write_pdf))
    v = load_voices(d) or v
    pid = v.get("speakers", {}).get(n, {}).get("person")
    return {"speaker": n, "person": pid, "name": (bank.name(pid) if pid else None) or v.get("overrides", {}).get(n),
            "relabelled": relabelled}


# --------------------------------------------------------------------------- manual unite / split


def apply_bank_merges(store: JobStore, settings, bank: voices.VoiceBank, write_pdf=render.write_pdf) -> list[str]:
    """Remap meetings after merges the bank made on its own (while matching or consolidating)."""
    if not bank.merged:
        return []
    remap = dict(bank.merged)
    bank.merged.clear()
    jobs = remap_persons(store, remap)
    return relabel(store, settings, bank, set(remap) | set(remap.values()), remap, jobs, write_pdf)


def merge_people(store: JobStore, settings, bank: voices.VoiceBank, src: str, dst: str,
                 write_pdf=render.write_pdf) -> dict:
    """User says two voices are one person. The owner, or a named person, survives."""
    src, dst = bank.resolve_id(src), bank.resolve_id(dst)
    if src not in bank.people or dst not in bank.people:
        raise KeyError(src if src not in bank.people else dst)
    if src == dst:
        return {"person": dst, "name": bank.name(dst), "meetings": len({j for j, _ in meetings_of(store, dst)}), "relabelled": 0}
    if bank.is_owner(src) or (bank.name(src) and not bank.name(dst)):
        src, dst = dst, src
    a, b = bank.people[src], bank.people[dst]
    for x in (a, b):  # the user overrides earlier "keep apart" decisions between these two
        x["not"] = [p for p in x.get("not", []) if p not in (src, dst)]
    bank.merge(src, dst)
    for smp in bank.people[dst]["samples"]:
        smp["confirmed"] = True
    bank.save()
    remap = {src: dst}
    remap_persons(store, remap)
    jobs = {j for j, _ in meetings_of(store, dst)}
    relabelled = len(relabel(store, settings, bank, {src, dst}, remap, jobs, write_pdf))
    return {"person": dst, "name": bank.name(dst), "meetings": len(jobs), "relabelled": relabelled}


def split_sample(store: JobStore, settings, bank: voices.VoiceBank, source: str, write_pdf=render.write_pdf) -> dict:
    """User says one sample (a meeting speaker, or a voice note) is not this person."""
    old = next((pid for pid, p in bank.people.items() if any(s["source"] == source for s in p["samples"])), None)
    if old is None:
        raise KeyError(source)
    new = bank.split(source)
    voice_tasks.set_subject(new)
    bank.save()
    jobs = set()
    if source.startswith("meeting:"):
        _, job, n = source.split(":")
        v = load_voices(store.dir(job))
        if v and int(n) in v["speakers"]:
            v["speakers"][int(n)]["person"], v["speakers"][int(n)]["score"] = new, None
            save_voices(store.dir(job), v)
            jobs.add(job)
    relabelled = len(relabel(store, settings, bank, {old, new}, {}, jobs, write_pdf))
    return {"source": source, "from": old, "person": new, "relabelled": relabelled}


def not_speaker(store: JobStore, settings, bank: voices.VoiceBank, job_id: str, n: int, person: str,
                write_pdf=render.write_pdf) -> dict:
    """User says speaker n of a meeting is not `person` (a voice id, or "me" for the owner).

    The voice is kept as a negative of that person (it and voices like it are never matched to them
    again), their auto-learned samples that sound like it are dropped, and - if the speaker was theirs -
    it is matched again: to someone else, or a new anonymous voice that is never merged back."""
    d = store.dir(job_id)
    v = load_voices(d)
    info = (v or {}).get("speakers", {}).get(n)
    if not info or not info.get("vector"):
        raise KeyError(f"{job_id}:{n}")
    pid = resolve_person(bank, person)
    source = f"meeting:{job_id}:{n}"
    was = info.get("person")
    if was == pid:
        bank.remove_sample(source)
    bank.add_negative(pid, source, info["vector"], info.get("clips"))
    cleaned = len(bank.clean(pid))
    affected = {pid}
    if was == pid:
        m = bank.decide(bank.ranked(info))
        if m is None or m.person == pid:
            new, sc = bank.new_person(), None
            bank.add_sample(new, source, info["vector"], info.get("seconds", 1.0), info.get("clips"))
            bank.people[new]["not"] = [pid]
            bank.people[pid]["not"] = sorted(set(bank.people[pid].get("not", [])) | {new})
        else:
            new, sc = m.person, m.score
            if m.learn:
                bank.add_sample(new, source, info["vector"], info.get("seconds", 1.0), info.get("clips"))
        info["person"], info["score"] = new, sc
        save_voices(d, v)
        affected.add(new)
        voice_tasks.set_subject(new)
    bank.save()
    relabelled = len(relabel(store, settings, bank, affected, {}, {job_id}, write_pdf))
    v = load_voices(d) or v
    now = v["speakers"][n].get("person")
    return {"speaker": n, "not": pid, "person": now, "name": bank.name(now) if now else None,
            "label": (bank.name(now) or bank.anon_label(now)) if now else None, "cleaned": cleaned, "relabelled": relabelled}


def not_sample(store: JobStore, settings, bank: voices.VoiceBank, pid: str, source: str,
               write_pdf=render.write_pdf) -> dict:
    """User says one sample of a person's voiceprint (or a meeting linked to them) is not them."""
    pid = bank.resolve_id(pid)
    if pid not in bank.people:
        raise KeyError(pid)
    parts = source.split(":")
    if len(parts) == 3 and parts[0] == "meeting" and parts[2].isdigit() and re.fullmatch(r"[0-9A-Za-z-]{8,64}", parts[1]):
        linked = (load_voices(store.dir(parts[1])) or {}).get("speakers", {}).get(int(parts[2]), {}).get("person")
        if linked != pid and not any(s["source"] == source for s in bank.people[pid]["samples"]):
            raise KeyError(source)
        return not_speaker(store, settings, bank, parts[1], int(parts[2]), pid, write_pdf)
    if not any(s["source"] == source for s in bank.people[pid]["samples"]):
        raise KeyError(source)
    if len(parts) == 3 and parts[0] == "lines" and parts[2].isdigit():
        return not_lines(store, settings, bank, pid, parts[1], int(parts[2]), write_pdf)
    return split_sample(store, settings, bank, source, write_pdf)


def not_lines(store: JobStore, settings, bank: voices.VoiceBank, pid: str, job_id: str, n: int,
              write_pdf=render.write_pdf) -> dict:
    """"Not them" on what a person learned from lines the user labelled: the voiceprint forgets it, keeps it
    as a counter-example, and does not learn it again from that meeting. The labels themselves stay."""
    src = lines.source(job_id, n)
    smp = next(s for s in bank.people[pid]["samples"] if s["source"] == src)
    bank.remove_sample(src)
    bank.add_negative(pid, src, smp.get("vector"), smp.get("clips"))
    bank.clean(pid)
    d = store.dir(job_id)
    v = load_voices(d)
    if v is not None:
        rej = v.setdefault("lines_rejected", {})
        rej[str(n)] = sorted(set(rej.get(str(n), [])) | {pid})
        save_voices(d, v)
    bank.save()
    relabelled = len(relabel(store, settings, bank, set(), {}, {job_id}, write_pdf))
    return {"source": src, "not": pid, "person": None, "relabelled": relabelled}


def not_voice(store: JobStore, settings, bank: voices.VoiceBank, pid: str, person: str,
              write_pdf=render.write_pdf) -> dict:
    """User says a whole voice is not `person` (e.g. "no" to "Probably George" on Telegram): the two are
    never merged or suggested again, and the voice's samples become negatives of that person."""
    pid = bank.resolve_id(pid)
    if pid not in bank.people:
        raise KeyError(pid)
    other = resolve_person(bank, person)
    if other == pid:
        raise ValueError("a voice is always itself")
    for a, b in ((pid, other), (other, pid)):
        bank.people[a]["not"] = sorted(set(bank.people[a].get("not", [])) | {b})
    for smp in sorted(bank.people[pid]["samples"], key=lambda s: -float(s.get("weight", 1.0)))[:voices.MAX_NEGATIVES]:
        bank.add_negative(other, smp["source"], smp.get("vector"), smp.get("clips"))
    bank.clean(other)
    bank.save()
    relabelled = len(relabel(store, settings, bank, {pid, other}, {}, set(), write_pdf))
    return {"person": pid, "not": other, "relabelled": relabelled}


ME = "me"  # the API's name for the owner: the apps and the meeting-voices skill send it


def is_me(bank, name: str | None) -> bool:
    """The owner: "me", or one of the owner's names (OWNER_NAME, OWNER_ALIASES)."""
    n = (name or "").strip().casefold()
    if not n:
        return False
    owner = bank.people.get(voices.OWNER_ID, {}) if bank is not None else {}
    return n == ME or n in {x.casefold() for x in [getattr(bank, "owner_name", ""), *owner.get("aliases", [])] if x}


def resolve_person(bank: voices.VoiceBank, person: str) -> str:
    """A voice id (old ids follow merges), "me", or a known name -> a person in the bank."""
    person = (person or "").strip()
    if person == voices.OWNER_ID or is_me(bank, person):
        return voices.OWNER_ID
    pid = bank.resolve_id(person)
    if pid in bank.people:
        return pid
    found = bank.find_by_name(person) if person else None
    if found is None:
        raise KeyError(person)
    return found


def person_samples(store: JobStore, bank: voices.VoiceBank, pid: str) -> list[dict]:
    """Where a voice comes from: every meeting speaker or voice note in its voiceprint, plus linked meetings."""
    out, seen = [], set()
    in_print = {s["source"]: s for s in bank.people.get(pid, {}).get("samples", [])}
    linked = {f"meeting:{j}:{n}" for j, n in meetings_of(store, pid)}
    for source in list(in_print) + sorted(linked - set(in_print)):
        if source in seen:
            continue
        seen.add(source)
        smp = in_print.get(source, {})
        row = {"source": source, "in_voiceprint": source in in_print, "confirmed": bool(smp.get("confirmed")),
               "seconds": round(float(smp.get("weight") or 0), 1)}
        if source.startswith(("meeting:", "lines:")):
            kind, job, n = source.split(":")
            meta = store.read(job) or {}
            title = ""
            vpath = store.dir(job) / "vault.json"
            if vpath.exists():
                title = json.loads(vpath.read_text()).get("title", "")
            v = load_voices(store.dir(job)) or {}
            info = v.get("speakers", {}).get(int(n), {})
            place = meta.get("place") or {}
            row.update(kind=kind, job=job, speaker=int(n), title=title, date=meta.get("meeting_start"),
                       score=info.get("score"), seconds=round(float(info.get("seconds") or row["seconds"]), 1),
                       place=place.get("label"), lat=place.get("lat"), lng=place.get("lng"),
                       event=(meta.get("calendar") or {}).get("title"))
        else:
            row.update(kind="voice note", title=source.split(":", 1)[1])
        out.append(row)
    return out


# --------------------------------------------------------------------------- migration to clip voiceprints


def jobs_missing_clips(store: JobStore) -> list[str]:
    out = []
    for d in sorted(store.jobs.iterdir()):
        v = load_voices(d) if d.is_dir() else None
        if v and v["speakers"] and any(not s.get("clips") for s in v["speakers"].values()) and (d / "vault.json").exists():
            out.append(d.name)
    return out


def compute_clips(store: JobStore, job_id: str, embedders, loader=None) -> dict[int, dict] | None:
    """Clip voiceprints for a finished meeting, from its vault audio (slow: run outside the lock)."""
    loader = loader or voices.load_audio
    d = store.dir(job_id)
    placed = json.loads((d / "vault.json").read_text())
    audio = vault.audio_of(placed)
    if audio is None or not audio.exists() or not (d / "scribe.json").exists():
        return None
    turns = meeting_turns(d, load_voices(d))
    return voices.speaker_vectors(loader(audio), turns, embedders)


def store_clips(store: JobStore, job_id: str, vectors: dict[int, dict]) -> None:
    d = store.dir(job_id)
    v = load_voices(d)
    if v is None:
        return
    for n, s in v["speakers"].items():
        if n in vectors:
            s["clips"], s["vector"] = vectors[n]["clips"], vectors[n]["vector"]
        else:
            s["clips"] = s.get("clips") or []  # too little speech for clips; keep its centroid
    save_voices(d, v)


def rebuild(store: JobStore, settings, bank: voices.VoiceBank, write_pdf=render.write_pdf) -> dict:
    """Re-link every meeting speaker with clip-level matching.

    Kept as anchors: the owner's voice notes, samples the user confirmed, and every sample of
    people the user named. Everything else (all anonymous voices and automatic matches) is
    re-derived, oldest meeting first, then consolidated.
    """
    keep: dict[str, str] = {}  # source -> person
    for pid, p in list(bank.people.items()):
        named_by_user = p.get("name") and not p.get("owner")
        kept = [s for s in p["samples"] if named_by_user or s.get("confirmed") or s["source"].startswith("telegram:")]
        p["samples"] = kept
        keep.update({s["source"]: pid for s in kept})
        if not p.get("name") and not p.get("owner"):
            del bank.people[pid]
    bank._matrix.clear()
    jobs = sorted((d for d in store.jobs.iterdir() if d.is_dir() and (d / "voices.json").exists()),
                  key=lambda d: ((store.read(d.name) or {}).get("meeting_start") or "", d.name))
    for d in jobs:
        v = load_voices(d)
        for n, s in sorted(v["speakers"].items()):
            source = f"meeting:{d.name}:{n}"
            if not s.get("vector"):  # a speaker made of corrected lines with too little audio: keeps its person
                continue
            if source in keep and keep[source] in bank.people:
                newp = keep[source]
            else:
                m = bank.match({"vector": s["vector"], "clips": s.get("clips")})
                if m is None:
                    newp = bank.new_person()
                    bank.add_sample(newp, source, s["vector"], s.get("seconds", 1.0), s.get("clips"))
                    s["score"] = None
                else:
                    newp, s["score"] = m.person, m.score
                    if m.learn:
                        bank.add_sample(newp, source, s["vector"], s.get("seconds", 1.0), s.get("clips"))
            if s.get("person") and s["person"] != newp and s["person"] not in bank.people:
                bank.redirects.setdefault(s["person"], newp)
            s["person"] = newp
        save_voices(d, v)
    merges = voices.consolidate(bank)
    remap = dict(bank.merged)
    remap.update(dict(merges))
    bank.merged.clear()
    remap_persons(store, remap)
    bank.version = 2
    counts = meeting_counts(store)
    bank.prune(set(counts))
    bank.save()
    for d in jobs:
        mark_render(store, d.name, True)
    relabel(store, settings, bank, set(), {}, set(), write_pdf)
    people = [p for p in bank.people.values() if p["samples"]]
    return {"meetings": len(jobs), "people": len(people), "owner_meetings": counts.get(voices.OWNER_ID, 0),
            "named": sorted(p["name"] for p in people if p.get("name"))}


# --------------------------------------------------------------------------- who spoke one line


def next_speaker(v: dict, raw: dict) -> int:
    """A speaker number nobody in this meeting uses (for "someone new" / a person not yet in it)."""
    used = set(lines.base_speakers(raw).values()) | set(v.get("speakers", {})) | set(v.get("overrides", {}))
    used |= {int(o["speaker"]) for o in v.get("line_overrides") or []}
    return max(used, default=0) + 1


def keep_lines(d: Path, v: dict | None, same_words: bool) -> None:
    """Before a re-run: remember the user's line corrections with who they named (speaker numbers change)."""
    ovs = (v or {}).get("line_overrides") or []
    if not ovs:
        return
    spk, names = v.get("speakers", {}), v.get("overrides", {})
    kept = [{**o, "person": (spk.get(int(o["speaker"])) or {}).get("person"), "name": names.get(int(o["speaker"]))}
            for o in ovs]
    (d / "lines.keep.json").write_text(json.dumps({"same_words": same_words, "overrides": kept}, ensure_ascii=False))


def restore_lines(d: Path, v: dict, raw: dict, bank: voices.VoiceBank | None) -> None:
    """After a re-run: put the user's line corrections back, on whichever speaker now is that person
    (or a speaker of their own). With a new transcript they follow their time range."""
    p = d / "lines.keep.json"
    if not p.exists():
        return
    kept = json.loads(p.read_text())
    ovs = kept["overrides"] if kept.get("same_words") else lines.remap_by_time(kept["overrides"], raw)
    base = lines.base_speakers(raw)
    v["line_overrides"] = []
    made: dict[str, int] = {}
    for o in ovs:
        pid = bank.resolve_id(o["person"]) if bank is not None and o.get("person") else None
        if bank is not None and pid not in bank.people:
            pid = None
        n = next((k for k, s in sorted(v["speakers"].items()) if pid and s.get("person") == pid), None)
        if n is None:
            tag = pid or (f"name:{o['name']}" if o.get("name") else f"speaker:{o['speaker']}")
            n = made.get(tag)
            if n is None:
                n = made[tag] = next_speaker(v, raw)
                v["speakers"][n] = {"person": pid, "score": None, "seconds": 0.0, "lines": True}
                if not pid and o.get("name"):
                    v["overrides"][n] = o["name"]
        o = {k: x for k, x in o.items() if k not in ("person", "name")}
        v["line_overrides"].append({**o, "speaker": n, "from": base.get(int(o["w0"]), o.get("from"))})
    v["lines_pending"] = True
    mark_silent(v, raw)
    p.unlink()


def line_target(bank: voices.VoiceBank | None, v: dict, raw: dict, target: dict) -> tuple[int, set[str]]:
    """The meeting speaker a line is given to: {"speaker": n} | {"person": voice id | "me"} | {"name": ...}
    | {"new": true}. A person or name not yet speaking in this meeting becomes a speaker of it.
    Returns (speaker, people created - for the registry link). KeyError: unknown speaker/person."""
    spk = v.setdefault("speakers", {})
    if target.get("speaker") is not None:
        n = int(target["speaker"])
        if n not in spk and n not in set(lines.base_speakers(raw).values()) and n not in v.get("overrides", {}):
            raise KeyError(f"speaker {n}")
        return n, set()
    created: set[str] = set()
    name = (target.get("name") or "").strip()
    pid: str | None = None
    if target.get("new"):
        pid = bank.new_person() if bank is not None else None
    elif name and not is_me(bank, name):
        if bank is not None:
            pid = bank.find_by_name(name)
            if pid is None:
                pid = bank.new_person(name)
                created.add(pid)
        else:  # no voice bank: a named speaker of its own
            n = next((k for k, x in v.get("overrides", {}).items() if x.casefold() == name.casefold()), None)
            if n is None:
                n = next_speaker(v, raw)
                spk[n] = {"person": None, "score": None, "seconds": 0.0, "lines": True}
                v.setdefault("overrides", {})[n] = name
            return n, set()
    else:
        if bank is None:
            raise KeyError("voice recognition is off: no people to pick")
        pid = resolve_person(bank, target.get("person") or "me")
    if pid is not None and not target.get("new"):
        mine = [(k, s) for k, s in spk.items() if s.get("person") == pid]
        if mine:
            present = set(lines.base_speakers(raw).values())
            return max(mine, key=lambda x: (x[0] in present, float(x[1].get("seconds") or 0), -x[0]))[0], created
    n = next_speaker(v, raw)
    spk[n] = {"person": pid, "score": None, "seconds": 0.0, "lines": True}
    return n, created


def _line_rows(turns) -> list[dict]:
    return [{"w0": t.w0, "w1": t.w1, "start": round(t.start, 2), "end": round(t.end, 2), "speaker": t.speaker}
            for t in turns]


def mark_silent(v: dict, raw: dict) -> None:
    """Speakers left with no line (all given to someone else): not listed as taking part."""
    present = {t.speaker for t in build_turns(raw, overrides=v.get("line_overrides"))}
    v["silent"] = sorted(n for n in set(v.get("speakers", {})) | set(v.get("overrides", {})) if n not in present)


def drop_unused_line_speakers(v: dict) -> None:
    """A speaker that existed only through corrected lines goes away with its last line."""
    used = {int(o["speaker"]) for o in v.get("line_overrides") or []}
    for n in [n for n, s in v.get("speakers", {}).items() if s.get("lines") and n not in used]:
        del v["speakers"][n]
        v.get("overrides", {}).pop(n, None)


def assign_lines(store: JobStore, settings, bank: voices.VoiceBank | None, job_id: str, spans: list[dict],
                 target: dict, by: str = "user", write_pdf=render.write_pdf) -> dict:
    """The user says who spoke these lines. Stored per line (by word range), the meeting re-rendered.
    Learning from them (and suggestions for similar lines) follows in the background (learn_lines)."""
    d = store.dir(job_id)
    raw = json.loads((d / "scribe.json").read_text())
    v = load_voices(d) or {"speakers": {}, "overrides": {}, "written": {}}
    picked = lines.locate(meeting_turns(d, v, raw), spans)
    n, created = line_target(bank, v, raw, target)
    base = lines.base_speakers(raw)
    keep = [o for o in v.get("line_overrides") or [] if not any(lines.overlaps(o, t.w0, t.w1) for t in picked)]
    now = round(time.time())
    for t in picked:
        keep.append({"w0": t.w0, "w1": t.w1, "start": round(t.start, 2), "end": round(t.end, 2), "speaker": n,
                     "from": base.get(t.w0, t.speaker), "by": by, "at": now})
    v["line_overrides"] = sorted(keep, key=lambda o: int(o["w0"]))
    drop_unused_line_speakers(v)
    mark_silent(v, raw)
    v["lines_pending"] = True
    save_voices(d, v)
    if bank is not None:
        bank.save()
    log.info("meeting %s: %d line(s) -> speaker %d (%s)", job_id, len(picked), n, by)
    relabel_meeting(store, settings, bank, job_id, created, write_pdf)
    return line_result(store, bank, job_id, n, picked)


def unassign_lines(store: JobStore, settings, bank: voices.VoiceBank | None, job_id: str, spans: list[dict],
                   write_pdf=render.write_pdf) -> dict:
    """Undo: these lines go back to whoever Scribe said spoke them (and stop teaching anything)."""
    d = store.dir(job_id)
    raw = json.loads((d / "scribe.json").read_text())
    v = load_voices(d) or {"speakers": {}, "overrides": {}, "written": {}}
    picked = lines.locate(meeting_turns(d, v, raw), spans)
    before = v.get("line_overrides") or []
    v["line_overrides"] = [o for o in before if not any(lines.overlaps(o, t.w0, t.w1) for t in picked)]
    removed = len(before) - len(v["line_overrides"])
    drop_unused_line_speakers(v)
    mark_silent(v, raw)
    v["lines_pending"] = True
    save_voices(d, v)
    log.info("meeting %s: %d line correction(s) undone", job_id, removed)
    relabel_meeting(store, settings, bank, job_id, set(), write_pdf)
    result = line_result(store, bank, job_id, None, picked)
    result["removed"] = removed
    return result


def relabel_meeting(store: JobStore, settings, bank, job_id: str, people: set[str], write_pdf) -> None:
    if bank is not None:
        relabel(store, settings, bank, people, {}, {job_id}, write_pdf)
        return
    mark_render(store, job_id, True)
    rerender(store, job_id, settings, None, write_pdf, force_pdf=True)
    mark_render(store, job_id, False)


def line_result(store: JobStore, bank, job_id: str, n: int | None, picked) -> dict:
    d = store.dir(job_id)
    v = load_voices(d) or {}
    turns = meeting_turns(d, v)
    keys = {(t.w0, t.w1) for t in picked}
    spans = [(t.start, t.end) for t in picked]
    now = [t for t in turns if (t.w0, t.w1) in keys or any(s - 0.01 <= t.start and t.end <= e + 0.01 for s, e in spans)]
    out = {"lines": _line_rows(now)}
    if n is not None:
        info = v.get("speakers", {}).get(n, {})
        pid = info.get("person")
        name = (bank.name(pid) if bank is not None and pid else None) or v.get("overrides", {}).get(n)
        out.update(speaker=n, person=pid, name=name,
                   label=name or (bank.anon_label(pid) if bank is not None and pid else f"Speaker {n}"))
    return out


def learn_lines(store: JobStore, settings, bank: voices.VoiceBank | None, embedders: dict, job_id: str,
                loader=None, write_pdf=render.write_pdf) -> dict:
    """Background part of a line correction (slow: audio and models; the lock is held only to write).

    1. embed the labelled lines and the other lines of the speakers they came from (cached per meeting);
    2. the bank learns: confirmed samples / counter-examples from labelled lines (lines.apply_learning);
    3. suggestions: other lines that clearly sound like someone the user labelled (lines.suggest)."""
    d = store.dir(job_id)
    vpath = d / "vault.json"
    v = load_voices(d)
    if v is None or not vpath.exists():
        return {}
    audio = vault.audio_of(json.loads(vpath.read_text()))  # None: a live transcript, nothing to embed
    has_audio = audio is not None and audio.exists()
    raw = json.loads((d / "scribe.json").read_text())
    turns = meeting_turns(d, v, raw)
    ovs = v.get("line_overrides") or []
    sources = {int(o.get("from") or 0) for o in ovs if o.get("by", "user") == "user"}
    wanted = [t for t in turns if t.by == "user" or (t.by is None and t.speaker in sources)]
    emb = {}
    if embedders and has_audio:
        emb = lines.embed_lines(d, audio, [(t.w0, t.w1, t.start, t.end) for t in wanted], embedders, loader)
    emb = {**lines.load_cache(d), **emb}
    # Scribe speakers that lost lines: their voiceprint again, without the other people's lines
    reprint: dict[int, tuple[list[str], dict | None]] = {}
    for n, info in v.get("speakers", {}).items():
        away = lines.moved_away(v, n)
        if info.get("vector") and not info.get("lines") and away != (info.get("lines_out") or []) \
                and embedders and has_audio:
            reprint[n] = (away, lines.speaker_print(audio, turns, n, embedders, loader))
    with VOICE_LOCK:
        v = load_voices(d) or v
        if [(o["w0"], o["w1"], o["speaker"], o.get("by")) for o in v.get("line_overrides") or []] != \
                [(o["w0"], o["w1"], o["speaker"], o.get("by")) for o in ovs]:
            return {"stale": True}  # corrected again meanwhile: that request queued another run
        changed: set[str] = set()
        if bank is not None:
            samples, negatives = lines.learning_plan(job_id, v, emb)
            changed = lines.apply_learning(bank, job_id, samples, negatives)
            for n, (away, fresh) in reprint.items():
                info = v.get("speakers", {}).get(n)
                if info is None:
                    continue
                info["lines_out"] = away
                if fresh is None:
                    continue
                info.update(fresh)
                src = f"meeting:{job_id}:{n}"
                for pid, p in bank.people.items():
                    for smp in p["samples"]:
                        if smp["source"] == src:
                            smp.update(vector=fresh["vector"], clips=fresh["clips"], weight=fresh["seconds"])
                            bank._matrix.pop(pid, None)
                            changed.add(pid)
            for n, s in v.get("speakers", {}).items():  # a speaker made of lines gets their voiceprint
                src = lines.source(job_id, n)
                if s.get("lines") and src in samples:
                    clips = samples[src][1]
                    s.update(vector=lines.mean_of(clips), clips=clips, seconds=samples[src][2])
        v["line_suggestions"] = lines.suggest(bank, job_id, v, meeting_turns(d, v, raw), emb)
        v["lines_pending"] = False
        save_voices(d, v)
        if bank is not None:
            bank.save()
            if changed or bank.cleaned:
                relabel(store, settings, bank, set(), {}, {job_id}, write_pdf)
    log.info("meeting %s: lines learned (%d people changed), %d suggestion(s)", job_id, len(changed),
             len(v["line_suggestions"].get("items", [])))
    return {"changed": sorted(changed), "suggestions": v["line_suggestions"]}


def dismiss_suggestion(store: JobStore, job_id: str, n: int) -> dict:
    """"Not now" on a suggestion: those lines are not offered for that speaker again."""
    d = store.dir(job_id)
    v = load_voices(d) or {}
    sug = v.get("line_suggestions") or {}
    items = sug.get("items") or []
    hit = next((x for x in items if int(x["speaker"]) == n), None)
    if hit is None:
        raise KeyError(f"suggestion {n}")
    v["line_dismissed"] = sorted(set(v.get("line_dismissed") or [])
                                 | {f"{x['w0']}-{x['w1']}:{n}" for x in hit["lines"]})
    sug["items"] = [x for x in items if x is not hit]
    v["line_suggestions"] = sug
    save_voices(d, v)
    return sug
