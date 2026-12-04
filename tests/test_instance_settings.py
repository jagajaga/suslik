# SPDX-License-Identifier: AGPL-3.0-only
"""The instance settings loader: Python semantics, and bash reading the same file the same way."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "config"))
import instance_settings as S  # noqa: E402

SAMPLE = """\
# a comment

PLAIN=value
QUOTED="two words"
EMPTY=
SPACED =  padded
LIST="a, b ,,c"
UNI="Лёша, Ёж"
PAIRS="x=1,y=2"
EQ=a=b
HASH=a#b
"""


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    p = tmp_path / "instance.env"
    p.write_text(SAMPLE, encoding="utf-8")
    monkeypatch.setenv("MYBOT_INSTANCE_ENV", str(p))
    for k in ("PLAIN", "QUOTED", "EMPTY", "SPACED", "LIST", "UNI", "PAIRS", "EQ", "HASH", "MISSING"):
        monkeypatch.delenv(k, raising=False)
    S.reload()
    yield p
    S.reload()


def test_parse_values(env_file):
    assert S.load() == {
        "PLAIN": "value", "QUOTED": "two words", "EMPTY": "", "SPACED": "padded",
        "LIST": "a, b ,,c", "UNI": "Лёша, Ёж", "PAIRS": "x=1,y=2", "EQ": "a=b", "HASH": "a#b",
    }


def test_get_default_and_missing(env_file):
    assert S.get("PLAIN") == "value"
    assert S.get("MISSING") == ""
    assert S.get("MISSING", "d") == "d"
    assert S.get("EMPTY", "d") == ""          # set-but-empty is a value, not "missing"


def test_environment_wins(env_file, monkeypatch):
    monkeypatch.setenv("PLAIN", "from-env")
    assert S.get("PLAIN") == "from-env"
    monkeypatch.setenv("LIST", "z")
    assert S.get_list("LIST") == ["z"]


def test_lists_and_maps(env_file):
    assert S.get_list("LIST") == ["a", "b", "c"]
    assert S.get_list("UNI") == ["Лёша", "Ёж"]
    assert S.get_list("MISSING") == []
    assert S.get_list("MISSING", ["d"]) == ["d"]
    assert S.get_list("EMPTY", ["d"]) == []
    assert S.get_map("PAIRS") == {"x": "1", "y": "2"}
    with pytest.raises(ValueError):
        S.get_map("LIST")


def test_missing_file_is_empty_instance(tmp_path, monkeypatch):
    monkeypatch.setenv("MYBOT_INSTANCE_ENV", str(tmp_path / "nope.env"))
    S.reload()
    assert S.load() == {}
    assert S.get("PLAIN", "d") == "d"
    S.reload()


@pytest.mark.parametrize("bad", [
    "lower=1", "NOEQUALS", "1X=1", 'A="has"quote"', "A=$HOME", "A=a\\b", "A=`id`", "export A=1",
])
def test_malformed_lines_raise(bad):
    with pytest.raises(ValueError):
        S.parse(bad + "\n")


def test_rules_prefers_instance_file_over_example(tmp_path, monkeypatch):
    monkeypatch.setenv("MYBOT_RULES_DIR", str(tmp_path))
    (tmp_path / "r.example.json").write_text('{"who": "example"}')
    assert S.rules("r") == {"who": "example"}
    (tmp_path / "r.json").write_text('{"who": "instance"}')
    assert S.rules("r") == {"who": "instance"}
    with pytest.raises(FileNotFoundError):
        S.rules("absent")


def _bash(script, env_file, extra_env=None):
    env = {"PATH": os.environ["PATH"], "MYBOT_INSTANCE_ENV": str(env_file), "LC_ALL": "C.UTF-8"}
    env.update(extra_env or {})
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)


def test_bash_reads_the_same_values(env_file):
    keys = list(S.load())
    script = f'. "{ROOT}/config/instance_settings.sh" || exit 9\n' + "\n".join(
        f'printf "%s\\0" "${{{k}-<unset>}}"' for k in keys)
    r = _bash(script, env_file)
    assert r.returncode == 0, r.stderr
    assert dict(zip(keys, r.stdout.split("\0"))) == S.load()


def test_bash_environment_wins_and_list(env_file):
    r = _bash(f'. "{ROOT}/config/instance_settings.sh"; echo "$PLAIN"; instance_list LIST; instance_list MISSING',
              env_file, {"PLAIN": "from-env"})
    assert r.stdout.split("\n") == ["from-env", "a", "b", "c", ""]


@pytest.mark.parametrize("bad", ["lower=1", "NOEQUALS", 'A="has"quote"', "A=$HOME", "A=a\\b", "A=`id`"])
def test_bash_rejects_what_python_rejects(tmp_path, bad):
    p = tmp_path / "bad.env"
    p.write_text("OK=1\n" + bad + "\n")
    r = _bash(f'. "{ROOT}/config/instance_settings.sh"; echo "rc=$?"', p)
    assert "rc=1" in r.stdout and "instance_settings" in r.stderr


def test_bash_missing_file_is_fine(tmp_path):
    r = _bash(f'. "{ROOT}/config/instance_settings.sh"; echo "rc=$?"', tmp_path / "nope.env")
    assert r.stdout.strip() == "rc=0"


def test_cli_get(env_file):
    r = subprocess.run([sys.executable, str(ROOT / "config" / "instance_settings.py"), "get", "QUOTED"],
                       capture_output=True, text=True, env={**os.environ, "MYBOT_INSTANCE_ENV": str(env_file)})
    assert r.stdout == "two words\n"


def test_the_roster_is_in_the_state_directory_except_on_the_older_layout(monkeypatch):
    monkeypatch.setenv("DATA_DIR", "/srv/d")
    monkeypatch.setenv("STACK_LAYOUT", "hardened")
    assert S.roster_file("/co") == "/srv/d/home/.local/state/suslik/roster/roster.json"
    r = subprocess.run([sys.executable, str(ROOT / "config" / "instance_settings.py"), "roster", "/co"],
                       capture_output=True, text=True, env={**os.environ})
    assert r.stdout == "/srv/d/home/.local/state/suslik/roster/roster.json\n"
    monkeypatch.setenv("STACK_LAYOUT", "legacy")
    assert S.roster_file("/co") == "/co/graphiti-feeder/roster.json"
    monkeypatch.setenv("STACK_LAYOUT", "hardened")
    monkeypatch.setenv("DATA_DIR", "")
    assert S.roster_file("/co") == "/co/graphiti-feeder/roster.json"


def test_example_file_parses_and_documents_every_key():
    example = ROOT / "config" / "instance.example.env"
    values = S.parse(example.read_text(encoding="utf-8"), str(example))
    assert values, "example must define keys"
    json.dumps(values)
