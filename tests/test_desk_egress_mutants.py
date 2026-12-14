# SPDX-License-Identifier: AGPL-3.0-only
"""Every guard of desk-egress's static mode can fail: each mutant breaks one rule in a copy of stack/cxegress/proxy.py,
and tests/test_desk_egress.py must then fail."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TESTS = "test_desk_egress.py"

MUTANTS = [
    ("a bearer opens any client", "        if not sep or want is None or not hmac.compare_digest(bearer.encode(), want.encode()):",
     "        if not sep or want is None:"),
    ("any host for every client", "        return grant.domains == [ANY_PUBLIC_HOST] or host_allowed(host, grant.domains)",
     "        return True"),
    ("a client named run", ' or name == "run" or not TOKEN_RE', " or not TOKEN_RE"),
    ("two clients share a bearer", "            if bearer in self._bearers.values():", "            if False:"),
    ("the control socket reaches static clients", 'answered as for a token this proxy does not know."""\n        return {"error": "unknown token"}',
     'answered as for a token this proxy does not know."""\n        return Proxy.command(self, line)'),
    ("no per-client tunnel cap", "        if grant.active >= grant.max_tunnels:", "        if False:"),
    ("a private address passes", '        if any(private_address(a, self.stack, self.refuse) for a in addrs):',
     "        if False:"),
    ("`*` with other hosts", '        if ANY_PUBLIC_HOST in hs and hs != [ANY_PUBLIC_HOST]:', "        if False:"),
]


def tree(tmp_path):
    (tmp_path / "stack" / "cxegress").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    for d in ("connectors", "selfadmin"):
        os.symlink(ROOT / d, tmp_path / d)
    shutil.copy(ROOT / "stack" / "cxegress" / "proxy.py", tmp_path / "stack" / "cxegress" / "proxy.py")
    shutil.copy(ROOT / "tests" / TESTS, tmp_path / "tests" / TESTS)


def run(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "--rootdir",
                           str(tmp_path), "-c", os.devnull, str(tmp_path / "tests" / TESTS)], cwd=tmp_path,
                          env={**env, "PYTHONDONTWRITEBYTECODE": "1"}, capture_output=True, text=True, timeout=300)


def test_the_unbroken_copy_passes(tmp_path):
    tree(tmp_path)
    r = run(tmp_path)
    assert r.returncode == 0, r.stdout[-3000:]


@pytest.mark.parametrize("what, text, repl", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_mutant_is_caught(tmp_path, what, text, repl):
    tree(tmp_path)
    path = tmp_path / "stack" / "cxegress" / "proxy.py"
    src = path.read_text(encoding="utf-8")
    assert src.count(text) == 1, f"the mutant's text is in proxy.py once: {text!r}"
    path.write_text(src.replace(text, repl), encoding="utf-8")
    assert run(tmp_path).returncode != 0, f"no test caught the mutant: {what}"
