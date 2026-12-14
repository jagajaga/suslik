# SPDX-License-Identifier: AGPL-3.0-only
"""TEST-ONLY. The circles end-to-end run on the CI server (.github/workflows/circles-e2e.yml): the real front-desk
images from this checkout, compose's own services with the run's override (tests/e2e/circles_stack.py), and a
recording stand-in for the model provider reached only through desk-egress (tests/e2e/circles_egress.py).

    python3 tests/e2e/circles_run.py up      build the images, make the run's files, start the services
    python3 tests/e2e/circles_run.py check   the listening sockets, the egress banner, the provider's records
    python3 tests/e2e/circles_run.py down    the logs into WORK/logs, then the project and its files removed

The run is named by E2E_RUN (the workflow's run id and attempt) and keeps everything in E2E_WORK. Images are tagged
circles-e2e/<image>:ci-<run>, which scripts/ci-images.sh removes; every container and network carries the
suslik.ci label for the box's janitor. Which front-desk services start depends on what the tree has: desk-core,
desk-llm and desk-llm-proxy need their entry points (#140), the day signer its --serve loop (#147); a service the
tree cannot run yet is listed as waiting, never started.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import ipaddress
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import circles_stack as cs  # noqa: E402

PROVIDER = "api.anthropic.com"
NET = "10.213.244"                      # STACK_NET of the run (the isolation job's is 10.213.250)
SLICE = "ghr-browsers.slice"
# entry point of each front-desk service, and what else the tree must have for it to run
FRONT = {"desk-gate": ("gate.py", None), "desk-core": ("core.py", None), "desk-llm": ("llm.py", None),
         "desk-llm-proxy": ("llmproxy.py", None), "desk-egress": (None, None), "day-signer": ("daysign.py", "--serve")}


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def ready(root: str = ROOT) -> tuple[list[str], list[str]]:
    """(the front-desk services this tree can run, those still waiting for their code)."""
    run, wait = [], []
    for svc, (entry, needs) in FRONT.items():
        path = os.path.join(root, "frontdesk", entry) if entry else None
        ok = path is None or (os.path.exists(path) and (needs is None or needs in open(path, encoding="utf-8").read()))
        (run if ok else wait).append(svc)
    return run, wait


def make_ca(directory: str, host: str) -> None:
    """A throwaway CA and the stand-in's certificate for `host`, valid for a day: ca.pem, cert.pem, key.pem."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    now = dt.datetime.now(dt.timezone.utc)
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "circles e2e throwaway CA")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
          .not_valid_after(now + dt.timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                                       data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                       crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
          .sign(ca_key, hashes.SHA256()))
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    os.makedirs(directory, exist_ok=True)
    pem = serialization.Encoding.PEM
    for name, data in (("ca.pem", ca.public_bytes(pem)), ("cert.pem", leaf.public_bytes(pem)),
                       ("key.pem", key.private_bytes(pem, serialization.PrivateFormat.PKCS8,
                                                     serialization.NoEncryption()))):
        with open(os.path.join(directory, name), "wb") as f:
            f.write(data)
        os.chmod(os.path.join(directory, name), 0o644)      # read by the stand-in's uid; thrown away with the run


# Docker's embedded DNS listens in every container on a user-defined network, on this address and a random port;
# it is the daemon's, not the service's, so the socket table leaves it out.
DOCKER_DNS = "127.0.0.11"


def listening(proc_net: str) -> set[str]:
    """`host:port` of every listening TCP socket in /proc/net/tcp (and tcp6) text, Docker's resolver aside."""
    out = set()
    for line in proc_net.splitlines():
        f = line.split()
        if len(f) < 4 or f[3] != "0A" or ":" not in f[1]:
            continue
        addr, port = f[1].split(":")
        if len(addr) == 8:
            host = str(ipaddress.IPv4Address(bytes.fromhex(addr)[::-1]))
        else:
            words = [bytes.fromhex(addr[i:i + 8])[::-1] for i in range(0, 32, 8)]
            host = str(ipaddress.IPv6Address(b"".join(words)))
        if host != DOCKER_DNS:
            out.add(f"{host}:{int(port, 16)}")
    return out


