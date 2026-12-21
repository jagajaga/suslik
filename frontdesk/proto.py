# SPDX-License-Identifier: AGPL-3.0-only
"""The front desk's wire format (frontdesk/PROTOCOL.md): the bytes every signer and verifier agree on.

Pure functions, no I/O. The apps (Kotlin, Swift), the asker page (JS), the gateway (JS) and federation (Rust) implement
the same thing against frontdesk/vectors/*.json; tests/test_frontdesk_proto.py keeps this module equal to the vectors.

- dcbor(v): RFC 8949 §4.2.1 deterministic CBOR of a JSON value (objects with text keys, arrays, text, integers
  |n| < 2^53, booleans, null). No floats, no byte strings: hashes are lowercase hex text, salts and nonces base64url.
- Keys are P-256. A key id is hex(sha256(SEC1 uncompressed point))[:32]. Signatures are ECDSA/SHA-256, raw r||s.
- An owner signature covers label ‖ C ‖ heads.approvers ‖ R: C commits to the envelope (salted, so the asker page,
  which gets only C, learns neither when nor how often he signed), R is a Merkle root over typed, salted leaves.
- Sealing is HPKE base mode with X-Wing (MLKEM768-X25519), HKDF-SHA256, AES-256-GCM.
"""
from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import os
import re
import struct
import unicodedata

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, hpke
from cryptography.hazmat.primitives.asymmetric import ec, mlkem, x25519
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature

VERSION = 1
MAX_INT = 2 ** 53 - 1
MERKLE_DEPTH = 8                     # 256 leaves; padding leaves are random, so a path never shows the batch size
CHAINS = ("approvers", "askers", "release", "changes")
LABEL_DECIDE = b"suslik-decide-v1"
LABEL_CHANGE = b"suslik-change-v1"
DECIDE_BATCH = "asks.decide"         # a batch of cards' decisions: decision leaves only
DECIDE_ONE = "asks.decide1"          # one card's decision, alone under its envelope, with its change leaves if any
DECIDE_OPS = frozenset({DECIDE_BATCH, DECIDE_ONE})
LEAF_TYPES = frozenset({"change", "decision.page", "decision.sender", "text"})
COMPONENTS = ("desk-core", "desk-gate", "desk-export", "day-signer", "desk-llm-proxy", "draft-check",
              "contour-label", "graph-tools", "calendar-horizon", "federation", "fed-signer", "keyring")


class ProtoError(ValueError):
    """Bytes that do not follow the format. Always fail closed on it."""


# ---------------------------------------------------------------------------------------------------- text encodings

def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def unb64u(s: str) -> bytes:
    if not isinstance(s, str) or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for c in s):
        raise ProtoError("not base64url")
    if len(s) % 4 == 1:
        raise ProtoError("not base64url")
    out = base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    if b64u(out) != s:                                   # one spelling per value: no stray bits in the last char
        raise ProtoError("not canonical base64url")
    return out


def unhex32(s: str) -> bytes:
    if not isinstance(s, str) or len(s) != 64 or s != s.lower():
        raise ProtoError("not a 32-byte lowercase hex hash")
    try:
        return bytes.fromhex(s)
    except ValueError as e:
        raise ProtoError("not hex") from e


def H(b: bytes) -> bytes:
    return hashlib.sha256(b).digest()


def hx(b: bytes) -> str:
    return H(b).hex()


def salt() -> str:
    return b64u(os.urandom(16))


# ---------------------------------------------------------------------------------------------------- deterministic CBOR

def _head(major: int, n: int) -> bytes:
    if n < 24:
        return bytes([(major << 5) | n])
    if n < 0x100:
        return bytes([(major << 5) | 24, n])
    if n < 0x10000:
        return bytes([(major << 5) | 25]) + struct.pack(">H", n)
    if n < 0x100000000:
        return bytes([(major << 5) | 26]) + struct.pack(">I", n)
    return bytes([(major << 5) | 27]) + struct.pack(">Q", n)


