# SPDX-License-Identifier: AGPL-3.0-only
"""Statuses that must say what is true (./install doctor, the health monitor and the apps alike):

- the media restore test reaches an online store over the network, and still proves a store on this disk keeps
  nothing in plain (scripts/installer.py media_roundtrip);
- a WhatsApp import where the only trouble is a phone still without its own key is "imported N of M phones; +NNNN
  needs its key", not a failed job; a real failure stays one (scripts/whatsapp_summary.py, whatsapp-importer/import.sh);
- a job that waits for the memory cap is "paused until <time>", and nothing says "running" when no process runs it
  (scripts/job_view.py, stack/scheduler/scheduler.py, scripts/feeder-guard.sh)."""
import fcntl
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time


ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import job_view  # noqa: E402
import sources  # noqa: E402
import whatsapp_summary  # noqa: E402

spec = importlib.util.spec_from_file_location("installer_status_truth", ROOT / "scripts" / "installer.py")
ins = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ins)


def _scheduler(tmp_path, monkeypatch):
    monkeypatch.setenv("MYBOT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MYBOT_ROOT", str(ROOT))
    sp = importlib.util.spec_from_file_location("scheduler_status_truth", ROOT / "stack" / "scheduler" / "scheduler.py")
    mod = importlib.util.module_from_spec(sp)
    sp.loader.exec_module(mod)
    os.makedirs(mod.LOG_DIR, exist_ok=True)
    return mod


# ----------------------------------------------------------------------------- 1. the media restore test

LOCAL = "[mediacrypt]\ntype = crypt\nremote = /srv/data/media/store\npassword = x\npassword2 = y\n"
S3 = ("[suslik-media-s3]\ntype = s3\nprovider = Other\n\n"
      "[mediacrypt]\ntype = crypt\nremote = suslik-media-s3:bucket/enc\npassword = x\npassword2 = y\n")


def test_which_media_stores_are_on_this_disk():
    assert ins.media_store_local(LOCAL, "mediacrypt:") is True
    assert ins.media_store_local(S3, "mediacrypt:") is False                  # the owner's: crypt over S3
    box = "[suslik-media-box]\ntype = sftp\nhost = u1.your-storagebox.de\n\n[mediacrypt]\ntype = crypt\nremote = suslik-media-box:suslik/media\n"
    assert ins.media_store_local(box, "mediacrypt:") is False
    chain = "[disk]\ntype = local\n\n[a]\ntype = alias\nremote = disk:/srv/m\n\n[mediacrypt]\ntype = crypt\nremote = a:x\n"
    assert ins.media_store_local(chain, "mediacrypt:") is True
    assert ins.media_store_local("[mediacrypt]\ntype = crypt\nremote = :local:/srv/m\n", "mediacrypt:") is True
    assert ins.media_store_local("[mediacrypt]\ntype = crypt\nremote = :s3:bucket\n", "mediacrypt:") is False
    assert ins.media_store_local("", "mediacrypt:") is False                  # unknown: the network is no harm
    loop = "[a]\ntype = alias\nremote = b:\n\n[b]\ntype = alias\nremote = a:\n"
    assert ins.media_store_local(loop, "a:") is False


class FakeRclone:
    """docker run … rclone: rcat keeps what it is given, cat gives it back; `plain` also leaves it unencrypted in the
    store directory (a store that is not encrypted)."""

    def __init__(self, store: pathlib.Path, plain: bool = False):
        self.store, self.plain, self.calls, self.kept = store, plain, [], {}

    def __call__(self, argv, input=None, **kw):
        self.calls.append(argv)
        verb, target = argv[-2], argv[-1]
        out = b""
        if verb == "rcat":
            self.kept[target] = input
            if self.plain:
                self.store.mkdir(parents=True, exist_ok=True)
                (self.store / "f.bin").write_bytes(input)
        elif verb == "cat":
            out = self.kept.get(target, b"")
        return subprocess.CompletedProcess(argv, 0, out, b"")


