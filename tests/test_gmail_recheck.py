# SPDX-License-Identifier: AGPL-3.0-only
"""recheck_vault.py: the threads an older filter let into the vault, re-judged under today's rules,
and their removal from the vault and the graph, which must be exact and reversible.

The rule (the owner's): "Gmail must be for real interactions with real people, or descriptions of my
life." A bill that reached the vault before the rule existed goes; the conversation with a person at
the same company, and the bill the owner answered, stay; and a prune can be undone.
"""

import datetime as dt
import importlib.util
import json
import os
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "gmail-importer"))
import recheck_vault as rv  # noqa: E402

gb = rv.gb
ME = "alex@example.com"


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def box(monkeypatch, tmp_path):
    data, vault = tmp_path / "gmail", tmp_path / "vault"
    data.mkdir()
    vault.mkdir()
    monkeypatch.setattr(gb, "CKPT_DIR", str(data))
    monkeypatch.setattr(rv, "RECHECK_DIR", str(data / "recheck"))
    monkeypatch.setattr(rv, "PRUNED_DIR", str(data / "pruned"))
    monkeypatch.setattr(gb, "ACCOUNTS", {"main": ("MAIN", ME)})
    monkeypatch.setattr(gb, "_kinds", {"office@rental.example": "organisation",
                                       "maria@rental.example": "person"})
    monkeypatch.setattr(gb, "_KINDS_FILE", str(data / "sender-kinds.json"))
    monkeypatch.setattr(gb, "_threads", {"bill": "billing", "lease": "life"})
    monkeypatch.setattr(gb, "_THREADS_FILE", str(data / "thread-kinds.json"))
    monkeypatch.setattr(gb, "KEEP_CONTACTS", set())
    monkeypatch.setattr(gb, "LLM_AVAILABLE", False)
    monkeypatch.setattr(rv, "CONTACTS", {})

    def msg(tid, frm, subject, day, to=ME, labels=()):
        ts = int(dt.datetime.fromisoformat(f"{day}T10:00:00+00:00").timestamp() * 1000)
        return {"id": f"{tid}-{day}", "threadId": tid, "labelIds": list(labels), "internalDate": str(ts),
                "payload": {"headers": [{"name": "From", "value": frm}, {"name": "To", "value": to},
                                        {"name": "Subject", "value": subject}]}}
    org = "Rental <office@rental.example>"
    threads = {
        "bill": [msg("bill", org, "Your invoice", "2026-03-01")],                    # goes
        "lease": [msg("lease", org, "Your lease starts 1 May", "2026-03-02")],      # a life record: stays
        "maria": [msg("maria", "Maria <maria@rental.example>", "Friday?", "2026-03-01")],   # a person: stays
        "answered": [msg("answered", org, "Invoice 7", "2026-03-03"),               # the owner answered: stays
                     msg("answered", ME, "Re: Invoice 7", "2026-03-04", to="office@rental.example")],
        "spam": [msg("spam", "X <x@spam.example>", "win", "2026-03-05", labels=["SPAM"])],   # spam: goes
    }
    gb._threads["answered"] = "billing"
    os.makedirs(data / "recheck")
    with open(data / "recheck" / "main.slim.jsonl", "w") as f:
        for tid, msgs in threads.items():
            f.write(json.dumps({"id": tid, "messages": msgs}) + "\n")
    path = {"bill": "Gmail/main/Rental/Rental (2026).md", "lease": "Gmail/main/Rental/Rental (2026).md",
            "answered": "Gmail/main/Rental/Rental (2026).md", "maria": "Gmail/main/Maria/Maria (2026).md",
            "spam": "Gmail/main/X/X (2026).md"}
    email = {"bill": "office@rental.example", "lease": "office@rental.example", "answered": "office@rental.example",
             "maria": "maria@rental.example", "spam": "x@spam.example"}
    with open(data / "sections.main.jsonl", "w") as f:
        for tid, msgs in threads.items():
            day = dt.datetime.fromtimestamp(int(msgs[-1]["internalDate"]) / 1000, dt.timezone.utc)
            md = "\n".join(f"**{dt.datetime.fromtimestamp(int(m['internalDate']) / 1000, dt.timezone.utc):%Y-%m-%d %H:%M}"
                           f" · someone**  \n\ntext\n" for m in msgs)
            f.write(json.dumps({"path": path[tid], "kind": "person", "title": tid, "subject": gb.headers(msgs[0])["subject"],
                                "people": tid, "email": email[tid], "emails": [email[tid]], "account": ME,
                                "ts": int(day.timestamp()), "tid": tid, "n": len(msgs), "md": md}) + "\n")
    open(data / "dropped.main.jsonl", "w").write(json.dumps({"tid": "old", "reason": "calendar"}) + "\n")
    gb.assemble("main", str(vault), str(data / "sections.main.jsonl"))
    return data, vault


def test_recheck_finds_exactly_the_bill_and_the_spam(box):
    flips, stats = rv.recheck("main", str(box[1]))
    assert {f["tid"]: f["reason"] for f in flips} == {"bill": "billing or receipt", "spam": "spam or trash"}
    assert stats == {"kept": 3, "dropped": 2}


def test_graph_episodes_go_only_when_nothing_else_that_day_stays(box):
    flips, _ = rv.recheck("main", str(box[1]))
    bill = next(f for f in flips if f["tid"] == "bill")
    assert bill["graph_email"] == "office@rental.example"
    assert bill["episodes_alone"] == ["2026-03-01"]          # nothing else from Rental that day
    alone, shared = rv.episode_keys(flips, "main")
    assert ("gmail_office_rental_example", "2026-03-01", ME) in alone and not shared


