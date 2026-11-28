# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/garmin_migrate.py: Garmin's plain-text login moved into the vault in place (spec §7). The owner's
live sign-in must keep working whatever step fails, and after a migration no plain password is left on disk."""
import os
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import garmin_migrate  # noqa: E402
from connector_vault import Vault  # noqa: E402

CREDS = '{"email":"a@b.c","password":"S3cret-pw"}'


def vault(tmp_path):
    key = tmp_path / "vault.key"
    if not key.exists():
        key.write_bytes(os.urandom(32))
        os.chmod(key, 0o600)
    return Vault(str(key), str(tmp_path / "cx"))


def assert_no_bytes(root, secret: bytes):
    """Every file under root (sealed blobs, backups, temporaries, tokens) must be free of the secret's bytes."""
    found = []
    for d, _, files in os.walk(root):
        for f in files:
            p = os.path.join(d, f)
            if os.path.islink(p):
                continue
            with open(p, "rb") as fh:
                if secret in fh.read():
                    found.append(os.path.relpath(p, root))
    assert not found, f"the secret is on disk in {found}"


def old_login(tmp_path, creds=CREDS):
    old = tmp_path / "garmin"
    (old / "tokens").mkdir(parents=True)
    (old / "tokens" / "oauth2_token.json").write_text('{"access_token": "tok-123"}')
    (old / "credentials.json").write_text(creds)
    os.chmod(old / "credentials.json", 0o600)
    return old


def test_migration_backs_up_then_leaves_no_plaintext(tmp_path):
    old = old_login(tmp_path)
    seen = []

    def sync():
        # the first run reads the vault and the moved session, never the old files
        v = vault(tmp_path)
        seen.append((v.open("garmin", "email"), v.open("garmin", "password"),
                     (tmp_path / "cx/garmin/state/tokens/oauth2_token.json").read_text(),
                     (old / "credentials.json.pre-vault").exists(),
                     oct(os.stat(old / "credentials.json.pre-vault").st_mode & 0o777)))
        return True

    r = garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=sync)
    assert r == "migrated"
    assert seen == [(b"a@b.c", b"S3cret-pw", '{"access_token": "tok-123"}', True, "0o600")]
    assert not (old / "credentials.json").exists()
    assert not (old / "credentials.json.pre-vault").exists()      # removed after the vault-backed run
    assert not (old / "tokens").exists()                            # the session moved
    for sub in ("state", "out", "sealed"):
        assert os.stat(tmp_path / "cx/garmin" / sub).st_mode & 0o777 == 0o700
    assert vault(tmp_path).open("garmin", "password") == b"S3cret-pw"
    assert_no_bytes(tmp_path, b"S3cret-pw")                         # walks every file under tmp_path


@pytest.mark.parametrize("sync", [lambda: False, lambda: 1 / 0])
def test_migration_failure_keeps_old_files(tmp_path, sync):
    old = old_login(tmp_path)
    r = garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=sync)
    assert r.startswith("kept-old: ")
    assert "S3cret-pw" not in r and "a@b.c" not in r
    assert (old / "credentials.json").read_text() == CREDS           # byte-identical: the old sync keeps working
    assert os.stat(old / "credentials.json").st_mode & 0o777 == 0o600
    assert (old / "tokens" / "oauth2_token.json").read_text() == '{"access_token": "tok-123"}'
    assert (old / "credentials.json.pre-vault").read_text() == CREDS
    assert os.stat(old / "credentials.json.pre-vault").st_mode & 0o777 == 0o600
    # nothing half-done is left for the new sync to take as a migration
    assert vault(tmp_path).open("garmin", "password") is None
    assert not (tmp_path / "cx/garmin/state/tokens").exists()


def test_failed_migration_is_retried_on_the_next_run(tmp_path):
    old = old_login(tmp_path)
    assert garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=lambda: False) \
        .startswith("kept-old")
    assert garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=lambda: True) == "migrated"
    assert_no_bytes(tmp_path, b"S3cret-pw")


