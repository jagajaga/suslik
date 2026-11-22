# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for the gmail_backup keep/drop classifier, which uses no word lists.

The decisions come from the structure mail already carries (list/bulk/auto headers, Gmail's
category labels, calendar parts and their iCalendar METHOD, who wrote) plus ONE cached verdict per
sender (person / organisation / automated / bookings) asked of the LLM in batches.

These guard a verified, real data loss. Appointments and calendar schedule mail were dropped BEFORE
ingest, so they never reached the vault or the graph:

  - a booking platform's "your appointment on Tuesday 09:30" was dropped as an app notification;
  - Google Calendar's "Notification: Train to … @ Wed 4 Mar 2026 18:52" was dropped as `calendar`.

Equally important is what must STAY dropped: the same platform's marketing, and the thousands of
accept/decline RSVP threads (high volume, no recall value). And a provider outage must never decide
anything: a thread whose sender has no verdict stays undecided and is retried.
"""

import base64
import importlib.util
import os

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gb = _load("gmail-importer/gmail_backup.py", "gmail_backup_classify")

ME = "alex@example.com"


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    monkeypatch.setattr(gb, "_kinds", {})
    monkeypatch.setattr(gb, "_KINDS_FILE", str(tmp_path / "sender-kinds.json"))
    monkeypatch.setattr(gb, "KEEP_CONTACTS", set())
    monkeypatch.setattr(gb, "LLM_AVAILABLE", False)
    monkeypatch.setattr(gb, "LLM_ON", False)


def _ics(method):
    return base64.urlsafe_b64encode(f"BEGIN:VCALENDAR\r\nMETHOD:{method}\r\nEND:VCALENDAR\r\n".encode()).decode()


def _msg(frm, subject, parts=None, labels=None, extra=None, to=ME):
    hs = [{"name": "From", "value": frm}, {"name": "To", "value": to}, {"name": "Subject", "value": subject}]
    hs += [{"name": k, "value": v} for k, v in (extra or {}).items()]
    return {"labelIds": labels or [], "payload": {"headers": hs, "parts": parts or []}}


BULK = {"List-Unsubscribe": "<mailto:u@list.example>"}
CAL_REPLY = [{"mimeType": "text/calendar", "body": {"data": _ics("REPLY")}}]


# --------------------------- structure ---------------------------

def test_bulk_headers_are_the_rfc_signals():
    assert gb.bulk_headers(_msg("a@x.example", "s", extra=BULK))
    assert gb.bulk_headers(_msg("a@x.example", "s", extra={"List-Id": "<l.x.example>"}))
    assert gb.bulk_headers(_msg("a@x.example", "s", extra={"Precedence": "bulk"}))
    assert gb.bulk_headers(_msg("a@x.example", "s", extra={"Auto-Submitted": "auto-generated"}))
    assert gb.bulk_headers(_msg("a@x.example", "s", extra={"Return-Path": "<>"}))
    assert not gb.bulk_headers(_msg("a@x.example", "s", extra={"Auto-Submitted": "no"}))
    assert not gb.bulk_headers(_msg("a@x.example", "s"))


def test_calendar_method_is_read_from_the_part():
    assert gb.calendar_method(_msg("a@x.example", "s", parts=CAL_REPLY)) == "REPLY"
    assert gb.calendar_method(_msg("a@x.example", "s", parts=[{"filename": "invite.ics", "body": {}}])) == ""
    assert gb.calendar_method(_msg("a@x.example", "s")) is None


# --------------------------- commitments ---------------------------

def test_booking_sender_is_kept_even_with_bulk_headers():
    gb._kinds["no-reply@clinic.example"] = "bookings"
    m = _msg("Clinic <no-reply@clinic.example>", "Votre rendez-vous du lundi 3 mars 2030 à 10h00", extra=BULK)
    keep, reason = gb.classify_thread([m], ME, {})
    assert keep is True and "commitment" in reason


def test_calendar_schedule_mail_is_kept():
    gb._kinds["calendar-notification@google.com"] = "bookings"
    m = _msg("Google Calendar <calendar-notification@google.com>",
             "Notification: Train to Exampleton @ Fri 13 Feb 2026 17:40 (GMT+1)")
    assert gb.classify_thread([m], ME, {})[0] is True


def test_booking_platform_marketing_still_drops():
    """The same kind of sender in Gmail's Promotions bucket is marketing, not a commitment."""
    gb._kinds["news@clinic.example"] = "bookings"
    m = _msg("Clinic <news@clinic.example>", "Clinic supports research", labels=["CATEGORY_PROMOTIONS"],
             extra=BULK)
    assert gb.classify_thread([m], ME, {})[0] is False


