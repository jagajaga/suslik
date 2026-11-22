# SPDX-License-Identifier: AGPL-3.0-only
"""patch_wabdd.py: the mcrypt1 GCM tag is stripped + verified instead of decrypted as data."""
import importlib.util
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("patch_wabdd", ROOT / "whatsapp-importer" / "patch_wabdd.py")
pw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pw)

UPSTREAM = '''def decrypt_mcrypt1_file(dump_folder, encrypted_file, key):
    with open(encrypted_file, "rb") as f:
        return (
            output_file,
            cipher.decrypt(f.read()),
            datetime.fromisoformat(metadata["updateTime"]),
        )
'''


class FakeGCM:
    """Stands in for a pycryptodome GCM cipher: 'decrypts' by identity, tag must equal b'T'*16."""

    def __init__(self):
        self.decrypted = None

    def decrypt(self, body):
        self.decrypted = body
        return body

    def verify(self, tag):
        if tag != b"T" * 16:
            raise ValueError("MAC check failed")


def _gcm_open():
    ns = {}
    exec(pw.HELPER, ns)
    return ns["_gcm_open"]


def test_patch_replaces_the_decrypt_call_once():
    out = pw.patch_source(UPSTREAM)
    assert "cipher.decrypt(f.read())" not in out
    assert "_gcm_open(cipher, f.read(), encrypted_file)," in out
    assert "def _gcm_open(" in out
    compile(out, "decrypt.py", "exec")


def test_patch_refuses_changed_upstream():
    with pytest.raises(AssertionError):
        pw.patch_source(UPSTREAM.replace("cipher.decrypt(f.read())", "cipher.decrypt(data)"))


def test_gcm_open_strips_exactly_the_16_byte_tag():
    c = FakeGCM()
    plain = b"\xff\xd8\xff" + b"x" * 100 + b"\xff\xd9"
    assert _gcm_open()(c, plain + b"T" * 16, "f") == plain
    assert c.decrypted == plain


def test_gcm_open_reports_tag_mismatch_without_raising(capsys):
    plain = b"abc" * 10
    assert _gcm_open()(FakeGCM(), plain + b"X" * 16, "bad.mcrypt1") == plain
    assert "tag mismatch" in capsys.readouterr().out
