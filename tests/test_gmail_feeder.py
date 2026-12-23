# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for gmail_feeder — TDD first pass.

Synthetic Gmail notes only — no real personal data touched.
FakeSink mirrors test_feeder.py's pattern.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

# Make graphiti-feeder importable
_FEEDER_DIR = str(Path(__file__).parent.parent / "graphiti-feeder")
if _FEEDER_DIR not in sys.path:
    sys.path.insert(0, _FEEDER_DIR)

import gmail_feeder as gf

def test_legacy_endpoint_keeps_its_own_key_and_cannot_borrow_openai():
    for config in ({"FEEDER_LLM_PROVIDER": "deepseek"}, {"FEEDER_LLM_BASE_URL": "https://api.deepseek.com/v1"}):
        env = {**config, "OPENAI_API_KEY": "oa"}
        assert not gf.llm_configured(env)
        with pytest.raises(ValueError, match="No API key"):
            gf.F._make_sink(env)
        env["DEEPSEEK_API_KEY"] = "ds"
        assert gf.llm_configured(env)
        assert gf.F._make_sink(env)._cfg["llm_api_key"] == "ds"
        assert gf.F.extraction_model(env) == "deepseek-v4-flash"
    with pytest.raises(ValueError, match="No API key"):
        gf.F._make_sink({"FEEDER_LLM_PROVIDER": "openai", "DEEPSEEK_API_KEY": "ds"})
    env = {"FEEDER_LLM_BASE_URL": "https://api.openai.com/v1", "DEEPSEEK_API_KEY": "ds"}
    assert not gf.llm_configured(env)
    assert gf.F.extraction_endpoint({**env, "OPENAI_API_KEY": "oa"})[1] == "oa"


# ─── synthetic note content ────────────────────────────────────────────────────

NOTE_A = """\
---
tags: [gmail]
account: user@example.com
email: alice@corp.com
aliases: ["Alice Smith", "alice@corp.com"]
---

# Alice Smith

> Gmail · example · 3 conversations

## Re: Project update
_2023-04-15 · 2 msgs_

**2023-04-15 09:00 · Alice Smith**
Hi there, can we meet tomorrow?

**2023-04-15 14:30 · Alex Example**
Sure, 10am works.

## Quick question
_2023-04-20 · 1 msgs_

**2023-04-20 11:00 · Alice Smith**
Did you finish the report?
"""

NOTE_B = """\
---
tags: [gmail]
account: user@example.com
email: bob@startup.io
aliases: ["Bob Jones", "bob@startup.io"]
---

# Bob Jones

> Gmail · example · 1 conversations

## Hello
_2023-05-01 · 1 msgs_

**2023-05-01 08:00 · Bob Jones**
Hey, let's sync on Monday.
"""

NOTE_ONE_WAY = """\
---
tags: [gmail]
account: user@example.com
email: news@shop.example
aliases: ["Shop", "news@shop.example"]
---

# Shop

## Spring sale
_2023-05-02 · 1 msgs_

**2023-05-02 08:00 · Shop**
Everything half price this week.
"""

NOTE_NO_FM = """\
# No Frontmatter Person

**2023-06-01 10:00 · Someone**
Just a message.
"""

NOTE_TEAM = """\
---
tags: [gmail]
account: work@kestrel.example
email: team@company.com
aliases: ["ACME Team", "team@company.com"]
---

# ACME Team

> Gmail · kestrel · 5 conversations

## Announcement
_2022-11-10 · 1 msgs_

**2022-11-10 08:30 · ACME Team**
Please update your profile.
"""


class FakeSink:
    def __init__(self):
        self.calls: list[dict] = []
        self.closed = False

    def add(self, name, body, source_description, reference_time, group_id, source_type="message"):
        self.calls.append({
            "name": name,
            "body": body,
            "source_description": source_description,
            "ref": reference_time,
            "group_id": group_id,
        })

    def close(self):
        self.closed = True


# ─── helpers ──────────────────────────────────────────────────────────────────

def _make_vault(tmp_path: Path, account: str = "example") -> Path:
    """Create a fake vault root with one account."""
    vault = tmp_path / "Gmail"
    vault.mkdir(parents=True)
    return vault


def _correspondent(vault: Path, account: str, name: str, content: str) -> Path:
    d = vault / account / name
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name} (2023).md").write_text(content, encoding="utf-8")
    return d


