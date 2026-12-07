# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/qr_text.py: the terminal's QR codes decode (zbar) and equal the setup page's (setup/src/qr.js)."""
import json
import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import qr_text  # noqa: E402

SAMPLES = [
    "https://abcdef-203-0-113-7.sslip.io/pair?code=ABCD2345EFGH",
    "otpauth://totp/Suslik:owner?secret=JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP&issuer=Suslik",
    "x",
    "https://" + "a" * 150 + ".example/pair?code=Z",          # a bigger version (7+: version bits)
]


def _from_render(text: str) -> list[list[bool]]:
    """The modules the terminal shows, read back from the half blocks (dark = space)."""
    rows = []
    for line in text.split("\n"):
        cells = line[2:]
        top = [c in " ▄" for c in cells]
        bottom = [c in " ▀" for c in cells]
        rows += [top, bottom]
    return rows


def _pgm(rows: list[list[bool]], scale: int = 4) -> bytes:
    h, w = len(rows), len(rows[0])
    pix = bytearray()
    for row in rows:
        line = bytearray()
        for d in row:
            line += bytes([0 if d else 255]) * scale
        pix += bytes(line) * scale
    return b"P5 %d %d 255\n" % (w * scale, h * scale) + bytes(pix)


@pytest.mark.skipif(not shutil.which("zbarimg"), reason="zbarimg is not installed")
@pytest.mark.parametrize("text", SAMPLES)
def test_the_rendered_code_decodes(tmp_path, text):
    shown = qr_text.render(qr_text.matrix(text), quiet=4)
    rows = _from_render(shown)
    rows = [r for r in rows][: len(rows)]
    img = tmp_path / "qr.pgm"
    img.write_bytes(_pgm(rows))
    out = subprocess.run(["zbarimg", "--raw", "-q", str(img)], capture_output=True, text=True)
    assert out.stdout.strip() == text


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
@pytest.mark.parametrize("text", SAMPLES)
def test_the_same_symbol_as_the_setup_page(text):
    js = ("import { qrMatrix } from %s; process.stdout.write(JSON.stringify(qrMatrix(%s)));"
          % (json.dumps(os.path.join(ROOT, "setup", "src", "qr.js")), json.dumps(text)))
    out = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == qr_text.matrix(text)


def test_rendering_keeps_every_module_and_the_quiet_zone():
    m = qr_text.matrix("hello")
    rows = _from_render(qr_text.render(m, quiet=2))
    size = len(m)
    assert all(not d for d in rows[0]) and all(not d for d in rows[1])           # light quiet zone on top
    assert [r[2:2 + size] for r in rows[2:2 + size]] == m


def test_too_long_is_refused():
    with pytest.raises(qr_text.TooLong):
        qr_text.matrix("x" * 400)


def test_reed_solomon_known_vector():
    # ISO/IEC 18004 annex I: "01234567" at 1-M
    data = [0x10, 0x20, 0x0C, 0x56, 0x61, 0x80, 0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11]
    assert qr_text.rs_ecc(data, 10) == [0xA5, 0x24, 0xD4, 0xC1, 0xED, 0x36, 0xC7, 0x87, 0x2C, 0x55]