def test_migration_is_idempotent(tmp_path):
    old = old_login(tmp_path)
    calls = []
    sync = lambda: calls.append(1) or True                           # noqa: E731
    assert garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=sync) == "migrated"
    assert garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=sync) == "nothing"
    assert calls == [1]
    assert vault(tmp_path).open("garmin", "password") == b"S3cret-pw"


def test_nothing_to_migrate_when_never_signed_in(tmp_path):
    r = garmin_migrate.migrate(str(tmp_path / "garmin"), vault(tmp_path), str(tmp_path / "cx"),
                               sync=lambda: pytest.fail("no sync without a login"))
    assert r == "nothing"


@pytest.mark.parametrize("creds", ["not json", '{"email": "a@b.c"}', '["S3cret-pw"]', '{"email":1,"password":2}'])
def test_unreadable_login_is_left_alone(tmp_path, creds):
    old = old_login(tmp_path, creds)
    r = garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"),
                               sync=lambda: pytest.fail("no sync without a login"))
    assert r.startswith("kept-old: ")
    assert "S3cret-pw" not in r
    assert (old / "credentials.json").read_text() == creds
    assert not (old / "credentials.json.pre-vault").exists()


def test_migration_without_a_saved_session(tmp_path):
    old = old_login(tmp_path)
    (old / "tokens" / "oauth2_token.json").unlink()
    (old / "tokens").rmdir()
    assert garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=lambda: True) == "migrated"
    assert_no_bytes(tmp_path, b"S3cret-pw")


def test_interrupted_cleanup_is_finished_on_the_next_run(tmp_path):
    """A crash after the vault-backed run deleted credentials.json but before the backup went: the next run
    removes the backup, since the vault holds the same login."""
    old = old_login(tmp_path)
    v = vault(tmp_path)
    v.seal("garmin", "email", b"a@b.c")
    v.seal("garmin", "password", b"S3cret-pw")
    os.rename(old / "credentials.json", old / "credentials.json.pre-vault")
    r = garmin_migrate.migrate(str(old), v, str(tmp_path / "cx"), sync=lambda: pytest.fail("no second run"))
    assert r == "migrated"
    assert_no_bytes(tmp_path, b"S3cret-pw")


def test_a_backup_the_vault_does_not_match_is_kept(tmp_path):
    """A backup alone whose login the vault does not hold is the only copy of that login: never deleted."""
    old = old_login(tmp_path)
    os.rename(old / "credentials.json", old / "credentials.json.pre-vault")
    r = garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=lambda: pytest.fail("no run"))
    assert r.startswith("kept-old: ")
    assert (old / "credentials.json.pre-vault").read_text() == CREDS


def test_cli_runs_the_given_sync_command(tmp_path, capsys):
    old = old_login(tmp_path)
    key = tmp_path / "vault.key"
    key.write_bytes(os.urandom(32))
    os.chmod(key, 0o600)
    argv = ["--state-dir", str(old), "--connectors-root", str(tmp_path / "cx"), "--key", str(key)]
    assert garmin_migrate.main(argv + ["--sync", f"{sys.executable} -c 'raise SystemExit(3)'"]) == 1
    assert capsys.readouterr().out.startswith("kept-old: ")
    assert (old / "credentials.json").read_text() == CREDS
    assert garmin_migrate.main(argv + ["--sync", f"{sys.executable} -c 'pass'"]) == 0
    assert capsys.readouterr().out.strip() == "migrated"
    assert garmin_migrate.main(argv + ["--sync", "false"]) == 0
    assert capsys.readouterr().out.strip() == "nothing"
    assert_no_bytes(tmp_path, b"S3cret-pw")


def test_cli_refuses_a_key_readable_by_others(tmp_path, capsys):
    old = old_login(tmp_path)
    key = tmp_path / "vault.key"
    key.write_bytes(os.urandom(32))
    os.chmod(key, 0o644)
    assert garmin_migrate.main(["--state-dir", str(old), "--connectors-root", str(tmp_path / "cx"),
                                "--key", str(key), "--sync", "true"]) == 1
    assert capsys.readouterr().out.startswith("kept-old: ")
    assert (old / "credentials.json").read_text() == CREDS