def _media(tmp_path, conf: str) -> dict:
    (tmp_path / "media" / "config").mkdir(parents=True)
    (tmp_path / "media" / "config" / "rclone.conf").write_text(conf)
    return {"DATA_DIR": str(tmp_path), "MEDIA_REMOTE": "mediacrypt:"}


def test_an_online_store_is_tested_over_the_network_and_reads_back(tmp_path):
    settings = _media(tmp_path, S3)
    rc = FakeRclone(tmp_path / "media" / "store")
    assert ins.media_roundtrip(settings, runner=rc) is True
    assert rc.calls and all("--network" not in argv for argv in rc.calls)
    # the store directory is unused by an online store: what lies there says nothing about the bucket
    plain = FakeRclone(tmp_path / "media" / "store", plain=True)
    assert ins.media_roundtrip(settings, runner=plain) is True


def test_a_store_on_this_disk_is_tested_offline_and_must_not_keep_the_file_in_plain(tmp_path):
    settings = _media(tmp_path, LOCAL)
    rc = FakeRclone(tmp_path / "media" / "store")
    assert ins.media_roundtrip(settings, runner=rc) is True
    assert all(argv[argv.index("--network") + 1] == "none" for argv in rc.calls)
    assert ins.media_roundtrip(settings, runner=FakeRclone(tmp_path / "media" / "store", plain=True)) is False


def test_a_store_that_does_not_read_back_fails(tmp_path):
    settings = _media(tmp_path, S3)

    def broken(argv, input=None, **kw):
        return subprocess.CompletedProcess(argv, 1 if argv[-2] == "rcat" else 0, b"", b"")
    assert ins.media_roundtrip(settings, runner=broken) is False


# ----------------------------------------------------------------------------- 2. WhatsApp: a phone without its key

def test_the_import_summary_names_the_phone_that_needs_its_key():
    ok, key = {"state": "ok"}, {"state": "needs_key", "why": "crypt14"}
    assert whatsapp_summary.summary({"15550000101": ok, "15550000202": ok, "15550000303": key}) == \
        "Imported 2 of 3 phones; +0303 needs its own backup key."
    assert whatsapp_summary.summary({"15550000101": ok, "15550000202": key, "15550000303": key}) == \
        "Imported 1 of 3 phones; +0202 and +0303 need their own backup keys."
    assert whatsapp_summary.summary({"15550000101": ok, "15550000202": ok}) is None          # all imported
    assert whatsapp_summary.summary({"15550000101": ok, "15550000303": key, "15550000202": {"state": "failed"}}) is None
    assert whatsapp_summary.summary({}) is None


def _daily(tmp_path, statuses: dict, rc: int = 0):
    """scripts/whatsapp-daily.sh with an import that leaves these phones' results."""
    for rel in ("scripts/whatsapp-daily.sh", "scripts/whatsapp_summary.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, tmp_path / rel)
    (tmp_path / "scripts" / "sources.py").write_text("import sys\nsys.exit(0)\n")
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "instance_settings.sh").write_text("")
    data = tmp_path / "whatsapp-importer" / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / ".status.11111111111.json").write_text(json.dumps({"state": "needs_key", "why": "", "at": 1}))  # an old run's
    writes = "".join(f"printf '%s' '{json.dumps(dict(st, at='NOW'))}' | sed \"s/\\\"NOW\\\"/$(date +%s)/\" > "
                     f"whatsapp-importer/data/.status.{n}.json\n" for n, st in statuses.items())
    imp = tmp_path / "scripts" / "whatsapp-import.sh"
    imp.write_text("#!/usr/bin/env bash\n" + writes + f"exit {rc}\n")
    imp.chmod(0o755)
    return subprocess.run(["bash", "scripts/whatsapp-daily.sh"], cwd=tmp_path, capture_output=True, text=True, timeout=60)


