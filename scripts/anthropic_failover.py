#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Two-way failover of the bot between a Claude subscription and an Anthropic API key, for installs with both. Off
unless ANTHROPIC_FAILOVER=on in config/instance.env; then a host job runs `run` every minute (runner = "host" in
config/jobs.toml: a systemd user timer or a cron line on the host, which ./install does not set up).

    anthropic_failover.py run                       one step of the state machine (what the timer runs)
    anthropic_failover.py status                    the state, the bot's actual Anthropic order, the last log lines
    anthropic_failover.py switch key|subscription   switch now by hand (backups, pins, notification; never during a
                                                    live call)

The bot (OpenClaw) has two Anthropic auth profiles: the subscription token (anthropic:manual) and the API key
(anthropic:default). Its auth order names one of them. When the subscription hits its usage limit (HTTP 429), the
bot stops answering until someone changes the order by hand; this does it.

On the subscription (every minute):
  * a limit signal: a 429 / rate-limit / usage-limit error from Anthropic in the bot's log since the last run, or
    OpenClaw's own bookkeeping putting the subscription profile in a rate-limit cooldown, or the test hook below;
    also a routine probe every 15 minutes, in case the log says nothing;
  * then a 1-token probe with the subscription token and the bot's own model. LEAVE_AFTER (2) probes in a row that
    answer 429 confirm the limit (a 200 between them starts over; a network error neither confirms nor clears);
  * confirmed: switch to the key — order = the key profile only, the sessions OpenClaw pinned to the subscription on
    its own are unpinned (pins the owner set by hand stay), the bot restarts — and tell the owner.
