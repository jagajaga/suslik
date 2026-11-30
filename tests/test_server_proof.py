# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/server_proof.py: the server's identity, the lost vault key, the export and the verified backup."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import server_proof as P  # noqa: E402


def key(path, data=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data or os.urandom(32))
    return str(path)


def ident(d):
    return json.loads((d / P.IDENTITY).read_text())


def test_a_new_server_says_it_is_new_and_names_its_key(tmp_path):
    k = key(tmp_path / "k")
    doc, warn = P.ensure_identity(str(tmp_path / "s"), k, fresh=True, key_made=True, now=100)
    assert warn is None and doc["origin"] == "install" and doc["vaultKeyId"] == P.key_id(k)
    assert "vaultKeyLost" not in doc and len(doc["id"]) == 32
    assert oct(os.stat(tmp_path / "s" / P.IDENTITY).st_mode & 0o777) == "0o600"
    again, _ = P.ensure_identity(str(tmp_path / "s"), k, fresh=False, key_made=False, now=200)
    assert again["id"] == doc["id"] and again["origin"] == "install"          # never made new again


def test_an_update_never_looks_new(tmp_path):
    doc, warn = P.ensure_identity(str(tmp_path / "s"), key(tmp_path / "k"), fresh=False, key_made=False)
    assert doc["origin"] == "existing" and warn is None


def test_an_existing_server_whose_key_was_made_now_lost_it(tmp_path):
    doc, warn = P.ensure_identity(str(tmp_path / "s"), key(tmp_path / "k"), fresh=False, key_made=True, now=5)
    assert doc["vaultKeyLost"] == {"at": 5, "previous": None} and "cannot be opened" in warn


def test_a_replaced_key_is_said_on_every_run_until_the_old_one_is_back(tmp_path):
    s, kp = tmp_path / "s", tmp_path / "k"
    old = os.urandom(32)
    key(kp, old)
    P.ensure_identity(str(s), str(kp), fresh=True, key_made=True, now=1)
    old_id = P.key_id(str(kp))
    key(kp)                                                           # lost, and a new one was made
    doc, warn = P.ensure_identity(str(s), str(kp), fresh=False, key_made=True, now=2)
    assert doc["vaultKeyLost"] == {"at": 2, "previous": old_id} and warn
    _, warn = P.ensure_identity(str(s), str(kp), fresh=False, key_made=False, now=3)
    assert warn and ident(s)["vaultKeyLost"]["at"] == 2                # still said, first time kept
    key(kp, old)                                                      # restored from a backup
    doc, warn = P.ensure_identity(str(s), str(kp), fresh=False, key_made=False, now=4)
    assert warn is None and "vaultKeyLost" not in doc


def test_an_unreadable_identity_is_kept_aside_and_never_makes_the_server_new(tmp_path):
    s = tmp_path / "s"
    s.mkdir()
    (s / P.IDENTITY).write_text("{broken")
    doc, _ = P.ensure_identity(str(s), key(tmp_path / "k"), fresh=False, key_made=False, now=9)
    assert doc["origin"] == "existing" and (s / f"{P.IDENTITY}.unreadable-9").read_text() == "{broken"


def test_key_id_reveals_nothing_and_refuses_a_bad_key(tmp_path):
    raw = os.urandom(32)
    kid = P.key_id(key(tmp_path / "k", raw))
    assert len(kid) == 16 and raw.hex()[:16] != kid
    assert P.key_id(key(tmp_path / "short", b"x" * 31)) is None
    assert P.key_id(str(tmp_path / "missing")) is None
    (tmp_path / "dir").mkdir()
    assert P.key_id(str(tmp_path / "dir")) is None


def test_export_copies_this_key_once_and_records_it(tmp_path):
    s, kp = tmp_path / "s", key(tmp_path / "k")
    P.ensure_identity(str(s), kp, fresh=True, key_made=True)
    dest = tmp_path / "out" / "vault.key"
    dest.parent.mkdir()
    P.export_vault_key(str(s), kp, str(dest), now=50)
    assert dest.read_bytes() == open(kp, "rb").read() and oct(dest.stat().st_mode & 0o777) == "0o600"
    assert ident(s)["vaultKeyExported"] == 50
    with pytest.raises(FileExistsError):
        P.export_vault_key(str(s), kp, str(dest))                     # never over an existing file
    key(tmp_path / "k")                                               # replaced: the export was of another key
    P.ensure_identity(str(s), kp, fresh=False, key_made=True)
    assert "vaultKeyExported" not in ident(s)
    with pytest.raises(SystemExit):
        P.export_vault_key(str(s), str(tmp_path / "none"), str(tmp_path / "x"))
    assert not (tmp_path / "x").exists()


def test_the_verified_record_names_the_server_and_hides_the_repository(tmp_path):
    s, kp = tmp_path / "s", key(tmp_path / "k")
    doc, _ = P.ensure_identity(str(s), kp, fresh=True, key_made=True)
    v = P.record_verified(str(s), snapshot_id="ab12", snapshot_time="2026-11-30T03:00:00Z",
                          repository="rclone:secret-bucket/restic", vault_key="same", now=77)
    assert v == P.read(str(s / P.VERIFIED)) and v["serverId"] == doc["id"] and v["verifiedAt"] == 77
    assert "secret-bucket" not in (s / P.VERIFIED).read_text() and v["vaultKey"] == "same"
    assert P.record_verified(str(s), snapshot_id="c", snapshot_time="t", repository="r", vault_key="??")["vaultKey"] == "unknown"
