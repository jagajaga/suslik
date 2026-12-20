# SPDX-License-Identifier: AGPL-3.0-only
"""The google-actions service: additive verbs, a send that is off by default, nothing else (docs/SECURITY.md)."""
import base64
import io
import urllib.error
import urllib.parse
import importlib.util
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL = os.path.join(ROOT, "openclaw", "skills", "google-actions")
sys.path.insert(0, SKILL)
spec = importlib.util.spec_from_file_location("ga_sidecar", os.path.join(SKILL, "sidecar.py"))
side = importlib.util.module_from_spec(spec)
spec.loader.exec_module(side)
ga = side.gactions

EVENT = {"account": "personal", "title": "Dentist", "start": "2026-06-12T15:00:00", "end": "2026-06-12T16:00:00"}
DRAFT = {"account": "personal", "to": "pat@example.com", "subject": "Hello", "body": "Hi Pat"}


@pytest.fixture
def google(monkeypatch):
    """Credentials in the environment and a recording stand-in for Google."""
    calls = []
    for key in [k for k in os.environ if k.startswith("GOOGLE_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "id")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "s3cret-value")
    monkeypatch.setenv("GOOGLE_REFRESH_TOKEN_PERSONAL", "refresh-value")
    monkeypatch.setattr(ga, "access_token", lambda label: (
        "tok" if label in ga.linked_accounts() else ga.fail(f"account '{label}' is not linked")))
    monkeypatch.setattr(ga, "api_post", lambda url, payload, tok: calls.append((url, payload)) or {"id": "x1"})
    return calls


def post(path, payload):
    return side.handle("POST", path, json.dumps(payload).encode())


def test_the_three_verbs(google):
    assert side.handle("GET", "/accounts", b"") == (200, ["personal"])
    status, out = post("/event", EVENT)
    assert status == 200 and out["created"] == "event"
    assert "/calendars/primary/events?" in google[-1][0] and google[-1][1]["summary"] == "Dentist"
    status, out = post("/draft", DRAFT)
    assert status == 200 and out["created"] == "draft" and google[-1][0].endswith("/users/me/drafts")
    assert side.handle("GET", "/healthz", b"") == (200, {"ok": True})


@pytest.mark.parametrize("method,path", [
    ("GET", "/"), ("GET", "/token"), ("GET", "/event"), ("POST", "/accounts"), ("GET", "/send"),
    ("POST", "/drafts/send"), ("POST", "/send/"), ("POST", "/messages/send"), ("DELETE", "/event"), ("PUT", "/draft"), ("GET", "/env"), ("POST", "/event/"),
])
def test_nothing_else_exists(google, method, path):
    assert side.handle(method, path, json.dumps(EVENT).encode())[0] == 404
    assert google == []


def test_guests_need_the_owner_to_switch_invitations_on(google, monkeypatch):
    event = {**EVENT, "attendees": "x@example.org, y@example.org"}
    monkeypatch.setenv("GOOGLE_ACTIONS_SEND", "on")  # Gmail permission cannot grant Calendar invitations.
    status, check = side.handle("GET", "/can-invite", b"")
    assert status == 200 and check["canInvite"] is False
    status, out = post("/event", event)
    assert status == 400 and "GOOGLE_ACTIONS_INVITES" in out["error"] and google == []
    assert out["error"] == check["how"]
    assert "Never retry without the requested guests" in out["error"]
    assert "suslik://settings/ext-google-assistant" in out["error"]
    assert "Create the event without attendees" not in out["error"]
    with pytest.raises(ga.ActionError) as err:
        ga.create_event(side.argparse.Namespace(**event))
    assert err.value.message == out["error"] and google == []

    monkeypatch.setenv("GOOGLE_ACTIONS_SEND", "off")
    monkeypatch.setenv("GOOGLE_ACTIONS_INVITES", "on")
    status, check = side.handle("GET", "/can-invite", b"")
    assert status == 200 and check["canInvite"] is True and "approval" in check["how"] and google == []
    assert post("/event", event)[0] == 200
    assert len(google) == 1 and "?sendUpdates=all" in google[0][0]
    assert google[0][1]["attendees"] == [{"email": "x@example.org"}, {"email": "y@example.org"}]


def test_event_reports_only_the_guests_calendar_returned(google, monkeypatch):
    monkeypatch.setenv("GOOGLE_ACTIONS_INVITES", "true")
    monkeypatch.setattr(ga, "api_post", lambda url, payload, tok: {"attendees": [{"email": "x@example.org"}]})
    status, out = post("/event", {**EVENT, "attendees": "x@example.org,y@example.org"})
    assert status == 200 and out["attendees"] == ["x@example.org"]
    assert out["unconfirmedGuests"] == ["y@example.org"] and "Do not create another" in out["warning"]
    status, out = post("/event", {**EVENT, "attendees": "X@example.org"})
    assert status == 200 and "warning" not in out and "unconfirmedGuests" not in out


def test_blank_guest_list_cannot_create_a_solo_event(google, monkeypatch):
    monkeypatch.setenv("GOOGLE_ACTIONS_INVITES", "on")
    status, out = post("/event", {**EVENT, "attendees": " , "})
    assert status == 400 and "addresses" in out["error"] and not google


def test_can_invite_uses_the_service_setting_when_available(google, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["gactions.py", "can-invite"])
    ga.main()
    assert json.loads(capsys.readouterr().out)["canInvite"] is False
    monkeypatch.setenv("GOOGLE_SIDECAR_URL", "http://google-actions:8000")
    calls = []
    monkeypatch.setattr(ga, "sidecar_call", lambda path: calls.append(path) or {"canInvite": True})
    ga.main()
    assert calls == ["/can-invite"] and json.loads(capsys.readouterr().out)["canInvite"] is True
    assert google == []


def test_invitation_skill_keeps_guests_and_waits_for_a_send_confirmation():
    with open(os.path.join(SKILL, "SKILL.md"), encoding="utf-8") as f:
        text = f.read()
    assert "gactions.py can-invite" in text
    flow = text.split("## Calendar invitations", 1)[1].split("## Rules", 1)[0]
    assert "Never retry without the requested guests" in flow and "suslik://settings/ext-google-assistant" in flow
    card = json.loads(flow.split("```json", 1)[1].split("```", 1)[0])
    assert card["kind"] == "confirm" and card["sends"] is True and card["submit"]
    assert "@" in card["text"] and "suslik_card" in flow
    assert flow.index("Stop and wait for approval") < flow.index("`--attendees`")


@pytest.mark.parametrize("verb,change", [
    ("event", {"account": "../x"}), ("event", {"account": "work"}), ("event", {"start": "tomorrow"}),
    ("event", {"title": ""}), ("event", {"raw": "x"}), ("event", {"title": 5}), ("event", {"reminders": "x"}),
    ("draft", {"to": ""}), ("draft", {"send": "true"}), ("draft", {"bcc": "x@example.org"}),
    ("event", {"meet": "maybe"}), ("event", {"meet": True}), ("draft", {"thread_id": "a/../b"}),
    ("draft", {"in_reply_to": "<a@b>\r\nBcc: x@example.org"}), ("draft", {"in_reply_to": "not-an-id"}),
])
def test_bad_requests_reach_nobody(google, verb, change):
    status, out = post(f"/{verb}", {**(EVENT if verb == "event" else DRAFT), **change})
    assert status == 400 and "error" in out and google == []
    assert side.handle("POST", "/event", b"not json")[0] == 400
    assert side.handle("POST", "/event", b"[1]")[0] == 400


def test_answers_never_carry_credentials(google):
    for answer in (side.handle("GET", "/accounts", b""), post("/event", {**EVENT, "account": "nope"}),
                   post("/draft", DRAFT), side.handle("GET", "/x", b"")):
        text = json.dumps(answer)
        assert "s3cret-value" not in text and "refresh-value" not in text


def test_calendar_id_cannot_escape_its_path_segment(google):
    post("/event", {**EVENT, "calendar": "a/../../users/me/drafts/send"})
    assert "/calendars/a%2F..%2F..%2Fusers%2Fme%2Fdrafts%2Fsend/events" in google[-1][0]


def test_the_skill_uses_the_stack_service_even_with_stale_local_credentials(monkeypatch, capsys):
    for key in [k for k in os.environ if k.startswith("GOOGLE_")]:
        monkeypatch.delenv(key)
    assert not ga.use_sidecar()
    monkeypatch.setenv("GOOGLE_SIDECAR_URL", "http://google-actions:8000")
    assert ga.use_sidecar()
    sent = []
    monkeypatch.setattr(ga, "sidecar_call", lambda path, payload=None: sent.append((path, payload)) or ["personal"])
    monkeypatch.setattr(sys, "argv", ["gactions.py", "event", "--account", "personal", "--title", "T",
                                      "--start", "2026-01-01", "--end", "2026-01-02"])
    ga.main()
    assert sent == [("/event", {"account": "personal", "calendar": "primary", "title": "T",
                               "start": "2026-01-01", "end": "2026-01-02", "meet": "on"})]
    monkeypatch.setattr(sys, "argv", sys.argv + ["--no-meet"])
    ga.main()
    assert sent[-1][1]["meet"] == "off"
    monkeypatch.setattr(ga, "gateway", lambda method, path, payload=None: {
        "state": "answered", "sends": True, "approved": True, "card": {"text": "Hi Pat"}, "answer": {"option": "send"}})
    monkeypatch.setattr(sys, "argv", ["gactions.py", "send", "--account", "personal", "--draft-id", "r-1", "--card", "c_0a1b2c3d4e5f"])
    ga.main()
    # The service gets the text he approved, read from the card here; never the card id to trust instead.
    assert sent[-1] == ("/send", {"account": "personal", "draft_id": "r-1", "approved_text": "Hi Pat"})
    monkeypatch.setenv("GOOGLE_REFRESH_TOKEN_PERSONAL", "t")
    assert ga.use_sidecar()
    monkeypatch.setattr(ga, "sidecar_call", lambda path: ["personal", "new"])
    monkeypatch.setattr(sys, "argv", ["gactions.py", "accounts"])
    capsys.readouterr()
    ga.main()
    assert json.loads(capsys.readouterr().out) == ["personal", "new"]
    monkeypatch.setenv("GOOGLE_SIDECAR_URL", "https://other.example")
    assert not ga.use_sidecar()


# ------------------------------------------------------------------- Meet, threads and sending

def test_an_event_gets_a_meet_link_unless_asked_not_to(google, monkeypatch):
    status, out = post("/event", EVENT)
    url, body = google[-1]
    assert status == 200 and url.endswith("/events?conferenceDataVersion=1")
    assert body["conferenceData"]["createRequest"]["conferenceSolutionKey"] == {"type": "hangoutsMeet"}
    first = body["conferenceData"]["createRequest"]["requestId"]
    post("/event", EVENT)
    assert google[-1][1]["conferenceData"]["createRequest"]["requestId"] != first   # unique per request
    post("/event", {**EVENT, "meet": "off"})
    assert google[-1][0].endswith("/calendars/primary/events") and "conferenceData" not in google[-1][1]
    monkeypatch.setenv("GOOGLE_ACTIONS_INVITES", "on")
    post("/event", {**EVENT, "attendees": "x@example.org"})
    assert google[-1][0].endswith("?sendUpdates=all&conferenceDataVersion=1")
    monkeypatch.setattr(ga, "api_post", lambda url, payload, tok: {"id": "e1", "conferenceData": {"entryPoints": [
        {"entryPointType": "phone", "uri": "tel:+0"}, {"entryPointType": "video", "uri": "https://meet.google.com/abc"}]}})
    assert post("/event", EVENT)[1]["meetLink"] == "https://meet.google.com/abc"


def test_a_reply_draft_goes_into_the_original_thread(google):
    status, out = post("/draft", {**DRAFT, "subject": "Re: Hello", "thread_id": "18c2f0a9b7d6e5f4",
                                  "in_reply_to": "<orig-1@mail.example>"})
    assert status == 200 and out["created"] == "draft"
    url, body = google[-1]
    assert url.endswith("/users/me/drafts") and body["message"]["threadId"] == "18c2f0a9b7d6e5f4"
    raw = body["message"]["raw"]
    headers = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
    assert "In-Reply-To: <orig-1@mail.example>" in headers and "References: <orig-1@mail.example>" in headers
    post("/draft", DRAFT)                                     # a new email: no thread, no reply headers
    assert "threadId" not in google[-1][1]["message"]
    raw = google[-1][1]["message"]["raw"]
    assert "In-Reply-To" not in base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()


def test_sending_is_refused_until_the_owner_switches_it_on(google, monkeypatch):
    for value in (None, "off", "", "no"):
        if value is None:
            monkeypatch.delenv("GOOGLE_ACTIONS_SEND", raising=False)
        else:
            monkeypatch.setenv("GOOGLE_ACTIONS_SEND", value)
        status, out = post("/send", {"account": "personal", "draft_id": "r-1"})
        assert status == 400 and "GOOGLE_ACTIONS_SEND=on" in out["error"] and google == [], value
    with pytest.raises(ga.ActionError):                       # the direct path (credentials here) refuses too
        ga.send_draft(side.argparse.Namespace(account="personal", draft_id="r-1"))
    assert google == []


@pytest.mark.parametrize("value,on", [(None, False), ("off", False), ("on", True), ("true", True)])
def test_a_draft_and_can_send_say_truthfully_whether_sending_works(google, monkeypatch, value, on):
    """The owner said "yes, send" and was told to press Send himself while sending was on (2026-12): the draft's own
    note said "send it yourself" whatever the switch said. The draft and `can-send` must tell the assistant the truth."""
    if value is None:
        monkeypatch.delenv("GOOGLE_ACTIONS_SEND", raising=False)
    else:
        monkeypatch.setenv("GOOGLE_ACTIONS_SEND", value)
    status, out = post("/draft", DRAFT)
    assert status == 200 and out["canSend"] is on
    assert side.handle("GET", "/can-send", b"") == (200, ga.can_send()) and ga.can_send()["canSend"] is on
    if on:
        assert "gactions.py send --account personal --draft-id x1" in out["note"]
        assert "yourself" not in out["note"] and "press Send" not in out["note"].replace("do not ask them to press Send", "")
    else:
        assert "GOOGLE_ACTIONS_SEND=on" in out["note"] and "gactions.py send" not in out["note"]


def test_the_skills_never_teach_drafts_only():
    """Every place the assistant reads about Gmail must point at the real send path, so a missing verb in one tool
    is never read as "I cannot send"."""
    root = os.path.dirname(SKILL)
    ga_skill = open(os.path.join(SKILL, "SKILL.md"), encoding="utf-8").read()
    head = ga_skill.split("description:", 1)[1][:40]
    assert "Send" in head, "the skill index cuts descriptions short: sending must come first"
    assert "gactions.py can-send" in ga_skill and "Never tell the user you cannot send" in ga_skill
    gmail_skill = open(os.path.join(root, "gmail", "SKILL.md"), encoding="utf-8").read()
    gmail_py = open(os.path.join(root, "gmail", "gmail.py"), encoding="utf-8").read()
    for text in (gmail_skill, gmail_py):
        assert "can-send" in text
        assert "refused by design: write drafts" not in text and "drafts via google-actions)" not in text


def b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def gmail_msg(mid, body, *, thread="t1", labels=("DRAFT",), to="pat@example.com", subject="Hello"):
    return {"id": mid, "threadId": thread, "labelIds": list(labels), "payload": {
        "mimeType": "multipart/alternative",
        "headers": [{"name": "To", "value": f"Pat <{to}>"}, {"name": "Subject", "value": subject}],
        "parts": [{"mimeType": "text/plain", "body": {"data": b64(body)}},
                  {"mimeType": "text/html", "body": {"data": b64(f"<p>{body}</p>")}}]}}


@pytest.fixture
def gmail(google, monkeypatch):
    """Sending on, and a stand-in mailbox: the draft r-1 ("Hi Pat"), its thread, and Sent (empty at first)."""
    monkeypatch.setenv("GOOGLE_ACTIONS_SEND", "on")
    box = {"draft": gmail_msg("dm1", "Hi Pat"), "thread": [], "sent": [], "reads": []}

    def get(url, tok):
        box["reads"].append(url)
        path = urllib.parse.urlparse(url).path
        if path.endswith("/drafts/r-1"):
            return {"id": "r-1", "message": box["draft"]}
        if "/threads/" in path:
            return {"id": "t1", "messages": [box["draft"], *box["thread"]]}
        if path.endswith("/messages"):
            return {"messages": [{"id": m["id"]} for m in box["sent"]]}
        if "/messages/" in path:
            return next(m for m in box["sent"] if path.endswith("/" + m["id"]))
        ga.fail("HTTP 404")
    monkeypatch.setattr(ga, "gmail_get", get)
    monkeypatch.setattr(ga, "api_post", lambda url, payload, tok: google.append((url, payload)) or
                        {"id": "m1", "threadId": "t1"})
    return box


SEND = {"account": "personal", "draft_id": "r-1", "approved_text": "Hi Pat"}


def test_sending_an_existing_draft_when_switched_on(gmail, google):
    status, out = post("/send", SEND)
    assert status == 200 and out == {"sent": True, "messageId": "m1", "threadId": "t1", "note": "message sent via Gmail"}
    assert google == [("https://gmail.googleapis.com/gmail/v1/users/me/drafts/send", {"id": "r-1"})]
    q = urllib.parse.unquote(next(u for u in gmail["reads"] if "/messages?" in u))
    assert "in:sent to:pat@example.com newer_than:30d" in q and 'subject:"Hello"' in q, "Sent was searched"
    for bad in ({"account": "personal", "draft_id": "r-1"}, {"account": "personal", "draft_id": "../x", "approved_text": "Hi Pat"},
                {**SEND, "to": "x@example.org"}, {**SEND, "raw": "x"}, {**SEND, "account": "work"}, {**SEND, "approved_text": " "}):
        status, out = post("/send", bad)
        assert status == 400 and "error" in out and len(google) == 1, bad


def test_only_the_text_he_approved_goes_out(gmail, google):
    """Chat 455, 2026-12-03: a Send card with no email on it. The draft must be word for word what the card showed."""
    status, out = post("/send", {**SEND, "approved_text": "Hi Pat, see you Friday"})
    assert status == 400 and "not the text the card showed him" in out["error"] and google == []
    # Line breaks and spacing are not words: the card may wrap the text differently.
    gmail["draft"] = gmail_msg("dm1", "Hi Pat,\r\n\r\nsee you  Friday\r\n")
    assert post("/send", {**SEND, "approved_text": "Hi Pat,\nsee you Friday"})[0] == 200
    # An HTML-only draft is read as its text.
    gmail["draft"] = {**gmail_msg("dm1", ""), "payload": {"mimeType": "text/html", "headers": [],
                                                          "body": {"data": b64("<div>Hi <b>Pat</b></div>")}}}
    assert post("/send", SEND)[0] == 200


@pytest.mark.parametrize("where", ["thread", "sent"])
def test_the_same_email_is_never_sent_twice(gmail, google, where):
    """A stale Send tap, or "send it" said twice, must not mail it again: the send itself refuses a body already sent
    in the draft's thread, or to the same address with the same subject."""
    gmail[where].append(gmail_msg("s9", "Hi  Pat\n", thread="t1" if where == "thread" else "t0", labels=("SENT",)))
    status, out = post("/send", SEND)
    assert status == 400 and "already sent (message s9" in out["error"] and google == []
    # A different text in the same thread (a follow-up) still goes.
    gmail[where][0] = gmail_msg("s9", "Hi Pat, one more thing", labels=("SENT",))
    assert post("/send", SEND)[0] == 200 and len(google) == 1


def test_a_send_names_the_card_and_follows_its_state(google, monkeypatch, capsys):
    """The client reads the card from suslik-gateway (the bot cannot answer cards) and closes it after a send it
    approved in words, so its Send button can never act later."""
    monkeypatch.setenv("GOOGLE_ACTIONS_SEND", "on")
    calls, state = [], {}
    monkeypatch.setattr(ga, "gateway", lambda method, path, payload=None: calls.append((method, path, payload)) or (
        {"ok": True, "closed": True, "state": "done"} if method == "POST" else state))
    monkeypatch.setattr(ga, "send_draft", lambda args: calls.append(("send", args.draft_id, args.approved_text)) or {"sent": True})
    argv = ["gactions.py", "send", "--account", "personal", "--draft-id", "r-1", "--card", "c_0a1b2c3d4e5f"]
    monkeypatch.setattr(sys, "argv", argv)

    def run(card_state, **extra):
        calls.clear()
        state.clear()
        state.update({"state": card_state, "sends": True, "approved": False, "card": {"text": "Hi Pat"}, "answer": None, **extra})
        try:
            ga.main()
        except ga.ActionError as e:
            return e.message
        return json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    # Open, and he said "send it": sent, then the card is closed as done.
    out = run("open")
    assert ("send", "r-1", "Hi Pat") in calls and out["card"] == "card c_0a1b2c3d4e5f closed as done"
    assert calls[-1] == ("POST", "/internal/cards/c_0a1b2c3d4e5f/close", {"as": "done", "note": "Sent"})
    # Tapped Send (with his edit in the app): his version is what goes out; an answered card needs no closing.
    out = run("answered", approved=True, answer={"option": "send", "text": "Hi Pat!"})
    assert ("send", "r-1", "Hi Pat!") in calls and "card" not in out and calls[-1][0] == "send"
    # Everything else is refused before anything is sent.
    for st, extra, why in (("answered", {"answer": {"option": "edit", "summary": "Edit"}}, 'answered card c_0a1b2c3d4e5f with "Edit"'),
                           ("replaced", {}, "is closed (replaced)"), ("done", {}, "is closed (done)"),
                           ("open", {"sends": False}, "does not approve sending"),
                           ("open", {"card": {"title": "Email to Pat"}}, "does not approve sending")):
        msg = run(st, **extra)
        assert isinstance(msg, str) and why in msg, (st, extra, msg)
        assert not any(c[0] == "send" for c in calls)
    monkeypatch.setattr(sys, "argv", argv[:-1] + ["../../x"])
    assert "needs --card" in run("open") and len(calls) == 0


# ----------------------------------------------------------------------------- the gmail skill

G = side.gmail_tool


def test_the_gmail_skill_is_loaded_into_the_service():
    assert G is not None and hasattr(G, "call") and hasattr(G, "Fail")


@pytest.mark.parametrize("url", [
    "https://gmail.googleapis.com.evil.example/gmail/v1/users/me/profile",
    "https://gmail.googleapis.com@evil.example/gmail/v1/users/me/profile",
    "https://evil.example/https://gmail.googleapis.com/", "http://gmail.googleapis.com/gmail/v1/users/me/profile",
    "https://gmail.googleapis.com:8443/x", "https://www.googleapis.com/drive/v3/files",
    "https://www.googleapis.com/calendarx/v3", "https://oauth2.googleapis.com/token",
])
def test_a_token_is_only_ever_sent_to_the_three_apis(url):
    assert not G.allowed_url(url)
    with pytest.raises(G.Fail):
        G.call("personal", "GET", url, token="t", http=lambda *a, **k: pytest.fail("a request was made"))


def test_the_three_apis_are_allowed():
    for url in ("https://gmail.googleapis.com/gmail/v1/users/me/profile", "https://people.googleapis.com/v1/people/me",
                "https://www.googleapis.com/calendar/v3/users/me/calendarList"):
        assert G.allowed_url(url), url


@pytest.fixture
def mail(google, monkeypatch):
    sent = []
    monkeypatch.setattr(G, "access_token", lambda account, **kw: "tok")
    monkeypatch.setattr(G, "_http", lambda req, timeout=60: sent.append((req.get_method(), req.full_url)) or (200, b'{"ok": 1}'))
    return sent


def call(**payload):
    return post("/gmail/call", {"account": "personal", **payload})


def test_gmail_calls_go_through_the_skills_own_gate(mail):
    assert call(method="GET", path="/gmail/v1/users/me/profile") == (200, {"ok": 1})
    assert mail == [("GET", "https://gmail.googleapis.com/gmail/v1/users/me/profile")]
    assert call(method="POST", path="/gmail/v1/users/me/messages/batchModify",
                data={"ids": ["a"], "removeLabelIds": ["INBOX"]})[0] == 200
    for method, path in (("POST", "/gmail/v1/users/me/messages/send"), ("POST", "/gmail/v1/users/me/drafts/send"),
                         ("DELETE", "/gmail/v1/users/me/messages/abc"), ("POST", "/gmail/v1/users/me/messages/batchDelete"),
                         ("POST", "/gmail/v1/users/me/messages/import"), ("GET", "https://evil.example/x"),
                         ("GET", "https://gmail.googleapis.com@evil.example/x"), ("GET", "/gmail/../../x"),
                         ("TRACE", "/gmail/v1/users/me/profile")):
        before = len(mail)
        status, out = call(method=method, path=path)
        assert status == 400 and "error" in out and len(mail) == before, (method, path)


def test_gmail_calls_need_a_wellformed_request(mail):
    for bad in ({"account": "../x", "path": "/gmail/v1/users/me/profile"}, {"path": ""}, {"path": 5},
                {"path": "/gmail/v1/x", "data": "raw"}, {"path": "/gmail/v1/x", "token": "t"},
                {"path": "/gmail/v1/x", "params": [1]}):
        assert post("/gmail/call", {"account": "personal", **bad})[0] == 400
    assert side.handle("POST", "/gmail/call", b"nope")[0] == 400 and mail == []


def test_mail_access_can_be_switched_off_and_raw_calendar_writes_need_invitations(mail, monkeypatch):
    status, out = call(method="POST", path="https://www.googleapis.com/calendar/v3/calendars/primary/events",
                       data={"attendees": [{"email": "x@example.org"}]})
    assert status == 400 and mail == []                       # would mail a guest: use /event
    assert call(method="GET", path="https://www.googleapis.com/calendar/v3/users/me/calendarList")[0] == 200
    monkeypatch.setenv("GOOGLE_MAIL_TOOL", "off")
    status, out = call(method="GET", path="/gmail/v1/users/me/profile")
    assert status == 400 and "GOOGLE_MAIL_TOOL" in out["error"] and len(mail) == 1
    assert post("/event", EVENT)[0] == 200                    # events and drafts are unaffected


def test_the_gmail_skill_uses_the_stack_service_even_with_stale_local_credentials(monkeypatch):
    env = {"GOOGLE_SIDECAR_URL": "http://google-actions:8000/"}
    assert G.sidecar_url(env) == "http://google-actions:8000"
    env["GOOGLE_REFRESH_TOKEN_HOME"] = "r"
    assert G.sidecar_url(env) == "http://google-actions:8000"
    assert not G.sidecar_url({**env, "GOOGLE_SIDECAR_URL": "https://other.example"})
    assert G.sidecar_url({}) == ""
    seen = []

    def http(req, timeout=60):
        seen.append((req.full_url, json.loads(req.data)))
        return 200, b'{"emailAddress": "a@example.com"}'
    out = G.call("personal", "get", "/gmail/v1/users/me/profile", params={"a": "1"}, env=env, http=http)
    assert out == {"emailAddress": "a@example.com"}
    assert seen == [("http://google-actions:8000/gmail/call", {
        "account": "personal", "method": "GET", "path": "https://gmail.googleapis.com/gmail/v1/users/me/profile",
        "data": None, "params": {"a": "1"}})]
    with pytest.raises(G.Fail):                                # refused before anything leaves the process
        G.call("personal", "POST", "/gmail/v1/users/me/messages/send", env=env, http=lambda *a, **k: pytest.fail("sent"))


# ── the Telegram backup's contact sync: three add-only operations, for the contacts network only ──────────────────────
ga_contacts = side.contacts


@pytest.fixture
def people(google, monkeypatch):
    """A recording stand-in for the People API."""
    calls = []
    book = {"people/c1": {"etag": "e1", "phoneNumbers": [{"value": "+1 555 0100 001", "type": "home"}]}}

    def call(method, path, tok, params=None, body=None):
        calls.append((method, path, params, body))
        if method == "GET" and path == "people/me/connections":
            return {"connections": [{"resourceName": "people/c1", "names": [{"displayName": "Ann"}],
                                     "phoneNumbers": [{"value": "+1 555 0100 001"}]}]}
        if method == "GET":
            return book[path]
        if path == "people:batchCreateContacts":
            return {"createdPeople": body["contacts"]}
        return {}
    monkeypatch.setattr(ga_contacts, "people", call)
    return calls


def contacts_post(path, payload, from_contacts=True):
    return side.handle("POST", path, json.dumps(payload).encode(), from_contacts=from_contacts)


def test_the_contacts_operations(people):
    assert contacts_post("/contacts/list", {"account": "personal"}) == (
        200, [{"resource": "people/c1", "name": "Ann", "phones": ["+1 555 0100 001"]}])
    status, out = contacts_post("/contacts/create", {"account": "personal", "contacts": [
        {"given": "Cy", "family": "", "phone": "+1 555 0100 003", "telegram": "cy_tg"}]})
    assert (status, out) == (200, {"created": 1})
    person = people[-1][3]["contacts"][0]["contactPerson"]
    assert person["biographies"] == [{"value": "Telegram: @cy_tg", "contentType": "TEXT_PLAIN"}]
    # add-phone reads the contact's numbers itself and appends: nothing the caller sends can drop one
    assert contacts_post("/contacts/add-phone", {"account": "personal", "resource": "people/c1",
                                                 "phone": "+1 555 0100 009"}) == (200, {"added": True})
    method, path, params, body = people[-1]
    assert (method, path, params) == ("PATCH", "people/c1:updateContact", {"updatePersonFields": "phoneNumbers"})
    assert body == {"etag": "e1", "phoneNumbers": [{"value": "+1 555 0100 001", "type": "home"},
                                                   {"value": "+1 555 0100 009", "type": "mobile"}]}
    assert contacts_post("/contacts/add-phone", {"account": "personal", "resource": "people/c1",
                                                 "phone": "+15550100001"})[1] == {"added": False}   # it has that number
    assert all(m in ("GET", "POST", "PATCH") for m, *_ in people)     # never DELETE


@pytest.mark.parametrize("method,path", [("GET", "/accounts"), ("POST", "/event"), ("POST", "/draft"), ("POST", "/send"),
                                         ("POST", "/gmail/call"), ("POST", "/contacts/delete"), ("DELETE", "/contacts/list"),
                                         ("POST", "/contacts/update")])
def test_a_contacts_caller_gets_nothing_else(people, method, path):
    status, _ = side.handle(method, path, json.dumps({"account": "personal"}).encode(), from_contacts=True)
    assert status == 404 and people == []


@pytest.mark.parametrize("path", ["/contacts/list", "/contacts/create", "/contacts/add-phone"])
def test_nobody_else_gets_the_contacts_operations(people, path):
    assert contacts_post(path, {"account": "personal"}, from_contacts=False)[0] == 404 and people == []


@pytest.mark.parametrize("path,payload", [
    ("/contacts/list", {"account": "personal", "path": "people/me"}),
    ("/contacts/list", {"account": "../x"}),
    ("/contacts/add-phone", {"account": "personal", "resource": "people/me/../x", "phone": "+1 555"}),
    ("/contacts/add-phone", {"account": "personal", "resource": "people/c1", "phone": "call me"}),
    ("/contacts/create", {"account": "personal", "contacts": []}),
    ("/contacts/create", {"account": "personal", "contacts": [{"given": "A", "phone": "+1 555 0100", "email": "x"}]}),
    ("/contacts/create", {"account": "personal", "contacts": [{"given": "", "phone": "+1 555 0100"}]}),
    ("/contacts/create", {"account": "personal", "contacts": [{"given": "A", "phone": "+1 555 0100"}] * 201}),
])
def test_bad_contacts_requests_reach_nobody(people, path, payload):
    assert contacts_post(path, payload)[0] == 400 and people == []


def test_only_the_contacts_network_is_a_contacts_caller(monkeypatch):
    monkeypatch.setenv("GOOGLE_ACTIONS_CONTACTS_NET", "10.213.7.16/28")
    assert side.contacts_caller("10.213.7.20")
    assert not side.contacts_caller("10.213.7.10")        # mcp
    assert not side.contacts_caller("not-an-address")
    monkeypatch.delenv("GOOGLE_ACTIONS_CONTACTS_NET")
    assert not side.contacts_caller("10.213.7.20")


# ── Drive, read-only, behind the app's gate (GOOGLE_DRIVE_READ_<LABEL>) ─────────────────────────────────────────
SHEET, DOC, SLIDES = ("application/vnd.google-apps." + k for k in ("spreadsheet", "document", "presentation"))
OFFICE = "application/vnd.openxmlformats-officedocument."


def office_file(kind):
    """A tiny .docx, .pptx or .xlsx, as Word, PowerPoint and Excel write them (zip of XML)."""
    import zipfile
    w, a, x = ("http://schemas.openxmlformats.org/wordprocessingml/2006/main",
               "http://schemas.openxmlformats.org/drawingml/2006/main",
               "http://schemas.openxmlformats.org/spreadsheetml/2006/main")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        if kind == "docx":
            z.writestr("word/document.xml", f'<w:document xmlns:w="{w}"><w:body><w:p><w:r><w:t>Hello</w:t></w:r>'
                       f'<w:r><w:t xml:space="preserve"> world</w:t></w:r></w:p><w:p><w:r><w:t>Line 2</w:t></w:r></w:p>'
                       '</w:body></w:document>')
        elif kind == "pptx":
            for n, t in ((2, "Second"), (1, "First"), (10, "Tenth")):
                z.writestr(f"ppt/slides/slide{n}.xml", f'<p:sld xmlns:p="p" xmlns:a="{a}"><a:p><a:r><a:t>{t}</a:t>'
                           '</a:r></a:p></p:sld>')
        else:
            z.writestr("xl/sharedStrings.xml", f'<sst xmlns="{x}"><si><t>Item</t></si><si><t>Rent, flat</t></si></sst>')
            z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{x}"><sheetData><row><c t="s"><v>0</v></c>'
                       '<c><v>Cost</v></c></row><row><c t="s"><v>1</v></c><c><v>1000</v></c></row></sheetData></worksheet>')
    return buf.getvalue()


def pdf_file():
    import zlib
    page = zlib.compress(b"BT /F1 12 Tf 72 712 Td (Invoice 42) Tj T* [(Total: ) -20 (EUR 10\\))] TJ ET")
    return (b"%PDF-1.4\n1 0 obj << /Length " + str(len(page)).encode() + b" /Filter /FlateDecode >>\nstream\n" + page +
            b"\nendstream\nendobj\n2 0 obj << /Filter /DCTDecode >>\nstream\n\xff\xd8 (not text) Tj\nendstream\n%%EOF")


FILES = {"s1": ("Budget", SHEET), "d1": ("Notes", DOC), "k1": ("Deck", SLIDES), "p1": ("Invoice", "application/pdf"),
         "w1": ("Letter", OFFICE + "wordprocessingml.document"), "x1": ("Book", OFFICE + "spreadsheetml.sheet"),
         "t1": ("Talk", OFFICE + "presentationml.presentation"), "c1": ("Data", "text/csv"),
         "f1": ("Folder", "application/vnd.google-apps.folder"), "z1": ("Zip", "application/zip")}
FILES = {fid + "abcdefghij": v for fid, v in FILES.items()}            # Drive ids are long; links carry them


def fid(short):
    return short + "abcdefghij"


@pytest.fixture
def drive(google, monkeypatch):
    """The gate on for `personal` (and `work`, which sees only its own file w2), and a stand-in for the Drive and
    Sheets APIs that records each (account token, GET)."""
    gets = []
    monkeypatch.setenv("GOOGLE_DRIVE_READ_PERSONAL", "on")
    monkeypatch.setenv("GOOGLE_REFRESH_TOKEN_WORK", "refresh-work")
    monkeypatch.setenv("GOOGLE_DRIVE_READ_WORK", "on")
    monkeypatch.setattr(ga, "access_token", lambda label: "tok-" + label if label in ga.linked_accounts() else
                        ga.fail(f"account '{label}' is not linked"))

    def get(url, tok, raw=False, binary=False):
        gets.append((tok, url))
        if "/files?" in url:
            mine = {"tok-personal": [("s1", "2026-11-30T10:00:00Z", {"ownedByMe": True}),
                                     ("d1", "2026-11-01T10:00:00Z", {"driveId": "team"})],
                    "tok-work": [("k1", "2026-11-20T10:00:00Z", {})]}[tok]
            return {"files": [{"id": fid(i), "name": FILES[fid(i)][0], "mimeType": FILES[fid(i)][1], "modifiedTime": m,
                               "webViewLink": f"https://docs.google.com/x/d/{fid(i)}", "owners": [{"displayName": "Ann"}],
                               **extra} for i, m, extra in mine]}
        f = url.split("/files/")[1].split("?")[0].split("/")[0] if "/files/" in url else \
            url.split("/spreadsheets/")[1].split("?")[0].split("/")[0]
        if tok == "tok-personal" and f not in FILES:
            raise ga.NotVisible()
        if tok == "tok-work" and f != fid("w2"):
            raise ga.NotVisible()
        if "fields=id,name,mimeType" in url:
            name, mime = FILES.get(f, ("Work letter", "text/plain"))
            return {"id": f, "name": name, "mimeType": mime, "webViewLink": "https://drive.google.com/file/d/" + f}
        if "fields=sheets.properties" in url:
            return {"sheets": [{"properties": {"title": "Q1", "sheetId": 0}}, {"properties": {"title": "Q 2's", "sheetId": 77}}]}
        if "/values/" in url:
            tab = urllib.parse.unquote(url.split("/values/")[1].split("?")[0])[1:-1].replace("''", "'")
            return {"values": [["Tab", tab], ["Rent, flat", "1000"]]}
        if "/export?mimeType=text/plain" in url:
            return "A doc" if f == fid("d1") else "Slide one\nSlide two"
        if "alt=media" in url:
            if binary:
                return {fid("p1"): pdf_file(), fid("w1"): office_file("docx"), fid("x1"): office_file("xlsx"),
                        fid("t1"): office_file("pptx")}[f]
            return "a,b\n1,2\n" if f == fid("c1") else "hello"
        raise AssertionError(url)
    monkeypatch.setattr(ga, "api_get", get)
    return gets


def read(body):
    status, out = post("/drive/export", body)
    assert status == 200, out
    return out


def test_find_searches_every_place_and_every_allowed_account(drive):
    status, out = post("/drive/find", {"name": "Bud'get", "kind": "sheet", "limit": "5"})
    assert status == 200
    assert [(f["account"], f["name"], f["where"]) for f in out["files"]] == [
        ("personal", "Budget", "my drive"), ("work", "Deck", "shared with me"), ("personal", "Notes", "shared drive")]
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(drive[0][1]).query)
    assert q["q"] == ["trashed = false and name contains 'Bud\\'get' and mimeType = '" + SHEET + "'"]
    assert q["corpora"] == ["allDrives"] and q["includeItemsFromAllDrives"] == ["true"] and q["supportsAllDrives"] == ["true"]
    assert {t for t, _ in drive} == {"tok-personal", "tok-work"}


