# SPDX-License-Identifier: AGPL-3.0-only
"""Payment records (selfadmin/payrecords.py), all against a fake browser in a temp state folder.

The invariants:
  * off by default, and while off nothing is written to the records folder;
  * on only when the old path has nothing open, refused with a clear message otherwise;
  * while on, the `started` line is synced before the first input that could pay, and if it
    can't be saved nothing is typed or pressed;
  * a crash after `started` never repeats the payment: the summary can't pay again, the payment
    is shown as unclear, counted in the monthly limit and warned about in the next summary;
  * off always works and is the rollback.
"""
import json
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from test_payments import CVC, MAIN, NUMBER, fill, model, pay, summarise  # noqa: E402,F401
from test_selfadmin import env, send  # noqa: E402,F401
from selfadmin import ops as opsmod, payments, payrecords  # noqa: E402
from selfadmin.execute import Refused  # noqa: E402


CARD_KEYS = {"card", "number", "cvc", "exp"}


class Crash(BaseException):
    """The host process dying in the middle of a payment (not an Exception: nothing catches it)."""


def approved(o, amount="79.00"):
    ref, text = summarise(o, amount)
    o.chats.bot(MAIN, text)
    o.chats.owner_tg(MAIN, "pay")
    return ref, text


def crash_in_browser(o):
    def boom(cmd, timeout=60):
        if cmd["op"] in ("pay_fill", "pay_saved"):
            raise Crash()
        raise AssertionError(cmd["op"])
    return boom


def on(o):
    assert payrecords.enable(o.clock[0], "test") == "Payment records are ON."


def test_off_by_default_and_nothing_is_written(pay):
    assert not payrecords.is_on()
    ref, _ = approved(pay)
    assert fill(pay, ref)["data"]["state"] == "paid"
    assert not os.path.exists(payrecords.rdir())
    assert "unresolved" not in send(pay, "pay.status", {})[1]["data"]


def test_on_journals_start_before_input_and_the_outcome_after(pay, monkeypatch):
    on(pay)
    seen = []
    real = pay.fb

    def watch(cmd, timeout=60):
        if cmd["op"] == "pay_fill":
            seen.append([e["event"] for e in payrecords.journal()])
        return real(cmd, timeout)
    monkeypatch.setattr(payments.browser, "run", watch)
    ref, _ = approved(pay)
    assert fill(pay, ref)["data"]["state"] == "paid"
    assert seen == [["switched-on", "started"]]                     # synced before the card was typed
    assert [(e["event"], e.get("result")) for e in payrecords.journal() if e["ref"] == ref] == \
        [("started", None), ("outcome", "paid")]
    assert payrecords.unresolved() == []
    text = open(os.path.join(payrecords.rdir(), "journal.jsonl"), encoding="utf-8").read()
    assert NUMBER not in text
    # The CVC as a field or a number of its own, not as a substring: "314" sits inside timestamps
    # such as 1796113140, which made a substring check fail at random.
    for line in text.splitlines():
        entry = json.loads(line)
        assert not CARD_KEYS & set(entry), entry
        for value in entry.values():
            if value != ref:
                assert CVC not in re.findall(r"\d+", str(value)), entry


