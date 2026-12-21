# SPDX-License-Identifier: AGPL-3.0-only
"""Pure helpers of scripts/backup.py: retention/check schedule, SQLite discovery + exclusion,
manifest verification, restore-sample checks. No restic, docker or network."""
import json
from pathlib import Path
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import backup as b  # noqa: E402


def test_retention_policy_and_weekly_prune():
    args = b.retention_args(weekday=2)
    assert args[:1] == ["forget"]
    for flag, n in (("--keep-daily", "7"), ("--keep-weekly", "4"), ("--keep-monthly", "6")):
        assert args[args.index(flag) + 1] == n
    assert "--prune" not in args
    assert "--tag" in args and b.TAG in args and "--host" in args
    assert "--prune" in b.retention_args(weekday=b.PRUNE_WEEKDAY)


def test_check_reads_data_sample_only_weekly():
    assert b.check_args(0) == ["check"]
    assert b.check_args(b.PRUNE_WEEKDAY) == ["check", "--read-data-subset=10%"]


def test_staged_name_is_flat():
    assert b.staged_name("/a/b/c.db") == "a__b__c.db"


def _mkdb(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE t (x)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    return con


def test_find_sqlite_uses_magic_and_skips_excluded(tmp_path):
    root = str(tmp_path)
    keep = _mkdb(f"{root}/app/state.sqlite")
    _mkdb(f"{root}/node_modules/pkg/x.db").close()
    _mkdb(f"{root}/big/Media/y.db").close()
    with open(f"{root}/app/fake.db", "w") as f:
        f.write("not sqlite")
    excludes = ["node_modules", f"{root}/big/*"]
    found = b.find_sqlite([root], excludes)
    assert found == [f"{root}/app/state.sqlite"]
    keep.close()


def test_sqlite_excludes_cover_wal_files():
    assert b.sqlite_excludes(["/x/a.db"]) == ["/x/a.db", "/x/a.db-wal", "/x/a.db-shm", "/x/a.db-journal"]


def test_stage_sqlite_captures_uncheckpointed_wal(tmp_path):
    src = str(tmp_path / "live" / "people.db")
    con = _mkdb(src)                       # still open: the row may only be in the -wal file
    con.execute("INSERT INTO t VALUES (2)")
    con.commit()
    mapping = b.stage_sqlite([src], str(tmp_path / "staged"))
    name = b.staged_name(src)
    assert mapping == {name: src}
    copy = sqlite3.connect(str(tmp_path / "staged" / name))
    assert sorted(r[0] for r in copy.execute("SELECT x FROM t")) == [1, 2]
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    copy.close()
    con.close()


def test_compare_checksums(tmp_path):
    p = tmp_path / "f.txt"
    p.write_text("hello")
    good = {"f.txt": b.sha256(str(p))}
    assert b.compare_checksums(good, str(tmp_path)) == []
    assert b.compare_checksums({"f.txt": "0" * 64}, str(tmp_path)) == ["checksum mismatch f.txt"]
    assert b.compare_checksums({"g.txt": "0"}, str(tmp_path)) == ["missing g.txt"]


def test_compare_counts():
    exp = {"entities": 10, "facts": 5}
    assert b.compare_counts(exp, dict(exp)) == []
    assert b.compare_counts(exp, {"entities": 10, "facts": 4}) == ["facts: expected 5, restored 4"]
    assert b.compare_counts(exp, {"entities": 10}) == ["facts: expected 5, restored None"]


def test_check_sample(tmp_path):
    j = tmp_path / "a.json"
    j.write_text(json.dumps({"k": 1}))
    assert b.check_sample(str(j), "json") is None
    j.write_text("{broken")
    assert "unparseable" in b.check_sample(str(j), "json")
    e = tmp_path / "empty"
    e.write_text("")
    assert "empty" in b.check_sample(str(e), "nonempty")
    assert "missing" in b.check_sample(str(tmp_path / "nope"), "nonempty")


def test_parse_cypher_counts():
    assert b.parse_cypher_counts("count(n)\n123456\n") == 123456


def test_excluded_dir_matching():
    ex = ["node_modules", "/a/b", "/m/*/Media"]
    assert b.is_excluded_dir("/x/node_modules", ex)
    assert b.is_excluded_dir("/a/b", ex) and b.is_excluded_dir("/a/b/c", ex)
    assert not b.is_excluded_dir("/a/bc", ex)
    assert b.is_excluded_dir("/m/123/Media", ex)
    assert not b.is_excluded_dir("/m/123/Databases", ex)


def test_password_and_secrets_never_in_sources():
    assert not any(s.startswith(os.path.dirname(b.PASSWORD_FILE)) for s in b.SOURCES)
    # every irreplaceable store named in the plan is covered by some source
    must = [f"{b.REPO_DIR}/openclaw/people-registry/people.db", f"{b.OBS}/data/vault/x.md",
            f"{b.settings.get('MEETING_SYNC_DATA')}/voices/bank.json", f"{b.REPO_DIR}/secrets.env",
            f"{b.OBS}/whatsapp-importer-data/whatsapp-messages.jsonl",
            f"{b.OBS}/telegram-backup/config/state.json", f"{b.OBS}/bot-data/vault-snapshots.git/HEAD",  # the real dir; ~/.vault-snapshots.git is a symlink to it
            f"{b.OBS}/bot-data/media/config/hmac.secret", f"{b.STAGING}/memgraph/memgraph.snapshot"]
    for path in must:
        assert any(path == s or path.startswith(s + "/") for s in b.SOURCES), path


def test_sqlite_scan_never_finds_the_backups_own_copies(tmp_path):
    """Scanning the staging area re-staged yesterday's copies every night until names passed 255 chars."""
    real = tmp_path / "data" / "people.db"
    staged = tmp_path / "data" / "backups" / "staging" / "sqlite" / "x__people.db"
    for p in (real, staged):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b.SQLITE_MAGIC + b"\0" * 100)
    base = str(tmp_path / "data" / "backups")
    assert b.find_sqlite([str(tmp_path / "data")], []) == sorted([str(real), str(staged)])   # the old behaviour
    assert b.find_sqlite([str(tmp_path / "data")], [base]) == [str(real)]


