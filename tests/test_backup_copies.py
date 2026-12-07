# SPDX-License-Identifier: AGPL-3.0-only
"""Copies of the backup, the owner's own add-ons: the records and adopting BACKUP_MIRROR (scripts/backup_copies.py),
the copies' runs in scripts/backup.py, and the Backups page's side (scripts/copies_page.py). Every account, token,
folder and id here is invented."""
import json
import os
import stat
import subprocess
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, ROOT)
import backup as b  # noqa: E402
import backup_copies as bc  # noqa: E402
import copies_page as cp  # noqa: E402
from selfadmin import connectapi  # noqa: E402

TOKEN = {"access_token": "invented-access-1", "token_type": "bearer", "refresh_token": "invented-refresh-1",
         "expiry": "2030-01-01T00:00:00Z"}
DROPBOX = "[dropbox]\ntype = dropbox\ntoken = " + json.dumps(TOKEN) + "\n"
MAIN = "[hetzner]\ntype = s3\nprovider = Other\naccess_key_id = INVENTEDKEY\n\n" + DROPBOX + "\n[media]\ntype = crypt\nremote = hetzner:m\n"
REPO = "c0ffee" * 10 + "abcd"


def data(tmp_path, main=MAIN):
    d = tmp_path / "data"
    (d / "backups" / "config").mkdir(parents=True)
    (d / "backups" / "config" / "rclone.conf").write_text(main)
    return str(d)


def mk(d, kind, folder=None, made_by="app", now=None):
    """What approving a backup-copy add-on does (scripts/addon_recipes.py install): the copy's record."""
    cid = bc.new_id(kind, {c["id"] for c in bc.load(d)["copies"]})
    return bc.make_record(cid, kind, folder, made_by=made_by, data_dir=d, now=now)


def settings(data_dir, mirror="dropbox:Apps/invented/restic", layout="hardened"):
    return {"STACK_LAYOUT": layout, "DATA_DIR": data_dir, "BACKUP_REMOTE": "hetzner:invented-bucket",
            "BACKUP_MIRROR": mirror}


# ── records ──────────────────────────────────────────────────────────────────────────────────────

def test_approving_makes_the_record_off_and_an_update_keeps_it(tmp_path):
    d = data(tmp_path)
    one = bc.make_record("my-copy-dropbox", "dropbox", None, made_by="assistant", data_dir=d, now=100)
    assert one == {"id": "my-copy-dropbox", "kind": "dropbox", "folder": bc.DEFAULT_FOLDER, "title": "Dropbox",
                   "madeBy": "assistant", "note": "", "createdAt": 100, "state": "new", "account": None,
                   "everOn": False}
    v = bc.load(d)
    bc.find(v, "my-copy-dropbox")["state"] = "on"
    bc.save(d, v)
    assert bc.make_record("my-copy-dropbox", "dropbox", "Other", data_dir=d)["state"] == "on"     # an update
    assert bc.make_record("my-copy-drive", "drive", None, made_by="owner", data_dir=d)["madeBy"] == "app"
    mk(d, "dropbox")
    mk(d, "drive", folder="Backups/Suslik")
    with pytest.raises(bc.Refused) as e:
        mk(d, "dropbox")
    assert e.value.code == "too_many"
    assert stat.S_IMODE(os.stat(bc.records_path(d)).st_mode) == 0o600


@pytest.mark.parametrize("cid, kind", [("my-copy-dropbox", "folder"), ("my-copy-rclone", "rclone"), ("my-copy-s3", "s3"),
                                       ("my-copy-drive", "dropbox"), ("my-slack", "dropbox"), ("../x", "dropbox")])
def test_only_the_offered_places_and_their_own_ids_can_be_made(tmp_path, cid, kind):
    with pytest.raises(bc.Refused):
        bc.make_record(cid, kind, data_dir=data(tmp_path))


@pytest.mark.parametrize("folder", ["../up", "a/../b", ".hidden", "/abs", "a/b/c/d", "x" * 70, " lead", "a\nb",
                                    "a:b", "a//b", 5])
def test_a_folder_name_is_plain(tmp_path, folder):
    with pytest.raises(bc.Refused):
        bc.make_record("my-copy-dropbox", "dropbox", folder, data_dir=data(tmp_path))


def test_an_unreadable_list_is_never_no_copies(tmp_path):
    d = data(tmp_path)
    with open(bc.records_path(d), "w") as f:
        f.write("{broken")
    with pytest.raises(ValueError):
        bc.load(d)


def test_the_head_binds_the_folder_the_full_account_and_the_sign_in(tmp_path):
    d = data(tmp_path)
    rec = mk(d, "dropbox")
    bc.write_conf(d, rec["id"], "[my-copy-dropbox]\ntype = dropbox\ntoken = " + json.dumps(TOKEN) + "\n")
    rec["account"] = "jane.doe@example.org"
    h = bc.head(rec, d)
    assert bc.head(dict(rec, account="jane.dee@example.org"), d) != h          # same mask, another account
    assert bc.head(dict(rec, folder="Other"), d) != h
    bc.write_conf(d, rec["id"], "[my-copy-dropbox]\ntype = dropbox\ntoken = "
                  + json.dumps(dict(TOKEN, refresh_token="invented-refresh-2")) + "\n")
    assert bc.head(rec, d) != h                                                  # a new sign-in
    bc.write_conf(d, rec["id"], "[my-copy-dropbox]\ntype = dropbox\ntoken = "
                  + json.dumps(dict(TOKEN, refresh_token="invented-refresh-2", access_token="refreshed")) + "\n")
    assert bc.head(rec, d) == bc.head(rec, d)


