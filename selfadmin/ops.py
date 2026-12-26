# SPDX-License-Identifier: AGPL-3.0-only
"""The host-side ops service: reads the assistant's requests, asks the owner, executes, records.

One pass (`process`) is what the systemd path unit starts when a request or a decision file
appears; `serve` repeats it in the packaged stack's `selfadmin` container.

Order of the gates for every request, each of which the assistant cannot move:
  1. the switch       SELFADMIN=on in config/instance.env (read-only in its container)
  2. the lock         a file in the state directory; anyone may lock, only the owner unlocks
  3. the shape        selfadmin/verbs.py: fixed verbs, strict fields
  4. the rate limit
  5. the approval     selfadmin/approval.py: a code only the owner's phone and this host know
Then execution with snapshot, health check and rollback (selfadmin/execute.py), an audit line,
and a result file the assistant reads.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets as pysecrets
import sys
import time
import urllib.request

from . import appops, approval, codeprop, execute, logins, modcare, payments, store, verbs
from .execute import Host, Refused
from .redact import Redactor

RESULT_CAP = 80_000
MAX_FILES_PER_PASS = 60
READS_PER_HOUR = 240
LINKS_PER_HOUR = 6          # each one is a message to the owner
PROPOSALS_PER_HOUR = 4
KEEP_RECORDS_S = 30 * 86400
KEEP_RESULTS_S = 7 * 86400
DECISION_KEYS = {"action", "id", "decision", "digest", "code", "user", "ts", "grant", "payments"}


def enabled() -> bool:
    return store.cfg("SELFADMIN", "off") == "on"


def secret_literals() -> list[str]:
    """Every secret value this process could read, to be masked wherever it might surface."""
    out = [os.environ.get(k, "") for k in ("TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")]
    for name in ("secrets.env", ".env"):
        try:
            with open(os.path.join(store.ROOT, name), encoding="utf-8") as f:
                for line in f.read().split("\n"):
                    m = re.match(r"^[A-Z][A-Z0-9_]*=(.*)$", line)
                    if m:
                        out.append(m.group(1).strip().strip('"').strip("'"))
        except OSError:
            pass
    try:
        with open(approval.secret_path(), encoding="ascii") as f:
            out.append(f.read().strip())
    except OSError:
        pass
    return out


def _bot_token() -> str:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if token:
        return token
    try:
        with open(os.path.join(store.ROOT, "secrets.env"), encoding="utf-8") as f:
            m = re.search(r"^TELEGRAM_BOT_TOKEN=(.*)$", f.read(), re.M)
            return m.group(1).strip().strip('"') if m else ""
    except OSError:
        return ""


class Ops:
    def __init__(self, host: Host | None = None, now=time.time):
        self.host = host or Host()
        self.now = now
        self.redactor = Redactor(secret_literals())
        self.current: dict | None = None

    # ------------------------------------------------------------------ outputs
    def audit(self, rid: str, actor: str, event: str, verb: str = "", detail: str = "") -> None:
        store.audit(self.redactor, rid, actor, event, verb, detail)

    def ask(self, text: str, buttons: list[tuple[str, str]], photo: str | None = None) -> bool:
        """A request for his approval. A panel only this machine can open is no use as a link on his phone: then the
        message says where the app has it (the gateway puts it in his Inbox, suslik/src/approvals.js)."""
        if execute.panel_url().startswith("http://127.0.0.1"):
            text, buttons = text + "\nApprove or deny it in the Suslik app: it is in your Inbox.", []
        return self.notify(text, buttons, photo=photo)

    def notify(self, text: str, buttons: list[tuple[str, str]], photo: str | None = None) -> bool:
        """One message to the owner, from the host itself (not through the assistant). In
        `outbox` mode it is written to a file instead; nothing is sent. `photo` is the path of a
        PNG sent first (a screenshot the host took itself)."""
        text = self.redactor.text(text)
        if not all(url.startswith("https://") for _, url in buttons):
            text += "".join(f"\n{label}: {url}" for label, url in buttons)      # Telegram buttons need https
            buttons = []
        if store.cfg("SELFADMIN_NOTIFY", "telegram") != "telegram":
            item = {"text": text, "buttons": buttons}
            if photo:
                item["photo"] = photo
            store.save_json(store.spath("outbox", f"{int(self.now() * 1000)}-{pysecrets.token_hex(3)}.json"), item)
            return False
        token, chat = _bot_token(), store.cfg("TELEGRAM_OWNER_ID")
        if not token or not chat:
            return False
        if photo:
            self._send_photo(token, chat, photo)
        body = {"chat_id": chat, "text": text[:3900], "disable_web_page_preview": True}
        if buttons:
            body["reply_markup"] = {"inline_keyboard": [[{"text": label, "url": url}] for label, url in buttons]}
        root = (store.cfg("TELEGRAM_API_ROOT") or "https://api.telegram.org").rstrip("/")
        try:
            req = urllib.request.Request(f"{root}/bot{token}/sendMessage", data=json.dumps(body).encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=20).close()
            return True
        except Exception as e:      # the address holds the token: report the kind of error only
            self.audit("-", "host", "notify_failed", "", type(e).__name__)
            return False

    def _send_photo(self, token: str, chat: str, path: str) -> None:
        try:
            with open(path, "rb") as f:
                png = f.read(9_000_000)
            boundary = pysecrets.token_hex(12)
            body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat}\r\n"
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"page.png\"\r\n"
                    "Content-Type: image/png\r\n\r\n").encode() + png + f"\r\n--{boundary}--\r\n".encode()
            root = (store.cfg("TELEGRAM_API_ROOT") or "https://api.telegram.org").rstrip("/")
            req = urllib.request.Request(f"{root}/bot{token}/sendPhoto", data=body,
                                         headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
            urllib.request.urlopen(req, timeout=30).close()
        except Exception as e:      # the address holds the token: report the kind of error only
            self.audit("-", "host", "notify_failed", "", "photo " + type(e).__name__)

    def write_result(self, rec: dict) -> None:
        out = {k: rec.get(k) for k in ("state", "ok", "message", "data", "expires") if rec.get(k) is not None}
        out = self.redactor.deep(out)
        out.update(id=rec["id"], verb=rec.get("verb", ""))
        blob = json.dumps(out, ensure_ascii=False, indent=1)
        if len(blob) > RESULT_CAP:
            out["data"] = {"truncated": "the result was too large; ask for less (fewer lines, a shorter period)"}
            blob = json.dumps(out, ensure_ascii=False, indent=1)
        with store.gateway_jail("results") as jail:
            jail.write(f"{rec['id']}.json", blob.encode("utf-8"))

    def finish(self, rec: dict, state: str, ok: bool, message: str, data=None, persist: bool = True) -> None:
        rec.update(state=state, ok=ok, message=message, finished=int(self.now()))
        if data is not None:
            rec["data"] = self.redactor.deep(data)
        if persist:
            store.save_record(rec)
        self.write_result(rec)

    # ------------------------------------------------------------------ requests
    def _reply(self, rid: str | None, verb: str, state: str, message: str, event: str) -> None:
        self.audit(rid or "-", "assistant", event, verb, message)
        if rid:
            self.finish({"id": rid, "verb": verb}, state, False, message, persist=False)

    def _over_limit(self, verb: str, tier: str) -> str:
        hour_ago = self.now() - 3600
        recent = [r for r in store.records() if r.get("created", 0) > hour_ago]
        pol = execute.policy()
        if tier == "read":
            return "too many read requests in the last hour" if len([r for r in recent if r.get("tier") == "read"]) >= READS_PER_HOUR else ""
        # pay.summary spends the change slot. Redeeming that single-use summary
        # can never create a second purchase, even after a delayed approval.
        # Don't lock out its owner with the assistant's own failed polls.
        if verb == "pay.fill":
            return ""
        changes = [r for r in recent if r.get("tier") != "read" and r.get("verb") != "pay.fill"]
        if len(changes) >= int(pol["changes_per_hour"]):
            return "too many requests in the last hour; wait, or ask the owner"
        if verb == "code.propose" and len([r for r in changes if r.get("verb") == verb]) >= PROPOSALS_PER_HOUR:
            return "too many code proposals in the last hour"
        if tier == "link" and len([r for r in changes if r.get("tier") == "link"]) >= LINKS_PER_HOUR:
            return "too many links were sent to the owner in the last hour"
        if tier in verbs.NEEDS_APPROVAL and \
                len([r for r in store.records() if r.get("state") == "pending"]) >= int(pol["max_pending"]):
            return "too many requests are already waiting for the owner; cancel one or wait"
        return ""

    def handle_request(self, name: str, raw: bytes | None) -> None:
        stem = name[:-5]
        rid = stem if verbs.ID_RE.match(stem) else None
        if raw is None:
            return self._reply(rid, "", "rejected", "the request file is not a small regular file", "rejected")
        try:
            req = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            return self._reply(rid, "", "rejected", "the request is not valid JSON", "rejected")
        if not isinstance(req, dict) or req.get("id") != rid or rid is None:
            return self._reply(rid, "", "rejected", "the file name must be <id>.json for the id inside it", "rejected")
        verb_name = req.get("verb") if isinstance(req.get("verb"), str) and req.get("verb") in verbs.VERBS else ""
        request_hash = hashlib.sha256(json.dumps(req, sort_keys=True).encode("utf-8")).hexdigest()
        known = store.load_record(rid)
        if known:
            if known.get("request_hash") == request_hash:
                self.write_result(known)          # the same request again: same answer, nothing runs twice
            else:
                self.audit(rid, "assistant", "id_reused", verb_name, "a different request under a known id was ignored")
            return
        if not enabled():
            return self._reply(rid, verb_name, "disabled", "Self-administration is switched off on this installation. "
                               "Only the owner can switch it on, on the host. Tell them plainly.", "refused_disabled")
        if execute.locked():
            return self._reply(rid, verb_name, "locked", "Self-administration is locked. Only the owner can unlock it "
                               "(panel, or `scripts/selfadmin unlock` on the host).", "refused_locked")
        try:
            verb, args, reason = verbs.validate(req, execute.context(self.host, verb_name))
        except verbs.Invalid as e:
            return self._reply(rid, verb_name, "rejected", str(e), "rejected")
        # Nothing that looks like a credential is stored, shown to the owner or logged: the
        # reason is masked, and an argument that would be masked rejects the request.
        reason = self.redactor.text(reason)
        if self.redactor.deep(verbs.public_args(args)) != verbs.public_args(args):
            return self._reply(rid, verb, "rejected", "an argument looks like a credential or an address; "
                               "secrets never go through me (secret.request gives the owner the app page for it)", "rejected")
        tier = verbs.VERBS[verb].tier
        over = self._over_limit(verb, tier)
        if over:
            return self._reply(rid, verb, "rate_limited", over, "rate_limited")
        rec = {"id": rid, "verb": verb, "args": verbs.public_args(args), "reason": reason, "tier": tier,
               "digest": verbs.digest(verb, args), "request_hash": request_hash, "created": int(self.now()),
               "state": "received"}
        if tier not in verbs.NEEDS_APPROVAL:
            store.save_record(rec)
            return self.execute(rec, args, "assistant:no-approval-needed")
        if rec["args"] != args:
            return self._reply(rid, verb, "rejected", "an argument is too long for a request that needs approval", "rejected")
        try:
            evidence = self.precheck(verb, args, rid)
        except Refused as e:
            return self._reply(rid, verb, "failed", str(e), "refused")
        # Within the owner's own per-site limit, a purchase needs no approval, unless an earlier payment or purchase
        # on that site may have gone through (payment records): then the owner sees it, with the warning.
        if verb == "purchase.confirm" and logins.under_limit(args, evidence or {}) \
                and not logins.open_warning((evidence or {}).get("site", "")):
            store.save_record(rec)               # within the owner's own per-site limit
            return self.execute(rec, args, f"limit:{evidence.get('site')}")
        kind = verbs.kind_of(verb, args)
        grant = approval.find_grant(kind) if kind and execute.policy()["always_allow"] == "on" else None
        if grant:
            approval.use_grant(grant["id"])
            store.save_record(rec)
            return self.execute(rec, args, f"grant:{grant['id']}")
        minutes = int(execute.policy()["expiry_minutes"])
        if verb == "purchase.confirm":
            minutes = min(minutes, 15)           # a checkout page does not wait long either
        expires = int(self.now()) + 60 * minutes
        if verb == "code.apply":                 # bound to one tested change: it waits as long as that is valid
            expires = max(expires, int(codeprop.load(args["proposal"])["created"]) + codeprop.MAX_AGE_S)
        rec.update(state="pending", expires=expires)
        self.finish(rec, "pending", False, "Waiting for the owner's approval. They got one message with the request "
                    "and approve or deny it in their panel. I cannot approve it and must not ask for the code. "
                    "Ask again with the same id to see the outcome.")
        self.audit(rid, "assistant", "requested", verb, self._detail(rec))
        self.ask_owner(rec)

    def precheck(self, verb: str, args: dict, rid: str | None = None, again: bool = False):
        """Refuse before the owner is bothered what could never run. For a purchase, the host's
        own look at the page (stored, and returned); after approval it is not taken again: the
        click itself checks that the page is still the one the owner saw."""
        if verb == "login":
            logins.precheck_login(args)
        elif verb == "purchase.confirm":
            if again:
                return None
            return logins.precheck_purchase(rid, args)
        elif verb == "code.apply":
            codeprop.precheck_apply(args["proposal"], self.now())
        elif verb == "update.apply":
            execute.precheck_update(args)
        elif verb in modcare.VERBS_OF_MODULES:
            modcare.precheck(verb, args, self.host)
        elif verb == "undo":
            undo = store.load_json(store.spath("undo", f"{args['id']}.json"), None)
            if not undo or undo.get("undone") or undo.get("kind") == "none":
                raise Refused("there is nothing to undo for this request id")

    @staticmethod
    def _detail(rec: dict) -> str:
        return " ".join(f"{k}={v}" for k, v in rec.get("args", {}).items())

    def ask_owner(self, rec: dict) -> None:
        verb, args = rec["verb"], rec["args"]
        name = store.cfg("BOT_NAME", "The assistant")
        if verb == "purchase.confirm":
            ev = store.load_json(logins.evidence_path(rec["id"]), {})
            url = f"{execute.panel_url()}/selfadmin?r={rec['id']}"
            shot = logins.shot_path(rec["id"])
            self.ask(logins.owner_message(name, rec, ev), [("Approve", url + "&d=approve"), ("Deny", url + "&d=deny")],
                     photo=shot if os.path.exists(shot) else None)
            return
        lines = [f"🔐 {name} asks to {verbs.sentence(verb, args)}.",
                 f"Request: {verb} {json.dumps(args, ensure_ascii=False)}",
                 f"Why (the assistant's own words, not verified): “{rec.get('reason', '')[:300]}”"]
        extra = ""
        if verb == "code.apply":
            s = codeprop.summary_for_owner(args["proposal"]) or {}
            extra = f" · {s.get('title', '')} · {s.get('diffstat', '')} in {len(s.get('files', {}))} file(s) · tests {s.get('tests', '?')}"
        if verb in modcare.VERBS_OF_MODULES:
            line, _ = modcare.card(verb, args, rec["id"], self)
            if line:
                lines.append(f"Change: {line[:400]}")
        lines.append(f"Risk: {rec['tier']}{extra}. {approval.expires_in(rec['expires'])}. "
                     f"Id {rec['id'][:8]}.")
        url = f"{execute.panel_url()}/selfadmin?r={rec['id']}"
        buttons = [("Approve", url + "&d=approve"), ("Deny", url + "&d=deny")]
        if verbs.kind_of(verb, args) and execute.policy()["always_allow"] == "on":
            buttons.append(("Always allow this kind", url + "&d=always"))
        self.ask("\n".join(lines), buttons)

    @staticmethod
    def _error_message(rec: dict, verb: str, args: dict, e: Exception) -> str:
        """The answer to an unexpected error. For a payment, purchase or payment check it says the payment may have
        gone through, unless the host knows nothing started: a payment summary of this very reference still waiting,
        or with payment records on, nothing written to the journal for it yet. Only reads; any doubt is uncertain."""
        general = f"internal error ({type(e).__name__}); nothing more was done"
        uncertain = f"internal error ({type(e).__name__}). {execute.PAYMENT_UNCERTAIN}"
        if verb not in ("purchase.confirm", "pay.fill", "pay.check"):
            return general
        from . import payrecords
        try:
            if verb == "purchase.confirm":
                if payrecords.is_on() and not payrecords.purchase_started(rec["id"], rec.get("created", 0)):
                    return general
                return uncertain
            saved = payments.load_rec(args["ref"])
            if not isinstance(saved, dict) or saved.get("ref") != args["ref"]:
                return uncertain
            state = saved.get("state")
            if verb == "pay.check" and state in payrecords.FINAL:     # a check only reads the page of a closed one
                return general
            if verb == "pay.fill" and (state == "awaiting" or (
                    state == "filling" and saved.get("records") and payrecords.is_on()
                    and not any(x.get("ref") == args["ref"] and x.get("event") == "started" for x in payrecords.journal()))):
                return general
        except Exception:       # an unreadable record or journal: the first error is still the one reported
            pass
        return uncertain

    def execute(self, rec: dict, args: dict, approved_by: str) -> None:
        self.current = rec
        rec["approved_by"] = approved_by
        verb = rec["verb"]
        try:
            message, data, undo = execute.table()[verb](self, args)
        except Refused as e:
            self.finish(rec, "failed", False, str(e))
            self.audit(rec["id"], approved_by, "failed", verb, f"{self._detail(rec)} :: {e}")
            return
        except Exception as e:                                    # a bug must not stop the service
            self.finish(rec, "failed", False, self._error_message(rec, verb, args, e))
            self.audit(rec["id"], approved_by, "error", verb, f"{type(e).__name__}: {e}")
            return
        if undo is not None:
            store.save_json(store.spath("undo", f"{rec['id']}.json"), {**undo, "verb": verb, "at": int(self.now())})
        self.finish(rec, "done", True, message or "done", data)
        if verbs.VERBS[verb].tier != "read":
            self.audit(rec["id"], approved_by, "executed", verb, self._detail(rec))

    # ------------------------------------------------------------------ decisions
    def handle_decision(self, raw: bytes | None) -> None:
        try:
            d = json.loads((raw or b"").decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            d = None
        if not isinstance(d, dict) or set(d) - DECISION_KEYS:
            return self.audit("-", "panel", "decision_rejected", "", "malformed decision file")
        user = "panel:" + re.sub(r"[^A-Za-z0-9_.@-]", "_", str(d.get("user") or "?"))[:40]
        action = d.get("action")
        if not enabled():
            return self.audit("-", user, "decision_ignored", "", "self-administration is switched off")
        if action == "revoke":
            ok = approval.revoke_grant(str(d.get("grant") or ""))
            return self.audit("-", user, "grant_revoked" if ok else "decision_rejected", "", str(d.get("grant"))[:8])
        if action == "payments":         # the owner's card, limits, kill switch (selfadmin/payments.py)
            return payments.apply_panel(self, d, user)
        if action == "lock":
            store.save_json(store.spath("locked.json"), {"at": int(self.now()), "by": user})
            return self.audit("-", user, "locked")
        if action == "unlock":
            ok, how = approval.verify(d.get("code"), self.now())
            if ok:
                self.unlock(f"owner:{how}:{user}")
            else:
                self.audit("-", user, "unlock_rejected", "", how)
                self.after_wrong_code()
            return
        if action != "decide":
            return self.audit("-", user, "decision_rejected", "", "unknown action")
        rec = store.load_record(str(d.get("id") or "")) if verbs.ID_RE.match(str(d.get("id") or "")) else None
        if not rec or rec.get("state") != "pending":
            return self.audit(str(d.get("id"))[:24], user, "decision_ignored", "", "no such waiting request")
        self.decide(rec, d.get("decision"), d.get("code"), user, d.get("digest"))

    def decide(self, rec: dict, decision, code, user: str, digest, shell: bool = False, proof: str | None = None) -> str:
        """Apply the owner's decision to a waiting request; returns what happened."""
        rid, verb = rec["id"], rec["verb"]
        if self.now() > rec.get("expires", 0):
            self.expire(rec)
            return "expired"
        if execute.locked():
            self.audit(rid, user, "decision_ignored", verb, "locked")
            return "locked"
        if not shell and digest != rec["digest"]:
            self.audit(rid, user, "approval_rejected", verb, "the decision names a different request content")
            return "rejected"
        if decision == "deny":
            self.finish(rec, "denied", False, "The owner denied this request. Do not ask again unless they tell you to.")
            self.audit(rid, user, "denied", verb, self._detail(rec))
            return "denied"
        if decision not in ("approve", "always"):
            self.audit(rid, user, "decision_rejected", verb, "unknown decision")
            return "rejected"
        kind = verbs.kind_of(verb, rec["args"])
        if decision == "always" and (not kind or execute.policy()["always_allow"] != "on"):
            self.audit(rid, user, "approval_rejected", verb, "always-allow is not offered for this request")
            return "rejected"
        if shell:
            how = "host-shell"
        elif proof:                     # proven before this call (the owner's phone key: appops)
            how = proof
        else:
            ok, how = approval.verify(code, self.now())
            if not ok:
                rec["approval_error"] = how
                store.save_record(rec)
                self.audit(rid, user, "approval_rejected", verb, how)
                self.after_wrong_code()
                return "rejected"
        try:        # the world may have changed while the request waited
            req = {"id": rid, "verb": verb, "args": rec["args"], "reason": rec.get("reason", "")}
            _, args, _ = verbs.validate(req, execute.context(self.host, verb))
            self.precheck(verb, args, rid, again=True)
        except (verbs.Invalid, Refused) as e:
            self.finish(rec, "failed", False, f"approved, but no longer possible: {e}")
            self.audit(rid, user, "failed", verb, str(e))
            return "failed"
        by = user if user.startswith("owner:") else f"owner:{how}:{user}"
        self.audit(rid, by, "approved", verb, self._detail(rec) + (" (always)" if decision == "always" else ""))
        if decision == "always":
            g = approval.add_grant(kind, by, rid)
            self.audit(rid, by, "grant_added", verb, f"{g['id']} {kind}")
        rec.pop("approval_error", None)
        self.execute(rec, args, by)
        return rec.get("state", "?")

    def after_wrong_code(self) -> None:
        """Five wrong codes in a row: lock, tell the owner once, and accept no code until they
        reset it from the host's shell. Somebody is guessing, or the app is out of step."""
        if approval.blocked() and not execute.locked():
            store.save_json(store.spath("locked.json"), {"at": int(self.now()), "by": "wrong-codes"})
            self.audit("-", "host", "locked", "", "five wrong approval codes in a row")
            self.notify("⛔ Five wrong approval codes in a row. Self-administration is locked and accepts no "
                        "code until you run `scripts/selfadmin unlock` on the server. If that was not you "
                        "mistyping, something is guessing codes: look at `scripts/selfadmin audit`.", [])

    def expire(self, rec: dict) -> None:
        self.finish(rec, "expired", False, "Nobody approved this request in time; it was dropped. "
                    "Ask the owner before sending it again.")
        self.audit(rec["id"], "host", "expired", rec["verb"], self._detail(rec))

    def unlock(self, by: str) -> None:
        try:
            os.remove(store.spath("locked.json"))
        except OSError:
            pass
        if by == "owner:host-shell":
            approval.reset()
        self.audit("-", by, "unlocked")

    # ------------------------------------------------------------------ one pass
    def sweep(self) -> None:
        now = self.now()
        for rec in store.records():
            if rec.get("state") == "pending" and now > rec.get("expires", 0):
                self.expire(rec)
            elif rec.get("state") != "pending" and now - rec.get("created", now) > KEEP_RECORDS_S:
                try:
                    os.remove(store.record_path(rec["id"]))
                except OSError:
                    pass
        codeprop.sweep(self)
        try:
            with store.gateway_jail("results") as jail:
                for name in jail.names():
                    try:
                        if now - os.stat(name, dir_fd=jail.fd, follow_symlinks=False).st_mtime > KEEP_RESULTS_S:
                            jail.remove(name)
                    except OSError:
                        pass
        except OSError:
            pass

    def publish(self) -> None:
        """What the approval page shows. Written for the panel, which holds nothing else."""
        pending = []
        for rec in store.records():
            if rec.get("state") != "pending":
                continue
            item = {"id": rec["id"], "verb": rec["verb"], "args": rec["args"],
                    "sentence": verbs.sentence(rec["verb"], rec["args"]), "reason": rec.get("reason", ""),
                    "tier": rec["tier"], "expires": rec.get("expires", 0), "digest": rec["digest"],
                    "can_always": bool(verbs.kind_of(rec["verb"], rec["args"])) and execute.policy()["always_allow"] == "on",
                    "error": rec.get("approval_error", "")}
            if rec["verb"] == "purchase.confirm":
                ev = store.load_json(logins.evidence_path(rec["id"]), {})
                item["purchase"] = {"site": ev.get("site"), "url": ev.get("url"), "button": ev.get("text"),
                                    "amount_seen": ev.get("amount_seen"), "amounts": ev.get("amounts", []),
                                    "shot": os.path.exists(logins.shot_path(rec["id"]))}
            if rec["verb"] == "code.apply":
                item["summary"] = codeprop.summary_for_owner(rec["args"]["proposal"])
                item["diff"] = rec["args"]["proposal"]
            if rec["verb"] in modcare.VERBS_OF_MODULES:
                line, diff = modcare.card(rec["verb"], rec["args"], rec["id"], self)
                item["module"] = modcare.module_of(rec["verb"], rec["args"])
                if line:
                    item["summary"] = {"title": line}
                if diff:
                    item["diff"] = diff
            pending.append(item)
        try:            # a screenshot stays on the panel only while its request waits
            for name in os.listdir(os.path.join(store.panel_dir(), "shots")):
                if name.endswith(".png") and name[:-4] not in {p["id"] for p in pending}:
                    os.remove(os.path.join(store.panel_dir(), "shots", name))
        except OSError:
            pass
        view = {"generated": int(self.now()), "enabled": enabled(), "locked": execute.locked(),
                "mode": approval.mode(), "enrolled": approval.enrolled(), "pending": pending,
                "grants": approval.grants(), "audit": store.audit_tail(12)}
        if field := logins.proton_field():
            view["proton_pass"] = field
        store.save_json(os.path.join(store.panel_dir(), "view.json"), self.redactor.deep(view))
        try:
            payments.publish(self)
        except Exception as e:          # the payments page must not stop the approval page
            self.audit("-", "host", "error", "", f"payments view: {type(e).__name__}")
        modcare.publish(pending)
        try:
            appops.publish(self, pending, enabled(), execute.locked())
        except Exception as e:          # nor the phone's view
            self.audit("-", "host", "error", "", f"app view: {type(e).__name__}")

    def process(self) -> int:
        """Handle everything that is waiting. Returns how many files were consumed."""
        store.ensure_dirs()
        done = 0
        with store.Lock():
            self.sweep()
            with store.gateway_jail("requests") as inbox:
                names = inbox.names()
                for name in names[:MAX_FILES_PER_PASS]:
                    raw = inbox.read(name, store.MAX_REQUEST_BYTES)
                    inbox.remove(name)
                    try:
                        self.handle_request(name, raw)
                    except OSError:
                        raise                               # a directory is not what it should be: stop
                    except Exception as e:                  # one bad request must not stop the service
                        self.audit(name[:24], "host", "error", "", type(e).__name__)
                    done += 1
                if len(names) > MAX_FILES_PER_PASS:
                    for name in names[MAX_FILES_PER_PASS:]:
                        inbox.remove(name)
                    self.audit("-", "host", "flood_dropped", "", f"{len(names) - MAX_FILES_PER_PASS} request files dropped unread")
                for name in os.listdir(inbox.fd):          # anything that is not a request file
                    if not name.endswith(".json") or name.startswith("."):
                        try:
                            if time.time() - os.stat(name, dir_fd=inbox.fd, follow_symlinks=False).st_mtime > 60:
                                inbox.remove(name)
                        except OSError:
                            pass
            with store.decisions_jail() as box:
                for name in box.names()[:MAX_FILES_PER_PASS]:
                    raw = box.read(name, store.MAX_DECISION_BYTES)
                    box.remove(name)
                    self.handle_decision(raw)
                    done += 1
            try:                        # the owner's phone (Settings → Secrets & payments)
                done += appops.process(self)
            except OSError as e:
                self.audit("-", "host", "error", "", f"app requests: {type(e).__name__}")
            self.publish()
        return done


