# SPDX-License-Identifier: AGPL-3.0-only
"""Obsidian note (Markdown) and PDF (HTML -> WeasyPrint) renderings of a meeting."""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import datetime

from .transcript import Turn, duration_label, hms, render_markdown, speaker_label

SPEAKERS_HEADING = "\n## Speakers\n"


@dataclass
class Meeting:
    start: datetime
    duration_s: float
    source_file: str
    audio_name: str
    pdf_name: str
    summary: dict
    turns: list[Turn]
    language: str
    meeting_id: str = ""
    names: dict[int, str] = field(default_factory=dict)       # recognised / confirmed names
    voice_info: dict[int, str] = field(default_factory=dict)  # e.g. "voice match 75%", "unknown voice #7, in 3 meetings"
    place: str = ""
    event: dict | None = None  # matching calendar event: title, start, end, location, attendees[{name, email}]
    source: str = ""           # "live": transcribed on the owner's Mac, no audio (audio_name is then "")

    @property
    def invited(self) -> list[str]:
        return [a["name"] for a in (self.event or {}).get("attendees", [])]

    @property
    def speakers(self) -> list[int]:
        return sorted({t.speaker for t in self.turns})

    @property
    def speaker_total(self) -> int:
        return len(self.speakers)

    @property
    def summary_speakers(self) -> dict[int, dict]:
        return {int(sp.get("speaker", 0)): sp for sp in self.summary.get("speakers", []) if isinstance(sp, dict)}

    @property
    def guesses(self) -> dict[int, str]:
        """The summarizer's name guesses, for speakers the voice bank did not recognise."""
        return {n: sp["name"] for n, sp in self.summary_speakers.items() if sp.get("name") and not self.names.get(n)}

    def label(self, n: int) -> str:
        return speaker_label(n, self.names, self.guesses)

    def participants(self) -> list[str]:
        return [self.label(n) for n in self.speakers]


def _yaml_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def speaker_lines(m: Meeting) -> list[str]:
    out = []
    by_n = m.summary_speakers
    for n in m.speakers:
        sp = by_n.get(n, {})
        info = f", {m.voice_info[n]}" if m.voice_info.get(n) else ""
        if m.names.get(n):
            line = f"- **{m.names[n]}** (Speaker {n}{info})"
        else:
            line = f"- **Speaker {n}**" + (f" ({m.voice_info[n]})" if m.voice_info.get(n) else "")
            if sp.get("name"):
                line += f" - maybe {sp['name']}"
        if sp.get("role"):
            line += f": {sp['role']}"
        if sp.get("evidence") and not m.names.get(n):
            line += f" _(evidence: {sp['evidence']})_"
        out.append(line)
    return out


def generated_tail(m: Meeting) -> str:
    """Speakers + Transcript sections; re-rendered whenever speaker names change."""
    return "\n".join([
        SPEAKERS_HEADING.strip("\n"),
        "",
        "_Name a voice by filling `speaker_N` in this note's properties - future meetings will recognise it._",
        "",
        *speaker_lines(m),
        "",
        "## Transcript",
        "",
        render_markdown(m.turns, m.names, m.guesses),
        "",
    ])


def front_matter(m: Meeting) -> list[str]:
    s = m.summary
    out = [
        "---",
        f"date: {m.start:%Y-%m-%d}",
        f'time: "{m.start:%H:%M}"',
        f'duration: "{duration_label(m.duration_s)}"',
        f"speakers: {m.speaker_total}",
        f"language: {s.get('language') or m.language}",
        f"source_file: {_yaml_str(m.source_file)}",
    ]
    if m.place:
        out.append(f"place: {_yaml_str(m.place)}")
    if m.event:
        out.append(f"event: {_yaml_str(m.event.get('title', ''))}")
        out.append("invited: [" + ", ".join(_yaml_str(n) for n in m.invited) + "]")
    if m.meeting_id:
        out.append(f"meeting_id: {m.meeting_id}")
    if m.source == "live":
        out.append("source: live")
    for n in m.speakers:
        out.append(f"speaker_{n}: {_yaml_str(m.names.get(n, ''))}")
    out += ["tags: [meeting]", "---"]
    return out


