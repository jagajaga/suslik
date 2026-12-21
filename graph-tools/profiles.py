# SPDX-License-Identifier: AGPL-3.0-only
"""Least privilege for the owner's own agent (docs/CIRCLES.md §12b), on graph-tools's side.

**The flow.** The suslik-cards plugin's `before_tool_call` hook claims every graph tool call with the gateway first
(suslik/src/task-profiles.js), which works out the session's task profile (his direct chat; reading incoming mail
and other inbound content; an automation; anything else) and blocks what the profile may not use. graph-tools then
takes that claim back from the gateway for the call it is running (by tool and arguments, as the Mac tools' relay
does), and gets a token the gateway signed: the profile, the contours it may read, and whether it is the owner's full
access. With SUSLIK_TASK_PROFILES=on, a call nobody claimed is refused, on every MCP tool, so a caller that skips the
hook (code in the assistant's container calling graph-tools directly) gets nothing.

**What a restricted profile gets.** Only lines that cite facts, every cited fact sorted and inside the profile's
contours (labels/labels.db with the owner's definitions; strictest wins; unsorted never), plus headings. Free text
with no citation (a summary, raw notes, passages from the vault) is dropped, and the tools that are nothing but raw
text (ask's passages, vault_search, bridge, ground_check, the graph widget, context_pointers) are refused, or, for
ask, answered by the filtered recall. Sealed items (a `separate_storage` contour) are never served from the main graph
in clear to anyone; a profile reads them only through the keyring, with its own grants.

**Without SUSLIK_TASK_PROFILES** nothing here changes what graph-tools answers, except that sealed items are masked.
"""
from __future__ import annotations

import contextvars
import functools
import inspect
import json
import os
import re
import sys
import time
import urllib.request
from dataclasses import dataclass

import contours as C
import sealed_store as S

CITE = re.compile(r"⟦([0-9a-zA-Z-]{4,40})⟧")
CITE_LEN = 12
# The citation of a line the keyring opened (sealed_lines): random per process, so no stored text can carry it.
SEALED = "sealed-" + __import__("secrets").token_hex(6)
TAKE_TIMEOUT_S = 5.0
LABEL = b"suslik-profile-v1\n"


def enforced() -> bool:
    return os.environ.get("SUSLIK_TASK_PROFILES", "") == "on"


@dataclass(frozen=True)
class Profile:
    id: str
    allowed: frozenset
    full: bool
    token: str = ""


FULL = Profile("direct", frozenset(), True)
current: contextvars.ContextVar = contextvars.ContextVar("profile", default=None)


class Refused(Exception):
    pass


# ── tokens (the same format keyring/krprofile.py checks) ─────────────────────────────────────────────────────────
def _b64url(s: str) -> bytes:
    import base64
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def verify_token(token: str, public_path: str, now_ms: int) -> dict | None:
    import base64

    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    if not token or len(token) > 8192 or token.count(".") != 1:
        return None
    body, sig = token.split(".")
    try:
        with open(public_path, encoding="utf-8") as f:
            key = Ed25519PublicKey.from_public_bytes(base64.b64decode(f.read().strip(), validate=True))
        key.verify(_b64url(sig), LABEL + body.encode("ascii"))
        p = json.loads(_b64url(body))
    except (InvalidSignature, ValueError, UnicodeError, OSError):
        return None
    if not isinstance(p, dict) or p.get("v") != 1 or not isinstance(p.get("exp"), int) or p["exp"] < now_ms:
        return None
    if not isinstance(p.get("profile"), str) or not isinstance(p.get("allowed"), list):
        return None
    return p


