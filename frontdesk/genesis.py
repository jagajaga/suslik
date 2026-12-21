# SPDX-License-Identifier: AGPL-3.0-only
"""The circles genesis (the circles design, jagajaga/suslik#94, §8.2; PROTOCOL.md §4, §13; suslik/docs/API.md "The state, and the genesis").

Two paths write anchor/, and nothing else ever does:

- **The terminal** (`./install module login circles`, run in the scheduler image, which has `cryptography`):
  `python3 frontdesk/genesis.py login` makes any missing component key, picks a one-time 128-bit enrolment secret,
  prints the QR text and the typed code, publishes enrol/session.json (no secret in it: the components and their HMAC
  under the secret), waits for the app's bundle (suslik-connect writes it to enrol-in/), checks the HMAC and the
  components, shows the fingerprint, and writes anchor/ only after the owner confirms in the terminal.
- **The app** (trust on first use; where config/instance.env says SETUP_ORIGIN=cloud or mac, or where the installer on
  the host wrote CIRCLES_ENROL=app, which the setup page cannot: `app_path`): suslik-connect's `circles` login (or, on
  an experimental instance, circles-enrol) (`app_get`, `app_post` below) hands out a fresh secret, checks the bundle,
  and writes anchor/ once: it refuses when anchor/ exists, and has no reset and no delete. Every answer about a server
  that is set up carries the fingerprint of the genesis in anchor/, a refusal of a second bundle too, so an app whose
  own genesis is not that one says so (an intruder who set it up first fails loudly).

`--reset-approvers` (host only) moves the old anchor and logs aside and runs the terminal path again (`start_over`);
the installer writes CIRCLES_ENROL=terminal before it, which closes the app path on every server until the owner opens it.
While a login waits in the terminal, its session answers, also where the app path is open.
"""
from __future__ import annotations

import contextlib
import glob
import hashlib
import hmac
import importlib.util
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import chains as CH  # noqa: E402
import compkey  # noqa: E402
import devices as DV  # noqa: E402
import proto as P  # noqa: E402

# the phase-2 components the genesis names (desk-core .. draft-check: draft-check is gone, and its pinned key signs only
# the `proceed` old app builds wait for, core_decide.legacy_verdict)
PHASE2 = P.COMPONENTS[:6]
BLOB_KEYS = {"v", "salt", "nonce", "ct"}       # PROTOCOL.md §6: the recovery blob
SESSION_TTL_S = 15 * 60
# The readers take a genesis without a heads.accept only within an hour of its signed time, by the server's clock
# (chains.FIRST_MARKS_MS): a bundle is refused when it is posted older than this, or written later than that. A phone
# whose clock is a little fast is taken: the readers look once their clock has reached the genesis' time.
POST_AGE_MS, WRITE_AGE_MS, POST_AHEAD_MS = 10 * 60_000, 30 * 60_000, 2 * 60_000
APP_ORIGINS = ("cloud", "mac")
ENROL_APP = "app"                              # CIRCLES_ENROL: a self-hosted server set up from the app (one tap)
ENROL_TERMINAL = "terminal"                    # CIRCLES_ENROL: only the terminal, on every server (--reset-approvers)
RESETTING = "reset-started"                    # anchor/: the stamp of a start-over that is not finished
MARK_FILES = (*(f"{c}.json" for c in P.CHAINS), "mark.cbor", "restored.json")      # marks/<reader>/ (chains.check_marks)


class GenesisError(Exception):
    def __init__(self, status: int, code: str, msg: str, **extra):
        super().__init__(msg)
        self.status, self.code, self.extra = status, code, extra


def components_hash(components: dict) -> str:
    return P.dhash(components)


def components_mac(secret: bytes, components: dict) -> str:
    return P.b64u(hmac.new(secret, b"suslik-components-v1" + P.dcbor(components), hashlib.sha256).digest())


def qr_text(secret: bytes, components: dict) -> str:
    return f"suslik-genesis:v1:{P.typed_code(secret)}:{components_hash(components)}"


def qr_symbol(text: str) -> str:
    """The QR drawn for a terminal by the repository's own encoder (scripts/qr_text.py), else nothing: the typed
    code below it carries the same secret, and the components are checked through the session's mac."""
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "qr_text.py")
    try:
        spec = importlib.util.spec_from_file_location("suslik_qr_text", p)
        q = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(q)
        return q.render(q.matrix(text))
    except (OSError, ValueError, AttributeError):
        return ""


