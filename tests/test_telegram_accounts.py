# SPDX-License-Identifier: AGPL-3.0-only
"""Several Telegram accounts of the owner (docs/modules/telegram.md, "Several accounts").

- The default account keeps its paths: notes in Telegram/<chat>/, no account line, media keys Telegram/media/<chat>/.
- An extra account renders into Telegram/_<label>/<chat>/ and its media keys into Telegram/media/_<label>/, so
  the same chat seen from both accounts is two notes and neither overwrites the other.
- Its graph episodes are named after the account; health, login and the job's account list are per account.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BIN = REPO / "telegram-backup" / "bin"
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "graphiti-feeder"))

import telegram_accounts as ta  # noqa: E402

FAKE_TDL = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
if a[:2] == ["chat", "ls"]:
    sys.stdout.write(json.dumps([{"id": 1, "type": "private", "visible_name": "Ann", "username": "-"}]))
else:
    sys.exit(2)
'''


def test_labels_main_first_once_and_bad_ones_named():
    assert ta.parse([]) == (["main"], [])
    assert ta.parse(["work", "main", "work", "Fam ily", "x" * 33, "fam-2"]) == (
        ["main", "work", "fam-2"], ["Fam ily", "x" * 33])
    assert ta.home("/d", "main") == "/d" and ta.home("/d", "work") == "/d/accounts/work"
    assert ta.notes_dir("main") == "Telegram" and ta.notes_dir("work") == "Telegram/_work"


def _install(tmp_path):
    repo = tmp_path / "repo"
    bin_ = repo / "telegram-backup" / "bin"
    bin_.mkdir(parents=True)
    for s in ("_common.sh", "daily.sh", "backup.sh", "build-all.sh", "build-vault.py", "vault-dirs.py",
              "owned_notes.py"):
        shutil.copy(BIN / s, bin_ / s)
    (bin_ / "tdl").write_text(FAKE_TDL)
    (bin_ / "tdl").chmod(0o755)
    home, vault = tmp_path / "home", tmp_path / "vault"
    vault.mkdir()
    env = dict(os.environ, TELEGRAM_BACKUP_DIR=str(home), MYBOT_CONFIG_DIR=str(REPO / "config"),
               VAULT_HOST_DIR=str(vault), TELEGRAM_MEDIA="off", OWNER_NAME="Alex Example",
               TELEGRAM_EXPORT_SELF_ID="100000001", MEDIA_S3_ENV=str(tmp_path / "no-s3.env"))
    for k in ("MEDIA_PROXY_BASE", "MEDIA_HMAC_SECRET_FILE", "S3_PUBLIC_BASE", "TELEGRAM_ACCOUNT", "TB_ACCOUNT", "TB_HOME"):
        env.pop(k, None)
    return bin_, home, vault, env


def _export(home, text):
    d = home / "data" / "messages" / "1__Ann"
    d.mkdir(parents=True, exist_ok=True)
    (home / "config").mkdir(parents=True, exist_ok=True)
    (d / "2026-11-11.json").write_text(json.dumps({"id": 1, "messages": [
        {"id": 1, "date": 1_760_000_000, "text": text, "raw": {"FromID": {"UserID": 1}}}]}))


def _daily(bin_, env, account=None):
    e = dict(env, **({"TELEGRAM_ACCOUNT": account} if account else {}))
    r = subprocess.run(["bash", str(bin_ / "daily.sh"), "--no-export"], env=e, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    return r


def test_the_same_chat_from_two_accounts_is_two_notes_and_the_default_account_keeps_its_paths(tmp_path):
    bin_, home, vault, env = _install(tmp_path)
    _export(home, "said to my main account")
    _export(home / "accounts" / "work", "said to my work account")
    for _ in range(2):          # again: nothing moves, nothing overwrites the other
        _daily(bin_, env)
        _daily(bin_, env, "work")
        main = (vault / "Telegram" / "Ann" / "Ann.md").read_text()
        work = (vault / "Telegram" / "_work" / "Ann" / "Ann.md").read_text()
        assert "said to my main account" in main and "work account" not in main
        assert "telegram_account" not in main
        assert "said to my work account" in work and "main account" not in work
        assert "telegram_account: work\n" in work
    assert sorted(p.name for p in (vault / "Telegram").iterdir()) == ["Ann", "_work"]
    # an edited note of either account is never overwritten by either account's run (owned_notes.py)
    for p in (vault / "Telegram" / "Ann" / "Ann.md", vault / "Telegram" / "_work" / "Ann" / "Ann.md"):
        p.write_text(p.read_text() + "\nmy line\n")
    edited = {p: p.read_bytes() for p in (vault / "Telegram").rglob("*.md")}
    _export(home, "said again to my main account")
    _export(home / "accounts" / "work", "said again to my work account")
    _daily(bin_, env)
    _daily(bin_, env, "work")
    assert {p: p.read_bytes() for p in (vault / "Telegram").rglob("*.md")} == edited
    # each account's run log is in its own home
    assert list((home / "logs").glob("daily-*.log")) and list((home / "accounts" / "work" / "logs").glob("daily-*.log"))


def test_check_names_the_account_and_where_its_notes_go(tmp_path):
    bin_, home, vault, env = _install(tmp_path)
    (home / "accounts" / "work" / "config").mkdir(parents=True)
    r = subprocess.run(["bash", str(bin_ / "daily.sh"), "--check"], env=dict(env, TELEGRAM_ACCOUNT="work"),
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "account:      work" in r.stdout and f"notes go to:  {vault}/Telegram/_work" in r.stdout
    assert f"data home:    {home}/accounts/work" in r.stdout


@pytest.mark.parametrize("label", ["../x", "Work", "a b"])
def test_a_bad_label_stops_the_run(tmp_path, label):
    bin_, home, vault, env = _install(tmp_path)
    home.mkdir()
    r = subprocess.run(["bash", str(bin_ / "daily.sh"), "--check"], env=dict(env, TELEGRAM_ACCOUNT=label),
                       capture_output=True, text=True)
    assert r.returncode != 0 and "account label" in r.stderr


def test_a_listed_account_never_signed_in_fails_alone(tmp_path):
    bin_, home, vault, env = _install(tmp_path)
    _export(home, "hi")
    r = subprocess.run(["bash", str(bin_ / "daily.sh"), "--check"], env=dict(env, TELEGRAM_ACCOUNT="work"),
                       capture_output=True, text=True)
    assert r.returncode != 0 and "accounts/work" in r.stderr


def _render(tmp_path, account):
    msgdir = tmp_path / "m" / "1__Ann"
    msgdir.mkdir(parents=True)
    (msgdir / "a.json").write_text(json.dumps({"messages": [
        {"id": 7, "date": 1_760_000_000, "text": "", "raw": {"Media": {"Photo": {"ID": 1}}}}]}))
    (tmp_path / "manifest.txt").write_text("Ann/photos/1_7_x.jpg\n")
    env = dict(os.environ, OWNER_NAME="Alex Example", TELEGRAM_EXPORT_SELF_ID="100000001",
               MYBOT_CONFIG_DIR=str(REPO / "config"), MEDIA_PROXY_BASE="https://m.example", MEDIA_HMAC_SECRET_FILE="")
    env.pop("TB_ACCOUNT", None)
    cmd = ["python3", str(BIN / "build-vault.py"), "--msgdir", str(msgdir), "--mediadir", str(tmp_path / "none"),
           "--vault", str(tmp_path / "v"), "--slug", "Ann", "--name", "Ann", "--ctype", "private",
           "--media-base-url", "https://s3.example", "--media-manifest", str(tmp_path / "manifest.txt"),
           "--media-stage", str(tmp_path / "stage")]
    r = subprocess.run(cmd + (["--account", account] if account else []), env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return (tmp_path / "v" / "Telegram" / "Ann" / "Ann.md").read_text()


def test_an_extra_accounts_media_links_point_into_its_own_folder(tmp_path):
    assert "https://s3.example/Telegram/media/Ann/photos/1_7_x.jpg" in _render(tmp_path / "a", None)
    work = _render(tmp_path / "b", "work")
    assert "https://s3.example/Telegram/media/_work/Ann/photos/1_7_x.jpg" in work


def test_episodes_carry_the_account_and_the_default_accounts_names_stay():
    import feeder as F
    assert F.episode_source(None) == F.episode_source("main") == "Telegram"
    assert F.episode_source("work") == "Telegram (work)"
    with pytest.raises(ValueError):
        F.episode_source("../x")
    msgs = [F.Message(dt=F.datetime(2026, 11, 1, 9, tzinfo=F.timezone.utc), sender="Ann", text="hi")]
    main = F.build_episodes("Ann", msgs)[0]
    work = F.build_episodes("Ann", msgs, source=F.episode_source("work"))[0]
    assert main.name == "Telegram · Ann · 2026-11-01"
    assert work.name == "Telegram (work) · Ann · 2026-11-01"
    # the default account's repairs read names back from the graph: an extra account's never count as its own
    assert F.parse_episode_name(main.name) == ("Ann", "2026-11-01") and F.parse_episode_name(work.name) is None


def test_an_extra_account_without_notes_yet_feeds_nothing_and_refuses_the_repairs(tmp_path, capsys):
    import feeder as F
    env = {"TELEGRAM_DIR": str(tmp_path / "missing"), "STATE_FILE": str(tmp_path / "s.json"), "FEEDER_ACCOUNT": "work"}
    assert F.main(["--all"], env=env) == 0
    assert "done: 0 episode(s)" in capsys.readouterr().out
    assert F.main(["--seed-upto", "2026-01-01"], env=env) == 2


def test_health_is_per_account(tmp_path, monkeypatch):
    import healthcheck as hc
    monkeypatch.setattr(hc, "TELEGRAM_HOME", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_ACCOUNTS", "work")
    (tmp_path / "logs").mkdir()
    log = tmp_path / "logs" / "daily-2026-11-30.log"
    log.write_text("================ DAILY RUN DONE x\n")
    now = os.path.getmtime(log) + 60
    keys = [p.key for p in hc.check_telegram(now, {})]
    assert keys == ["fresh:telegram:work"]           # the default account is fine; work never ran
    wlogs = tmp_path / "accounts" / "work" / "logs"
    wlogs.mkdir(parents=True)
    (wlogs / "daily-2026-11-30.log").write_text("FATAL: S3_REMOTE unset\n")
    assert [p.key for p in hc.check_telegram(now, {})] == ["telegram:work:fatal"]
    monkeypatch.delenv("TELEGRAM_ACCOUNTS")
    assert hc.check_telegram(now, {}) == []


def test_login_takes_a_listed_label_only():
    spec = importlib.util.spec_from_file_location("installer_tg", REPO / "scripts" / "installer.py")
    inst = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(inst)
    s = {"TELEGRAM_ACCOUNTS": "work"}
    assert inst.telegram_login_label([], s) == "main"
    assert inst.telegram_login_label(["work"], s) == "work"
    assert inst.telegram_login_label(["--account", "work"], s) == "work"
    for bad in (["family"], ["../x"]):
        with pytest.raises(inst.Stop):
            inst.telegram_login_label(bad, s)


def test_the_job_goes_through_every_account_and_one_failing_does_not_stop_the_next(tmp_path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "telegram-backup" / "bin").mkdir(parents=True)
    for f in ("telegram-backup.sh", "telegram_accounts.py"):
        shutil.copy(REPO / "scripts" / f, repo / "scripts" / f)
    (repo / "scripts" / "sources.py").write_text("import sys; sys.exit(0)\n")
    daily = repo / "telegram-backup" / "bin" / "daily.sh"
    daily.write_text('#!/usr/bin/env bash\necho "ran $TELEGRAM_ACCOUNT" >> "$OUT"\n[ "$TELEGRAM_ACCOUNT" != work ]\n')
    daily.chmod(0o755)
    out = tmp_path / "out"
    env = dict(os.environ, MYBOT_CONFIG_DIR=str(REPO / "config"), TELEGRAM_ACCOUNTS="work,family", OUT=str(out))
    env.pop("SCHEDULER", None)
    r = subprocess.run(["bash", str(repo / "scripts" / "telegram-backup.sh")], env=env, capture_output=True, text=True)
    assert out.read_text().split("\n")[:3] == ["ran main", "ran work", "ran family"]
    assert r.returncode == 1 and "work (exit 1)" in r.stderr
