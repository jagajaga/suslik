# SPDX-License-Identifier: AGPL-3.0-only
"""Self-administration runs in the stack's selfadmin container (the scheduler's image), not on the host (2026-12-07: a
key saved from the app answered "internal error FileNotFoundError": appops started `systemctl`, which the container
does not have, and nothing else applied the staged change).

  * no selfadmin code path runs a program the image lacks; `systemctl` only where the layout is the legacy host's;
  * on the stack the scheduler's secrets-apply job applies what the app staged, within a minute;
  * a directory Docker made as root does not stop a secrets sync (stack-init).
"""
import ast
import glob
import importlib.util
import os
import re
import shlex
import subprocess
import sys
import tomllib

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from selfadmin import appops, payments  # noqa: E402

# The legacy host's own programs (systemd's), which the container has not, and where each may run: only behind
# `layout() == "legacy"` (execute.py; selfupdate's launch starts the run in the scheduler on the hardened layout
# and uses systemd-run only on the legacy one), or
# after appops.ops_host_start made sure it is not the stack and the program is there. A new caller must be gated the
# same way and added here.
HOST_ONLY = {"systemctl", "journalctl", "systemd-run"}
HOST_ONLY_OK = {("execute.py", "_job_states"), ("execute.py", "v_job_run"), ("execute.py", "_timer_states"),
                ("execute.py", "_apply_module"), ("execute.py", "v_logs"), ("selfupdate.py", "launch"),
                ("appops.py", "ops_host_start")}


def image_programs() -> set[str]:
    """What the scheduler image (stack/scheduler/Dockerfile; selfadmin runs in it) can run: its apt packages' programs,
    the docker CLI it copies in, and what its python base has."""
    text = open(os.path.join(ROOT, "stack", "scheduler", "Dockerfile"), encoding="utf-8").read()
    apt = re.search(r"apt-get install -y --no-install-recommends \\\n(.*?)\n &&", text, re.S)
    assert apt, "the reader no longer finds the image's apt packages"
    packages = set(apt.group(1).replace("\\", " ").split())
    programs = {"bash", "curl", "git", "jq", "rsync", "zstd"} & packages
    if "util-linux" in packages:
        programs |= {"flock", "setsid", "kill"}
    if re.search(r"COPY --from=dockercli /usr/local/bin/docker ", text):
        programs.add("docker")
    if re.search(r"COPY docker-compose-shim /usr/local/bin/docker-compose", text):
        programs.add("docker-compose")
    return programs | {"python3", "openssl", "sh", "env"}      # python:*-slim has these


def program_calls():
    """(file, function, program) for every subprocess.run/Popen/check_output and every host.run([...]) in selfadmin whose
    program is written out."""
    for path in sorted(glob.glob(os.path.join(ROOT, "selfadmin", "*.py"))):
        tree = ast.parse(open(path, encoding="utf-8").read())
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for call in ast.walk(fn):
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                        and call.func.attr in ("run", "Popen", "check_output", "check_call") and call.args):
                    continue
                argv = call.args[0]
                if isinstance(argv, ast.List) and argv.elts and isinstance(argv.elts[0], ast.Constant) \
                        and isinstance(argv.elts[0].value, str):
                    yield os.path.basename(path), fn.name, argv.elts[0].value


def test_no_selfadmin_code_runs_a_program_its_container_lacks():
    calls = list(program_calls())
    assert ("appops.py", "_openssl", "openssl") in calls and ("payments.py", "_decode", "zstd") in calls   # it reads
    have = image_programs()
    missing = sorted({(f, fn, p) for f, fn, p in calls if p not in have and p not in HOST_ONLY})
    assert not missing, f"not in the selfadmin container (stack/scheduler/Dockerfile): {missing}"
    host = {(f, fn) for f, fn, p in calls if p in HOST_ONLY}
    assert host <= HOST_ONLY_OK, f"a host-only program outside the legacy layout's code: {host - HOST_ONLY_OK}"


def test_the_host_only_callers_are_gated_to_the_legacy_layout():
    src = {f: open(os.path.join(ROOT, "selfadmin", f), encoding="utf-8").read() for f in ("execute.py", "selfupdate.py")}
    for name in ("_job_states", "v_job_run", "v_logs", "v_module_set"):
        body = src["execute.py"].split(f"def {name}(", 1)[1].split("\ndef ", 1)[0]
        assert 'layout() == "legacy"' in body or 'layout() == "hardened"' in body, name
    launch = src["selfupdate.py"].split("def launch(", 1)[1].split("\ndef ", 1)[0]
    assert "if hardened():" in launch and launch.index("if hardened():") < launch.index('"systemd-run"')
    assert 'return execute.layout() == "hardened"' in src["selfupdate.py"].split("def hardened(", 1)[1].split("\ndef ", 1)[0]