def test_backup_area_is_excluded_from_the_scan_in_the_real_config():
    assert b.STAGING.startswith(b.BASE + "/") and b.RESTORE_DIR.startswith(b.BASE + "/")
    src = open(b.__file__).read()
    assert "find_sqlite(SQLITE_SCAN_ROOTS, EXCLUDES + [BASE])" in src


# ----------------------------------------------------------------------------- hardened layout

def _hardened(tmp_path, monkeypatch, **extra):
    """scripts/backup.py as an installation made by ./install sees itself."""
    import importlib.util
    import instance_settings
    root, vault, data = tmp_path / "bot", tmp_path / "srv" / "vault", tmp_path / "srv" / "data"
    for d in (root, vault, data):
        d.mkdir(parents=True)
    env = tmp_path / "instance.env"
    values = {"STACK_LAYOUT": "hardened", "COMPOSE_PROJECT_NAME": "mybot", "PROJECT_ROOT": root, "VAULT_HOST_DIR": vault,
              "DATA_DIR": data, "WHATSAPP_DATA_DIR": data / "whatsapp", "TELEGRAM_BACKUP_DIR": data / "telegram-backup",
              "BACKUP_REMOTE": f"{data}/backups/repo", "BACKUP_HOSTNAME": "bot", **extra}
    env.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    monkeypatch.setenv("MYBOT_INSTANCE_ENV", str(env))
    monkeypatch.delenv("MYBOT_STATE_DIR", raising=False)
    instance_settings.reload()
    spec = importlib.util.spec_from_file_location("backup_hardened", b.__file__)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    instance_settings.reload()
    return mod, str(root), str(vault), str(data)


def test_hardened_layout_backs_up_the_three_directories_and_writes_only_under_backups(tmp_path, monkeypatch):
    h, root, vault, data = _hardened(tmp_path, monkeypatch)
    assert h.HARDENED and not b.HARDENED
    assert h.SOURCES == [root, vault, data] and h.SQLITE_SCAN_ROOTS == [root, data]
    for path in (h.STAGING, h.RESTORE_DIR, h.CACHE_DIR, h.PASSWORD_FILE, h.RCLONE_CONF):
        assert path.startswith(f"{data}/backups/"), path
    assert h.STATUS_FILE == f"{data}/home/.local/state/suslik/backup-status.json"     # where the monitor reads
    # the staging area is backed up; the password, the scratch areas and a local repository are not
    assert not h.is_excluded_dir(h.STAGING, h.EXCLUDES)
    for path in (os.path.dirname(h.PASSWORD_FILE), h.RESTORE_DIR, h.CACHE_DIR, f"{data}/backups/repo"):
        assert h.is_excluded_dir(path, h.EXCLUDES), path
    for path in (f"{data}/media/store", f"{root}/secrets.env", f"{root}/openclaw/people-registry"):
        assert not h.is_excluded_dir(path, h.EXCLUDES), path
    assert h.is_excluded_dir(f"{data}/whatsapp/backups/15550100101/Media", h.EXCLUDES)


def test_hardened_tools_run_in_the_stacks_own_containers(tmp_path, monkeypatch):
    h, root, _vault, data = _hardened(tmp_path, monkeypatch)
    seen = []
    monkeypatch.setattr(h, "run", lambda cmd, **kw: seen.append(cmd))
    h.restic(["snapshots"])
    h.rclone(["mkdir", "x:y"])
    h.stage_feeder_state(str(tmp_path / "fs"))
    stack = f"{root}/scripts/stack"
    pre = [stack, "run", "--rm", "-T", "-e", f"RESTIC_REPOSITORY=rclone:{data}/backups/repo/restic", "backup"]
    assert seen == [[*pre, "restic", "snapshots"], [*pre, "rclone", "mkdir", "x:y"],
                    [*pre, "cp", "-R", "/feeder-state/.", f"{tmp_path}/fs/"]]
    assert not any(part in ("docker", "systemctl") for cmd in seen for part in cmd)


