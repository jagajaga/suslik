# SPDX-License-Identifier: AGPL-3.0-only
"""Payments approved by the owner's own words (selfadmin/payments.py).

The invariants:
  * the card is read and handed to the browser only after: payments are on; a summary made by
    the host was shown in a direct chat with the owner; the owner's NEXT message there approves
    it in words; that message is his (his Telegram id marked as owner, or his Suslik app with
    the Suslik gateway's own copy); and the amount is within the summary and the limits;
  * the total on the page is checked again when the card is typed and just before the click;
  * a summary pays once;
  * no card number or CVC is in any result, record, log, audit line or panel file.
"""
import json
import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from test_selfadmin import T0, code_at, env, everything_written, new_id, send  # noqa: E402,F401
from test_logins import PSL  # noqa: E402
from selfadmin import cdpfill, domains, payments, store, understand  # noqa: E402

NUMBER = "4242424242424242"
CVC = "314"
OWNER = "100000001"                     # TELEGRAM_OWNER_ID of tests/fixtures/instance.env
MAIN = "agent:main:main"
THREAD = f"agent:main:main:thread:{OWNER}:5001"
GROUP = "agent:main:telegram:group:-100123"
ORIGIN = "https://shop.example.com"


# What the host's model answers (selfadmin/understand.py), as it answered on typical replies when
# measured; anything not listed is "unavailable", which must never approve.
REPLIES = {
    "pay": "approve", "Pay": "approve", "yes pay €79": ("approve", "79", "EUR"), "да, оплачивай": "approve",
    "оплати": "approve", "go ahead and pay": "approve", "pay 80": ("approve", "80", ""), "оплачивай": "approve",
    "yes": "approve", "да": "approve", "ok": "approve", "Ок": "approve", "давай": "approve", "👍": "approve",
    "sure": "approve", "конечно": "approve", "go": "approve", "Yes": "approve", "✓ Pay €79.00": "approve",
    "давай позже": "decline", "да, но подожди": "decline", "nice photo": "unrelated", "хм": "unclear",
    "don't pay": "decline", "не оплачивай": "decline", "wait, pay later": "decline", "pay 70": ("approve", "70", ""),
    "yes pay €70": ("approve", "70", "EUR"), "pay 79 USD": ("approve", "79", "USD"), "cancel": "decline",
    "стоп, подожди": "decline", "Отправь": "unrelated", "Done": "unrelated",
}
SETTINGS = {
    "поставь лимит 120 за платёж и 450 в месяц": (True, "120", "450", "", ""),
    "Set the limit to 300 per payment and 900 a month": (True, "300", "900", "", ""),
    "limit 900 per month": (True, "", "900", "", ""), "поставь 120 за платёж": (True, "120", "", "", ""),
    "лимит 700 в месяц": (True, "", "700", "", ""), "лимит 400": (True, "", "", "", ""),
    "включи платежи": (True, "", "", "on", ""), "выключи платежи": (True, "", "", "off", ""),
    "поставь $120 за платёж": (True, "120", "", "", "USD"), "Я поднял лимит на карте": (False, "", "", "", ""),
    "лимит 400 в месяц и 500 в месяц": (True, "", "400", "", ""), "поставь лимит 5000 в месяц": (True, "", "5000", "", ""),
}
OUTCOMES = {"Thank you! Order #A-1001": "paid", "Approve in your bank app": "3ds", "Your card was declined": "declined"}
# The confirmation dialogs a shop opens after "Order now", and the button the host's model picks in each.
CONFIRMS = {"Place this order now for €79.00?": "Yes, order now", "Something went wrong.": "none"}
# What the Suslik gateway sends when the owner taps the Pay card (tests/fixtures/pay-card-answers.json; the
# gateway's side of it is suslik/test/cards.test.js).
FIX = json.load(open(os.path.join(ROOT, "tests", "fixtures", "pay-card-answers.json"), encoding="utf-8"))


def fake_model(purpose, system, user, schema, max_tokens=300):
    msg = json.loads(user)
    if purpose == "payment-reply":
        r = REPLIES.get(msg["message"])
        if r is None:
            raise understand.Unavailable("test: no answer")
        d, a, c = (r, "", "") if isinstance(r, str) else r
        return {"decision": d, "amount": a, "currency": c}
    if purpose == "payment-settings":
        r = SETTINGS.get(msg["message"])
        if r is None:
            raise understand.Unavailable("test: no answer")
        return dict(zip(("instruction", "per_payment", "monthly", "payments", "currency"), r))
    if purpose == "checkout-confirm":
        r = CONFIRMS.get(msg["dialog"])
        if r is None:
            raise understand.Unavailable("test: no answer")
        assert r == "none" or r in msg["buttons"]
        return {"button": r}
    if purpose == "checkout-outcome":
        for k, v in OUTCOMES.items():
            if msg["page"].startswith(k):
                return {"state": v}
        return {"state": "unclear"}
    raise understand.Unavailable("test: no answer")


class FakeBrowser:
    """Stands in for selfadmin/browser.run. Records every command; the card goes nowhere else."""

    def __init__(self):
        self.calls = []
        self.total = "€79.00"
        self.card_fields = True
        self.button = "Pay now"
        self.saved_answers = [{"ok": True, "state": "submitted", "signal": "moved", "url": ORIGIN + "/thank-you",
                               "total": "€79.00", "page": "Thank you! Order #A-1001 · €79.00"}]
        self.fill_answer = {"ok": True, "state": "paid", "url": ORIGIN + "/thank-you", "total": "€79.00",
                            "page": "Thank you! Order #A-1001 · €79.00 · Visa ending 4242"}

    def __call__(self, cmd, timeout=60):
        self.calls.append(json.loads(json.dumps(cmd)))
        if cmd["op"] == "pay_total":
            amount, cur = cdpfill.parse_amount(self.total, SYMBOLS)
            return {"ok": True, "url": ORIGIN + "/checkout", "total": self.total, "amount": amount, "currency": cur,
                    "button": cmd.get("button") or self.button, "card_fields": self.card_fields, "unknown": [],
                    "supports_exact_order": True}
        if cmd["op"] == "pay_fill":
            return dict(self.fill_answer)
        if cmd["op"] == "pay_saved":
            assert "card" not in cmd                      # a saved-card payment sends no card anywhere
            return dict(self.saved_answers.pop(0))
        if cmd["op"] == "pay_check":
            return {"ok": True, "state": "paid", "url": ORIGIN + "/thank-you", "page": "Thank you! Order #A-1001"}
        raise AssertionError(cmd["op"])

    def fills(self):
        return [c for c in self.calls if c["op"] in ("pay_fill", "pay_saved")]