def test_an_unsaved_record_means_nothing_is_typed(pay, monkeypatch):
    on(pay)
    ref, _ = approved(pay)

    def full(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(payrecords, "append", full)
    res = fill(pay, ref)
    assert res["state"] == "failed" and "nothing was paid" in res["message"] and not pay.fb.fills()
    assert payments.load_rec(ref)["state"] == "refused"
    assert fill(pay, ref)["state"] == "failed" and not pay.fb.fills()  # and that approval can't be used again


def test_a_crash_mid_payment_never_repeats_and_is_shown(pay, monkeypatch):
    on(pay)
    payments.save_settings({"enabled": True, "monthly": "100"})
    ref, _ = approved(pay)
    monkeypatch.setattr(payments.browser, "run", crash_in_browser(pay))
    with pytest.raises(Crash):
        payments.v_fill(pay, {"ref": ref})
    monkeypatch.setattr(payments.browser, "run", pay.fb)
    # the same summary never pays again
    assert fill(pay, ref)["state"] == "failed" and not pay.fb.fills()
    # it is unclear, counted like a paid one, and the owner sees it
    (u,) = payrecords.unresolved()
    assert u["ref"] == ref and u["result"] == ""
    assert payments.month_spent(pay.clock[0], "EUR") == 79.0
    status = send(pay, "pay.status", {})[1]
    assert ref in status["message"] and status["data"]["unresolved"][0]["ref"] == ref
    # a new summary on the same site warns; one over the limit (79 counted) is refused
    assert send(pay, "pay.summary", {"origin": "https://shop.example.com", "merchant": "Axolt", "items": "x",
                                     "amount": "79.00", "currency": "EUR"})[1]["state"] == "failed"
    pay.fb.total = "€20.00"
    ref2, text2 = summarise(pay, "20.00")
    assert "may already have gone through" in text2 and ref in text2
    # pay.check settles it from the page
    res = send(pay, "pay.check", {"ref": ref})[1]
    assert res["data"]["state"] == "paid" and payrecords.unresolved() == []
    assert payments.month_spent(pay.clock[0], "EUR") == 79.0     # counted once


def test_a_crash_before_the_start_line_is_not_unclear(pay, monkeypatch):
    on(pay)
    ref, _ = approved(pay)

    def die(*a, **k):
        raise Crash()
    monkeypatch.setattr(payrecords, "started", die)
    with pytest.raises(Crash):
        payments.v_fill(pay, {"ref": ref})
    assert payments.load_rec(ref)["state"] == "filling" and payments.load_rec(ref)["records"]
    assert not pay.fb.fills() and payrecords.unresolved() == []      # nothing was typed, so nothing to count
    assert payrecords.pending_old(pay.clock[0]) == []
    assert fill(pay, ref)["state"] == "failed" and not pay.fb.fills()


def test_on_is_refused_while_the_old_path_has_something_open(pay):
    ref, _ = approved(pay)
    with pytest.raises(Refused, match="waiting for approval"):
        payrecords.enable(pay.clock[0], "test")
    rec = payments.load_rec(ref)
    rec["state"] = "filling"                                        # an old crash: no journal knows it
    payments.save_rec(rec)
    with pytest.raises(Refused, match=f"{ref} \\(filling\\).*close REF"):
        payrecords.enable(pay.clock[0], "test")
    assert not payrecords.is_on()
    assert payrecords.close(ref, "not-paid", pay.clock[0], "test") == f"{ref} closed as not-paid."
    on(pay)
    assert payrecords.is_on() and payments.load_rec(ref)["state"] == "refused"


def test_off_is_the_rollback_and_always_works(pay, monkeypatch):
    on(pay)
    ref, _ = approved(pay)
    monkeypatch.setattr(payments.browser, "run", crash_in_browser(pay))
    with pytest.raises(Crash):
        payments.v_fill(pay, {"ref": ref})
    monkeypatch.setattr(payments.browser, "run", pay.fb)
    msg = payrecords.disable()
    assert "OFF" in msg and ref in msg and not payrecords.is_on()
    assert payments.month_spent(pay.clock[0], "EUR") == 0.0         # main's own count again
    ref2, _ = approved(pay)
    n = len(payrecords.journal())
    assert fill(pay, ref2)["data"]["state"] == "paid" and len(payrecords.journal()) == n


def test_the_host_shell_command(pay, capsys):
    assert opsmod.main(["payment-records"]) == 0 and "OFF" in capsys.readouterr().out
    assert opsmod.main(["payment-records", "on"]) == 0 and payrecords.is_on()
    assert opsmod.main(["payment-records", "close", "PAY-ZZZZ", "paid"]) == 1
    assert opsmod.main(["payment-records", "sideways"]) == 2
    assert opsmod.main(["payment-records", "off"]) == 0 and not payrecords.is_on()
