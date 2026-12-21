# SPDX-License-Identifier: AGPL-3.0-only
"""GET /v1/circles/state on what runs: the readers of the signed chains and the scheduled jobs. A set-up signed on a
device whose clock is a little fast is dated ahead of the server: each reader then looks again by itself when that time
has come, with nothing else signed, and the state says so meanwhile. The real services, on one clock; invented names."""
from __future__ import annotations

import contextlib
import json
import os

import pytest

import core_readers as RDS
import daysign as DS
import dirty
import draftcheck as DC
import export as EX
import job_status as JS
import reader as RD
from frontdesk_core_kit import NOW, _write_key
from test_circles_e2e import Front, NoGraph

ONCE_A_MINUTE = 60_000


class Started(Front):
    """Every reader as it runs: desk-gate's clock every 10 s and the day signer's loop every 5 s, each the one service
    from the start; desk-export and draft-check once a minute while desk-dirty says that they are due."""

    def __init__(self, tmp, fast_ms: int):
        super().__init__(tmp)
        self.kit.clock.t = NOW - fast_ms                    # the set-up is dated NOW, by the device that signed it
        _write_key(self.kit.dir, "draft-check", self.kit.owner.comp_keys["draft-check"])
        self.looks = {"desk-gate": 0, "day-signer": 0, "desk-export": 0, "draft-check": 0}

    def _due(self, reader: str) -> bool:
        d, heads = self.kit.dir, os.path.join(self.kit.dir, "desk", "heads.json")
        return dirty.never_looked(d, reader) and not dirty.held_after_restore(d, reader, heads, self.now_ms)

    def pass_time(self, ms: int, monkeypatch) -> None:
        """One thread, as if each ran by itself: the day signer's own loop, whose sleep is the rest of the desk."""
        monkeypatch.setattr(RD, "now_ms", lambda: self.now_ms)
        end, last = self.now_ms + ms, {"minute": None, "gate": None}

        def sleep(s):
            self.looks["day-signer"] += 1
            if last["gate"] is None or self.now_ms - last["gate"] >= 10_000:
                last["gate"] = self.now_ms
                self.looks["desk-gate"] += 1
                self.gate.tick()
            if last["minute"] is None or self.now_ms - last["minute"] >= ONCE_A_MINUTE:
                last["minute"] = self.now_ms
                for reader, run in (("desk-export", lambda: EX.run(self.kit.dir, NoGraph(), self.now_ms)),
                                    ("draft-check", lambda: DC.look(self.kit.dir, now=self.now_ms))):
                    if self._due(reader):
                        self.looks[reader] += 1
                        with contextlib.suppress(RD.NotReady):
                            run()
            self.at(self.now_ms + int(s * 1000))
        DS.serve(self.kit.dir, stop=lambda: self.now_ms >= end, sleep=sleep, clock=lambda: self.now_ms / 1000)

    def standing(self) -> dict:
        return {x["reader"]: x for x in self.readers()}


@pytest.mark.parametrize("fast_ms", [5_000, 90_000, 119_000])
def test_a_set_up_from_a_device_with_a_fast_clock_is_taken_once_its_time_has_come(tmp_path, monkeypatch, fast_ms):
    """Nothing is signed after the genesis. Before its time each reader says when it looks again, which is no fault;
    a minute and a few seconds after it, all of them follow the chains."""
    f = Started(tmp_path, fast_ms)
    try:
        f.pass_time(fast_ms - 4_000, monkeypatch)           # up to the last polls before its time
        assert f.now_ms <= NOW and all(f.looks[r] for r in f.looks), f.looks
        f.at(min(f.now_ms, NOW - 1))
        before = f.standing()
        assert {(x["state"], x["again_at"], x["since"]) for x in before.values()} == {("again", NOW, None)}
        assert {x["why"] for x in before.values()} == {
            "Your device's clock is slightly ahead of the server's. This part goes on by itself in a moment."}
        f.pass_time(NOW + 65_000 - f.now_ms, monkeypatch)
        rows = f.standing()
        assert {r: (x["state"], x["again_at"]) for r, x in rows.items()} == {r: ("ok", None) for r in rows}
        assert sorted(rows) == ["day-signer", "desk-export", "desk-gate", "draft-check"]
        assert {x["why"] for x in rows.values()} == {None}
        assert not [r for r in f.kit.owner.state().records["release"]], "nothing was signed after the genesis"
        looks = dict(f.looks)
        f.pass_time(10 * 60_000, monkeypatch)
        assert (f.looks["desk-export"], f.looks["draft-check"]) == (looks["desk-export"], looks["draft-check"])
    finally:
        f.close()


def test_the_day_signer_computes_no_more_often_once_it_has_looked(tmp_path, monkeypatch):
    """Looking again at every poll is for a set-up whose time has not come, not for any other thing it waits for."""
    f = Started(tmp_path, 20_000)
    try:
        runs, real = [], DS.run
        monkeypatch.setattr(DS, "run", lambda d: runs.append(f.now_ms) or real(d))
        f.pass_time(5 * 60_000, monkeypatch)                # no calendar yet: not ready, and that takes no extra run
        assert [t for t in runs if t < NOW] == [NOW - 20_000, NOW - 15_000, NOW - 10_000, NOW - 5_000]
        assert [t for t in runs if t >= NOW] == [NOW], runs
    finally:
        f.close()