def dcbor(v) -> bytes:
    """Deterministic CBOR of a JSON value. Raises ProtoError on anything outside the JSON subset."""
    if v is None:
        return b"\xf6"
    if v is True:
        return b"\xf5"
    if v is False:
        return b"\xf4"
    if isinstance(v, int):
        if abs(v) > MAX_INT:
            raise ProtoError("integer out of range")
        return _head(0, v) if v >= 0 else _head(1, -1 - v)
    if isinstance(v, str):
        try:
            b = v.encode("utf-8")
        except UnicodeEncodeError as e:
            raise ProtoError("text is not valid Unicode") from e
        return _head(3, len(b)) + b
    if isinstance(v, (list, tuple)):
        return _head(4, len(v)) + b"".join(dcbor(x) for x in v)
    if isinstance(v, dict):
        items = []
        for k, x in v.items():
            if not isinstance(k, str):
                raise ProtoError("map key is not text")
            items.append((dcbor(k), dcbor(x)))
        items.sort(key=lambda kv: kv[0])
        for a, b in zip(items, items[1:]):
            if a[0] == b[0]:
                raise ProtoError("duplicate map key")
        return _head(5, len(items)) + b"".join(k + x for k, x in items)
    raise ProtoError(f"not a JSON value: {type(v).__name__}")


def dcbor_decode(b: bytes):
    """The inverse, for files written in dcbor. Refuses anything dcbor() would not have written."""
    v, end = _dec(b, 0, 0)
    if end != len(b):
        raise ProtoError("trailing bytes")
    if dcbor(v) != b:
        raise ProtoError("not deterministic CBOR")
    return v


def _dec(b: bytes, i: int, depth: int):
    if depth > 64:
        raise ProtoError("nested too deep")
    if i >= len(b):
        raise ProtoError("truncated")
    ib = b[i]
    major, info = ib >> 5, ib & 31
    i += 1
    if major == 7:
        if info == 20:
            return False, i
        if info == 21:
            return True, i
        if info == 22:
            return None, i
        raise ProtoError("unsupported simple value")
    if info < 24:
        n = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        if i + size > len(b):
            raise ProtoError("truncated")
        n = int.from_bytes(b[i:i + size], "big")
        i += size
    else:
        raise ProtoError("indefinite length")
    if major == 0:
        return n, i
    if major == 1:
        return -1 - n, i
    if major == 3:
        if i + n > len(b):
            raise ProtoError("truncated")
        try:
            return b[i:i + n].decode("utf-8"), i + n
        except UnicodeDecodeError as e:
            raise ProtoError("bad UTF-8") from e
    if major == 4:
        if n > len(b):
            raise ProtoError("truncated")
        out = []
        for _ in range(n):
            x, i = _dec(b, i, depth + 1)
            out.append(x)
        return out, i
    if major == 5:
        if n > len(b):
            raise ProtoError("truncated")
        out = {}
        for _ in range(n):
            k, i = _dec(b, i, depth + 1)
            if not isinstance(k, str) or k in out:
                raise ProtoError("bad map key")
            x, i = _dec(b, i, depth + 1)
            out[k] = x
        return out, i
    raise ProtoError("byte strings and tags are not used")


def dhash(v) -> str:
    """hex(sha256(dcbor(v))): the hash of a signed object, a record or a content row."""
    return hx(dcbor(v))


# ---------------------------------------------------------------------------------------------------- P-256 keys

def pub_sec1(key: ec.EllipticCurvePublicKey) -> bytes:
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    return key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def load_pub(pub_b64u: str) -> ec.EllipticCurvePublicKey:
    raw = unb64u(pub_b64u)
    if len(raw) != 65 or raw[0] != 4:
        raise ProtoError("not an uncompressed P-256 point")
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    except ValueError as e:
        raise ProtoError("not a P-256 point") from e


def key_id(pub_b64u: str) -> str:
    return hx(unb64u(pub_b64u))[:32]


def new_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def pub_of(priv: ec.EllipticCurvePrivateKey) -> str:
    return b64u(pub_sec1(priv.public_key()))


def sign_raw(priv: ec.EllipticCurvePrivateKey, msg: bytes) -> str:
    r, s = decode_dss_signature(priv.sign(msg, ec.ECDSA(hashes.SHA256())))
    return b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


def verify_raw(pub_b64u: str, msg: bytes, sig_b64u: str) -> bool:
    try:
        sig = unb64u(sig_b64u)
        if len(sig) != 64:
            return False
        r, s = int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")
        load_pub(pub_b64u).verify(encode_dss_signature(r, s), msg, ec.ECDSA(hashes.SHA256()))
        return True
    except (InvalidSignature, ProtoError, ValueError):
        return False


# ---------------------------------------------------------------------------------------------------- Merkle tree

