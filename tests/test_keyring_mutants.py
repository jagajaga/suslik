# SPDX-License-Identifier: AGPL-3.0-only
"""Every guarantee of circles phase 5 can fail (docs/CIRCLES.md §11, §12b): each mutant breaks one rule in a copy of
keyring/, graph-tools/profiles.py or graph-tools/contour_seal.py, and the tests that hold that rule must then fail.
The copy keeps the repository's layout (the tests find the front desk's modules, the gateway's task profiles and the
token vector by their paths), so only the mutated file differs."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# (what breaks, file, text, replacement, the test file that must fail)
MUTANTS = [
    # the keyring
    ("a wrap-only grant opens", "keyring/krstore.py", "if c not in held or (unwrap and not held[c]):", "if c not in held:",
     "test_keyring.py"),
    ("host grants count after the genesis", "keyring/krstore.py", 'src = "chain" if self.genesis else "host"', 'src = "host"',
     "test_keyring.py"),
    ("any contour gets a key", "keyring/krstore.py", "if sep is None or not set(cs) <= sep:", "if False:", "test_keyring.py"),
    ("an envelope opens for another item", "keyring/krstore.py", "if env.ref != _check_ref(ref):", "if False:",
     "test_keyring.py"),
    ("a retired key stays on disk", "keyring/krstore.py", '"UPDATE kek SET sealed = NULL, retired_at = ?', '"UPDATE kek SET retired_at = ?',
     "test_keyring.py"),
    ("a re-wrap keeps the old generations", "keyring/krstore.py", "layers = tuple((c, self.current_gen(c)) for c, _ in env.layers)",
     "layers = env.layers", "test_contour_seal.py"),
    ("an escrow from another keyring is taken", "keyring/krstore.py",
     "            if bad:\n                raise KeyringError(422", "            if False:\n                raise KeyringError(422",
     "test_keyring.py"),
    ("any caller acts for a profile", "keyring/krserver.py", "if caller not in self.relays:", "if False:", "test_keyring.py"),
    ("an expired profile token counts", "keyring/krprofile.py", 'if not isinstance(p.get("exp"), int) or p["exp"] < now_ms:',
     'if not isinstance(p.get("exp"), int):', "test_keyring.py"),
    ("a grant's unwrap is truthy, not true", "keyring/krchain.py", 'held[(p, c)] = body.get("unwrap") is True',
     'held[(p, c)] = bool(body.get("unwrap"))', "test_keyring.py"),
    ("a chain that does not verify keeps the old grants", "keyring/krchain.py",
     '        log(f"keyring: no grants count: {e}")\n        kr.replace_chain_grants([])', '        log(f"keyring: no grants count: {e}")',
     "test_keyring.py"),
    ("missing marks count", "keyring/krchain.py", 'if any(v != "ok" for v in marks.values()):', "if False:", "test_keyring.py"),
    ("only the first recovery code restores", "keyring/krcli.py", "        names += [", "        _ = [", "test_keyring.py"),
    ("only a replaced code's blob is read", "keyring/krcli.py", "names, out, bad = [first], [], []", "names, out, bad = [], [], []",
     "test_keyring.py"),
    ("a blob that cannot be read is passed over in silence", "keyring/krcli.py", "            bad.append(name)\n", "",
     "test_keyring.py"),
    ("the escrow keeps another master key", "keyring/krcli.py", "!= (rp, fingerprint(kr.master())):", "!= (rp, cur.get(\"fp\")):",
     "test_keyring.py"),
    ("an escrow that is still needed is replaced", "keyring/krcli.py", "    kr.check_master()\n", "", "test_keyring.py"),
    ("a key is made under any master key", "keyring/krstore.py", "        self.check_master(every=False)\n", "", "test_keyring.py"),
    ("a wrong master key beside its own escrow is not said", "keyring/krserver.py",
     "        kr.check_master()\n", "", "test_keyring.py"),
    ("a wrong master key is said only once the recovery key is known", "keyring/krserver.py",
     "        kr.check_master()\n        pub = krcli.recovery_public(kr, state)\n        if pub is None:\n"
     '            kr.escrow_problem = ""\n            return\n',
     "        pub = krcli.recovery_public(kr, state)\n        if pub is None:\n"
     '            kr.escrow_problem = ""\n            return\n        kr.check_master()\n', "test_keyring.py"),
    ("a running keyring does not see that keyring.db was replaced", "keyring/krstore.py",
     "if _file_id(path) != self._db_id:", "if False:", "test_keyring.py"),
    ("one damaged key is another master key", "keyring/krstore.py", "            if total and len(bad) == total:", "            if bad:",
     "test_keyring.py"),
    ("a kept escrow is not tried", "keyring/krcli.py", "for path in [escrow_path(), *kept_escrows()]:",
     "for path in [escrow_path()]:", "test_keyring.py"),
    ("the escrow follows a key that opens nothing", "keyring/krstore.py",
     "                    bad, total = self._unopened(db, self.master())", "                    bad, total = [], 1", "test_keyring.py"),
    ("a running keyring trusts the master key it started with", "keyring/krstore.py",
     "if self._read_master() != self.master():", "if False:", "test_keyring.py"),
    ("a replaced escrow is not kept", "keyring/krcli.py", '    if old and cur.get("fp") != fingerprint(kr.master()):', "    if False:",
     "test_keyring.py"),
    ("a damaged escrow stops the keyring", "keyring/krcli.py", "return raw, d if isinstance(d, dict) else {}", "return raw, d",
     "test_keyring.py"),
    ("the other code is refused without a reason", "keyring/krcli.py", "            another = True\n", "            pass\n",
     "test_keyring.py"),
    # the re-lock after a change of the recovery code
    ("a new recovery code re-locks nothing", "keyring/krcli.py", "    if base and base != rp:", "    if False:",
     "test_keyring.py"),
    ("a re-lock keeps every contour's key", "keyring/krstore.py",
     'for (contour,) in self.db.execute("SELECT contour FROM current ORDER BY contour").fetchall():',
     "for (contour,) in []:", "test_keyring.py"),
    ("a re-lock seals the keys again under the old master key", "keyring/krstore.py",
     "(nonce + AESGCM(new_key).encrypt(nonce, kek, aad), contour, gen))",
     "(nonce + AESGCM(old_key).encrypt(nonce, kek, aad), contour, gen))", "test_keyring.py"),
    ("a re-wrap keeps the data key", "keyring/krstore.py",
     "        dek = secrets.token_bytes(32)\n        new = _wrap(", "        new = _wrap(", "test_keyring.py"),
    ("the generations a re-lock replaced are never retired", "keyring/krstore.py",
     "                        self.retire(contour, int(gen))", "                        pass", "test_keyring.py"),
    ("a status from before the re-lock retires keys", "keyring/krstore.py",
     "or int(updated) <= int(at):", "or False:", "test_keyring.py"),
    ("the next master key's escrow is not kept before the commit", "keyring/krcli.py",
     "before_commit=lambda key: keep_copy(kr.escrow(pub, key=key))", "before_commit=None", "test_keyring.py"),
    ("a start drops a re-lock that committed", "keyring/krstore.py",
     'if self._meta("master_fp") == fingerprint(nxt) and not bad:', "if False:", "test_keyring.py"),
    ("the old master key's escrows stay after a re-lock", "keyring/krcli.py",
     "    if drop_fp:\n        drop_escrows(os.path.dirname(path), drop_fp)\n", "", "test_keyring.py"),
    ("a pass leaves envelopes under an old generation", "graph-tools/contour_seal.py",
     "        self._rewrap_stale(store, stats)\n", "", "test_contour_seal.py"),
    ("a running keyring keeps its master key after a re-lock by hand", "keyring/krstore.py",
     "            self._follow_relock()\n            if self._read_master()", "            if self._read_master()",
     "test_keyring.py"),
    ("an open keeps the running keyring's master key after a re-lock by hand", "keyring/krstore.py",
     "            if self._follow_relock():", "            if False:", "test_keyring.py"),
    ("a code changed before re-locking existed is never re-locked", "keyring/krcli.py",
     'base = "before re-locking"', "pass", "test_keyring.py"),
    # graph-tools's task profiles
    ("unsorted facts reach a restricted task", "graph-tools/profiles.py",
     "return sorted_ and bool(contours) and contours <= profile.allowed", "return bool(contours) and contours <= profile.allowed",
     "test_graph_tools_profiles.py"),
    ("uncited text reaches a restricted task", "graph-tools/profiles.py",
     'elif profile.full or not line.strip() or line.lstrip().startswith("#"):', "else:", "test_task_profiles_injection.py"),
    ("sealed facts are served from the graph", "graph-tools/profiles.py",
     "        if p in self.sealed_prefixes():\n            return False\n", "", "test_task_profiles_injection.py"),
    ("a token for another tool counts", "graph-tools/profiles.py", 'if p is None or p.get("tool") != tool:', "if p is None:",
     "test_graph_tools_profiles.py"),
    ("an unclaimed call gets everything", "graph-tools/profiles.py",
     '                    print(f"profiles: refused {name}: {e}", file=sys.stderr)\n'
     '                    return {"ok": False, "error": REFUSAL} if returns_dict else REFUSAL',
     "                    prof = FULL", "test_task_profiles_injection.py"),
    ("raw tools answer a restricted task", "graph-tools/profiles.py", "if mode == DENY and not prof.full:", "if False:",
     "test_task_profiles_injection.py"),
    ("verify tells which withheld facts exist", "graph-tools/profiles.py",
     "            if mode == VERIFY:\n                return filter_verify(out, prof, view)\n", "", "test_task_profiles_injection.py"),
    ("any 'sealed' marker passes", "graph-tools/profiles.py", "if all(r == SEALED or view.allowed(r, profile) for r in refs):",
     'if all(r.startswith("sealed") or view.allowed(r, profile) for r in refs):', "test_graph_tools_profiles.py"),
    # contour-seal
    ("the read-only copy is deleted from", "graph-tools/contour_seal.py", "if delete and read_only_copy():", "if False:",
     "test_contour_seal.py"),
    ("a failed check still deletes", "graph-tools/contour_seal.py", 'if stats["checked"] != stats["sealed"]:', "if False:",
     "test_contour_seal.py"),
    ("a fact ignores its conversation's contours", "graph-tools/contour_seal.py",
     '                cs |= own.get(("episode", u), frozenset())', "                pass", "test_contour_seal.py"),
    ("an unsure separate label is not sealed", "graph-tools/contour_seal.py", "own = {k: C.own(r, defs).contours for k, r in rows.items()}",
     "own = {k: (C.own(r, defs).contours if not C.own(r, defs).unsure else frozenset()) for k, r in rows.items()}",
     "test_contour_seal.py"),
]

COPY = ["keyring", "graph-tools", "frontdesk", "config", "suslik/src", "suslik/test/fixtures", "tests/fixtures"]
TESTS = ["conftest.py", "frontdesk_kit.py", "frontdesk_core_kit.py"]


def run_copy(tmp_path, tests, mutate=None):
    (tmp_path / "tests").mkdir(parents=True, exist_ok=True)
    for d in COPY:
        shutil.copytree(ROOT / d, tmp_path / d, ignore=shutil.ignore_patterns("__pycache__", "node_modules", "*.pyc"))
    for t in TESTS + [tests]:
        shutil.copy(ROOT / "tests" / t, tmp_path / "tests" / t)
    shutil.copy(ROOT / "pytest.ini", tmp_path / "pytest.ini")
    if mutate:
        mutate(tmp_path)
    # the copy runs only its own file: never the outer run's selection or shard (PYTEST_ADDOPTS, PYTEST_SHARD)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", str(tmp_path / "tests" / tests)],
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300)


@pytest.mark.parametrize("tests", sorted({m[4] for m in MUTANTS}))
def test_the_unbroken_copy_passes(tmp_path, tests):
    """The harness itself: the same copy without a mutant passes, so a failing mutant run means the mutant."""
    unbroken_copy_runs(tmp_path, tests)


@pytest.mark.parametrize("what, file, text, repl, tests", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_mutant_is_caught(tmp_path, what, file, text, repl, tests):
    def mutate(root):
        p = root / file
        src = p.read_text(encoding="utf-8")
        assert src.count(text) == 1, f"the mutant's text is in {file} once: {text!r}"
        p.write_text(src.replace(text, repl), encoding="utf-8")
    r = run_copy(tmp_path / "mutant", tests, mutate)
    # 1: a test failed. Not 5 (nothing collected) or an error of the harness, which would catch nothing
    if r.returncode == 1 and " failed" in r.stdout:
        return
    unbroken_copy_runs(tmp_path / "unbroken", tests)
    raise AssertionError(f"no test caught the mutant: {what}\n{r.stdout[-2000:]}")


def unbroken_copy_runs(tmp_path, tests):
    """A mutant that seems to survive: first the same copy without it, which must pass at least one test. When it
    does not, the harness is broken (the copy's pytest stops before its tests, or every test skips), and every
    mutant of the file would read as a survivor: say that instead."""
    r = run_copy(tmp_path, tests)
    assert r.returncode == 0 and " passed" in r.stdout, (
        f"the unbroken copy of {tests} does not pass (exit {r.returncode}), so no mutant of it can be judged: fix the "
        f"harness first\n{r.stdout[-1500:]}\n{r.stderr[-1500:]}")