On the key:
  * at least MIN_ON_KEY (10 min) there, then a probe every 5 minutes, and also at :59, :00, :01 and :02 (a
    subscription's usage window resets on the hour);
  * one 200 switches back the same way (order = the subscription only, automatic pins to the key cleared) and tells
    the owner.
Never during a live call (`suslik-admin live status` exits 3): the switch waits and the next minute probes again.
Owner activity is no reason to wait. A switch never starts a bot that is not running.

The key's own health, while the bot is on it (when Anthropic answers "credit balance too low" for a few minutes until
an account's auto-reload lands, OpenClaw disables the key profile for 10 minutes and refuses the owner's messages
without asking Anthropic, so the bot looks dead well after the credit is back):
  * a billing signal: OpenClaw's bookkeeping holding the key in a billing disable or cooldown, or a line of its log
    with provider=anthropic and reason=billing since the last run;
  * then a 1-token probe with the key and the bot's model. A 200: OpenClaw's billing block on the key is cleared and,
    when more than RELOAD_MIN_LEFT of it was left, the bot gets an in-process restart (SIGUSR2, what its /restart
    does, ~15 s) so its in-memory copy of the block goes too — never during a live call, at most once per
    RELOAD_EVERY. A refusal (HTTP 400/401/402/403, Anthropic's own message): one Telegram alert to the owner with
    that message and the key's organization id; the probe repeats every minute while the signal lasts, and when the
    key answers again the owner is told once that it works. 429, 5xx and network errors only log. Nothing switches
    to any other model or provider: no paid fallback beyond this key.

Automations move too. OpenClaw binds every agent-turn automation (isolated, current or session-targeted) to the
inference account it was created or last edited with, and neither the auth order nor session pins move that binding
(after a switch to the key, jobs bound to the subscription keep hitting its 429 and time out; a session-targeted job
whose pin was cleared stops with "inference account was replaced"). So after each switch
(and every minute until it is done, at most JOB_TRIES times) every such job bound to the other Anthropic profile is
rebound with `openclaw automations edit <id> --model <provider/model>@<profile>`, the only way OpenClaw captures a
new account (a profile without a model is not a selection). Its model is kept: an explicit payload.model keeps its
model; a job that inherits its model is pinned to the model it runs (its session's override, else the model its
last run used, else the agent default) for the edit, then `--clear-model` gives it back its inheritance — which
keeps the new binding. The original payload.model of every job moved off the subscription is kept in the state
file, and on the way back it is restored exactly. Jobs made while on the key (bound to it) move back too, keeping
their model. Each job is read back afterwards; the owner's notification says how many moved and names any that
could not. `anthropic_failover.py jobs --to key|subscription --dry-run` lists what a move would change.

Every switch first backs up what it changes (openclaw.json, the order row, the usage stats row, the session rows
it unpins) under <state>/anthropic-failover-backups/; a failed switch restores them, starts the bot and retries with a
growing delay. State: <state>/anthropic-failover.json, log next to it (<state>: MYBOT_STATE_DIR, else
~/.local/state/suslik).

Settings (config/instance.env): ANTHROPIC_FAILOVER (on: the timer's `run` acts; anything else: it does nothing; the
by-hand commands work either way), ANTHROPIC_FAILOVER_SUBSCRIPTION_PROFILE and ANTHROPIC_FAILOVER_KEY_PROFILE (the
bot's two auth profiles; empty = anthropic:manual and anthropic:default), ANTHROPIC_FAILOVER_KEY_LABEL.

Test hook: while <state>/anthropic-failover.test-limit exists (and is under 30 minutes old) the
subscription probe answers with the code written in it (e.g. 429) without calling Anthropic, and it counts as a
limit signal; notifications are then marked [test]. ANTHROPIC_FAILOVER_TEST_PROBE=<code> does the same for one run.
Stdlib only.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from zoneinfo import ZoneInfo

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

HOME = os.path.expanduser("~")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIVE = settings.get("PROJECT_ROOT") or ROOT
OPENCLAW_DIR = settings.openclaw_home(LIVE)
PROJECT = settings.get("COMPOSE_PROJECT_NAME", "suslik")
OPENCLAW_CONTAINER = f"{PROJECT}-openclaw-gateway-1"
OPENCLAW_SERVICE = "openclaw-gateway"
SUSLIK_CONTAINER = settings.get("SUSLIK_GATEWAY_CONTAINER", "suslik-gateway")
STATE_DIR = os.environ.get("MYBOT_STATE_DIR") or f"{HOME}/.local/state/suslik"
NOTIFY_TELEGRAM = os.path.join(LIVE, "scripts", "notify-telegram.sh")
OWNER_TZ = settings.get("OWNER_TZ", "UTC")
STACK = os.path.join(LIVE, "scripts", "stack")    # picks the install's compose files (a bare docker-compose may not)


def enabled() -> bool:
    """ANTHROPIC_FAILOVER=on: the install has both a subscription and a key and wants the timer to switch them."""
    return settings.get("ANTHROPIC_FAILOVER", "").strip().lower() == "on"

SUBSCRIPTION = settings.get("ANTHROPIC_FAILOVER_SUBSCRIPTION_PROFILE") or "anthropic:manual"
KEY = settings.get("ANTHROPIC_FAILOVER_KEY_PROFILE") or "anthropic:default"
KEY_LABEL = settings.get("ANTHROPIC_FAILOVER_KEY_LABEL") or "the API key"   # how the owner calls the key
PROFILE_OF = {"subscription": SUBSCRIPTION, "key": KEY}

LEAVE_AFTER = 2                 # probes in a row answering 429 before the bot leaves the subscription
MIN_ON_KEY = 10 * 60            # seconds on the key before the subscription is probed again
KEY_PROBE_EVERY = 5             # minutes between probes while on the key
HOUR_EDGE = {59, 0, 1, 2}       # extra probes around the hour, when the subscription's window resets
ROUTINE_PROBE = 15 * 60         # on the subscription: a probe this often even with nothing in the log
LOG_LOOKBACK = 90               # seconds of the bot's log read on a first run (later: since the last run)
LOG_LOOKBACK_MAX = 10 * 60
TEST_HOOK_MAX_AGE = 30 * 60
KEEP_BACKUPS = 20
LOG_MAX_BYTES = 1_000_000
JOB_TRIES = 3                   # attempts (one a minute) to move the automations after a switch, then an alert

# What the bot logs when Anthropic refuses a call for a limit: the failed run's line with its provider field and the
# API's own answer (HTTP status, error type), never the wording of a message (docs/NO_VOCABULARIES.md), e.g.
#   [agent/embedded] embedded run agent end: runId=… isError=true model=claude-sonnet-5 provider=anthropic
#     error=… rawError=429 {"type":"error","error":{"type":"rate_limit_error",…}}
# OpenClaw's own bookkeeping of the same refusal (usage stats, below) is read from its state, not from the log.
ANSI = re.compile(r"\x1b\[[0-9;]*m")
PROVIDER_FIELD = re.compile(r"\bprovider=anthropic\b")
LIMIT_ANSWER = re.compile(r"\b429\b|\brate_limit_error\b")
# OpenClaw's classification of a refused call, as a field of its own log line, e.g.
#   [agent/embedded] auth profile failure state updated: runId=… profile=sha256:… provider=anthropic reason=billing …
BILLING_FIELD = re.compile(r"\breason=billing\b")
REFUSED = {"400", "401", "402", "403"}  # what a well-formed 1-token call gets from Anthropic when the account says no
RELOAD_MIN_LEFT = 90            # seconds of OpenClaw's billing block that make clearing it worth a bot restart
RELOAD_EVERY = 30 * 60          # at most one such restart in this many seconds


def owner_now(now: float) -> dt.datetime:
    try:
        return dt.datetime.fromtimestamp(now, ZoneInfo(OWNER_TZ))
    except Exception:  # noqa: BLE001  (an unknown zone name: UTC rather than no failover)
        return dt.datetime.fromtimestamp(now, dt.timezone.utc)


# ----------------------------------------------------------------------------- the state machine (pure)

@dataclass
class State:
    mode: str = "subscription"          # which credential the bot uses: "subscription" or "key"
    since: float = 0.0                  # when it started using it
    fails: int = 0                      # subscription probes in a row that answered 429
    pending: str | None = None          # a switch decided but not made yet (live call, bot down, failed attempt)
    last_probe: float = 0.0
    last_code: str = ""
    last_log_check: float = 0.0
    attempts: int = 0                   # failed switch attempts in a row
    retry_at: float = 0.0               # no new attempt before this
    held: str = ""                      # why the pending switch waits (logged once per reason)
    test: bool = False                  # on the key because of the test hook: the way back is marked [test] too
    jobs_mode: str = ""                 # the mode the automations were last moved to in full ("": not yet)
    job_tries: int = 0                  # attempts to move them to the current mode
    job_models: dict = dataclasses.field(default_factory=dict)   # job id -> payload.model before it left the subscription
    key_code: str = ""                  # the last key probe's answer
    key_alerted: float = 0.0            # when the owner was told Anthropic refuses the key (0: not told, or it works again)
    key_reload: float = 0.0             # the last restart that cleared a billing block from the bot's memory

    @classmethod
    def load(cls, path: str) -> "State | None":
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return None
        known = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in raw.items() if k in known})

    def save(self, path: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dataclasses.asdict(self), f, indent=1)
        os.replace(tmp, path)


def other(mode: str) -> str:
    return "key" if mode == "subscription" else "subscription"


def probe_reason(st: State, now: float, signal: str | None) -> str | None:
    """Why the subscription should be probed now, or None."""
    if st.pending:
        return f"switch to the {st.pending} pending"
    if st.mode == "subscription":
        if signal:
            return signal
        if st.fails:
            return "confirming the limit"
        if now - st.last_probe >= ROUTINE_PROBE:
            return "routine check"
        return None
    if now - st.since < MIN_ON_KEY:
        return None
    minute = owner_now(now).minute
    if minute % KEY_PROBE_EVERY == 0 or minute in HOUR_EDGE:
        return "scheduled"
    if st.last_probe < st.since + MIN_ON_KEY:
        return "minimum time on the key is over"
    return None


def after_probe(st: State, now: float, code: str) -> str | None:
    """Record a probe's answer; the switch it calls for ("key", "subscription") or None."""
    st.last_probe, st.last_code = now, code
    if st.mode == "subscription":
        if code == "429":
            st.fails += 1
            if st.fails >= LEAVE_AFTER:
                st.pending = "key"
        elif code == "200":
            st.fails, st.pending = 0, None
        # anything else (a network error, 5xx, 401) neither confirms nor clears the limit
    else:
        # back only on a fresh 200; a pending return is dropped by anything else
        st.pending = "subscription" if code == "200" else None
    if not st.pending:
        st.held = ""
    return st.pending


