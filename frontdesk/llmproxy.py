# SPDX-License-Identifier: AGPL-3.0-only
"""desk-llm-proxy (docs/CIRCLES.md §4, §6.3, §16.2): the only holder of the front desk's model key.

Its key is the owner's Claude subscription when the installation runs on it (AI_PROVIDER or GRAPH_LLM_PROVIDER is
claude-subscription, the setting every other Claude caller of the stack keys on): the token OpenClaw keeps, read
read-only from its state and again whenever it changes (suslik/meetings/server/app/claude_subscription.py), under the
cap every caller of the subscription shares (graphiti-feeder/subscription_cap.py). DESK_LLM_API_KEY, when set, is used
instead. No other desk container gets either.

It accepts only desk-llm's bearer and builds every provider request itself:
  - one of three system prompts pinned by hash in the image (frontdesk/prompts/: the parse, and two independent
    translations), followed by a fixed-format preamble it writes from its own clock, the signed ask's `tz` and `lang`,
    and the owner's language from a signed `owner.name` record in log/release/. On the subscription the Claude Code
    identity goes before it as a block of its own, as the subscription requires, pinned by hash too (IDENTITY_SHA256);
  - exactly one user message, byte-equal to a text that carries a valid asker assertion (checked against log/askers/)
    or an owner `preview` signature (checked against log/approvers/);
  - the pinned model, fixed limits, thinking off, a structured output for the parse; no tools, no files, no betas but
    the subscription's own oauth one (OAUTH_BETA), which only lets its token in.
It refuses `owner_only` asks and serves at most one parse and two translations per signed ask, whatever its text: two
people may ask the same question, and one person twice. The record on disk holds one hash per signed ask (served_name),
pruned once its signature is too old to be taken; an ask the provider gave no answer to was not served, and may be asked
again. So is one the subscription's cap held back (its 429 back-off, its hard stop, a rejected status): it is not sent,
never tried again in a loop. It schema-checks the parse and signs it bound to the ask's hash and to who asked. The
record is not backed up: when the proxy starts with none (first start, or after a restore), it refuses every ask signed
before that start, so a replay a fresh record could not see is refused all the same. Its only way out is desk-egress,
to the provider's host.
"""
from __future__ import annotations

import base64
import calendar
import datetime as dt
import hashlib
import http.client
import json
import os
import re
import ssl
import sys
import threading
import time

import assertion as AS
import chains as CH
import compkey
import core_fold as F
import fdhttp as H
import parse_schema as PS
import proto as P

HERE = os.path.dirname(os.path.abspath(__file__))
PROMPTS = {"parse": "c937ef68de4c3ee588372abe3679bc8f8bd9e2f375ef7dd0b8888b8223a1fd9d",
           "translate_a": "95c92e1e26a90ab554605ad1a47fee370e62840a02f4ceeed00d7daa55919da2",
           "translate_b": "21043d333d4fd50702d4e992f943a9d520b6cc96147c10baed4aeb1c7033047f"}
MODEL = "claude-haiku-5-5"                 # small and fast; thinking off (docs/CIRCLES.md D9)
PROVIDER_HOST = "api.anthropic.com"
API_VERSION = "2023-06-01"
PARSE_MAX_TOKENS, TRANSLATE_MAX_TOKENS = 1024, 2048
LANGS = ("en", "ru")
REQUEST_KEYS = {"text_obj", "signature"}
SIG_KEYS = {"assertion": {"kind", "asker", "assertion", "cred_pub"}, "preview": {"kind", "signed"},
            "peer": {"kind", "asker", "frame", "group", "root_pub"}}
FRAME_KEYS = {"v", "type", "id", "re", "to", "at", "body", "cosig"}
# The owner's Claude subscription: the module every Claude caller of the stack reads OpenClaw's token with, and the
# cap they all share, from the checkout (stack/compose.yml mounts each read-only at the same path under /). What the
# subscription adds to a request is pinned here, so the code mounted beside the image cannot change what is sent.
SUBSCRIPTION = "claude-subscription"
SUBSCRIPTION_CODE = {
    "claude_subscription": os.path.join(os.path.dirname(HERE), "suslik", "meetings", "server", "app",
                                        "claude_subscription.py"),
    "subscription_cap": os.path.join(os.path.dirname(HERE), "graphiti-feeder", "subscription_cap.py")}
