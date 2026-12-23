# SPDX-License-Identifier: AGPL-3.0-only
"""The territory names the day signer reads a found trip's country and city by (territories.json, CLDR through
Babel, make_territories.py)."""
import os
import subprocess
import sys

import render as R

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_svalbard_and_jan_mayen_are_named_as_norway_in_every_language():
    sys.path.insert(0, os.path.join(ROOT, "frontdesk"))
    import make_territories as MT
    assert MT.REPORTED_UNDER == {"SJ": "NO"}
    for lang in R.languages():
        assert R._territories()[lang]["SJ"] == R._territories()[lang]["NO"], lang


def test_the_names_are_what_babel_makes():
    r = subprocess.run([sys.executable, os.path.join(ROOT, "frontdesk", "make_territories.py"), "--check"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
