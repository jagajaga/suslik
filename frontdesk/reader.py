# SPDX-License-Identifier: AGPL-3.0-only
"""What every run-on-demand reader of the logs does first (the day signer, desk-export, draft-check): replay the
chains from the genesis itself, refuse any chain behind its mark, and sign the heads it accepted (PROTOCOL.md §4, §9
"reader mark"). A missing mark (after a restore) means the reader releases nothing until an approver signs the
current heads (`heads.accept`)."""
from __future__ import annotations

import json
import os
import time

import chains as CH
import compkey
import proto as P


class NotReady(Exception):
    """The logs cannot be trusted yet (no genesis, a missing mark, a chain behind its mark). Release nothing."""


class TooEarly(NotReady):
    """Nothing is missing but time: the set-up is dated a moment ahead of this clock. A reader that keeps running looks
    again by itself (chains.looks_again_at)."""


def graph_driver():
    """The graph's Bolt driver from NEO4J_URI and its user (the shared one desk-export and draft-check hold), or None
    when no graph is configured."""
    if not os.environ.get("NEO4J_URI"):
        return None
    from neo4j import GraphDatabase
    return GraphDatabase.driver(os.environ["NEO4J_URI"], auth=(os.environ.get("NEO4J_USER", "neo4j"),
                                                                os.environ.get("NEO4J_PASSWORD", "")))


def now_ms() -> int:
    return int(time.time() * 1000)


def open_logs(circles_dir: str, reader: str, now: int, write_marks: bool = True) -> CH.State:
    try:
        st = CH.verify(circles_dir)
        marks = CH.check_marks(circles_dir, reader, st, write=write_marks, now_ms=now)
    except CH.ChainError as e:
        raise NotReady(str(e)) from e
    if any(v != "ok" for v in marks.values()):
        if CH.looks_again_at(circles_dir, reader, st, now) is not None:
            raise TooEarly("the set-up is dated a moment ahead of this clock: looks again by itself")
        raise NotReady("a mark is missing: waiting for the owner to sign the current heads")
    return st


def sign_mark(circles_dir: str, reader: str, priv, st: CH.State, now: int) -> dict:
    """marks/<reader>/mark.cbor: the heads this reader accepted, signed, for the app's head-behind alarm."""
    obj = {"v": P.VERSION, "k": "mark", "reader": reader, "seqs": {c: st.seq(c) for c in P.CHAINS},
           "heads": dict(st.heads), "at": now}
    signed = compkey.sign_obj(priv, reader, "mark", obj)
    CH.write_atomic(os.path.join(circles_dir, "marks", reader, "mark.cbor"), P.dcbor(signed))
    return signed


class Counter:
    """A run counter that never goes down (export_seq, a digest's seq), in the reader's private state."""

    def __init__(self, path: str):
        self.path = path

    def next(self) -> int:
        try:
            with open(self.path, encoding="utf-8") as f:
                n = int(json.load(f)["n"])
        except (FileNotFoundError, ValueError, KeyError):
            n = 0
        n += 1
        CH.write_atomic(self.path, json.dumps({"n": n}).encode(), mode=0o600)
        return n


def write_json(path: str, obj) -> None:
    CH.write_atomic(path, json.dumps(obj, sort_keys=True, separators=(",", ":")).encode())


def prune(directory: str, keep: set) -> None:
    """Delete the files under `directory` that this run did not write (a person who left, a trip withdrawn)."""
    if not os.path.isdir(directory):
        return
    for root, _dirs, files in os.walk(directory, topdown=False):
        for n in files:
            p = os.path.join(root, n)
            if p not in keep and not n.startswith(".tmp-"):
                os.unlink(p)
        if root != directory and not os.listdir(root):
            os.rmdir(root)
