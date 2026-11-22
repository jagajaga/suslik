# SPDX-License-Identifier: AGPL-3.0-only
import hashlib
import json
import re

import pytest
from fastapi.testclient import TestClient

from app import discuss
from app.jobs import JobStore
from app.main import create_app
from app.pipeline import run_once

from helpers import TOKEN, FakeTelegram, deps, settings

AUTH = {"Authorization": f"Bearer {TOKEN}"}
TELEGRAM_PARAM = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


# --- payloads ---------------------------------------------------------------------------------------------------

def test_recording_payload_is_the_compact_job_id_and_round_trips():
    job = "20261005-152926-0d04c7ba"
    p = discuss.recording_payload(job)
    assert p == "rec_202610051529260d04c7ba"
    assert TELEGRAM_PARAM.fullmatch(p)
    assert discuss.parse_payload(p) == ("rec", job)
    assert discuss.parse_payload(f"/start {p}") == ("rec", job)
    assert discuss.parse_payload("rec_" + job) == ("rec", job)  # hyphens are allowed too


def test_any_job_id_the_store_accepts_fits_a_telegram_start_parameter():
    for job in ("20261005-152926-0d04c7ba", "abcdefgh", "a" * 60):
        p = discuss.recording_payload(job)
        assert TELEGRAM_PARAM.fullmatch(p) and len(p) <= 64
    with pytest.raises(discuss.DiscussError):
        discuss.recording_payload("a" * 61)  # rec_ + 61 = 65 > 64


@pytest.mark.parametrize("bad", ["", "start", "rec_", "rec_short", "rec_ab/cdefgh", "d_short", "d_abcdefghi!",
                                 "d_abcdefghijk", "x_abcdefghij", "rec_" + "a" * 61, "d_abc defghi",
                                 "discuss-../../etc"])
def test_bad_payloads_are_refused(bad):
    with pytest.raises(discuss.DiscussError) as e:
        discuss.parse_payload(bad)
    assert e.value.status == 400


def test_handle_payload_forms():
    assert discuss.parse_payload("d_AbCdE12345") == ("d", "AbCdE12345")
    assert discuss.parse_payload("discuss-AbCdE12345") == ("d", "AbCdE12345")
    assert discuss.parse_payload("ref: discuss-AbCdE12345") == ("d", "AbCdE12345")
    assert discuss.bot_url("my_bot", "d_AbCdE12345") == "https://t.me/my_bot?start=d_AbCdE12345"
    with pytest.raises(discuss.DiscussError):
        discuss.bot_url("my_bot", "d_a b")


# --- handles ----------------------------------------------------------------------------------------------------

def test_handles_expire_and_are_purged(tmp_path):
    ds = discuss.Discussions(tmp_path, ttl_s=100)
    rec = ds.mint(["20261005-152926-0d04c7ba", "20261006-101010-aaaaaaaa", "20261005-152926-0d04c7ba"], now=1000)
    assert rec["recording_ids"] == ["20261005-152926-0d04c7ba", "20261006-101010-aaaaaaaa"]  # deduped, ordered
    p = discuss.handle_payload(rec["id"])
    assert TELEGRAM_PARAM.fullmatch(p) and len(p) == 2 + discuss.ID_LEN
    assert ds.get(rec["id"], now=1099)["recording_ids"] == rec["recording_ids"]
    with pytest.raises(discuss.DiscussError) as e:
        ds.get(rec["id"], now=1100)
    assert e.value.status == 410
    ds.mint(["abcdefgh"], now=1200)  # minting sweeps expired handles
    assert not (tmp_path / f"{rec['id']}.json").exists()
    with pytest.raises(discuss.DiscussError) as e:
        ds.get(rec["id"], now=1200)
    assert e.value.status == 404


def test_handle_ids_are_random_and_unknown_ones_are_404(tmp_path):
    ds = discuss.Discussions(tmp_path)
    ids = {ds.mint(["abcdefgh"])["id"] for _ in range(50)}
    assert len(ids) == 50
    for bad in ("nope", "../../etc/x", "AAAAAAAAAA"):
        with pytest.raises(discuss.DiscussError) as e:
            ds.get(bad)
        assert e.value.status == 404


@pytest.mark.parametrize("ids", [None, [], "abcdefgh", [1], ["a/b/c/d/e"], ["short"],
                                 [f"2026100{i // 10}-1010{i % 10}0-aaaaaaaa" for i in range(26)]])
def test_selection_is_validated(ids):
    with pytest.raises(discuss.DiscussError) as e:
        discuss.normalize_ids(ids)
    assert e.value.status == 400


