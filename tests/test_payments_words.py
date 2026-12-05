# SPDX-License-Identifier: AGPL-3.0-only
"""What is said when a payment or purchase fails (selfadmin: logins, payments, ops, appops).

These check which words go with which answer or record, and that the states, log entries and audit
lines checked here stay as they are. They do not show whether anything was really typed, clicked or paid.
"""
import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from test_selfadmin import audit_text, decide, env, send  # noqa: E402,F401
from test_logins import PURCHASE, lenv  # noqa: E402,F401
from test_payments import MAIN, fill, model, pay, summarise  # noqa: E402,F401
from test_appops import app  # noqa: E402,F401
from selfadmin import appops, execute, payments, store  # noqa: E402

UNCERTAIN = ('This payment, order or booking may have gone through, or may still go through, even if its status says '
             '"failed" or "refused". Tell the owner, who can ask the shop or bank about it. Not finding it doesn\'t '
             'prove that it won\'t go through later.')

CLICK_SENTENCES = {
    "tab_closed": "the tab was closed",
    "not_https": "the page is not https; nothing was filled",
    "origin_changed": "the page moved to another site before anything was typed; nothing was filled",
    "page_changed": "the page changed since the owner saw it; nothing was clicked",
    "selector_not_unique": "the selector matches more than one element; name the button exactly",
    "button_changed": "the button changed since the owner saw it; nothing was clicked",
    "browser_not_running": "the browser is not running; open the page first",
    "docker_unavailable": "the host cannot reach the browser (docker)",
    "bad_command": "it did not work",
}
FILL_SENTENCES = {
    "total_over": "the total on the page is higher than the approved amount",
    "currency_differs": "the page's currency is not the approved one",
    "no_total": "the total could not be read on the page",
    "no_pay_button": "no single pay button was found (name it with --button-text)",
    "several_pay_buttons": "several buttons match; name the exact one with --button-text",
    "no_card_fields": "no card fields were found on the page (open the payment step first)",
    "not_https": "the page is not https; nothing was typed",
    "origin_changed": "the page moved to another site; nothing was typed there",
    "no_tab_on_origin": "no browser tab is open on that page; open the checkout first",
    "several_tabs_on_origin": "several tabs are open on that site; close the extra ones",
    "browser_not_running": "the browser is not running",
    "docker_unavailable": "the host cannot reach the browser",
    "bad_command": "it did not work",
}
ODD_CODES = [{"why": "cdp_error"}, {"why": "browser_timeout"}, {"why": "filler_failed"}, {"why": "script_error"},
             {"why": "never_seen"}, {}, {"why": None}, {"why": ""}, {"why": True}, {"why": 7}, {"why": ["not_https"]},
             {"why": {"ok": False, "why": "script_error"}}, {"why": "not_https "}, {"why": "Not_https"}]


def events(rid, event):
    """[verb, detail] of each audit line of this request and event."""
    rows = [line.split("\t") for line in audit_text().splitlines()]
    return [r[4:] for r in rows if r[1] == rid and r[3] == event]


def approved(o):
    """A summary shown to the owner and approved by him."""
    ref, text = summarise(o)
    o.chats.bot(MAIN, text)
    o.chats.owner_tg(MAIN, "pay")
    return ref


def boom(*args, **kwargs):
    raise RuntimeError("first")


@pytest.fixture(autouse=True)
def no_real_gateway(monkeypatch, tmp_path):
    """Keep these tests out of the real gateway's folder; `app` then sets its own."""
    monkeypatch.setenv("SUSLIK_SECURE_DIR", str(tmp_path / "no-gateway" / "secure"))


# ----------------------------------------------------------------------------- 1. other answers of the browser

@pytest.mark.parametrize("answer", [{"ok": False, **c} for c in ODD_CODES] +
                         [{}, {"ok": False, "why": "total_over"}, {"ok": False, "why": "no_tab_on_origin"}])
def test_a_click_that_failed_in_any_other_way_is_uncertain(lenv, answer):
    lenv.fb.click_answer = answer
    rid, _ = send(lenv, "purchase.confirm", PURCHASE)
    res = decide(lenv, rid)
    assert (res["state"], res["ok"], res["message"]) == ("failed", False, UNCERTAIN)
    assert store.load_record(rid)["state"] == "failed" and len(lenv.fb.ops("click")) == 1
    detail = f"site=rec.us amount=24.00 USD result={answer.get('why') or 'failed'}"
    assert events(rid, "purchase_click") == [["purchase.confirm", lenv.redactor.text(detail)]]
    assert len(events(rid, "failed")) == 1