# ─── Task 1: namespace derivation + email sanitization ───────────────────────

def test_sanitize_email_basic():
    assert gf.sanitize_email("alice@corp.com") == "alice_corp_com"


def test_sanitize_email_plus_subdomain():
    assert gf.sanitize_email("user+tag@sub.domain.co.uk") == "user_tag_sub_domain_co_uk"


def test_sanitize_email_already_clean():
    assert gf.sanitize_email("plain") == "plain"


def test_namespace_from_email():
    ns = gf.namespace_for("alice@corp.com")
    assert ns.startswith("gmail_")
    assert "@" not in ns and "." not in ns


def test_namespace_stable():
    assert gf.namespace_for("bob@x.com") == gf.namespace_for("bob@x.com")


# ─── Task 1: frontmatter parsing ─────────────────────────────────────────────

def test_parse_frontmatter_email_and_canonical():
    meta = gf.parse_gmail_frontmatter(NOTE_A)
    assert meta["email"] == "alice@corp.com"
    assert meta["canonical"] == "Alice Smith"
    assert meta["account"] == "user@example.com"


def test_parse_frontmatter_missing_uses_title():
    meta = gf.parse_gmail_frontmatter(NOTE_NO_FM)
    # no frontmatter -> email/canonical fall back gracefully
    assert meta["email"] == ""
    assert meta["canonical"] == "No Frontmatter Person"


def test_parse_frontmatter_account_b():
    meta = gf.parse_gmail_frontmatter(NOTE_TEAM)
    assert meta["account"] == "work@kestrel.example"
    assert meta["canonical"] == "ACME Team"
    assert meta["email"] == "team@company.com"


# ─── Task 1: grounding rewrite ───────────────────────────────────────────────

def test_ground_messages_self_becomes_me():
    from feeder import parse_messages, Message
    msgs = [
        Message(dt=__import__("datetime").datetime(2023, 4, 15, 9, 0, tzinfo=__import__("datetime").timezone.utc),
                sender="Alex Example", text="Sure"),
    ]
    grounded = gf.ground_gmail_messages(msgs, canonical="Alice Smith", email="alice@corp.com",
                                        self_name="Alex Example")
    assert grounded[0].sender == "Alex Example (#me)"


def test_ground_messages_correspondent_becomes_canonical():
    from feeder import Message
    import datetime
    msgs = [
        Message(dt=datetime.datetime(2023, 4, 15, 9, 0, tzinfo=datetime.timezone.utc),
                sender="Alice Smith", text="Hello"),
    ]
    grounded = gf.ground_gmail_messages(msgs, canonical="Alice Smith", email="alice@corp.com",
                                        self_name="Alex Example")
    assert grounded[0].sender == "Alice Smith (#alice@corp.com)"


def test_ground_messages_unknown_sender_unchanged():
    from feeder import Message
    import datetime
    msgs = [
        Message(dt=datetime.datetime(2023, 4, 15, 9, 0, tzinfo=datetime.timezone.utc),
                sender="Some Third Party", text="Hi"),
    ]
    grounded = gf.ground_gmail_messages(msgs, canonical="Alice Smith", email="alice@corp.com",
                                        self_name="Alex Example")
    assert grounded[0].sender == "Some Third Party"


def test_ground_messages_self_alias_match():
    """Account owner may appear under a slightly different name variant."""
    from feeder import Message
    import datetime
    msgs = [
        Message(dt=datetime.datetime(2023, 4, 15, 9, 0, tzinfo=datetime.timezone.utc),
                sender="Aleks Example", text="Yes"),
    ]
    grounded = gf.ground_gmail_messages(msgs, canonical="Alice Smith", email="alice@corp.com",
                                        self_name="Alex Example",
                                        self_aliases=["Aleks Example", "Alex"])
    assert grounded[0].sender == "Aleks Example (#me)"


# ─── Task 1: dry-run over 2 synthetic correspondent notes ────────────────────

def _env(tmp_path: Path, vault: Path) -> dict:
    return {
        "GMAIL_VAULT": str(vault),
        "GMAIL_STATE_FILE": str(tmp_path / "gmail-state.json"),
        "FEEDER_SELF_NAME": "Alex Example",
    }


