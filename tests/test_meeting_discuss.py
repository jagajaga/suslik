# SPDX-License-Identifier: AGPL-3.0-only
"""openclaw/skills/meeting-discuss: recordings opened from the Meeting Sync app ("Discuss in Telegram").

The payload comes from Telegram's '/start <payload>' (≤ 64 of [A-Za-z0-9_-]) or a fallback
message's 'ref: discuss-<id>'; the script resolves it through the Meeting Sync API and prints
what the agent needs. The API is replaced by a fake here.
"""
import importlib.util
import io
import json
import re
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("discuss", ROOT / "openclaw/skills/meeting-discuss/discuss.py")
d = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(d)

REC = {
    "id": "20261005-152926-0d04c7ba", "title": "Budget Q4", "meeting_start": "2026-10-05T15:29:26",
    "duration_s": 1800, "place": "Cafe Example", "event": "Budget sync", "participants": ["Olive", "Speaker 2"],
    "invited": ["Zed Example"], "description": "Talked about the budget.", "key_points": ["Costs are up"],
    "decisions": ["Approve the budget"], "action_items": [{"task": "Send the sheet", "owner": "Zed", "due": "Friday"}, "Call back"],
    "transcript": "/v1/recordings/20261005-152926-0d04c7ba/detail",
}
DETAIL = {
    "id": REC["id"], "title": "Budget Q4", "meeting_start": REC["meeting_start"], "duration_s": 4000,
    "speakers": [{"speaker": 1, "label": "Olive"}, {"speaker": 2, "label": "Speaker 2"}],
    "turns": [
        {"speaker": 1, "start": 3.2, "end": 9.0, "text": "Let us look at the budget."},
        {"speaker": 2, "start": 75.0, "end": 80.0, "text": "We can ship on Friday."},
        {"speaker": 1, "start": 3700.0, "end": 3710.0, "text": "Бюджет утверждён."},
    ],
}


@pytest.mark.parametrize("text,payload", [
    ("/start rec_202610051529260d04c7ba", "rec_202610051529260d04c7ba"),
    ("/start@some_bot d_Ab3dE5gH9k", "d_Ab3dE5gH9k"),
    ("📎 Discussing:\n• 2026-10-05 · Budget\nref: discuss-Ab3dE5gH9k", "d_Ab3dE5gH9k"),
    ("please open d_Ab3dE5gH9k", "d_Ab3dE5gH9k"),
    ("rec_20261005-152926-0d04c7ba", "rec_20261005-152926-0d04c7ba"),
])
def test_payload_is_found(text, payload):
    assert d.find_payload(text) == payload


@pytest.mark.parametrize("text", [
    "/start", "/start hello", "hi there", "/start d_short", "/start d_Ab3dE5gH9k!", "/start rec_" + "a" * 61,
    "ref: discuss-short", "/start ../../etc", "/startrec_202610051529260d04c7ba", "",
])
def test_no_payload_in_other_messages(text):
    assert d.find_payload(text) is None


def test_payloads_found_fit_a_telegram_start_parameter():
    for text in ("/start rec_" + "a" * 60, "/start d_Ab3dE5gH9k"):
        p = d.find_payload(text)
        assert p and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", p)


@pytest.fixture()
def api(monkeypatch):
    calls, answers = [], {}

    def fetch(path):
        calls.append(path)
        a = answers.get(path)
        if isinstance(a, Exception):
            raise a
        if a is None:
            raise d.Failure("Meeting Sync said 404: unknown")
        return a
    def post(path, body):
        calls.append(("POST", path, body))
        a = answers.get(("POST", path))
        if isinstance(a, Exception):
            raise a
        if a is None:
            raise d.Failure("Meeting Sync said 502: Telegram did not open a thread")
        return a
    monkeypatch.setattr(d, "fetch", fetch)
    monkeypatch.setattr(d, "post", post)
    return calls, answers


