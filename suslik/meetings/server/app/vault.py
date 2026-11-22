# SPDX-License-Identifier: AGPL-3.0-only
"""Place a finished meeting into the Obsidian vault: Real Meetings/<date>/."""

from __future__ import annotations

import os
import re
import shutil
from datetime import datetime
from pathlib import Path

_BAD = re.compile(r'[\\/:*?"<>|#^\[\]\x00-\x1f]')


def safe_title(title: str, limit: int = 80) -> str:
    cleaned = " ".join(_BAD.sub(" ", title).split()).strip(" .")
    return (cleaned[:limit].rstrip(" .") or "Meeting")


# Whole file names stay within NAME_BYTES (filesystems allow 255 bytes, and Cyrillic takes two bytes a
# letter): the stem leaves room for the longest extension and unique_base's " (99)".
NAME_BYTES = 200
STEM_BYTES = NAME_BYTES - len(".opus") - len(" (99)")


def _fit(text: str, limit: int) -> str:
    """The longest prefix of text within limit UTF-8 bytes, never cutting a letter in half."""
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore").rstrip(" .,—")


def base_name(start: datetime, title: str, others: list[str] | None = None) -> str:
    """"HH-MM Title — Sasha, Petr": the known participants other than the owner. Too many to fit
    (STEM_BYTES): as many as fit in order, then "+N" for the rest ("— Том, Иван Новак +6")."""
    head = _fit(f"{start:%H-%M} {safe_title(title)}", STEM_BYTES)
    people = list(dict.fromkeys(safe_title(o, 40) for o in (others or []) if o.strip()))
    for k in range(len(people), 0, -1):
        rest = f" +{len(people) - k}" if k < len(people) else ""
        stem = f"{head} — {', '.join(people[:k])}{rest}"
        if len(stem.encode("utf-8")) <= STEM_BYTES:
            return stem.rstrip(" .,")
    if people and len(f"{head} — +{len(people)}".encode("utf-8")) <= STEM_BYTES:
        return f"{head} — +{len(people)}"
    return head


def audio_of(placed: dict | None) -> Path | None:
    """The meeting's audio in the vault; None for a meeting that never had any (a live transcript)."""
    audio = (placed or {}).get("audio")
    return Path(audio) if audio else None


def unique_base(folder: Path, stem: str, audio_ext: str, current: str | None = None) -> str:
    base, n = stem, 2
    while base != current and any((folder / f"{base}{ext}").exists() for ext in (".md", ".pdf", audio_ext) if ext):
        base = f"{stem} ({n})"
        n += 1
    return base


def meeting_base(meetings_dir: Path, start: datetime, title: str, audio_ext: str,
                 others: list[str] | None = None) -> tuple[Path, str]:
    """Return (folder, unique base name) for this meeting's files."""
    folder = meetings_dir / f"{start:%Y-%m-%d}"
    return folder, unique_base(folder, base_name(start, title, others), audio_ext)


def rename(placed: dict, new_base: str, audio_ext: str, new_folder: Path | None = None) -> dict:
    """Rename (and optionally move) a meeting's files (note, PDF, and the audio when it has one) and fix the
    note's links to them."""
    folder = Path(new_folder or placed["folder"])
    folder.mkdir(parents=True, exist_ok=True)
    old_note, old_audio, old_pdf = Path(placed["note"]), audio_of(placed), Path(placed["pdf"])
    new = {"pdf": folder / f"{new_base}.pdf", "note": folder / f"{new_base}.md"}
    text = old_note.read_text(encoding="utf-8")
    if old_audio is not None:
        new["audio"] = folder / f"{new_base}{audio_ext}"
        text = text.replace(f"[[{old_audio.name}]]", f"[[{new['audio'].name}]]")
        os.replace(old_audio, new["audio"])
    text = text.replace(f"[[{old_pdf.name}]]", f"[[{new['pdf'].name}]]")
    os.replace(old_pdf, new["pdf"])
    _atomic_write_bytes(new["note"], text.encode("utf-8"))
    if old_note != new["note"]:
        old_note.unlink(missing_ok=True)
    old_folder = old_note.parent
    if old_folder != folder and old_folder.is_dir() and not any(old_folder.iterdir()):
        old_folder.rmdir()  # don't leave an empty date folder behind
    return {**placed, "folder": str(folder), **{k: str(v) for k, v in new.items()}}


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    tmp = dest.with_name(f".{dest.name}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)


def place(folder: Path, base: str, *, audio_src: Path | None, audio_ext: str, note: str, pdf_src: Path) -> dict:
    """Write a meeting's files. audio_src None: a meeting without audio (live transcript): note and PDF only,
    and "audio" is None in the result."""
    folder.mkdir(parents=True, exist_ok=True)
    audio_dest = folder / f"{base}{audio_ext}" if audio_src is not None else None
    pdf_dest = folder / f"{base}.pdf"
    note_dest = folder / f"{base}.md"
    if audio_dest is not None:
        tmp = audio_dest.with_name(f".{audio_dest.name}.tmp")
        shutil.copyfile(audio_src, tmp)
        os.replace(tmp, audio_dest)
    _atomic_write_bytes(pdf_dest, pdf_src.read_bytes())
    # Note last: once it exists, everything it links to is already there.
    _atomic_write_bytes(note_dest, note.encode("utf-8"))
    return {"folder": str(folder), "audio": str(audio_dest) if audio_dest is not None else None, "pdf": str(pdf_dest),
            "note": str(note_dest)}