def test_find_by_content_and_one_account(drive):
    status, out = post("/drive/find", {"account": "personal", "text": "rent"})
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(drive[0][1]).query)
    assert status == 200 and q["q"] == ["trashed = false and fullText contains 'rent'"] and "orderBy" not in q
    assert {t for t, _ in drive} == {"tok-personal"}


@pytest.mark.parametrize("link,want", [
    ("https://docs.google.com/spreadsheets/d/s1abcdefghij/edit#gid=77", ("s1abcdefghij", "77")),
    ("https://docs.google.com/document/d/d1abcdefghij/edit?usp=sharing", ("d1abcdefghij", "")),
    ("https://docs.google.com/presentation/d/k1abcdefghij/view", ("k1abcdefghij", "")),
    ("https://drive.google.com/file/d/p1abcdefghij/view?usp=drive_link", ("p1abcdefghij", "")),
    ("https://drive.google.com/open?id=w1abcdefghij", ("w1abcdefghij", "")),
    ("https://drive.google.com/uc?id=w1abcdefghij&export=download", ("w1abcdefghij", "")),
    ("https://drive.google.com/drive/folders/f1abcdefghij", ("f1abcdefghij", "")),
    ("https://docs.google.com/spreadsheets/u/1/d/s1abcdefghij/edit?gid=0", ("s1abcdefghij", "0")),
    ("x1abcdefghij", ("x1abcdefghij", "")),
])
def test_a_pasted_link_gives_the_file(link, want):
    assert ga.file_ref(link) == want