def test_open_resolves_the_payload_and_lists_the_recordings(api):
    calls, answers = api
    answers["/v1/discussions/d_Ab3dE5gH9k"] = {"kind": "d", "recordings": [REC, {**REC, "id": "20261006-101010-aaaaaaaa", "title": "Retro"}],
                                               "missing": ["20261007-101010-bbbbbbbb"]}
    out = d.cmd_open("/start d_Ab3dE5gH9k")  # no topic could be opened: discussed in place
    assert calls == [("POST", "/v1/discussions/open", {"payload": "d_Ab3dE5gH9k"}), "/v1/discussions/d_Ab3dE5gH9k"]
    first, second = out.splitlines()[:2]
    assert first.startswith("(no separate thread could be opened — Meeting Sync said 502") and "discuss it here" in first
    assert second == "📎 Discussing 2 recordings:"
    assert "[1] Budget Q4 — 2026-10-05 15:29 · 30 min" in out and "[2] Retro" in out
    assert "id: 20261005-152926-0d04c7ba" in out
    assert "participants: Olive, Speaker 2" in out and "invited: Zed Example" in out
    assert "- Approve the budget" in out and "- Send the sheet (Zed, Friday)" in out and "- Call back" in out
    assert "not available: 20261007-101010-bbbbbbbb" in out
    assert "transcript <id>" in out


def test_open_reply_to_the_fallback_message(api):
    calls, answers = api
    answers["/v1/discussions/d_Ab3dE5gH9k"] = {"kind": "d", "recordings": [REC], "missing": []}
    assert "\n📎 Discussing 1 recording:" in d.cmd_open("📎 Discussing:\n• Budget Q4\nref: discuss-Ab3dE5gH9k")


def test_open_failures_are_reported_not_invented(api, capsys):
    calls, answers = api
    assert d.main(["open", "hello"]) == 1
    assert capsys.readouterr().out.startswith("⚠️ no discussion link")
    assert calls == []
    answers["/v1/discussions/d_Ab3dE5gH9k"] = d.Failure("Meeting Sync said 410: this discussion link has expired")
    assert d.main(["open", "/start", "d_Ab3dE5gH9k"]) == 1
    assert "410" in capsys.readouterr().out
    answers["/v1/discussions/d_Zz3dE5gH9k"] = {"kind": "d", "recordings": [], "missing": ["x"]}
    assert d.main(["open", "/start d_Zz3dE5gH9k"]) == 1
    assert capsys.readouterr().out.startswith("⚠️ none of these recordings")


def test_transcript_has_timestamps_and_speakers_and_filters(api, capsys):
    calls, answers = api
    answers[f"/v1/recordings/{REC['id']}/detail"] = DETAIL
    out = d.cmd_transcript(REC["id"])
    assert calls == [f"/v1/recordings/{REC['id']}/detail"]
    assert "[0:03] Olive: Let us look at the budget." in out
    assert "[1:15] Speaker 2: We can ship on Friday." in out
    assert "[1:01:40] Olive: Бюджет утверждён." in out
    assert d.cmd_transcript(REC["id"], grep=["FRIDAY"]).splitlines()[1:] == ["[1:15] Speaker 2: We can ship on Friday."]
    assert d.cmd_transcript(REC["id"], grep=["бюджет"]).count("\n") == 1
    window = d.cmd_transcript(REC["id"], start=60, end=120)
    assert "We can ship" in window and "Let us look" not in window and "утверждён" not in window
    assert "(no matching lines)" in d.cmd_transcript(REC["id"], grep=["nothing"])
    assert d.main(["transcript", REC["id"], "--from", "1:00", "--to", "2:00"]) == 0
    assert "We can ship" in capsys.readouterr().out
    assert d.main(["transcript", REC["id"], "--from", "noon"]) == 1