def test_a_shared_day_is_left_alone(box):
    """The lease (kept) also has a message on the bill's day: that day's episode holds mail that
    stays, so it is listed, not deleted."""
    sec = rv.load_sections("main")
    sec["lease"]["md"] += "\n**2026-03-01 11:00 · Rental**  \n\nmore\n"
    with open(os.path.join(gb.CKPT_DIR, "sections.main.jsonl"), "w") as f:
        for r in sec.values():
            f.write(json.dumps(r) + "\n")
    flips, _ = rv.recheck("main", str(box[1]))
    bill = next(f for f in flips if f["tid"] == "bill")
    assert bill["episodes_alone"] == [] and bill["episodes_shared"] == ["2026-03-01"]
    alone, shared = rv.episode_keys(flips, "main")
    assert ("gmail_office_rental_example", "2026-03-01", ME) in shared


def test_prune_is_a_dry_run_by_default(box):
    data, vault = box
    before = (data / "sections.main.jsonl").read_text()
    rv.prune("main", str(vault), apply=False, graph=False)
    assert (data / "sections.main.jsonl").read_text() == before
    assert not (data / "pruned").exists()


def test_prune_and_restore_round_trip(box):
    data, vault = box
    note = vault / "Gmail/main/Rental/Rental (2026).md"
    spam_note = vault / "Gmail/main/X/X (2026).md"
    before_sections = rv.load_sections("main")
    before_note = note.read_text()
    assert "Your invoice" in before_note and spam_note.exists()

    rv.prune("main", str(vault), apply=True, graph=False)
    assert set(rv.load_sections("main")) == {"lease", "maria", "answered"}
    assert "Your invoice" not in note.read_text() and "Your lease" in note.read_text()
    assert not spam_note.exists()                             # a note with no thread left is moved out
    drops = [json.loads(x) for x in (data / "dropped.main.jsonl").read_text().splitlines()]
    assert {(d["tid"], d["reason"]) for d in drops if d.get("pruned")} == \
        {("bill", "billing or receipt"), ("spam", "spam or trash")}
    bak = next((data / "pruned").iterdir())
    assert (bak / "notes/Gmail/main/X/X (2026).md").exists()

    rv.restore(str(bak), apply=True)
    assert rv.load_sections("main") == before_sections
    assert note.read_text() == before_note and spam_note.exists()
    drops = [json.loads(x) for x in (data / "dropped.main.jsonl").read_text().splitlines()]
    assert drops == [{"tid": "old", "reason": "calendar"}]    # the prune's drop lines are gone again


def test_only_verdicts_that_change_the_outcome_are_asked(box):
    gb._kinds.pop("office@rental.example")
    gb._kinds.pop("maria@rental.example")
    need, _ = rv.senders_needed("main", rv.load_slim("main"))
    # "answered": the owner wrote, kept whatever office@ is... but "bill" and "lease" need office@;
    # maria's own thread needs maria's verdict; the spam thread is out before any verdict
    assert need == {"office@rental.example", "maria@rental.example"}
    gb._kinds["maria@rental.example"] = "person"
    gb._kinds["office@rental.example"] = "organisation"
    assert rv.senders_needed("main", rv.load_slim("main"))[0] == set()


# --------------------------- the graph tool ---------------------------

pe = _load("graph-tools/prune_episodes.py", "prune_episodes_t")


def test_episode_names_are_read_with_their_day_and_account():
    sd = "Participants: … Gmail conversation (account: alex@example.com) on 2026-03-01."
    assert pe.episode_key("Telegram · Rental · 2026-03-01", sd) == ("2026-03-01", ME)
    assert pe.episode_key("Telegram · Rental · 2026-03-01 (2/3)", sd) == ("2026-03-01", ME)
    assert pe.episode_key("Telegram · Rental · 2026-03-01 (cont.)", sd) == ("2026-03-01", ME)
    assert pe.episode_key("Telegram · Rental · 2026-03-01 (cont. 1/2)", sd) == ("2026-03-01", ME)
    assert pe.episode_key("Telegram · Rental · 2026-03-01", "Telegram chat") is None
    rows = [{"uuid": "a", "group_id": "gmail_x", "name": "Telegram · X · 2026-03-01", "source_description": sd},
            {"uuid": "b", "group_id": "gmail_x", "name": "Telegram · X · 2026-03-02", "source_description": sd},
            {"uuid": "c", "group_id": "gmail_x", "name": "Telegram · X · 2026-03-01",
             "source_description": sd.replace(ME, "other@example.com")},
            {"uuid": "d", "group_id": "gmail_y", "name": "Telegram · X · 2026-03-01", "source_description": sd}]
    assert pe.select(rows, [{"group_id": "gmail_x", "day": "2026-03-01", "account": ME}]) == ["a"]


def test_backup_values_keep_their_types():
    v = {"created_at": dt.datetime(2026, 3, 1, 10, 0, tzinfo=dt.timezone.utc), "valid_at": dt.datetime(2026, 3, 1),
         "on": dt.date(2026, 3, 1), "episodes": ["a", "b"], "emb": [0.5, -1.25], "n": 3}
    assert pe.from_json(json.loads(json.dumps(pe.to_json(v)))) == v
