# SPDX-License-Identifier: AGPL-3.0-only
"""The bot's Gmail tool: tokens are handled inside the script, retried, cached; no send/delete."""
import io
import json
import urllib.error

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