def test_hardened_graph_backup_is_the_online_memgraph_snapshot(tmp_path, monkeypatch):
    """Both layouts take the same online snapshot: nothing is stopped, the counts go into the manifest."""
    h, root, _vault, data = _hardened(tmp_path, monkeypatch)
    assert h.MEMGRAPH_DIR == f"{data}/memgraph" and h.MEMGRAPH_CONTAINER == "mybot-memgraph-1"
    snaps = tmp_path / "srv" / "data" / "memgraph" / "data" / "snapshots"
    snaps.mkdir(parents=True)
    seen = []

    def fake_mgconsole(container, query, auth_from_env=True):
        seen.append((container, query, auth_from_env))
        if query == "CREATE SNAPSHOT":
            (snaps / "20261124_timestamp_7").write_bytes(b"snap")
        return "count\n3\n"
    monkeypatch.setattr(h, "mgconsole", fake_mgconsole)
    out = h.snapshot_memgraph(f"{data}/backups/staging/memgraph")
    assert out["counts"] == {k: 3 for k in h.COUNT_QUERIES}
    assert ("mybot-memgraph-1", "CREATE SNAPSHOT", True) in seen
    assert open(f"{data}/backups/staging/memgraph/{h.MEMGRAPH_SNAPSHOT}", "rb").read() == b"snap"
    # the live files are not backed up as files: the snapshot in STAGING is
    assert h.is_excluded_dir(f"{data}/memgraph/data/wal", h.EXCLUDES)
    assert not h.is_excluded_dir(f"{data}/backups/staging/memgraph", h.EXCLUDES)


def test_hardened_restore_test_boots_the_stacks_own_throwaway_memgraph(tmp_path, monkeypatch):
    h, root, _vault, data = _hardened(tmp_path, monkeypatch)
    snap_dir = tmp_path / "restored"
    snap_dir.mkdir()
    (snap_dir / h.MEMGRAPH_SNAPSHOT).write_bytes(b"snap")
    seen = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        return type("R", (), {"stdout": "running", "stderr": "", "returncode": 0})()
    monkeypatch.setattr(h, "run", fake_run)
    monkeypatch.setattr(h, "memgraph_counts", lambda c, auth_from_env=True: {"entities": 2, "container": c})
    counts = h.load_snapshot_and_count(str(snap_dir))
    name = f"mybot-restore-test-{os.getpid()}"
    assert counts == {"entities": 2, "container": name}
    assert seen[0] == [f"{root}/scripts/stack", "run", "-d", "--name", name, "memgraph-restore"]
    assert seen[-1] == ["docker", "rm", "-f", name]
    assert not any(c[:2] == ["docker", "run"] for c in seen)        # the socket proxy would refuse it


def test_recover_clears_the_running_mark_of_a_killed_run(tmp_path, monkeypatch):
    h, *_ = _hardened(tmp_path, monkeypatch)
    os.makedirs(h.STATE_DIR)
    seen = []
    monkeypatch.setattr(h, "run", lambda cmd, **kw: seen.append(cmd))
    assert h.cmd_recover() == 0 and h.load_status() == {}              # nothing to do
    h.save_status({"running_since": 1.0, "last_backup_ok": 5.0})
    assert h.cmd_recover() == 0
    st = h.load_status()
    assert "running_since" not in st and st["last_backup_result"] == "failed" and st["last_backup_ok"] == 5.0
    import fcntl
    held = open(h.LOCK_FILE, "a")
    fcntl.flock(held, fcntl.LOCK_EX)                                  # a backup is running: hands off
    h.save_status({"running_since": 2.0})
    assert h.cmd_recover() == 0 and h.load_status() == {"running_since": 2.0}
    held.close()
    assert seen == []                                                 # the graph is never touched


def test_hardened_graph_writers_come_from_the_scheduler_not_systemd(tmp_path, monkeypatch):
    h, *_ = _hardened(tmp_path, monkeypatch)
    os.makedirs(os.path.join(h.STATE_DIR, "scheduler"))
    with open(os.path.join(h.STATE_DIR, "scheduler", "link-people.json"), "w") as f:
        json.dump({"running": True}, f)
    with open(os.path.join(h.STATE_DIR, "scheduler", "gmail-incremental.json"), "w") as f:
        json.dump({"running": False}, f)
    names = "mybot-memgraph-1\nmybot-graph-tools-run-ab12\nmybot-telegram-backup-run-cd34\nmybot-gmail-feeder-run-9\nother-feeder-1\n"
    def fake_run(cmd, **kw):
        assert cmd[0] == "docker", cmd                                # never systemctl
        return type("R", (), {"stdout": names, "returncode": 0})()
    monkeypatch.setattr(h, "run", fake_run)
    assert h.busy_graph_writers() == ["link-people", "mybot-graph-tools-run-ab12", "mybot-gmail-feeder-run-9"]


