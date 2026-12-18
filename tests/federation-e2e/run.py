#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Two local Suslik instances talking end to end (docs/CIRCLES.md §16.5 "Two stacks", frontdesk/PROTOCOL.md).

alex and dana each get fed-signer, federation (the image federation/Dockerfile builds) and a circles directory of
their own; one Caddy terminates TLS for both names; federation goes out only through a CONNECT proxy
(tests/federation-e2e/compose.yml says how they are wired). Each owner is tests/frontdesk_kit.Owner, writing the
chains and signing approvals exactly as his app and desk-core would. The driver then checks, through the local
interfaces only:

  1. genesis (with draft-check enrolled), root.pin of the root fed-signer made, and heads.accept once both readers
     have looked (before that, nothing is released). An invite that leads dana's federation to her own server, by the
     name her desk-egress refuses or by another name of the same address, goes nowhere;
  2. pairing: alex invites, dana accepts, each owner binds the other Suslik to a person (asker.peer);
  3. the same safety number on both sides, then each owner verifies;
  4. dana asks, alex receives it, dana receives federation's holding reply (ask.held);
  5. alex's owner answers (an owner decision plus draft-check's verdict) and dana receives the answer;
  6. dana's federation restarts: it commits an Update before it sends again, and a second ask still arrives;
  7. every answer Caddy gave on the public side is a multiple of 8192 bytes, and each federation's way out
     went through the proxy;
  8. alex's real desk-core (frontdesk/Dockerfile's image), with module federation on, as his app uses it: GET /v1/peers
     from his real federation; an invite; dana's second ask as a card, his own words checked and decided, and dana
     gets them; his ask to dana, and her answer readable under "asked by me". Each time is one he sees in ms, and each
     step is in the sealed audit;
  9. with the module off, and the bearer still there, 404, while the front desk itself answers.

Container logs are printed when it fails; everything it made is removed at the end (E2E_KEEP=1 keeps it).

    python3 tests/federation-e2e/run.py
    E2E_IMAGE=suslik-federation:mine ...     an image already built (not removed afterwards)
    FEDERATION_CPUS=4                         the image build's cargo jobs (default 4)
"""
from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import secrets
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path[:0] = [os.path.join(ROOT, "frontdesk"), os.path.join(ROOT, "tests"), os.path.join(ROOT, "scripts")]

import chains as CH  # noqa: E402
import proto as P  # noqa: E402
from frontdesk_kit import Owner  # noqa: E402

PAD = 8192            # federation/server/src/api.rs PAD
SUITE = 0x004D        # federation/proto/src/lib.rs SUITE
SIDES = ("alex", "dana")
SERVICES = ("alex-signer", "dana-signer", "alex-fed", "dana-fed", "caddy", "alex-egress", "dana-egress", "desk", "alex-core")
NETWORKS = ("alex-desk", "dana-desk", "alex-public", "dana-public", "edge", "host")
# On the CI server every container of the run goes in the runners' slice, under their cap. Docker's systemd driver
# puts a container without a cgroup parent in system.slice, outside that cap.
CI_SLICE = "ghr-jobs.slice"
UPDATE_TICK_S = 60    # federation/server/src/main.rs: groups due an Update are committed every 60th tick
# A tick is a 1 s sleep plus that tick's work, so on a busy box the 60th comes late (86 s seen on the shared CI box)
UPDATE_WAIT_S = 3 * UPDATE_TICK_S


def say(msg: str) -> None:
    print(f"\n== {msg} ==", flush=True)


def now_ms() -> int:
    return int(time.time() * 1000)


class Failed(Exception):
    pass


def check(cond, what: str) -> None:
    if not cond:
        raise Failed(what)
    print(f"  ok  {what}", flush=True)


def sh(*cmd: str, env=None, capture=False, check_rc=True, timeout=None) -> subprocess.CompletedProcess:
    r = subprocess.run(list(cmd), env=env, text=True, timeout=timeout,
                       stdout=subprocess.PIPE if capture else None, stderr=subprocess.STDOUT if capture else None)
    if check_rc and r.returncode != 0:
        raise Failed(f"{' '.join(cmd[:4])} ... exited {r.returncode}" + (f": {r.stdout[-2000:]}" if capture else ""))
    return r


def pinned(ref: str, where: str) -> str:
    """An image this test pulls: always by digest. A name without one is an image built here, which no registry has."""
    if not re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", ref or ""):
        raise SystemExit(f"tests/federation-e2e: {where} gives {ref!r}, not an image pinned by digest: it cannot be pulled")
    return ref


def pinned_images() -> tuple[str, str]:
    """Stock Caddy as public-edge's own image starts from it (the rate limiter built on top is not needed here),
    Python as scripts/dev pins its 3.12 image."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("pins_for_federation_e2e", os.path.join(ROOT, "scripts", "pins.py"))
    pins = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pins)
    edge = os.path.join("stack", "public-edge", "Dockerfile")
    with open(os.path.join(ROOT, "scripts", "dev"), encoding="utf-8") as f:
        py = re.search(r'^PY312_IMAGE="([^"]+)"$', f.read(), re.M)
    return pinned(pins.dockerfile_images(ROOT, edge)[-1][0], f"the last FROM of {edge}"), \
        pinned(py and py.group(1), "PY312_IMAGE in scripts/dev")