@pytest.mark.parametrize("answer", [{"ok": False, **c} for c in ODD_CODES] +
                         [{}, {"ok": False, "why": "fill_mismatch"}, {"ok": False, "why": "button_changed"}])
def test_a_fill_that_failed_in_any_other_way_is_uncertain(pay, answer):
    ref = approved(pay)
    pay.fb.fill_answer = answer
    res = fill(pay, ref)
    assert (res["state"], res["ok"], res["message"]) == ("failed", False, UNCERTAIN)
    assert payments.load_rec(ref)["state"] == "refused" and len(pay.fb.fills()) == 1
    entry = payments.log_entries()[-1]
    entry.pop("at")
    assert entry == {"ref": ref, "site": "example.com", "amount": "79.00", "currency": "EUR", "page_total": "",
                     "result": "refused", "why": str(answer.get("why", "")), "mode": "card"}


# ----------------------------------------------------------------------------- 2. unexpected errors

def test_an_error_after_the_fill_began_is_uncertain(pay, monkeypatch):
    ref = approved(pay)
    monkeypatch.setattr(payments.browser, "run", boom)
    res = fill(pay, ref)
    assert res["message"] == "internal error (RuntimeError). " + UNCERTAIN and res["state"] == "failed"
    assert payments.load_rec(ref)["state"] == "filling"
    assert events(res["id"], "error") == [["pay.fill", "RuntimeError: first"]]


def test_an_error_while_the_saved_summary_still_waits_keeps_its_words(pay, monkeypatch):
    ref, _ = summarise(pay)

    def locked(rec):
        raise sqlite3.OperationalError("first")
    monkeypatch.setattr(payments, "check_approval", locked)
    before = open(payments._rec_path(ref), "rb").read()
    res = fill(pay, ref)
    assert res["message"] == "internal error (OperationalError); nothing more was done"
    assert open(payments._rec_path(ref), "rb").read() == before and not pay.fb.fills()
    assert events(res["id"], "error") == [["pay.fill", "OperationalError: first"]]


@pytest.mark.parametrize("saved", [
    None, "{", "[]", '"awaiting"', "null", "{}", '{"ref": "REF"}', '{"ref": "REF", "state": null}',
    '{"ref": "REF", "state": ["awaiting"]}', '{"ref": "REF", "state": true}', '{"ref": "REF", "state": "Awaiting"}',
    '{"ref": "REF", "state": "awaiting "}', '{"ref": "REF", "state": "filling"}', '{"ref": "REF", "state": "refused"}',
    '{"ref": "REF", "state": "submitted"}', '{"ref": "REF", "state": "expired"}', '{"state": "awaiting"}',
    '{"ref": "PAY-OTHER", "state": "awaiting"}'])
def test_an_error_with_any_other_saved_summary_is_uncertain(pay, monkeypatch, saved):
    ref, _ = summarise(pay)

    def change_then_fail(rec):           # the record read at the start is not the one read after the error
        if saved is None:
            os.remove(payments._rec_path(ref))
        else:
            with open(payments._rec_path(ref), "w") as f:
                f.write(saved.replace("REF", ref))
        raise RuntimeError("first")
    monkeypatch.setattr(payments, "check_approval", change_then_fail)
    res = fill(pay, ref)
    assert res["message"] == "internal error (RuntimeError). " + UNCERTAIN
    assert events(res["id"], "error") == [["pay.fill", "RuntimeError: first"]]


def test_a_summary_that_names_another_reference_is_uncertain_after_the_browser_ran(pay, monkeypatch):
    ref = approved(pay)
    rec = payments.load_rec(ref)
    other = "PAY-AAAA" if ref != "PAY-AAAA" else "PAY-BBBB"
    store.save_json(payments._rec_path(ref), {**rec, "ref": other})
    monkeypatch.setattr(payments, "check_approval", lambda rec: {"source": "telegram"})
    monkeypatch.setattr(payments.browser, "run", boom)
    res = fill(pay, ref)
    assert payments.load_rec(ref)["state"] == "awaiting" and payments.load_rec(other)["state"] == "filling"
    assert res["message"] == "internal error (RuntimeError). " + UNCERTAIN