# ── where a copy goes ────────────────────────────────────────────────────────────────────────────

def test_a_copy_made_here_goes_into_a_folder_of_the_repository_id_and_an_adopted_one_where_it_was(tmp_path):
    d = data(tmp_path)
    rec = mk(d, "dropbox", folder="Suslik")
    assert bc.target(rec, d, REPO) == f"my-copy-dropbox:Suslik/{REPO[:12]}"
    with pytest.raises(ValueError):
        bc.target(rec, d, None)
    adopted = {"id": "my-copy-dropbox-2", "kind": "dropbox", "folder": "Apps/x/restic", "adoptedFrom": "dropbox:Apps/x/restic"}
    assert bc.target(adopted, d, REPO) == "my-copy-dropbox-2:Apps/x/restic"
    local = {"id": "my-copy-folder", "kind": "folder", "backend": "local", "folder": f"{d}/backups/disk2/restic",
             "adoptedFrom": f"{d}/backups/disk2/restic"}
    assert bc.target(local, d, REPO) == f"{d}/backups/disk2/restic"


# ── adopting BACKUP_MIRROR ───────────────────────────────────────────────────────────────────────

class Env:
    def __init__(self, s):
        self.s, self.order = dict(s), []

    def set(self, values):
        self.order.append(("set", dict(values)))
        self.s.update(values)

    def backup(self):
        self.order.append(("backup",))


def test_adopt_makes_the_same_place_a_copy_that_is_on_and_clears_the_mirror_last(tmp_path):
    d = data(tmp_path)
    state = tmp_path / "status.json"
    state.write_text(json.dumps({"mirror_state": "ok", "last_mirror_ok": 1700.25, "last_backup_ok": 1710.9}))
    env = Env(settings(d))
    rec = bc.adopt(env.s, d, env.set, env.backup, str(state), now=1800)
    assert rec["id"] == "my-copy-dropbox" and rec["state"] == "on" and rec["madeBy"] == "adopted"
    assert rec["folder"] == "Apps/invented/restic" and rec["adoptedFrom"] == "dropbox:Apps/invented/restic"
    assert env.order == [("backup",), ("set", {"BACKUP_MIRROR": ""})]
    conf = bc.read_conf(d, rec["id"])
    assert conf == "[my-copy-dropbox]\ntype = dropbox\ntoken = " + json.dumps(TOKEN) + "\n"     # byte for byte
    assert stat.S_IMODE(os.stat(bc.conf_path(d, rec["id"])).st_mode) == 0o600
    with open(os.path.join(d, "backups", "config", "rclone.conf")) as f:
        assert f.read() == MAIN                                                                 # left for rollback
    st = json.loads(state.read_text())
    assert st["copies"]["my-copy-dropbox"] == {"state": "ok", "lastOk": 1700, "lastRun": {"at": 1710, "ok": True}}
    # twice: refused, nothing changes
    env2 = Env(settings(d))
    with pytest.raises(bc.Refused) as e:
        bc.adopt(env2.s, d, env2.set, env2.backup, str(state))
    assert e.value.code == "done" and env2.order == []
    # and pointing BACKUP_MIRROR elsewhere later: still refused until unadopt (no second copy of the same kind)
    with pytest.raises(bc.Refused):
        bc.plan_adopt(settings(d, mirror="dropbox:Elsewhere"), d)


def test_unadopt_puts_the_mirror_back_with_its_last_result(tmp_path):
    d = data(tmp_path)
    state = tmp_path / "status.json"
    state.write_text(json.dumps({"mirror_state": "ok", "last_mirror_ok": 1700}))
    env = Env(settings(d))
    rec = bc.adopt(env.s, d, env.set, env.backup, str(state), now=1800)
    st = json.loads(state.read_text())
    st["copies"][rec["id"]] = {"state": "ok", "lastOk": 2000, "lastRun": {"at": 2000, "ok": True}}
    state.write_text(json.dumps(st))
    assert bc.unadopt(env.s, d, rec["id"], env.set, str(state)) == "dropbox:Apps/invented/restic"
    assert env.s["BACKUP_MIRROR"] == "dropbox:Apps/invented/restic"
    assert bc.load(d)["copies"] == [] and bc.read_conf(d, rec["id"]) is None
    st = json.loads(state.read_text())
    assert st["last_mirror_ok"] == 2000 and rec["id"] not in st.get("copies", {})


def test_unadopt_never_overwrites_a_mirror_set_since(tmp_path):
    d = data(tmp_path)
    env = Env(settings(d))
    rec = bc.adopt(env.s, d, env.set, env.backup, None)
    env.s["BACKUP_MIRROR"] = "other:place"
    with pytest.raises(bc.Refused):
        bc.unadopt(env.s, d, rec["id"], env.set)
    assert env.s["BACKUP_MIRROR"] == "other:place"