def test_an_import_whose_only_trouble_is_a_keyless_phone_is_partial_not_failed(tmp_path, monkeypatch):
    out = _daily(tmp_path, {"15550000101": {"state": "ok", "why": ""}, "15550000202": {"state": "ok", "why": ""},
                            "15550000303": {"state": "needs_key", "why": "crypt14"}})
    assert out.returncode == 0
    assert "partial: Imported 2 of 3 phones; +0303 needs its own backup key." in out.stdout.splitlines(), out.stdout
    # the scheduler keeps that line; doctor, the apps and the health monitor read it the same way
    s = _scheduler(tmp_path, monkeypatch)
    monkeypatch.setattr(s, "notify", lambda m: None)
    line = "partial: Imported 2 of 3 phones; +0303 needs its own backup key."
    job = s.manifest._job("whatsapp-import", {"module": "whatsapp", "run": [f"echo '{line}'"], "cron": ["30 16 * * *"]})
    assert s.run_job(job) == "success"
    st = s.read_state("whatsapp-import")
    now = st["last_end"] + 3600
    assert ins.job_report(st, now) == ("todo", "last run 60 min ago: imported 2 of 3 phones; +0303 needs its own backup key")
    monkeypatch.setattr(sources, "systemd_host", lambda: False)
    last = sources.last_run("whatsapp-import", None, {})
    assert last["ok"] is True and last["running"] is False
    assert last["message"] == "Imported 2 of 3 phones; +0303 needs its own backup key."
    hc = _healthcheck(monkeypatch, tmp_path)
    assert hc.scheduler_problems({"whatsapp-import": job}, {"whatsapp-import": st}, now, now) == []


def test_a_real_import_failure_stays_a_failure(tmp_path, monkeypatch):
    out = _daily(tmp_path, {"15550000101": {"state": "ok", "why": ""}, "15550000303": {"state": "needs_key", "why": ""},
                            "15550000202": {"state": "failed", "why": ""}}, rc=1)
    assert out.returncode == 1 and "partial:" not in out.stdout
    out = _daily(tmp_path, {"15550000101": {"state": "ok", "why": ""}, "15550000303": {"state": "needs_key", "why": ""},
                            "15550000202": {"state": "failed", "why": ""}}, rc=0)
    assert "partial:" not in out.stdout                     # never "imported N of M" over a phone that failed
    assert ins.job_report({"last_start": 100, "last_end": 200, "result": "failed", "said": {}}, 3800)[0] == "FAIL"


