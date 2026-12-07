# SPDX-License-Identifier: AGPL-3.0-only
"""The Backups page's server side (scripts/backup_page.py, scripts/backup_key.py, the --manual run of
scripts/backup.py, the host's side of the key's signed changes). Every status, key and time here is invented."""
import json
import os
import stat
import sys
import threading

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, ROOT)
import backup_key as bk  # noqa: E402
import backup_page as bp  # noqa: E402
from selfadmin import appops, connectapi  # noqa: E402

KEY = "invented" + "abcdefgh" * 6 + "lastgrpx"     # 64 invented characters, 8 groups
NOW = 1_764_900_000


def world(tmp_path, *, layout="hardened", remote="b2:invented-bucket", mirror="", key=KEY):
    data = tmp_path / "data"
    state = data / "home" / ".local" / "state" / "suslik"
    (state / "scheduler").mkdir(parents=True)
    (data / "backups" / "config").mkdir(parents=True)
    settings = {"STACK_LAYOUT": layout, "DATA_DIR": str(data), "BACKUP_REMOTE": remote, "BACKUP_MIRROR": mirror}
    if key is not None:
        pw = data / "backups" / "config" / "restic-password"
        pw.write_text(key + "\n")
        pw.chmod(0o600)
    return settings, str(state)


def status(state, **st):
    with open(os.path.join(state, "backup-status.json"), "w") as f:
        json.dump(st, f)


def logs():
    seen = []
    return seen, seen.append


# ── the summary ──────────────────────────────────────────────────────────────────────────────

def test_a_missing_status_file_is_no_backup_yet_and_an_unreadable_one_is_unknown(tmp_path):
    _, state = world(tmp_path)
    path = os.path.join(state, "backup-status.json")
    assert bp.read_status(path) == ({}, False)
    for bad in ("{not json", "[1, 2]", "null"):
        with open(path, "w") as f:
            f.write(bad)
        assert bp.read_status(path) == ({}, True), bad
    os.chmod(path, 0)
    if os.geteuid() != 0:
        assert bp.read_status(path) == ({}, True)


def test_the_restore_test_line_comes_from_its_own_result_not_the_proof():
    assert bp.restore({}) is None
    assert bp.restore({"last_restore_result": "ok", "last_restore_test": {"at": NOW}}) == {"at": NOW, "ok": True}
    assert bp.restore({"last_restore_result": "failed", "last_restore_test": {"error": "x"}}) == {"at": None, "ok": False}
    assert bp.restore({"last_restore_result": "ok", "last_restore_ok": NOW - 5}) == {"at": NOW - 5, "ok": True}
    assert bp.restore({"last_restore_result": "maybe"}) is None


@pytest.mark.parametrize("st, want", [
    ({}, {"state": None, "lastOk": None, "lastFailed": False}),
    ({"mirror_state": "ok", "last_mirror_ok": NOW}, {"state": "ok", "lastOk": NOW, "lastFailed": False}),
    ({"mirror_state": "ok", "last_mirror_ok": NOW, "mirror_error": "rclone: /secret/path 403"},
     {"state": "ok", "lastOk": NOW, "lastFailed": True}),
    ({"mirror_state": "new"}, {"state": "new", "lastOk": None, "lastFailed": False}),
    ({"mirror_state": "refused", "mirror_error": "another backup"}, {"state": "refused", "lastOk": None, "lastFailed": False}),
    ({"mirror_state": "unchecked"}, {"state": "unchecked", "lastOk": None, "lastFailed": False}),
    ({"mirror_state": "weird"}, {"state": None, "lastOk": None, "lastFailed": False}),
])
def test_the_second_copy_says_its_state_and_never_rclones_text(st, want):
    assert bp.mirror(st, {"BACKUP_MIRROR": "dropbox:invented"}) == want
    assert bp.mirror(st, {"BACKUP_MIRROR": ""}) is None
    assert "path" not in json.dumps(bp.mirror(st, {"BACKUP_MIRROR": "x"}))


