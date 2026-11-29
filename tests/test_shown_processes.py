# SPDX-License-Identifier: AGPL-3.0-only
"""Services shown before they move: the connector of a whole tree, each tree in a process of its own
(tests/connector_process.py). Each tree is a copy in a temporary directory. No server, container or other program is
started: the helper refuses sockets, the name lookups it lists and starting programs, and reports opened or listed
files of the tree and opened files of the checkout. It is a test check, not a sandbox (see its watcher)."""
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROCESS = ROOT / "tests" / "connector_process.py"
READER = "scripts/shown_services.py"
SHOWN = "connectors/shown"
CAL = "calendar"
SETTINGS = {"STACK_LAYOUT": "hardened", "MODULES": "suslik,gmail,calendar", "COMPOSE_PROJECT_NAME": "bot", "DATA_DIR": "/nowhere"}
SECRETS = {"GOOGLE_REFRESH_TOKEN_OLD": "1//invented"}
REQUESTS = [["GET", f"/v1/ext/{CAL}", ""], ["PUT", f"/v1/ext/{CAL}", '{"on": true}'], ["PUT", f"/v1/ext/{CAL}", '{"on": false}'],
            ["POST", f"/v1/ext/{CAL}/run/export", ""], ["POST", f"/v1/ext/{CAL}/signin", "{}"]]
CONFIG = ("models.json", "jobs.toml", "instance_settings.py")


def new_tree(tmp_path) -> pathlib.Path:
    """This checkout's connector and what it loads: no settings, secrets or state of any installation."""
    root = tmp_path / "tree"
    skip = shutil.ignore_patterns("__pycache__", "*.pyc")
    for part in ("scripts", "selfadmin", "connectors", "stack/cxegress"):
        shutil.copytree(ROOT / part, root / part, ignore=skip, symlinks=True)
    (root / "config").mkdir()
    for name in CONFIG:
        shutil.copy(ROOT / "config" / name, root / "config" / name)
    return root


def files(folder: pathlib.Path) -> dict:
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def ask(root, tmp_path, settings=SETTINGS, **more):
    """What the tree's connector answers, after checking that it stayed in its tree and changed nothing."""
    state, home = tmp_path / "state", tmp_path / "home"
    for folder in (state, home):
        folder.mkdir(exist_ok=True)
    (home / "instance.env").write_text("OWNER_TZ=UTC\n")
    before = files(root), files(state), files(home)
    plan = {"root": str(root), "checkout": str(ROOT), "state": str(state), "settings": settings, "secrets": SECRETS,
            "requests": REQUESTS, **more}
    env = {"HOME": str(home), "MYBOT_ROOT": str(root), "MYBOT_STATE_DIR": str(state), "LANG": "C.UTF-8",
           "MYBOT_INSTANCE_ENV": str(home / "instance.env")}
    done = subprocess.run([sys.executable, "-I", str(PROCESS)], input=json.dumps(plan), capture_output=True, text=True,
                          cwd=home, env=env, timeout=60)
    assert done.returncode == 0, done.stderr[-3000:]
    out = json.loads(done.stdout)
    assert out["denied"] == [] and out["outside"] == [] and out["asked"] == []
    assert (out["busy"], out["logins"]) == (None, {}) and (out["switched"] == {}) is ("switch" not in more)
    assert (files(root), files(state), files(home)) == before
    assert "scripts/connector.py" in out["loaded"] and "connectors/schema.json" in out["loaded"]
    return out


@pytest.mark.parametrize("folder", ["there", "missing", "half written"])
@pytest.mark.parametrize("reader", ["there", "missing", "half written"])
def test_the_new_connector_starts_with_any_mix_of_the_other_new_files(tmp_path, reader, folder):
    root = new_tree(tmp_path)
    service = root / SHOWN / CAL / "service.json"
    if reader == "missing":
        (root / READER).unlink()
    elif reader == "half written":
        (root / READER).write_text((ROOT / READER).read_text().split("def _read(")[0] + "def _read(")
    if folder == "missing":
        shutil.rmtree(root / SHOWN)
    elif folder == "half written":
        service.write_text(service.read_text()[:40])
    out = ask(root, tmp_path)
    used = reader == folder == "there"
    ids = [e["id"] for e in out["extensions"]]
    assert ids and (CAL in ids) is used
    assert [status for status, _ in out["answers"]] == ([200] + [501] * 4 if used else [404] * 5)
    assert len([line for line in out["logs"] if line.startswith("shown services:")]) == (0 if used else 1)
