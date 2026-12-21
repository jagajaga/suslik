# SPDX-License-Identifier: AGPL-3.0-only
"""Circles' scheduled jobs (scripts/circles-jobs.sh, frontdesk/job_status.py, scripts/desk-inputs.py): what starts
them on a main and on an experimental instance, what they start, and what shows when they stop. The crontab lines are
run as cron runs them: /bin/sh, a short PATH, none of our settings in the environment. scripts/stack is a stand-in that
writes down how it was called. Invented names and events only."""
import ast
import importlib.util
import inspect
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "frontdesk"))
import draftcheck as DC  # noqa: E402
import job_status as JS  # noqa: E402
from frontdesk_core_kit import Kit  # noqa: E402
from test_frontdesk_core import ready_ask  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


exp = load("experimental_jobs", "scripts/experimental.py")
DI = load("desk_inputs", "scripts/desk-inputs.py")

# scripts/stack and docker: a container is a file in containers/, its labels and "running" one line each. `run` makes it and
# removes it at its end, as `docker compose run --rm` does; a client that is killed leaves it, as the daemon would.
STACK = r"""#!/bin/sh
here="$(cd "$(dirname "$0")/.." && pwd)"
echo "$*" >> "$here/calls"
case "$1" in
  ps) [ -e "$here/down" ] || echo 0123abcd ;;
  run) id="$here/containers/c$$" was= act=
       for a in "$@"; do
         [ "$was" != --label ] || label="$a"
         [ -n "$act" ] || [ ! -x "$here/act/$a" ] || act="$here/act/$a"
         was="$a"
       done
       printf '%s\n' running "com.docker.compose.project=$COMPOSE_PROJECT_NAME" "$label" > "$id"
       rc=0; [ -z "$act" ] || "$act" || rc=$?
       [ -e "$here/keeps" ] || rm -f "$id"
       exit "$rc" ;;
esac
exit 0
"""
DOCKER = r"""#!/bin/sh
here="@ROOT@"
echo "$*" >> "$here/dockercalls"
[ ! -e "$here/nodocker" ] || { echo "Cannot connect to the Docker daemon" >&2; exit 1; }
verb="$1"; shift
case "$verb" in
  ps) all= want=
      while [ $# -gt 0 ]; do
        case "$1" in
          -aq) all=1 ;; -q) ;;
          --filter) case "$2" in label=*=*) want="$want ${2#label=}" ;; *) exit 64 ;; esac; shift ;;
          *) exit 64 ;;
        esac; shift
      done
      for c in "$here"/containers/*; do
        [ -e "$c" ] || continue
        [ -n "$all" ] || grep -qx running "$c" || continue
        for l in $want; do grep -qxF -e "$l" "$c" || continue 2; done
        basename "$c"
      done ;;
  rm) [ ! -e "$here/stuck" ] || exit 1
      for c in "$@"; do case "$c" in -*) ;; *) rm "$here/containers/$c" || exit 1 ;; esac; done ;;
  *) exit 64 ;;
esac
"""
LABEL = "me.jagajaga.suslik.circles-job"
PATH_LINE = "export PATH=/usr/local/bin:/usr/bin:/bin:$PATH\n"
EXPERIMENTAL = {"COMPOSE_PROFILES": "experimental-circles", "MODULES": "suslik", "SUSLIK_CIRCLES_DIR": "/circles",
                "STACK_LAYOUT": "hardened", "COMPOSE_PROJECT_NAME": "exp", "STACK_NET": "10.213.9",
                "EXPERIMENTAL_OF_PROJECT": "main", "EXPERIMENTAL_GATEWAY_PORT": "18793",
                "EXPERIMENTAL_MIN_FREE_GB": "0", "EXPERIMENTAL_MIN_MEMORY_LEFT_GB": "0"}