@pytest.mark.parametrize("bad", ["https://evil.example/d/s1abcdefghij", "https://docs.google.com.evil.example/d/s1abcdefghij",
                                 "https://docs.google.com/document/u/0/", "../files", "s1?alt=media", "javascript:alert(1)"])
def test_other_links_are_refused(bad):
    with pytest.raises(ga.ActionError):
        ga.file_ref(bad)


def test_read_every_kind(drive):
    out = read({"url": "https://docs.google.com/spreadsheets/d/s1abcdefghij/edit#gid=77"})
    assert out["format"] == "csv" and out["tab"] == "Q 2's" and out["tabs"] == ["Q1", "Q 2's"] and out["account"] == "personal"
    assert out["content"] == "Tab,Q 2's\n\"Rent, flat\",1000\n"
    out = read({"file_id": fid("s1"), "sheet": "*"})
    assert out["tab"] == "*" and out["content"].startswith("## Q1\nTab,Q1\n") and "## Q 2's\nTab,Q 2's\n" in out["content"]
    assert read({"file_id": fid("s1")})["tab"] == "Q1"
    assert post("/drive/export", {"file_id": fid("s1"), "sheet": "Nope"})[0] == 400
    assert read({"file_id": fid("d1")})["content"] == "A doc"
    assert read({"url": "https://docs.google.com/presentation/d/k1abcdefghij/edit"})["content"] == "Slide one\nSlide two"
    pdf = read({"file_id": fid("p1")})["content"]
    assert "Invoice 42" in pdf and "Total: EUR 10)" in pdf and "not text" not in pdf
    assert read({"file_id": fid("w1")})["content"] == "Hello world\nLine 2\n"
    assert read({"file_id": fid("x1")})["content"] == "## sheet1\nItem,Cost\n\"Rent, flat\",1000\n"
    deck = read({"file_id": fid("t1")})["content"]
    assert deck.index("First") < deck.index("Second") < deck.index("Tenth")
    assert read({"file_id": fid("c1")})["content"] == "a,b\n1,2\n"
    status, out = post("/drive/export", {"file_id": fid("f1")})
    assert status == 400 and "folder" in out["error"]
    status, out = post("/drive/export", {"file_id": fid("z1")})
    assert status == 400 and "can be read" in out["error"]