def test_restore_samples_follow_the_manifest(tmp_path, monkeypatch):
    h, root, _vault, data = _hardened(tmp_path, monkeypatch)
    assert h.samples_to_check({}) == h.RESTORE_SAMPLES                # an older manifest: all of them
    assert h.samples_to_check({"samples": [f"{root}/secrets.env"]}) == [(f"{root}/secrets.env", "nonempty")]
    assert h.samples_to_check({"samples": []}) == []
    assert b.samples_to_check({}) == b.RESTORE_SAMPLES


def test_sqlite_verdict_tells_damage_from_a_database_newer_than_this_sqlite(tmp_path):
    good = tmp_path / "good.db"
    con = sqlite3.connect(good)
    con.execute("CREATE TABLE t (x)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    con.close()
    assert b.sqlite_verdict(str(good)) == ("ok", "ok")
    # a CHECK that calls a function this connection does not have (as with a newer SQLite's built-ins)
    newer = tmp_path / "newer.db"
    con = sqlite3.connect(newer)
    con.create_function("octet_length_x", 1, lambda v: len(str(v)), deterministic=True)
    con.execute("CREATE TABLE t (x CHECK (octet_length_x(x) < 100))")
    con.execute("CREATE INDEX i ON t (octet_length_x(x))")
    con.execute("INSERT INTO t VALUES ('a')")
    con.commit()
    con.close()
    verdict, detail = b.sqlite_verdict(str(newer))
    assert verdict in ("ok", "unverified"), detail            # never "bad": nothing is damaged
    # real damage is still damage
    broken = tmp_path / "broken.db"
    data = bytearray(good.read_bytes())
    data[100:400] = b"\xff" * 300
    broken.write_bytes(bytes(data))
    assert b.sqlite_verdict(str(broken))[0] == "bad"
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not a database at all" * 100)
    assert b.sqlite_verdict(str(junk))[0] == "bad"


def test_sqlite_verdict_reports_what_integrity_check_finds(monkeypatch):
    class Con:
        def __init__(self, answer):
            self.answer = answer
        def execute(self, sql):
            return type("Cur", (), {"fetchone": lambda _self: (self.answer,)})()
        def close(self):
            pass
    monkeypatch.setattr(b.sqlite3, "connect", lambda path: Con("row 3 missing from index i"))
    assert b.sqlite_verdict("x.db") == ("bad", "row 3 missing from index i")
    monkeypatch.setattr(b.sqlite3, "connect", lambda path: Con("ok"))
    assert b.sqlite_verdict("x.db") == ("ok", "ok")


def test_the_backup_knows_no_other_graph_database():
    """Neo4j was removed (2026-11): no dump, no second database, no Java cap."""
    src = Path(b.__file__).read_text().lower()
    for word in ("neo4j-admin", "cypher-shell", "java.slice", "graph_backend"):
        assert word not in src, word


# ----------------------------------------------------------------------------- Memgraph

def test_the_newest_memgraph_snapshot_is_the_one_just_made(tmp_path):
    assert b.newest_snapshot(str(tmp_path / "missing")) is None
    # by write time, not by name: the name's counter is not guaranteed to sort
    for i, name in enumerate(["20261118_timestamp_10", "20261119_timestamp_20", "20261117_timestamp_5"]):
        f = tmp_path / name
        f.write_text("x")
        os.utime(f, (1_800_000_000, 1_800_000_000 + (100 if name.endswith("_5") else i)))
    (tmp_path / "subdir").mkdir()
    assert b.newest_snapshot(str(tmp_path)).endswith("20261117_timestamp_5")


def test_memgraph_live_files_are_never_backed_up_as_files():
    if b.HARDENED:
        return
    assert b.MEMGRAPH_DIR in b.EXCLUDES
    assert b.MEMGRAPH_DIR.endswith("/memgraph") and b.STAGING not in b.MEMGRAPH_DIR


def test_manifest_leaves_out_files_the_snapshot_excludes(tmp_path, monkeypatch):
    # The feeders keep empty *.lock files next to their state; restic drops them ("*.lock"), so a
    # checksum for one would fail every restore test as "missing".
    staging = tmp_path / "staging"
    (staging / "feeder-state" / "locks").mkdir(parents=True)
    (staging / "feeder-state" / "meetings-feeder-state.json").write_text("{}")
    (staging / "feeder-state" / "meetings-feeder-state.json.lock").write_text("")
    (staging / "feeder-state" / "locks" / "tg_1.lock").write_text("")
    monkeypatch.setattr(b, "STAGING", str(staging))
    assert "*.lock" in b.EXCLUDES
    sums = b.write_manifest({})["sha256"]
    assert sorted(sums) == ["feeder-state/meetings-feeder-state.json"]


def test_excluded_by_name_matches_any_component_only_for_name_patterns():
    ex = ["*.lock", ".~lock.*", "node_modules", "/abs/*.lock"]
    assert b.excluded_by_name("feeder-state/locks/tg_1.lock", ex)
    assert b.excluded_by_name("sqlite/.~lock.x.ods#", ex)
    assert b.excluded_by_name("a/node_modules/x.json", ex)
    assert not b.excluded_by_name("feeder-state/feeder-state.json", ex)
    assert not b.excluded_by_name("feeder-state/x.lockfile", ex)


def test_mirror_delete_limit_scales_with_the_mirror_and_keeps_a_floor():
    assert b.max_delete_for(0) == b.MIRROR_DELETE_FLOOR == 500
    assert b.max_delete_for(1000) == 500
    assert b.max_delete_for(12000) == 3000      # a double prune (~2200 packs) now fits
    # a source that is empty or wrong would delete the whole mirror: still over the limit
    for n in (600, 5000, 12000, 100000):
        assert n > b.max_delete_for(n)


def _fake_rclone(monkeypatch, rc, stdout):
    seen = []

    def fake(args, **kw):
        seen.append(args)
        return b.subprocess.CompletedProcess(args, rc, stdout, "")
    monkeypatch.setattr(b, "rclone", fake)
    return seen


def test_mirror_delete_limit_is_counted_on_the_mirror(monkeypatch):
    monkeypatch.setattr(b, "MIRROR", "dropbox:suslik-mirror")
    seen = _fake_rclone(monkeypatch, 0, json.dumps({"count": 12000, "bytes": 4 * 10**11}))
    assert b.mirror_max_delete() == 3000
    assert seen == [["size", "--json", "dropbox:suslik-mirror"]]


def test_mirror_delete_limit_falls_back_to_the_floor_when_the_mirror_cannot_be_counted(monkeypatch):
    monkeypatch.setattr(b, "MIRROR", "dropbox:suslik-mirror")
    for rc, out in ((1, ""), (0, "not json"), (0, "{}"), (0, json.dumps({"count": None}))):
        _fake_rclone(monkeypatch, rc, out)
        assert b.mirror_max_delete() == 500, (rc, out)


def test_a_restore_test_with_no_problem_records_the_proof_and_a_failed_one_never_does(tmp_path, monkeypatch):
    import server_proof
    h, root, *_ = _hardened(tmp_path, monkeypatch)
    assert h.VAULT_KEY == f"{root}/state/secrets/connector-vault.key"
    os.makedirs(os.path.dirname(h.VAULT_KEY))
    with open(h.VAULT_KEY, "wb") as f:
        f.write(os.urandom(32))
    restored = tmp_path / "restored.key"
    assert h.vault_key_verdict(str(restored)) == "absent"
    restored.write_bytes(open(h.VAULT_KEY, "rb").read())
    assert h.vault_key_verdict(str(restored)) == "same"
    restored.write_bytes(os.urandom(32))
    assert h.vault_key_verdict(str(restored)) == "different"
    monkeypatch.setattr(h, "ensure_dirs", lambda: None)
    res = {"snapshot_id": "ab12", "snapshot_time": "2026-11-30T03:00:00Z", "vault_key": "same", "problems": []}
    monkeypatch.setattr(h, "do_restore_test", lambda: dict(res))
    assert h.cmd_run(only_restore=True) == 0
    v = server_proof.read(os.path.join(h.STATE_DIR, server_proof.VERIFIED))
    assert v["snapshotId"] == "ab12" and v["vaultKey"] == "same" and h.load_status()["last_verified"] == v["verifiedAt"]
    monkeypatch.setattr(h, "do_restore_test", lambda: {**res, "snapshot_id": "cd34", "problems": ["bad"]})
    assert h.cmd_run(only_restore=True) == 1
    assert server_proof.read(os.path.join(h.STATE_DIR, server_proof.VERIFIED))["snapshotId"] == "ab12"


def test_a_manual_run_backs_up_only_and_leaves_the_night_its_prune_and_restore_test(tmp_path, monkeypatch):
    h, *_ = _hardened(tmp_path, monkeypatch)
    monkeypatch.setattr(h, "ensure_dirs", lambda: None)
    seen, waited = [], []
    monkeypatch.setattr(h, "restic", lambda args, **kw: seen.append(args[0]))
    monkeypatch.setattr(h, "wait_for_quiet", lambda max_wait=0: waited.append(max_wait) or ["invented-feeder"])

    def staged(st, weekday, manual=False):
        h.wait_for_quiet(h.MANUAL_QUIET_WAIT_S if manual else h.QUIET_WAIT_S)
        st["graph_dump_skipped"] = "busy"
        if not manual:
            h.restic(h.retention_args(weekday))
            h.restic(h.check_args(weekday))
        return {"snapshot_id": "ab12"}
    monkeypatch.setattr(h, "do_backup", staged)
    monkeypatch.setattr(h, "do_restore_test", lambda: seen.append("restore-test") or {"problems": []})
    assert h.main(["run", "--manual"]) == 0
    st = h.load_status()
    assert seen == [] and waited == [h.MANUAL_QUIET_WAIT_S]
    assert st["last_backup_result"] == "partial" and "running_since" not in st and "running_manual" not in st
    assert h.main(["run"]) == 0
    assert seen == ["forget", "check", "restore-test"] and waited[-1] == h.QUIET_WAIT_S


def test_the_real_backup_step_skips_retention_and_check_when_manual(tmp_path, monkeypatch):
    h, *_ = _hardened(tmp_path, monkeypatch)
    os.makedirs(h.STATE_DIR)
    calls = []
    monkeypatch.setattr(h, "wait_for_quiet", lambda max_wait=0: ["busy"])
    monkeypatch.setattr(h, "find_sqlite", lambda roots, ex: [])
    monkeypatch.setattr(h, "stage_feeder_state", lambda out: None)
    monkeypatch.setattr(h, "MIRROR", None)

    class R:
        returncode, stderr = 0, ""
        stdout = json.dumps({"message_type": "summary", "snapshot_id": "ab12"})

    def fake_restic(args, **kw):
        calls.append(args[0])
        r = R()
        if args[0] == "stats":
            r.stdout = "{}"
        return r
    monkeypatch.setattr(h, "restic", fake_restic)
    h.do_backup({}, h.PRUNE_WEEKDAY, manual=True)
    assert calls == ["backup", "stats"]
    calls.clear()
    h.do_backup({}, h.PRUNE_WEEKDAY)
    assert calls == ["backup", "forget", "check", "stats"]


def test_the_nightly_run_waits_for_a_manual_one_and_a_manual_one_never_waits(tmp_path, monkeypatch):
    import fcntl
    h, *_ = _hardened(tmp_path, monkeypatch)
    os.makedirs(h.STATE_DIR)
    slept = []
    monkeypatch.setattr(h.time, "sleep", lambda s: slept.append(s))
    held = open(h.LOCK_FILE, "a")
    fcntl.flock(held, fcntl.LOCK_EX)
    h.save_status({"running_since": 1.0, "running_manual": True})
    assert h.take_lock(open(h.LOCK_FILE, "w"), manual=True, wait_s=1) is False and slept == []   # never waits
    tries = []
    real = fcntl.flock

    def flock(f, how):
        tries.append(1)
        if len(tries) == 3:
            held.close()                     # the manual run ends
        return real(f, how)
    monkeypatch.setattr(fcntl, "flock", flock)
    assert h.take_lock(open(h.LOCK_FILE, "w"), manual=False) is True and len(tries) >= 3
    monkeypatch.setattr(fcntl, "flock", real)
    other = open(h.LOCK_FILE, "a")
    real(other, fcntl.LOCK_EX)
    h.save_status({"running_since": 1.0})    # a nightly run holds it: the second one exits as before
    assert h.take_lock(open(h.LOCK_FILE, "w"), manual=False, wait_s=0) is False


# ----------------------------------------------------------------------------- disk space (2026-12-14: ENOSPC)

def _scratch(h):
    os.makedirs(os.path.join(h.RESTORE_DIR, "x"), exist_ok=True)
    with open(os.path.join(h.RESTORE_DIR, "x", "secrets.env"), "w") as f:
        f.write("restored")


def test_the_restore_tests_scratch_goes_once_its_result_is_recorded_passed_failed_or_crashed(tmp_path, monkeypatch):
    h, *_ = _hardened(tmp_path, monkeypatch)
    monkeypatch.setattr(h, "ensure_dirs", lambda: None)
    res = {"snapshot_id": "", "problems": []}

    def passed():
        _scratch(h)
        return dict(res)

    def problems():
        _scratch(h)
        return {**res, "problems": ["bad"]}

    def crashed():
        _scratch(h)
        raise OSError(28, "No space left on device")
    for test, rc, result in ((passed, 0, "ok"), (problems, 1, "failed"), (crashed, 1, "failed")):
        monkeypatch.setattr(h, "do_restore_test", test)
        assert h.cmd_run(only_restore=True) == rc
        assert h.load_status()["last_restore_result"] == result, test.__name__
        assert not os.path.exists(h.RESTORE_DIR), test.__name__


def test_a_killed_restore_tests_scratch_goes_with_the_next_run_or_the_recovery(tmp_path, monkeypatch):
    h, *_ = _hardened(tmp_path, monkeypatch)
    monkeypatch.setattr(h, "ensure_dirs", lambda: None)
    monkeypatch.setattr(h, "do_backup", lambda st, weekday, manual=False: {})
    _scratch(h)
    assert h.main(["run", "--manual"]) == 0 and not os.path.exists(h.RESTORE_DIR)   # a run that tests no restore
    _scratch(h)
    os.makedirs(os.path.join(h.STAGING, "sqlite"))
    assert h.cmd_recover() == 0
    assert not os.path.exists(h.RESTORE_DIR) and not os.path.exists(os.path.join(h.STAGING, "sqlite"))


def _backup_step(h, tmp_path, monkeypatch, restic_rc=0):
    """do_backup with a busy graph (the previous snapshot stays), one live SQLite database and the watermarks."""
    os.makedirs(h.STATE_DIR, exist_ok=True)
    os.makedirs(os.path.join(h.STAGING, "memgraph"))
    with open(os.path.join(h.STAGING, "memgraph", h.MEMGRAPH_SNAPSHOT), "wb") as f:
        f.write(b"last night's graph")
    with open(os.path.join(h.STAGING, "manifest.json"), "w") as f:
        json.dump({"graph_counts": {"nodes": 3}}, f)
    os.makedirs(os.path.join(h.STAGING, "sqlite"))                  # a killed run's copies
    with open(os.path.join(h.STAGING, "sqlite", "gone.db"), "w") as f:
        f.write("old")
    db = str(tmp_path / "live" / "people.db")
    _mkdb(db).close()
    monkeypatch.setattr(h, "wait_for_quiet", lambda max_wait=0: ["telegram-incremental"])
    monkeypatch.setattr(h, "find_sqlite", lambda roots, ex: [db])
    monkeypatch.setattr(h, "feeder_state_bytes", lambda: 0)

    def watermarks(out):
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(out, "shard-1.json"), "w") as f:
            f.write("{}")
    monkeypatch.setattr(h, "stage_feeder_state", watermarks)
    monkeypatch.setattr(h, "MIRROR", None)
    at_upload = []

    class R:
        returncode, stderr = restic_rc, "boom"
        stdout = json.dumps({"message_type": "summary", "snapshot_id": "ab12"})

    def fake_restic(args, **kw):
        if args[0] == "backup":
            at_upload.append(sorted(os.listdir(h.STAGING)))
            at_upload.append(sorted(os.listdir(os.path.join(h.STAGING, "sqlite"))))
        r = R()
        if args[0] == "stats":
            r.stdout = "{}"
        return r
    monkeypatch.setattr(h, "restic", fake_restic)
    return at_upload