@pytest.mark.parametrize("mirror, code", [
    ("", "nothing"), ("nosuch:path", "no_remote"), ("/mnt/elsewhere/restic", "outside"),
])
def test_adopt_refuses_with_the_reason_and_changes_nothing(tmp_path, mirror, code):
    d = data(tmp_path)
    env = Env(settings(d, mirror=mirror))
    with pytest.raises(bc.Refused) as e:
        bc.adopt(env.s, d, env.set, env.backup, None)
    assert e.value.code == code and env.order == [] and bc.load(d)["copies"] == []


def test_adopt_needs_the_standard_layout(tmp_path):
    d = data(tmp_path)
    with pytest.raises(bc.Refused) as e:
        bc.plan_adopt(settings(d, layout="legacy"), d)
    assert e.value.code == "not_enabled"


def test_adopt_keeps_a_folder_under_the_backups_and_any_other_remote_kind(tmp_path):
    d = data(tmp_path, main=MAIN + "\n[box9]\ntype = webdav\nurl = https://dav.example.org\n")
    p = bc.plan_adopt(settings(d, mirror=f"{d}/backups/disk2/restic"), d)
    assert (p["id"], p["kind"], p["section"]) == ("my-copy-folder", "folder", None)
    p = bc.plan_adopt(settings(d, mirror="box9:restic/"), d)
    assert (p["id"], p["kind"], p["backend"], p["folder"]) == ("my-copy-rclone", "rclone", "webdav", "restic")
    assert p["section"].startswith("[my-copy-rclone]\ntype = webdav\n")


# ── run configs and putting refreshed tokens back (design H1/H2) ─────────────────────────────────

def _adopted(tmp_path):
    d = data(tmp_path)
    env = Env(settings(d))
    rec = bc.adopt(env.s, d, env.set, env.backup, None)
    return d, rec, os.path.join(d, "backups", "config", "rclone.conf")


def refreshed(text, cid, new_access):
    return text.replace(json.dumps(TOKEN), json.dumps(dict(TOKEN, access_token=new_access)), 1) if cid else text


def test_a_refreshed_token_goes_back_to_the_copy_and_the_main_file_is_untouched(tmp_path):
    d, rec, main = _adopted(tmp_path)
    run = bc.run_config(d, main, rec["id"])
    with open(run) as f:
        text = f.read()
    assert "[hetzner]" in text and "[media]" in text and f"[{rec['id']}]" in text
    assert text.count("[dropbox]") == 1                                  # the main file's own, beside the copy's
    assert stat.S_IMODE(os.stat(run).st_mode) == 0o600
    sec = bc.sections(text)                                              # what rclone does on a refresh
    sec[rec["id"]] = sec[rec["id"]].replace("invented-access-1", "invented-access-2")
    with open(run, "w") as f:
        f.write("".join(s + "\n" for s in sec.values()))
    assert bc.writeback(d, run) == ["copy"]
    assert "invented-access-2" in bc.read_conf(d, rec["id"])
    with open(main) as f:
        assert f.read() == MAIN
    assert not os.path.exists(run)


def test_a_new_sign_in_or_a_remove_during_the_run_wins_over_the_run(tmp_path):
    d, rec, main = _adopted(tmp_path)
    run = bc.run_config(d, main, rec["id"])
    sec = bc.sections(open(run).read())
    sec[rec["id"]] = sec[rec["id"]].replace("invented-access-1", "from-the-run")
    with open(run, "w") as f:
        f.write("".join(s + "\n" for s in sec.values()))
    bc.write_conf(d, rec["id"], f"[{rec['id']}]\ntype = dropbox\ntoken = {{\"access_token\":\"signed-in-again\"}}\n")
    assert bc.writeback(d, run) == []
    assert "signed-in-again" in bc.read_conf(d, rec["id"])
    run = bc.run_config(d, main, rec["id"])
    os.unlink(bc.conf_path(d, rec["id"]))                                 # removed meanwhile
    sec = bc.sections(open(run).read())
    sec[rec["id"]] = sec[rec["id"]].replace("signed-in-again", "from-the-run")
    with open(run, "w") as f:
        f.write("".join(s + "\n" for s in sec.values()))
    assert bc.writeback(d, run) == [] and bc.read_conf(d, rec["id"]) is None


def test_a_refreshed_main_section_goes_back_only_into_an_unchanged_main_file(tmp_path):
    d, rec, main = _adopted(tmp_path)
    run = bc.run_config(d, main, rec["id"])
    sec = bc.sections(open(run).read())
    sec["dropbox"] = sec["dropbox"].replace("invented-access-1", "main-refreshed")
    with open(run, "w") as f:
        f.write("".join(s + "\n" for s in sec.values()))
    assert bc.writeback(d, run) == ["main"]
    text = open(main).read()
    assert "main-refreshed" in text and "[hetzner]\ntype = s3" in text and "[media]\ntype = crypt" in text
    run = bc.run_config(d, main, rec["id"])
    sec = bc.sections(open(run).read())
    sec["dropbox"] = sec["dropbox"].replace("main-refreshed", "lost")
    with open(run, "w") as f:
        f.write("".join(s + "\n" for s in sec.values()))
    with open(main, "a") as f:
        f.write("\n[added]\ntype = local\n")                             # another writer since
    assert bc.writeback(d, run) == []
    assert "lost" not in open(main).read()