IDENTITY_SHA256 = "2719b7a469d904b3281d8488976f33103944211279bddf04c05bca44d184dae6"
OAUTH_BETA = "oauth-2025-04-20"
HELD_429_S = 1800                          # a 429 whose hold the shared cap could not keep, and that named no time
H_STATUS = "anthropic-ratelimit-unified-status"         # subscription_cap.H_STATUS: an answer the cap counts
COSIG_LABEL = b"suslik-cosig-v1\x00"
SERVED_LABEL = b"suslik-served-ask-v1\x00"


def served_name(kind: str, *signed) -> str:
    """One signed ask in the served record: a hash over what was signed, under its kind. Never over the signature's
    bytes: one message can have a second valid signature, and the ask would be served twice.
      assertion  the credential's hash, the gate's nonce, ts, the ask's hash
      preview    the signing key, the envelope's id, the ask's hash
      peer       the co-signed message's hash (cosig_input: the group, the frame's id, at, the body's hash, ...)"""
    return P.hx(SERVED_LABEL + P.dcbor([kind, *signed]))


def cosig_input(frame: dict, group: str, recipients: list[str]) -> bytes:
    """What a peer's fed-signer co-signed (PROTOCOL.md §10, federation's Frame::cosig_input): the group, the message
    id, re, at, the type, lang, the body hash and the recipients' root fingerprints, sorted."""
    body = frame["body"]
    m = {"group": group, "id": frame["id"], "re": frame.get("re"), "at": frame["at"], "type": frame["type"],
         "lang": body.get("lang"), "body_sha256": P.dhash(body), "to": sorted(set(recipients))}
    return COSIG_LABEL + P.dcbor(m)


def check_peer_proof(st, sig: dict, ask: dict) -> tuple[str, str]:
    """A peer's ask: the frame carries exactly this text, the asker is bound to a root in `askers` (asker.peer, not
    revoked), root_pub is that root, and the frame's co-signature verifies under it for our own pinned root.
    Answers (the ask's hash: dhash(frame), its name in the served record)."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    f = sig["frame"]
    if not isinstance(f, dict) or not set(f) <= FRAME_KEYS or f.get("type") != "ask" or not isinstance(f.get("body"), dict) \
            or not isinstance(f.get("id"), str) or not isinstance(f.get("at"), int) or not isinstance(sig["group"], str):
        raise Refused("frame")
    body = f["body"]
    if body.get("text") != ask["text"] or bool(body.get("owner_only", False)) != ask["owner_only"] \
            or ("lang" in body and body["lang"] != ask["lang"]) or ("tz" in body and body["tz"] != ask["tz"]):
        raise Refused("frame")
    root, ours, revoked = None, None, False
    for rec in st.records["askers"]:
        if rec.op == "asker.peer" and rec.leaf["obj"] == sig["asker"]:
            root, revoked = rec.body.get("root"), False
        # deliberate: any revoke of the peer asker, even one naming a device, unbinds it (a peer has no devices of
        # its own to revoke; a proof check fails closed). tests/test_frontdesk_core_peers.py pins it
        elif rec.op == "asker.revoke" and rec.leaf["obj"] == sig["asker"]:
            revoked = True
        elif rec.op == "root.pin":
            ours = rec.leaf["obj"]
    if root is None or revoked or ours is None:
        raise Refused("asker")
    try:
        raw = P.unb64u(sig["root_pub"])
        cosig = P.unb64u(f["cosig"])
    except (P.ProtoError, TypeError, ValueError, KeyError) as e:
        raise Refused("cosig") from e
    if len(raw) != 32 or P.hx(raw) != root or len(cosig) != 64:
        raise Refused("cosig")
    try:
        signed = cosig_input(f, sig["group"], [ours])
        Ed25519PublicKey.from_public_bytes(raw).verify(cosig, signed)
    except (InvalidSignature, ValueError) as e:
        raise Refused("cosig") from e
    return P.dhash(f), served_name("peer", P.hx(signed))


SINCE = "since.json"                       # when the served record began (state_dir); every other file names a signed ask
NO_ANSWER = (OSError, http.client.HTTPException)         # the provider was not reached, or took too long


class Refused(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def load_prompts() -> dict:
    """The pinned prompts, or nothing starts: a prompt that differs from its hash is refused (§16.2)."""
    out = {}
    for name, sha in PROMPTS.items():
        with open(os.path.join(HERE, "prompts", f"{name}.txt"), "rb") as f:
            raw = f.read()
        if hashlib.sha256(raw).hexdigest() != sha:
            raise SystemExit(f"the {name} prompt is not the pinned one")
        out[name] = raw.decode("utf-8")
    return out


def preamble(today: dt.date, ask: dict, owner_lang: str, target: str | None = None) -> str:
    # the weekday in English from the stdlib (this process never sets a locale, so its names stay C's)
    lines = [f"Today: {today.isoformat()} ({calendar.day_name[today.weekday()]})", f"Asker's time zone: {ask['tz']}",
             f"Asker's language tag: {ask['lang']}", f"Owner's language: {owner_lang}",
             f"Language tags: {', '.join(LANGS)}"]
    if target:
        lines.append(f"Target language: {target}")
    return "\n".join(lines)


# each of an ask's three calls; together they end before desk-core stops waiting (core.llm_client): an answer that
# comes later would count as served and reach nobody
PROVIDER_TIMEOUT_S = 18


class Provider:
    """The one HTTPS client: CONNECT through desk-egress, TLS to the provider's host, POST /v1/messages. On a key."""

    def __init__(self, key: str | None, egress: str | None, egress_bearer: str | None):
        self.key, self.egress, self.egress_bearer = key, egress, egress_bearer

    def _post(self, body: dict, auth: dict):
        """(the response, its bytes) of one POST with these authorisation headers."""
        data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        ctx = ssl.create_default_context()
        if self.egress:
            host, _, port = self.egress.rpartition(":")
            conn = http.client.HTTPSConnection(host, int(port), timeout=PROVIDER_TIMEOUT_S, context=ctx)
            proxy_auth = base64.b64encode(f"desk-llm-proxy:{self.egress_bearer}".encode()).decode()
            conn.set_tunnel(PROVIDER_HOST, 443, headers={"Proxy-Authorization": f"Basic {proxy_auth}"})
        else:
            conn = http.client.HTTPSConnection(PROVIDER_HOST, 443, timeout=PROVIDER_TIMEOUT_S, context=ctx)
        conn.request("POST", "/v1/messages", body=data, headers={
            "content-type": "application/json", **auth, "anthropic-version": API_VERSION})
        r = conn.getresponse()
        return r, r.read()

    @staticmethod
    def _answer(r, raw: bytes) -> dict:
        if r.status != 200:                     # its limits, its faults, the credit or the key
            H._log(f"desk-llm-proxy: the provider answered {r.status} {error_kind(raw)}")
            raise Refused("provider")
        return json.loads(raw or b"{}")

    def __call__(self, body: dict) -> dict:
        return self._answer(*self._post(body, {"x-api-key": self.key}))


