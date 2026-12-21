# SPDX-License-Identifier: AGPL-3.0-only
"""Each part of circles has one key of its own, and the set-up pins exactly that one (frontdesk/compkey.py): whether
the part starts first, the set-up comes first or both come at once, after a restart, and when the set-up is done again.
Every key here is made by the real start-up code and the real set-up; no test puts one in place by hand."""
import json
import os
import random
import re
import threading
import time
from pathlib import Path

import pytest
import yaml

import chains as CH
import compkey
import core_desk
import core_readers as RDS
import daysign as DS
import desk_digest as DG
import export as EX
import gate as G
import genesis
import llmproxy as LP
import proto as P
import reader as RD
from frontdesk_kit import Owner

HOST = "ask.example.test"


def gate(d):
    return G.Gate(G.Config(circles_dir=d, queue_dir=os.path.join(d, "queue"),
                           key_dir=os.path.join(d, "keys", "desk-gate"), rp_id=HOST, origin=f"https://{HOST}",
                           egress="desk-egress:3128", egress_bearer="b" * 43, push_hosts=[], ask_ttl_s=7 * 86400,
                           listen="127.0.0.1:0"), core=object(), rand=random.Random(7))


def start_proxy(d):
    return LP.Proxy(d, HOST, None, os.path.join(d, "proxy-state")).priv


def start_job(module):
    """A job that runs and ends: the key it signs with is the one it loads. Without calendar, graph or set-up it stops
    after that, and it must not be because its key isn't the pinned one."""
    def start(d):
        loaded = []
        real = compkey.load_or_make
        with pytest.MonkeyPatch.context() as m:
            m.setattr(module.compkey, "load_or_make", lambda *a: loaded.append(real(*a)) or loaded[-1])
            try:
                module.run(d)
            except (RD.NotReady, CH.ChainError) as e:
                assert "not enrolled" not in str(e)
        (key,) = loaded
        return key
    return start


def legacy_key(d):
    """draft-check is gone; desk-core signs old builds' `proceed` with its pinned key, made by the set-up alone and
    only loaded (core_decide.legacy_verdict): before the set-up there is none."""
    try:
        return compkey.load(d, "draft-check")
    except OSError:
        return None


STARTS = {"desk-core": lambda d: core_desk.Desk(d, host=HOST).priv, "desk-gate": lambda d: gate(d).key,
          "desk-export": start_job(EX), "day-signer": start_job(DS), "desk-llm-proxy": start_proxy,
          "draft-check": legacy_key}


def set_up(d):
    """The owner's set-up at the host terminal: it pins what the server has, as his app then signs it."""
    Owner(d, pubs=genesis.published(d, make=True))
    return CH.verify(d).components


def test_every_part_the_set_up_pins_is_started_here():
    assert set(STARTS) == set(genesis.PHASE2)


@pytest.mark.parametrize("first", ["the part", "the set-up"])
@pytest.mark.parametrize("part", STARTS)
def test_the_set_up_pins_the_key_the_part_signs_with(tmp_path, part, first):
    d, start = str(tmp_path / "circles"), STARTS[part]
    running = start(d) if first == "the part" else None       # it goes on with this one after the set-up
    pinned = set_up(d)
    for key in filter(None, (running, start(d), start(d))):   # ... and loads it again at each restart
        assert P.pub_of(key) == pinned[part]
    assert CH.published_pub(d, part) == pinned[part]
    assert set_up(d) == pinned                                # the set-up done again
    assert P.pub_of(start(d)) == pinned[part]


