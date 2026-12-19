# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core, desk-llm and desk-llm-proxy's entry points: each reads only its SETTINGS table (which the stack's
compose is checked against), binds only its own interface address (the circles design §13), and answers `--check`
without starting anything."""
from __future__ import annotations

import ast
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
FD = os.path.join(ROOT, "frontdesk")
sys.path.insert(0, FD)

import fdhttp as H  # noqa: E402
from frontdesk_kit import Owner  # noqa: E402

# module -> (its listener settings, what else it needs to get as far as binding)
ENTRIES = {
    "core": (["DESK_LISTEN"], {}),
    "llm": (["LLM_LISTEN"], {"PROXY_URL": "http://127.0.0.1:9"}),
    "llmproxy": (["PROXY_LISTEN"], {"DESK_LLM_API_KEY": "sk-test-not-a-key"}),
}
ALL_SETTINGS = {"CIRCLES_DIR", "DESK_LISTEN", "DESK_GATE_LISTEN", "DESK_LLM_URL", "ASKER_HOST", "ASK_TTL_DAYS",
                "AUDIT_DAYS", "FRONTDESK_PEERS", "DESK_LLM_KEYS", "LLM_LISTEN", "PROXY_URL", "DESK_LLM_API_KEY",
                "DESK_EGRESS", "PROXY_STATE", "PROXY_LISTEN", "AUTO_ANSWERS", "FEDERATION_URL", "AI_PROVIDER",
                "GRAPH_LLM_PROVIDER", "OPENCLAW_DB", "SUBSCRIPTION_CAP_STATE", "SUBSCRIPTION_HARD_STOP",
                "DRAFT_MODEL"}


def run(module, env, *args, timeout=20):
    base = {k: v for k, v in os.environ.items() if k not in ALL_SETTINGS and not k.startswith("PYTEST_")}
    return subprocess.run([sys.executable, os.path.join(FD, f"{module}.py"), *args], env={**base, **env},
                          capture_output=True, text=True, timeout=timeout)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.parametrize("module", list(ENTRIES))
@pytest.mark.parametrize("value", [None, "0.0.0.0:8790", ":8790", "[::]:8790", "*:8790", "127.0.0.1", "::"])
def test_no_listener_without_an_address_of_its_own(module, value, tmp_path):
    """Unset, no host, a wildcard address or no port: the service stops before binding anything, and says why."""
    (name,), extra = ENTRIES[module]
    env = {**extra, "CIRCLES_DIR": str(tmp_path), "DESK_LLM_KEYS": str(tmp_path), "PROXY_STATE": str(tmp_path)}
    if value is not None:
        env[name] = value
    p = run(module, env)
    assert p.returncode != 0 and name in p.stderr, (p.returncode, p.stderr[-400:])
    assert ("is not set" if value is None else "never a wildcard") in p.stderr


@pytest.mark.parametrize("module", list(ENTRIES))
def test_check_answers_for_the_listener_and_starts_nothing(module):
    """--check exits 0 when its listener answers HTTP (any status: the probe carries no bearer) and 1 when nothing
    does; it needs none of the service's other settings and starts no server of its own."""
    (name,), _ = ENTRIES[module]
    srv = H.serve(H.Router(), "127.0.0.1", 0, "a-bearer", "check")
    try:
        port = srv.server_address[1]
        up = run(module, {name: f"127.0.0.1:{port}"}, "--check")
        assert up.returncode == 0, up.stderr[-400:]
        down = run(module, {name: f"127.0.0.1:{free_port()}"}, "--check")
        assert down.returncode == 1, down.stderr[-400:]
        wild = run(module, {name: f"0.0.0.0:{port}"}, "--check")
        assert wild.returncode != 0 and "never a wildcard" in wild.stderr                   # still no wildcard
    finally:
        srv.shutdown()


def test_desk_cores_check_wants_every_listener_it_has():
    srv = H.serve(H.Router(), "127.0.0.1", 0, "a-bearer", "check")
    try:
        here = f"127.0.0.1:{srv.server_address[1]}"
        assert run("core", {"DESK_LISTEN": here, "DESK_GATE_LISTEN": here}, "--check").returncode == 0
        assert run("core", {"DESK_LISTEN": here, "DESK_GATE_LISTEN": f"127.0.0.1:{free_port()}"},
                   "--check").returncode == 1
    finally:
        srv.shutdown()