class Box:
    """A checkout with only what the jobs use, and a stand-in for scripts/stack."""

    def __init__(self, tmp: Path, **change):
        self.installed = None                         # the crontab: printed once, then it stays as it is
        self.root, self.data = tmp / "checkout", tmp / "exp" / "data"
        self.main = tmp / "main"                      # named in the settings, never made: no script may need it
        for f in ("config/instance_settings.sh", "config/instance_settings.py", "scripts/circles-jobs.sh",
                  "scripts/experimental.py", "frontdesk/dirty.py", "frontdesk/job_status.py"):
            (self.root / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / f, self.root / f)
        (self.root / "scripts" / "stack").write_text(STACK)
        (self.root / "scripts" / "stack").chmod(0o755)
        (self.root / "act").mkdir()
        (self.root / "containers").mkdir()
        (tmp / "bin").mkdir()
        (tmp / "bin" / "docker").write_text(DOCKER.replace("@ROOT@", str(self.root)))
        (tmp / "bin" / "docker").chmod(0o755)
        self.script(PATH_LINE, f'export PATH="{tmp / "bin"}":/usr/local/bin:/usr/bin:/bin\n')     # never the real one
        self.circles = self.data / "circles"
        (self.circles / "check-in").mkdir(parents=True)
        self.set({**EXPERIMENTAL, "DATA_DIR": str(self.data), "STATE_DIR": str(tmp / "exp" / "state"),
                  "OPENCLAW_CONFIG_DIR": str(tmp / "exp" / "home"), "SETUP_STATE_DIR": str(tmp / "exp" / "setup"),
                  "EXPERIMENTAL_OF_DATA_DIR": str(self.main / "data"),
                  "EXPERIMENTAL_OF_ASSISTANT_DIR": str(self.main / "home"),
                  "EXPERIMENTAL_OF_CALENDAR": str(self.main / "calendar-upcoming.jsonl"), **change})

    def script(self, old: str, new: str) -> None:
        p = self.root / "scripts" / "circles-jobs.sh"
        text = p.read_text()
        assert text.count(old) == 1, old
        p.write_text(text.replace(old, new))

    def container(self, name: str, job: str | None, project: str = "exp", running: bool = True) -> Path:
        p = self.root / "containers" / name
        p.write_text("\n".join([*(["running"] if running else []), f"com.docker.compose.project={project}",
                                *([f"{LABEL}={job}"] if job else [])]) + "\n")
        return p

    @property
    def containers(self) -> list:
        return sorted(p.name for p in (self.root / "containers").iterdir())

    def set(self, values: dict) -> None:
        self.values = values
        (self.root / "config" / "instance.env").write_text("".join(f"{k}={v}\n" for k, v in values.items()))

    def set_up(self) -> None:
        (self.circles / "anchor").mkdir(exist_ok=True)
        (self.circles / "anchor" / "genesis.cbor").write_bytes(b"x")

    def marks(self) -> None:
        import dirty
        for reader in ("desk-export", "draft-check"):
            for c in dirty.CHAINS:
                p = self.circles / "marks" / reader / f"{c}.json"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text('{"head": "h"}')
        for p, obj in (("release-head/head.json", {"obj": {"at": int(time.time() * 1000)}}),
                       ("desk/heads.json", {"heads": {c: "h" for c in dirty.CHAINS}})):
            (self.circles / p).parent.mkdir(exist_ok=True)
            (self.circles / p).write_text(json.dumps(obj))

    def act(self, service: str, sh: str) -> None:
        p = self.root / "act" / service
        p.write_text("#!/bin/sh\n" + sh)
        p.chmod(0o755)

    def lines(self) -> dict:
        """{subcommand: its crontab command}, from what cron-block prints in this checkout."""
        out = subprocess.run([sys.executable, "scripts/experimental.py", "cron-block"], cwd=self.root, text=True,
                             capture_output=True, check=True, env={"PATH": "/usr/bin:/bin"}).stdout
        block = out.split(exp.CRON_BEGIN + "\n", 1)[1].split(exp.CRON_END, 1)[0]
        return {re.search(r"experimental\.py (\S+)\)", x).group(1): x.split(None, 5)[5] for x in block.splitlines()}

    def cron(self, cmd: str) -> int:
        """One crontab line as cron runs it; 2 is a skip."""
        (self.root / "calls").unlink(missing_ok=True)
        self.installed = self.installed or self.lines()
        return subprocess.run(["/bin/sh", "-c", self.installed[cmd]], cwd="/", timeout=60, env={
            "HOME": "/nonexistent", "LOGNAME": "nobody", "SHELL": "/bin/sh", "PATH": "/usr/bin:/bin"}).returncode

    @property
    def calls(self) -> list:
        p = self.root / "calls"
        return p.read_text().splitlines() if p.exists() else []

    @property
    def runs(self) -> list:
        """What was started, without its label: that names this very job, each time."""
        out = []
        for c in self.calls:
            if c.startswith("ps "):
                continue
            job, what = re.search(rf" --label {re.escape(LABEL)}=(\S+) (.+)$", c).groups()
            assert job == {"desk-inputs names": "registry-names", "desk-inputs calendar": "calendar-horizon",
                           "desk-inputs calendar --accept": "calendar-horizon"}.get(what, what.split()[0]), c
            out.append(c.replace(f"--label {LABEL}={job} ", ""))
        return out

    def status(self, job: str) -> dict | None:
        p = self.circles / "jobs" / f"{job}.json"
        return json.loads(p.read_text()) if p.exists() else None

    def state(self, job: str, later_s: int = 0) -> str:
        return {r["job"]: r["state"] for r in JS.rows(str(self.circles), int(time.time() * 1000) + later_s * 1000)}[job]

    def log(self) -> str:
        p = self.data / "experimental" / "circles-jobs.log"
        return p.read_text() if p.exists() else ""


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


RUN = "run --rm --no-deps --pull never "


# ── who starts what ────────────────────────────────────────────────────────────────────────────────────────────────
def test_every_mode_has_a_timer_on_both_kinds_of_instance():
    """The modes are read from the script's own usage check, so a mode added without a timer fails here."""
    sh = (ROOT / "scripts" / "circles-jobs.sh").read_text()
    modes = {m.strip().split(":") [0]: m.strip().split(":")[1]
             for m in re.search(r'^  (\S+)\) ;;$', sh, re.M).group(1).split("|")}
    assert set(modes) == {"dirty", "horizon", "names"}
    import tomllib
    jobs = tomllib.loads((ROOT / "config" / "jobs.toml").read_text())["jobs"]
    timed = {j["run"][0].split()[1]: j["every"] for j in jobs.values() if j["run"][0].startswith("scripts/circles-jobs.sh")}
    assert timed == {"dirty": "1m", "horizon": "1h"} == {**timed} and {m for m, e in modes.items() if e == "*"} == set(timed)
    assert all(j["module"] == "circles" for j in jobs.values() if j["run"][0].startswith("scripts/circles-jobs.sh"))
    assert {exp.cron_mode(c) for c in exp.CRON} == set(modes)
    # every minute, and the calendar often enough that one failed copy never makes it older than the day signer takes
    assert exp.CRON == {"desk-dirty": "* * * * *", "names": "7,37 * * * *", "horizon": "12,42 * * * *"}


