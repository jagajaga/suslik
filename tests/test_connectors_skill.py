# SPDX-License-Identifier: AGPL-3.0-only
"""openclaw/skills/connectors: propose.py against a fake bot listener, and SKILL.md's example staying the catalog's."""
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "openclaw" / "skills" / "connectors"
SPEC = importlib.util.spec_from_file_location("connectors_propose", SKILL / "propose.py")
P = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(P)

BEARER = "bot-token-" + "z" * 20


@pytest.fixture
def listener(tmp_path, monkeypatch):
    seen, reply = [], {"status": 200, "body": {"id": "p" + "a" * 16, "state": "waiting"}}

    class H(BaseHTTPRequestHandler):
        def _go(self):
            n = int(self.headers.get("content-length") or 0)
            seen.append((self.command, self.path, self.headers.get("authorization"),
                         json.loads(self.rfile.read(n)) if n else None))
            data = json.dumps(reply["body"]).encode()
            self.send_response(reply["status"])
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _go

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    token = tmp_path / "token"
    token.write_text(BEARER + "\n")
    monkeypatch.setattr(P, "URL", f"http://127.0.0.1:{srv.server_port}/internal/connectors/proposals")
    monkeypatch.setattr(P, "TOKEN_FILE", str(token))
    yield type("L", (), {"seen": seen, "reply": reply, "token": token})
    srv.shutdown()


def test_propose_posts_definition_script_and_note_with_the_bearer(listener, tmp_path, capsys):
    f, t = tmp_path / "connector.json", tmp_path / "t.py"
    f.write_text('{"id": "my-x"}')
    t.write_text("def transform(fetched, ctx):\n    return []\n")
    assert P.main(["--file", str(f), "--transform", str(t), "--note", "for the scale"]) == 0
    method, path, auth, body = listener.seen[0]
    assert (method, path, auth) == ("POST", "/internal/connectors/proposals", f"Bearer {BEARER}")
    assert body == {"definition": '{"id": "my-x"}', "transform": "def transform(fetched, ctx):\n    return []\n",
                    "note": "for the scale"}
    out = capsys.readouterr().out
    assert "proposed" in out and "Inbox" in out and BEARER not in out


def test_a_refusal_prints_every_reason(listener, tmp_path, capsys):
    listener.reply.update(status=422, body={"error": "invalid", "reasons": ["domains must list api.example.com.", "No https."]})
    f = tmp_path / "c.json"
    f.write_text("{}")
    assert P.main(["--file", str(f)]) == 1
    out = capsys.readouterr().out
    assert "422" in out and "- domains must list api.example.com." in out and "- No https." in out


def test_status_asks_for_the_proposal(listener, capsys):
    listener.reply["body"] = {"id": "pabc", "state": "approved"}
    assert P.main(["--status", "pabc"]) == 0
    assert listener.seen[0][:3] == ("GET", "/internal/connectors/proposals/pabc", f"Bearer {BEARER}")
    assert capsys.readouterr().out.strip() == "approved"


def test_bad_input_and_a_missing_token_send_nothing(listener, tmp_path, capsys):
    assert P.main([]) == 2
    assert P.main(["--status", "../x"]) == 2
    assert P.main(["--file", str(tmp_path / "nope.json")]) == 2
    listener.token.unlink()
    f = tmp_path / "c.json"
    f.write_text("{}")
    assert P.main(["--file", str(f)]) == 1
    assert listener.seen == []
    assert BEARER not in capsys.readouterr().out


def test_the_skill_carries_the_catalogs_example_and_the_rules():
    text = (SKILL / "SKILL.md").read_text()
    example = (ROOT / "connectors" / "examples" / "open-meteo" / "connector.json").read_text().rstrip()
    assert example in text
    for needle in ("`my-`", "NEVER ask for", "approval sheet", "Inbox", "--status", "16 KB"):
        assert needle in text


def test_the_default_address_is_a_service_of_the_compose_file_and_the_notify_skills_host():
    """`suslik` is a network, not a service: the default must name the compose service the bot can resolve."""
    import re
    from urllib.parse import urlsplit
    host = urlsplit(P.URL).hostname
    compose = (ROOT / "stack" / "compose.yml").read_text(encoding="utf-8")
    services = compose.split("\nservices:\n", 1)[1]
    names = re.findall(r"^  ([a-z0-9-]+):\s*$", services, re.M)
    assert host in names, f"{host} is not a service in stack/compose.yml"
    notify = (ROOT / "openclaw" / "skills" / "suslik-notify" / "notify.py").read_text(encoding="utf-8")
    assert f"http://{host}:8002/" in notify
    assert urlsplit(P.URL).port == 8002
