# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for the gmail_backup keep/drop classifier, which uses no word lists.

The decisions come from the structure mail already carries (list/bulk/auto headers, Gmail's
category labels, calendar parts and their iCalendar METHOD, who wrote) plus ONE cached verdict per
sender (person / organisation / automated / bookings) asked of the LLM in batches, and for an
organisation's threads ONE cached verdict per thread (conversation / life / billing / notice).

The owner's rule: "Gmail must be for real interactions with real people, or descriptions of my
life." Bills, receipts, statements, alerts and notices stay out, also when a company that people
write from sends them; what the owner took part in, and what a person wrote, stays in.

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
    monkeypatch.setattr(gb, "_threads", {})
    monkeypatch.setattr(gb, "_THREADS_FILE", str(tmp_path / "thread-kinds.json"))
    monkeypatch.setattr(gb, "KEEP_CONTACTS", set())
    monkeypatch.setattr(gb, "KEEP_THREADS", set())
    monkeypatch.setattr(gb, "LLM_AVAILABLE", False)
    monkeypatch.setattr(gb, "LLM_ON", False)


def _ics(method):
    return base64.urlsafe_b64encode(f"BEGIN:VCALENDAR\r\nMETHOD:{method}\r\nEND:VCALENDAR\r\n".encode()).decode()


def _msg(frm, subject, parts=None, labels=None, extra=None, to=ME, tid="t1", snippet=""):
    hs = [{"name": "From", "value": frm}, {"name": "To", "value": to}, {"name": "Subject", "value": subject}]
    hs += [{"name": k, "value": v} for k, v in (extra or {}).items()]
    return {"threadId": tid, "labelIds": labels or [], "snippet": snippet,
            "payload": {"headers": hs, "parts": parts or []}}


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
    assert gb.classify_thread([m], ME, {}) == (True, "booking or life record")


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


def test_organisation_in_promotions_drops_and_otherwise_waits_for_the_thread_verdict():
    gb._kinds["team@startup.example"] = "organisation"
    m = _msg("Startup <team@startup.example>", "Intro", labels=["CATEGORY_UPDATES"])
    assert gb.classify_thread([m], ME, {}) == (None, gb.NOT_JUDGED)
    assert gb.decide({"messages": [m]}, ME, {}) == (True, "organisation sender")   # no LLM at all: kept
    m = _msg("Startup <team@startup.example>", "Intro", labels=["CATEGORY_PROMOTIONS"])
    assert gb.classify_thread([m], ME, {})[0] is False


# --------------------------- an organisation's threads: interaction, life record, or not ---------------------------

ORG = "Rental Co <office@rental.example>"


def _org_thread(verdict, subject="Your invoice for March", tid="t1"):
    gb._kinds["office@rental.example"] = "organisation"
    if verdict:
        gb._threads[tid] = verdict
    return [_msg(ORG, subject, tid=tid)]


def test_an_organisations_bill_or_notice_drops():
    assert gb.classify_thread(_org_thread("billing"), ME, {}) == (False, "billing or receipt")
    assert gb.classify_thread(_org_thread("notice", "New login to your account"), ME, {}) == \
        (False, "notification or newsletter")


def test_an_organisations_conversation_or_life_record_is_kept():
    assert gb.classify_thread(_org_thread("conversation", "About your viewing"), ME, {}) == \
        (True, "conversation with an organisation")
    assert gb.classify_thread(_org_thread("life", "Your lease starts on 1 May"), ME, {}) == (True, "life record")


def test_a_bill_the_owner_answered_is_kept():
    msgs = _org_thread("billing") + [_msg(ME, "Re: Your invoice for March", to="office@rental.example")]
    assert gb.classify_thread(msgs, ME, {}) == (True, "you participated")


def test_a_bill_from_a_saved_contact_or_keep_sender_is_kept():
    msgs = _org_thread("billing")
    assert gb.classify_thread(msgs, ME, {"by_email": {"office@rental.example": "Rental"}})[0] is True
    gb.KEEP_CONTACTS.add("office@rental.example")
    assert gb.classify_thread(msgs, ME, {})[0] is True


def test_a_thread_the_owner_chose_to_keep_stays_whatever_the_filter_says(tmp_path):
    """One-offs the owner reviewed (a support ticket filed under billing, a registration from a
    sender whose other mail is noise) are kept by thread id; the same sender's other threads are not."""
    gb._kinds["support@host.example"] = "organisation"
    gb._threads.update({"t1": "billing", "t2": "billing"})
    ticket = [_msg("Host <support@host.example>", "[Ticket:VML-41] Re: Delete account", tid="t1")]
    other = [_msg("Host <support@host.example>", "Your invoice", tid="t2")]
    keep = tmp_path / "keep-threads.txt"
    keep.write_text("# reviewed 2026-11-26\nT1  # the support ticket\n")
    gb.KEEP_THREADS = gb._load_keep(str(keep))
    assert gb.classify_thread(ticket, ME, {}) == (True, "kept by you")
    assert gb.classify_thread(other, ME, {}) == (False, "billing or receipt")


