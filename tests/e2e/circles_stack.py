# SPDX-License-Identifier: AGPL-3.0-only
"""TEST-ONLY. The compose override of the circles end-to-end run: stack/compose.yml's front desk as it is, and
around it only what a run on the CI server needs.

  - desk-egress runs tests/e2e/circles_egress.py (the real proxy with its resolver and connector swapped for one
    stand-in model provider) instead of stack/cxegress/proxy.py, with compose's own arguments, and joins one network
    of the run's own, e2e-provider, where only the stand-in is;
  - desk-llm-proxy trusts the run's throwaway CA through SSL_CERT_FILE, and nothing else of it changes;
  - model-stand-in, the recording provider, answers TLS for the provider's host with a certificate of that CA;
  - every service of the run carries the run's suslik.ci label and runs in the runners' capped slice.

tests/test_circles_e2e_stack.py pins each of these. Nothing here is read by a stack: compose.yml and the overlays
never name this directory (tests/test_circles_e2e_egress.py).
"""
from __future__ import annotations

import ipaddress
import re

ENTRY = "/e2e/circles_egress.py"
CA_DIR = "/e2e-ca"
STAND_IN = "model-stand-in"
NETWORK = "e2e-provider"
PROXY_EXEC = "exec python3 stack/cxegress/proxy.py "


def _subnets(compose: dict, net: str) -> list[ipaddress.IPv4Network]:
    out = []
    for spec in (compose.get("networks") or {}).values():
        for c in ((spec or {}).get("ipam") or {}).get("config") or []:
            out.append(ipaddress.ip_network(re.sub(r"\$\{STACK_NET:-[0-9.]+\}", net, c["subnet"])))
    return out


def provider_subnet(compose: dict, net: str, subnet: str) -> ipaddress.IPv4Network:
    """The run's e2e-provider network: a private /29 outside every network of compose's (STACK_NET's /24 is all
    taken). The job picks one no network of the box's daemon holds, as tests/test_public_edge_live.py does."""
    n = ipaddress.ip_network(subnet)
    if n.prefixlen != 29 or not n.is_private or any(n.overlaps(t) for t in _subnets(compose, net)):
        raise ValueError(f"{subnet}: not a private /29 outside the stack's networks")
    return n


def egress_command(compose: dict, provider_host: str, stand_in_ip: str) -> list[str]:
    """compose's desk-egress command with its one `exec` of the proxy swapped for the e2e entry point."""
    cmd = list(compose["services"]["desk-egress"]["command"])
    assert cmd[:2] == ["sh", "-c"] and cmd[2].count(PROXY_EXEC) == 1, cmd
    cmd[2] = cmd[2].replace(PROXY_EXEC, f"exec python3 {ENTRY} --stand-in {provider_host}={stand_in_ip}:443 ")
    return cmd


def override(compose: dict, *, net: str, subnet: str, provider_host: str, stand_in_image: str, work: str, label: str,
             cgroup_parent: str, services: list[str]) -> dict:
    """The override for the run. `work` holds the run's files on the host: ca/ (ca.pem; the stand-in's cert.pem and
    key.pem), record/ (what the stand-in was sent), and the repository's tests/e2e at e2e/."""
    subnet = provider_subnet(compose, net, subnet)
    hosts = list(subnet.hosts())
    stand_in_ip = str(hosts[1])
    run = {"labels": {"suslik.ci": label}, "cgroup_parent": cgroup_parent}
    out = {name: dict(run) for name in services}
    out["desk-egress"].update({
        "command": egress_command(compose, provider_host, stand_in_ip),
        "volumes": [f"{work}/e2e/circles_egress.py:{ENTRY}:ro"],
        "networks": {NETWORK: {}},
    })
    if "desk-llm-proxy" in out:                 # with #140's entry point
        out["desk-llm-proxy"].update({
            "environment": {"SSL_CERT_FILE": f"{CA_DIR}/ca.pem"},
            "volumes": [f"{work}/ca/ca.pem:{CA_DIR}/ca.pem:ro"],
        })
    out[STAND_IN] = {
        **run, "image": stand_in_image, "profiles": ["circles"], "read_only": True, "user": "65534:65534",
        "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"], "mem_limit": "64m", "memswap_limit": "64m",
        "cpus": 0.25, "pids_limit": 32, "tmpfs": ["/tmp:size=4m"],
        "command": ["python3", "/e2e/model_stand_in.py", provider_host, f"{CA_DIR}/cert.pem", f"{CA_DIR}/key.pem",
                    "/record"],
        "volumes": [f"{work}/e2e/model_stand_in.py:/e2e/model_stand_in.py:ro", f"{work}/ca:{CA_DIR}:ro",
                    f"{work}/record:/record"],
        "networks": {NETWORK: {"ipv4_address": stand_in_ip}},
    }
    return {
        "services": out,
        "networks": {NETWORK: {"internal": True, "labels": {"suslik.ci": label},
                               "ipam": {"config": [{"subnet": str(subnet)}]}}},
    }