def test_rsvp_churn_still_drops():
    """Thousands of these exist. They must stay out — even from a person."""
    gb._kinds["anton@lumen.example"] = "person"
    m = _msg("Anton <anton@lumen.example>", "Accepted: weekly call @ Mon Jun 29, 2026 12:00", parts=CAL_REPLY)
    assert gb.classify_thread([m], ME, {}) == (False, "calendar")


# --------------------------- machines vs people ---------------------------

def test_automated_sender_drops():
    gb._kinds["notifications@app.example"] = "automated"
    m = _msg("App <notifications@app.example>", "Someone mentioned you")
    assert gb.classify_thread([m], ME, {}) == (False, "automated sender")


def test_all_bulk_thread_drops_even_from_a_person():
    gb._kinds["writer@letters.example"] = "person"
    m = _msg("A Writer <writer@letters.example>", "Issue 12", extra=BULK)
    assert gb.classify_thread([m], ME, {}) == (False, "automated / bulk")


def test_person_sender_is_kept():
    gb._kinds["ivan@mail.example"] = "person"
    assert gb.classify_thread([_msg("Ivan <ivan@mail.example>", "hi")], ME, {})[0] is True


def test_a_person_in_a_mixed_thread_keeps_it():
    gb._kinds["notifications@app.example"] = "automated"
    gb._kinds["ivan@mail.example"] = "person"
    msgs = [_msg("App <notifications@app.example>", "x"), _msg("Ivan <ivan@mail.example>", "x")]
    assert gb.classify_thread(msgs, ME, {})[0] is True


def test_correspondent_and_contact_need_no_verdict():
    gb.KEEP_CONTACTS.add("olga@corp.example")
    assert gb.classify_thread([_msg("Olga <olga@corp.example>", "hi")], ME, {}) == (True, "allowlisted contact")
    c = {"by_email": {"petr@corp.example": "Petr"}}
    assert gb.classify_thread([_msg("Petr <petr@corp.example>", "hi")], ME, c)[0] is True


def test_owner_only_threads():
    gb._kinds["unsub-1@list.example"] = "automated"
    m = _msg(ME, "Unsubscribe", to="unsub-1@list.example")
    assert gb.classify_thread([m], ME, {}) == (False, "written to an automated address")
    gb._kinds["friend@mail.example"] = "person"
    assert gb.classify_thread([_msg(ME, "hello", to="friend@mail.example")], ME, {}) == (True, "you wrote")


def test_organisation_in_promotions_drops_but_otherwise_kept():
    gb._kinds["team@startup.example"] = "organisation"
    m = _msg("Startup <team@startup.example>", "Intro", labels=["CATEGORY_UPDATES"])
    assert gb.classify_thread([m], ME, {})[0] is True
    m = _msg("Startup <team@startup.example>", "Intro", labels=["CATEGORY_PROMOTIONS"])
    assert gb.classify_thread([m], ME, {})[0] is False


# --------------------------- the LLM and its failures ---------------------------

def test_unknown_sender_without_llm_is_kept():
    keep, reason = gb.decide({"messages": [_msg("Somebody <s@new.example>", "hi")]}, ME, {})
    assert keep is True


def test_llm_failure_leaves_the_thread_undecided(monkeypatch):
    monkeypatch.setattr(gb, "LLM_AVAILABLE", True)

    def boom(*a, **k):
        raise RuntimeError("usage limit")
    monkeypatch.setattr(gb, "_llm", boom)
    keep, _ = gb.decide({"messages": [_msg("Somebody <s@new.example>", "hi")]}, ME, {})
    assert keep is None
    assert "s@new.example" not in gb._kinds


def test_judge_senders_batches_and_caches(monkeypatch):
    monkeypatch.setattr(gb, "LLM_AVAILABLE", True)
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        return '{"1": "automated", "2": "person", "3": "nonsense"}'
    threads = [{"messages": [_msg(f"S{i} <s{i}@x.example>", f"subject {i}")]} for i in range(3)]
    assert gb.judge_senders(threads, ME, {}, batch=40, ask=ask) == 2
    assert len(prompts) == 1 and "subject 1" in prompts[0]
    assert gb._kinds == {"s0@x.example": "automated", "s1@x.example": "person"}
    assert os.path.exists(gb._KINDS_FILE)
    # judged senders are never asked again
    assert gb.addresses_to_judge(threads[0]["messages"], ME, {}) == []