def test_the_crontab_lines_start_only_circles_own_three_jobs(box):
    """Never contour-label (it costs money and the owner has not approved its schedule) nor anything that runs it."""
    box.set_up()
    (box.circles / "check-in" / "a.json").write_text("{}")
    seen = set()
    for cmd in box.lines():
        assert box.cron(cmd) == 0
        seen |= set(box.runs)
    assert seen == {RUN + "desk-export", RUN + "draft-check /app/draftcheck.py --look", RUN + "desk-inputs names",
                    RUN + "desk-inputs calendar"}
    box.marks()
    assert box.cron("desk-dirty") == 0 and box.runs == [RUN + "draft-check"]
    code = "\n".join(x for x in (ROOT / "scripts" / "circles-jobs.sh").read_text().splitlines()
                     if not x.lstrip().startswith("#"))
    assert "contour" not in code and "seal" not in code
    # nor from Python: what each line reaches starts this one script, and no other process, docker's least of all
    started = []
    for fn in ("circles_job", "main"):
        tree = ast.parse(textwrap.dedent(inspect.getsource(getattr(exp, fn))))
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and n.args and isinstance(n.args[0], ast.List):
                started.append(ast.unparse(n.args[0]))
        if fn == "main":                                # the branch the three lines take, and nothing else in it
            (branch,) = [n for n in ast.walk(tree) if isinstance(n, ast.If) and ast.unparse(n.test) == "a.cmd in CRON"]
            assert [ast.unparse(x) for x in branch.body] == ["return circles_job(cron_mode(a.cmd), a.dry_run)"]
    assert started == ["[os.path.join(ROOT, 'scripts', 'circles-jobs.sh'), mode]"]
    used = {n.func.id for n in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(exp.circles_job))))
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert used == {"settings_problems", "current_settings", "_real", "get", "_inside", "print", "live_call", "disk_problem",
                    "int", "float", "open", "memory_problem", "mem_available", "mem_bytes", "runner"}


def test_the_block_is_marked_and_each_line_stands_alone(box):
    out = subprocess.run([sys.executable, "scripts/experimental.py", "cron-block"], cwd=box.root, text=True,
                         capture_output=True, check=True, env={"PATH": "/usr/bin:/bin"}).stdout
    how, block = out.split(exp.CRON_BEGIN)
    assert all(line.startswith("#") for line in how.splitlines()) and "crontab -l >" in how and "stop and say so" in how
    lines = block.split(exp.CRON_END)[0].strip().splitlines()
    assert len(lines) == 4 and block.rstrip().endswith(exp.CRON_END)
    assert [line.split(None, 5)[:5] for line in lines if "experimental.py trip-detect)" in line] == [
        ["50", "5", "*", "*", "*"]]
    for line in lines:
        assert "%" not in line and "/dev/null" not in line and f" mkdir -p {box.data}/experimental && (" in line
        assert "PATH=/usr/local/bin:/usr/bin:/bin python3" in line
        assert f"(cd {box.root} && " in line and line.endswith(f">>{box.data}/experimental/circles-cron.log 2>&1")
    with pytest.raises(ValueError):
        exp.cron_block("/srv/a b", "/srv/data")
    with pytest.raises(ValueError):
        exp.cron_block("/srv/a%b", "/srv/data")


# ── the minute job ─────────────────────────────────────────────────────────────────────────────────────────────────
def test_before_the_set_up_and_with_nothing_due_the_minute_job_looks_and_starts_nothing(box):
    assert box.cron("desk-dirty") == 0
    assert box.calls == [] and box.state("desk-dirty") == "ok" and box.state("draft-check") == "idle"
    box.set_up()
    box.marks()
    logged = box.log()
    assert box.cron("desk-dirty") == 0 and box.calls == [] and box.log() == logged      # an idle minute writes no line
    assert box.state("desk-dirty") == "ok"


def test_names_and_the_calendar_come_before_the_set_up_and_the_readers_within_a_minute_of_it(box):
    """Both are there when the owner sets circles up; only desk-export and draft-check need his genesis."""
    for cmd, what in (("names", "names"), ("horizon", "calendar")):
        assert box.cron(cmd) == 0 and box.runs == [RUN + f"desk-inputs {what}"]
    assert box.state("registry-names") == box.state("calendar-horizon") == "ok"
    assert box.cron("desk-dirty") == 0 and box.runs == []
    assert box.state("desk-export") == box.state("draft-check") == "idle" and JS.main(["show", str(box.circles)]) == 0
    box.set_up()
    assert box.state("desk-export") == "never" and JS.main(["show", str(box.circles)]) == 1
    assert box.cron("desk-dirty") == 0
    assert set(box.runs) == {RUN + "desk-export", RUN + "draft-check /app/draftcheck.py --look"}


def test_a_run_that_fails_or_only_waits_is_no_success(box):
    box.set_up()
    box.act("desk-export", 'echo "desk-export: 2 people"\n')
    assert box.cron("desk-dirty") == 0
    good = box.status("desk-export")
    assert good["rc"] == 0 and good["ok_at"] == good["at"] and box.state("desk-export") == "ok"
    box.act("desk-export", 'echo "desk-export: nothing signed: the graph cannot be read"; exit 4\n')
    assert box.cron("desk-dirty") == 0
    got = box.status("desk-export")
    assert got["ok_at"] == good["ok_at"] and got["at"] > good["at"] and got["failed_at"] is None
    assert box.state("desk-export") == "waiting" and got["why"] == "nothing signed: the graph cannot be read"
    assert box.state("desk-export", 3600) == "late"
    box.act("desk-export", "echo 'Traceback: a private text' >&2; exit 1\n")
    assert box.cron("desk-dirty") != 0
    got = box.status("desk-export")
    assert got["ok_at"] == good["ok_at"] and got["failed_at"] == got["at"] and box.state("desk-export") == "failed"
    assert got["failure"] == "exit 1"                                      # never a traceback's words
    assert box.status("desk-dirty")["rc"] == 0                             # the tick itself worked
    box.act("desk-export", "exit 0\n")
    failed = got["failed_at"]
    box.cron("desk-dirty")
    got = box.status("desk-export")
    assert box.state("desk-export") == "ok" and got["failure"] == "exit 1" and got["failed_at"] == failed < got["ok_at"]


