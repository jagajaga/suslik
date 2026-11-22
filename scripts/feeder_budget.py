#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""A daily cost cap shared by several feeder lanes running at once (whatsapp-graph-incremental.sh).

One lane alone could pass `--max-cost <what is left>` to each pass. Three lanes doing that at once would each
spend "what is left", up to three times the cap. So a lane RESERVES its pass's budget first, under a lock, and
SETTLES it after the pass with what the pass reported spending:

    feeder_budget.py reserve --ledger F --window ID --cap USD --want USD   prints the USD granted (0 = cap reached)
    feeder_budget.py settle  --ledger F --window ID --reserved USD --spent USD

Spent plus reserved never exceeds the cap, whatever the lanes do at once. A pass that died without reporting
its cost settles at its full reservation (counted as spent). The ledger belongs to one window (the run's
start date, so "daily" keeps meaning "per daily run"); a new window starts from zero.
Ledger: {"window": ID, "spent": USD, "reserved": USD}. Stdlib only.
"""
import argparse
import fcntl
import json
import os
import sys
from pathlib import Path


def _load(path, window):
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    if not isinstance(d, dict) or d.get("window") != window:
        d = {"window": window, "spent": 0.0, "reserved": 0.0}
    d["spent"] = float(d.get("spent") or 0)
    d["reserved"] = max(0.0, float(d.get("reserved") or 0))
    return d


def _save(path, d):
    p = Path(path)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(d), encoding="utf-8")
    tmp.replace(p)


class _Locked:
    def __init__(self, path):
        self.path = Path(str(path) + ".lock")

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o664)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        os.close(self.fd)


def reserve(path, window, cap, want, min_grant=0.02):
    """Grant up to `want` USD of what the cap leaves (spent + reserved); 0 when less than `min_grant` is left."""
    with _Locked(path):
        d = _load(path, window)
        left = round(cap - d["spent"] - d["reserved"], 4)
        grant = round(min(want, left), 4)
        if grant < min_grant:
            return 0.0
        d["reserved"] = round(d["reserved"] + grant, 4)
        _save(path, d)
        return grant


def settle(path, window, reserved, spent):
    """Release a reservation and book what the pass spent (None = unknown: book the whole reservation)."""
    with _Locked(path):
        d = _load(path, window)
        d["reserved"] = round(max(0.0, d["reserved"] - reserved), 4)
        d["spent"] = round(d["spent"] + (reserved if spent is None else spent), 4)
        _save(path, d)
        return d


def main(argv=None):
    p = argparse.ArgumentParser(prog="feeder_budget")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("reserve")
    s = sub.add_parser("settle")
    for a in (r, s):
        a.add_argument("--ledger", required=True)
        a.add_argument("--window", required=True)
    r.add_argument("--cap", type=float, required=True)
    r.add_argument("--want", type=float, required=True)
    s.add_argument("--reserved", type=float, required=True)
    s.add_argument("--spent", default="", help="USD the pass reported; empty = unknown (books the reservation)")
    a = p.parse_args(argv)
    if a.cmd == "reserve":
        print(f"{reserve(a.ledger, a.window, a.cap, a.want):.2f}")
    else:
        d = settle(a.ledger, a.window, a.reserved, float(a.spent) if a.spent.strip() else None)
        print(f"{d['spent']:.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