def _healthcheck(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    sp = importlib.util.spec_from_file_location("healthcheck_status_truth", ROOT / "scripts" / "healthcheck.py")
    mod = importlib.util.module_from_spec(sp)
    sp.loader.exec_module(mod)
    return mod


def _importer(tmp_path, *, status: dict | None, on_disk: str | None, own_key: bool, said_uploading: bool = False,
              download: bool = False, restore="fail"):
    """whatsapp-importer/import.sh for a phone whose download fails (its backup mid-upload on Drive; said_uploading:
    wabdd said so in the download's own log), or (download) whose download works and whose decrypt fails."""
    wa = tmp_path / "wa"
    (wa / "tokens").mkdir(parents=True)
    (wa / "tokens" / "me@example.org_master.txt").write_text("t")
    n = "15550000303"
    if status is not None:
        (wa / f".status.{n}.json").write_text(json.dumps(status))
    if on_disk:
        (wa / "backups" / n / "Databases").mkdir(parents=True)
        (wa / "backups" / n / "Databases" / on_disk).write_bytes(b"x")
    script = (ROOT / "whatsapp-importer" / "import.sh").read_text().replace("WA=/wa\n", f"WA={wa}\n", 1)
    (tmp_path / "import.sh").write_text(script)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    said = 'echo "Backup clients/wa/backups/$WHATSAPP_BACKUP_NAME is still uploading, skipping"\n' if said_uploading else ""
    reported = "15550000101" if restore == "other" else n
    py = (f'echo "Backup: {reported} (2026-12-07T10:00:00Z)"' if download else
          said + 'if [ -n "${LIST_ONLY:-}" ]; then echo "clients/wa/backups/$WHATSAPP_BACKUP_NAME uploading"; exit 0; fi\nexit 1')
    # wabdd decrypt: "MAC does not match" on the database, as the shared key gives on a phone with its own
    wabdd = 'echo "Error: MAC does not match" >&2\nexit 1'
    if restore in ("bad", "good"):
        old = wa / "backups" / f"{n}-decrypted" / "Databases"
        old.mkdir(parents=True)
        (old / "msgstore.db").write_bytes(b"previous")
        (old / "msgstore-increment-1.db").write_bytes(b"increment")
        (wa / f"result.{n}.json").write_text("previous")
        wabdd = 'mkdir -p "${!#}/Databases"\necho garbage > "${!#}/Databases/msgstore.db"'
        if restore == "good":
            wabdd = """mkdir -p "${!#}/Databases"
python3 -c 'import sqlite3,sys; sqlite3.connect(sys.argv[1]).execute("CREATE TABLE chat(id)")' "${!#}/Databases/msgstore.db"
"""
            script = script.replace("/work/whatsapp-importer/", str(ROOT / "whatsapp-importer") + "/")
            (tmp_path / "import.sh").write_text(script)
            (bin_ / "wtsexporter").write_text('#!/bin/bash\nwhile [ "$1" != --json ]; do shift; done\necho "{}" > "$2"\n')
            (bin_ / "wtsexporter").chmod(0o755)
    for name, body in (("python", py), ("sleep", "exit 0"), ("wabdd", wabdd)):
        (bin_ / name).write_text("#!/usr/bin/env bash\n" + body + "\n")
        (bin_ / name).chmod(0o755)
    env = {"PATH": f"{bin_}:{os.environ['PATH']}", "WHATSAPP_BACKUP_EMAIL": "me@example.org",
           "WHATSAPP_DECRYPTION_KEY": "a" * 64, "HOME": str(tmp_path)}
    if own_key:
        env[f"WHATSAPP_DECRYPTION_KEY_{n}"] = "b" * 64
    r = subprocess.run(["bash", str(tmp_path / "import.sh"), n], capture_output=True, text=True, env=env, timeout=60)
    reason = (wa / f".reason.{n}").read_text().strip() if (wa / f".reason.{n}").exists() else ""
    return r.returncode, reason


def test_a_keyless_phone_whose_download_fails_still_needs_its_key(tmp_path):
    """2026-12-07: +0303 (CRYPT14, no key of its own) was mid-upload on Drive; the download failed and the whole
    import read "failed" though the other phones imported. It still needs its key: that is what it says."""
    assert _importer(tmp_path / "a", status={"state": "needs_key", "why": "crypt14", "at": 1}, on_disk=None,
                     own_key=False) == (4, "crypt14")
    assert _importer(tmp_path / "b", status={"state": "failed", "why": "", "at": 1}, on_disk="msgstore.db.crypt14",
                     own_key=False) == (4, "crypt14")
    # a phone with its own key, or one never known to need one, whose download fails: a real failure
    assert _importer(tmp_path / "c", status={"state": "needs_key", "why": "crypt14", "at": 1}, on_disk=None,
                     own_key=True)[0] == 1
    assert _importer(tmp_path / "d", status={"state": "ok", "why": "", "at": 1}, on_disk="msgstore.db.crypt15",
                     own_key=False)[0] == 1


def test_a_phone_whose_backup_is_still_uploading_is_not_a_failed_import(tmp_path):
    """2026-12-09/10: +6107's backup stayed mid-upload on Drive ("is still uploading, skipping") and the whole import
    read "failed": "It stopped with an error". The phone has to finish its backup; what it imported before stays."""
    assert _importer(tmp_path / "a", status={"state": "ok", "why": "", "at": 1}, on_disk="msgstore.db.crypt15",
                     own_key=False, said_uploading=True) == (6, "uploading")
    assert _importer(tmp_path / "b", status=None, on_disk=None, own_key=True, said_uploading=True) == (6, "uploading")
    # mid-upload by the listing alone, wabdd never said so: not known, a failure as before
    assert _importer(tmp_path / "c", status={"state": "ok", "why": "", "at": 1}, on_disk="msgstore.db.crypt15",
                     own_key=False)[0] == 1
    ok, up = {"state": "ok"}, {"state": "uploading", "why": "uploading"}
    assert whatsapp_summary.summary({"15550000101": ok, "15550000202": ok, "15550000303": up}) == \
        "Imported 2 of 3 phones; +0303's backup is still uploading from the phone."
    assert whatsapp_summary.summary({"15550000101": ok, "15550000202": {"state": "needs_key"}, "15550000303": up}) == \
        "Imported 1 of 3 phones; +0202 needs its own backup key; +0303's backup is still uploading from the phone."
    out = _daily(tmp_path / "d", {"15550000101": {"state": "ok", "why": ""}, "15550000202": {"state": "ok", "why": ""},
                                  "15550000303": up})
    assert "partial: Imported 2 of 3 phones; +0303's backup is still uploading from the phone." in out.stdout.splitlines()


def test_the_shared_key_that_does_not_open_a_keyless_phone_means_it_needs_its_own(tmp_path):
    """A phone without a key of its own is tried with the shared one; "MAC does not match" means it needs its own key
    (partial, "needs its own backup key"), not a failed import. A phone's own key that does not open it is a failure."""
    assert _importer(tmp_path / "a", status=None, on_disk="msgstore.db.crypt15", own_key=False, download=True) == \
        (4, "wrong_key")
    assert _importer(tmp_path / "b", status=None, on_disk="msgstore.db.crypt15", own_key=True, download=True) == \
        (1, "decrypt_failed")


def test_a_failed_import_names_the_phone_and_why_never_a_bare_error(tmp_path, monkeypatch):
    ok = {"state": "ok", "why": ""}
    assert whatsapp_summary.failure({"15550000101": ok, "15550000303": {"state": "failed", "why": "not_found"}}) == \
        "Imported 1 of 2 phones; +0303 did not import: its backup is not on Google Drive."
    assert whatsapp_summary.failure({"15550000101": ok, "15550000303": {"state": "failed", "why": ""},
                                     "15550000202": {"state": "needs_key", "why": "wrong_key"}}) == \
        "Imported 1 of 3 phones; +0303 did not import: its import failed; +0202 needs its own backup key."
    assert whatsapp_summary.failure({"15550000101": ok}) is None
    data = tmp_path / "wa"
    data.mkdir()
    (data / ".status.15550000101.json").write_text(json.dumps({"state": "ok", "why": "", "at": 200}))
    (data / ".status.15550000303.json").write_text(json.dumps({"state": "failed", "why": "increments_unread", "at": 200}))
    (data / ".status.15550000404.json").write_text(json.dumps({"state": "failed", "why": "", "at": 50}))   # an old run's
    sched = tmp_path / "state" / "scheduler"
    sched.mkdir(parents=True)
    (sched / "whatsapp-import.json").write_text(json.dumps({"last_start": 100, "last_end": 300, "result": "failed"}))
    monkeypatch.setenv("MYBOT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(sources, "systemd_host", lambda: False)
    last = sources.last_run("whatsapp-import", None, {"WHATSAPP_DATA_DIR": str(data)})
    assert last["ok"] is False
    assert last["message"] == "Imported 1 of 2 phones; +0303 did not import: its daily backups could not be read."
    (sched / "whatsapp-import.json").write_text(json.dumps({"last_start": 400, "last_end": 500, "result": "failed"}))
    assert sources.last_run("whatsapp-import", None, {"WHATSAPP_DATA_DIR": str(data)})["message"] == "It stopped with an error."


# ----------------------------------------------------------------------------- 3. paused, and never a stale "running"

def test_a_run_waiting_for_the_cap_is_paused_until_its_time_not_running():
    now = time.mktime((2026, 12, 8, 1, 0, 0, 0, 0, -1))
    st = {"last_start": now - 4 * 3600, "running": True, "result": "interrupted"}
    until = time.mktime((2026, 12, 10, 9, 0, 0, 0, 0, -1))
    v = job_view.view(st, now, {"until": until, "why": "the subscription cap holds the feeders"}, now - 30)
    assert v["status"] == "paused" and v["until"] == int(until)
    assert v["text"] == "paused until Thu 09:00 (the subscription cap holds the feeders); started 4 h ago"
    assert ins.job_report(st, now, {"until": until, "why": "x"}, now - 30)[0] == "ok"
    assert "running" not in ins.job_report(st, now, {"until": until, "why": "x"}, now - 30)[1]
    assert job_view.view(st, now, None, now - 30) == {"status": "running", "mark": "ok", "text": "running since 4 h ago", "until": None}


def test_running_is_never_said_when_the_scheduler_behind_it_has_stopped():
    now = 2_000_000.0
    st = {"last_start": now - 7200, "running": True}
    v = job_view.view(st, now, None, heartbeat=now - 3600)
    assert v["status"] == "stopped" and "running since" not in v["text"]
    assert ins.job_report(st, now, None, now - 3600)[0] == "FAIL"
    assert job_view.view(st, now, None, heartbeat=now - 60)["status"] == "running"


def test_the_scheduler_names_the_pause_file_and_clears_it_at_both_ends(tmp_path, monkeypatch):
    s = _scheduler(tmp_path, monkeypatch)
    monkeypatch.setattr(s, "notify", lambda m: None)
    pause = s.paused_path("t")
    with open(pause, "w") as f:
        f.write('{"until": 1, "why": "an old run"}')
    seen = tmp_path / "seen"
    job = s.manifest._job("t", {"module": "core", "cron": ["0 12 * * *"],
                                "run": [f"bash -c 'test -e \"$SUSLIK_JOB_PAUSED\" && echo stale > {seen}; "
                                        f"echo \"$SUSLIK_JOB_PAUSED\" >> {seen}; echo \"{{}}\" > \"$SUSLIK_JOB_PAUSED\"'"]})
    assert s.run_job(job) == "success"
    assert seen.read_text().splitlines() == [pause]          # the old pause was gone before the run began
    assert not os.path.exists(pause)                          # and this run's is gone after it ended


def test_a_running_mark_no_lock_holds_is_cleared_and_a_held_one_is_kept(tmp_path, monkeypatch):
    s = _scheduler(tmp_path, monkeypatch)
    now = time.time()
    s.write_state("gone", last_start=now - 3600, running=True)
    s.write_state("going", last_start=now - 3600, running=True)
    s.write_state("fresh", last_start=now - 5, running=True)
    with open(s.paused_path("gone"), "w") as f:
        f.write("{}")
    holder = subprocess.Popen(["flock", os.path.join(s.STATE_DIR, "going.lock"), "sleep", "30"])
    try:
        for _ in range(50):
            with open(os.path.join(s.STATE_DIR, "going.lock"), "a") as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(f, fcntl.LOCK_UN)
                    time.sleep(0.1)
                except OSError:
                    break
        assert s.clear_stale_running(["gone", "going", "fresh"], now) == ["gone"]
    finally:
        holder.kill()
        holder.wait()
    assert s.read_state("gone")["running"] is False and s.read_state("gone")["result"] == "interrupted"
    assert not os.path.exists(s.paused_path("gone"))
    assert s.read_state("going")["running"] is True and s.read_state("fresh")["running"] is True


def _again(tmp_path, answers):
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    pause = tmp_path / "t.paused"
    (root / "answers").write_text("\n".join(answers) + "\n")
    # each answer also notes what the pause file said when it was asked
    (root / "scripts" / "memory_import.py").write_text(
        "import os, sys\nlines = open('answers').read().splitlines()\nprint(lines[0])\n"
        "open('answers', 'w').write('\\n'.join(lines[1:]) + '\\n')\n"
        f"p = {str(pause)!r}\nopen('asked', 'a').write((open(p).read() if os.path.exists(p) else '-') + '\\n')\n")
    shutil.copy(ROOT / "scripts" / "feeder-guard.sh", root / "scripts")
    r = subprocess.run(["bash", "-c", '. scripts/feeder-guard.sh\nfeeder_again telegram 3 && echo GO || echo END'],
                       cwd=root, capture_output=True, text=True, timeout=30,
                       env=dict(os.environ, FEEDER_AGAIN_PAUSE_S="0", FEEDER_WAIT_POLL_S="0.1", SUSLIK_JOB_PAUSED=str(pause)))
    return r.stdout.strip(), (root / "asked").read_text().splitlines(), pause.exists()


def test_a_feeder_waiting_for_the_cap_says_until_when_and_unsays_it_when_it_goes_on(tmp_path):
    out, asked, left = _again(tmp_path / "a", ["wait 1999999999 the subscription cap holds the feeders", "continue"])
    assert out == "GO" and not left
    assert asked[0] == "-" and json.loads(asked[1]) == {"until": 1999999999, "why": "the subscription cap holds the feeders"}
    out, asked, left = _again(tmp_path / "b", ["wait 1999999999 your import cap is reached", "idle caught up"])
    assert out == "END" and not left


def test_the_apps_read_paused_and_stopped_from_the_scheduler(tmp_path, monkeypatch):
    monkeypatch.setenv("MYBOT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(sources, "systemd_host", lambda: False)
    sched = tmp_path / "state" / "scheduler"
    sched.mkdir(parents=True)
    now = time.time()
    (sched / "heartbeat").write_text(str(int(now)))
    (sched / "telegram-incremental.json").write_text(json.dumps({"last_start": now - 3600, "running": True}))
    (sched / "telegram-incremental.paused").write_text(json.dumps({"until": int(now + 86400), "why": "the cap holds"}))
    last = sources.last_run("telegram-incremental", None, {})
    assert last["running"] is False and last["ok"] is True
    assert last["paused"] == {"until": int(now + 86400), "why": "the cap holds"}
    (sched / "telegram-incremental.paused").unlink()
    assert sources.last_run("telegram-incremental", None, {})["running"] is True
    (sched / "heartbeat").write_text(str(int(now - 3600)))
    last = sources.last_run("telegram-incremental", None, {})
    assert last["running"] is False and last["ok"] is False and "did not finish" in last["message"]


def test_the_host_import_keeps_a_phone_still_uploading_out_of_its_failures():
    """scripts/whatsapp-import.sh: the importer's exit 6 is the phone's "uploading", not a failed number, and the run
    does not fail for it (the daily job says it as "partial: …"); the health monitor says what the owner does."""
    text = (ROOT / "scripts" / "whatsapp-import.sh").read_text()
    branch = text[text.index('elif [ "$rc" = 6 ]; then'):text.index('elif [ "$rc" != 0 ]; then')]
    assert 'status "$N" uploading' in branch and "FAILED=" not in branch and "continue" in branch
    fails = next(line for line in text.splitlines() if line.startswith("if [ -n \"$FAILED\" ]"))
    assert "UPLOADING" not in fails
    hc = _healthcheck_module()
    (p,) = hc.whatsapp_number_problems(["15550000303"], {"15550000303": {"state": "uploading", "why": "uploading", "at": 1}}, 2)
    assert p.key == "whatsapp:15550000303:uploading" and "still uploading from the phone" in p.msg and "Back up" in p.msg


def _healthcheck_module():
    sp = importlib.util.spec_from_file_location("healthcheck_status_truth_2", ROOT / "scripts" / "healthcheck.py")
    mod = importlib.util.module_from_spec(sp)
    sp.loader.exec_module(mod)
    return mod


def test_restore_validates_the_phone_and_database_before_replacing_the_last_export(tmp_path):
    opts = dict(status=None, on_disk="msgstore.db.crypt15", own_key=False, download=True)
    assert _importer(tmp_path / "other", restore="other", **opts) == (1, "wrong_backup")
    for mode, expected in (("bad", (4, "wrong_key")), ("good", (0, ""))):
        assert _importer(tmp_path / mode, restore=mode, **opts) == expected
        wa = tmp_path / mode / "wa"
        db = wa / "backups/15550000303-decrypted/Databases"
        assert (db / "msgstore.db").read_bytes().startswith(b"previous" if mode == "bad" else b"SQLite")
        assert (db / "msgstore-increment-1.db").exists() == (mode == "bad")
        assert (wa / "result.15550000303.json").read_text().strip() == ("previous" if mode == "bad" else "{}")
        assert not list(wa.glob(".restore.*"))