def subscription_body(body: dict, identity: str) -> dict:
    """The same request on the subscription: the Claude Code identity first, as a block of its own, then the pinned
    prompt and its preamble byte for byte as the second; every other field as it was."""
    return {**body, "system": [{"type": "text", "text": identity}, {"type": "text", "text": body["system"]}]}


class SubscriptionProvider(Provider):
    """The same client on the owner's Claude subscription: OpenClaw's token as a Bearer (read again when OpenClaw
    changes it), the oauth beta, the identity block, and the cap every caller of the subscription shares. Before each
    call: none while the cap holds (a 429's back-off, the hard stop, a rejected status; the graph's own share of the
    week is not the desk's to keep), nor before a 429's time is up. After it: the answer's rate-limit headers go to
    the cap, a 429 holds every caller. A hold, a 429 or no token is the provider's refusal: the ask is not served and
    may be asked again; nothing is tried again here."""

    def __init__(self, tokens, cap, identity: str, egress: str | None, egress_bearer: str | None, clock=None):
        super().__init__(None, egress, egress_bearer)
        self.tokens, self.cap, self.identity = tokens, cap, identity
        self.clock = clock or time.time
        self.held_until = 0.0                   # this process's own 429 hold, should the shared state not keep it
        self.waiting, self.unwritable = "", False

    def _refuse(self, why: str):
        if why != self.waiting:                 # said once until it changes: an ask a minute must not fill the log
            self.waiting = why
            H._log(f"desk-llm-proxy: {why}; the question waits")
        raise Refused("provider")

    def hold(self) -> str | None:
        """Why no call may go out now, or None."""
        if self.clock() < self.held_until:
            return "the subscription answered 429"
        held = self.cap.paused(share=False)
        return held[0] if held else None

    def __call__(self, body: dict) -> dict:
        why = self.hold()
        if why:
            self._refuse(f"the subscription's cap holds: {why}")
        token = self.tokens.token()
        if not token:
            self._refuse("no Claude subscription token in OpenClaw's state (profile anthropic:manual)")
        self.waiting = ""
        r, raw = self._post(subscription_body(body, self.identity),
                            {"authorization": f"Bearer {token}", "anthropic-beta": OAUTH_BETA})
        self.account(r.status, getattr(r, "headers", None) or {})
        return self._answer(r, raw)

    def account(self, status: int, headers) -> None:
        """The answer's rate-limit headers to the shared cap, and a 429's hold kept here too. A cap it cannot write
        (its directory another user's) is said; its holds are still read."""
        try:
            if status == 429:
                until = self.cap.record_429(headers).get("backoff_until")
                self.held_until = max(self.held_until, float(until or 0))
            elif status == 200 or headers.get(H_STATUS):
                self.cap.record(headers)
        except OSError as e:
            if not self.unwritable:
                self.unwritable = True
                H._log(f"desk-llm-proxy: the subscription's cap cannot be written ({type(e).__name__}); its holds "
                       "are still read")
            if status == 429:
                self.held_until = max(self.held_until, self.clock() + retry_after(headers))


