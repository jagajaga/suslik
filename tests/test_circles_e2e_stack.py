# SPDX-License-Identifier: AGPL-3.0-only
"""The circles end-to-end run's compose override (tests/e2e/circles_stack.py): around compose.yml's front desk it
changes only what the run needs. desk-llm-proxy gets SSL_CERT_FILE and the CA it names, and nothing else; desk-egress
runs the test-only entry point with compose's own arguments; the stand-in is alone on a network of the run's own."""
import importlib.util
import ipaddress
import os
import re

import pytest

yaml = pytest.importorskip("yaml")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("circles_stack_t", os.path.join(ROOT, "tests", "e2e", "circles_stack.py"))
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)

COMPOSE = yaml.load(open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8"), Loader=yaml.BaseLoader)
FRONT = ["desk-gate", "desk-core", "desk-llm", "desk-llm-proxy", "desk-egress", "day-signer"]
RUN = "123-1"


def _override(net="10.213.250", subnet="10.214.9.8/29"):
    return cs.override(COMPOSE, net=net, subnet=subnet, provider_host="api.anthropic.com", stand_in_image="python:3-slim@sha256:" + "0" * 64,
                       work="/w", label=RUN, cgroup_parent="ghr-browsers.slice", services=FRONT)


def test_desk_llm_proxy_gets_the_run_s_ca_and_nothing_else():
    proxy = _override()["services"]["desk-llm-proxy"]
    assert proxy == {"labels": {"suslik.ci": RUN}, "cgroup_parent": "ghr-browsers.slice",
                     "environment": {"SSL_CERT_FILE": f"{cs.CA_DIR}/ca.pem"},
                     "volumes": [f"/w/ca/ca.pem:{cs.CA_DIR}/ca.pem:ro"]}


def test_desk_egress_runs_the_test_entry_point_with_compose_s_own_arguments():
    eg = _override()["services"]["desk-egress"]
    assert set(eg) == {"labels", "cgroup_parent", "command", "volumes", "networks"}
    real = COMPOSE["services"]["desk-egress"]["command"]
    assert eg["command"][:2] == real[:2] == ["sh", "-c"]
    swapped = re.sub(r"exec python3 /e2e/circles_egress\.py --stand-in api\.anthropic\.com=[0-9.]+:443 ",
                     "exec python3 stack/cxegress/proxy.py ", eg["command"][2])
    assert swapped == real[2] and swapped != eg["command"][2]
    assert eg["volumes"] == [f"/w/e2e/circles_egress.py:{cs.ENTRY}:ro"] and eg["networks"] == {cs.NETWORK: {}}


def test_the_stand_in_is_alone_on_a_network_of_the_run_s_own_that_no_stack_network_overlaps():
    for net, sub in (("10.213.250", "10.214.9.8/29"), ("10.213.7", "172.30.1.0/29"), ("172.31.9", "192.168.77.40/29")):
        o = _override(net, sub)
        subnet = ipaddress.ip_network(o["networks"][cs.NETWORK]["ipam"]["config"][0]["subnet"])
        assert subnet == ipaddress.ip_network(sub) and subnet.prefixlen == 29
        assert not any(subnet.overlaps(t) for t in cs._subnets(COMPOSE, net)), net
        assert o["networks"][cs.NETWORK]["internal"] is True
        members = [n for n, s in o["services"].items() if cs.NETWORK in (s.get("networks") or {})]
        assert sorted(members) == ["desk-egress", cs.STAND_IN], members
        ip = o["services"][cs.STAND_IN]["networks"][cs.NETWORK]["ipv4_address"]
        assert ipaddress.ip_address(ip) in subnet and f"api.anthropic.com={ip}:443" in o["services"]["desk-egress"]["command"][2]


def test_every_service_of_the_run_is_labelled_and_capped():
    o = _override()
    for name, svc in o["services"].items():
        assert svc["labels"] == {"suslik.ci": RUN} and svc["cgroup_parent"] == "ghr-browsers.slice", name
    s = o["services"][cs.STAND_IN]
    assert s["read_only"] is True and s["cap_drop"] == ["ALL"] and s["user"] == "65534:65534" and s["mem_limit"]
    assert sorted(o["services"]) == sorted(FRONT + [cs.STAND_IN])
    # only desk-egress and desk-llm-proxy change beyond the label and the slice
    for name in FRONT:
        if name not in ("desk-egress", "desk-llm-proxy"):
            assert set(o["services"][name]) == {"labels", "cgroup_parent"}, name


@pytest.mark.parametrize("subnet", ["10.213.250.232/29", "10.213.250.0/24", "10.214.9.0/28", "1.1.1.0/29",
                                    "10.213.250.64/29"])
def test_the_provider_network_is_a_private_29_outside_the_stack(subnet):
    with pytest.raises(ValueError):
        _override(subnet=subnet)


def test_the_swap_needs_exactly_one_exec_of_the_proxy():
    bad = {"services": {"desk-egress": {"command": ["sh", "-c", "exec python3 stack/cxegress/proxy.py a; "
                                                                 "exec python3 stack/cxegress/proxy.py b"]}}}
    with pytest.raises(AssertionError):
        cs.egress_command(bad, "api.anthropic.com", "10.0.0.2")
