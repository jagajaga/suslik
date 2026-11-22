# SPDX-License-Identifier: AGPL-3.0-only
"""The pay button is found even when the page adds the amount to its label (2026-11-14: the bot was told
"Pay now", the Analogue checkout said "Pay now $285.98", and the payment failed)."""
import json
import os
import sys
import re
import shutil
import subprocess

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from selfadmin import cdpfill  # noqa: E402

CASES = [
    ("Pay now $285.98", "Pay now", True),
    ("Pay now", "Pay now", True),
    ("PAY NOW  $285.98", "pay now", True),
    ("Pay €79,00", "Pay", True),
    ("Pay 79.00 EUR", "Pay", True),
    ("Оплатить 1 200 ₽", "Оплатить", True),
    ("Pay now $285.98", "Pay now $285.98", True),
    ("Pay later", "Pay now", False),
    ("Pay with PayPal", "Pay", False),
    ("Pay now $285.98", "Pay", False),
    ("$285.98", "Pay now", False),
]


def helpers() -> str:
    src = cdpfill.PAYHELP
    keep = [l for l in src.splitlines() if re.match(r"const (norm|noMoney|sameButton) =", l)]
    assert len(keep) == 3, keep
    return "\n".join(keep)


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_a_pay_button_matches_with_or_without_its_amount():
    js = helpers() + "\nconst cases = " + json.dumps(CASES) + ";\n" \
        "console.log(JSON.stringify(cases.map(([h, w]) => sameButton(h, w))));"
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [c[2] for c in CASES]
