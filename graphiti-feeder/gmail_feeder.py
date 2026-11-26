#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Gmail vault → Graphiti feeder.

Ingests per-correspondent Gmail notes from the Obsidian vault into Graphiti in
per-correspondent grounded namespaces (``gmail_<sanitized-email>``), mirroring
the Telegram feeder's grounding + per-chat namespace pattern.

SOURCE: ``$GMAIL_VAULT/<account>/<Person>/<Person> (YYYY).md``
        (exclude ``Threads/`` and dirs whose name contains ``_filtered``).

Frontmatter (YAML) carried by each note:
  tags: [gmail]
  account: <account-email>           # e.g. user@example.com
  email: <correspondent-email>       # stable unique key
  aliases: ["<canonical>", "<email>"]

Grounding:
  - Self (account owner, FEEDER_SELF_NAME) → ``<self_name> (#me)``
  - Correspondent → ``<canonical> (#<email>)``
  - Unknown senders: unchanged

Reuses from feeder.py: parse_messages, build_episodes, GraphitiCoreSink,
load_state, save_state, _make_sink, SELF_NAME.

CLI: ``--accounts a,b,c`` (default all present), ``--dry-run``,
     ``--max-episodes N``, ``--all-accounts``, ``--suggest-matches``.
State file: $GMAIL_STATE_FILE (default /state/gmail-feeder-state.json).
"""

from __future__ import annotations

import argparse
import dataclasses as _dc
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# Make feeder importable when run from this directory or via Docker
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feeder as F  # reuse: parse_messages, build_episodes, GraphitiCoreSink, etc.

DEFAULT_GMAIL_VAULT = "/vault/Gmail"   # in-container path; compose sets GMAIL_VAULT
DEFAULT_STATE_FILE = "/state/gmail-feeder-state.json"
DEFAULT_ROSTER_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "roster.json")

# ─── sanitization + namespace ─────────────────────────────────────────────────

def sanitize_email(email: str) -> str:
    """Replace any run of non-[A-Za-z0-9] chars with '_', strip leading/trailing '_'."""
    return re.sub(r"[^A-Za-z0-9]+", "_", email).strip("_")


def namespace_for(email: str) -> str:
    """Stable Graphiti group_id for a Gmail correspondent: ``gmail_<sanitized>``."""
    return f"gmail_{sanitize_email(email)}"


# ─── automated-sender classification (graph-quality filter) ───────────────────
#
# Gmail's keep-biased backup retains transactional/system mail. For the GRAPH we
# want precision: paying an LLM to extract cron-daemon and RAID-monitor emails is
# wasted cost. classify_sender() tiers each correspondent; main() skips the tiers
# named in $GMAIL_SKIP_TIERS (default: self,system,marketing). Conservative —
# 'transactional' (receipts/flights) is KEPT by default: real-world life events.
#
# No word lists. The tiers come from, in order:
#   1. self      — the owner's own addresses (OWNER_EMAILS / OWNER_EMAIL_LOCALPART_HINTS settings);
#   2. person    — two-way traffic: the owner wrote in this correspondent's note (the owner's names:
#                  the settings, plus the sender names found in many correspondents' notes);
#   3. otherwise — one LLM verdict per correspondent (the feeder's own configured provider), asked in
#                  batches and cached next to the state file, so each address is judged once ever.
# A correspondent the LLM could not judge (provider refused / errored) is DEFERRED for this run, not
# guessed: nothing is ingested for it and its watermark does not move, so the next run retries it.
# With no LLM configured at all, an unjudged correspondent is a person (never drop a human).

_SELF_ADDRESSES = {a.lower() for a in F.settings.get_list("OWNER_EMAILS")}
_SELF_LP_HINTS = tuple(h.lower() for h in F.settings.get_list("OWNER_EMAIL_LOCALPART_HINTS"))
_SELF_NAMES = {n.lower() for n in F.settings.get_list("OWNER_EMAIL_NAMES")}
SENDER_TIERS = ("person", "self", "system", "transactional", "marketing")
DEFAULT_SKIP_TIERS = ("self", "system", "marketing")
UNDECIDED = "undecided"


def is_self_address(email: str) -> bool:
    e = (email or "").strip().lower()
    lp = e.split("@", 1)[0] if e else ""
    return bool(e) and (e in _SELF_ADDRESSES or any(h in lp for h in _SELF_LP_HINTS))


def owner_wrote(messages: list, self_names) -> bool:
    """True if any message in the note was written by the owner (two-way correspondence)."""
    names = {n.lower() for n in self_names if n}
    return any((m.sender or "").strip().lower() in names for m in messages)


def frequent_sender_names(corrs: list, min_notes: int = 10) -> set:
    """Sender names that occur in many different correspondents' notes. Only the owner writes in
    everybody's note, so these are the owner's own display names (all of them: "Alex Example",
    "Alex from Acme"…), learned from the vault instead of listed. min_notes guards a small vault."""
    seen: dict = {}
    for d in corrs:
        for n in {(m.sender or "").strip().lower() for m in d["messages"]}:
            seen[n] = seen.get(n, 0) + 1
    floor = max(min_notes, len(corrs) // 100)
    return {n for n, c in seen.items() if n and c >= floor}


def classify_sender(email: str, name: str = "", *, two_way: bool = False,
                    tiers: Optional[dict] = None) -> str:
    """Classify a Gmail correspondent: person | self | system | transactional | marketing | undecided.

    self from the settings; person when the owner wrote to them; otherwise the cached LLM tier.
    A correspondent with no address cannot be judged and stays 'person' (never silently dropped);
    one with an address but no verdict yet is 'undecided' (deferred, see above).
    """
    e = (email or "").strip().lower()
    if is_self_address(e):
        return "self"
    if two_way or "@" not in e:
        return "person"
    t = (tiers or {}).get(e)
    return t if t in SENDER_TIERS else UNDECIDED


_TIER_PROMPT = (
    "You sort the correspondents of a personal email archive before their mail is added to a "
    "knowledge graph. For each numbered correspondent (display name, address, subjects of their "
    "threads, start of their first message) answer with exactly one tier:\n"
    "person - a human writing personally: friends, family, colleagues, clients, individuals at a "
    "company or organisation writing to the owner themselves.\n"
    "system - machine output about computers: cron jobs, server/RAID/monitoring alerts, build bots, "
    "delivery-failure bounces.\n"
    "transactional - automated mail about the owner's own dealings: receipts, invoices, orders, "
    "bookings, tickets, appointments, bank or account notices, app/service notifications.\n"
    "marketing - newsletters, promotions, digests, mass mailings, templated sales or SEO pitches "
    "sent to many.\n"
    "A named individual who writes to the owner about something specific to the owner (a question, "
    "a document, a job, a meeting) is person, even if it is their only message. When unsure whether "
    "a human wrote personally, answer person.\n"
    "Reply with JSON only: {\"1\": \"person\", \"2\": \"marketing\", ...}\n\n")


def _llm_complete(prompt: str, env) -> str:
    """One completion from the feeder's configured provider (FEEDER_LLM_PROVIDER: openai-compatible
    via FEEDER_LLM_BASE_URL, or anthropic). Raises on any failure; the caller defers."""
    import urllib.request
    provider = F.llm_provider(env)
    model = env.get("FEEDER_LLM_MODEL") or F.DEFAULT_LLM_MODEL
    if provider == "claude-subscription":     # the owner's subscription, under the feeders' cap
        import subscription_llm
        return subscription_llm.complete_sync(prompt, env, model)
    if provider == "anthropic":
        key = env.get("ANTHROPIC_API_KEY") or ""
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps({"model": model, "max_tokens": 2000,
                             "messages": [{"role": "user", "content": prompt}]}).encode(),
            headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r)["content"][0]["text"]
    base = (env.get("FEEDER_LLM_BASE_URL")
            or ("https://api.deepseek.com" if provider == "deepseek" else "https://api.openai.com/v1")).rstrip("/")
    # Same key choice as feeder._make_sink: the provider's own key, else OPENAI_API_KEY.
    own = (env.get("FEEDER_LLM_API_KEY") or env.get("DEEPSEEK_API_KEY")) if env.get("FEEDER_LLM_BASE_URL") else ""
    key = own or env.get("OPENAI_API_KEY") or ""
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps({"model": model, "response_format": {"type": "json_object"},
                         "messages": [{"role": "user", "content": prompt}]}).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)["choices"][0]["message"]["content"]


def _with_deadline(fn, seconds: float):
    """fn() but give up after `seconds` in total (a provider that keeps the socket alive while never
    answering would otherwise hold the run forever). Raises TimeoutError."""
    import concurrent.futures as cf
    ex = cf.ThreadPoolExecutor(max_workers=1)
    try:
        return ex.submit(fn).result(timeout=seconds)
    except cf.TimeoutError:
        raise TimeoutError(f"no answer within {seconds:.0f}s") from None
    finally:
        ex.shutdown(wait=False)


def llm_sender_tiers(profiles: list[dict], env, complete=None, batch: int = 40) -> dict:
    """{email: tier} for the given correspondent profiles ({email, name, subjects, first}), asked
    in batches. A batch that fails or answers off-schema yields nothing for its members."""
    complete = complete or (lambda p: _with_deadline(lambda: _llm_complete(p, env), 300))
    out: dict = {}
    for i in range(0, len(profiles), batch):
        chunk = profiles[i:i + batch]
        lines = []
        for n, pr in enumerate(chunk, 1):
            subj = " | ".join(pr.get("subjects", [])[:4])
            lines.append(f"{n}. {pr.get('name', '')[:80]} <{pr['email']}> subjects: {subj[:300]} "
                         f"first: {(pr.get('first') or '')[:200]!r}")
        try:
            raw = complete(_TIER_PROMPT + "\n".join(lines))
            m = re.search(r"\{.*\}", raw or "", re.S)
            ans = json.loads(m.group(0)) if m else {}
        except Exception as exc:  # noqa: BLE001 — provider refused/errored: those stay undecided
            print(f"  sender-tier LLM batch failed ({type(exc).__name__}): {str(exc)[:120]}", file=sys.stderr)
            continue
        for n, pr in enumerate(chunk, 1):
            t = str(ans.get(str(n), "")).strip().lower()
            if t in SENDER_TIERS and t != "self":
                out[pr["email"].lower()] = t
    return out


def llm_configured(env) -> bool:
    """A key for the feeder's provider is present (the same choice _llm_complete makes)."""
    if F.llm_provider(env) == "claude-subscription":
        import subscription_llm
        return bool(subscription_llm.token_store(env).token())
    if F.llm_provider(env) == "anthropic":
        return bool(env.get("ANTHROPIC_API_KEY"))
    own = (env.get("FEEDER_LLM_API_KEY") or env.get("DEEPSEEK_API_KEY")) if env.get("FEEDER_LLM_BASE_URL") else ""
    return bool(own or env.get("OPENAI_API_KEY"))


def tier_cache_path(state_file: str) -> str:
    base = state_file[:-5] if state_file.endswith(".json") else state_file
    return base + ".sender-tiers.json"


def load_tier_cache(path: str) -> dict:
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_tier_cache(path: str, cache: dict) -> None:
    tmp = path + ".tmp"
    Path(tmp).write_text(json.dumps(cache, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def parse_skip_tiers(raw: Optional[str]) -> set:
    """Parse $GMAIL_SKIP_TIERS (comma-separated). None → DEFAULT_SKIP_TIERS;
    empty string → keep everything; unknown names ignored."""
    if raw is None:
        return set(DEFAULT_SKIP_TIERS)
    parts = {p.strip().lower() for p in raw.split(",") if p.strip()}
    return parts & set(SENDER_TIERS)


# ─── sharding (parallel backfill) ─────────────────────────────────────────────
#
# Episodes are added serially (graphiti add_episode is ~20s of sequential LLM
# round-trips), so the only throughput lever for a one-time backfill is running
# N feeder processes over disjoint correspondent shards. Assignment is by a stable
# hash of the email, so a correspondent always lands in the same shard. Each shard
# MUST use its own GMAIL_STATE_FILE (separate watermarks; merge after).

def _parse_shard(spec: Optional[str]) -> Optional[tuple]:
    """Parse ``--shard i/N`` → (i, N) with 0 <= i < N. None if unset."""
    if not spec:
        return None
    m = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", spec)
    if not m:
        raise ValueError(f"--shard must be 'i/N', got {spec!r}")
    i, n = int(m.group(1)), int(m.group(2))
    if n < 1 or not (0 <= i < n):
        raise ValueError(f"--shard out of range: {i}/{n}")
    return (i, n)


def _in_shard(email: str, shard: Optional[tuple]) -> bool:
    """Stable assignment of a correspondent (by email) to a shard. None → all."""
    if shard is None:
        return True
    i, n = shard
    h = int(hashlib.md5((email or "").encode("utf-8")).hexdigest(), 16)
    return h % n == i


# ─── frontmatter parsing ──────────────────────────────────────────────────────

_FM_BLOCK_RE = re.compile(r"^\s*---\n(.*?)\n---\n", re.S)
_FM_EMAIL_RE = re.compile(r"^email:\s*(.+?)\s*$", re.M)
_FM_ACCOUNT_RE = re.compile(r"^account:\s*(.+?)\s*$", re.M)
_FM_ALIASES_RE = re.compile(r'^aliases:\s*\[(.+?)\]', re.S)
_H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.M)
_SUBJECT_RE = re.compile(r"^##\s+(.+?)\s*$", re.M)     # one "## <subject>" section per thread


def parse_gmail_frontmatter(text: str) -> dict:
    """Extract ``email``, ``canonical``, ``account`` from a Gmail note.

    Fallbacks:
    - email: empty string if absent
    - canonical: first alias if present, else ``# Title``, else empty
    - account: empty string if absent
    """
    fm_match = _FM_BLOCK_RE.match(text)
    fm = fm_match.group(1) if fm_match else ""

    email_m = _FM_EMAIL_RE.search(fm)
    email = email_m.group(1).strip() if email_m else ""

    account_m = _FM_ACCOUNT_RE.search(fm)
    account = account_m.group(1).strip() if account_m else ""

    # canonical: aliases[0] preferred, then # H1, then empty
    canonical = ""
    aliases_m = _FM_ALIASES_RE.search(fm)
    if aliases_m:
        raw = aliases_m.group(1)
        # parse first quoted string in the list
        first_q = re.search(r'"([^"]+)"', raw)
        if first_q:
            canonical = first_q.group(1).strip()

    if not canonical:
        h1 = _H1_RE.search(text)
        if h1:
            canonical = h1.group(1).strip()

    return {"email": email, "canonical": canonical, "account": account}


# ─── grounding ────────────────────────────────────────────────────────────────

def ground_gmail_messages(
    messages: list,
    *,
    canonical: str,
    email: str,
    self_name: str,
    self_aliases: Optional[list[str]] = None,
) -> list:
    """Rewrite senders in a list of Message objects (immutably).

    - self_name (and any self_aliases) → ``<sender> (#me)``
    - correspondent (by canonical name or email local-part) → ``<canonical> (#<email>)``
    - everyone else → unchanged
    """
    self_aliases = self_aliases or []
    self_names = {self_name.lower()} | {a.lower() for a in self_aliases}
    correspondent_id = f"#{email}"
    correspondent_label = f"{canonical} ({correspondent_id})"
    email_local = email.split("@")[0].lower() if email else ""

    def _rewrite(sender: str) -> str:
        sl = sender.lower()
        if sl in self_names:
            return f"{sender} (#me)"
        # correspondent: match canonical (case-insensitive) or the local part of their email
        if sl == canonical.lower() or (email_local and sl == email_local):
            return correspondent_label
        return sender

    return [_dc.replace(m, sender=_rewrite(m.sender)) for m in messages]


def ground_source_description(canonical: str, email: str, self_name: str, date_str: str, account: str) -> str:
    return (
        f"Participants: {canonical} ({email}), {self_name} (#me). "
        f"Resolve every sender to one of them, or to a NEW third party if someone else. "
        f"NEVER emit a bare first name as an entity. "
        f"Gmail conversation (account: {account}) on {date_str}."
    )


# ─── vault discovery ──────────────────────────────────────────────────────────

def discover_accounts(vault_dir: str) -> list[str]:
    """List account subdirectories present in the vault."""
    p = Path(vault_dir)
    if not p.is_dir():
        return []
    return sorted(d.name for d in p.iterdir() if d.is_dir())


def discover_correspondents(vault_dir: str, account: str) -> list[Path]:
    """Return correspondent subdirs under <vault>/<account>/, excluding Threads + _filtered."""
    acct_dir = Path(vault_dir) / account
    if not acct_dir.is_dir():
        return []
    dirs = []
    for d in sorted(acct_dir.iterdir()):
        if not d.is_dir():
            continue
        name = d.name
        if name == "Threads" or "_filtered" in name:
            continue
        dirs.append(d)
    return dirs


def read_correspondent(corr_dir: Path) -> dict | None:
    """Read all *.md files in a correspondent dir, return parsed data or None if empty."""
    md_files = sorted(corr_dir.glob("*.md"))
    if not md_files:
        return None

    # Merge messages across all year-files (same pattern as feeder.parse_chat)
    canonical = ""
    email = ""
    account = ""
    seen: set = set()
    messages: list = []
    subjects: list = []

    for path in md_files:
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        meta = parse_gmail_frontmatter(text)
        if not email and meta["email"]:
            email = meta["email"]
        if not canonical and meta["canonical"]:
            canonical = meta["canonical"]
        if not account and meta["account"]:
            account = meta["account"]
        for sm in _SUBJECT_RE.finditer(text):
            if sm.group(1) not in subjects:
                subjects.append(sm.group(1))
        for m in F.parse_messages(text):
            key = (int(m.dt.timestamp()), m.sender, m.text)
            if key not in seen:
                seen.add(key)
                messages.append(m)

    if not email:
        # Fall back to dir name as a pseudo-email (no @ -> sanitize is safe)
        email = corr_dir.name
    if not canonical:
        canonical = corr_dir.name

    messages.sort(key=lambda x: x.dt)
    return {
        "canonical": canonical,
        "email": email,
        "account": account,
        "messages": messages,
        "subjects": subjects,
        "dir_name": corr_dir.name,
    }


# ─── cross-source match-suggester ─────────────────────────────────────────────

def _latin(s: str) -> str:
    """Any script -> lower-case ASCII Latin, via the anyascii library (no hand-written table).

    Every name is compared in this one space, so "Артем Артемов" and "Artem Artemov" meet without a
    per-language map. Imported lazily: only the matcher needs it, so an ingest run on an image built
    before the dependency was added still works.
    """
    from anyascii import anyascii
    return anyascii(s or "").replace("'", "").lower()


def _tokenize(s: str) -> list[str]:
    """Lower-cased letter-run tokens of length >= 2 (any script), preserving order."""
    return [t.lower() for t in re.findall(r"[^\W\d_]+", s) if len(t) >= 2]


def _latin_tokens(s: str) -> list[str]:
    """Tokens of the name after transliteration to Latin."""
    return _tokenize(_latin(s))


def _token_set(s: str) -> set[str]:
    return set(_tokenize(s))


# Signature extraction, by the layout of a signature rather than by sign-off phrases (which would be
# a word list in every language):
#   A. a name line directly followed by a line carrying the correspondent's own address;
#   B. a name line that closes a paragraph, right after a short line ending in a comma (the sign-off,
#      whatever its language: "Best regards," / "С уважением," / "Merci,"), or prefixed by a dash.
# A "name line" is exactly two words, each a capital letter followed by lower-case letters (any script).
_EMAIL_RE = re.compile(r"[\w.%+\-]+@[\w.\-]+\.\w{2,}")
_DASH_PREFIX_RE = re.compile(r"^[\u2014\u2013-]{1,2}\s*")


def _name_line(line: str) -> str:
    """The line itself when it is a two-word capitalised name, else ""."""
    toks = line.strip().split()
    if len(toks) != 2:
        return ""
    if all(t.isalpha() and t[0].isupper() and (t[1:].islower() and len(t) > 1) for t in toks):
        return " ".join(toks)
    return ""


def extract_signature_names(text: str, correspondent_email: str) -> list[str]:
    """Extract full names from email signatures in a note body.

    Looks for:
    1. A name line directly followed by the correspondent's own address (local part or full).
    2. A name line closing a paragraph after a comma-terminated short sign-off line, or after a dash.

    Returns a de-duplicated list of candidate full names found (may be empty).
    """
    found: list[str] = []
    email_l = (correspondent_email or "").lower()
    email_local = email_l.split("@")[0] if email_l else ""
    lines = [ln.strip() for ln in (text or "").split("\n")]

    for i, ln in enumerate(lines):
        dashed = bool(_DASH_PREFIX_RE.match(ln)) and not ln.startswith("---")
        name = _name_line(_DASH_PREFIX_RE.sub("", ln) if dashed else ln)
        if not name:
            continue
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        prev = lines[i - 1] if i > 0 else ""
        m = _EMAIL_RE.search(nxt)
        if m:                                                    # A: name, then own address
            sig = m.group(0).lower()
            if email_l and (sig == email_l or sig.split("@")[0] == email_local):
                found.append(name)
            continue
        closes = not nxt or nxt.startswith("**")                 # end of a paragraph / message
        signoff = prev.endswith(",") and 0 < len(prev.split()) <= 3
        if closes and (signoff or dashed):                       # B: sign-off line, then name
            found.append(name)

    # De-duplicate while preserving first-seen order
    seen: set[str] = set()
    unique: list[str] = []
    for name in found:
        nl = name.lower()
        if nl not in seen:
            seen.add(nl)
            unique.append(name)
    return unique


def _names_for_gmail_person(gp: dict) -> list[str]:
    """All candidate name strings for a Gmail person: canonical + signature names."""
    names = [gp["canonical"]] if gp.get("canonical") else []
    for sig in gp.get("signature_names", []):
        if sig.lower() not in {n.lower() for n in names}:
            names.append(sig)
    return names


def _first_token(s: str) -> str:
    """Return the first word token of a name string (lower-cased)."""
    toks = _tokenize(s)
    return toks[0] if toks else ""


def _score_pair_extended(
    gmail_name: str,
    tg_canonical: str,
    tg_aliases: list[str],
) -> tuple[float, str]:
    """Score a single (gmail_name, tg_entry) pair.

    Tiers (highest wins):
      exact           1.00 — lowercase full strings identical
      alias_exact     0.95 — gmail_name equals a tg alias
      full_name_translit 0.90 — full name cross-script match (both directions)
      token_subset    0.70 — significant token overlap (ratio >= 0.6)
      first_name      0.60 — first-name token matches (Latin↔Cyrillic)

    Avoids loose character-level translit noise by requiring:
    - full_name_translit: BOTH tokens of a 2-token name must match after translit
    - token_subset: ratio >= 0.6 AND at least 2 tokens OR the gmail name is single-token
    - first_name: strictly the first token of gmail_name matches the first token (or
      the only token) of the tg canonical/alias, after translit normalization.
    """
    gc_low = gmail_name.lower().strip()
    tc_low = tg_canonical.lower().strip()

    # 1. Exact
    if gc_low == tc_low:
        return 1.0, "exact"

    # 2. Alias exact
    for alias in tg_aliases:
        if gc_low == alias.lower().strip():
            return 0.95, "alias_exact"

    # Tokenise everything for further checks
    gc_toks = _tokenize(gmail_name)
    tc_toks = _tokenize(tg_canonical)
    alias_tok_lists = [_tokenize(a) for a in tg_aliases]
    all_tg_tok_lists = [tc_toks] + alias_tok_lists
    all_tg_toks_flat = set(tc_toks)
    for al in alias_tok_lists:
        all_tg_toks_flat |= set(al)

    if not gc_toks:
        return 0.0, "none"

    # 3. Full-name transliteration: both sides to Latin (anyascii), then compare
    gc_lat_toks = _latin_tokens(gmail_name)

    for tg_tok_list in all_tg_tok_lists:
        if not tg_tok_list:
            continue
        tg_lat_toks = [_latin(t) for t in tg_tok_list]

        # Both directions: gmail→Latin vs tg→Latin, then compare
        common_lat = set(gc_lat_toks) & set(tg_lat_toks)
        # Require a majority of both sides to overlap (avoid "Ivan" matching "Ivanenko" etc.)
        union_lat = set(gc_lat_toks) | set(tg_lat_toks)
        if (common_lat and
                len(common_lat) >= min(len(gc_lat_toks), len(tg_lat_toks))
                and len(common_lat) / len(union_lat) >= 0.5):
            # Guard against noise: if both sides have 2+ tokens, require at least 2 to match.
            # Exception: if the TG entry is a mononym (e.g. "Артем"), a single matching
            # token is sufficient — that IS the whole identity of the TG contact.
            both_multi = len(gc_lat_toks) >= 2 and len(tg_lat_toks) >= 2
            if not both_multi or len(common_lat) >= 2:
                return 0.9, "full_name_translit"

    # 4. Token subset (same script)
    overlap = set(gc_toks) & all_tg_toks_flat
    if overlap:
        ratio = len(overlap) / max(len(gc_toks), len(all_tg_toks_flat))
        if ratio >= 0.6 and (len(gc_toks) >= 2 or len(all_tg_toks_flat) == 1):
            return round(0.5 + ratio * 0.4, 3), "token_subset"

    # 5. First-name match (cross-script): first token of gmail matches first token of any tg entry
    gc_first = _first_token(gmail_name)
    if gc_first:
        gc_first_lat = _latin(gc_first)
        for tg_tok_list in all_tg_tok_lists:
            if not tg_tok_list:
                continue
            # Match against first token and ONLY first token of this tg entry
            tg_first = tg_tok_list[0]
            tg_first_lat = _latin(tg_first)
            # Both normalised to Latin for comparison
            if gc_first_lat == tg_first_lat and len(gc_first_lat) >= 3:
                return 0.6, "first_name"

    return 0.0, "none"


def suggest_cross_source(
    gmail_people: list[dict],
    roster: dict,
) -> list[dict]:
    """Find Telegram roster matches for each Gmail correspondent (pure, no I/O).

    Returns ALL scored candidates >= 0.0 for first_name tier (to flag disambiguation),
    but only the best candidate for tiers above first_name (exact, alias_exact,
    full_name_translit, token_subset).  This lets the user see every Telegram contact
    sharing a first name with a Gmail person, without swamping results with noise.

    Args:
        gmail_people: list of {canonical, email, account, signature_names?}
        roster: Telegram roster dict {uid: {canonical, aliases, is_group, group_id}}

    Returns:
        list of dicts with keys:
          gmail_email, gmail_name, gmail_signature_name, account,
          telegram_uid, telegram_canonical, telegram_aliases,
          score, match_type, needs_disambiguation
        Sorted by score desc.
    """
    # Build a list of non-group Telegram entries once
    tg_entries = [
        (uid, entry)
        for uid, entry in roster.items()
        if not entry.get("is_group", False)
    ]

    results: list[dict] = []

    for gp in gmail_people:
        # Gather all name forms to try for this gmail person
        candidate_names = _names_for_gmail_person(gp)
        if not candidate_names:
            continue

        gmail_email = gp.get("email", "")
        account = gp.get("account", "")
        gmail_canonical = gp.get("canonical", "")

        # Track all matches across all name-forms and all tg entries
        # key: telegram_uid → best (score, match_type, gmail_name_used)
        uid_best: dict[str, tuple[float, str, str]] = {}

        for gname in candidate_names:
            for uid, entry in tg_entries:
                tc = entry.get("canonical", "")
                aliases = entry.get("aliases", []) or []
                score, match_type = _score_pair_extended(gname, tc, aliases)
                if score <= 0.0:
                    continue
                prev = uid_best.get(uid)
                if prev is None or score > prev[0]:
                    uid_best[uid] = (score, match_type, gname)

        if not uid_best:
            continue

        # For high-confidence tiers (>= token_subset threshold 0.7) keep only the
        # best match; for first_name (0.6) emit all to allow user disambiguation.
        best_score = max(s for s, _, _ in uid_best.values())

        if best_score >= 0.7:
            # Emit only the single best match
            best_uid = max(uid_best, key=lambda u: uid_best[u][0])
            score, match_type, gname_used = uid_best[best_uid]
            entry = dict(roster[best_uid])
            sig_name = gname_used if gname_used != gmail_canonical else ""
            results.append({
                "gmail_email": gmail_email,
                "gmail_name": gmail_canonical,
                "gmail_signature_name": sig_name,
                "account": account,
                "telegram_uid": best_uid,
                "telegram_canonical": entry.get("canonical", ""),
                "telegram_aliases": "|".join(entry.get("aliases", []) or []),
                "score": score,
                "match_type": match_type,
                "needs_disambiguation": False,
            })
        else:
            # first_name tier: emit ALL matching tg uids, flag disambiguation when > 1
            first_name_matches = [
                (uid, s, mt, gn)
                for uid, (s, mt, gn) in uid_best.items()
                if s >= 0.6
            ]
            needs_dis = len(first_name_matches) > 1
            for uid, score, match_type, gname_used in first_name_matches:
                entry = dict(roster[uid])
                sig_name = gname_used if gname_used != gmail_canonical else ""
                results.append({
                    "gmail_email": gmail_email,
                    "gmail_name": gmail_canonical,
                    "gmail_signature_name": sig_name,
                    "account": account,
                    "telegram_uid": uid,
                    "telegram_canonical": entry.get("canonical", ""),
                    "telegram_aliases": "|".join(entry.get("aliases", []) or []),
                    "score": score,
                    "match_type": match_type,
                    "needs_disambiguation": needs_dis,
                })

    results.sort(key=lambda x: x["score"], reverse=True)
    return results


# ─── state (day-key watermark per correspondent) ──────────────────────────────

def _load_dayset(state: dict, key: str) -> set:
    entry = state.get(key)
    if isinstance(entry, dict) and isinstance(entry.get("days"), list):
        return set(entry["days"])
    return set()


def _store_dayset(state: dict, key: str, dayset: set) -> None:
    state[key] = {"v": 2, "days": sorted(dayset)}


# ─── CLI ──────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gmail-feeder",
        description="Ingest Gmail vault notes into Graphiti (per-correspondent namespaces).",
    )
    p.add_argument("--accounts", default=None,
                   help="Comma-separated account dirs (default: all present).")
    p.add_argument("--all-accounts", action="store_true",
                   help="Ingest ALL accounts (same as --accounts with all found).")
    p.add_argument("--dry-run", action="store_true",
                   help="Build episodes + report, send nothing.")
    p.add_argument("--max-episodes", type=int, default=None,
                   help="Cap total episodes this run (cost guard).")
    p.add_argument("--shard", default=None,
                   help="Parallel backfill: 'i/N' → only correspondents where "
                        "hash(email) %% N == i (0-based). Give each shard its own GMAIL_STATE_FILE.")
    p.add_argument("--suggest-matches", action="store_true",
                   help="Scan vault for correspondents, run cross-source matcher vs roster.json, "
                        "write eval/data/gmail-cross-source-suggestions.tsv.")
    return p


def _collect_gmail_people(vault_dir: str, accounts: list[str]) -> list[dict]:
    """Collect {canonical, email, account, signature_names} for every correspondent.

    signature_names: full names extracted from email signatures in note bodies,
    giving the matcher an extra name form (e.g. "Артем Артемов" alongside the
    canonical "Artem Artemov" stored in frontmatter).
    """
    people = []
    for acct in accounts:
        for corr_dir in discover_correspondents(vault_dir, acct):
            data = read_correspondent(corr_dir)
            if not data:
                continue
            # Collect signature names from all .md files in this correspondent dir
            sig_names: list[str] = []
            for path in sorted(corr_dir.glob("*.md")):
                try:
                    text = path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                for name in extract_signature_names(text, data["email"]):
                    if name.lower() not in {n.lower() for n in sig_names}:
                        sig_names.append(name)
            people.append({
                "canonical": data["canonical"],
                "email": data["email"],
                "account": data["account"] or acct,
                "signature_names": sig_names,
            })
    return people


def main(argv=None, env=None, sink=None):
    env = os.environ if env is None else env
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2

    vault_dir = env.get("GMAIL_VAULT") or DEFAULT_GMAIL_VAULT
    state_file = env.get("GMAIL_STATE_FILE") or DEFAULT_STATE_FILE
    self_name = env.get("FEEDER_SELF_NAME") or F.SELF_NAME
    # Optional extra self aliases (comma-separated in env)
    self_aliases_raw = env.get("FEEDER_SELF_ALIASES") or ""
    self_aliases = [a.strip() for a in self_aliases_raw.split(",") if a.strip()]
    roster_path = env.get("FEEDER_ROSTER") or DEFAULT_ROSTER_FILE
    skip_tiers = parse_skip_tiers(env.get("GMAIL_SKIP_TIERS"))
    try:
        shard = _parse_shard(args.shard)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    # ── determine accounts ──────────────────────────────────────────────────
    if not args.accounts and not args.all_accounts and not args.suggest_matches:
        print("error: pass --accounts <names>, --all-accounts, or --suggest-matches.", file=sys.stderr)
        return 2

    all_accounts = discover_accounts(vault_dir)
    if args.all_accounts or args.suggest_matches:
        selected_accounts = all_accounts
    elif args.accounts:
        selected_accounts = [a.strip() for a in args.accounts.split(",") if a.strip()]
    else:
        selected_accounts = []

    # ── --suggest-matches ───────────────────────────────────────────────────
    if args.suggest_matches:
        try:
            roster = json.loads(Path(roster_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            print(f"error: cannot read roster {roster_path}: {e}", file=sys.stderr)
            return 1
        people = _collect_gmail_people(vault_dir, selected_accounts)
        suggestions = suggest_cross_source(people, roster)
        out_dir = Path(os.path.dirname(os.path.abspath(__file__))) / ".." / "eval" / "data"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / "gmail-cross-source-suggestions.tsv"
        # New column layout includes signature_name, telegram_aliases, needs_disambiguation
        header = (
            "gmail_email\tgmail_name\tgmail_signature_name\taccount\t"
            "telegram_uid\ttelegram_canonical\ttelegram_aliases\t"
            "score\tmatch_type\tneeds_disambiguation\n"
        )
        rows = [
            (
                f"{s['gmail_email']}\t{s['gmail_name']}\t{s.get('gmail_signature_name','')}\t"
                f"{s['account']}\t"
                f"{s['telegram_uid']}\t{s['telegram_canonical']}\t{s.get('telegram_aliases','')}\t"
                f"{s['score']:.3f}\t{s['match_type']}\t{s['needs_disambiguation']}\n"
            )
            for s in suggestions
        ]
        out_path.write_text(header + "".join(rows), encoding="utf-8")

        # Stats by match_type
        from collections import Counter
        type_counts = Counter(s["match_type"] for s in suggestions)
        dis_count = sum(1 for s in suggestions if s.get("needs_disambiguation"))

        print(f"suggest-matches: {len(people)} Gmail correspondents scanned across {selected_accounts}")
        print(f"  → {len(suggestions)} candidate cross-source match(es)  "
              f"({dis_count} rows flagged needs_disambiguation)")
        print(f"  → match_type counts: " + ", ".join(f"{t}={c}" for t, c in sorted(type_counts.items())))
        print(f"  → written to {out_path}")

        # Print a few redacted examples (just counts and scores, no real names)
        if suggestions:
            print("  top matches (redacted):")
            for i, s in enumerate(suggestions[:5]):
                gc_redacted = f"GmailPerson{i+1}"
                tc_redacted = f"TelegramPerson-{i+1}"
                dis = " [needs_disambiguation]" if s["needs_disambiguation"] else ""
                sig = f" sig='{s.get('gmail_signature_name','')}'" if s.get("gmail_signature_name") else ""
                print(f"    {gc_redacted} ↔ {tc_redacted}  score={s['score']:.3f}  "
                      f"type={s['match_type']}{sig}{dis}")
        return 0

    # ── main ingest loop ────────────────────────────────────────────────────
    state = F.load_state(state_file)
    total = 0
    skipped_total = 0
    skipped_senders: dict = {}
    owns_sink = False

    print(f"gmail-feeder: vault={vault_dir} accounts={selected_accounts} "
          f"{'DRY-RUN' if args.dry_run else 'INGEST'} skip_tiers={sorted(skip_tiers) or 'none'} "
          f"shard={args.shard or 'all'}",
          flush=True)

    tier_path = tier_cache_path(state_file)
    tiers = load_tier_cache(tier_path)
    owner_names = [self_name, *self_aliases, *_SELF_NAMES]
    deferred = 0
    sent_before = 0                     # dry run: episodes already in the graph (memory_import.py's "done")
    can_judge = llm_configured(env)

    try:
        for acct in selected_accounts:
            corr_dirs = discover_correspondents(vault_dir, acct)
            print(f"  account {acct}: {len(corr_dirs)} correspondent dir(s)", flush=True)

            # Pass 1: read this shard's correspondents; ask the LLM, in batches, about the one-way
            # ones it has never judged (cached, so a steady-state run asks about new senders only).
            every = [d for d in (read_correspondent(c) for c in corr_dirs) if d and d["messages"]]
            names = set(owner_names) | frequent_sender_names(every)   # all shards: same answer
            corrs = []
            for data in every:
                if not _in_shard(data["email"], shard):
                    continue
                data["two_way"] = owner_wrote(data["messages"], names)
                corrs.append(data)
            ask = [{"email": d["email"].lower(), "name": d["canonical"], "subjects": d.get("subjects", []),
                    "first": next((m.text for m in d["messages"]), "")}
                   for d in corrs
                   if classify_sender(d["email"], d["canonical"], two_way=d["two_way"], tiers=tiers) == UNDECIDED]
            if ask and can_judge and not args.dry_run:   # a dry run sends nothing anywhere
                got = llm_sender_tiers(ask, env)
                tiers.update(got)
                if got:
                    save_tier_cache(tier_path, tiers)
                print(f"  account {acct}: judged {len(got)}/{len(ask)} new one-way correspondent(s)", flush=True)

            for data in corrs:
                email = data["email"]
                canonical = data["canonical"]

                # Graph-quality filter: skip automated/system/self/bulk senders.
                tier = classify_sender(email, canonical, two_way=data["two_way"], tiers=tiers)
                if tier == UNDECIDED and not can_judge:
                    tier = "person"                   # no LLM configured at all: never drop a human
                if tier == UNDECIDED:
                    deferred += 1                     # retried next run; nothing marked done
                    continue
                if tier in skip_tiers:
                    skipped_senders[tier] = skipped_senders.get(tier, 0) + 1
                    continue

                ns = namespace_for(email)
                state_key = f"{acct}/{ns}"

                # Ground messages
                grounded_msgs = ground_gmail_messages(
                    data["messages"],
                    canonical=canonical,
                    email=email,
                    self_name=self_name,
                    self_aliases=self_aliases,
                )

                # Day-key watermark
                ingested = _load_dayset(state, state_key)
                episodes = F.build_episodes(
                    canonical, grounded_msgs, ingested_days=ingested
                )

                if args.dry_run:           # what of this correspondent is in the graph already
                    sent_before += max(0, len(F.build_episodes(canonical, grounded_msgs)) - len(episodes))

                if args.max_episodes is not None:
                    episodes = episodes[: max(0, args.max_episodes - total)]

                if not episodes:
                    continue

                if args.dry_run:
                    print(f"    [{ns}] {canonical} ({email}): {len(episodes)} episode(s) [dry-run]",
                          flush=True)
                    total += len(episodes)
                    continue

                # Real ingest
                if sink is None:
                    sink = F._make_sink(env)
                    owns_sink = True

                # F-020: snapshot committed days so a transient failure on any chunk rolls the
                # day back (it was previously left marked done -> its messages were lost on resume).
                ingested_at_start = set(ingested)
                for ep in episodes:
                    ep_sd = ground_source_description(
                        canonical, email, self_name, ep.day,
                        data["account"] or acct
                    )
                    # Optimistic watermark: persist before attempting
                    ingested.add(ep.day)
                    _store_dayset(state, state_key, ingested)
                    F.save_state(state_file, state)

                    print(f"    · {ep.name}", flush=True)
                    try:
                        sink.add(ep.name, ep.body, ep_sd, ep.reference_time, ns)
                        total += 1
                    except (TimeoutError,) as exc:
                        print(f"    ! skipped(timeout) {ep.name}: {str(exc)[:100]}", file=sys.stderr)
                        skipped_total += 1
                    except Exception as exc:  # noqa: BLE001  — transient: roll back to retry on resume
                        print(f"    ! failed {ep.name}: {type(exc).__name__}: {str(exc)[:100]}",
                              file=sys.stderr)
                        skipped_total += 1
                        # F-020: undo the optimistic day advance (unless the day was already
                        # committed before this run) so its messages are re-attempted next run.
                        if ep.day not in ingested_at_start:
                            ingested.discard(ep.day)
                            _store_dayset(state, state_key, ingested)
                            F.save_state(state_file, state)
    finally:
        if owns_sink and sink is not None:
            sink.close()

    if deferred:
        print(f"deferred {deferred} correspondent(s): no sender tier yet (LLM unavailable); retried next run")
    if skipped_senders:
        detail = ", ".join(f"{t}={n}" for t, n in sorted(skipped_senders.items()))
        print(f"filtered out {sum(skipped_senders.values())} correspondent(s) by tier: {detail}")
    suffix = "(dry-run)" if args.dry_run else f"ingested ({skipped_total} skipped)"
    if args.dry_run:
        print(f"already: {sent_before} episode(s) in the graph")
    print(f"done: {total} episode(s) {suffix}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