def leaf_hash(leaf: dict) -> bytes:
    if not isinstance(leaf, dict) or leaf.get("t") not in LEAF_TYPES or not isinstance(leaf.get("salt"), str):
        raise ProtoError("not a typed, salted leaf")
    if len(unb64u(leaf["salt"])) != 16:
        raise ProtoError("a leaf's salt is 128 bits")
    return H(b"\x00" + dcbor(leaf))


def _inner(a: bytes, b: bytes) -> bytes:
    return H(b"\x01" + a + b)


def merkle(leaf_hashes: list[bytes], pad=None) -> tuple[bytes, list[list[str]]]:
    """Root over leaf_hashes padded to 2^MERKLE_DEPTH with random padding hashes, and each real leaf's path
    (sibling hashes, bottom up, hex). pad(n) supplies padding (tests and vectors pass fixed bytes)."""
    n = len(leaf_hashes)
    width = 1 << MERKLE_DEPTH
    if not 1 <= n <= width:
        raise ProtoError("a batch holds 1 to 256 leaves")
    level = list(leaf_hashes) + (pad(width - n) if pad else [os.urandom(32) for _ in range(width - n)])
    paths: list[list[str]] = [[] for _ in range(n)]
    idx = list(range(n))
    while len(level) > 1:
        for j in range(n):
            paths[j].append(level[idx[j] ^ 1].hex())
            idx[j] >>= 1
        level = [_inner(level[k], level[k + 1]) for k in range(0, len(level), 2)]
    return level[0], paths


def merkle_root_from(leaf_h: bytes, index: int, path: list[str]) -> bytes:
    if not isinstance(index, int) or not 0 <= index < (1 << MERKLE_DEPTH) or not isinstance(path, list) \
            or len(path) != MERKLE_DEPTH:
        raise ProtoError("a path has exactly 8 hashes")
    h = leaf_h
    for sib in path:
        s = unhex32(sib)
        h = _inner(s, h) if index & 1 else _inner(h, s)
        index >>= 1
    return h


# ---------------------------------------------------------------------------------------------------- envelopes

ENV_KEYS = {"salt", "id", "op", "ts", "nonce", "key", "ctr", "heads"}
PAGE_KEYS = frozenset({"t", "salt", "ask", "ask_sha256", "body_sha256", "to", "heads_approvers"})   # §3


def sha_ok(h) -> bool:
    """A sha256 as a record names one: exactly 64 lowercase hex digits."""
    return isinstance(h, str) and re.fullmatch(r"[0-9a-f]{64}", h) is not None


def cred_ok(cred) -> bool:
    """A device's `cred_sha256` in an askers record: exactly 64 lowercase hex. Every askers fold reads only such a
    value as a device; anything else ("", uppercase, 63 chars, a trailing newline, a non-string) names none
    (PROTOCOL.md §4)."""
    return isinstance(cred, str) and re.fullmatch(r"[0-9a-f]{64}", cred) is not None


def check_env(env: dict) -> None:
    if not isinstance(env, dict) or set(env) != ENV_KEYS:
        raise ProtoError("an envelope has exactly salt, id, op, ts, nonce, key, ctr, heads")
    if len(unb64u(env["salt"])) != 16 or len(unb64u(env["nonce"])) < 16:
        raise ProtoError("salt is 128 bits, nonce at least 128")
    if not isinstance(env["op"], str) or not env["op"] or not isinstance(env["id"], str) or not env["id"]:
        raise ProtoError("op and id are text")
    for k in ("ts", "ctr"):
        if not isinstance(env[k], int) or isinstance(env[k], bool) or env[k] < 0:
            raise ProtoError(f"{k} is a non-negative integer")
    if not isinstance(env["key"], str) or len(env["key"]) != 32:
        raise ProtoError("key is a key id")
    heads = env["heads"]
    if not isinstance(heads, dict) or set(heads) != set(CHAINS):
        raise ProtoError("heads names the four chains")
    for c in CHAINS:
        unhex32(heads[c])


def commitment(env: dict) -> bytes:
    """C = sha256(dcbor(the envelope, with heads.approvers left out: it is signed in clear))."""
    check_env(env)
    c = dict(env)
    c["heads"] = {k: v for k, v in env["heads"].items() if k != "approvers"}
    return H(dcbor(c))