class Stack:
    def __init__(self):
        run_id, attempt = os.environ.get("GITHUB_RUN_ID", ""), os.environ.get("GITHUB_RUN_ATTEMPT", "")
        self.ci = bool(run_id and attempt)
        self.run = f"{run_id}-{attempt}" if self.ci else f"dev-{os.getpid()}"
        self.label = run_id if self.ci else "dev"
        self.project = f"fede2e-{self.run}"
        self.dir = tempfile.mkdtemp(prefix="fede2e-", dir=os.environ.get("RUNNER_TEMP") or None)
        self.own_image = not os.environ.get("E2E_IMAGE")
        self.image = os.environ.get("E2E_IMAGE") or f"suslik-federation:{'ci' if self.ci else 'e2e'}-{self.run}"
        self.core_image = f"suslik-frontdesk:{'ci' if self.ci else 'e2e'}-{self.run}"
        caddy, py = pinned_images()
        self.env = {**os.environ, "E2E_RUN": self.run, "E2E_LABEL": self.label, "E2E_IMAGE": self.image,
                    "E2E_CORE_IMAGE": self.core_image,
                    "E2E_DIR": self.dir, "E2E_UID": str(os.getuid()), "E2E_GID": str(os.getgid()),
                    "CADDY_IMAGE": caddy, "PYTHON_IMAGE": py}
        self.ports: dict[int, int] = {}

    def name(self, service: str) -> str:
        return f"fede2e-{service}-{self.run}"

    def compose(self, *args: str, **kw) -> subprocess.CompletedProcess:
        return sh(*self.compose_argv(*args), env=self.env, **kw)

    def compose_argv(self, *args: str) -> list[str]:
        files = [os.path.join(HERE, "compose.yml"), *([self.ci_override()] if self.ci else [])]
        return ["docker", "compose", "-p", self.project, *[a for f in files for a in ("-f", f)],
                "--project-directory", HERE, *args]

    def ci_override(self) -> str:
        """CI only: the run's override, every service (SERVICES, the compose file's own) in CI_SLICE."""
        path = os.path.join(self.dir, "ci-slice.json")
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"services": {s: {"cgroup_parent": CI_SLICE} for s in SERVICES}}, f)
        return path

    def build(self) -> None:
        say(f"build {self.core_image} (frontdesk/Dockerfile)")
        sh("docker", "build", "--label", f"suslik.ci={self.label}", "-t", self.core_image, os.path.join(ROOT, "frontdesk"))
        if not self.own_image:
            print(f"using {self.image}")
            return
        say(f"build {self.image} (federation/Dockerfile)")
        t0 = time.time()
        sh("docker", "build", "--label", f"suslik.ci={self.label}", "--build-arg",
           f"BUILD_JOBS={os.environ.get('FEDERATION_CPUS', '4')}", "-t", self.image, os.path.join(ROOT, "federation"))
        print(f"built in {time.time() - t0:.0f} s")

    def prepare(self) -> None:
        for side in SIDES:
            for d in ("circles", "signer", "sock", "state", "keys"):
                os.makedirs(os.path.join(self.dir, side, d), exist_ok=True)
            for key in ("local", "egress"):
                path = os.path.join(self.dir, side, "keys", key)
                with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
                    f.write(secrets.token_urlsafe(32))
        # desk-core's own view of its bearers: what the gateway presents, and federation's local one. Its mount point is
        # made here, or Docker would make it as root.
        os.makedirs(os.path.join(self.dir, "alex", "circles", "keys"))
        for name in ("suslik-gateway-desk-core", "federation-local", "desk-core"):
            os.makedirs(os.path.join(self.dir, "alex", "keys", "core", name))
        with open(os.path.join(self.dir, "alex", "keys", "core", "suslik-gateway-desk-core", "bearer"), "w") as f:
            f.write(secrets.token_urlsafe(32))
        shutil.copy(os.path.join(self.dir, "alex", "keys", "local"),
                    os.path.join(self.dir, "alex", "keys", "core", "federation-local", "bearer"))
        os.makedirs(os.path.join(self.dir, "caddy"), exist_ok=True)
        os.makedirs(os.path.join(self.dir, "caddy-config"), exist_ok=True)

    def up(self) -> None:
        say("start both Susliks, Caddy, the proxy")
        self.compose("up", "-d", "--wait", "--wait-timeout", "240")
        for port in (18461, 28461, 10443, 18791):
            out = sh("docker", "port", self.name("desk"), f"{port}/tcp", capture=True).stdout.split()[0]
            self.ports[port] = int(out.rsplit(":", 1)[1])
        print(f"  desk forwards on 127.0.0.1: {self.ports}")

    def desk_core(self, peers: str) -> None:
        """alex's desk-core, (re)created with module federation on (`peers`) or off (empty)."""
        self.env["E2E_PEERS"] = peers
        self.compose("up", "-d", "--no-deps", "--wait", "--wait-timeout", "120", "alex-core")

    def owner_route(self, path: str, body: dict | None = None) -> tuple[int, dict]:
        """(status, JSON) of one of alex's owner routes, asked as his gateway asks desk-core (a body: POST)."""
        with open(os.path.join(self.dir, "alex", "keys", "core", "suslik-gateway-desk-core", "bearer"), encoding="ascii") as f:
            bearer = f.read()
        req = urllib.request.Request(f"http://127.0.0.1:{self.ports[18791]}{path}",
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"authorization": f"Bearer {bearer}", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def health(self, service: str) -> str:
        r = sh("docker", "inspect", "--format", "{{.State.Health.Status}}", self.name(service), capture=True, check_rc=False)
        return r.stdout.strip()

    def logs(self, service: str) -> str:
        return sh("docker", "logs", self.name(service), capture=True, check_rc=False).stdout

    def dump(self) -> None:
        for s in SERVICES:
            print(f"::group::logs of {self.name(s)} (health: {self.health(s) or '-'})", flush=True)
            print(self.logs(s)[-20000:], flush=True)
            print("::endgroup::", flush=True)

    def down(self) -> None:
        say("tear down")

        def best(*cmd: str, timeout: int) -> str:
            """Every step runs even when one before it is slow (a busy Docker daemon): what is left is checked last."""
            try:
                return sh(*cmd, capture=True, check_rc=False, timeout=timeout).stdout
            except subprocess.TimeoutExpired:
                print(f"  {' '.join(cmd[:3])}: no answer in {timeout} s", flush=True)
                return ""

        best("docker", "rm", "-f", "-v", *[self.name(s) for s in SERVICES], timeout=300)
        for n in NETWORKS:
            best("docker", "network", "rm", self.name(n), timeout=120)
        best("docker", "image", "rm", self.core_image, timeout=300)
        if self.own_image:
            best("docker", "image", "rm", self.image, timeout=300)
        shutil.rmtree(self.dir, ignore_errors=True)
        left = best("docker", "ps", "-a", "--format", "{{.Names}}", "--filter", f"name=-{self.run}$", timeout=120).split()
        left += best("docker", "network", "ls", "--format", "{{.Name}}", "--filter", f"name=-{self.run}$", timeout=120).split()
        left = [x for x in left if x.startswith("fede2e-")]
        for image in (self.core_image, *([self.image] if self.own_image else [])):
            if best("docker", "image", "ls", "-q", image, timeout=120).strip():
                left.append(image)
        if left:
            raise Failed(f"left behind: {left}")
        print(f"  nothing of {self.project} is left")


class Local:
    """One federation's local interface (§10.1), with desk-core's bearer."""

    def __init__(self, port: int, bearer: str):
        self.base, self.bearer = f"http://127.0.0.1:{port}", bearer

    def call(self, method: str, path: str, body=None, timeout=40):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"authorization": f"Bearer {self.bearer}", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            raise Failed(f"{method} {path}: {e.code} {e.read()[:500]!r}") from None

    def wait_for(self, kind: str, after: int, deadline_s: float) -> tuple[dict, int]:
        """The first inbox item of this frame type after `after`; returns it and the new cursor."""
        end = time.time() + deadline_s
        while time.time() < end:
            r = self.call("GET", f"/v1/receive?after={after}&wait=20", timeout=30)
            for item in r["items"]:
                after = item["seq"]
                if item["frame"]["type"] == kind:
                    return item, after
            after = r.get("next", after)
        raise Failed(f"no {kind} arrived within {deadline_s:.0f} s")


class Side:
    def __init__(self, stack: Stack, name: str):
        self.name, self.stack = name, stack
        self.dir = os.path.join(stack.dir, name)
        self.owner = Owner(os.path.join(self.dir, "circles"), components=("desk-core", "draft-check"))
        self.local: Local | None = None
        self.fp = self.root = ""
        # desk-core signs its cards with the key the genesis enrols (PROTOCOL.md §2); only alex's runs here
        if name == "alex":
            path = os.path.join(self.dir, "keys", "core", "desk-core", "key")
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
                f.write(self.owner.comp_keys["desk-core"].private_numbers().private_value.to_bytes(32, "big").hex())

    def connect(self, port: int) -> None:
        with open(os.path.join(self.dir, "keys", "local"), encoding="utf-8") as f:
            self.local = Local(port, f.read().strip())

    def approval(self, op: str, obj: str, body: dict) -> dict:
        """A signed approval at the current heads, as the owner's app sends it (not appended)."""
        o = self.owner
        return o.sign(op, [o.change("changes", op, obj, body)], ts=now_ms())

    def looked_at(self) -> int:
        """When both readers found their marks missing (restored.json); 0 while either has not looked."""
        ats = []
        for path in (os.path.join(self.dir, "circles", "marks", "federation", "restored.json"),
                     os.path.join(self.dir, "signer", "marks", "restored.json")):
            try:
                with open(path, encoding="utf-8") as f:
                    ats.append(int(json.load(f)["at"]))
            except (OSError, ValueError, KeyError):
                return 0
        return max(ats)


def checked(side: Side, body_sha: str) -> dict:
    """draft-check's verdict on an owner-written body, made now: desk-core takes none from before its own request."""
    vobj = {"v": 1, "k": "verdict", "body_sha256": body_sha, "class": "proceed", "detail": "",
            "at": now_ms()}
    return {"obj": vobj, "sig": P.component_sign(side.owner.comp_keys["draft-check"], "draft-check", "verdict", vobj),
            "by": "draft-check"}


def answer_decision(side: Side, ask_frame: dict, answer_body: dict, person: str, asker: str, card_sha: str = "00" * 32):
    """The owner's decision for an owner-written answer and draft-check's verdict, as server/tests/common/mod.rs
    answer_decision builds them. The recipient is named as desk-core's card names it: the asker and person the askers
    chain binds to the peer's root, with no members (fed-signer checks members only when a decision carries them)."""
    o = side.owner
    body_sha = P.dhash(answer_body)
    ask_sha = P.dhash(ask_frame)
    verdict = checked(side, body_sha)
    vobj = verdict["obj"]
    to = {"channel": "group", "asker": asker, "person": person}
    page = {"t": "decision.page", "salt": P.salt(), "ask": ask_frame["id"], "ask_sha256": ask_sha, "body_sha256": body_sha, "to": to,
            "heads_approvers": o.state().heads["approvers"]}
    sender = {"t": "decision.sender", "salt": P.salt(), "ask": ask_frame["id"], "ask_sha256": ask_sha, "do": "send",
              "kind": "owner", "card_sha256": card_sha, "to": to, "body_sha256": body_sha, "preview_sha256": body_sha,
              "page_leaf": P.leaf_hash(page).hex(), "body": answer_body, "check": P.dhash(vobj)}
    w = o.sign("asks.decide1", [page, sender], ts=now_ms())      # one card's decision: page leaf 0, sender leaf 1
    return {"env": w["env"], "sender": w["leaves"][1], "page": w["leaves"][0], "sig": w["sig"]}, verdict


def access_log(stack: Stack) -> list[dict]:
    out = []
    for line in stack.logs("caddy").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and str(e.get("logger", "")).startswith("http.log.access"):
            out.append(e)
    return out


def public_probe(stack: Stack, host: str, method: str, path: str, body: bytes | None = None) -> tuple[int, int]:
    """One request to the public side through Caddy, as another Suslik would make it (TLS for `host`)."""
    ctx = ssl.create_default_context(cafile=os.path.join(stack.dir, "caddy", "caddy", "pki", "authorities", "local", "root.crt"))
    c = http.client.HTTPSConnection("127.0.0.1", stack.ports[10443], context=ctx, timeout=20)
    c.sock = ctx.wrap_socket(__import__("socket").create_connection(("127.0.0.1", stack.ports[10443]), timeout=20),
                             server_hostname=host)
    c.request(method, path, body=body, headers={"host": host, "content-type": "application/json"})
    r = c.getresponse()
    n = len(r.read())
    c.close()
    return r.status, n


def scenario(stack: Stack) -> None:
    alex, dana = Side(stack, "alex"), Side(stack, "dana")
    say("genesis for each side (desk-core and draft-check enrolled)")
    for s in (alex, dana):
        check(os.path.exists(os.path.join(s.dir, "circles", "anchor", "genesis.cbor")), f"{s.name}: genesis written")
    stack.up()
    alex.connect(stack.ports[18461])
    dana.connect(stack.ports[28461])

    say("root.pin, then heads.accept after both readers looked")
    for s in (alex, dana):
        ident = s.local.call("GET", "/v1/identity")
        s.fp, s.root = ident["fp"], ident["root"]
        check(ident["endpoint"] == f"https://fed.{s.name}.test/federation/v1", f"{s.name}: identity {s.fp[:12]}…")
        end = time.time() + 60
        while not s.looked_at() and time.time() < end:
            time.sleep(0.2)
        at = s.looked_at()
        check(at > 0, f"{s.name}: federation and fed-signer found no marks and wrote restored.json")
        # before the owner accepts the heads, nothing is released
        try:
            s.local.call("POST", "/v1/invite", {"approval": s.approval("peer.invite", "pr_x", {})})
            raise Failed(f"{s.name}: an invite went through before heads.accept")
        except Failed as e:
            check("403" in str(e) and "accept the current heads" in str(e), f"{s.name}: refused before heads.accept")
        s.owner.commit("askers", "root.pin", s.fp, {}, ts=now_ms())
        st = s.owner.state()
        ts = max(now_ms(), at + 1)
        s.owner.commit("release", "heads.accept", "heads",
                       {"heads": dict(st.heads), "seqs": {c: st.seq(c) for c in P.CHAINS}}, ts=ts)
        check(True, f"{s.name}: root.pin and heads.accept committed")

    say("an invite that leads back to dana's own server")
    own_names = ("fed.dana.test", "other.dana.test")
    for host in own_names:
        bad = {"v": 1, "endpoint": f"https://{host}/federation/v1", "group": P.b64u(secrets.token_bytes(32)),
               "token": P.b64u(secrets.token_bytes(16)), "fp": alex.fp, "suite": SUITE}
        try:
            dana.local.call("POST", "/v1/accept", {
                "approval": dana.approval("peer.accept", "pr_alex", {"group": bad["group"], "fp": alex.fp, "person": "pr_alex"}),
                "code": P.b64u(P.dcbor(bad))})
            raise Failed(f"dana: reached her own server as {host}")
        except Failed as e:
            check(": 502 " in str(e) and "unreachable" in str(e), f"dana: {host} cannot be reached")

    say("pairing: alex invites, dana accepts, both bind the other")
    inv = alex.local.call("POST", "/v1/invite", {"approval": alex.approval("peer.invite", "pr_dana", {"person": "pr_dana"})})
    check(inv["payload"]["endpoint"] == "https://fed.alex.test/federation/v1" and inv["payload"]["fp"] == alex.fp,
          "alex: an invite for his own endpoint and root")
    acc = dana.local.call("POST", "/v1/accept", {
        "approval": dana.approval("peer.accept", "pr_alex", {"group": inv["payload"]["group"], "fp": inv["payload"]["fp"],
                                                             "person": "pr_alex"}),
        "code": inv["code"]})
    check(acc.get("peer") == alex.fp, "dana: joined alex's group over the network")
    alex.owner.commit("askers", "asker.peer", "as_dana", {"person": "pr_dana", "root": dana.fp}, ts=now_ms())
    dana.owner.commit("askers", "asker.peer", "as_alex", {"person": "pr_alex", "root": alex.fp}, ts=now_ms())
    peers = {s.name: s.local.call("GET", "/v1/peers")["peers"] for s in (alex, dana)}
    check([p["fp"] for p in peers["alex"]] == [dana.fp] and [p["fp"] for p in peers["dana"]] == [alex.fp],
          "each lists the other as its one peer")

    say("safety numbers, then each owner verifies")
    sa = alex.local.call("GET", f"/v1/peers/{dana.fp}/safety")
    sd = dana.local.call("GET", f"/v1/peers/{alex.fp}/safety")
    check(sa["groups"] == sd["groups"] and sa["groups"], f"the same safety number on both sides: {sa['groups']}")
    check(sa["verified"] is False and sd["verified"] is False, "both unverified so far")
    for s, other in ((alex, dana), (dana, alex)):
        s.local.call("POST", "/v1/verify", {"approval": s.approval(
            "peer.verify", f"pr_{other.name}", {"peer": other.fp, "fp_self": s.fp, "fp_peer": other.fp, "version": 1})})
        check(s.local.call("GET", f"/v1/peers/{other.fp}/safety")["verified"] is True, f"{s.name}: verified {other.name}")

    say("dana asks; alex receives it; dana receives the holding reply")
    ask_body = {"text": "Are you around in the second week of March?", "owner_only": False, "lang": "en"}
    sent = dana.local.call("POST", "/v1/send", {
        "peer": alex.fp, "frame": {"type": "ask", "body": ask_body},
        "approval": dana.approval("peer.ask", "pr_alex", {"peer": alex.fp, "type": "ask", "body_sha256": P.dhash(ask_body)})})
    got, a_cur = alex.local.wait_for("ask", 0, 60)
    check(got["peer"] == dana.fp and got["frame"]["body"] == ask_body and got["frame"]["id"] == sent["id"],
          "alex: the ask, from dana, as she wrote it")
    held, d_cur = dana.local.wait_for("ask.held", 0, 60)
    check(held["frame"].get("re") == sent["id"] and held["peer"] == alex.fp, "dana: ask.held for her ask")

    say("alex's owner answers (a decision and draft-check's verdict); dana receives it")
    answer = {"text": "Yes, from the 10th."}
    decision, verdict = answer_decision(alex, got["frame"], answer, "pr_dana", "as_dana")
    alex.local.call("POST", "/v1/send", {"peer": dana.fp, "frame": {"type": "answer", "re": sent["id"], "body": answer},
                                         "decision": decision, "verdict": verdict})
    ans, d_cur = dana.local.wait_for("answer", d_cur, 60)
    check(ans["frame"]["body"] == answer and ans["frame"].get("re") == sent["id"], "dana: alex's answer to her ask")
    alex.local.call("POST", "/v1/ack", {"upto": a_cur})
    dana.local.call("POST", "/v1/ack", {"upto": d_cur})

    say("restart dana's federation: an Update before it sends again, and a second ask arrives")
    mark = len(access_log(stack))
    sh("docker", "restart", "--time", "10", stack.name("dana-fed"), capture=True)
    end = time.time() + 120
    while stack.health("dana-fed") != "healthy" and time.time() < end:
        time.sleep(1)
    check(stack.health("dana-fed") == "healthy", "dana: federation healthy again")
    st = dana.local.call("GET", "/v1/status")
    check(st["groups"].get("active") == 1 and not st["groups"].get("quarantined"),
          "dana: its group active after the restart (a restart is not a restore)")
    ask2 = {"text": "And the week after?", "owner_only": False, "lang": "en"}
    sent2 = dana.local.call("POST", "/v1/send", {
        "peer": alex.fp, "frame": {"type": "ask", "body": ask2},
        "approval": dana.approval("peer.ask", "pr_alex", {"peer": alex.fp, "type": "ask", "body_sha256": P.dhash(ask2)})})
    got2, a_cur = alex.local.wait_for("ask", a_cur, UPDATE_WAIT_S)
    check(got2["frame"]["id"] == sent2["id"] and got2["frame"]["body"] == ask2, "alex: dana's second ask after her restart")
    after = [(e["request"]["method"], e["request"]["host"], e["request"]["uri"].split("?")[0], e["status"])
             for e in access_log(stack)[mark:]]
    to_alex = [x for x in after if x[1] == "fed.alex.test"]
    print("  dana -> alex after the restart: " + ", ".join(f"{m} {u.rsplit('/', 1)[-1]} {c}" for m, _, u, c in to_alex))
    commits = [i for i, x in enumerate(to_alex) if x[0] == "POST" and x[2].endswith("/commit") and x[3] == 200]
    delivers = [i for i, x in enumerate(to_alex) if x[0] == "POST" and x[2].endswith("/deliver")]
    check(commits and delivers and commits[0] < delivers[0], "dana committed an Update before her first delivery")
    held2, d_cur = dana.local.wait_for("ask.held", d_cur, 60)
    check(held2["frame"].get("re") == sent2["id"], "dana: alex still reaches her after her Update (ask.held)")

    say("the public side and the way out")
    for host in ("fed.alex.test", "fed.dana.test"):
        status, n = public_probe(stack, host, "GET", "/federation/v1/nothing")
        check(status == 404 and n == PAD, f"{host}: an unknown path is a {n}-byte 404")
        status, n = public_probe(stack, host, "POST", "/federation/v1/join", b'{"token":"AAAAAAAAAAAAAAAAAAAAAA","key_package":"AAAA"}')
        check(status == 404 and n == PAD, f"{host}: a join with a made-up token is the same {n}-byte 404")
    entries = access_log(stack)
    sizes = sorted({int(e.get("size", -1)) for e in entries})
    bad = [(e["request"]["uri"], e.get("size")) for e in entries if int(e.get("size", -1)) <= 0 or int(e["size"]) % PAD]
    check(len(entries) >= 10 and not bad, f"all {len(entries)} public answers through Caddy are multiples of {PAD} bytes "
                                         f"(sizes {sizes})" + (f"; not: {bad}" if bad else ""))
    for s, other in ((alex, dana), (dana, alex)):
        egress = stack.logs(f"{s.name}-egress")
        tunnels = re.findall(r"^cx-egress: tunnel to (\S+)$", egress, re.M)
        check(f"fed.{other.name}.test" in tunnels and set(tunnels) == {f"fed.{other.name}.test"},
              f"{s.name}: reached {other.name}, and only {other.name}, through its own desk-egress ({len(tunnels)} tunnels)")
        refused = re.findall(r"^cx-egress: (?:\d{3} .*|closed .*)$", egress, re.M)
        want = ["cx-egress: 403 private address"] * (len(own_names) if s is dana else 0)
        check(refused == want, f"{s.name}'s desk-egress refused {len(want) or 'nothing'}"
                               + (", the ways to her own server" if want else "")
                               + (f": {refused[:4]}" if refused != want else ""))

    say("alex's real desk-core beside his real federation: the module on, then off")
    stack.desk_core("peers")
    status, body = stack.owner_route("/v1/peers")
    got = [(p.get("fp"), p.get("asker"), p.get("person")) for p in body.get("peers", [])]
    check(status == 200 and got == [(dana.fp, "as_dana", "pr_dana")], f"on: GET /v1/peers is {status}, dana alone, as bound")
    through_desk_core(stack, alex, dana, got2["frame"], d_cur)
    stack.desk_core("")
    status, body = stack.owner_route("/v1/peers")
    check(status == 404, f"off, its bearer still there: GET /v1/peers is {status}")
    status, _ = stack.owner_route("/v1/asks")
    check(status == 200, f"off: the front desk itself answers ({status})")


def soon(ms, since_ms: int) -> bool:
    """A time the owner sees, in ms: a delivery slot is at once here (FED_SLOT_S 0), so within this very step."""
    return isinstance(ms, int) and since_ms - 2000 <= ms <= now_ms() + 2000


def until(what: str, probe, deadline_s: float = 60):
    end = time.time() + deadline_s
    while not (got := probe()):
        if time.time() > end:
            raise Failed(f"not within {deadline_s:.0f} s: {what}")
        time.sleep(0.5)
    return got


def through_desk_core(stack: Stack, alex: Side, dana: Side, ask_frame: dict, d_cur: int) -> None:
    """What alex's app does with a connected Suslik, each step through his real desk-core and its peers module."""
    def post(path: str, body: dict) -> dict:
        status, out = stack.owner_route(path, body)
        check(status == 200, f"POST {path.replace(dana.fp, ':fp').replace(ask_frame['id'], ':id')} is {status}"
                             + ("" if status == 200 else f": {out}"))
        return out

    say("through alex's desk-core: an invite")
    inv = secrets.token_hex(16)
    out = post("/v1/peers/invites", {"signed": alex.approval("peer.invite", f"invite:{inv}", {"invite": inv})})
    check(out["payload"]["fp"] == alex.fp and out["code"], "an invite for his own root")

    say("dana's second ask is a card; alex writes an answer; dana gets it")

    def open_card():
        cards = stack.owner_route("/v1/asks")[1].get("cards", [])
        return next((c for c in cards if c["card"] and c["card"]["obj"]["question"]["frame"] == ask_frame), None)
    card = until("a card for dana's ask", open_card)
    obj = card["card"]["obj"]
    check((obj["channel"], obj["asker"], obj["person"]) == ("group", "as_dana", "pr_dana"), "the card names dana")
    words = {"text": "That week I am away."}
    sha, ask_id = P.dhash(words), ask_frame["id"]
    leaf = {"t": "text", "salt": P.salt(), "sha256": sha}
    out = post(f"/v1/asks/{ask_id}/check", {**alex.owner.sign("draft.check", [leaf], ts=now_ms()), "text": words["text"]})
    check(out["state"] == "checking" and out["body_sha256"] == sha, "his words go to draft-check")
    decision, verdict = answer_decision(alex, ask_frame, words, "pr_dana", "as_dana", card["card_sha256"])
    CH.write_atomic(os.path.join(alex.dir, "circles", "check-out", f"{ask_id}.json"), json.dumps(verdict).encode())
    until("draft-check's verdict", lambda: stack.owner_route(f"/v1/asks/{ask_id}/check")[1]["state"] == "done")
    t0 = now_ms()
    out = post("/v1/asks/decisions", {"env": decision["env"], "leaves": [decision["page"], decision["sender"]],
                                      "sig": decision["sig"]})

    def decided():
        cards = stack.owner_route("/v1/asks?state=closed")[1].get("cards", [])
        d = next((c["decided"] for c in cards if c.get("ask") == ask_id
                  or c["card"] and c["card"]["obj"]["ask"] == ask_id), None)
        return d if d and soon(d["slot_at"], t0) else None
    check(out["results"][0]["state"] == "queued", f"decided: {out['results'][0]}")
    d = until("the decision's slot, in ms, at federation's time", decided)
    check(d["state"] == "queued", "he sees it queued, at a time within this minute")
    ans, d_cur = dana.local.wait_for("answer", d_cur, 60)
    check(ans["frame"]["body"] == words and ans["frame"]["re"] == ask_id, "dana: alex's own words, to her ask")

    say("alex asks dana; her answer is readable under his own asks")
    q = {"text": "Shall we take the train?", "owner_only": False}
    q_sha, t0 = P.dhash(q), now_ms()
    mine = post(f"/v1/peers/{dana.fp}/asks", {"text": q["text"], "signed": alex.approval(
        "peer.ask", f"ask:{q_sha}", {"peer": dana.fp, "type": "ask", "body_sha256": q_sha})})
    check(mine["state"] == "queued" and soon(mine["send_at"], t0), "queued, its time in ms")
    asked, d_cur = dana.local.wait_for("ask", d_cur, 60)
    check(asked["frame"]["id"] == mine["id"] and asked["frame"]["body"] == q, "dana: his ask")
    reply = {"text": "Yes, the early one."}
    decision, verdict = answer_decision(dana, asked["frame"], reply, "pr_alex", "as_alex")
    dana.local.call("POST", "/v1/send", {"peer": alex.fp, "frame": {"type": "answer", "re": mine["id"], "body": reply},
                                         "decision": decision, "verdict": verdict})
    row = until("her answer", lambda: next((a for a in stack.owner_route("/v1/asks/outgoing")[1]["asks"]
                                            if a["id"] == mine["id"] and a["state"] == "answered"), None))
    check(row["answer"] == reply["text"] and row["text"] == q["text"], "he reads her words beside his own")
    check(soon(row["send_at"], t0) and soon(row["answered_at"], t0), "both times in ms")

    say("each step is in alex's sealed audit")
    with contextlib.closing(sqlite3.connect(f"file:{os.path.join(alex.dir, 'circles', 'desk', 'circles.db')}?mode=ro", uri=True)) as db:
        rows = [(k, a) for k, a in db.execute("SELECT kind, ask_id FROM audit ORDER BY seq") if k.startswith("peer.")]
    check(rows == [("peer.invite", ""), ("peer.answer.sent", ask_id), ("peer.ask.sent", mine["id"]),
                   ("peer.answer", mine["id"])], f"{[k for k, _ in rows]}, once each")


def main() -> int:
    stack = Stack()
    ok = False
    try:
        stack.prepare()
        stack.build()
        scenario(stack)
        ok = True
    except (Failed, subprocess.TimeoutExpired, OSError) as e:
        print(f"\nFAILED: {e}", flush=True)
        stack.dump()
    finally:
        if os.environ.get("E2E_KEEP") == "1":
            print(f"kept: {stack.project}, {stack.dir}")
        else:
            try:
                stack.down()
            except Failed as e:
                print(f"FAILED to clean up: {e}")
                ok = False
    print("\nfederation e2e: " + ("passed" if ok else "FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
