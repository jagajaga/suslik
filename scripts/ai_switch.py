#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Owner's global AI selector. The first Codex switch signs in through OpenClaw."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile

import ai_worker
import anthropic_failover as host
import installer
import openclaw_version

MODES = {
    "codex": ("chatgpt-subscription", "openai/gpt-6.3-astra", "codex", "oauth"),
    "claude": ("claude-subscription", "anthropic/claude-opus-5-5", "openclaw", "token"),
    "claude-key": ("anthropic-key", "anthropic/claude-opus-5-5", "openclaw", "api_key"),
    "codex-key": ("openai-key", "openai/gpt-5.5", "openclaw", "api_key"),
}
ROOT = Path(host.LIVE)
if os.environ.get("SUSLIK_AI_STACK"):
    host.STACK = os.environ["SUSLIK_AI_STACK"]
HOME = Path(host.OPENCLAW_DIR)
STATE = HOME / "state" / "selected-ai"
SELECTION = STATE / "selected-ai.json"
SETTINGS = host.settings.env_path()
BACKUPS = Path(host.STATE_DIR) / "ai-switch"


def plan(mode):
    provider, model, runtime, _ = MODES[mode]
    return {"mode": mode, "provider": provider, "model": model, "runtime": runtime}


def worker_route(mode, profile):
    # A tool-free modelRun uses OpenClaw's own runtime even when interactive
    # sessions run in Codex. Pin the background turn to the same OAuth profile.
    route = dict(plan(mode), generation=secrets.token_hex(16))
    if mode == "codex":
        route["runtime"] = "openclaw"
        route["profileHash"] = "sha256:" + hashlib.sha256(profile.encode()).hexdigest()[:12]
    return route


def settings_for(mode):
    p = plan(mode)
    model = p["model"]
    short = model.partition("/")[2]
    graph = "claude-subscription" if mode == "claude" else "gateway"
    # The memory's feeders send thousands of small calls: on the subscription they stay on the cheap Claude model
    # whatever the assistant answers with (scripts/installer.py SUBSCRIPTION_IMPORT).
    feed = installer.GRAPH_ANTHROPIC_MODEL if mode == "claude" else short
    return dict(GLOBAL_AI_MODE=mode, AI_PROVIDER=p["provider"], BOT_MODEL=model,
                BOT_FALLBACK_MODELS="", BOT_UTILITY_MODEL=model, BOT_LLM_BASE_URL="",
                GRAPH_LLM_BASE_URL="", GRAPH_LLM_PROVIDER=graph, GRAPH_MCP_LLM_PROVIDER=graph,
                GRAPH_LLM_MODEL=feed, GRAPH_MCP_LLM_MODEL=feed, MEMORY_CONSOLIDATE_MODEL=short,
                INC_LLM_PROVIDER=graph, INC_LLM_MODEL=feed, INC_LLM_BASE_URL="",
                PAST_PLANS_MODEL=short, PROACTIVE_MODEL=short, SUSLIK_NAMING_MODEL=short,
                SUSLIK_FOLDERS_MODEL=short, SUSLIK_LIVE_MODEL=model, SUSLIK_LIVE_ROUTINE_MODEL=model,
                MEETINGS_OPENCLAW_STATE_HOST_DIR=str(STATE.parent), SUSLIK_AI_DIR=str(STATE), ANTHROPIC_FAILOVER="off")


CODEX_COMMAND = "/opt/suslik-codex/node_modules/.bin/codex"