@pytest.mark.parametrize("module", list(ENTRIES))
def test_the_code_reads_only_its_settings_table(module):
    """Every environment read goes through H.setting/H.own_listen/H.setting_file on SETTINGS (desk-llm's per-request
    worker aside, whose environment its own server sets), every name it reads is in the table, and every entry in
    the table is read: compose can be checked against SETTINGS and nothing else."""
    import importlib
    mod = importlib.import_module(module)
    table = mod.SETTINGS
    assert set(table) == {"env", "files"}
    for name, spec in table["env"].items():
        assert set(spec) == {"required", "default", "about"} and isinstance(spec["required"], bool), name
        assert not (spec["required"] and spec["default"] is not None), name
    for name, spec in table["files"].items():
        assert set(spec) == {"under", "path", "when", "about"} and spec["under"] in table["env"], name
        assert spec["when"] in table["env"] and not os.path.isabs(spec["path"]), name
    tree = ast.parse(open(os.path.join(FD, f"{module}.py"), encoding="utf-8").read())
    worker = {n for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) and f.name == "worker" for n in ast.walk(f)}
    read_env, read_files = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in ("environ", "getenv") and node not in worker:
            raise AssertionError(f"{module}: reads os.{node.attr} outside SETTINGS (line {node.lineno})")
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "H" \
                and node.attr in ("env", "listen_addr"):
            raise AssertionError(f"{module}: H.{node.attr} outside SETTINGS (line {node.lineno})")
        if isinstance(node, ast.Call) and node.args and isinstance(node.args[-1], ast.Constant):
            fn = node.func
            called = fn.attr if isinstance(fn, ast.Attribute) else fn.id if isinstance(fn, ast.Name) else None
            if called in ("setting", "own_listen", "s"):
                read_env.add(node.args[-1].value)
            elif called == "setting_file":
                read_files.add(node.args[-1].value)
    assert read_env <= set(table["env"]) and read_files == set(table["files"]), (read_env, read_files)
    under = {spec["under"] for spec in table["files"].values()}
    assert set(table["env"]) == read_env | under, set(table["env"]) - read_env - under


@pytest.mark.parametrize("value, on", [(None, False), ("", False), ("off", False), ("true", False), ("on", True)])
def test_automatic_answers_are_available_only_with_the_setting_on(value, on, tmp_path, monkeypatch):
    """AUTO_ANSWERS: anything but `on`, unset included, leaves automatic answers unavailable in the desk main builds."""
    import core

    class Built(Exception):
        pass

    def built(desk):
        raise Built(desk.auto_answers)
    monkeypatch.delenv("AUTO_ANSWERS", raising=False)
    if value is not None:
        monkeypatch.setenv("AUTO_ANSWERS", value)
    for k in ("DESK_GATE_LISTEN", "DESK_LLM_URL", "FRONTDESK_PEERS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CIRCLES_DIR", str(tmp_path))
    monkeypatch.setenv("DESK_LISTEN", f"127.0.0.1:{free_port()}")
    monkeypatch.setattr(core.R, "owner_router", built)
    with pytest.raises(Built) as e:
        core.main()
    assert e.value.args == (on,)


def test_automatic_answers_the_peers_module_and_federation_s_address_work_together(tmp_path, monkeypatch):
    """desk-core's main with AUTO_ANSWERS, FRONTDESK_PEERS and FEDERATION_URL set at once: each takes effect. The owner's
    peers route, over HTTP, answers what federation at that address says, for its bearer."""
    import core
    import peers

    class Started(Exception):
        pass

    def started(desk, stop):
        raise Started(desk)
    seen, servers, serve, port = [], [], H.serve, free_port()
    fed = H.Router()
    fed.add("GET", "/v1/peers", lambda req: (seen.append(req["headers"].get("authorization")),
                                             (200, {"peers": [{"fp": "ab" * 32, "state": "ready"}]}))[1])
    fed_srv = H.serve(fed, "127.0.0.1", 0, "f" * 43, "federation")
    for name, token in (("suslik-gateway-desk-core", "g" * 43), ("federation-local", "f" * 43)):
        d = tmp_path / "keys" / name
        d.mkdir(parents=True)
        (d / "bearer").write_text(token)
    Owner(str(tmp_path))
    monkeypatch.delenv("DESK_GATE_LISTEN", raising=False)
    monkeypatch.delenv("DESK_LLM_URL", raising=False)
    for k, v in (("CIRCLES_DIR", str(tmp_path)), ("DESK_LISTEN", f"127.0.0.1:{port}"), ("AUTO_ANSWERS", "on"),
                 ("FRONTDESK_PEERS", "peers"), ("FEDERATION_URL", f"http://127.0.0.1:{fed_srv.server_address[1]}")):
        monkeypatch.setenv(k, v)
    for name in ("FED", "_CONNECT"):
        monkeypatch.setattr(peers, name, None)                             # main connects it; undone afterwards
    monkeypatch.setattr(peers, "start", lambda ctx: None)                  # its receive loop: not what is asked here
    monkeypatch.setattr(core, "worker", started)
    monkeypatch.setattr(H, "serve", lambda *a: servers.append(serve(*a)) or servers[-1])
    try:
        with pytest.raises(Started) as e:
            core.main()
        (desk,) = e.value.args
        assert desk.auto_answers is True and desk.peers is peers
        status, out = H.call(f"http://127.0.0.1:{port}/v1/peers", "GET", bearer="g" * 43, timeout=10)
        assert status == 200 and [p["fp"] for p in out["peers"]] == ["ab" * 32], out
        assert len(seen) == 1
    finally:
        for srv in (fed_srv, *servers):
            srv.shutdown()


def test_no_deployment_sets_automatic_answers_on():
    """AUTO_ANSWERS is in no compose file, module, script, unit or settings template: only tests, and their own
    overrides, set it."""
    root = Path(FD).parent
    files = [p for d in ("config", "connectors", "frontdesk", "install", "scripts", "selfadmin", "setup", "stack")
             for p in (root / d).rglob("*")]
    files = [p for p in [*files, *root.glob("*")] if p.is_file() and "__pycache__" not in p.parts]
    assert len(files) > 200 and any("compose" in p.name for p in files)
    found = [p.relative_to(root).as_posix() for p in files if b"AUTO_ANSWERS" in p.read_bytes()]
    assert found == ["frontdesk/core.py"], found