def test_staging_keeps_only_the_graph_snapshot_and_manifest_once_restic_holds_the_copies(tmp_path, monkeypatch):
    h, *_ = _hardened(tmp_path, monkeypatch)
    at_upload = _backup_step(h, tmp_path, monkeypatch)
    stats = h.do_backup({}, 2, manual=True)
    assert at_upload == [["feeder-state", "manifest.json", "memgraph", "sqlite"], [h.staged_name(str(tmp_path / "live" / "people.db"))]]
    assert sorted(os.listdir(h.STAGING)) == ["manifest.json", "memgraph"]
    # what the next night needs when its graph writers are busy: the snapshot and its counts
    assert open(os.path.join(h.STAGING, "memgraph", h.MEMGRAPH_SNAPSHOT), "rb").read() == b"last night's graph"
    assert stats["graph_counts"] == {"nodes": 3}


def test_staging_is_cleared_when_the_upload_fails_too(tmp_path, monkeypatch):
    h, *_ = _hardened(tmp_path, monkeypatch)
    _backup_step(h, tmp_path, monkeypatch, restic_rc=1)
    import pytest
    with pytest.raises(RuntimeError, match="restic backup failed"):
        h.do_backup({}, 2)
    assert sorted(os.listdir(h.STAGING)) == ["manifest.json", "memgraph"]


