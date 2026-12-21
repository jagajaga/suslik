# SPDX-License-Identifier: AGPL-3.0-only
"""Every circles service can start, read and write where its own code does (stack/compose.yml against the code). Two
runs, no list of paths kept by hand (tests/circles_mounts.py sees each file call and judges it by compose's mounts):

  1. the real start: scripts/stack-init.py's directories, then every service's own command, environment and health
     check from compose.yml (a job as scripts/circles-jobs.sh starts it), each in a process of its own that can reach
     only what its container could. First with nothing set up, then with the owner's genesis (the keys the services
     just published), then after his first set-up: every one must finish a real round and leave its signed files;
  2. the whole life of an ask in one process (tests/test_circles_e2e.py's front desk, and an answer in the owner's
     own words), each file call held to the mounts of the service whose code made it.

Stand-ins: the graph's driver (one person, one fact), the clock in run 2, and the machine itself: no Docker, so users,
networks and limits are the live isolation job's (tests/test_circles_isolation_live.py). Invented data only."""
from __future__ import annotations

import copy
import datetime as dt
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

import circles_mounts as M
import pytest

pytest.importorskip("core_desk", reason="desk-core (frontdesk/core_desk.py) is not in this tree")
if not sys.platform.startswith("linux"):
    pytest.skip("the services' own addresses need Linux's 127.0.0.0/8", allow_module_level=True)

import chains as CH  # noqa: E402
import compkey  # noqa: E402
import daysign as DS  # noqa: E402
import proto as P  # noqa: E402
import reader as RD  # noqa: E402
from frontdesk_kit import Owner  # noqa: E402

ROOT = M.ROOT
SERVERS = ("desk-egress", "desk-llm-proxy", "desk-llm", "day-signer", "desk-core", "desk-gate")       # up before the jobs
JOBS = ("desk-export",)
MARKED = ("desk-gate", "day-signer", *JOBS)                        # they keep marks of the chains, from the genesis on
SIGNERS = ("desk-core", "desk-gate", "desk-export", "day-signer", "desk-llm-proxy", "draft-check")
# what each leaves behind once the owner is set up: its round ran to the end
LEAVES = {
    "desk-gate": ("queue/heartbeat", "marks/desk-gate/mark.cbor"), "desk-core": ("desk/heads.json",),
    "desk-llm-proxy": ("llm-proxy/since.json",), "day-signer": ("days-head/head.json", "marks/day-signer/mark.cbor"),
    "desk-export": ("release-head/head.json", "marks/desk-export/mark.cbor"),
    "desk-llm": (), "desk-egress": (),
}
CALENDAR = "cal-mine@example.test"
# the two jobs' graph: one invented person and one invented fact, so both fold names and read texts
GRAPH = '''
class _Session:
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def close(self): pass
    def session(self, **kw): return self
    def run(self, q, **kw):
        if "canonical_id" in q:
            return [{"name": "Dana Example", "cid": None, "pid": "p1"}]
        return [{"uuid": "u1", "fact": "The kitchen is painted green."}] if "e.fact IS NOT NULL" in q else []
class GraphDatabase:
    @staticmethod
    def driver(*a, **kw): return _Session()
'''


def job_runs(text: str | None = None) -> list[tuple[str, list[str]]]:
    """(service, the command it is given instead of compose's own, or none) for each way the jobs script starts one."""
    if text is None:
        with open(os.path.join(ROOT, "scripts", "circles-jobs.sh"), encoding="utf-8") as f:
            text = f.read()
    found = re.findall(r"(?:&&|do|\{|then|;)\s+job [a-z-]+ ([a-z-]+)((?: [^\s;|&}]+)*)", text)
    return [(n, a.split()) for n, a in dict.fromkeys(found)]