def test_after_a_restore_the_readers_look_every_ten_minutes_or_when_something_was_signed(box):
    """They wait for the owner's signature, maybe for days: no container every minute, and none of it delays him."""
    import dirty
    box.set_up()
    box.marks()
    heads = box.circles / "desk" / "heads.json"
    for reader in ("desk-export", "draft-check"):
        (box.circles / "marks" / reader / "askers.json").unlink()
        (box.circles / "marks" / reader / "restored.json").write_text("{}")
    box.cron("desk-dirty")
    both = {RUN + "desk-export", RUN + "draft-check /app/draftcheck.py --look"}
    assert set(box.runs) == both
    box.cron("desk-dirty")
    assert box.runs == [] and box.state("desk-dirty") == "ok"
    (box.circles / "check-in" / "a.json").write_text("{}")                  # nor for a text: it could not be checked
    box.cron("desk-dirty")
    assert box.runs == []
    heads.write_text(json.dumps({"heads": {**json.loads(heads.read_text())["heads"], "release": "h2"}}))   # he signed
    box.cron("desk-dirty")
    assert set(box.runs) == both
    now = int(time.time() * 1000)
    ask = lambda t: dirty.held_after_restore(str(box.circles), "desk-export", str(heads), t)  # noqa: E731
    assert ask(now + 500_000) is True and ask(now + 700_000) is False and ask(now + 800_000) is True
    for c in dirty.CHAINS:                                                  # the marks are whole again: no pause
        (box.circles / "marks" / "desk-export" / f"{c}.json").write_text('{"head": "h"}')
    assert ask(now + 800_001) is False


def test_the_same_trouble_is_logged_once(box):
    box.set_up()
    box.act("desk-export", 'echo "desk-export: nothing signed: the graph cannot be read"; exit 4\n')
    for _ in range(3):
        box.cron("desk-dirty")
    assert box.log().count("the graph cannot be read") == 1
    (box.root / "down").touch()
    for _ in range(3):
        box.cron("desk-dirty")
    assert box.log().count("desk-core is not running") == 1


def test_a_log_that_is_too_long_is_put_aside_once(box):
    log = box.data / "experimental" / "circles-jobs.log"
    log.parent.mkdir(parents=True)
    log.write_text("x" * 1_000_001)
    (box.data / "experimental" / "circles-cron.log").write_text("y" * 1_000_001)
    box.set_up()
    box.cron("desk-dirty")
    assert log.stat().st_size < 10_000 and (log.parent / "circles-jobs.log.1").stat().st_size == 1_000_001
    assert (log.parent / "circles-cron.log").stat().st_size < 10_000


@pytest.mark.parametrize("why", ["stopped", "profile off", "circles off", "too little memory", "a call, if it waits"])
def test_a_minute_job_that_may_not_start_anything_starts_nothing(tmp_path, why):
    change = {"profile off": {"COMPOSE_PROFILES": ""}, "circles off": {"SUSLIK_CIRCLES_DIR": ""},
              "too little memory": {"EXPERIMENTAL_MIN_MEMORY_LEFT_GB": "100000"},
              "a call, if it waits": {"EXPERIMENTAL_CIRCLES_WAIT_FOR_CALL": "on"}}.get(why, {})
    box = Box(tmp_path, **change)
    box.set_up()
    if why == "stopped":
        (box.root / "down").touch()
    if why == "a call, if it waits":                      # `docker` says a call is on: PATH is the line's own, so
        p = box.root / "scripts" / "experimental.py"      # the stand-in goes into the script
        p.write_text(p.read_text().replace("\n    r = runner([\"docker\", \"exec\", f\"{project}",
                                           "\n    return project == 'main'\n    r = runner([\"docker\", \"exec\", f\"{project}", 1))
    for cmd in ("desk-dirty", "names", "horizon"):
        box.cron(cmd)
        assert box.runs == [], (why, cmd)
        job = {"desk-dirty": "desk-dirty", "names": "registry-names", "horizon": "calendar-horizon"}[cmd]
        if why in ("profile off", "circles off"):
            assert box.status(job) is None
        else:                                             # it shows with its reason, and after a while as late
            got = box.status(job)
            assert got["rc"] == 2 and got["why"] and got["ok_at"] is None and got["failed_at"] is None
            assert box.state(job) == "late"


def test_by_default_a_live_call_stops_nothing(box):
    """The owner's answer would wait for the whole call; each job is one capped container that calls no model."""
    p = box.root / "scripts" / "experimental.py"
    p.write_text(p.read_text().replace("def live_call(", "def live_call(*a, **k):\n    raise SystemExit(9)\n\n\ndef _x(", 1))
    box.set_up()
    assert box.cron("desk-dirty") == 0 and RUN + "desk-export" in box.runs


def test_a_run_during_a_deploy_fails_alone_and_the_next_one_works(box):
    """The new version's image is not here yet: `--pull never` fails at once, nothing is fetched or built."""
    box.set_up()
    box.act("desk-export", "echo 'Error response from daemon: No such image' >&2; exit 125\n")
    box.cron("desk-dirty")
    assert box.state("desk-export") == "failed" and all("--pull never" in r for r in box.runs)
    assert not any(r.split()[0] in ("up", "pull", "build", "create") for r in box.runs)
    box.act("desk-export", "exit 0\n")
    box.cron("desk-dirty")
    assert box.state("desk-export") == "ok"


def test_a_job_that_runs_is_not_started_twice_and_holds_up_no_other(box):
    box.set_up()
    (box.circles / "check-in" / "a.json").write_text("{}")
    box.act("desk-export", f"""[ ! -e {box.root}/started ] || exit 0           # a second one, which must not be
touch {box.root}/started; while [ ! -e {box.root}/go ]; do sleep 0.05; done\n""")
    first = subprocess.Popen(["/bin/sh", "-c", box.lines()["desk-dirty"]], cwd="/", env={"PATH": "/usr/bin:/bin"})
    try:
        end = time.time() + 30
        while not ((box.root / "started").exists() and box.status("draft-check")):      # beside the long export
            assert time.time() < end and first.poll() is None
            time.sleep(0.05)
        for cmd in ("desk-dirty", "horizon", "names"):
            assert box.cron(cmd) == 0
            if cmd == "desk-dirty":
                assert RUN + "desk-export" not in box.runs and any("draft-check" in r for r in box.runs)
        assert box.status("calendar-horizon")["rc"] == 0 and box.status("registry-names")["rc"] == 0
        assert box.status("desk-dirty")["rc"] == 0 and box.status("desk-export") is None
    finally:
        (box.root / "go").touch()
        assert first.wait(30) == 0
    assert box.status("desk-export")["rc"] == 0