def test_a_backup_without_room_for_its_copies_fails_plainly_before_copying(tmp_path, monkeypatch):
    import collections
    h, *_ = _hardened(tmp_path, monkeypatch)
    at_upload = _backup_step(h, tmp_path, monkeypatch)
    monkeypatch.setattr(h, "sqlite_bytes", lambda dbs: 30 * 1024 ** 3)
    monkeypatch.setattr(h, "feeder_state_bytes", lambda: 1024 ** 3)
    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(h.shutil, "disk_usage", lambda p: usage(400 * 1024 ** 3, 380 * 1024 ** 3, 20 * 1024 ** 3))
    staged = []
    monkeypatch.setattr(h, "stage_sqlite", lambda dbs, out: staged.append(dbs) or os.makedirs(out) or {})
    monkeypatch.setattr(h, "ensure_dirs", lambda: None)
    monkeypatch.setattr(h, "do_backup", h.do_backup)
    assert h.cmd_run(manual=True) == 1
    st = h.load_status()
    assert st["last_backup_error"].startswith("NotEnoughSpace: not enough disk space for the backup: need 33.0 GB, "
                                              "20.0 GB free"), st["last_backup_error"]
    assert staged == [] and at_upload == [] and st["consecutive_failures"] == 1
    monkeypatch.setattr(h.shutil, "disk_usage", lambda p: usage(400 * 1024 ** 3, 300 * 1024 ** 3, 100 * 1024 ** 3))
    assert h.cmd_run(manual=True) == 0 and staged and h.load_status()["consecutive_failures"] == 0


