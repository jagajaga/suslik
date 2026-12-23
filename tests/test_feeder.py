# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for the graphiti-feeder (Phase 4b) — markdown source + real dates.

Source of truth is the vault markdown (sender NAMES per message). A FakeSink
records add() calls (incl. reference_time) instead of writing to Graphiti.
Asserts: markdown parsing (multiline, media-skip, newest->chronological, group
names), selection, date-range + watermark (incremental), per-day episodes with
reference_time = real message date, and the no-ingest-without-selection safety.
"""

from datetime import datetime, timezone

import pytest

import json

import feeder

PRIVATE_MD = """---
tags: [telegram]
aliases: ["Max Teaspoon"]
chat_id: 100000317
---

# Max Teaspoon

> Telegram · private · 5 messages · newest first

**2026-05-26 16:06 · Alex Example**
Да это сильно...

**2026-05-26 15:59 · Alex Example**
🎤 Voice message · 0:18
<audio controls preload="none" src="https://x/y.oga"></audio>

**2026-05-26 15:53 · Max Teaspoon**
multi line one
multi line two

**2026-05-25 10:00 · Max Teaspoon**
Привет, как ты
"""

GROUP_MD = """---
tags: [telegram]
aliases: ["Kite Club"]
chat_id: 100000727
---

# Kite Club

> Telegram · group · 2 messages · newest first

**2026-05-25 16:03 · Alex Example**
@sample_handle придешь на звонок?)

