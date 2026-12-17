# SPDX-License-Identifier: AGPL-3.0-only
"""The readers of the signed logs that can hold an answer back, and where each stands: `readers` in GET
/v1/circles/state (suslik/docs/API.md), the reason beside an answer that waits for one, and the module doctor's line.

    python3 core_readers.py        one line per reader, for `./install doctor circles`; exit 1 if one is not ready

desk-core reads the marks directory (marks/<reader>/), which only the readers write. What it says is for the owner's
eyes: every reader decides for itself (chains.check_marks), and an app checks the signed mark."""
from __future__ import annotations

import json
import os
import sys
import time

import chains as CH
import compkey
import job_status as JS
import proto as P

# (reader, the chains it keeps marks for, after how many seconds a signed mark behind the chains is late: None where
# an old mark is normal). desk-gate looks every 10 s; the day signer every 5 s, then computes; desk-export is started
# every minute, one job at a time; draft-check signs only when a text of the owner's waits.
READERS = (("desk-gate", ("approvers", "askers", "release"), 60), ("day-signer", P.CHAINS, 300),
           ("desk-export", P.CHAINS, 1200), ("draft-check", P.CHAINS, None))
KEYRING = ("keyring", P.CHAINS, None)          # signs no mark; only where it runs (its published key)
FEDERATION = ("federation", "fed-signer")      # with the peers module, which says where they stand
OK, WAITING, REFUSED, NOT_STARTED, UNREACHABLE = "ok", "waiting", "refused", "not_started", "unreachable"
AGAIN = "again"                                # no fault: it looks by itself at `again_at` (chains.looks_again_at)


def signed_mark(circles_dir: str, reader: str) -> dict | None:
    """marks/<reader>/mark.cbor, {obj, sig, by}: passed on unread, the apps check it with the pinned key."""
    try:
        with open(os.path.join(circles_dir, "marks", reader, "mark.cbor"), "rb") as f:
            m = P.dcbor_decode(f.read(1 << 16))
    except (OSError, P.ProtoError):
        return None
    return m if isinstance(m, dict) and set(m) == {"obj", "sig", "by"} and m["by"] == reader else None


def standing(circles_dir: str, reader: str, chains, st: CH.State, now_ms: int) -> tuple[str, int | None]:
    """(state, since): what the reader's own check comes to, read from the files it keeps."""
    d = os.path.join(circles_dir, "marks", reader)
    if CH.looks_again_at(circles_dir, reader, st, now_ms) is not None:
        return AGAIN, None
    try:
        CH.check_marks(circles_dir, reader, st, write=False, now_ms=now_ms, chains=chains)
    except CH.ChainError:
        return REFUSED, None
    if all(os.path.exists(os.path.join(d, f"{c}.json")) for c in chains):
        return OK, None
    try:
        with open(os.path.join(d, "restored.json"), encoding="utf-8") as f:
            look = json.load(f)
        if look["genesis"] == st.fingerprint:
            return WAITING, int(look["at"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return NOT_STARTED, None


def _peers(module) -> list:
    """federation's two, from the list its module keeps (it never asks while a request waits)."""
    listed = getattr(module, "readers", None)
    if listed is None:
        return []
    try:
        got = {x["reader"]: x for x in listed()}
    except Exception:                                              # noqa: BLE001 - unknown is never "ok"
        got = {}
    none = {"state": UNREACHABLE, "since": None, "mark": None, "late_after_s": None, "again_at": None}
    return [{"reader": r, **{k: got.get(r, none).get(k) for k in none}} for r in FEDERATION]


def readers(circles_dir: str, st: CH.State, w: dict, now_ms: int, peers=None) -> list:
    """Every reader, always by name: one that never started is in the list too."""
    rows = []
    here = READERS + ((KEYRING,) if os.path.exists(os.path.join(circles_dir, "pub", "keyring", "key.pub")) else ())
    for reader, chains, late in here:
        state, since = standing(circles_dir, reader, chains, st, now_ms)
        rows.append({"reader": reader, "state": state, "since": since, "mark": signed_mark(circles_dir, reader),
                     "late_after_s": late, "again_at": st.genesis["ts"] if state == AGAIN else None})
    return [{**x, "name": w.get(f"reader.{x['reader']}", x["reader"]),
             "why": None if x["state"] == OK else w.get(f"reader.why.{x['state']}", "")} for x in rows + _peers(peers)]


def jobs(circles_dir: str, w: dict, now_ms: int) -> list:
    """The scheduled jobs (job_status.rows), each with its name and, unless it is well, one sentence. The rows' own
    `why` and `failure` are the log's words, in English and for the terminal: they stay out."""
    keep = ("job", "state", "at", "ok_at", "late_after_s", "failed_at")
    return [{**{k: r[k] for k in keep}, "name": w.get(f"job.{r['job']}", r["job"]),
             "line": None if r["state"] == JS.OK else w[f"job.state.{r['state']}"]} for r in JS.rows(circles_dir, now_ms)]


def holding(desk, names) -> list:
    """Those of `names` that hold answers back now: any whose marks do not stand."""
    chains = {r: c for r, c, _ in READERS}
    return [n for n in names if standing(desk.dir, n, chains[n], desk.state(), desk.clock())[0] != OK]


def unset(desk, w: dict) -> list:
    """What the owner has not signed yet and no answer can do without: [{id, line}], the words of its settings row."""
    out = []
    if not desk.view().owner_name:
        out.append({"id": "owner_name", "line": w["displayName.unset"]})
    if desk.home_tz() is None:
        out.append({"id": "home_zone", "line": w["homeTimeZone.unset"]})
    return out


def other_keys(circles_dir: str, st: CH.State) -> list:
    """The enrolled parts that don't sign with the key the owner's set-up pinned: by the key they published, and by
    their signed mark. The apps refuse what such a part signs."""
    def own(c: str, pub: str) -> bool:
        mark = signed_mark(circles_dir, c)
        return CH.published_pub(circles_dir, c) == pub and (mark is None or compkey.verify_obj(mark, c, "mark", pub))
    return [c for c, pub in st.components.items() if not own(c, pub)]


def main() -> int:
    d = os.environ.get("CIRCLES_DIR", "/circles")
    from core_routes import words
    w = words("en")
    if not os.path.exists(os.path.join(d, "anchor", "genesis.cbor")):
        print(w["text.state.none"])
        return 0
    try:
        st = CH.verify(d)
        rows, strange = readers(d, st, w, int(time.time() * 1000)), other_keys(d, st)
    except CH.ChainError as e:
        print(f"The signed changes do not verify: {e}")
        return 1
    for x in rows:
        print(f"{x['reader']}: {x['why'] or 'follows your signed changes'}")
    for c in strange:
        print(f"{c}: signs with another key than your set-up pinned, so the apps refuse what it signs")
    return 0 if all(x["state"] in (OK, AGAIN) for x in rows) and not strange else 1


if __name__ == "__main__":
    sys.exit(main())