def test_a_written_and_checked_snapshot_is_not_failed_by_its_size_query(tmp_path, monkeypatch):
    """restic stats is the weekly line's repository size. It failed once in the nightly install test after the
    snapshot was written and checked (its stderr was swallowed): it is tried twice, and if both fail the run is
    still ok, with why recorded and logged."""
    h, *_ = _hardened(tmp_path, monkeypatch)
    _backup_step(h, tmp_path, monkeypatch)
    real, asked, logged = h.restic, [], []
    monkeypatch.setattr(h, "log", logged.append)

    def flaky(args, **kw):
        r = real(args, **kw)
        if args[0] == "stats":
            asked.append(kw.get("check"))
            if len(asked) == 1 or fail_both:
                r.returncode, r.stderr, r.stdout = 1, "Fatal: unable to open repository\n", ""
            else:
                r.stdout = json.dumps({"total_size": 5})
        return r
    monkeypatch.setattr(h, "restic", flaky)
    fail_both = False
    stats = h.do_backup({}, 2, manual=True)
    assert asked == [False, False] and stats["repo_stats"] == {"total_size": 5} and "repo_stats_error" not in stats
    asked.clear()
    fail_both = True
    stats = h.do_backup({}, 2, manual=True)
    assert asked == [False, False] and "repo_stats" not in stats
    assert stats["repo_stats_error"] == "restic stats exited 1: Fatal: unable to open repository"
    assert any("Fatal: unable to open repository" in m for m in logged)


