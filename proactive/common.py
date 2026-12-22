# SPDX-License-Identifier: AGPL-3.0-only
"""Shared plumbing for the proactive host jobs: paths, config, time zone, LLM calls, Telegram send.

Everything is stdlib so the jobs run under /usr/bin/python3 like the other host timers.
Senders never print secrets; every sender has a dry-run that writes the exact message to a file.
"""
import fcntl
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

CODE = Path(__file__).resolve().parents[1]                       # this checkout (worktree or primary)
ROOT = Path(os.environ.get("BOT_ROOT") or CODE)                  # where the live data lives
SKILLS = CODE / "openclaw" / "skills"
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or str(CODE / "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

HOME_DIR = Path(settings.openclaw_home(ROOT))                    # the assistant's home: OPENCLAW_CONFIG_DIR, else ROOT/openclaw
os.environ.setdefault("PROACTIVE_DIR", str(HOME_DIR / "proactive"))
os.environ.setdefault("PEOPLE_DB", str(HOME_DIR / "people-registry" / "people.db"))
for _d in ("promises", "proactive", "people-registry"):
    sys.path.insert(0, str(SKILLS / _d))
sys.path.insert(0, str(CODE / "scripts"))

import promises_store  # noqa: E402
import proactive_config  # noqa: E402
import owner_zone  # noqa: E402

STATE = Path(os.environ["PROACTIVE_DIR"])
VAULT = Path(os.environ.get("VAULT_DIR") or settings.get("VAULT_HOST_DIR"))
MSYNC = Path(os.environ.get("MEETING_SYNC_DATA") or settings.get("MEETING_SYNC_DATA"))
DATA = ROOT / "data"
OWNER_TG_ID = os.environ.get("OWNER_TG_ID") or settings.get("TELEGRAM_OWNER_ID")

MODEL = settings.get("PROACTIVE_MODEL", "claude-sonnet-5")
PRICES = {"claude-sonnet-5": (2.0, 10.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-opus-5-5": (4.0, 20.0),
          "claude-haiku-4-5": (1.0, 5.0)}                        # $ per 1M input / output tokens
# Both endpoints can be moved (a gateway of your own; the install test's stand-ins).
ANTHROPIC_URL = (settings.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com").rstrip("/") + "/v1/messages"
TELEGRAM_API = (settings.get("TELEGRAM_API_ROOT") or "https://api.telegram.org").rstrip("/")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- config / state
def config() -> dict:
    return proactive_config.load()


def read_json(path: Path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


@contextmanager
def job_lock(name: str):
    """One instance per job; a second concurrent run exits quietly."""
    STATE.mkdir(parents=True, exist_ok=True)
    f = open(STATE / ("." + name + ".lock"), "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log(name + ": already running")
        sys.exit(0)
    try:
        yield
    finally:
        f.close()


# --------------------------------------------------------------------------- time zone
def resolve_tz(cfg: dict | None = None) -> str:
    """Config override, else the owner's current time zone (scripts/owner_zone.py: his override in the apps, the
    zone his devices report, his Google Calendar's, the last known), else the fallback."""
    cfg = cfg or config()
    tz = cfg.get("tz") or "auto"
    fallback = cfg.get("fallback_tz") or settings.get("OWNER_TZ", "UTC")
    if tz == "auto":
        try:
            tz = owner_zone.current(account=cfg.get("tz_account", ""), fallback=fallback,
                                    calendar_path=DATA / "calendar-settings.json")["zone"]
        except Exception:  # noqa: BLE001 - a broken file must not stop the brief
            tz = fallback
    try:
        ZoneInfo(tz)
    except Exception:
        tz = fallback
    rt = read_json(STATE / "runtime.json", {})
    if rt.get("tz") != tz:                       # lets the bot's skills use the same "today"
        write_json(STATE / "runtime.json", {**rt, "tz": tz})
    return tz


def now_local(tz: str) -> datetime:
    fake = os.environ.get("PROACTIVE_NOW")       # tests / samples: ISO timestamp
    if fake:
        d = datetime.fromisoformat(fake)
        return d.astimezone(ZoneInfo(tz)) if d.tzinfo else d.replace(tzinfo=ZoneInfo(tz))
    return datetime.now(ZoneInfo(tz))


def parse_instant(s: str, tz: str) -> datetime | None:
    """Calendar 'start' (RFC3339 or YYYY-MM-DD) -> aware datetime in tz. Dates become local midnight."""
    if not s:
        return None
    try:
        if len(s) == 10:
            return datetime.fromisoformat(s).replace(tzinfo=ZoneInfo(tz))
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(ZoneInfo(tz))
    except ValueError:
        return None


DAYS_INDEX = {d: i for i, d in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))}


def due_window(now: datetime, hhmm: str, hours: float = 4.0) -> bool:
    """True from hh:mm local until `hours` later (a late timer still fires; a day-late one doesn't)."""
    h, m = (int(x) for x in hhmm.split(":"))
    start = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return 0 <= (now - start).total_seconds() < hours * 3600


# --------------------------------------------------------------------------- secrets
def secret(name: str) -> str:
    try:
        for line in (ROOT / "secrets.env").read_text(encoding="utf-8").splitlines():
            m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
            if m and m.group(1) == name:
                return m.group(2).strip().strip('"').strip("'")
    except OSError:
        pass
    return os.environ.get(name, "")


# --------------------------------------------------------------------------- LLM
def spent_today() -> float:
    day = datetime.now(timezone.utc).date().isoformat()
    total = 0.0
    try:
        with open(STATE / "llm-usage.jsonl", encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if str(r.get("at", "")).startswith(day):
                    if r.get("unmetered"):
                        return float("inf")
                    total += float(r.get("usd") or 0)
    except OSError:
        pass
    return total


class LLMUnavailable(RuntimeError):
    pass


OPENAI_URL = (settings.get("OPENAI_BASE_URL") or "https://api.openai.com").rstrip("/") + "/v1/chat/completions"
OPENAI_MODEL = settings.get("PROACTIVE_OPENAI_MODEL", "gpt-5.2")
OPENAI_PRICES = {"gpt-5.2": (1.75, 14.0), "gpt-5-mini": (0.25, 2.0)}


def _post(url: str, body: dict, headers: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"content-type": "application/json", **headers})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            msg = e.read()[:300].decode("utf-8", "replace")
            if e.code in (429, 500, 502, 503, 529) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            raise LLMUnavailable("HTTP " + str(e.code) + ": " + msg) from None
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < 2:
                time.sleep(5)
                continue
            raise LLMUnavailable(str(e)) from None
    raise LLMUnavailable("no answer")


def _anthropic(key: str, model: str, system: str, user: str, schema: dict, max_tokens: int):
    body = {"model": model, "max_tokens": max_tokens, "system": system,
            "messages": [{"role": "user", "content": user}],
            "output_config": {"format": {"type": "json_schema", "schema": schema}}}
    if model == "claude-sonnet-5":
        body["thinking"] = {"type": "disabled"}      # short extraction/writing: no thinking spend
    else:
        body["output_config"]["effort"] = "low"      # models where thinking can't be disabled
    resp = _post(ANTHROPIC_URL, body, {"x-api-key": key, "anthropic-version": "2023-06-01"})
    usage = resp.get("usage") or {}
    pin, pout = PRICES.get(model, (4.0, 20.0))
    if resp.get("stop_reason") not in ("end_turn", "stop_sequence"):
        raise LLMUnavailable("stop_reason " + str(resp.get("stop_reason")))
    text = "".join(b.get("text", "") for b in resp.get("content") or [] if b.get("type") == "text")
    return text, usage.get("input_tokens", 0), usage.get("output_tokens", 0), (pin, pout)


def _openai(key: str, model: str, system: str, user: str, schema: dict, max_tokens: int):
    body = {"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "answer", "schema": schema, "strict": True}},
            "max_completion_tokens": max_tokens + 4000, "reasoning_effort": "low"}
    resp = _post(OPENAI_URL, body, {"authorization": "Bearer " + key})
    usage = resp.get("usage") or {}
    ch = (resp.get("choices") or [{}])[0]
    if ch.get("finish_reason") != "stop" or (ch.get("message") or {}).get("refusal"):
        raise LLMUnavailable("finish_reason " + str(ch.get("finish_reason")))
    return ((ch.get("message") or {}).get("content") or "", usage.get("prompt_tokens", 0),
            usage.get("completion_tokens", 0), OPENAI_PRICES.get(model, (2.0, 15.0)))


def providers() -> list[tuple[str, str]]:
    """[(provider, key)] in the order they are asked: AI_PROVIDER first when set, else Anthropic, then OpenAI."""
    have = {"anthropic": secret("ANTHROPIC_API_KEY"), "openai": secret("OPENAI_API_KEY")}
    first = (settings.get("AI_PROVIDER") or "").strip().lower()
    order = ([first] if first in have else []) + [p for p in ("anthropic", "openai") if p != first]
    return [(p, have[p]) for p in order if have[p]]


def llm_json(purpose: str, system: str, user: str, schema: dict, max_tokens: int = 4000,
             model: str | None = None) -> dict:
    """One JSON-schema call (Anthropic Messages or OpenAI Chat Completions, whichever has a key; the other
    when the first refuses); usage + cost appended to llm-usage.jsonl.

    Raises LLMUnavailable (no key, over the daily budget, API error) - callers degrade without it.
    """
    budget = float(config().get("llm_daily_budget_usd") or 0)
    if budget and spent_today() >= budget:
        raise LLMUnavailable("daily LLM budget reached")
    if settings.get("GLOBAL_AI_MODE"):
        sys.path.insert(0, str(Path(ROOT) / "graphiti-feeder"))
        import ai_route
        try:
            result = ai_route.complete(HOME_DIR / "state", system, user, schema)
            usage = result.get("usage") or {}
            tin, tout = usage.get("input", 0), usage.get("output", 0)
            usd = 0
            if settings.get("GLOBAL_AI_MODE").endswith("-key"):
                usd = (usage.get("cost") or {}).get("total")
                # Hold further budgeted paid work if metering was unavailable.
            STATE.mkdir(parents=True, exist_ok=True)
            with open(STATE / "llm-usage.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                    "purpose": purpose, "model": result["model"],
                                    "in": tin, "out": tout, "usd": usd, "unmetered": usd is None}) + "\n")
            return json.loads(result["text"])
        except (ValueError, KeyError, OSError, RuntimeError) as exc:
            raise LLMUnavailable("Selected model unavailable") from exc
    keys = providers()
    if not keys:
        raise LLMUnavailable("no ANTHROPIC_API_KEY or OPENAI_API_KEY")
    why = ""
    for name, key in keys:
        m = (model or MODEL) if name == "anthropic" else OPENAI_MODEL
        try:
            text, tin, tout, (pin, pout) = (_anthropic if name == "anthropic" else _openai)(
                key, m, system, user, schema, max_tokens)
        except LLMUnavailable as e:
            why = name + ": " + str(e)
            continue
        STATE.mkdir(parents=True, exist_ok=True)
        with open(STATE / "llm-usage.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "purpose": purpose,
                                "model": m, "in": tin, "out": tout,
                                "usd": round((tin * pin + tout * pout) / 1e6, 5)}) + "\n")
        try:
            return json.loads(text)
        except ValueError:
            why = name + ": non-JSON output"
    raise LLMUnavailable(why)