def test_dry_run_two_correspondents_correct_namespaces_and_episodes(tmp_path, capsys):
    vault = _make_vault(tmp_path)
    _correspondent(vault, "example", "Alice Smith", NOTE_A)
    _correspondent(vault, "example", "Bob Jones", NOTE_B)
    fs = FakeSink()
    rc = gf.main(
        ["--accounts", "example", "--dry-run"],
        env=_env(tmp_path, vault),
        sink=fs,
    )
    assert rc == 0
    out = capsys.readouterr().out
    # dry-run sends nothing to sink
    assert fs.calls == []
    # but prints correspondents
    assert "alice_corp_com" in out or "gmail_alice_corp_com" in out
    assert "bob_startup_io" in out or "gmail_bob_startup_io" in out


def test_dry_run_episode_count(tmp_path):
    vault = _make_vault(tmp_path)
    _correspondent(vault, "example", "Alice Smith", NOTE_A)
    fs = FakeSink()
    rc = gf.main(
        ["--accounts", "example", "--dry-run"],
        env=_env(tmp_path, vault),
        sink=fs,
    )
    assert rc == 0
    assert fs.calls == []  # nothing sent in dry-run


def test_dry_run_says_what_is_in_the_graph_already(tmp_path, capsys):
    vault = _make_vault(tmp_path)
    _correspondent(vault, "example", "Alice Smith", NOTE_A)
    gf.main(["--accounts", "example", "--dry-run"], env=_env(tmp_path, vault), sink=FakeSink())
    first = capsys.readouterr().out
    assert "already: 0 episode(s) in the graph" in first
    to_send = int(first.split("done: ")[1].split(" ")[0])
    sent = FakeSink()
    gf.main(["--accounts", "example"], env=_env(tmp_path, vault), sink=sent)
    capsys.readouterr()
    gf.main(["--accounts", "example", "--dry-run"], env=_env(tmp_path, vault), sink=FakeSink())
    out = capsys.readouterr().out
    assert to_send > 0 and len(sent.calls) == to_send
    assert f"already: {to_send} episode(s) in the graph" in out and "done: 0 episode(s) (dry-run)" in out


def test_live_run_sends_episodes_with_correct_namespaces(tmp_path):
    vault = _make_vault(tmp_path)
    _correspondent(vault, "example", "Alice Smith", NOTE_A)
    _correspondent(vault, "example", "Bob Jones", NOTE_B)
    fs = FakeSink()
    rc = gf.main(
        ["--accounts", "example"],
        env=_env(tmp_path, vault),
        sink=fs,
    )
    assert rc == 0
    namespaces = {c["group_id"] for c in fs.calls}
    assert "gmail_alice_corp_com" in namespaces
    assert "gmail_bob_startup_io" in namespaces


def test_live_run_episodes_have_grounded_bodies(tmp_path):
    vault = _make_vault(tmp_path)
    _correspondent(vault, "example", "Alice Smith", NOTE_A)
    fs = FakeSink()
    rc = gf.main(["--accounts", "example"], env=_env(tmp_path, vault), sink=fs)
    assert rc == 0
    bodies = " ".join(c["body"] for c in fs.calls)
    # self is rewritten to (#me)
    assert "(#me)" in bodies
    # correspondent is rewritten
    assert "(#alice@corp.com)" in bodies


def test_excludes_threads_and_filtered_dirs(tmp_path):
    vault = _make_vault(tmp_path)
    # These dirs must be excluded
    threads_dir = vault / "example" / "Threads"
    threads_dir.mkdir(parents=True)
    (threads_dir / "thread.md").write_text("**2023-01-01 12:00 · X**  hello", encoding="utf-8")
    filtered_dir = vault / "example" / "some_filtered"
    filtered_dir.mkdir(parents=True)
    (filtered_dir / "file.md").write_text("**2023-01-01 12:00 · X**  hello", encoding="utf-8")
    # A regular correspondent
    _correspondent(vault, "example", "Alice Smith", NOTE_A)
    fs = FakeSink()
    rc = gf.main(["--accounts", "example"], env=_env(tmp_path, vault), sink=fs)
    assert rc == 0
    names = " ".join(c["name"] for c in fs.calls)
    assert "Threads" not in names
    assert "filtered" not in names.lower()