def item_commitment(item: dict) -> str | None:
    """Which decision an outbound answer is (PROTOCOL.md §12, hex): its envelope's C, or for an automatic answer,
    which no one signs per ask, the hash of its bound obj. The same when desk-core queues it again with fresh rows.
    None for an item with neither."""
    try:
        if item.get("type") == "auto":
            return dhash(item["bind"]["obj"])
        return commitment(item["decision"]["env"]).hex()
    except (ProtoError, KeyError, TypeError, AttributeError):
        return None


def label_for(op: str) -> bytes:
    return LABEL_DECIDE if op in DECIDE_OPS else LABEL_CHANGE


def signed_message(label: bytes, c: bytes, heads_approvers: str, root: bytes) -> bytes:
    if len(c) != 32 or len(root) != 32:
        raise ProtoError("C and the root are 32 bytes")
    return label + c + unhex32(heads_approvers) + root


def envelope_message(env: dict, root: bytes) -> bytes:
    return signed_message(label_for(env["op"]), commitment(env), env["heads"]["approvers"], root)


def sign_envelope(priv, env: dict, leaves: list[dict], pad=None) -> dict:
    """The app's side, in Python (tests, vectors, the host terminal): {env, leaves:[{leaf, index, path}], sig}."""
    hs = [leaf_hash(x) for x in leaves]
    root, paths = merkle(hs, pad)
    sig = sign_raw(priv, envelope_message(env, root))
    return {"env": env, "leaves": [{"leaf": x, "index": i, "path": p} for i, (x, p) in enumerate(zip(leaves, paths))],
            "sig": sig}


def verify_leaf(env: dict, leaf: dict, index: int, path: list[str], sig: str, pub: str) -> bool:
    """One leaf of a signed envelope, checked against the signer's public key."""
    try:
        root = merkle_root_from(leaf_hash(leaf), index, path)
        return verify_raw(pub, envelope_message(env, root), sig)
    except ProtoError:
        return False


def verify_page_leaf(c_hex: str, heads_approvers: str, op: str, leaf: dict, index: int, path: list[str], sig: str,
                     pub: str) -> bool:
    """The asker page's check: it has C, never the envelope."""
    try:
        root = merkle_root_from(leaf_hash(leaf), index, path)
        return verify_raw(pub, signed_message(label_for(op), unhex32(c_hex), heads_approvers, root), sig)
    except ProtoError:
        return False


# ---------------------------------------------------------------------------------------------------- component keys

def component_message(component: str, kind: str, obj) -> bytes:
    if component not in COMPONENTS or not kind or not all(c.isalnum() or c in "-." for c in kind):
        raise ProtoError("unknown component or kind")
    return f"suslik-{component}-{kind}-v1".encode("ascii") + H(dcbor(obj))


def component_sign(priv, component: str, kind: str, obj) -> str:
    return sign_raw(priv, component_message(component, kind, obj))


def component_verify(pub: str, component: str, kind: str, obj, sig: str) -> bool:
    try:
        return verify_raw(pub, component_message(component, kind, obj), sig)
    except ProtoError:
        return False


# ---------------------------------------------------------------------------------------------------- the genesis

GENESIS_KEYS = {"v", "approvers", "audit_pub", "recovery_pub", "components", "blob_sha256", "ts", "salt", "hmac"}


def genesis_mac(secret: bytes, bundle: dict) -> str:
    body = {k: v for k, v in bundle.items() if k != "hmac"}
    return b64u(hmac.new(secret, b"suslik-genesis-v1" + dcbor(body), hashlib.sha256).digest())


def genesis_committed(g: dict) -> dict:
    """The genesis as everyone without its opening sees it (the asker page): `ts` and its `salt` replaced by
    C = hex(sha256(dCBOR({salt, ts}))), so it does not say when circles was set up (PROTOCOL.md §4)."""
    out = {k: v for k, v in g.items() if k not in ("ts", "salt")}
    out["C"] = hx(dcbor({"salt": g["salt"], "ts": g["ts"]}))
    return out


def fingerprint(genesis_bytes: bytes) -> str:
    """What the terminal, the app and an invite link show and pin, and the first head of every chain:
    hex(sha256(dCBOR(the committed genesis))), never of the file, which keeps the time as its opening."""
    return hx(dcbor(genesis_committed(dcbor_decode(genesis_bytes))))


def short_fingerprint(fp_hex: str) -> str:
    """Twenty digits in groups of five, for a person to compare on two screens."""
    n = int(fp_hex[:20], 16) % 10 ** 20
    s = f"{n:020d}"
    return " ".join(s[i:i + 5] for i in range(0, 20, 5))


