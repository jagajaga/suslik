# SPDX-License-Identifier: AGPL-3.0-only
"""Build-time patch for wabdd 0.1.7: strip + verify the AES-GCM tag of decrypted .mcrypt1 media.

An .mcrypt1 file is AES-GCM ciphertext followed by a 16-byte authentication tag. Upstream runs
`cipher.decrypt(f.read())` over BOTH, so every decrypted photo/video/voice note ends in 16 junk bytes
and its integrity is never checked. That breaks strict decoders, makes the files differ from the
originals (size and SHA-256, so wa_increments.py can't match media by hash) and makes rclone think
every object already in the bucket changed. The patch decrypts only the body and verifies the tag;
a mismatch (corrupt download) is reported, not fatal, because an exception kills wabdd's worker
thread and stalls the whole decrypt.
"""
import pathlib
import sys

OLD = "            cipher.decrypt(f.read()),\n"
NEW = "            _gcm_open(cipher, f.read(), encrypted_file),\n"
HELPER = '''

GCM_TAG_LEN = 16


def _gcm_open(cipher, blob, name):
    """mcrypt1 = AES-GCM ciphertext || 16-byte tag (patched in by patch_wabdd.py)."""
    body, tag = blob[:-GCM_TAG_LEN], blob[-GCM_TAG_LEN:]
    data = cipher.decrypt(body)
    try:
        cipher.verify(tag)
    except ValueError:
        print(f"WARNING: mcrypt1 GCM tag mismatch (corrupt download?): {name}", flush=True)
    return data
'''


def patch_source(src: str) -> str:
    assert src.count(OLD) == 1, "wabdd decrypt.py changed: re-check the mcrypt1 GCM-tag patch"
    return src.replace(OLD, NEW) + HELPER


if __name__ == "__main__":
    import wabdd.commands.decrypt as d

    p = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else d.__file__)
    p.write_text(patch_source(p.read_text()))
    print("patched", p)
