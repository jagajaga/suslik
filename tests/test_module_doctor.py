# SPDX-License-Identifier: AGPL-3.0-only
"""The module doctor (selfadmin/modcare.py, scripts/module_doctor.py): the assistant diagnoses one of the owner's own
modules without approval, and every change goes through one approval card, is done by the host job, checked, and
rolled back by itself when the module does not answer after it. A fake module that leaks processes stands in for the
incident of 2026-12-02. Docker is a recorder; every name and key is invented."""
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.join(ROOT, "tests"))

import liveness  # noqa: E402
import module_doctor as md  # noqa: E402
from selfadmin import execute, modcare, store  # noqa: E402
from test_selfadmin import FakeHost, decide, env, send  # noqa: E402,F401 - env is the fixture

SECRET = "sk-live-" + "Q" * 40
PROJ = "proj"


def docker_leaking(argv):
    """Docker as self-admin sees it through the proxy: demo-mcp runs 498 processes of its 512 (12 when it started)."""
    if argv[:2] == ["docker", "ps"]:
        if any("suslik.owner-module=demo" in a for a in argv) or argv[-1].endswith('"suslik.owner-module"}}') \
                or any(a == "label=suslik.owner-module" for a in argv):
            return 0, f"{PROJ}-demo-mcp-1\trunning\tUp 18 hours\tlocalhost/suslik-owner/demo-mcp:local\tdemo-mcp\tdemo\n"
        return 0, ""
    if argv[:2] == ["docker", "inspect"]:
        return 0, ("2026-12-01T10:00:00Z\t0\t512\t1073741824\tsha256:0123456789abcdef0123\t\t0\tfalse\t3\t"
                   '["python3", "/app/doctor.py"]\n')
    if argv[:2] == ["docker", "stats"]:
        return 0, "498\t900MiB / 1GiB\t3.50%\n"
    if argv[:2] == ["docker", "logs"]:
        return 0, f"started chromium\nauth Bearer {SECRET}\nchromium did not exit\n"
    if argv[:2] == ["docker", "exec"]:
        return 0, "browsers open: 247\n"
    if argv[:3] == ["docker", "image", "inspect"]:
        return 1, "No such image"
    return None


@pytest.fixture
def doc(env, monkeypatch):
    monkeypatch.setenv("OWNER_MODULES", "demo")
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", PROJ)
    store.settings.reload()
    env.host = FakeHost(docker_leaking)
    state = os.path.join(execute.base_state())
    os.makedirs(state, exist_ok=True)
    with open(os.path.join(state, "liveness.json"), "w") as f:
        json.dump({"services": {"demo-mcp": {"fails": 2, "why": "its MCP server failed a tools/list: no answer"}},
                   "history": [{"at": 1, "service": "demo-mcp", "event": "restarted", "why": "x", "by": "liveness"},
                               {"at": 2, "service": "demo-mcp", "event": "restarted", "why": "x", "by": "liveness"}]}, f)
    compose = os.path.join(store.ROOT, "state", "owner-modules")
    monkeypatch.setenv("STATE_DIR", str(env.tmp / "stackstate"))
    store.settings.reload()
    os.makedirs(env.tmp / "stackstate" / "owner-modules")
    with open(env.tmp / "stackstate" / "owner-modules" / "compose.json", "w") as f:
        json.dump({"services": {"demo-mcp": {"image": "localhost/suslik-owner/demo-mcp:local", "mem_limit": "1g",
                                             "pids_limit": 512, "environment": {"LOG_LEVEL": "info"}, "build": {}}}}, f)
    assert compose
    return env


def queued() -> list[dict]:
    q = os.path.join(modcare.root(), "queue")
    return [json.load(open(os.path.join(q, n))) for n in sorted(os.listdir(q))] if os.path.isdir(q) else []


# ----------------------------------------------------------------------------- self-admin: diagnose and approval

def test_diagnose_finds_the_leak_in_plain_words_without_approval_and_shows_no_secret(doc):
    _, res = send(doc, "module.diagnose", {"name": "demo"}, reason="")
    assert res["ok"], res
    assert "498 processes" in res["message"] and "leak" in res["message"]
    c = res["data"]["containers"][0]
    assert c["usage"]["pids"] == 498 and c["inspect"]["pids_limit"] == 512 and c["inspect"]["version"] == "3"
    assert "browsers open: 247" in c["doctor"]                       # the module's own check ran
    assert any("failed its last 2 liveness" in f for f in c["findings"])
    assert any("restarted 2 times" in f for f in c["findings"])
    assert SECRET not in json.dumps(res) and "chromium did not exit" in c["log"]
    assert queued() == []                                          # a read changes nothing