**2026-05-25 12:50 · Артем Сосед**
Давайте после общего останемся
"""


def _chat(root, dirname, content):
    d = root / dirname
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{dirname}.md").write_text(content, encoding="utf-8")
    return d


class FakeSink:
    def __init__(self):
        self.calls = []
        self.closed = False
    def add(self, name, body, source_description, reference_time, group_id):
        self.calls.append({"name": name, "body": body, "ref": reference_time, "group_id": group_id})
    def close(self):
        self.closed = True


# --------------------------- parsing ---------------------------

def test_parse_messages_chronological_skips_media_joins_multiline():
    msgs = feeder.parse_messages(PRIVATE_MD)
    # voice-only message dropped -> 3 messages, oldest first
    assert [m.text for m in msgs][0] == "Привет, как ты"
    assert msgs[-1].text == "Да это сильно..."
    multiline = [m for m in msgs if "multi line" in m.text][0]
    assert multiline.text == "multi line one multi line two"
    assert multiline.sender == "Max Teaspoon"
    assert all(m.dt.tzinfo is not None for m in msgs)


def test_clean_text_strips_html_and_media_markers():
    assert feeder.clean_text('🎤 Voice message · 0:18\n<audio src="x"></audio>') == ""
    assert feeder.clean_text("📍 Location _(missing)_") == ""
    assert feeder.clean_text("📍 Кинотеатр Москва") == "Кинотеатр Москва"
    assert feeder.clean_text("hello <b>there</b>") == "hello there"


def test_clean_text_knows_media_lines_by_shape_not_label():
    # embeds and links into the media store, whatever their label says
    assert feeder.clean_text("![🖼 Photo](https://h/secure/media/m/Telegram/media/c/photos/1.jpg)") == ""
    assert feeder.clean_text("[🩷 Sticker](../media/c/stickers/2.webp)\nnice") == "nice"
    assert feeder.clean_text("[📎 plan.pdf](https://h/Telegram/media/c/files/plan.pdf)") == ""
    # the label above any player, and any label marked missing
    assert feeder.clean_text('⭕ Video message · 0:15\n<video src="x"></video>') == ""
    assert feeder.clean_text("🎵 Audio _(missing)_\n\ncaption") == "caption"
    # a link to anything else is message text; so is a line that merely starts like a label
    assert feeder.clean_text("[docs](https://example.org/page)") == "[docs](https://example.org/page)"
    assert feeder.clean_text("GIF party tonight?") == "GIF party tonight?"


def test_parse_chat_md_metadata(tmp_path):
    d = _chat(tmp_path, "Kite_Club", GROUP_MD)
    doc = feeder.parse_chat_md(d / "Kite_Club.md")
    assert doc.name == "Kite Club"
    assert doc.chat_id == 100000727
    assert doc.kind == "group"
    # group keeps real member names (not Out / FromID numbers)
    assert {m.sender for m in doc.messages} == {"Alex Example", "Артем Сосед"}


# --------------------------- selection ---------------------------

def test_select_by_dir_name_and_all(tmp_path):
    _chat(tmp_path, "Max_Teaspoon", PRIVATE_MD)
    _chat(tmp_path, "Kite_Club", GROUP_MD)
    sel = feeder.select_chats(str(tmp_path), ["Max_Teaspoon"])
    assert [c.dir_name for c in sel] == ["Max_Teaspoon"]
    assert {c.dir_name for c in feeder.select_chats(str(tmp_path), [], all_=True)} == {"Max_Teaspoon", "Kite_Club"}


def test_select_unknown_raises(tmp_path):
    _chat(tmp_path, "Max_Teaspoon", PRIVATE_MD)
    with pytest.raises(feeder.FeederError):
        feeder.select_chats(str(tmp_path), ["Nope"])


# --------------------------- episodes (reference_time, batching, filters) ---------------------------

def test_build_episodes_per_day_with_reference_time():
    msgs = feeder.parse_messages(PRIVATE_MD)
    eps = feeder.build_episodes("Max Teaspoon", msgs)
    assert len(eps) == 2                       # 2026-05-25 and 2026-05-26
    assert "2026-05-25" in eps[0].name and "2026-05-26" in eps[1].name
    # reference_time is the real last-message datetime of that day
    assert eps[1].reference_time == datetime(2026, 5, 26, 16, 6, tzinfo=timezone.utc)
    assert "Alex Example:" in eps[1].body and "[2026-05-26 16:06]" in eps[1].body


def test_build_episodes_since_until_and_watermark():
    msgs = feeder.parse_messages(PRIVATE_MD)
    only26 = feeder.build_episodes("Alex", msgs, since=datetime(2026, 5, 26, tzinfo=timezone.utc))
    assert [e.name.endswith("2026-05-26") for e in only26] == [True]
    wm = int(datetime(2026, 5, 25, 23, 59, tzinfo=timezone.utc).timestamp())
    after = feeder.build_episodes("Alex", msgs, after_ts=wm)
    assert len(after) == 1 and after[0].name.endswith("2026-05-26")


# --------------------------- main (safety, dry-run, incremental, --all) ---------------------------

def _env(tmp_path):
    return {"TELEGRAM_DIR": str(tmp_path / "tg"), "STATE_FILE": str(tmp_path / "state.json")}


def test_main_requires_selection(tmp_path, capsys):
    _chat(tmp_path / "tg", "Max_Teaspoon", PRIVATE_MD)
    rc = feeder.main([], env=_env(tmp_path), sink=FakeSink())
    assert rc != 0
    assert "chats" in capsys.readouterr().err.lower() or "all" in capsys.readouterr().err.lower()


def test_main_dry_run_sends_nothing(tmp_path, capsys):
    _chat(tmp_path / "tg", "Max_Teaspoon", PRIVATE_MD)
    fs = FakeSink()
    rc = feeder.main(["--chats", "Max_Teaspoon", "--dry-run"], env=_env(tmp_path), sink=fs)
    assert rc == 0 and fs.calls == []
    assert "Max_Teaspoon" in capsys.readouterr().out


def test_main_dry_run_says_what_is_in_the_graph_already(tmp_path, capsys):
    _chat(tmp_path / "tg", "Max_Teaspoon", PRIVATE_MD)
    feeder.main(["--chats", "Max_Teaspoon", "--dry-run"], env=_env(tmp_path), sink=FakeSink())
    assert "already: 0 episode(s) in the graph" in capsys.readouterr().out
    feeder.main(["--chats", "Max_Teaspoon", "--max-episodes", "1"], env=_env(tmp_path), sink=FakeSink())
    capsys.readouterr()
    feeder.main(["--chats", "Max_Teaspoon", "--dry-run"], env=_env(tmp_path), sink=FakeSink())
    out = capsys.readouterr().out
    assert "already: 1 episode(s) in the graph" in out and "done: 1 episode(s) (dry-run)" in out


def test_main_ingests_with_real_dates_then_incremental(tmp_path):
    _chat(tmp_path / "tg", "Max_Teaspoon", PRIVATE_MD)
    fs = FakeSink()
    rc = feeder.main(["--chats", "Max_Teaspoon"], env=_env(tmp_path), sink=fs)
    assert rc == 0
    assert len(fs.calls) == 2                                   # two days
    assert all(isinstance(c["ref"], datetime) for c in fs.calls)
    assert fs.calls[1]["ref"] == datetime(2026, 5, 26, 16, 6, tzinfo=timezone.utc)
    fs2 = FakeSink()
    rc2 = feeder.main(["--chats", "Max_Teaspoon"], env=_env(tmp_path), sink=fs2)
    assert rc2 == 0 and fs2.calls == []                         # watermark -> nothing new


def test_main_all_ingests_every_chat(tmp_path):
    _chat(tmp_path / "tg", "Max_Teaspoon", PRIVATE_MD)
    _chat(tmp_path / "tg", "Kite_Club", GROUP_MD)
    fs = FakeSink()
    rc = feeder.main(["--all"], env=_env(tmp_path), sink=fs)
    assert rc == 0
    names = " ".join(c["name"] for c in fs.calls)
    assert "Max Teaspoon" in names and "Kite Club" in names


def test_parse_chat_merges_all_md_files(tmp_path):
    # chat dirs hold per-year files (and -Restored old history); all must merge
    d = tmp_path / "Paper Boats"
    d.mkdir()
    hdr = '---\naliases: ["Paper Boats"]\nchat_id: 100000461\n---\n# Paper Boats\n> Telegram · private · 1 messages · newest first\n\n'
    (d / "Paper Boats (2022).md").write_text(hdr + "**2022-06-03 12:00 · Alex Example**\ngot a cat\n", encoding="utf-8")
    (d / "Paper Boats (2026).md").write_text(hdr + "**2026-05-26 12:00 · Alex Example**\nrecent\n", encoding="utf-8")
    ref = feeder.ChatRef(dir_name="Paper Boats", paths=sorted(str(p) for p in d.glob("*.md")))
    doc = feeder.parse_chat(ref)
    assert doc.chat_id == 100000461
    assert [m.dt.year for m in doc.messages] == [2022, 2026]   # merged + chronological
    assert "got a cat" in doc.messages[0].text                 # old still-relevant fact captured


def test_build_episodes_chunks_a_busy_day():
    from datetime import timedelta
    base = datetime(2026, 5, 26, 10, 0, tzinfo=timezone.utc)
    msgs = [feeder.Message(dt=base + timedelta(minutes=i), sender="X", text=f"m{i}") for i in range(5)]
    eps = feeder.build_episodes("Chat", msgs, max_msgs=2)
    assert len(eps) == 3                                       # 5 msgs / 2 -> 3 chunks
    assert "(1/3)" in eps[0].name and "(3/3)" in eps[-1].name
    assert eps[-1].reference_time == base + timedelta(minutes=4)


def test_main_skips_failed_episode_and_continues(tmp_path, capsys):
    # Alex has 2 day-episodes; sink fails on the first, must still ingest the second.
    _chat(tmp_path / "tg", "Max_Teaspoon", PRIVATE_MD)

    class FlakySink:
        def __init__(self):
            self.ok = []
            self.n = 0
        def add(self, name, body, source_description, reference_time, group_id):
            self.n += 1
            if self.n == 1:
                raise TimeoutError("hung")
            self.ok.append(name)
        def close(self):
            pass

    fs = FlakySink()
    rc = feeder.main(["--chats", "Max_Teaspoon"], env=_env(tmp_path), sink=fs)
    err = capsys.readouterr().err
    assert rc == 0                       # one bad episode does NOT abort the run
    assert len(fs.ok) == 1               # the second episode still ingested
    assert "skipped" in err.lower()


def test_main_max_episodes_caps(tmp_path):
    _chat(tmp_path / "tg", "Max_Teaspoon", PRIVATE_MD)
    fs = FakeSink()
    rc = feeder.main(["--chats", "Max_Teaspoon", "--max-episodes", "1"], env=_env(tmp_path), sink=fs)
    assert rc == 0 and len(fs.calls) == 1


def test_main_persists_watermark_before_attempting_episode(tmp_path):
    # Optimistic watermark (the core resumability fix): the per-episode watermark is persisted
    # BEFORE the episode is attempted. So even a hard hang that the SIGALRM backstop can't catch
    # (process killed by the supervisor, no post-attempt save) still SKIPS that episode on resume
    # instead of re-attempting it forever. We probe the state file from inside the sink.
    import json as _json
    from pathlib import Path as _Path
    _chat(tmp_path / "tg", "Max_Teaspoon", PRIVATE_MD)
    env = _env(tmp_path)
    state_path = _Path(env["STATE_FILE"])

    class WatermarkProbeSink:
        def __init__(self):
            self.saw = []  # (this episode's ref_ts, max watermark already persisted at attempt time)
        def add(self, name, body, source_description, reference_time, group_id):
            ref_ts = int(reference_time.timestamp())
            persisted = _json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
            wm = max(persisted.values()) if persisted else -1
            self.saw.append((ref_ts, wm))
        def close(self):
            pass

    fs = WatermarkProbeSink()
    rc = feeder.main(["--chats", "Max_Teaspoon"], env=env, sink=fs)
    assert rc == 0
    assert fs.saw, "expected at least one episode attempt"
    # At attempt time, the persisted watermark already covers this episode (>=, not <).
    assert all(wm >= ref_ts for ref_ts, wm in fs.saw), fs.saw


def test_main_circuit_breaks_on_sustained_failures_without_data_loss(tmp_path, capsys):
    # OpenAI/graph outage safety: sustained transient (non-timeout) failures must ABORT loudly
    # (rc=3) instead of silently skip-marching the whole corpus, AND the watermark must be
    # preserved (rolled back) so a later working run retries the deferred episodes — no data loss.
    _chat(tmp_path / "tg", "Max_Teaspoon", PRIVATE_MD)
    env = _env(tmp_path)
    env["FEEDER_ABORT_AFTER_FAILS"] = "1"  # abort on the first transient failure (no backoff sleeps -> fast)

    class OutageSink:
        def __init__(self):
            self.calls = 0
        def add(self, *a, **k):
            self.calls += 1
            raise RuntimeError("openai 429 / no credit")
        def close(self):
            pass

    rc = feeder.main(["--chats", "Max_Teaspoon"], env=env, sink=OutageSink())
    assert rc == 3
    assert "abort" in capsys.readouterr().err.lower()

    # Watermark was rolled back, not advanced past the failures: a fresh working run re-attempts them.
    fs = FakeSink()
    rc2 = feeder.main(["--chats", "Max_Teaspoon"], env=env, sink=fs)
    assert rc2 == 0 and len(fs.calls) >= 1, "deferred episodes must NOT be lost after an outage abort"


def test_main_timeout_is_skipped_not_treated_as_outage(tmp_path, capsys):
    # A per-episode timeout is a BAD episode -> skipped permanently and does NOT count toward the
    # outage circuit breaker (so a few slow episodes never trip an abort).
    _chat(tmp_path / "tg", "Max_Teaspoon", PRIVATE_MD)
    env = _env(tmp_path)
    env["FEEDER_ABORT_AFTER_FAILS"] = "1"  # would trip immediately IF timeouts counted

    class AllTimeoutSink:
        def add(self, *a, **k):
            raise TimeoutError("episode wedged")
        def close(self):
            pass

    rc = feeder.main(["--chats", "Max_Teaspoon"], env=env, sink=AllTimeoutSink())
    assert rc == 0  # timeouts skip-and-continue; they never abort
    assert "skipped(timeout)" in capsys.readouterr().err


# --------------------------- day-key watermark (mode="daykey") ---------------------------

def test_build_episodes_ingested_days_picks_up_new_old_dates():
    msgs = [
        feeder.Message(dt=datetime(2020, 6, 1, 12, 0, tzinfo=timezone.utc), sender="A", text="recent"),
        feeder.Message(dt=datetime(2018, 1, 1, 9, 0, tzinfo=timezone.utc), sender="A", text="old"),
    ]
    assert {e.day for e in feeder.build_episodes("C", msgs, ingested_days=set())} == {"2018-01-01", "2020-06-01"}
    # 2020 already ingested -> the OLD 2018 day STILL comes through (the whole point of day-key mode)
    assert {e.day for e in feeder.build_episodes("C", msgs, ingested_days={"2020-06-01"})} == {"2018-01-01"}
    # both ingested -> nothing
    assert feeder.build_episodes("C", msgs, ingested_days={"2018-01-01", "2020-06-01"}) == []


def test_main_daykey_mode_picks_up_a_newly_uploaded_old_file(tmp_path):
    folder = _chat(tmp_path / "tg", "Max_Teaspoon", PRIVATE_MD)
    env = _env(tmp_path); env["FEEDER_WATERMARK_MODE"] = "daykey"

    fs = FakeSink()
    assert feeder.main(["--chats", "Max_Teaspoon"], env=env, sink=fs) == 0
    assert len(fs.calls) == 2                      # the two present days (2026-05-25, 2026-05-26)

    fs2 = FakeSink()                               # re-run: nothing new
    assert feeder.main(["--chats", "Max_Teaspoon"], env=env, sink=fs2) == 0 and fs2.calls == []

    # simulate uploading an OLD (2018) file into the SAME folder — the max-ts watermark would skip it
    (folder / "Max_Teaspoon-Restored (2018).md").write_text(
        "**2018-03-15 08:00 · Max Teaspoon**\nстарое сообщение\n", encoding="utf-8")
    fs3 = FakeSink()
    assert feeder.main(["--chats", "Max_Teaspoon"], env=env, sink=fs3) == 0
    # exactly the new old day is ingested (assert on the day, not the display name)
    assert len(fs3.calls) == 1 and fs3.calls[0]["name"].endswith("2018-03-15")


def test_migrate_daykey_seeds_from_graph_then_only_new_dates_ingest(tmp_path, monkeypatch):
    # Graph-based migration: seed the day-set from what's ACTUALLY in the graph. Here the graph already
    # holds both present days, so a daykey run ingests nothing — until a brand-new day appears.
    folder = _chat(tmp_path / "tg", "Max_Teaspoon", PRIVATE_MD)
    env = _env(tmp_path); env["FEEDER_WATERMARK_MODE"] = "daykey"
    monkeypatch.setattr(feeder, "graph_ingested_days",
                        lambda *a, **k: {"Max Teaspoon": {"2026-05-25", "2026-05-26"}})

    assert feeder.main(["--migrate-daykey"], env=env, sink=FakeSink()) == 0
    fs = FakeSink()
    assert feeder.main(["--chats", "Max_Teaspoon"], env=env, sink=fs) == 0 and fs.calls == []
    (folder / "old.md").write_text("**2017-12-31 23:00 · Max Teaspoon**\nNYE\n", encoding="utf-8")
    fs2 = FakeSink()
    assert feeder.main(["--chats", "Max_Teaspoon"], env=env, sink=fs2) == 0
    assert [c["name"] for c in fs2.calls] == ["Telegram · Max Teaspoon · 2017-12-31"]


def test_parse_episode_name():
    assert feeder.parse_episode_name("Telegram · Донат · 2022-10-06") == ("Донат", "2022-10-06")
    assert feeder.parse_episode_name("Telegram · Ну и дела · 2024-02-16 (2/3)") == ("Ну и дела", "2024-02-16")
    assert feeder.parse_episode_name("Telegram · 04.05 · 2025-07-03") == ("04.05", "2025-07-03")
    assert feeder.parse_episode_name("not an episode") is None


def test_migrate_daykey_from_graph_leaves_uningested_days_for_pickup(tmp_path, monkeypatch):
    # THE fix for "uploaded mid-backfill": a chat present in the vault but only PARTIALLY in the graph
    # seeds to only the graph-known days, so the still-missing day(s) get ingested next run — the
    # opposite of a vault-based seed (which would mark everything done and lose the new content).
    _chat(tmp_path / "tg", "Max_Teaspoon", PRIVATE_MD)   # vault has 2026-05-25 AND 2026-05-26
    env = _env(tmp_path)
    monkeypatch.setattr(feeder, "graph_ingested_days", lambda *a, **k: {"Max Teaspoon": {"2026-05-25"}})

    assert feeder.main(["--migrate-daykey"], env=env, sink=FakeSink()) == 0
    state = feeder.load_state(env["STATE_FILE"])
    assert state["100000317"]["days"] == ["2026-05-25"]   # only the graph-known day marked done

    env["FEEDER_WATERMARK_MODE"] = "daykey"
    fs = FakeSink()
    assert feeder.main(["--chats", "Max_Teaspoon"], env=env, sink=fs) == 0
    assert [c["name"] for c in fs.calls] == ["Telegram · Max Teaspoon · 2026-05-26"]  # the missing day ingests


def test_migrate_daykey_grounded_seeds_from_per_chat_namespace(tmp_path, monkeypatch):
    # F-016: in grounded mode each chat's days live in its OWN tg_<id> namespace; migration must seed
    # from there, not a single group_id (which finds nothing -> daykey mode re-ingests everything).
    _chat(tmp_path / "tg", "Max_Teaspoon", PRIVATE_MD)
    env = _env(tmp_path)
    monkeypatch.setattr(feeder, "load_roster", lambda e: {"999": {"canonical": "Max Teaspoon", "aliases": []}})
    monkeypatch.setattr(feeder, "ground_chat", lambda doc, roster: ("tg_999", "", doc.messages, "1:1"))
    monkeypatch.setattr(feeder, "graph_days_by_namespace",
                        lambda *a, **k: {"tg_999": {"2026-05-25", "2026-05-26"}})
    # legacy single-group query must NOT be what migration uses when grounded:
    monkeypatch.setattr(feeder, "graph_ingested_days", lambda *a, **k: {})

    assert feeder.main(["--migrate-daykey"], env=env, sink=FakeSink()) == 0
    state = feeder.load_state(env["STATE_FILE"])
    assert state["100000317"]["days"] == ["2026-05-25", "2026-05-26"]  # seeded from tg_999, not empty
    env["FEEDER_WATERMARK_MODE"] = "daykey"
    fs = FakeSink()
    assert feeder.main(["--chats", "Max_Teaspoon"], env=env, sink=fs) == 0 and fs.calls == []  # nothing re-ingested


# --------------------------- swappable LLM provider (A/B) ---------------------------

def test_gateway_respects_selected_subscription_between_days(tmp_path):
    import time
    env = {"FEEDER_LLM_PROVIDER": "gateway", "OPENCLAW_DB": str(tmp_path / "openclaw.sqlite"),
           "SUBSCRIPTION_CAP_STATE": str(tmp_path / "state.json")}
    route = tmp_path / "selected-ai" / "selected-ai.json"
    route.parent.mkdir()
    route.write_text(json.dumps({"mode": "codex"}))
    full = json.dumps({"share": 0.95, "window": time.time() + 10000})
    (tmp_path / "state.json").write_text(full)
    assert feeder.subscription_paused(env) is None
    (tmp_path / "codex.json").write_text(full)
    assert "paused by the subscription cap" in feeder.subscription_paused(env)
    assert (tmp_path / "state.json").read_text() == full
    sink = feeder._make_sink(env)
    sink._g = object()  # a pass with an open connection
    sink._ensure()
    assert sink.paused()
    route.write_text(json.dumps({"mode": "openai-key"}))
    sink._ensure()
    assert sink.paused() is None
    assert (tmp_path / "codex.json").read_text() == full


def test_gateway_slow_episode_stays_eligible_for_retry(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    env = {"FEEDER_LLM_PROVIDER": "gateway", "FEEDER_LLM_MODEL": "gpt-6.3-astra",
           "OPENCLAW_DB": str(tmp_path / "openclaw.sqlite"), "SUBSCRIPTION_CAP_STATE": str(tmp_path / "state.json")}
    route = tmp_path / "selected-ai" / "selected-ai.json"
    route.parent.mkdir()
    route.write_text(json.dumps({"mode": "codex"}))
    sink = feeder._make_sink(env)
    assert sink._timeout > 205
    assert sink._hard <= 600
    assert feeder._make_sink({**env, "FEEDER_EPISODE_TIMEOUT": "77"})._timeout == 77
    sink._g = SimpleNamespace(add_episode=AsyncMock(side_effect=TimeoutError()))
    sink._episode_type = SimpleNamespace(message="message")
    sink._loop = asyncio.new_event_loop()
    ep = feeder.Episode("test", "body", "chat", datetime.now(timezone.utc), 0)
    try:
        assert feeder._attempt_episode(sink, ep, "main", (TimeoutError,)) == "transient"
        sink._g.add_episode.assert_awaited_once()
    finally:
        sink._loop.close()


def test_make_sink_selects_llm_provider():
    # anthropic provider is wired from env (used by the A/B); openai stays the default.
    s = feeder._make_sink({"OPENAI_API_KEY": "ok", "ANTHROPIC_API_KEY": "ak",
                           "FEEDER_LLM_PROVIDER": "anthropic", "FEEDER_LLM_MODEL": "claude-opus-4-8"})
    assert s._cfg["llm_provider"] == "anthropic"
    assert s._cfg["llm_model"] == "claude-opus-4-8"
    assert s._cfg["anthropic_api_key"] == "ak"
    assert feeder._make_sink({"OPENAI_API_KEY": "ok"})._cfg["llm_provider"] == "openai"  # default


def test_make_sink_openai_compatible_base_url():
    # DeepSeek (or any OpenAI-compatible endpoint): LLM uses base_url + DEEPSEEK_API_KEY, embeddings
    # keep using the real OpenAI key. Falls back DEEPSEEK_API_KEY -> FEEDER_LLM_API_KEY.
    s = feeder._make_sink({"OPENAI_API_KEY": "ok", "DEEPSEEK_API_KEY": "dk",
                           "FEEDER_LLM_BASE_URL": "https://api.deepseek.com", "FEEDER_LLM_MODEL": "deepseek-v4-pro"})
    assert s._cfg["llm_base_url"] == "https://api.deepseek.com"
    assert s._cfg["llm_api_key"] == "dk"          # LLM key (DeepSeek)
    assert s._cfg["api_key"] == "ok"              # embeddings stay on real OpenAI
    assert s._cfg["llm_model"] == "deepseek-v4-pro"


def test_make_sink_embeds_with_the_local_embedder_whatever_the_keys():
    old = {"OPENAI_API_KEY": "ok", "EMBEDDING_API_KEY": "ek", "EMBEDDING_PROVIDER": "openai-compatible",
           "EMBEDDING_MODEL": "some-embedder", "EMBEDDING_DIMENSIONS": "768", "EMBEDDING_BASE_URL": "http://x/v1",
           "FEEDER_EMBED_MODEL": "m", "FEEDER_EMBED_DIM": "512"}
    for env in ({"OPENAI_API_KEY": "ok"}, {"ANTHROPIC_API_KEY": "a", "FEEDER_LLM_PROVIDER": "anthropic"}, old):
        c = feeder._make_sink(env)._cfg
        assert (c["embed_model"], c["embed_dim"], c["embed_api_key"], c["embed_base_url"]) == (
            "voyage-4-nano", 1024, "local", "http://embedder:8000/v1"), env
    assert feeder._make_sink(old)._cfg["api_key"] == "ok"      # the LLM keeps OpenAI's key
    # a sink built without embedder arguments gets the same, never the LLM's key
    sink = feeder.GraphitiCoreSink(uri="bolt://x", user="u", password="p", api_key="sk-llm", llm_model="m",
                                   embed_model="voyage-4-nano", embed_dim=1024)
    assert (sink._cfg["embed_api_key"], sink._cfg["embed_base_url"]) == ("local", "http://embedder:8000/v1")


# --------------------------- F-002/F-018 multi-chunk day rollback ---------------------------

_BUSY_DAY_MD = """---
tags: [telegram]
aliases: ["Busy Day"]
chat_id: 777001
---

