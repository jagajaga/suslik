# SPDX-License-Identifier: AGPL-3.0-only
"""No build puts an older OpenClaw under the gateway's image than its state was written by, no image carries a version
in its tag that it does not hold, a partial answers file changes only its own keys, `./install set` restarts only what
reads the keys, and doctor flags a gateway older than its state.

The incident these pin (2026-12-09): `./install --answers` with one key rebuilt the gateway from the pinned
OpenClaw 2026.10.2 under the name mybot/openclaw-browser:2026.11.4 (OPENCLAW_IMAGE, set by the OpenClaw update), the
gateway refused its state ("newer schema version 22; this build supports 20"), and the run appended blank keys and
GRAPH_STATE=on to config/instance.env."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import installer as ins  # noqa: E402
import openclaw_version as ov  # noqa: E402

GOOD, BAD = "sha256:c98ab398", "sha256:e23793bc"
HAND = "mybot/openclaw-browser:2026.11.4"


class Docker:
    """`docker` for the module: image names to IDs, IDs to the OpenClaw they hold, the running container."""

    def __init__(self, ids=None, versions=None, running="", inside=None):
        self.ids, self.versions, self.running, self.calls = dict(ids or {}), dict(versions or {}), running, []
        self.inside = dict(versions or {}, **(inside or {}))    # what each image really holds; its label by default

    def __call__(self, argv, timeout=60):
        self.calls.append(argv)
        if argv[:2] == ["image", "inspect"] and argv[3] == "{{.Id}}":
            return self.ids.get(argv[4], "")
        if argv[:2] == ["image", "inspect"]:
            return self.versions.get(self.ids.get(argv[4], argv[4]), "")
        if argv[:2] == ["container", "inspect"]:
            return self.running
        if argv[0] == "run":
            return self.inside.get(self.ids.get(argv[6], argv[6]), "")
        if argv[0] == "tag":
            self.ids[argv[2]] = argv[1]
            return ""
        if argv[:2] == ["image", "rm"]:
            self.ids.pop(argv[2], None)
            return ""
        return ""


def home_with(tmp_path, last_touched="", record="", status=None):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / "openclaw.json").write_text(json.dumps({"meta": {"lastTouchedVersion": last_touched}} if last_touched else {}))
    if record:
        (home / ov.RECORD).write_text(json.dumps({"version": record}))
    sa = tmp_path / "sa"
    if status:
        (sa / "openclaw-update").mkdir(parents=True, exist_ok=True)
        (sa / "openclaw-update" / "status.json").write_text(json.dumps(status))
    return str(home), [str(sa)]


def ctx_for(tmp_path, docker, **state):
    home, sa = home_with(tmp_path, **state)
    c = ov.Context(docker=docker, settings={"_home": home, "COMPOSE_PROJECT_NAME": "bot"})
    c.state = lambda: ov.state_versions(home, sa)
    return c


# -- the rule ----------------------------------------------------------------------------------

def test_versions_compare_as_numbers_and_tags_name_theirs():
    assert ov.parse("2026.11.4") > ov.parse("2026.10.20") > ov.parse("2026.9.9")
    assert ov.parse("latest") is None and ov.parse("") is None
    assert ov.tag_version(HAND) == "2026.11.4" and ov.tag_version("mybot/openclaw:latest") == ""
    assert ov.tag_version("mybot/openclaw-browser:2026.11.4-rehearsal") == "2026.11.4"
    assert ov.tag_version("registry:5000/openclaw:latest") == ""


def test_an_image_that_is_older_than_the_state_or_not_what_its_tag_names_is_refused():
    floor = ("2026.11.4", "openclaw.json lastTouchedVersion")
    assert ov.problems(HAND, "2026.11.4", floor) == []
    assert ov.problems("mybot/openclaw:latest", "2026.12.1", floor) == []          # newer is an upgrade
    found = ov.problems(HAND, "2026.10.2", floor)
    assert len(found) == 2 and "not the 2026.11.4 its tag names" in found[0] and "older than the 2026.11.4" in found[1]
    assert "older than" in ov.problems("mybot/openclaw:latest", "2026.10.2", floor)[0]
    assert "no OpenClaw version" in ov.problems(HAND, "", floor)[0]
    assert ov.problems("mybot/openclaw:latest", "2026.10.2", ("", "")) == []        # a new install has no state


def test_the_state_version_is_the_highest_record_of_it(tmp_path):
    home, sa = home_with(tmp_path, last_touched="2026.11.4", record="2026.10.9",
                         status={"outcome": "rehearsed", "from": "2026.11.1", "to": "2026.12.2"})
    found = ov.state_versions(home, sa)
    assert found == {"openclaw.json lastTouchedVersion": "2026.11.4", ov.RECORD: "2026.10.9",
                     "openclaw-update ran from": "2026.11.1"}               # a rehearsal switched nothing
    assert ov.highest(found) == ("2026.11.4", "openclaw.json lastTouchedVersion")
    home, sa = home_with(tmp_path, status={"outcome": "updated", "from": "2026.11.1", "to": "2026.12.2"})
    assert ov.highest(ov.state_versions(home, sa))[0] == "2026.12.2"


# -- after a build ------------------------------------------------------------------------------

def test_the_incident_rebuild_is_refused_and_the_good_image_goes_back_under_its_name(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE_PREFIX", "mybot")
    monkeypatch.setenv("IMAGE_TAG", "latest")
    docker = Docker(ids={HAND: BAD}, versions={GOOD: "2026.11.4", BAD: "2026.10.2"}, running=GOOD)
    c = ctx_for(tmp_path, docker, last_touched="2026.11.4")
    found = ov.verify(c, HAND, GOOD)
    assert any("never by a stack build" in f for f in found)
    assert any("not the 2026.11.4 its tag names" in f for f in found)
    assert any("older than the 2026.11.4" in f for f in found)
    assert ["tag", GOOD, HAND] in docker.calls and docker.ids[HAND] == GOOD


def test_a_downgrade_of_the_stacks_own_image_is_refused_even_with_no_record_but_the_running_gateway(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE_PREFIX", "mybot")
    monkeypatch.setenv("IMAGE_TAG", "latest")
    own = "mybot/openclaw:latest"
    docker = Docker(ids={own: BAD}, versions={GOOD: "2026.11.4", BAD: "2026.10.2"}, running=GOOD)
    found = ov.verify(ctx_for(tmp_path, docker), own, GOOD)
    assert found and "the running gateway" in found[0]
    assert docker.ids[own] == GOOD


def test_an_upgrade_or_an_unchanged_image_passes_untouched(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE_PREFIX", "mybot")
    monkeypatch.setenv("IMAGE_TAG", "latest")
    own = "mybot/openclaw:latest"
    docker = Docker(ids={own: BAD}, versions={GOOD: "2026.11.4", BAD: "2026.12.1"}, running=GOOD)
    assert ov.verify(ctx_for(tmp_path, docker, last_touched="2026.11.4"), own, GOOD) == []
    assert not [c for c in docker.calls if c[0] == "tag"]
    docker = Docker(ids={HAND: GOOD}, versions={GOOD: "2026.11.4"}, running=GOOD)
    assert ov.verify(ctx_for(tmp_path, docker, last_touched="2026.12.9"), HAND, GOOD) == []   # not rebuilt: not judged


def test_a_first_bad_build_with_nothing_before_it_is_removed(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE_PREFIX", "mybot")
    monkeypatch.setenv("IMAGE_TAG", "latest")
    own = "mybot/openclaw:latest"
    docker = Docker(ids={own: BAD}, versions={BAD: "2026.10.2"})
    assert ov.verify(ctx_for(tmp_path, docker, last_touched="2026.11.4"), own, "")
    assert own not in docker.ids


@pytest.mark.parametrize("label", ["", "main", "nightly"])
def test_a_build_whose_version_label_is_missing_is_refused_not_passed(tmp_path, monkeypatch, label):
    """A rebuilt gateway image without a true version label (CI's metadata once stamped `main` over upstream's) leaves
    the downgrade check nothing to compare: it is refused and the old image goes back, never let through."""
    monkeypatch.setenv("IMAGE_PREFIX", "mybot")
    monkeypatch.setenv("IMAGE_TAG", "latest")
    own = "mybot/openclaw:latest"
    docker = Docker(ids={own: BAD}, versions={GOOD: "2026.11.4", BAD: label}, inside={BAD: "2026.12.1"}, running=GOOD)
    found = ov.verify(ctx_for(tmp_path, docker, last_touched="2026.11.4"), own, GOOD)
    assert any("carries no OpenClaw version label" in f and "holds 2026.12.1" in f for f in found), found
    assert docker.ids[own] == GOOD


def test_a_build_labelled_with_another_openclaw_than_it_holds_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE_PREFIX", "mybot")
    monkeypatch.setenv("IMAGE_TAG", "latest")
    own = "mybot/openclaw:latest"
    docker = Docker(ids={own: BAD}, versions={GOOD: "2026.11.4", BAD: "2026.12.1"}, inside={BAD: "2026.10.2"},
                    running=GOOD)
    found = ov.verify(ctx_for(tmp_path, docker, last_touched="2026.11.4"), own, GOOD)
    assert any("labelled OpenClaw 2026.12.1 but holds 2026.10.2" in f for f in found) and docker.ids[own] == GOOD
    docker = Docker(ids={own: BAD}, versions={GOOD: "2026.11.4", BAD: "2026.12.1"}, inside={BAD: ""}, running=GOOD)
    assert any("cannot be read" in f for f in ov.verify(ctx_for(tmp_path, docker), own, GOOD))


def test_the_label_of_a_pushed_image_is_checked_on_every_platform():
    def registry(labels):
        cfg = {p: {"config": {"Labels": ({ov.LABEL: v} if v is not None else {})}} for p, v in labels.items()}
        return lambda ref: json.dumps(cfg)
    ok = ov.pushed_labels("r@sha256:x", registry({"linux/amd64": "2026.11.4", "linux/arm64": "2026.11.4"}))
    assert ok == {"linux/amd64": "2026.11.4", "linux/arm64": "2026.11.4"}
    bad = ov.pushed_labels("r@sha256:x", registry({"linux/amd64": "2026.11.4", "linux/arm64": "main"}))
    found = [f for p, v in bad.items() for f in ov.label_problems(p, v, "2026.11.4")]
    assert found == ["linux/arm64 carries no OpenClaw version label (org.opencontainers.image.version: 'main'); "
                     "it holds 2026.11.4"]
    calls = []
    def late(ref):                                  # the registry serves the manifest only on the third read
        calls.append(ref)
        return registry({"linux/amd64": "2026.11.4"})(ref) if len(calls) >= 3 else ""
    assert ov.pushed_labels("r@sha256:x", late, wait=0) == {"linux/amd64": "2026.11.4"} and len(calls) == 3
    assert ov.pushed_labels("r@sha256:x", lambda ref: "", tries=2, wait=0) == {}
    gone = ov.pushed_labels("r@sha256:x", registry({"linux/amd64": None}))
    assert ov.label_problems("linux/amd64", gone["linux/amd64"], "2026.11.4")


def test_doctor_flags_a_gateway_older_than_its_state(tmp_path):
    docker = Docker(versions={BAD: "2026.10.2"}, running=BAD)
    ok, line, fix = ov.doctor(ctx_for(tmp_path, docker, last_touched="2026.11.4"))
    assert not ok and "runs 2026.10.2, older than the 2026.11.4" in line and "scripts/stack up -d openclaw-gateway" in fix
    docker = Docker(versions={GOOD: "2026.11.4"}, running=GOOD)
    ok, line, _ = ov.doctor(ctx_for(tmp_path, docker, last_touched="2026.11.4"))
    assert ok and line == "OpenClaw version: 2026.11.4 (state written by 2026.11.4)"


def test_doctor_tells_a_stopped_gateway_from_an_image_without_a_version(tmp_path):
    ok, line, _ = ov.doctor(ctx_for(tmp_path, Docker(versions={GOOD: "2026.11.4"}), last_touched="2026.11.4"))
    assert ok and line == "OpenClaw version: the gateway is not running"
    ok, line, _ = ov.doctor(ctx_for(tmp_path, Docker(versions={}, running=GOOD), last_touched="2026.11.4"))
    assert ok and line == "OpenClaw version: the gateway's image does not say which it is"


def test_doctor_core_runs_the_version_check(monkeypatch):
    seen = []
    monkeypatch.setattr(ov, "doctor", lambda c: seen.append(c) or (False, "OpenClaw version: older", "fix"))
    monkeypatch.setattr(ov, "Context", lambda: "ctx")
    monkeypatch.setattr(ins, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(ins, "secret_names", lambda: {"ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN"})
    monkeypatch.setattr(ins, "say", lambda *a, **k: None)
    assert ins.doctor_core({}, {}) is False and seen == ["ctx"]


# -- scripts/stack runs the check around every build ------------------------------------------------

FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
state_path = os.environ["FAKE_DOCKER_STATE"]
st = json.load(open(state_path))
a = sys.argv[1:]
st["calls"].append(a)
out = ""
if a[:2] == ["compose", "version"]:
    out = "Docker Compose version v2.30.0"
elif a[0] == "compose" and "config" in a:
    out = json.dumps({"services": {"openclaw-gateway": {"image": st["name"], "build": {"context": "."}}}})
elif a[0] == "compose" and ("build" in a or "--build" in a):
    st["ids"][st["name"]] = st["built"]
elif a[:2] == ["image", "inspect"] and a[3] == "{{.Id}}":
    out = st["ids"].get(a[4], "")
    if not out:
        json.dump(st, open(state_path, "w")); sys.exit(1)
elif a[:2] == ["image", "inspect"]:
    out = st["versions"].get(st["ids"].get(a[4], a[4]), "")
elif a[:2] == ["container", "inspect"]:
    out = st["ids"].get("running", "")
elif a[0] == "run":
    out = st["versions"].get(st["ids"].get(a[6], a[6]), "")
elif a[0] == "tag":
    st["ids"][a[2]] = a[1]
json.dump(st, open(state_path, "w"))
print(out)
'''


@pytest.fixture
def stack_env(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(FAKE_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    (home / "openclaw.json").write_text(json.dumps({"meta": {"lastTouchedVersion": "2026.11.4"}}))
    env_file = tmp_path / "instance.env"
    env_file.write_text(f"STACK_LAYOUT=hardened\nMODULES=\nGRAPH_STATE=off-small-machine\nCOMPOSE_PROJECT_NAME=bot\n"
                        f"OPENCLAW_CONFIG_DIR={home}\nSTATE_DIR={tmp_path / 'state'}\nDATA_DIR={tmp_path / 'data'}\n")
    state = tmp_path / "docker.json"

    def run(name, built_version, *args):
        state.write_text(json.dumps({"calls": [], "name": name, "built": BAD,
                                     "ids": {name: GOOD, "running": GOOD},
                                     "versions": {GOOD: "2026.11.4", BAD: built_version}}))
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_DOCKER_STATE": str(state),
               "MYBOT_INSTANCE_ENV": str(env_file), "HOME": str(tmp_path)}
        for k in ("IMAGE_SOURCE", "IMAGE_PREFIX", "IMAGE_TAG", "MYBOT_STATE_DIR", "COMPOSE_PROJECT_NAME"):
            env.pop(k, None)
        r = subprocess.run([os.path.join(ROOT, "scripts", "stack"), *args], env=env, capture_output=True, text=True,
                           timeout=120)
        return r, json.loads(state.read_text())
    return run


def test_scripts_stack_puts_the_good_image_back_after_a_downgrading_build(stack_env):
    r, st = stack_env("mybot/openclaw:latest", "2026.10.2", "build", "openclaw-gateway")
    assert r.returncode == 1, r.stderr
    assert "older than the 2026.11.4" in r.stderr and "keeps the image it had" in r.stderr
    assert st["ids"]["mybot/openclaw:latest"] == GOOD
    assert ["tag", GOOD, "mybot/openclaw:latest"] in st["calls"]


def test_scripts_stack_refuses_to_rebuild_the_image_openclaw_image_names(stack_env):
    r, st = stack_env(HAND, "2026.11.4", "build")
    assert r.returncode == 1 and "never by a stack build" in r.stderr
    assert st["ids"][HAND] == GOOD


def test_scripts_stack_up_build_recreates_the_gateway_on_the_good_image_again(stack_env):
    r, st = stack_env("mybot/openclaw:latest", "2026.10.2", "up", "-d", "--build")
    assert r.returncode == 1 and st["ids"]["mybot/openclaw:latest"] == GOOD
    assert st["calls"][-1][-5:] == ["up", "-d", "--no-deps", "--no-build", "openclaw-gateway"]


def test_scripts_stack_lets_an_upgrade_through_and_leaves_other_commands_alone(stack_env):
    r, st = stack_env("mybot/openclaw:latest", "2026.12.1", "build")
    assert r.returncode == 0, r.stderr
    assert st["ids"]["mybot/openclaw:latest"] == BAD and not [c for c in st["calls"] if c[0] == "tag"]
    r, st = stack_env("mybot/openclaw:latest", "2026.10.2", "ps")
    assert r.returncode == 0 and not [c for c in st["calls"] if "config" in c or c[:1] == ["image"]]


# -- the installer ----------------------------------------------------------------------------------

def test_the_installer_never_builds_the_gateway_image_openclaw_image_names(tmp_path, monkeypatch):
    config = {"services": {
        "openclaw-gateway": {"image": HAND, "build": {"context": str(tmp_path), "dockerfile": "Dockerfile"}},
        "app": {"image": "mybot/app:latest", "build": {"context": str(tmp_path), "dockerfile": "Dockerfile"}}}}
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")
    builds = []
    monkeypatch.setattr(ins.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(config), ""))
    monkeypatch.setattr(ins, "stack", lambda *a, **k: builds.append(a))
    monkeypatch.setattr(ins, "out_of", lambda cmd: "")
    monkeypatch.setattr(ins, "say", lambda *a, **k: None)
    settings = {"STATE_DIR": str(tmp_path / "state")}
    assert ins.build_changed(settings) == ["app"]
    assert ins.build_changed(settings, ("openclaw-gateway",)) == []
    assert builds == [("build", "app")]
    config["services"]["openclaw-gateway"]["image"] = "mybot/openclaw:latest"        # the stack's own: built as before
    builds.clear()
    assert "openclaw-gateway" in ins.build_changed(settings)


SERVER_ENV = """STACK_LAYOUT=hardened
OWNER_NAME=Alex Example
OWNER_TZ=Europe/London
MODULES=auth
MEMORY_CONSOLIDATE_PASS_UNITS=8
"""


def _installed(tmp_path, monkeypatch, text=SERVER_ENV):
    monkeypatch.setattr(ins, "INSTANCE_ENV", str(tmp_path / "instance.env"))
    monkeypatch.setattr(ins, "SECRETS_ENV", str(tmp_path / "secrets.env"))
    monkeypatch.setattr(ins, "EXAMPLE_ENV", os.path.join(ROOT, "config", "instance.example.env"))
    monkeypatch.setattr(ins, "port_free", lambda port: True)
    monkeypatch.setattr(ins, "say", lambda *a, **k: None)
    (tmp_path / "instance.env").write_text(text)
    (tmp_path / "instance.env").chmod(0o640)
    (tmp_path / "secrets.env").write_text("ANTHROPIC_API_KEY=sk-ant-x\n")


def test_a_partial_answers_file_changes_only_its_own_keys(tmp_path, monkeypatch):
    _installed(tmp_path, monkeypatch)
    facts = {"uid": 1000, "gid": 1000, "docker_gid": "999", "subnets": [], "ram_mb": 16000}
    settings, secrets, _ = ins.gather(ins.Asker({"MEMORY_CONSOLIDATE_PASS_UNITS": "32"}), facts, {})
    assert settings == {"MEMORY_CONSOLIDATE_PASS_UNITS": "32"} and secrets == {}
    before = (tmp_path / "instance.env").read_text()
    ins.set_settings(settings)
    after = (tmp_path / "instance.env").read_text()
    assert after == before.replace("MEMORY_CONSOLIDATE_PASS_UNITS=8", "MEMORY_CONSOLIDATE_PASS_UNITS=32")
    for key in ("AI_PROVIDER=", "AI_MONTHLY_LIMIT_USD=", "MEMORY_IMPORT_CAP=", "SUSLIK_FALLBACK_NAME=", "GRAPH_STATE"):
        assert key not in after


def test_a_repeated_run_keeps_given_blanks_and_real_changes_but_never_flips_graph_state():
    current = {"GRAPH_STATE": "off-small-machine", "AI_PROVIDER": "anthropic-key"}
    out = ins.changed_only({"GRAPH_STATE": "on", "AI_PROVIDER": "", "AI_MONTHLY_LIMIT_USD": "", "OWNER_TZ": "UTC",
                            "MODULES": "auth,telegram", "MEMORY_IMPORT_CAP": ""},
                           current, {"MEMORY_IMPORT_CAP": ""})
    assert out == {"OWNER_TZ": "UTC", "MODULES": "auth,telegram", "MEMORY_IMPORT_CAP": ""}
    assert ins.changed_only({"GRAPH_STATE": "on"}, current, {"GRAPH_STATE": "on"}) == {"GRAPH_STATE": "on"}
    assert ins.changed_only({"GRAPH_STATE": "on"}, current, {}, graph_inputs=True) == {"GRAPH_STATE": "on"}


class SetStack:
    """`scripts/stack config` before and after the change, and what was run."""

    def __init__(self, monkeypatch, tmp_path, configs, running=("scheduler", "graph-tools", "embedder")):
        self.configs, self.ran = list(configs), []
        monkeypatch.setattr(ins, "compose_services_json", lambda: self.configs.pop(0))
        monkeypatch.setattr(ins, "stack", lambda *a, **k: self.ran.append(a))
        monkeypatch.setattr(ins, "run", lambda *a, **k: self.ran.append(("run",) + tuple(a[0])))
        monkeypatch.setattr(ins, "service_states", lambda: {n: ("running", "healthy") for n in running})


def test_set_changes_the_key_backs_up_the_file_and_restarts_only_its_readers(tmp_path, monkeypatch):
    _installed(tmp_path, monkeypatch)
    reader = tmp_path / "scheduler-src"
    reader.mkdir()
    (reader / "consolidate.py").write_text('units = get("MEMORY_CONSOLIDATE_PASS_UNITS", "8")\n')
    other = tmp_path / "embedder-src"
    other.mkdir()
    (other / "app.py").write_text("print('no settings here')\n")
    mount = [{"type": "bind", "source": "./config", "target": "/opt/mybot/config"}]
    cfg = {"scheduler": {"image": "mybot/scheduler:latest", "build": {"context": str(reader)}, "volumes": mount},
           "embedder": {"image": "mybot/embedder:latest", "build": {"context": str(other)}, "volumes": mount},
           "graph-tools": {"image": "mybot/graph-tools:latest", "environment": {"X": "1"}}}
    s = SetStack(monkeypatch, tmp_path, [cfg, json.loads(json.dumps(cfg))])
    assert ins.cmd_set(["MEMORY_CONSOLIDATE_PASS_UNITS=32"]) == 0
    text = (tmp_path / "instance.env").read_text()
    assert "MEMORY_CONSOLIDATE_PASS_UNITS=32" in text and text.count("=") == SERVER_ENV.count("=")
    backups = [p for p in os.listdir(tmp_path) if p.startswith("instance.env.bak-")]
    assert len(backups) == 1 and (tmp_path / backups[0]).read_text() == SERVER_ENV
    assert stat.S_IMODE(os.stat(tmp_path / backups[0]).st_mode) == 0o640
    assert s.ran == [("restart", "scheduler")]
    assert not [a for a in s.ran if "build" in a or "--build" in a]


def test_set_recreates_a_service_whose_compose_settings_take_the_key(tmp_path, monkeypatch):
    _installed(tmp_path, monkeypatch)
    old = {"graph-tools": {"image": "mybot/graph-tools:latest", "environment": {"OWNER_TZ": "Europe/London"}},
           "embedder": {"image": "mybot/embedder:latest"}}
    new = json.loads(json.dumps(old))
    new["graph-tools"]["environment"]["OWNER_TZ"] = "Europe/Madrid"
    s = SetStack(monkeypatch, tmp_path, [old, new])
    assert ins.cmd_set(["OWNER_TZ=Europe/Madrid"]) == 0
    assert s.ran == [("up", "-d", "--no-deps", "--no-build", "graph-tools")]


@pytest.mark.parametrize("arg, needle", [
    ("NOT_A_SETTING=1", "is not a setting"),
    ("ANTHROPIC_API_KEY=sk", "./install secret ANTHROPIC_API_KEY"),
    ("MODULES=auth,telegram", "./install module"),
    ("OPENCLAW_IMAGE=mybot/x:1", "which images are built"),
    ("GRAPH_STATE=on", "which images are built"),
    ("OWNER_TZ=a$b", "may not contain"),
    ("lower=1", "not KEY=VALUE"),
])
def test_set_refuses_what_it_does_not_change_and_touches_nothing(tmp_path, monkeypatch, arg, needle):
    _installed(tmp_path, monkeypatch)
    s = SetStack(monkeypatch, tmp_path, [])
    with pytest.raises(ins.Stop) as e:
        ins.cmd_set([arg])
    assert needle in str(e.value)
    assert (tmp_path / "instance.env").read_text() == SERVER_ENV and s.ran == []
    assert not [p for p in os.listdir(tmp_path) if ".bak-" in p]


def test_set_puts_the_file_back_when_the_stack_no_longer_loads(tmp_path, monkeypatch):
    _installed(tmp_path, monkeypatch)
    calls = [{"a": {}}]

    def config():
        if calls:
            return calls.pop()
        raise ins.Stop("scripts/stack config failed")
    monkeypatch.setattr(ins, "compose_services_json", config)
    monkeypatch.setattr(ins, "stack", lambda *a, **k: pytest.fail("nothing may run"))
    with pytest.raises(ins.Stop) as e:
        ins.cmd_set(["MEMORY_CONSOLIDATE_PASS_UNITS=16"])
    assert "put back" in str(e.value) and (tmp_path / "instance.env").read_text() == SERVER_ENV


def test_the_two_pins_of_the_gateways_openclaw_are_one_version():
    """stack/compose.yml's default and the Dockerfile's ARG name the same OpenClaw, by tag and digest."""
    compose = open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8").read()
    docker = open(os.path.join(ROOT, "stack", "gateway", "Dockerfile"), encoding="utf-8").read()
    import re
    a = re.search(r"OPENCLAW_BASE: \$\{OPENCLAW_BASE_IMAGE:-([^}]+)\}", compose).group(1)
    b = re.search(r"^ARG OPENCLAW_BASE=(\S+)$", docker, re.M).group(1)
    assert a == b and "@sha256:" in a


# -- CI: every OpenClaw image it builds carries the OpenClaw inside as its version label ---------------------------

def test_every_openclaw_image_ci_builds_is_labelled_with_the_openclaw_read_from_inside_it():
    """images.yml (the release's and the nightly's images) reads the version from the built image, puts it in the
    label over the metadata action's ref-named one, checks it before building and, when publishing, on every pushed
    platform. The v1.0.0 draft's gateway image carried `main` there, so no server could check it against its state."""
    import yaml
    wf = yaml.safe_load(open(os.path.join(ROOT, ".github", "workflows", "images.yml"), encoding="utf-8"))
    steps = wf["jobs"]["build"]["steps"]
    by_id = {s.get("id"): s for s in steps if s.get("id")}
    names = [s.get("name", "") for s in steps]
    reader = by_id["openclaw"]
    assert "openclaw_version.py inside" in reader["run"] and "OPENCLAW_BASE" in reader["if"]
    assert names.index(reader["name"]) < names.index("Remove this run's scan image")      # the scan image still exists
    labels = by_id["meta"]["with"]["labels"]
    assert "org.opencontainers.image.version={0}', steps.openclaw.outputs.version" in labels
    for s in (by_id["build"], by_id["build-again"]):
        assert s["with"]["labels"] == "${{ steps.meta.outputs.labels }}"
    pre = next(s for s in steps if "label is the OpenClaw inside" in s.get("name", ""))
    assert names.index(pre["name"]) < names.index(by_id["build"]["name"]) and "OPENCLAW_BASE" in pre["if"]
    post = next(s for s in steps if "label-pushed" in s.get("run", ""))
    assert names.index(by_id["build-again"]["name"]) < names.index(post["name"]) < names.index("Record the digest")
    assert "PUBLISH == 'true'" in post["if"] and "OPENCLAW_BASE" in post["if"]
    # read with the job's own token over the registry's API (a 401 "anonymous token" through docker stopped v1.0.0)
    assert post["env"]["REGISTRY_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}" and post["env"]["REGISTRY_USER"]
    # every image built on upstream OpenClaw names its base OPENCLAW_BASE, which is what the steps above key on
    images = json.loads(subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "pins.py"), "images"],
                                       capture_output=True, text=True, check=True, cwd=ROOT).stdout)
    openclaw = [i for i in images if "openclaw/openclaw" in i.get("base", "") or "OPENCLAW_BASE" in i.get("args", {})]
    assert openclaw and all("OPENCLAW_BASE" in i["args"] for i in openclaw)