def retry_after(headers) -> float:
    """A 429's own wait in seconds, else HELD_429_S."""
    try:
        wait = float(headers.get("retry-after") or 0)
    except (TypeError, ValueError):
        wait = 0.0
    return wait if 0 < wait < 7 * 86400 else HELD_429_S


def error_kind(raw: bytes) -> str:
    """The provider's own fixed name for an error (authentication_error, rate_limit_error), never its message."""
    try:
        kind = json.loads(raw)["error"]["type"]
    except (ValueError, KeyError, TypeError):
        return ""
    return kind if isinstance(kind, str) and re.fullmatch(r"[a-z_]{1,40}", kind) else ""


def request_body(system: str, user_text: str, schema: dict | None, max_tokens: int) -> dict:
    """Exactly these fields; nothing a caller supplies goes in but the signed text."""
    body = {"model": MODEL, "max_tokens": max_tokens, "system": system,
            "messages": [{"role": "user", "content": user_text}],
            "thinking": {"type": "disabled"}, "output_config": {"effort": "low"}}
    if schema is not None:
        body["output_config"]["format"] = {"type": "json_schema", "schema": schema}
    return body


def _text(resp: dict) -> str:
    if resp.get("stop_reason") not in ("end_turn", "max_tokens"):
        return ""
    return "".join(b.get("text", "") for b in resp.get("content") or [] if b.get("type") == "text")