def test_crash_after_sealing_before_the_sync_is_rerun(tmp_path, monkeypatch):
    """Killed after the vault holds the login but before the session moved: credentials.json is untouched, and
    the next run migrates."""
    old = old_login(tmp_path)

    def killed(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(garmin_migrate.shutil, "copytree", killed)
    with pytest.raises(KeyboardInterrupt):
        garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=lambda: True)
    monkeypatch.undo()
    assert vault(tmp_path).open("garmin", "password") == b"S3cret-pw"
    assert (old / "credentials.json").read_text() == CREDS
    assert garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=lambda: True) == "migrated"
    assert (tmp_path / "cx/garmin/state/tokens/oauth2_token.json").read_text() == '{"access_token": "tok-123"}'
    assert_no_bytes(tmp_path, b"S3cret-pw")


def test_crash_after_the_sync_keeps_the_refreshed_session_on_retry(tmp_path, monkeypatch):
    old = old_login(tmp_path)

    def killed(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(garmin_migrate, "_sweep_set_aside", killed)      # after the sync, before credentials.json goes
    with pytest.raises(KeyboardInterrupt):
        garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=lambda: True)
    monkeypatch.undo()
    assert (old / "credentials.json").exists()
    tok = tmp_path / "cx/garmin/state/tokens/oauth2_token.json"
    tok.write_text('{"access_token": "refreshed"}')                 # the sync refreshed the session meanwhile
    seen = []
    sync = lambda: seen.append(tok.read_text()) or True             # noqa: E731
    assert garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=sync) == "migrated"
    assert seen == ['{"access_token": "refreshed"}']
    assert tok.read_text() == '{"access_token": "refreshed"}'
    assert not (old / "credentials.json").exists()
    assert_no_bytes(tmp_path, b"S3cret-pw")


@pytest.mark.parametrize("sync", [lambda: False, lambda: 1 / 0])
def test_failed_migration_after_a_resign_in_keeps_the_working_vault_login(tmp_path, sync):
    """The vault already holds a working login and session; the owner signed in again (new credentials.json)
    and the attempt fails: the earlier login and session must still be there."""
    old = old_login(tmp_path, '{"email":"new@b.c","password":"N3w-pw"}')
    v = vault(tmp_path)
    v.seal("garmin", "email", b"a@b.c")
    v.seal("garmin", "password", b"S3cret-pw")
    tok = tmp_path / "cx/garmin/state/tokens"
    tok.mkdir(parents=True)
    (tok / "oauth2_token.json").write_text('{"access_token": "working"}')
    r = garmin_migrate.migrate(str(old), v, str(tmp_path / "cx"), sync=sync)
    assert r.startswith("kept-old: ")
    assert (v.open("garmin", "email"), v.open("garmin", "password")) == (b"a@b.c", b"S3cret-pw")
    assert (tok / "oauth2_token.json").read_text() == '{"access_token": "working"}'
    assert [n for n in os.listdir(tmp_path / "cx/garmin/state")] == ["tokens"]
    assert (old / "credentials.json").exists()


def test_a_failing_undo_keeps_the_step_in_the_result(tmp_path, monkeypatch):
    old = old_login(tmp_path)

    def broken(self, *a, **k):
        raise OSError("disk says S3cret-pw")

    monkeypatch.setattr(Vault, "forget", broken)
    r = garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=lambda: False)
    assert r.startswith("kept-old: the first sync from the vault did not succeed")
    assert "OSError" in r
    assert "S3cret-pw" not in r


def test_a_half_done_session_copy_is_copied_again(tmp_path, monkeypatch):
    """Power loss or a kill in the middle of the copy leaves a tokens/ with an empty file: it must not pass for
    a refreshed session, and the good old tokens must survive until a verified sync."""
    old = old_login(tmp_path)
    new_tok = tmp_path / "cx/garmin/state/tokens"

    def half(src, dst, **k):
        os.mkdir(dst)
        (new_tok / "oauth2_token.json").write_bytes(b"")
        raise KeyboardInterrupt

    monkeypatch.setattr(garmin_migrate.shutil, "copytree", half)
    with pytest.raises(KeyboardInterrupt):
        garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=lambda: True)
    monkeypatch.undo()
    seen = []
    sync = lambda: seen.append((new_tok / "oauth2_token.json").read_text()) or True   # noqa: E731
    assert garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=sync) == "migrated"
    assert seen == ['{"access_token": "tok-123"}']
    assert not (old / "tokens").exists()