# ── the nightly run (scripts/backup.py) ──────────────────────────────────────────────────────────

class Night:
    """An invented world for step 5: rclone and restic answer, and record what ran with which config."""

    def __init__(self, tmp_path, monkeypatch, fail=()):
        self.calls, self.fail = [], set(fail)
        self.d = data(tmp_path)
        state = tmp_path / "state"
        state.mkdir()
        for k, v in {"HARDENED": True, "DATA_DIR": self.d, "BASE": f"{self.d}/backups", "BUCKET": "hetzner:invented",
                     "MIRROR": "", "RCLONE_CONF": f"{self.d}/backups/config/rclone.conf", "STATE_DIR": str(state),
                     "STATUS_FILE": str(state / "backup-status.json")}.items():
            monkeypatch.setattr(b, k, v, raising=False)     # DATA_DIR, RCLONE_CONF: the standard layout's only
        monkeypatch.setattr(b, "COPIES_RUN_HERE", set())
        monkeypatch.setattr(b, "rclone", self.rclone)
        monkeypatch.setattr(b, "restic", self.restic)

    def rclone(self, args, conf=None, **kw):
        self.calls.append(("rclone", args[0], args[1] if len(args) > 1 else "", args[2] if len(args) > 2 else "", conf))
        if args[0] == "lsf":
            return subprocess.CompletedProcess(args, 3, "", "")          # a new, empty place
        if args[0] == "size":
            return subprocess.CompletedProcess(args, 0, json.dumps({"count": 0}), "")
        if args[0] == "sync" and any(args[2].startswith(f) for f in self.fail):
            return subprocess.CompletedProcess(args, 1, "", "invented rclone failure /secret/path")
        return subprocess.CompletedProcess(args, 0, "", "")

    def restic(self, args, conf=None, **kw):
        self.calls.append(("restic", *args, conf))
        return subprocess.CompletedProcess(args, 0, json.dumps({"version": 2, "id": REPO}), "")

    def synced(self):
        return [c[3] for c in self.calls if c[:2] == ("rclone", "sync")]


def _on(d, kind, folder=None):
    rec = mk(d, kind, folder=folder)
    bc.write_conf(d, rec["id"], f"[{rec['id']}]\ntype = {kind}\ntoken = " + json.dumps(TOKEN) + "\n")
    v = bc.load(d)
    bc.find(v, rec["id"])["state"] = "on"
    bc.save(d, v)
    return rec["id"]


def test_each_copy_that_is_on_is_synced_in_order_with_its_own_config_and_none_else(tmp_path, monkeypatch):
    w = Night(tmp_path, monkeypatch)
    a = _on(w.d, "dropbox", "A")
    mk(w.d, "drive")                                                # new: not signed in, not on
    c = _on(w.d, "drive", "C")
    v = bc.load(w.d)
    bc.find(v, c)["state"] = "paused"
    bc.save(w.d, v)
    e = _on(w.d, "dropbox", "E")
    st, stats = {}, {}
    b.run_copies(st, b.copy_records(st), stats)
    assert w.synced() == [f"{a}:A/{REPO[:12]}", f"{e}:E/{REPO[:12]}"]
    confs = {c[4] for c in w.calls if c[0] == "rclone" and c[1] == "sync"}
    assert all(x and x.endswith(".run.conf") for x in confs) and len(confs) == 2
    assert stats["copies"] == {a: "new", e: "new"}
    assert st["copies"][a]["lastRun"]["ok"] and st["copies"][a]["lastOk"]
    assert not [f for f in os.listdir(os.path.join(w.d, "backups", "config", "copies")) if f.endswith(".run.conf")]


def test_one_copy_failing_leaves_the_others_and_never_says_rclones_text(tmp_path, monkeypatch):
    w = Night(tmp_path, monkeypatch, fail=("my-copy-dropbox:",))
    a, e = _on(w.d, "dropbox"), _on(w.d, "drive")
    st = {}
    b.run_copies(st, b.copy_records(st), {})
    assert st["copies"][a]["lastRun"]["ok"] is False and "rclone" not in st["copies"][a]["why"]
    assert st["copies"][e]["lastRun"]["ok"] is True


def test_a_copy_now_holding_the_copies_lock_leaves_tonights_copies_to_it_and_the_backup_goes_on(tmp_path, monkeypatch):
    w = Night(tmp_path, monkeypatch)
    _on(w.d, "dropbox")
    held = b.copies_lock()
    try:
        stats = {}
        b.run_copies({}, b.copy_records({}), stats)
        assert w.synced() == [] and stats["copies"] == "left to a Copy now"
    finally:
        held.close()