def note_markdown(m: Meeting) -> str:
    s = m.summary
    out = front_matter(m) + [
        "",
        f"# {s.get('title') or 'Meeting'}",
        "",
        *([f"![[{m.audio_name}]]", ""] if m.audio_name else []),  # a live transcript has no audio
        f"PDF: [[{m.pdf_name}]]",
        "",
    ]
    if m.event:
        out += [f"📅 **{m.event.get('title', '')}**" + (f" · invited: {', '.join(m.invited)}" if m.invited else ""), ""]
    out += [
        "## Summary",
        "",
        s.get("description", ""),
    ]
    if s.get("key_points"):
        out += ["", "## Key points", ""] + [f"- {p}" for p in s["key_points"]]
    if s.get("decisions"):
        out += ["", "## Decisions", ""] + [f"- {d}" for d in s["decisions"]]
    if s.get("action_items"):
        out += ["", "## Action items", ""]
        for a in s["action_items"]:
            extra = ", ".join(x for x in (a.get("owner", ""), a.get("due", "")) if x)
            out.append(f"- [ ] {a.get('task', '')}" + (f" ({extra})" if extra else ""))
    out += [""]
    return "\n".join(out) + generated_tail(m)


def replace_generated_tail(note: str, m: Meeting) -> str:
    """Swap the Speakers/Transcript sections of an existing note, keeping everything above untouched."""
    idx = note.find(SPEAKERS_HEADING)
    head = note[: idx + 1] if idx >= 0 else note.rstrip("\n") + "\n\n"
    return head + generated_tail(m)


_CSS = """
@page { size: A4; margin: 18mm 16mm; @bottom-right { content: counter(page) " / " counter(pages); font-size: 8pt; color: #777; } }
body { font-family: "Noto Sans", "DejaVu Sans", sans-serif; font-size: 10pt; line-height: 1.45; color: #111; }
h1 { font-size: 18pt; margin: 0 0 4pt; }
h2 { font-size: 12.5pt; margin: 16pt 0 6pt; border-bottom: 1px solid #ddd; padding-bottom: 2pt; }
.meta { color: #555; margin-bottom: 10pt; }
ul { margin: 0; padding-left: 16pt; }
li { margin: 2pt 0; }
.turn { margin: 0 0 6pt; }
.ts { color: #888; font-size: 8.5pt; font-family: "DejaVu Sans Mono", monospace; }
.sp { font-weight: bold; }
.sp1 { color: #1f5fbf; } .sp2 { color: #b5462b; } .sp3 { color: #2b8a3e; } .sp4 { color: #8a2be2; }
.sp5 { color: #b8860b; } .sp6 { color: #00838f; }
"""


def pdf_html(m: Meeting) -> str:
    e = html.escape
    s = m.summary
    parts = [
        f"<html><head><meta charset='utf-8'><style>{_CSS}</style></head><body>",
        f"<h1>{e(s.get('title') or 'Meeting')}</h1>",
        f"<div class='meta'>{m.start:%Y-%m-%d %H:%M} &middot; {duration_label(m.duration_s)}"
        f" &middot; {e(', '.join(m.participants()))}{' &middot; ' + e(m.place) if m.place else ''} &middot; {e(m.source_file)}</div>",
        (f"<div class='meta'>📅 {e(m.event.get('title', ''))}" + (f" &middot; invited: {e(', '.join(m.invited))}" if m.invited else "")
         + "</div>") if m.event else "",
        "<h2>Summary</h2>",
        f"<p>{e(s.get('description', ''))}</p>",
    ]

    def bullets(title: str, items: list[str]):
        if items:
            parts.append(f"<h2>{title}</h2><ul>" + "".join(f"<li>{e(i)}</li>" for i in items) + "</ul>")

    bullets("Key points", s.get("key_points", []))
    bullets("Decisions", s.get("decisions", []))
    actions = []
    for a in s.get("action_items", []):
        extra = ", ".join(x for x in (a.get("owner", ""), a.get("due", "")) if x)
        actions.append(a.get("task", "") + (f" ({extra})" if extra else ""))
    bullets("Action items", actions)
    bullets("Speakers", [line[2:].replace("**", "") for line in speaker_lines(m)])
    parts.append("<h2>Transcript</h2>")
    for t in m.turns:
        cls = f"sp{(t.speaker - 1) % 6 + 1}"
        parts.append(
            f"<p class='turn'><span class='ts'>{hms(t.start)}</span> "
            f"<span class='sp {cls}'>{e(m.label(t.speaker))}:</span> {e(t.text)}</p>"
        )
    parts.append("</body></html>")
    return "".join(parts)


def write_pdf(m: Meeting, dest) -> None:
    from weasyprint import HTML  # heavy import; keep it out of module import time

    HTML(string=pdf_html(m)).write_pdf(str(dest))


def telegram_caption(m: Meeting) -> str:
    s = m.summary
    head = (f"{s.get('title') or 'Meeting'}\n{m.start:%Y-%m-%d %H:%M} · {duration_label(m.duration_s)}"
            f"\n🗣 {', '.join(m.participants())}" + (f"\n📍 {m.place}" if m.place else "")
            + (f"\n📅 {m.event.get('title', '')}" if m.event else ""))
    caption = f"{head}\n\n{s.get('description', '')}"
    return caption if len(caption) <= 1024 else caption[:1020] + "..."