B32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


def typed_code(secret: bytes) -> str:
    """The 128-bit enrolment secret (or a recovery code) as 26 base32 characters."""
    if len(secret) != 16:
        raise ProtoError("a code is 128 bits")
    n = int.from_bytes(secret, "big") << 2              # 130 bits: 26 characters of 5
    return "".join(B32[(n >> (5 * (25 - i))) & 31] for i in range(26))


def untyped_code(code: str) -> bytes:
    c = "".join(ch for ch in code.upper() if ch not in " -")
    if len(c) != 26 or any(ch not in B32 for ch in c):
        raise ProtoError("a code is 26 base32 characters")
    n = 0
    for ch in c:
        n = (n << 5) | B32.index(ch)
    if n & 3:
        raise ProtoError("not a code")
    return (n >> 2).to_bytes(16, "big")


# ---------------------------------------------------------------------------------------------------- sealing (X-Wing)

def xwing_from_seed(seed: bytes) -> hpke.MLKEM768X25519PrivateKey:
    """An X-Wing private key from its 32-byte seed: SHAKE256(seed, 96) gives ML-KEM-768's d‖z and X25519's key."""
    if len(seed) != 32:
        raise ProtoError("an X-Wing seed is 32 bytes")
    ex = hashlib.shake_256(seed).digest(96)
    return hpke.MLKEM768X25519PrivateKey(mlkem.MLKEM768PrivateKey.from_seed_bytes(ex[:64]),
                                         x25519.X25519PrivateKey.from_private_bytes(ex[64:]))


def xwing_ok(pub) -> bool:
    """The shape of an X-Wing public key in a record: base64url of 1216 bytes. Never raises."""
    try:
        return len(unb64u(pub)) == 1184 + 32
    except ProtoError:
        return False


def xwing_pub(seed: bytes) -> str:
    ex = hashlib.shake_256(seed).digest(96)
    m = mlkem.MLKEM768PrivateKey.from_seed_bytes(ex[:64]).public_key().public_bytes_raw()
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    x = x25519.X25519PrivateKey.from_private_bytes(ex[64:]).public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return b64u(m + x)


def _xwing_pubkey(pub_b64u: str) -> hpke.MLKEM768X25519PublicKey:
    raw = unb64u(pub_b64u)
    if len(raw) != 1184 + 32:
        raise ProtoError("an X-Wing public key is 1216 bytes")
    return hpke.MLKEM768X25519PublicKey(mlkem.MLKEM768PublicKey.from_public_bytes(raw[:1184]),
                                        x25519.X25519PublicKey.from_public_bytes(raw[1184:]))


def check_xwing(pub_b64u: str) -> None:
    """A writer's check that something can be sealed to this key: ProtoError when the library refuses it."""
    try:
        seal(pub_b64u, "check", b"")
    except ValueError as e:
        raise ProtoError("not an X-Wing public key") from e


_SUITE = hpke.Suite(hpke.KEM.MLKEM768_X25519, hpke.KDF.HKDF_SHA256, hpke.AEAD.AES_256_GCM)


def seal(pub_b64u: str, purpose: str, plaintext: bytes) -> str:
    """HPKE base mode, info = "suslik-seal-<purpose>-v1", empty aad; out = enc ‖ ciphertext, base64url."""
    return b64u(_SUITE.encrypt(plaintext, _xwing_pubkey(pub_b64u), f"suslik-seal-{purpose}-v1".encode("ascii")))


def agree_sha256(pub_b64u: str) -> str:
    """How the approvers chain names a device's key-agreement key: hex(sha256(its 1216 bytes))."""
    return hx(unb64u(pub_b64u))


def seal_seeds(pub_b64u: str, purpose: str, seeds: list) -> str:
    """Audit seeds, oldest first, sealed to a device's key (purpose `device`) or a recovery key (`audit`)."""
    return seal(pub_b64u, purpose, dcbor({"audit_seeds": [x.hex() for x in seeds]}))


def open_seeds(seed: bytes, purpose: str, sealed_b64u: str) -> list:
    return [bytes.fromhex(x) for x in dcbor_decode(open_sealed(seed, purpose, sealed_b64u))["audit_seeds"]]


def open_sealed(seed: bytes, purpose: str, sealed_b64u: str) -> bytes:
    return _SUITE.decrypt(unb64u(sealed_b64u), xwing_from_seed(seed), f"suslik-seal-{purpose}-v1".encode("ascii"))


