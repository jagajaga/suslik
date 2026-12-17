# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/COMPOSE-NOTES.md keeps a section for every long-running circles service. The list comes from the code,
never from a hand-kept list: the services of compose's circles profiles that restart, and the front-desk modules
that run as a service (a `main`, a `--check` health probe, and a settings table or a serve loop). A merge that drops
a section, or a service added without one, fails here."""
import os
import re

import yaml

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
NOTES = os.path.join(ROOT, "frontdesk", "COMPOSE-NOTES.md")
PROFILES = {"circles", "experimental-circles"}


def headings(text: str) -> list[str]:
    return [m.group(1) for m in re.finditer(r"^## (.+)$", text, re.M)]


COMPOSE = os.path.join(ROOT, "stack", "compose.yml")


def compose_services() -> set[str]:
    """Compose's long-running circles services: in a circles profile, restarted by Docker (a job is not). The
    mutants' copy of frontdesk/ carries no compose file: there the module rule alone holds."""
    if not os.path.exists(COMPOSE):
        return set()
    with open(COMPOSE, encoding="utf-8") as f:
        services = yaml.safe_load(f)["services"]
    return {name for name, s in services.items()
            if PROFILES & set(s.get("profiles") or []) and s.get("restart") in ("always", "unless-stopped")}


def service_modules() -> set[str]:
    """The front-desk modules that run as a service, by file name."""
    out = set()
    d = os.path.join(ROOT, "frontdesk")
    for name in sorted(os.listdir(d)):
        if not name.endswith(".py"):
            continue
        src = open(os.path.join(d, name), encoding="utf-8").read()
        if (re.search(r"^def main\(", src, re.M) and "--check" in src
                and re.search(r"^(SETTINGS = \{|def serve\()", src, re.M)):
            out.add(name)
    return out


def missing(text: str) -> list[str]:
    hs = headings(text)
    gone = [s for s in sorted(compose_services()) if not any(h == s or h.startswith(s + " ") for h in hs)]
    gone += [m for m in sorted(service_modules()) if not any(re.search(rf"\(`python {re.escape(m)}\b", h) for h in hs)]
    return gone


def test_both_sources_are_read():
    """The checkout has the compose file, and the module rule finds the four front-desk services this branch runs, so
    the guard below is never vacuous."""
    assert os.path.exists(COMPOSE) and isinstance(compose_services(), set)
    assert {"core.py", "llm.py", "llmproxy.py", "daysign.py"} <= service_modules()


def test_a_compose_service_without_a_section_is_found(tmp_path, monkeypatch):
    """The compose rule on its own: a restarted circles service named in no heading is reported; a job (no restart)
    and a service of another profile are not."""
    compose = tmp_path / "compose.yml"
    compose.write_text(yaml.safe_dump({"services": {
        "desk-core": {"profiles": ["circles"], "restart": "unless-stopped"},
        "desk-egress": {"profiles": ["circles"], "restart": "unless-stopped"},
        "desk-export": {"profiles": ["circles"]},
        "gateway": {"restart": "unless-stopped"}}}), encoding="utf-8")
    monkeypatch.setitem(globals(), "COMPOSE", str(compose))
    monkeypatch.setitem(globals(), "service_modules", lambda: {"core.py"})
    text = "## desk-core (`python core.py`)\n"
    assert compose_services() == {"desk-core", "desk-egress"}
    assert missing(text) == ["desk-egress"]
    assert missing(text + "## desk-egress (`stack/cxegress/proxy.py`)\n") == []


def test_compose_notes_has_a_section_for_every_long_running_circles_service():
    with open(NOTES, encoding="utf-8") as f:
        text = f.read()
    assert missing(text) == []
