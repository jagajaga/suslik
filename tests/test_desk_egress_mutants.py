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
    ("a private address passes", '        if any(private_address(a, self.stack, self.refused()) for a in addrs):',
     "        if False:"),
    # this server's own public names (--refuse-name)
    ("the refuse list left out", "        return self.refuse + [net for nets in self._named.values() for net in nets]",
     "        return [net for nets in self._named.values() for net in nets]"),
    ("the names' addresses left out", "        return self.refuse + [net for nets in self._named.values() for net in nets]",
     "        return self.refuse"),
    ("an empty set before a name answers", "        return any(n not in self._named for n in self.refuse_names)",
     "        return False"),
    ("AAAA answers ignored", '                    nets.append(ipaddress.ip_network(a.split("%", 1)[0]))',
     '                    nets += [n for n in [ipaddress.ip_network(a.split("%", 1)[0])] if n.version == 4]'),
    ("a failed lookup forgets the set", "            if nets:\n                self._named[name] = nets",
     "            self._named[name] = nets"),
    ("connecting while refusing all", '        if self.refusing_all:\n            refuse(503, "public name not yet resolved")\n',
     ""),
    ("healthy while refusing all", 'return 0 if fresh and not Path(path).read_text().startswith("refusing all") else 1',
     "return 0 if fresh else 1"),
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
    r = run(tmp_path)
    assert r.returncode == 1 and " failed" in r.stdout, f"no test caught the mutant: {what}\n{r.stdout[-2000:]}"
