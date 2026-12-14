# SPDX-License-Identifier: AGPL-3.0-only
"""The asker page's SRI pins (the circles design, §9.1): `scripts/asker_page.py --check` fails whenever any pinned
file (the style and every script) differs from the hash index.html pins for it, or index.html or SHA256SUMS is out of
date. A browser refuses a file whose pin is stale, and the page then never starts, so this check is the guard. Each
case below changes one file in a copy of the page and expects the check to fail."""
import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PINNED = ("style.css", "lib.js", "words.js", "app.js")


def _copy(tmp_path):
    shutil.copytree(os.path.join(ROOT, "stack", "public", "asker"), tmp_path / "stack" / "public" / "asker")
    (tmp_path / "scripts").mkdir()
    shutil.copy(os.path.join(ROOT, "scripts", "asker_page.py"), tmp_path / "scripts" / "asker_page.py")
    return tmp_path


def _check(root):
    return subprocess.run([sys.executable, str(root / "scripts" / "asker_page.py"), "--check"], capture_output=True,
                          text=True)


def test_the_page_as_committed_matches_its_pins(tmp_path):
    r = _check(_copy(tmp_path))
    assert r.returncode == 0, r.stderr
    html = (tmp_path / "stack" / "public" / "asker" / "index.html").read_text(encoding="utf-8")
    for name in PINNED:                                    # every script and the style carry a pin
        assert f'src="/{name}" integrity="sha256-' in html or f'href="/{name}" integrity="sha256-' in html, name


@pytest.mark.parametrize("name", PINNED + ("sw.js",))
def test_a_changed_file_fails_the_check(tmp_path, name):
    root = _copy(tmp_path)
    path = root / "stack" / "public" / "asker" / name
    path.write_bytes(path.read_bytes() + b"\n")
    r = _check(root)
    assert r.returncode == 1 and "out of date" in r.stderr, (name, r.stderr)


def test_a_pin_edited_by_hand_fails_the_check(tmp_path):
    root = _copy(tmp_path)
    page = root / "stack" / "public" / "asker" / "index.html"
    html = page.read_text(encoding="utf-8")
    i = html.index('integrity="sha256-') + len('integrity="sha256-')
    page.write_text(html[:i] + ("A" if html[i] != "A" else "B") + html[i + 1:], encoding="utf-8")
    assert _check(root).returncode == 1


def test_the_check_itself_can_fail(tmp_path):
    """The mutant: a check that compares nothing passes a stale page, and the cases above would then fail."""
    root = _copy(tmp_path)
    script = root / "scripts" / "asker_page.py"
    src = script.read_text(encoding="utf-8")
    assert src.count("same = f.read() == data") == 1
    script.write_text(src.replace("same = f.read() == data", "same = True"), encoding="utf-8")
    lib = root / "stack" / "public" / "asker" / "lib.js"
    lib.write_bytes(lib.read_bytes() + b"\n")
    assert _check(root).returncode == 0                    # the mutant lets the stale pin through