def test_a_failed_command_says_what_it_printed_on_stderr(tmp_path, monkeypatch):
    h, *_ = _hardened(tmp_path, monkeypatch)
    os.makedirs(h.STATE_DIR)
    logged = []
    monkeypatch.setattr(h, "log", logged.append)
    monkeypatch.setattr(h, "ensure_dirs", lambda: None)

    def broken(st, weekday, manual=False):
        raise h.subprocess.CalledProcessError(1, ["restic", "backup"], "", "Fatal: wrong password\n")
    monkeypatch.setattr(h, "do_backup", broken)
    assert h.cmd_run(manual=True) == 1
    assert h.load_status()["last_backup_error"].endswith("(Fatal: wrong password)")
    assert any("its stderr: Fatal: wrong password" in m for m in logged)


def test_a_restore_test_without_room_fails_plainly_instead_of_filling_the_disk(tmp_path, monkeypatch):
    import collections
    h, *_ = _hardened(tmp_path, monkeypatch)
    monkeypatch.setattr(h, "ensure_dirs", lambda: None)
    os.makedirs(h.STATE_DIR)
    h.save_status({"last_backup_stats": {"staging_bytes": 30 * 1024 ** 3}})
    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(h.shutil, "disk_usage", lambda p: usage(400 * 1024 ** 3, 380 * 1024 ** 3, 20 * 1024 ** 3))
    restored = []
    monkeypatch.setattr(h, "restic", lambda args, **kw: restored.append(args) or type(
        "R", (), {"stdout": json.dumps([{"id": "ab", "short_id": "ab", "time": "t"}])})())
    assert h.cmd_run(only_restore=True) == 1
    assert "not enough disk space for the backup" in h.load_status()["last_restore_test"]["error"]
    assert [a[0] for a in restored] == ["snapshots"] and not os.path.exists(h.RESTORE_DIR)


def test_a_feeder_waiting_out_the_memory_cap_does_not_keep_the_graph_out_of_the_backup(tmp_path, monkeypatch):
    """2026-12-14: telegram- and gmail-incremental waited days for the week's cap, their jobs running, so every
    night skipped the graph and backed up the same old snapshot."""
    h, *_ = _hardened(tmp_path, monkeypatch)
    sched = os.path.join(h.STATE_DIR, "scheduler")
    os.makedirs(sched)
    now = h.time.time()
    for job, paused in (("telegram-incremental", now + 2 * 86400), ("gmail-incremental", now + 60),
                        ("link-people", None)):
        with open(os.path.join(sched, f"{job}.json"), "w") as f:
            json.dump({"running": True}, f)
        if paused:
            with open(os.path.join(sched, f"{job}.paused"), "w") as f:
                json.dump({"until": int(paused), "why": "the feeders used 0.30 of the week (cap 0.30)"}, f)
    with open(os.path.join(sched, "notes-incremental.paused"), "w") as f:
        f.write("not json")
    monkeypatch.setattr(h, "GRAPH_WRITER_JOBS", ("telegram-incremental", "gmail-incremental", "link-people",
                                                 "notes-incremental"))
    monkeypatch.setattr(h, "run", lambda cmd, **kw: type("R", (), {"stdout": "", "returncode": 0})())
    # waiting for days: quiet; about to go on within the margin: busy, as is a job that is not paused
    assert h.busy_graph_writers() == ["gmail-incremental", "link-people"]
