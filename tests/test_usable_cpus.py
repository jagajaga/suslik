# SPDX-License-Identifier: AGPL-3.0-only
"""tests/cpus.py: a test's worker pool is sized from the CPUs the job really has (cgroup quota and affinity), never
from os.cpu_count()."""
import importlib.util
from pathlib import Path

import cpus

HERE = Path(__file__).resolve().parent
CASES = [  # (cpu.max contents or None for no file, affinity, expected)
    ("max 100000\n", set(range(20)), 20),
    ("200000 100000\n", set(range(20)), 2),
    ("50000 100000\n", set(range(20)), 1),
    ("400000 100000\n", {0, 1}, 2),
    (None, set(range(6)), 6),
    (None, set(), 1),
    ("garbage\n", {0, 1, 2}, 3),
]


def holds(mod, tmp_path) -> bool:
    for i, (text, affinity, want) in enumerate(CASES):
        path = tmp_path / f"cpu.max.{i}"
        if text is not None:
            path.write_text(text, encoding="ascii")
        if mod.usable_cpus(str(path), affinity) != want:
            return False
    return in_a_hierarchy(mod, tmp_path)


def in_a_hierarchy(mod, tmp_path) -> bool:
    """The process's own cgroup, found from /proc/self/cgroup, and the tightest quota on the way up."""
    root = tmp_path / "cg"
    (root / "ci.slice" / "job-7.scope").mkdir(parents=True)
    (root / "ci.slice" / "cpu.max").write_text("400000 100000\n", encoding="ascii")
    (root / "ci.slice" / "job-7.scope" / "cpu.max").write_text("max 100000\n", encoding="ascii")
    proc = tmp_path / "self-cgroup"
    proc.write_text("0::/ci.slice/job-7.scope\n", encoding="ascii")
    return mod.usable_cpus(None, set(range(20)), str(root), str(proc)) == 4 and \
        mod.usable_cpus(None, {0, 1}, str(root), str(proc)) == 2 and \
        mod.usable_cpus(None, set(range(20)), str(root), str(tmp_path / "none")) == 20


def test_usable_cpus_takes_the_smaller_of_quota_and_affinity(tmp_path):
    assert holds(cpus, tmp_path)


def test_this_process_gets_at_least_one():
    assert 1 <= cpus.usable_cpus()


def test_it_is_never_the_hosts_cpu_count(tmp_path):
    """The mutant that returns os.cpu_count() fails the cases above."""
    src = (HERE / "cpus.py").read_text(encoding="utf-8")
    body = "    return max(1, n)\n"
    assert src.count(body) == 1
    path = tmp_path / "cpus_mutant.py"
    path.write_text(src.replace(body, "    return os.cpu_count()\n"), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("cpus_mutant", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert not holds(mod, tmp_path)
