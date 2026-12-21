# SPDX-License-Identifier: AGPL-3.0-only
"""DESK_PUSH_HOSTS as desk-gate reads it, and its push-host rule against desk-egress's: host names, or `*.` over one,
separated by spaces; `*.` covers exactly one label, at the gate as at the egress (connectors/engine/definition.py's
host_allowed), so the gate never sends a notice the egress would drop. A comma, an IP literal or anything else stops
desk-gate from starting, as it stops desk-egress. Invented host names only."""
import os
import sys

import pytest

import gate as G

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from connectors.engine.definition import host_allowed  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config"))
import instance_settings  # noqa: E402

SETTINGS = [["*.push.example.test"], ["fcm.example.test", "*.push.example.org"], ["web.push.example.test"]]
HOSTS = ["a.push.example.test", "a.b.push.example.test", "push.example.test", "xpush.example.test",
         "evilpush.example.test", "fcm.example.test", "a.fcm.example.test", "b.push.example.org", "push.example.org",
         "web.push.example.test", "A.PUSH.EXAMPLE.TEST", "a.push.example.test.", "example.test"]


@pytest.mark.parametrize("setting", SETTINGS)
def test_the_gate_and_the_egress_allow_the_same_hosts(setting):
    for host in HOSTS:
        assert G.host_matches(host, setting) == host_allowed(host, setting), (host, setting)


def test_a_wildcard_is_one_label_never_the_apex_and_never_a_longer_name():
    p = ["*.push.example.test"]
    assert G.host_matches("a.push.example.test", p)
    assert not G.host_matches("a.b.push.example.test", p)
    assert not G.host_matches("push.example.test", p)
    assert not G.host_matches("evilpush.example.test", p)


@pytest.mark.parametrize("raw, want", [
    ("", []),
    ("fcm.example.test", ["fcm.example.test"]),
    ("fcm.example.test  *.push.example.org", ["fcm.example.test", "*.push.example.org"]),
    ("FCM.Example.Test.", ["fcm.example.test"]),
])
def test_the_setting_is_a_space_separated_list(raw, want):
    assert G.push_hosts_of(raw) == want
    assert G.push_hosts_problem({"DESK_PUSH_HOSTS": raw}) == ""


@pytest.mark.parametrize("raw", ["fcm.example.test,web.example.test", "fcm.example.test, web.example.test",
                                 "192.0.2.7", "[2001:db8::1]", "*", "*.", "**.example.test", "a.*.example.test",
                                 "https://fcm.example.test", "fcm.example.test:443", "fcm_x.example.test"])
def test_anything_else_stops_desk_gate(raw, monkeypatch):
    with pytest.raises(ValueError):
        G.push_hosts_of(raw)
    env = {"DESK_ASKER_HOST": "ask.example.test", "DESK_PUSH_HOSTS": raw}
    assert G.push_hosts_problem(env)
    assert G.Config.from_env(env).push_hosts == []        # no host reachable, should it ever be built anyway
    for k, val in env.items():                         # main reads the process's own environment
        monkeypatch.setenv(k, val)
    assert G.main(["--check"]) == 2


@pytest.mark.parametrize("host", ["192.0.2.7", "10.0.0.1", "2130706433", "0x7f.1", "1.2.3.4.5"])
def test_an_ip_address_is_never_the_asker_host(host):
    """WebAuthn cannot use an IP address as its RP ID, so desk-gate does not start on one."""
    assert G.asker_host_problem({"DESK_ASKER_HOST": host})
    assert G.Config.from_env({"DESK_ASKER_HOST": host}).rp_id == ""


def test_a_host_name_is_the_asker_host():
    assert G.asker_host_problem({"DESK_ASKER_HOST": "ask.example.test"}) == ""
    assert G.Config.from_env({"DESK_ASKER_HOST": "ask.example.test"}).rp_id == "ask.example.test"


@pytest.mark.parametrize("raw", [
    "", "  ", "fcm.example.test", "a.push.example.test *.push.example.org\tb.example.test", "*.example.test", "A.Example.Test",
    "a.example.test,b.example.test", "a.example.test, b.example.test", "*", "*.", "https://a.example.test",
    "a.example.test:443", "a.example.test/x", "203.0.113.7", "a..example.test", "-a.example.test", "a_b.example.test",
    "*.*.example.test", "a.*.example.test", "\"a.example.test", "a.example.test;b", "*.203.0.113.7", "é.example.test"])
def test_an_install_refuses_before_a_start_what_desk_gate_would_not_start_on(raw):
    """config/instance_settings.py, which stack-init.py and experimental.py ask before anything is started."""
    assert bool(instance_settings.push_hosts_problem(raw)) == bool(G.push_hosts_problem({"DESK_PUSH_HOSTS": raw}))


@pytest.mark.parametrize("raw", ["*.test", "test"])
def test_an_install_refuses_a_top_level_name_and_a_wildcard_over_one(raw):
    assert f"'{raw}'" in instance_settings.push_hosts_problem(f"a.example.test {raw}")
