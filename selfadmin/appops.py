# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's phone: secrets, logins, payment card and limits, and self-admin approvals from the
Suslik app (Settings → Secrets & payments). docs/modules/app-secure.md.

Trust. The app reaches this host only through the Suslik gateway, which takes a request from a
signed-in owner device and leaves it as a file in its own data directory (SUSLIK_SECURE_DIR).
The assistant's container cannot read or write there, but nothing here relies on that: every
change must carry a signature by a key that

  * was enrolled with the owner's 6-digit code (the same authenticator as the web panel), and
  * lives in the phone's keystore, usable only right after a strong biometric check.

So neither the gateway nor anything that reaches it can make a change: they would need the
phone, his finger and, once per phone, his code. Turning payments off and denying a request only
reduce what can happen and need no signature.

A request file: {"payload": "<the JSON the phone signed>", "key": "<SPKI, base64>",
"sig": "<DER ECDSA P-256/SHA-256 over payload's UTF-8 bytes, base64>", "device": <gateway id>,
"device_name": "<the gateway's name for that device>"}.
The payload: {"id", "op", "args", "ts" (ms), "nonce", "device"}; it is used once and only for 5 minutes.

Two ways in, same checks: the gateway's own directory (SUSLIK_SECURE_DIR, /api/v1/secure, the
apps of 2026-11-14) and the web panel's app directory (<panel data>/app, the gateway's
/api/v1/secrets through the panel's internal API, 2026-11-19). On the second, the payload must
name the gateway device that sent it, so a signed request cannot be replayed through another
signed-in device. Secret changes report how their apply goes in <panel data>/app/apply/<id>.json
(staged → applying → applied | failed), written here and by scripts/apply-staged-secrets.py.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time

from . import approval, connectapi, logins, payments, payrecords, secret_formats, store, verbs
from .execute import PAYMENT_UNCERTAIN

WINDOW_MS = 5 * 60 * 1000
MAX_BYTES = 32_000
ID_RE = re.compile(r"^[a-f0-9]{16,32}$")
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
LABEL_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
MAX_VALUE_LEN = 8192
# What may be done without the phone's signature: only what takes power away.
UNSIGNED = {"pay.off", "approval.deny", "selfadmin.lock"}
# One tap on the Inbox item in a signed-in device of his (the gateway's word for it, over the panel's internal API that
# the assistant has no token for): enough for what can be undone or is tested first. Money, sign-ins and the approval
# rules are not here and stay with the phone's signature.
TAP = {"code.apply", "job.run", "restart", "module.set", "skill.set", "setting.set", "undo", "update.apply",
       "module.update", "module.restart", "module.recreate", "module.switch", "module.rollback"}
OPS = {"approval.tap", "device.enroll", "secret.set", "secret.clear", "google.unlink", "slack.unlink", "grant.revoke", "card.save",
       "card.delete", "pay.save", "pay.limits", "pay.on", "pay.off", "approval.approve", "approval.always",
       "approval.deny", "selfadmin.lock", "selfadmin.unlock", "device.forget", "connector.approve", "connector.on",
       "connector.delete", "addon.rollback", "backup.key.export", "backup.key.confirm", "backup.destination",
       "backup.copy.on", "backup.copy.pause"}
CONNECTOR_OPS = {"connector.approve", "connector.on", "connector.delete", "addon.rollback", "backup.key.export",
                 "backup.key.confirm", "backup.destination", "backup.copy.on", "backup.copy.pause"}
SECRET_OPS = {"secret.set", "secret.clear", "google.unlink", "slack.unlink"}
# A Slack workspace's fields exist before the workspace does: the first paste makes it.
SLACK_KEY_RE = re.compile(r"^SLACK_(USER_TOKEN|CLIENT_ID|CLIENT_SECRET)_[A-Z][A-Z0-9_]{0,15}$")
KEEP_PANEL_S = 24 * 3600            # results and apply states in the panel's app dir


def secure_dir() -> str:
    return store.cfg("SUSLIK_SECURE_DIR") or os.path.expanduser("~/suslik-gateway/data/secure")


def jail(sub: str) -> store.Jail:
    d = secure_dir()
    return store.Jail(os.path.dirname(d), os.path.basename(d), sub)


