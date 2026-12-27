# SPDX-License-Identifier: AGPL-3.0-only
"""openclaw/skills/mcp-oauth-connect/connections.py: what it asks the bot listener, and what it tells the assistant."""
import importlib.util
import io
import json
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parent.parent / "openclaw" / "skills" / "mcp-oauth-connect"
SPEC = importlib.util.spec_from_file_location("connections_skill", SKILL / "connections.py")
C = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(C)
BEARER = "bot-token-" + "z" * 20


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text(BEARER + "\n")
    seen, reply = [], {}

    def urlopen(req, timeout):
        seen.append((req.get_method(), req.full_url, req.get_header("Authorization"), json.loads(req.data) if req.data else None))
        return io.BytesIO(json.dumps(reply).encode())

    monkeypatch.setattr(C, "TOKEN_FILE", str(token))
    monkeypatch.setattr(C.urllib.request, "urlopen", urlopen)
    return seen, reply


def test_list_names_connectors_and_the_servers_own_sign_ins(gateway, capsys):
    seen, reply = gateway
    reply.update(connectors=[{"title": "Weather", "on": True}], signedIn=[{"title": "Dropbox", "usedFor": "the backup"}],
                 offered=[{"title": "Dropbox", "on": False, "detail": "Signed in already.", "link": "suslik://settings/ext-dropbox-files"}])
    assert C.main(["list"]) == 0
    assert seen == [("GET", C.URL, f"Bearer {BEARER}", None)]
    out = capsys.readouterr().out
    assert "- Weather: on" in out and "- Dropbox, used for the backup" in out
    assert "- Dropbox: off. Signed in already. [Dropbox](suslik://settings/ext-dropbox-files)" in out
    assert "Weather" in out and BEARER not in out


@pytest.mark.parametrize("answer, said", [("yes", "yes: add it"), ("refused", "REFUSED: do not add it"),
                                          ("token", "only with a token"), ("unknown", "could not tell"), ("new", "could not tell")])
def test_check_says_what_to_do_with_the_answer(gateway, capsys, answer, said):
    seen, reply = gateway
    reply.update(signIn=answer, why="partners only")
    assert C.main(["check", "https://x.example/mcp"]) == 0
    assert seen[0][:2] == ("POST", C.URL + "/check") and seen[0][3] == {"url": "https://x.example/mcp"}
    out = capsys.readouterr().out
    assert said in out and "partners only" in out


def test_bad_input_asks_nothing_and_no_answer_is_said(gateway, monkeypatch, capsys):
    seen, _ = gateway
    for argv in ([], ["check"], ["check", "http://x.example"], ["list", "more"]):
        assert C.main(argv) == 2
    assert seen == []
    monkeypatch.setattr(C, "TOKEN_FILE", "/nowhere/token")
    assert C.main(["list"]) == 1
    assert "did not answer" in capsys.readouterr().out