def test_watermark_incremental(tmp_path):
    vault = _make_vault(tmp_path)
    _correspondent(vault, "example", "Alice Smith", NOTE_A)
    env = _env(tmp_path, vault)
    fs1 = FakeSink()
    gf.main(["--accounts", "example"], env=env, sink=fs1)
    count_first = len(fs1.calls)
    assert count_first > 0

    fs2 = FakeSink()
    gf.main(["--accounts", "example"], env=env, sink=fs2)
    # second run: all days already ingested
    assert fs2.calls == []


def test_max_episodes_cap(tmp_path):
    vault = _make_vault(tmp_path)
    _correspondent(vault, "example", "Alice Smith", NOTE_A)
    _correspondent(vault, "example", "Bob Jones", NOTE_B)
    fs = FakeSink()
    rc = gf.main(["--accounts", "example", "--max-episodes", "1"], env=_env(tmp_path, vault), sink=fs)
    assert rc == 0
    assert len(fs.calls) == 1


def test_no_accounts_without_flag_requires_all_or_accounts(tmp_path, capsys):
    vault = _make_vault(tmp_path)
    _correspondent(vault, "example", "Alice Smith", NOTE_A)
    fs = FakeSink()
    rc = gf.main([], env=_env(tmp_path, vault), sink=fs)
    assert rc != 0


# ─── Task 2: cross-source match-suggester ────────────────────────────────────

FAKE_ROSTER = {
    "111": {"canonical": "Alice Sidorova", "aliases": ["Alice", "Alisa"], "is_group": False, "group_id": "tg_111"},
    "222": {"canonical": "Bob Chen", "aliases": ["Bobby"], "is_group": False, "group_id": "tg_222"},
    "333": {"canonical": "Ilya Gur", "aliases": ["Ilya"], "is_group": False, "group_id": "tg_333"},
    "444": {"canonical": "Maria Petrova", "aliases": [], "is_group": False, "group_id": "tg_444"},
    "555": {"canonical": "Team Chat", "aliases": [], "is_group": True, "group_id": "tgchat_555"},
}

FAKE_GMAIL = [
    {"canonical": "Alice Sidorova", "email": "alice.sidorova@gmail.com", "account": "user@example.com"},
    {"canonical": "Bobby Chen", "email": "bobby.chen@corp.com", "account": "user@example.com"},
    {"canonical": "Maria P.", "email": "maria.p@company.ru", "account": "work@kestrel.example"},
    {"canonical": "Complete Stranger", "email": "unknown@x.com", "account": "user@example.com"},
]


def test_suggest_cross_source_exact_match():
    from gmail_feeder import suggest_cross_source
    results = suggest_cross_source(FAKE_GMAIL, FAKE_ROSTER)
    match = next((r for r in results if r["gmail_email"] == "alice.sidorova@gmail.com"), None)
    assert match is not None
    assert match["telegram_uid"] == "111"
    assert match["score"] >= 0.9
    assert match["match_type"] in ("exact", "token_subset")


def test_suggest_cross_source_alias_match():
    from gmail_feeder import suggest_cross_source
    results = suggest_cross_source(FAKE_GMAIL, FAKE_ROSTER)
    # "Bobby Chen" should match "Bob Chen" via token subset or alias
    match = next((r for r in results if r["gmail_email"] == "bobby.chen@corp.com"), None)
    assert match is not None
    assert match["telegram_uid"] == "222"


def test_suggest_cross_source_no_match_for_stranger():
    from gmail_feeder import suggest_cross_source
    results = suggest_cross_source(FAKE_GMAIL, FAKE_ROSTER)
    # New schema uses "gmail_name" (was "gmail_canonical")
    stranger = [r for r in results if r["gmail_name"] == "Complete Stranger"]
    # Either no result or low score
    assert all(r["score"] < 0.5 for r in stranger)


def test_suggest_cross_source_skips_groups():
    from gmail_feeder import suggest_cross_source
    results = suggest_cross_source(FAKE_GMAIL, FAKE_ROSTER)
    # "Team Chat" is a group — should never appear as a telegram match
    for r in results:
        assert r.get("telegram_uid") != "555"


def test_suggest_cross_source_returns_sorted_by_score():
    from gmail_feeder import suggest_cross_source
    results = suggest_cross_source(FAKE_GMAIL, FAKE_ROSTER)
    scores = [r["score"] for r in results]
    assert scores == sorted(scores, reverse=True)