def test_the_first_account_that_can_see_it_reads_it(drive):
    out = read({"file_id": fid("w2")})
    assert out["account"] == "work" and out["content"] == "hello"
    status, out = post("/drive/export", {"file_id": fid("q9")})
    assert status == 400 and "none of the allowed accounts" in out["error"]
    status, out = post("/drive/export", {"account": "personal", "file_id": fid("w2")})
    assert status == 400


def test_text_is_capped(drive, monkeypatch):
    monkeypatch.setattr(ga, "EXPORT_MAX", 5)
    out = read({"file_id": fid("d1")})
    assert out["content"] == "A doc" and out["truncated"] is False
    out = read({"file_id": fid("c1")})
    assert out["content"] == "a,b\n1" and out["truncated"] is True


def test_drive_needs_the_owners_allowance_in_the_app(drive, monkeypatch):
    monkeypatch.delenv("GOOGLE_DRIVE_READ_PERSONAL")
    monkeypatch.delenv("GOOGLE_DRIVE_READ_WORK")
    for path, body in (("/drive/find", {}), ("/drive/find", {"account": "personal"}),
                       ("/drive/export", {"account": "personal", "file_id": fid("s1")}), ("/drive/export", {"file_id": fid("s1")})):
        status, out = post(path, body)
        assert status == 400 and "Settings ▸ Connections ▸ Google Drive" in out["error"]
        assert "suslik://settings/ext-google-drive" in out["error"] and "panel" not in out["error"]
    assert drive == []
    monkeypatch.setenv("GOOGLE_DRIVE_READ_PERSONAL", "on")
    status, out = post("/drive/find", {"account": "home"})
    assert status == 400 and "not linked" in out["error"] and drive == []