def test_a_job_past_its_time_limit_is_ended_and_counts_as_failed(box):
    box.script("RUN_S=900\n", "RUN_S=0.3\n")
    box.set_up()
    box.act("desk-export", "exec sleep 30\n")
    t0 = time.time()
    box.cron("desk-dirty")
    assert time.time() - t0 < 20
    got = box.status("desk-export")
    assert got["rc"] == 124 and box.state("desk-export") == "failed"
    assert got["failure"] == "timed out; its container was stopped and removed" and box.containers == []
    box.act("desk-export", "exit 0\n")
    box.cron("desk-dirty")
    assert box.state("desk-export") == "ok"


# ── an owner's own text: desk-core and draft-check are the real ones ───────────────────────────────────────────────
NEWER = 'if [ "$f" -nt "$out" ] || [ "$f" -ot "$out" ]; then'


def checks_it(box) -> bool:
    """One turn of the minute job: whether it started draft-check for a text."""
    assert box.cron("desk-dirty") == 0
    assert box.runs.count(RUN + "draft-check") == sum("draft-check" in r for r in box.runs) <= 1, box.runs
    return RUN + "draft-check" in box.runs


def own_texts(box) -> dict:
    """What the script did at each step: an own text waits, is checked, is edited and is checked again."""
    kit = Kit(box.data)
    a = ready_ask(kit)
    kit.draft_check_ready()
    kit.draft_check()                                                  # its first look, which needs no text
    seen = {"no text": checks_it(box)}
    kit.ask_check(a, "Sorry, I am busy that day.")
    seen["a text"] = checks_it(box)
    kit.draft_check()
    seen["its verdict, not collected yet"] = checks_it(box)
    assert kit.check_state(a) == ("done", "proceed")
    seen["collected"] = checks_it(box)
    kit.clock.t += 60_000
    kit.ask_check(a, "Sorry, that day does not work.")
    seen["an edited text"] = checks_it(box)
    kit.draft_check()
    seen["the edited text's verdict"] = checks_it(box)
    assert kit.check_state(a) == ("done", "proceed")
    return seen


WANT = {"no text": False, "a text": True, "its verdict, not collected yet": False, "collected": False,
        "an edited text": True, "the edited text's verdict": False}


def test_a_run_starts_for_each_own_text_and_only_while_it_has_no_verdict(box):
    assert own_texts(box) == WANT


@pytest.mark.parametrize("broken", [
    'if [ ! -e "$out" ]; then',                      # an ask's second text starts nothing (the fault this replaced)
    "if true; then",                                 # a run every minute until desk-core has collected the verdict
], ids=["one verdict per ask", "a run every minute"])
def test_the_rule_for_own_texts_can_fail(box, broken):
    box.script(NEWER, broken)
    assert own_texts(box) != WANT


def test_a_run_starts_for_a_text_sent_while_the_last_run_was_writing(box, monkeypatch):
    """The verdict's file is written after the second text's, yet answers the first: the script goes by the request a
    verdict answers, not by which file was written last."""
    kit, real = Kit(box.data), DC.verdict
    a = ready_ask(kit)
    kit.draft_check_ready()
    kit.draft_check()
    kit.ask_check(a, "Sorry, I am busy that day.")

    def meanwhile(*args, **kw):
        kit.ask_check(a, "Sorry, that day does not work.")
        return real(*args, **kw)

    monkeypatch.setattr(DC, "verdict", meanwhile)
    assert kit.draft_check()["checked"] == 1
    monkeypatch.undo()
    assert checks_it(box)
    assert kit.draft_check()["checked"] == 1 and kit.check_state(a) == ("done", "proceed")


# ── what a run leaves behind ───────────────────────────────────────────────────────────────────────────────────────
JOB_OF = {"desk-dirty": ("desk-export", "desk-export"), "names": ("registry-names", "desk-inputs"),
          "horizon": ("calendar-horizon", "desk-inputs")}


@pytest.mark.parametrize("cmd", JOB_OF)
def test_a_client_that_dies_at_once_leaves_no_container_and_is_a_failure(box, cmd):
    """`docker compose run` is killed (out of memory, say) and the daemon lets its container go on."""
    job, service = JOB_OF[cmd]
    box.set_up()
    box.act(service, 'kill -9 "$PPID"\n')
    assert box.cron(cmd) != 0 and box.containers == []
    got = box.status(job)
    assert got["rc"] == 137 and got["ok_at"] is None and box.state(job) == "failed"
    assert got["failure"] == "its start ended (exit 137) before its container, which was stopped and removed"
    box.act(service, "exit 0\n")
    assert box.cron(cmd) == 0 and box.state(job) == "ok" and box.containers == []


def test_a_client_that_ends_well_while_its_container_runs_is_no_success(box):
    box.set_up()
    (box.root / "keeps").touch()
    assert box.cron("desk-dirty") != 0 and box.containers == []
    assert box.status("desk-export")["rc"] == 1 and box.state("desk-export") == "failed"


@pytest.mark.parametrize("running", [True, False], ids=["it still runs", "it has stopped"])
@pytest.mark.parametrize("cmd", JOB_OF)
def test_a_leftover_is_gone_before_the_next_start_and_nothing_else_is_touched(box, cmd, running):
    """From an earlier turn or from before a restart of the machine; also one that was made and never started."""
    job, service = JOB_OF[cmd]
    box.set_up()
    box.container("left1", job, running=running)
    box.container("left2", job, running=running)
    others = [box.container("theirs", job, project="main").name, box.container("service", None).name,
              box.container("other-job", next(j for j, _ in JOB_OF.values() if j != job)).name,
              box.container("alike", job, project="exp2").name, box.container("alike-job", job + "-2").name]
    box.act(service, f"ls {box.root}/containers > {box.root}/seen\n")
    assert box.cron(cmd) == 0 and box.state(job) == "ok"
    seen = set((box.root / "seen").read_text().split())
    assert not seen & {"left1", "left2"} and seen > set(others) and box.containers == sorted(others)
    assert f"removed a container of {job} that an earlier run left" in box.log()