def _stack_init():
    spec = importlib.util.spec_from_file_location("stack_init", os.path.join(ROOT, "scripts", "stack-init.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class World:
    """One invented installation: `home` stands in for a container's root, home/circles is DATA_DIR/circles."""

    def __init__(self, home, net: str, services: dict | None = None):
        self.home, self.circles, self.net = str(home), os.path.join(str(home), "circles"), net
        self.services = services or M.compose()
        self.log, self.running, self.jobs = os.path.join(self.home, "calls.jsonl"), {}, []

    def make(self) -> "World":
        init = _stack_init()
        init.make_circles_dirs(self.home, os.getuid(), os.getgid())
        init.make_desk_dirs(self.home, os.getuid(), os.getgid())
        RD.write_json(os.path.join(self.circles, "defs", "defs.json"), {"v": 1, "contours": []})    # the gateway's start
        for d in ("vault", "standins"):
            os.makedirs(os.path.join(self.home, d), exist_ok=True)
        with open(os.path.join(self.home, "standins", "neo4j.py"), "w") as f:
            f.write(GRAPH)
        return self

    def env(self) -> dict:
        return {"DATA_DIR": self.home, "VAULT_HOST_DIR": os.path.join(self.home, "vault"), "STACK_NET": self.net,
                "ASKER_PUBLIC_NAME": "ask.example.test", "NEO4J_PASSWORD": "invented", "DESK_PUSH_HOSTS": "push.example.test"}

    def service(self, name: str) -> M.Service:
        return M.Service(name, self.services[name], self.env())

    def root(self, s: M.Service) -> str:
        """The service's own view of `/`: what its image and compose's mounts put there, and nothing else but the whole
        circles/ (the judge refuses the part that is not mounted)."""
        r = os.path.join(self.home, "roots", s.name)
        os.makedirs(os.path.join(r, "tmp"), exist_ok=True)
        links = {"/circles": self.circles}
        if s.entry:
            links["/app"] = os.path.join(ROOT, "frontdesk")                    # frontdesk/Dockerfile: COPY . /app
        links.update({d: src for d, (src, _) in s.mounts.items() if src and not M.under(d, "/circles")})
        for dst, src in links.items():
            if not os.path.lexists(r + dst):
                os.makedirs(os.path.dirname(r + dst), exist_ok=True)
                os.symlink(src, r + dst)
        return r

    def command(self, name: str, what: list[str]) -> tuple[list[str], dict, str]:
        """(argv, environment, directory) of `what` as the service's container runs it: its python3 is the judged one,
        and an absolute path in a command or a setting is the one in its own root."""
        s = self.service(name)
        r = self.root(s)
        rules = os.path.join(self.home, "roots", f"{name}.json")
        py = os.path.join(r, "bin", "python3")
        if not os.path.exists(py):                    # once: a running one cannot be written again
            with open(rules, "w") as f:
                json.dump({"rules": s.rules(), "home": r, "log": self.log}, f)
            os.makedirs(os.path.dirname(py))
            with open(py, "w") as f:
                f.write(f'#!/bin/sh\nexec "{sys.executable}" "{os.path.join(ROOT, "tests", "circles_mounts.py")}" '
                        f'"{rules}" "$@"\n')
            os.chmod(py, 0o755)
        tops = sorted({d.split("/")[1] for d in s.mounts} | {"app", "circles", "keys", "bearers"})
        here = lambda t: re.sub(r"(?<![\w./-])/(%s)(?=/|\s|$)" % "|".join(tops), r + r"/\1", t)          # noqa: E731
        env = {"PATH": f"{r}/bin:/usr/bin:/bin", "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
               "PYTHONPATH": os.path.join(self.home, "standins"), "DESK_LLM_API_KEY": "invented",
               "VAULT_DIR": r + "/vault", "PEOPLE_REGISTRY_CODE": r + "/people-registry",    # the code's own defaults
               **{k: here(v) for k, v in s.env.items()}}
        return [here(x) for x in what], env, r + (s.cwd or "/app")

    def run(self, name: str, what: list[str], timeout=60):
        argv, env, cwd = self.command(name, what)
        return subprocess.run(argv, env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout)

    def job(self, name: str, command: list[str] | None = None) -> subprocess.CompletedProcess:
        s = self.service(name)
        return self.run(name, s.entry + (command or s.command))

    def every_job(self, stage: str) -> None:
        for name, command in job_runs():
            self.jobs.append((stage, " ".join([name, *command]), self.job(name, command)))

    def start(self, name: str) -> None:
        s = self.service(name)
        argv, env, cwd = self.command(name, s.entry + s.command)
        with open(os.path.join(self.home, f"{name}.out"), "ab") as out:
            self.running[name] = subprocess.Popen(argv, env=env, cwd=cwd, stdout=out, stderr=out)

    def until(self, name: str, ok, why: str, seconds=45) -> None:
        end = time.monotonic() + seconds
        while True:
            p = self.running[name]
            assert p.poll() is None, f"{name} stopped ({p.returncode}):\n{self.said(name)}"
            if ok():
                return
            assert time.monotonic() < end, f"{name}: {why}\n{self.said(name)}\nrefused: {self.refused(name)}"
            time.sleep(0.3)

    def healthy(self, name: str) -> bool:
        test = self.service(name).health
        assert test[0] == "CMD", test
        return self.run(name, test[1:]).returncode == 0

    def said(self, name: str) -> str:
        with open(os.path.join(self.home, f"{name}.out"), encoding="utf-8", errors="replace") as f:
            return f.read()[-3000:]

    def stop(self) -> None:
        for p in self.running.values():
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
        for p in self.running.values():
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        self.running = {}

    def calls(self, name=None) -> list:
        try:
            with open(self.log, encoding="utf-8") as f:
                rows = [json.loads(x) for x in f]
        except FileNotFoundError:
            return []
        return [r for r in rows if name in (None, r[0])]

    def refused(self, name=None) -> list[str]:
        return sorted({f"{n} {what}s {path}: {why}" for n, what, path, why in self.calls(name) if why})

    def has(self, rel: str) -> bool:
        return os.path.exists(os.path.join(self.circles, rel))

    # -- the owner, whose app signs; desk-core appends (run 1 appends for it: the routes are run 2's)
    def genesis(self) -> Owner:
        pubs = {}
        # draft-check is gone and publishes nothing: its key, which the genesis still pins, is the set-up's own
        # (genesis.published), only ever loaded by desk-core (core_decide.legacy_verdict)
        compkey.load_or_make(self.circles, "draft-check")
        for c in SIGNERS:
            with open(os.path.join(self.circles, "pub", c, "key.pub"), encoding="ascii") as f:
                pubs[c] = f.read().strip()
        self.owner = Owner(self.circles, now_ms=RD.now_ms() - 60_000, pubs=pubs)
        self.owner.clock = RD.now_ms
        return self.owner

    def set_up(self) -> None:
        """What his app signs at the first set-up: his name, his home zone, his calendar's class and one "Seen all".
        And the scheduler's calendar and the registry's snapshot."""
        o, now = self.owner, RD.now_ms()
        o.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
        h, row = CH.content_row(json.dumps({"tz": "UTC", "days": {}}))
        CH.write_atomic(os.path.join(self.circles, "log", "content", f"{h}.cbor"), row)
        o.commit("changes", "home.set", "home", {"sha": h})
        cal = DS.calendar_hash(CALENDAR)
        o.commit("changes", "calendar.classify", f"calendar:{cal}", {"calendar": cal, "class": "mine"})
        o.commit("changes", "calendar.seen", "seen", {"items": []})
        RD.write_json(os.path.join(self.circles, "calendar", "calendars.json"), {
            "calendars": [{"account": "personal", "id": CALENDAR, "name": "Mine", "access_role": "owner"}],
            "fetched_at": now, "until": (dt.date.today() + dt.timedelta(days=60)).isoformat()})
        CH.write_atomic(os.path.join(self.circles, "calendar", "events.jsonl"), b"")
        RD.write_json(os.path.join(self.circles, "registry", "names.json"),
                      {"v": 1, "at": now, "owner": ["alex"], "others": [], "merged": {}})


def _net() -> str:
    """A loopback /24 of this run's own: compose's addresses work as they are, and two runs never meet."""
    return f"127.{os.getpid() % 200 + 20}.{int(time.time()) % 250 + 1}"


@pytest.fixture(scope="module")
def started(tmp_path_factory):
    """Run 1: the three rounds of every service, in the order a new installation sees them."""
    w = World(tmp_path_factory.mktemp("stack"), _net()).make()
    try:
        for name in SERVERS:                                             # 1. nothing set up
            w.start(name)
            w.until(name, lambda n=name: w.healthy(n), "its health check never passed")
        w.until("day-signer", lambda: w.has("pub/day-signer/key.pub"), "it published no key")
        w.every_job("empty")
        w.genesis()                                                      # 2. the genesis enrols the published keys
        w.every_job("genesis")
        for name in ("desk-gate", "day-signer"):                         # on their own, with nobody asking yet
            w.until(name, lambda n=name: w.has(f"marks/{n}/release.json"), "it never took its first marks")
        w.set_up()                                                       # 3. his first set-up
        w.every_job("set up")
        for name in SERVERS:
            for rel in LEAVES[name]:
                w.until(name, lambda r=rel: w.has(r), f"no {rel}", 120)
    finally:
        w.stop()
    return w


def test_every_circles_service_is_started(started):
    assert sorted(SERVERS + JOBS) == M.names(started.services) == sorted(LEAVES)


def test_every_way_the_jobs_script_starts_a_job_is_run():
    runs = job_runs()
    assert {n for n, _ in runs} == set(JOBS) and len(runs) == 1, runs


def test_every_job_ends_well_at_every_stage(started):
    for stage, name, r in started.jobs:
        # 4: it signed nothing and said what it waits for (frontdesk/job_status.py), as it should before the set-up
        waits = r.returncode == 4 and stage != "set up" and r.stdout.startswith(f"{name.split()[0]}: ")
        assert (r.returncode == 0 or waits) and "Traceback" not in r.stderr, \
            f"{name}, {stage}: {r.returncode}\n{r.stdout}{r.stderr}"
        if stage == "set up":
            assert "nothing signed" not in r.stdout, f"{name}, {stage}: {r.stdout}{r.stderr}"


def test_every_service_leaves_what_its_round_makes(started):
    assert [(n, x) for n in LEAVES for x in LEAVES[n] if not started.has(x)] == []
    assert [n for n in MARKED if not all(started.has(f"marks/{n}/{c}.json") for c in ("approvers", "askers", "release"))] == []


def test_no_service_reads_or_writes_where_compose_gives_it_nothing(started):
    assert started.refused() == []


# ------------------------------------------------------------------------------- each kind of fault, put back in

def _volume(services, name, has, new=None):
    """The one volume line of a service that has `has`, replaced by `new`, or taken out."""
    v = services[name]["volumes"]
    (i,) = [i for i, x in enumerate(v) if has in x]
    v[i:i + 1] = [new] if new else []


def _logs_but_one(s):
    _volume(s, "desk-export", ":/circles/log:ro", "${DATA_DIR}/circles/log/approvers:/circles/log/approvers:ro")


FAULTS = [
    # (what is wrong, the service, the change to compose, what the run says)
    ("a command without its word", "desk-export",
     lambda s: s["desk-export"].update(command=["/app/export.py"]), "exit 2"),
    ("no marks folder", "desk-export",
     lambda s: _volume(s, "desk-export", "/circles/marks/desk-export"),
     "desk-export writes /circles/marks: not mounted: the container's own root is read-only"),
    ("three logs missing", "desk-export", _logs_but_one,
     "desk-export reads /circles/log/askers: not mounted: it finds nothing"),
    ("the definitions missing", "desk-export", lambda s: _volume(s, "desk-export", "/circles/defs"),
     "desk-export reads /circles/defs/defs.json: not mounted: it finds nothing"),
    ("a folder mounted read-only", "desk-export",
     lambda s: _volume(s, "desk-export", ":/circles/release-head", "${DATA_DIR}/circles/release-head:/circles/release-head:ro"),
     "desk-export writes /circles/release-head/*: mounted read-only"),
    ("no writable /tmp for its heartbeat", "day-signer", lambda s: s["day-signer"].pop("tmpfs"),
     "day-signer writes /tmp/heartbeat: not mounted: the container's own root is read-only"),
    ("code the image lacks, not mounted", "desk-export",
     lambda s: _volume(s, "desk-export", "people_names.py"), "nothing signed"),
]


@pytest.mark.parametrize("what", FAULTS, ids=[f[0] for f in FAULTS])
def test_each_kind_of_fault_is_caught(started, tmp_path, what):
    """On a copy of the installation as run 1 left it, one service starts once from a compose file with one fault."""
    _, name, change, said = what
    services = copy.deepcopy(started.services)
    change(services)
    w, said_so = World(tmp_path / "copy", started.net, services), ""
    shutil.copytree(started.home, w.home, symlinks=True, ignore=shutil.ignore_patterns("roots", "calls.jsonl", "*.out"))
    if name in JOBS:
        r = w.job(name)
        code, said_so = r.returncode, r.stdout
    else:
        w.start(name)
        try:
            w.until(name, lambda: w.refused(name) or w.healthy(name), "it did nothing")
            code = 0
        except AssertionError:
            code = w.running[name].poll()
        w.stop()
    found = [f"exit {code}"] + ["nothing signed"] * ("nothing signed" in said_so) + [re.sub(r"/\.tmp-[^:]*", "/*", x) for x in w.refused(name)]
    assert said in found, found


def test_the_same_copy_without_a_fault_is_clean(started, tmp_path):
    """The control of the faults: the copy itself breaks nothing."""
    w = World(tmp_path / "copy", started.net)
    shutil.copytree(started.home, w.home, symlinks=True, ignore=shutil.ignore_patterns("roots", "calls.jsonl", "*.out"))
    for name in JOBS:
        r = w.job(name)
        assert r.returncode == 0 and "nothing signed" not in r.stdout, r.stdout + r.stderr
    assert w.refused() == [] and {n for n, *_ in w.calls()} == set(JOBS)