def test_suggest_cross_source_pure_no_side_effects():
    from gmail_feeder import suggest_cross_source
    roster_copy = {k: dict(v) for k, v in FAKE_ROSTER.items()}
    gmail_copy = [dict(g) for g in FAKE_GMAIL]
    suggest_cross_source(gmail_copy, roster_copy)
    # Original data unchanged
    assert roster_copy == {k: dict(v) for k, v in FAKE_ROSTER.items()}
    assert gmail_copy == [dict(g) for g in FAKE_GMAIL]


# ─── Task 3: engine.label_ns gmail_ case ─────────────────────────────────────

class _MinimalEngine:
    """Minimal stub that exercises label_ns without a live graph connection."""
    def __init__(self, uid2canon: dict):
        self.uid2canon = uid2canon

    # Copy label_ns logic directly (we test the engine module's function
    # via a helper that imports it — avoids a graph connection in CI).


def _label_ns_fn(uid2canon: dict, group_id: str) -> str:
    """Thin wrapper that imports and invokes Engine.label_ns via a minimal stub."""
    import importlib
    import sys
    # Make graph-tools importable
    _GRAPH_TOOLS = str(Path(__file__).parent.parent / "graph-tools")
    if _GRAPH_TOOLS not in sys.path:
        sys.path.insert(0, _GRAPH_TOOLS)

    # We cannot instantiate Engine (needs a graph), so we call the unbound method
    # with a duck-typed stub that has uid2canon set.
    import engine as eng_mod
    stub = object.__new__(eng_mod.Engine)
    stub.uid2canon = uid2canon
    return eng_mod.Engine.label_ns(stub, group_id)


def test_label_ns_gmail_prefix():
    result = _label_ns_fn({}, "gmail_alice_corp_com")
    assert result == "emails: alice_corp_com"


def test_label_ns_gmail_preserves_sanitized_form():
    result = _label_ns_fn({}, "gmail_bob_startup_io")
    assert result.startswith("emails:")
    assert "bob_startup_io" in result


def test_label_ns_tg_still_works():
    result = _label_ns_fn({"123": "Alice"}, "tg_123")
    assert "Alice" in result


def test_label_ns_tgchat_still_works():
    result = _label_ns_fn({}, "tgchat_99887")
    assert "group" in result.lower() and "99887" in result


def test_label_ns_notes_prefix():
    result = _label_ns_fn({}, "notes_diary")
    assert "notes" in result.lower() and "diary" in result


def test_label_ns_empty_returns_question_mark():
    result = _label_ns_fn({}, "")
    assert result == "?"


def test_label_ns_unknown_returns_raw():
    result = _label_ns_fn({}, "some_custom_ns")
    assert result == "some_custom_ns"


# ─── automated-sender classification filter (graph-quality) ─────────────────────

class TestClassifySender:
    """No word lists: self from the settings, person on two-way traffic, else the cached LLM tier."""

    def test_self_addresses(self):
        assert gf.classify_sender("alex.example@mail.example", "Alex Example") == "self"
        assert gf.classify_sender("alex@lumen.example", "Alex") == "self"
        assert gf.classify_sender("alex@example.com", "me") == "self"

    def test_two_way_is_a_person_without_asking(self):
        assert gf.classify_sender("root@build.host.example", "Cron Daemon", two_way=True) == "person"

    def test_one_way_uses_the_cached_tier(self):
        tiers = {"root@build.host.example": "system", "club@bonusclub.example": "marketing"}
        assert gf.classify_sender("root@build.host.example", "Cron Daemon", tiers=tiers) == "system"
        assert gf.classify_sender("Club@BonusClub.example", "Bonus Club", tiers=tiers) == "marketing"

    def test_one_way_without_a_verdict_is_undecided(self):
        assert gf.classify_sender("x@shop.example", "Shop", tiers={}) == gf.UNDECIDED

    def test_empty_email_is_person(self):
        # never silently drop an unknown human
        assert gf.classify_sender("", "Some Person") == "person"