def take(tool: str, args: dict, *, url: str | None = None, bearer: str | None = None, public: str | None = None,
         opener=urllib.request.urlopen) -> Profile:
    """The profile the gateway claimed this call for. Refused when nobody claimed it, or the answer is not signed."""
    url = url or os.environ.get("SUSLIK_PROFILES_URL", "http://suslik-gateway:8002/internal/profiles/take")
    if bearer is None:
        import circles_api
        bearer = circles_api.bearer()
    public = public or os.path.join(os.environ.get("CIRCLES_DIR", "/circles"), "defs", "profile.pub")
    if not bearer:
        raise Refused("task profiles are on, but graph-tools has no bearer for the gateway")
    req = urllib.request.Request(url, data=json.dumps({"tool": tool, "args": args}, default=str).encode(),
                                 headers={"content-type": "application/json", "authorization": f"Bearer {bearer}"})
    try:
        with opener(req, timeout=TAKE_TIMEOUT_S) as r:
            body = json.loads(r.read() or b"{}")
    except Exception as e:  # noqa: BLE001 - HTTP errors (403: nobody claimed it) included: refuse
        raise Refused(f"this call was not claimed for a task ({type(e).__name__})") from e
    p = verify_token(str(body.get("token") or ""), public, int(time.time() * 1000))
    if p is None or p.get("tool") != tool:
        raise Refused("the gateway's answer is not a valid task token")
    return Profile(str(p["profile"]), frozenset(str(c) for c in p["allowed"]), p.get("full") is True, body["token"])


# ── what may be shown ────────────────────────────────────────────────────────────────────────────────────────────
class View:
    """Labels, definitions and the sealed store, reread when any of them is replaced."""

    def __init__(self, circles_dir: str | None = None):
        self.dir = circles_dir if circles_dir is not None else os.environ.get("CIRCLES_DIR", "/circles")
        self.sealed = S.Reader(os.path.join(self.dir, "sealed"))
        self._key, self._facts = None, {}

    def _files(self):
        out = []
        for p in (os.path.join(self.dir, "labels", "labels.db"), os.path.join(self.dir, "defs", "defs.json")):
            try:
                st = os.stat(p)
                out.append((st.st_ino, st.st_mtime_ns))
            except OSError:
                out.append(None)
        return tuple(out)

    def facts(self) -> dict:
        """citation prefix -> (effective contours, sorted) for every labelled fact."""
        key = self._files()
        if key != self._key:
            defs = C.load_defs(os.path.join(self.dir, "defs", "defs.json"))
            con = C.open_snapshot(os.path.join(self.dir, "labels", "labels.db"))
            rows = {}
            if con is not None:
                try:
                    rows = {(r["kind"], r["key"]): C.row_from(r) for r in con.execute("SELECT * FROM label")}
                finally:
                    con.close()
            eps = {k: r for (kind, k), r in rows.items() if kind == "episode"}
            facts = {}
            for (kind, k), r in rows.items():
                if kind == "edge":
                    e = C.effective(r, defs, eps)
                    facts[k[:CITE_LEN]] = (e.contours, not e.unsorted)
            self._facts, self._key = facts, key
        return self._facts

    def sealed_prefixes(self) -> set:
        return self.sealed.prefixes(CITE_LEN)

    def allowed(self, prefix: str, profile: Profile) -> bool:
        p = prefix[:CITE_LEN]
        if p in self.sealed_prefixes():
            return False
        if profile.full:
            return True
        got = self.facts().get(p)
        if got is None:
            return False                       # unlabelled: unsorted, never for a restricted profile
        contours, sorted_ = got
        return sorted_ and bool(contours) and contours <= profile.allowed


def filter_text(text: str, profile: Profile, view: View) -> str:
    """Line by line: a line citing anything not allowed goes. For a restricted profile, so does every line with no
    citation, except a heading."""
    out = []
    for line in str(text or "").split("\n"):
        refs = CITE.findall(line)
        if refs:
            # ⟦sealed-…⟧: a line the keyring itself opened for this profile's own grants (sealed_lines)
            if all(r == SEALED or view.allowed(r, profile) for r in refs):
                out.append(line)
        elif profile.full or not line.strip() or line.lstrip().startswith("#"):
            out.append(line)
    return "\n".join(out)


def filter_verify(result: dict, profile: Profile, view: View) -> dict:
    """verify(): a ref this profile may not see is reported invalid, so existence leaks nothing either."""
    if not isinstance(result, dict):
        return result
    valid = [r for r in result.get("valid") or [] if view.allowed(str(r), profile)]
    invalid = list(result.get("invalid") or []) + [r for r in result.get("valid") or [] if r not in valid]
    return {**result, "valid": valid, "invalid": invalid}


