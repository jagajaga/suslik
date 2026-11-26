#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The graph feeders' share of the owner's Claude subscription (GRAPH_LLM_PROVIDER=claude-subscription).

Owner, 2026-11-25: the feeders may use at most SUBSCRIPTION_FEEDER_SHARE_7D (0.20) of the subscription's 7-day
limit, counted as THEIR OWN share, whatever else uses the subscription (the bot shares it). The subscription's
answers carry only the weekly window (probe 2026-11-25; no 5-hour headers):

    anthropic-ratelimit-unified-7d-utilization   0.64        fraction of the week's limit, in 0.01 steps
    anthropic-ratelimit-unified-7d-reset         1795629600  unix seconds, when the window starts again
    anthropic-ratelimit-unified-status           allowed     `allowed_warning` from about 0.75 of the week is still
                                                             allowed; only `rejected` (or another limited
                                                             status) means the subscription is limiting

Attribution. One call moves the utilization by far less than its 0.01 step, so a call's own cost cannot be read,
and the reading flickers between neighbouring steps from one answer to the next. Every feeder response (any
process, any lane) is written to one shared state, which keeps the window's highest reading (peak_total). A
reading above that high-water mark is new use: the rise over the old mark is charged to the feeders, but only
while they are active (this response less than SUBSCRIPTION_ACTIVE_GAP_S after the previous feeder response).
A rise seen after a longer gap only moves the mark, uncharged, so what the bot used while the feeders were idle
is not theirs. The charges add up to at most the rise of the mark, and the share never exceeds
peak_total - baseline. It errs toward the feeders using less: whatever the bot
uses during a burst is charged to the feeders too (and the first call after a gap goes uncharged, which is a
fraction of one step).

Pauses (each until the weekly reset, logged once with the utilization and the resume time):
  * the feeders' share >= SUBSCRIPTION_FEEDER_SHARE_7D;
  * the total weekly utilization >= SUBSCRIPTION_HARD_STOP (0.95): the owner must never be locked out;
  * the unified status is a rejection (`rejected`, `limited`...), never `allowed_warning`: the owner (2026-11-25)
    gives the feeders their 0.20 whatever the warning says; the hard stop is the only other exception;
  * a 429: until the reset it names (else retry-after, else SUBSCRIPTION_429_BACKOFF_S); never retried sooner.
A new window (another 7d-reset) starts a fresh share with its own baseline.