def test_an_adopted_mirror_is_copied_once_as_that_copy(tmp_path, monkeypatch):
    w = Night(tmp_path, monkeypatch)
    env = Env(settings(w.d))
    rec = bc.adopt(env.s, w.d, env.set, env.backup, None)
    monkeypatch.setattr(b, "MIRROR", "dropbox:Apps/invented/restic")     # an instance.env not yet re-read
    copies = b.copy_records({})
    assert b.legacy_mirror_off(copies) is True                            # BACKUP_MIRROR itself is not synced
    assert b.legacy_mirror_off([]) is False
    b.run_copies({}, copies, {})
    assert w.synced() == [f"{rec['id']}:Apps/invented/restic"]


def test_a_missing_sign_in_is_said_plainly_and_copies_nothing(tmp_path, monkeypatch):
    w = Night(tmp_path, monkeypatch)
    cid = _on(w.d, "dropbox")
    os.unlink(bc.conf_path(w.d, cid))
    st = {}
    b.run_copies(st, b.copy_records(st), {})
    assert w.synced() == [] and st["copies"][cid]["state"] == "unchecked"
    assert "sign-in is missing" in st["copies"][cid]["why"]


def test_saving_the_status_keeps_a_copy_now_result_written_meanwhile(tmp_path, monkeypatch):
    w = Night(tmp_path, monkeypatch)
    night = {"running_since": 1, "copies": {"my-copy-drive": {"lastOk": 5}}}
    b.save_status({"copies": {"my-copy-drive": {"lastOk": 5}}})
    b.save_copy("my-copy-drive", {"lastOk": 99, "lastRun": {"at": 99, "ok": True}})   # Copy now, beside the night
    monkeypatch.setattr(b, "COPIES_RUN_HERE", set())                     # the night's own process ran no copy
    b.save_status(night)
    assert b.load_status()["copies"]["my-copy-drive"]["lastOk"] == 99


def test_an_unreadable_list_runs_no_copy_and_says_so(tmp_path, monkeypatch):
    w = Night(tmp_path, monkeypatch)
    with open(bc.records_path(w.d), "w") as f:
        f.write("[")
    st = {}
    assert b.copy_records(st) == [] and "couldn't be read" in st["copies_error"]


# ── the page's side (scripts/copies_page.py) ─────────────────────────────────────────────────────

STATE = "Invented_State-1234"


@pytest.mark.parametrize("got", [
    f"http://localhost:53682/?state={STATE}&code=abc",
    f"http://127.0.0.1:53682/?code=abc&state={STATE}&scope=https://www.googleapis.com/auth/drive.file",
    f"  http://localhost:53682/?state={STATE}&code=a%2Fb  ",
])
def test_the_redirect_rclone_gets_is_rebuilt_from_its_own_fields(got):
    q = cp.check_redirect(got, STATE)
    assert q.startswith(f"state={STATE}&code=") and "localhost" not in q


@pytest.mark.parametrize("got, code", [
    (f"http://localhost:53683/?state={STATE}&code=abc", "bad_redirect"),
    (f"https://localhost:53682/?state={STATE}&code=abc", "bad_redirect"),
    (f"http://evil.example/?state={STATE}&code=abc", "bad_redirect"),
    (f"http://localhost:53682@evil.example/?state={STATE}&code=abc", "bad_redirect"),
    (f"http://localhost:53682/x?state={STATE}&code=abc", "bad_redirect"),
    (f"http://localhost:53682/?state={STATE}", "bad_redirect"),
    (f"http://localhost:53682/?state={STATE}&code=abc&next=http://x", "bad_redirect"),
    (f"http://localhost:53682/?state={STATE}&code=abc&code=def", "bad_redirect"),
    (f"http://localhost:53682/?state={STATE}&code=a b", "bad_redirect"),
    (f"http://localhost:53682/?state={STATE}&code=a;rm", "bad_redirect"),
    ("http://localhost:53682/?state=Another_State_999&code=abc", "stale"),
    (f"http://localhost:53682/?state={STATE}&error=access_denied", "denied"),
    (None, "bad_redirect"), ("x" * 5000, "bad_redirect"),
])
def test_any_other_address_is_refused(got, code):
    with pytest.raises(cp.Refused) as e:
        cp.check_redirect(got, STATE)
    assert e.value.code == code


def test_only_the_providers_own_consent_page_goes_to_the_app():
    ok = f"https://www.dropbox.com/oauth2/authorize?client_id=x&state={STATE}"
    assert cp.provider_url(ok, "dropbox") == (ok, STATE)
    assert cp.provider_url(f"https://accounts.google.com/o/oauth2/auth?state={STATE}", "drive")
    for bad in (f"http://www.dropbox.com/oauth2/authorize?state={STATE}", f"https://www.dropbox.com.evil/oauth2/authorize?state={STATE}",
                f"https://www.dropbox.com/other?state={STATE}", f"https://www.dropbox.com:444/oauth2/authorize?state={STATE}",
                f"https://u@www.dropbox.com/oauth2/authorize?state={STATE}", "https://www.dropbox.com/oauth2/authorize",
                f"https://accounts.google.com/o/oauth2/auth?state={STATE}"):
        assert cp.provider_url(bad, "dropbox") is None, bad


