# SPDX-License-Identifier: AGPL-3.0-only
"""desk-llm-proxy (docs/CIRCLES.md §4, §6.3, §16.2): the only holder of the front desk's model key.

Its key is the owner's Claude subscription when the installation runs on it (AI_PROVIDER or GRAPH_LLM_PROVIDER is
claude-subscription, the setting every other Claude caller of the stack keys on): the token OpenClaw keeps, read
read-only from its state and again whenever it changes (suslik/meetings/server/app/claude_subscription.py), under the
cap every caller of the subscription shares (graphiti-feeder/subscription_cap.py). DESK_LLM_API_KEY, when set, is its
fallback: the same request goes to the key whenever the subscription refuses it (its cap holds, a 429, a rejected
status, no token), once (Providers); on an installation not on the subscription, the key alone. No other desk
container gets either.

It accepts only desk-llm's bearer and builds every provider request itself:
  - one of four system prompts pinned by hash in the image (frontdesk/prompts/: the parse, two independent
    translations, and the draft), followed by a fixed-format preamble it writes from its own clock, the signed ask's
    `tz` and `lang`, and the owner's language from a signed `owner.name` record in log/release/. On the subscription
    the Claude Code identity goes before it as a block of its own, as the subscription requires, pinned by hash too
    (IDENTITY_SHA256);
  - for a draft, after the preamble, a facts block it writes itself in a fixed form (fact_line) from rows desk-core
    hands it, each of which it checks again as the senders do (sender._rows: signed by the day signer or desk-export
    under the key the approver chain enrolled, for the person the askers chain binds the verified asker to, fresh
    against the newest head of days-head/ and release-head/ it has seen, within the precision, contours and receivers
    of that person's policy recomputed from log/release/; a day row inside the person's fresh day manifest, a trip
    listed in it). A row that fails is dropped and counted, never read. A day row's clock times never go in. So the
    writer holds nothing the senders would not let reach that person; desk-core can narrow the rows, never widen them;
  - exactly one user message, byte-equal to a text that carries a valid asker assertion (checked against log/askers/)
    or an owner `preview` signature (checked against log/approvers/); a draft only for an asker's text, never a
    preview's;
  - the pinned model for the parse and translations, and the owner's DRAFT_MODEL (a Claude model's name) for drafts;
    fixed limits, thinking off as each model takes it (THINKING_OFF), a structured output for the parse and the
    draft; no tools, no files, no betas but
    the subscription's own oauth one (OAUTH_BETA), which only lets its token in.
It refuses `owner_only` asks and serves at most one parse and two translations per signed ask, whatever its text: two
people may ask the same question, and one person twice. Drafts: one per signed ask and set of facts, and at most
DRAFTS_PER_ASK per signed ask. The record on disk holds one hash per signed ask (served_name), and for drafts one per
ask and facts and a count per ask, also under hashes; each is pruned once its signature is too old to be taken; an
ask the provider gave no answer to was not served, and may be asked again. So is one the subscription's cap held back
(its 429 back-off, its hard stop, a rejected status): it is not sent, never tried again in a loop, unless the
fallback key answers it then and there, once. A draft sent and not answered in time counts against its ask's
DRAFTS_PER_ASK (the model may have written it). The same ask and facts again within DRAFT_KEEP_MS get the draft
already signed for them, kept in memory only, never on disk. It schema-checks the parse and signs it bound to the
ask's hash and to who asked. It checks the draft (draft_schema.check: the text
and its preview in canonical form, so no link, contact URI, control or hidden character; at most 1200 characters;
only references to facts it gave; "not shared" only where the policy really does not share) and signs it as kind
`draft`, bound to the ask's hash, the asker and the facts' hash; a draft that fails is signed with no text. A draft is
a suggestion: nothing leaves unless the owner signs its exact text as his own words. The record is not backed up: when
the proxy starts with none (first start, or after a restore), it refuses every ask signed before that start, so a
replay a fresh record could not see is refused all the same. Its only way out is desk-egress, to the provider's host.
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
import draft_schema as DS
import fdhttp as H
import parse_schema as PS
import proto as P
import render as R
import sender as SND

HERE = os.path.dirname(os.path.abspath(__file__))
PROMPTS = {"parse": "c937ef68de4c3ee588372abe3679bc8f8bd9e2f375ef7dd0b8888b8223a1fd9d",
           "translate_a": "95c92e1e26a90ab554605ad1a47fee370e62840a02f4ceeed00d7daa55919da2",
           "translate_b": "21043d333d4fd50702d4e992f943a9d520b6cc96147c10baed4aeb1c7033047f",
           "draft": "45d59c7ef46fb5f140acd41cd49852a1c7c70c7699403ef651ac0ca1437bf120",
           "respell": "1edf22b6951bf141f30ab1c163c34edad45674aea6edf874d687e8db192b35ae"}
MODEL = "claude-haiku-5-5"                 # small and fast; thinking off (docs/CIRCLES.md D9)
# what writes the drafts: the owner's setting (DRAFT_MODEL), this when unset; the questions keep MODEL
DRAFT_MODEL = "claude-sonnet-5-5"
# how each model is told not to think. Claude Sonnet 5.5 answers {"type": "disabled"} with a 400: its own off switch is
# "between_tools", alone (any other thinking field beside it is a 400 too). Claude Haiku 5.5 takes "disabled". Any other
# model gets no thinking field at all: Claude Opus 5.5 and Fable refuse "disabled" at every effort, and a model this
# table does not know must not be sent one it may refuse. Both off switches hold only at effort high or below
THINKING_OFF = {"claude-sonnet-5-5": {"type": "between_tools"}, "claude-haiku-5-5": {"type": "disabled"}}
EFFORT = "low"
MODEL_NAME = re.compile(r"^claude-[a-z0-9][a-z0-9.-]{0,62}$")
PROVIDER_HOST = "api.anthropic.com"
API_VERSION = "2023-06-01"
PARSE_MAX_TOKENS, TRANSLATE_MAX_TOKENS = 1024, 2048
DRAFT_MAX_TOKENS = 700
LANGS = ("en", "ru")
REQUEST_KEYS = {"text_obj", "signature"}
# a draft's request: the signed ask, the rows desk-core read for it from the release store, each checked here, and
# this proxy's own signed reading of the ask where an automatic circle may answer it (else null)
DRAFT_KEYS = REQUEST_KEYS | {"rows", "manifest", "hisdays", "parse"}
DRAFTS_PER_ASK = 3                         # a new draft only for new facts, and at most this many per signed ask
DRAFT_KEEP_MS = 15 * 60_000                # a signed draft is given again for the same ask and facts, in memory only
DRAFTS_KEPT = 256
MAX_FACTS = dict(day=14, trip=4, quote=20, part=120)       # by row kind, in the order the writer reads them
QUOTE_CHARS = 500
MAX_ROWS_IN = 200
READ_CHAINS = ("approvers", "askers", "release")       # what it mounts and verifies: never `changes`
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


class Unavailable(Refused):
    """The subscription refusing a request it did not read: its cap holds (a 429's back-off, the hard stop, a
    rejected status), it answered 429 or with a rejected status, or there is no token. The provider's refusal like any
    other, and the one a fallback key is asked after (Providers)."""

    def __init__(self):
        super().__init__("provider")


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
# a draft's one call: longer, and still within desk-core's wait for it (core.DRAFT_WAIT_S)
DRAFT_TIMEOUT_S = 50


class Provider:
    """The one HTTPS client: CONNECT through desk-egress, TLS to the provider's host, POST /v1/messages. On a key."""

    def __init__(self, key: str | None, egress: str | None, egress_bearer: str | None):
        self.key, self.egress, self.egress_bearer = key, egress, egress_bearer

    def _post(self, body: dict, auth: dict, timeout: float = PROVIDER_TIMEOUT_S):
        """(the response, its bytes) of one POST with these authorisation headers."""
        data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        ctx = ssl.create_default_context()
        if self.egress:
            host, _, port = self.egress.rpartition(":")
            conn = http.client.HTTPSConnection(host, int(port), timeout=timeout, context=ctx)
            proxy_auth = base64.b64encode(f"desk-llm-proxy:{self.egress_bearer}".encode()).decode()
            conn.set_tunnel(PROVIDER_HOST, 443, headers={"Proxy-Authorization": f"Basic {proxy_auth}"})
        else:
            conn = http.client.HTTPSConnection(PROVIDER_HOST, 443, timeout=timeout, context=ctx)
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

    def __call__(self, body: dict, timeout: float = PROVIDER_TIMEOUT_S) -> dict:
        return self._answer(*self._post(body, {"x-api-key": self.key}, timeout))