def ensure_dirs() -> None:
    d = secure_dir()
    if not os.path.isdir(os.path.dirname(d)):
        return                          # no gateway on this host
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    top = os.open(os.path.realpath(os.path.dirname(d)), os.O_RDONLY | os.O_DIRECTORY)
    try:
        store._mkdir_at(top, os.path.basename(d))
        fd = os.open(os.path.basename(d), flags, dir_fd=top)
        try:
            for sub in ("requests", "results"):
                store._mkdir_at(fd, sub)
        finally:
            os.close(fd)
    finally:
        os.close(top)


def panel_data() -> str:
    return os.path.dirname(store.panel_dir())


def ensure_panel_dirs() -> bool:
    """<panel data>/app/{requests,results,apply}; False when there is no panel on this host."""
    base = panel_data()
    if not os.path.isdir(base):
        return False
    top = os.open(os.path.realpath(base), os.O_RDONLY | os.O_DIRECTORY)
    try:
        store._mkdir_at(top, "app")
        fd = os.open("app", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=top)
        try:
            for sub in ("requests", "results", "apply"):
                store._mkdir_at(fd, sub)
        finally:
            os.close(fd)
    finally:
        os.close(top)
    return True


def panel_jail(sub: str | None = None) -> store.Jail:
    return store.Jail(panel_data(), "app", sub)


def apply_state(rid: str, state: str, keys, message: str = "") -> None:
    """How the apply of one app request goes, for the panel to report: staged, applying, applied or
    failed. Key names and a sentence only."""
    if not ID_RE.match(str(rid)) or not os.path.isdir(os.path.join(panel_data(), "app", "apply")):
        return
    body = {"id": rid, "state": state, "keys": sorted(keys), "at": int(time.time()), "message": str(message)[:300]}
    with panel_jail("apply") as box:
        box.write(f"{rid}.json", json.dumps(body, ensure_ascii=False).encode("utf-8"))


# ----------------------------------------------------------------------------- devices

def devices() -> list[dict]:
    return store.load_json(store.spath("app-devices.json"), [])


def fingerprint(key_b64: str) -> str:
    return hashlib.sha256(base64.b64decode(key_b64)).hexdigest()[:16]


def _pem(key_b64: str) -> str:
    der = base64.b64decode(key_b64, validate=True)
    if not 40 <= len(der) <= 200:
        raise ValueError("not a phone key")
    b64 = base64.b64encode(der).decode()
    return "-----BEGIN PUBLIC KEY-----\n" + "\n".join(b64[i:i + 64] for i in range(0, len(b64), 64)) + "\n-----END PUBLIC KEY-----\n"


def _openssl(args: list[str], files: dict[str, bytes]) -> tuple[int, str]:
    with tempfile.TemporaryDirectory() as d:
        for name, data in files.items():
            with open(os.path.join(d, name), "wb") as f:
                f.write(data)
        r = subprocess.run(["openssl", *args], cwd=d, capture_output=True, timeout=20, check=False)
        return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")


def p256(key_b64: str) -> bool:
    """A P-256 public key (what Android's keystore makes for SHA256withECDSA)."""
    try:
        rc, out = _openssl(["pkey", "-pubin", "-in", "k.pem", "-noout", "-text"], {"k.pem": _pem(key_b64).encode()})
    except (ValueError, TypeError):
        return False
    return rc == 0 and ("prime256v1" in out or "P-256" in out)


def signed(payload: str, key_b64: str, sig_b64: str) -> bool:
    """`sig` is the DER ECDSA/SHA-256 signature by `key` over exactly these bytes."""
    try:
        sig = base64.b64decode(sig_b64, validate=True)
        if not p256(key_b64) or not 8 <= len(sig) <= 80:
            return False
        rc, out = _openssl(["dgst", "-sha256", "-verify", "k.pem", "-signature", "s.der", "p.bin"],
                           {"k.pem": _pem(key_b64).encode(), "s.der": sig, "p.bin": payload.encode("utf-8")})
    except (ValueError, TypeError):
        return False
    return rc == 0 and "Verified OK" in out