# Busy Day

> Telegram · private · 4 messages · newest first

**2026-05-26 10:03 · Alex Example**
m3

**2026-05-26 10:02 · Alex Example**
m2

**2026-05-26 10:01 · Alex Example**
m1

**2026-05-26 10:00 · Alex Example**
m0
"""


def test_main_daykey_multichunk_day_rolls_back_fully_on_transient_failure(tmp_path):
    # F-002/F-018 regression: a busy day split into >1 chunk must NOT stay marked ingested when a
    # LATER chunk transient-fails. Pre-fix the rollback keyed off `day_was_present` (True once chunk 1
    # added the day), so chunk 2..N were silently lost. The whole day must roll back + re-attempt.
    import json as _json
    from pathlib import Path as _Path
    _chat(tmp_path / "tg", "Busy_Day", _BUSY_DAY_MD)
    env = _env(tmp_path)
    env["FEEDER_WATERMARK_MODE"] = "daykey"
    env["FEEDER_MAX_MSGS"] = "2"            # 4 msgs on one day -> 2 chunks
    env["FEEDER_ABORT_AFTER_FAILS"] = "1"   # abort right after the failing chunk (no backoff sleeps)

    class OkThenTransientSink:
        def __init__(self):
            self.n = 0
        def add(self, *a, **k):
            self.n += 1
            if self.n >= 2:                 # chunk 1 ok, chunk 2 transient-fails
                raise RuntimeError("openai 429 on chunk 2")
        def close(self):
            pass

    rc = feeder.main(["--chats", "Busy_Day"], env=env, sink=OkThenTransientSink())
    assert rc == 3                          # sustained transient -> loud abort (watermark preserved)
    # With end-of-day commit (F-017), a run that commits nothing writes no state file at all — which
    # is correct (empty watermark = re-attempt everything). Either way the day must NOT be marked done.
    _sp = _Path(env["STATE_FILE"])
    state = _json.loads(_sp.read_text(encoding="utf-8")) if _sp.exists() else {}
    daysets = [set(v["days"]) for v in state.values() if isinstance(v, dict) and "days" in v]
    assert not any("2026-05-26" in d for d in daysets), \
        "multi-chunk day left marked ingested after a mid-day transient failure -> chunk 2..N lost"

    # A later healthy run must re-attempt the WHOLE day (both chunks) — proving no data loss.
    fs = FakeSink()
    rc2 = feeder.main(["--chats", "Busy_Day"], env=env, sink=fs)
    assert rc2 == 0
    assert len(fs.calls) == 2, "both chunks of the rolled-back day must be re-ingested on resume"


def test_main_daykey_day_not_persisted_until_all_chunks_done(tmp_path):
    # F-017: a busy day must NOT be in the PERSISTED state until ALL its chunks succeed, so a hard
    # external kill (uncatchable by SIGALRM) between chunks re-attempts the whole day, not loses 2..N.
    import json as _json
    from pathlib import Path as _Path
    _chat(tmp_path / "tg", "Busy_Day", _BUSY_DAY_MD)
    env = _env(tmp_path)
    env["FEEDER_WATERMARK_MODE"] = "daykey"
    env["FEEDER_MAX_MSGS"] = "2"             # 4 msgs -> 2 chunks, one day
    sp = _Path(env["STATE_FILE"])

    class ProbeSink:
        def __init__(self):
            self.day_marked_at_attempt = []
        def add(self, name, body, sd, ref, gid):
            persisted = _json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else {}
            days = set()
            for v in persisted.values():
                if isinstance(v, dict):
                    days |= set(v.get("days", []))
            self.day_marked_at_attempt.append("2026-05-26" in days)
        def close(self):
            pass

    fs = ProbeSink()
    rc = feeder.main(["--chats", "Busy_Day"], env=env, sink=fs)
    assert rc == 0
    # At NEITHER chunk's attempt time is the day already persisted (pre-F-017 it was, so a kill lost 2..N).
    assert fs.day_marked_at_attempt == [False, False], fs.day_marked_at_attempt
    # Once both chunks finish, the day IS committed.
    state = _json.loads(sp.read_text(encoding="utf-8"))
    assert any("2026-05-26" in set(v.get("days", [])) for v in state.values() if isinstance(v, dict)), \
        "a fully-ingested multi-chunk day must be committed at end-of-day"


# --------------------------- the rest of a day that was ingested while it was going ---------------------------
# The Telegram export runs at noon and the feeder at 13:00, so a day is first ingested with its morning only.
# Day-key alone then marked the day done and its afternoon, exported the next noon, never reached the graph.

MORNING_MD = """---
aliases: ["Max Teaspoon"]
chat_id: 100000317
---

