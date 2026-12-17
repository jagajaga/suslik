#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Two local Suslik instances talking end to end (docs/CIRCLES.md §16.5 "Two stacks", frontdesk/PROTOCOL.md).

alex and dana each get fed-signer, federation (the image federation/Dockerfile builds) and a circles directory of
their own; one Caddy terminates TLS for both names; federation goes out only through a CONNECT proxy
(tests/federation-e2e/compose.yml says how they are wired). Each owner is tests/frontdesk_kit.Owner, writing the
chains and signing approvals exactly as his app and desk-core would. The driver then checks, through the local
interfaces only:

  1. genesis (with draft-check enrolled), root.pin of the root fed-signer made, and heads.accept once both readers
     have looked (before that, nothing is released);
  2. pairing: alex invites, dana accepts, each owner binds the other Suslik to a person (asker.peer);
  3. the same safety number on both sides, then each owner verifies;
  4. dana asks, alex receives it, dana receives federation's holding reply (ask.held);
  5. alex's owner answers (an owner decision plus draft-check's verdict) and dana receives the answer;
  6. dana's federation restarts: it commits an Update before it sends again, and a second ask still arrives;
  7. every answer Caddy gave on the public side is a multiple of 8192 bytes, and each federation's way out
     went through the proxy;
  8. alex's real desk-core (frontdesk/Dockerfile's image), with module federation on, answers GET /v1/peers from his
     real federation; with it off, and the bearer still there, 404, while the front desk itself answers.

Container logs are printed when it fails; everything it made is removed at the end (E2E_KEEP=1 keeps it).

    python3 tests/federation-e2e/run.py
    E2E_IMAGE=suslik-federation:mine ...     an image already built (not removed afterwards)
    FEDERATION_CPUS=4                         the image build's cargo jobs (default 4)
"""
from __future__ import annotations

import http.client
import json
import os
import re
import secrets
import shutil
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

import proto as P  # noqa: E402
from frontdesk_kit import Owner  # noqa: E402

PAD = 8192            # federation/server/src/api.rs PAD
SIDES = ("alex", "dana")
SERVICES = ("alex-signer", "dana-signer", "alex-fed", "dana-fed", "caddy", "alex-egress", "dana-egress", "desk", "alex-core")
NETWORKS = ("alex-desk", "dana-desk", "alex-public", "dana-public", "edge", "host")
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


def pinned_images() -> tuple[str, str]:
    """Caddy as the stack pins it (public-edge), Python as scripts/dev pins its 3.12 image."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("pins_for_federation_e2e", os.path.join(ROOT, "scripts", "pins.py"))
    pins = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pins)
    caddy = pins.compose_image("public-edge")
    with open(os.path.join(ROOT, "scripts", "dev"), encoding="utf-8") as f:
        py = re.search(r'^PY312_IMAGE="([^"]+@sha256:[0-9a-f]{64})"$', f.read(), re.M).group(1)
    return caddy, py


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
        return sh("docker", "compose", "-p", self.project, "-f", os.path.join(HERE, "compose.yml"),
                  "--project-directory", HERE, *args, env=self.env, **kw)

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
        for name in ("suslik-gateway-desk-core", "federation-local"):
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

    def owner_route(self, path: str) -> tuple[int, dict]:
        """(status, JSON) of one of alex's owner routes, asked as his gateway asks desk-core."""
        with open(os.path.join(self.dir, "alex", "keys", "core", "suslik-gateway-desk-core", "bearer"), encoding="ascii") as f:
            bearer = f.read()
        req = urllib.request.Request(f"http://127.0.0.1:{self.ports[18791]}{path}", headers={"authorization": f"Bearer {bearer}"})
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


def answer_decision(side: Side, ask_frame: dict, answer_body: dict, person: str, asker: str):
    """The owner's decision for an owner-written answer and draft-check's verdict, as server/tests/common/mod.rs
    answer_decision builds them. The recipient is named as desk-core's card names it: the asker and person the askers
    chain binds to the peer's root, with no members (fed-signer checks members only when a decision carries them)."""
    o = side.owner
    body_sha = P.dhash(answer_body)
    ask_sha = P.dhash(ask_frame)
    vobj = {"v": 1, "k": "verdict", "body_sha256": body_sha, "class": "proceed", "detail": "", "at": 1}
    verdict = {"obj": vobj, "sig": P.component_sign(o.comp_keys["draft-check"], "draft-check", "verdict", vobj),
               "by": "draft-check"}
    to = {"channel": "group", "asker": asker, "person": person}
    page = {"t": "decision.page", "salt": P.salt(), "ask": ask_frame["id"], "ask_sha256": ask_sha, "body_sha256": body_sha, "to": to,
            "heads_approvers": o.state().heads["approvers"]}
    sender = {"t": "decision.sender", "salt": P.salt(), "ask": ask_frame["id"], "ask_sha256": ask_sha, "do": "send",
              "kind": "owner", "card_sha256": "00" * 32, "to": to, "body_sha256": body_sha, "preview_sha256": body_sha,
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
        check(not refused, f"{s.name}'s desk-egress refused nothing" + (f": {refused[:3]}" if refused else ""))

    say("alex's real desk-core beside his real federation: the module on, then off")
    stack.desk_core("peers")
    status, body = stack.owner_route("/v1/peers")
    got = [(p.get("fp"), p.get("asker"), p.get("person")) for p in body.get("peers", [])]
    check(status == 200 and got == [(dana.fp, "as_dana", "pr_dana")], f"on: GET /v1/peers is {status}, dana alone, as bound")
    stack.desk_core("")
    status, body = stack.owner_route("/v1/peers")
    check(status == 404, f"off, its bearer still there: GET /v1/peers is {status}")
    status, _ = stack.owner_route("/v1/asks")
    check(status == 200, f"off: the front desk itself answers ({status})")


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