def test_a_stack_service_is_not_a_module_the_doctor_may_touch(doc):
    for name in ("graph-tools", "openclaw-gateway", "selfadmin"):
        _, res = send(doc, "module.restart", {"name": name})
        assert res["state"] == "rejected" and queued() == []


def test_restart_waits_for_the_owner_then_is_queued_for_the_host(doc):
    rid, res = send(doc, "module.restart", {"name": "demo"}, reason="it runs 498 processes and stopped answering")
    assert res["state"] == "pending" and queued() == []
    pend = json.load(open(os.path.join(modcare.root(), "pending.json")))["modules"]["demo"]
    assert pend[0]["id"] == rid and "restart the module demo" in pend[0]["sentence"]
    out = decide(doc, rid)
    assert out["ok"], out
    (task,) = queued()
    assert task["action"] == "restart" and task["module"] == "demo" and "the owner" in task["by"]
    assert "498 processes" in task["why"]


def test_a_settings_change_shows_its_diff_on_the_card_and_is_undone_by_a_rollback(doc):
    rid, res = send(doc, "module.settings", {"name": "demo", "container": "demo-mcp", "field": "env.LOG_LEVEL",
                                             "value": "debug"}, reason="see why the browser does not close")
    assert res["state"] == "pending"
    diff = open(os.path.join(store.panel_dir(), "diffs", f"mod-{rid}.diff")).read()
    assert "-  env.LOG_LEVEL: info" in diff and "+  env.LOG_LEVEL: debug" in diff
    view = json.load(open(os.path.join(store.panel_dir(), "view.json")))
    item = next(p for p in view["pending"] if p["id"] == rid)
    assert item["module"] == "demo" and item["diff"] == f"mod-{rid}"
    assert decide(doc, rid)["ok"]
    (task,) = queued()
    assert task["action"] == "settings" and task["args"] == {"container": "demo-mcp", "field": "env.LOG_LEVEL", "value": "debug"}
    os.remove(os.path.join(modcare.root(), "queue", f"{task['id']}.json"))
    undo = store.load_json(store.spath("undo", f"{rid}.json"), None)
    assert undo["kind"] == "module-care" and undo["action"] == "rollback"
    rid2, res = send(doc, "module.rollback", {"name": "demo"}, reason="debug logging was too loud")
    assert res["state"] == "pending" and decide(doc, rid2)["ok"]
    assert [t["action"] for t in queued()] == ["rollback"]


def test_a_limit_out_of_range_or_an_unpinned_image_is_refused_before_the_owner_is_asked(doc):
    for field, value in (("pids", "9"), ("memory", "lots"), ("image", "example/app:latest")):
        _, res = send(doc, "module.settings", {"name": "demo", "container": "demo-mcp", "field": field, "value": value})
        assert res["state"] == "failed", res
    _, res = send(doc, "module.update", {"candidate": "abcdef012345"})
    assert res["state"] == "failed" and "no candidate" in res["message"]


def test_one_waiting_task_per_module(doc):
    rid, _ = send(doc, "module.recreate", {"name": "demo"}, reason="a restart did not help, start it fresh")
    assert decide(doc, rid)["ok"]
    rid, _ = send(doc, "module.restart", {"name": "demo"}, reason="and restart it as well please")
    out = decide(doc, rid)
    assert not out["ok"] and "already waiting" in out["message"] and len(queued()) == 1


# ----------------------------------------------------------------------------- the host job

DEF = {"id": "demo", "version": 3, "title": "Demo", "blurb": "A fake module whose browser processes pile up.",
       "containers": [{"name": "demo-mcp", "build": {"context": "src"}, "environment": {"LOG_LEVEL": "info"},
                       "test": ["python3", "-m", "unittest"], "mounts": [{"source": "session", "target": "/session"}]}]}


