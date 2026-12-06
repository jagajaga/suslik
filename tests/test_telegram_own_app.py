# SPDX-License-Identifier: AGPL-3.0-only
"""The Telegram backup signs in and runs as the owner's own Telegram application (TG_API_ID, TG_API_HASH).

2026-12-01: Telegram ended the backup's session (AUTH_KEY_UNREGISTERED) a day after it was signed in: upstream tdl
signs in as Telegram Desktop (api_id 2040), and Telegram ends such sessions when they run from a server. Now:

- tdl is built with a main that presents the owner's application and refuses to start without it
  (telegram-backup/tools/tdl, its own Go test checks the swap);
- every call of tdl and of the helpers gets the configured pair, from the installation's secrets or the older
  layout's config/telegram-app.env (fake programs record what they were given);
- the sign-in, from the apps or `./install module login telegram`, refuses to start without the pair and says
  where to get it.
"""
import os
import re
import subprocess
from pathlib import Path

import pytest

import test_telegram_backup_chats as chats

REPO = Path(__file__).resolve().parents[1]
TOOLS = REPO / "telegram-backup" / "tools"
OWN_ID, OWN_HASH = "31337", "0123456789abcdef0123456789abcdef"

# Wraps a fake program: records its name, arguments and the application it was given, then runs the fake.
RECORDER = r'''#!/bin/sh
printf '%s|%s|%s|%s\n' "$(basename "$0")" "${TG_API_ID:-}" "${TG_API_HASH:-}" "$*" >> "$APP_CALLS"
[ -x "$0-real" ] && exec "$0-real" "$@"
echo '[]'
'''


def _record(bin_, name):
    target = bin_ / name
    if target.exists():
        target.rename(bin_ / f"{name}-real")
    target.write_text(RECORDER)
    target.chmod(0o755)


def _calls(tmp_path):
    return [line.split("|", 3) for line in (tmp_path / "calls").read_text().splitlines()]


@pytest.mark.parametrize("where", ["secrets", "data home"])
def test_every_tdl_and_helper_call_gets_the_owners_application(tmp_path, where):
    bin_, home, fake, env = chats._setup(tmp_path)
    for name in ("tdl", "getchatmembers", "getcontacts", "getmedia"):
        _record(bin_, name)
    env = dict(env, APP_CALLS=str(tmp_path / "calls"))
    env.pop("TG_API_ID", None)
    env.pop("TG_API_HASH", None)
    if where == "secrets":           # an installation: compose passes state/secrets/telegram.env
        env.update(TG_API_ID=OWN_ID, TG_API_HASH=OWN_HASH)
    else:                            # the older layout
        (home / "config" / "telegram-app.env").write_text(f"TG_API_ID={OWN_ID}\nTG_API_HASH={OWN_HASH}\n")
    chats._export(home, 1, "Ann", ["hi"])
    for script in ("backup.sh", "build-all.sh"):
        r = subprocess.run(["bash", str(bin_ / script), *(["--no-media"] if script == "backup.sh" else [])],
                           env=env, capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
    subprocess.run(["bash", "-c", f'. "{bin_}/_common.sh" && "$BIN/getcontacts" -storage x && "$BIN/getmedia" -storage x'
                    ' && "$BIN/getchatmembers" -chat 10 -storage x'],
                   env=env, capture_output=True, text=True, timeout=60)
    calls = _calls(tmp_path)
    names = {c[0] for c in calls}
    assert {"tdl", "getcontacts", "getmedia", "getchatmembers"} <= names, names
    verbs = {c[3].split()[1] for c in calls if c[0] == "tdl"}
    assert {"ls", "export", "users"} <= verbs, verbs
    for name, app_id, app_hash, args in calls:
        assert (app_id, app_hash) == (OWN_ID, OWN_HASH), (name, args)
        assert "2040" not in app_id


def test_tdl_is_built_here_with_the_owners_application_never_downloaded():
    build = (TOOLS / "build.sh").read_text(encoding="utf-8")
    assert "TOOLS=(getmedia getcontacts getchatmembers tdl)" in build
    assert "releases/download" not in build and "curl" not in build
    main = (TOOLS / "tdl" / "main.go").read_text(encoding="utf-8")
    assert '"github.com/iyear/tdl/cmd"' in main and "tclient.Apps[name] = tclient.App{AppID: id, AppHash: hash}" in main
    assert not re.search(r"\b[0-9a-f]{32}\b", main) and "2040" not in main.split("package main", 1)[1]
    assert re.search(r"^\s*github\.com/iyear/tdl v0\.20\.4$", (TOOLS / "tdl" / "go.mod").read_text(), re.M)
    # the same check of the pair as the helpers (session.go): one rule for every program that talks to Telegram
    rule = re.compile(r"var apiHash = .*?\n}\n", re.S)
    assert rule.search(main).group(0) == rule.search((TOOLS / "getmedia" / "session.go").read_text()).group(0)


# -- the sign-in -------------------------------------------------------------------------------------------------

def test_the_apps_sign_in_asks_for_the_application_first(tmp_path):
    import test_connector as tc
    host = tc.FakeHost(secrets={}, settings={"TELEGRAM_BACKUP_DIR": "/data/tg", "MODULES": "suslik,auth,media,telegram"})
    conn = tc.C.Connector(host, state_dir=str(tmp_path), log=lambda line: None)
    with pytest.raises(tc.C.Refused) as e:
        conn.start_login("telegram", {})
    assert e.value.code == "needs_keys" and e.value.extra["needs"] == ["TG_API_ID", "TG_API_HASH"]
    said = str(e.value)
    assert "https://my.telegram.org" in said and "API development tools" in said
    assert "Telegram api_id" in said and "Telegram api_hash" in said      # the apps' labels of the two keys
    assert not any("bin/tdl" in a for a in host.ran), "nothing signs in under a built-in application"
    host._secrets["TG_API_ID"] = OWN_ID
    with pytest.raises(tc.C.Refused) as e:
        conn.start_login("telegram", {})
    assert e.value.extra["needs"] == ["TG_API_HASH"]


def test_install_module_login_telegram_refuses_without_the_application(tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("installer_own_app", REPO / "scripts" / "installer.py")
    inst = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(inst)
    ran = []
    monkeypatch.setattr(inst, "secret_names", lambda: {"TG_API_ID"})
    monkeypatch.setattr(inst, "stack", lambda *a, **k: ran.append(a))
    with pytest.raises(inst.Stop) as e:
        inst.module_login("telegram", {"TELEGRAM_BACKUP_DIR": str(tmp_path)})
    assert "https://my.telegram.org" in str(e.value) and "./install secret TG_API_HASH" in str(e.value)
    assert ran == []