class Page:
    """The connector's copies with the scheduler's container faked: copy-signin writes the provider's address to the
    mailbox, copy-check answers, copy records the call. Background work runs at once."""

    def __init__(self, tmp_path, check=None):
        self.d = data(tmp_path)
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.s = settings(self.d, mirror="")
        self.logs, self.execs, self.t = [], [], 1_000_000.0
        self.check = check or {"verdict": "new", "why": "A new second copy: it is made now.", "account": "jane.doe@example.org"}
        self.c = cp.Copies(str(self.state), lambda: self.s, self.exec, self.logs.append, now=lambda: self.t,
                           background=self.bg, sleep=self.sleep)
        self.deferred = []

    def bg(self, fn):
        self.deferred.append(fn)

    def drain(self):
        while self.deferred:
            self.deferred.pop(0)()

    def sleep(self, s):
        self.t += s

    def exec(self, argv, timeout):
        self.execs.append(argv)
        cid = argv[1]
        if argv[0] == "copy-signin":
            box = self.c.mailbox(cid)
            with open(os.path.join(box, "url"), "w") as f:
                f.write(f"https://www.dropbox.com/oauth2/authorize?client_id=x&state={STATE}\n")
            return 0, ""
        if argv[0] == "copy-check":
            return 0, "noise\nCOPYCHECK " + json.dumps(self.check) + "\n"
        return 0, ""

    def token(self, cid, tok=TOKEN):
        with open(os.path.join(self.c.mailbox(cid), "token"), "w") as f:
            f.write(json.dumps(tok))


def _expire_skipped(page):
    """The 15-minute expiry is its own test; here it is not run."""
    page.deferred = [f for f in page.deferred if "_expire" not in f.__code__.co_names]


def test_from_made_to_on_the_owner_signs_what_he_saw(tmp_path):
    p = Page(tmp_path)
    v = p.c.view(mk(p.d, "dropbox", made_by="assistant"))
    assert v["state"] == "needs_signin" and v["actions"] == ["signin", "remove"] and v["signed"] == []
    assert v["grant"].startswith("Dropbox will ask you to allow rclone") and "whole" in v["grant"]
    v = p.c.start_signin(v["id"])
    login = v["signin"]["login"]
    assert v["state"] == "signing_in" and login["url"].startswith("https://www.dropbox.com/oauth2/authorize")
    assert login["catch"] == ["http://localhost:53682/", "http://127.0.0.1:53682/"] and login["input"]["secret"] is True
    _expire_skipped(p)
    v = p.c.signin_input(v["id"], {"values": {"redirect": f"http://localhost:53682/?state={STATE}&code=invented-code"}})
    assert v["state"] == "checking"
    with open(os.path.join(p.c.mailbox(v["id"]), "redirect")) as f:
        assert f.read() == f"state={STATE}&code=invented-code"
    p.token(v["id"])
    p.drain()
    assert not os.path.exists(p.c.mailbox(v["id"]))
    conf = bc.read_conf(p.d, v["id"])
    assert conf.startswith("[my-copy-dropbox]\ntype = dropbox\ntoken = {") and "invented-refresh-1" in conf
    v = p.c.view(bc.find(bc.load(p.d), "my-copy-dropbox"))
    assert v["state"] == "ready" and v["account"] == "jane.doe@example.org" and v["head"]
    assert v["signed"] == ["on"] and v["place"] == "Dropbox ▸ Suslik backup copy"
    with pytest.raises(cp.Refused) as e:
        p.c.signed_on(v["id"], "0" * 12)
    assert e.value.code == "stale"
    assert "is on" in p.c.signed_on(v["id"], v["head"])
    p.drain()
    assert ["copy", v["id"]] in p.execs                                    # the first copy starts at once
    after = p.c.view(bc.find(bc.load(p.d), v["id"]))
    assert after["state"] == "on" and after["signed"] == ["pause"]   # pausing lowers protection: signed
    blob = json.dumps([p.logs, after])
    for secret in ("invented-code", "invented-refresh-1", "invented-access-1"):
        assert secret not in blob


def test_a_copy_that_is_on_or_paused_can_never_be_signed_in_again(tmp_path):
    p = Page(tmp_path)
    cid = _on(p.d, "dropbox")
    with pytest.raises(cp.Refused) as e:
        p.c.start_signin(cid)
    assert e.value.code == "wrong_state"
    bc.pause(cid, data_dir=p.d)
    with pytest.raises(cp.Refused):
        p.c.start_signin(cid)
    assert p.execs == []


def test_resume_is_unsigned_only_from_paused_and_on_is_always_signed(tmp_path):
    p = Page(tmp_path)
    cid = _on(p.d, "dropbox")
    addon = p.state / "connectors" / cid
    addon.mkdir(parents=True)
    (addon / "definition.json").write_text("{}")
    (addon / "on").write_text("")
    assert "Paused" in p.c.signed_pause(cid)                              # the signed backup.copy.pause
    assert p.c.view(bc.find(bc.load(p.d), cid))["state"] == "paused" and not (addon / "on").exists()
    assert p.c.set_folder(cid, {"on": True})["state"] == "on"
    assert (addon / "on").exists()                                        # the add-on is on again with it
    fresh = mk(p.d, "drive")["id"]
    for body in ({"on": True}, {"on": True, "folder": "x"}, {"paused": False}):
        with pytest.raises(cp.Refused) as e:
            p.c.set_folder(fresh, body)
        assert e.value.code in ("signed_required", "bad_request")
    assert bc.find(bc.load(p.d), fresh)["state"] == "new"


