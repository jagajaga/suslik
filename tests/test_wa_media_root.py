# SPDX-License-Identifier: AGPL-3.0-only
"""media_root.sh: pick the folder with readable WhatsApp media (decrypted tree first, never .mcrypt1)."""
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]
LIB = ROOT / "whatsapp-importer" / "media_root.sh"


def media_root(out) -> str:
    r = subprocess.run(["bash", "-c", f'. "{LIB}"; media_root "$1"', "_", str(out)],
                       capture_output=True, text=True, check=True)
    return r.stdout.strip()


def _touch(p: pathlib.Path) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x")


def test_prefers_decrypted_tree_over_mcrypt1_folder(tmp_path):
    out = tmp_path / "79005550101"
    _touch(out / "Media" / "ABC.mcrypt1")
    _touch(out / "Media" / "ABC.mcrypt1-metadata")
    _touch(tmp_path / "79005550101-decrypted" / "Media" / "WhatsApp Images" / "IMG-1.jpg")
    assert media_root(out) == f"{out}-decrypted"


def test_decrypted_tree_wins_when_both_are_readable(tmp_path):
    out = tmp_path / "n"
    _touch(out / "Media" / "stray.jpg")
    _touch(tmp_path / "n-decrypted" / "Media" / "a.jpg")
    assert media_root(out) == f"{out}-decrypted"


def test_trailing_slash_is_ignored(tmp_path):
    out = tmp_path / "n"
    _touch(tmp_path / "n-decrypted" / "Media" / "a.jpg")
    assert media_root(f"{out}/") == f"{out}-decrypted"


def test_plaintext_backup_without_decrypted_tree_uses_backup_dir(tmp_path):
    out = tmp_path / "33600000001"
    _touch(out / "Media" / "WhatsApp Voice Notes" / "PTT-1.opus")
    assert media_root(out) == str(out)


def test_empty_decrypted_tree_falls_back_to_plaintext(tmp_path):
    out = tmp_path / "n"
    (tmp_path / "n-decrypted" / "Media").mkdir(parents=True)
    _touch(out / "Media" / "a.jpg")
    assert media_root(out) == str(out)


def test_only_mcrypt1_files_means_no_media(tmp_path):
    out = tmp_path / "n"
    _touch(out / "Media" / "ABC.mcrypt1")
    _touch(out / "Media" / "ABC.mcrypt1-metadata")
    assert media_root(out) == ""


def test_no_media_at_all(tmp_path):
    assert media_root(tmp_path / "n") == ""