def entered(st: State, mode: str, now: float) -> None:
    st.mode, st.since, st.last_log_check = mode, now, now     # the log before the switch says nothing about after it
    st.fails, st.pending, st.attempts, st.retry_at, st.held = 0, None, 0, 0.0, ""
    st.jobs_mode, st.job_tries = "", 0                           # the automations follow
    st.key_code, st.key_alerted = "", 0.0                        # the key's health is watched only while on it


# ----------------------------------------------------------------------------- automations (pure)

@dataclass
class Job:
    """An agent-turn automation bound to an Anthropic profile, as OpenClaw stores it."""
    id: str
    name: str
    model: str | None                   # payload.model; None = inherits
    profile: str                        # inferenceBinding.profileId
    session: str = ""                   # the session it runs in (its model is the job's when it inherits)
    agent: str = "main"


@dataclass
class Move:
    job: Job
    want: str | None                    # payload.model when done (None = inherits)
    edits: list                         # each a --model value, or None for --clear-model


def strip_profile(model: str) -> str:
    """'anthropic/claude-opus-5-5@anthropic:manual' -> 'anthropic/claude-opus-5-5' (OpenClaw's model@profile)."""
    at = model.find("@", model.rfind("/") + 1)
    return model[:at] if at > 0 else model


def plan_moves(jobs: list[Job], mode: str, records: dict, effective) -> list[Move]:
    """The edits that bind every job to `mode`'s profile, its model kept (records: models before the subscription
    was left, restored exactly on the way back). effective(job) -> the provider/model an inheriting job runs."""
    to = PROFILE_OF[mode]
    out = []
    for j in jobs:
        if mode == "key":
            if j.id in records:                      # moved before: its model as it was, without the profile
                want = strip_profile(records[j.id]) if records[j.id] else None
            elif j.profile == to:
                continue
            else:
                want = strip_profile(j.model) if j.model else None
            if j.profile == to and j.model == want:
                continue
        else:
            if j.id not in records and j.profile == to:
                continue
            want = records[j.id] if j.id in records else (strip_profile(j.model) if j.model else None)
            if j.profile == to and j.model == want:
                continue
        edits, now_model = [], j.model
        if j.profile != to:
            model = strip_profile(want) if want else effective(j)
            if not model:
                out.append(Move(j, want, []))       # nothing to pin it to: reported as failed
                continue
            now_model = f"{model}@{to}"
            edits.append(now_model)
        if want != now_model:
            edits.append(want)
        out.append(Move(j, want, edits))
    return out


def failed_attempt(st: State, now: float) -> None:
    st.attempts += 1
    st.retry_at = now + 60 * min(2 ** (st.attempts - 1), 30)


# ----------------------------------------------------------------------------- the bot's files

class Bot:
    """OpenClaw's config and databases on disk (paths only; nothing here talks to docker)."""

    def __init__(self, openclaw_dir: str = OPENCLAW_DIR):
        self.config = os.path.join(openclaw_dir, "openclaw.json")
        self.state_db = os.path.join(openclaw_dir, "state", "openclaw.sqlite")
        self.agent_db = os.path.join(openclaw_dir, "agents", "main", "agent", "openclaw-agent.sqlite")

    def read_config(self) -> dict:
        with open(self.config, encoding="utf-8") as f:
            return json.load(f)

    def write_config(self, c: dict) -> None:
        tmp = self.config + ".failover-tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(c, f, indent=2, ensure_ascii=False)
            f.write("\n")
        shutil.copymode(self.config, tmp)
        os.replace(tmp, self.config)

    def order(self) -> list[str]:
        return list(((self.read_config().get("auth") or {}).get("order") or {}).get("anthropic") or [])

    def mode(self) -> str:
        """Which credential the bot uses, by its configured order."""
        return "key" if self.order()[:1] == [KEY] else "subscription"

    def model(self) -> str:
        primary = (((self.read_config().get("agents") or {}).get("defaults") or {}).get("model") or {})
        primary = primary.get("primary") if isinstance(primary, dict) else primary
        if isinstance(primary, str) and primary.startswith("anthropic/"):
            return primary.split("/", 1)[1]
        return "claude-sonnet-5"

    def _ro(self, path: str) -> sqlite3.Connection:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)

    def profiles(self) -> dict:
        db = self._ro(self.state_db)
        try:
            row = db.execute("SELECT value_json FROM config_machine_state WHERE state_key = 'authProfiles.store'").fetchone()
        finally:
            db.close()
        return (json.loads(row[0]) if row else {}).get("profiles") or {}

    def token(self, profile: str = SUBSCRIPTION) -> str:
        p = self.profiles().get(profile) or {}
        return p.get("token") or p.get("key") or ""

    def usage(self, profile: str = SUBSCRIPTION) -> dict:
        db = self._ro(self.state_db)
        try:
            row = db.execute("SELECT value_json FROM config_machine_state WHERE state_key = 'authProfiles.state'").fetchone()
        finally:
            db.close()
        return ((json.loads(row[0]) if row else {}).get("usageStats") or {}).get(profile) or {}

    def jobs(self) -> list[Job]:
        """Agent-turn automations bound to an Anthropic profile (main-session jobs follow the main session instead)."""
        db = self._ro(self.state_db)
        try:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'cron_jobs'").fetchone():
                return []                            # an OpenClaw without automations
            rows = db.execute("SELECT job_json FROM cron_jobs").fetchall()
        finally:
            db.close()
        out = []
        for (raw,) in rows:
            j = json.loads(raw)
            payload, binding = j.get("payload") or {}, j.get("inferenceBinding") or {}
            target = str(j.get("sessionTarget") or "isolated")
            if payload.get("kind") != "agentTurn" or target == "main" or j.get("runtimeAuthority"):
                continue
            if binding.get("provider") != "anthropic" or not binding.get("profileId"):
                continue
            agent = j.get("agentId") or "main"
            session = (target[len("session:"):] if target.startswith("session:")
                       else j.get("sessionKey") or "" if target == "current" else f"agent:{agent}:cron:{j['id']}")
            out.append(Job(j["id"], j.get("name") or j["id"], payload.get("model") or None, binding["profileId"], session, agent))
        return out

    def effective_model(self, job: Job) -> str:
        """The provider/model an inheriting job runs: its session's own override, else what its last run used, else
        the agent's default ("" when none of them is an Anthropic model)."""
        try:
            db = self._ro(self.agent_db)
            try:
                row = db.execute("SELECT entry_json FROM session_nodes WHERE session_key = ?", (job.session,)).fetchone()
            finally:
                db.close()
            e = json.loads(row[0]) if row and row[0] else {}
        except (sqlite3.Error, ValueError):
            e = {}
        for provider, model in ((e.get("providerOverride"), e.get("modelOverride")), (e.get("modelProvider"), e.get("model"))):
            if provider == "anthropic" and model:
                return f"anthropic/{model}"
        c = self.read_config()
        agents = c.get("agents") or {}
        mine = next((a for a in agents.get("list") or [] if a.get("id") == job.agent), {})
        primary = mine.get("model") or (agents.get("defaults") or {}).get("model") or {}
        primary = primary.get("primary") if isinstance(primary, dict) else primary
        return primary if isinstance(primary, str) and primary.startswith("anthropic/") else ""

    def agent_order(self) -> list[str]:
        db = self._ro(self.agent_db)
        try:
            row = db.execute("SELECT state_json FROM auth_profile_state WHERE state_key = 'primary'").fetchone()
        finally:
            db.close()
        return list(((json.loads(row[0]) if row else {}).get("order") or {}).get("anthropic") or [])