def test_a_same_password_resign_in_replaces_the_moved_session(tmp_path, monkeypatch):
    old = old_login(tmp_path)

    def killed(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(garmin_migrate, "_sweep_set_aside", killed)
    with pytest.raises(KeyboardInterrupt):
        garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=lambda: True)
    monkeypatch.undo()
    marker = tmp_path / "cx/garmin/state/tokens" / garmin_migrate.MARKER
    os.utime(marker, (time.time() - 100,) * 2)
    (old / "tokens" / "oauth2_token.json").write_text('{"access_token": "signed-in-again"}')   # login.py, same login
    seen = []
    tok = tmp_path / "cx/garmin/state/tokens/oauth2_token.json"
    sync = lambda: seen.append(tok.read_text()) or True             # noqa: E731
    assert garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=sync) == "migrated"
    assert seen == ['{"access_token": "signed-in-again"}']


@pytest.mark.parametrize("cleanup_only", [False, True])
def test_a_leftover_backup_temporary_does_not_outlive_the_migration(tmp_path, cleanup_only):
    old = old_login(tmp_path)
    (old / "credentials.json.pre-vault.0123abcd.tmp").write_text(CREDS)
    if cleanup_only:
        v = vault(tmp_path)
        v.seal("garmin", "email", b"a@b.c")
        v.seal("garmin", "password", b"S3cret-pw")
        os.rename(old / "credentials.json", old / "credentials.json.pre-vault")
    assert garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=lambda: True) == "migrated"
    assert not list(old.glob("credentials.json*"))
    assert_no_bytes(tmp_path, b"S3cret-pw")


def test_a_set_aside_session_is_swept_on_success(tmp_path):
    old = old_login(tmp_path)
    (tmp_path / "cx/garmin/state/tokens.prev-ab12").mkdir(parents=True)
    assert garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=lambda: True) == "migrated"
    assert os.listdir(tmp_path / "cx/garmin/state") == ["tokens"]


def test_the_marker_is_written_after_the_session_files_are_durable(tmp_path, monkeypatch):
    old = old_login(tmp_path)
    events = []
    tree, real_open = garmin_migrate._fsync_tree, os.open

    monkeypatch.setattr(garmin_migrate, "_fsync_tree", lambda root: (events.append("files"), tree(root))[1])

    def spy(path, *a, **k):
        if os.path.basename(str(path)) == garmin_migrate.MARKER:
            events.append("marker")
        return real_open(path, *a, **k)

    monkeypatch.setattr(garmin_migrate.os, "open", spy)
    assert garmin_migrate.migrate(str(old), vault(tmp_path), str(tmp_path / "cx"), sync=lambda: True) == "migrated"
    assert events == ["files", "marker"]


def test_a_set_aside_session_is_swept_on_the_backup_only_path(tmp_path):
    old = old_login(tmp_path)
    v = vault(tmp_path)
    v.seal("garmin", "email", b"a@b.c")
    v.seal("garmin", "password", b"S3cret-pw")
    os.rename(old / "credentials.json", old / "credentials.json.pre-vault")
    (tmp_path / "cx/garmin/state/tokens.prev-ab12").mkdir(parents=True)
    assert garmin_migrate.migrate(str(old), v, str(tmp_path / "cx"), sync=lambda: 1 / 0) == "migrated"
    assert not (tmp_path / "cx/garmin/state/tokens.prev-ab12").exists()


def test_the_connector_is_switched_on_before_the_plain_login_goes(tmp_path):
    old_login(tmp_path)
    seen = {}
    real = os.unlink

    def spy(path, *a, **k):
        if str(path).endswith("credentials.json"):
            seen["on"] = os.path.exists(tmp_path / "cx/garmin/on")
        return real(path, *a, **k)
    import unittest.mock as m
    with m.patch.object(os, "unlink", spy):
        assert garmin_migrate.migrate(str(tmp_path / "garmin"), vault(tmp_path), str(tmp_path / "cx"), lambda: True) == "migrated"
    assert seen == {"on": True}
