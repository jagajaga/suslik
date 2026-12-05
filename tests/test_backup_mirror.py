# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/backup.py check_mirror(): the nightly sync runs only onto this backup, a new place, or this backup's
unfinished first copy; anything else is left untouched. Fake rclone and restic over an invented file tree."""
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import backup as b  # noqa: E402

H = "0123456789abcdef" * 4
K1, K2, D1, I1 = "1" * 64, "2" * 64, "d" * 64, "e" * 64
OURS = {"config": "cfg-ours", f"keys/{K1}": "k", f"data/dd/{D1}": "p", f"index/{I1}": "i"}
SOURCE_ID, OTHER_ID = "a" * 64, "b" * 64


class World:
    """An invented mirror and source; rclone and restic answer from them and record what ran."""

    def __init__(self, mirror, source=OURS, mirror_id=SOURCE_ID, mirror_rc=0, lsf_rc=None):
        self.mirror, self.source = mirror, dict(source)
        self.mirror_id, self.mirror_rc, self.lsf_rc = mirror_id, mirror_rc, lsf_rc
        self.calls = []

    def rclone(self, args, **kw):
        self.calls.append(["rclone", *args])
        if args[0] == "lsf":
            if self.lsf_rc is not None:
                return subprocess.CompletedProcess(args, self.lsf_rc, "", "")
            path = args[1]
            tree, sub = (self.mirror, path[len(b.MIRROR):]) if path.startswith(b.MIRROR) else (self.source, path[len("s3:bucket/restic"):])
            sub = sub.strip("/")
            if tree is None:
                return subprocess.CompletedProcess(args, 3, "", "directory not found")
            names = [n[len(sub) + 1:] if sub else n for n in tree if not sub or n.startswith(sub + "/")]
            if "-R" in args:   # rclone's --include filters: only restic's folders and config
                names = [n for n in names if n == "config" or n.split("/")[0] in ("data", "index", "keys", "locks", "snapshots")]
            if "--max-depth" in args:
                names = sorted({n.split("/")[0] + ("/" if "/" in n else "") for n in names})
            return subprocess.CompletedProcess(args, 0, "".join(n + "\n" for n in names), "")
        if args[0] == "hashsum":
            tree = (self.mirror if args[3].startswith(b.MIRROR) else self.source) or {}
            if "config" not in tree:
                return subprocess.CompletedProcess(args, 3, "", "not found")
            return subprocess.CompletedProcess(args, 0, f"h-{tree['config']}  config\n", "")
        if args[0] == "size":
            return subprocess.CompletedProcess(args, 0, json.dumps({"count": len(self.mirror or {})}), "")
        return subprocess.CompletedProcess(args, 0, "", "")

    def restic(self, args, **kw):
        self.calls.append(["restic", *args])
        if args[:1] == ["-r"]:
            if self.mirror_rc:
                return subprocess.CompletedProcess(args, self.mirror_rc, "", "wrong password or no key found")
            return subprocess.CompletedProcess(args, 0, json.dumps({"version": 2, "id": self.mirror_id}), "")
        return subprocess.CompletedProcess(args, 0, json.dumps({"version": 2, "id": SOURCE_ID}), "")

    def synced(self):
        return any(c[:2] == ["rclone", "sync"] for c in self.calls)


@pytest.fixture
def world(monkeypatch):
    def make(**kw):
        w = World(**kw)
        monkeypatch.setattr(b, "MIRROR", "dropbox:backup/restic")
        monkeypatch.setattr(b, "BUCKET", "s3:bucket")
        monkeypatch.setattr(b, "HARDENED", False)
        monkeypatch.setattr(b, "rclone", w.rclone)
        monkeypatch.setattr(b, "restic", w.restic)
        return w
    return make


def state(w):
    return b.check_mirror()[0]


def test_a_missing_or_empty_place_gets_a_new_copy(world):
    assert state(world(mirror=None)) == "new"
    assert state(world(mirror={})) == "new"
    assert state(world(mirror={"lost+found/x": ""})) == "new"   # a fresh disk


def test_this_backup_keeps_syncing_also_after_a_format_upgrade(world):
    w = world(mirror=dict(OURS, config="cfg-ours-v1"))     # other config bytes, same repository id
    assert b.check_mirror() == ("ok", "The second copy is this backup.")
    assert ["restic", "-r", "rclone:dropbox:backup/restic", "--no-lock", "--no-cache", "cat", "config"] in w.calls


def test_another_repository_is_never_touched(world):
    for kw in ({"mirror_rc": 12},          # another password
               {"mirror_rc": 10},          # no repository there
               {"mirror_id": OTHER_ID}):   # same password, another repository
        world(mirror=dict(OURS), **kw)
        st, why = b.check_mirror()
        assert st == "refused", why
        assert "Nothing was copied or deleted there" in why


def test_other_files_are_never_touched(world):
    world(mirror={"Photos/cat.jpg": "x", "config": "c"})
    st, why = b.check_mirror()
    assert st == "refused" and "Photos" in why
    assert state(world(mirror={"notes.txt": "x"})) == "refused"


def test_an_unfinished_first_copy_is_completed(world):
    # rclone copies in sorted order: config and data/ arrive before keys/
    assert state(world(mirror={"config": "cfg-ours", f"data/dd/{D1}": "p"})) == "new"
    assert state(world(mirror={f"data/dd/{D1}": "p", f"data/dd/{D1}.1a2b3c.partial": "p"})) == "new"
    assert state(world(mirror={f"data/dd/{D1}": "p", f"keys/{K1}": "k"})) == "new"   # keys, no config: ours


def test_an_unfinished_copy_with_foreign_keys_or_files_is_refused(world):
    assert state(world(mirror={f"data/dd/{D1}": "p", f"keys/{K2}": "k"})) == "refused"
    assert state(world(mirror={f"data/dd/{D1}": "p", "data/dd/readme.txt": "x"})) == "refused"


def test_a_check_that_fails_or_hangs_never_syncs_and_never_fails_the_backup(world, monkeypatch):
    assert state(world(mirror=dict(OURS), lsf_rc=1)) == "unchecked"
    assert state(world(mirror=dict(OURS), mirror_rc=1)) == "unchecked"     # network: not called foreign

    def hang(args, **kw):
        raise subprocess.TimeoutExpired(args, 600)
    world(mirror=dict(OURS))
    monkeypatch.setattr(b, "rclone", hang)
    assert state(None) == "unchecked"


def test_hardened_never_copies_into_the_containers_throwaway_layer(world, monkeypatch):
    world(mirror={})
    monkeypatch.setattr(b, "HARDENED", True)
    monkeypatch.setattr(b, "BASE", "/data/backups")
    monkeypatch.setattr(b, "MIRROR", "/mnt/mirror")
    st, why = b.check_mirror()
    assert st == "refused" and "rclone remote" in why
    monkeypatch.setattr(b, "MIRROR", "/data/backups/mirror")
    assert b.check_mirror()[0] == "new"
    monkeypatch.setattr(b, "MIRROR", "dropbox:backup/restic")
    assert b.check_mirror()[0] == "new"


def test_after_an_upgrade_the_new_config_is_copied_and_otherwise_never(world):
    w = world(mirror=dict(OURS, config="cfg-ours-v1"))
    b.mirror_config_in_step()
    assert ["rclone", "copyto", "s3:bucket/restic/config", "dropbox:backup/restic/config"] in [c[:4] for c in w.calls]
    w = world(mirror=dict(OURS))
    b.mirror_config_in_step()
    assert not any(c[1] == "copyto" for c in w.calls)


def test_names_are_restics_own():
    assert b.RESTIC_NAME.match(f"data/ab/{H}") and b.RESTIC_NAME.match(f"snapshots/{H}") and b.RESTIC_NAME.match("config")
    for bad in (f"data/{H}", f"data/ab/{H}x", "keys/abc", f"Data/ab/{H}", "config.bak"):
        assert not b.RESTIC_NAME.match(bad), bad
