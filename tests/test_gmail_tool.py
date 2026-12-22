# SPDX-License-Identifier: AGPL-3.0-only
"""The bot's Gmail tool: tokens are handled inside the script, retried, cached; no send/delete."""
import io
import json
import urllib.error
import urllib.parse

import pytest

import gmail as G

ENV = {"GOOGLE_OAUTH_CLIENT_ID": "cid", "GOOGLE_OAUTH_CLIENT_SECRET": "csec", "GOOGLE_REFRESH_TOKEN_WORK": "r-work",
       "GOOGLE_REFRESH_TOKEN_HOME": "r-home", "GOOGLE_REFRESH_TOKEN_EMPTY": ""}


def err(code, body):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(json.dumps(body).encode()))


class Http:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, req, timeout=60):
        self.calls.append(req)
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return 200, json.dumps(a).encode()


@pytest.fixture(autouse=True)
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(G, "CACHE_DIR", str(tmp_path / "tok"))


def test_accounts_lists_linked_labels():
    assert G.accounts(ENV) == ["home", "work"]


def test_token_is_fetched_with_the_real_secret_and_cached():
    http = Http({"access_token": "T1", "expires_in": 3600})
    assert G.access_token("Work", env=ENV, http=http, sleep=lambda s: None) == "T1"
    sent = http.calls[0].data.decode()
    assert "client_secret=csec" in sent and "refresh_token=r-work" in sent
    assert G.access_token("work", env=ENV, http=Http(), sleep=lambda s: None) == "T1"   # no second exchange


def test_transient_invalid_client_is_retried_not_reported():
    http = Http(err(401, {"error": "invalid_client"}), err(500, {"error": "backend"}), {"access_token": "T2"})
    assert G.access_token("work", env=ENV, http=http, sleep=lambda s: None) == "T2"
    assert len(http.calls) == 3


def test_revoked_account_says_relink_and_does_not_retry():
    http = Http(err(400, {"error": "invalid_grant"}))
    with pytest.raises(G.Fail, match="linked again"):
        G.access_token("work", env=ENV, http=http, sleep=lambda s: None)
    assert len(http.calls) == 1


def test_gives_up_after_four_tries_without_asking_to_relink():
    http = Http(*[err(401, {"error": "invalid_client"})] * 4)
    with pytest.raises(G.Fail) as e:
        G.access_token("work", env=ENV, http=http, sleep=lambda s: None)
    assert "linked again" not in str(e.value) and "4 tries" in str(e.value)


def test_unknown_account_and_missing_client():
    with pytest.raises(G.Fail, match="no such Google account"):
        G.access_token("nope", env=ENV, http=Http())
    with pytest.raises(G.Fail, match="not configured"):
        G.access_token("work", env={"GOOGLE_REFRESH_TOKEN_WORK": "r"}, http=Http())


@pytest.mark.parametrize("method,path", [
    ("POST", "/gmail/v1/users/me/messages/send"), ("POST", "/gmail/v1/users/me/drafts/send"),
    ("POST", "/gmail/v1/users/me/messages/batchDelete"), ("DELETE", "/gmail/v1/users/me/messages/abc"),
    ("DELETE", "/gmail/v1/users/me/threads/abc"), ("POST", "/gmail/v1/users/me/messages/import")])
def test_cannot_send_or_delete_permanently(method, path):
    with pytest.raises(G.Fail, match="not available"):
        G.call("work", method, path, token="T", http=Http())


def test_only_google_mail_calendar_people_hosts():
    with pytest.raises(G.Fail, match="only Gmail"):
        G.call("work", "GET", "https://evil.example/x", token="T", http=Http())
    assert G.call("work", "GET", "/gmail/v1/users/me/labels", token="T", http=Http({"labels": []})) == {"labels": []}


def test_rate_limit_backs_off_then_succeeds():
    slept = []
    http = Http(err(429, {"error": {"status": "RESOURCE_EXHAUSTED"}}), {"ok": 1})
    assert G.call("work", "GET", "/gmail/v1/users/me/profile", token="T", http=http, sleep=slept.append) == {"ok": 1}
    assert slept == [2]


def test_stale_cached_token_is_dropped_on_401():
    http = Http({"access_token": "OLD"}, err(401, {"error": {"status": "UNAUTHENTICATED"}}), {"access_token": "NEW"}, {"ok": 1})
    assert G.call("work", "GET", "/gmail/v1/users/me/profile", env=ENV, http=http, sleep=lambda s: None) == {"ok": 1}
    assert [c.get_header("Authorization") for c in http.calls if c.get_header("Authorization")] == ["Bearer OLD", "Bearer NEW"]


def test_other_errors_fail_at_once():
    with pytest.raises(G.Fail, match="HTTP 404"):
        G.call("work", "GET", "/gmail/v1/users/me/messages/x", token="T", http=Http(err(404, {"error": {"status": "NOT_FOUND"}})))


