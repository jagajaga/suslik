#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Owner control socket. Only the authenticated app gateway may mint browser tickets."""
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import socketserver
import subprocess
import sys
import threading
import time

import ai_switch as ai
import ai_circle

DIRECTORY = Path(ai.host.STATE_DIR) / "ai-control"
SCRIPT = Path(__file__).resolve()
CODE = re.compile(r"[A-Z0-9-]{6,24}")


def accounts():
    settings = ai.host.settings.parse(ai.SETTINGS.read_text())
    bot = ai.host.Bot()
    profiles = bot.profiles()
    env = Path(settings.get("STATE_DIR") or ai.ROOT / "state") / "secrets/gateway.env"
    keys = set()
    if env.is_file():
        for line in env.read_text().splitlines():
            key, _, value = line.partition("=")
            if value.strip().strip("'\""):
                keys.add(key.strip())
    ready = []
    for mode in ai.MODES:
        key = ai.plan(mode)["model"].split("/")[0].upper() + "_API_KEY"
        try:
            if ai.choose_profile(profiles, mode) or (mode.endswith("-key") and key in keys):
                ready.append(mode)
        except ValueError:
            continue  # never guess which of several accounts to charge
    selected = settings.get("GLOBAL_AI_MODE")
    model = bot.read_config()["agents"]["defaults"]["model"]
    primary = model.get("primary") if isinstance(model, dict) else model
    chat = None
    if primary.startswith("anthropic/"):
        chat = "claude-key" if bot.mode() == "key" else "claude"
    return dict(ready=ready, selected=selected if selected in ai.MODES else None, chat=chat)