class Proxy:
    def __init__(self, circles_dir: str, host: str, provider, state_dir: str, clock=None,
                 ttl_ms: int = 7 * 86400_000):
        self.dir, self.host, self.provider, self.ttl_ms = circles_dir, host, provider, ttl_ms
        self.clock = clock or (lambda: int(time.time() * 1000))
        self.state_dir = state_dir
        os.makedirs(state_dir, exist_ok=True)
        self.floor = self._floor()
        self.prune()
        self.prompts = load_prompts()
        self.priv = compkey.load_or_make(circles_dir, "desk-llm-proxy")
        self.lock = threading.Lock()

    # -- what it reads: the approvers, askers and release chains, from the genesis
    def chains(self):
        try:
            return CH.verify(self.dir, chains=("approvers", "askers", "release"))
        except CH.ChainError as e:
            raise Refused("chains") from e

    def check(self, req) -> tuple[dict, str, str, str, dict]:
        """(the canonical ask, its hash, its name in the served record, the owner's language, who asked), or Refused.
        Structural: unknown fields refuse. Who asked is the proxy's own reading of the proof it verified, never the
        model's."""
        if not isinstance(req, dict) or set(req) != REQUEST_KEYS:
            raise Refused("fields")
        ask, sig = req["text_obj"], req["signature"]
        try:
            h = P.ask_sha256(ask)
        except P.ProtoError as e:
            raise Refused("ask") from e
        if len(ask["text"]) > 1000 or not ask["text"].strip():
            raise Refused("ask")
        if ask["owner_only"]:
            raise Refused("owner_only")
        if P.zone(ask["tz"]) is None:       # its days cannot be worked out: the question waits for the owner, unread
            raise Refused("zone")
        if not isinstance(sig, dict) or sig.get("kind") not in SIG_KEYS or set(sig) != SIG_KEYS[sig["kind"]]:
            raise Refused("signature")
        st = self.chains()
        now = self.clock()
        who = {"asker": None, "cred_sha256": None}          # an owner's preview: nobody asked
        if sig["kind"] == "peer":
            h, name = check_peer_proof(st, sig, ask)
            who["asker"] = sig["asker"]
            signed_at = sig["frame"]["at"] * 60_000             # a frame's time is in whole minutes (§10)
        elif sig["kind"] == "assertion":
            v = F.fold(st)
            a = v.askers.get(sig["asker"])
            if a is None or a.revoked or a.suspended:
                raise Refused("asker")
            if a.creds.get(AS.cred_sha256(sig["cred_pub"])) not in ("pending", "nonce_sent", "confirmed"):
                raise Refused("credential")
            try:
                AS.check(sig["assertion"], ask, sig["cred_pub"], self.host, now, self.ttl_ms)
            except AS.AssertionError_ as e:
                raise Refused("assertion") from e
            who = {"asker": sig["asker"], "cred_sha256": AS.cred_sha256(sig["cred_pub"])}
            signed_at = sig["assertion"]["ts"]
            name = served_name("assertion", who["cred_sha256"], sig["assertion"]["gate_nonce"], signed_at, h)
        else:
            s = sig["signed"]
            try:
                env, leaves = s["env"], s["leaves"]
                P.check_env(env)
            except (P.ProtoError, KeyError, TypeError) as e:
                raise Refused("signature") from e
            if env["op"] != "preview" or not isinstance(leaves, list) or len(leaves) != 1:
                raise Refused("signature")
            item = leaves[0]
            leaf = item.get("leaf") if isinstance(item, dict) else None
            if not isinstance(leaf, dict) or set(leaf) != {"t", "salt", "sha256"} or leaf["t"] != "text" \
                    or leaf["sha256"] != h:
                raise Refused("signature")
            signer = st.approvers.get(env["key"])
            if signer is None or not st.key_valid(env["key"]) or env["heads"]["approvers"] not in \
                    st.positions["approvers"] or not P.verify_leaf(env, leaf, item.get("index"), item.get("path"),
                                                                   s.get("sig", ""), signer.pub):
                raise Refused("signature")
            signed_at = env["ts"]
            name = served_name("preview", env["key"], env["id"], h)
        if not now - self.ttl_ms <= signed_at <= now + AS.MAX_SKEW_MS:      # older than what the record still names
            raise Refused("old")
        if signed_at < self.floor:          # signed before this record began: it may have been served already
            raise Refused("before_start")
        owner_lang = "en"
        for rec in st.records["release"]:
            if rec.op == "owner.name" and isinstance(rec.body.get("lang"), str):
                owner_lang = rec.body["lang"]
        return ask, h, name, owner_lang, who, signed_at

    # -- one parse and two translations per signed ask, kept as hashes only
    def _floor(self) -> int:
        """When this record began: a start that finds no record (llm-proxy/ is not backed up, CIRCLES.md §4) begins
        one now, and nothing signed before it is served, since a record kept before it might have named it."""
        p = os.path.join(self.state_dir, SINCE)
        try:
            with open(p, encoding="utf-8") as f:
                at = json.load(f)["at"]
            if isinstance(at, int) and not isinstance(at, bool):
                return at
        except (OSError, ValueError, KeyError, TypeError):
            pass
        at = self.clock()
        CH.write_atomic(p, json.dumps({"at": at}).encode())
        return at

    def _served(self, name: str) -> str:
        return os.path.join(self.state_dir, f"{name}.json")

    def claim(self, name: str) -> None:
        with self.lock:
            p = self._served(name)
            if os.path.exists(p):
                raise Refused("served")
            CH.write_atomic(p, json.dumps({"at": self.clock()}).encode())

    def unclaim(self, name: str) -> None:
        with self.lock:
            os.unlink(self._served(name))

    def prune(self) -> None:
        cut = self.clock() - self.ttl_ms - AS.MAX_SKEW_MS          # a signature may be that far ahead of this clock
        for n in os.listdir(self.state_dir):
            if n == SINCE:
                continue
            p = os.path.join(self.state_dir, n)
            try:
                with open(p, encoding="utf-8") as f:
                    if json.load(f)["at"] < cut:
                        os.unlink(p)
            except (OSError, ValueError, KeyError):
                continue

    def parse(self, req) -> dict:
        ask, h, name, owner_lang, who, asked_at = self.check(req)
        self.claim(name)
        # the day it was asked, by the time signed with it and the asker's clock: however late it is read (the model was
        # away, a hold was lifted, a restart), "tomorrow" is the day after that one
        today = dt.datetime.fromtimestamp(asked_at / 1000, P.zone(ask["tz"])).date()
        system = self.prompts["parse"] + "\n\n" + preamble(today, ask, owner_lang)
        p = PS.fallback(owner_lang)
        try:
            out = json.loads(_text(self.provider(request_body(system, ask["text"], PS.json_schema(LANGS),
                                                              PARSE_MAX_TOKENS))))
            p = PS.check(out, len(ask["text"]), LANGS)
        except (Refused, *NO_ANSWER) as e:      # unreachable, too slow or busy: nothing was served. First, since a
            self.unclaim(name)                  # certificate that does not verify is an OSError and a ValueError
            raise Refused("provider") from e
        except (ValueError, PS.SchemaError, TypeError, AttributeError):
            pass                                # it answered, and not with a parse: that is this ask's one answer
        translations = []
        if ask["lang"] != owner_lang:
            for which in ("translate_a", "translate_b"):
                sysp = self.prompts[which] + "\n\n" + preamble(today, ask, owner_lang, target=owner_lang)
                try:
                    t = _text(self.provider(request_body(sysp, ask["text"], None, TRANSLATE_MAX_TOKENS)))
                except (Refused, ValueError, *NO_ANSWER):
                    t = ""
                if t:
                    translations.append({"lang": owner_lang, "text": t[:4000]})
        # who asked, in what language and zone (§12, option B): the asker page checks them against its own ask. And the
        # time signed with the ask, whose day the parse's days are counted from
        obj = {"v": 1, "k": "parse", "ask_sha256": h, "asker": who["asker"], "cred_sha256": who["cred_sha256"],
               "ask_lang": ask["lang"], "ask_tz": ask["tz"], "asked_at": asked_at, "parse": p, "translations": translations,
               "model": MODEL, "at": self.clock()}
        return compkey.sign_obj(self.priv, "desk-llm-proxy", "parse", obj)


