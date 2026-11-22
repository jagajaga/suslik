#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Append a note to the user's Obsidian vault for the OpenClaw `capture` skill.

Phase 2 auto-capture: the agent calls this to persist a worthy idea / task /
fact / reflection into a dated Daily note. The vault is bind-mounted into the
gateway container at $VAULT_DIR (default /vault) and syncs to the user's devices
via Obsidian LiveSync. Standard library only.

Scope-safe: the category is sanitized to a single path segment so a note can
never be written outside the vault. Failures soft-fail (clear stderr message,
non-zero exit) rather than crashing the agent turn.
"""

import argparse
import os
import re
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_VAULT = "/vault"
DEFAULT_CATEGORY = "Daily"
_CATEGORY_ALLOWED = re.compile(r"[^\w _-]+", re.UNICODE)


def sanitize_category(category: str | None) -> str:
    """Reduce a category to a single safe path segment (no slashes, no ``..``).

    Empty / invalid input falls back to ``Daily`` so a note is never written
    outside the vault.
    """
    if not category:
        return DEFAULT_CATEGORY
    cleaned = _CATEGORY_ALLOWED.sub("", category).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned or DEFAULT_CATEGORY


def note_path(vault_dir: str, now: datetime, category: str = DEFAULT_CATEGORY) -> Path:
    """Return the dated markdown note path: ``<vault>/<category>/<YYYY-MM-DD>.md``."""
    return Path(vault_dir) / sanitize_category(category) / f"{now:%Y-%m-%d}.md"


def format_bullet(
    text: str,
    now: datetime,
    source: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """Render a single-line timestamped bullet for the daily note."""
    one_line = " ".join(text.split())
    parts = [f"- {now:%H:%M} — {one_line}"]
    if tags:
        parts.append(" " + " ".join(f"#{t.lstrip('#')}" for t in tags if t))
    if source:
        parts.append(f" _(via {source})_")
    return "".join(parts)


def append_note(
    text: str,
    *,
    vault_dir: str,
    now: datetime,
    category: str = DEFAULT_CATEGORY,
    source: str | None = None,
    tags: list[str] | None = None,
) -> Path:
    """Append a bullet to the dated note, creating the dir + header on first write."""
    path = note_path(vault_dir, now, category)
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not path.exists()
    with open(path, "a", encoding="utf-8") as fh:
        if is_new:
            fh.write(f"# {now:%Y-%m-%d}\n\n")
        fh.write(format_bullet(text, now, source=source, tags=tags) + "\n")
    return path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="capture",
        description="Append a note to the user's Obsidian vault (dated Daily note).",
    )
    parser.add_argument("--text", required=True, help="The note content to save.")
    parser.add_argument("--category", default=DEFAULT_CATEGORY, help="Vault subfolder (default: Daily).")
    parser.add_argument("--source", default=None, help="Origin, e.g. telegram / voice.")
    parser.add_argument("--tag", action="append", default=[], help="Tag (repeatable).")
    return parser


def main(argv: list[str] | None = None, env: dict | None = None, now: datetime | None = None) -> int:
    env = os.environ if env is None else env
    now = now or datetime.now()
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # missing --text / -h -> deterministic, no traceback
        return int(exc.code) if exc.code is not None else 2

    vault_dir = env.get("VAULT_DIR") or DEFAULT_VAULT
    try:
        path = append_note(
            args.text, vault_dir=vault_dir, now=now,
            category=args.category, source=args.source, tags=args.tag,
        )
    except Exception as exc:  # noqa: BLE001 — soft-fail any I/O error
        print(f"⚠️ capture failed: could not write to the vault: {exc}", file=sys.stderr)
        return 1

    try:
        rel = path.relative_to(Path(vault_dir))
    except ValueError:
        rel = path
    print(f"📝 saved to {rel}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