def test_twenty_five_recordings_are_allowed():
    ids = [f"20261001-10{i:02d}00-aaaaaaaa" for i in range(25)]
    assert discuss.normalize_ids(ids) == ids


# --- bot name ---------------------------------------------------------------------------------------------------

def test_bot_name_prefers_configuration_then_asks_telegram_once():
    assert discuss.BotName("@my_bot", get_me=lambda: 1 / 0).get() == "my_bot"
    calls = []

    def get_me():
        calls.append(1)
        return {"username": "asked_bot"}
    b = discuss.BotName(None, get_me)
    assert b.get(now=0) == "asked_bot" and b.get(now=1) == "asked_bot"
    assert calls == [1]


def test_bot_name_lookup_failure_is_retried_later_not_on_every_request():
    calls = []

    def get_me():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("telegram down")
        return {"username": "late_bot"}
    b = discuss.BotName(None, get_me, retry_s=600)
    assert b.get(now=0) is None and b.get(now=10) is None
    assert len(calls) == 1
    assert b.get(now=601) == "late_bot"
    assert discuss.BotName(None, None).get() is None
    assert discuss.BotName(None, lambda: {"username": "x y"}).get() is None


# --- API --------------------------------------------------------------------------------------------------------

class BotTelegram(FakeTelegram):
    def get_me(self):
        return {"username": "meeting_test_bot"}


def done_jobs(tmp_path, n=2, **kw):
    s = settings(tmp_path, **kw)
    store = JobStore(s.data_dir)
    ids = []
    for i in range(n):
        staged = tmp_path / "staged.part"
        data = bytes([i]) * 4096
        staged.write_bytes(data)
        meta, _ = store.create(sha256=hashlib.sha256(data).hexdigest(), staged_audio=staged,
                               filename=f"Voice_26100{5 + i}_152926.m4a", size=len(data), recorded_at=None)
        assert run_once(store, s, deps())
        assert store.read(meta["id"])["status"] == "done"
        ids.append(meta["id"])
    return s, store, ids


def api(s, telegram=None):
    d = deps(telegram=telegram if telegram is not None else BotTelegram())
    return TestClient(create_app(s, d, start_worker=False)), d.telegram


def test_app_config_names_the_bot(tmp_path):
    c, _ = api(settings(tmp_path))
    assert c.get("/v1/app-config").status_code == 401
    assert c.get("/v1/app-config", headers=AUTH).json() == {"telegram_bot": "meeting_test_bot"}
    c, _ = api(settings(tmp_path, telegram_bot_username="configured_bot"))
    assert c.get("/v1/app-config", headers=AUTH).json() == {"telegram_bot": "configured_bot"}
    c, _ = api(settings(tmp_path), telegram=FakeTelegram())  # cannot tell: the app disables the button
    assert c.get("/v1/app-config", headers=AUTH).json() == {"telegram_bot": None}


def test_a_selection_becomes_a_start_link_the_bot_can_resolve(tmp_path):
    s, store, ids = done_jobs(tmp_path)
    c, tg = api(s)
    assert c.post("/v1/discussions", json={"recording_ids": ids}).status_code == 401
    r = c.post("/v1/discussions", json={"recording_ids": ids}, headers=AUTH)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["start_payload"] == f"d_{body['id']}" and TELEGRAM_PARAM.fullmatch(body["start_payload"])
    assert body["bot_url"] == f"https://t.me/meeting_test_bot?start=d_{body['id']}"
    assert [x["id"] for x in body["recordings"]] == ids
    assert "message" not in body and not [x for x in tg.calls if x[0] == "message"]  # nothing sent

    got = c.get(f"/v1/discussions/{body['start_payload']}", headers=AUTH).json()
    assert got["kind"] == "d" and got["id"] == body["id"] and got["missing"] == []
    assert [x["id"] for x in got["recordings"]] == ids
    first = got["recordings"][0]
    assert first["title"] == "Бюджет на квартал" and first["decisions"] == ["Утвердить бюджет"]
    assert first["action_items"][0]["task"] == "Подготовить таблицу"
    assert first["meeting_start"].startswith("2026-10-05T15:29")
    assert first["transcript"] == f"/v1/recordings/{ids[0]}/detail"
    assert c.get(f"/v1/discussions/discuss-{body['id']}", headers=AUTH).json()["recordings"] == got["recordings"]