# ── the sealed contours, for a profile that holds grants ─────────────────────────────────────────────────────────
def sealed_lines(terms, profile: Profile, view: View, keyring=None, limit: int = 25) -> list[str]:
    """Sealed facts and conversations that match the terms and that this profile's own grants open. Nothing without a
    token (graph-tools holds no grant of its own)."""
    if not profile.token:
        return []
    rows = view.sealed.rows()
    if not rows:
        return []
    if keyring is None:
        import keyring_client as KC
        keyring = KC.Client()
        if not keyring.available:
            return []
    want = [str(t).casefold() for t in (terms if isinstance(terms, list) else [terms]) if str(t).strip()]
    items = [(S.ref(k, key), r["envelope"]) for (k, key), r in rows.items()]
    out = []
    try:
        for i in range(0, len(items), 200):
            for refx, plain in keyring.open(items[i:i + 200], profile=profile.token).items():
                doc = json.loads(plain)
                text = " ".join(str(doc.get("text") or "").split())
                if want and not any(t in text.casefold() for t in want):
                    continue
                out.append(f"- {text[:600]}  ⟦{SEALED}⟧")
                if len(out) >= limit:
                    return out
    except Exception as e:  # noqa: BLE001 - no sealed section rather than a failed tool
        print(f"profiles: sealed read failed ({type(e).__name__})", file=sys.stderr)
    return out


# ── the tools ────────────────────────────────────────────────────────────────────────────────────────────────────
FILTER, DENY, VERIFY = "filter", "deny", "verify"
# server.py on a read-only copy: sealed_copy.Gate.check, raising while the copy may not be read
copy_gate = None
COPY_REFUSAL = "Your memory is being prepared after its nightly reload. Try again in a few minutes."
REFUSAL = ("This tool is not available in this task: Suslik limits what your memory tools show while a task reads "
           "outside content (mail, web pages, forwarded messages). The owner can widen it in Settings.")


def guard(name: str, mode: str, view_factory=View, take_fn=None, fallback=None):
    """Wraps one MCP tool: with task profiles on, the call must have been claimed, and its answer is filtered to the
    profile; a DENY tool answers a restricted profile with `fallback(args)` (filtered) or a refusal. Sealed items are
    masked for everyone."""
    def deco(fn):
        sig = inspect.signature(fn)
        returns_dict = sig.return_annotation in (dict, "dict")

        def not_ready(why):
            print(f"profiles: {name}: the copy is not ready ({why})", file=sys.stderr)
            return {"ok": False, "error": COPY_REFUSAL} if returns_dict else COPY_REFUSAL

        @functools.wraps(fn)
        def wrapper(*a, **kw):
            if copy_gate is None:
                return served(*a, **kw)
            try:
                before = copy_gate()
            except Exception as e:  # noqa: BLE001 - not clean, or cannot tell: nothing is read
                return not_ready(type(e).__name__)
            out = served(*a, **kw)
            try:
                after = copy_gate()
            except Exception as e:  # noqa: BLE001 - the copy changed under the call: what it read may be stale
                return not_ready(type(e).__name__)
            if after != before:                          # a pass while it read: parts may be from the graph before
                return not_ready("a pass ran during the call")
            return out

        def served(*a, **kw):
            args = dict(sig.bind(*a, **kw).arguments)
            view = view_factory()
            if enforced():
                try:
                    prof = (take_fn or take)(name, args)
                except Refused as e:
                    print(f"profiles: refused {name}: {e}", file=sys.stderr)
                    return {"ok": False, "error": REFUSAL} if returns_dict else REFUSAL
            else:
                prof = FULL
            if mode == DENY and not prof.full:
                if fallback is None:
                    return {"ok": False, "error": REFUSAL} if returns_dict else REFUSAL
                tok = current.set(prof)
                try:
                    return filter_text(fallback(args), prof, view)
                finally:
                    current.reset(tok)
            tok = current.set(prof)
            try:
                out = fn(*a, **kw)
            finally:
                current.reset(tok)
            if mode == VERIFY:
                return filter_verify(out, prof, view)
            if isinstance(out, str):
                return filter_text(out, prof, view)
            return out
        return wrapper
    return deco