class Docker:
    """Docker on the host: images by reference, one container per service, a probe that answers or not."""

    def __init__(self, answers=True):
        self.calls, self.answers = [], answers
        self.images = {"localhost/suslik-owner/demo-mcp:local": "sha256:old"}

    def __call__(self, argv, timeout=None, cwd=None, stdin=None):
        self.calls.append(list(argv))
        if argv[:2] == ["docker", "ps"]:
            return 0, f"{PROJ}-demo-mcp-1\trunning\tUp 1 minute\tdemo-mcp\t\tdemo\t\n"
        if argv[:3] == ["docker", "image", "inspect"]:
            ref = argv[-1]
            return (0, self.images[ref] + "\n") if ref in self.images else (1, "No such image")
        if argv[:3] == ["docker", "image", "tag"]:
            if argv[3] not in self.images:
                return 1, "No such image"
            self.images[argv[4]] = self.images[argv[3]]
            return 0, ""
        if argv[:2] == ["docker", "build"]:
            self.images[argv[argv.index("-t") + 1]] = "sha256:new"
            return 0, ""
        if argv[:2] == ["docker", "exec"] and "probe" in argv:
            return (0, "answers") if self.answers else (1, "its MCP server failed a tools/list: no answer within the timeout")
        if argv[:2] == ["docker", "stats"]:
            return 0, ("12" if "soak" in argv[-1] else f"{PROJ}-demo-mcp-1\t498\t900MiB / 1GiB\t3.50%") + "\n"
        if argv[:2] == ["docker", "inspect"]:
            return 0, "2026-12-01T10:00:00Z\t512\t1073741824\t0\n"
        if argv[:2] == ["git", "apply"]:
            import subprocess
            p = subprocess.run(argv, cwd=cwd, input=stdin, capture_output=True, text=True)
            return p.returncode, p.stdout + p.stderr
        return 0, ""

    def ran(self, *words):
        return [c for c in self.calls if all(w in c for w in words)]


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", PROJ)
    base = tmp_path / "modules"
    folder = base / "demo"
    (folder / "src").mkdir(parents=True)
    (folder / "session").mkdir()
    (folder / "src" / "Dockerfile").write_text("FROM python:3.12-slim\nCOPY app.py /app.py\n")
    (folder / "src" / "app.py").write_text("print('serve')\n")
    (folder / "module.json").write_text(json.dumps(DEF))
    live = tmp_path / "state" / "liveness.json"
    live.parent.mkdir()
    sleeps = []

    def make(answers=True):
        d = Docker(answers)
        return md.Doctor(call=d, sleep=sleeps.append, now=lambda: 1000.0, live_path=str(live),
                         folder_of=lambda mid: str(base / mid)), d

    make.folder, make.live = folder, live
    return make


def task(doctor, action, args=None, tid="a" * 20):
    q = os.path.join(doctor.root, "queue")
    os.makedirs(q, exist_ok=True)
    with open(os.path.join(q, f"{tid}.json"), "w") as f:
        json.dump({"id": tid, "module": "demo", "action": action, "args": args or {}, "why": "the owner approved",
                   "by": "assistant, approved by the owner"}, f)
    doctor.work()
    return json.load(open(os.path.join(doctor.root, "done", f"{tid}.json")))


def history(make):
    return [(h["event"], h["by"]) for h in liveness.read(str(make.live))["history"]]


def test_the_job_records_resource_use_against_the_start_of_the_run(host):
    doctor, _ = host()
    doctor.work()
    u = json.load(open(os.path.join(doctor.root, "usage.json")))["demo-mcp"]
    assert u["pids"] == 498 and u["pidsLimit"] == 512 and u["memLimitMb"] == 1024 and u["pidsAtStart"] == 498
    u["pidsAtStart"] = 12                                   # what it was when this run started
    json.dump({"demo-mcp": u}, open(os.path.join(doctor.root, "usage.json"), "w"))
    doctor.work()
    assert json.load(open(os.path.join(doctor.root, "usage.json")))["demo-mcp"]["pidsAtStart"] == 12


def test_a_settings_change_is_written_checked_logged_and_rolled_back_on_request(host):
    doctor, _ = host()
    out = task(doctor, "settings", {"container": "demo-mcp", "field": "env.LOG_LEVEL", "value": "debug"})
    assert out["ok"], out
    assert json.loads((host.folder / "module.json").read_text())["containers"][0]["environment"] == {"LOG_LEVEL": "debug"}
    assert ("settings changed (env.LOG_LEVEL)", "assistant, approved by the owner") in history(host)
    out = task(doctor, "rollback", tid="b" * 20)
    assert out["ok"], out
    assert json.loads((host.folder / "module.json").read_text()) == DEF