# --------------------------------------------------------------------------- Telegram
def esc(s) -> str:
    return html.escape(str(s or ""), quote=False)


def chunks(text: str, limit: int = 3900) -> list[str]:
    out, cur = [], ""
    for para in text.split("\n"):
        if len(cur) + len(para) + 1 > limit and cur:
            out.append(cur.rstrip("\n"))
            cur = ""
        cur += para + "\n"
    if cur.strip():
        out.append(cur.rstrip("\n"))
    return out


def telegram_configured() -> bool:
    return bool(secret("TELEGRAM_BOT_TOKEN") and OWNER_TG_ID)


def html_to_markdown(text: str) -> str:
    """Telegram HTML -> the Markdown the app's Inbox shows."""
    text = re.sub(r"</?(b|strong)>", "**", text)
    text = re.sub(r"</?(i|em)>", "_", text)
    text = re.sub(r"</?code>", "`", text)
    text = re.sub(r'<a\s+href="([^"]*)"\s*>(.*?)</a>',
                  lambda m: "[" + m.group(2) + "](" + html.unescape(m.group(1)) + ")", text, flags=re.S)
    return html.unescape(re.sub(r"<[^>]+>", "", text))


INBOX_TITLES = {"brief": "Morning brief", "brief-changes": "Changes to today", "nudges": "Nudges"}
_NOTIFY = "/home/node/.openclaw/skills/suslik-notify/notify.py"


