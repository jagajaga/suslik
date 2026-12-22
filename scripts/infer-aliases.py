#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Tier-2 alias inference: read chat CONTENT to find the real person behind a codename label.

Complements Tier-1 (resolve-aliases.py, ID-based). Tier 1 resolves names that already appear under
one stable Telegram user_id. Tier 2 handles the harder case — a private chat labeled with a codename
or nickname (e.g. «Комета», «Paper Boats») where the real name is only *spoken* in the messages
(vocatives: "Никитос, ты где?"). An LLM reads a sample and extracts how the person is addressed.

Read-only over the backup store. Writes data/aliases-tier2.json. Never touches the graph or feeder.
Bounded + low-concurrency so it doesn't starve the backfill's DeepSeek budget. Stdlib only (urllib).

Policy: only labels that are a SINGLE token (the opaque ones) are sent to the LLM; multi-token labels
are assumed to already be real names (Tier-1 covers their aliases). Auto-apply requires high
confidence AND not-a-group AND label-is-not-already-the-real-name; everything else is listed for review.
"""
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
OUT = os.path.join(ROOT, "data", "aliases-tier2.json")
SECRETS = os.path.join(ROOT, "secrets.env")

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"   # Haiku — DeepSeek returned empty JSON on some chats
MODEL = os.environ.get("INFER_MODEL", "claude-haiku-4-5-20251001")
MAX_MSGS = 80          # sample size per chat
MAX_CHARS = 6000       # transcript budget per prompt
CONCURRENCY = 2        # keep low so the backfill keeps its API headroom
AUTO_APPLY_CONF = 0.80

# A title that names a group, not a person: words from this installation's own group titles
# (config/rules/chat_titles.json, group_title_words) and marks no personal name carries (#, quotes,
# a pipe, a year). Whether a chat is 1:1 is decided by its messages (is_private_one_to_one).
GROUP_RE = re.compile("|".join(list(settings.rules("chat_titles").get("group_title_words", []))
                               + [r'#|"|\||\d{4}']))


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


def tokens(name: str) -> list[str]:
    return [t for t in re.split(r"[_\s]+", name) if t]


def is_private_one_to_one(path: str) -> bool:
    """True ONLY for a 1:1 private chat: PeerID is a UserID and there are at most 2 distinct senders
    (me + the other person). Supergroups/channels carry PeerID.ChannelID/ChatID (and many senders) — a
    group has no single 'partner', so inferring an owner name from it is meaningless and corrupts data.
    (This is the check that was missing: «Paper Boats» is a group of several people, not one person.)"""
    senders = set()
    for fn in os.listdir(path):
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(path, fn), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue                            # tolerate a corrupt/unreadable day file
        for m in data.get("messages", []):
            r = m.get("raw") or {}
            pid = r.get("PeerID") or {}
            if "ChannelID" in pid or "ChatID" in pid:
                return False                # supergroup / channel
            sid = (r.get("FromID") or {}).get("UserID")
            if sid is not None:
                senders.add(sid)
            if len(senders) > 2:
                return False                # too many people to be a 1:1
    return True


def candidate_chats() -> list[tuple[str, str, str]]:
    """(uid, label, path) for single-token, genuinely 1:1 private chats — opaque labels worth an LLM look."""
    out = []
    for d in sorted(os.listdir(STORE)):
        m = re.match(r"^(\d+)__(.+)$", d)
        if not m:
            continue
        uid, raw = m.group(1), m.group(2)
        name = raw.replace("_", " ")
        if GROUP_RE.search(name):
            continue
        # NOTE: previously restricted to single-token opaque labels; now scan ALL 1:1 chats so even
        # real-name-labeled people get their nicknames/diminutives detected (e.g. Донат -> Донч).
        if not is_private_one_to_one(os.path.join(STORE, d)):
            continue                        # skip groups/channels — they have no single owner
        out.append((uid, name, os.path.join(STORE, d)))
    return out


_NAMECUE = re.compile(r"[А-ЯЁ][а-яё]{2,}|[A-Z][a-z]{2,}")   # a capitalized word (possible name/vocative)


def _cue_score(text: str) -> int:
    """Rank a line by how likely it carries a name/vocative cue (so the sample isn't just media chatter)."""
    s = len(_NAMECUE.findall(text))
    if "," in text:                       # vocatives are usually comma-set: "Никитос, ты где?"
        s += 1
    return s


def read_transcript(path: str) -> str:
    """Compact two-speaker transcript: 'M:'=owner, 'T:'=other. Vocative-biased sample (not just the
    first N), so name cues actually make it into the LLM's window."""
    msgs = []
    for fn in sorted(os.listdir(path)):
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(path, fn), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue                            # tolerate a corrupt/unreadable day file
        for msg in data.get("messages", []):
            raw = msg.get("raw") or {}
            text = (raw.get("Message") or "").strip()
            if not text:
                continue
            who = "M" if raw.get("Out") else "T"
            msgs.append((who, text[:200]))
    if not msgs:
        return ""
    # keep the most name-cue-rich lines, then restore chronological order for readability
    idx = sorted(range(len(msgs)), key=lambda i: _cue_score(msgs[i][1]), reverse=True)[:MAX_MSGS]
    chosen = [msgs[i] for i in sorted(idx)]
    return "\n".join(f"{who}: {text}" for who, text in chosen)[:MAX_CHARS]


PROMPT = """You are analyzing a private Telegram chat to identify the OTHER person (speaker "T").
The chat is labeled "{label}". This label may be the person's real name, a nickname, a codename, or a topic.

Lines marked "M:" are the ACCOUNT OWNER — the owner's name is {owner}, addressed as
{owner_forms} (people sometimes mishear or misspell it). Those are
the OWNER (M). NEVER return any of them as T's name. "T:" is the OTHER person you must identify.
People address each other by name (vocatives), e.g. "Никитос, ты где?". A vocative in an M: line names T;
a vocative in a T: line names M (the owner — IGNORE it). Also use how T signs off or introduces themselves.
Infer T's REAL first name + diminutives ONLY from cues that name T. If T's name is not clearly evident,
return real_name=null (do NOT guess, and do NOT fall back to the owner's name).
Preserve the original language/script of names. Do NOT invent a name that isn't supported by the text.

Transcript sample:
{transcript}

Respond with ONLY a JSON object:
{{"is_group": bool,               // true if this is clearly a group/topic, not a 1:1 person
  "label_is_real_name": bool,     // true if "{label}" is already this person's real name
  "real_name": string|null,       // best real name for T (with surname if evident), else null
  "diminutives": [string],        // nickname/diminutive forms seen (may be empty)
  "confidence": number,           // 0..1, how sure you are of real_name
  "evidence": string}}            // <=120 chars: the vocative(s) or cue you used
"""


def infer(label: str, transcript: str, key: str) -> dict:
    if not transcript.strip():
        return {"is_group": False, "label_is_real_name": False, "real_name": None,
                "diminutives": [], "confidence": 0.0, "evidence": "no text content"}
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
    for attempt in range(2):                    # one retry: covers transient HTTP errors AND empty bodies
        try:
            req = urllib.request.Request(
                ANTHROPIC_URL, data=body,
                headers={"x-api-key": key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as r:
                resp = json.load(r)
            content = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text").strip()
            m = re.search(r"\{.*\}", content, re.S)   # robust: pull the JSON object out of any prose
            return json.loads(m.group(0) if m else content)
        except (json.JSONDecodeError, urllib.error.URLError) as e:
            last_err = e
            if attempt == 0:
                time.sleep(1.0)
    raise last_err


def main() -> None:
    key = "" if settings.get("GLOBAL_AI_MODE") else load_key()
    cands = candidate_chats()
    print(f"{len(cands)} single-token candidate chats; querying {MODEL} (concurrency {CONCURRENCY})\n")
    results = {}

    def work(item):
        uid, label, path = item
        try:
            res = infer(label, read_transcript(path), key)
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
            if "error" in res:
                print(f"  ✗ {label}: {res['error']}")
            elif res.get("is_group"):
                print(f"  ~ {label}: (group/topic, skipped)")
            elif res.get("label_is_real_name"):
                print(f"  = {label}: already a real name (conf {res.get('confidence')})")
            else:
                rn = res.get("real_name")
                dim = ", ".join(res.get("diminutives") or [])
                print(f"  → {label}  =  {rn}  [{dim}]  conf={res.get('confidence')}  ({res.get('evidence','')})")

    # auto-apply table (high-confidence codename → real name)
    applied = {
        label: r["real_name"]
        for label, r in results.items()
        if not r.get("error") and not r.get("is_group") and not r.get("label_is_real_name")
        and r.get("real_name") and (r.get("confidence") or 0) >= AUTO_APPLY_CONF
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"                          # atomic: never leave a half-written aliases file
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"results": results, "auto_apply": applied}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, OUT)
    print(f"\nauto-apply (conf>={AUTO_APPLY_CONF}): {len(applied)} codename→name mappings")
    for k, v in applied.items():
        print(f"    {k} → {v}")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