def subscription_body(body: dict, identity: str) -> dict:
    """The same request on the subscription: the Claude Code identity first, as a block of its own, then the pinned
    prompt and its preamble byte for byte as the second; every other field as it was."""
    return {**body, "system": [{"type": "text", "text": identity}, {"type": "text", "text": body["system"]}]}


class SubscriptionProvider(Provider):
    """The same client on the owner's Claude subscription: OpenClaw's token as a Bearer (read again when OpenClaw
    changes it), the oauth beta, the identity block, and the cap every caller of the subscription shares. Before each
    call: none while the cap holds (a 429's back-off, the hard stop, a rejected status; the graph's own share of the
    week is not the desk's to keep), nor before a 429's time is up. After it: the answer's rate-limit headers go to
    the cap, a 429 holds every caller. A hold, a 429, a rejected status or no token is the provider's refusal
    (Unavailable): the ask is not served and may be asked again, unless DESK_LLM_API_KEY, its fallback, answers this
    same request (Providers); nothing is tried again here."""

    def __init__(self, tokens, cap, identity: str, egress: str | None, egress_bearer: str | None, clock=None):
        super().__init__(None, egress, egress_bearer)
        self.tokens, self.cap, self.identity = tokens, cap, identity
        self.clock = clock or time.time
        self.held_until = 0.0                   # this process's own 429 hold, should the shared state not keep it
        self.waiting, self.unwritable = "", False
        self.then = "the question waits"        # what happens next: Providers names the fallback here

    def _refuse(self, why: str):
        if why != self.waiting:                 # said once until it changes: an ask a minute must not fill the log
            self.waiting = why
            H._log(f"desk-llm-proxy: {why}; {self.then}")
        raise Unavailable()

    def hold(self) -> str | None:
        """Why no call may go out now, or None."""
        if self.clock() < self.held_until:
            return "the subscription answered 429"
        held = self.cap.paused(share=False)
        return held[0] if held else None

    def __call__(self, body: dict, timeout: float = PROVIDER_TIMEOUT_S) -> dict:
        why = self.hold()
        if why:
            self._refuse(f"the subscription's cap holds: {why}")
        token = self.tokens.token()
        if not token:
            self._refuse("no Claude subscription token in OpenClaw's state (profile anthropic:manual)")
        self.waiting = ""
        r, raw = self._post(subscription_body(body, self.identity),
                            {"authorization": f"Bearer {token}", "anthropic-beta": OAUTH_BETA}, timeout)
        headers = getattr(r, "headers", None) or {}
        self.account(r.status, headers)
        if r.status == 429 or (r.status != 200 and limited(headers.get(H_STATUS))):
            H._log(f"desk-llm-proxy: the subscription answered {r.status} {error_kind(raw)}; {self.then}")
            raise Unavailable()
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