def test_a_start_and_a_set_up_at_once_have_one_key(tmp_path, monkeypatch):
    """Both find no key and both make one; only one of them is ever there."""
    d, both = str(tmp_path / "circles"), threading.Barrier(2)
    real, got = P.new_key, []

    def new_key():
        both.wait(10)                                         # neither has written when the other looks
        return real()

    monkeypatch.setattr(compkey.P, "new_key", new_key)
    ts = [threading.Thread(target=lambda: got.append(compkey.load_or_make(d, "desk-gate"))) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    assert len({P.pub_of(k) for k in got}) == 1 and len(got) == 2
    assert CH.published_pub(d, "desk-gate") == P.pub_of(got[0])
    assert os.listdir(os.path.join(d, "keys", "desk-gate")) == ["key"]        # nothing left beside it
    assert os.stat(os.path.join(d, "keys", "desk-gate", "key")).st_mode & 0o777 == 0o600


def test_a_key_that_is_there_is_never_replaced(tmp_path):
    d = str(tmp_path / "circles")
    key = compkey.load_or_make(d, "desk-gate")
    compkey._make(compkey.key_paths(d, "desk-gate")[0])       # the other one looked before this one was there
    assert P.pub_of(compkey.load_or_make(d, "desk-gate")) == P.pub_of(key)


def test_the_asker_page_s_mark_verifies_with_the_pinned_key(tmp_path):
    """What the owner's app checks: before this, every circles page warned of a rollback from the set-up on."""
    d = str(tmp_path / "circles")
    gate(d)
    pinned = set_up(d)
    gate(d)                                                   # a restart publishes no other key
    assert gate(d).view().marks_ok
    with open(os.path.join(d, "marks", "desk-gate", "mark.cbor"), "rb") as f:
        mark = P.dcbor_decode(f.read())
    assert compkey.verify_obj(mark, "desk-gate", "mark", pinned["desk-gate"])


def test_the_doctor_names_a_part_that_signs_with_another_key(tmp_path, monkeypatch, capsys):
    d = str(tmp_path / "circles")
    pinned = set_up(d)
    gate(d).view()
    st = CH.verify(d)
    assert RDS.other_keys(d, st) == []
    monkeypatch.setenv("CIRCLES_DIR", d)
    monkeypatch.setattr(RDS, "readers", lambda *a: [])        # the marks are fine: only a key can be the fault here
    assert RDS.main() == 0
    mark = os.path.join(d, "marks", "desk-gate", "mark.cbor")
    with open(mark, "rb") as f:
        obj = P.dcbor_decode(f.read())["obj"]
    CH.write_atomic(mark, P.dcbor(compkey.sign_obj(P.new_key(), "desk-gate", "mark", obj)))
    assert RDS.other_keys(d, st) == ["desk-gate"]             # what it published is still the pinned one
    CH.write_atomic(compkey.key_paths(d, "draft-check")[1], P.pub_of(P.new_key()).encode())
    assert RDS.other_keys(d, st) == [c for c in pinned if c in ("desk-gate", "draft-check")]
    assert RDS.main() == 1
    assert "desk-gate: signs with another key than your set-up pinned" in capsys.readouterr().out


# ---------------------------------------------------------------------------------------- the set-up done again

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ("stack/compose.yml", "stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml")


def mounts():
    """{service: {the folder under circles/ it mounts}}, from the compose files themselves."""
    out = {}
    for name in COMPOSE:
        with open(ROOT / name, encoding="utf-8") as f:
            services = yaml.load(f, Loader=Loose)["services"]
        for s, svc in services.items():
            for v in (svc or {}).get("volumes") or []:
                m = re.match(r"\$\{DATA_DIR[^}]*\}/circles/?([^:]*)", v["source"] if isinstance(v, dict) else v)
                if m:
                    out.setdefault(s, set()).add(m.group(1))
    return out


class Loose(yaml.SafeLoader):
    """Compose's own tags (!reset, !override) are nothing to this test."""


Loose.add_multi_constructor("!", lambda loader, _tag, node: None)


def held(d, service, top, fds):
    """circles/ as a running container of this service has it: each folder it mounts, held open, whatever its name
    becomes."""
    v = str(top / f"as {service}")
    for m in sorted(mounts()[service]):
        os.makedirs(os.path.join(d, m), exist_ok=True)
        os.makedirs(os.path.dirname(os.path.join(v, m)), exist_ok=True)
        if not os.path.exists(os.path.join(v, m)):            # else it is in a folder that is mounted whole
            fds.append(os.open(os.path.join(d, m), os.O_DIRECTORY | os.O_RDONLY))
            os.symlink(f"/proc/self/fd/{fds[-1]}", os.path.join(v, m))
    return v


class Running:
    """desk-gate and desk-llm-proxy, started before the set-up is done again and never restarted."""

    def __init__(self, d, top):
        self.fds = []
        self.gate = gate(held(d, "desk-gate", top, self.fds))
        self.proxy = LP.Proxy(held(d, "desk-llm-proxy", top, self.fds), HOST, None, str(top / "proxy-state"))

    def __enter__(self):
        return self

    def __exit__(self, *_):
        for fd in self.fds:
            os.close(fd)

    def read(self):
        """(genesis, records on the approvers log) each of the two goes by; None where it refuses."""
        try:
            p = self.proxy.chains()
        except LP.Refused:
            p = None
        v = self.gate.view()
        return [st and (st.fingerprint, st.seq("approvers")) for st in (v.state if v.marks_ok else None, p)]


def add_device(o):
    o.now_ms, k = int(time.time() * 1000), P.pub_of(P.new_key())
    o.commit("approvers", "approver.add", P.key_id(k), {"key": P.key_id(k), "pub": k, "kind": "hardware"})


def again(d, reset=True, ask=lambda q: "RESET"):
    """The real command at the host terminal, up to its code, which nobody types."""
    said = []
    assert genesis.login(d, say=said.append, ask=ask, wait_s=-1, reset=reset) == 1
    return "\n".join(said)


def files(top):
    """{path: bytes} of every file, and every folder as None."""
    return {str(p.relative_to(top)): None if p.is_dir() else p.read_bytes() for p in Path(top).rglob("*")}


def test_a_set_up_done_again_leaves_every_mounted_folder_where_it_is(tmp_path):
    """A container holds the folder it has mounted, not its name."""
    d, folders = str(tmp_path / "circles"), set().union(*mounts().values())
    assert {"anchor", "log", "log/approvers", "log/askers", "log/release"} <= folders
    assert {"digest", "digest/horizon", "digest/export"} <= folders
    folders |= {f"log/{c}" for c in (*P.CHAINS, "content", "names")}
    for m in folders:
        os.makedirs(os.path.join(d, m), exist_ok=True)
    add_device(Owner(d, pubs=genesis.published(d, make=True)))

    def which():
        return {m: (os.stat(os.path.join(d, m)).st_dev, os.stat(os.path.join(d, m)).st_ino) for m in folders}
    before = which()
    again(d)
    assert which() == before
    assert not any(files(os.path.join(d, "log")).values()) and not files(os.path.join(d, "anchor"))


@pytest.mark.parametrize("records", [0, 2])
def test_a_running_part_follows_a_set_up_done_again(tmp_path, records):
    """With no record yet it is the first set-up, stopped at its last step: the login itself sends him to start over."""
    d = str(tmp_path / "circles")
    old = Owner(d, pubs=genesis.published(d, make=True))
    if not records:
        assert "--reset-approvers" in again(d, reset=False)
    with Running(d, tmp_path) as running:
        for _ in range(records):
            add_device(old)
        assert running.read() == [(CH.verify(d).fingerprint, records)] * 2
        again(d)
        assert running.read() == [None, None]
        new = Owner(d, pubs=genesis.published(d, make=True))
        for n in range(3):                                        # the set-up itself, then his next two changes
            assert running.read() == [(CH.verify(d).fingerprint, n)] * 2
            add_device(new)


def calendar(d):
    RD.write_json(os.path.join(d, "calendar", "calendars.json"), {"fetched_at": RD.now_ms(), "calendars": [
        {"account": "personal", "id": "one@example.test", "name": "Invented", "access_role": "owner"}]})
    CH.write_atomic(os.path.join(d, "calendar", "events.jsonl"), b"")


def home(o):
    """His home zone, which the day signer asks for before anything else."""
    sha, row = CH.content_row(json.dumps({"tz": "UTC", "days": {}}))
    CH.write_atomic(os.path.join(o.dir, "log", "content", f"{sha}.cbor"), row)
    o.commit("changes", "home.set", "home", {"sha": sha})


def questions(top):
    return {p.name: P.dcbor_decode(p.read_bytes()) for p in top.iterdir() if p.name != "head.cbor"}


def asking(part, sub, kinds):
    """A run of `part` that asks him what an older run asked (neither asks anything today, but the digest stays):
    its questions under digest/<sub>/, then its mark."""
    def ask(d, priv):
        st, now = CH.verify(d), RD.now_ms()
        qs = [DG.question(k, f"Invented question {i}", "Invented detail", []) for i, k in enumerate(kinds)]
        DG.publish(d, part, sub, priv, st, qs, os.path.join(d, part), now)
        RD.sign_mark(d, part, priv, st, now)
    return ask


ASKS = pytest.mark.parametrize("part,ask,sub,count", [
    ("day-signer", asking("day-signer", "horizon", ("calendar", "seen")), "horizon", 2),
    ("desk-export", asking("desk-export", "export", ("lapsed",)), "export", 1)], ids=["day-signer", "desk-export"])


@ASKS
def test_a_question_still_open_is_asked_again_under_the_new_set_up(tmp_path, part, ask, sub, count):
    """The very same question: sealed to the new audit key, for the new app holds no other."""
    d = str(tmp_path / "circles")
    top = Path(d, "digest", sub)
    calendar(d)

    def asked():
        o = Owner(d, pubs=genesis.published(d, make=True))
        home(o)
        ask(d, compkey.load_or_make(d, part))
        return o, questions(top)

    def opened(o, found):
        return {n: P.dcbor_decode(P.open_sealed(o.audit_seed, "digest", q["sealed"])) for n, q in found.items()}
    old, first = asked()
    again(d)
    assert not list(top.iterdir())
    new, second = asked()
    assert len(first) == count and opened(new, second) == opened(old, first)
    assert min(q["obj"]["seq"] for q in second.values()) > max(q["obj"]["seq"] for q in first.values())


@ASKS
def test_a_run_that_outlives_the_old_set_up_leaves_nothing_for_the_new(tmp_path, monkeypatch, part, ask, sub, count):
    """It has read the old set-up, then he starts over, then it writes its questions and its mark."""
    d = str(tmp_path / "circles")
    top, real = Path(d, "digest", sub), DG.publish
    calendar(d)
    home(Owner(d, pubs=genesis.published(d, make=True)))
    priv = compkey.load_or_make(d, part)
    with monkeypatch.context() as m:
        m.setattr(DG, "publish", lambda *a: (again(d), real(*a))[1])
        ask(d, priv)
    late = questions(top)
    assert len(late) == count and (part == "desk-export" or os.listdir(os.path.join(d, "marks", part)))
    new = Owner(str(tmp_path / "his app"), pubs=genesis.published(d, make=True))
    new.dir = d
    genesis.write_anchor(d, P.dcbor(new.genesis), b"its blob", [])
    kept = os.path.join(d, "marks", part)
    assert not [f for f in (os.listdir(kept) if os.path.isdir(kept) else []) if f in genesis.MARK_FILES]  # gone
    home(new)
    ask(d, priv)
    now = questions(top)
    assert set(now) == set(late)
    for q in now.values():
        assert P.open_sealed(new.audit_seed, "digest", q["sealed"])
    with pytest.raises(genesis.GenesisError):                     # a second one clears nothing of the first's
        genesis.write_anchor(d, P.dcbor(new.genesis), b"its blob", [])
    assert questions(top) == now and (part == "desk-export" or os.listdir(os.path.join(d, "marks", part)))


class Stopped(BaseException):
    """The machine went off: nothing runs after it, no clean-up either."""


MOVED = ("anchor", "log", "digest")


def stop_at(m, n):
    """Every change to a folder from the n-th on does not happen."""
    left = [n]

    def until(real):
        def call(*a, **kw):
            left[0] -= 1
            if left[0] < 0:
                raise Stopped
            return real(*a, **kw)
        return call
    for f in ("rename", "replace", "unlink", "mkdir"):
        m.setattr(os, f, until(getattr(os, f)))


@pytest.mark.parametrize("flag", [False, True], ids=["plain login", "--reset-approvers"])
def test_a_set_up_done_again_that_was_stopped_is_finished_by_the_next_login(tmp_path, flag):
    """Stopped at each of its steps in turn. Meanwhile nobody reads old and new records together and no genesis is
    written; afterwards nothing of the old is lost, and the two that kept running follow the new."""
    halfway = 0
    for n in range(200):
        top = tmp_path / str(n)
        d = str(top / "circles")
        old = Owner(d, pubs=genesis.published(d, make=True))
        for name in ("anchor/recovery-blob.cbor", "log/content/aa.json", "log/names/one/names.json", "log/changes/x",
                     "digest/horizon/aa.cbor", "digest/horizon/head.cbor", "digest/export/bb.cbor", "digest/summary/1.cbor"):
            CH.write_atomic(os.path.join(d, name), name.encode())
        with Running(d, top) as running:
            for _ in range(2):
                add_device(old)
            whole = running.read()
            was = {sub: files(os.path.join(d, sub)) for sub in MOVED}
            with pytest.MonkeyPatch.context() as m:
                stop_at(m, n)
                try:
                    again(d)
                    break                                         # nothing was left to stop
                except Stopped:
                    pass
            mark = genesis.unfinished_reset(d)
            if genesis.anchored(d):                               # not one record has moved yet
                assert running.read() == whole and all(files(os.path.join(d, "log"))[k] == x for k, x in was["log"].items())
            else:
                assert running.read() == [None, None]
            if mark is None:
                continue
            halfway += 1
            with pytest.raises(genesis.GenesisError) as e:
                genesis.write_anchor(d, b"a new genesis", b"its blob", [])
            assert e.value.code == "not_ready"
            assert genesis.app_get(d, "cloud")["state"] == "none"
            with pytest.raises(genesis.GenesisError):
                genesis.app_post(d, "cloud", {"bundle": {}, "blob": ""})
            moved = not os.path.exists(os.path.join(d, "log", "content", "aa.json"))
            if moved:                                             # a service still had it to write: both are kept
                CH.write_atomic(os.path.join(d, "log", "content", "aa.json"), b"written again")
            assert "goes on from there" in again(d, reset=flag, ask=lambda q: pytest.fail("he said RESET already"))
            assert genesis.unfinished_reset(d) is None
            assert not any(x for sub in MOVED for x in files(os.path.join(d, sub)).values())
            assert sorted(x for x in os.listdir(d) if "-before-" in x) == sorted(f"{sub}-before-{mark}" for sub in MOVED)
            kept = {sub: files(os.path.join(d, f"{sub}-before-{mark}")) for sub in MOVED}
            if moved:
                assert kept["log"].pop("content/aa.json.again") == b"written again"
            assert kept == was
            new = Owner(d, pubs=genesis.published(d, make=True))
            add_device(new)
            assert running.read() == [(CH.verify(d).fingerprint, 1)] * 2
    assert halfway > 10