def test_count_pages_through_everything_and_archive_batches():
    pages = Http({"messages": [{"id": str(i)} for i in range(500)], "nextPageToken": "p2"},
                 {"messages": [{"id": str(i)} for i in range(500, 1200)]})
    ids = G.list_ids("work", "from:x", token="T", http=pages)
    assert len(ids) == 1200 and "pageToken=p2" in pages.calls[1].full_url
    http = Http({}, {})
    assert G.modify("work", ids, ["INBOX"], dry=False, token="T", http=http) == {"messages": 1200, "removed_labels": ["INBOX"], "dry_run": False}
    assert [len(json.loads(c.data)["ids"]) for c in http.calls] == [1000, 200]
    assert G.modify("work", ids, ["INBOX"], dry=True, token="T", http=Http())["dry_run"] is True   # no calls made


def test_body_text_prefers_plain_and_strips_html_style():
    import base64
    b = lambda s: base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")
    html_only = {"mimeType": "text/html", "body": {"data": b("<style>p{color:red}</style><p>Hello&nbsp;<b>Ann</b></p><script>x()</script>")}}
    assert G._text(html_only) == "Hello\xa0 Ann".replace("\xa0 ", "\xa0 ") or "Hello" in G._text(html_only)
    assert "color" not in G._text(html_only) and "x()" not in G._text(html_only)
    both = {"mimeType": "multipart/alternative", "parts": [{"mimeType": "text/plain", "body": {"data": b("plain text")}}, html_only]}
    assert G._text(both) == "plain text"


@pytest.mark.parametrize("err_name", ["deleted_client", "unauthorized_client"])
def test_replaced_oauth_client_says_relink_everything_once(err_name):
    http = Http(err(401, {"error": err_name}))
    with pytest.raises(G.Fail, match="OAuth client changed"):
        G.access_token("work", env=ENV, http=http, sleep=lambda s: None)
    assert len(http.calls) == 1


# ----------------------------------------------------------------------------- every account at once

class Google:
    """Fake Gmail / Calendar per account: G.call(account, method, path, data=None, params=None)."""

    def __init__(self, mail=None, calendars=None, broken=()):
        self.mail = mail or {}                  # account -> [(id, internalDate, message_id, subject)]
        self.calendars = calendars or {}        # account -> {calendar id: [event]}
        self.broken = set(broken)
        self.modified = []

    def __call__(self, account, method, path, data=None, params=None, **kw):
        if account in self.broken:
            raise G.Fail(f"Google account '{account}' must be linked again in the Suslik app (invalid_grant)")
        mine = {m[0]: m for m in self.mail.get(account, [])}
        if path.endswith("/messages"):
            return {"messages": [{"id": i} for i in mine]}
        if "/messages/batchModify" in path:
            self.modified.append((account, data["ids"]))
            return {}
        if "/messages/" in path or "/threads/" in path:
            i = path.rsplit("/", 1)[1]
            if i not in mine:
                raise G.Fail("Gmail said HTTP 404 notFound")
            _, ts, mid, subject = mine[i]
            msg = {"id": i, "threadId": "t" + i, "internalDate": str(ts), "payload": {"headers": [
                {"name": "Subject", "value": subject}, {"name": "Message-ID", "value": mid}]}}
            return {"messages": [msg]} if "/threads/" in path else msg
        if path.endswith("/calendarList"):
            return {"items": [{"id": c, "summary": c} for c in self.calendars.get(account, {})]}
        if "/calendars/" in path:
            cal = urllib.parse.unquote(path.split("/calendars/")[1].split("/")[0])
            return {"items": self.calendars[account][cal]}
        raise AssertionError(path)


@pytest.fixture
def google(monkeypatch):
    def make(**kw):
        g = Google(**kw)
        monkeypatch.setattr(G, "call", g)
        monkeypatch.setattr(G, "linked", lambda: sorted(set(g.mail) | set(g.calendars) | g.broken))
        return g
    return make


def run(argv, capsys):
    assert G.main(argv) == 0
    out = capsys.readouterr()
    return json.loads(out.out), out.err


MAIL = {"work": [("w1", 300, "<a@x>", "both"), ("w2", 100, "<b@x>", "work only")],
        "home": [("h1", 300, "<a@x>", "both"), ("h2", 200, "<c@x>", "home only")]}


def test_without_account_search_covers_every_account_newest_first_and_once(google, capsys):
    google(mail=MAIL)
    out, _ = run(["search", "--q", "x"], capsys)
    assert [(m["subject"], m["account"]) for m in out] == [("both", "home"), ("home only", "home"), ("work only", "work")]
    assert out[0]["accounts"] == ["home", "work"]


def test_one_account_keeps_the_old_output(google, capsys):
    google(mail=MAIL)
    out, _ = run(["search", "--account", "work", "--q", "x"], capsys)
    assert [m["id"] for m in out] == ["w1", "w2"] and "account" not in out[0]


def test_a_broken_account_is_reported_and_the_others_answer(google, capsys):
    google(mail=MAIL, broken={"old"})
    out, err = run(["count", "--q", "x"], capsys)
    assert out == {"q": "x", "messages": 4, "by_account": {"home": 2, "work": 2}}
    assert "⚠️ account old" in err and "linked again" in err