def test_the_app_starts_no_host_unit_on_the_stack(monkeypatch):
    ran = []
    monkeypatch.delenv("SELFADMIN_NOTIFY", raising=False)
    monkeypatch.setattr(appops.subprocess, "run", lambda argv, **kw: ran.append(argv))
    monkeypatch.setattr(appops.store, "cfg", lambda k, d="": "hardened" if k == "STACK_LAYOUT" else d)
    monkeypatch.setattr(appops.shutil, "which", lambda name: "/usr/bin/" + name)
    appops.ops_host_start("secrets-apply.service")
    assert ran == []                                            # the stack: the scheduler's job applies it
    monkeypatch.setattr(appops.store, "cfg", lambda k, d="": d)
    monkeypatch.setattr(appops.shutil, "which", lambda name: None)
    appops.ops_host_start("secrets-apply.service")
    assert ran == []                                            # no systemd here at all
    monkeypatch.setattr(appops.shutil, "which", lambda name: "/usr/bin/" + name)
    appops.ops_host_start("secrets-apply.service")
    assert ran == [["systemctl", "--user", "start", "--no-block", "secrets-apply.service"]]   # the legacy host

    def gone(argv, **kw):
        raise FileNotFoundError(argv[0])
    monkeypatch.setattr(appops.subprocess, "run", gone)
    appops.ops_host_start("secrets-apply.service")              # staged all the same: never an internal error


def test_an_unreadable_compressed_event_is_no_approval_not_an_internal_error(monkeypatch):
    def gone(argv, **kw):
        raise FileNotFoundError(argv[0])
    monkeypatch.setattr(payments.subprocess, "run", gone)
    assert payments._decode({"event_json": None, "event_zstd": b"\x28\xb5\x2f\xfd"}) == {}


def secrets_apply_command() -> list[str]:
    jobs = tomllib.load(open(os.path.join(ROOT, "config", "jobs.toml"), "rb"))["jobs"]
    (cmd,) = jobs["secrets-apply"]["run"]
    return shlex.split(cmd)


@pytest.mark.parametrize("staged", ["none", "panel", "app"])
def test_the_scheduler_applies_what_the_panel_or_the_app_staged(tmp_path, staged):
    """The job runs every minute and starts the applier only when there is something to apply: the panel's request
    file, or the change the app staged in the selfadmin state directory."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "apply-staged-secrets.py").write_text("open('applied', 'w').write('yes')\n")
    (tmp_path / "secrets-panel" / "data").mkdir(parents=True)
    state = tmp_path / "state"
    (state / "selfadmin").mkdir(parents=True)
    if staged == "panel":
        (tmp_path / "secrets-panel" / "data" / "apply.request").write_text("")
    if staged == "app":
        (state / "selfadmin" / "app-staged-secrets.json").write_text("{}")
    r = subprocess.run(secrets_apply_command(), cwd=tmp_path, env={**os.environ, "MYBOT_STATE_DIR": str(state)},
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "applied").exists() == (staged != "none")


def test_the_app_stages_where_the_scheduler_looks():
    src = open(os.path.join(ROOT, "scripts", "apply-staged-secrets.py"), encoding="utf-8").read()
    assert '"selfadmin", "app-staged-secrets.json"' in src
    assert "$MYBOT_STATE_DIR/selfadmin/app-staged-secrets.json" in " ".join(secrets_apply_command())


def _stack_init():
    spec = importlib.util.spec_from_file_location("stack_init_dirs", os.path.join(ROOT, "scripts", "stack-init.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_directory_docker_made_as_root_does_not_stop_a_secrets_sync(tmp_path, monkeypatch):
    init = _stack_init()
    d = tmp_path / "mcp-custom"
    assert init.own_private_dir(str(d), 1000, 1000) == "" and (d.stat().st_mode & 0o777) == 0o700
    os.chmod(d, 0o755)
    me = os.getuid()
    monkeypatch.setattr(init.os, "getuid", lambda: me + 1)     # someone else's (root's) directory, as this user
    why = init.own_private_dir(str(d), 1000, 1000)
    assert "Docker made it" in why and "chown 1000:1000" in why
    assert (d.stat().st_mode & 0o777) == 0o755                   # left as it was; no PermissionError
    chowned = []
    monkeypatch.setattr(init.os, "getuid", lambda: 0)          # as root: handed to the installation's user
    monkeypatch.setattr(init.os, "stat", lambda p, *a, **k: os.stat_result((0o40755, 0, 0, 0, 0, 0, 0, 0, 0, 0)))
    monkeypatch.setattr(init.os, "chown", lambda p, u, g: chowned.append((p, u, g)))
    assert init.own_private_dir(str(d), 1000, 1000) == "" and chowned == [(str(d), 1000, 1000)]


def test_stack_init_makes_the_proxys_dirs_through_the_check():
    src = open(os.path.join(ROOT, "scripts", "stack-init.py"), encoding="utf-8").read()
    block = src[src.index('for sub in ("slack", "mcp-custom", "garmin"):'):][:400]
    assert "own_private_dir(" in block and "os.chmod" not in block