@pytest.mark.parametrize("why", ["it cannot be removed", "docker does not answer", "no project name"])
def test_with_a_leftover_that_may_still_be_there_nothing_is_started(box, why):
    box.set_up()
    box.container("left", "desk-export")
    if why == "it cannot be removed":
        (box.root / "stuck").touch()
        box.script("|| sleep 1", "|| sleep 0")
    elif why == "docker does not answer":
        (box.root / "nodocker").touch()
    else:
        box.script("\nmode=", "\nCOMPOSE_PROJECT_NAME=\nmode=")
    for _ in range(3):                                                      # it never piles up
        assert box.cron("desk-dirty") != 0 and box.containers == ["left"]
        assert not any("desk-export" in r for r in box.runs)
    assert box.state("desk-export") == "failed" and "nothing is started" in box.status("desk-export")["failure"]
    if why == "no project name":
        assert not (box.root / "dockercalls").exists()


def test_only_containers_found_by_both_labels_are_ever_named_to_docker(box):
    box.set_up()
    box.container("left", "registry-names", running=False)
    for cmd in JOB_OF:
        assert box.cron(cmd) == 0
    calls = (box.root / "dockercalls").read_text().splitlines()
    for c in calls:
        if c != "rm -f -v left":
            assert re.fullmatch(rf"ps -a?q --filter label=com\.docker\.compose\.project=exp --filter label={re.escape(LABEL)}=\S+", c), c
    assert calls.count("rm -f -v left") == 1


def test_a_start_that_fails_shows_through_the_age_alone(box):
    """Cron stopped, or python is gone: nothing writes a file, so its age, or that there is none, is the alarm."""
    assert box.state("desk-dirty") == "never" and box.state("calendar-horizon") == "never"
    assert box.state("registry-names") == "never"
    box.set_up()
    box.marks()
    box.cron("desk-dirty")
    assert box.state("desk-dirty", 200) == "ok" and box.state("desk-dirty", 400) == "late"
    (box.root / "frontdesk" / "job_status.py").write_text("raise SystemExit(1)\n")
    was = box.status("desk-dirty")
    assert box.cron("desk-dirty") != 0 and box.status("desk-dirty") == was


def test_a_deleted_folder_stops_no_later_run(box):
    """A new set-up or a clean-up may remove the logs' folder or circles/jobs: the next turn runs and writes again, and
    until then the missing file is the alarm."""
    box.set_up()
    for gone in (box.data / "experimental", box.circles / "jobs"):
        assert box.cron("desk-dirty") == 0 and gone.exists()
        shutil.rmtree(gone)
        if gone.name == "jobs":
            assert box.state("desk-dirty") == box.state("desk-export") == "never"
            assert JS.main(["show", str(box.circles)]) == 1
        assert box.cron("desk-dirty") == 0 and RUN + "desk-export" in box.runs
        assert box.state("desk-dirty") == box.state("desk-export") == "ok"
        assert (box.data / "experimental" / "circles-cron.log").exists()


def test_settings_that_point_at_the_main_instance_are_refused(tmp_path):
    box = Box(tmp_path)
    box.set_up()
    box.installed = box.lines()
    box.set({**box.values, "EXPERIMENTAL_OF_DATA_DIR": str(box.data)})
    assert box.cron("desk-dirty") == 1 and box.calls == []
    box.set({**box.values, "EXPERIMENTAL_OF_DATA_DIR": str(tmp_path / "main" / "data")})
    theirs = tmp_path / "main" / "data" / "circles"
    theirs.mkdir(parents=True)
    shutil.rmtree(box.circles)
    box.circles.symlink_to(theirs)                        # DATA_DIR is its own, circles in it is not
    assert box.cron("names") == 1 and box.calls == [] and list(theirs.iterdir()) == []


# ── a main instance: the scheduler, its own settings ───────────────────────────────────────────────────────────────
def test_on_a_main_instance_the_jobs_use_the_host_s_folder_and_fetch_the_calendar_themselves(tmp_path):
    """SUSLIK_CIRCLES_DIR is the folder inside the gateway's container (/circles): here it only says circles is on."""
    box = Box(tmp_path)
    keep = {k: v for k, v in box.values.items() if not k.startswith("EXPERIMENTAL") and k != "COMPOSE_PROFILES"}
    for on in ({"MODULES": "suslik,circles", "SUSLIK_CIRCLES_DIR": ""}, {"MODULES": "suslik", "SUSLIK_CIRCLES_DIR": "/circles"}):
        box.set({**keep, **on})
        box.set_up()
        shutil.rmtree(box.circles / "jobs", ignore_errors=True)
        (box.root / "calls").unlink(missing_ok=True)
        (box.root / "scripts" / "calendar-export.py").write_text(
            "import sys\nprint('calendar-horizon:', *sys.argv[1:])\nopen(%r, 'w').write(' '.join(sys.argv[1:]))\n" % str(box.root / "fetched"))
        go = lambda m: subprocess.run(["scripts/circles-jobs.sh", m], cwd=box.root, env={"PATH": "/usr/bin:/bin"}, timeout=60).returncode  # noqa: E731
        assert go("dirty") == 0 and RUN + "desk-export" in box.runs
        assert box.status("desk-export")["rc"] == 0
        assert go("horizon") == 0 and (box.root / "fetched").read_text() == f"--horizon 366 --out {box.circles}/calendar"
        assert box.status("calendar-horizon")["rc"] == 0
        assert go("names") == 2 and go("label") == 2
    box.set({**keep, "MODULES": "suslik", "SUSLIK_CIRCLES_DIR": ""})
    (box.root / "calls").unlink()
    assert go("dirty") == 0 and box.calls == []


