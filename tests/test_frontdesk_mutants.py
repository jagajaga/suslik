# SPDX-License-Identifier: AGPL-3.0-only
"""Every check of the front desk's trust root can fail: each mutant breaks one rule in a copy of frontdesk/, and the
tests that hold that rule must then fail (docs/CIRCLES.md §16.1, §16.3)."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FD = ROOT / "frontdesk"

# (what breaks, file, text, replacement, the test file that must fail)
MUTANTS = [
    ("a record's signature is not checked", "chains.py",
     "            if not P.verify_leaf(env, r[\"leaf\"], r[\"index\"], r[\"path\"], r[\"sig\"], signer.pub):",
     "            if False:", "test_frontdesk_chains.py"),
    ("a stashed signature of a revoked key passes", "chains.py",
     "            if signer.revoked_at is not None and signer.revoked_at <= acked:",
     "            if False:", "test_frontdesk_chains.py"),
    ("a key valid anywhere passes", "chains.py",
     "            if signer is None or not st.key_valid(env[\"key\"], ap, narrowing):", "            if signer is None:",
     "test_frontdesk_chains.py"),
    ("a counter is reused", "chains.py", "            if seen.get(env[\"ctr\"], c) != c:", "            if False:",
     "test_frontdesk_chains.py"),
    ("a stale change applies", "chains.py", "            if leaf[\"base_version\"] != st.versions.get(vk, 0):",
     "            if False:", "test_frontdesk_chains.py"),
    ("a component key differs from its own", "chains.py", "        if pub_of(name) != pub:", "        if False:",
     "test_frontdesk_chains.py"),
    ("a chain behind a mark passes", "chains.py", "            if st.seq(chain) < seq:", "            if False:",
     "test_frontdesk_chains.py"),
    ("a rewritten chain passes its mark", "chains.py", "            if here != head:", "            if False:",
     "test_frontdesk_chains.py"),
    ("records need not follow each other", "chains.py", "            if r[\"prev\"] != st.heads[chain]:",
     "            if False:", "test_frontdesk_chains.py"),
    ("a device revokes the recovery approver", "chains.py", "        if x.kind == \"recovery\":",
     "        if False:", "test_frontdesk_chains.py"),
    ("a rotation takes effect at once", "chains.py",
     "\"effective_ms\": at + RECOVERY_DELAY_MS", "\"effective_ms\": at",
     "test_frontdesk_chains.py"),
    ("the Merkle path ignores the index", "proto.py", "        h = _inner(s, h) if index & 1 else _inner(h, s)",
     "        h = _inner(h, s)", "test_frontdesk_proto.py"),
    ("the commitment leaves out ts", "proto.py",
     "    c[\"heads\"] = {k: v for k, v in env[\"heads\"].items() if k != \"approvers\"}",
     "    c[\"heads\"] = {k: v for k, v in env[\"heads\"].items() if k != \"approvers\"}\n    c.pop(\"ts\")",
     "test_frontdesk_proto.py"),
    ("one label for every op", "proto.py", "    return LABEL_DECIDE if op in DECIDE_OPS else LABEL_CHANGE",
     "    return LABEL_CHANGE", "test_frontdesk_proto.py"),
    ("padding is a constant", "proto.py", "[os.urandom(32) for _ in range(width - n)]", "[bytes(32)] * (width - n)",
     "test_frontdesk_proto.py"),
    ("an old acceptance passes a restore", "chains.py", "        if rec.op != \"heads.accept\" or rec.env[\"ts\"] <= at_ms:",
     "        if rec.op != \"heads.accept\":", "test_frontdesk_chains.py"),
    ("a heads.accept vouches for heads anywhere in the chains", "chains.py",
     "        return _names_its_heads(st, rec, chains)",
     "        return all(isinstance((rec.body.get(\"heads\") or {}).get(c), str) and rec.body[\"heads\"][c] in "
     "st.positions[c] for c in chains)", "test_frontdesk_chains.py"),
    ("a heads.accept names an old release head", "chains.py", "            if h != rec.prev:", "            if False:",
     "test_frontdesk_chains.py"),
    ("a heads.accept names an old head on another chain", "chains.py",
     "            if seen is None or seen < rec.seq:", "            if False:", "test_frontdesk_chains.py"),
    ("a record signed just before a heads.accept counts as after it", "chains.py",
     "            if seen is None or seen < rec.seq:", "            if seen is None or seen < rec.seq - 1:",
     "test_frontdesk_chains.py"),
    ("a record signed against a heads.accept counts as before it", "chains.py",
     "            if seen is None or seen < rec.seq:", "            if seen is None or seen <= rec.seq:",
     "test_frontdesk_chains.py"),
    ("a record signed against a release head never had counts", "chains.py",
     "            if seen is None or seen < rec.seq:", "            if seen is not None and seen < rec.seq:",
     "test_frontdesk_chains.py"),
    ("a heads.accept's seqs are not read", "chains.py", "                or seqs[c] != st.positions[c][h]:",
     "                or False:", "test_frontdesk_chains.py"),
    ("a missing mark is fine", "chains.py", "            out[chain] = \"ok\" if accepted else \"missing\"",
     "            out[chain] = \"ok\"", "test_frontdesk_chains.py"),
]


def copy_tree(tmp_path):
    for f in ("proto.py", "chains.py", "make_vectors.py"):
        shutil.copy(FD / f, tmp_path / f)
    shutil.copytree(FD / "vectors", tmp_path / "frontdesk" / "vectors")
    shutil.copy(FD / "make_vectors.py", tmp_path / "frontdesk" / "make_vectors.py")
    shutil.copy(ROOT / "tests" / "frontdesk_kit.py", tmp_path / "frontdesk_kit.py")
    os.makedirs(tmp_path / "tests", exist_ok=True)


def run_copy(tmp_path, tests):
    # the test files find vectors at <root>/frontdesk/vectors with <root> = their parent's parent
    shutil.copy(ROOT / "tests" / tests, tmp_path / "tests" / tests)
    shutil.copy(tmp_path / "frontdesk_kit.py", tmp_path / "tests" / "frontdesk_kit.py")
    for f in ("proto.py", "chains.py"):
        shutil.copy(tmp_path / f, tmp_path / "frontdesk" / f)
    # the copy runs only its own file: never the outer run's selection or shard (PYTEST_ADDOPTS, PYTEST_SHARD)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.update({"PYTHONPATH": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"})
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "--rootdir",
                           str(tmp_path), "-c", os.devnull, str(tmp_path / "tests" / tests)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=300)


@pytest.mark.parametrize("tests", ["test_frontdesk_proto.py", "test_frontdesk_chains.py"])
def test_the_unbroken_copy_passes(tmp_path, tests):
    copy_tree(tmp_path)
    r = run_copy(tmp_path, tests)
    assert r.returncode == 0, r.stdout[-2000:]


@pytest.mark.parametrize("what, file, text, repl, tests", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_mutant_is_caught(tmp_path, what, file, text, repl, tests):
    copy_tree(tmp_path)
    src = (tmp_path / file).read_text(encoding="utf-8")
    assert src.count(text) == 1, f"the mutant's text is in {file} once: {text!r}"
    (tmp_path / file).write_text(src.replace(text, repl), encoding="utf-8")
    r = run_copy(tmp_path, tests)
    assert r.returncode != 0, f"no test caught the mutant: {what}\n{r.stdout[-2000:]}"