def pair(publish):
    # Exclude simultaneous CLI switches and automated billing changes.
    with (ai.BACKUPS.parent / "anthropic-failover.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if "codex" in accounts()["ready"]:
            return
        cmd = ["docker", "exec", ai.host.OPENCLAW_CONTAINER, "env", "-u", "OPENAI_API_KEY",
               "-u", "CODEX_API_KEY", "node", "/home/node/.openclaw/bin/connect-codex.mjs"]
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            for line in proc.stdout:
                try:
                    code = json.loads(line).get("code")
                except (ValueError, AttributeError):
                    continue
                if isinstance(code, str) and CODE.fullmatch(code):
                    publish(code)
            if proc.wait() or "codex" not in accounts()["ready"]:
                raise RuntimeError()


def select(mode, generation=None):
    # The CLI owns validation, locking and rollback, including during app restarts.
    args = [sys.executable, str(SCRIPT.with_name("ai_switch.py")), "use", mode]
    if generation:
        args.extend(["--from-generation", generation])
    subprocess.run(args,
                   check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


class Control:
    def __init__(self):
        self.lock = threading.Lock()
        self.tickets = {}
        self.sessions = {}
        self.busy = None
        self.owner = None
        self.code = None
        self.switching = None
        self.retry_after = 0

    def tick(self):
        with self.lock:
            if self.busy or time.monotonic() < self.retry_after:
                return
            rule = ai_circle.read()
            if not ai_circle.valid(rule) or not rule["enabled"] or not ai.SELECTION.is_file():
                return
            route = json.loads(ai.SELECTION.read_text())
            current = accounts()
            if route.get("mode") != current["selected"] or not route.get("generation"):
                return
            mode = ai_circle.target(rule, current)
            if not mode:
                return
            self.switching = dict(**current, circle=rule, target=mode)
            self.busy = "use"
            threading.Thread(target=self.run, args=({}, "use", mode, route["generation"]), daemon=True).start()

    def watch(self):
        while True:
            time.sleep(20)
            try:
                self.tick()
            except Exception:
                print("Switch circle check failed. Keeping the current account.", file=sys.stderr, flush=True)


    def request(self, data):
        with self.lock:
            now = time.monotonic()
            self.tickets = {k: v for k, v in self.tickets.items() if v > now}
            self.sessions = {k: v for k, v in self.sessions.items() if v["until"] > now}
            action = data.get("action")
            if action == "issue":
                token = secrets.token_urlsafe(32)
                if len(self.tickets) >= 128:
                    del self.tickets[next(iter(self.tickets))]
                self.tickets[token] = now + 600
                return dict(ticket=token)
            token = data.get("ticket")
            if action == "open" and self.tickets.pop(token, None):
                token = secrets.token_urlsafe(32)
                self.sessions[token] = dict(until=now + 1800, result=None)
                return dict(ticket=token)
            if token not in self.sessions or action not in ("status", "connect", "use", "circle"):
                return dict(error="expired")
            session = self.sessions[token]
            if action != "status" and not self.busy:
                current = accounts()
                if action == "circle":
                    if not ai_circle.save(data.get("circle"), current):
                        return dict(error="invalid_circle")
                    session["result"] = "saved"
                    return dict(**current, circle=ai_circle.read(), result="saved")
                mode = data.get("mode")
                if action == "connect":
                    if "codex" in current["ready"]:
                        # Another device may already have completed sign-in.
                        session["result"] = "connected"
                        return dict(**current, circle=ai_circle.read(), result=session["result"])
                elif mode not in current["ready"] or mode == current["selected"]:
                    return dict(error="unavailable")
                if action == "use":
                    # Never expose a partially changed configuration as the active account.
                    self.switching = dict(**current, circle=ai_circle.read(), target=mode)
                self.owner, self.busy = token, action
                session["result"] = None
                threading.Thread(target=self.run, args=(session, action, mode), daemon=True).start()
            if self.busy:
                if self.busy == "use":
                    return dict(**self.switching, busy="use")
                return dict(busy=self.busy, code=self.code if token == self.owner else None)
            return dict(**accounts(), circle=ai_circle.read(), result=session["result"])

    def publish(self, code):
        with self.lock:
            self.code = code

    def run(self, session, action, mode, generation=None):
        result = "failed"
        try:
            if action == "connect":
                pair(self.publish)
                result = "connected"
            else:
                select(mode, generation)
                result = "switched"
        except Exception:
            pass  # do not send provider output, keys or host details to the browser
        finally:
            with self.lock:
                if action == "use":
                    # Give fresh usage data time to arrive. Never bounce around the ring on a single error.
                    self.retry_after = time.monotonic() + (120 if result == "switched" else 300)
                session["result"] = result
                self.owner = self.busy = self.code = self.switching = None


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(4)
        try:
            answer = self.server.control.request(json.loads(self.rfile.readline(512)))
        except Exception:
            answer = dict(error="unavailable")
        self.wfile.write(json.dumps(answer).encode() + b"\n")


def install():
    DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    unit = Path.home() / ".config/systemd/user/suslik-ai-control.service"
    unit.parent.mkdir(parents=True, exist_ok=True)
    env = dict(MYBOT_CONFIG_DIR=str(ai.SETTINGS.parent), MYBOT_STATE_DIR=ai.host.STATE_DIR,
               SUSLIK_AI_STACK=ai.host.STACK)
    if any(any(c in str(v) for c in '%$"\\\n\r') for v in [*env.values(), SCRIPT, sys.executable]):
        raise ValueError("Unsupported systemd path")
    ai.save(unit, "[Unit]\nDescription=Suslik AI accounts\n[Service]\nUMask=0077\n" +
            "".join(f'Environment="{k}={v}"\n' for k, v in env.items()) +
            f'ExecStart="{sys.executable}" "{SCRIPT}"\nRestart=on-failure\n[Install]\nWantedBy=default.target\n')
    for args in (["daemon-reload"], ["enable", unit.name], ["restart", unit.name]):
        subprocess.run(["systemctl", "--user", *args], timeout=30, check=True)


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["install"]:
        install()
    else:
        address = DIRECTORY / "control.sock"
        address.unlink(missing_ok=True)
        with socketserver.UnixStreamServer(str(address), Handler) as server:
            server.control = Control()
            threading.Thread(target=server.control.watch, daemon=True).start()
            server.serve_forever()