@pytest.mark.parametrize("path,body", [
    ("/drive/find", {"kind": "exe"}),
    ("/drive/find", {"limit": "lots"}),
    ("/drive/find", {"name": "a\nb"}),
    ("/drive/find", {"text": "x" * 201}),
    ("/drive/find", {"q": "trashed = true"}),
    ("/drive/find", {"account": "Bad Label"}),
    ("/drive/export", {"file_id": "../files"}),
    ("/drive/export", {"file_id": "s1?alt=media"}),
    ("/drive/export", {"url": "https://evil.example/d/s1abcdefghij"}),
    ("/drive/export", {}),
    ("/drive/export", {"file_id": fid("s1"), "sheet": "a\nb"}),
])
def test_bad_drive_requests_reach_nobody(drive, path, body):
    assert post(path, body)[0] == 400
    assert drive == []


def test_drive_refusals_say_where_the_owner_fixes_them(google, monkeypatch):
    monkeypatch.setenv("GOOGLE_DRIVE_READ_PERSONAL", "on")
    import io
    import urllib.error

    def refuse(body):
        def urlopen(req, timeout=0):
            raise urllib.error.HTTPError(req.full_url, 403, "no", {}, io.BytesIO(body))
        return urlopen
    monkeypatch.setattr(ga.urllib.request, "urlopen", refuse(b'{"error":{"details":[{"reason":"SERVICE_DISABLED"}]}}'))
    status, out = post("/drive/find", {"account": "personal"})
    assert status == 400 and "API is off" in out["error"] and "Google Drive" in out["error"]
    monkeypatch.setattr(ga.urllib.request, "urlopen", refuse(b'{"error":{"details":[{"reason":"ACCESS_TOKEN_SCOPE_INSUFFICIENT"}]}}'))
    status, out = post("/drive/find", {"account": "personal"})
    assert status == 400 and "Allow with Google" in out["error"]


