# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/ci-slot.sh's order among waiters: a lower rank first, then whoever waited longest; and `outranked`, which
tells a long holder (setup.yml's full browsers run) that a shorter run waits, so it stands aside."""
import os
import subprocess
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SLOT = os.path.join(ROOT, "scripts", "ci-slot.sh")
pytestmark = pytest.mark.skipif(subprocess.run(["sh", "-c", "command -v flock"], capture_output=True).returncode != 0,
                                reason="no flock here")


def run(tmp_path, *args):
    env = {**os.environ, "CI_SLOT_DIR": str(tmp_path)}
    for k in ("CI_SLOT_PR", "GH_TOKEN"):
        env.pop(k, None)
    return subprocess.run(["bash", SLOT, *args], capture_output=True, text=True, env=env, timeout=30)


def waiting(tmp_path, name):
    d = tmp_path / "pool.waiting"
    d.mkdir(exist_ok=True)
    (d / name).touch()


def take_and_give(tmp_path, rank):
    r = run(tmp_path, "take", "pool", "1", "0", "60", rank)
    if r.returncode == 0:
        run(tmp_path, "give", r.stdout.strip().split("=", 1)[1])
    return r


def test_a_free_slot_is_taken_and_given_back(tmp_path):
    r = take_and_give(tmp_path, "2")
    assert r.returncode == 0 and r.stdout.startswith("CI_SLOT_PID=")
    assert take_and_give(tmp_path, "2").returncode == 0


def test_a_lower_rank_waiting_goes_first(tmp_path):
    waiting(tmp_path, "1.1000000000.1.box")
    r = take_and_give(tmp_path, "2")
    assert r.returncode == 1 and "no pool slot free" in r.stderr


def test_among_one_rank_who_waited_longer_goes_first(tmp_path):
    waiting(tmp_path, f"2.{int(time.time()) - 60}.1.box")
    assert take_and_give(tmp_path, "2").returncode == 1
    # one who began to wait later does not hold this one back, nor does a higher rank
    (tmp_path / "pool.waiting" / f"2.{int(time.time()) - 60}.1.box").unlink()
    waiting(tmp_path, f"2.{int(time.time()) + 60}.1.box")
    waiting(tmp_path, "6.1000000000.1.box")
    assert take_and_give(tmp_path, "2").returncode == 0


def test_outranked_says_whether_a_shorter_run_waits(tmp_path):
    assert run(tmp_path, "outranked", "pool", "6").returncode == 1
    waiting(tmp_path, "6.1000000000.1.box")
    assert run(tmp_path, "outranked", "pool", "6").returncode == 1        # its own rank does not count
    waiting(tmp_path, "2.1000000000.1.box")
    assert run(tmp_path, "outranked", "pool", "6").returncode == 0
    assert run(tmp_path, "outranked", "pool", "2").returncode == 1
    # a waiter that stopped touching its mark a minute ago is gone
    old = time.time() - 120
    os.utime(tmp_path / "pool.waiting" / "2.1000000000.1.box", (old, old))
    assert run(tmp_path, "outranked", "pool", "6").returncode == 1
    assert run(tmp_path, "outranked", "Pool!", "6").returncode == 2