class TestOwnerWrote:
    def test_owner_by_settings_name(self):
        from feeder import Message
        import datetime
        dt = datetime.datetime(2023, 4, 15, 9, 0, tzinfo=datetime.timezone.utc)
        msgs = [Message(dt=dt, sender="Bot", text="x"), Message(dt=dt, sender="Alex Example", text="y")]
        assert gf.owner_wrote(msgs, ["Alex Example"]) is True
        assert gf.owner_wrote(msgs[:1], ["Alex Example"]) is False


class TestFrequentSenderNames:
    def test_the_name_in_everybodys_note_is_the_owner(self):
        from feeder import Message
        import datetime
        dt = datetime.datetime(2023, 4, 15, 9, 0, tzinfo=datetime.timezone.utc)
        corrs = [{"messages": [Message(dt=dt, sender=f"Person {i}", text="x"),
                               Message(dt=dt, sender="Alex from Acme", text="y")]} for i in range(12)]
        assert gf.frequent_sender_names(corrs) == {"alex from acme"}
        assert gf.frequent_sender_names(corrs[:5]) == set()        # too few notes to tell


class TestLlmSenderTiers:
    PROFILES = [{"email": f"s{i}@x.example", "name": f"S{i}", "subjects": [f"subj {i}"], "first": "hi"}
                for i in range(3)]

    def test_batched_and_schema_checked(self):
        prompts = []

        def complete(p):
            prompts.append(p)
            return '{"1": "marketing", "2": "person", "3": "self"}'
        got = gf.llm_sender_tiers(self.PROFILES, {}, complete=complete, batch=40)
        assert len(prompts) == 1 and "subj 2" in prompts[0]
        assert got == {"s0@x.example": "marketing", "s1@x.example": "person"}   # "self" is not the LLM's call

    def test_failure_judges_nobody(self):
        def complete(p):
            raise OSError("usage limit")
        assert gf.llm_sender_tiers(self.PROFILES, {}, complete=complete) == {}

    def test_cache_roundtrip(self, tmp_path):
        p = gf.tier_cache_path(str(tmp_path / "gmail-state.json"))
        assert p.endswith("gmail-state.sender-tiers.json")
        gf.save_tier_cache(p, {"a@x.example": "system"})
        assert gf.load_tier_cache(p) == {"a@x.example": "system"}


def test_provider_failure_defers_one_way_correspondent(tmp_path, monkeypatch, capsys):
    """A configured provider that errors must not decide: the correspondent is deferred, nothing sent."""
    vault = _make_vault(tmp_path)
    _correspondent(vault, "example", "Shop", NOTE_ONE_WAY)
    monkeypatch.setattr(gf, "_llm_complete", lambda p, env: (_ for _ in ()).throw(OSError("limit")))
    env = {**_env(tmp_path, vault), "OPENAI_API_KEY": "k"}
    fs = FakeSink()
    assert gf.main(["--accounts", "example"], env=env, sink=fs) == 0
    assert fs.calls == []
    assert "deferred 1" in capsys.readouterr().out


def test_judged_marketing_correspondent_is_skipped(tmp_path, monkeypatch):
    vault = _make_vault(tmp_path)
    _correspondent(vault, "example", "Shop", NOTE_ONE_WAY)
    monkeypatch.setattr(gf, "_llm_complete", lambda p, env: '{"1": "marketing"}')
    env = {**_env(tmp_path, vault), "OPENAI_API_KEY": "k"}
    fs = FakeSink()
    assert gf.main(["--accounts", "example"], env=env, sink=fs) == 0
    assert fs.calls == []
    assert gf.load_tier_cache(gf.tier_cache_path(env["GMAIL_STATE_FILE"])) == {"news@shop.example": "marketing"}


class TestParseSkipTiers:
    def test_default_when_none(self):
        assert gf.parse_skip_tiers(None) == {"self", "system", "marketing"}

    def test_empty_string_keeps_all(self):
        assert gf.parse_skip_tiers("") == set()

    def test_explicit_subset(self):
        assert gf.parse_skip_tiers("system") == {"system"}
        assert gf.parse_skip_tiers("self,system,transactional,marketing") == \
            {"self", "system", "transactional", "marketing"}

    def test_unknown_tiers_ignored(self):
        assert gf.parse_skip_tiers("system, bogus, PERSON") == {"system", "person"}


# ─── shard helpers (parallel backfill) ──────────────────────────────────────────

