# SPDX-License-Identifier: AGPL-3.0-only
"""The assistant's home may live outside the checkout.

One rule (config/instance_settings.py openclaw_home): the home is OPENCLAW_CONFIG_DIR, else the older OPENCLAW_DIR,
else <checkout>/openclaw. The home is the owner's data (openclaw.json, agents, workspace, media, state,
people-registry, proactive, selfadmin requests); openclaw/skills, hooks, bin and the template are code and stay in the
checkout. The compose side of the same rule is in tests/test_stack.py.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PROBE = r"""
import json, os, sys
sys.path[:0] = ["config", "scripts", ".", "proactive", "openclaw/skills/people-registry", "openclaw/skills/promises",
                "openclaw/skills/proactive"]
import instance_settings, healthcheck, anthropic_failover, bootstrap_budget, maps_upload, installer
import people_registry, promises_store, proactive_config
from selfadmin import store, payments
skills = [str(people_registry.default_db()), str(promises_store.state_dir()), str(proactive_config.state_dir())]
import common                # proactive/: it names the two places for the skills it loads, in the environment
seen = {}
healthcheck.os.listdir = lambda p: seen.setdefault("inbox", p) and []
healthcheck.check_selfadmin(0.0, {})
print(json.dumps({
    "rule": instance_settings.openclaw_home("/root"),
    "installer": installer.openclaw_home(instance_settings.load()),
    "healthcheck": healthcheck.OPENCLAW_DIR, "selfadmin inbox": seen["inbox"],
    "failover": anthropic_failover.OPENCLAW_DIR,
    "budget": [bootstrap_budget.WORKSPACE, bootstrap_budget.OPENCLAW_JSON, bootstrap_budget.TOKEN_DB],
    "maps": [maps_upload.bot_geocode_cache(), maps_upload.upload_dirs()[0]],
    "gateway_dir": store.gateway_dir(), "agent_db": payments.agent_db(),
    "people skill": skills[0], "promises skill": skills[1], "proactive skill": skills[2],
    "proactive jobs": [os.environ["PROACTIVE_DIR"], os.environ["PEOPLE_DB"]],
}))
"""


def probe(tmp_path, **settings) -> dict:
    """Where the host-side code looks for the assistant's data on an installation with these settings."""
    env_file = tmp_path / "instance.env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in {"DATA_DIR": "/srv/data", **settings}.items()))
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "MYBOT_INSTANCE_ENV": str(env_file),
           "MYBOT_STATE_DIR": str(tmp_path / "state")}
    r = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout.splitlines()[-1])


def expected(home: str) -> dict:
    return {"rule": home, "installer": home, "healthcheck": home, "selfadmin inbox": f"{home}/selfadmin/requests",
            "failover": home,
            "budget": [f"{home}/workspace", f"{home}/openclaw.json", f"{home}/state/openclaw.sqlite"],
            "maps": [f"{home}/workspace/maps_geocode_cache.json", f"{home}/media/inbound"],
            "gateway_dir": f"{home}/selfadmin", "agent_db": f"{home}/agents/main/agent/openclaw-agent.sqlite",
            "people skill": f"{home}/people-registry/people.db", "promises skill": f"{home}/proactive",
            "proactive skill": f"{home}/proactive",
            "proactive jobs": [f"{home}/proactive", f"{home}/people-registry/people.db"]}


def test_every_host_side_reader_follows_a_home_kept_outside_the_checkout(tmp_path):
    assert probe(tmp_path, PROJECT_ROOT="/srv/checkout", OPENCLAW_CONFIG_DIR="/srv/bot-home",
                 OPENCLAW_DIR="/srv/older") == expected("/srv/bot-home")


def test_the_older_setting_name_still_names_the_home(tmp_path):
    """OPENCLAW_DIR is what the monitor, the failover and the bootstrap budget read before: it keeps working, for
    them and for everything else, when OPENCLAW_CONFIG_DIR is not set."""
    assert probe(tmp_path, PROJECT_ROOT="/srv/checkout", OPENCLAW_DIR="/srv/older") == expected("/srv/older")


def test_with_no_setting_the_home_is_the_checkouts_openclaw_as_before(tmp_path):
    got = probe(tmp_path)
    want = expected(os.path.join(ROOT, "openclaw"))
    want["rule"] = "/root/openclaw"
    assert got == want


# Code that names a place in the checkout's openclaw/ that is the owner's data, instead of asking the rule. Each entry
# here runs on the older layout only (or, for the first two, is the rule's own fallback).
IN_PYTHON = re.compile(r"""(?:ROOT|REPO|LIVE|CODE|root|live|parent)\)?\s*[,/]\s*["']openclaw["'](?!\s*[,/]\s*["'](?:skills\b|openclaw\.template\.json))""")
IN_SHELL = re.compile(r"openclaw/(?:people-registry|workspace|selfadmin|media|state|agents|proactive|garmin|linkedin-mcp)\b")
KNOWN = {
    "config/instance_settings.py": "the rule itself",
    "scripts/installer.py": "the rule over the installer's own settings (openclaw_home)",
    "scripts/connector.py": "OPENCLAW_CONFIG_DIR first, on the same line",
    "scripts/connectors_more.py": "OPENCLAW_CONFIG_DIR first, on the same line",
    "graphiti-feeder/subscription_llm.py": "OPENCLAW_CONFIG_DIR first, on the same line",
    "scripts/updates/openclaw.sh": "the older layout's update script",
    "graph-tools/people_link.py": "the last fallback, outside its container (which sets PEOPLE_DB)",
}