def test_ids_are_found_in_whichever_account_has_them(google, capsys):
    g = google(mail=MAIL)
    out, _ = run(["get", "--id", "w2"], capsys)
    assert out["account"] == "work" and out["subject"] == "work only"
    out, _ = run(["thread", "--id", "h2"], capsys)
    assert out["account"] == "home" and out["messages"] == 1
    out, _ = run(["archive", "--ids", "w2,h2"], capsys)
    assert out["by_account"] == {"home": 1, "work": 1} and sorted(g.modified) == [("home", ["h2"]), ("work", ["w2"])]


def test_archive_by_query_dry_run_counts_every_account_and_touches_none(google, capsys):
    g = google(mail=MAIL)
    out, _ = run(["archive", "--q", "x", "--dry-run"], capsys)
    assert out["messages"] == 4 and out["dry_run"] and not g.modified


def test_account_lists_and_api_writes(google, capsys):
    google(mail=MAIL, broken={"old"})
    out, _ = run(["count", "--account", "work,home", "--q", "x"], capsys)
    assert out["by_account"] == {"home": 2, "work": 2}
    with pytest.raises(G.Fail, match="one --account"):
        G.main(["api", "--method", "POST", "--path", "/gmail/v1/users/me/labels"])


def ev(uid, start, summary, **kw):
    return {"id": uid + "-id", "iCalUID": uid, "summary": summary, "start": {"dateTime": start}, "end": {"dateTime": start}, **kw}


def test_calendar_merges_every_calendar_of_every_account_by_start_once_each(google, capsys):
    google(calendars={
        "work": {"work@x": [ev("m1", "2026-11-28T10:00:00+01:00", "standup"), ev("m2", "2026-11-28T08:00:00Z", "shared")],
                 "en.spanish#holiday@group.v.calendar.google.com": [ev("h", "2026-11-28T00:00:00Z", "holiday")]},
        "home": {"home@x": [ev("m2", "2026-11-28T08:00:00Z", "shared"), ev("c", "2026-11-28T07:00:00Z", "gone", status="cancelled"),
                            {"id": "d", "summary": "trip", "start": {"date": "2026-11-28"}, "end": {"date": "2026-11-30"}}]}})
    out, _ = run(["calendar", "--from", "2026-11-28", "--to", "2026-11-28", "--tz", "Europe/Madrid"], capsys)
    assert [(e["summary"], e["account"]) for e in out] == [("trip", "home"), ("shared", "home"), ("standup", "work")]
    assert out[1]["accounts"] == ["home", "work"] and out[0]["all_day"]
    assert out[1]["local"] == "2026-11-28 09:00" and out[2]["local"] == "2026-11-28 10:00" and "local" not in out[0]


def test_when_reads_dates_in_the_zone_and_keeps_offsets():
    now = G.dt.datetime(2026, 11, 27, tzinfo=G.dt.timezone.utc)
    assert G.when("2026-11-28", "Europe/Madrid", now) == "2026-11-28T00:00:00+01:00"
    assert G.when("2026-11-28", "Europe/Madrid", now, end=True) == "2026-11-29T00:00:00+01:00"
    assert G.when("2026-11-28T09:00:00Z", "Europe/Madrid", now) == "2026-11-28T09:00:00+00:00"
    assert G.when("", "UTC", now) == now.isoformat()
    with pytest.raises(G.Fail):
        G.when("tomorrow", "UTC", now)


@pytest.mark.parametrize("args", [["search", "a b", "--limit", "3"], ["search", "--query", "a b", "--max", "3"],
                                  ["search", "--q", "a b", "--max", "3"]])
def test_read_search_spellings(monkeypatch, args):
    seen = []
    monkeypatch.setattr(G, "chosen", lambda label: [label])
    monkeypatch.setattr(G, "search", lambda *params: seen.append(params) or [])
    assert G.main(["--account", "work", *args]) == 0
    assert seen == [(["work"], "a b", 3)]


@pytest.mark.parametrize("cmd", ["get", "thread", "api"])
def test_positional_lookup(monkeypatch, cmd):
    paths = []
    monkeypatch.setattr(G, "chosen", lambda label: [label])
    monkeypatch.setattr(G, "call", lambda account, method, path, **kw: paths.append(path) or {})
    monkeypatch.setattr(G, "_brief", lambda *args: {})
    assert G.main([cmd, "abc", "--account", "work"]) == 0
    assert paths[0].endswith("abc")


@pytest.mark.parametrize("args", [["api", "--method", "POST", "/example"], ["search", "one", "--query", "two"],
                                  ["--account", "a", "get", "--account", "b", "id"], ["thread"], ["archive", "one"]])
def test_ambiguous_or_write_arguments_stop_before_lookup(monkeypatch, args):
    monkeypatch.setattr(G, "chosen", lambda _: pytest.fail("unexpected account lookup"))
    with pytest.raises(SystemExit):
        G.main(args)
