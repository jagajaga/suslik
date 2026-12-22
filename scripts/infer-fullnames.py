#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Full-name (with surname) resolver for 1:1 Telegram chats.

Extends infer-aliases.py logic to capture FULL real names (first + surname/patronymic).
Instead of relying only on vocatives ("Никитос, ты где?"), this script broadens evidence to:
- Payment / bank transfer messages with beneficiary name ("Ivan Sidorov", IBAN lines)
- Message signatures ("— Артем Артемов", "С уважением, Иван Петров")
- Self-introductions ("меня зовут …", "это Иван Петров")
- How OTHERS are referenced by full name ("написал Артемов", "от Ивана Петрова")
- Email signatures pasted into chat
- Formal document mentions

Read-only: never touches roster.json or any other state file.
Writes output to stdout + optionally to data/fullnames.json (--out flag).
Does NOT auto-apply anything.

Usage:
  python scripts/infer-fullnames.py                  # all 1:1 chats
  python scripts/infer-fullnames.py --uid 100000101  # single uid
  python scripts/infer-fullnames.py --uid 100000101 100000305 100000102 100000103
  python scripts/infer-fullnames.py --out data/fullnames.json
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
STORE = os.environ.get("TG_STORE") or os.path.join(settings.get("TELEGRAM_BACKUP_DIR"), "data/messages")
OWNER = settings.get("OWNER_NAME")
OWNER_FORMS = " / ".join(dict.fromkeys(settings.get_list("OWNER_NICKNAMES") + settings.get_list("OWNER_ALIASES")))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRETS = os.path.join(ROOT, "secrets.env")

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
MODEL = os.environ.get("INFER_MODEL", "claude-haiku-4-5-20251001")
MAX_MSGS = 120          # larger sample — surname cues may be sparse
MAX_CHARS = 8000        # bigger budget to catch formal/payment lines
CONCURRENCY = 2

# A title that names a group, not a person: words from this installation's own group titles
# (config/rules/chat_titles.json, group_title_words) and marks no personal name carries (#, quotes,
# a pipe, a year). Whether a chat is 1:1 is decided by its messages (is_private_one_to_one).
GROUP_RE = re.compile("|".join(list(settings.rules("chat_titles").get("group_title_words", []))
                               + [r'#|"|\||\d{4}']))

# ─── Surname-cue regex patterns ───────────────────────────────────────────────
# Two consecutive capitalized CyrillicASCII tokens  (e.g. "Иван Петров", "Ivan Sidorov")
_DOUBLE_CAP_RU = re.compile(r'[А-ЯЁ][а-яё]{2,}\s+[А-ЯЁ][а-яё]{2,}')
_DOUBLE_CAP_EN = re.compile(r'[A-Z][a-z]{2,}\s+[A-Z][a-z]{2,}')
_DASH_CAP = re.compile(r'(?:^|—\s*|—\s*)([А-ЯЁ][а-яё]+(?:\s+[А-ЯЁ][а-яё]+)+)', re.M)
# Bank details: the shape ISO 13616 gives every IBAN (country, check digits, 11-30 more letters/digits)
# — the beneficiary's name is usually on the same or the next line
_IBAN = re.compile(r'\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]){11,30}\b')
# An email address (a pasted signature or contact card carries the full name next to it)
_EMAIL = re.compile(r'[\w.+-]+@[\w-]+\.[\w.]+')
# Vocative comma-set (existing vocative cue)
_VOCATIVE = re.compile(r'[А-ЯЁ][а-яё]{2,},|[A-Z][a-z]{2,},')


def _fullname_score(text: str) -> int:
    """Score a message line for likelihood of containing a full name (surname included)."""
    s = 0
    if _DOUBLE_CAP_RU.search(text):
        s += 4
    if _DOUBLE_CAP_EN.search(text):
        s += 4
    if _DASH_CAP.search(text):
        s += 3
    if _IBAN.search(text):
        s += 3   # IBAN lines often precede or accompany beneficiary name
    if _EMAIL.search(text):
        s += 3
    if _VOCATIVE.search(text):
        s += 1   # keep some vocative lines for context
    # general capitalized word (existing vocative bias)
    s += len(re.findall(r'[А-ЯЁ][а-яё]{2,}|[A-Z][a-z]{2,}', text)) // 3
    return s