def test_a_bill_copied_to_a_saved_contact_is_kept():
    """A person the owner knows is on the thread (the accountant in Cc): it is part of their dealings."""
    gb._kinds["office@rental.example"] = "organisation"
    gb._threads["t1"] = "billing"
    m = _msg(ORG, "Your invoice for March", extra={"Cc": "Ann <ann@books.example>"})
    assert gb.classify_thread([m], ME, {"by_email": {"ann@books.example": "Ann"}}) == (True, "saved contact")
    assert gb.classify_thread([m], ME, {}) == (False, "billing or receipt")


def test_a_person_at_a_company_is_kept_whatever_the_thread_looks_like():
    """A person's message is never judged by its subject: Maria writes from her company's domain
    about an invoice, and the thread even carries a stray "billing" verdict."""
    gb._kinds["maria.lopez@rental.example"] = "person"
    gb._threads["t1"] = "billing"
    m = _msg("Maria Lopez <maria.lopez@rental.example>", "Invoice question, and are we still on for Friday?")
    assert gb.classify_thread([m], ME, {}) == (True, "personal sender")
    # a person answering in the organisation's billing thread keeps it too
    msgs = _org_thread("billing") + [m]
    assert gb.classify_thread(msgs, ME, {}) == (True, "personal sender")


def test_a_billing_machine_drops_as_an_automated_sender():
    gb._kinds["billing@cloud.example"] = "automated"
    m = _msg("Cloud <billing@cloud.example>", "Your receipt")
    assert gb.classify_thread([m], ME, {}) == (False, "automated sender")


def test_thread_verdicts_are_batched_cached_and_only_asked_for_organisation_threads(monkeypatch):
    monkeypatch.setattr(gb, "LLM_AVAILABLE", True)
    gb._kinds.update({"office@rental.example": "organisation", "ivan@mail.example": "person"})
    threads = [{"messages": [_msg(ORG, f"Thread {i}", tid=f"t{i}", snippet=f"start {i}")]} for i in range(3)]
    threads.append({"messages": [_msg("Ivan <ivan@mail.example>", "hi", tid="t9")]})   # a person: never asked
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        return '{"1": "billing", "2": "life", "3": "nonsense"}'
    assert gb.judge_threads(threads, ME, {}, ask=ask) == 2
    assert len(prompts) == 1 and "start 1" in prompts[0] and "Thread 2" in prompts[0] and "ivan@" not in prompts[0]
    assert "records of the owner's" in prompts[0]
    assert gb._threads == {"t0": "billing", "t1": "life"}
    assert gb.decide(threads[0], ME, {}, judge=False) == (False, "billing or receipt")
    assert gb.decide(threads[1], ME, {}, judge=False) == (True, "life record")
    # an off-schema answer judged nobody: that thread stays undecided and is retried next run
    assert gb.decide(threads[2], ME, {}, judge=False) == (None, "undecided (thread not judged yet)")
    assert gb.threads_to_judge(threads, ME, {}) == [threads[2]]
    assert os.path.exists(gb._THREADS_FILE)


def test_a_failing_llm_leaves_an_organisation_thread_undecided(monkeypatch):
    monkeypatch.setattr(gb, "LLM_AVAILABLE", True)
    monkeypatch.setattr(gb, "_llm", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("usage limit")))
    th = {"messages": _org_thread(None)}
    assert gb.decide(th, ME, {}) == (None, "undecided (thread not judged yet)")
    assert gb._threads == {}


def test_decide_asks_for_the_sender_then_the_thread(monkeypatch):
    monkeypatch.setattr(gb, "LLM_AVAILABLE", True)
    asked = []

    def llm(prompt, **kw):
        asked.append(prompt[:40])
        return '{"1": "organisation"}' if "senders" in prompt[:60] else '{"1": "billing"}'
    monkeypatch.setattr(gb, "_llm", llm)
    th = {"messages": [_msg(ORG, "Your invoice for March", tid="t7")]}
    assert gb.decide(th, ME, {}) == (False, "billing or receipt")
    assert len(asked) == 2 and gb._kinds["office@rental.example"] == "organisation" and gb._threads == {"t7": "billing"}


# --------------------------- spam and trash never enter ---------------------------

def test_spam_and_trash_messages_never_enter():
    gb._kinds["ivan@mail.example"] = "person"
    th = {"id": "t1", "messages": [_msg("Ivan <ivan@mail.example>", "hi"),
                                   _msg("X <x@spam.example>", "win", labels=["SPAM"])]}
    clean = gb.without_spam_trash(th)
    assert [gb.headers(m)["subject"] for m in clean["messages"]] == ["hi"]
    only_spam = gb.without_spam_trash({"id": "t2", "messages": [_msg("X <x@spam.example>", "win", labels=["SPAM"]),
                                                                _msg("Y <y@x.example>", "old", labels=["TRASH"])]})
    assert only_spam["messages"] == [] and gb.decide(only_spam, ME, {}) == (False, "spam or trash")
    assert gb.without_spam_trash(clean) is clean