def test_a_settings_change_the_module_does_not_survive_is_rolled_back_by_itself(host):
    doctor, docker = host(answers=False)
    out = task(doctor, "settings", {"container": "demo-mcp", "field": "pids", "value": "64"})
    assert not out["ok"] and "rolled back by itself" in out["message"]
    assert json.loads((host.folder / "module.json").read_text()) == DEF
    assert ("rolled back by itself", "module doctor") in history(host)


def test_a_patch_is_built_without_network_tested_soaked_and_only_switched_after_approval(host):
    doctor, docker = host()
    patch = ("diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n"
             "-print('serve')\n+print('serve and close the browser')\n")
    out = task(doctor, "build", {"patch": patch}, tid="c" * 20)
    assert out["ok"], out
    cid = out["data"]["candidate"]
    (build,) = docker.ran("docker", "build")
    assert build[build.index("--network") + 1] == "none"
    assert "me.jagajaga.suslik.keep=true" in build[build.index("-t"):]  # :prev and :local survive a host's prune
    (test,) = docker.ran("docker", "run", "--rm")
    assert test[test.index("--network") + 1] == "none" and "--read-only" in test and "ALL" in test
    assert (host.folder / "src" / "app.py").read_text() == "print('serve')\n"      # nothing live changed
    assert docker.images["localhost/suslik-owner/demo-mcp:local"] == "sha256:old"
    out = task(doctor, "update", {"candidate": cid}, tid="d" * 20)
    assert out["ok"], out
    assert docker.images["localhost/suslik-owner/demo-mcp:local"] == "sha256:new"
    assert docker.images["localhost/suslik-owner/demo-mcp:prev"] == "sha256:old"
    assert "close the browser" in (host.folder / "src" / "app.py").read_text()


def test_an_update_that_does_not_answer_is_rolled_back_to_the_previous_image_and_files(host):
    doctor, docker = host()
    patch = ("diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n"
             "-print('serve')\n+print('broken')\n")
    cid = task(doctor, "build", {"patch": patch}, tid="e" * 20)["data"]["candidate"]
    docker.answers = False
    out = task(doctor, "update", {"candidate": cid}, tid="f" * 20)
    assert not out["ok"] and "rolled back by itself" in out["message"]
    assert docker.images["localhost/suslik-owner/demo-mcp:local"] == "sha256:old"
    assert (host.folder / "src" / "app.py").read_text() == "print('serve')\n"


def test_a_candidate_that_fails_its_checks_is_removed_since_its_label_keeps_it_from_any_prune(host):
    doctor, docker = host()
    patch = ("diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n"
             "-print('serve')\n+print('leaky')\n")

    def its_tests_fail(argv, **kw):
        return (1, "FAILED (failures=1)") if argv[:3] == ["docker", "run", "--rm"] else docker(argv, **kw)
    doctor.call = its_tests_fail
    out = task(doctor, "build", {"patch": patch}, tid="9" * 20)
    assert not out["ok"] and "not good" in out["message"]
    (rm,) = docker.ran("docker", "image", "rm")
    assert rm[-1] == f"localhost/suslik-owner/demo-mcp:cand-{out['data']['candidate']}"
    assert not docker.ran("docker", "image", "rm", "localhost/suslik-owner/demo-mcp:local")


def test_a_patch_may_not_touch_the_definition_a_mount_or_anything_outside_the_build_context(host):
    doctor, docker = host()
    for path in ("module.json", "session/cookie", "notes.txt"):
        patch = f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+x\n"
        out = task(doctor, "build", {"patch": patch}, tid=f"{len(path):020x}")
        assert not out["ok"] and "not a source file of a build context" in out["message"], (path, out)
    assert not docker.ran("docker", "build")


def test_a_task_for_something_that_is_not_an_installed_module_does_nothing(host):
    doctor, docker = host()
    q = os.path.join(doctor.root, "queue")
    os.makedirs(q, exist_ok=True)
    json.dump({"id": "1" * 20, "module": "graph-tools", "action": "restart"}, open(os.path.join(q, "1" * 20 + ".json"), "w"))
    doctor.work()
    out = json.load(open(os.path.join(doctor.root, "done", "1" * 20 + ".json")))
    assert not out["ok"] and not docker.ran("docker", "restart")
