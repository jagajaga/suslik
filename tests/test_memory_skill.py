# SPDX-License-Identifier: AGPL-3.0-only
"""The bot's memory rules (openclaw/skills/suslik-memory) and the `ask` tool's own instructions: the pieces the owner
saw missing on 2026-12-05. The bot didn't know its own architecture, named tools in its answers, searched in one
language, and saved sensitive derived facts without asking."""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL = (ROOT / "openclaw" / "skills" / "suslik-memory" / "SKILL.md").read_text(encoding="utf-8")
FLAT = " ".join(SKILL.split())


def _section(title):
    m = re.search(rf"^## {re.escape(title)}\n(.*?)(?=^## |\Z)", SKILL, re.S | re.M)
    assert m, title
    return " ".join(m.group(1).split())


def test_frontmatter_names_it_and_hides_it_from_the_user():
    head = SKILL.split("---")[1]
    assert "name: suslik-memory" in head and "user-invocable: false" in head


def test_it_states_its_own_architecture_plainly():
    arch = _section("What you have (say this plainly when he asks \"how do you remember?\" or \"do you use X?\")")
    for must in ("Graphiti", "Memgraph", "people registry", "diary", "Gmail", "WhatsApp", "Telegram", "Memory page"):
        assert must in arch, must
    assert "check the config" in FLAT          # ... and is told not to say that


def _named_languages(text):
    """The languages `text` names, by their English names in CLDR (babel): the bot's rules must name none, because
    which languages to search in comes from each user's own records (rawindex.language_groups)."""
    from babel import Locale
    names = {n for n in Locale("en").languages.values() if len(n) > 3}
    return sorted(n for n in names if re.search(rf"\b{re.escape(n)}\b", text))


def test_answers_search_in_all_the_owners_languages_and_cite_sources():
    ans = _section("Answering a question about his life")
    assert "every language his records are written in" in ans and "`terms`" in ans and "passages" in ans
    assert "every pack starts by naming them" in ans and "call `ask` again" in ans
    assert "source" in ans
    assert _named_languages(SKILL) == []


def test_answers_never_name_tools_or_engines():
    talk = _section("How to talk about it")
    assert "Never name tools" in talk and "email, chats, notes and diary" in talk


def test_sensitive_facts_are_asked_with_a_save_edit_skip_card():
    save = _section("Saving facts to memory")
    for cat in ("residence", "health", "money", "plans", "relationships"):
        assert cat in save, cat
    assert "suslik_card" in save and all(f'label: "{b}"' in save for b in ("Save", "Edit", "Skip"))
    assert "exact fact text" in save and "source_description" in save
    # the option id the skill gives the Save button is the one the gate in code accepts (suslik/src/memory-gate.js)
    gate = (ROOT / "suslik" / "src" / "memory-gate.js").read_text(encoding="utf-8")
    assert '{id: "save"' in save and "const SAVE_ID_RE = /^save(?:$|[:_.-])/i;" in gate


def test_the_ask_tool_asks_for_terms_in_every_language_of_the_records():
    tree = ast.parse((ROOT / "graph-tools" / "server.py").read_text(encoding="utf-8"))
    ask = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "ask")
    doc = " ".join(ast.get_docstring(ask).split())
    assert "in EVERY language his records are written in" in doc and "PASSAGES" in doc
    assert "naming the languages of his records" in doc
    assert _named_languages(doc) == []


def test_the_skill_and_the_ask_tool_both_ask_for_guessed_answers():
    ans = _section("Answering a question about his life")
    server = " ".join((ROOT / "graph-tools" / "server.py").read_text(encoding="utf-8").split())
    assert "`guesses`" in ans and "never evidence" in ans
    assert "`guesses`: ALWAYS pass 3" in server and "guesses=guesses" in server and "never evidence" in server


def test_the_language_guard_can_fail():
    assert _named_languages("queries in German and Japanese") == ["German", "Japanese"]


def test_every_pack_says_to_look_further_before_saying_it_is_not_there():
    """The bot reads the pack each time and this skill seldom, so the rule is on the pack (2026-12-26)."""
    text = (ROOT / "graph-tools" / "ask.py").read_text(encoding="utf-8")
    assert "               BEFORE_ANSWERING]" in text and "is not missing yet" in text
    assert "If something is missing, say so" not in text
    server = (ROOT / "graph-tools" / "server.py").read_text(encoding="utf-8")
    for tool in ("search_messages", "read_messages"):       # what it is told to use is there
        assert tool in text and f"def {tool}(" in server, tool
    assert "is no sign that it isn't in his records" in _section("Answering a question about his life")


def test_a_tool_that_returns_text_sends_it_once():
    """Without structured_output=False the server sends a text twice, and the bot reads both copies."""
    tree = ast.parse((ROOT / "graph-tools" / "server.py").read_text(encoding="utf-8"))
    tools = [(f, d) for f in tree.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) for d in f.decorator_list
             if isinstance(d, ast.Call) and ast.unparse(d.func) == "mcp.tool" and ast.unparse(f.returns) == "str"]
    assert len(tools) > 10
    assert [f.name for f, d in tools if "structured_output=False" not in ast.unparse(d)] == []