def test_thread_listing_always_excludes_spam_and_trash(monkeypatch):
    paths = []
    monkeypatch.setattr(gb, "api", lambda label, path: paths.append(path) or {"threads": [{"id": "a"}]})
    for q in ("newer_than:4d", "in:anywhere", "in:spam OR in:inbox", ""):
        assert list(gb.iter_thread_ids("acct", q)) == ["a"]
    for p in paths:
        assert "includeSpamTrash=false" in p
        q = gb.urllib.parse.unquote(p.split("&q=", 1)[1])
        assert q.endswith("-in:spam -in:trash") and (q.startswith("(") or q == "-in:spam -in:trash")


# --------------------------- verdict caches ---------------------------

def test_verdicts_from_an_older_prompt_are_asked_again_and_the_old_file_kept(tmp_path):
    import json
    path = tmp_path / "sender-kinds.json"
    path.write_text(json.dumps({"office@rental.example": "organisation", "s@x.example": "automated"}))
    assert gb._load_verdicts(str(path), gb._KINDS_VERSION) == {}           # v1: every sender asked again
    gb._save_verdicts(str(path), gb._KINDS_VERSION, {"s@x.example": "automated"})
    assert json.loads(path.read_text()) == {"#version": gb._KINDS_VERSION, "s@x.example": "automated"}
    assert json.loads((tmp_path / "sender-kinds.v1.json").read_text())["office@rental.example"] == "organisation"
    assert gb._load_verdicts(str(path), gb._KINDS_VERSION) == {"s@x.example": "automated"}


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


def test_a_ticket_the_owner_forwarded_is_kept():
    """The owner forwarded his flight booking (its .ics attached as a file) to a colleague: a record
    of his trip that he passed on, not invitation churn. His own RSVP stays churn."""
    ics_file = [{"filename": "booking.ics", "mimeType": "application/octet-stream", "body": {"attachmentId": "a"}}]
    m = _msg(ME, "Fwd: Booking details | Departure: 28 September", parts=ics_file, to="perez@work.example")
    assert gb.classify_thread([m], ME, {}) == (True, "you wrote")
    m = _msg(ME, "Accepted: weekly call", parts=CAL_REPLY, to="anton@lumen.example")
    assert gb.classify_thread([m], ME, {}) == (False, "calendar")
    m = _msg("Anton <anton@lumen.example>", "Fwd: tickets", parts=ics_file)   # someone else's file: churn as before
    assert gb.classify_thread([m], ME, {}) == (False, "calendar")


def test_rsvp_reply_drops_even_from_a_booking_system():
    gb._kinds["invites@events.example"] = "bookings"
    m = _msg("Events <invites@events.example>", "Accepted: launch", parts=CAL_REPLY)
    assert gb.classify_thread([m], ME, {}) == (False, "calendar")


def test_owner_writing_to_a_long_run_together_address_is_kept():
    """The owner wrote to a shop's gmail (invented); its local part is long, but a name, not a token."""
    m = _msg(ME, "Seroka", to="boulangeriedelaplaceexemple@mail.example")
    assert gb.classify_thread([m], ME, {}) == (True, "you wrote")


def test_owner_only_thread_to_an_opaque_address_drops_without_a_verdict():
    m = _msg(ME, "Unsubscribe", to="unsub-k3x9q2m7p4z8w@list.example")
    assert gb.classify_thread([m], ME, {}) == (False, "written to an automated address")
    assert gb.addresses_to_judge([m], ME, {}) == []          # recipients are never sent to the LLM


def test_opaque_ids_are_generated_tokens_not_names():
    assert gb.is_opaque_id("bounce+3a4b5c6d7e8f9a0b")
    assert gb.is_opaque_id("k3x9q2m7p4z8w1v5n6b0c2d4")
    assert not gb.is_opaque_id("boulangeriedelaplaceexemple")     # a long name run together
    assert not gb.is_opaque_id("captainamerica20040604")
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


def test_disabled_backup_stops_before_gmail(tmp_path, monkeypatch, capsys):
    import sys
    monkeypatch.setenv("SUSLIK_SOURCES_DIR", str(tmp_path))
    assert gb.backup_enabled("work")
    (tmp_path / "settings.json").write_text('{"sources":{"gmail":{"backupDisabled":["work"]}}}')
    assert gb.backup_enabled("home")
    monkeypatch.setattr(gb, "ACCOUNTS", {"work": ("WORK", "w@example.org")})
    monkeypatch.setattr(gb, "load_contacts", lambda: pytest.fail("disabled account reached contacts"))
    for args in ([], ["--query", "newer_than:4d"]):
        monkeypatch.setattr(sys, "argv", ["gmail_backup.py", "--account", "work", *args])
        gb.main()
        assert "backup disabled" in capsys.readouterr().out
