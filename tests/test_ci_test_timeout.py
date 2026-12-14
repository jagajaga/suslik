# SPDX-License-Identifier: AGPL-3.0-only
"""pytest.ini's per-test timeout: a test stuck or far too slow ends the run with every thread's stack, well before
CI's unit job is cancelled at its timeout with nothing in the log (2026-12-14: a shard of one mutant file ran past
the job's 20 minutes and printed nothing)."""
import configparser
import os
import subprocess
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INI = os.path.join(ROOT, "pytest.ini")


def _ini():
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(INI, encoding="utf-8")
    return cp["pytest"]


def _unit_job_minutes():
    with open(os.path.join(ROOT, ".github", "workflows", "test.yml"), encoding="utf-8") as f:
        return int(yaml.safe_load(f)["jobs"]["unit"]["timeout-minutes"])


def test_the_timeout_ends_the_run_well_inside_the_unit_job():
    ini = _ini()
    timeout = float(ini.get("faulthandler_timeout", "0"))
    assert timeout > 0, "pytest.ini sets no faulthandler_timeout"
    # Half the job at most: the job's setup takes minutes, and the stack must reach the log before the cancel.
    assert timeout <= _unit_job_minutes() * 60 / 2, (timeout, _unit_job_minutes())
    assert ini.get("faulthandler_exit_on_timeout", "").strip().lower() == "true", \
        "the timeout only dumps stacks and lets the test run on"


def test_a_stuck_fixture_fails_fast_with_its_stack(tmp_path):
    """The repo's pytest.ini with only the number made small: a module fixture that would sleep two minutes ends the
    run in seconds, exit 1, its frame named on stderr."""
    (tmp_path / "test_stuck.py").write_text(
        "import time\nimport pytest\n\n\n@pytest.fixture(scope='module')\ndef stuck_fixture():\n"
        "    time.sleep(120)\n\n\ndef test_quick():\n    pass\n\n\ndef test_waits(stuck_fixture):\n    pass\n",
        encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-c", INI,
                        "--rootdir", str(tmp_path), "-o", "faulthandler_timeout=1", str(tmp_path / "test_stuck.py")],
                       cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 1, (r.returncode, r.stdout[-2000:], r.stderr[-2000:])
    assert "Timeout (0:00:01)!" in r.stderr, r.stderr[-2000:]
    assert 'test_stuck.py", line 7 in stuck_fixture' in r.stderr, r.stderr[-2000:]