def router(proxy: Proxy) -> H.Router:
    r = H.Router()

    def parse(req):
        try:
            return 200, proxy.parse(req["body"])
        except Refused as e:
            raise H.HttpError({"served": 409, "provider": 503}.get(e.code, 403), e.code) from e
    r.add("POST", "/v1/parse", parse)
    return r


SETTINGS = {
    "env": {
        "CIRCLES_DIR": {"required": False, "default": "/circles", "about": "the circles directory (read-only)"},
        "DESK_LLM_API_KEY": {"required": False, "default": None,
                             "about": "a model provider's key of its own: when set, used instead of the subscription"},
        "AI_PROVIDER": {"required": False, "default": "",
                        "about": "the installation's AI provider: claude-subscription reads on the owner's subscription"},
        "GRAPH_LLM_PROVIDER": {"required": False, "default": "",
                               "about": "the graph's model: claude-subscription (an installation before AI_PROVIDER)"},
        "OPENCLAW_DB": {"required": False, "default": "/oc-state/openclaw.sqlite",
                        "about": "OpenClaw's state (read-only), where the subscription's token is"},
        "SUBSCRIPTION_CAP_STATE": {"required": False, "default": "/subcap/state.json",
                                   "about": "the cap every caller of the subscription shares"},
        "SUBSCRIPTION_HARD_STOP": {"required": False, "default": "0.95",
                                   "about": "the share of the subscription's week at which nothing more is sent"},
        "DESK_EGRESS": {"required": False, "default": None,
                        "about": "desk-egress (host:port), its only way out; unset: straight to the provider"},
        "ASKER_HOST": {"required": False, "default": "", "about": "the asker host (the passkeys' RP ID)"},
        "PROXY_STATE": {"required": False, "default": "/state", "about": "its served record (llm-proxy/)"},
        "ASK_TTL_DAYS": {"required": False, "default": "7", "about": "how long an ask lives: the record's pruning"},
        "PROXY_LISTEN": {"required": True, "default": None, "about": "its listener, on `desk-llm` (host:port)"},
    },
    "files": {
        "llm_bearer": {"under": "CIRCLES_DIR", "path": "keys/desk-llm-desk-llm-proxy/bearer", "when": "PROXY_LISTEN",
                       "about": "what desk-llm presents"},
        "egress_bearer": {"under": "CIRCLES_DIR", "path": "keys/desk-llm-proxy-desk-egress/bearer",
                          "when": "DESK_EGRESS", "about": "what it presents to desk-egress"},
    },
}