def limit_in_usage(stats: dict, now: float) -> bool:
    """OpenClaw's own bookkeeping says the profile is in a rate-limit cooldown or blocked by its subscription limit."""
    now_ms = now * 1000
    if stats.get("cooldownReason") == "rate_limit" and (stats.get("cooldownUntil") or 0) > now_ms:
        return True
    if stats.get("blockedReason") == "subscription_limit" and (stats.get("blockedUntil") or 0) > now_ms:
        return True
    return (stats.get("lastRateLimitAt") or 0) > now_ms - 2 * 60 * 1000


def limit_lines(log_text: str) -> list[str]:
    """The bot's log lines that report Anthropic refusing a call for a limit."""
    out = []
    for line in log_text.splitlines():
        line = ANSI.sub("", line)
        if PROVIDER_FIELD.search(line) and LIMIT_ANSWER.search(line):
            out.append(line.strip())
    return out


def billing_until(stats: dict, now: float) -> float:
    """When OpenClaw's billing disable, cooldown or block on a profile ends (epoch seconds); 0 when none is on."""
    until = 0
    for reason, end in (("disabledReason", "disabledUntil"), ("cooldownReason", "cooldownUntil"), ("blockedReason", "blockedUntil")):
        if stats.get(reason) == "billing" and (stats.get(end) or 0) > now * 1000:
            until = max(until, stats[end])
    return until / 1000


def billing_lines(log_text: str) -> list[str]:
    """The bot's log lines that classify a refused Anthropic call as a billing problem."""
    out = []
    for line in log_text.splitlines():
        line = ANSI.sub("", line)
        if PROVIDER_FIELD.search(line) and BILLING_FIELD.search(line):
            out.append(line.strip())
    return out


# ----------------------------------------------------------------------------- pins, order, usage (the bot is stopped)

def unpin(o, profile: str) -> int:
    """Drop automatic pins to `profile` from a session entry (in place); pins the owner set ("user") stay."""
    n = 0
    if isinstance(o, dict):
        if o.get("authProfileOverride") == profile and o.get("authProfileOverrideSource") != "user":
            for k in [k for k in o if k.startswith("authProfileOverride")]:
                del o[k]
            n += 1
        for v in o.values():
            n += unpin(v, profile)
    elif isinstance(o, list):
        for v in o:
            n += unpin(v, profile)
    return n


def pinned_rows(db: sqlite3.Connection, profile: str) -> list[tuple[str, str]]:
    """(session_key, entry_json) of every session entry that mentions `profile` as an override."""
    rows = db.execute("SELECT session_key, entry_json FROM session_nodes WHERE entry_json LIKE ? AND entry_json LIKE ?",
                      ("%authProfileOverride%", f"%{profile}%")).fetchall()
    return [(k, s) for k, s in rows if s]


def clear_pins(agent_db: str, profile: str) -> int:
    db = sqlite3.connect(agent_db, timeout=30)
    try:
        n = 0
        for key, s in pinned_rows(db, profile):
            d = json.loads(s)
            k = unpin(d, profile)
            if k:
                db.execute("UPDATE session_nodes SET entry_json = ? WHERE session_key = ?", (json.dumps(d, separators=(",", ":")), key))
                n += k
        db.commit()
        return n
    finally:
        db.close()


COOLDOWN_FIELDS = ("cooldownUntil", "cooldownReason", "cooldownClassification", "cooldownModel", "blockedUntil",
                   "blockedReason", "blockedSource", "blockedModel", "blockedScope", "disabledUntil", "disabledReason")


def clear_cooldown(state_db: str, profile: str) -> bool:
    """The probe just proved `profile` answers: drop OpenClaw's cooldown on it, so the bot uses it at once."""
    db = sqlite3.connect(state_db, timeout=30)
    try:
        row = db.execute("SELECT value_json FROM config_machine_state WHERE state_key = 'authProfiles.state'").fetchone()
        if not row:
            return False
        d = json.loads(row[0])
        stats = (d.get("usageStats") or {}).get(profile)
        if not stats or not any(k in stats for k in COOLDOWN_FIELDS):
            return False
        for k in COOLDOWN_FIELDS:
            stats.pop(k, None)
        stats["errorCount"] = 0
        stats.pop("failureCounts", None)
        db.execute("UPDATE config_machine_state SET value_json = ?, updated_at_ms = ? WHERE state_key = 'authProfiles.state'",
                   (json.dumps(d, separators=(",", ":")), int(time.time() * 1000)))
        db.commit()
        return True
    finally:
        db.close()


