# SPDX-License-Identifier: AGPL-3.0-only
"""Payment records: a synced journal of every card or saved-card payment the host starts.

Off by default. While off, selfadmin/payments.py behaves exactly as it did before this module
existed: nothing here is read or written. The operator switches records on and off from the host
shell (`scripts/selfadmin payment-records on|off|status|close`, docs/SELF_ADMIN.md).

While on, `pay.fill` does this, in this order, all under the one ops lock (store.Lock):

  1. the summary's record is saved as `filling`, with `records: true`. The owner's approval is
     used up here: the same summary can never pay again, whatever happens next;
  2. a `started` line is appended to the journal (payments/records/journal.jsonl) and synced to
     disk. If that fails, nothing is typed or pressed, and the answer says nothing was paid;
  3. only then does the browser type the card or press the button;
  4. the outcome is appended to the journal and synced, then logged as before.

So after a crash the journal tells the two cases apart:

  * `filling` with `records: true` but no `started` line: step 3 never began. Nothing was paid.
  * a `started` line with no outcome (in the journal or in payments/log.jsonl): the payment may
    have gone through. It is **unclear**: never retried, counted in the monthly limit like a paid
    one, shown by `pay.status`, warned about in the next summary for that site, and readable with
    `pay.check`. The operator closes it with `payment-records close REF paid|declined|not-paid`
    after checking the shop or the bank.

Purchases (`purchase.confirm`, the host pressing a shop's buy button the owner approved) get the same lines under
`buy-<request id>`, mode `purchase`: a `started` line before the click (if it can't be saved, nothing is clicked), and
`clicked` or `refused` after it, or nothing when the click may have happened. The same request is never pressed again
once started. An unclear purchase is shown and warned about (and a new purchase on that site then always needs the
owner), but purchases never count in the card's monthly limit: their amount is the assistant's words. Closing one
writes only the journal.

Records are switched on only when the old path has nothing unresolved (`pending_old`): the journal
knows nothing about payments started before it, so it refuses and names them instead. Switching
off always works and is the rollback: the journal stays on disk, unread, and payments.py goes back
to its earlier behaviour. Nothing here holds card data: only the reference, site, amount, currency,
mode, the outcome and times.
"""
from __future__ import annotations

import json
import os
import re
import time

from . import payments, store
from .execute import Refused

OPEN_OLD_STATES = ("filling", "submitted", "3ds")       # the old path's payments that have no final outcome
FINAL = ("paid", "declined", "refused", "not-paid", "clicked")   # clicked: a purchase's button was pressed
PURCHASE_REF = re.compile(r"^buy-[a-f0-9]{16,24}$")              # "buy-" + the purchase request's id (verbs.ID_RE)
CLOSE_AS = {"paid": "paid", "declined": "declined", "not-paid": "refused"}


def rdir(*parts: str) -> str:
    return payments.pdir("records", *parts)


def _marker() -> str:
    return rdir("on.json")


def _journal() -> str:
    return rdir("journal.jsonl")


def is_on() -> bool:
    return os.path.isfile(_marker())