# ---------------------------------------------------------------------------------------------------- askers

ASK_KEYS = {"text", "owner_only", "lang", "tz"}


@functools.cache
def _zones() -> frozenset:
    import zoneinfo
    return frozenset(zoneinfo.available_timezones())


def zone(name):
    """The time zone of this IANA name, old names too (Asia/Calcutta, Etc/GMT+3), or None when there is none. The one
    reading of an asker's zone: desk-gate refuses a question with none, and whoever works out its days or hours
    later knows the same names. The names come from the image's `tzdata` (requirements.in): the base image's own
    list leaves the old ones out."""
    from zoneinfo import ZoneInfo
    return ZoneInfo(name) if isinstance(name, str) and name in _zones() else None


@functools.cache
def _zone_tab() -> tuple[dict, dict]:
    """(zone -> country, link -> target) from the `tzdata` package the images install: zone.tab, never zone1970.tab,
    which gives one zone to several countries (Europe/Berlin to DE, DK, NO, SE and SJ), and tzdata.zi's links."""
    from importlib import resources
    files = resources.files("tzdata.zoneinfo")
    tab = {}
    for line in files.joinpath("zone.tab").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            cc, _, name = line.split("\t")[:3]
            tab[name] = cc
    links = {}
    for line in files.joinpath("tzdata.zi").read_text(encoding="utf-8").splitlines():
        if line.startswith("L "):
            _, target, name = line.split()[:3]
            links[name] = target
    return tab, links


def zone_country(name) -> str | None:
    """The country (ISO 3166-1 alpha-2) of a home zone, by zone.tab: the zone's own line, else, for an old name, that
    of the zone it links to (Asia/Calcutta: IN). None for a name that is no zone, or that no country has (UTC,
    Etc/GMT+3). The one reading of the day row's `place` (PROTOCOL.md §9)."""
    if zone(name) is None:
        return None
    tab, links = _zone_tab()
    seen = set()
    while name not in tab and name in links and name not in seen:
        seen.add(name)
        name = links[name]
    return tab.get(name)


def ask_sha256(ask: dict) -> str:
    """The canonical ask {text, owner_only, lang, tz}: what the passkey assertion and every later check bind to."""
    if not isinstance(ask, dict) or set(ask) != ASK_KEYS or not isinstance(ask["owner_only"], bool):
        raise ProtoError("an ask is exactly {text, owner_only, lang, tz}")
    if any(not isinstance(ask[k], str) for k in ("text", "lang", "tz")):
        raise ProtoError("text, lang and tz are text")
    if unicodedata.normalize("NFC", ask["text"]) != ask["text"]:
        raise ProtoError("the question is not NFC")
    return dhash(ask)


def webauthn_challenge(gate_nonce_b64u: str, ts_ms: int, ask_hex: str) -> bytes:
    """H(gate_nonce (16 bytes) ‖ ts (8 bytes, big-endian ms) ‖ sha256 of the canonical ask)."""
    n = unb64u(gate_nonce_b64u)
    if len(n) != 16:
        raise ProtoError("the gate's nonce is 128 bits")
    return H(n + struct.pack(">Q", ts_ms) + unhex32(ask_hex))


def confirmation_code(cred_pub_b64u: str, asker_id: str, nonce_b64u: str) -> str:
    """Six digits: H(credential public key (SEC1) ‖ asker id ‖ the owner's 64-bit nonce), first 8 bytes mod 10^6."""
    nonce = unb64u(nonce_b64u)
    if len(nonce) != 8:
        raise ProtoError("the confirmation nonce is 64 bits")
    d = H(unb64u(cred_pub_b64u) + asker_id.encode("utf-8") + nonce)
    return f"{int.from_bytes(d[:8], 'big') % 1_000_000:06d}"


# what a found trip's evidence came from, in this order (PROTOCOL.md §9 "Trip row" `sources`): an event of his
# calendar, a fact of his memory (graph-tools/trip_detect.py says it; the day signer and desk-core check its shape)
TRIP_SOURCES = ("calendar", "notes")
OPEN_DIR = "desk-open"  # desk-core's open asks' clear text, never backed up (CIRCLES.md §4, §7.6)
BIND_FIELDS = frozenset({"v", "k", "ask", "ask_sha256", "to", "body_sha256", "at"})  # PROTOCOL.md §10: the bound obj
