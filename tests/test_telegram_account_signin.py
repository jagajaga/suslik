# SPDX-License-Identifier: AGPL-3.0-only
"""Checks of Telegram sign-in states, logs and host calls, with a stand-in tool and some replaced host calls. The nine
link cases also replace both QR readers. These tests don't check real files or sessions."""
import importlib.util
import json
import os
import threading

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("connector_telegram_account", os.path.join(ROOT, "scripts", "connector.py"))
C = importlib.util.module_from_spec(spec)
spec.loader.exec_module(C)

CODE = ["1" * 25] * 25                                  # the one frame in the replaced qr_frames' list
SESSION = "/data/tg/config/session/default"
STAGED = "/data/tg/config/session-signin/default"


class Tool:
    """A stand-in for the sign-in tool."""

    def __init__(self, *output):
        self.output = list(output)

    def read(self, timeout):
        return self.output.pop(0) if self.output else None

    def write(self, text):
        raise AssertionError("nothing is typed in these sign-ins")

    def kill(self):
        pass

    def wait(self, timeout=30):
        return 1


class Host(C.Host):
    def __init__(self, tool):
        super().__init__("/srv/suslik")
        self.tool, self.files, self.removed, self.replaced = tool, {SESSION}, [], []

    def now(self):
        return 1_800_000_000.0

    def settings(self):
        return {"MODULES": "suslik,media,telegram", "DATA_DIR": "/data", "TELEGRAM_BACKUP_DIR": "/data/tg"}

    def set_settings(self, values):
        raise AssertionError("a sign-in that did not finish saves no setting")

    def secrets(self):
        return {}

    def run(self, argv, input=None, timeout=1800):
        raise AssertionError("a sign-in that did not finish starts nothing else")

    def spawn(self, argv, use_pty=False):
        self.files.add(STAGED)                          # models the tool opening its store
        return self.tool

    def remove(self, path):
        self.removed.append(path)
        self.files.discard(path)

    def replace(self, src, dst):
        self.replaced.append((src, dst))

    def _unexpected(self, *args, **kwargs):
        raise AssertionError("these sign-ins need no other host call")

    http = probe = probe_mcp = resolve = _unexpected
    set_secrets = fetch_images = _unexpected
    exists = makedirs = read_json = write_json = _unexpected


def sign_in(tmp_path, *output, cancelled=False):
    """Runs `_telegram_run`: (host, states set with _set_login, lines given to log)."""
    host, logs, states = Host(Tool(*output)), [], []
    conn = C.Connector(host, state_dir=str(tmp_path / "connect"), log=logs.append, more_dir=str(tmp_path / "state"))
    keep = conn._set_login

    def seen(name, **fields):
        states.append(keep(name, **fields))
        return states[-1]
    conn._set_login = seen
    stop = threading.Event()
    if cancelled:
        stop.set()
    conn._telegram_run(stop)
    return host, states, logs


@pytest.mark.parametrize("text", [
    "intent://login?token=EXAMPLE0000#Intent;scheme=tg;end",
    "javascript://login?token=EXAMPLE0000",
    "https://login.example.net/?token=EXAMPLE0000",
    "tg://resolve?domain=example",
    "tg://login?token=EXAMPLE0000&next=https://example.net",
    "tg://login?token=SHORT",
    "TG://login?token=EXAMPLE0000",
    " tg://login?token=EXAMPLE0000",
])
def test_states_and_logs_for_text_outside_the_link_format(tmp_path, monkeypatch, text):
    monkeypatch.setattr(C, "qr_frames", lambda buf: [CODE])
    monkeypatch.setattr(C, "qr_text", lambda rows: text)
    _, states, logs = sign_in(tmp_path, "a code")
    codes = [s for s in states if s["state"] == "qr"]
    assert len(codes) == 1 and "link" not in codes[0]
    assert text not in json.dumps(states) and not any(text in line for line in logs)


def test_states_and_logs_for_text_in_the_link_format(tmp_path, monkeypatch):
    """The check above looks where a link would be."""
    text = "tg://login?token=EXAMPLE0000_-="
    monkeypatch.setattr(C, "qr_frames", lambda buf: [CODE])
    monkeypatch.setattr(C, "qr_text", lambda rows: text)
    _, states, logs = sign_in(tmp_path, "a code")
    assert [s.get("link") for s in states if s["state"] == "qr"] == [text]
    assert not any("token=" in line for line in logs)


@pytest.mark.parametrize("output,cancelled", [
    (("Error: rpc error code 400: AUTH_TOKEN_EXPIRED",), False),
    ((), False),
    ((), True),
], ids=["refused", "stopped", "cancelled"])
def test_stand_in_host_calls_when_sign_in_is_not_done(tmp_path, output, cancelled):
    host, states, _ = sign_in(tmp_path, *output, cancelled=cancelled)
    assert SESSION in host.files and host.replaced == []
    assert host.removed and set(host.removed) == {STAGED}, "expected one or more remove calls, all using STAGED"
    assert not any(s["state"] == "done" for s in states)
