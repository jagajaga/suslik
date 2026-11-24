# SPDX-License-Identifier: AGPL-3.0-only
"""The Telegram backup's chat rule and vault folders, run as the real scripts against a fake `tdl`.

- backup.sh and build-all.sh take the same chats (tb_select in _common.sh): private chats, groups of at most
  TELEGRAM_MAX_GROUP_MEMBERS or listed in keep_groups (config/chats.json), picked channels. build-all.sh
  collects names only from those chats' members (owner, 2026-11-19: no groups over 25 people).
- Two chats with the same visible name render into two folders; the one whose note is already in the vault
  keeps its folder (bin/vault-dirs.py, config/vault-dirs.json).
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BIN = REPO / "telegram-backup" / "bin"
SCRIPTS = ("_common.sh", "backup.sh", "build-all.sh", "build-vault.py", "vault-dirs.py", "pick-chats.sh")

FAKE_TDL = r'''#!/usr/bin/env python3
import json, os, shutil, sys
d = os.environ["FAKE_TDL_DIR"]
a = sys.argv[1:]
with open(os.path.join(d, "calls.log"), "a") as f:
    f.write(" ".join(a) + "\n")
def opt(name):
    return a[a.index(name) + 1]
if a[:2] == ["chat", "ls"]:
    sys.stdout.write(open(os.path.join(d, "chats.json")).read())
elif a[:2] == ["chat", "users"]:
    src = os.path.join(d, "members", opt("-c") + ".json")
    if not os.path.exists(src):
        sys.exit(1)
    shutil.copy(src, opt("-o"))
elif a[:2] == ["chat", "export"]:
    json.dump({"id": int(opt("-c")), "messages": []}, open(opt("-o"), "w"))
else:
    sys.exit(2)
'''

# id, type, name, members (None = unknown)
CHATS = [
    (1, "private", "Ann", None),
    (10, "group", "Small", 5),
    (20, "group", "Big", 40),
    (30, "group", "Hidden", None),
    (40, "group", "Kept big", 36),
    (50, "group", "Kept hidden", None),
    (60, "channel", "Own channel", None),
    (70, "channel", "Other channel", None),
]
MEMBERS = {10: [(1001, "Sam")], 20: [(2001, "Stranger")], 30: [(3001, "Hidden person")],
           40: [(4001, "Kim")], 50: [(5001, "Lee")], 60: [(6001, "Reader")], 70: [(7001, "Other reader")]}


def _setup(tmp_path, chats=CHATS):
    repo = tmp_path / "repo"
    bin_ = repo / "telegram-backup" / "bin"
    bin_.mkdir(parents=True)
    for s in SCRIPTS:
        shutil.copy(BIN / s, bin_ / s)
    (bin_ / "tdl").write_text(FAKE_TDL)
    (bin_ / "tdl").chmod(0o755)
    fake = tmp_path / "tdl"
    (fake / "members").mkdir(parents=True)
    (fake / "chats.json").write_text(json.dumps(
        [{"id": i, "type": t, "visible_name": n, "username": "-"} for i, t, n, _ in chats]))
    for gid, people in MEMBERS.items():
        (fake / "members" / f"{gid}.json").write_text(json.dumps(
            {"users": [{"id": u, "first_name": n} for u, n in people]}))
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    (home / "config" / "group-sizes.json").write_text(json.dumps(
        {str(i): {"name": n, "members": m} for i, t, n, m in chats if t == "group"}))
    (home / "config" / "chats.json").write_text(json.dumps({
        "private_dms_auto": True,
        "picked": [{"id": 60, "type": "channel", "name": "Own channel", "username": ""}],
        "keep_groups": [{"id": 40, "name": "Kept big", "why": "owner: keep"}, 50],
    }))
    env = dict(os.environ, TELEGRAM_BACKUP_DIR=str(home), MYBOT_CONFIG_DIR=str(REPO / "config"),
               FAKE_TDL_DIR=str(fake), MEDIA_S3_ENV=str(tmp_path / "no-s3.env"), TELEGRAM_MAX_GROUP_MEMBERS="25")
    for k in ("MEDIA_PROXY_BASE", "MEDIA_HMAC_SECRET_FILE", "S3_PUBLIC_BASE"):
        env.pop(k, None)
    return bin_, home, fake, env


def _called(fake, verb):
    ids = set()
    for line in (fake / "calls.log").read_text().splitlines():
        a = line.split()
        if a[:2] == ["chat", verb]:
            ids.add(int(a[a.index("-c") + 1]))
    return ids


def _export(home, cid, slug, texts):
    d = home / "data" / "messages" / f"{cid}__{slug}"
    d.mkdir(parents=True, exist_ok=True)
    msgs = [{"id": n + 1, "date": 1_760_000_000 + n, "text": t, "raw": {"FromID": {"UserID": cid}}}
            for n, t in enumerate(texts)]
    (d / "2026-11-11.json").write_text(json.dumps({"id": cid, "messages": msgs}))


def _note(path):
    return Path(path).read_text(encoding="utf-8")


def test_backup_takes_small_and_kept_groups_and_says_which_it_left_out(tmp_path):
    bin_, home, fake, env = _setup(tmp_path)
    r = subprocess.run(["bash", str(bin_ / "backup.sh"), "--no-media"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _called(fake, "export") == {1, 10, 40, 50, 60}
    assert ("2 group(s) left out (over 25 members or count unknown): Big (40), Hidden (unknown); "
            "2 kept anyway (keep_groups in config/chats.json): Kept big (36), Kept hidden (unknown)") in r.stdout


def test_build_all_collects_names_only_from_the_chats_the_backup_takes(tmp_path):
    bin_, home, fake, env = _setup(tmp_path)
    _export(home, 1, "Ann", ["hi"])
    r = subprocess.run(["bash", str(bin_ / "build-all.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _called(fake, "users") == {10, 40, 50, 60}
    users = json.loads((home / "config" / "users.json").read_text())
    assert {"1001", "4001", "5001", "6001", "1"} <= set(users)
    assert not {"2001", "3001", "7001"} & set(users)


def test_build_all_keeps_its_scratch_files_to_itself(tmp_path):
    # Fixed /tmp names let two runs at once (two CI jobs on one host) merge each other's name
    # directories: a job's users.json held the other job's chats 200 and 300 (CI, 2026-11-24).
    bin_, home, fake, env = _setup(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    env["TMPDIR"] = str(scratch)
    r = subprocess.run(["bash", str(bin_ / "build-all.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    outs = {Path(line.split()[line.split().index("-o") + 1]) for line in (fake / "calls.log").read_text().splitlines()
            if line.startswith("chat users ")}
    assert outs and all(scratch in o.parents for o in outs), outs
    assert len({o.parent for o in outs}) == 1
    assert list(scratch.iterdir()) == []   # removed when the run ends


def test_a_broken_chat_rule_keeps_the_previous_name_directory(tmp_path):
    bin_, home, fake, env = _setup(tmp_path)
    _export(home, 1, "Ann", ["hi"])
    (home / "config" / "users.json").write_text('{"4001": "Kim"}')
    (home / "config" / "chats.json").write_text("{not json")
    r = subprocess.run(["bash", str(bin_ / "build-all.sh")], env=env, capture_output=True, text=True)
    assert "keeping the previous directory" in r.stdout
    assert json.loads((home / "config" / "users.json").read_text()) == {"4001": "Kim"}
    assert _called(fake, "users") == set()
    assert (home / "vault" / "Telegram" / "Ann" / "Ann.md").exists()


def test_two_chats_with_one_name_get_two_folders_and_the_note_already_there_keeps_its_own(tmp_path):
    chats = CHATS + [(300, "private", "Roman", None), (200, "private", "Roman", None)]
    bin_, home, fake, env = _setup(tmp_path, chats)
    _export(home, 200, "Roman", ["from the lower id"])
    _export(home, 300, "Roman", ["from the higher id"])
    # Before the fix both rendered into Telegram/Roman/ and 300 (rendered last) won: its note is the one there.
    old = home / "vault" / "Telegram" / "Roman"
    old.mkdir(parents=True)
    (old / "Roman.md").write_text("---\ntags: [telegram]\naliases: [\"Roman\"]\nchat_id: 300\n---\n\n# Roman\n")
    for _ in range(2):  # the second run must not move anything
        r = subprocess.run(["bash", str(bin_ / "build-all.sh")], env=env, capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
        kept = _note(old / "Roman.md")
        assert "chat_id: 300" in kept and "from the higher id" in kept and "from the lower id" not in kept
        moved = _note(home / "vault" / "Telegram" / "Roman_200" / "Roman_200.md")
        assert "chat_id: 200" in moved and "from the lower id" in moved and "# Roman\n" in moved
    reg = json.loads((home / "config" / "vault-dirs.json").read_text())
    assert reg == {"200__Roman": "Roman_200", "300__Roman": "Roman"}
    # A third "Roman" seen later never takes a folder that is already someone's, even with the lowest id.
    _export(home, 100, "Roman", ["a newcomer"])
    r = subprocess.run(["bash", str(bin_ / "build-all.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "chat_id: 300" in _note(old / "Roman.md")
    assert "a newcomer" in _note(home / "vault" / "Telegram" / "Roman_100" / "Roman_100.md")
    # Folders stay put when the note that decided them is gone (the folder list remembers them).
    (old / "Roman.md").unlink()
    r = subprocess.run(["bash", str(bin_ / "build-all.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "chat_id: 300" in _note(old / "Roman.md")
    assert not (home / "vault" / "Telegram" / "Roman_300").exists()


def _vault_dirs(home):
    r = subprocess.run(["python3", str(BIN / "vault-dirs.py"), str(home)], capture_output=True, text=True,
                       env=dict(os.environ, MYBOT_CONFIG_DIR=str(REPO / "config")))
    assert r.returncode == 0, r.stderr
    return dict(line.split("\t") for line in r.stdout.splitlines())


def test_without_a_note_the_lowest_id_keeps_the_name_and_folders_differ_beyond_case(tmp_path):
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    _export(home, 9, "Team", ["a"])
    _export(home, 7, "Team", ["b"])
    _export(home, 5, "team", ["c"])   # one folder for both on a Mac (case-insensitive), so not "team"
    _export(home, 4, "Solo", ["d"])
    dirs = _vault_dirs(home)
    assert dirs == {"4__Solo": "Solo", "5__team": "team", "7__Team": "Team_7", "9__Team": "Team_9"}
    assert _vault_dirs(home) == dirs


def test_a_broken_folder_list_stops_the_render_instead_of_sharing_folders(tmp_path):
    bin_, home, fake, env = _setup(tmp_path)
    _export(home, 1, "Ann", ["hi"])
    (home / "config" / "vault-dirs.json").write_text("[]")
    r = subprocess.run(["bash", str(bin_ / "build-all.sh")], env=env, capture_output=True, text=True)
    assert r.returncode != 0 and "not rendering" in r.stdout
    assert not (home / "vault" / "Telegram" / "Ann").exists()


def test_pick_chats_keeps_the_keep_list(tmp_path):
    bin_, home, fake, env = _setup(tmp_path)
    before = json.loads((home / "config" / "chats.json").read_text())
    r = subprocess.run(["bash", str(bin_ / "pick-chats.sh")], env=dict(env, VISUAL="true"),
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    after = json.loads((home / "config" / "chats.json").read_text())
    assert after["keep_groups"] == before["keep_groups"]
    assert [c["id"] for c in after["picked"]] == [60]


@pytest.mark.parametrize("script", ["backup.sh", "build-all.sh"])
def test_both_scripts_use_the_one_rule(script):
    text = (BIN / script).read_text(encoding="utf-8")
    assert "tb_select targets" in text


HANGING_TDL = r'''#!/usr/bin/env python3
import json, os, sys, time
a = sys.argv[1:]
def opt(name):
    return a[a.index(name) + 1]
if a[:2] == ["chat", "ls"]:
    json.dump([{"id": 1, "type": "private", "visible_name": "Ann", "username": "-"}], sys.stdout)
elif a[:2] == ["chat", "export"]:
    json.dump({"id": 1, "messages": [{"id": 7, "date": 1760000000, "text": "photo", "file": "a.jpg"}]},
              open(opt("-o"), "w"))
elif a[:1] == ["download"]:
    time.sleep(120)   # a stalled media download (11-11: 0 B for 115 h)
else:
    sys.exit(2)
'''


def test_a_stalled_media_download_is_stopped_and_the_watermark_stays(tmp_path):
    bin_, home, fake, env = _setup(tmp_path)
    (bin_ / "tdl").write_text(HANGING_TDL)
    (home / "config" / "state.json").write_text("{}")
    env["TELEGRAM_DOWNLOAD_TIMEOUT"] = "2"
    r = subprocess.run(["bash", str(bin_ / "backup.sh")], env=env, capture_output=True, text=True, timeout=60)
    assert "media download had errors (watermark NOT advanced" in r.stdout, r.stdout + r.stderr
    assert "1" not in json.loads((home / "config" / "state.json").read_text())
