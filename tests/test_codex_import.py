# SPDX-License-Identifier: AGPL-3.0-only
"""A provider switch must move both memory imports and their weekly usage meter."""
import json
import os
from pathlib import Path
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "graphiti-feeder")]
import ai_route
import ai_worker
import subscription_cap

ROUTE = dict(mode="codex", generation="active", model="openai/gpt-6.3-astra", runtime="openclaw")


@pytest.fixture
def tmp_path():
    """Short: a Unix socket's path holds 107 bytes, and a CI runner's own temporary directory can be longer."""
    with tempfile.TemporaryDirectory(prefix="ai", dir="/tmp") as d:
        yield Path(d)


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_worker_reads_only_the_openai_week_in_seconds(tmp_path, monkeypatch):
    reset = int(time.time()) + 86400
    sdk = tmp_path / "fake.mjs"
    sdk.write_text("""
export async function callGatewayFromCli(method) {
  if (method !== 'usage.status') throw Error();
  return {providers: [
    {provider: 'anthropic', windows: [{label: '168h', usedPercent: 99}]},
    {provider: 'openai', windows: [{label: '5h', usedPercent: 10},
      {label: '168h', usedPercent: 70, resetAt: RESET_MS}]}
  ]};
}
""".replace("RESET_MS", str(reset * 1000)))
    run = subprocess.run

    def execute(args, **kwargs):
        assert args[:3] == ["docker", "exec", "gateway"]
        code = args[-1].replace("/app/dist/plugin-sdk/gateway-runtime.js", sdk.as_uri())
        return run([*args[3:-1], code], **kwargs)

    monkeypatch.setattr(subprocess, "run", execute)
    assert ai_worker.weekly_usage("gateway") == {"used": 0.7, "reset": reset}


@pytest.fixture
def importer(tmp_path, monkeypatch):
    state = tmp_path / "selected-ai"
    state.mkdir()
    (state / "selected-ai.json").write_text(json.dumps(ROUTE))
    monkeypatch.setenv("FEEDER_LLM_PROVIDER", "gateway")
    monkeypatch.setenv("SUBSCRIPTION_CAP_STATE", str(tmp_path / "state.json"))
    (tmp_path / "owner-cap.json").write_text('{"cap":"30%"}')
    return state


def test_import_charges_only_the_rise_in_codex_usage(importer, tmp_path, monkeypatch):
    now = int(time.time())
    reset = now + 86400
    claude = tmp_path / "state.json"
    previous = json.dumps({"share": 0.30, "window": reset})
    claude.write_text(previous)
    meter = Mock(side_effect=[{"used": 0.4, "reset": reset}, {"used": 0.7, "reset": reset}])
    monkeypatch.setattr(ai_route, "request", meter)
    monkeypatch.setattr(time, "time", lambda: now)
    ai_route.check_import_cap(importer, ROUTE, os.environ)
    assert json.loads((tmp_path / "codex.json").read_text())["share"] == 0
    now += 60
    with pytest.raises(subscription_cap.CapPaused) as stopped:
        ai_route.check_import_cap(importer, ROUTE, os.environ)
    assert stopped.value.until == reset
    assert json.loads((tmp_path / "codex.json").read_text())["share"] == 0.3
    assert claude.read_text() == previous
    (tmp_path / "owner-cap.json").write_text('{"cap":"85%"}')
    ai_route.check_import_cap(importer, ROUTE, os.environ)


def test_missing_usage_stops_import_before_inference_but_not_chat(importer, tmp_path, monkeypatch):
    # Even a two-second-old cached reading is invalid after the weekly reset.
    now = time.time()
    (tmp_path / "codex.json").write_text(json.dumps({"window": now - 1, "last_t": now - 2}))
    handler = Mock(return_value=dict(ROUTE, text="reply"))
    meter = Mock(side_effect=subprocess.TimeoutExpired("usage.status", 22))
    monkeypatch.setattr(ai_worker, "weekly_usage", meter)
    monkeypatch.setattr(ai_worker, "call", handler)
    with socketserver.ThreadingUnixStreamServer(str(importer / "selected-ai.sock"), ai_worker.Worker) as server:
        server.container, server.paused_until = "gateway", 0
        server.lock_path, server.route = importer / "lock", importer / "selected-ai.json"
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            assert ai_route.request(importer, {"weekly": True, "generation": "old"}) == {}
            meter.assert_not_called()
            with pytest.raises(subscription_cap.CapPaused):
                ai_route.complete(tmp_path, "", "history")
            meter.assert_called_once_with("gateway")
            handler.assert_not_called()
            monkeypatch.delenv("FEEDER_LLM_PROVIDER")
            assert ai_route.complete(tmp_path, "", "chat")["text"] == "reply"
            handler.assert_called_once()
            handler.side_effect = ValueError()
            prompt = {"generation": ROUTE["generation"], "prompt": "history"}
            assert ai_route.request(importer, prompt) == {}
            assert 0 < ai_route.request(importer, prompt)["retry_after"] <= 60
            assert handler.call_count == 2
            server.route.write_text(json.dumps(dict(ROUTE, generation="next")))
            handler.side_effect = None
            assert ai_route.request(importer, dict(prompt, generation="next"))["text"] == "reply"
        finally:
            server.shutdown()
            thread.join()


