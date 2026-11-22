#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Hold all Java (java.slice: Neo4j and the backup's Neo4j containers) to 2/3 of what the rest of
the host leaves free, re-measured every few seconds.

  memory  MemoryHigh = 2/3 x (MemAvailable + what Java already holds). Above it the kernel
          reclaims and throttles Java; it never kills it. java.slice's static MemoryMax stays
          the hard ceiling.
  cpu     CPUQuota   = 2/3 x (cores - what everything except Java is using), smoothed.

Floors (MIN_CPU_CORES, MIN_MEM) keep Neo4j answering instead of stalling outright when the host
is saturated. Runs as root from /usr/local/sbin (deploy/host/java-governor.service).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

SLICE = "java.slice"
CGROUP = Path("/sys/fs/cgroup") / SLICE
STATUS = Path("/run/java-governor.json")
SHARE = 2 / 3
INTERVAL_S = 10
SMOOTHING = 0.3                 # weight of the newest CPU sample
MIN_CPU_CORES = 1.0
MIN_MEM = 1 << 30
CHANGE = 0.05                   # only re-apply when a limit moves by more than this fraction
REFRESH_S = 300                 # ...or this long has passed


def memory_high(mem_available: int, java_mem: int) -> int:
    """2/3 of the memory Java could have: what is free now plus what it already holds."""
    return max(MIN_MEM, int(SHARE * (mem_available + java_mem)))


def cpu_quota(cores: int, host_busy_cores: float, java_cores: float) -> float:
    """2/3 of the cores the rest of the host leaves idle, in cores."""
    others = max(0.0, host_busy_cores - java_cores)
    return max(MIN_CPU_CORES, SHARE * max(0.0, cores - others))


def moved(old: float | None, new: float) -> bool:
    return old is None or abs(new - old) > CHANGE * max(old, 1)


def meminfo() -> dict[str, int]:
    out = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k, v = line.split(":", 1)
        out[k] = int(v.split()[0]) * 1024
    return out


def host_cpu() -> tuple[int, int]:
    """(busy, total) jiffies across all cpus."""
    f = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
    idle = f[3] + f[4]
    return sum(f) - idle, sum(f)


def java_mem() -> int:
    try:
        return int((CGROUP / "memory.current").read_text())
    except (OSError, ValueError):
        return 0


def java_usage_usec() -> int:
    try:
        for line in (CGROUP / "cpu.stat").read_text().splitlines():
            if line.startswith("usage_usec"):
                return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return 0


def apply(cpu: float, mem: int) -> None:
    subprocess.run(["systemctl", "set-property", "--runtime", SLICE,
                    f"CPUQuota={round(cpu * 100)}%", f"MemoryHigh={mem}"], check=True)


def main() -> int:
    cores = os.cpu_count() or 1
    subprocess.run(["systemctl", "start", SLICE], check=False)
    busy0, total0 = host_cpu()
    java0, t0 = java_usage_usec(), time.monotonic()
    free_cores = None
    applied: tuple[float, int] | None = None
    applied_at = 0.0
    while True:
        time.sleep(INTERVAL_S)
        busy1, total1 = host_cpu()
        java1, t1 = java_usage_usec(), time.monotonic()
        if total1 > total0 and t1 > t0:
            host_busy = cores * (busy1 - busy0) / (total1 - total0)
            java_cores = max(0.0, (java1 - java0) / ((t1 - t0) * 1e6))
            sample = cpu_quota(cores, host_busy, java_cores)
            free_cores = sample if free_cores is None else SMOOTHING * sample + (1 - SMOOTHING) * free_cores
        busy0, total0, java0, t0 = busy1, total1, java1, t1
        if free_cores is None:
            continue
        m = meminfo()
        cpu, mem = round(free_cores, 2), memory_high(m["MemAvailable"], java_mem())
        now = time.monotonic()
        if applied is None or moved(applied[0], cpu) or moved(applied[1], mem) or now - applied_at > REFRESH_S:
            try:
                apply(cpu, mem)
                applied, applied_at = (cpu, mem), now
            except subprocess.CalledProcessError as e:
                print(f"set-property failed: {e}", file=sys.stderr, flush=True)
        STATUS.write_text(json.dumps({"at": time.time(), "cpu_cores": cpu, "memory_high": mem,
                                      "java_mem": java_mem(), "mem_available": m["MemAvailable"]}))


if __name__ == "__main__":
    sys.exit(main())
