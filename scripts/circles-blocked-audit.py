#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Read-only check before deploying the Blocked marker (#295): which circles stop blocking under it.

Since #295 a policy.set2 blocks only by its signed marker (`blocked: true`, ticks.blocks). Before it, any circle
whose policy shares nothing blocked. A policy.set2 signed under the old rule (an early app build saving Blocked, or
an emptied circle) with nothing ticked and no marker therefore stops blocking once #295 runs. This lists every such
circle, so the owner can re-sign it as Blocked or confirm none exists.

It verifies the signed logs (chains.verify) and folds the release chain as every reader does
(sender.release_state). It writes nothing and prints only counts and circle ids: no names, no people.

    python3 scripts/circles-blocked-audit.py CIRCLES_DIR

On a server, with desk-core's image (frontdesk/ is /app in it), the circles directory mounted read-only:

    docker run --rm --network none --read-only --user 0:0 --entrypoint python3 \\
      -v "$PWD/scripts/circles-blocked-audit.py:/audit.py:ro" -v "$DATA_DIR/circles:/circles:ro" \\
      <the frontdesk image desk-core runs> /audit.py /circles

Exit 0 when no circle stops blocking, 1 when one does (each is listed), 2 when the logs do not verify.
"""
from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
for d in (os.path.join(HERE, "..", "frontdesk"), "/app"):
    if os.path.isfile(os.path.join(d, "ticks.py")):
        sys.path.insert(0, os.path.abspath(d))
        break

import chains as CH  # noqa: E402
import sender as S  # noqa: E402
import ticks as TK  # noqa: E402


def audit(st) -> dict:
    """{policies, marked, old_blocking, unmarked_empty_set2: [{circle, members}]}: counts and circle ids only."""
    rel = S.release_state(st)
    out = {"policies": len(rel.policies), "marked": 0, "old_blocking": 0, "unmarked_empty_set2": []}
    for circle, pol in sorted(rel.policies.items()):
        if "set2" in pol:
            if pol.get("blocks"):
                out["marked"] += 1
            elif TK.shares_nothing("policy.set2", pol["set2"]):      # blocked before #295, not since
                out["unmarked_empty_set2"].append({"circle": circle, "members": len(rel.members.get(circle) or ())})
        elif pol.get("blocks"):
            out["old_blocking"] += 1
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[0], file=sys.stderr)
        print("usage: circles-blocked-audit.py CIRCLES_DIR", file=sys.stderr)
        return 2
    try:
        st = CH.verify(argv[1])
    except CH.ChainError as e:
        print(f"circles-blocked-audit: the signed logs do not verify: {e}", file=sys.stderr)
        return 2
    out = audit(st)
    print(json.dumps(out, indent=1))
    return 1 if out["unmarked_empty_set2"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
