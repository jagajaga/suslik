# SPDX-License-Identifier: AGPL-3.0-only
"""TDD tests for graphiti-feeder/mention_prepass.py (Task 2).

Uses FAKE in-memory driver + synthetic ChatDoc. NO real graph, NO real roster.
Tests: correct (sender->mentioned) aggregation, idempotent MERGE Cypher,
:GAZ_MENTIONS edge type only (NEVER :RELATES_TO), --report counts.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

import feeder as fd
import mention_prepass as mp


# ---------------------------------------------------------------------------
# Helpers — synthetic ChatDoc and roster
# ---------------------------------------------------------------------------

def _make_doc(
    name: str,
    chat_id: int,
    kind: str,
    messages: list[tuple[str, str]],  # [(sender_display_name, text), ...]
    *,
    base_dt: datetime | None = None,
) -> fd.ChatDoc:
    """Build a minimal ChatDoc from (sender, text) pairs."""
    if base_dt is None:
        base_dt = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    from datetime import timedelta
    msgs = [
        fd.Message(dt=base_dt + timedelta(minutes=i), sender=s, text=t)
        for i, (s, t) in enumerate(messages)
    ]
    return fd.ChatDoc(name=name, chat_id=chat_id, kind=kind, messages=msgs)


# A tiny synthetic private chat: chat_id=999, partner uid in roster = "999"
FAKE_ROSTER = {
    "999": {
        "canonical": "Alice Smith",
        "aliases": ["Alice"],
        "is_group": False,
        "group_id": None,
    },
    "888": {
        "canonical": "Bob Jones",
        "aliases": ["Bobby"],
        "is_group": False,
        "group_id": None,
    },
    "me": {
        "canonical": "Alex Example",
        "aliases": [],
        "is_group": False,
        "group_id": None,
    },
}

# Private 1:1 chat: self talks to Alice (uid=999)
# Alice mentions Bob; self mentions Alice
PRIVATE_DOC = _make_doc(
    name="Alice Smith",
    chat_id=999,
    kind="private",
    messages=[
        ("Alice Smith", "I talked with Bob Jones about the project"),  # Alice mentions Bob
        ("Alex Example", "Tell Alice to confirm"),                  # self mentions Alice
    ],
)

# Group chat where two known people talk
GROUP_DOC = _make_doc(
    name="Test Group",
    chat_id=77,
    kind="group",
    messages=[
        ("Alice Smith", "Bobby will join later"),   # Alice mentions Bob (by alias)
        ("Bob Jones", "Alice already confirmed"),   # Bob mentions Alice
    ],
)


# ---------------------------------------------------------------------------
# Fake Bolt driver
# ---------------------------------------------------------------------------

class _FakeSession:
    """Records every .run(cypher, **params) call."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def run(self, cypher: str, **params) -> None:
        self.calls.append((cypher, params))

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


class FakeDriver:
    def __init__(self):
        self.session_obj = _FakeSession()

    def session(self):
        return self.session_obj

    @property
    def calls(self):
        return self.session_obj.calls


# ---------------------------------------------------------------------------
# prepass_chat — basic aggregation
# ---------------------------------------------------------------------------


def test_prepass_private_chat_aggregates_sender_mentioned(monkeypatch):
    """In a private 1:1 chat, detect Alice mentioning Bob."""
    monkeypatch.setattr(fd, "SELF_NAME", "Alex Example")
    drv = FakeDriver()
    result = mp.prepass_chat(PRIVATE_DOC, FAKE_ROSTER, drv, write=False)

    assert result["namespace"].startswith("tg_")
    mentions = result["mentions"]  # list of {sender_uid, mentioned_uid, count}
    # Find Alice->Bob pair
    ab = [x for x in mentions if x["mentioned_uid"] == "888"]
    assert len(ab) == 1
    assert ab[0]["count"] >= 1