def test_off_schema_answer_judges_nobody(monkeypatch):
    monkeypatch.setattr(gb, "LLM_AVAILABLE", True)
    threads = [{"messages": [_msg("S <s@x.example>", "x")]}]
    assert gb.judge_senders(threads, ME, {}, ask=lambda p: "I cannot help with that") == 0
    assert gb._kinds == {}


# --------------------------- naming and quoting ---------------------------

def test_reply_prefixes_are_learned_from_threads(monkeypatch):
    monkeypatch.setattr(gb, "_prefixes", {})
    for i in range(3):        # three threads prove "Ответ:" and "Re[2]:" are reply prefixes
        gb.learn_prefixes([_msg("a@x.example", f"Ответ: Plan {i}", extra={"In-Reply-To": "<1@x>"})])
        gb.learn_prefixes([_msg("a@x.example", f"Re[2]: Plan {i}", extra={"References": "<1@x>"})])
        gb.learn_prefixes([_msg("a@x.example", f"Re: Intro: A and B {i}", extra={"In-Reply-To": "<1@x>"}),
                           _msg("a@x.example", f"Intro: A and B {i}")])
        gb.learn_prefixes([_msg("a@x.example", f"Fwd: Tickets {i}"), _msg("b@x.example", f"Tickets {i}")])
    assert gb.thread_subject([_msg("a@x.example", "Ответ: RE[2]: План на завтра")]) == "План на завтра"
    assert gb.thread_subject([_msg("a@x.example", "Fwd: Booking")]) == "Booking"
    assert gb.thread_subject([_msg("a@x.example", "Intro: C and D")]) == "Intro: C and D"   # a subject's own word
    # a colon in an ordinary subject is not a prefix until the mailbox shows it is one
    assert gb.thread_subject([_msg("a@x.example", "Note: buy milk")]) == "Note: buy milk"
    gb.learn_prefixes([_msg("a@x.example", "Note: x", extra={"In-Reply-To": "<1@x>"})])
    assert gb.thread_subject([_msg("a@x.example", "Note: buy milk")]) == "Note: buy milk"   # one thread is not enough


def test_trim_quoted_by_layout_in_any_language():
    body = "Да, давай.\n\nВ пн, 3 мар. 2026 г. в 10:00, Иван <ivan@mail.example>:\n> Встретимся?\n> Иван"
    assert gb.trim_quoted(body) == "Да, давай."
    # a forward keeps what was forwarded, its own header block included; only the banner goes
    body = ("See below.\n\n---------- Пересланное сообщение ---------\nОт: X <x@y.example>\n"
            "Date: ср, 14 янв. 2026 г., 05:25\nSubject: Заявка\n\nthe request")
    assert gb.trim_quoted(body) == ("See below.\n\nОт: X <x@y.example>\nDate: ср, 14 янв. 2026 г., 05:25\n"
                                    "Subject: Заявка\n\nthe request")
    body = "Thanks!\n\nVon: Max Muster\nGesendet: Montag, 3. März 2026 10:00\nAn: Alex\nBetreff: Plan\n\nold"
    assert gb.trim_quoted(body) == "Thanks!"
    body = "Best,\nTheo\nEmail: theo@x.example\nUS Phone: +1 555 010 0199\nWeb: x.example"   # a signature stays
    assert gb.trim_quoted(body) == body
    body = "Agenda:\nTime: 10:00\nPlace: office"         # two field lines, no address: content, kept
    assert gb.trim_quoted(body) == body


def test_owner_thread_to_a_person_survives_a_reminder_bot():
    """The owner wrote to a correspondent; a reminder service replied in the thread. Still theirs."""
    gb.KEEP_CONTACTS.add("nadia@corp.example")
    gb._kinds["reminder@mailapp.example"] = "automated"
    msgs = [_msg(ME, "Intro", to="nadia@corp.example"), _msg("Reminder <reminder@mailapp.example>", "Re: Intro")]
    assert gb.classify_thread(msgs, ME, {}) == (True, "you participated")


def test_owner_reply_to_a_service_sender_is_kept():
    gb._kinds["accounting@rental.example"] = "automated"
    msgs = [_msg("Rental <accounting@rental.example>", "Invoice"), _msg(ME, "Re: Invoice", to="accounting@rental.example")]
    assert gb.classify_thread(msgs, ME, {})[0] is True