@pytest.mark.parametrize("second", [OSError, ValueError, RecursionError, KeyError, execute.Refused])
def test_an_error_while_reading_the_summary_again_does_not_hide_the_first(pay, monkeypatch, second):
    ref, _ = summarise(pay)

    def unreadable(_ref):
        raise second("second")

    def fail(rec):
        monkeypatch.setattr(payments, "load_rec", unreadable)
        raise RuntimeError("first")
    monkeypatch.setattr(payments, "check_approval", fail)
    res = fill(pay, ref)
    assert res["state"] == "failed" and res["message"] == "internal error (RuntimeError). " + UNCERTAIN
    assert events(res["id"], "error") == [["pay.fill", "RuntimeError: first"]]


def test_an_error_in_a_purchase_is_uncertain(lenv, monkeypatch):
    rid, _ = send(lenv, "purchase.confirm", PURCHASE)
    monkeypatch.setattr(payments.browser, "run", boom)
    res = decide(lenv, rid)
    assert res["message"] == "internal error (RuntimeError). " + UNCERTAIN and res["state"] == "failed"
    assert events(rid, "error") == [["purchase.confirm", "RuntimeError: first"]]


def test_an_error_in_a_payment_check_is_uncertain(pay, monkeypatch):
    ref, _ = summarise(pay)
    payments.save_rec({**payments.load_rec(ref), "state": "submitted"})
    monkeypatch.setattr(payments.browser, "run", boom)
    rid, res = send(pay, "pay.check", {"ref": ref})
    assert res["message"] == "internal error (RuntimeError). " + UNCERTAIN
    assert payments.load_rec(ref)["state"] == "submitted"
    assert events(rid, "error") == [["pay.check", "RuntimeError: first"]]


def test_an_error_in_another_request_keeps_its_words(pay, monkeypatch):
    monkeypatch.setattr(payments, "limits_text", boom)
    rid, res = send(pay, "pay.status")
    assert res["message"] == "internal error (RuntimeError); nothing more was done"
    assert events(rid, "error") == [["pay.status", "RuntimeError: first"]]


# ----------------------------------------------------------------------------- 3. the phone's approval

def waiting(app, verb="purchase.confirm", args=PURCHASE):
    rid, res = send(app.o, verb, args)
    assert res["state"] == "pending", res
    return {"id": rid, "digest": store.load_record(rid)["digest"]}


def answer(app, op, args):
    """The phone's reply without its time, and the audit lines the request added (after the time and id)."""
    before = len(audit_text().splitlines())
    res = app.send(op, args)
    res.pop("at")
    return res, [line.split("\t")[2:] for line in audit_text().splitlines()[before:]]


def test_the_phone_is_told_an_uncertain_purchase_without_not_done(app, lenv, monkeypatch):
    lenv.fb.click_answer = {"ok": False, "why": "cdp_error"}
    asked, real = waiting(app), app.o.decide

    def then_lose_the_record(rec, *args, **kwargs):
        state = real(rec, *args, **kwargs)
        os.remove(store.record_path(rec["id"]))
        return state
    monkeypatch.setattr(app.o, "decide", then_lose_the_record)
    assert answer(app, "approval.approve", asked)[0] == {"ok": False, "message": UNCERTAIN}


def test_the_phone_is_told_a_purchases_internal_error_without_not_done(app, lenv, monkeypatch):
    asked = waiting(app)
    monkeypatch.setattr(payments.browser, "run", boom)
    res, _ = answer(app, "approval.approve", asked)
    assert res == {"ok": False, "message": "internal error (RuntimeError). " + UNCERTAIN}
    assert store.load_record(asked["id"])["state"] == "failed"


def test_the_phones_other_answers_keep_their_words(app, lenv):
    lenv.fb.click_answer = {"ok": False, "why": "button_changed"}
    res, _ = answer(app, "approval.approve", waiting(app))
    assert res == {"ok": False, "message": "not done (failed): nothing was clicked: the button changed since the "
                                           "owner saw it; nothing was clicked"}
    asked = waiting(app)
    assert answer(app, "approval.always", asked)[0] == {"ok": False, "message": "not done (rejected)"}
    assert answer(app, "approval.deny", asked)[0] == {"ok": True, "message": "Denied."}
    lenv.fb.click_answer = {"ok": True, "url": "https://www.rec.us/done", "page": "Booked!"}
    assert answer(app, "approval.approve", waiting(app))[0] == {"ok": True, "message": "Approved and done."}