def test_the_names_row_is_left_out_only_where_the_snapshot_comes_another_way(box):
    (box.circles / "registry").mkdir()
    (box.circles / "registry" / "names.json").write_text("{}")
    assert "registry-names" not in {r["job"] for r in JS.rows(str(box.circles), 1)}
    JS.write(str(box.circles), "registry-names", 0)
    assert "registry-names" in {r["job"] for r in JS.rows(str(box.circles), int(time.time() * 1000))}


def test_the_status_lines_name_every_trouble(tmp_path, capsys):
    c = str(tmp_path)
    assert JS.main(["show", c]) == 1
    assert "desk-dirty: has never run" in capsys.readouterr().out
    for job in JS.JOBS:
        assert JS.main(["write", c, job, "0"]) == 0
    assert JS.main(["show", c]) == 0
    JS.write(c, "desk-export", 1, "x\ndesk-export: broken\n")
    capsys.readouterr()
    assert JS.main(["show", c]) == 1 and "desk-export: failed, broken; last succeeded 0 min ago" in capsys.readouterr().out
    with pytest.raises(ValueError):
        JS.write(c, "../x", 0)
    with open(tmp_path / "jobs" / "desk-dirty.json", "w") as f:
        f.write("{")
    assert JS.rows(c, 1)[0]["state"] == "never"                          # an unreadable file is no success
    JS.write(c, "desk-dirty", 0, now_ms=10 ** 13)
    assert JS.rows(c, 10 ** 12)[0]["state"] == "late"                    # nor is a time still to come


# ── the main instance's files, read-only ───────────────────────────────────────────────────────────────────────────
def test_only_the_container_reads_the_main_instance_and_only_through_read_only_mounts(box):
    svc = yaml.load((ROOT / "stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml").read_text(),
                    type("L", (yaml.SafeLoader,), {"yaml_constructors": {**yaml.SafeLoader.yaml_constructors,
                         "!override": lambda ld, n: ld.construct_sequence(n)}}))["services"]["desk-inputs"]
    main = [v for v in svc["volumes"] if isinstance(v, dict)]
    assert {v["source"] for v in main} == {"${EXPERIMENTAL_OF_ASSISTANT_DIR:?}/people-registry", "${EXPERIMENTAL_OF_CALENDAR:-/dev/null}",
                                            "${EXPERIMENTAL_OF_CALENDAR_SETTINGS:-/dev/null}"}
    assert {v["target"] for v in main} == {f"{DI.MAIN}/people-registry", f"{DI.MAIN}/calendar-upcoming.jsonl",
                                            f"{DI.MAIN}/calendar-settings.json"}
    assert all(v["type"] == "bind" and v["read_only"] is True and v["bind"] == {"create_host_path": False} for v in main)
    rest = [v for v in svc["volumes"] if isinstance(v, str)]
    assert not any("EXPERIMENTAL_OF" in v for v in rest)
    assert {v.split(":")[-1] for v in rest if not v.endswith(":ro")} == {"/circles/registry", "/circles/calendar"}
    assert svc["network_mode"] == "none" and svc["read_only"] is True and "build" not in svc and svc["profiles"] == ["jobs"]
    assert svc["cap_drop"] == ["ALL"] and svc["mem_limit"] == svc["memswap_limit"] == "512m" and svc["cpus"] == 1
    # the host's scripts work where those files do not even exist: they never open them
    assert not box.main.exists()
    assert box.cron("names") == 0 and box.cron("horizon") == 0 and not box.main.exists()


def registry(path: Path, names) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA wal_autocheckpoint=0")
    db.execute("CREATE TABLE person (id TEXT, status TEXT, merged_into TEXT, is_owner INTEGER)")
    db.execute("CREATE TABLE alias (person_id TEXT, norm TEXT)")
    db.commit()
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for i, (name, own) in enumerate(names):
        db.execute("INSERT INTO person VALUES (?, 'active', NULL, ?)", (f"p_{i}", own))
        db.execute("INSERT INTO alias VALUES (?, ?)", (f"p_{i}", name))
    db.commit()
    return db


def shape(d: Path) -> dict:
    return {str(p.relative_to(d)): (p.stat().st_mtime_ns, p.read_bytes()) for p in sorted(d.rglob("*")) if p.is_file()}


def test_reading_the_registry_leaves_nothing_beside_it_and_misses_no_new_name(tmp_path):
    """The newest names are still in the write-ahead log; the main instance has the database open. Nothing in its folder
    is made, changed or removed, also when nobody has it open and there is no -shm."""
    main, circles = tmp_path / "main", tmp_path / "circles"
    db = registry(main / "people-registry" / "people.db", [("alex invented", 1), ("dana invented", 0)])
    before = shape(main)
    assert "people-registry/people.db-wal" in before
    assert DI.names(str(main), str(circles)) == "1 names"
    got = json.loads((circles / "registry" / "names.json").read_text())
    assert got["others"] == ["dana invented"] and got["owner"] == ["alex invented"]
    assert shape(main) == before
    db.close()
    for f in ("people.db-wal", "people.db-shm"):
        (main / "people-registry" / f).unlink(missing_ok=True)
    before = shape(main)
    assert DI.names(str(main), str(circles)) == "1 names" and shape(main) == before and len(before) == 1