def test_long_transcripts_are_cut_with_a_hint(api):
    _, answers = api
    answers[f"/v1/recordings/{REC['id']}/detail"] = DETAIL
    out = d.cmd_transcript(REC["id"], max_chars=120)
    assert "more line(s) cut" in out and len(out) < 220


def test_bad_recording_ids_never_reach_the_api(api):
    calls, _ = api
    for bad in ("../voices", "x", "a/b/c/d/e/f"):
        with pytest.raises(d.Failure):
            d.cmd_transcript(bad)
    assert calls == []


def test_clock():
    assert d.clock(75.9) == "1:15" and d.clock(3700) == "1:01:40"
    assert d.parse_clock("1:15") == 75 and d.parse_clock("1:01:40") == 3700 and d.parse_clock("90") == 90


def test_fetch_sends_the_token_and_reports_http_errors(monkeypatch, tmp_path):
    token = tmp_path / "token"
    token.write_text("tok-123\n")
    monkeypatch.setenv("MEETING_SYNC_URL", "https://meetings.example.org/")
    monkeypatch.setenv("MEETING_SYNC_TOKEN_FILE", str(token))
    seen = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout):
        seen["url"], seen["auth"] = req.full_url, req.get_header("Authorization")
        if "expired" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 410, "Gone", {}, io.BytesIO(b'{"detail": "this discussion link has expired"}'))
        return Resp(json.dumps({"ok": True}).encode())
    monkeypatch.setattr(d.urllib.request, "urlopen", urlopen)
    assert d.fetch("/v1/discussions/d_Ab3dE5gH9k") == {"ok": True}
    assert seen == {"url": "https://meetings.example.org/v1/discussions/d_Ab3dE5gH9k", "auth": "Bearer tok-123"}
    with pytest.raises(d.Failure, match="410: this discussion link has expired"):
        d.fetch("/v1/discussions/expired")
    monkeypatch.setenv("MEETING_SYNC_TOKEN_FILE", str(tmp_path / "missing"))
    with pytest.raises(d.Failure, match="token missing"):
        d.fetch("/v1/x")


# --- topics: each discussion in its own Telegram thread ------------------------------------------------------------

def test_start_in_the_main_chat_opens_a_topic_and_prints_only_a_pointer(api):
    calls, answers = api
    answers[("POST", "/v1/discussions/open")] = {"thread_id": 101, "name": "📎 Budget Q4", "created": True}
    out = d.cmd_open("/start rec_202610051529260d04c7ba")  # an old app's /start: the endpoint the app uses now
    assert calls == [("POST", "/v1/discussions/open", {"payload": "rec_202610051529260d04c7ba"})]  # no summary here
    assert out.startswith("🧵 THREAD OPENED: «📎 Budget Q4» (topic 101) is open")
    assert "ONE short line" in out and "Budget sync" not in out and "Approve the budget" not in out
    answers[("POST", "/v1/discussions/open")] = {"thread_id": 101, "name": "📎 Budget Q4", "created": False, "reused": True}
    assert "(topic 101) was already open" in d.cmd_open("/start rec_202610051529260d04c7ba")


def test_start_inside_a_topic_binds_it_and_answers_there(api):
    calls, answers = api
    answers[("POST", "/v1/discussions/d_Ab3dE5gH9k/thread")] = {"thread_id": 88578, "created": False}
    answers["/v1/discussions/d_Ab3dE5gH9k"] = {"kind": "d", "recordings": [REC], "missing": []}
    out = d.cmd_open("/start d_Ab3dE5gH9k", topic="88578")
    assert calls == [("POST", "/v1/discussions/d_Ab3dE5gH9k/thread", {"thread_id": 88578}), "/v1/discussions/d_Ab3dE5gH9k"]
    assert out.splitlines()[0] == "(topic 88578 is now about these recordings — answer here)"
    assert "[1] Budget Q4" in out
    del answers[("POST", "/v1/discussions/d_Ab3dE5gH9k/thread")]  # binding failed: still answered in place
    out = d.cmd_open("/start d_Ab3dE5gH9k", topic="88578")
    assert out.startswith("(could not remember topic 88578") and "[1] Budget Q4" in out