def test_an_error_after_the_click_is_uncertain_on_the_phone(app, lenv, monkeypatch):
    asked, real = waiting(app), app.o.finish

    def full_disk(rec, state, *args, **kwargs):
        if state == "done":
            raise OSError("first")
        return real(rec, state, *args, **kwargs)
    monkeypatch.setattr(app.o, "finish", full_disk)
    res, lines = answer(app, "approval.approve", asked)
    assert res == {"ok": False, "message": UNCERTAIN} and len(lenv.fb.ops("click")) == 1
    assert [line for line in lines if line[1] == "error"] == [["app", "error", "-", "OSError"]]


@pytest.mark.parametrize("op", ["approval.approve", "approval.always"])
@pytest.mark.parametrize("error,lines", [
    (ValueError("first"), []), (UnicodeError("first"), []),
    (OSError("first"), [["app", "error", "-", "OSError"]]), (KeyError("first"), [["app", "error", "-", "KeyError"]]),
    (execute.Refused("first"), [["app", "error", "-", "Refused"]])])
def test_an_error_deciding_a_purchase_is_uncertain_and_logged_as_before(app, lenv, monkeypatch, op, error, lines):
    asked = waiting(app)

    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(app.o, "decide", fail)
    assert answer(app, op, asked) == ({"ok": False, "message": UNCERTAIN}, lines)


@pytest.mark.parametrize("op,verb,args", [
    ("approval.deny", "purchase.confirm", PURCHASE),
    ("approval.approve", "job.run", {"name": "health-summary"}),
    ("approval.always", "job.run", {"name": "health-summary"})])
@pytest.mark.parametrize("error,message,lines", [
    (ValueError("first"), "first", []),
    (OSError("first"), "internal error (OSError); nothing was changed", [["app", "error", "-", "OSError"]])])
def test_an_error_in_a_denial_or_another_approval_keeps_its_words(app, lenv, monkeypatch, op, verb, args, error,
                                                                  message, lines):
    asked = waiting(app, verb, args)

    def fail(*a, **k):
        raise error
    monkeypatch.setattr(app.o, "decide", fail)
    assert answer(app, op, asked) == ({"ok": False, "message": message}, lines)


def test_a_refusal_meant_for_the_phone_keeps_its_words(app, lenv, monkeypatch):
    asked = waiting(app)

    def refuse(*args, **kwargs):
        raise appops.Refused("first")
    monkeypatch.setattr(app.o, "decide", refuse)
    assert answer(app, "approval.approve", asked) == ({"ok": False, "message": "first"}, [])


# ----------------------------------------------------------------------------- 4. unchanged words

@pytest.mark.parametrize("why", list(CLICK_SENTENCES))
def test_these_click_codes_keep_their_words(lenv, why):
    lenv.fb.click_answer = {"ok": False, "why": why, "shown": "Book"}
    rid, _ = send(lenv, "purchase.confirm", PURCHASE)
    decide(lenv, rid)
    rec = store.load_record(rid)
    assert rec["state"] == "failed"
    assert rec["message"] == f'nothing was clicked: {CLICK_SENTENCES[why]} (the button says "Book")'


@pytest.mark.parametrize("why", list(FILL_SENTENCES))
def test_these_fill_codes_keep_their_words(pay, why):
    ref = approved(pay)
    pay.fb.fill_answer = {"ok": False, "why": why, "detail": "seen", "total": "€89.00"}
    rid = fill(pay, ref)["id"]
    words = f"{FILL_SENTENCES[why]} (seen)"
    if why in ("total_over", "currency_differs"):
        want = (f"stopped before paying: {words} (page: €89.00, approved: 79.00 EUR). Nothing was paid. "
                "Tell the owner and send a new pay.summary.")
    else:
        want = f"nothing was paid: {words}. Tell the owner briefly."
    assert store.load_record(rid)["message"] == want and payments.load_rec(ref)["state"] == "refused"