def test_a_registry_that_is_gone_empty_or_moving_is_no_snapshot(tmp_path, monkeypatch):
    main, circles = tmp_path / "main", tmp_path / "circles"
    with pytest.raises(DI.Refused):
        DI.names(str(main), str(circles))
    db = registry(main / "people-registry" / "people.db", [("alex invented", 1)])
    with pytest.raises(DI.Refused):                                      # it would let every name pass
        DI.names(str(main), str(circles))
    monkeypatch.setattr(DI.time, "sleep", lambda s: None)
    real = shutil.copyfile

    def moving(a, b):
        real(a, b)
        db.execute("INSERT INTO alias VALUES ('p_0', ?)", (str(time.time_ns()),))
        db.commit()
    monkeypatch.setattr(DI.shutil, "copyfile", moving)
    with pytest.raises(DI.Refused, match="kept changing"):
        DI.names(str(main), str(circles))
    assert not (circles / "registry").exists()


def test_the_calendar_copy_is_refused_when_the_main_export_stopped(tmp_path):
    """What the copy lacks is tests/test_desk_inputs.py's."""
    main, circles = tmp_path / "main", tmp_path / "circles"
    main.mkdir()
    with pytest.raises(DI.Refused, match="cannot be read"):
        DI.calendar(str(main), str(circles), time.time())
    (main / "calendar-upcoming.jsonl").write_text("")
    (main / "calendar-settings.json").write_text(json.dumps({
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()), "time_zones": {"personal": "UTC"}}))
    with pytest.raises(DI.Refused, match="4 h old"):
        DI.calendar(str(main), str(circles), time.time() + 4 * 3600 + 5)
    assert not circles.exists()
    DI.calendar(str(main), str(circles), time.time())
    assert json.loads((circles / "calendar" / "calendars.json").read_text())["calendars"] == []


def test_the_list_of_accounts_is_mounted_from_beside_the_events(box):
    """One setting names both files of the main instance's export; the script only builds the second one's name."""
    box.act("desk-inputs", f'echo "$EXPERIMENTAL_OF_CALENDAR_SETTINGS" > {box.root}/second\n')
    assert box.cron("horizon") == 0
    assert (box.root / "second").read_text().strip() == str(box.main / "calendar-settings.json")
    box.set({**box.values, "EXPERIMENTAL_OF_CALENDAR": ""})
    assert box.cron("horizon") == 0 and (box.root / "second").read_text().strip() == ""    # /dev/null, which is refused


def test_one_plain_command_accepts_a_calendar_removed_on_purpose(box):
    run = lambda: subprocess.run([sys.executable, "scripts/experimental.py", "accept-calendars"], cwd=box.root,  # noqa: E731
                                 env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
    r = run()
    assert box.runs == [RUN + "desk-inputs calendar --accept"] and "calendar-horizon: ok" in r.stdout
    assert box.cron("horizon") == 0 and box.runs == [RUN + "desk-inputs calendar"]             # cron's never accepts
    (box.circles / "calendar").mkdir()
    (box.circles / "calendar" / "incomplete.json").write_text('{"accounts": ["side"], "calendars": []}')
    r = run()
    assert r.returncode == 1 and "python3 scripts/experimental.py accept-calendars" in r.stdout


def test_the_doctor_shows_the_jobs_where_the_front_desk_is_a_profile(box, monkeypatch, capsys):
    """An experimental instance has circles in no module list and no scheduler: the doctor still checks it there, and
    fails while a job it needs never succeeded."""
    ins = load("installer_jobs", "scripts/installer.py")
    settings = dict(box.values)
    monkeypatch.setattr(ins, "refuse_legacy", lambda: None)
    monkeypatch.setattr(ins, "settings_now", lambda: settings)
    monkeypatch.setattr(ins, "service_states", dict)
    monkeypatch.setattr(ins, "stack", lambda *a, **k: subprocess.CompletedProcess(a, 0, "desk-gate: follows\n", ""))
    monkeypatch.setattr(ins, "doctor_jobs", lambda *a: pytest.fail("no scheduler here"))
    assert ins.cmd_doctor(["circles"]) == 1
    out = capsys.readouterr().out
    assert "not switched on" not in out and "desk-dirty: has never run" in out and "calendar-horizon: has never run" in out
    box.set_up()
    for cmd in ("desk-dirty", "names", "horizon"):
        assert box.cron(cmd) == 0
    assert ins.cmd_doctor(["circles"]) == 0 and "desk-export: ok" in capsys.readouterr().out
    settings["COMPOSE_PROFILES"] = ""
    ins.cmd_doctor(["circles"])
    assert "not switched on" in capsys.readouterr().out


@pytest.mark.parametrize("settings, runs", [
    ("SUSLIK_CIRCLES_DIR=/circles\n", False),                          # circles on, trips not turned on: the default
    ("SUSLIK_CIRCLES_DIR=/circles\nSUSLIK_TRIP_DETECT=0\n", False),
    ("SUSLIK_CIRCLES_DIR=\nSUSLIK_TRIP_DETECT=1\n", False),            # circles off
    ("SUSLIK_CIRCLES_DIR=/circles\nSUSLIK_TRIP_DETECT=1\n", True),
], ids=["by default", "turned off", "circles off", "turned on"])
def test_trip_detect_runs_only_where_he_turned_it_on(tmp_path, settings, runs):
    """scripts/trip-detect.sh finds his trips only where circles is on and he turned it on (SUSLIK_TRIP_DETECT=1):
    off until his app has "Not right?". A run that may start opens its lock (held here, so nothing more starts)."""
    import fcntl
    for f in ("scripts/trip-detect.sh", "config/instance_settings.sh"):
        (tmp_path / f).parent.mkdir(exist_ok=True)
        shutil.copy(ROOT / f, tmp_path / f)
    (tmp_path / "config" / "instance.env").write_text(settings)
    (tmp_path / "data").mkdir()
    lock = tmp_path / "data" / ".trip-detect.lock"
    lock.write_text("untouched")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    with open(lock, "r+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        r = subprocess.run(["bash", str(tmp_path / "scripts" / "trip-detect.sh")], env=env, capture_output=True,
                           text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert (lock.read_text() == "") is runs
    assert not (tmp_path / "data" / "trip-detect.log").exists()