class Providers:
    """What reads the questions, in order, each (its name, the provider): the owner's subscription, then
    DESK_LLM_API_KEY when both are set. The next is asked for the same request only when the one before refused it as
    the subscription refuses what it did not read (Unavailable: its cap holds, a 429, a rejected status, no token), and
    each at most once: the first answer is the one served. Any other refusal (an authentication error, a fault, a
    timeout, a connection that failed) is the answer, never a switch: the request may have been read, or the key would
    fail the same way. The last one's refusal is the provider's: nothing is served, and nothing is tried again. Each
    answer is said with the name of who gave it, never a key or a token."""

    def __init__(self, chain: list):
        self.chain = list(chain)
        for (_, p), (after, _) in zip(self.chain, self.chain[1:]):
            if isinstance(p, SubscriptionProvider):
                p.then = f"{after} is asked instead"

    def __call__(self, body: dict, timeout: float = PROVIDER_TIMEOUT_S) -> dict:
        for name, p in self.chain:
            try:
                answer = p(body, timeout=timeout)
            except Unavailable:
                continue
            H._log(f"desk-llm-proxy: {body.get('model')} answered on {name}")
            return answer
        raise Refused("provider")               # each refused: not served, and not asked again


def limited(status) -> bool:
    """subscription_cap.is_rejected: a unified status that refuses calls now (`rejected`, or another limited one)."""
    s = str(status or "").strip().lower()
    return s not in ("", "allowed", "allowed_warning") and (s.startswith("rejected") or "limit" in s)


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