def deliver_inbox(text: str, label: str, run=subprocess.run) -> None:
    """Put `text` into the Suslik app's Inbox through the gateway container's suslik-notify."""
    title = "Meeting digest" if label.startswith("digest ") else INBOX_TITLES.get(label, label.capitalize())
    day = now_local(resolve_tz()).strftime("%Y-%m-%d")
    project = settings.get("COMPOSE_PROJECT_NAME", "suslik")
    ps = run(["docker", "ps", "-q", "--filter", "label=com.docker.compose.project=" + project,
              "--filter", "label=com.docker.compose.service=openclaw-gateway"],
             capture_output=True, text=True, timeout=30)
    ids = (ps.stdout or "").split()
    if ps.returncode != 0 or not ids:
        raise RuntimeError("suslik-notify: the gateway container is not running")
    r = run(["docker", "exec", "-i", ids[0], "python3", _NOTIFY, "--title", title, "--body-file", "/dev/stdin",
             "--kind", "proactive", "--dedupe", label + "-" + day],
            input=html_to_markdown(text), capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError("suslik-notify: exit " + str(r.returncode) + ": " + (r.stderr or "")[:200])
    log(label + ": sent to the app's Inbox")


def deliver(text: str, *, dry_run: bool, out: str | None, label: str) -> None:
    """Send `text` (Telegram HTML) to the owner, or in dry-run write it verbatim to `out`.
    Without Telegram it goes to the Suslik app's Inbox."""
    if dry_run:
        path = Path(out or (Path.home() / "proactive-samples" / (label + ".txt")))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
        log(label + ": dry-run -> " + str(path))
        return
    if not telegram_configured():
        if "suslik" in settings.get_list("MODULES"):
            return deliver_inbox(text, label)
        raise RuntimeError("no Telegram and no Suslik app: nowhere to send")
    token = secret("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN missing")
    for part in chunks(text):
        body = urllib.parse.urlencode({"chat_id": OWNER_TG_ID, "text": part, "parse_mode": "HTML",
                                       "disable_web_page_preview": "true"}).encode()
        try:
            urllib.request.urlopen(TELEGRAM_API + "/bot" + token + "/sendMessage",
                                   data=body, timeout=30).read()
        except urllib.error.HTTPError as e:   # never echo the URL (it holds the token)
            raise RuntimeError("telegram HTTP " + str(e.code) + ": " +
                               e.read()[:200].decode("utf-8", "replace")) from None
    log(label + ": sent")


# --------------------------------------------------------------------------- people
_REG = None


def registry():
    global _REG
    if _REG is None:
        from people_registry import Registry
        _REG = Registry()
    return _REG


def owner() -> dict:
    """{'id', 'name', 'aliases', 'emails'} of the owner from the registry (fallbacks if absent)."""
    reg = registry()
    row = reg.db.execute("SELECT id FROM person WHERE is_owner=1 AND status='active' LIMIT 1").fetchone()
    if not row:
        return {"id": None, "name": settings.get("OWNER_NAME"), "aliases": settings.get_list("OWNER_ALIASES"), "emails": []}
    c = reg.card(row["id"])
    return {"id": c["id"], "name": c["name"], "aliases": c["aliases"],
            "emails": [i["value"] for i in c["identifiers"] if i["kind"] == "email"]}


def person_name(pid: str | None) -> str:
    if not pid:
        return ""
    p = registry().person(registry().resolve(pid) or pid)
    return p["display_name"] if p else ""
