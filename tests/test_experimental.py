# SPDX-License-Identifier: AGPL-3.0-only
"""The experimental instance beside a main one (scripts/experimental.py, docs/CHANNELS.md): it refuses settings under
which it could write the main instance's data, and its nightly graph refresh skips rather than risk the main one."""
import importlib.util
import os
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("experimental", os.path.join(ROOT, "scripts", "experimental.py"))
exp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exp)
GB = exp.GB

GOOD = {"EXPERIMENTAL_OF_DATA_DIR": "/srv/main-data", "EXPERIMENTAL_OF_ASSISTANT_DIR": "/srv/main-home",
        "EXPERIMENTAL_OF_PROJECT": "main", "EXPERIMENTAL_GATEWAY_PORT": "18793",
        "DATA_DIR": "/srv/exp/data", "STATE_DIR": "/srv/exp/state", "OPENCLAW_CONFIG_DIR": "/srv/exp/home",
        "SETUP_STATE_DIR": "/srv/exp/setup", "COMPOSE_PROJECT_NAME": "exp", "STACK_NET": "10.213.9",
        "STACK_LAYOUT": "hardened"}


def test_its_own_settings_pass():
    assert exp.settings_problems(GOOD, "2.28.0") == []


@pytest.mark.parametrize("change,why", [
    ({"DATA_DIR": "/srv/main-data"}, "DATA_DIR"),                         # the main instance's own
    ({"STATE_DIR": "/srv/main-data/state"}, "STATE_DIR"),                 # inside it
    ({"OPENCLAW_CONFIG_DIR": "/srv/main-home"}, "OPENCLAW_CONFIG_DIR"),
    ({"DATA_DIR": "/srv"}, "DATA_DIR"),                                   # around it
    ({"SETUP_STATE_DIR": ""}, "SETUP_STATE_DIR"),                         # its default is shared
    ({"STACK_NET": ""}, "STACK_NET"),
    ({"STACK_NET": "10.213.7"}, "STACK_NET"),
    ({"COMPOSE_PROJECT_NAME": "main"}, "COMPOSE_PROJECT_NAME"),
    ({"EXPERIMENTAL_OF_ASSISTANT_DIR": ""}, "EXPERIMENTAL_OF_ASSISTANT_DIR"),
    ({"EXPERIMENTAL_GATEWAY_PORT": "x"}, "EXPERIMENTAL_GATEWAY_PORT"),
    ({"STACK_LAYOUT": "legacy"}, "STACK_LAYOUT"),
])
def test_settings_that_could_touch_the_main_instance_are_refused(change, why):
    problems = exp.settings_problems({**GOOD, **change}, "2.28.0")
    assert any(why in p for p in problems), problems


def test_a_compose_without_override_is_refused():
    assert any("2.24" in p for p in exp.settings_problems(GOOD, "2.20.3"))
    assert exp.settings_problems(GOOD, "v2.24.0") == [] and exp.settings_problems(GOOD, "") == []


SNAP = "20261213113451325910_timestamp_1733758"
OLD = "20261212233451330487_timestamp_1732702"


def test_the_refresh_waits_until_the_snapshots_are_settled():
    now = 1_000_000.0
    settled = [(OLD, now - 50_000, 10), (SNAP, now - 3600, 12)]
    assert exp.snapshot_problem(settled, settled, now) is None
    assert exp.newest_snapshot(settled + [(".lock", now, 0)])[0] == SNAP
    assert "changing" in exp.snapshot_problem(settled, [(OLD, now - 50_000, 10), (SNAP, now - 3600, 13)], now)
    fresh = [(OLD, now - 50_000, 10), (SNAP, now - 120, 12)]
    assert "120 s ago" in exp.snapshot_problem(fresh, fresh, now)
    assert "no snapshot" in exp.snapshot_problem([], [], now)


def test_the_refresh_keeps_the_disk_floors():
    assert exp.disk_problem(20 * GB, 2 * GB, 25 * GB, 8 * GB, 5 * GB) is None
    assert "would fall to 7.0 GB" in exp.disk_problem(9 * GB, 2 * GB, 25 * GB, 8 * GB, 5 * GB)
    assert "Docker" in exp.disk_problem(20 * GB, 2 * GB, 4 * GB, 8 * GB, 5 * GB)


def test_the_refresh_leaves_the_main_instance_its_memory():
    assert exp.memory_problem(13 * GB, 5 * GB, 4 * GB) is None
    assert "only 3.0 GB" in exp.memory_problem(8 * GB, 5 * GB, 4 * GB)
    assert exp.mem_bytes("5g") == 5 * GB and exp.mem_bytes("512m") == 512 * 1024 ** 2
    assert exp.mem_available("MemTotal: 1 kB\nMemAvailable:   2048 kB\n") == 2 * 1024 ** 2


def test_a_live_call_or_a_check_that_says_so_blocks_it():
    seen = []

    def runner(cmd, **_kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, runner.rc, "", "")
    runner.rc = 3
    assert exp.live_call("main", runner) is True
    runner.rc = 0
    assert exp.live_call("main", runner) is False
    assert seen[0] == ["docker", "exec", "main-suslik-gateway-1", "suslik-admin", "live", "status"]


def test_the_release_s_files_are_checked_against_its_sums():
    import hashlib
    data = b"graph-tools ghcr.io/o/r/graph-tools@sha256:" + b"a" * 64 + b"\n"
    sums = f"{hashlib.sha256(data).hexdigest()}  images.lock\n"
    assert exp.sums_ok(sums, "images.lock", data) and not exp.sums_ok(sums, "images.lock", data + b"x")
    assert not exp.sums_ok(sums, "experimental.json", data)
    assert exp.lock_lines(data.decode() + "# comment\n") == {"graph-tools": "ghcr.io/o/r/graph-tools@sha256:" + "a" * 64}


def test_scripts_stack_checks_the_settings_of_an_experimental_instance():
    text = open(os.path.join(ROOT, "scripts", "stack"), encoding="utf-8").read()
    assert 'if [ -n "${EXPERIMENTAL_OF_DATA_DIR:-}" ]' in text and "experimental.py\" check-settings" in text


def test_ship_copies_images_only_to_another_docker(monkeypatch):
    calls = []
    monkeypatch.setattr(exp, "run", lambda cmd, dry_run, **kw: calls.append((cmd if isinstance(cmd, str) else " ".join(cmd), kw.get("check", True))))
    images = {"ghcr.io/o/r/gateway:exp-9": "ghcr.io/o/r/gateway@sha256:" + "a" * 64}
    exp.deliver("host", images, same=True, dry_run=False, env={})
    # a workspace on the server itself: the pull is the delivery, and nothing of it is removed
    assert [c for c, _ in calls] == ["docker pull -q ghcr.io/o/r/gateway@sha256:" + "a" * 64,
                                     "docker tag ghcr.io/o/r/gateway@sha256:" + "a" * 64 + " ghcr.io/o/r/gateway:exp-9"]
    calls.clear()
    exp.deliver("host", images, same=False, dry_run=False, env={})
    assert any("docker load" in c and "ssh host" in c for c, _ in calls)
    rmi = [(c, check) for c, check in calls if c.startswith("docker rmi")]
    assert rmi and not rmi[0][1], "removing this machine's copy is best effort"


def test_docker_id_is_empty_when_docker_does_not_answer(monkeypatch):
    monkeypatch.setattr(exp.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 1, "", "no"))
    assert exp.docker_id(None) == "" and exp.docker_id("host") == ""