def test_rsvp_reply_drops_even_from_a_booking_system():
    gb._kinds["invites@events.example"] = "bookings"
    m = _msg("Events <invites@events.example>", "Accepted: launch", parts=CAL_REPLY)
    assert gb.classify_thread([m], ME, {}) == (False, "calendar")


def test_owner_only_thread_to_an_opaque_address_drops_without_a_verdict():
    m = _msg(ME, "Unsubscribe", to="unsub-k3x9q2m7p4z8w@list.example")
    assert gb.classify_thread([m], ME, {}) == (False, "written to an automated address")
    assert gb.addresses_to_judge([m], ME, {}) == []          # recipients are never sent to the LLM


def test_opaque_ids_are_generated_tokens_not_names():
    assert gb.is_opaque_id("bounce+3a4b5c6d7e8f9a0b")
    assert not gb.is_opaque_id("ivan-petrov1985xyz")
    assert not gb.is_opaque_id("john.smith")


# --------------------------- build-keep-senders ---------------------------

def test_keep_senders_uses_verdicts_not_role_words(monkeypatch, tmp_path):
    import sys
    monkeypatch.setitem(sys.modules, "gmail_backup", gb)
    ks = _load("gmail-importer/build-keep-senders.py", "build_keep_senders_t")
    monkeypatch.setattr(gb, "_KEEP_FILE", str(tmp_path / "keep-senders.txt"))
    (tmp_path / "keep-senders.txt").write_text("support@shop.example\n")
    sent = {"friend@mail.example": 3, "unsub@list.example": 1, "noreply@app.example": 4,
            "support@shop.example": 1, "bounce+3a4b5c6d7e8f9a0b@esp.example": 1}
    monkeypatch.setattr(ks, "sent_recipients", lambda label, cap=None, profiles=None: dict(sent))
    monkeypatch.setattr(gb, "ACCOUNTS", {"a": ("A", ME)})
    monkeypatch.setattr(ks, "OWN", {ME})
    monkeypatch.setattr(gb, "load_contacts", lambda: {})
    verdicts = {"friend@mail.example": "person", "unsub@list.example": "automated",
                "noreply@app.example": "automated"}      # support@shop.example: the LLM failed

    def judge(prof, **kw):
        for a in prof:
            if a in verdicts:
                gb._kinds[a] = verdicts[a]
    monkeypatch.setattr(gb, "judge_addresses", judge)
    assert ks.main([]) == 0
    kept = set((tmp_path / "keep-senders.txt").read_text().split("\n")) - {""}
    kept = {k for k in kept if not k.startswith("#")}
    # one automated one-off and the opaque id go; the owner's repeated correspondent stays even if
    # automated; an unjudged address keeps its previous place
    assert kept == {"friend@mail.example", "noreply@app.example", "support@shop.example"}


def test_unfilter_reopens_by_sender_verdict():
    uf = _load("gmail-importer/unfilter.py", "unfilter_t")
    kinds = {"no-reply@clinic.example": "bookings", "ivan@mail.example": "person",
             "news@app.example": "automated"}
    rec = lambda frm, reason: {"tid": "t", "from": frm, "reason": reason}  # noqa: E731
    assert uf._should_reopen(rec("Clinic <no-reply@clinic.example>", "app/service notification"), kinds)
    assert uf._should_reopen(rec("Clinic <no-reply@clinic.example>", "calendar"), kinds)
    assert not uf._should_reopen(rec("Clinic <no-reply@clinic.example>", "promotions/social"), kinds)
    assert uf._should_reopen(rec("Ivan <ivan@mail.example>", "transactional (receipt/billing/no-reply)"), kinds)
    assert not uf._should_reopen(rec("Ivan <ivan@mail.example>", "calendar"), kinds)
    assert not uf._should_reopen(rec("App <news@app.example>", "app/service notification"), kinds)
    assert not uf._should_reopen(rec("New <new@x.example>", "app/service notification"), kinds)


def test_trim_quoted_wrapped_attribution_and_rules():
    body = "Merci !\n\nLe mar. 3 févr. 2026 à 10:15, Gaston <gaston@mail.example> a\nécrit :\nold text"
    assert gb.trim_quoted(body) == "Merci !"
    body = "ok\n\nOn 2 Feb 2026 at 11:40, Pablo <p@x.example> wrote:\n\n   Hey,\n   old"
    assert gb.trim_quoted(body) == "ok"
    body = "Removing 1:\nback-1\n-------------\nKeeping 17:\nback-2"   # a plain dash rule is content
    assert gb.trim_quoted(body) == body
