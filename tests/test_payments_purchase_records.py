# SPDX-License-Identifier: AGPL-3.0-only
"""Purchases in the payment records (selfadmin/payrecords.py, logins.v_purchase), and card payments whose failure may
have paid staying unclear. Fake browser, temp state folder, invented sites and amounts.

These check what is written and said. They don't show whether anything was really clicked or paid.
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from test_selfadmin import decide, env, send  # noqa: E402,F401
from test_logins import PURCHASE, lenv  # noqa: E402,F401
from test_payments import MAIN, fill, model, pay, summarise  # noqa: E402,F401
from test_appops import app  # noqa: E402,F401
from selfadmin import logins, ops as opsmod, payments, payrecords, store  # noqa: E402
from selfadmin.execute import PAYMENT_UNCERTAIN, Refused  # noqa: E402


@pytest.fixture(autouse=True)
def no_real_gateway(monkeypatch, tmp_path):
    """Keep these tests out of a real gateway folder; the fixtures set their own."""
    monkeypatch.setenv("SUSLIK_SECURE_DIR", str(tmp_path / "no-gateway" / "secure"))


class Crash(BaseException):
    """The host dying mid-click (not an Exception: nothing catches it)."""


def on(o):
    assert payrecords.enable(o.clock[0], "test") == "Payment records are ON."


def lines(rid):
    return [(e["event"], e.get("result")) for e in payrecords.journal() if e["ref"] == f"buy-{rid}"]


def buy(o, answer=None):
    if answer is not None:
        o.fb.click_answer = answer
    rid, _ = send(o, "purchase.confirm", PURCHASE)
    return rid, decide(o, rid)


# ----------------------------------------------------------------------------- records off: as before

def test_records_off_purchases_write_nothing(lenv):
    rid, res = buy(lenv)
    assert res["state"] == "done" and not os.path.exists(payrecords.rdir())


# ----------------------------------------------------------------------------- records on

def test_a_purchase_is_started_in_the_journal_before_the_click_and_closed_after(lenv, monkeypatch):
    on(lenv)
    seen, real = [], lenv.fb

    def watch(cmd, timeout=60):
        if cmd["op"] == "click":
            seen.append([e["event"] for e in payrecords.journal()])
        return real(cmd, timeout)
    monkeypatch.setattr(logins.browser, "run", watch)
    rid, res = buy(lenv)
    assert res["state"] == "done"
    assert seen == [["switched-on", "started"]]
    assert lines(rid) == [("started", None), ("outcome", "clicked")]
    started = next(e for e in payrecords.journal() if e["ref"] == f"buy-{rid}")
    assert (started["site"], started["amount"], started["currency"], started["mode"]) == ("rec.us", "24.00", "USD", "purchase")
    assert payrecords.unresolved() == []


def test_a_journal_that_cannot_be_written_clicks_nothing(lenv, monkeypatch):
    on(lenv)

    def full(entry, now):
        raise OSError("disk full")
    monkeypatch.setattr(payrecords, "append", full)
    rid, res = buy(lenv)
    assert res["state"] == "failed" and "nothing was clicked: the payment record could not be saved" in res["message"]
    assert not lenv.fb.ops("click")


def test_a_definite_no_click_is_closed_as_refused(lenv):
    on(lenv)
    rid, res = buy(lenv, {"ok": False, "why": "button_changed"})
    assert res["message"].startswith("nothing was clicked")
    assert lines(rid) == [("started", None), ("outcome", "refused")]
    assert payrecords.unresolved() == []


@pytest.mark.parametrize("answer", [{"ok": False, "why": "cdp_error"}, {"ok": False}, {"ok": False, "why": 7}])
def test_a_click_that_may_have_happened_stays_unclear(lenv, answer):
    on(lenv)
    rid, res = buy(lenv, answer)
    assert res["message"] == PAYMENT_UNCERTAIN
    assert lines(rid) == [("started", None)]
    [r] = payrecords.unresolved()
    assert r["ref"] == f"buy-{rid}" and "may have gone through" in payrecords.describe(r)
    assert "rec.us" in payrecords.warning_for("rec.us")
    assert payrecords.uncounted_spent(payments._month_key(lenv.clock[0]), "USD") == 0   # never in the card's limit
    assert "buy-" in payrecords.status(lenv.clock[0])


def test_after_a_crash_mid_click_the_same_purchase_is_never_pressed_again(lenv, monkeypatch):
    on(lenv)
    rid, _ = send(lenv, "purchase.confirm", PURCHASE)
    real = lenv.fb

    def crash(cmd, timeout=60):
        if cmd["op"] == "click":
            raise Crash()
        return real(cmd, timeout)
    monkeypatch.setattr(logins.browser, "run", crash)
    with pytest.raises(Crash):
        decide(lenv, rid)
    lenv.clock[0] += 31                                             # the next approval code
    monkeypatch.setattr(logins.browser, "run", real)
    assert store.load_record(rid)["state"] == "pending"              # the approval itself wasn't used up
    res = decide(lenv, rid)                                         # the owner approves again
    assert res["state"] == "failed" and res["message"].startswith("Not pressed again: this purchase was started once")
    assert PAYMENT_UNCERTAIN in res["message"] and not real.ops("click")


def test_an_old_request_id_used_again_is_not_mistaken_for_this_purchase(lenv):
    on(lenv)
    rid, _ = send(lenv, "purchase.confirm", PURCHASE)
    payrecords.append({**payrecords.purchase_entry(rid, "rec.us", "24.00", "USD"), "event": "started"},
                      store.load_record(rid)["created"] - 86400)
    assert decide(lenv, rid)["state"] == "done"


def test_an_unclear_purchase_on_a_site_needs_the_owner_and_warns_him(lenv):
    on(lenv)
    logins.set_limit("rec.us", "30", "USD")
    lenv.fb.page = "Total $24.00"
    _, r = send(lenv, "purchase.confirm", PURCHASE)
    assert r["state"] == "done"                                     # within his limit: no approval
    buy(lenv, {"ok": False, "why": "cdp_error"})                    # one that may have gone through
    lenv.fb.click_answer = {"ok": True, "url": "https://www.rec.us/done", "page": "Booked!"}
    clicks = len(lenv.fb.ops("click"))
    rid, r = send(lenv, "purchase.confirm", PURCHASE)
    assert r["state"] == "pending" and len(lenv.fb.ops("click")) == clicks
    told = logins.owner_message("Assistant", store.load_record(rid), {"site": "rec.us"})
    assert "An earlier payment here may already have gone through" in told and f"buy-" in told


def test_an_unclear_purchase_is_closed_by_the_operator(lenv):
    on(lenv)
    rid, _ = buy(lenv, {"ok": False, "why": "cdp_error"})
    with pytest.raises(Refused):
        payrecords.close("buy-" + "f" * 16, "paid", lenv.clock[0], "owner:test")
    assert payrecords.close(f"buy-{rid}", "not-paid", lenv.clock[0], "owner:test") == f"buy-{rid} closed as not-paid."
    assert payrecords.unresolved() == [] and payments.log_entries() == []       # never in the card's log
    with pytest.raises(Refused):
        payrecords.close(f"buy-{rid}", "paid", lenv.clock[0], "owner:test")


def test_records_go_on_only_with_no_purchase_waiting(lenv):
    rid, r = send(lenv, "purchase.confirm", PURCHASE)
    assert r["state"] == "pending"
    with pytest.raises(Refused) as e:
        payrecords.enable(lenv.clock[0], "test")
    assert f"purchase {rid[:8]}" in str(e.value)


@pytest.mark.parametrize("why", ["docker_unavailable", "bad_command"])
def test_the_browser_never_starting_keeps_nothing_was_clicked(lenv, why):
    rid, res = buy(lenv, {"ok": False, "why": why})
    assert res["message"].startswith("nothing was clicked")


# ----------------------------------------------------------------------------- unexpected errors

def boom(*a, **k):
    raise RuntimeError("first")


def test_an_error_before_a_purchase_started_keeps_the_general_words(lenv, monkeypatch):
    on(lenv)
    rid, _ = send(lenv, "purchase.confirm", PURCHASE)
    monkeypatch.setattr(logins, "_gate", boom)                      # fails before anything is written
    res = decide(lenv, rid)
    assert res["message"] == "internal error (RuntimeError); nothing more was done"


def test_an_error_after_a_purchase_started_is_uncertain(lenv, monkeypatch):
    on(lenv)
    rid, _ = send(lenv, "purchase.confirm", PURCHASE)
    monkeypatch.setattr(logins.browser, "run", boom)                # fails after the journal's start
    res = decide(lenv, rid)
    assert res["message"] == "internal error (RuntimeError). " + PAYMENT_UNCERTAIN


def test_an_error_in_a_fill_before_the_journal_start_keeps_the_general_words(pay, monkeypatch):
    on(pay)
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    pay.chats.owner_tg(MAIN, "pay")

    def fail_start(rec, now):
        raise RuntimeError("first")
    monkeypatch.setattr(payrecords, "started", fail_start)
    res = fill(pay, ref)
    assert payments.load_rec(ref)["state"] == "filling" and not pay.fb.fills()
    assert res["message"] == "internal error (RuntimeError); nothing more was done"


def test_a_check_of_a_closed_payment_keeps_the_general_words(pay, monkeypatch):
    ref, _ = summarise(pay)
    payments.save_rec({**payments.load_rec(ref), "state": "declined"})
    monkeypatch.setattr(payments.browser, "run", boom)
    _, res = send(pay, "pay.check", {"ref": ref})
    assert res["message"] == "internal error (RuntimeError); nothing more was done"


# ----------------------------------------------------------------------------- card payments that may have paid

def approved(o):
    ref, text = summarise(o)
    o.chats.bot(MAIN, text)
    o.chats.owner_tg(MAIN, "pay")
    return ref


def test_records_on_a_fill_that_may_have_paid_stays_unclear(pay):
    on(pay)
    ref = approved(pay)
    pay.fb.fill_answer = {"ok": False, "why": "cdp_error"}
    res = fill(pay, ref)
    assert res["message"] == PAYMENT_UNCERTAIN
    assert [e["event"] for e in payrecords.journal() if e["ref"] == ref] == ["started"]
    assert payments.load_rec(ref)["state"] == "filling"            # pay.check and close still reach it
    assert [r["ref"] for r in payrecords.unresolved()] == [ref]
    assert payments.log_entries()[-1]["result"] == ""


def test_records_on_a_definite_fill_failure_is_closed_as_before(pay):
    on(pay)
    ref = approved(pay)
    pay.fb.fill_answer = {"ok": False, "why": "no_card_fields"}
    res = fill(pay, ref)
    assert res["message"].startswith("nothing was paid")
    assert payments.load_rec(ref)["state"] == "refused" and payrecords.unresolved() == []


def test_records_off_a_fill_that_may_have_paid_keeps_todays_records(pay):
    ref = approved(pay)
    pay.fb.fill_answer = {"ok": False, "why": "cdp_error"}
    assert fill(pay, ref)["message"] == PAYMENT_UNCERTAIN
    assert payments.load_rec(ref)["state"] == "refused" and payments.log_entries()[-1]["result"] == "refused"


def test_a_failure_after_the_saved_card_order_button_was_pressed_is_uncertain(monkeypatch):
    calls = []

    def run(cmd, timeout=60):
        calls.append(cmd)
        if "confirm" not in cmd:
            return {"ok": True, "state": "confirm", "dialog": {"text": "Place order?", "buttons": ["Place order"]}}
        return {"ok": False, "why": "several_pay_buttons"}             # a "definite" code, but after one press
    monkeypatch.setattr(payments.browser, "run", run)
    monkeypatch.setattr(payments, "confirm_button", lambda dialog, rec: "Place order")
    r = payments.pay_saved({"origin": "https://shop.example", "site": "shop.example", "amount": "9.00",
                            "currency": "EUR", "button_text": "Buy"})
    assert r["after_press"] and payments._uncertain_failure(r) and len(calls) == 2
    assert not payments._uncertain_failure({"ok": False, "why": "several_pay_buttons"})


def test_records_go_on_only_with_no_purchase_waiting_also_after_earlier_payments(lenv):
    os.makedirs(payments.pdir("pending"), exist_ok=True)           # the payments folder exists (earlier payments)
    rid, r = send(lenv, "purchase.confirm", PURCHASE)
    with pytest.raises(Refused) as e:
        payrecords.enable(lenv.clock[0], "test")
    assert f"purchase {rid[:8]}" in str(e.value)


# ----------------------------------------------------------------------------- the phone

def test_the_phone_keeps_todays_words_when_records_show_nothing_was_pressed(app, lenv, monkeypatch):
    on(lenv)
    rid, _ = send(app.o, "purchase.confirm", PURCHASE)
    asked = {"id": rid, "digest": store.load_record(rid)["digest"]}

    def fail(*a, **k):
        raise ValueError("first")
    monkeypatch.setattr(app.o, "decide", fail)
    res = app.send("approval.approve", asked)
    assert res["ok"] is False and res["message"] == "first"         # nothing in the journal: nothing was pressed


def test_the_phone_is_told_it_may_have_gone_through_when_the_purchase_started(app, lenv, monkeypatch):
    on(lenv)
    rid, _ = send(app.o, "purchase.confirm", PURCHASE)
    asked = {"id": rid, "digest": store.load_record(rid)["digest"]}
    payrecords.append({**payrecords.purchase_entry(rid, "rec.us", "24.00", "USD"), "event": "started"}, lenv.clock[0])

    def fail(*a, **k):
        raise ValueError("first")
    monkeypatch.setattr(app.o, "decide", fail)
    assert app.send("approval.approve", asked)["message"] == PAYMENT_UNCERTAIN