def expected_sockets(compose: dict, net: str, services: list[str]) -> dict[str, set[str]]:
    """What each front-desk service must listen on, and nothing else: its *_LISTEN settings, desk-egress its
    --listen addresses, the day signer nothing."""
    out = {}
    for name in services:
        svc = compose["services"][name]
        if name == "desk-egress":
            listen = re.search(r"--listen (\S+)", svc["command"][2]).group(1)
            hosts, _, port = re.sub(r"\$\{STACK_NET:-[0-9.]+\}", net, listen).rpartition(":")
            out[name] = {f"{h}:{port}" for h in hosts.split(",")}
            continue
        env = svc.get("environment") or {}
        out[name] = {re.sub(r"\$\{STACK_NET:-[0-9.]+\}", net, v) for k, v in env.items() if k.endswith("_LISTEN")}
    return out


def ps_states(text: str) -> list[dict]:
    """`docker compose ps --format json`: one array (older Compose) or one object per line (newer)."""
    text = text.strip()
    if not text:
        return []
    if text.startswith("["):
        return json.loads(text)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


# ── the run ──
def _env() -> dict:
    run = os.environ["E2E_RUN"]
    work = os.environ["E2E_WORK"]
    if not re.fullmatch(r"\d+-\d+", run):
        raise SystemExit("E2E_RUN: <run id>-<attempt>")
    return {"run": run, "work": work, "project": f"circles-e2e-{run}", "tag": f"ci-{run}",
            "label": run.split("-")[0]}


