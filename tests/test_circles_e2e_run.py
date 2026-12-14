# SPDX-License-Identifier: AGPL-3.0-only
"""The circles e2e run's own pieces, without Docker: which services a tree can run, the listening-socket table and
its reading of /proc/net/tcp, the throwaway CA, and the recording model stand-in over real TLS on the loopback."""
import http.client
import importlib.util
import json
import os
import re
import socket
import ssl
import sys

import pytest

yaml = pytest.importorskip("yaml")
pytest.importorskip("cryptography")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests", "e2e"))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


run = _load("circles_run_t", "tests/e2e/circles_run.py")
stand = _load("model_stand_in_t", "tests/e2e/model_stand_in.py")
COMPOSE = yaml.load(open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8"), Loader=yaml.BaseLoader)


def test_a_service_runs_only_when_the_tree_has_its_code(tmp_path):
    fd = tmp_path / "frontdesk"
    fd.mkdir()
    (fd / "gate.py").write_text("")
    (fd / "daysign.py").write_text("argv: --check")
    assert run.ready(str(tmp_path)) == (["desk-gate", "desk-egress"],
                                        ["desk-core", "desk-llm", "desk-llm-proxy", "day-signer"])
    for f in ("core.py", "llm.py", "llmproxy.py"):
        (fd / f).write_text("")
    (fd / "daysign.py").write_text("argv: --serve --heartbeat")
    assert run.ready(str(tmp_path)) == (list(run.FRONT), [])
    assert set(run.FRONT) == {"desk-gate", "desk-core", "desk-llm", "desk-llm-proxy", "desk-egress", "day-signer"}


def test_the_socket_table_is_each_service_s_listen_settings_and_nothing_else():
    table = run.expected_sockets(COMPOSE, "10.213.244", ["desk-gate", "desk-core", "desk-llm", "desk-llm-proxy",
                                                         "desk-egress", "day-signer"])
    assert table == {"desk-gate": {"10.213.244.235:8790"},
                     "desk-core": {"10.213.244.227:8791", "10.213.244.243:8792"},
                     "desk-llm": {"10.213.244.251:8793"}, "desk-llm-proxy": {"10.213.244.252:8794"},
                     "desk-egress": {"10.213.244.236:3128", "10.213.244.253:3128"}, "day-signer": set()}


def test_proc_net_tcp_is_read_as_listening_addresses():
    tcp = ("  sl  local_address rem_address   st tx_queue rx_queue\n"
           "   0: EBF4D50A:2256 00000000:0000 0A 00000000:00000000 00:00000000 00000000 1000 0 1 1\n"   # listening
           "   1: EBF4D50A:9C41 0100007F:9C40 01 00000000:00000000 00:00000000 00000000 1000 0 2 1\n"   # connected
           "   2: 00000000:0050 00000000:0000 0A 00000000:00000000 00:00000000 00000000 0 0 3 1\n"
           "   3: 0B00007F:8483 00000000:0000 0A 00000000:00000000 00:00000000 00000000 0 0 4 1\n"     # Docker's DNS
           "   4: 0C00007F:0035 00000000:0000 0A 00000000:00000000 00:00000000 00000000 0 0 5 1\n")    # not Docker's
    tcp6 = ("  sl  local_address                         remote_address                        st\n"
            "   0: 00000000000000000000000000000000:01BB 00000000000000000000000000000000:0000 0A 0\n")
    assert run.listening(tcp + tcp6) == {"10.213.244.235:8790", "0.0.0.0:80", "127.0.0.12:53", ":::443"}


def test_compose_ps_json_in_either_form():
    one = {"Service": "desk-gate", "State": "running", "Health": "healthy"}
    assert run.ps_states(json.dumps([one])) == [one] == run.ps_states(json.dumps(one) + "\n")
    assert run.ps_states("") == []


def test_the_stand_in_answers_the_provider_s_host_over_tls_from_the_run_s_ca_and_records_no_key(tmp_path):
    run.make_ca(str(tmp_path / "ca"), "api.anthropic.com")
    record = tmp_path / "record"
    record.mkdir()
    (record / "answer.txt").write_text('{"kind":"time"}')
    server = stand.serve("api.anthropic.com", str(tmp_path / "ca" / "cert.pem"), str(tmp_path / "ca" / "key.pem"),
                         str(record), port=0, bind="127.0.0.1")
    try:
        port = server.server_address[1]
        ctx = ssl.create_default_context(cafile=str(tmp_path / "ca" / "ca.pem"))
        raw = socket.create_connection(("127.0.0.1", port), timeout=10)
        conn = http.client.HTTPSConnection("api.anthropic.com", port, context=ctx, timeout=10)
        conn.sock = ctx.wrap_socket(raw, server_hostname="api.anthropic.com")
        conn.request("POST", "/v1/messages", body=json.dumps({"model": "m", "messages": []}),
                     headers={"content-type": "application/json", "x-api-key": "sk-invented-e2e-0000"})
        r = conn.getresponse()
        doc = json.loads(r.read())
        assert r.status == 200 and doc["content"] == [{"type": "text", "text": '{"kind":"time"}'}]
        assert doc["stop_reason"] == "end_turn" and doc["model"] == "m"
        rec = json.loads((record / "0001.json").read_text())
        assert rec["sni"] == "api.anthropic.com" and rec["path"] == "/v1/messages" and rec["key_sent"] is True
        assert "x-api-key" in rec["headers"] and "sk-invented" not in (record / "0001.json").read_text()
        # the system's own trust does not know the throwaway CA: only SSL_CERT_FILE, in the run, makes it trusted
        with pytest.raises(ssl.SSLCertVerificationError):
            ssl.create_default_context().wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=10),
                                                     server_hostname="api.anthropic.com")
        # another name: the certificate is the provider's host's alone
        with pytest.raises(ssl.SSLCertVerificationError):
            ctx.wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=10), server_hostname="example.com")
    finally:
        server.shutdown()
        server.server_close()


def test_the_run_gives_every_variable_compose_requires_a_value():
    # compose interpolates the whole file before it starts the few services the run asks for
    with open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8") as f:
        required = set(re.findall(r"\$\{([A-Z0-9_]+):\?", f.read()))
    assert "NEO4J_PASSWORD" in required
    env = run._compose_env({"work": "/w", "project": "circles-e2e-1-1", "tag": "ci-1-1"})
    assert {k for k in required if env.get(k)} == required