# ── deleting one draft (drafts only) ──────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def gmail_drafts(google, monkeypatch):
    """A stand-in for Gmail's drafts API: r1 is a draft; anything else (a message id, a thread id) is not."""
    seen = []

    class Answer(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout=0):
        method = req.get_method()
        seen.append((method, req.full_url))
        assert req.full_url.startswith("https://gmail.googleapis.com/gmail/v1/users/me/drafts/")
        did = req.full_url.split("/drafts/")[1].split("?")[0]
        if did != "r1":
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b'{"error":{"code":404}}'))
        if method == "GET":
            return Answer(json.dumps({"id": "r1", "message": {"id": "m1", "labelIds": ["DRAFT"]}}).encode())
        return Answer(b"")
    monkeypatch.setattr(ga.urllib.request, "urlopen", urlopen)
    return seen


def test_a_draft_is_deleted_after_it_is_found_among_the_drafts(gmail_drafts):
    status, out = post("/draft/delete", {"account": "personal", "draft_id": "r1"})
    assert status == 200 and out["deleted"] == "draft" and out["id"] == "r1"
    assert [m for m, _ in gmail_drafts] == ["GET", "DELETE"]
    assert gmail_drafts[1][1] == "https://gmail.googleapis.com/gmail/v1/users/me/drafts/r1"