# ----------------------------------------------------------------------------- command line

USAGE = """usage: scripts/selfadmin <command>

  status                 switch, lock, approval method, what is waiting
  on | off               the kill switch (SELFADMIN in config/instance.env)
  enroll [--force]       create the approval secret; prints the path of a private file with
                         the address to add to your authenticator app
  devices [forget ID]    phones that may change secrets, the card, limits and approve (the app)
  devices add NAME KEY   enroll a device key from this shell (being here is the proof): KEY is the
                         base64 SPKI of a P-256 public key; prints its id
  pending                requests waiting for you
  approve ID | deny ID   decide from this shell (being here is the proof; no code asked)
  grants | revoke ID     standing "always allow" grants
  undo REQUEST-ID        put back what one request changed
  lock | unlock          refuse everything / accept requests again
  audit [N]              the last N audit lines
  update [VERSION] [--rehearse-only] | update --rebuild [--restore=DIR]
                         update the gateway (OpenClaw) to the latest stable release or VERSION, in the
                         foreground: build with the patches, rehearse on a copy, switch when idle,
                         verify, roll back on failure. --rehearse-only stops before the switch
  purchase-limit SITE AMOUNT CUR | SITE off
                         pay without asking up to AMOUNT on SITE (default: always ask)
  purchase-limits        the limits set
  process                handle waiting requests and decisions once (what the unit runs)
  serve                  the same, forever (what the container runs)
"""