def snapshot(bot: Bot, leaving: str, bdir: str) -> None:
    """Back up everything a switch changes, before it changes it."""
    os.makedirs(bdir, exist_ok=True)
    shutil.copy2(bot.config, os.path.join(bdir, "openclaw.json"))
    db = sqlite3.connect(f"file:{bot.agent_db}?mode=ro", uri=True, timeout=30)
    try:
        order = db.execute("SELECT state_json FROM auth_profile_state WHERE state_key = 'primary'").fetchone()
        pins = pinned_rows(db, leaving)
    finally:
        db.close()
    sdb = sqlite3.connect(f"file:{bot.state_db}?mode=ro", uri=True, timeout=30)
    try:
        usage = sdb.execute("SELECT value_json FROM config_machine_state WHERE state_key = 'authProfiles.state'").fetchone()
    finally:
        sdb.close()
    with open(os.path.join(bdir, "rows.json"), "w", encoding="utf-8") as f:
        json.dump({"auth_profile_state": order[0] if order else None,
                   "authProfiles.state": usage[0] if usage else None,
                   "session_nodes": pins}, f)


def restore(bot: Bot, bdir: str) -> None:
    shutil.copy2(os.path.join(bdir, "openclaw.json"), bot.config)
    with open(os.path.join(bdir, "rows.json"), encoding="utf-8") as f:
        rows = json.load(f)
    db = sqlite3.connect(bot.agent_db, timeout=30)
    try:
        if rows["auth_profile_state"] is not None:
            db.execute("UPDATE auth_profile_state SET state_json = ? WHERE state_key = 'primary'", (rows["auth_profile_state"],))
        for key, s in rows["session_nodes"]:
            db.execute("UPDATE session_nodes SET entry_json = ? WHERE session_key = ?", (s, key))
        db.commit()
    finally:
        db.close()
    if rows["authProfiles.state"] is not None:
        sdb = sqlite3.connect(bot.state_db, timeout=30)
        try:
            sdb.execute("UPDATE config_machine_state SET value_json = ? WHERE state_key = 'authProfiles.state'", (rows["authProfiles.state"],))
            sdb.commit()
        finally:
            sdb.close()


def prune_backups(root: str, keep: int = KEEP_BACKUPS) -> None:
    try:
        dirs = sorted(d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d)))
    except OSError:
        return
    for d in dirs[:-keep]:
        shutil.rmtree(os.path.join(root, d), ignore_errors=True)


# ----------------------------------------------------------------------------- the host (docker, Anthropic, notifications)

def sh(argv: list[str], timeout: int = 120, cwd: str | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False, cwd=cwd)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(argv, 124, "", str(e))