def test_an_id_that_is_not_a_draft_is_refused_and_nothing_is_deleted(gmail_drafts):
    status, out = post("/draft/delete", {"account": "personal", "draft_id": "m1"})          # a message's id
    assert status == 400 and "only drafts can be deleted" in out["error"]
    assert [m for m, _ in gmail_drafts] == ["GET"]


@pytest.mark.parametrize("body", [
    {"account": "personal"}, {"account": "personal", "draft_id": ""}, {"account": "personal", "draft_id": "../messages/m1"},
    {"account": "personal", "draft_id": "r1?x=1"}, {"account": "personal", "draft_id": "r1", "message_id": "m1"},
    {"account": "work", "draft_id": "r1"},
])
def test_bad_delete_requests_delete_nothing(gmail_drafts, body):
    assert post("/draft/delete", body)[0] == 400
    assert not [m for m, _ in gmail_drafts if m == "DELETE"]


def test_a_label_check_refuses_what_is_not_a_draft(google, monkeypatch):
    class Answer(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    calls = []
    monkeypatch.setattr(ga.urllib.request, "urlopen", lambda req, timeout=0: calls.append(req.get_method()) or Answer(
        json.dumps({"id": "r1", "message": {"id": "m1", "labelIds": ["SENT"]}}).encode()))
    status, out = post("/draft/delete", {"account": "personal", "draft_id": "r1"})
    assert status == 400 and "only drafts" in out["error"] and calls == ["GET"]


@pytest.mark.parametrize("method,path", [
    ("POST", "/message/delete"), ("POST", "/messages/delete"), ("POST", "/thread/delete"), ("DELETE", "/draft"),
    ("POST", "/draft/delete/"), ("POST", "/drafts/delete"), ("POST", "/delete"),
])
def test_nothing_else_becomes_deletable(gmail_drafts, method, path):
    assert side.handle(method, path, json.dumps({"account": "personal", "draft_id": "r1"}).encode())[0] == 404
    assert gmail_drafts == []


# ── Drive, full access: every change he can ask for goes through ────────────────────────────────────────────────────
@pytest.fixture
def drive_rw(google, monkeypatch):
    """`personal` allowed Drive; a stand-in records each write (method, url, body) and answers like Google."""
    sent = []
    monkeypatch.setenv("GOOGLE_DRIVE_READ_PERSONAL", "on")

    def get(url, tok, raw=False, binary=False):
        if "/permissions?" in url:
            return {"permissions": [{"id": "p1", "type": "user", "emailAddress": "Pat@Example.com"}, {"id": "p2", "type": "anyone"}]}
        if "fields=parents" in url:
            return {"parents": ["old1", "old2"]}
        return {"id": "f1abcdefghij", "name": "Plan", "webViewLink": "https://docs.google.com/document/d/f1abcdefghij"}

    def send(method, url, tok, payload=None):
        assert url.startswith(ga.WRITE_HOSTS)
        sent.append((method, url, payload))
        if url.endswith("/files?supportsAllDrives=true&fields=id"):
            return {"id": "n1abcdefghij"}
        if "replaceAllText" in json.dumps(payload or {}):
            return {"replies": [{"replaceAllText": {"occurrencesChanged": 3}}]}
        if ":append" in url:
            return {"updates": {"updatedRange": "Tab!A5:B5"}}
        if method == "PUT" and "/values/" in url:
            return {"updatedRange": "Tab!A1:B2", "updatedCells": 4}
        return {}
    monkeypatch.setattr(ga, "api_get", get)
    monkeypatch.setattr(ga, "api_send", send)
    return sent


def write(op, body):
    status, out = post("/drive/write/" + op, body)
    assert status == 200, out
    return out


F = "f1abcdefghij"


def test_create_a_doc_with_text_a_sheet_and_a_folder(drive_rw):
    out = write("drive-create", {"kind": "doc", "name": "Plan", "text": "Hello"})
    assert out["done"] == "created" and out["link"].startswith("https://docs.google.com/")
    assert drive_rw[0][2] == {"name": "Plan", "mimeType": "application/vnd.google-apps.document"}
    assert drive_rw[1][1].endswith("/documents/n1abcdefghij:batchUpdate") and "Hello" in json.dumps(drive_rw[1][2])
    write("drive-create", {"kind": "sheet", "name": "Budget", "folder": "https://drive.google.com/drive/folders/d1abcdefghij"})
    assert drive_rw[-1][2]["parents"] == ["d1abcdefghij"]
    write("drive-create", {"kind": "folder", "name": "Trips"})
    assert post("/drive/write/drive-create", {"kind": "exe", "name": "x"})[0] == 400


def test_sheets_cells_rows_and_tabs(drive_rw):
    out = write("sheet-write", {"url": f"https://docs.google.com/spreadsheets/d/{F}/edit", "range": "Tab!A1",
                                "values": '[["a", 1], ["b", 2]]'})
    assert out["done"] == "updated" and out["cells"] == 4
    assert drive_rw[-1][0] == "PUT" and "/values/Tab%21A1?valueInputOption=USER_ENTERED" in drive_rw[-1][1]
    out = write("sheet-write", {"file_id": F, "range": "Tab", "values": '[["c", 3]]', "append": "on", "as_typed": "off"})
    assert out["done"] == "appended" and ":append?valueInputOption=RAW" in drive_rw[-1][1]
    assert write("sheet-add-tab", {"file_id": F, "title": "2027"})["tab"] == "2027"
    assert drive_rw[-1][2] == {"requests": [{"addSheet": {"properties": {"title": "2027"}}}]}
    assert post("/drive/write/sheet-write", {"file_id": F, "range": "A1", "values": "not json"})[0] == 400


def test_docs_append_and_replace(drive_rw):
    assert write("doc-write", {"file_id": F, "text": "\nNew line"})["done"] == "appended"
    assert drive_rw[-1][2]["requests"][0]["insertText"]["endOfSegmentLocation"] == {}
    out = write("doc-write", {"file_id": F, "find": "2026", "text": "2027"})
    assert out["done"] == "replaced" and out["occurrences"] == 3


def test_rename_move_trash_restore_delete(drive_rw):
    assert write("drive-change", {"op": "rename", "file_id": F, "name": "Plan v2"})["done"] == "renamed"
    assert drive_rw[-1][:1] == ("PATCH",) and drive_rw[-1][2] == {"name": "Plan v2"}
    write("drive-change", {"op": "move", "file_id": F, "folder": "d1abcdefghij"})
    assert "addParents=d1abcdefghij&removeParents=old1,old2" in drive_rw[-1][1]
    assert write("drive-change", {"op": "trash", "file_id": F})["done"] == "trashed" and drive_rw[-1][2] == {"trashed": True}
    assert write("drive-change", {"op": "untrash", "file_id": F})["done"] == "restored"
    out = write("drive-change", {"op": "delete", "file_id": F})
    assert out["done"] == "deleted" and drive_rw[-1][0] == "DELETE" and drive_rw[-1][1].endswith(f"/files/{F}?supportsAllDrives=true")


def test_share_unshare_and_transfer(drive_rw):
    out = write("drive-change", {"op": "share", "file_id": F, "email": "pat@example.com", "role": "writer", "notify": "off"})
    assert out["done"] == "shared" and drive_rw[-1][2] == {"type": "user", "role": "writer", "emailAddress": "pat@example.com"}
    assert "sendNotificationEmail=false" in drive_rw[-1][1]
    write("drive-change", {"op": "share", "file_id": F, "email": "anyone", "role": "reader"})
    assert drive_rw[-1][2] == {"type": "anyone", "role": "reader"}
    write("drive-change", {"op": "share", "file_id": F, "email": "pat@example.com", "role": "owner"})
    assert "transferOwnership=true" in drive_rw[-1][1]
    write("drive-change", {"op": "unshare", "file_id": F, "email": "pat@example.com"})
    assert drive_rw[-1][0] == "DELETE" and drive_rw[-1][1].endswith("/permissions/p1?supportsAllDrives=true")
    assert post("/drive/write/drive-change", {"op": "unshare", "file_id": F, "email": "nobody@example.com"})[0] == 400
    assert post("/drive/write/drive-change", {"op": "share", "file_id": F, "email": "pat@example.com", "role": "god"})[0] == 400


def test_any_other_drive_docs_sheets_or_slides_call(drive_rw):
    url = "https://slides.googleapis.com/v1/presentations/k1abcdefghij:batchUpdate"
    write("drive-call", {"method": "post", "url": url, "data": '{"requests": []}'})
    assert drive_rw[-1] == ("POST", url, {"requests": []})


@pytest.mark.parametrize("url", ["https://evil.example/drive/v3/files", "https://www.googleapis.com/gmail/v1/users/me",
                                 "https://www.googleapis.com/drive/v3../x", "http://www.googleapis.com/drive/v3/files",
                                 "https://www.googleapis.com/drive/v3/files\r\nX: 1"])
def test_a_token_goes_only_to_the_drive_docs_sheets_and_slides_apis(google, monkeypatch, url):
    monkeypatch.setenv("GOOGLE_DRIVE_READ_PERSONAL", "on")
    monkeypatch.setattr(ga.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("sent")))
    status, out = post("/drive/write/drive-call", {"method": "GET", "url": url})
    assert status == 400 and "only the Drive, Docs, Sheets and Slides APIs" in out["error"]