def test_a_new_sign_in_after_the_check_makes_the_old_head_stale(tmp_path):
    p = Page(tmp_path)
    cid = mk(p.d, "dropbox")["id"]
    p.c.start_signin(cid)
    _expire_skipped(p)
    p.c.signin_input(cid, {"values": {"redirect": f"http://localhost:53682/?state={STATE}&code=c1"}})
    p.token(cid)
    p.drain()
    old = p.c.view(bc.find(bc.load(p.d), cid))["head"]
    p.c.start_signin(cid)
    _expire_skipped(p)
    p.c.signin_input(cid, {"values": {"redirect": f"http://localhost:53682/?state={STATE}&code=c2"}})
    p.token(cid, dict(TOKEN, refresh_token="invented-refresh-other"))
    p.drain()
    with pytest.raises(cp.Refused) as e:
        p.c.signed_on(cid, old)
    assert e.value.code == "stale"


def test_a_refused_place_cannot_be_turned_on(tmp_path):
    p = Page(tmp_path, check={"verdict": "refused", "why": "The second copy's folder holds other files (x). Empty it."})
    cid = mk(p.d, "dropbox")["id"]
    p.c.start_signin(cid)
    _expire_skipped(p)
    p.c.signin_input(cid, {"values": {"redirect": f"http://localhost:53682/?state={STATE}&code=c"}})
    p.token(cid)
    p.drain()
    v = p.c.view(bc.find(bc.load(p.d), cid))
    assert v["state"] == "refused" and "other files" in v["detail"] and v["head"] is None
    with pytest.raises(cp.Refused) as e:
        p.c.signed_on(cid, bc.head(bc.find(bc.load(p.d), cid), p.d))
    assert e.value.code == "not_ready"


def test_a_sign_in_that_gives_no_token_fails_plainly(tmp_path):
    p = Page(tmp_path)
    cid = mk(p.d, "dropbox")["id"]
    p.c.start_signin(cid)
    _expire_skipped(p)
    p.c.signin_input(cid, {"values": {"redirect": f"http://localhost:53682/?state={STATE}&code=c"}})
    with open(os.path.join(p.c.mailbox(cid), "failed"), "w") as f:
        f.write("refused\n")
    p.drain()
    v = p.c.view(bc.find(bc.load(p.d), cid))
    assert v["state"] == "needs_signin" and "didn't finish" in v["detail"] and bc.read_conf(p.d, cid) is None


def test_input_without_a_waiting_sign_in_is_refused(tmp_path):
    p = Page(tmp_path)
    cid = mk(p.d, "dropbox")["id"]
    with pytest.raises(cp.Refused) as e:
        p.c.signin_input(cid, {"values": {"redirect": f"http://localhost:53682/?state={STATE}&code=c"}})
    assert e.value.code == "wrong_state"


def test_copy_now_once_an_hour_and_never_beside_a_backup_or_another_copy(tmp_path):
    p = Page(tmp_path)
    cid = _on(p.d, "dropbox")
    other = _on(p.d, "drive")
    assert p.c.copy_now(cid)["started"] is True
    with pytest.raises(cp.Refused) as e:
        p.c.copy_now(other)
    assert e.value.code == "running"
    p.drain()
    with pytest.raises(cp.Refused) as e:
        p.c.copy_now(cid)
    assert e.value.code == "too_soon" and e.value.extra["retryAfterSec"] > 0
    (p.state / "backup-status.json").write_text(json.dumps({"running_since": 5}))
    with pytest.raises(cp.Refused) as e:
        p.c.copy_now(other)
    assert e.value.code == "running"


def test_removing_the_add_on_removes_the_record_and_its_sign_in_and_nothing_else(tmp_path):
    p = Page(tmp_path)
    cid = _on(p.d, "drive")
    keep = _on(p.d, "dropbox")
    bc.remove_record(cid, data_dir=p.d)
    assert [c["id"] for c in bc.load(p.d)["copies"]] == [keep] and bc.read_conf(p.d, cid) is None
    bc.remove_record(cid, data_dir=p.d)                                   # twice: nothing


