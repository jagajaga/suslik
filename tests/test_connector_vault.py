# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/connector_vault.py: connector secrets sealed with AES-256-GCM (spec §7), and the key file
scripts/stack-init.py makes for it."""
import importlib.util
import os
import shutil
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from connector_vault import Vault, VaultError  # noqa: E402


def make_key(path, mode=0o600, size=32):
    with open(path, "wb") as f:
        f.write(os.urandom(size))
    os.chmod(path, mode)
    return str(path)


def vault(tmp_path):
    key = tmp_path / "vault.key"
    if not key.exists():
        make_key(key)
    return Vault(str(key), str(tmp_path / "cx"))


def test_seal_open_roundtrip(tmp_path):
    v = vault(tmp_path)
    v.seal("garmin", "password", b"hunter2")
    assert v.open("garmin", "password") == b"hunter2"
    blob = (tmp_path / "cx/garmin/sealed/password.bin").read_bytes()
    assert b"hunter2" not in blob
    assert blob.startswith(b"cxv1") and len(blob) == 4 + 12 + len(b"hunter2") + 16


def test_sealed_file_is_private_and_no_temporary_file_is_left(tmp_path):
    v = vault(tmp_path)
    v.seal("garmin", "password", b"hunter2")
    v.seal("garmin", "password", b"hunter3")                       # sealing again replaces the blob
    sealed = tmp_path / "cx/garmin/sealed"
    assert sorted(os.listdir(sealed)) == ["password.bin"]
    assert os.stat(sealed / "password.bin").st_mode & 0o777 == 0o600
    assert os.stat(sealed).st_mode & 0o777 == 0o700
    assert v.open("garmin", "password") == b"hunter3"


def test_each_seal_uses_a_fresh_nonce(tmp_path):
    v = vault(tmp_path)
    v.seal("garmin", "password", b"same")
    first = (tmp_path / "cx/garmin/sealed/password.bin").read_bytes()
    v.seal("garmin", "password", b"same")
    assert (tmp_path / "cx/garmin/sealed/password.bin").read_bytes() != first


def test_open_of_a_secret_never_sealed_is_none(tmp_path):
    assert vault(tmp_path).open("garmin", "password") is None


def test_blob_moved_to_other_connector_fails(tmp_path):
    v = vault(tmp_path)
    v.seal("garmin", "password", b"x")
    (tmp_path / "cx/oura/sealed").mkdir(parents=True)
    shutil.copy(tmp_path / "cx/garmin/sealed/password.bin", tmp_path / "cx/oura/sealed/password.bin")
    with pytest.raises(VaultError):
        v.open("oura", "password")


def test_blob_renamed_to_other_secret_fails(tmp_path):
    v = vault(tmp_path)
    v.seal("garmin", "password", b"x")
    shutil.copy(tmp_path / "cx/garmin/sealed/password.bin", tmp_path / "cx/garmin/sealed/email.bin")
    with pytest.raises(VaultError):
        v.open("garmin", "email")


def test_tampered_or_foreign_blob_fails(tmp_path):
    v = vault(tmp_path)
    v.seal("garmin", "password", b"hunter2")
    path = tmp_path / "cx/garmin/sealed/password.bin"
    blob = bytearray(path.read_bytes())
    blob[-1] ^= 1
    path.write_bytes(bytes(blob))
    with pytest.raises(VaultError):
        v.open("garmin", "password")
    path.write_bytes(b"not a sealed blob")
    with pytest.raises(VaultError):
        v.open("garmin", "password")


def test_another_key_cannot_open(tmp_path):
    vault(tmp_path).seal("garmin", "password", b"hunter2")
    other = Vault(make_key(tmp_path / "other.key"), str(tmp_path / "cx"))
    with pytest.raises(VaultError):
        other.open("garmin", "password")


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o644])
def test_key_readable_by_others_is_refused(tmp_path, mode):
    with pytest.raises(VaultError):
        Vault(make_key(tmp_path / "k", mode=mode), str(tmp_path / "cx"))


@pytest.mark.parametrize("size", [0, 16, 31, 33, 64])
def test_key_of_the_wrong_size_is_refused(tmp_path, size):
    with pytest.raises(VaultError):
        Vault(make_key(tmp_path / "k", size=size), str(tmp_path / "cx"))


def test_missing_key_or_symlinked_key_is_refused(tmp_path):
    with pytest.raises(VaultError):
        Vault(str(tmp_path / "absent.key"), str(tmp_path / "cx"))
    real = make_key(tmp_path / "real.key")
    os.symlink(real, tmp_path / "link.key")
    with pytest.raises(VaultError):
        Vault(str(tmp_path / "link.key"), str(tmp_path / "cx"))


@pytest.mark.parametrize("cid,name", [("../x", "password"), ("garmin", "../password"), ("", "password"),
                                      ("garmin", ""), ("gar/min", "password"), (".hidden", "password")])
def test_ids_that_leave_the_connector_directory_are_refused(tmp_path, cid, name):
    with pytest.raises(VaultError):
        vault(tmp_path).seal(cid, name, b"x")


def test_seal_does_not_follow_a_planted_symlink(tmp_path):
    v = vault(tmp_path)
    sealed = tmp_path / "cx/garmin/sealed"
    sealed.mkdir(parents=True)
    target = tmp_path / "elsewhere"
    target.write_bytes(b"untouched")
    os.symlink(target, sealed / "password.bin")
    v.seal("garmin", "password", b"hunter2")                       # replaces the link, never writes through it
    assert target.read_bytes() == b"untouched"
    assert not os.path.islink(sealed / "password.bin")
    assert v.open("garmin", "password") == b"hunter2"


def test_forget_one_secret_or_all_of_a_connector(tmp_path):
    v = vault(tmp_path)
    v.seal("garmin", "email", b"a@b.c")
    v.seal("garmin", "password", b"hunter2")
    v.forget("garmin", "password")
    assert v.open("garmin", "password") is None
    assert v.open("garmin", "email") == b"a@b.c"
    v.forget("garmin")
    assert v.open("garmin", "email") is None
    assert not (tmp_path / "cx/garmin/sealed").exists()
    v.forget("garmin")                                              # forgetting nothing is fine


def _stack_init():
    spec = importlib.util.spec_from_file_location("stack_init_vault", os.path.join(ROOT, "scripts", "stack-init.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_stack_init_makes_the_vault_key_once(tmp_path):
    init = _stack_init()
    state = tmp_path / "state"
    assert init.ensure_vault_key(str(state)) is True
    key = state / "secrets" / "connector-vault.key"
    assert os.stat(key).st_mode & 0o777 == 0o600
    first = key.read_bytes()
    assert len(first) == 32
    assert init.ensure_vault_key(str(state)) is False              # never replaced: it would orphan every blob
    assert key.read_bytes() == first
    v = Vault(str(key), str(tmp_path / "cx"))
    v.seal("garmin", "password", b"hunter2")
    assert v.open("garmin", "password") == b"hunter2"


def test_stack_init_calls_it_on_every_run():
    src = open(os.path.join(ROOT, "scripts", "stack-init.py"), encoding="utf-8").read()
    main = src[src.index("def main("):]
    assert main.index("ensure_vault_key(state)") < main.index('if "--secrets" in argv:')


def test_a_stale_temporary_file_does_not_block_sealing(tmp_path):
    """A crash can leave a temporary file; a fixed temp name would fail every later seal with O_EXCL."""
    v = vault(tmp_path)
    v.seal("garmin", "password", b"one")
    sealed = tmp_path / "cx/garmin/sealed"
    stale = sealed / f".password.bin.{os.getpid()}.tmp"
    stale.write_bytes(b"half a write")
    old = time.time() - 3600
    os.utime(stale, (old, old))
    fresh = sealed / ".other.bin.0123456789abcdef.tmp"             # maybe a seal running right now: left alone
    fresh.write_bytes(b"x")
    v.seal("garmin", "password", b"two")
    assert v.open("garmin", "password") == b"two"
    assert not stale.exists()
    assert fresh.exists()


def test_stack_init_removes_an_old_key_temporary_even_when_the_key_exists(tmp_path):
    init = _stack_init()
    state = tmp_path / "state"
    init.ensure_vault_key(str(state))
    d = state / "secrets"
    old, young = d / "connector-vault.key.tmp", d / "connector-vault.key.tmp-abc"
    old.write_bytes(b"k" * 32)
    young.write_bytes(b"k" * 32)
    os.utime(old, (time.time() - 3600,) * 2)
    assert init.ensure_vault_key(str(state)) is False
    assert not old.exists()
    assert young.exists()                                           # possibly another run's, not ours to delete


def test_stack_init_makes_the_key_despite_an_old_temporary(tmp_path):
    init = _stack_init()
    d = tmp_path / "state" / "secrets"
    d.mkdir(parents=True)
    (d / "connector-vault.key.tmp").write_bytes(b"leftover")
    assert init.ensure_vault_key(str(tmp_path / "state")) is True
    assert len((d / "connector-vault.key").read_bytes()) == 32


def test_the_module_imports_without_cryptography():
    """stack-init.py imports it (fsync_dir) on the installer's python, which may not have cryptography."""
    import subprocess
    import sys
    code = ("import sys; sys.modules['cryptography'] = None; sys.path.insert(0, 'scripts'); "
            "import connector_vault; print(callable(connector_vault.fsync_dir))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert out.stdout.strip() == "True", out.stderr