def check_codex_model(profile, model):
    # No account data leaves the gateway. Fail before any downtime or settings writes.
    check = subprocess.run(["docker", "exec", host.OPENCLAW_CONTAINER, "node",
                            "/home/node/.openclaw/bin/codex-model.mjs", CODEX_COMMAND, profile,
                            model.removeprefix("openai/")], timeout=40, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
    if check.returncode == 2:
        raise RuntimeError("The Codex tool helper is missing or cannot start. Reinstall the complete Codex package.")
    if check.returncode:
        raise RuntimeError("The Codex client could not confirm GPT-6.3 Astra on this subscription.")


def configure(original, mode, profile):
    cfg = copy.deepcopy(original)
    p = plan(mode)
    model = p["model"]
    provider = model.partition("/")[0]
    agents = cfg["agents"]
    defaults = agents["defaults"]
    defaults["model"] = {"primary": model, "fallbacks": []}
    defaults["utilityModel"] = model
    defaults.setdefault("subagents", {})["model"] = model
    for agent in agents.setdefault("entries", {}).values():
        agent["model"] = model
        if agent.get("subagents", {}).get("model"):
            agent["subagents"]["model"] = model
    for entry in [defaults, *agents["entries"].values()]:
        if entry.get("compaction", {}).get("model"):
            entry["compaction"]["model"] = model
        if entry.get("heartbeat", {}).get("model"):
            entry["heartbeat"]["model"] = model
    defaults.setdefault("models", {}).setdefault(model, {})["agentRuntime"] = {"id": p["runtime"]}
    cfg.setdefault("auth", {}).setdefault("order", {})[provider] = [profile]
    for plugin in {provider, p["runtime"]} - {"openclaw"}:
        plugins = cfg.setdefault("plugins", {})
        if plugin not in plugins.setdefault("allow", []):
            plugins["allow"].append(plugin)
        plugins.setdefault("entries", {}).setdefault(plugin, {})["enabled"] = True
    if mode == "codex" and not native_catalog(cfg):
        # Older OpenClaw catalogs infer API-key auth for unknown OpenAI
        # models, even with agentRuntime=codex. Scope the transport to Astra.
        openai = cfg.setdefault("models", {}).setdefault("providers", {}).setdefault("openai", {})
        rows = openai.setdefault("models", [])
        short = model.partition("/")[2]
        row = next((item for item in rows if item["id"] == short), None)
        if row is None:
            row = dict(id=short, name="GPT-6.3-Astra", reasoning=True, input=["text", "image"])
            rows.append(row)
        row.update(api="openai-chatgpt-responses", baseUrl="https://chatgpt.com/backend-api/codex")
    if mode == "codex":
        codex = cfg["plugins"]["entries"]["codex"].setdefault("config", {})
        codex["appServer"] = {"transport": "stdio", "command": CODEX_COMMAND}
    return cfg


def choose_profile(profiles, mode):
    _, model, _, kind = MODES[mode]
    matching = [name for name, row in profiles.items()
                if row.get("type") == kind and row.get("provider") == model.partition("/")[0]]
    if len(matching) > 1:
        raise ValueError("Multiple matching accounts. Resolve the duplicate in OpenClaw first.")
    return matching[0] if matching else None


def offline(*args):
    subprocess.run([host.STACK, "run", "--rm", "--no-deps", "-T", host.OPENCLAW_SERVICE, *args],
                   cwd=ROOT, timeout=360, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def install_worker():
    STATE.mkdir(mode=0o700, exist_ok=True)
    unit = Path.home() / ".config/systemd/user/suslik-selected-ai.service"
    unit.parent.mkdir(parents=True, exist_ok=True)
    args = [sys.executable, str(Path(__file__).with_name("ai_worker.py").resolve()), str(STATE), host.OPENCLAW_CONTAINER]
    if any(any(c in arg for c in '%$"\\\n\r') for arg in args):
        raise ValueError("Unsupported systemd path")
    save(unit, "[Unit]\nDescription=Suslik selected AI\n[Service]\nUMask=0077\nExecStart=" +
         " ".join('"' + arg + '"' for arg in args) +
         "\nRestart=on-failure\n[Install]\nWantedBy=default.target\n")
    for args in (["daemon-reload"], ["enable", unit.name], ["restart", unit.name]):
        subprocess.run(["systemctl", "--user", *args], timeout=30, check=True)


def check_worker():
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(4)
        sock.connect(str(STATE / "selected-ai.sock"))
        sock.sendall(b'{"ping":true}\n')
        if sock.recv(32).strip() != b'{"ok":true}':
            raise RuntimeError("AI worker did not answer.")


def register(bot, mode):
    profile = choose_profile(bot.profiles(), mode)
    if not profile and mode == "codex":
        # OpenClaw owns its profile store. Its native device flow needs a TTY and an offline gateway.
        cfg = bot.read_config()
        plugins = cfg.setdefault("plugins", {})
        if "openai" not in plugins.setdefault("allow", []):
            plugins["allow"].append("openai")
        plugins.setdefault("entries", {}).setdefault("openai", {})["enabled"] = True
        bot.write_config(cfg)
        subprocess.run([host.STACK, "run", "--rm", "--no-deps", host.OPENCLAW_SERVICE,
                        "env", "-u", "OPENAI_API_KEY", "-u", "CODEX_API_KEY", "openclaw",
                        "models", "auth", "login", "--provider", "openai", "--device-code",
                        "--profile-id", "openai:suslik-codex"], cwd=ROOT, timeout=1000, check=True)
    elif not profile and mode in ("claude-key", "codex-key"):
        vendor = plan(mode)["model"].partition("/")[0]
        offline("sh", "-ec", 'test -n "$' + vendor.upper() + '_API_KEY"; printf "%s\\n" "$' +
                vendor.upper() + '_API_KEY" | openclaw models auth paste-api-key --provider ' +
                vendor + ' --profile-id ' + vendor + ':suslik-key')
    profile = choose_profile(bot.profiles(), mode)
    if not profile:
        raise ValueError("Finish account sign-in before switching.")
    return profile


def save(path, text):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        f.write(text)
    os.replace(f.name, path)


def native_catalog(config):
    version = openclaw_version.parse(config.get("meta", {}).get("lastTouchedVersion"))
    return bool(version and version >= (2026, 12, 18))


def follows_route(model, profile, target, modern):
    wanted, account = target
    if modern:
        # Legacy user pins apply only to their own provider. Without a model
        # override, a different provider inherits the configured default.
        if not model and (not profile or profile.partition(":")[0] != wanted.partition("/")[0]):
            return True
        return (not model or host.strip_profile(model) == wanted) and (not profile or profile == account)
    return profile == account and host.strip_profile(model or "") == wanted


def jobs(bot, target=None):
    modern = native_catalog(bot.read_config())
    with sqlite3.connect("file:" + bot.state_db + "?mode=ro", uri=True) as db:
        data = db.execute("SELECT job_json FROM cron_jobs").fetchall()
    for (raw,) in data:
        job = json.loads(raw)
        if (job.get("state") or {}).get("runningAtMs"):
            raise RuntimeError("Wait for scheduled work to finish.")
        payload = job.get("payload") or {}
        if payload.get("kind") == "agentTurn" and job.get("sessionTarget") != "main":
            if job.get("runtimeAuthority"):
                raise ValueError("A scheduled task has its own runtime. Resolve it before switching.")
            model = payload.get("model")
            binding = job.get("inferenceBinding") or {}
            profile = binding.get("profileId")
            if modern:
                # The gateway now stores explicit model@profile pins in the
                # payload and removes inferenceBinding when a model is edited.
                base = host.strip_profile(model or "")
                if model and model != base:
                    profile = model[len(base) + 1:]
                elif profile and (binding.get("source") != "user" or
                                  binding.get("provider") != profile.partition(":")[0]):
                    raise ValueError("Unrecognized scheduled account binding.")
                if target and job.get("ownerProfileId") and not follows_route(model, profile, target, True):
                    if job.get("enabled") is False:
                        continue  # preserve an inactive owner's explicit selection
                    raise ValueError("An active automation needs its signed-in owner to clear its account override.")
            elif not profile:
                raise ValueError("One scheduled task has no restorable account. Bind it before switching.")
            yield job["id"], model, profile


def unpin(entry):
    if isinstance(entry, dict):
        for name in list(entry):
            if name.startswith(("modelOverride", "providerOverride", "authProfileOverride")):
                del entry[name]
            else:
                unpin(entry[name])
    elif isinstance(entry, list):
        for child in entry:
            unpin(child)


def reset_session(entry, target):
    if entry.get("modelSelectionLocked"):
        return
    unpin(entry)
    # /model uses the cached runtime even when there is no model override.
    # Match OpenClaw's reset-to-default behavior without asserting a new run.
    provider, _, model = target.partition("/")
    if not (entry.get("model") or entry.get("modelProvider")):
        return
    if entry.get("model") == model and entry.get("modelProvider", provider) == provider:
        return
    if (entry.get("fallbackNotice") or {}).get("selectedModel") == target:
        return  # a real fallback for this selection must remain visible
    for field in ("model", "modelProvider", "contextTokens", "contextTokensSource",
                  "contextBudgetStatus", "promptCacheExpiresAt", "fallbackNotice"):
        entry.pop(field, None)


def reset_sessions(bot, backup, target):
    # The global choice supersedes old per-chat model and billing pins. Keep chat history.
    path = backup / "rows.json"
    rows = json.loads(path.read_text())
    rows["session_nodes"] = []
    with sqlite3.connect(bot.agent_db) as db:
        query = """SELECT session_key, entry_json FROM session_nodes
                   WHERE entry_json LIKE '%Override%' OR entry_json LIKE '%"model"%' """
        for key, raw in db.execute(query):
            entry = json.loads(raw)
            if key.startswith(("agent:main:cron:", "agent:main:explicit:", "agent:main:subagent:")):
                # Preserve the recorded runtime for historical runs.
                if not entry.get("modelSelectionLocked"):
                    unpin(entry)
            else:
                reset_session(entry, target)
            if entry != json.loads(raw):
                rows["session_nodes"].append([key, raw])
                db.execute("UPDATE session_nodes SET entry_json=? WHERE session_key=?", (json.dumps(entry), key))
        save(path, json.dumps(rows))


# Use the same cron.update RPC as "openclaw automations edit". Keep the
# gateway's authorization and inference binding checks, but load its SDK once.
EDIT_JOBS = """
import { readFileSync } from 'node:fs';
import { callGatewayFromCli } from '/app/dist/plugin-sdk/gateway-runtime.js';
// A docker client timeout alone would leave the remote loop running.
setTimeout(() => process.exit(1), 165000).unref();
const edits = JSON.parse(readFileSync(0, 'utf8'));
for (const [id, models] of edits) {
  for (const model of models) {
    await callGatewayFromCli('cron.update', { json: true },
      { id, patch: { payload: { kind: 'agentTurn', model } } }, { timeoutMs: 30000 });
  }
}
"""


def edit_jobs(system, edits):
    if not edits:
        return True
    if len(edits) == 1 and edits[0][1] != [None]:
        job, models = edits[0]
        return all(system.job_edit(job, model)[0] for model in models)
    try:
        rpc = subprocess.run(["docker", "exec", "-i", host.OPENCLAW_CONTAINER,
                              "node", "--input-type=module", "-e", EDIT_JOBS],
                             input=json.dumps(edits), text=True, timeout=180,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return rpc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def restore_jobs(system, bot, changed, default):
    if not changed:
        return True
    # A failed batch may have committed only a prefix, including the job
    # whose reply timed out. Compare persisted bindings after gateway restart.
    try:
        current = {j: (m, p) for j, m, p in jobs(bot)}
    except (RuntimeError, ValueError, sqlite3.Error):
        current = {}
    modern = native_catalog(bot.read_config())
    edits = []
    for job, model, profile in reversed(changed):
        if current.get(job) == (model, profile):
            continue
        if modern and (not profile or (model and model != host.strip_profile(model))):
            edits.append((job, [model]))
            continue
        models = [host.strip_profile(model or default) + "@" + profile]
        if not model and not modern:
            models.append(None)  # restore inheritance after rebinding the account
        edits.append((job, models))
    if edit_jobs(system, edits):
        return True
    # Keep restoring independent jobs if one RPC failed.
    if len(edits) == 1:
        return False
    failures = [edit for edit in edits if not edit_jobs(system, [edit])]
    return not failures


def active_services():
    ps = subprocess.check_output([host.STACK, "ps", "--services", "--status", "running"], cwd=ROOT,
                                 text=True, timeout=60).splitlines()
    if any("feeder" in service for service in ps):
        raise RuntimeError("Wait for the current memory import to finish.")
    return [s for s in ("graphiti-mcp", "graph-ui", "suslik-gateway", "meeting-sync", "scheduler") if s in ps]


def check_services(services):
    # Old images ignore the global setting and may still bill an API key.
    files = [
        ("openclaw-gateway", "/home/node/.openclaw/bin/selected-model.mjs", "agentHarnessId"),
        ("suslik-gateway", "/app/src/config.js", "SUSLIK_GLOBAL_AI_MODE"),
        ("meeting-sync", "/srv/app/llm.py", "SUSLIK_GLOBAL_AI_MODE"),
        ("graphiti-mcp", "/app/mcp/.venv/lib/python3.11/site-packages/graphiti_memgraph/clients.py", "ai_route"),
        ("graph-ui", "/app/nickname_detect.py", "SUSLIK_GLOBAL_AI_MODE"),
    ]

    def check(item):
        service, file, marker = item
        # The app, meetings and graph UI read selected-ai.json for each call.
        # Older app builds still pin live calls to their startup model.
        script = """grep -qF "$1" "$2" || exit 1
            state=/oc-state
            if [ "$3" = meeting-sync ] && [ -n "$OPENCLAW_DB" ]; then state=${OPENCLAW_DB%/*}; fi
            test -n "$SUSLIK_GLOBAL_AI_MODE" && test -S "$state/selected-ai/selected-ai.sock" || exit 42
            if [ "$3" = suslik-gateway ]; then
                grep -qF 'model: env.SUSLIK_GLOBAL_AI_MODE ? undefined' "$2" || exit 42
            fi"""
        result = subprocess.run([host.STACK, "exec", "-T", service, "sh", "-c", script, "sh", marker, file, service],
                                cwd=ROOT, timeout=30, stderr=subprocess.DEVNULL)
        if result.returncode not in (0, 42):
            raise RuntimeError(f"Update {service} to a build with global AI support before switching.")
        if result.returncode == 0 and service in ("suslik-gateway", "meeting-sync", "graph-ui"):
            return service

    with ThreadPoolExecutor(max_workers=len(files)) as pool:
        return set(pool.map(check, [f for f in files if f[0] in services or f[0] == "openclaw-gateway"])) - {None}


def agent_order_matches(bot, provider, profile):
    with sqlite3.connect("file:" + bot.agent_db + "?mode=ro", uri=True) as db:
        row = db.execute("SELECT state_json FROM auth_profile_state WHERE state_key='primary'").fetchone()
    return bool(row and json.loads(row[0]).get("order", {}).get(provider) == [profile])


def verify_account(bot, provider, profile):
    if not agent_order_matches(bot, provider, profile):
        raise RuntimeError("The agent did not select the requested account.")
    if bot.read_config().get("auth", {}).get("order", {}).get(provider) != [profile]:
        raise RuntimeError("The gateway did not select the requested account.")


def already_selected(bot, mode, profile, original, previous, automations, modern):
    if not previous or not profile:
        return False
    saved = json.loads(previous)
    expected = worker_route(mode, profile)
    if not saved.get("generation") or dict(saved, generation=expected["generation"]) != expected:
        return False
    if configure(original, mode, profile) != original:
        return False
    model = expected["model"]
    if not agent_order_matches(bot, model.partition("/")[0], profile):
        return False
    if any(not follows_route(m, p, (model, profile), modern) for _, m, p in automations):
        return False
    with sqlite3.connect("file:" + bot.agent_db + "?mode=ro", uri=True) as db:
        for (raw,) in db.execute("SELECT entry_json FROM session_nodes WHERE entry_json LIKE '%Override%'"):
            entry = json.loads(raw)
            if not entry.get("modelSelectionLocked") and any(
                    field in entry for field in ("modelOverride", "providerOverride", "authProfileOverride")):
                return False
    return True


def reload_services(services):
    if services:
        subprocess.run([host.STACK, "up", "-d", "--no-build", "--no-deps", *services],
                       timeout=240, cwd=ROOT, check=True)


def switch(mode):
    bot = host.Bot()
    services = active_services()
    if "suslik-gateway" in services:
        name = subprocess.check_output([host.STACK, "ps", "-q", "suslik-gateway"], cwd=ROOT, text=True, timeout=30).strip()
        host.SUSLIK_CONTAINER = subprocess.check_output(
            ["docker", "inspect", "-f", "{{.Name}}", name], text=True, timeout=30).strip().lstrip("/")
    system = host.Host(bot, "")
    if not system.bot_running() or system.live_call() != "clear":
        raise RuntimeError("Wait until the assistant is online and the live call has ended.")
    dynamic = check_services(services)
    check_worker()
    before = SETTINGS.read_text()
    original = bot.read_config()
    previous = SELECTION.read_text() if SELECTION.exists() else None
    route = plan(mode)
    changes = settings_for(mode)
    # Validate the new environment before stopping anything.
    after = installer.merge_env(before, changes)
    host.settings.parse(after)
    cap = host.settings.get("MEMORY_IMPORT_CAP")
    if cap and installer.import_cap_errors(cap, changes["AI_PROVIDER"]):
        raise ValueError("This memory import limit is incompatible with the new billing method. Set a compatible limit first.")
    profile = choose_profile(bot.profiles(), mode)
    if not profile and mode == "codex" and not sys.stdin.isatty():
        raise ValueError("First Codex sign-in needs an interactive terminal.")
    if not profile and mode == "claude":
        raise ValueError("Connect your Claude subscription first.")
    modern = native_catalog(original)
    automations = list(jobs(bot, (route["model"], profile)))
    if before == after and already_selected(bot, mode, profile, original, previous, automations, modern):
        print("Already active:", mode, route["model"], "Scheduled jobs:", len(automations))
        return
    if mode == "codex" and profile:
        check_codex_model(profile, route["model"])
    if previous and host.settings.parse(before).get("SUSLIK_AI_DIR") == str(STATE):
        services = [s for s in services if s not in dynamic]
    changed = []
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix="switch-", dir=BACKUPS))
    if previous:
        save(backup / "selected-ai.json", previous)
    save(backup / "instance.env", before)
    save(backup / "jobs.json", json.dumps(automations))
    if not system.stop_bot():
        if not system.bot_running():
            system.start_bot()
        raise RuntimeError("Could not stop the gateway cleanly.")
    try:
        host.snapshot(bot, "", str(backup))
        reset_sessions(bot, backup, route["model"])
        profile = register(bot, mode)
        route = worker_route(mode, profile)
        new_config = configure(bot.read_config(), mode, profile)
        bot.write_config(new_config)
        offline("openclaw", "config", "validate")
        provider = route["model"].partition("/")[0]
        if not agent_order_matches(bot, provider, profile):
            offline("openclaw", "models", "auth", "order", "set", "--provider", provider, profile)
        verify_account(bot, provider, profile)
        if not system.start_bot():
            raise RuntimeError("Gateway failed to start.")
        probe = ai_worker.call(host.OPENCLAW_CONTAINER, route, "Answer only SUSLIK_READY.")
        if probe["text"].strip() != "SUSLIK_READY":
            raise RuntimeError("The selected model did not complete its test.")
        target = (route["model"], profile)
        changed = [(j, m, p) for j, m, p in automations if not follows_route(m, p, target, modern)]
        # Clear conflicting overrides once. Future switches follow the global
        # model without editing, reauthorizing or restarting the automations.
        override = None if modern else route["model"] + "@" + profile
        if not edit_jobs(system, [(j, [override]) for j, _, _ in changed]):
            raise RuntimeError("Scheduled task switch failed.")
        actual = {j: (m, p) for j, m, p in jobs(bot, target)}
        if set(actual) != {j for j, _, _ in automations} or any(
                not follows_route(m, p, target, modern) for m, p in actual.values()):
            raise RuntimeError("A scheduled task kept its old account or model.")
        if SETTINGS.read_text() != before:
            raise RuntimeError("Settings changed while switching.")
        save(SETTINGS, after)
        save(SELECTION, json.dumps(route))
        reload_services(services)
    except BaseException:
        if system.bot_running() and not system.stop_bot():
            raise RuntimeError("Rollback could not stop the gateway. Saved settings are in " + str(backup))
        if (backup / "rows.json").is_file():
            host.restore(bot, str(backup))
        else:
            bot.write_config(original)
        if previous is None:
            SELECTION.unlink(missing_ok=True)
        else:
            save(SELECTION, previous)
        if SETTINGS.read_text() == after:
            save(SETTINGS, before)
        if not system.start_bot():
            raise RuntimeError("Rollback needs attention. Backup at " + str(backup))
        default = original["agents"]["defaults"]["model"]
        restored = restore_jobs(system, bot, changed, default["primary"] if isinstance(default, dict) else default)
        reload_services(services)
        if not restored:
            raise RuntimeError("Check scheduled jobs against the backup at " + str(backup))
        raise
    print("Active:", mode, route["model"], "Scheduled jobs:", len(automations))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest="action", required=True)
    cmd.add_parser("status")
    cmd.add_parser("install-worker", help="enable the owner service for background tasks")
    for action in ("plan", "use"):
        sub = cmd.add_parser(action)
        sub.add_argument("mode", choices=MODES)
        if action == "use":
            sub.add_argument("--from-generation", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.action == "plan":
        print(json.dumps(settings_for(args.mode), indent=2))
    elif args.action == "install-worker":
        install_worker()
    elif args.action == "status":
        print("Selected:", host.settings.get("GLOBAL_AI_MODE") or "existing settings")
        print("Assistant jobs:", len(list(jobs(host.Bot()))))
    else:
        if not STATE.is_dir():
            raise RuntimeError("Run install-worker first.")
        BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (STATE / ".ai-switch.lock").open("a") as lock, (BACKUPS.parent / "anthropic-failover.lock").open("a") as auto:
            fcntl.flock(auto, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.from_generation and json.loads(SELECTION.read_text()).get("generation") != args.from_generation:
                raise RuntimeError("Account changed while checking the switch circle.")
            switch(args.mode)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except (OSError, sqlite3.Error, ValueError, RuntimeError, subprocess.SubprocessError) as e:
        sys.exit(str(e) if isinstance(e, RuntimeError) or type(e) is ValueError
                 else "Switch failed. Check gateway status and the local AI worker.")