class TestSharding:
    def test_parse_shard_basic(self):
        assert gf._parse_shard("3/8") == (3, 8)
        assert gf._parse_shard(" 0 / 4 ") == (0, 4)

    def test_parse_shard_none_or_empty(self):
        assert gf._parse_shard(None) is None
        assert gf._parse_shard("") is None

    def test_parse_shard_out_of_range(self):
        with pytest.raises(ValueError):
            gf._parse_shard("8/8")   # i must be < N
        with pytest.raises(ValueError):
            gf._parse_shard("0/0")

    def test_parse_shard_malformed(self):
        for bad in ("x", "3", "3-8", "a/b"):
            with pytest.raises(ValueError):
                gf._parse_shard(bad)

    def test_in_shard_none_keeps_all(self):
        assert gf._in_shard("anyone@example.com", None) is True

    def test_in_shard_stable(self):
        e = "alice@corp.com"
        s = (2, 8)
        assert gf._in_shard(e, s) == gf._in_shard(e, s)  # deterministic

    def test_shards_partition_exactly_once(self):
        emails = [f"user{i}@host{i%5}.com" for i in range(500)]
        N = 8
        counts = {e: sum(gf._in_shard(e, (i, N)) for i in range(N)) for e in emails}
        # every correspondent lands in exactly one shard — no loss, no dup
        assert set(counts.values()) == {1}

    def test_shards_roughly_balanced(self):
        emails = [f"user{i}@host{i%7}.com" for i in range(800)]
        N = 8
        sizes = [sum(gf._in_shard(e, (i, N)) for e in emails) for i in range(N)]
        assert min(sizes) > 0 and max(sizes) < 2 * (800 / N)  # no empty / no 2x-heavy shard


# ─── F-020: transient failure must roll back the day (no silent loss) ─────────

@pytest.mark.parametrize("cut_short", [True, False])
def test_gmail_retries_incomplete_day_even_after_successful_chunk(tmp_path, monkeypatch, cut_short):
    from functools import partial
    vault = _make_vault(tmp_path)
    _correspondent(vault, "example", "Alice Smith", NOTE_A)
    env = _env(tmp_path, vault)
    monkeypatch.setattr(gf.F, "build_episodes", partial(gf.F.build_episodes, max_msgs=1))

    class FailFirst(FakeSink):
        def add(self, *args, **kwargs):
            super().add(*args, **kwargs)
            if len(self.calls) == 1:
                raise RuntimeError("AI gateway timed out")

    args = ["--accounts", "example"]
    first = FakeSink() if cut_short else FailFirst()
    assert gf.main(args + (["--max-episodes", "1"] if cut_short else []), env=env, sink=first) == 0
    second = FakeSink()
    assert gf.main(args, env=env, sink=second) == 0
    assert sum("2023-04-15" in c["name"] for c in second.calls) == 2
    third = FakeSink()
    assert gf.main(args, env=env, sink=third) == 0
    assert not third.calls


def test_transient_failure_rolls_back_day_and_reingests(tmp_path):
    # F-020 regression: a transient sink error previously left the day marked ingested
    # (optimistic advance, no rollback) -> the correspondent's messages were lost on resume.
    import json as _json
    from pathlib import Path as _Path
    vault = _make_vault(tmp_path)
    _correspondent(vault, "example", "Alice Smith", NOTE_A)
    env = _env(tmp_path, vault)

    class TransientSink:
        def add(self, *a, **k):
            raise RuntimeError("openai 429 / neo4j blip")   # transient every attempt
        def close(self):
            pass

    rc = gf.main(["--accounts", "example"], env=env, sink=TransientSink())
    assert rc == 0                                            # no circuit-breaker; skip+continue
    state = _json.loads(_Path(env["GMAIL_STATE_FILE"]).read_text(encoding="utf-8"))
    daysets = [set(v["days"]) for v in state.values() if isinstance(v, dict) and "days" in v]
    assert not any("2023-04-15" in d for d in daysets), \
        "transient failure left the day marked ingested -> messages would be lost on resume"

    # a healthy re-run must re-ingest the rolled-back day
    fs = FakeSink()
    rc2 = gf.main(["--accounts", "example"], env=env, sink=fs)
    assert rc2 == 0 and len(fs.calls) >= 1, "rolled-back day must be re-ingested on resume"