def model_access(key: str | None, ai_provider: str | None, graph_provider: str | None) -> str:
    """What reads the questions: 'key' when DESK_LLM_API_KEY is set (the owner's override), else 'subscription' when
    the installation runs on the owner's Claude subscription, by the settings ./install writes for it (AI_PROVIDER;
    GRAPH_LLM_PROVIDER, which every other caller of the subscription keys on, in an installation from before
    AI_PROVIDER). Neither: nothing starts, and it says what would do."""
    if key:
        return "key"
    if SUBSCRIPTION in ((ai_provider or "").strip().lower(), (graph_provider or "").strip().lower()):
        return "subscription"
    raise SystemExit("desk-llm-proxy: nothing to read questions with: this installation does not run on a Claude "
                     "subscription (AI_PROVIDER) and DESK_LLM_API_KEY is not set (./install secret DESK_LLM_API_KEY)")


def subscription_code():
    """(claude_subscription, subscription_cap), loaded by their paths (SUBSCRIPTION_CODE): their directories are not
    put on sys.path, where the meetings server's other modules (its llm.py) would shadow this image's."""
    import importlib.util
    mods = []
    for name, path in SUBSCRIPTION_CODE.items():
        spec = importlib.util.spec_from_file_location(f"desk_{name}", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mods.append(mod)
    return tuple(mods)


def check_subscription_code(sub) -> None:
    """What the mounted module adds to a request is what this image pinned, or nothing starts."""
    if hashlib.sha256(sub.IDENTITY.encode()).hexdigest() != IDENTITY_SHA256 or sub.OAUTH_BETA != OAUTH_BETA:
        raise SystemExit("the subscription's identity or beta is not the pinned one (llmproxy.IDENTITY_SHA256, "
                         "OAUTH_BETA)")


def subscription_provider(s, egress: str | None, egress_bearer: str | None) -> SubscriptionProvider:
    sub, capmod = subscription_code()
    check_subscription_code(sub)
    cfg = capmod.Config({"SUBSCRIPTION_CAP_STATE": s("SUBSCRIPTION_CAP_STATE"),
                         "SUBSCRIPTION_HARD_STOP": s("SUBSCRIPTION_HARD_STOP")})
    cap = capmod.Cap(cfg, log=lambda m: H._log(f"desk-llm-proxy: {m}"))
    return SubscriptionProvider(sub.TokenStore(s("OPENCLAW_DB")), cap, sub.IDENTITY, egress, egress_bearer)


def check() -> int:
    """`--check`: the listener answers, or 1. Starts no server and reads no key."""
    return H.check_listener(*H.own_listen(SETTINGS, "PROXY_LISTEN"))


def main() -> None:
    host, port = H.own_listen(SETTINGS, "PROXY_LISTEN")
    s = lambda n: H.setting(SETTINGS, n)               # noqa: E731
    egress = s("DESK_EGRESS")
    eb = H.read_bearer(H.setting_file(SETTINGS, "egress_bearer")) if egress else None
    if model_access(s("DESK_LLM_API_KEY"), s("AI_PROVIDER"), s("GRAPH_LLM_PROVIDER")) == "key":
        provider, on = Provider(s("DESK_LLM_API_KEY"), egress, eb), "DESK_LLM_API_KEY"
    else:
        provider, on = subscription_provider(s, egress, eb), "the owner's Claude subscription"
    H._log(f"desk-llm-proxy: questions are read on {on}")
    proxy = Proxy(s("CIRCLES_DIR"), s("ASKER_HOST"), provider, s("PROXY_STATE"),
                  ttl_ms=int(s("ASK_TTL_DAYS")) * 86400_000)
    H.serve(router(proxy), host, port, H.read_bearer(H.setting_file(SETTINGS, "llm_bearer")), "desk-llm-proxy")
    H._log("desk-llm-proxy: listening")
    while True:
        time.sleep(3600)
        proxy.prune()


if __name__ == "__main__":
    sys.exit(check() if sys.argv[1:] == ["--check"] else main())
