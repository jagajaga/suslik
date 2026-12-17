# SPDX-License-Identifier: AGPL-3.0-only
"""What an app checks before it signs or pins anything (PROTOCOL.md §15). The apps are the only reader of these rules, so
nothing on the server calls them: this is the Python reference. The cases an app must get right are
vectors/app-signing.json, written by tests/app_signing_vectors.py; tests/test_frontdesk_app_signing.py holds both to the
code on the other side, the day signer's and desk-export's own questions, the senders' check and the chain replay.
"""
from __future__ import annotations

import os

import canonical as CN
import chains as CH
import compkey
import core_ops as OPS
import desk_digest as DG
import proto as P
import render as R

PINS = frozenset({"components", "recovery_pub", "genesis"})


# ------------------------------------------------------------------------------------------------ the checks

def blob_pins(genesis: dict, recovery_pub: str) -> dict:
    """The pins a recovery blob seals. `genesis` covers every field the app fixed before it sealed the blob, so not the
    blob's own hash and not the HMAC over it; `recovery_pub` is the key this blob's own code gives."""
    fixed = {k: v for k, v in genesis.items() if k not in ("blob_sha256", "hmac")}
    return {"components": P.dhash(genesis["components"]), "recovery_pub": recovery_pub, "genesis": P.dhash(fixed)}


def recovery_code(pins, derived_recovery_pub: str, st: CH.State, now_ms: int) -> str:
    """Recovery on a new device, before it pins or signs anything: `ok`, or what differs. `st` is the approver log
    replayed from the genesis the server sent."""
    if not isinstance(pins, dict) or set(pins) != PINS:
        return "pins"
    want = blob_pins(st.genesis, st.effective_recovery_pub(now_ms))
    for k in ("components", "genesis", "recovery_pub"):
        if pins[k] != want[k]:
            return k
    return "ok" if derived_recovery_pub == pins["recovery_pub"] else "code"


def _strings(x) -> bool:
    return isinstance(x, list) and all(isinstance(i, str) for i in x)


def _classify(b: dict) -> bool:
    return set(b) == {"calendar", "class"} and b["class"] in ("mine", "shared", "not_mine")


def _seen(b: dict) -> bool:
    return set(b) == {"items"} and isinstance(b["items"], list) \
        and all(_strings(i) and len(i) == 3 and i[0] for i in b["items"])


def _withdraw(b: dict) -> bool:
    r = b.get("receivers")
    return set(b) == {"key", "sha256", "contours", "receivers"} and b["sha256"] is None and _strings(b["contours"]) \
        and isinstance(r, dict) and set(r) == {"circles", "people"} and _strings(r["circles"]) and _strings(r["people"])


# (who signed the question, its kind) -> (the one op its answers may sign, the body's exact shape)
ANSWERS = {("day-signer", "calendar"): ("calendar.classify", _classify),
           ("day-signer", "seen"): ("calendar.seen", _seen),
           ("desk-export", "lapsed"): ("quote.mark", _withdraw)}


def _hidden(c: str) -> bool:
    """A character that shows nothing or moves what stands around it: controls, format characters, private use,
    surrogates, default-ignorable code points and the blank Braille cell."""
    gc = CN._gc(ord(c))
    return (gc[0] == "C" and gc != "Cn") or CN._is("default_ignorable", ord(c)) or c == "\u2800"


def _shown(x) -> bool:
    """A text the app can draw as it is: not blank, its only white space the plain space, nothing hidden."""
    return isinstance(x, str) and bool(x.strip(" ")) \
        and not any(_hidden(c) or (c != " " and CN._is("white_space", ord(c))) for c in x)


def _entry(e, item: list) -> bool:
    """One row of "Seen all": exactly the signed item, with the kind it must have and what the owner is shown."""
    try:
        kind, title, gone = e["kind"], e["title"], item[1:] == ["", ""]
        if len(e) != 6 or e["item"] != item or not all(_shown(x) for x in (e["label"], e["date"], e["time"])):
            return False
    except (KeyError, TypeError):
        return False
    if gone:
        return kind == "removed" and title is None
    return kind in ("new", "changed") and _shown(title) and len(title) <= DG.MAX_TITLE