def test_writes_need_the_gate_and_say_how_to_get_full_access(google, monkeypatch):
    status, out = post("/drive/write/drive-create", {"kind": "doc", "name": "x"})
    assert status == 400 and "suslik://settings/ext-google-drive" in out["error"]
    monkeypatch.setenv("GOOGLE_DRIVE_READ_PERSONAL", "on")

    def refuse(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 403, "no", {}, io.BytesIO(b'{"error":{"status":"PERMISSION_DENIED","details":[{"reason":"ACCESS_TOKEN_SCOPE_INSUFFICIENT"}]}}'))
    monkeypatch.setattr(ga.urllib.request, "urlopen", refuse)
    status, out = post("/drive/write/drive-create", {"kind": "doc", "name": "x"})
    assert status == 400 and "read-only Drive access" in out["error"] and "Allow with Google again" in out["error"]


def test_bad_write_requests_reach_nobody(drive_rw):
    for op, body in (("drive-create", {"kind": "doc", "name": "x", "extra": "1"}), ("drive-change", {"op": "explode", "file_id": F}),
                     ("drive-change", {"op": "rename", "url": "https://evil.example/d/x"}), ("sheet-write", {"file_id": "../x"}),
                     ("doc-write", {"file_id": F, "text": 5}), ("drive-create", {"account": "Bad!", "kind": "doc", "name": "x"})):
        assert post("/drive/write/" + op, body)[0] == 400, (op, body)
    assert drive_rw == []
    assert side.handle("POST", "/drive/write/rm-rf", b"{}")[0] == 404
