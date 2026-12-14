# SPDX-License-Identifier: AGPL-3.0-only
"""How many CPUs this process may really use, for sizing a test's worker pool: the smaller of its CPU affinity and the
tightest CPU quota of its cgroup and the cgroups above it (cgroup v2 `cpu.max`: "<quota> <period>", or "max <period>"
for none), rounded down, at least 1. Never os.cpu_count(): on a shared CI box that is every core of the host, whatever
share the job has."""
from __future__ import annotations

import os

CGROUP_ROOT = "/sys/fs/cgroup"
SELF_CGROUP = "/proc/self/cgroup"


def quota_cpus(text: str | None) -> int | None:
    """The CPUs a cgroup v2 `cpu.max` allows, rounded down and at least 1; None for no quota or an unreadable value."""
    parts = (text or "").split()
    if len(parts) != 2 or parts[0] == "max":
        return None
    try:
        quota, period = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    return max(1, quota // period) if quota > 0 and period > 0 else None


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="ascii") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def cpu_max_files(root: str = CGROUP_ROOT, self_cgroup: str = SELF_CGROUP) -> list[str]:
    """`cpu.max` of this process's cgroup v2 and of every cgroup above it ("0::/a/b" in /proc/self/cgroup)."""
    line = next((x for x in (_read(self_cgroup) or "").splitlines() if x.startswith("0::")), "0::/")
    parts = [p for p in line[3:].strip().split("/") if p]
    return [os.path.join(root, *parts[:i], "cpu.max") for i in range(len(parts), -1, -1)]


def usable_cpus(cpu_max: str | None = None, affinity=None, root: str = CGROUP_ROOT,
                self_cgroup: str = SELF_CGROUP) -> int:
    """min(affinity, the tightest quota), at least 1. `cpu_max` names one file to read instead of the hierarchy;
    `affinity` is a set of CPUs (default: this process's)."""
    if affinity is None:
        affinity = os.sched_getaffinity(0) if hasattr(os, "sched_getaffinity") else {0}
    files = [cpu_max] if cpu_max else cpu_max_files(root, self_cgroup)
    quotas = [q for q in (quota_cpus(_read(f)) for f in files) if q is not None]
    n = min([len(affinity), *quotas])
    return max(1, n)