> Telegram · private · 1 messages · newest first

**2026-11-06 09:15 · Max Teaspoon**
утро
"""


def test_an_ingested_day_sends_only_its_newer_messages_as_a_continuation():
    day = [feeder.Message(dt=datetime(2026, 11, 6, h, 0, tzinfo=timezone.utc), sender="A", text=f"m{h}")
           for h in (9, 15, 20)]
    upto = int(datetime(2026, 11, 6, 9, 0, tzinfo=timezone.utc).timestamp())
    eps = feeder.build_episodes("C", day, ingested_days={"2026-11-06"}, day_upto={"2026-11-06": upto})
    assert [e.name for e in eps] == ["Telegram · C · 2026-11-06 (cont.)"]
    assert "m9" not in eps[0].body and "m15" in eps[0].body and "m20" in eps[0].body
    # a day ingested before the newest-message time was kept: skipped as before
    assert feeder.build_episodes("C", day, ingested_days={"2026-11-06"}, day_upto={}) == []


def test_main_daykey_sends_the_afternoon_the_next_run_and_then_nothing(tmp_path):
    folder = _chat(tmp_path / "tg", "Max_Teaspoon", MORNING_MD)
    env = _env(tmp_path); env["FEEDER_WATERMARK_MODE"] = "daykey"
    fs = FakeSink()
    assert feeder.main(["--chats", "Max_Teaspoon"], env=env, sink=fs) == 0
    assert [c["name"] for c in fs.calls] == ["Telegram · Max Teaspoon · 2026-11-06"]

    # next noon's export brings the afternoon of the same day
    (folder / "Max_Teaspoon.md").write_text(MORNING_MD + "\n**2026-11-06 18:40 · Max Teaspoon**\nвечер\n",
                                           encoding="utf-8")
    fs2 = FakeSink()
    assert feeder.main(["--chats", "Max_Teaspoon"], env=env, sink=fs2) == 0
    assert [c["name"] for c in fs2.calls] == ["Telegram · Max Teaspoon · 2026-11-06 (cont.)"]
    assert "вечер" in fs2.calls[0]["body"] and "утро" not in fs2.calls[0]["body"]

    fs3 = FakeSink()
    assert feeder.main(["--chats", "Max_Teaspoon"], env=env, sink=fs3) == 0 and fs3.calls == []


def test_seed_upto_gives_old_days_the_graphs_newest_time_so_the_rest_is_sent(tmp_path):
    _chat(tmp_path / "tg", "Max_Teaspoon", MORNING_MD + "\n**2026-11-06 18:40 · Max Teaspoon**\nвечер\n")
    state = {"100000317": {"v": 2, "days": ["2026-11-06"]}}
    morning = int(datetime(2026, 11, 6, 9, 15, tzinfo=timezone.utc).timestamp())
    graph = {("tg_100000317", "2026-11-06"): morning}
    chats = feeder.discover_chats(tmp_path / "tg")
    assert feeder.seed_day_upto(chats, state, graph, {}, "2026-12-01") == (0, 0)   # before `since`: untouched
    assert feeder.seed_day_upto(chats, state, graph, {}, "2026-06-15") == (1, 1)
    assert feeder.load_dayupto(state, "100000317") == {"2026-11-06": morning}
    # a day the graph holds nothing for stays as it was
    state2 = {"100000317": {"v": 2, "days": ["2026-11-06"]}}
    assert feeder.seed_day_upto(chats, state2, {}, {}, "2026-06-15") == (0, 0)


def test_episode_names_with_a_continuation_still_parse():
    assert feeder.parse_episode_name("Telegram · A · B · 2026-11-06 (cont.)") == ("A · B", "2026-11-06")
    assert feeder.parse_episode_name("Telegram · A · 2026-11-06 (cont. 2/3)") == ("A", "2026-11-06")
    assert feeder.parse_episode_name("Telegram · A · 2026-11-06 (2/3)") == ("A", "2026-11-06")


def test_make_sink_with_the_local_embedder():
    c = feeder._make_sink({"OPENAI_API_KEY": "ok", "EMBEDDING_PROVIDER": "local"})._cfg
    assert (c["embed_model"], c["embed_dim"], c["embed_api_key"], c["embed_base_url"]) == (
        "voyage-4-nano", 1024, "local", "http://embedder:8000/v1")
    assert c["api_key"] == "ok"                   # the LLM keeps OpenAI's key


def test_fastpath_common_words_measured_over_chat_days_and_cached(tmp_path):
    _chat(tmp_path, "max", PRIVATE_MD)
    _chat(tmp_path, "kite", GROUP_MD)
    state = tmp_path / "state" / "feeder-state.json"
    state.parent.mkdir()
    common = feeder.fastpath_common_words(tmp_path, state, now=1000.0)
    # chat-days: max 05-25, max 05-26, kite 05-25. "давайте"/"как" are in one of three: filler
    # only at share <= 1/3, so with the default 0.2 every word of a 3-day corpus is common
    assert {"привет", "как", "давайте"} <= common
    cached = json.loads((state.parent / "feeder-common-words.json").read_text(encoding="utf-8"))
    assert cached["words"] == sorted(common) and cached["built"] == 1000.0
    # a fresh cache is used as is; a stale one is re-measured
    (state.parent / "feeder-common-words.json").write_text(json.dumps(
        {"built": 1000.0, "share": cached["share"], "words": ["zzz"]}), encoding="utf-8")
    assert feeder.fastpath_common_words(tmp_path, state, now=2000.0) == {"zzz"}
    assert feeder.fastpath_common_words(tmp_path, state, now=1000.0 + 8 * 86400) == common


def test_the_roster_is_read_from_its_mount_else_beside_the_code(tmp_path):
    mounted, beside = tmp_path / "roster" / "roster.json", tmp_path / "feeder" / "roster.json"
    places = (str(mounted), str(beside))
    assert feeder.default_roster(places) == str(mounted)          # neither: the mount, as before a first write
    beside.parent.mkdir()
    beside.write_text("{}")
    assert feeder.default_roster(places) == str(beside)           # the older layout's, beside the code
    mounted.parent.mkdir()
    mounted.write_text("{}")
    assert feeder.default_roster(places) == str(mounted)
    assert feeder.ROSTER_PLACES[0] == "/roster/roster.json"


def test_gateway_bounds_only_optional_history_and_keeps_complete_recent_entries():
    from types import SimpleNamespace
    history = [SimpleNamespace(valid_at=i, content="x" * size)
               for i, size in [(1, 200_000), (2, 14_000), (3, 10_000)]]
    assert feeder._gateway_history(history) == history[1:]
    assert feeder._gateway_history(history[::-1]) == history[:0:-1]
    assert feeder._gateway_history(history, limit=9999) == []
    assert feeder._gateway_history(history, limit=224_000) is history
    assert len(history[0].content) == 200_000


def test_assistant_extraction_keeps_the_complete_body_and_only_guides_its_own_namespace(monkeypatch):
    import asyncio
    import ai_route
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    monkeypatch.setattr(ai_route, "import_cap", lambda env: None)
    monkeypatch.setattr(feeder.settings, "rules", lambda name: {"graph_namespaces": ["tg_owner"]})
    sink = feeder.GraphitiCoreSink(uri="", user="", password="", api_key="", llm_model="", embed_model="",
                                   embed_dim=1, llm_provider="gateway")
    sink._g = SimpleNamespace(add_episode=AsyncMock())
    sink._episode_type = SimpleNamespace(message="message")
    sink._loop = asyncio.new_event_loop()
    body = "Here are the search results:\n" + "A long list of names\n" * 250
    try:
        for provider, gid, guided in (("gateway", "tg_owner", True), ("gateway", "tg_other", False),
                                      ("openai", "tg_owner", False)):
            sink._cfg["llm_provider"] = provider
            sink.add("chat", body, "Telegram", datetime.now(timezone.utc), gid)
            kwargs = sink._g.add_episode.await_args.kwargs
            assert kwargs["episode_body"] == body
            assert ("custom_extraction_instructions" in kwargs) == guided
            if guided:
                assert "confirmed facts" in kwargs["custom_extraction_instructions"]
    finally:
        sink._loop.close()
