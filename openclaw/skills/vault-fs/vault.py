#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Vault file operations for the OpenClaw `vault-fs` skill (Phase 2b file-agent).

Lets the agent read/organize the user's Obsidian vault (list, read, write,
append, move, mkdir) for tasks like "reorganize my Travel Notes". Standard
library only.

CONFINEMENT: every path goes through ``safe_join``, which resolves it (following
symlinks) and rejects anything that escapes ``$VAULT_DIR`` (default /vault) —
``..``, absolute paths, and symlink escapes. So the file-agent cannot touch the
gateway's own config/state or the host. Writes and moves refuse to clobber an
existing file unless ``--force`` is given. Errors soft-fail (clear stderr
message, non-zero exit) rather than crashing the agent turn.
"""

import argparse
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import unquote

DEFAULT_VAULT = "/vault"

_ISO_DATE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_URL = re.compile(r"https?://\S+")
_SNIPPET_MAX = 200  # cap each shown line so a match block stays readable
_GREP_PER_FILE = 30  # grep -m cap: bound output per file for common terms
_MAX_FILES_CAP = 100  # hard ceiling on files returned, regardless of --max
_SEARCH_TIMEOUT = 30  # seconds; bounds both grep and the Python fallback scan


class VaultPathError(Exception):
    """Raised when a requested path would escape the vault."""


class VaultExistsError(Exception):
    """Raised when a write/move would clobber an existing file without --force."""


def safe_join(vault_dir: str, relpath: str | None) -> Path:
    """Resolve ``relpath`` under the vault, rejecting any escape."""
    base = Path(vault_dir).resolve()
    target = (base / (relpath or "")).resolve()
    if target != base and base not in target.parents:
        raise VaultPathError(f"path escapes the vault: {relpath!r}")
    return target


def op_list(vault_dir: str, relpath: str = "") -> list[str]:
    target = safe_join(vault_dir, relpath)
    if not target.is_dir():
        raise NotADirectoryError(f"not a directory: {relpath!r}")
    out = []
    for child in sorted(target.iterdir(), key=lambda p: p.name.lower()):
        out.append(child.name + "/" if child.is_dir() else child.name)
    return out


def op_read(vault_dir: str, relpath: str) -> str:
    target = safe_join(vault_dir, relpath)
    if not target.is_file():
        raise FileNotFoundError(f"not found: {relpath!r}")
    return target.read_text(encoding="utf-8")


def op_write(vault_dir: str, relpath: str, content: str, force: bool = False) -> Path:
    target = safe_join(vault_dir, relpath)
    if target.exists() and not force:
        raise VaultExistsError(f"{relpath!r} exists; pass --force to overwrite")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def op_append(vault_dir: str, relpath: str, content: str) -> Path:
    target = safe_join(vault_dir, relpath)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a", encoding="utf-8") as fh:
        fh.write(content)
    return target


def op_move(vault_dir: str, src: str, dst: str, force: bool = False) -> Path:
    src_path = safe_join(vault_dir, src)
    dst_path = safe_join(vault_dir, dst)
    if not src_path.exists():
        raise FileNotFoundError(f"not found: {src!r}")
    if dst_path.exists() and not force:
        raise VaultExistsError(f"{dst!r} exists; pass --force to overwrite")
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src_path), str(dst_path))
    return dst_path


def op_mkdir(vault_dir: str, relpath: str) -> Path:
    target = safe_join(vault_dir, relpath)
    target.mkdir(parents=True, exist_ok=True)
    return target


def _grep_matches(base: Path, terms: list[str], timeout: int = _SEARCH_TIMEOUT) -> list[tuple[str, int, str]]:
    """Full-text match over ``*.md`` under ``base`` → list of (abspath, lineno, text).

    Uses grep when present (fast over a large vault), else a pure-Python walk.
    Terms are literal (``-F``), case-insensitive (``-i``), OR-matched, and passed
    as ``-e <term>`` so — once argparse admits it — a term beginning with ``-``
    is consumed as a pattern, never a flag (injection-safe: argv only, never a
    shell). ``-Z`` NUL-delimits the filename so a note whose PATH contains ``:``
    still parses. Output is captured as BYTES and decoded with
    ``errors="replace"``, so a single malformed-UTF-8 note can't crash the whole
    search (the earlier ``text=True`` decode could). Returns [] on no matches.
    """
    grep = shutil.which("grep")
    if grep:
        cmd = [grep, "-r", "-i", "-n", "-I", "-F", "-Z", f"-m{_GREP_PER_FILE}", "--include=*.md"]
        for t in terms:
            cmd += ["-e", t]
        cmd.append(str(base))
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
            if proc.returncode in (0, 1):  # 0 = matches, 1 = none; >1 = real error → fall back
                out: list[tuple[str, int, str]] = []
                for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
                    # grep -nZ format per match: "PATH\0LINENO:TEXT"
                    path, sep, rest = line.partition("\0")
                    lineno, sep2, text = rest.partition(":")
                    if not (sep and sep2 and lineno.isdigit()):
                        continue
                    out.append((path, int(lineno), text))
                return out
        except (subprocess.TimeoutExpired, OSError):
            pass  # fall through to the Python scanner
    return _python_matches(base, terms, timeout)


def _python_matches(base: Path, terms: list[str], timeout: int = _SEARCH_TIMEOUT) -> list[tuple[str, int, str]]:
    """Stdlib fallback for ``_grep_matches`` (no grep, or grep timed out).

    Self-bounded by a wall-clock ``deadline`` so a huge vault can't hang the
    turn, and reads with ``errors="replace"`` so malformed notes never crash it.
    """
    lowered = [t.lower() for t in terms]
    out: list[tuple[str, int, str]] = []
    deadline = time.monotonic() + timeout
    for path in base.rglob("*.md"):
        if time.monotonic() > deadline:
            break
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        hits = 0
        for i, line in enumerate(text.splitlines(), 1):
            low = line.lower()
            if any(t in low for t in lowered):
                out.append((str(path), i, line))
                hits += 1
                if hits >= _GREP_PER_FILE:
                    break
    return out


def _relpath(abspath: str, vault_root: Path) -> str:
    try:
        return str(Path(abspath).resolve().relative_to(vault_root))
    except (ValueError, OSError):
        return abspath


def op_search(
    vault_dir: str,
    terms: list[str],
    source: str | None = None,
    max_files: int = 20,
    per_file: int = 5,
) -> tuple[list[tuple[str, dict]], Path, int]:
    """Rank vault files by full-text relevance to ``terms``.

    Ranking: files matching MORE distinct terms first (cross-cutting hits win),
    then more total matches. Confined to the vault (or a ``source`` subdir).
    Returns (ranked[:max_files], vault_root, total_files_matched).
    """
    if not terms:
        raise ValueError("search requires at least one term")
    # Clamp so a large --max can't build an unbounded result set over the whole vault.
    max_files = max(1, min(max_files, _MAX_FILES_CAP))
    per_file = max(1, min(per_file, _GREP_PER_FILE))
    base = safe_join(vault_dir, source or "")
    if not base.exists():
        raise FileNotFoundError(f"not found: {source!r}")
    vault_root = Path(vault_dir).resolve()
    lowered = [t.lower() for t in terms]

    by_file: dict[str, dict] = {}
    for path, lineno, text in _grep_matches(base, terms):
        rec = by_file.setdefault(path, {"lines": [], "terms": set(), "count": 0})
        rec["count"] += 1
        low = text.lower()
        for t in lowered:
            if t in low:
                rec["terms"].add(t)
        if len(rec["lines"]) < per_file:
            rec["lines"].append((lineno, text))

    ranked = sorted(
        by_file.items(),
        key=lambda kv: (-len(kv[1]["terms"]), -kv[1]["count"], kv[0]),
    )
    return ranked[:max_files], vault_root, len(by_file)


def _clean_snippet(text: str, lowered: list[str]) -> str:
    """Collapse URLs to [url] — EXCEPT a URL that itself carries a matched term.

    A blanket substitution destroys real evidence: the only line linking a trip to its destination
    shop was a bare Google Maps URL, so `[url]` erased the address before it could be read. Keep a
    term-bearing URL, percent-decoded (`Musterh%C3%B6he` → `Musterhöhe`); collapse the rest.
    """
    def _sub(m: re.Match) -> str:
        raw = m.group(0)
        try:
            decoded = unquote(raw)
        except Exception:
            decoded = raw
        return decoded if any(t in decoded.casefold() for t in lowered) else "[url]"

    return _URL.sub(_sub, text)


def _format_search(ranked: list[tuple[str, dict]], vault_root: Path, total: int, terms: list[str]) -> str:
    if not ranked:
        return f"🔎 no vault matches for: {', '.join(terms)}"
    lowered = [t.casefold() for t in terms]
    out = [f"🔎 {total} file(s) matched [{', '.join(terms)}]; top {len(ranked)} by relevance:"]
    for path, rec in ranked:
        rel = _relpath(path, vault_root)
        dates = sorted({d for _ln, tx in rec["lines"] for d in _ISO_DATE.findall(tx)})
        datestr = f" · latest {dates[-1]}" if dates else ""
        out.append(f"\n▸ {rel}{datestr} · matched: {' '.join(sorted(rec['terms']))}")
        for lineno, text in rec["lines"]:
            snippet = _clean_snippet(text, lowered).strip()
            if len(snippet) > _SNIPPET_MAX:
                snippet = snippet[:_SNIPPET_MAX] + "…"
            out.append(f"    {lineno}: {snippet}")
    return "\n".join(out)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vault-fs", description="Vault file operations (confined to the vault).")
    sub = parser.add_subparsers(dest="op", required=True)

    p_list = sub.add_parser("list", help="List entries under a vault path.")
    p_list.add_argument("path", nargs="?", default="")

    p_read = sub.add_parser("read", help="Print a vault file.")
    p_read.add_argument("path")

    p_write = sub.add_parser("write", help="Create/overwrite a vault file.")
    p_write.add_argument("path")
    p_write.add_argument("--content", default=None, help="Content (else read from stdin).")
    p_write.add_argument("--force", action="store_true", help="Allow overwriting an existing file.")

    p_append = sub.add_parser("append", help="Append to a vault file.")
    p_append.add_argument("path")
    p_append.add_argument("--content", default=None)

    p_move = sub.add_parser("move", help="Move/rename within the vault.")
    p_move.add_argument("src")
    p_move.add_argument("dst")
    p_move.add_argument("--force", action="store_true")

    p_mkdir = sub.add_parser("mkdir", help="Create a directory in the vault.")
    p_mkdir.add_argument("path")

    p_search = sub.add_parser("search", help="Full-text search across the vault (case-insensitive, OR-matched).")
    p_search.add_argument("terms", nargs="+", help="One or more literal terms; a file matching more of them ranks higher.")
    p_search.add_argument("--source", default=None, help="Limit to a subdir, e.g. Gmail, Telegram, WhatsApp.")
    p_search.add_argument("--max", type=int, default=20, dest="max_files", help="Max files to report (default 20).")
    p_search.add_argument("--per-file", type=int, default=5, dest="per_file", help="Max snippet lines per file (default 5).")
    return parser


def main(argv: list[str] | None = None, env: dict | None = None) -> int:
    import os

    env = os.environ if env is None else env
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2

    vault_dir = env.get("VAULT_DIR") or DEFAULT_VAULT

    def _content(a: argparse.Namespace) -> str:
        return a.content if a.content is not None else sys.stdin.read()

    try:
        if args.op == "list":
            print("\n".join(op_list(vault_dir, args.path)))
        elif args.op == "read":
            sys.stdout.write(op_read(vault_dir, args.path))
        elif args.op == "write":
            p = op_write(vault_dir, args.path, _content(args), force=args.force)
            print(f"✏️ wrote {p.relative_to(Path(vault_dir).resolve())}")
        elif args.op == "append":
            p = op_append(vault_dir, args.path, _content(args))
            print(f"✏️ appended {p.relative_to(Path(vault_dir).resolve())}")
        elif args.op == "move":
            p = op_move(vault_dir, args.src, args.dst, force=args.force)
            print(f"📂 moved to {p.relative_to(Path(vault_dir).resolve())}")
        elif args.op == "mkdir":
            p = op_mkdir(vault_dir, args.path)
            print(f"📁 created {p.relative_to(Path(vault_dir).resolve())}/")
        elif args.op == "search":
            ranked, vault_root, total = op_search(
                vault_dir, args.terms, source=args.source, max_files=args.max_files, per_file=args.per_file
            )
            print(_format_search(ranked, vault_root, total, args.terms))
    except VaultPathError as exc:
        print(f"⚠️ vault-fs: refused — {exc}", file=sys.stderr)
        return 2
    except VaultExistsError as exc:
        print(f"⚠️ vault-fs: {exc}", file=sys.stderr)
        return 1
    except FileNotFoundError as exc:
        print(f"⚠️ vault-fs: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 — soft-fail any I/O error
        print(f"⚠️ vault-fs failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