def test_thread_loads_a_known_topic_and_shrugs_at_others(api, capsys):
    calls, answers = api
    answers["/v1/discussions/threads/101"] = {"kind": "thread", "thread_id": 101, "recordings": [REC], "missing": []}
    out = d.cmd_thread("101")
    assert calls == ["/v1/discussions/threads/101"]
    assert out.splitlines()[0] == "(topic 101 discusses these recordings)"
    assert "[1] Budget Q4" in out and "id: 20261005-152926-0d04c7ba" in out
    assert d.main(["thread", "4242"]) == 0  # fetch answers 404: an ordinary topic
    assert capsys.readouterr().out.strip() == "(topic 4242 is not a Meeting Sync discussion — answer normally)"
    answers["/v1/discussions/threads/77"] = d.Failure("Meeting Sync is unreachable: timed out")
    assert d.main(["thread", "77"]) == 1
    assert capsys.readouterr().out.startswith("⚠️ Meeting Sync is unreachable")


def test_bad_topic_ids_never_reach_the_api(api):
    calls, _ = api
    for bad in ("abc", "0", "-3", "1/../x", "12345678901"):
        with pytest.raises(d.Failure):
            d.cmd_thread(bad)
        with pytest.raises(d.Failure):
            d.cmd_open("/start d_Ab3dE5gH9k", topic=bad)
    with pytest.raises(d.Failure, match="no topic id"):
        d.cmd_thread("  ")
    assert calls == []


def test_post_sends_json_with_the_token(monkeypatch, tmp_path):
    token = tmp_path / "token"
    token.write_text("tok-123\n")
    monkeypatch.setenv("MEETING_SYNC_URL", "https://meetings.example.org")
    monkeypatch.setenv("MEETING_SYNC_TOKEN_FILE", str(token))
    seen = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout):
        seen.update(url=req.full_url, method=req.get_method(), auth=req.get_header("Authorization"),
                    type=req.get_header("Content-type"), body=json.loads(req.data) if req.data else None)
        return Resp(b'{"thread_id": 5}')
    monkeypatch.setattr(d.urllib.request, "urlopen", urlopen)
    assert d.post("/v1/discussions/d_Ab3dE5gH9k/thread", {"thread_id": 9}) == {"thread_id": 5}
    assert seen == {"url": "https://meetings.example.org/v1/discussions/d_Ab3dE5gH9k/thread", "method": "POST",
                    "auth": "Bearer tok-123", "type": "application/json", "body": {"thread_id": 9}}
    d.fetch("/v1/x")
    assert seen["method"] == "GET"


def test_context_block_for_a_discussion_topic_and_nothing_for_others(api, capsys):
    calls, answers = api
    answers["/v1/discussions/threads/101"] = {"kind": "thread", "thread_id": 101, "name": "📎 Budget Q4",
                                              "recordings": [REC], "missing": []}
    out = d.cmd_context("101")
    assert calls == ["/v1/discussions/threads/101"]
    assert out.startswith("# Meeting Sync discussion: this Telegram thread")
    assert "topic 101, «📎 Budget Q4»" in out and "do not run `discuss.py thread`" in out
    assert "[1] Budget Q4" in out and "id: 20261005-152926-0d04c7ba" in out and "- Approve the budget" in out
    assert d.main(["context", "4242"]) == 0 and capsys.readouterr().out == ""  # 404: an ordinary topic, no block
    answers["/v1/discussions/threads/77"] = d.Failure("Meeting Sync is unreachable: timed out")
    assert d.main(["context", "77"]) == 1 and capsys.readouterr().out.startswith("⚠️")
    with pytest.raises(d.Failure):
        d.cmd_context("1/../x")