def test_running_comes_from_the_runs_mark_the_nightly_jobs_state_or_a_manual_start(tmp_path):
    _, state = world(tmp_path)
    assert bp.running_since({}, state, None) is None
    assert bp.running_since({"running_since": NOW + 0.5}, state, None) == NOW
    with open(os.path.join(state, "scheduler", "bot-backup.json"), "w") as f:
        json.dump({"running": True, "last_start": NOW - 60}, f)        # the restore test: the upload's mark is gone
    assert bp.running_since({}, state, None) == NOW - 60
    with open(os.path.join(state, "scheduler", "bot-backup.json"), "w") as f:
        json.dump({"running": False, "last_start": NOW - 60}, f)
    assert bp.running_since({}, state, NOW - 5) == NOW - 5
    assert bp.running_since({}, state, None) is None


def test_the_summary_offers_the_actions_only_where_they_work(tmp_path):
    settings, state = world(tmp_path)
    s = bp.summary({}, settings, state, None)
    assert s["canBackUpNow"] and s["canConfirmKey"] and s["keyProblem"] is None and not s["keyConfirmed"]
    assert s["running"] is None and s["restore"] is None and s["mirror"] is None and s["backUpNowAfter"] is None
    assert KEY not in json.dumps(s) and "lastgrp" not in json.dumps(s)
    legacy = {**settings, "STACK_LAYOUT": "legacy"}
    s = bp.summary({}, legacy, state, None)
    assert not s["canBackUpNow"] and not s["canConfirmKey"] and s["keyProblem"] is None
    assert not bp.summary({}, {**settings, "BACKUP_REMOTE": ""}, state, None)["canBackUpNow"]


@pytest.mark.parametrize("content, problem", [(None, "no_key"), ("two\nlines\n", "not_text"), ("", "not_text")])
def test_a_key_that_cannot_be_shown_says_why_and_is_not_offered(tmp_path, content, problem):
    settings, state = world(tmp_path, key=content)
    s = bp.summary({}, settings, state, None)
    assert not s["canConfirmKey"] and s["keyProblem"] == problem


def test_extension_api_says_unknown_for_an_unreadable_status_and_passes_the_page_fields(tmp_path):
    import extension_api as ea
    settings, state = world(tmp_path)
    api = ea.ExtensionApi(reg=None, ctx=ea.Context(settings=lambda: settings, state_dir=state))
    with open(os.path.join(state, "backup-status.json"), "w") as f:
        f.write("{torn")
    out = api.backup()
    assert out["problem"] == "unknown" and out["last"] is None
    status(state, last_backup_result="partial", last_backup_ok=NOW, last_restore_result="ok",
           last_restore_test={"at": NOW}, running_since=NOW + 10)
    out = api.backup()
    assert out["last"] == {"at": NOW, "ok": False, "result": "partial"}
    assert out["restore"] == {"at": NOW, "ok": True} and out["running"] == {"since": NOW + 10}
    assert out["problem"] == "not_verified" and out["keyExported"] is False and out["keyConfirmed"] is False
    status(state, last_backup_result="failed", last_backup_failed=NOW)
    assert api.backup()["last"] == {"at": NOW, "ok": False, "result": "failed"}


# ── Back up now ──────────────────────────────────────────────────────────────────────────────

def test_back_up_now_answers_in_plain_codes(tmp_path):
    settings, state = world(tmp_path)
    seen, log = logs()
    starts = []
    with pytest.raises(bp.Refused) as e:
        bp.back_up_now({**settings, "STACK_LAYOUT": "legacy"}, state, lambda: starts.append(1), None, log)
    assert e.value.status == 501
    with pytest.raises(bp.Refused) as e:
        bp.back_up_now({**settings, "BACKUP_REMOTE": ""}, state, lambda: starts.append(1), None, log)
    assert (e.value.status, e.value.code) == (409, "not_set_up")
    status(state, running_since=NOW)
    with pytest.raises(bp.Refused) as e:
        bp.back_up_now(settings, state, lambda: starts.append(1), None, log)
    assert (e.value.status, e.value.code) == (409, "running")
    status(state)
    with pytest.raises(bp.Refused) as e:
        bp.back_up_now(settings, state, lambda: starts.append(1), NOW, log)          # this service started one
    assert e.value.code == "running"
    assert starts == []
    out = bp.back_up_now(settings, state, lambda: starts.append(1), None, log)
    assert out["started"] is True and starts == [1]
    with pytest.raises(bp.Refused) as e:
        bp.back_up_now(settings, state, lambda: starts.append(1), None, log)
    assert (e.value.status, e.value.code) == (429, "too_soon") and 0 < e.value.extra["retryAfterSec"] <= 3600
    assert starts == [1]
    assert bp.summary({}, settings, state, None)["backUpNowAfter"] == out["since"] + 3600