State: one JSON file (SUBSCRIPTION_CAP_STATE, default /subcap/state.json, the host's data/graph-subcap/),
replaced atomically under an exclusive flock of its .lock, so every feeder container and lane shares it; host
scripts and the healthcheck read it without the lock. Notable changes go to events.jsonl beside it.

Standard library only: the host's lane scripts and scripts/healthcheck.py run it too:
    python3 graphiti-feeder/subscription_cap.py status [--state PATH]     one line; exit 2 while paused
"""

from __future__ import annotations

import fcntl
import json
import re
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path

H_UTIL = "anthropic-ratelimit-unified-7d-utilization"
H_RESET = "anthropic-ratelimit-unified-7d-reset"
H_STATUS = "anthropic-ratelimit-unified-status"
H_UNIFIED_RESET = "anthropic-ratelimit-unified-reset"

DEFAULT_STATE = "/subcap/state.json"
# The statuses that still allow calls. The subscription says `allowed_warning` from about 0.75 of the week; that
# is not a limit, so the feeders go on (the owner, 2026-11-25). Any other value pauses only when it is a rejection.
ALLOWED_STATUSES = frozenset({"allowed", "allowed_warning"})
WINDOW_SLACK_S = 3600          # a 7d-reset that moved by more than this is another window


class CapPaused(Exception):
    """The feeders must not call the subscription now. `until` is when they may again (unix seconds)."""

    def __init__(self, reason: str, until: float | None):
        super().__init__(f"{reason}; resumes {fmt_time(until)}")
        self.reason, self.until = reason, until


def fmt_time(ts: float | None) -> str:
    if not ts:
        return "unknown"
    return time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(ts))


def _float(v, default: float) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def owner_share(path) -> float | None:
    """The share the owner set in the app (owner-cap.json next to the state file, written by the Suslik server:
    {"cap": "35%"}), or None: then the settings' SUBSCRIPTION_FEEDER_SHARE_7D. A dollar cap is not a share."""
    try:
        cap = str(json.loads(Path(path).read_text(encoding="utf-8")).get("cap") or "")
    except (OSError, ValueError, AttributeError):
        return None
    m = re.fullmatch(r"(\d{1,3})%", cap.strip())
    return int(m.group(1)) / 100 if m and 1 <= int(m.group(1)) <= 100 else None


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self._share = _float(env.get("SUBSCRIPTION_FEEDER_SHARE_7D"), 0.20)
        self.hard_stop = _float(env.get("SUBSCRIPTION_HARD_STOP"), 0.95)
        self.active_gap = _float(env.get("SUBSCRIPTION_ACTIVE_GAP_S"), 300.0)
        self.backoff_429 = _float(env.get("SUBSCRIPTION_429_BACKOFF_S"), 1800.0)
        self.state = Path(env.get("SUBSCRIPTION_CAP_STATE") or DEFAULT_STATE)
        self.owner_file = Path(env.get("SUBSCRIPTION_CAP_OWNER") or self.state.parent / "owner-cap.json")
        self._owner = (0.0, None)

    @property
    def share_cap(self) -> float:
        """Read again at most every 10 s, so a pass that is running follows a cap the owner just lowered."""
        at, value = self._owner
        if time.time() - at > 10:
            value = owner_share(self.owner_file)
            self._owner = (time.time(), value)
        return value if value is not None else self._share


def read_state(path) -> dict:
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def is_rejected(status) -> bool:
    """Whether the unified status says the subscription refuses calls now: `rejected`, or another limited
    status. `allowed` and `allowed_warning` never are; neither is a missing or unknown non-limiting status."""
    if not status:
        return False
    s = str(status).strip().lower()
    if s in ALLOWED_STATUSES:
        return False
    return s.startswith("rejected") or "limit" in s


def pause_of(st: dict, cfg: Config, now: float, share: bool = True) -> tuple[str, float | None] | None:
    """(reason, until) when the feeders must wait now, else None. Pure: decided from the state alone.
    share=False leaves out the feeders' share (checked before each call: an episode that started under the cap
    finishes, which overshoots by a fraction of one 0.01 step; the next episode does not start)."""
    window = st.get("window")
    if st.get("backoff_until") and now < st["backoff_until"]:
        return ("the subscription answered 429", st["backoff_until"])
    if window is None or now >= window:
        return None                    # no reading yet, or the window has reset: the next answer re-bases
    if is_rejected(st.get("status")):
        return (f"the subscription's status is {st['status']!r}", st.get("unified_reset") or window)
    if _float(st.get("total"), 0.0) >= cfg.hard_stop:
        return (f"the week is at {st['total']:.2f} of its limit (hard stop {cfg.hard_stop:.2f})", window)
    if share and _float(st.get("share"), 0.0) >= cfg.share_cap - 1e-9:
        return (f"the feeders used {st['share']:.2f} of the week (cap {cfg.share_cap:.2f})", window)
    return None


def apply_response(st: dict, headers, cfg: Config, now: float) -> dict:
    """The state after one feeder response with these headers. Pure. Headers: any case-insensitive mapping
    (or a dict with lower-case keys)."""
    get = (lambda k: headers.get(k)) if hasattr(headers, "get") else (lambda k: None)
    st = dict(st)
    util, reset = get(H_UTIL), get(H_RESET)
    st["status"] = get(H_STATUS) or st.get("status")
    if get(H_UNIFIED_RESET):
        st["unified_reset"] = _float(get(H_UNIFIED_RESET), 0.0) or None
    st["calls"] = int(st.get("calls", 0)) + 1
    if util is None or reset is None:
        return st                      # no weekly signal on this answer: nothing to charge
    util, reset = _float(util, 0.0), _float(reset, 0.0)
    if st.get("window") is None or abs(reset - st["window"]) > WINDOW_SLACK_S:
        # A new weekly window (or the first answer): a fresh share, re-based on this reading.
        st.update(window=reset, baseline=util, share=0.0, last_util=util, last_t=now, started=now,
                  episodes=0, calls=1, charged_calls=0, peak_total=util)
    else:
        # High-water mark: the reading flickers between neighbouring 0.01 steps from one answer to the next
        # (2026-11-25 evening: 0.01, 0.02, 0.01, 0.02, ...), so only a rise above the window's highest reading so
        # far is new use; charged to the feeders only while they are active.
        gap = now - _float(st.get("last_t"), 0.0)
        peak = _float(st.get("peak_total"), max(_float(st.get("last_util"), util), _float(st.get("baseline"), util)))
        if util > peak:
            if gap <= cfg.active_gap:
                st["share"] = round(_float(st.get("share"), 0.0) + (util - peak), 4)
                st["charged_calls"] = int(st.get("charged_calls", 0)) + 1
            peak = util
        st["peak_total"] = peak
        st["last_util"], st["last_t"] = util, now
    st["total"] = util
    # The feeders never used more of the week than the week rose since its baseline.
    ceiling = round(max(0.0, _float(st.get("peak_total"), util) - _float(st.get("baseline"), 0.0)), 4)
    st["share"] = min(_float(st.get("share"), 0.0), ceiling)
    return st


def apply_429(st: dict, headers, cfg: Config, now: float) -> dict:
    """The state after a 429: no call before the reset the answer names, else retry-after, else the default."""
    get = (lambda k: headers.get(k)) if hasattr(headers, "get") else (lambda k: None)
    st = dict(st)
    until = _float(get(H_UNIFIED_RESET), 0.0) or _float(get(H_RESET), 0.0)
    if until <= now:
        ra = _float(get("retry-after"), 0.0)
        until = now + (ra if ra > 0 else cfg.backoff_429)
    st["backoff_until"] = max(until, _float(st.get("backoff_until"), 0.0))
    return st


class Cap:
    """The shared state of one host (every process, every lane)."""

    def __init__(self, cfg: Config | None = None, clock=None, log=None):
        self.cfg = cfg or Config()
        self.clock = clock or (lambda: time.time())
        self.log = log or (lambda msg: print(msg, file=sys.stderr, flush=True))

    @property
    def path(self) -> Path:
        return self.cfg.state

    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = str(self.path) + ".lock"
        try:
            lk = open(lock, "a+")
        except PermissionError:        # the feeders (root) made it; a host script (the owner) may still lock it
            lk = open(lock, "r")
        with lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lk, fcntl.LOCK_UN)

    def _write(self, st: dict) -> None:
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(st, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)

    def _event(self, **ev) -> None:
        try:
            with open(self.path.with_name("events.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": round(self.clock(), 1), **ev}, sort_keys=True) + "\n")
        except OSError:
            pass

    def state(self) -> dict:
        return read_state(self.path)

    def paused(self, share: bool = True) -> tuple[str, float | None] | None:
        return pause_of(self.state(), self.cfg, self.clock(), share)

    def check(self, share: bool = True) -> None:
        """Raise CapPaused when the feeders must wait now. A new pause is logged (once, by whoever sees it)."""
        now = self.clock()
        p = pause_of(self.state(), self.cfg, now, share)
        if p is None:
            return
        reason, until = p
        with self._locked():
            st = self.state()
            p = pause_of(st, self.cfg, now, share)
            if p is None:
                return
            reason, until = p
            if st.get("paused_reason") != reason or st.get("paused_until") != until:
                st.update(paused_reason=reason, paused_until=until, paused_at=now)
                self._write(st)
                self.log(f"subscription cap: feeders paused: {reason}; total {st.get('total')}, "
                         f"feeders' share {st.get('share')}; resume at {fmt_time(until)}")
                self._event(kind="pause", reason=reason, until=until, total=st.get("total"),
                            share=st.get("share"))
        raise CapPaused(reason, until)

    def record(self, headers) -> dict:
        """Account one feeder response (its rate-limit headers)."""
        now = self.clock()
        with self._locked():
            old = self.state()
            st = apply_response(old, headers, self.cfg, now)
            if st.get("paused_reason") and pause_of(st, self.cfg, now) is None:
                self.log(f"subscription cap: feeders resumed (total {st.get('total')}, "
                         f"feeders' share {st.get('share')})")
                self._event(kind="resume", total=st.get("total"), share=st.get("share"))
                st.pop("paused_reason", None), st.pop("paused_until", None), st.pop("paused_at", None)
            self._write(st)
        if st.get("window") != old.get("window"):
            self.log(f"subscription cap: weekly window until {fmt_time(st.get('window'))}, baseline "
                     f"{st.get('baseline')}")
            self._event(kind="window", window=st.get("window"), baseline=st.get("baseline"))
        elif st.get("peak_total") != old.get("peak_total") or st.get("share") != old.get("share"):
            self._event(kind="util", total=st.get("total"), share=st.get("share"), calls=st.get("calls"),
                        episodes=st.get("episodes"))
        return st

    def record_429(self, headers) -> dict:
        now = self.clock()
        with self._locked():
            st = apply_429(self.state(), headers, self.cfg, now)
            self._write(st)
        self.log(f"subscription cap: 429 from the subscription; no feeder call before "
                 f"{fmt_time(st['backoff_until'])}")
        self._event(kind="429", until=st["backoff_until"])
        return st

    def episode_done(self) -> None:
        """One episode extracted on the subscription in this window (episodes per 0.01 of the week)."""
        with self._locked():
            st = self.state()
            if st:
                st["episodes"] = int(st.get("episodes", 0)) + 1
                self._write(st)