def beat() -> None:
    """Mark a finished pass: the container's health check (stack/compose.yml) reads this file's age."""
    path = os.path.join(store.state_dir(), "heartbeat")
    with open(path, "a", encoding="utf-8"):
        os.utime(path, None)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "status"
    ops = Ops()
    if cmd == "process":
        try:
            for _ in range(20):
                if ops.process() == 0:
                    break
        except OSError as e:     # e.g. the request directory was replaced by a link: stop, loudly
            print(f"selfadmin: {type(e).__name__}: a directory is not usable; nothing was processed", file=sys.stderr)
            return 1
        finally:
            time.sleep(1)        # the unit restarts on every new file: at most one pass a second
        return 0
    if cmd == "serve":
        try:
            from . import proton_link
            proton_link.serve()
        except (ImportError, OSError):
            print("Proton Pass link unavailable", file=sys.stderr)
        while True:
            try:
                ops = Ops()
                ops.process()
                beat()
            except Exception as e:
                print(f"selfadmin: pass failed: {type(e).__name__}", file=sys.stderr, flush=True)
            time.sleep(3)
    store.ensure_dirs()
    if cmd == "status":
        print(f"switch:    {'on' if enabled() else 'off'}  (scripts/selfadmin on|off)")
        print(f"lock:      {'LOCKED' if execute.locked() else 'not locked'}")
        print(f"approval:  {approval.mode()}, {'enrolled' if approval.enrolled() else 'NOT enrolled (scripts/selfadmin enroll)'}")
        print(f"notify:    {store.cfg('SELFADMIN_NOTIFY', 'telegram')}")
        print(f"waiting:   {len([r for r in store.records() if r.get('state') == 'pending'])} request(s)")
        print(f"grants:    {len(approval.grants())}")
        print(f"panel:     {execute.panel_url()}/selfadmin")
        return 0
    if cmd in ("on", "off"):
        if cmd == "on" and approval.mode() == "totp" and not approval.enrolled():
            print("not enrolled: run `scripts/selfadmin enroll` first, add the code to your authenticator app", file=sys.stderr)
            return 1
        with store.Lock():
            execute.write_setting("SELFADMIN", cmd)
            ops.audit("-", "owner:host-shell", f"switched_{cmd}")
            ops.publish()
        print(f"self-administration is {cmd}")
        return 0
    if cmd == "enroll":
        label = store.cfg("BOT_NAME", "assistant")
        try:
            path = approval.enroll(label, force="--force" in argv)
        except RuntimeError as e:
            print(e, file=sys.stderr)
            return 1
        ops.audit("-", "owner:host-shell", "enrolled")
        print(f"The enrolment address is in {path} (readable by you only).\n"
              "Add it to your authenticator app, then delete the file. It is not shown here on purpose.")
        return 0
    if cmd == "devices":            # the owner's phones that may make changes (selfadmin/appops.py)
        if argv[1:2] == ["forget"] and len(argv) == 3:
            with store.Lock():
                ok = appops.forget(argv[2])
                if ok:
                    ops.audit("-", "owner:host-shell", "app_device_forgotten", "", argv[2])
                ops.publish()
            print("forgotten" if ok else "no such phone")
            return 0 if ok else 1
        if argv[1:2] == ["add"] and len(argv) == 4:
            try:
                with store.Lock():
                    fp = appops.add_device(argv[2], argv[3], "owner:host-shell")
                    ops.audit("-", "owner:host-shell", "app_device_enrolled", "", f"{fp} {argv[2][:40]}")
                    ops.publish()
            except ValueError as e:
                print(f"not added: {e}")
                return 1
            print(fp)
            return 0
        for d in appops.devices():
            print(f"{d['id']}  {d.get('name', '')}  set up {time.strftime('%Y-%m-%d %H:%M', time.localtime(d.get('enrolled', 0)))}")
        return 0
    if cmd == "pending":
        for r in store.records():
            if r.get("state") == "pending":
                print(f"{r['id']}  {r['tier']:4}  {r['verb']} {json.dumps(r['args'], ensure_ascii=False)}\n"
                      f"    the assistant says: {r.get('reason', '')}")
        return 0
    if cmd in ("approve", "deny") and len(argv) == 2:
        with store.Lock():
            rec = store.load_record(argv[1]) if verbs.ID_RE.match(argv[1]) else None
            if not rec or rec.get("state") != "pending":
                print("no such waiting request", file=sys.stderr)
                return 1
            outcome = ops.decide(rec, cmd, None, "host-shell", None, shell=True)
            ops.publish()
        print(outcome, "-", (store.load_record(argv[1]) or {}).get("message", ""))
        return 0 if outcome in ("done", "denied") else 1
    if cmd == "grants":
        for g in approval.grants():
            print(f"{g['id']}  {g['kind']:40}  uses {g.get('uses', 0)}  since {time.strftime('%Y-%m-%d', time.localtime(g.get('created', 0)))}")
        return 0
    if cmd == "revoke" and len(argv) == 2:
        with store.Lock():
            ok = approval.revoke_grant(argv[1])
            if ok:
                ops.audit("-", "owner:host-shell", "grant_revoked", "", argv[1][:8])
            ops.publish()
        print("revoked" if ok else "no such grant")
        return 0 if ok else 1
    if cmd == "undo" and len(argv) == 2 and verbs.ID_RE.match(argv[1]):
        with store.Lock():
            try:
                message, _, _ = execute.do_undo(ops, argv[1])
            except Refused as e:
                print(e, file=sys.stderr)
                return 1
            ops.audit(argv[1], "owner:host-shell", "undone")
        print(message)
        return 0
    if cmd == "lock":
        with store.Lock():
            store.save_json(store.spath("locked.json"), {"at": int(time.time()), "by": "owner:host-shell"})
            ops.audit("-", "owner:host-shell", "locked")
            ops.publish()
        print("locked")
        return 0
    if cmd == "unlock":
        with store.Lock():
            ops.unlock("owner:host-shell")
            ops.publish()
        print("unlocked")
        return 0
    if cmd == "payment-records":    # the synced payment journal, off by default (selfadmin/payrecords.py)
        from . import payrecords
        sub = argv[1:]
        with store.Lock():
            try:
                if sub == ["on"]:
                    msg = payrecords.enable(time.time(), "owner:host-shell")
                elif sub == ["off"]:
                    msg = payrecords.disable()
                elif len(sub) == 3 and sub[0] == "close":
                    msg = payrecords.close(sub[1], sub[2], time.time(), "owner:host-shell")
                elif sub in ([], ["status"]):
                    msg = payrecords.status(time.time())
                else:
                    print("usage: payment-records [status] | on | off | close PAY-XXXX|buy-<id> paid|declined|not-paid",
                          file=sys.stderr)
                    return 2
            except Refused as e:
                print(e, file=sys.stderr)
                return 1
            if sub and sub[0] != "status":
                ops.audit("-", "owner:host-shell", "payment_records", "", " ".join(sub)[:60])
                ops.publish()
        print(msg)
        return 0
    if cmd == "purchase-limits":
        for site, lim in sorted(logins.limits().items()):
            print(f"{site:30} up to {lim.get('max')} {lim.get('currency')}")
        return 0
    if cmd == "purchase-limit" and len(argv) in (3, 4):
        try:
            _, site = logins.origin_site("https://" + argv[1])
        except Refused as e:
            print(e, file=sys.stderr)
            return 1
        if len(argv) == 3 and argv[2] == "off":
            logins.set_limit(site, None)
        elif len(argv) == 4 and re.fullmatch(r"\d{1,6}(\.\d{1,2})?", argv[2]) and re.fullmatch(r"[A-Z]{3}", argv[3]):
            logins.set_limit(site, argv[2], argv[3])
        else:
            print("usage: purchase-limit SITE AMOUNT CUR | SITE off", file=sys.stderr)
            return 2
        ops.audit("-", "owner:host-shell", "purchase_limit", "", f"{site} {' '.join(argv[2:])}")
        print(f"{site}: {'always ask' if argv[2] == 'off' else 'pay without asking up to ' + argv[2] + ' ' + argv[3]}")
        return 0
    if cmd == "update":
        from . import selfupdate
        return selfupdate.shell(ops, argv[1:])
    if cmd == "audit":
        print("\n".join(store.audit_tail(int(argv[1]) if len(argv) > 1 and argv[1].isdigit() else 30)))
        return 0
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
