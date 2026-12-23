# SPDX-License-Identifier: AGPL-3.0-only
"""Exercise the actual SDK batch against a local test double, including a partial commit."""
import json
import shutil
import sqlite3
import subprocess
from unittest.mock import Mock

import pytest

from test_ai_switch import rig as ai_rig
import ai_switch as ai

# Share the switch fixture so a batch exercises the real backup and restore logic.
rig = ai_rig


def seed(bot, count=45):
    with sqlite3.connect(bot.state_db) as db:
        source = json.loads(db.execute("SELECT job_json FROM cron_jobs WHERE job_id='job'").fetchone()[0])
        for i in range(1, count):
            source["id"] = f"job{i}"
            db.execute("INSERT INTO cron_jobs VALUES (?,?,?)", (source["id"], "example", json.dumps(source)))


@pytest.mark.parametrize("fail", [None, "partial", "reload"])
def test_one_batch_and_restore(rig, monkeypatch, fail):
    bot, system = rig
    seed(bot)
    before = sorted(ai.jobs(bot))
    batches = []

    def rpc(args, **kw):
        assert args[:5] == ["docker", "exec", "-i", ai.host.OPENCLAW_CONTAINER, "node"]
        edits = json.loads(kw["input"])
        batches.append(edits)
        for pos, (job, models) in enumerate(edits):
            for model in models:
                assert system.job_edit(job, model)[0]
            if fail == "partial" and len(batches) == 1 and pos == 2:
                raise subprocess.TimeoutExpired(args, 180)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(ai.subprocess, "run", rpc)
    if fail:
        if fail == "reload":
            ai.reload_services.side_effect = [RuntimeError("reload"), None]
        with pytest.raises(RuntimeError, match="reload|Scheduled task switch failed"):
            ai.switch("claude-key")
        assert sorted(ai.jobs(bot)) == before
        assert len(batches) == 2
        assert len(batches[1]) == (3 if fail == "partial" else 45)
        assert all(len(models) == 2 and models[1] is None for _, models in batches[1])
    else:
        ai.switch("claude-key")
        ai.switch("claude-key")
        assert len(batches) == 1  # second switch skips all jobs already bound
    assert len(batches[0]) == 45


def test_rollback_attempts_remaining_jobs(rig, monkeypatch):
    bot, system = rig
    seed(bot, 3)
    before = list(ai.jobs(bot))
    for job, _, _ in before:
        assert system.job_edit(job, "anthropic/other@other")[0]
    monkeypatch.setattr(ai.subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 1)))
    system.broken_jobs.add("job1")
    assert not ai.restore_jobs(system, bot, before, "anthropic/default")
    assert [j for j in ai.jobs(bot) if j not in before] == [("job1", "anthropic/other@other", "other")]


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_sdk_payload(tmp_path):
    sdk = tmp_path / "fake.mjs"
    sdk.write_text("export async function callGatewayFromCli(...args) {console.log(JSON.stringify(args));}")
    js = ai.EDIT_JOBS.replace("/app/dist/plugin-sdk/gateway-runtime.js", sdk.as_uri())
    model = "openai/gpt-5.5@openai:subscription"
    edits = [["one", [model]], ["two", [model, None]]]
    result = subprocess.run(["node", "--input-type=module", "-e", js], input=json.dumps(edits),
                            capture_output=True, check=True, text=True, timeout=10)
    calls = [json.loads(line) for line in result.stdout.splitlines()]
    assert calls == [["cron.update", {"json": True}, {"id": job, "patch": {"payload": {
        "kind": "agentTurn", "model": target}}}, {"timeoutMs": 30000}]
        for job, models in edits for target in models]


def test_modern_schedule_inheritance_and_owner_preflight(rig, monkeypatch):
    bot, system = rig
    cfg = bot.read_config()
    cfg["meta"] = {"lastTouchedVersion": "2026.12.18"}
    bot.write_config(cfg)
    owner = dict(ownerProfileId="personal", enabled=True,
                 inferenceBinding=dict(provider="openai", source="user", profileId="openai:subscription"))

    def put(job, model=None, **extra):
        payload = dict(kind="agentTurn")
        if model:
            payload["model"] = model
        with sqlite3.connect(bot.state_db) as db:
            db.execute("INSERT OR REPLACE INTO cron_jobs VALUES (?,?,?)",
                       (job, "example", json.dumps(dict(id=job, payload=payload, **extra))))

    put("job", **owner)
    put("pinned", "openai/gpt-6.3-astra@openai:someone@example.org")
    put("paused", "openai/gpt-6.3-astra", **{**owner, "enabled": False})
    put("inherited")
    assert dict((j, p) for j, _, p in ai.jobs(bot))["pinned"] == "openai:someone@example.org"
    with pytest.raises(ValueError, match="signed-in owner"):
        list(ai.jobs(bot, ("openai/gpt-5.5", "openai:key")))
    updates = []

    def rpc(args, **kw):
        for job, models in json.loads(kw["input"]):
            updates.append([job, models])
            for model in models:
                put(job, model)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(ai.subprocess, "run", rpc)
    ai.switch("claude-key")
    assert updates == [["pinned", [None]]]
    assert len(list(ai.jobs(bot))) == 4
    assert ai.restore_jobs(system, bot, [("pinned", "openai/gpt-6.3-astra@openai:someone@example.org",
                                          "openai:someone@example.org")], "anthropic/other")
    assert ("pinned", "openai/gpt-6.3-astra@openai:someone@example.org", "openai:someone@example.org") in list(ai.jobs(bot))