def status_line(st: dict, cfg: Config, now: float) -> tuple[str, bool]:
    """One human line about the cap, and whether the feeders are paused."""
    if not st:
        return "subscription cap: no feeder call on the subscription yet", False
    p = pause_of(st, cfg, now)
    head = (f"feeders' share {_float(st.get('share'), 0):.2f} of {cfg.share_cap:.2f}, week at "
            f"{_float(st.get('total'), 0):.2f}, {st.get('episodes', 0)} episode(s) this window "
            f"(resets {fmt_time(st.get('window'))})")
    if p:
        return f"feeders paused by the subscription cap until {fmt_time(p[1])}: {p[0]} ({head})", True
    return f"subscription cap: {head}", False


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="subscription_cap.py")
    ap.add_argument("cmd", choices=["status"])
    ap.add_argument("--state", help="the state file (default $SUBSCRIPTION_CAP_STATE or data/graph-subcap/state.json)")
    a = ap.parse_args(argv)
    env = dict(os.environ)
    here = Path(__file__).resolve().parent.parent
    env["SUBSCRIPTION_CAP_STATE"] = a.state or env.get("SUBSCRIPTION_CAP_STATE") or str(here / "data/graph-subcap/state.json")
    cfg = Config(env)
    line, paused = status_line(read_state(cfg.state), cfg, time.time())
    print(line)
    return 2 if paused else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