def forget(fp: str) -> bool:
    left = [d for d in devices() if d.get("id") != fp]
    gone = len(left) != len(devices())
    store.save_json(store.spath("app-devices.json"), left)
    return gone


# ----------------------------------------------------------------------------- one request

class Refused(Exception):
    pass


class PurchaseError(Exception):
    """An unexpected error while a purchase's approval was decided, after which it may have been pressed; its cause
    is the error itself."""


def _purchase_may_have_started(rec: dict) -> bool:
    """False only when payment records are on and hold no start of this purchase: then nothing was pressed."""
    try:
        return not payrecords.is_on() or bool(payrecords.purchase_started(rec["id"], rec.get("created", 0)))
    except Exception:       # an unreadable journal: it may have
        return True


def _seen(nonce: str, now_ms: int) -> bool:
    """True when this nonce was used before; remembers it otherwise."""
    path = store.spath("app-nonces.json")
    seen = {n: t for n, t in store.load_json(path, {}).items() if now_ms - t < 2 * WINDOW_MS}
    if nonce in seen:
        return True
    seen[nonce] = now_ms
    store.save_json(path, seen)
    return False


def device_label(req: dict) -> str:
    """The gateway's name for the device that carried a request (for the audit only)."""
    return re.sub(r"[^\w .()'-]", "", str(req.get("device_name") or ""), flags=re.UNICODE).strip()[:40]