def request_body(system: str, user_text: str, schema: dict | None, max_tokens: int, model: str = MODEL) -> dict:
    """Exactly these fields; nothing a caller supplies goes in but the signed text."""
    body = {"model": model, "max_tokens": max_tokens, "system": system,
            "messages": [{"role": "user", "content": user_text}]}
    if model in THINKING_OFF:
        body["thinking"] = dict(THINKING_OFF[model])
    body["output_config"] = {"effort": EFFORT}
    if schema is not None:
        body["output_config"]["format"] = {"type": "json_schema", "schema": schema}
    return body


def _text(resp: dict) -> str:
    if resp.get("stop_reason") not in ("end_turn", "max_tokens"):
        return ""
    return "".join(b.get("text", "") for b in resp.get("content") or [] if b.get("type") == "text")


class Proxy:
    def __init__(self, circles_dir: str, host: str, provider, state_dir: str, clock=None,
                 ttl_ms: int = 7 * 86400_000, draft_model: str = DRAFT_MODEL):
        self.dir, self.host, self.provider, self.ttl_ms = circles_dir, host, provider, ttl_ms
        if not MODEL_NAME.match(draft_model or ""):
            raise SystemExit("desk-llm-proxy: DRAFT_MODEL is not a Claude model's name")
        self.draft_model = draft_model
        self.heads = {}                     # the newest signed head seen of each release signer, while it runs
        self.drafted, self.drafting = {}, set()     # served name -> (when, the signed draft); those being written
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

    def check(self, req) -> tuple[dict, str, str, str, dict, int]:
        """(the canonical ask, its hash, its name in the served record, the owner's language, who asked, when it was
        signed), or Refused. Structural: unknown fields refuse. Who asked is the proxy's own reading of the proof it
        verified, never the model's."""
        return self.check_against(req, self.chains())

    def check_against(self, req, st: CH.State) -> tuple[dict, str, str, str, dict, int]:
        """check, against the chains as the caller verified them for this one request."""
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

    # -- the drafter: one written reply per signed ask and set of facts, at most DRAFTS_PER_ASK
    def draft(self, req) -> dict:
        """A reply for the owner to read, written from only the rows the release signers signed for this asker's
        person, each checked again here as the senders check it. desk-core gives the rows; it cannot widen them."""
        if not isinstance(req, dict) or set(req) != DRAFT_KEYS:
            raise Refused("fields")
        st = self.chains()
        ask, h, name, owner_lang, who, asked_at = self.check_against({k: req[k] for k in REQUEST_KEYS}, st)
        if who["asker"] is None:            # an owner's preview: there is nobody to write to
            raise Refused("asker")
        rel = SND.release_state(st)
        a = rel.askers.get(who["asker"])
        if a is None or a["revoked"]:
            raise Refused("asker")
        person = a["person"]                # from the asker the proxy verified, never from desk-core
        # this person's own (a widening for one other ask is not this one's); where one of their circles answers the
        # ask by itself, that circle's own policy alone, the one the senders check an automatic answer against
        policy = SND.draft_policy(rel, person, self.reading(req["parse"], rel, h, who))
        facts, refs, kept, his, dropped = self.facts(req, rel, person, policy, h, asked_at)
        unticked = DS.not_ticked(policy)
        ctx = DS.context_sha256(kept, his, unticked)
        one = served_name("draft", name, ctx)
        again = self.claim_draft(name, one)
        if again is not None:               # desk-core lost the answer (it restarted, or its wait ran out): the same
            return again
        try:
            return self._write_draft(ask, h, name, one, ctx, owner_lang, who, asked_at, facts, refs, unticked, dropped)
        finally:
            with self.lock:
                self.drafting.discard(one)

    @staticmethod
    def reading(signed, rel, h: str, who: dict) -> dict | None:
        """The parse desk-core names for a draft (`parse`): null, or one this proxy signed for this very ask and
        asker, whose intents pick the automatic circle (sender.draft_policy). It can only narrow what the draft is
        written from (one circle's own policy, never more than the union), and anything else is refused (`parse`)."""
        if signed is None:
            return None
        try:
            o = SND._signed(signed, "parse", rel, "desk-llm-proxy")
            SND._need(o.get("k") == "parse" and o.get("ask_sha256") == h and o.get("asker") == who["asker"], "parse")
            return SND.check_parse(o.get("parse"))
        except (SND.Refusal, ValueError, KeyError, TypeError, AttributeError) as e:
            raise Refused("parse") from e

    def _write_draft(self, ask, h, name, one, ctx, owner_lang, who, asked_at, facts, refs, unticked, dropped) -> dict:
        today = dt.datetime.fromtimestamp(asked_at // 1000, P.zone(ask["tz"])).date()     # the day it was asked
        reply_lang = ask["lang"] if ask["lang"] in LANGS else owner_lang
        system = "\n\n".join((self.prompts["draft"], preamble(today, ask, owner_lang) +
                               f"\nReply language: {reply_lang}", facts_block(facts, unticked)))
        res = {"kind": None, "why": "model", "text": None, "preview": None, "used": [], "missing": []}
        try:
            until = time.monotonic() + DRAFT_TIMEOUT_S
            out = json.loads(_text(self.provider(request_body(system, ask["text"], DS.json_schema(), DRAFT_MAX_TOKENS,
                                                              self.draft_model), timeout=DRAFT_TIMEOUT_S)))
            # a nickname copied from a fact in another language (told not to, the model still does): the reply is
            # respelled once, in the same time, and checked as any other
            for field, lang in (("text", reply_lang), ("preview", owner_lang)):
                if words := DS.other_letters(out, field, owner_lang, reply_lang):
                    out[field] = _text(self.provider(
                        request_body(f"{self.prompts['respell']}\nTarget language: {lang}\nListed words: {', '.join(words)}",
                                     out[field], None, DRAFT_MAX_TOKENS, self.draft_model),
                        timeout=max(1, until - time.monotonic())))
            res = {**DS.check(out, refs, owner_lang, reply_lang, unticked), "why": None}
        except TimeoutError as e:           # sent, and too slow: it may have been written, so the try counts
            self.unclaim_draft(name, one, spent=True)
            raise Refused("provider") from e
        except (*NO_ANSWER, Refused) as e:  # not reached or held: no draft was written, and none counted
            self.unclaim_draft(name, one)
            raise Refused("provider") from e
        except DS.Unsafe:                   # a link, a hidden character, too long, a fact it was not given
            res["why"] = "unsafe_text"
        except (ValueError, DS.SchemaError, TypeError, AttributeError):
            pass                            # it answered, and not with a draft: that draft is spent
        obj = {"v": 1, "k": "draft", "ask_sha256": h, "asker": who["asker"], "context_sha256": ctx, "dropped": dropped,
               **res, "lang": reply_lang, "model": self.draft_model, "at": self.clock()}
        signed = compkey.sign_obj(self.priv, "desk-llm-proxy", "draft", obj)
        with self.lock:
            now = self.clock()
            self.drafted = {k: v for k, v in self.drafted.items() if now - v[0] < DRAFT_KEEP_MS}
            while len(self.drafted) >= DRAFTS_KEPT:
                del self.drafted[min(self.drafted, key=lambda k: self.drafted[k][0])]
            self.drafted[one] = (now, signed)
        return signed

    def claim_draft(self, name: str, one: str) -> dict | None:
        """This ask with these facts once, and the ask at most DRAFTS_PER_ASK times: its count is kept under a name
        of its own, a hash too, beside the parse's. The same ask and facts again: the draft signed for them in the
        last DRAFT_KEEP_MS (kept in memory, never on disk), "busy" while it is being written, else "served"."""
        with self.lock:
            if one in self.drafting:
                raise Refused("busy")
            kept = self.drafted.get(one)
            if kept is not None and self.clock() - kept[0] < DRAFT_KEEP_MS:
                return kept[1]
            if os.path.exists(self._served(one)):
                raise Refused("served")
            count = self._served(served_name("drafts", name))
            n = _count(count)
            if n >= DRAFTS_PER_ASK:
                raise Refused("drafts")
            CH.write_atomic(count, json.dumps({"at": self.clock(), "n": n + 1}).encode())
            CH.write_atomic(self._served(one), json.dumps({"at": self.clock()}).encode())
            self.drafting.add(one)
        return None

    def unclaim_draft(self, name: str, one: str, spent: bool = False) -> None:
        """These facts may be drafted again; the try is given back to the ask unless it was `spent` (sent, and no
        answer in time: the model may have written it, and a slow model must not cost a call a try for ever)."""
        with self.lock:
            os.unlink(self._served(one))
            if spent:
                return
            count = self._served(served_name("drafts", name))
            CH.write_atomic(count, json.dumps({"at": self.clock(), "n": max(0, _count(count) - 1)}).encode())

    def signed_heads(self, rel) -> dict:
        """{signer: obj} of the newest head each release signer published (days-head/, release-head/), verified under
        its enrolled key. The newest seen is kept while the proxy runs, so a head put back to an older one never lets
        older rows in."""
        comps = rel.chains.components

        def good(doc, signer) -> bool:
            return isinstance(doc, dict) and set(doc) == {"obj", "sig", "by"} and doc["by"] == signer and \
                isinstance(doc["obj"], dict) and isinstance(doc["obj"].get("export_seq"), int) and \
                not isinstance(doc["obj"]["export_seq"], bool) and isinstance(comps.get(signer), str) and \
                isinstance(doc["sig"], str) and P.component_verify(comps[signer], signer, "head", doc["obj"], doc["sig"])
        self.heads = {s: d for s, d in self.heads.items() if good(d, s)}      # a rotated key drops what it signed
        for signer, sub in (("day-signer", "days-head"), ("desk-export", "release-head")):
            d = os.path.join(self.dir, sub)
            try:
                names = sorted(n for n in os.listdir(d) if not n.startswith("."))
            except OSError:
                names = []
            for n in names:
                try:
                    with open(os.path.join(d, n), "rb") as f:
                        raw = f.read(1 << 20)
                    doc = P.dcbor_decode(raw) if n.endswith(".cbor") else json.loads(raw)
                except (OSError, ValueError):
                    continue
                if good(doc, signer) and (signer not in self.heads or
                                          doc["obj"]["export_seq"] > self.heads[signer]["obj"]["export_seq"]):
                    self.heads[signer] = doc
        return {s: d["obj"] for s, d in self.heads.items()}

    def facts(self, req, rel, person: str, policy: dict, ask_hash: str, asked_at: int):
        """(the facts, their references, the row objects kept, the his-days statement or None, how many were
        dropped). Every row goes through the senders' own check (sender._rows): its signer, this person, fresh
        against the newest head, within the policy's precision, contours and receivers. A day row also within the
        person's fresh day manifest, a trip row listed in it. Anything else, and anything past MAX_FACTS, is dropped
        and counted."""
        rows, manifest_in, his_in = req["rows"], req["manifest"], req["hisdays"]
        if not isinstance(rows, list) or len(rows) > MAX_ROWS_IN:
            raise Refused("rows")
        heads, now = self.signed_heads(rel), self.clock()
        days_head, export_head = heads.get("day-signer"), heads.get("desk-export")
        manifest = None
        if manifest_in is not None and days_head is not None:
            try:
                manifest = SND._day_manifest({"manifest": manifest_in}, rel, person, days_head, now, READ_CHAINS)
            except (SND.Refusal, ValueError, KeyError, TypeError, AttributeError):
                manifest = None
        dropped = int(manifest_in is not None and manifest is None)
        # the manifest's `from` is the owner's today: a found trip's lead check counts from it (sender._rows)
        told = {"trips": [], "from": manifest["from"]} if manifest is not None else {"trips": []}
        kept, ids = [], set()
        for s in rows:
            try:
                SND._need(isinstance(s, dict) and {"day-signer": days_head, "desk-export": export_head}.get(
                    s.get("by")) is not None, "no_head")
                # a part row by its own check (the facts a policy.set3 ticks), any other as the senders do
                obj = SND.check_draft_row(s, person, policy, rel, days_head, export_head, now, READ_CHAINS,
                                          manifest=told)
                if obj["k"] == "day":
                    SND._need(manifest is not None and SND.in_manifest(manifest, obj["date"], now), "outside_manifest")
                elif obj["k"] == "trip":
                    SND._need(manifest is not None and obj["id"] in (manifest.get("trips") or []), "outside_manifest")
                else:
                    SND._need(len(obj["text"]) <= QUOTE_CHARS, "too_long")
                SND._need(obj["id"] not in ids and sum(o["k"] == obj["k"] for o in kept) < MAX_FACTS[obj["k"]],
                          "too_many")
            except (SND.Refusal, ValueError, KeyError, TypeError, AttributeError):
                dropped += 1
                continue
            ids.add(obj["id"])
            kept.append(obj)
        his = None
        if his_in is not None:
            try:
                o = SND._signed(his_in, "hisdays", rel, "day-signer")
                SND._need(days_head is not None and o.get("k") == "hisdays" and o.get("person") == person
                          and o.get("ask_sha256") == ask_hash and isinstance(o.get("parts"), list), "wrong_statement")
                SND._fresh(o, rel, days_head, now, READ_CHAINS)
                his = o
            except (SND.Refusal, ValueError, KeyError, TypeError, AttributeError):
                dropped += 1
        facts, refs = [], {}
        year_ago = (dt.datetime.fromtimestamp(asked_at // 1000, dt.UTC).date() - dt.timedelta(days=365)).isoformat()
        order = {k: i for i, k in enumerate(MAX_FACTS)}          # days, trips, quotes, then his part rows
        n = dict.fromkeys(order, 0)
        place = {o["id"]: i for i, o in enumerate(kept)}         # his part rows as desk-core gave them: best first
        for o in sorted(kept, key=lambda o: (order[o["k"]], o.get("date") or o.get("from") or "",
                                             place[o["id"]] if o["k"] == "part" else 0, o["id"])):
            n[o["k"]] += 1
            ref = f"{o['k'][0]}{n[o['k']]}"
            refs[ref] = o["id"]
            facts.append(f"[{ref}] {fact_line(o, year_ago)}")
        for e in (his or {}).get("parts") or []:
            if isinstance(e, dict) and e.get("reason") is None and e.get("dates") and isinstance(e.get("n"), int):
                facts.append(f"Part {e['n'] + 1} of the question is about the owner's days "
                             f"{', '.join(_day_name(d) for d in e['dates'])}")
        return facts, refs, kept, his, dropped


def _count(path: str) -> int:
    try:
        with open(path, encoding="utf-8") as f:
            n = json.load(f)["n"]
        return n if isinstance(n, int) and not isinstance(n, bool) else DRAFTS_PER_ASK
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, KeyError, TypeError):
        return DRAFTS_PER_ASK               # a count it cannot read allows nothing more


def _day_name(d: str) -> str:
    """2027-01-19 as "Tue 2027-01-19" (the weekday in English, from the stdlib: this process never sets a locale)."""
    return f"{calendar.day_abbr[dt.date.fromisoformat(d).weekday()]} {d}"


DAY_STATE = {"free": "free", "busy": "busy", "travel": "away, travelling"}


def fact_line(o: dict, year_ago: str = "") -> str:
    """One row as one line, in a fixed form and in English, from its fields alone. A day row's clock times (`times`,
    `local`) never go in: with the asker's own clock they would tell his time zone, which only the day signer knows."""
    if o["k"] == "day":
        segs = o.get("segs")
        if isinstance(segs, dict) and all(segs.get(s) in DAY_STATE for s in R.SEGMENTS):
            told = ", ".join(f"{s} {DAY_STATE[segs[s]]}" for s in R.SEGMENTS)
        else:
            told = f"the whole day {DAY_STATE.get(o.get('state'), 'busy')}"
        place = o.get("place")
        where = f"; in the country {place['country']}" if isinstance(place, dict) and \
            isinstance(place.get("country"), str) else ""
        return f"Day {_day_name(o['date'])}, in the owner's own time: {told}{where}"
    if o["k"] == "trip":
        where = o.get("city") if o.get("precision") == "city" and isinstance(o.get("city"), str) else o.get("country")
        return f"Away {_day_name(o['from'])} to {_day_name(o['to'])}: in {where}"
    if o["k"] == "part":                 # not for quoting: what the owner may be asked to approve in a reply
        when = [f"known since {o['since']}"] if o.get("since") else []
        when += ["over a year ago"] if when and o["since"] < year_ago else []
        when += [f"ended {o['ended']}"] if o.get("ended") else []
        return (f"A fact about the owner, to use in your own words, never quoted{' (' + ', '.join(when) + ')' if when else ''}"
                f': "{o["text"]}"')
    said = "The owner's own words" if o.get("kind") == "statement" else "A fact the owner marked may be quoted"
    return f'{said}: "{o["text"]}"'


def facts_block(facts: list, unticked: list) -> str:
    lines = ["Facts about the owner (all you know):", *(facts or ["(none)"])]
    if unticked:
        lines.append(f"Not shared with this person: {', '.join(unticked)}")
    return "\n".join(lines)


def router(proxy: Proxy) -> H.Router:
    r = H.Router()

    def parse(req):
        try:
            return 200, proxy.parse(req["body"])
        except Refused as e:
            raise H.HttpError({"served": 409, "provider": 503}.get(e.code, 403), e.code) from e

    def draft(req):
        try:
            return 200, proxy.draft(req["body"])
        except Refused as e:
            raise H.HttpError({"served": 409, "drafts": 409, "provider": 503, "busy": 503}.get(e.code, 403),
                              e.code) from e
    r.add("POST", "/v1/parse", parse)
    r.add("POST", "/v1/draft", draft)
    return r


SETTINGS = {
    "env": {
        "CIRCLES_DIR": {"required": False, "default": "/circles", "about": "the circles directory (read-only)"},
        "DESK_LLM_API_KEY": {"required": False, "default": None,
                             "about": "a model provider's key of its own: the subscription's fallback, for each request "
                                      "it refuses (its cap, a 429, no token); alone when not on the subscription"},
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
        "DRAFT_MODEL": {"required": False, "default": "claude-sonnet-5-5",
                        "about": "the Claude model that writes the drafts (the questions are read by MODEL)"},
        "PROXY_LISTEN": {"required": True, "default": None, "about": "its listener, on `desk-llm` (host:port)"},
    },
    "files": {
        "llm_bearer": {"under": "CIRCLES_DIR", "path": "keys/desk-llm-desk-llm-proxy/bearer", "when": "PROXY_LISTEN",
                       "about": "what desk-llm presents"},
        "egress_bearer": {"under": "CIRCLES_DIR", "path": "keys/desk-llm-proxy-desk-egress/bearer",
                          "when": "DESK_EGRESS", "about": "what it presents to desk-egress"},
    },
}


def model_access(key: str | None, ai_provider: str | None, graph_provider: str | None) -> tuple[str, ...]:
    """What reads the questions, in the order asked: 'subscription' when the installation runs on the owner's Claude
    subscription, by the settings ./install writes for it (AI_PROVIDER; GRAPH_LLM_PROVIDER, which every other caller
    of the subscription keys on, in an installation from before AI_PROVIDER), then 'key' when DESK_LLM_API_KEY is set
    (the subscription's fallback, or the key alone). Neither: nothing starts, and it says what would do."""
    on = SUBSCRIPTION in ((ai_provider or "").strip().lower(), (graph_provider or "").strip().lower())
    access = (("subscription",) if on else ()) + (("key",) if key else ())
    if access:
        return access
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


NAMES = {"subscription": "the owner's Claude subscription", "key": "DESK_LLM_API_KEY"}     # said, never a key


def providers(s, egress: str | None, egress_bearer: str | None) -> Providers:
    """model_access's providers, in its order, by name."""
    chain = []
    for which in model_access(s("DESK_LLM_API_KEY"), s("AI_PROVIDER"), s("GRAPH_LLM_PROVIDER")):
        p = subscription_provider(s, egress, egress_bearer) if which == "subscription" else \
            Provider(s("DESK_LLM_API_KEY"), egress, egress_bearer)
        chain.append((NAMES[which], p))
    return Providers(chain)


def check() -> int:
    """`--check`: the listener answers, or 1. Starts no server and reads no key."""
    return H.check_listener(*H.own_listen(SETTINGS, "PROXY_LISTEN"))


def main() -> None:
    host, port = H.own_listen(SETTINGS, "PROXY_LISTEN")
    s = lambda n: H.setting(SETTINGS, n)               # noqa: E731
    egress = s("DESK_EGRESS")
    eb = H.read_bearer(H.setting_file(SETTINGS, "egress_bearer")) if egress else None
    provider = providers(s, egress, eb)
    H._log(f"desk-llm-proxy: questions are read on {', then where it refuses, on '.join(n for n, _ in provider.chain)}")
    proxy = Proxy(s("CIRCLES_DIR"), s("ASKER_HOST"), provider, s("PROXY_STATE"),
                  ttl_ms=int(s("ASK_TTL_DAYS")) * 86400_000, draft_model=s("DRAFT_MODEL") or DRAFT_MODEL)
    H.serve(router(proxy), host, port, H.read_bearer(H.setting_file(SETTINGS, "llm_bearer")), "desk-llm-proxy")
    H._log("desk-llm-proxy: listening")
    while True:
        time.sleep(3600)
        proxy.prune()


if __name__ == "__main__":
    sys.exit(check() if sys.argv[1:] == ["--check"] else main())