def test_one_recording_resolves_without_a_handle(tmp_path):
    s, store, ids = done_jobs(tmp_path, n=1)
    c, _ = api(s)
    got = c.get(f"/v1/discussions/{discuss.recording_payload(ids[0])}", headers=AUTH)
    assert got.status_code == 200
    assert got.json()["kind"] == "rec" and got.json()["recordings"][0]["id"] == ids[0]
    assert c.get("/v1/discussions/rec_202601011010100aaaaaaa", headers=AUTH).status_code == 404
    assert c.get("/v1/discussions/rec_x", headers=AUTH).status_code == 400


def test_unprocessed_or_bad_selections_are_refused(tmp_path):
    s, store, ids = done_jobs(tmp_path, n=1)
    c, _ = api(s)
    r = c.post("/v1/discussions", json={"recording_ids": [ids[0], "20260101-101010-aaaaaaaa"]}, headers=AUTH)
    assert r.status_code == 404 and "20260101-101010-aaaaaaaa" in r.json()["detail"]
    assert c.post("/v1/discussions", json={"recording_ids": []}, headers=AUTH).status_code == 400
    assert c.post("/v1/discussions", json={}, headers=AUTH).status_code == 400
    assert not list((s.data_dir / "discussions").glob("*.json"))  # nothing minted


def test_expired_handle_says_so(tmp_path):
    s, store, ids = done_jobs(tmp_path, n=1)
    c, _ = api(s)
    hid = c.post("/v1/discussions", json={"recording_ids": ids}, headers=AUTH).json()["id"]
    p = s.data_dir / "discussions" / f"{hid}.json"
    rec = json.loads(p.read_text())
    rec["expires_at"] = 1
    p.write_text(json.dumps(rec))
    r = c.get(f"/v1/discussions/d_{hid}", headers=AUTH)
    assert r.status_code == 410 and "expired" in r.json()["detail"]


def test_fallback_message_dry_run_sends_nothing_and_send_posts_it(tmp_path):
    s, store, ids = done_jobs(tmp_path)
    c, tg = api(s)
    r = c.post("/v1/discussions", json={"recording_ids": ids, "dry_run": True}, headers=AUTH).json()
    assert r["message"].startswith("📎 Discussing:")
    assert r["message"].endswith(f"ref: discuss-{r['id']}")
    assert "2026-10-05 15:29 · Бюджет на квартал" in r["message"]
    assert "sent" not in r and not [x for x in tg.calls if x[0] == "message"]
    r = c.post("/v1/discussions", json={"recording_ids": ids, "send": True}, headers=AUTH).json()
    assert r["sent"] is True
    assert [x for x in tg.calls if x[0] == "message"] == [("message", r["message"])]


# --- threads ----------------------------------------------------------------------------------------------------

class ThreadTelegram(BotTelegram):
    def __init__(self, fail_create=False, fail_send=False):
        super().__init__()
        self.fail_create, self.fail_send, self.next_id = fail_create, fail_send, 100

    def create_forum_topic(self, name):
        if self.fail_create:
            raise RuntimeError("createForumTopic: 400 Bad Request: the chat is not a forum")
        self.next_id += 1
        self.calls.append(("topic", name, self.next_id))
        return {"message_thread_id": self.next_id, "name": name}

    def send_message(self, text, thread_id=None):
        if self.fail_send:
            raise RuntimeError("sendMessage: 400 Bad Request: message thread not found")
        self.calls.append(("message", text, thread_id))
        return {"message_id": 7}

    def delete_forum_topic(self, thread_id):
        self.calls.append(("delete", thread_id))


def test_topic_names_fit_telegram_and_name_the_recordings():
    one = discuss.topic_name([{"title": "Фидбек Тома по смете"}])
    assert one == "📎 Фидбек Тома по смете"
    many = discuss.topic_name([{"title": "A"}, {"title": None}, {"title": "C"}])
    assert many == "📎 3 recordings: A, Untitled recording, C"
    for recs in ([{"title": "Ж" * 300}, {"title": "x"}], [{"title": "Ж" * 300}]):
        long = discuss.topic_name(recs)
        assert len(long) == discuss.TOPIC_NAME_MAX and long.endswith("…")