def test_the_add_on_row_says_what_is_left_to_set_up_and_how_the_last_copy_went(tmp_path):
    p = Page(tmp_path)
    st = str(p.state)
    cid = mk(p.d, "dropbox")["id"]
    v = bc.addon_view(cid, p.d, st)
    assert v["setup"] == "Finish setting up: sign in to Dropbox." and v["rowState"] == "waiting"
    bc.write_conf(p.d, cid, f"[{cid}]\ntype = dropbox\ntoken = " + json.dumps(TOKEN) + "\n")
    assert bc.addon_view(cid, p.d, st)["setup"] == "Checking Dropbox."
    rv = bc.load(p.d)
    rec = bc.find(rv, cid)
    rec["check"] = {"verdict": "new", "why": "", "at": 1, "head": bc.head(rec, p.d)}
    bc.save(p.d, rv)
    assert bc.addon_view(cid, p.d, st)["setup"] == "Finish setting up: turn the copy on."
    rec["state"] = "on"
    bc.save(p.d, rv)
    assert bc.addon_view(cid, p.d, st)["rowDetail"] == "On: the first copy runs after the next backup."
    (p.state / "backup-status.json").write_text(json.dumps({"copies": {cid: {
        "lastRun": {"at": 500, "ok": False}, "why": "The copy didn't finish; it is tried again next night.",
        "error": "rclone /secret/path"}}}))
    v = bc.addon_view(cid, p.d, st)
    assert v["rowState"] == "failed" and v["lastRun"] == {"at": 500, "ok": False, "did": "",
                                                          "why": "The copy didn't finish; it is tried again next night."}
    assert "rclone" not in json.dumps(v) and "setup" not in v
    bc.pause(cid, data_dir=p.d)
    assert bc.addon_view(cid, p.d, st)["rowState"] == "off"
    assert bc.addon_view("my-copy-drive", p.d, st)["rowState"] == "failed"     # no record


def test_adopt_lists_the_copy_among_his_add_ons_and_unadopt_takes_it_away(tmp_path):
    d = data(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    status = state / "backup-status.json"
    status.write_text("{}")
    env = Env(settings(d))
    rec = bc.adopt(env.s, d, env.set, env.backup, str(status))
    defn = json.loads((state / "connectors" / rec["id"] / "definition.json").read_text())
    assert defn["id"] == "my-copy-dropbox" and defn["addon"]["recipe"] == "backup-copy"
    assert defn["addon"]["with"] == {"kind": "dropbox", "folder": "Apps/invented/restic"}
    assert (state / "connectors" / rec["id"] / "on").exists()
    import addon_recipes
    import connectors_registry
    assert addon_recipes.check("backup-copy", defn["addon"]["with"]) == []
    assert [d["id"] for d in connectors_registry.custom_specs(state / "connectors")] == ["my-copy-dropbox"]  # a valid add-on
    bc.unadopt(env.s, d, rec["id"], env.set, str(status))
    assert not (state / "connectors" / rec["id"]).exists()


def test_the_assistants_list_has_no_account_and_no_place(tmp_path):
    p = Page(tmp_path)
    cid = _on(p.d, "dropbox")
    v = bc.load(p.d)
    bc.find(v, cid)["account"] = "jane.doe@example.org"
    bc.save(p.d, v)
    brief = p.c.brief()
    assert set(brief[0]) == {"id", "title", "state", "detail", "lastRun"}
    assert "example.org" not in json.dumps(brief)


def test_copies_are_not_offered_on_the_old_layout_or_without_backups(tmp_path):
    p = Page(tmp_path)
    cid = mk(p.d, "dropbox")["id"]
    p.s["STACK_LAYOUT"] = "legacy"
    assert p.c.summary() == {}
    with pytest.raises(cp.Refused) as e:
        p.c.start_signin(cid)
    assert e.value.status == 501
    p.s["STACK_LAYOUT"], p.s["BACKUP_REMOTE"] = "hardened", ""
    with pytest.raises(cp.Refused) as e:
        p.c.start_signin(cid)
    assert e.value.code == "not_set_up"


def test_labels_count_the_copies():
    assert [cp.ORDINALS[i] for i in range(3)] == ["Second", "Third", "Fourth"]


# ── the signed changes on the host's side ────────────────────────────────────────────────────────

def test_the_unsigned_pause_of_an_add_on_is_refused_for_a_copy():
    import addon_recipes
    with pytest.raises(addon_recipes.Refused):
        addon_recipes.pause("backup-copy", "my-copy-dropbox")


def test_the_hosts_instruction_names_the_copy_and_what_he_saw():
    assert connectapi.instruction("backup.copy.on", {"id": "my-copy-dropbox", "head": "a" * 12}) == \
        {"op": "backup.copy.on", "id": "my-copy-dropbox", "head": "a" * 12}
    assert connectapi.instruction("backup.copy.pause", {"id": "my-copy-drive-2"}) == \
        {"op": "backup.copy.pause", "id": "my-copy-drive-2"}
    for op, a in (("backup.copy.on", {"id": "my-copy-dropbox"}), ("backup.copy.on", {"id": "my-copy-dropbox", "head": "A" * 12}),
                  ("backup.copy.on", {"id": "my-copy-dropbox", "head": "a" * 12, "secret": "x"}),
                  ("backup.copy.on", {"id": "../etc", "head": "a" * 12}),
                  ("backup.copy.on", {"id": "my-copy-dropbox-1", "head": "a" * 12}),
                  ("backup.copy.pause", {"id": "my-copy-dropbox", "head": "a" * 12}),
                  ("backup.copy.delete", {"id": "my-copy-dropbox"})):
        with pytest.raises(connectapi.Refused):
            connectapi.instruction(op, a)