def digest_code(signer: str, q: dict) -> str:
    """An opened digest question: `ok`, or why the app drops it whole. Every answer must be the one change its signer
    and kind may ask for, about one object; "Seen all" shows one entry for each item it signs, in the same order, and
    a calendar question names its calendar."""
    op, shape = ANSWERS.get((signer, q.get("kind")), (None, None))
    answers = q.get("answers")
    if op is None:
        return "kind"
    if not isinstance(answers, list) or not answers:
        return "answers"
    objs = set()
    for a in answers:
        c = a.get("change") if isinstance(a, dict) else None
        if not isinstance(c, dict) or len(c) != 4 or c.get("op") != op:
            return "change"
        if not isinstance(c.get("body"), dict) or not shape(c["body"]) or not OPS.obj_ok({**c, "op": op}):
            return "body"
        objs.add(c["obj"])
    if len(objs) != 1:
        return "objects"
    if q["kind"] == "seen":
        items, entries = answers[0]["change"]["body"]["items"], q.get("entries")
        if len(answers) != 1 or not isinstance(entries, list) or len(entries) != len(items) \
                or len(items) > DG.MAX_SEEN or not all(map(_entry, entries, items)):
            return "entries"
    if q["kind"] == "calendar" and not _shown(q.get("name")):
        return "name"
    return "ok"


def signed_texts(shown: dict, sentence: str | None) -> tuple[str, str]:
    """The text that goes out and its preview, as the owner must see both before he signs: what is shown, with his
    added sentence under each."""
    if sentence is None:
        return shown["text"], shown["preview"]
    return R.with_sentence(shown["text"], sentence), R.with_sentence(shown["preview"], sentence)


def body_ok(shown: dict, sentence: str | None, leaf: dict) -> bool:
    """The sender leaf signs exactly what was shown: both hashes, the parts that text was rendered from, and in
    `body.text` only the owner's own words."""
    text, preview = signed_texts(shown, sentence)
    own = shown["text"] if leaf["kind"] == "owner" else sentence
    return leaf["body_sha256"] == CN.body_sha256(text) and leaf["preview_sha256"] == CN.body_sha256(preview) \
        and leaf.get("parts") == shown.get("parts") and leaf.get("body") == (None if own is None else {"text": own})


def one_line(text: str) -> str:
    """A name or title from outside, as the app draws it: on one line, its hidden characters gone, so that it can
    never pass as another line. Each run of White_Space is one space, the ends are trimmed, and hidden characters are
    dropped."""
    out = []
    for ch in text:
        if CN._is("white_space", ord(ch)):
            out.append(" ")
        elif not _hidden(ch):
            out.append(ch)
    return " ".join(x for x in "".join(out).split(" ") if x)


def granted_name(name_sha: str | None, content: dict | None) -> str | None:
    """The line a grant's contour, circle, preset or person is shown under: its name from the signed record (`name_sha`
    over the content row `{salt, text}`). None when it is blank, missing or not the signed one, and the app signs
    nothing."""
    if name_sha is None or not isinstance(content, dict) or set(content) != {"salt", "text"} \
            or not isinstance(content["text"], str) or P.dhash(content) != name_sha:
        return None
    return one_line(content["text"]) or None


def signers(kind: str) -> tuple:
    """The components that may sign an object of this kind (§9)."""
    if kind == "card":
        return ("desk-core",)
    return ("draft-check",) if kind == "verdict" else ("day-signer", "desk-export", "desk-gate")


def open_item(item: dict, sealed: str | None, kind: str, components: dict, audit_seed: bytes) -> tuple[str, object]:
    """(code, plaintext) of one object from the server. The signature first, over dCBOR(obj) with the key the genesis
    or a component.add record gives `by`; then, for a digest item, `sealed_sha256` over the sealed text's ASCII bytes
    as they came, never the bytes they decode to; only then is it opened. A verdict's sealed part is its own
    `detail`, which the signature covers."""
    obj, by = item["obj"], item["by"]
    if by not in signers(kind) or by not in components or not compkey.verify_obj(item, by, kind, components[by]):
        return "signature", None
    if kind == "card":
        return "ok", None
    if kind == "verdict":
        sealed = obj["detail"]
    elif obj.get("sealed_sha256") != P.hx(sealed.encode("ascii")):
        return "sealed_sha256", None
    try:
        return "ok", P.dcbor_decode(P.open_sealed(audit_seed, kind, sealed))
    except Exception:                                    # noqa: BLE001 - sealed to another key, purpose or altered
        return "sealed", None


def replay(chain: dict, tmp: str) -> CH.State:
    """A vector's `chain`, verified from its genesis as an app does."""
    g = bytes.fromhex(chain["genesis_hex"])
    CH.write_atomic(os.path.join(tmp, "anchor", "genesis.cbor"), g)
    for c in P.CHAINS:                                   # a chain without a record is a folder without a file
        os.makedirs(os.path.join(tmp, "log", c), exist_ok=True)
    for raw in map(bytes.fromhex, chain["records_hex"]):
        rec = P.dcbor_decode(raw)
        CH.write_atomic(CH.record_path(tmp, rec["chain"], rec["seq"]), raw)
    return CH.verify(tmp)