def test_start_opens_a_named_topic_with_the_context_and_remembers_it(tmp_path):
    s, store, ids = done_jobs(tmp_path, n=1)
    c, tg = api(s, telegram=ThreadTelegram())
    payload = discuss.recording_payload(ids[0])
    assert c.post(f"/v1/discussions/{payload}/thread").status_code == 401
    r = c.post(f"/v1/discussions/{payload}/thread", headers=AUTH)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] is True and body["thread_id"] == 101 and body["name"] == "📎 Бюджет на квартал"
    assert tg.calls[-2] == ("topic", "📎 Бюджет на квартал", 101)
    kind, text, thread = tg.calls[-1]
    assert kind == "message" and thread == 101
    assert text.startswith("📎 2026-10-05 15:29 · Бюджет на квартал")
    assert text.endswith(f"ref: discuss-{body['handle']}")
    # the ref resolves to the same recording, and so does the topic itself
    assert c.get(f"/v1/discussions/discuss-{body['handle']}", headers=AUTH).json()["recordings"][0]["id"] == ids[0]
    got = c.get("/v1/discussions/threads/101", headers=AUTH)
    assert got.status_code == 200
    assert got.json()["kind"] == "thread" and [x["id"] for x in got.json()["recordings"]] == ids
    assert got.json()["name"] == "📎 Бюджет на квартал"


def test_a_repeated_start_reuses_the_topic_and_another_selection_gets_its_own(tmp_path):
    s, store, ids = done_jobs(tmp_path)
    c, tg = api(s, telegram=ThreadTelegram())
    first = c.post(f"/v1/discussions/{discuss.recording_payload(ids[0])}/thread", headers=AUTH).json()
    again = c.post(f"/v1/discussions/{discuss.recording_payload(ids[0])}/thread", headers=AUTH).json()
    assert again == {"thread_id": first["thread_id"], "name": first["name"], "created": False, "reused": True}
    assert len([x for x in tg.calls if x[0] == "topic"]) == 1
    hid = c.post("/v1/discussions", json={"recording_ids": ids}, headers=AUTH).json()["id"]
    both = c.post(f"/v1/discussions/d_{hid}/thread", headers=AUTH).json()
    assert both["created"] is True and both["thread_id"] != first["thread_id"]
    assert both["name"].startswith("📎 2 recordings: ") and both["handle"] == hid
    assert tg.calls[-1][1].startswith("📎 Discussing 2 recordings:") and tg.calls[-1][1].endswith(f"ref: discuss-{hid}")
    # an old topic is not reused
    p = s.data_dir / "discussion_threads" / f"{first['thread_id']}.json"
    rec = json.loads(p.read_text())
    rec["created_at"] -= discuss.REUSE_S + 1
    p.write_text(json.dumps(rec))
    later = c.post(f"/v1/discussions/{discuss.recording_payload(ids[0])}/thread", headers=AUTH).json()
    assert later["created"] is True and later["thread_id"] not in (first["thread_id"], both["thread_id"])


def test_dry_run_and_binding_a_topic_send_nothing(tmp_path):
    s, store, ids = done_jobs(tmp_path, n=1)
    c, tg = api(s, telegram=ThreadTelegram())
    payload = discuss.recording_payload(ids[0])
    r = c.post(f"/v1/discussions/{payload}/thread", json={"dry_run": True}, headers=AUTH).json()
    assert r["dry_run"] is True and r["name"] == "📎 Бюджет на квартал" and "ref: discuss-" in r["message"]
    assert tg.calls == [] or all(x[0] not in ("topic", "message") for x in tg.calls)
    assert not (s.data_dir / "discussion_threads").exists()
    r = c.post(f"/v1/discussions/{payload}/thread", json={"thread_id": 88578}, headers=AUTH).json()
    assert r == {"thread_id": 88578, "name": "📎 Бюджет на квартал", "created": False}
    assert all(x[0] not in ("topic", "message") for x in tg.calls)
    assert c.get("/v1/discussions/threads/88578", headers=AUTH).json()["recordings"][0]["id"] == ids[0]
    fresh = c.post(f"/v1/discussions/{payload}/thread", headers=AUTH).json()  # a topic bound in place is not reused
    assert fresh["created"] is True and fresh["thread_id"] != 88578
    for bad in (0, 1, -5, "x", True, 2**31):
        assert c.post(f"/v1/discussions/{payload}/thread", json={"thread_id": bad}, headers=AUTH).status_code == 400