def _sync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def append(entry: dict, now: float) -> None:
    """One journal line, written and synced (the file and its folder) before returning. OSError when it can't be."""
    os.makedirs(rdir(), mode=0o700, exist_ok=True)
    line = json.dumps({"at": int(now), **entry}, ensure_ascii=False, separators=(",", ":")) + "\n"
    fd = os.open(_journal(), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        data = line.encode("utf-8")
        if os.write(fd, data) != len(data):
            raise OSError("short write to the payment journal")
        os.fsync(fd)
    finally:
        os.close(fd)
    _sync_dir(rdir())


def journal() -> list[dict]:
    out = []
    try:
        with open(_journal(), encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue            # a torn last line after a power cut: the line before it still stands
                if isinstance(e, dict) and e.get("ref"):
                    out.append(e)
    except FileNotFoundError:
        pass
    return out


def _entry(rec: dict) -> dict:
    return {"ref": rec["ref"], "site": rec["site"], "amount": rec["amount"], "currency": rec["currency"],
            "mode": rec.get("mode", "card")}


def started(rec: dict, now: float) -> None:
    approval = rec.get("approval") or {}
    order = {"order": approval["order"]} if approval.get("order") else {}
    append({**_entry(rec), "event": "started", "chat": approval.get("source", ""), **order}, now)


def outcome(rec: dict, result: str, now: float, why: str = "") -> None:
    append({**_entry(rec), "event": "outcome", "result": result, "why": why[:80]}, now)


# ---------------------------------------------------------------------------- purchases (logins.v_purchase)
# A purchase is the owner-approved press of a shop's buy button. With records on it gets the same journal lines as a
# card payment, under "buy-<request id>", mode "purchase". It is never counted in the card's monthly limit: its
# amount is the assistant's words, and a buy may not charge the card.

def purchase_ref(rid: str) -> str:
    return f"buy-{rid}"


def purchase_started(rid: str, since: float) -> dict | None:
    """The journal's `started` line of this purchase request, if one was written at or after [since] (the request's
    creation: an old request id used again isn't this purchase)."""
    ref = purchase_ref(rid)
    return next((e for e in journal() if e.get("ref") == ref and e.get("event") == "started"
                 and e.get("at", 0) >= int(since)), None)


def purchase_entry(rid: str, site: str, amount: str, currency: str) -> dict:
    return {"ref": purchase_ref(rid), "site": site, "amount": amount, "currency": currency, "mode": "purchase"}


def unresolved() -> list[dict]:
    """Payments the journal saw start whose outcome is unknown or still open (submitted, 3-D Secure).
    An outcome in either the journal or the old log counts: the later one wins."""
    last: dict[str, dict] = {}
    for e in journal():
        if e.get("event") == "started":
            last[e["ref"]] = {**e, "result": ""}
        elif e.get("event") == "outcome" and e["ref"] in last:
            last[e["ref"]] = {**last[e["ref"]], "result": e.get("result", ""), "at_result": e.get("at", 0)}
    for e in payments.log_entries():
        r = last.get(e.get("ref"))
        if r is not None and e.get("result") and e.get("at", 0) >= r.get("at_result", 0):
            last[e["ref"]] = {**r, "result": e["result"], "at_result": e.get("at", 0)}
    return [r for r in last.values() if r["result"] not in FINAL]


def uncounted_spent(month: str, currency: str) -> float:
    """What the old monthly total misses: started payments with no outcome logged anywhere."""
    logged = {e.get("ref") for e in payments.log_entries() if e.get("result")}
    return round(sum(float(r["amount"]) for r in unresolved()
                     if r["ref"] not in logged and r.get("currency") == currency and r.get("mode") != "purchase"
                     and payments._month_key(r.get("at", 0)) == month), 2)


def unclear(ref: str) -> dict | None:
    return next((r for r in unresolved() if r["ref"] == ref and not r["result"]), None)


def describe(r: dict) -> str:
    when = time.strftime("%d %b %H:%M", time.localtime(r.get("at", 0)))
    if r.get("mode") == "purchase":
        state = "purchase: the button may have been pressed; result unknown, it may have gone through"
        return f"{r['ref']} {r['amount']} {r['currency']} at {r['site']} ({when}): {state}"
    state = {"": "result unknown, it may have gone through", "submitted": "submitted, result not confirmed",
             "3ds": "waiting for the bank's confirmation"}.get(r["result"], r["result"])
    return f"{r['ref']} {r['amount']} {r['currency']} at {r['site']} ({when}): {state}"


def warning_for(site: str) -> str:
    """A line for a new summary when an earlier payment on this site may have gone through."""
    rs = [r for r in unresolved() if r.get("site") == site]
    if not rs:
        return ""
    return ("⚠️ An earlier payment here may already have gone through: " + "; ".join(describe(r) for r in rs) +
            ". Check the shop or your bank before you approve this one.")


# ---------------------------------------------------------------------------- the operator's switch

def pending_old(now: float) -> list[str]:
    """The old path's items records would not know about: a summary still waiting for approval, or a payment
    with no final outcome. Records go on only when this is empty."""
    out = []
    try:
        names = sorted(os.listdir(payments.pdir("pending")))
    except FileNotFoundError:
        return pending_purchases(now)
    for name in names:
        rec = store.load_json(payments.pdir("pending", name), None)
        if not isinstance(rec, dict):
            out.append(f"{name} (unreadable)")
            continue
        state = rec.get("state")
        if state in OPEN_OLD_STATES and not (rec.get("records") and state == "filling"):
            out.append(f"{rec.get('ref', name)} ({state})")
        elif state == "awaiting" and now <= rec.get("expires", 0):
            out.append(f"{rec.get('ref', name)} (waiting for approval)")
    return out + pending_purchases(now)


def pending_purchases(now: float) -> list[str]:
    """Purchase requests still waiting for the owner: one interrupted mid-click while records were off is still
    waiting, and records wouldn't know it was pressed. They expire within minutes."""
    return [f"purchase {r['id'][:8]} (waiting for approval)" for r in store.records()
            if r.get("verb") == "purchase.confirm" and r.get("state") == "pending" and now <= r.get("expires", 0)]


def enable(now: float, by: str) -> str:
    old = pending_old(now)
    if old:
        raise Refused("payment records stay off: these payments started before records and have no final outcome: "
                      + ", ".join(old) + ". Wait for a waiting summary to expire (30 minutes); for the others, check "
                      "the shop or the bank, then `scripts/selfadmin payment-records close REF paid|declined|not-paid`, "
                      "and try again.")
    append({"ref": "-", "event": "switched-on", "by": by}, now)     # proves the journal can be written and synced
    store.save_json(_marker(), {"at": int(now), "by": by})
    _sync_dir(rdir())
    return "Payment records are ON."


def disable() -> str:
    left = unresolved() if is_on() else []
    try:
        os.remove(_marker())
    except FileNotFoundError:
        pass
    note = ("" if not left else " Still unclear, and no longer counted or shown while records are off: "
            + "; ".join(describe(r) for r in left) + ".")
    return "Payment records are OFF." + note


def close(ref: str, how: str, now: float, by: str) -> str:
    """The operator's verdict on a payment with no final outcome, after checking the shop or the bank."""
    if how not in CLOSE_AS:
        raise Refused("close it as paid, declined or not-paid")
    if PURCHASE_REF.match(ref):                 # a purchase: journal lines only, never the card's payment log
        open_ = next((r for r in unresolved() if r["ref"] == ref), None)
        if not open_:
            raise Refused(f"{ref} has no open purchase")
        append({**purchase_entry(ref[len("buy-"):], open_["site"], open_["amount"], open_["currency"]),
                "event": "outcome", "result": how, "why": f"closed by {by}"[:80]}, now)
        return f"{ref} closed as {how}."
    rec = payments.load_rec(ref)
    if not rec or rec.get("state") not in OPEN_OLD_STATES:
        raise Refused(f"{ref} has no open payment")
    result = CLOSE_AS[how]
    if is_on() or any(e["ref"] == ref for e in journal()):
        outcome(rec, how, now, f"closed by {by}")
    payments.log_attempt({"ref": ref, "site": rec["site"], "amount": rec["amount"], "currency": rec["currency"],
                          "result": result, "why": f"closed by {by}"}, now)
    rec["state"] = result
    payments.save_rec(rec)
    return f"{ref} closed as {how}."


def status(now: float) -> str:
    lines = [f"payment records: {'ON' if is_on() else 'OFF'}"]
    lines += [f"  unclear: {describe(r)}" for r in (unresolved() if is_on() else [])]
    old = pending_old(now)
    if old:
        lines.append("  open before records: " + ", ".join(old))
    return "\n".join(lines)