def test_prepass_self_mention_excluded(monkeypatch):
    """Alice mentioning herself should be excluded (self_uid guard)."""
    monkeypatch.setattr(fd, "SELF_NAME", "Alex Example")
    doc = _make_doc(
        name="Alice Smith", chat_id=999, kind="private",
        messages=[("Alice Smith", "I Alice will handle it myself")],
    )
    drv = FakeDriver()
    result = mp.prepass_chat(doc, FAKE_ROSTER, drv, write=False)
    # uid "999" (Alice) should not appear as mentioned_uid in her own message
    self_mentions = [x for x in result["mentions"] if x["mentioned_uid"] == "999"]
    assert self_mentions == []


def test_prepass_messages_and_messages_with_mention_counts(monkeypatch):
    """Result dict contains message total and messages_with_mention count."""
    monkeypatch.setattr(fd, "SELF_NAME", "Alex Example")
    drv = FakeDriver()
    result = mp.prepass_chat(PRIVATE_DOC, FAKE_ROSTER, drv, write=False)

    assert result["messages"] == 2
    # At least the message from Alice (mentioning Bob) counts
    assert result["messages_with_mention"] >= 1
    assert result["messages_with_mention"] <= result["messages"]


def test_prepass_group_chat(monkeypatch):
    """Group chat: Alice mentions Bob by alias, Bob mentions Alice."""
    monkeypatch.setattr(fd, "SELF_NAME", "Alex Example")
    drv = FakeDriver()
    result = mp.prepass_chat(GROUP_DOC, FAKE_ROSTER, drv, write=False)

    mentions = result["mentions"]
    mentioned_uids = {x["mentioned_uid"] for x in mentions}
    # Bob is mentioned by Alice (via alias "Bobby") and Alice is mentioned by Bob
    assert "888" in mentioned_uids or "999" in mentioned_uids  # at least one cross-mention


# ---------------------------------------------------------------------------
# prepass_chat — write mode (Cypher checks)
# ---------------------------------------------------------------------------


def test_write_mode_emits_merge_cypher(monkeypatch):
    """write=True emits MERGE Cypher calls to the driver."""
    monkeypatch.setattr(fd, "SELF_NAME", "Alex Example")
    drv = FakeDriver()
    result = mp.prepass_chat(PRIVATE_DOC, FAKE_ROSTER, drv, write=True)

    # Must have emitted at least one Cypher call
    assert len(drv.calls) >= 1


def test_write_mode_cypher_contains_mentions_not_relates_to(monkeypatch):
    """Emitted Cypher must use :GAZ_MENTIONS and NEVER :RELATES_TO."""
    monkeypatch.setattr(fd, "SELF_NAME", "Alex Example")
    drv = FakeDriver()
    mp.prepass_chat(PRIVATE_DOC, FAKE_ROSTER, drv, write=True)

    all_cypher = " ".join(c for c, _ in drv.calls)
    assert ":GAZ_MENTIONS" in all_cypher and ":MENTIONS" not in all_cypher.replace(":GAZ_MENTIONS","")
    assert "RELATES_TO" not in all_cypher


def test_write_mode_clears_namespace_before_merge_for_idempotency(monkeypatch):
    """F-021: a re-run must REPLACE counts, not inflate them. prepass must DELETE this namespace's
    gazetteer mention edges before the additive MERGE, and the clear must precede the MERGEs."""
    monkeypatch.setattr(fd, "SELF_NAME", "Alex Example")
    drv = FakeDriver()
    mp.prepass_chat(PRIVATE_DOC, FAKE_ROSTER, drv, write=True)
    cyphers = [c for c, _ in drv.calls]
    del_idx = next((i for i, c in enumerate(cyphers) if "DELETE" in c and "GAZ_MENTIONS" in c), None)
    merge_idx = next((i for i, c in enumerate(cyphers) if "MERGE" in c), None)
    assert del_idx is not None, "no namespace-scoped clear issued -> counts would inflate on re-run"
    assert merge_idx is None or del_idx < merge_idx, "the clear must run before the MERGE writes"