def test_unknown_threads_and_telegram_failures(tmp_path):
    s, store, ids = done_jobs(tmp_path, n=1)
    payload = discuss.recording_payload(ids[0])
    c, tg = api(s, telegram=ThreadTelegram())
    assert c.get("/v1/discussions/threads/4242", headers=AUTH).status_code == 404
    assert c.get("/v1/discussions/threads/abc", headers=AUTH).status_code == 400
    assert c.post("/v1/discussions/rec_202601011010100aaaaaaa/thread", headers=AUTH).status_code == 404
    c, tg = api(s, telegram=ThreadTelegram(fail_create=True))
    r = c.post(f"/v1/discussions/{payload}/thread", headers=AUTH)
    assert r.status_code == 502 and "not a forum" in r.json()["detail"]
    c, tg = api(s, telegram=ThreadTelegram(fail_send=True))
    r = c.post(f"/v1/discussions/{payload}/thread", headers=AUTH)
    assert r.status_code == 502 and ("delete", 101) in tg.calls  # no empty topic left behind
    assert not list((s.data_dir / "discussion_threads").glob("*.json"))
    c, _ = api(s, telegram=BotTelegram())  # a client without topics
    assert c.post(f"/v1/discussions/{payload}/thread", headers=AUTH).status_code == 503


# --- the app opens the topic first ------------------------------------------------------------------------------

def _left_behind(s):
    return (sorted(p.name for p in (s.data_dir / "discussion_threads").glob("*.json")),
            sorted(p.name for p in (s.data_dir / "discussions").glob("*.json")))


def test_open_creates_the_topic_then_points_at_the_bare_bot_chat(tmp_path):
    s, store, ids = done_jobs(tmp_path)
    c, tg = api(s, telegram=ThreadTelegram())
    assert c.post("/v1/discussions/open", json={"recording_ids": ids[:1]}).status_code == 401
    r = c.post("/v1/discussions/open", json={"recording_ids": ids[:1]}, headers=AUTH)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] is True and body["thread_id"] == 101 and body["name"] == "📎 Бюджет на квартал"
    assert body["bot_url"] == "https://t.me/meeting_test_bot" and body["bot"] == "meeting_test_bot"
    assert tg.calls[-2] == ("topic", "📎 Бюджет на квартал", 101)
    kind, text, thread = tg.calls[-1]
    assert kind == "message" and thread == 101 and text.endswith(f"ref: discuss-{body['handle']}")
    got = c.get("/v1/discussions/threads/101", headers=AUTH).json()  # what the bot asks in that topic
    assert [x["id"] for x in got["recordings"]] == ids[:1] and got["id"] == body["handle"]

    again = c.post("/v1/discussions/open", json={"recording_ids": ids[:1]}, headers=AUTH).json()
    assert again["thread_id"] == 101 and again["reused"] is True and again["bot_url"] == body["bot_url"]
    old_start = c.post("/v1/discussions/open", json={"payload": discuss.recording_payload(ids[0])}, headers=AUTH)
    assert old_start.json()["thread_id"] == 101  # an old app's /start lands in the same topic
    assert len([x for x in tg.calls if x[0] == "topic"]) == 1

    both = c.post("/v1/discussions/open", json={"recording_ids": ids}, headers=AUTH).json()
    assert both["created"] is True and both["thread_id"] == 102 and both["name"].startswith("📎 2 recordings: ")
    hid = c.post("/v1/discussions", json={"recording_ids": ids}, headers=AUTH).json()["id"]
    assert c.post("/v1/discussions/open", json={"payload": f"d_{hid}"}, headers=AUTH).json()["thread_id"] == 102


def test_open_failures_leave_no_topic_binding_or_handle(tmp_path):
    s, store, ids = done_jobs(tmp_path, n=1)
    c, tg = api(s, telegram=ThreadTelegram(fail_create=True))
    r = c.post("/v1/discussions/open", json={"recording_ids": ids}, headers=AUTH)
    assert r.status_code == 502 and "not a forum" in r.json()["detail"]
    assert _left_behind(s) == ([], [])
    c, tg = api(s, telegram=ThreadTelegram(fail_send=True))
    r = c.post("/v1/discussions/open", json={"recording_ids": ids}, headers=AUTH)
    assert r.status_code == 502 and ("delete", 101) in tg.calls
    assert _left_behind(s) == ([], [])
    c, tg = api(s, telegram=ThreadTelegram())
    for bad, status in (({"recording_ids": []}, 400), ({}, 400), ({"payload": "nope"}, 400),
                        ({"payload": "d_AAAAAAAAAA"}, 404),
                        ({"recording_ids": [ids[0], "20260101-101010-aaaaaaaa"]}, 404)):
        assert c.post("/v1/discussions/open", json=bad, headers=AUTH).status_code == status, bad
    assert not [x for x in tg.calls if x[0] in ("topic", "message")] and _left_behind(s) == ([], [])
    c, _ = api(s, telegram=BotTelegram())  # a client without topics
    assert c.post("/v1/discussions/open", json={"recording_ids": ids}, headers=AUTH).status_code == 503
    assert _left_behind(s) == ([], [])