def test_a_reader_whose_marks_are_gone_waits_for_his_signature_however_its_clock_goes(tmp_path):
    """Only a reader that never wrote a mark looks again by itself."""
    f = Front(tmp_path)
    try:
        f.gate.tick()
        d, st = f.kit.dir, f.kit.owner.state()
        assert RDS.standing(d, "desk-gate", RDS.READERS[0][1], st, NOW - 1000)[0] == "ok"
        for c in RDS.READERS[0][1]:
            os.unlink(os.path.join(d, "marks", "desk-gate", f"{c}.json"))
        assert RDS.standing(d, "desk-gate", RDS.READERS[0][1], st, NOW - 1000)[0] != "again"     # mark.cbor is there
        os.unlink(os.path.join(d, "marks", "desk-gate", "mark.cbor"))
        assert RDS.standing(d, "desk-gate", RDS.READERS[0][1], st, NOW - 1000)[0] == "again"
        with open(os.path.join(d, "marks", "desk-gate", "restored.json"), "w", encoding="utf-8") as fh:
            json.dump({"at": NOW - 5000, "genesis": st.fingerprint, "first": False}, fh)
        assert RDS.standing(d, "desk-gate", RDS.READERS[0][1], st, NOW - 1000) == ("waiting", NOW - 5000)
    finally:
        f.close()


def test_the_doctor_takes_a_reader_that_looks_again_by_itself_for_no_fault(tmp_path, monkeypatch, capsys):
    f = Front(tmp_path)
    try:
        monkeypatch.setenv("CIRCLES_DIR", f.kit.dir)
        monkeypatch.setattr(RDS.time, "time", lambda: (NOW - 1000) / 1000)
        assert RDS.main() == 0 and capsys.readouterr().out.count("goes on by itself") == 4
        monkeypatch.setattr(RDS.time, "time", lambda: NOW / 1000)
        assert RDS.main() == 1, "its time has come and none has looked"
    finally:
        f.close()


def test_the_state_shows_each_job_with_its_last_success_and_one_sentence(tmp_path):
    f = Front(tmp_path)
    try:
        def jobs(lang="en"):
            s, out = f.kit.call("GET", "/v1/circles/state")
            assert s == 200
            return {x["job"]: x for x in out["jobs"]}
        rows = jobs()
        assert {j: x["state"] for j, x in rows.items()} == {
            "desk-dirty": "never", "desk-export": "never", "draft-check": "idle", "calendar-horizon": "never"}
        assert rows["draft-check"]["line"] == "Nothing to do yet."        # nothing to check is not a job that stopped
        JS.write(f.kit.dir, "desk-dirty", 0, now_ms=f.now_ms)
        JS.write(f.kit.dir, "desk-export", 1, "desk-export: a line for the log", now_ms=f.now_ms)
        JS.write(f.kit.dir, "draft-check", 4, "draft-check: waits", now_ms=f.now_ms)
        JS.write(f.kit.dir, "calendar-horizon", 0, now_ms=f.now_ms - 4 * 3_600_000)
        rows = jobs()
        assert rows["desk-dirty"] == {"job": "desk-dirty", "name": "Check for new work", "state": "ok", "at": f.now_ms,
                                      "ok_at": f.now_ms, "late_after_s": 300, "failed_at": None, "line": None}
        assert {j: x["state"] for j, x in rows.items()} == {
            "desk-dirty": "ok", "desk-export": "failed", "draft-check": "waiting", "calendar-horizon": "late"}
        assert all(x["line"] for j, x in rows.items() if j != "desk-dirty")
        assert "for the log" not in json.dumps(rows), "the log's words are not for the app"
    finally:
        f.close()


def test_before_the_set_up_the_state_names_no_reader_and_no_job(tmp_path):
    f = Front(tmp_path)
    try:
        os.rename(os.path.join(f.kit.dir, "anchor"), os.path.join(f.kit.dir, "anchor.old"))
        s, out = f.kit.call("GET", "/v1/circles/state")
        assert s == 200 and (out["genesis"], out["readers"], out["jobs"], out["unset"]) == ("none", [], [], [])
    finally:
        f.close()


def test_every_word_of_a_state_is_there_in_every_language():
    with open(os.path.join(os.path.dirname(RDS.__file__), "core_words.json"), encoding="utf-8") as f:
        langs = json.load(f)
    for w in langs.values():
        for j in JS.JOBS:
            assert w[f"job.{j}"]
        for s in (JS.FAILED, JS.WAITS, JS.LATE, JS.NEVER, JS.IDLE):
            assert w[f"job.state.{s}"]
        for s in (RDS.AGAIN, RDS.WAITING, RDS.REFUSED, RDS.NOT_STARTED, RDS.UNREACHABLE):
            assert w[f"reader.why.{s}"]