def test_status_next_and_shell_guard_follow_the_current_week(importer, tmp_path):
    reset = int(time.time()) + 86400
    (tmp_path / "state.json").write_text(json.dumps({"window": reset, "share": 0.90}))
    (tmp_path / "codex.json").write_text(json.dumps({"window": reset, "share": 0.32}))
    (tmp_path / "progress.json").write_text('{"telegram":{"done":20,"left":3}}')
    settings = tmp_path / "instance.env"
    settings.write_text("MODULES=suslik,telegram\nGLOBAL_AI_MODE=codex\nGRAPH_LLM_PROVIDER=gateway\n")
    env = dict(os.environ, MYBOT_INSTANCE_ENV=str(settings), MEMORY_IMPORT_DIR=str(tmp_path),
               MEMORY_IMPORT_OWNER_CAP=str(tmp_path / "owner-cap.json"), GLOBAL_AI_MODE="codex",
               GRAPH_LLM_PROVIDER="gateway", SUSLIK_AI_DIR=str(importer), FEEDER_AGAIN_PAUSE_S="0")

    def invoke(*args):
        return subprocess.check_output(args, cwd=ROOT, env=env, text=True, timeout=10).strip()

    guard = ". scripts/feeder-guard.sh; if feeder_cap_paused; then echo paused; else echo ready; fi"
    assert invoke("bash", "-c", guard) == "paused"
    assert invoke(sys.executable, "scripts/memory_import.py", "next", "--source", "telegram").startswith(f"wait {reset} ")
    status = json.loads(invoke(sys.executable, "scripts/memory_import.py", "status"))
    assert status["state"] == "paused" and status["spent"] == {"share": 0.32}
    (tmp_path / "owner-cap.json").write_text('{"cap":"85%"}')
    assert invoke("bash", "-c", guard) == "ready"
    env.update(GLOBAL_AI_MODE="claude", GRAPH_LLM_PROVIDER="claude-subscription")
    assert invoke("bash", "-c", guard) == "paused"
    invoke("bash", "-c", ". scripts/feeder-guard.sh; feeder_again telegram 1")
    refreshed = json.loads((tmp_path / "status.json").read_text())
    assert refreshed["state"] == "importing" and refreshed["cap"] == {"share": 0.85}
    assert refreshed["spent"] == {"share": 0.32}


def test_import_waits_for_an_unsubmitted_request_and_rechecks_quota(importer, tmp_path, monkeypatch):
    cap = Mock()
    sleep = Mock()
    send = Mock(side_effect=[{"retry_after": 56}, dict(ROUTE, text="ok"), {}])
    monkeypatch.setattr(ai_route, "request", send)
    monkeypatch.setattr(ai_route, "check_import_cap", cap)
    monkeypatch.setattr(time, "sleep", sleep)
    assert ai_route.complete(tmp_path, "", "sample")["text"] == "ok"
    sleep.assert_called_once_with(56.1)
    assert cap.call_count == 2 and send.call_args_list[0] == send.call_args_list[1]
    with pytest.raises(RuntimeError):
        ai_route.complete(tmp_path, "", "failed")
    assert send.call_count == 3


def test_large_node_matches_keep_all_candidates_and_never_rewrite_the_transcript():
    start, end = "<EXISTING ENTITIES>", "</EXISTING ENTITIES>"
    prefix = f"Quoted {start}[]{end} in chat\n" + "Alice " * 100
    rows = [{"name": f"Имя {i // 2}", "entity_types": ["Entity"], "metadata": {"n": i // 100}}
            for i in range(1000)]
    rows.extend([{"name": "B", "entity_types": ["Team"]}, {"name": "B", "entity_types": ["Person"]},
                 {"name": "A", "other": None}])
    src = prefix + start + json.dumps(rows, ensure_ascii=False) + end + "resolve by name"
    compact = ai_route._compact_node_prompt(src)
    assert len(compact) < 40_000 and compact.startswith(prefix + start) and compact.endswith("resolve by name")
    groups = json.loads(compact.removeprefix(prefix + start).partition(end)[0])
    rebuilt = [group["fields"] | dict(zip(group["columns"], row, strict=True))
               for group in groups for row in group["rows"]]
    assert rebuilt == rows
    for payload in ("[]", "not JSON", '[{"name": null}]', '{"name":"X"}', '[{"name":"only"}]'):
        unchanged = "x" * 50_000 + start + payload + end
        assert ai_route._compact_node_prompt(unchanged) == unchanged
    assert ai_route._compact_node_prompt(prefix) == prefix