def own_paths() -> dict:
    files = subprocess.run(["git", "ls-files", "--", "scripts", "selfadmin", "proactive", "graph-tools", "garmin-sync",
                            "graphiti-feeder", "stack", "config", "openclaw/skills", "openclaw/hooks", "openclaw/bin",
                            "suslik/deploy", "*.sh"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    found = {}
    for rel in files:
        if not rel.endswith((".py", ".sh")) and "." in os.path.basename(rel):
            continue
        pattern = IN_SHELL if rel.endswith(".sh") else IN_PYTHON
        try:
            with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
                lines = [line for line in f if pattern.search(line) and not line.lstrip().startswith("#")]
        except (OSError, UnicodeDecodeError):
            continue
        if lines:
            found[rel] = lines
    return found


def test_no_code_names_the_owners_data_by_its_place_in_the_checkout():
    found = own_paths()
    assert set(found) - set(KNOWN) == set(), {k: found[k] for k in set(found) - set(KNOWN)}
    assert set(KNOWN) - set(found) == set()         # an entry that is fixed leaves this list
    for rel in ("scripts/connector.py", "scripts/connectors_more.py", "graphiti-feeder/subscription_llm.py"):
        assert all("OPENCLAW_CONFIG_DIR" in line for line in found[rel]), rel
    assert len(found["scripts/installer.py"]) == 1 and len(found["config/instance_settings.py"]) == 1


def test_the_shell_jobs_take_the_home_from_the_settings(tmp_path):
    for rel, line in (("whatsapp-graph-incremental.sh", '--people-db "$HOME_DIR/people-registry/people.db"'),
                      ("scripts/linkedin-relogin.sh", 'MCPDIR="$HOME_DIR/linkedin-mcp"')):
        text = open(os.path.join(ROOT, rel), encoding="utf-8").read()
        assert line.replace("$HOME_DIR", "${OPENCLAW_CONFIG_DIR:-${OPENCLAW_DIR:-%s}}" % (
            "$PWD/openclaw" if "linkedin" in rel else "openclaw")) in text, rel
        assert text.index("config/instance_settings.sh") < text.index("OPENCLAW_CONFIG_DIR"), rel   # the settings are read first


def test_the_installer_hands_over_a_home_kept_elsewhere_and_checks_the_registry_there(tmp_path, monkeypatch):
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import installer as ins
    root, home, vault, data = (tmp_path / n for n in ("root", "bot-home", "vault", "data"))
    for d in (root / "openclaw", home / "people-registry", vault, data):
        d.mkdir(parents=True)
    chowned = []
    monkeypatch.setattr(ins.os, "getuid", lambda: 0)
    monkeypatch.setattr(ins.subprocess, "run", lambda cmd, **kw: chowned.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    monkeypatch.setattr(ins, "ROOT", str(root))
    monkeypatch.setattr(ins, "say", lambda *a, **k: None)
    settings = {"VAULT_HOST_DIR": str(vault), "DATA_DIR": str(data), "OPENCLAW_CONFIG_DIR": str(home)}
    ins.take_ownership(settings)
    assert ["chown", "-R", f"{ins.CONTAINER_UID}:{ins.CONTAINER_UID}", str(home)] in chowned
    chowned.clear()
    ins.take_ownership({"VAULT_HOST_DIR": str(vault), "DATA_DIR": str(data)})      # in the checkout: part of it already
    assert not any(str(root / "openclaw") in cmd for cmd in chowned)
    # doctor: the people registry's directory is the home's
    said = []
    monkeypatch.setattr(ins, "_check", lambda ok, text, *a, **k: said.append((text, ok)) or ok)
    monkeypatch.setattr(ins, "doctor_jobs", lambda name, settings: True)
    ins.doctor_module("people", settings, {})
    assert ("people registry directory exists", True) in said


@pytest.mark.parametrize("home", ["/srv/bot-home", ""])
def test_the_backup_takes_a_home_kept_outside_the_checkout_and_the_data_directory(tmp_path, home):
    """STACK_LAYOUT=hardened: the plan names the home as a source and scans it for live SQLite databases (the
    assistant's sessions, the people registry), which are staged as consistent copies like those in the checkout."""
    env_file = tmp_path / "instance.env"
    env_file.write_text("STACK_LAYOUT=hardened\nPROJECT_ROOT=/srv/checkout\nDATA_DIR=/srv/data\nVAULT_HOST_DIR=/srv/vault\n"
                        + (f"OPENCLAW_CONFIG_DIR={home}\n" if home else ""))
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "MYBOT_INSTANCE_ENV": str(env_file),
           "MYBOT_STATE_DIR": str(tmp_path / "state")}
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "backup.py"), "plan"], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    plan = json.loads(r.stdout)
    assert plan["problems"] == []
    extra = [home] if home else []
    assert plan["sources"] == [*extra, "/srv/checkout", "/srv/vault", "/srv/data"]
    assert plan["sqlite_roots"] == [*extra, "/srv/checkout", "/srv/data"]
    if home:
        assert f"{home}/workspace/toolchain" in plan["excludes"] and f"{home}/browser" in plan["excludes"]


def test_the_old_garmin_timer_entry_writes_into_a_home_kept_elsewhere(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("GARMIN_DATA_DIR", "OPENCLAW_DIR")}
    env["OPENCLAW_CONFIG_DIR"] = str(tmp_path / "home")
    probe = ("import os, runpy; runpy.run_path('garmin-sync/sync.py', run_name='not_main'); "
             "print(os.environ['GARMIN_DATA_DIR'])")
    out = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == str(tmp_path / "home" / "garmin")
