# SPDX-License-Identifier: AGPL-3.0-only
"""The google-actions service: additive verbs, a send that is off by default, nothing else (docs/SECURITY.md)."""
import base64
import io
import urllib.error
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
    status, out = post("/event", {**EVENT, "attendees": "x@example.org"})
    assert status == 400 and "GOOGLE_ACTIONS_INVITES" in out["error"] and google == []
    monkeypatch.setenv("GOOGLE_ACTIONS_INVITES", "on")
    assert post("/event", {**EVENT, "attendees": "x@example.org"})[0] == 200
    assert "?sendUpdates=all" in google[-1][0]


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


def test_the_skill_uses_the_service_only_without_local_credentials(monkeypatch, capsys):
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
    monkeypatch.setattr(sys, "argv", ["gactions.py", "send", "--account", "personal", "--draft-id", "r-1"])
    ga.main()
    assert sent[-1] == ("/send", {"account": "personal", "draft_id": "r-1"})
    monkeypatch.setenv("GOOGLE_REFRESH_TOKEN_PERSONAL", "t")
    assert not ga.use_sidecar()                       # credentials here (first host): direct calls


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


def test_sending_an_existing_draft_when_switched_on(google, monkeypatch):
    monkeypatch.setenv("GOOGLE_ACTIONS_SEND", "on")
    monkeypatch.setattr(ga, "api_post", lambda url, payload, tok: google.append((url, payload)) or
                        {"id": "m1", "threadId": "t1"})
    status, out = post("/send", {"account": "personal", "draft_id": "r-1"})
    assert status == 200 and out == {"sent": True, "messageId": "m1", "threadId": "t1", "note": "message sent via Gmail"}
    assert google == [("https://gmail.googleapis.com/gmail/v1/users/me/drafts/send", {"id": "r-1"})]
    for bad in ({"account": "personal"}, {"account": "personal", "draft_id": "../x"},
                {"account": "personal", "draft_id": "r-1", "to": "x@example.org"},
                {"account": "personal", "draft_id": "r-1", "raw": "x"}, {"account": "work", "draft_id": "r-1"}):
        status, out = post("/send", bad)
        assert status == 400 and "error" in out and len(google) == 1, bad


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


def test_the_gmail_skill_uses_the_service_only_without_local_credentials(monkeypatch):
    env = {"GOOGLE_SIDECAR_URL": "http://google-actions:8000/"}
    assert G.sidecar_url(env) == "http://google-actions:8000"
    assert G.sidecar_url({**env, "GOOGLE_REFRESH_TOKEN_HOME": "r"}) == ""      # first host: direct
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


# ── Drive and Sheets, read-only, behind the app's gate (GOOGLE_DRIVE_READ_<LABEL>) ──────────────────────────────
@pytest.fixture
def drive(google, monkeypatch):
    """The gate on for `personal`, and a stand-in for the Drive and Sheets APIs that records each GET."""
    gets = []
    monkeypatch.setenv("GOOGLE_DRIVE_READ_PERSONAL", "on")
    sheet, doc = "application/vnd.google-apps.spreadsheet", "application/vnd.google-apps.document"

    def get(url, tok, raw=False):
        gets.append(url)
        if "/files?" in url:
            return {"files": [{"id": "s1", "name": "Budget", "mimeType": sheet, "modifiedTime": "2026-11-30T10:00:00Z",
                               "webViewLink": "https://docs.google.com/spreadsheets/d/s1"}]}
        if url.endswith("fields=id,name,mimeType&supportsAllDrives=true"):
            fid = url.split("/files/")[1].split("?")[0]
            return {"id": fid, "name": fid, "mimeType": {"s1": sheet, "d1": doc, "p1": "application/pdf"}[fid]}
        if url.endswith("?fields=sheets.properties.title"):
            return {"sheets": [{"properties": {"title": "Q1"}}, {"properties": {"title": "Q 2's"}}]}
        if "/values/" in url:
            return {"values": [["Item", "Cost"], ["Rent, flat", "1000"], ["Food"]]}
        if "/export?mimeType=text/plain" in url:
            return "A doc"
        raise AssertionError(url)
    monkeypatch.setattr(ga, "api_get", get)
    return gets


def test_drive_find_lists_files_read_only(drive):
    status, out = post("/drive/find", {"account": "personal", "name": "Bud'get", "kind": "sheet", "limit": "5"})
    assert status == 200 and out["files"][0] == {"id": "s1", "name": "Budget", "kind": "sheet",
                                                 "modified": "2026-11-30T10:00:00Z",
                                                 "link": "https://docs.google.com/spreadsheets/d/s1"}
    q = ga.urllib.parse.parse_qs(ga.urllib.parse.urlsplit(drive[0]).query)
    assert q["q"] == ["trashed = false and name contains 'Bud\\'get' and mimeType = 'application/vnd.google-apps.spreadsheet'"]
    assert q["pageSize"] == ["5"]


def test_drive_export_a_sheet_tab_as_csv_and_a_doc_as_text(drive):
    status, out = post("/drive/export", {"account": "personal", "file_id": "s1"})
    assert status == 200 and out["format"] == "csv" and out["tab"] == "Q1" and out["tabs"] == ["Q1", "Q 2's"]
    assert out["content"] == 'Item,Cost\n"Rent, flat",1000\nFood\n' and out["truncated"] is False
    status, out = post("/drive/export", {"account": "personal", "file_id": "s1", "sheet": "Q 2's"})
    assert status == 200 and "/values/%27Q%202%27%27s%27?" in drive[-1]
    assert post("/drive/export", {"account": "personal", "file_id": "s1", "sheet": "Nope"})[0] == 400
    status, out = post("/drive/export", {"account": "personal", "file_id": "d1"})
    assert status == 200 and out == {"id": "d1", "name": "d1", "format": "text", "truncated": False, "content": "A doc"}
    status, out = post("/drive/export", {"account": "personal", "file_id": "p1"})
    assert status == 400 and "only Sheets, Docs and text files" in out["error"]


def test_drive_needs_the_owners_allowance_in_the_app(drive, monkeypatch):
    monkeypatch.delenv("GOOGLE_DRIVE_READ_PERSONAL")
    for path, body in (("/drive/find", {"account": "personal"}), ("/drive/export", {"account": "personal", "file_id": "s1"})):
        status, out = post(path, body)
        assert status == 400 and "Settings ▸ Connections ▸ Google Drive and Sheets" in out["error"]
        assert "suslik://settings/ext-google-drive" in out["error"] and "panel" not in out["error"]
    assert drive == []
    monkeypatch.setenv("GOOGLE_DRIVE_READ_PERSONAL", "on")
    status, out = post("/drive/find", {"account": "work"})
    assert status == 400 and "not linked" in out["error"] and drive == []


@pytest.mark.parametrize("path,body", [
    ("/drive/find", {"account": "personal", "kind": "pdf"}),
    ("/drive/find", {"account": "personal", "limit": "lots"}),
    ("/drive/find", {"account": "personal", "name": "a\nb"}),
    ("/drive/find", {"account": "personal", "q": "trashed = true"}),
    ("/drive/export", {"account": "personal", "file_id": "../files"}),
    ("/drive/export", {"account": "personal", "file_id": "s1?alt=media"}),
    ("/drive/export", {"account": "personal"}),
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
    assert status == 400 and "API is off" in out["error"] and "Google Drive and Sheets" in out["error"]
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