def load_key() -> str:
    if os.environ.get("ANTHROPIC_API_KEY"):
        return os.environ["ANTHROPIC_API_KEY"]
    try:
        with open(SECRETS, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("ANTHROPIC_API_KEY="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    sys.exit("ANTHROPIC_API_KEY not found (env or secrets.env)")


def is_private_one_to_one(path: str) -> bool:
    """True ONLY for a 1:1 private chat (≤2 distinct senders, no ChannelID/ChatID)."""
    senders: set = set()
    for fn in os.listdir(path):
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(path, fn), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        for m in data.get("messages", []):
            r = m.get("raw") or {}
            pid = r.get("PeerID") or {}
            if "ChannelID" in pid or "ChatID" in pid:
                return False
            sid = (r.get("FromID") or {}).get("UserID")
            if sid is not None:
                senders.add(sid)
            if len(senders) > 2:
                return False
    return True


def candidate_chats() -> list[tuple[str, str, str]]:
    """(uid, label, path) for all 1:1 private chats."""
    out = []
    for d in sorted(os.listdir(STORE)):
        m = re.match(r"^(\d+)__(.+)$", d)
        if not m:
            continue
        uid, raw = m.group(1), m.group(2)
        name = raw.replace("_", " ")
        if GROUP_RE.search(name):
            continue
        path = os.path.join(STORE, d)
        if not is_private_one_to_one(path):
            continue
        out.append((uid, name, path))
    return out


def read_transcript(path: str) -> str:
    """Compact two-speaker transcript.

    Sampling is biased toward lines that are most likely to contain full names:
    double-capitalized tokens, dash-signed names, IBAN-shaped bank details and email
    addresses rank highest. Vocative lines are included but at lower priority.
    Chronological order is restored after selection.
    """
    msgs: list[tuple[str, str]] = []
    for fn in sorted(os.listdir(path)):
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(path, fn), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        for msg in data.get("messages", []):
            raw = msg.get("raw") or {}
            text = (raw.get("Message") or "").strip()
            if not text:
                continue
            who = "M" if raw.get("Out") else "T"
            msgs.append((who, text[:300]))

    if not msgs:
        return ""

    # rank and pick top MAX_MSGS, then restore chronological order
    idx = sorted(range(len(msgs)), key=lambda i: _fullname_score(msgs[i][1]), reverse=True)[:MAX_MSGS]
    chosen = [msgs[i] for i in sorted(idx)]
    return "\n".join(f"{who}: {text}" for who, text in chosen)[:MAX_CHARS]


PROMPT = """You are analyzing a private Telegram chat to identify the OTHER person (speaker "T").
The chat is labeled "{label}". This label may be the person's real name, a nickname, a codename, or a topic.

Lines marked "M:" are the ACCOUNT OWNER ({owner}), sometimes addressed as:
{owner_forms}.
NEVER return any of those as T's name.

"T:" is the OTHER person you must identify.

YOUR GOAL: Find T's FULL real name — ideally FIRST NAME + SURNAME (and patronymic if present).

EVIDENCE TO USE (in order of reliability for FULL NAME with surname):

A. PAYMENT INFO — T sends their OWN IBAN/bank details
   Valid: T sends bank details so M will pay T. Pattern: M asked for it or context implies T is owed money.
   Example: M: "Скинь реквизиты" → T: "FR76… / Ivan Sidorov" → full_name = "Ivan Sidorov" ✓
   INVALID: T pastes someone else's IBAN to facilitate a payment TO that person.
   Example: T: "Можем отправить им 500?" → T: "Name: Olga Smirnova / IBAN: BE31…" → Olga is NOT T ✗
   Key test: is the name in the IBAN block the same person T is asking M to PAY? If yes, that person is NOT T.

B. EMAIL in T: lines
   T: "smirnovdmtr@mail.example" or "ivan.petrov@…" — the username often encodes T's real name.

C. SIGNATURES in T: lines
   "— Иван Петров", "С уважением, Иван Петров", "Best, Ivan Petrov"

D. SELF-INTRODUCTION in T: lines
   "Меня зовут Иван Петров", "I'm Ivan Petrov", "это Иван Петров"

E. M: ADDRESSING T BY FULL NAME (M speaks TO T)
   M: "Привет, Иван Петров, как дела?" → T = Иван Петров

F. VOCATIVE IN M: LINES (first name / diminutive only)
   M: "Ваня, ты где?" → first_name = "Иван", but full_name = null unless surname found elsewhere

RULES:
- full_name requires FIRST + SURNAME. Set full_name = null if no surname is evident. DO NOT invent a surname.
- first_name can come from vocatives or the chat label, even when full_name is null.
- Third-party confusion: people mentioned in T: lines ("Тимур пошел домой", "от Антона") are NOT T.
- Cross-validate: the name you identify as T should be consistent with at least 2 independent cues,
  OR have very strong single evidence (e.g. T's own IBAN with their name, T's own email).
- Preserve original script: Cyrillic stays Cyrillic, Latin stays Latin.
- {owner_forms} = M the account owner. NEVER return as T.

Transcript sample:
{transcript}

Respond with ONLY a JSON object (no prose before or after):
{{
  "is_group": false,
  "label_is_real_name": bool,
  "first_name": string|null,
  "full_name": string|null,
  "diminutives": [string],
  "confidence": number,
  "evidence": string,
  "evidence_type": string
}}

Where:
- first_name: best first name for T (even if no surname found), or null
- full_name: FULL name with surname (e.g. "Иван Петров"), or null if no surname evident
- confidence: 0..1 confidence in full_name specifically (not just first_name)
- evidence: <=150 chars — the exact text snippet or cue that led to the full_name conclusion
- evidence_type: one of "payment", "signature", "self_intro", "third_party_ref", "vocative_only", "label", "none"
"""


def infer(label: str, transcript: str, key: str) -> dict:
    if not transcript.strip():
        return {
            "is_group": False, "label_is_real_name": False,
            "first_name": None, "full_name": None,
            "diminutives": [], "confidence": 0.0,
            "evidence": "no text content", "evidence_type": "none",
        }
    body = json.dumps({
        "model": MODEL,
        "max_tokens": 800,
        "messages": [{"role": "user", "content": PROMPT.format(label=label, transcript=transcript, owner=OWNER, owner_forms=OWNER_FORMS)}],
    }).encode()
    if settings.get("GLOBAL_AI_MODE"):
        sys.path.insert(0, os.path.join(ROOT, "graphiti-feeder"))
        import ai_route
        state = os.path.join(settings.openclaw_home(ROOT), "state")
        prompt = json.loads(body)["messages"][0]["content"]
        return json.loads(ai_route.complete(state, prompt, "", {"type": "object"})["text"])
    last_err = None
    for attempt in range(2):
        try:
            req = urllib.request.Request(
                ANTHROPIC_URL, data=body,
                headers={
                    "x-api-key": key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type": "application/json",
                })
            with urllib.request.urlopen(req, timeout=120) as r:
                resp = json.load(r)
            content = "".join(
                b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text"
            ).strip()
            m = re.search(r"\{.*\}", content, re.S)
            return json.loads(m.group(0) if m else content)
        except (json.JSONDecodeError, urllib.error.URLError) as e:
            last_err = e
            if attempt == 0:
                time.sleep(1.0)
    raise last_err


def main() -> None:
    parser = argparse.ArgumentParser(description="Infer full names (with surnames) from Telegram chat transcripts")
    parser.add_argument("--uid", nargs="+", help="Restrict to specific UIDs (space-separated)")
    parser.add_argument("--out", help="Write JSON results to this file (default: stdout only)")
    args = parser.parse_args()

    key = "" if settings.get("GLOBAL_AI_MODE") else load_key()
    all_cands = candidate_chats()

    if args.uid:
        cands = [(uid, label, path) for uid, label, path in all_cands if uid in args.uid]
        if not cands:
            print(f"No matching chats found for UIDs: {args.uid}", file=sys.stderr)
            sys.exit(1)
    else:
        cands = all_cands

    print(f"{len(cands)} chats to process via {MODEL} (concurrency {CONCURRENCY})\n")
    results: dict[str, dict] = {}

    def work(item: tuple[str, str, str]) -> tuple[str, dict]:
        uid, label, path = item
        try:
            transcript = read_transcript(path)
            res = infer(label, transcript, key)
            res.update({"label": label, "partner_id": uid})
            return label, res
        except urllib.error.HTTPError as e:
            return label, {"label": label, "partner_id": uid, "error": f"HTTP {e.code}: {e.read()[:200]}"}
        except Exception as e:
            return label, {"label": label, "partner_id": uid, "error": str(e)[:200]}

    with ThreadPoolExecutor(max_workers=CONCURRENCY) as ex:
        futs = {ex.submit(work, c): c for c in cands}
        for fut in as_completed(futs):
            label, res = fut.result()
            results[label] = res
            uid = res.get("partner_id", "?")
            if "error" in res:
                print(f"  ERROR  [{uid}] {label}: {res['error']}")
            elif res.get("is_group"):
                print(f"  GROUP  [{uid}] {label}: (group/topic)")
            elif res.get("full_name"):
                conf = res.get("confidence", 0)
                evtype = res.get("evidence_type", "?")
                ev = res.get("evidence", "")
                print(f"  FULL   [{uid}] {label} → {res['full_name']}  conf={conf:.2f}  [{evtype}]  ({ev[:80]})")
            elif res.get("first_name"):
                conf = res.get("confidence", 0)
                evtype = res.get("evidence_type", "?")
                print(f"  FIRST  [{uid}] {label} → {res['first_name']} (no surname)  conf={conf:.2f}  [{evtype}]")
            else:
                print(f"  NULL   [{uid}] {label}: no name found")

    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        tmp = args.out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"results": results}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, args.out)
        print(f"\nWrote {len(results)} results to {args.out}")

    # Summary
    full_name_count = sum(1 for r in results.values() if r.get("full_name"))
    first_name_only = sum(1 for r in results.values() if r.get("first_name") and not r.get("full_name"))
    null_count = sum(1 for r in results.values() if not r.get("first_name") and not r.get("full_name"))
    print(f"\nSummary: {full_name_count} full names  |  {first_name_only} first-name-only  |  {null_count} no-name")


if __name__ == "__main__":
    main()