def anchored(d: str) -> bool:
    return os.path.exists(os.path.join(d, "anchor", "genesis.cbor"))


def _tofu(d: str) -> str:
    """The app path's first-use secret (enrol-app/): it lives only while circles is not set up."""
    return os.path.join(d, "enrol-app", "tofu.json")


def _drop_tofu(d: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(_tofu(d))


def unfinished_reset(d: str) -> str | None:
    try:
        with open(os.path.join(d, "anchor", RESETTING), encoding="ascii") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _move(p: str, kept: str) -> None:
    """One file, never over another one that is already kept."""
    while os.path.lexists(kept):
        kept += ".again"
    try:
        os.rename(p, kept)
    except FileNotFoundError:                  # a running service's own temporary file, gone since it was listed
        if os.path.lexists(p):
            raise


def start_over(d: str) -> str:
    """Moves the old anchor, logs and digest questions to <folder>-before-<stamp>, file by file, and returns the stamp.
    The folders stay: a running container holds each one it has mounted, under whatever name it gets, and would read
    the old records for good if a folder were moved or replaced.

    The questions go too: each is sealed to the old audit key, and its writer leaves one that is there as it is
    (desk_digest.publish). The new app could never open it, and no day is signed before the first two are answered.

    Stopped at any point, the next login goes on from there (RESETTING, written first and removed last). Until then no
    genesis is written, and the old one goes first: without one every reader refuses, so nobody reads old and new
    records together."""
    anchor = os.path.join(d, "anchor")
    stamp = unfinished_reset(d)
    if stamp is None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        CH.write_atomic(os.path.join(anchor, RESETTING), stamp.encode())
    os.makedirs(os.path.join(d, f"anchor-before-{stamp}"), mode=0o755, exist_ok=True)
    if anchored(d):
        _move(os.path.join(anchor, "genesis.cbor"), os.path.join(d, f"anchor-before-{stamp}", "genesis.cbor"))
    for sub in ("anchor", "log", "digest"):
        top = os.path.join(d, sub)
        for folder, _, names in os.walk(top):
            kept = os.path.normpath(os.path.join(d, f"{sub}-before-{stamp}", os.path.relpath(folder, top)))
            os.makedirs(kept, mode=0o755, exist_ok=True)
            for n in names:
                if (folder, n) != (anchor, RESETTING):
                    _move(os.path.join(folder, n), os.path.join(kept, n))
    for c in (*P.CHAINS, "content", "names"):           # as scripts/stack-init.py made them: a missing one is refused
        os.makedirs(os.path.join(d, "log", c), mode=0o755, exist_ok=True)
    # the readers' marks are about the old logs: with them every reader would refuse the new ones for good
    for p in _marks(d):
        os.unlink(p)
    os.unlink(os.path.join(anchor, RESETTING))
    return stamp


def _marks(d: str) -> list:
    return [p for p in glob.glob(os.path.join(d, "marks", "*", "*")) if os.path.basename(p) in MARK_FILES]


def published(d: str, make: bool) -> dict:
    """The phase-2 components' public keys: made here when `make` (the host terminal), else as published."""
    out = {}
    for c in PHASE2:
        out[c] = P.pub_of(compkey.load_or_make(d, c)) if make else CH.published_pub(d, c)
    return out


def check_bundle(bundle, blob_b64: str, secret: bytes, components: dict) -> tuple[bytes, bytes]:
    """(genesis bytes, blob bytes), or GenesisError: the HMAC under the secret, exactly the components pinned, the
    genesis rules (one recovery approver, a device, X-Wing keys) and the blob's hash."""
    if not isinstance(bundle, dict) or set(bundle) != P.GENESIS_KEYS:
        raise GenesisError(400, "bad_bundle", "the genesis bundle has the wrong fields")
    try:
        CH.check_genesis(bundle)
    except (CH.ChainError, P.ProtoError, ValueError, TypeError) as e:
        raise GenesisError(400, "bad_bundle", str(e)) from e
    if not isinstance(bundle.get("hmac"), str) or not hmac.compare_digest(P.genesis_mac(secret, bundle), bundle["hmac"]):
        raise GenesisError(400, "bad_bundle", "the bundle is not under this enrolment's secret")
    if bundle["components"] != components:
        raise GenesisError(400, "bad_bundle", "the bundle names other component keys than this server's")
    try:
        blob = P.unb64u(blob_b64)
        b = P.dcbor_decode(blob)
    except (P.ProtoError, TypeError, ValueError) as e:
        raise GenesisError(400, "bad_blob", "the recovery blob is not dCBOR") from e
    if not isinstance(b, dict) or set(b) != BLOB_KEYS or P.hx(blob) != bundle["blob_sha256"]:
        raise GenesisError(400, "bad_blob", "the recovery blob does not match blob_sha256")
    return P.dcbor(bundle), blob


def _in_time(bundle, now_ms: int, age_ms: int) -> None:
    """422 `clock` with `server_time`, as for any other signed time: the app makes the bundle again at it."""
    ts = bundle.get("ts") if isinstance(bundle, dict) else None
    if not CH.is_int(ts):
        raise GenesisError(400, "bad_bundle", "the bundle carries no time")
    if not now_ms - age_ms <= ts <= now_ms + POST_AHEAD_MS:
        raise GenesisError(422, "clock", _words()["approvers.refused.clock"], server_time=now_ms)


def agree_rows(d: str, bundle: dict, agree_pubs) -> list:
    """(path, bytes) of each device's key-agreement key, sent beside the bundle that names it by hash (PROTOCOL.md
    §14): one for every device, and no other."""
    devices = {a["key"]: a["agree_sha256"] for a in bundle["approvers"] if a["kind"] == "hardware"}
    if not isinstance(agree_pubs, dict) or set(agree_pubs) != set(devices):
        raise GenesisError(400, "bad_bundle", "agree_pubs holds every device's key-agreement key")
    try:
        return [DV.agree_row(d, agree_pubs[k], sha) for k, sha in devices.items()]
    except DV.BadWraps as e:
        raise GenesisError(400, "bad_bundle", str(e)) from e


def write_anchor(d: str, genesis: bytes, blob: bytes, agree: list) -> str:
    """Once only, and the first writer's blob with it: genesis.cbor is claimed (a fully written file hard-linked into
    place, which fails if one is there) before the recovery blob is written, so a second writer touches nothing in
    anchor/. The device keys go first, under their own hashes: a genesis never names one that is missing."""
    a = os.path.join(d, "anchor")
    if unfinished_reset(d) is not None:
        raise GenesisError(409, "not_ready", "starting again is not finished: run ./install module login circles")
    os.makedirs(a, exist_ok=True)
    for path, raw in agree:
        CH.write_atomic(path, raw, mode=0o600)
    fd, tmp = tempfile.mkstemp(dir=a, prefix=".genesis-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(genesis)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        # what a reader wrote that had read the old set-up before it was put aside and ended only after: its marks,
        # with which it would refuse this one, and questions nobody could open. No new run can start without a genesis
        for p in [] if anchored(d) else [*_marks(d), *glob.glob(os.path.join(d, "digest", "*", "*.cbor"))]:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(p)
        try:
            os.link(tmp, os.path.join(a, "genesis.cbor"))
        except FileExistsError as e:
            raise GenesisError(409, "anchored", "circles is already set up on this server") from e
    finally:
        os.unlink(tmp)
    # set up, by either path: the first-use secret is of no more use and goes before any answer says so (one that a
    # racing request writes after this removes itself: _state)
    _drop_tofu(d)
    CH.write_atomic(os.path.join(a, "recovery-blob.cbor"), blob)
    return P.fingerprint(genesis)


def _done(d: str) -> dict:
    """The genesis in anchor/: its fingerprint, and the set-up number (`short_fingerprint`) that the app shows in
    Settings and `./install module status circles` on the host."""
    with open(os.path.join(d, "anchor", "genesis.cbor"), "rb") as f:
        fp = P.fingerprint(f.read())
    return {"state": "done", "fingerprint": fp, "short_fingerprint": P.short_fingerprint(fp)}


def app_path(origin: str, enrol: str = "") -> bool:
    """May the app write the genesis itself (trust on first use)? A server with no terminal the owner uses (SETUP_ORIGIN
    cloud or mac), or one whose installer wrote CIRCLES_ENROL=app on the host. Nothing the setup page answers sets
    either (scripts/setup_boot.py merge_answers, setup_origin). CIRCLES_ENROL=terminal closes it on every server, a
    cloud or Mac one too: `--reset-approvers` writes it, as a lost phone may still be signed in (scripts/installer.py
    close_app_path)."""
    if enrol == ENROL_TERMINAL:
        return False
    return origin in APP_ORIGINS or enrol == ENROL_APP


def _anchored_refusal(d: str) -> GenesisError:
    """409 `anchored`, with the fingerprint of the genesis that is there: an app compares it with its own."""
    return GenesisError(409, "anchored", "circles is already set up on this server",
                        **{k: v for k, v in _done(d).items() if k != "state"})


def _terminal_session(d: str) -> dict | None:
    try:
        with open(os.path.join(d, "enrol", "session.json"), encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        return None
    return s if isinstance(s, dict) else None


def _terminal_open(s: dict | None, now: float) -> bool:
    """A login in the terminal that still waits for the app, or for the owner's yes (no longer than a bundle may wait
    for it: one the login left behind when it was killed blocks nothing for good)."""
    if not isinstance(s, dict) or not isinstance(s.get("expires_at"), (int, float)):
        return False
    state, end = s.get("state", "waiting"), s["expires_at"]
    return (state == "waiting" and end > now) or (state in ("received", "confirmed") and end + WRITE_AGE_MS / 1000 > now)


# ------------------------------------------------------------------------------------------------ suslik-connect

def _words(lang: str = "en") -> dict:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "core_words.json"), encoding="utf-8") as f:
        w = json.load(f)
    return w.get(lang) or w["en"]


def _page(st: dict) -> dict:
    """The genesis answer with its words (before the genesis the owner's language is not known: English, or the
    language the app asked for)."""
    w = _words()
    key = "app" if st["path"] == "app" and st["state"] == "waiting" else st["state"]
    return {**st, "form": CH.GENESIS_FORM, "title": w.get("title.state", ""), "text": w.get(f"text.genesis.{key}", ""), "words": w}


def app_get(d: str, origin: str, now: float | None = None, enrol: str = "") -> dict:
    """GET /v1/logins/circles: the state, and what the app needs for the next step."""
    return _page(_state(d, origin, now, enrol))


def _state(d: str, origin: str, now: float | None = None, enrol: str = "") -> dict:
    now = now or time.time()
    session = _terminal_session(d)
    # a login the owner started in the terminal (a reset, say) is answered before the app path
    app = app_path(origin, enrol) and not _terminal_open(session, now)
    base = {"state": "none", "path": "app" if app else "terminal", "session": None,
            "components": None, "components_mac": None, "tofu_secret": None, "fingerprint": None,
            "short_fingerprint": None, "expires_at": None}
    if unfinished_reset(d) is not None:
        return base                                        # the next login on the host finishes it
    if anchored(d):
        return {**base, **_done(d)}
    if app:
        comps = published(d, make=False)
        if any(not v for v in comps.values()):
            return base                                    # the front desk has not started yet
        try:
            with open(_tofu(d), encoding="utf-8") as f:
                t = json.load(f)
            if t["expires_at"] <= now:
                raise ValueError
        except (OSError, ValueError, KeyError):
            t = {"secret": P.b64u(os.urandom(16)), "expires_at": int(now) + SESSION_TTL_S}
            CH.write_atomic(_tofu(d), json.dumps(t).encode(), mode=0o600)
            # another request may have written anchor/ and removed the secret since the look above (its removal is
            # why this one found none): a fresh one now would outlive the set-up, so it goes again, unread
            if anchored(d):
                _drop_tofu(d)
                return {**base, **_done(d)}
        return {**base, "state": "waiting", "components": comps, "tofu_secret": t["secret"],
                "expires_at": t["expires_at"]}
    s = session
    if s is None:
        return base
    state = s.get("state", "waiting")
    if state == "waiting" and s.get("expires_at", 0) <= now:
        state = "expired"
    if state == "waiting" and os.path.exists(os.path.join(d, "enrol-in", f"{s.get('id')}.json")):
        state = "received"
    return {**base, "state": state, "session": s.get("id"), "components": s.get("components"),
            "components_mac": s.get("mac"), "expires_at": s.get("expires_at")}


def app_post(d: str, origin: str, body: dict, now: float | None = None, enrol: str = "") -> dict:
    """POST /v1/logins/circles {session?, bundle, blob, agree_pubs}: the terminal path relays it to the waiting login; the app
    path (trust on first use) checks it and writes anchor/ once."""
    now = now or time.time()
    st = _state(d, origin, now, enrol)
    # looked at after the state is read: set up by another POST meanwhile, it is that number too, never not_ready
    if anchored(d):
        raise _anchored_refusal(d)
    if not isinstance(body, dict):
        raise GenesisError(400, "bad_bundle", "a JSON object")
    bundle, blob = body.get("bundle"), body.get("blob")
    now_ms = int(now * 1000)
    if st["path"] == "app":
        if st["state"] != "waiting":
            raise GenesisError(409, "not_ready", "the front desk has not published its keys yet")
        g, b = check_bundle(bundle, blob, P.unb64u(st["tofu_secret"]), st["components"])
        _in_time(bundle, now_ms, POST_AGE_MS)
        try:
            fp = write_anchor(d, g, b, agree_rows(d, bundle, body.get("agree_pubs")))
        except GenesisError as e:
            if e.code == "anchored":                       # another bundle was faster: its number, not this one's
                raise _anchored_refusal(d) from None
            raise
        return _page({**st, "state": "done", "tofu_secret": None, "fingerprint": fp,
                      "short_fingerprint": P.short_fingerprint(fp)})
    if st["state"] != "waiting" or body.get("session") != st["session"]:
        raise GenesisError(409, "not_app_path" if st["state"] == "none" else "no_session",
                           "run ./install module login circles on the server first")
    _in_time(bundle, now_ms, POST_AGE_MS)
    try:
        fp = P.fingerprint(P.dcbor(bundle))
    except P.ProtoError as e:
        raise GenesisError(400, "bad_bundle", str(e)) from e
    CH.write_atomic(os.path.join(d, "enrol-in", f"{st['session']}.json"),
                    json.dumps({"bundle": bundle, "blob": blob, "agree_pubs": body.get("agree_pubs")}).encode(),
                    mode=0o600)
    return _page({**st, "state": "received", "fingerprint": fp, "short_fingerprint": P.short_fingerprint(fp)})


# ------------------------------------------------------------------------------------------------ the terminal

def login(d: str, say=print, ask=input, wait_s: int = SESSION_TTL_S, poll_s: float = 2.0, reset: bool = False,
          secret: bytes | None = None, now=time.time) -> int:
    stopped = unfinished_reset(d) is not None
    if anchored(d) and not reset and not stopped:
        if not os.path.exists(os.path.join(d, "anchor", "recovery-blob.cbor")):
            say("The set-up was stopped at its very last step, so the recovery code would not work. Start again: "
                "./install module login circles --reset-approvers")
            return 1
        say("Circles is already set up here. To start again with new approvers: "
            "./install module login circles --reset-approvers")
        return 1
    if stopped:
        say("Starting again was stopped before it was finished. It goes on from there.")
    elif reset:
        if ask("This makes a new genesis: every approving device, the recovery code and every invite link stop "
               "working, and everyone must be re-invited. Type RESET to go on: ").strip() != "RESET":
            say("Nothing changed.")
            return 1
    comps = published(d, make=True)
    secret = secret or os.urandom(16)
    sid = P.b64u(os.urandom(12))
    session = {"v": 1, "id": sid, "components": comps, "mac": components_mac(secret, comps),
               "expires_at": int(now()) + wait_s, "state": "waiting"}
    # the session before the old genesis goes: from then on the app path waits for this login (_terminal_open), so no
    # app takes the moment between the two
    CH.write_atomic(os.path.join(d, "enrol", "session.json"), json.dumps(session).encode())
    if reset or stopped:
        stamp = start_over(d)
        say("The old anchor, logs and questions to you are kept beside, in the folders whose names end in "
            f"-before-{stamp}.")
    code = P.typed_code(secret)
    say("Enrol your phone or Mac as the first approving device.\n"
        "  Scan this with the Suslik app (phones), or type the code below (the Mac):\n" + qr_symbol(qr_text(secret, comps)) +
        "\n"
        f"  Code: {' '.join(code[i:i + 5] for i in range(0, 26, 5))}\n"
        "  The component keys it pins:")
    for c, pub in comps.items():
        say(f"    {c:<16} {P.short_fingerprint(P.hx(P.unb64u(pub)))}")
    inbox = os.path.join(d, "enrol-in", f"{sid}.json")
    deadline = now() + wait_s
    try:
        while not os.path.exists(inbox):
            if anchored(d):                    # another genesis, written while this one waited (the app path)
                session["state"] = "refused"
                CH.write_atomic(os.path.join(d, "enrol", "session.json"), json.dumps(session).encode())
                say("Circles was set up meanwhile by another genesis, not through this code. Its set-up number: "
                    f"{_done(d)['short_fingerprint']}. If it is not the one your app shows, start again: "
                    "./install module login circles --reset-approvers")
                return 1
            if now() > deadline:
                session["state"] = "expired"
                CH.write_atomic(os.path.join(d, "enrol", "session.json"), json.dumps(session).encode())
                say("The code expired. Run the login again.")
                return 1
            time.sleep(poll_s)
        with open(inbox, encoding="utf-8") as f:
            got = json.load(f)
        try:
            g, b = check_bundle(got.get("bundle"), got.get("blob"), secret, comps)
            agree = agree_rows(d, got["bundle"], got.get("agree_pubs"))
        except GenesisError as e:
            session["state"] = "refused"
            CH.write_atomic(os.path.join(d, "enrol", "session.json"), json.dumps(session).encode())
            say(f"Refused: {e}. Nothing was written.")
            return 1
        fp = P.fingerprint(g)
        say(f"The app should now show this number:\n    {P.short_fingerprint(fp)}")
        if ask("Is it the same on the app? Type yes to finish: ").strip().lower() != "yes":
            session["state"] = "refused"
            CH.write_atomic(os.path.join(d, "enrol", "session.json"), json.dumps(session).encode())
            say("Nothing was written.")
            return 1
        try:
            _in_time(got["bundle"], int(now() * 1000), WRITE_AGE_MS)
        except GenesisError:
            session["state"] = "expired"
            CH.write_atomic(os.path.join(d, "enrol", "session.json"), json.dumps(session).encode())
            say("That took too long. Nothing was written: run the login again.")
            return 1
        session["state"] = "confirmed"
        CH.write_atomic(os.path.join(d, "enrol", "session.json"), json.dumps(session).encode())
        write_anchor(d, g, b, agree)
        session["state"] = "done"
        CH.write_atomic(os.path.join(d, "enrol", "session.json"), json.dumps(session).encode())
        say(f"Done. The genesis fingerprint is {fp}.")
        return 0
    finally:
        try:
            os.unlink(inbox)
        except FileNotFoundError:
            pass


def status(d: str, origin: str, enrol: str = "", say=print) -> int:
    """`./install module status circles`: whether circles is set up and its set-up number (the one the app shows in
    Settings), else how this server takes its genesis. 0 when set up."""
    if unfinished_reset(d) is not None:
        say("Circles: starting again was stopped before it was finished. Run ./install module login circles.")
        return 1
    if anchored(d):
        st = _done(d)
        say(f"Circles is set up.\n  Set-up number: {st['short_fingerprint']}\n  Fingerprint:   {st['fingerprint']}\n"
            "  The app shows the same set-up number in Settings ▸ Circles.")
        if not os.path.exists(os.path.join(d, "anchor", "recovery-blob.cbor")):
            say("  The set-up was stopped at its very last step, so the recovery code would not work. Start again: "
                "./install module login circles --reset-approvers")
            return 1
        return 0
    if app_path(origin, enrol):
        say("Circles is not set up yet. Turn it on in the app (Settings ▸ Circles): this server takes the app's "
            "genesis on first use. Or run ./install module login circles to compare a number here.")
    else:
        say("Circles is not set up yet. Run ./install module login circles, then scan its code in the app.")
    return 3


def main(argv: list[str]) -> int:
    d = os.environ.get("CIRCLES_DIR", "/circles")
    if argv == ["status"]:
        return status(d, os.environ.get("SETUP_ORIGIN", "linux"), os.environ.get("CIRCLES_ENROL", ""))
    if argv[:1] == ["login"]:
        flags = set(argv[1:])
        if "--new-recovery-code" in flags:
            print("Not in this version: replace a lost recovery code from an approving device (Settings ▸ Circles ▸ "
                  "Recovery code), or start again with --reset-approvers.")
            return 2
        return login(d, reset="--reset-approvers" in flags)
    print("usage: genesis.py login [--reset-approvers] | genesis.py status")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