def handle(ops, name: str, raw: bytes | None, channel: str = "gateway") -> dict:
    rid = name[:-5] if name.endswith(".json") else name
    try:
        req = json.loads((raw or b"").decode("utf-8"))
        payload_text = req["payload"]
        p = json.loads(payload_text)
        op, args = p["op"], p.get("args") or {}
        if not isinstance(args, dict) or op not in OPS or p.get("id") != rid or not ID_RE.match(rid):
            raise ValueError
        device = int(req.get("device") or 0)
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, RecursionError, AttributeError):
        ops.audit(rid[:24], "app", "app_rejected", "", "malformed request")
        return {"ok": False, "message": "malformed request"}
    label = device_label(req)
    who = f"app:{device}" + (f" {label}" if label else "")
    now_ms = int(ops.now() * 1000)
    try:
        if channel == "panel" and (type(p.get("device")) is not int or p["device"] != device):
            ops.audit(rid, who, "app_rejected", op, "signed for another device")
            raise Refused("this request was signed for another device")
        if not isinstance(p.get("ts"), int) or abs(now_ms - p["ts"]) > WINDOW_MS:
            raise Refused("this request is too old; try again")
        nonce = str(p.get("nonce") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", nonce) or _seen(nonce, now_ms):
            raise Refused("this request was used already")
        key, sig = str(req.get("key") or ""), str(req.get("sig") or "")
        if op == "device.enroll":
            return _enroll(ops, who, payload_text, key, sig, args)
        dev = next((d for d in devices() if d.get("key") == key), None)
        proven = bool(dev) and signed(payload_text, key, sig)
        if not proven and op not in UNSIGNED and not (op == "approval.tap" and channel == "panel"):
            ops.audit(rid, who, "app_rejected", op, "not signed by an enrolled phone")
            raise Refused("this phone is not set up for changes; set it up with your code first")
        if proven:                  # which phone (its enrolled name) and which gateway device carried it
            by = f"owner:phone:{dev['id']}" + (f" {dev['name']}" if dev.get("name") else "") + f" via {who}"
        else:
            by = who
        message = _run(ops, op, args, by, rid, (dev or {}).get("name") or label)
        res = {"ok": True, "message": message}
        if op in CONNECTOR_OPS:
            res["connector"] = connectapi.instruction(op, args)
        if op in SECRET_OPS:
            res["apply"] = "applied" if args.get("key") == logins.PROTON_KEY else "staged"
        return res
    except Refused as e:
        return {"ok": False, "message": str(e)}
    except connectapi.Refused as e:
        return {"ok": False, "message": str(e), "code": e.code}
    except ValueError as e:
        return {"ok": False, "message": str(e) or "not possible"}


def _enroll(ops, who: str, payload: str, key: str, sig: str, args: dict) -> dict:
    if not p256(key):
        raise Refused("not a valid phone key")
    if not signed(payload, key, sig):
        raise Refused("the request is not signed by the key it brings")
    ok, how = approval.verify(args.get("code"), ops.now())
    if not ok:
        ops.audit("-", who, "app_enroll_rejected", "", how)
        ops.after_wrong_code()
        raise Refused(f"not set up: {how}")
    fp = add_device(str(args.get("name") or "phone"), key, f"owner:{how}:{who}", ops.now())
    ops.audit("-", f"owner:{how}:{who}", "app_device_enrolled", "", f"{fp} {devices()[-1]['name']}")
    return {"ok": True, "message": "This phone is set up.", "device": fp}


def add_device(name: str, key: str, by: str, now: float | None = None) -> str:
    """Remember a device key (already proven: the owner's code with a self-signed request, or the
    host's shell). Returns its id."""
    if not p256(key):
        raise ValueError("not a P-256 public key (base64 SPKI)")
    fp = fingerprint(key)
    name = re.sub(r"[^\w .-]", "", name, flags=re.UNICODE)[:40] or "phone"
    items = [d for d in devices() if d.get("key") != key]
    items.append({"id": fp, "key": key, "name": name, "enrolled": int(time.time() if now is None else now), "by": by})
    store.save_json(store.spath("app-devices.json"), items)
    return fp


def _run(ops, op: str, a: dict, by: str, rid: str, device: str = "") -> str:
    if op in CONNECTOR_OPS:
        # decided here (signature and arguments); the gateway does it on the connector service and keeps the token
        ops.audit(rid, by, op.replace(".", "_") if op in connectapi.KEY_OPS | {connectapi.DEST_OP} | connectapi.COPY_OPS
                  else "connector_" + op.split(".")[1], "",
                  str(a.get("id") or "")[:40])
        connectapi.instruction(op, a)
        return "Confirmed. The server applies it now."
    if op in SECRET_OPS:
        if op in ("google.unlink", "slack.unlink"):
            label = str(a.get("label") or "")
            if not LABEL_RE.match(label):
                raise ValueError("no such account" if op == "google.unlink" else "no such workspace")
            prefix = "GOOGLE_REFRESH_TOKEN_" if op == "google.unlink" else "SLACK_USER_TOKEN_"
            key, value = prefix + label.upper(), None
        else:
            key = str(a.get("key") or "")
            value = secret_formats.normalise(key, a.get("value")) if op == "secret.set" else None
            if op == "secret.set" and key.startswith("GOOGLE_REFRESH_TOKEN_"):
                raise ValueError("a Google account's token is made by signing in with Google (Connect / Re-login)")
            if not KEY_RE.match(key) or not (key == logins.PROTON_KEY or key in _schema_keys()
                                             or SLACK_KEY_RE.match(key) or key in _wa_phone_keys()):
                raise ValueError("no such secret")
            if op == "secret.set" and (not isinstance(value, str) or not value or len(value) > MAX_VALUE_LEN
                                       or any(ord(ch) < 32 or ch in "\x7f  " for ch in value)):
                raise ValueError("that value cannot be saved (empty, too long or with control characters)")
            why = secret_formats.problem(key, value) if op == "secret.set" else ""
            if why:                     # e.g. a Slack token pasted as the Slack app's Client ID
                raise ValueError(f"not saved: {why}")
        if key == logins.PROTON_KEY:
            message = logins.change_proton(ops, value)
            ops.audit(rid, by, "app_proton_pass", "", "connected" if value else "disconnected")
            apply_state(rid, "applied", [key], message)
            return message
        stage_secrets({key: value}, rid, by, device)
        ops.audit(rid, by, "app_secret_staged", "", f"{key} {'set' if value else 'cleared'}")   # never the value
        if key.startswith("SLACK_USER_TOKEN_"):
            return ("Saved. Slack is checked and linked in a few seconds (the assistant is not restarted); "
                    "the web panel's Slack card shows the outcome.") if value else "Slack unlinked."
        if not secret_formats.restarts_assistant(key):
            return "Saved (the assistant is not restarted)." if value else "Removed (the assistant is not restarted)."
        return "Saved. The assistant restarts with it in a minute." if value else "Removed. The assistant restarts in a minute."
    if op == "grant.revoke":
        gid = str(a.get("grant") or "")
        if not approval.revoke_grant(gid):
            raise ValueError("no such permission")
        ops.audit(rid, by, "grant_revoked", "", gid[:8])
        return "Permission removed."
    if op == "card.save":
        return payments.apply_change(ops, {"op": "save", "card": _card(a.get("card"))}, by)
    if op == "pay.save":            # the panel's Change form at once: card (optional), limits, on/off
        change: dict = {"op": "save"}
        if a.get("card") not in (None, {}):
            change["card"] = _card(a.get("card"))
        for k in ("per_payment", "monthly"):
            if a.get(k) not in (None, ""):
                change[k] = str(a[k])
        if "enabled" in a:
            if not isinstance(a["enabled"], bool):
                raise ValueError("enabled is true or false")
            change["enabled"] = a["enabled"]
        if len(change) == 1:
            raise ValueError("nothing to change")
        return payments.apply_change(ops, change, by)
    if op == "card.delete":
        return payments.apply_change(ops, {"op": "delete"}, by)
    if op == "pay.limits":
        change = {"op": "save"}
        for k in ("per_payment", "monthly"):
            if a.get(k) not in (None, ""):
                change[k] = str(a[k])
        if len(change) == 1:
            raise ValueError("no limit given")
        return payments.apply_change(ops, change, by)
    if op == "pay.on":
        if not payments.card_public():
            raise ValueError("add a card first")
        payments.apply_change(ops, {"op": "save", "enabled": True}, by)
        return "Payments are ON."
    if op == "pay.off":
        return payments.apply_change(ops, {"op": "off"}, by)
    if op in ("selfadmin.lock", "selfadmin.unlock"):
        from .execute import locked
        from .ops import enabled
        if not enabled():
            raise ValueError("self-administration is switched off")
        if op == "selfadmin.lock":
            store.save_json(store.spath("locked.json"), {"at": int(ops.now()), "by": by})
            ops.audit(rid, by, "locked")
            return "Locked: every request is refused until you unlock."
        if approval.blocked():          # the web panel's code would be refused too: only the host's shell
            raise ValueError("approvals are blocked after wrong codes; run `scripts/selfadmin unlock` on the host")
        if not locked():
            return "It was not locked."
        ops.unlock(by)
        return "Unlocked."
    if op in ("approval.approve", "approval.always", "approval.deny", "approval.tap"):
        from .ops import enabled
        if not enabled():
            raise ValueError("self-administration is switched off")
        aid = str(a.get("id") or "")
        rec = store.load_record(aid) if verbs.ID_RE.match(aid) else None
        if not rec or rec.get("state") != "pending":
            raise ValueError("nothing like that is waiting (decided or expired)")
        if op == "approval.tap" and rec.get("verb") not in TAP:
            raise ValueError("this one needs your fingerprint: Settings, Secrets, Self-administration")
        decision = "approve" if op == "approval.tap" else op.removeprefix("approval.")
        purchase = rec.get("verb") == "purchase.confirm" and decision in ("approve", "always")
        try:
            state = ops.decide(rec, decision, None, by, a.get("digest"), proof=None if decision == "deny" else "tap" if op == "approval.tap" else "phone")
        except Refused:
            raise
        except ValueError as e:
            if purchase and _purchase_may_have_started(rec):
                raise ValueError(PAYMENT_UNCERTAIN) from e
            raise
        except Exception as e:
            if purchase and _purchase_may_have_started(rec):
                raise PurchaseError from e
            raise
        if state in ("done", "denied"):
            return "Approved and done." if state == "done" else "Denied."
        # `decide` changed this very record; the saved one, read below, may be missing or older.
        if purchase and rec.get("state") == "failed" and PAYMENT_UNCERTAIN in str(rec.get("message")):
            raise ValueError(rec["message"])
        rec = store.load_record(aid) or {}
        raise ValueError(f"not done ({state})" + (f": {rec['message']}" if rec.get("message") and state == "failed" else ""))
    if op == "device.forget":
        fp = str(a.get("device") or "")
        if not forget(fp):
            raise ValueError("no such phone")
        ops.audit(rid, by, "app_device_forgotten", "", fp)
        return "This phone can no longer make changes."
    raise ValueError("unknown change")


def _card(c) -> dict:
    if not isinstance(c, dict):
        raise ValueError("no card")
    card = {k: str(c.get(k) or "")[:120] for k in ("number", "exp", "cvc", "name")}
    addr = c.get("address") if isinstance(c.get("address"), dict) else {}
    card["address"] = {k: str(addr.get(k) or "")[:120] for k in ("line1", "line2", "city", "postal", "country")}
    return card


def _schema_keys() -> set[str]:
    return set(store.load_json(os.path.join(panel_data(), "schema.json"), {}))


def _wa_phone_keys() -> set[str]:
    """WHATSAPP_DECRYPTION_KEY_<number> of each phone after the first in WHATSAPP_NUMBERS as config/instance.env says
    now: the apps list these from the connector's phones at once, while schema.json has them only after the next
    refresh (a phone added from the app is not in it yet)."""
    numbers = os.environ.get("WHATSAPP_NUMBERS")
    if numbers is None:
        path = store.settings.env_path()
        try:
            numbers = store.settings.parse(path.read_text(encoding="utf-8"), str(path)).get("WHATSAPP_NUMBERS", "")
        except (OSError, ValueError):
            numbers = ""
    return set(secret_formats.whatsapp_number_keys(numbers))


def stage_secrets(changes: dict, rid: str = "", by: str = "", device: str = "") -> None:
    """Hand secret changes to scripts/apply-staged-secrets.py through a file only this user can
    write (the web panel's staging needs the owner's code; this one is proven already). `rid`
    names the request, so the applier can report on it (apply_state)."""
    path = store.spath("app-staged-secrets.json")
    cur = store.load_json(path, {})
    pending = cur.get("changes", {}) if isinstance(cur.get("changes"), dict) else {}
    pending.update(changes)
    requests = [r for r in cur.get("requests") or [] if isinstance(r, dict)][-50:]
    if rid:
        requests.append({"id": rid, "keys": sorted(changes), "by": by, "device": device})
    store.save_json(path, {"changes": pending, "ts": int(time.time()), "requests": requests})
    if rid:
        apply_state(rid, "staged", changes, "waiting for the host to apply it")
    ops_host_start("secrets-apply.service")


def ops_host_start(unit: str) -> None:
    """Starts a host's systemd user unit at once, where there is one. In the stack (STACK_LAYOUT=hardened) this runs in
    the selfadmin container, which has no systemd: the scheduler's job of the same name (config/jobs.toml) picks the
    staged file up within a minute, so there is nothing to start here (2026-12-07: `systemctl` missing in the container
    made a saved key answer "internal error FileNotFoundError")."""
    if os.environ.get("SELFADMIN_NOTIFY") == "outbox" or store.cfg("STACK_LAYOUT", "legacy") == "hardened" \
            or not shutil.which("systemctl"):
        return
    try:
        subprocess.run(["systemctl", "--user", "start", "--no-block", unit], check=False, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        pass                    # staged all the same: the change waits for the host's next apply


# ----------------------------------------------------------------------------- what the app shows

def view(ops, pending: list[dict]) -> dict:
    panel = os.path.dirname(store.panel_dir())
    status = store.load_json(os.path.join(panel, "status.json"), {})
    schema = store.load_json(os.path.join(panel, "schema.json"), {})
    accounts = store.load_json(os.path.join(panel, "google-accounts.json"), {})
    secrets = [{"key": k, "description": (schema.get(k) or {}).get("description", ""),
                "required": bool((schema.get(k) or {}).get("required")), "set": bool((status.get(k) or {}).get("set"))}
               for k in (list(schema) or list(status)) if not k.startswith("GOOGLE_REFRESH_TOKEN_")]
    if field := logins.proton_field():
        secrets.append(field)
    google = [{"label": label, "email": meta.get("email", ""), "linked_at": meta.get("linked_at", 0),
               "linked": bool((status.get("GOOGLE_REFRESH_TOKEN_" + label.upper()) or {}).get("set"))}
              for label, meta in sorted(accounts.items())]
    s = payments.settings()
    pay = {"enabled": s["enabled"], "card": payments.card_public(),
           "limits": {k: s[k] for k in payments.DEFAULT_LIMITS},
           "spent": payments.month_spent(ops.now(), s["currency"]),
           "log": [{k: e.get(k) for k in ("at", "ref", "event", "site", "amount", "currency", "result", "why")
                    if e.get(k) not in (None, "")} for e in payments.log_entries()[-40:]][::-1]}
    waiting = []
    for item in pending:
        w = {k: item.get(k) for k in ("id", "verb", "sentence", "reason", "tier", "expires", "digest", "error", "purchase",
                                      "module")
             if item.get(k) not in (None, "")}
        if item.get("diff"):
            w["summary"] = item.get("summary")
            try:
                with open(os.path.join(store.panel_dir(), "diffs", f"{item['diff']}.diff"), encoding="utf-8",
                          errors="replace") as f:
                    w["diff"] = f.read(120_000)
            except OSError:
                w["diff"] = ""
        waiting.append(w)
    from .execute import panel_url
    return {"generated": int(ops.now()), "panel": panel_url(), "devices": [{k: d.get(k) for k in ("id", "name", "enrolled")} for d in devices()],
            "secrets": secrets, "google": google, "grants": approval.grants(), "payments": pay,
            "selfadmin": {"enabled": True, "locked": False, "pending": waiting}}


def publish_devices() -> None:
    """The enrolled phones and Macs for the panel's internal API (the gateway checks a signature
    before it carries a request; the host checks it again). Public keys only."""
    if not ensure_panel_dirs():
        return
    items = [{k: d.get(k) for k in ("id", "name", "enrolled", "key")} for d in devices()]
    with panel_jail() as box:
        box.write("devices.json", json.dumps(items, ensure_ascii=False).encode("utf-8"))


def publish(ops, pending: list[dict], enabled: bool, locked: bool) -> None:
    try:
        publish_devices()
    except OSError as e:
        ops.audit("-", "host", "error", "", f"panel devices: {type(e).__name__}")
    if not os.path.isdir(secure_dir()):
        return
    v = view(ops, pending)
    v["selfadmin"].update(enabled=enabled, locked=locked)
    data = json.dumps(ops.redactor.deep(v), ensure_ascii=False).encode("utf-8")
    d = secure_dir()
    top = store.Jail(os.path.dirname(d), os.path.basename(d))
    try:
        top.write("view.json", data)
    finally:
        top.close()


def process(ops) -> int:
    """Requests from the apps, once, from both ways in. Returns how many were consumed."""
    done = 0
    if os.path.isdir(os.path.dirname(secure_dir())):
        ensure_dirs()
        with jail("requests") as inbox, jail("results") as outbox:
            done += _drain(ops, inbox, outbox, "gateway", 600)
    if ensure_panel_dirs():
        with panel_jail("requests") as inbox, panel_jail("results") as outbox:
            done += _drain(ops, inbox, outbox, "panel", KEEP_PANEL_S)
        with panel_jail("apply") as box:
            _sweep(box, KEEP_PANEL_S)
    return done


def _drain(ops, inbox, outbox, channel: str, keep_s: int) -> int:
    done = 0
    for name in inbox.names()[:20]:
        raw = inbox.read(name, MAX_BYTES)
        inbox.remove(name)
        try:
            res = handle(ops, name, raw, channel)
        except PurchaseError as e:             # logged like any other error, under its own type
            ops.audit(name[:24], "app", "error", "", type(e.__cause__).__name__)
            res = {"ok": False, "message": PAYMENT_UNCERTAIN}
        except Exception as e:                 # one bad request must not stop the service
            ops.audit(name[:24], "app", "error", "", type(e).__name__)
            res = {"ok": False, "message": f"internal error ({type(e).__name__}); nothing was changed"}
        res["at"] = int(ops.now())
        outbox.write(name, json.dumps(ops.redactor.deep(res), ensure_ascii=False).encode("utf-8"))
        done += 1
    _sweep(outbox, keep_s)                     # results nobody fetched
    return done


def _sweep(box, keep_s: int) -> None:
    for name in box.names():
        try:
            if time.time() - os.stat(name, dir_fd=box.fd, follow_symlinks=False).st_mtime > keep_s:
                box.remove(name)
        except OSError:
            pass