def test_a_start_that_fails_does_not_spend_the_hour(tmp_path):
    settings, state = world(tmp_path)

    def broken():
        raise OSError("docker went away")
    with pytest.raises(OSError):
        bp.back_up_now(settings, state, broken, None, lambda t: None)
    assert not os.path.exists(os.path.join(state, bp.MANUAL))
    assert bp.back_up_now(settings, state, lambda: None, None, lambda t: None)["started"]


def test_two_taps_at_once_start_one_run(tmp_path):
    settings, state = world(tmp_path)
    starts, answers = [], []
    gate = threading.Barrier(8)

    def tap():
        gate.wait()
        try:
            answers.append(bp.back_up_now(settings, state, lambda: starts.append(1), None, lambda t: None)["started"])
        except bp.Refused as e:
            answers.append(e.code)
    threads = [threading.Thread(target=tap) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert starts == [1] and answers.count(True) == 1 and answers.count("too_soon") == 7


# ── the key ──────────────────────────────────────────────────────────────────────────────────

REQ = "0123456789abcdef01"


def test_export_records_the_request_before_it_reads_and_shows_it_once(tmp_path):
    settings, _ = world(tmp_path)
    seen, log = logs()
    pw = bk.password_file(settings)
    reads = []
    real_read = bk.read

    def watched(path):
        reads.append(os.path.exists(os.path.join(os.path.dirname(pw), bk.EXPORTS, REQ)))
        return real_read(path)
    bk.read, saved = watched, bk.read
    try:
        out = bp.export_key(settings, REQ, log)
    finally:
        bk.read = saved
    assert reads == [True]                                  # the record was there before the first read
    assert out == {"key": KEY, "groups": bk.groups(KEY)} and len(out["groups"]) == 8
    with pytest.raises(bp.Refused) as e:
        bp.export_key(settings, REQ, log)
    assert e.value.code == "replayed"
    assert not any(KEY in line or "lastgrp" in line for line in seen) and seen


def test_export_shows_nothing_when_its_record_cannot_be_made(tmp_path, monkeypatch):
    settings, _ = world(tmp_path)
    reads = []
    monkeypatch.setattr(bk, "read", lambda path: reads.append(path))

    def broken(fd):
        raise OSError(5, "invented disk error")
    monkeypatch.setattr(bk, "_sync", broken)
    with pytest.raises(bp.Refused) as e:
        bp.export_key(settings, REQ, lambda t: None)
    assert e.value.code == "not_recorded" and reads == []


def test_a_filesystem_that_cannot_sync_still_shows_it_and_the_log_says_so(tmp_path, monkeypatch):
    import errno
    settings, _ = world(tmp_path)
    seen, log = logs()

    def cannot(fd):
        raise OSError(errno.EINVAL, "no sync here")
    monkeypatch.setattr(os, "fsync", cannot)
    assert bp.export_key(settings, REQ, log)["key"] == KEY
    assert any("could not be synced" in line for line in seen)


@pytest.mark.parametrize("content, code", [(None, "no_key"), ("two\nlines " + KEY + "\n", "not_text")])
def test_a_refused_export_never_carries_the_key(tmp_path, content, code):
    settings, _ = world(tmp_path, key=content)
    with pytest.raises(bp.Refused) as e:
        bp.export_key(settings, REQ, lambda t: None)
    assert e.value.code == code and KEY not in str(e.value) and KEY not in json.dumps(e.value.extra)


def test_export_and_confirm_are_hardened_only_and_need_a_signed_id(tmp_path):
    settings, _ = world(tmp_path)
    for bad in ("", "../x", "ABCDEF0123456789", None, 7):
        with pytest.raises(bp.Refused) as e:
            bp.export_key(settings, bad, lambda t: None)
        assert e.value.code == "bad_request"
    with pytest.raises(bp.Refused) as e:
        bp.export_key({**settings, "STACK_LAYOUT": "legacy"}, REQ, lambda t: None)
    assert e.value.status == 501
    with pytest.raises(bp.Refused) as e:
        bp.confirm_key({**settings, "STACK_LAYOUT": "legacy"}, "{}", lambda t: None)
    assert e.value.status == 501


def typed(numbers, key=KEY):
    g = bk.groups(key)
    return json.dumps({str(n): g[n - 1] for n in numbers})


def test_confirm_takes_three_right_groups_and_records_no_part_of_the_key(tmp_path):
    settings, state = world(tmp_path)
    seen, log = logs()
    for wrong in (typed([2, 5]), typed([2, 5, 8, 1]), json.dumps({"2": "zzzzzzzz", "5": bk.groups(KEY)[4],
                                                                    "8": bk.groups(KEY)[7]}),
                  typed([0, 5, 8]), typed([2, 2, 8]).replace('"2"', '"9"', 1), "not json", "[1]", None):
        with pytest.raises(bp.Refused) as e:
            bp.confirm_key(settings, wrong, log)
        assert e.value.code == "wrong_group", wrong
    assert bp.summary({}, settings, state, None)["keyConfirmed"] is False
    out = bp.confirm_key(settings, typed([2, 5, 8]), log)
    assert out["confirmed"] is True
    s = bp.summary({}, settings, state, None)
    assert s["keyConfirmed"] is True and s["keyConfirmedAt"] == out["at"]
    record = open(os.path.join(os.path.dirname(bk.password_file(settings)), bk.CONFIRMED)).read()
    for g in bk.groups(KEY):
        assert g not in record
    assert not any(g in line for line in seen for g in bk.groups(KEY))


def test_a_new_password_file_is_not_confirmed(tmp_path):
    settings, state = world(tmp_path)
    bp.confirm_key(settings, typed([1, 4, 8]), lambda t: None)
    pw = bk.password_file(settings)
    os.remove(pw)
    with open(pw, "w") as f:
        f.write("Another-Invented-Key-0000000000000000000000000000000000000000001\n")
    assert bp.summary({}, settings, state, None)["keyConfirmed"] is False


def test_a_short_key_is_confirmed_by_all_its_groups():
    assert bk.matches("abcdefgh12", {1: "abcdefgh", 2: "12"})
    assert not bk.matches("abcdefgh12", {1: "abcdefgh"})


# ── the host's side of the two signed changes ───────────────────────────────────────────────

@pytest.mark.parametrize("op", ["backup.key.export", "backup.key.confirm"])
def test_the_keys_changes_take_no_arguments_on_the_host(op):
    assert connectapi.instruction(op, {}) == {"op": op}
    for args in ({"typed": "x"}, {"secretHash": "0" * 64}, {"key": KEY}):
        with pytest.raises(connectapi.Refused):
            connectapi.instruction(op, args)
    assert op in appops.OPS and op in appops.CONNECTOR_OPS and op not in appops.UNSIGNED


@pytest.mark.parametrize("op, args, event", [
    ("connector.on", {"id": "my-steps", "digest": "ab" * 32}, "connector_on"),
    ("backup.key.export", {}, "backup_key_export"), ("backup.key.confirm", {}, "backup_key_confirm")])
def test_the_audit_names_the_change(op, args, event):
    lines = []

    class Ops:
        def audit(self, *line):
            lines.append(line)
    appops._run(Ops(), op, args, "owner:phone:example", "0" * 16)
    assert lines == [("0" * 16, "owner:phone:example", event, "", args.get("id", ""))]


# ── Change where backups go (backup_page.change_destination; the signed change backup.destination) ─────────────────

import hashlib  # noqa: E402

import backup_dest as bdest  # noqa: E402

DEST_SECRET = "invented/secret+0123456789abcdef"
DEST_BODY = {"endpoint": "fsn1.your-objectstorage.com", "bucket": "", "accessKey": "INVENTEDACCESS01", "secretKey": DEST_SECRET}


def passing(dest, allow_repo=False):
    passing.seen.append((dest.host, dest.bucket, allow_repo))
    dest.bucket = dest.bucket or "suslik-backup-abcdefghij"
    return dest


def change(settings, state, body=DEST_BODY, check=passing, manual=None):
    started, (seen, log) = [], logs()
    start = lambda remote, media=None: started.append(remote)  # noqa: E731
    passing.seen = []
    out = bp.change_destination(settings, state, body, start, manual, log, check=check, now=lambda: NOW)
    return out, started, seen


def test_a_checked_place_is_written_and_its_first_backup_started(tmp_path):
    settings, state = world(tmp_path, remote="")
    out, started, seen = change(settings, state)
    assert started == ["suslik-s3:suslik-backup-abcdefghij"]
    assert out["ok"] and out["destination"] == {"kind": "s3", "provider": "hetzner", "host": "fsn1.your-objectstorage.com",
                                                "bucket": "suslik-backup-abcdefghij"}
    assert out["message"].startswith("Backups now go to Hetzner Object Storage, bucket suslik-backup-abcdefghij.")
    conf = os.path.join(settings["DATA_DIR"], "backups", "config", "rclone.conf")
    assert f"secret_access_key = {DEST_SECRET}" in open(conf).read()
    assert all(DEST_SECRET not in line for line in seen) and DEST_SECRET not in json.dumps(out)


def test_the_place_in_use_may_hold_its_own_backup_but_another_may_not(tmp_path):
    settings, state = world(tmp_path, remote="")
    change(settings, state, body={**DEST_BODY, "bucket": "b-1"})
    settings["BACKUP_REMOTE"] = "suslik-s3:b-1"
    change(settings, state, body={**DEST_BODY, "bucket": "b-1"})
    assert passing.seen == [("fsn1.your-objectstorage.com", "b-1", True)]
    change(settings, state, body={**DEST_BODY, "bucket": "b-2"})
    assert passing.seen == [("fsn1.your-objectstorage.com", "b-2", False)]


@pytest.mark.parametrize("problem,status_code", [("refused", 422), ("unreachable", 422), ("other_backup", 422),
                                                 ("check_failed", 422), ("no_bucket", 422)])
def test_a_place_that_fails_the_check_changes_nothing(tmp_path, problem, status_code):
    settings, state = world(tmp_path, remote="b2:invented-bucket")
    def failing(dest, allow_repo=False):
        raise bdest.Problem(problem, "The storage said no.")
    with pytest.raises(bp.Refused) as e:
        change(settings, state, check=failing)
    assert (e.value.status, e.value.code, str(e.value)) == (status_code, problem, "The storage said no.")
    assert not os.path.exists(os.path.join(settings["DATA_DIR"], "backups", "config", "rclone.conf"))


@pytest.mark.parametrize("body,code", [({**DEST_BODY, "endpoint": "http://fsn1.your-objectstorage.com"}, "bad_endpoint"),
                                       ({**DEST_BODY, "bucket": "No_Such"}, "bad_bucket"),
                                       ({**DEST_BODY, "secretKey": "short"}, "bad_keys"),
                                       ({**DEST_BODY, "accessKey": 7}, "bad_keys"), ("not a dict", "bad_endpoint")])
def test_bad_values_are_refused_before_any_check(tmp_path, body, code):
    settings, state = world(tmp_path)
    with pytest.raises(bp.Refused) as e:
        change(settings, state, body=body)
    assert e.value.status == 400 and e.value.code == code and passing.seen == []


def test_no_change_while_a_backup_runs_and_none_on_the_old_layout(tmp_path):
    settings, state = world(tmp_path)
    status(state, running_since=NOW - 60)
    with pytest.raises(bp.Refused) as e:
        change(settings, state)
    assert (e.value.status, e.value.code) == (409, "running") and passing.seen == []
    old, state2 = world(tmp_path / "old", layout="legacy")
    with pytest.raises(bp.Refused) as e:
        change(old, state2)
    assert e.value.code == "not_enabled"


def test_the_summary_says_where_and_whether_it_can_change(tmp_path):
    settings, state = world(tmp_path, remote="")
    s = bp.summary({}, settings, state, None)
    assert s["destination"] is None and s["canChangeDestination"] is True
    change(settings, state, body={**DEST_BODY, "bucket": "b-1"})
    s = bp.summary({}, {**settings, "BACKUP_REMOTE": "suslik-s3:b-1"}, state, None)
    assert s["destination"]["bucket"] == "b-1" and s["destination"]["provider"] == "hetzner"
    old, state2 = world(tmp_path / "old", layout="legacy")
    assert bp.summary({}, old, state2, None)["canChangeDestination"] is False


def test_a_change_whose_first_backup_cannot_start_is_a_failed_backup(tmp_path):
    settings, state = world(tmp_path)
    status(state, last_backup_result="ok", last_backup_ok=NOW - 100)
    bp.record_failure(state, "Suslik could not create the repository in the new place (exit 1).", now=NOW)
    st, _ = bp.read_status(os.path.join(state, "backup-status.json"))
    assert st["last_backup_result"] == "failed" and st["last_backup_failed"] == NOW and st["last_backup_ok"] == NOW - 100


# the host's side: the secret key never reaches it; the instruction names the signed values by one head

DEST_ARGS = {"endpoint": "fsn1.your-objectstorage.com", "bucket": "", "accessKey": "INVENTEDACCESS01",
             "secretHash": hashlib.sha256(DEST_SECRET.encode()).hexdigest()}


def test_the_host_answers_one_head_for_the_signed_place():
    out = connectapi.instruction("backup.destination", DEST_ARGS)
    assert out == {"op": "backup.destination",
                   "destHead": hashlib.sha256("\n".join(DEST_ARGS[k] for k in ("endpoint", "bucket", "accessKey", "secretHash"))
                                              .encode()).hexdigest()[:12]}
    other = connectapi.instruction("backup.destination", {**DEST_ARGS, "bucket": "b-2"})
    assert other["destHead"] != out["destHead"]
    assert "backup.destination" in appops.OPS and "backup.destination" in appops.CONNECTOR_OPS
    assert "backup.destination" not in appops.UNSIGNED


@pytest.mark.parametrize("args", [{**DEST_ARGS, "secret": DEST_SECRET}, {**DEST_ARGS, "secretKey": DEST_SECRET},
                                  {k: v for k, v in DEST_ARGS.items() if k != "secretHash"},
                                  {**DEST_ARGS, "secretHash": "0" * 63}, {**DEST_ARGS, "endpoint": "https://x.example.com"},
                                  {**DEST_ARGS, "bucket": "B"}, {**DEST_ARGS, "accessKey": "a b"}])
def test_the_host_refuses_a_place_that_is_not_as_signed(args):
    with pytest.raises(connectapi.Refused):
        connectapi.instruction("backup.destination", args)


def test_the_audit_names_the_place_change():
    lines = []

    class Ops:
        def audit(self, *line):
            lines.append(line)
    appops._run(Ops(), "backup.destination", DEST_ARGS, "owner:phone:example", "0" * 16)
    assert lines == [("0" * 16, "owner:phone:example", "backup_destination", "", "")]


def test_the_host_and_the_gateway_name_a_signed_place_by_the_same_head():
    # suslik/src/connect.js destInstruction gives the same for these invented values (suslik/test/backup-page.test.js)
    assert connectapi.instruction("backup.destination", DEST_ARGS)["destHead"] == "b42d5a0711a0"
