# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/bootstrap_budget.py: the size trigger, the section splitter, the no-loss check, and a nightly run
end to end in a scratch workspace (gateway, live-call status, Claude and notifications faked)."""
import json
import os
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import bootstrap_budget as bb  # noqa: E402
import healthcheck as hc  # noqa: E402

SPEC = bb.Spec("AGENTS.md", limit=4000, budget=3200, to_skills=True)
RED_LINES = lambda s: s.heading == "## Red Lines"        # noqa: E731  (what Claude would call always-on)


def section(title: str, n: int, word: str = "rule") -> str:
    body = " ".join(f"{word}{i}" for i in range(n))
    return f"## {title}\n\n{body}\n\n"


def agents(*parts: str) -> str:
    return "# AGENTS.md - Your Workspace\n\nThis folder is home.\n\n" + "".join(parts)


# ----------------------------------------------------------------------------- size trigger

def test_trigger_counts_characters_not_bytes():
    spec = bb.Spec("AGENTS.md", limit=125, budget=100, to_skills=True)
    cyrillic = "ж" * 100                      # 100 characters, 200 bytes
    assert not bb.over_budget(cyrillic, spec)
    assert bb.over_budget(cyrillic + "ж", spec)


def test_trigger_is_strictly_above_the_budget():
    spec = bb.Spec("AGENTS.md", limit=125, budget=100, to_skills=True)
    assert not bb.over_budget("x" * 100, spec)
    assert bb.over_budget("x" * 101, spec)


def test_within_budget_moves_nothing():
    text = agents(section("Slack", 120))
    assert len(text) <= SPEC.budget
    assert bb.choose_sections(text, SPEC) == []


def test_over_budget_moves_longest_unpinned_until_under_target():
    text = agents(section("Red Lines", 80), section("Slack", 200), section("Inbox digest", 480),
                  section("Heartbeats", 320))
    assert len(text) > SPEC.budget
    chosen = bb.choose_sections(text, SPEC, RED_LINES)
    assert "## Red Lines" not in [s.heading for s in chosen]                  # always on
    moves = [bb.Move("AGENTS.md", s, f"skills/{bb.slug(s.heading)}/SKILL.md", bb.slug(s.heading), True, "d")
             for s in chosen]
    assert len(bb.apply_pointers(text, moves, "2026-11-25")) <= SPEC.target


def test_the_longest_goes_first_and_no_more_than_needed():
    text = agents(section("Red Lines", 80), section("Slack", 200), section("Inbox digest", 480))
    assert SPEC.budget < len(text) < SPEC.budget + 2800
    asked = []
    assert [s.heading for s in bb.choose_sections(text, SPEC, lambda s: asked.append(s.heading))] == ["## Inbox digest"]
    assert asked == ["## Inbox digest"]                   # Claude is asked only about what is needed


def test_it_goes_past_the_budget_down_to_the_target():
    """Just under the budget is not enough: it would be over again after one more rule."""
    inbox, heartbeats = section("Inbox digest", 480), section("Heartbeats", 120)
    probe = agents(section("Red Lines", 1), inbox, heartbeats)
    saving = len(inbox) - len(bb.pointer_section(bb.split_sections(probe)[2], "x" * 60, "2000-01-01", "x" * 200))
    filler = "x" * (SPEC.target + 100 + saving - len(probe))      # after moving Inbox: target + ~100 < budget
    text = agents(section("Red Lines", 1) + filler + "\n\n", inbox, heartbeats)
    assert len(text) > SPEC.budget
    assert [s.heading for s in bb.choose_sections(text, SPEC, RED_LINES)] == ["## Inbox digest", "## Heartbeats"]


def test_pinned_pointer_and_small_sections_stay():
    text = agents(section("Paying", 800) + bb.KEEP_MARK + "\n\n", section("Slack", 40),
                  "## Cards\n" + bb.pointer_line("/x/skills/c/SKILL.md", "2026-01-01") + "\n" + "z" * 8000 + "\n\n",
                  section("System events are not messages", 1200))
    assert bb.choose_sections(text, SPEC, lambda s: s.heading == "## System events are not messages") == []


def test_always_on_is_asked_once_per_heading_and_unknown_stays(monkeypatch):
    sec = bb.split_sections(agents(section("Travel", 100)))[1]
    answers = ['{"always_on": false}']
    monkeypatch.setattr(bb, "ask_claude_keep", lambda s, src: answers.pop(0))
    cache = {}
    assert bb.always_on(sec, "AGENTS.md", cache, True) is False
    assert bb.always_on(sec, "AGENTS.md", cache, True) is False          # remembered: not asked again
    assert cache == {"AGENTS.md: Travel": False}
    monkeypatch.setattr(bb, "ask_claude_keep", lambda s, src: None)      # no answer: it stays, not remembered
    assert bb.always_on(sec, "AGENTS.md", {}, True) is True
    monkeypatch.setattr(bb, "ask_claude_keep", lambda s, src: '{"always_on": "maybe"}')
    assert bb.always_on(sec, "AGENTS.md", {}, True) is True
    assert bb.always_on(sec, "AGENTS.md", {}, False) is False           # --no-llm: the operator decided


def test_keep_verdict_is_validated():
    assert bb.parse_keep('{"always_on": true}') is True
    assert bb.parse_keep('ok: {"always_on": false}') is False
    assert bb.parse_keep('{"always_on": 1}') is None
    assert bb.parse_keep("[]") is None and bb.parse_keep("") is None


def test_top_level_parts_and_marked_sections_never_move():
    text = "# TOOLS.md - Local Notes\n\n" + "t " * 3000 + "\n\n" + agents(section("X", 900) + bb.KEEP_MARK + "\n")
    assert bb.choose_sections(text, SPEC) == []


# ----------------------------------------------------------------------------- splitter

def test_sections_join_back_to_the_file_and_ignore_fenced_headings():
    text = agents(section("A", 12), "## B\n```markdown\n## not a heading\n# nor this\n```\nend\n", section("C", 8))
    secs = bb.split_sections(text)
    assert "".join(s.text for s in secs) == text
    assert [s.heading for s in secs] == ["# AGENTS.md - Your Workspace", "## A", "## B", "## C"]


def test_pointer_keeps_the_heading_and_one_line():
    text = agents(section("Slack (owner, 2026-11-18)", 400), section("Red Lines", 20))
    s = [s for s in bb.split_sections(text) if s.heading.startswith("## Slack")][0]
    out = bb.apply_pointers(text, [bb.Move("AGENTS.md", s, "skills/slack-x/SKILL.md", "slack-x")], "2026-11-25")
    assert "## Slack (owner, 2026-11-18)\n→ Moved verbatim to `/home/node/.openclaw/workspace/skills/slack-x/SKILL.md`" in out
    assert out.endswith(section("Red Lines", 20))
    assert "rule99" not in out


# ----------------------------------------------------------------------------- no-loss check

def plan(text: str):
    moves = []
    for s in bb.choose_sections(text, SPEC, RED_LINES):
        name = bb.slug(s.heading)
        moves.append(bb.Move("AGENTS.md", s, f"skills/{name}/SKILL.md", name, True, "desc"))
    return moves


def built(tmp_path, monkeypatch, text, existing=None):
    monkeypatch.setattr(bb, "WORKSPACE", str(tmp_path))
    for rel, body in (existing or {}).items():
        os.makedirs(os.path.dirname(tmp_path / rel), exist_ok=True)
        (tmp_path / rel).write_text(body, encoding="utf-8")
    moves = plan(text)
    before, after = bb.build(moves, {"AGENTS.md": text}, "2026-11-25")
    return moves, before, after


TEXT = agents(section("Red Lines", 240), section("Inbox digest", 600, "письмо"), section("Heartbeats", 480))


def test_a_clean_split_passes(tmp_path, monkeypatch):
    moves, before, after = built(tmp_path, monkeypatch, TEXT)
    assert moves and bb.verify(before, after, moves) == []
    assert len(after["AGENTS.md"]) < len(TEXT)


def test_appending_to_an_existing_skill_passes(tmp_path, monkeypatch):
    old = "---\nname: inbox-digest\ndescription: \"x\"\n---\n\nold rule\n"
    moves, before, after = built(tmp_path, monkeypatch, TEXT, {"skills/inbox-digest/SKILL.md": old})
    assert after["skills/inbox-digest/SKILL.md"].startswith(old.rstrip("\n"))
    assert bb.verify(before, after, moves) == []


def test_a_moved_section_missing_from_its_skill_fails(tmp_path, monkeypatch):
    moves, before, after = built(tmp_path, monkeypatch, TEXT)
    dest = moves[0].dest
    after[dest] = after[dest].replace("письмо7 ", "письмо7  ")
    assert any("byte for byte" in e for e in bb.verify(before, after, moves))


def test_a_lost_paragraph_fails(tmp_path, monkeypatch):
    moves, before, after = built(tmp_path, monkeypatch, TEXT)
    after["AGENTS.md"] = after["AGENTS.md"].replace("This folder is home.", "This folder is hom.")
    assert any("paragraph is missing" in e for e in bb.verify(before, after, moves))


def test_an_existing_skill_that_lost_text_fails(tmp_path, monkeypatch):
    old = "---\nname: inbox-digest\ndescription: \"x\"\n---\n\nold rule\n"
    moves, before, after = built(tmp_path, monkeypatch, TEXT, {"skills/inbox-digest/SKILL.md": old})
    after["skills/inbox-digest/SKILL.md"] = after["skills/inbox-digest/SKILL.md"].replace("old rule\n", "")
    errors = bb.verify(before, after, moves)
    assert any("existing text changed" in e for e in errors)


def test_a_missing_pointer_fails(tmp_path, monkeypatch):
    moves, before, after = built(tmp_path, monkeypatch, TEXT)
    after["AGENTS.md"] = after["AGENTS.md"].replace(bb.POINTER_PREFIX, "→ moved to `")
    assert any("no pointer" in e for e in bb.verify(before, after, moves))


def test_a_source_that_did_not_shrink_fails(tmp_path, monkeypatch):
    moves, before, after = built(tmp_path, monkeypatch, TEXT)
    after["AGENTS.md"] = TEXT + after["AGENTS.md"]
    assert any("did not shrink" in e for e in bb.verify(before, after, moves))


def test_a_source_that_lost_a_duplicate_paragraph_fails(tmp_path, monkeypatch):
    text = TEXT.replace("This folder is home.\n\n", "This folder is home.\n\nThis folder is home.\n\n")
    moves, before, after = built(tmp_path, monkeypatch, text)
    after["AGENTS.md"] = after["AGENTS.md"].replace("This folder is home.\n\n", "", 1)
    assert any("as it was" in e for e in bb.verify(before, after, moves))


def test_a_deleted_file_fails(tmp_path, monkeypatch):
    old = "---\nname: inbox-digest\ndescription: \"x\"\n---\n\nold rule\n"
    moves, before, after = built(tmp_path, monkeypatch, TEXT, {"skills/inbox-digest/SKILL.md": old})
    del after["skills/inbox-digest/SKILL.md"]
    assert any("is gone" in e for e in bb.verify(before, after, moves))


def test_discovery_requires_every_skill_eligible_and_visible():
    ok = {"a": {"eligible": True, "modelVisible": True}, "b": {"eligible": True, "modelVisible": True}}
    assert bb.discovery_errors(ok, {"a", "b"}) == []
    assert bb.discovery_errors({**ok, "b": {"eligible": True, "modelVisible": False}}, {"a", "b"})
    assert bb.discovery_errors({"a": ok["a"]}, {"a", "b"})
    assert bb.discovery_errors(None, {"a"})


def test_model_choice_is_validated():
    existing, taken = {"inbox-digest"}, {"inbox-digest", "payments", "slack"}
    assert bb.parse_choice('{"skill": "inbox-digest"}', existing, taken) == ("inbox-digest", False, "")
    assert bb.parse_choice('Sure: {"new": "travel-rules", "description": "Trips."}', existing, taken) == \
        ("travel-rules", True, "Trips.")
    assert bb.parse_choice('{"skill": "nope"}', existing, taken) is None
    assert bb.parse_choice('{"new": "payments", "description": "x"}', existing, taken) is None   # would shadow
    assert bb.parse_choice('{"new": "Bad Name", "description": "x"}', existing, taken) is None
    assert bb.parse_choice("not json", existing, taken) is None


def test_an_unusable_choice_is_asked_again_once_then_named_after_the_heading(monkeypatch):
    sec = bb.split_sections(agents(section("Google rules", 100)))[1]
    answers = iter(['{"skill": "google-actions"}', '{"new": "google-rules-x", "description": "Google."}'])
    monkeypatch.setattr(bb, "ask_claude", lambda *a, **k: next(answers))
    assert bb.destination(sec, {}, {}, {"google-actions"}, {}, True)[:3] == ("google-rules-x", True, "Google.")
    monkeypatch.setattr(bb, "ask_claude", lambda *a, **k: '{"skill": "google-actions"}')
    assert bb.destination(sec, {}, {}, {"google-actions"}, {}, True)[:2] == ("google-rules", True)


# ----------------------------------------------------------------------------- a nightly run

@pytest.fixture
def night(tmp_path, monkeypatch):
    ws, state = tmp_path / "workspace", tmp_path / "state"
    ws.mkdir()
    (tmp_path / "openclaw.json").write_text(json.dumps({"agents": {"defaults": {"bootstrapMaxChars": 4000}}}))
    calls = types.SimpleNamespace(notified=[], alerted=[], listed=0, live=0, visible=True)
    monkeypatch.setattr(bb, "WORKSPACE", str(ws))
    monkeypatch.setattr(bb, "OPENCLAW_JSON", str(tmp_path / "openclaw.json"))
    monkeypatch.setattr(bb, "STATE_DIR", str(state))
    monkeypatch.setattr(bb, "STATUS_FILE", str(state / "status.json"))
    monkeypatch.setattr(bb, "LOCK_FILE", str(state / "lock"))
    monkeypatch.setattr(bb, "BACKUP_STATUS", str(state / "backup.json"))
    monkeypatch.setattr(bb, "BACKUP_ROOT", str(ws / "backups" / "bootstrap-budget"))
    monkeypatch.setattr(bb, "live_calls", lambda: calls.live)
    monkeypatch.setattr(bb, "ask_claude", lambda *a, **k: None)
    monkeypatch.setattr(bb, "ask_claude_keep", lambda s, src: json.dumps({"always_on": s.heading == "## Red Lines"}))
    monkeypatch.setattr(bb, "notify_owner", lambda t, b: calls.notified.append(b) or True)
    monkeypatch.setattr(bb, "alert", lambda m: calls.alerted.append(m))
    monkeypatch.setattr(bb.time, "sleep", lambda s: None)

    def skills():
        calls.listed += 1
        out = {"payments": {"eligible": True, "modelVisible": True}}
        for d in (os.listdir(ws / "skills") if (ws / "skills").exists() else []):
            out[d] = {"eligible": True, "modelVisible": calls.visible}
        return out
    monkeypatch.setattr(bb, "gateway_skills", skills)
    return types.SimpleNamespace(ws=ws, state=state, calls=calls)


def args(**kw):
    return types.SimpleNamespace(dry_run=False, wait=0, no_llm=False, **kw)


def tree(ws) -> dict:
    return {os.path.relpath(os.path.join(d, f), ws): open(os.path.join(d, f), encoding="utf-8").read()
            for d, _, fs in os.walk(ws) for f in fs if "backups" not in d and ".bak-" not in f}


def test_run_moves_verbatim_notifies_once_then_does_nothing(night):
    (night.ws / "AGENTS.md").write_text(TEXT, encoding="utf-8")
    assert bb.run(args()) == 0
    after = (night.ws / "AGENTS.md").read_text(encoding="utf-8")
    assert len(after) <= 3200 and "## Inbox digest\n→ Moved verbatim to" in after
    skill = (night.ws / "skills" / "inbox-digest" / "SKILL.md").read_text(encoding="utf-8")
    assert section("Inbox digest", 600, "письмо").rstrip("\n") in skill and skill.startswith("---\nname: inbox-digest\n")
    assert len(night.calls.notified) == 1 and "AGENTS.md: " in night.calls.notified[0]
    st = json.loads((night.state / "status.json").read_text())
    assert st["result"] == "changed" and st["history"]["Inbox digest"] == "inbox-digest"
    assert (night.ws / "AGENTS.md.bak-{}-budget".format(st["backup"].split("/")[-1][:8])).read_text(encoding="utf-8") == TEXT
    assert bb.run(args()) == 0                       # now within budget: silent
    assert len(night.calls.notified) == 1
    assert json.loads((night.state / "status.json").read_text())["result"] == "ok"


def test_run_waits_out_a_live_call_and_defers(night):
    (night.ws / "AGENTS.md").write_text(TEXT, encoding="utf-8")
    night.calls.live = 1
    assert bb.run(args()) == 0
    assert (night.ws / "AGENTS.md").read_text(encoding="utf-8") == TEXT
    assert json.loads((night.state / "status.json").read_text())["result"] == "deferred"
    assert night.calls.notified == [] and not (night.ws / "skills").exists()


def test_run_defers_when_it_cannot_tell_about_live_calls(night):
    (night.ws / "AGENTS.md").write_text(TEXT, encoding="utf-8")
    night.calls.live = None
    assert bb.run(args()) == 0
    assert (night.ws / "AGENTS.md").read_text(encoding="utf-8") == TEXT


def test_run_restores_everything_when_the_gateway_does_not_see_the_skill(night):
    (night.ws / "AGENTS.md").write_text(TEXT, encoding="utf-8")
    old = "---\nname: heartbeats\ndescription: \"x\"\n---\n\nold rule\n"
    os.makedirs(night.ws / "skills" / "heartbeats")
    (night.ws / "skills" / "heartbeats" / "SKILL.md").write_text(old, encoding="utf-8")
    before = tree(night.ws)
    night.calls.visible = False
    assert bb.run(args()) == 1
    assert tree(night.ws) == before
    assert night.calls.notified == [] and len(night.calls.alerted) == 1
    assert json.loads((night.state / "status.json").read_text())["result"] == "failed"


def test_private_files_overflow_into_memory_not_skills(night):
    (night.ws / "AGENTS.md").write_text(agents(section("Slack", 40)), encoding="utf-8")
    user = "# USER.md\n\n" + section("Work", 80) + section("Details for orders and forms", 560)
    (night.ws / "USER.md").write_text(user, encoding="utf-8")      # USER.md: its own 4,000, budget 3,600
    assert bb.run(args()) == 0
    moved = (night.ws / "memory" / "overflow" / "USER-details-for-orders-and-forms.md").read_text(encoding="utf-8")
    assert section("Details for orders and forms", 560).rstrip("\n") in moved
    assert not (night.ws / "skills").exists()


# ----------------------------------------------------------------------------- the health monitor's guard

def test_monitor_alerts_above_38000_of_40000():
    keys = lambda sizes: [(p.key, p.severity) for p in hc.bootstrap_problems(sizes, 40_000, 60_000, {}, 0)]
    assert keys({"AGENTS.md": 38_000}) == []
    assert keys({"AGENTS.md": 38_001}) == [("bootstrap:AGENTS.md", "warn")]
    assert keys({"AGENTS.md": 40_001}) == [("bootstrap:AGENTS.md", "critical")]
    assert keys({"USER.md": 3_801}) == [("bootstrap:USER.md", "warn")]          # USER.md's own 4,000 cap
    assert keys({"AGENTS.md": 28_500, "MEMORY.md": 28_500}) == []
    assert keys({"AGENTS.md": 28_501, "MEMORY.md": 28_500}) == [("bootstrap:total", "warn")]
    assert keys({"AGENTS.md": 30_001, "MEMORY.md": 30_000}) == [("bootstrap:total", "critical")]


def test_monitor_reports_a_failed_or_stuck_nightly_split():
    ps = hc.bootstrap_problems({}, 40_000, 60_000, {"result": "failed", "reason": "x"}, 0)
    assert [(p.key, p.alert) for p in ps] == [("bootstrap:budget-job", True)]
    ps = hc.bootstrap_problems({}, 40_000, 60_000, {"result": "stuck"}, 0)
    assert [(p.key, p.alert) for p in ps] == [("bootstrap:budget-job", False)]


def test_live_agents_md_is_under_the_alert_line():
    """On the host: the real file (the public tree has none)."""
    path = os.path.join(hc.OPENCLAW_DIR, "workspace", "AGENTS.md")
    if not os.path.exists(path):
        pytest.skip("no assistant workspace in this checkout")
    max_chars, _ = hc.bootstrap_limits(hc.load_json(os.path.join(hc.OPENCLAW_DIR, "openclaw.json")))
    with open(path, encoding="utf-8") as f:
        assert len(f.read()) <= max_chars * hc.BOOTSTRAP_ALERT_SHARE


def test_gateway_skills_asks_the_gateway_to_rescan_first(monkeypatch):
    """skills.status answers from the gateway's last scan unless asked to rescan: the skill a split had just written was
    not listed, and every nightly split from 4 Dec 2026 failed and rolled back."""
    seen = []

    def sh(argv, timeout=60):
        seen.append(argv)
        out = json.dumps({"skills": [{"name": "vault-notes-search", "eligible": True, "modelVisible": True}]})
        return types.SimpleNamespace(returncode=0, stdout="log line\n" + out, stderr="")
    monkeypatch.setattr(bb, "sh", sh)
    assert bb.gateway_skills() == {"vault-notes-search": {"name": "vault-notes-search", "eligible": True, "modelVisible": True}}
    argv = seen[0]
    assert argv[argv.index("skills.status") + 1] == "--params"
    params = json.loads(argv[argv.index("--params") + 1])
    assert params == {"agentId": "main", "refresh": True}