AGENT_SCHEMA = """
CREATE TABLE session_windows (session_id TEXT PRIMARY KEY, session_key TEXT NOT NULL, created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL, transcript_updated_at INTEGER);
CREATE TABLE transcript_events (session_id TEXT NOT NULL, seq INTEGER NOT NULL, event_json TEXT, created_at INTEGER NOT NULL,
  event_zstd BLOB, PRIMARY KEY (session_id, seq));
"""
SUSLIK_SCHEMA = """
CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, role TEXT);
CREATE TABLE chats (id INTEGER PRIMARY KEY, session_key TEXT UNIQUE, user_id INTEGER);
CREATE TABLE messages (chat_id INTEGER, id INTEGER, role TEXT, text TEXT, date INTEGER);
CREATE TABLE cards (id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, spec TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'open', answer TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL);
INSERT INTO users VALUES (1, 'owner', 'owner'), (2, 'tester', 'test');
"""


class Chats:
    """The gateway's session store and the Suslik gateway's database, as the host reads them."""

    def __init__(self, o, tmp):
        self.o, self.agent, self.suslik = o, str(tmp / "agent.sqlite"), str(tmp / "suslik.sqlite")
        with sqlite3.connect(self.agent) as c:
            c.executescript(AGENT_SCHEMA)
        with sqlite3.connect(self.suslik) as c:
            c.executescript(SUSLIK_SCHEMA)
        self.tick = 0

    def suslik_chat(self, key, user=1):
        with sqlite3.connect(self.suslik) as c:
            c.execute("INSERT INTO chats (session_key, user_id) VALUES (?, ?)", (key, user))
            return c.execute("SELECT id FROM chats WHERE session_key = ?", (key,)).fetchone()[0]

    def add(self, key, role, text, meta=None, provenance=None, session_id=None):
        self.tick += 1
        at = int(self.o.clock[0] * 1000) + self.tick * 10
        sid = session_id or ("s-" + key)
        msg = {"role": role, "content": [{"type": "text", "text": text}] if role == "assistant" else text,
               "timestamp": at}
        if meta is not None:
            msg["__openclaw"] = meta
        if provenance:
            msg["provenance"] = {"kind": provenance}
        with sqlite3.connect(self.agent) as c:
            c.execute("INSERT OR IGNORE INTO session_windows VALUES (?, ?, ?, ?, ?)", (sid, key, at, at, at))
            c.execute("UPDATE session_windows SET updated_at = ?, transcript_updated_at = ? WHERE session_id = ?", (at, at, sid))
            seq = c.execute("SELECT coalesce(max(seq), 0) + 1 FROM transcript_events WHERE session_id = ?", (sid,)).fetchone()[0]
            c.execute("INSERT INTO transcript_events VALUES (?, ?, ?, ?, NULL)",
                      (sid, seq, json.dumps({"type": "message", "message": msg}), at))
        return at

    def bot(self, key, text):
        return self.add(key, "assistant", text)

    def owner_tg(self, key, text):
        return self.add(key, "user", text, {"senderIsOwner": True, "senderId": OWNER,
                                            "transport": {"channel": "telegram"}})

    def contact_tg(self, key, text, sender="555"):
        return self.add(key, "user", text, {"senderIsOwner": False, "senderId": sender,
                                            "transport": {"channel": "telegram"}})

    def owner_app(self, key, text, in_db=True, chat_user=1):
        at = self.add(key, "user", text, {"senderName": "suslik-gateway", "senderId": "745e"}, "external_user")
        if in_db:
            with sqlite3.connect(self.suslik) as c:
                row = c.execute("SELECT id FROM chats WHERE session_key = ?", (key,)).fetchone()
                cid = row[0] if row else None
                if cid is None:
                    c.execute("INSERT INTO chats (session_key, user_id) VALUES (?, ?)", (key, chat_user))
                    cid = c.execute("SELECT id FROM chats WHERE session_key = ?", (key,)).fetchone()[0]
                c.execute("INSERT INTO messages VALUES (?, ?, 'user', ?, ?)", (cid, self.tick, text, at // 1000))
        return at

    def chat_id(self, key, user=1):
        with sqlite3.connect(self.suslik) as c:
            row = c.execute("SELECT id FROM chats WHERE session_key = ?", (key,)).fetchone()
        return row[0] if row else self.suslik_chat(key, user)

    def pay_card(self, key, spec, created=None, chat_user=1):
        """The bot's suslik_card call: the gateway stores the card in the chat (open)."""
        self.tick += 1
        cid = f"c_{self.tick:012d}"
        with sqlite3.connect(self.suslik) as c:
            c.execute("INSERT INTO cards (id, chat_id, user_id, spec, created_at) VALUES (?, ?, ?, ?, ?)",
                      (cid, self.chat_id(key, chat_user), chat_user, json.dumps(spec, ensure_ascii=False),
                       int(self.o.clock[0]) if created is None else created))
        return cid

    def tap(self, key, cid, action="submit", via="app", record=True):
        """The owner's tap on a card, from his app or in Telegram: the gateway records the answer on the card and
        sends the bot its answer prompt (cards.js `settle`), exactly as the fixture shows."""
        spec = {}
        with sqlite3.connect(self.suslik) as c:
            row = c.execute("SELECT spec FROM cards WHERE id = ?", (cid,)).fetchone()
            spec = json.loads(row[0]) if row else {}
            if record and row:
                c.execute("UPDATE cards SET state = 'answered', answer = ? WHERE id = ?",
                          (json.dumps({"action": action, "summary": "", "at": int(self.o.clock[0]), "via": via}), cid))
        which = "pay" if action == "submit" else "cancel"
        prompt = FIX[which].replace(FIX["id"], cid).replace(FIX["card"]["title"], spec.get("title", FIX["card"]["title"]))
        summary = FIX[f"{which}_summary"].replace(FIX["card"]["submit"], spec.get("submit", FIX["card"]["submit"]))
        at = self.add(key, "user", prompt, {"senderIsOwner": True, "senderName": "suslik-gateway", "senderId": "745e"},
                      "external_user")
        with sqlite3.connect(self.suslik) as c:
            c.execute("INSERT INTO messages VALUES (?, ?, 'user', ?, ?)", (self.chat_id(key), self.tick, summary, at // 1000))
        return at


SYMBOLS = {"€": "EUR", "$": "USD", "£": "GBP", "₽": "RUB"}      # what a browser's Intl gives an English page


@pytest.fixture(autouse=True)
def model(monkeypatch):
    monkeypatch.setattr(understand, "ask", fake_model)


@pytest.fixture
def pay(env, monkeypatch, tmp_path):
    monkeypatch.setattr(domains, "suffixes", lambda path=None: PSL)
    chats = Chats(env, tmp_path)
    monkeypatch.setenv("PAYMENTS_AGENT_DB", chats.agent)
    monkeypatch.setenv("PAYMENTS_SUSLIK_DB", chats.suslik)
    fb = FakeBrowser()
    monkeypatch.setattr(payments.browser, "run", fb)
    payments.save_card(payments.validate_card({"number": NUMBER, "exp": "12/39", "cvc": CVC, "name": "Test Person",
                                               "address": {"line1": "1 Test St", "city": "Paris", "postal": "75099"}}))
    payments.save_settings({"enabled": True})
    env.fb, env.chats = fb, chats
    return env


def summarise(o, amount="79.00", currency="EUR"):
    rid, res = send(o, "pay.summary", {"origin": ORIGIN, "merchant": "Axolt", "items": "1-month subscription",
                                       "delivery": "Paris, standard, free", "amount": amount, "currency": currency})
    assert res["state"] == "done", res
    return res["data"]["ref"], res["data"]["summary"]


def fill(o, ref):
    o.clock[0] += 5
    return send(o, "pay.fill", {"ref": ref})[1]


def shows(obj, secret: str, skip=(), scrub: str = "") -> bool:
    """Whether parsed JSON shows `secret` (a CVC): in a key or a string value (with `scrub` removed), or as a number
    equal to it. Numbers are never searched for its digits: the panel's timestamps hold any three digits, and a
    substring search of the serialized file "found" CVC 987 in "generated": 1798798710. Keys in `skip` (ciphertext,
    a MAC: random text) are left out."""
    if isinstance(obj, dict):
        return any(k not in skip and (shows(k, secret, skip, scrub) or shows(v, secret, skip, scrub))
                   for k, v in obj.items())
    if isinstance(obj, list):
        return any(shows(v, secret, skip, scrub) for v in obj)
    if isinstance(obj, str):
        return secret in (obj.replace(scrub, "") if scrub else obj)
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        return obj == int(secret)
    return False


def test_shows_reads_values_not_the_digits_of_timestamps():
    assert not shows({"generated": 1798798710, "at": 1798798710.5, "ct": "x987y"}, "987", skip={"ct"})
    assert shows({"note": "cvc 987"}, "987") and shows({"cvc": 987}, "987") and shows({"987": 1}, "987")
    assert shows([{"a": ["x", "098765"]}], "987") and not shows({"ref": "r987", "why": "r987"}, "987", skip={"ref"}, scrub="r987")


def no_card_anywhere(o):
    text = everything_written(o.tmp)
    assert NUMBER not in text and "4242 4242 4242 4242" not in text
    assert f'"cvc": "{CVC}"' not in text and f'"cvc":"{CVC}"' not in text


# ----------------------------------------------------------------------------- the happy path

def test_summary_then_owner_words_then_the_host_pays_once(pay):
    ref, text = summarise(pay)
    assert ref.startswith("PAY-") and "79.00 EUR" in text and "•••• 4242" in text and "Axolt" in text
    assert "shop.example.com" in text and "Paris, standard" in text
    pay.chats.bot(THREAD, text)
    pay.chats.owner_tg(THREAD, "да, оплачивай")
    res = fill(pay, ref)
    assert res["state"] == "done" and res["data"]["state"] == "paid", res
    assert "A-1001" in res["data"]["page"]
    (call,) = pay.fb.fills()
    assert call["card"]["number"] == NUMBER and call["card"]["cvc"] == CVC     # only the filler gets it
    assert call["amount"] == "79.00" and call["currency"] == "EUR" and call["site"] == "example.com"
    again = fill(pay, ref)                                                      # a summary pays once
    assert again["state"] == "failed" and len(pay.fb.fills()) == 1
    assert [e["result"] for e in payments.log_entries() if e.get("result")] == ["paid"]
    assert payments.month_spent(pay.clock[0], "EUR") == 79.0
    no_card_anywhere(pay)


def test_the_owners_suslik_app_counts_when_its_gateway_has_the_message(pay):
    key = "agent:main:dashboard:abc"
    pay.chats.suslik_chat(key)
    ref, text = summarise(pay)
    pay.chats.bot(key, text)
    pay.chats.owner_app(key, "yes pay €79")
    assert fill(pay, ref)["data"]["state"] == "paid"


# ----------------------------------------------------------------------------- the gate

def test_without_an_answer_nothing_is_read_or_typed(pay):
    ref, text = summarise(pay)
    res = fill(pay, ref)                       # summary not even shown
    assert res["state"] == "failed" and "not shown" in res["message"]
    pay.chats.bot(MAIN, text)
    res = fill(pay, ref)
    assert res["state"] == "failed" and "not answered" in res["message"]
    assert not pay.fb.fills()


@pytest.mark.parametrize("who", ["contact", "contact_owner_flag", "other_session", "tool", "app_not_in_db",
                                 "app_test_user", "group"])
def test_an_approval_from_anyone_but_the_owner_is_refused(pay, who):
    ref, text = summarise(pay)
    key = GROUP if who == "group" else MAIN
    if who != "app_test_user":
        pay.chats.bot(key, text)
    if who == "contact":
        pay.chats.contact_tg(key, "pay")
    elif who == "contact_owner_flag":           # flagged as owner but another sender id
        pay.chats.add(key, "user", "pay", {"senderIsOwner": True, "senderId": "555", "transport": {"channel": "telegram"}})
    elif who == "other_session":
        pay.chats.add(key, "user", "pay", {"senderIsOwner": True, "senderId": OWNER,
                                           "transport": {"channel": "telegram"}}, "inter_session")
    elif who == "tool":
        pay.chats.add(key, "user", "pay", {}, "internal_system")
    elif who == "app_not_in_db":                # the transcript says Suslik, the Suslik gateway never saw it
        pay.chats.suslik_chat(key)
        pay.chats.owner_app(key, "pay", in_db=False)
    elif who == "app_test_user":
        k = "agent:main:dashboard:test"
        pay.chats.bot(k, text)
        pay.chats.owner_app(k, "pay", chat_user=2)
    elif who == "group":
        pay.chats.owner_tg(key, "pay")
    res = fill(pay, ref)
    assert res["state"] == "failed", res
    assert not pay.fb.fills()


def test_a_summary_in_other_words_is_not_enough(pay):
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, "Shall I pay 79.00 EUR at Axolt with your card?")       # no reference, no card
    pay.chats.owner_tg(MAIN, "pay")
    res = fill(pay, ref)
    assert res["state"] == "failed" and "not shown" in res["message"] and not pay.fb.fills()


def test_a_yes_after_a_question_still_approves(pay):
    # Owner: any positive reply pays, not only the very first message after the summary.
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    pay.chats.owner_tg(MAIN, "what is the delivery date?")
    pay.chats.owner_tg(MAIN, "ok")
    fill(pay, ref)
    assert len(pay.fb.fills()) == 1


def test_questions_alone_never_approve(pay):
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    pay.chats.owner_tg(MAIN, "what is the delivery date?")
    pay.chats.owner_tg(MAIN, "and the warranty?")
    assert fill(pay, ref)["state"] == "failed" and not pay.fb.fills()


APP = "agent:main:dashboard:pay"                       # one of the owner's Suslik app chats
TOPIC = f"agent:main:main:thread:{OWNER}:7001"          # his Telegram topic of a Suslik chat (the card shows in both)


def card_summary(o, key=APP):
    """pay.summary in `key`, its Pay card shown there by the bot and the summary sent: (ref, card id)."""
    rid, res = send(o, "pay.summary", {"origin": ORIGIN, "merchant": "Example Shop", "items": "1 test box",
                                       "delivery": "Paris, standard, free", "amount": "79.00", "currency": "EUR"})
    assert res["state"] == "done", res
    cid = o.chats.pay_card(key, res["data"]["card"])
    o.chats.bot(key, res["data"]["summary"])
    return res["data"]["ref"], cid


def test_the_pay_card_is_the_one_the_gateway_contract_names():
    rec = {"ref": "PAY-TEST", "amount": "79.00", "currency": "EUR", "merchant": "Example Shop", "items": "1 test box",
           "brand": "Visa", "last4": "4242"}
    assert payments.pay_card(rec) == FIX["card"]
    assert payments.read_reply(FIX["pay"], "79.00", "EUR")["decision"] == "approve"
    assert payments.read_reply(FIX["cancel"], "79.00", "EUR")["decision"] == "decline"
    assert payments.read_reply(FIX["pay"], "12.00", "EUR")["decision"] == "unrelated"     # another amount's card


@pytest.mark.parametrize("key,via", [(APP, "app"), (TOPIC, "telegram")])
def test_his_tap_on_pay_pays_like_his_words(pay, key, via):
    # Owner: "сделать кнопку интерактивную"; his tap counts exactly like "yes". On 2026-11-29 it was
    # ignored twice ("the owner did not say yes yet"): the gate read action "confirm", the gateway sends "submit".
    ref, cid = card_summary(pay, key)
    pay.chats.tap(key, cid, via=via)
    res = fill(pay, ref)
    assert res["state"] == "done" and res["data"]["state"] == "paid", res
    assert len(pay.fb.fills()) == 1 and payments.load_rec(ref)["approval"]["session_key"] == key


def test_cancel_on_the_pay_card_does_not_pay(pay):
    ref, cid = card_summary(pay)
    pay.chats.tap(APP, cid, action="cancel")
    assert fill(pay, ref)["state"] == "failed" and not pay.fb.fills()


@pytest.mark.parametrize("how", ["not_recorded", "recorded_cancel", "other_card", "old_card", "test_user", "bot_says"])
def test_a_tap_counts_only_as_the_gateway_recorded_it(pay, how):
    """The tap is checked in the gateway's own card record: the Pay card of this amount in his chat, made after the
    summary, answered with Pay. A transcript line that only looks like a tap (or the bot's own words) never pays."""
    key = APP
    if how == "test_user":
        key = "agent:main:dashboard:tester"
        pay.chats.suslik_chat(key, user=2)
    ref, cid = card_summary(pay, key)
    if how == "not_recorded":
        pay.chats.tap(key, cid, record=False)
    elif how == "recorded_cancel":
        pay.chats.tap(key, cid, record=False)
        with sqlite3.connect(pay.chats.suslik) as c:
            c.execute("UPDATE cards SET state = 'answered', answer = ? WHERE id = ?", (json.dumps({"action": "cancel"}), cid))
    elif how == "other_card":
        other = pay.chats.pay_card(key, {"kind": "confirm", "title": "Send the draft?", "submit": "Send", "cancel": "Cancel"})
        pay.chats.tap(key, other)                         # then a prompt claiming the Pay card's title for it
        pay.chats.add(key, "user", FIX["pay"].replace(FIX["id"], other),
                      {"senderIsOwner": True, "senderName": "suslik-gateway", "senderId": "745e"}, "external_user")
    elif how == "old_card":
        with sqlite3.connect(pay.chats.suslik) as c:
            c.execute("UPDATE cards SET created_at = ? WHERE id = ?", (int(pay.clock[0]) - 3600, cid))
        pay.chats.tap(key, cid)
    elif how == "test_user":
        pay.chats.tap(key, cid)
    elif how == "bot_says":
        pay.chats.bot(key, FIX["pay"].replace(FIX["id"], cid))
    res = fill(pay, ref)
    assert res["state"] == "failed", res
    assert not pay.fb.fills()


def test_typed_words_and_a_tap_both_approve_and_a_contact_never_does(pay):
    ref, cid = card_summary(pay, TOPIC)
    pay.chats.contact_tg(TOPIC, "pay")                   # someone else in a Telegram chat: not him
    assert fill(pay, ref)["state"] == "failed" and not pay.fb.fills()
    pay.chats.owner_tg(TOPIC, "Pay")                     # his own words in his topic
    assert fill(pay, ref)["data"]["state"] == "paid" and len(pay.fb.fills()) == 1


def test_taking_it_back_after_approving_stops_the_payment(pay):
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    pay.chats.owner_tg(MAIN, "pay")
    pay.chats.owner_tg(MAIN, "стоп, подожди")
    assert fill(pay, ref)["state"] == "failed" and not pay.fb.fills()


def test_an_approval_for_a_lower_amount_is_refused(pay):
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    pay.chats.owner_tg(MAIN, "yes pay €70")
    res = fill(pay, ref)
    assert res["state"] == "failed" and "lower amount" in res["message"] and not pay.fb.fills()


def test_an_approval_in_another_currency_is_refused(pay):
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    pay.chats.owner_tg(MAIN, "pay 79 USD")
    assert fill(pay, ref)["state"] == "failed" and not pay.fb.fills()


def test_a_summary_shown_in_two_chats_is_refused(pay):
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    pay.chats.bot(THREAD, text)
    pay.chats.owner_tg(MAIN, "pay")
    assert fill(pay, ref)["state"] == "failed" and not pay.fb.fills()


def test_a_summary_expires(pay):
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    pay.chats.owner_tg(MAIN, "pay")
    pay.clock[0] += payments.SUMMARY_TTL + 1
    assert fill(pay, ref)["state"] == "failed" and not pay.fb.fills()


def test_an_amount_changed_at_submit_stops_before_paying(pay):
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    pay.chats.owner_tg(MAIN, "pay")
    pay.fb.fill_answer = {"ok": False, "why": "total_over", "total": "€89.00"}
    res = fill(pay, ref)
    assert res["state"] == "failed" and "higher than the approved" in res["message"] and "Nothing was paid" in res["message"]
    assert payments.load_rec(ref)["state"] == "refused"           # asks again: a new summary is needed
    assert fill(pay, ref)["state"] == "failed" and len(pay.fb.fills()) == 1
    assert payments.month_spent(pay.clock[0], "EUR") == 0


def test_the_summary_must_match_the_page(pay):
    pay.fb.total = "€89.00"
    rid, res = send(pay, "pay.summary", {"origin": ORIGIN, "merchant": "Axolt", "items": "x", "amount": "79.00",
                                         "currency": "EUR"})
    assert res["state"] == "failed" and "89.00" in res["message"]


@pytest.mark.parametrize("amount,spent,why", [("250.00", 0, "per-payment"), ("150.00", 400, "monthly")])
def test_limits_the_owner_set_are_enforced(pay, amount, spent, why):
    payments.save_settings({"enabled": True, "per_payment": "200", "monthly": "500"})
    if spent:
        payments.log_attempt({"ref": "PAY-OLD1", "amount": f"{spent}.00", "currency": "EUR", "result": "paid"},
                             pay.clock[0])
    pay.fb.total = f"€{amount}"
    rid, res = send(pay, "pay.summary", {"origin": ORIGIN, "merchant": "Shop", "items": "x", "amount": amount,
                                         "currency": "EUR"})
    assert res["state"] == "failed" and why in res["message"]


def test_no_limits_by_default(pay):
    # Owner: "delete these limits in general" -- his approval of each payment is the gate.
    pay.fb.total = "€900.00"
    rid, res = send(pay, "pay.summary", {"origin": ORIGIN, "merchant": "Shop", "items": "x", "amount": "900.00",
                                         "currency": "EUR"})
    assert res["state"] != "failed", res


def test_a_payment_in_another_currency_is_not_refused(pay):
    # His card pays in any currency; a EUR limit does not block a USD payment (no exchange-rate guessing).
    payments.save_settings({"enabled": True, "per_payment": "100", "monthly": "100"})
    pay.fb.total = "$285.98"
    rid, res = send(pay, "pay.summary", {"origin": ORIGIN, "merchant": "Analogue", "items": "Pocket",
                                         "amount": "285.98", "currency": "USD"})
    assert res["state"] != "failed", res


def test_limits_are_checked_again_when_paying(pay):
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    pay.chats.owner_tg(MAIN, "pay")
    payments.save_settings({"enabled": True, "monthly": "50"})      # lowered meanwhile
    assert fill(pay, ref)["state"] == "failed" and not pay.fb.fills()


def test_the_kill_switch_stops_everything(pay):
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    pay.chats.owner_tg(MAIN, "pay")
    payments.save_settings({"enabled": False})
    res = fill(pay, ref)
    assert res["state"] == "failed" and "switched off" in res["message"] and not pay.fb.fills()
    rid, res = send(pay, "pay.summary", {"origin": ORIGIN, "merchant": "S", "items": "x", "amount": "79.00", "currency": "EUR"})
    assert res["state"] == "failed" and not pay.fb.calls[1:]


def test_3ds_and_check(pay):
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    pay.chats.owner_tg(MAIN, "оплати")
    pay.fb.fill_answer = {"ok": True, "state": "3ds", "url": ORIGIN + "/3ds", "page": "Approve in your bank app"}
    res = fill(pay, ref)
    assert res["data"]["state"] == "3ds" and "bank app" in res["message"]
    assert payments.month_spent(pay.clock[0], "EUR") == 79.0                  # counted while it may go through
    res = send(pay, "pay.check", {"ref": ref})[1]
    assert res["data"]["state"] == "paid"


# ----------------------------------------------------------------------------- a card the shop has saved

def saved_summary(o, button="Order now"):
    """A subscription page with no card fields: the shop charges the card it keeps when "Order now" is pressed."""
    o.fb.card_fields, o.fb.button = False, ""
    rid, res = send(o, "pay.summary", {"origin": ORIGIN, "merchant": "Example Shop", "items": "subscription box retry",
                                       "delivery": "Paris, standard, free", "amount": "79.00", "currency": "EUR",
                                       **({"button_text": button} if button else {})})
    return res


def test_a_saved_card_checkout_is_summarised_as_such(pay):
    res = saved_summary(pay)
    assert res["state"] == "done" and res["data"]["mode"] == "saved", res
    text, card = res["data"]["summary"], res["data"]["card"]
    assert "the one saved at Example Shop" in text and '"Order now"' in text and "•••• 4242" not in text
    assert card["title"] == "Pay €79.00?" and "saved at Example Shop" in card["text"] and "4242" not in card["text"]
    assert payments.load_rec(res["data"]["ref"])["button_text"] == "Order now"


def test_a_saved_card_checkout_needs_its_final_button_named(pay):
    res = saved_summary(pay, button="")
    assert res["state"] == "failed" and "--button-text" in res["message"]


@pytest.mark.parametrize("approve", ["words", "tap"])
def test_after_his_approval_the_host_presses_order_now_itself(pay, approve):
    # Owner: "it must be allowed to do anything". The page has no card fields; the host checks the total
    # and presses the shop's own button. No card is read or sent for it.
    res = saved_summary(pay)
    ref = res["data"]["ref"]
    if approve == "tap":
        cid = pay.chats.pay_card(APP, res["data"]["card"])
        pay.chats.bot(APP, res["data"]["summary"])
        pay.chats.tap(APP, cid)
    else:
        pay.chats.bot(MAIN, res["data"]["summary"])
        pay.chats.owner_tg(MAIN, "ok")
    out = fill(pay, ref)
    assert out["state"] == "done" and out["data"]["state"] == "paid", out
    assert "A-1001" in out["data"]["page"] and "saved at Example Shop" in out["message"]
    (call,) = pay.fb.fills()
    assert call["op"] == "pay_saved" and call["button"] == "Order now" and call["amount"] == "79.00"
    assert call["currency"] == "EUR" and "card" not in call
    assert [e["result"] for e in payments.log_entries() if e.get("result")] == ["paid"]
    assert payments.month_spent(pay.clock[0], "EUR") == 79.0
    assert fill(pay, ref)["state"] == "failed" and len(pay.fb.fills()) == 1          # it pays once
    no_card_anywhere(pay)


def approved_saved(o):
    res = saved_summary(o)
    o.chats.bot(MAIN, res["data"]["summary"])
    o.chats.owner_tg(MAIN, "pay")
    return res["data"]["ref"]


def test_a_saved_card_checkout_whose_total_went_up_is_refused(pay):
    ref = approved_saved(pay)
    pay.fb.saved_answers = [{"ok": False, "why": "total_over", "total": "€89.00"}]
    res = fill(pay, ref)
    assert res["state"] == "failed" and "higher than the approved" in res["message"] and "Nothing was paid" in res["message"]
    assert payments.month_spent(pay.clock[0], "EUR") == 0 and payments.load_rec(ref)["state"] == "refused"


def test_a_saved_card_checkout_reports_3ds_and_a_decline(pay):
    ref = approved_saved(pay)
    pay.fb.saved_answers = [{"ok": True, "state": "3ds", "url": ORIGIN + "/3ds", "page": "Approve in your bank app"}]
    res = fill(pay, ref)
    assert res["data"]["state"] == "3ds" and "bank app" in res["message"]
    ref = approved_saved(pay)
    pay.fb.saved_answers = [{"ok": True, "state": "submitted", "signal": "alert", "url": ORIGIN + "/sub",
                             "page": "Your card was declined: insufficient funds."}]
    res = fill(pay, ref)
    assert res["data"]["state"] == "declined" and "insufficient funds" in res["data"]["page"]


def test_the_shops_confirmation_dialog_is_answered_with_its_confirm_button(pay):
    ref = approved_saved(pay)
    dialog = {"text": "Place this order now for €79.00?", "buttons": ["Cancel", "Yes, order now"]}
    pay.fb.saved_answers = [{"ok": True, "state": "confirm", "dialog": dialog, "url": ORIGIN + "/sub", "page": ""},
                            {"ok": True, "state": "submitted", "signal": "alert", "url": ORIGIN + "/sub",
                             "total": "€79.00", "page": "Thank you! Order #A-1001"}]
    res = fill(pay, ref)
    assert res["data"]["state"] == "paid", res
    first, second = pay.fb.fills()
    assert "confirm" not in first and second["confirm"] == "Yes, order now"
    assert second["dialog_text"] == dialog["text"] and second["amount"] == "79.00"


def test_a_dialog_with_nothing_to_confirm_is_read_as_the_result(pay):
    ref = approved_saved(pay)
    pay.fb.saved_answers = [{"ok": True, "state": "confirm", "url": ORIGIN + "/sub", "page": "Your card was declined",
                             "dialog": {"text": "Something went wrong.", "buttons": ["OK"]}}]
    res = fill(pay, ref)
    assert res["data"]["state"] == "declined" and len(pay.fb.fills()) == 1


def test_a_card_mode_summary_still_types_the_card(pay):
    ref, text = summarise(pay)
    assert payments.load_rec(ref)["mode"] == "card"
    pay.chats.bot(MAIN, text)
    pay.chats.owner_tg(MAIN, "pay")
    fill(pay, ref)
    (call,) = pay.fb.fills()
    assert call["op"] == "pay_fill" and call["card"]["number"] == NUMBER


# ----------------------------------------------------------------------------- the words

@pytest.mark.parametrize("text,ok", [
    ("pay", True), ("Pay", True), ("yes pay €79", True), ("да, оплачивай", True), ("оплати", True),
    ("go ahead and pay", True), (FIX["pay"], True), (FIX["cancel"], False),
    ("pay 80", True),
    ("> 💳 Pay 79.00 EUR?\nоплачивай", True),
    ("yes", True), ("да", True), ("ok", True), ("Ок", True), ("давай", True), ("👍", True), ("sure", True),
    ("конечно", True), ("go", True), ("Yes", True),
    ("[Suslik card answer] ✕ Cancel\n{\"title\":\"Pay €79.00?\",\"action\":\"cancel\"}", False),
    # a tap on some other card, or on the card of another amount, never approves
    ("[Suslik card answer] ✓ Отправить\n{\"card\":\"c_9\",\"kind\":\"confirm\",\"title\":\"Send the draft?\",\"action\":\"submit\"}", False),
    (FIX["pay"].replace("Pay €79.00", "Pay €12.00"), False),
    ("Отправь", False), ("Done", False),
    ("yes?", False), ("давай позже", False), ("да, но подожди", False), ("nice photo", False), ("хм", False),
    ("pay?", False), ("don't pay", False), ("не оплачивай", False),
    ("wait, pay later", False), ("pay 70", False), ("pay 79 USD", False), ("cancel", False), ("", False),
    ("pay " + "x" * 200, False),
])
def test_what_counts_as_approval(text, ok):
    assert payments.approves(text, "79.00", "EUR")[0] is ok


@pytest.mark.parametrize("text,amount,cur", [("€79.00", "79.00", "EUR"), ("79,00 €", "79.00", "EUR"),
                                             ("1 234,56 EUR", "1234.56", "EUR"), ("$1,234.56", "1234.56", "USD"),
                                             ("Pay now €79.00", "79.00", "EUR"), ("Total EUR 79", "79.00", "EUR")])
def test_amounts_are_read_as_printed(text, amount, cur):
    assert cdpfill.parse_amount(text, SYMBOLS) == (amount, cur)


def test_without_the_pages_symbols_only_iso_codes_name_a_currency():
    assert cdpfill.parse_amount("€79.00") == ("79.00", "")
    assert cdpfill.parse_amount("79 EUR") == ("79.00", "EUR")


class PageBrowser:
    """A browser whose page shows these amounts (for the filler's own check)."""

    def __init__(self, amounts, button=""):
        self.amounts, self.button = amounts, button

    def run(self, s, fn, *args):
        amounts = [{"money": a.lstrip("~"), "context": "", "struck": a.startswith("~")} for a in self.amounts]
        return {"ok": True, "url": ORIGIN, "amounts": amounts, "symbols": SYMBOLS, "count": 1,
                "buttons": [{"text": "pay now " + self.button, "money": self.button}]}


@pytest.mark.parametrize("amounts,button,why", [
    (["€79.00"], "€79.00", None), (["€89.00"], "", "total_over"), (["€70.00", "€9.00", "€79.00"], "", None),
    (["€79.00", "€89.00"], "", "total_over"), (["€79.00", "~€99.00"], "", None),
    ([], "€79.00", None), ([], "", "no_total"), (["$79.00"], "", "currency_differs"), (["€79.00"], "€80.00", "total_over"),
])
def test_the_filler_checks_the_total_on_the_page(amounts, button, why):
    """The total is never read lower than anything the page might charge: the largest amount in the approved
    currency (the pay button's included), struck-through old prices aside."""
    r = cdpfill._total_check(PageBrowser(amounts, button), "s", {"origin": ORIGIN, "site": "example.com",
                                                                 "amount": "79.00", "currency": "EUR"})
    assert r.get("why") == why and r["ok"] is (why is None)


# ----------------------------------------------------------------------------- the panel and the store

def stage(o, payload, code=None):
    d = {"action": "payments", "user": "tester", "ts": 1, "payments": payload}
    if code is not None:
        d["code"] = code
    with open(os.path.join(store.panel_dir(), "decisions", f"{new_id()}.json"), "w") as f:
        json.dump(d, f)
    o.process()
    o.clock[0] += 31


def test_the_panel_turns_off_without_a_code_but_on_only_with_one(pay):
    stage(pay, {"op": "off"})
    assert payments.settings()["enabled"] is False
    stage(pay, {"op": "save", "enabled": True, "per_payment": "900"})                     # no code
    assert payments.settings()["enabled"] is False and payments.settings()["per_payment"] == ""  # unchanged: no limits by default
    stage(pay, {"op": "save", "enabled": True, "per_payment": "900"}, code="000000")      # wrong code
    assert payments.settings()["enabled"] is False
    stage(pay, {"op": "save", "enabled": True, "per_payment": "300", "monthly": "600"}, code=code_at(pay.clock[0]))
    s = payments.settings()
    assert s["enabled"] is True and s["per_payment"] == "300.00" and s["monthly"] == "600.00"


def test_a_card_saved_from_the_panel_is_encrypted_and_never_shown(pay):
    other = "5555555555554444"
    stage(pay, {"op": "save", "enabled": True, "card": {"number": "5555 5555 5555 4444", "exp": "11/31", "cvc": "987",
                                                        "name": "A B", "address": {"postal": "75099"}}},
          code=code_at(pay.clock[0]))
    pub = payments.card_public()
    assert pub["brand"] == "Mastercard" and pub["last4"] == "4444" and pub["exp"] == "11/31"
    raw = open(payments.pdir("card.json")).read()
    # the CVC is kept, but only inside the ciphertext (random text, so not searched)
    assert other not in raw and not shows(json.loads(raw), "987", skip={"ct", "mac"})
    view = open(payments.panel_view_path()).read()
    assert "4444" in view and other not in view and not shows(json.loads(view), "987")
    card = payments.load_card()
    assert repr(card) == str(card) == f"{card}" == "<Card: hidden>" and card.fill()["number"] == other
    assert card.fill()["cvc"] == "987"
    with pytest.raises(TypeError):
        json.dumps(card)
    assert other not in everything_written(pay.tmp)


def test_an_invalid_card_is_not_saved(pay):
    stage(pay, {"op": "save", "card": {"number": "4242424242424241", "exp": "12/39", "cvc": "123"}}, code=code_at(pay.clock[0]))
    assert payments.card_public()["last4"] == "4242"
    assert "not valid" in json.load(open(payments.pdir("last-change.json")))["message"]


def test_a_tampered_card_file_is_refused(pay):
    rec = json.load(open(payments.pdir("card.json")))
    rec["mac"] = "0" * 64
    json.dump(rec, open(payments.pdir("card.json"), "w"))
    with pytest.raises(payments.Refused):
        payments.load_card()


def test_the_attempt_log_has_no_card_data(pay):
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    pay.chats.owner_tg(MAIN, "pay")
    fill(pay, ref)
    log = open(payments.pdir("log.jsonl")).read()
    assert ref in log and "paid" in log and NUMBER not in log
    assert not any(shows(json.loads(line), CVC, scrub=ref) for line in log.splitlines() if line.strip())


def test_page_text_returned_to_the_assistant_is_scrubbed(pay):
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    pay.chats.owner_tg(MAIN, "pay")
    pay.fb.fill_answer = {**pay.fb.fill_answer, "page": "Paid with 4242 4242 4242 4242, also 4000056655665556"}
    res = fill(pay, ref)
    assert "4242 4242 4242 4242" not in res["data"]["page"] and "4000056655665556" not in res["data"]["page"]


# ----------------------------------------------------------------------------- settings by the owner's words

def settings_call(o, **args):
    o.clock[0] += 2
    return send(o, "pay.settings", {k: v for k, v in args.items()})[1]


def test_the_owners_words_change_the_limits(pay):
    pay.chats.owner_tg(THREAD, "поставь лимит 120 за платёж и 450 в месяц")
    res = settings_call(pay, per_payment="120", monthly="450")
    assert res["state"] == "done", res
    s = payments.settings()
    assert (s["per_payment"], s["monthly"]) == ("120.00", "450.00")


def test_the_owners_app_message_counts_too(pay):
    pay.chats.owner_app("agent:main:suslik:77", "limit 900 per month")
    assert settings_call(pay, monthly="900")["state"] == "done"
    assert payments.settings()["monthly"] == "900.00"


def test_values_other_than_the_owners_are_refused(pay):
    before = payments.settings()
    pay.chats.owner_tg(THREAD, "поставь 120 за платёж")
    res = settings_call(pay, per_payment="500")
    assert res["state"] != "done" and "120" in res["message"]
    assert payments.settings() == before


@pytest.mark.parametrize("who", ["bot", "contact", "nobody"])
def test_only_the_owner_himself_can_change_them(pay, who):
    before = payments.settings()
    if who == "bot":
        pay.chats.bot(THREAD, "поставь лимит 5000 в месяц")
    elif who == "contact":
        pay.chats.contact_tg(THREAD, "поставь лимит 5000 в месяц")
    res = settings_call(pay, monthly="5000")
    assert res["state"] != "done"
    assert payments.settings() == before


def test_a_stale_instruction_is_refused(pay):
    pay.chats.owner_tg(THREAD, "лимит 700 в месяц")
    pay.clock[0] += 16 * 60
    assert settings_call(pay, monthly="700")["state"] != "done"


def test_one_message_changes_the_limits_once(pay):
    pay.chats.owner_tg(THREAD, "лимит 700 в месяц")
    assert settings_call(pay, monthly="700")["state"] == "done"
    payments.save_settings({**payments.settings(), "monthly": "200"})
    assert settings_call(pay, monthly="700")["state"] != "done"
    assert payments.settings()["monthly"] == "200"


def test_a_vague_message_is_refused(pay):
    pay.chats.owner_tg(THREAD, "лимит 400")
    assert settings_call(pay, monthly="400")["state"] != "done"


def test_switching_off_needs_no_words_but_on_does(pay):
    assert settings_call(pay, enabled="off")["state"] == "done"
    assert payments.settings()["enabled"] is False
    assert settings_call(pay, enabled="on")["state"] != "done"
    pay.chats.owner_tg(THREAD, "включи платежи")
    assert settings_call(pay, enabled="on")["state"] == "done"
    assert payments.settings()["enabled"] is True


@pytest.mark.parametrize("text,want", [
    ("поставь лимит 120 за платёж и 450 в месяц", {"per_payment": "120.00", "monthly": "450.00"}),
    ("Set the limit to 300 per payment and 900 a month", {"per_payment": "300.00", "monthly": "900.00"}),
    ("выключи платежи", {"enabled": False}),
    ("лимит 400", {}), ("сколько лимит в месяц?", {}), ("поставь $120 за платёж", {}),
    ("Я поднял лимит на карте", {}), ("лимит 400 в месяц и 500 в месяц", {}),
])
def test_what_the_owner_says(text, want):
    assert payments.owner_settings(text, "EUR")[0] == want


def test_nothing_is_approved_or_changed_when_the_model_cannot_answer(monkeypatch):
    def down(*a, **k):
        raise understand.Unavailable("HTTP 400")
    monkeypatch.setattr(understand, "ask", down)
    ok, why = payments.approves("pay", "79.00", "EUR")
    assert not ok and "tap Pay" in why
    assert payments.owner_settings("лимит 700 в месяц", "EUR")[0] == {}
    assert payments.takes_back("thanks", "79.00", "EUR")
    assert payments.approves(FIX["pay"], "79.00", "EUR") == (True, "")          # the tap needs no model


def test_the_model_cannot_slip_in_an_amount_the_owner_did_not_write(monkeypatch):
    monkeypatch.setattr(understand, "ask", lambda *a, **k: {"instruction": True, "per_payment": "", "monthly": "5000",
                                                             "payments": "", "currency": ""})
    assert payments.owner_settings("лимит 700 в месяц", "EUR")[0] == {}


def test_approval_reads_do_not_exhaust_the_change_budget(pay):
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    for _ in range(12):
        assert "not answered" in fill(pay, ref)["message"]
    pay.chats.owner_tg(MAIN, "pay")
    assert fill(pay, ref)["data"]["state"] == "paid"
    assert len(pay.fb.fills()) == 1
    assert fill(pay, ref)["state"] == "failed"
    assert len(pay.fb.fills()) == 1


def test_repeated_approval_checks_cannot_lock_out_a_verified_owner(pay):
    ref, text = summarise(pay)
    pay.chats.bot(MAIN, text)
    for _ in range(30):
        assert "not answered" in fill(pay, ref)["message"]
    assert not pay.fb.fills()
    pay.chats.owner_tg(MAIN, "pay")
    assert fill(pay, ref)["data"]["state"] == "paid"
    assert len(pay.fb.fills()) == 1


def test_new_pay_after_a_previous_tap_and_an_unclear_message(pay):
    ref, cid = card_summary(pay)
    pay.chats.tap(APP, cid)
    pay.chats.owner_app(APP, "what now?")
    assert fill(pay, ref)["state"] == "failed"
    pay.chats.owner_app(APP, "Pay")
    assert fill(pay, ref)["data"]["state"] == "paid"
    assert len(pay.fb.fills()) == 1


@pytest.mark.parametrize("later", ["pay 70", "pay 79 USD", "don't pay", "what now?"])
def test_a_later_restriction_overrides_a_tap(pay, later):
    ref, cid = card_summary(pay)
    pay.chats.tap(APP, cid)
    pay.chats.owner_app(APP, later)
    assert fill(pay, ref)["state"] == "failed"
    assert not pay.fb.fills()


def quick_setup(o, monkeypatch, words="Pay €79 at shop.example.com", *, recorded=True):
    monkeypatch.setenv("SELFADMIN_QUICK_PAY", "on")
    payments.payrecords.enable(o.clock[0], "test")
    o.chats.owner_app(APP, words, in_db=recorded)
    o.clock[0] += 2


@pytest.mark.parametrize("words", ["Pay €79 at shop.example.com", "Оплати 79,00 € на shop.example.com"])
def test_one_exact_order_pays_once_without_a_second_message(pay, monkeypatch, words):
    quick_setup(pay, monkeypatch, words)
    ref, _ = summarise(pay)
    assert payments.load_rec(ref)["quick"]["session_key"] == APP
    assert fill(pay, ref)["data"]["state"] == "paid"
    assert pay.fb.fills()[0]["exact_url"] == ORIGIN + "/checkout"
    ref2, _ = summarise(pay)
    assert fill(pay, ref2)["state"] == "failed"
    assert len(pay.fb.fills()) == 1
    no_card_anywhere(pay)


@pytest.mark.parametrize("amount,currency,words,ok", [
    ("99.99", "EUR", "Pay 99.99 EUR at shop.example.com", True),
    ("100.00", "EUR", "Pay €100 at shop.example.com", False),
    ("79.00", "USD", "Pay €79 at shop.example.com", False),
    ("79.00", "EUR", "Pay €79 at other.example.com", False),
    ("79.00", "EUR", "Pay €70 at shop.example.com", False),
    ("79.00", "EUR", "Pay €79 at shop.example.com?", False),
    ("79.00", "EUR", "Pay", False),
])
def test_quick_order_is_exact_and_strictly_under_100(pay, monkeypatch, amount, currency, words, ok):
    quick_setup(pay, monkeypatch, words)
    pay.fb.total = ("€" if currency == "EUR" else "$") + amount
    ref, _ = summarise(pay, amount, currency)
    assert bool(payments.load_rec(ref).get("quick")) is ok
    assert not pay.fb.fills()


@pytest.mark.parametrize("change", ["off", "missing", "cancel", "stale", "unresolved", "no_journal", "saved"])
def test_no_automatic_submission_on_stale_or_unverifiable_order(pay, monkeypatch, change):
    quick_setup(pay, monkeypatch, recorded=change != "missing")
    pay.fb.card_fields = change != "saved"
    ref, _ = summarise(pay)
    if change == "cancel":
        pay.chats.owner_app(APP, "cancel")
    elif change == "stale":
        pay.clock[0] += 300
    elif change == "off":
        monkeypatch.setenv("SELFADMIN_QUICK_PAY", "off")
    elif change == "no_journal":
        payments.payrecords.disable()
    elif change == "unresolved":
        payments.payrecords.started(payments.load_rec(ref), pay.clock[0])
    assert fill(pay, ref)["state"] == "failed"
    assert not pay.fb.fills()


def test_quick_checkout_rechecks_url_amount_and_currency():
    cmd = {"origin": ORIGIN, "site": "example.com", "amount": "79.00", "currency": "EUR", "exact_url": ORIGIN}
    assert cdpfill._total_check(PageBrowser(["€79.00"]), "s", cmd)["ok"]
    for money in ("€78.00", "€80.00", "$79.00"):
        assert not cdpfill._total_check(PageBrowser([money]), "s", cmd)["ok"]
    assert not cdpfill._total_check(PageBrowser(["€79.00"]), "s", {**cmd, "exact_url": ORIGIN + "/else"})["ok"]


def test_tap_on_a_different_order_at_the_same_price_is_rejected(pay):
    ref, _ = card_summary(pay)
    other = payments.pay_card({**payments.load_rec(ref), "ref": "PAY-2222" if ref != "PAY-2222" else "PAY-3333"})
    cid = pay.chats.pay_card(APP, other)
    pay.chats.tap(APP, cid)
    assert fill(pay, ref)["state"] == "failed"
    assert not pay.fb.fills()