class Host:
    """Everything outside the files: docker, the Anthropic probe, notifications. Faked in the tests."""

    def __init__(self, bot: Bot, hook_file: str):
        self.bot = bot
        self.hook_file = hook_file

    def test_code(self, now: float) -> str | None:
        env = os.environ.get("ANTHROPIC_FAILOVER_TEST_PROBE", "").strip()
        if env:
            return env
        try:
            age = now - os.path.getmtime(self.hook_file)
            with open(self.hook_file, encoding="utf-8") as f:
                code = f.read().strip() or "429"
        except OSError:
            return None
        if age > TEST_HOOK_MAX_AGE:
            try:
                os.remove(self.hook_file)
            except OSError:
                pass
            return None
        return code

    def probe(self, now: float) -> str:
        """A 1-token Messages call with the subscription token and the bot's model: "200", "429", … or "err"."""
        fake = self.test_code(now)
        if fake:
            return fake
        try:
            token = self.bot.token(SUBSCRIPTION)
            model = self.bot.model()
        except (OSError, ValueError, sqlite3.Error):
            return "err"
        if not token:
            return "no-token"
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", method="POST",
                                     data=json.dumps(dict(model=model, max_tokens=1,
                                                          system="You are Claude Code, Anthropic's official CLI for Claude.",
                                                          messages=[dict(role="user", content="hi")])).encode(),
                                     headers={"authorization": "Bearer " + token, "anthropic-version": "2023-06-01",
                                              "anthropic-beta": "oauth-2025-04-20", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return str(r.status)
        except urllib.error.HTTPError as e:
            return str(e.code)
        except Exception:  # noqa: BLE001
            return "err"

    def probe_key(self, now: float) -> tuple[str, str, str]:
        """A 1-token Messages call with the API key and the bot's model: (code, Anthropic's error type and message,
        the organization id the key belongs to). code is "200", "400", … or "err"."""
        try:
            key = self.bot.token(KEY)
            model = self.bot.model()
        except (OSError, ValueError, sqlite3.Error):
            return "err", "", ""
        if not key:
            return "no-key", "", ""
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", method="POST",
                                     data=json.dumps(dict(model=model, max_tokens=1,
                                                          messages=[dict(role="user", content="hi")])).encode(),
                                     headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                              "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return str(r.status), "", r.headers.get("anthropic-organization-id") or ""
        except urllib.error.HTTPError as e:
            try:
                err = (json.loads(e.read() or b"{}").get("error") or {})
                detail = f"{err.get('type', '')}: {err.get('message', '')}".strip(": ")
            except (ValueError, AttributeError, OSError):
                detail = ""
            return str(e.code), detail[:300], e.headers.get("anthropic-organization-id") or ""
        except Exception:  # noqa: BLE001
            return "err", "", ""

    def reload_bot(self) -> bool:
        """The bot's own in-process restart (SIGUSR2, what /restart sends; tini passes it on): it reloads its auth state
        from disk in ~15 s and keeps the container. True when it is running and healthy afterwards."""
        if sh(["docker", "kill", "--signal", "USR2", OPENCLAW_CONTAINER], timeout=30).returncode != 0:
            return False
        time.sleep(20)
        for _ in range(20):
            r = sh(["docker", "inspect", "-f", "{{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{end}}",
                    OPENCLAW_CONTAINER], timeout=30)
            if r.stdout.strip() in ("true healthy", "true"):
                return True
            time.sleep(3)
        return False

    def bot_log(self, since: float) -> str:
        r = sh(["docker", "logs", "--since", str(int(since)), OPENCLAW_CONTAINER], timeout=60)
        return (r.stdout or "") + (r.stderr or "") if r.returncode == 0 else ""

    def bot_running(self) -> bool:
        r = sh(["docker", "inspect", "-f", "{{.State.Running}}", OPENCLAW_CONTAINER], timeout=30)
        return r.returncode == 0 and r.stdout.strip() == "true"

    def live_call(self) -> str:
        """"clear", "live" or "unknown" (the Suslik gateway could not tell)."""
        ps = sh(["docker", "ps", "--filter", f"name=^{SUSLIK_CONTAINER}$", "--format", "{{.Names}}"], timeout=30)
        if ps.returncode == 0 and not ps.stdout.strip():
            return "clear"                      # no gateway, no live call
        r = sh(["docker", "exec", SUSLIK_CONTAINER, "suslik-admin", "live", "status"], timeout=30)
        if r.returncode == 3:
            return "live"
        if r.returncode != 0:
            return "unknown"
        try:
            return "live" if int(json.loads(r.stdout)["active"]) > 0 else "clear"
        except (ValueError, KeyError, TypeError):
            return "unknown"

    def stop_bot(self) -> bool:
        return sh(["docker", "stop", "-t", "60", OPENCLAW_CONTAINER], timeout=120).returncode == 0

    def start_bot(self) -> bool:
        if sh(["docker", "start", OPENCLAW_CONTAINER], timeout=120).returncode != 0:
            return False
        # OpenClaw checks its SQLite files before listening. Docker can mark
        # the running container unhealthy during this check on larger installs.
        deadline = time.monotonic() + 360
        while time.monotonic() < deadline:
            r = sh(["docker", "inspect", "-f",
                    "{{if and .State.Running .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}",
                    OPENCLAW_CONTAINER], timeout=30)
            status = r.stdout.strip() if r.returncode == 0 else ""
            if status in ("healthy", "running"):    # "running" for a container without a health check
                return True
            if status in ("exited", "dead"):
                return False
            time.sleep(3)
        return False

    def order_set(self, profile: str) -> tuple[bool, str]:
        """`openclaw models auth order set` in a one-off container (it needs the gateway stopped)."""
        r = sh([STACK, "run", "--rm", "--no-deps", "-T", "--name", f"oc-failover-{os.getpid()}", OPENCLAW_SERVICE,
                "sh", "-c", f"openclaw models auth order set --provider anthropic {profile}"], timeout=300, cwd=LIVE)
        out = "\n".join(line for line in (r.stdout + r.stderr).splitlines()
                        if not re.search(r"Deprecation|trace-deprecation|could not be verified|\x1b\[", line))
        return r.returncode == 0, out.strip()

    def job_edit(self, job_id: str, model: str | None) -> tuple[bool, str]:
        """`openclaw automations edit` through the running gateway: --model <model> (model@profile binds the job to that
        profile), or --clear-model for None."""
        args = ["--model", model] if model else ["--clear-model"]
        r = sh(["docker", "exec", OPENCLAW_CONTAINER, "openclaw", "automations", "edit", job_id, *args], timeout=120)
        return r.returncode == 0, (r.stderr or r.stdout)[-300:]

    def notify(self, title: str, body: str, dedupe: str) -> bool:
        r = sh(["docker", "exec", OPENCLAW_CONTAINER, "python3", "/home/node/.openclaw/skills/suslik-notify/notify.py",
                "--title", title, "--body", body, "--kind", "info", "--priority", "high", "--dedupe", dedupe], timeout=60)
        if r.returncode == 0 and "✅" in r.stdout:
            return True
        return self.alert(f"{title}\n{body}")

    def alert(self, text: str) -> bool:
        return sh([NOTIFY_TELEGRAM, text], timeout=60).returncode == 0


# ----------------------------------------------------------------------------- one run

class Failover:
    def __init__(self, bot: Bot | None = None, host: Host | None = None, state_dir: str = STATE_DIR):
        self.state_dir = state_dir
        self.state_file = os.path.join(state_dir, "anthropic-failover.json")
        self.log_file = os.path.join(state_dir, "anthropic-failover.log")
        self.lock_file = os.path.join(state_dir, "anthropic-failover.lock")
        self.hook_file = os.path.join(state_dir, "anthropic-failover.test-limit")
        self.backups = os.path.join(state_dir, "anthropic-failover-backups")
        self.bot = bot or Bot()
        self.host = host or Host(self.bot, self.hook_file)

    def log(self, msg: str) -> None:
        os.makedirs(self.state_dir, exist_ok=True)
        try:
            if os.path.getsize(self.log_file) > LOG_MAX_BYTES:
                with open(self.log_file, encoding="utf-8", errors="replace") as f:
                    keep = f.readlines()[-2000:]
                with open(self.log_file, "w", encoding="utf-8") as f:
                    f.writelines(keep)
        except OSError:
            pass
        with open(self.log_file, "a", encoding="utf-8") as f:
            f.write(f"[{dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M:%S}Z] {msg}\n")

    def signal(self, st: State, now: float) -> str | None:
        """A sign that the subscription is limited, or None."""
        if self.host.test_code(now):
            return "test hook"
        since = max(st.last_log_check, now - LOG_LOOKBACK_MAX) if st.last_log_check else now - LOG_LOOKBACK
        st.last_log_check = now
        lines = limit_lines(self.host.bot_log(since))
        if lines:
            return f"limit error in the bot's log: {lines[-1][:240]}"
        try:
            if limit_in_usage(self.bot.usage(SUBSCRIPTION), now):
                return "the bot put the subscription in a rate-limit cooldown"
        except (OSError, ValueError, sqlite3.Error):
            pass
        return None

    def run(self, now: float | None = None) -> State:
        now = time.time() if now is None else now
        try:
            if KEY not in self.bot.profiles():
                return State()                       # no API key profile: nothing to fail over to
            actual = self.bot.mode()
        except (OSError, ValueError, sqlite3.Error) as e:
            self.log(f"cannot read the bot's auth: {e}")
            return State()
        st = State.load(self.state_file)
        if st is None:
            st = State(mode=actual, since=now)
            self.log(f"started; the bot is on the {actual}")
        elif st.mode != actual:
            self.log(f"the bot's order was changed outside this script: it is on the {actual} now")
            entered(st, actual, now)
        signal = self.signal(st, now) if st.mode == "subscription" else None
        reason, target = probe_reason(st, now, signal), None
        if reason:
            code = self.host.probe(now)
            was = st.fails
            target = after_probe(st, now, code)
            if code != "200" or was or st.mode == "key" and target:
                self.log(f"probe ({reason}): the subscription answered {code}"
                         + (f"; {st.fails}/{LEAVE_AFTER} in a row" if st.mode == "subscription" and code == "429" else ""))
            elif signal:
                self.log(f"probe ({reason}): the subscription answered 200; nothing to do")
            if target:
                self.try_switch(st, target, now, test=bool(self.host.test_code(now)) or st.test)
        if st.jobs_mode != st.mode and not (reason and target) and self.host.bot_running():
            moved, failed = self.move_jobs(st, now)
            if failed and st.jobs_mode == st.mode:
                self.host.alert(f"{len(failed)} automations could not be moved to the {st.mode}: {', '.join(failed)}.")
        if st.mode == "key" and not (reason and target):
            self.key_health(st, now)
        st.save(self.state_file)
        return st

    def key_signal(self, st: State, now: float) -> tuple[str | None, float]:
        """(why the key should be probed now, or None; when OpenClaw's billing block on it ends, 0 when none)."""
        try:
            until = billing_until(self.bot.usage(KEY), now)
        except (OSError, ValueError, sqlite3.Error):
            until = 0
        since = max(st.last_log_check, now - LOG_LOOKBACK_MAX) if st.last_log_check else now - LOG_LOOKBACK
        st.last_log_check = now
        lines = billing_lines(self.host.bot_log(since))
        if until:
            return f"the bot holds the key in a billing block until {owner_now(until):%H:%M}", until
        if lines:
            return f"billing error in the bot's log: {lines[-1][:240]}", 0
        if st.key_alerted:
            return "the key was refused before", 0
        return None, 0

    def key_health(self, st: State, now: float) -> None:
        """On the key: a billing signal -> probe the key; it works -> clear the bot's billing block (and its memory of
        it); refused -> one alert to the owner (see the module docstring)."""
        why, until = self.key_signal(st, now)
        if not why:
            return
        code, detail, org = self.host.probe_key(now)
        changed, st.key_code = code != st.key_code, code
        if code == "200":
            cleared = clear_cooldown(self.bot.state_db, KEY)
            note = ""
            if cleared and until - now > RELOAD_MIN_LEFT:
                if now - st.key_reload < RELOAD_EVERY:
                    note = "; the bot was restarted for this less than 30 min ago, so it waits for its block to end"
                elif self.host.live_call() != "clear":
                    note = "; not restarting the bot during a live call, its block ends by itself"
                elif not self.host.bot_running():
                    note = "; the bot is not running"
                else:
                    st.key_reload = now
                    ok = self.host.reload_bot()
                    note = "; bot restarted in-process to drop it from memory" + ("" if ok else " (it did not report healthy)")
            self.log(f"key check ({why}): the key answered 200" + ("; the bot's billing block on it cleared" if cleared else "") + note)
            if st.key_alerted:
                st.key_alerted = 0.0
                self.host.alert(f"{KEY_LABEL} works again ({owner_now(now):%H:%M}); the bot is using it.")
            return
        if changed or code in REFUSED and not st.key_alerted:
            self.log(f"key check ({why}): the key answered {code}" + (f" ({detail})" if detail else "")
                     + (f", organization {org}" if org else ""))
        if code in REFUSED and not st.key_alerted:
            st.key_alerted = now
            sent = self.host.alert(
                f"The bot is on {KEY_LABEL} (your Claude subscription is at its limit) and Anthropic refuses it: "
                f"HTTP {code}" + (f" — {detail}" if detail else "") + "." + (f" Key's organization: {org}." if org else "")
                + " Check Billing at console.anthropic.com for that organization. I test the key every minute and "
                "unblock the bot as soon as it answers; no other paid model is used.")
            self.log("owner alerted: the key is refused" if sent else "owner NOT alerted (Telegram failed)")

    def move_jobs(self, st: State, now: float, *, dry_run: bool = False) -> tuple[int, list[str]]:
        """Bind every agent-turn automation to the current mode's profile (see the module docstring); verified by
        reading each job back. (moved, names that failed). Gives up after JOB_TRIES attempts."""
        mode = st.mode
        try:
            jobs = self.bot.jobs()
        except (OSError, ValueError, sqlite3.Error) as e:
            self.log(f"automations unreadable: {e}")
            return 0, []
        moves = plan_moves(jobs, mode, st.job_models, self.bot.effective_model)
        if dry_run:
            for m in moves:
                steps = " then ".join(f"--model {e}" if e else "--clear-model" for e in m.edits) or "nothing to pin it to"
                print(f"{m.job.name} ({m.job.id[:8]}): bound to {m.job.profile}, model {m.job.model or 'inherited'} -> {steps}")
            print(f"{len(moves)} of {len(jobs)} agent-turn automations would move to the {mode}")
            return len(moves), []
        if mode == "key":
            for m in moves:
                st.job_models.setdefault(m.job.id, m.job.model)
        failed = []
        for m in moves:
            for model in m.edits:
                ok, out = self.host.job_edit(m.job.id, model)
                if not ok:
                    self.log(f"automation {m.job.name} ({m.job.id[:8]}): edit {model or '--clear-model'} failed: {out}")
                    break
        after = {j.id: j for j in self.bot.jobs()}
        moved = 0
        for m in moves:
            j = after.get(m.job.id)
            if j is None:
                continue                             # deleted meanwhile
            if j.profile == PROFILE_OF[mode] and j.model == m.want:
                moved += 1
                if mode == "subscription":
                    st.job_models.pop(j.id, None)
            else:
                failed.append(m.job.name)
        if mode == "subscription":
            for jid in [k for k in st.job_models if k not in after]:
                del st.job_models[jid]               # deleted while on the key
        st.job_tries += 1
        if not failed or st.job_tries >= JOB_TRIES:
            st.jobs_mode, st.job_tries = mode, 0
        if moves:
            self.log(f"automations to the {mode}: {moved} moved" + (f", {len(failed)} FAILED: {', '.join(failed)}" if failed else ""))
        return moved, failed

    def hold(self, st: State, why: str) -> None:
        if st.held != why:
            self.log(f"switch to the {st.pending} held: {why}; retrying every minute")
        st.held = why

    def try_switch(self, st: State, target: str, now: float, *, test: bool = False) -> bool:
        if now < st.retry_at:
            self.hold(st, f"the last attempt failed, next one after {owner_now(st.retry_at):%H:%M}")
            return False
        live = self.host.live_call()
        if live != "clear":
            self.hold(st, "a live call is in progress" if live == "live" else "the live-call status is unknown")
            return False
        if not self.host.bot_running():
            self.hold(st, "the bot is not running")
            return False
        ok, detail = self.switch(target, now)
        if not ok:
            failed_attempt(st, now)
            self.log(f"switch to the {target} FAILED ({detail}); restored; attempt {st.attempts}")
            if st.attempts == 1:
                self.host.alert(f"Could not switch the bot to the {target} ({detail}). It is unchanged; retrying.")
            return False
        entered(st, target, now)
        st.test = test and target == "key"
        moved, failed = self.move_jobs(st, now)
        self.tell(target, now, test, moved, failed)
        return True

    def switch(self, target: str, now: float) -> tuple[bool, str]:
        to, leaving = PROFILE_OF[target], PROFILE_OF[other(target)]
        bdir = os.path.join(self.backups, f"{dt.datetime.fromtimestamp(now, dt.timezone.utc):%Y%m%dT%H%M%SZ}-to-{target}")
        try:
            snapshot(self.bot, leaving, bdir)
        except (OSError, sqlite3.Error) as e:
            return False, f"backup failed: {e}"
        prune_backups(self.backups)
        self.log(f"switching to the {target}: backup {bdir}")
        if not self.host.stop_bot():
            return False, "could not stop the bot"
        try:
            ok, out = self.host.order_set(to)
            if not ok:
                raise RuntimeError(f"order set failed: {out[-300:]}")
            if self.bot.agent_order() != [to]:
                raise RuntimeError(f"order is {self.bot.agent_order()} after order set")
            c = self.bot.read_config()
            c.setdefault("auth", {}).setdefault("order", {})["anthropic"] = [to]
            self.bot.write_config(c)
            pins = clear_pins(self.bot.agent_db, leaving)
            cooled = clear_cooldown(self.bot.state_db, to)
        except Exception as e:  # noqa: BLE001  (anything: put it all back and start the bot as it was)
            try:
                restore(self.bot, bdir)
            except Exception as e2:  # noqa: BLE001
                self.log(f"RESTORE FAILED from {bdir}: {e2}")
            self.host.start_bot()
            return False, str(e)
        started = self.host.start_bot()
        self.log(f"switched to the {target}: order {[to]}, {pins} automatic pins to {leaving} cleared"
                 + (f", cooldown on {to} cleared" if cooled else "") + ("" if started else "; the bot did not report healthy"))
        return True, ""

    def tell(self, target: str, now: float, test: bool, moved: int = 0, failed: list | None = None) -> None:
        at = f"{owner_now(now):%H:%M}"
        mark = "[test] " if test else ""
        jobs = f" ({moved} automation{'' if moved == 1 else 's'} too)" if moved else ""
        if target == "key":
            title = f"{mark}Claude subscription limit hit at {at}"
            body = f"Claude subscription limit hit at {at} — switched to {KEY_LABEL}{jobs}; switching back automatically."
        else:
            title = f"{mark}Back on your subscription"
            body = f"Back on your Claude subscription at {at}{jobs}; {KEY_LABEL} is off for the bot again."
        if failed:
            body += f" Not moved yet ({len(failed)}): {', '.join(failed)}; retrying."
        sent = self.host.notify(title, body, f"anthropic-failover-{target}-{int(now)}")
        self.log(f"owner notified: {title}" if sent else "owner NOT notified (notify and Telegram both failed)")

    def switch_by_hand(self, target: str, now: float | None = None) -> int:
        now = time.time() if now is None else now
        st = State.load(self.state_file) or State(mode=self.bot.mode(), since=now)
        if self.bot.mode() == target:
            print(f"the bot is already on the {target}")
            return 0
        st.pending = target
        st.retry_at = 0.0
        ok = self.try_switch(st, target, now)
        st.save(self.state_file)
        print(f"switched to the {target}" if ok else f"not switched: {st.held or 'see the log'}")
        return 0 if ok else 1

    def status(self) -> int:
        st = State.load(self.state_file)
        print(json.dumps(dataclasses.asdict(st) if st else None, indent=1))
        try:
            print(f"config order: {self.bot.order()}  agent order: {self.bot.agent_order()}")
        except (OSError, ValueError, sqlite3.Error) as e:
            print(f"order unreadable: {e}")
        try:
            with open(self.log_file, encoding="utf-8") as f:
                print("".join(f.readlines()[-15:]), end="")
        except OSError:
            pass
        return 0


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="anthropic_failover.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("status")
    s = sub.add_parser("switch")
    s.add_argument("target", choices=["key", "subscription"])
    j = sub.add_parser("jobs", help="move the automations to a mode's profile (default: the bot's current one)")
    j.add_argument("--to", choices=["key", "subscription"])
    j.add_argument("--dry-run", action="store_true", help="only list what would change")
    a = p.parse_args(argv)
    fo = Failover()
    if a.cmd == "status":
        return fo.status()
    if a.cmd == "jobs" and a.dry_run:
        st = State.load(fo.state_file) or State(mode=fo.bot.mode())
        st.mode = a.to or st.mode
        fo.move_jobs(st, time.time(), dry_run=True)
        return 0
    os.makedirs(fo.state_dir, exist_ok=True)
    with open(fo.lock_file, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0                                 # the previous minute's run is still switching
        if a.cmd == "switch":
            return fo.switch_by_hand(a.target)
        if a.cmd == "jobs":
            st = State.load(fo.state_file) or State(mode=fo.bot.mode())
            if a.to and a.to != fo.bot.mode():
                print(f"the bot is on the {fo.bot.mode()}: its automations go there too")
                return 2
            st.jobs_mode, st.job_tries = "", 0
            moved, failed = fo.move_jobs(st, time.time())
            st.save(fo.state_file)
            print(f"{moved} moved" + (f"; failed: {', '.join(failed)}" if failed else ""))
            return 1 if failed else 0
        if not enabled():
            return 0                                 # off (the default): the timer's run does nothing
        fo.run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