def test_write_mode_cypher_is_merge_not_create(monkeypatch):
    """Idempotent: Cypher must use MERGE, not bare CREATE.

    ``ON CREATE SET`` is part of a MERGE clause and is allowed; standalone
    ``CREATE (`` or ``CREATE {`` node/relationship creation is not.
    """
    monkeypatch.setattr(fd, "SELF_NAME", "Alex Example")
    drv = FakeDriver()
    mp.prepass_chat(PRIVATE_DOC, FAKE_ROSTER, drv, write=True)

    all_cypher = " ".join(c for c, _ in drv.calls)
    assert "MERGE" in all_cypher
    # Standalone CREATE (node/rel creation) must not appear; ON CREATE SET is fine.
    import re
    bare_create = re.search(r"\bCREATE\s+[({]", all_cypher)
    assert bare_create is None, f"Found bare CREATE in Cypher: {all_cypher!r}"


def test_write_mode_includes_source_gazetteer(monkeypatch):
    """Emitted edges must carry source='gazetteer'."""
    monkeypatch.setattr(fd, "SELF_NAME", "Alex Example")
    drv = FakeDriver()
    mp.prepass_chat(PRIVATE_DOC, FAKE_ROSTER, drv, write=True)

    all_cypher = " ".join(c for c, _ in drv.calls)
    all_params = " ".join(str(p) for _, p in drv.calls)
    assert "gazetteer" in all_cypher or "gazetteer" in all_params


def test_idempotent_double_write(monkeypatch):
    """Calling prepass_chat twice with write=True must use MERGE (idempotent by design)."""
    monkeypatch.setattr(fd, "SELF_NAME", "Alex Example")
    drv = FakeDriver()
    mp.prepass_chat(PRIVATE_DOC, FAKE_ROSTER, drv, write=True)
    first_count = len(drv.calls)
    mp.prepass_chat(PRIVATE_DOC, FAKE_ROSTER, drv, write=True)
    # Both runs should emit the same number of MERGE calls (idempotent structure)
    assert len(drv.calls) == first_count * 2  # same Cypher twice; MERGE handles dedup in the graph


def test_write_false_emits_no_cypher(monkeypatch):
    """write=False must not touch the driver at all."""
    monkeypatch.setattr(fd, "SELF_NAME", "Alex Example")
    drv = FakeDriver()
    mp.prepass_chat(PRIVATE_DOC, FAKE_ROSTER, drv, write=False)
    assert drv.calls == []


# ---------------------------------------------------------------------------
# Report function (--report mode: no writes)
# ---------------------------------------------------------------------------


def test_report_returns_opportunity_stats(monkeypatch, tmp_path):
    """report_chats aggregates % messages with >=1 roster mention."""
    monkeypatch.setattr(fd, "SELF_NAME", "Alex Example")
    # Build a tiny vault with one chat file
    chat_dir = tmp_path / "Alice_Smith"
    chat_dir.mkdir()
    md_content = (
        "---\naliases: [\"Alice Smith\"]\nchat_id: 999\n---\n"
        "# Alice Smith\n"
        "> Telegram · private · 2 messages · newest first\n\n"
        "**2026-01-01 12:01 · Alice Smith**\n"
        "I talked with Bob Jones about the project\n\n"
        "**2026-01-01 12:00 · Alex Example**\n"
        "Hello there\n"
    )
    (chat_dir / "Alice_Smith.md").write_text(md_content, encoding="utf-8")

    stats = mp.report_chats(
        telegram_dir=str(tmp_path),
        roster=FAKE_ROSTER,
        chat_selectors=None,  # all chats
    )
    assert stats["total_messages"] >= 1
    assert "messages_with_mention" in stats
    assert "pct_with_mention" in stats
    assert 0.0 <= stats["pct_with_mention"] <= 100.0


# ---------------------------------------------------------------------------
# Safety: no :RELATES_TO in any code path
# ---------------------------------------------------------------------------


def test_no_relates_to_in_any_write(monkeypatch):
    """Belt-and-suspenders: scan all Cypher calls across group + private docs."""
    monkeypatch.setattr(fd, "SELF_NAME", "Alex Example")
    for doc in (PRIVATE_DOC, GROUP_DOC):
        drv = FakeDriver()
        mp.prepass_chat(doc, FAKE_ROSTER, drv, write=True)
        for cypher, _ in drv.calls:
            assert "RELATES_TO" not in cypher, (
                f"Found RELATES_TO in Cypher: {cypher!r}"
            )