def _sh(*cmd, check=True, timeout=600, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    if check and r.returncode:
        raise SystemExit(f"{' '.join(cmd[:4])}…: {r.returncode}\n{r.stdout[-3000:]}\n{r.stderr[-3000:]}")
    return r


def _compose_env(e: dict) -> dict:
    w = e["work"]
    return {**{k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DOCKER_HOST")},
            "COMPOSE_PROJECT_NAME": e["project"], "DATA_DIR": f"{w}/data", "STATE_DIR": f"{w}/state",
            "PROJECT_ROOT": ROOT, "VAULT_HOST_DIR": f"{w}/vault", "DOCKER_GID": str(os.getgid()),
            "PUID": str(os.getuid()), "PGID": str(os.getgid()), "STACK_NET": NET, "IMAGE_PREFIX": "circles-e2e",
            "IMAGE_TAG": e["tag"], "ASKER_PUBLIC_NAME": "ask.example.org", "DESK_PUSH_HOSTS": "", "OWNER_TZ": "UTC",
            # compose interpolates every service, run or not, so each ${NAME:?} needs a value; the graph is never
            # started, so its password is an invented placeholder
            "NEO4J_PASSWORD": "e2e-placeholder-not-a-password"}


def _compose(e: dict) -> list[str]:
    return ["docker", "compose", "-p", e["project"], "--project-directory", ROOT, "-f",
            os.path.join(ROOT, "stack", "compose.yml"), "-f", os.path.join(e["work"], "override.yml"),
            "--profile", "circles"]


def _free_subnet() -> str:
    """A private /29 no network of this daemon holds, for the run's provider network."""
    ids = _sh("docker", "network", "ls", "-q").stdout.split()
    used = [ipaddress.ip_network(s) for s in _sh("docker", "network", "inspect", "--format",
                                                  "{{range .IPAM.Config}}{{.Subnet}} {{end}}", *ids).stdout.split()
            if "." in s]
    for _ in range(200):
        n = ipaddress.ip_network(f"10.{random.randrange(215, 250)}.{random.randrange(256)}.{8 * random.randrange(32)}/29")
        if not any(n.overlaps(u) for u in used):
            return str(n)
    raise SystemExit("no free /29 for the provider network")


def up() -> int:
    import yaml
    e = _env()
    w = e["work"]
    run, wait = ready()
    print(f"circles-e2e: starting {', '.join(run)}; waiting for their code: {', '.join(wait) or 'none'}", flush=True)
    for d in ("data", "state", "vault", "record", "e2e", "logs"):
        os.makedirs(os.path.join(w, d), exist_ok=True)
    os.chmod(os.path.join(w, "record"), 0o777)          # the stand-in writes as nobody; thrown away with the run
    for f in ("circles_egress.py", "model_stand_in.py"):
        shutil.copy(os.path.join(ROOT, "tests", "e2e", f), os.path.join(w, "e2e", f))
    make_ca(os.path.join(w, "ca"), PROVIDER)
    init = _load("stack_init_e2e", os.path.join("scripts", "stack-init.py"))
    init.make_circles_dirs(os.path.join(w, "data"), os.getuid(), os.getgid())
    init.make_desk_dirs(os.path.join(w, "data"), os.getuid(), os.getgid())
    compose = yaml.load(open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8"), Loader=yaml.BaseLoader)
    base = re.search(r"^FROM (\S+)", open(os.path.join(ROOT, "frontdesk", "Dockerfile")).read(), re.M).group(1)
    doc = cs.override(compose, net=NET, subnet=_free_subnet(), provider_host=PROVIDER, stand_in_image=base, work=w,
                      label=e["label"], cgroup_parent=SLICE, services=run)
    with open(os.path.join(w, "override.yml"), "w", encoding="utf-8") as f:
        yaml.safe_dump(doc, f, sort_keys=False)
    for image, ctx in (("frontdesk", "frontdesk"), ("scheduler", os.path.join("stack", "scheduler"))):
        _sh("docker", "build", "--label", f"suslik.ci={e['label']}", "-t", f"circles-e2e/{image}:{e['tag']}",
            os.path.join(ROOT, ctx), timeout=1800)
    _sh(*_compose(e), "up", "-d", "--no-build", "--no-deps", *run, cs.STAND_IN, env=_compose_env(e), timeout=900)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        states = ps_states(_sh(*_compose(e), "ps", "--format", "json", env=_compose_env(e)).stdout)
        if states and all(s.get("Health") in ("healthy", "") and s.get("State") == "running" for s in states):
            return 0
        time.sleep(3)
    raise SystemExit(f"not healthy after 180 s: {[(s.get('Service'), s.get('State'), s.get('Health')) for s in states]}")


def check() -> int:
    import yaml
    e = _env()
    run, _ = ready()
    compose = yaml.load(open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8"), Loader=yaml.BaseLoader)
    bad = []
    for svc, want in expected_sockets(compose, NET, run).items():
        cid = _sh(*_compose(e), "ps", "-q", svc, env=_compose_env(e)).stdout.strip()
        got = listening(_sh("docker", "exec", cid, "cat", "/proc/net/tcp", "/proc/net/tcp6", check=False).stdout)
        if got != want:
            bad.append(f"{svc}: listens on {sorted(got)}, the table says {sorted(want)}")
    logs = _sh(*_compose(e), "logs", "--no-color", "desk-egress", env=_compose_env(e)).stdout
    if "desk-egress: TEST-ONLY resolver: api.anthropic.com -> stand-in " not in logs:
        bad.append("desk-egress did not say it runs the TEST-ONLY resolver")
    for b in bad:
        print(f"::error::{b}", flush=True)
    return 1 if bad else 0


def down() -> int:
    e = _env()
    env = _compose_env(e)
    logs = _sh(*_compose(e), "logs", "--no-color", "--timestamps", env=env, check=False, timeout=120).stdout
    with open(os.path.join(e["work"], "logs", "compose.log"), "w", encoding="utf-8") as f:
        f.write(logs)
    _sh(*_compose(e), "down", "-v", "--remove-orphans", "-t", "5", env=env, check=False, timeout=300)
    for d in ("data", "state", "vault", "ca"):
        shutil.rmtree(os.path.join(e["work"], d), ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit({"up": up, "check": check, "down": down}[sys.argv[1]]())
