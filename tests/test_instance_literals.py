# SPDX-License-Identifier: AGPL-3.0-only
"""Values that used to be literals in running code and now come from rule files:
the assistant's own chat (config/rules/own_chat.json), the folders of the owner's own writing
(notes_folders.json) and the words of this installation's chat titles (chat_titles.json).
With only the *.example.json files — a new installation — every one of them is neutral."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def load(script):
    spec = importlib.util.spec_from_file_location(script.replace("-", "_").replace(".py", ""), ROOT / "scripts" / script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_graph_tools_take_the_own_chat_and_writing_folders_from_the_rules():
    # read now, under this run's rules: another test may have imported them under its own settings
    # (test_sealed_units_routes.py imports graph-tools/server.py with GRAPH_TOOLS_ASK_SKIP_DIRS empty)
    for name in ("ask", "engine"):
        sys.modules.pop(name, None)
    import ask
    import engine
    assert ask.SKIP_DIRS == ("Telegram/Мой_Ассистент/",)
    assert ask.DIARY_DIRS == ("Дневник", "Daily", "Zine")
    assert engine.ASSISTANT_NAMESPACES == {"tg_100000009"}


@pytest.mark.parametrize("script", ["infer-aliases.py", "infer-fullnames.py"])
def test_group_titles_generic_marks_and_instance_words(script):
    rx = load(script).GROUP_RE
    for title in ("Клуб любителей", "Monday Standup", "team #1", 'the "crew"', "a | b", "trip 2024"):
        assert rx.search(title), title
    for title in ("Иван Петров", "Anna", "Standing", "Алекс Клубов".replace("Клуб", "Кулб")):
        assert not rx.search(title), title


@pytest.mark.parametrize("script", ["build-roster.py", "resolve-aliases.py"])
def test_label_words_lower_the_score_of_a_display_name(script):
    mod = load(script)
    score = getattr(mod, "score", None) or mod.score_name
    mod = type("M", (), {"score": staticmethod(score)})
    assert mod.score("Иван Петров") > mod.score("Иван Клуб")          # an instance label word
    assert mod.score("Иван Петров") > mod.score("Иван | bot")         # a mark no name is written with
    assert mod.score("Иван Петров") > mod.score("Иван 🎬")
    assert mod.score("Иван Петров") > mod.score("Иван 2")
    assert mod.score("Иван Петров") == mod.score("Пётр Иванов")


def test_a_new_installation_has_neutral_values(tmp_path):
    """Only the example rule files: no folder is skipped, no namespace is the assistant's, the
    title patterns are the generic ones, and nothing fails for want of a file."""
    rules = tmp_path / "rules"
    rules.mkdir()
    for p in (ROOT / "config" / "rules").glob("*.example.json"):
        shutil.copy(p, rules / p.name)
    env = {**os.environ, "MYBOT_RULES_DIR": str(rules)}
    env.pop("GRAPH_TOOLS_ASK_SKIP_DIRS", None); env.pop("GRAPH_TOOLS_ASSISTANT_NS", None)
    code = (
        "import sys, json, importlib.util\n"
        f"sys.path[:0] = [{str(ROOT / 'graph-tools')!r}, {str(ROOT / 'config')!r}]\n"
        "import ask, engine\n"
        "def load(n):\n"
        f"    s = importlib.util.spec_from_file_location('m', {str(ROOT / 'scripts')!r} + '/' + n)\n"
        "    m = importlib.util.module_from_spec(s); s.loader.exec_module(m); return m\n"
        "print(json.dumps([list(ask.SKIP_DIRS), list(ask.DIARY_DIRS), sorted(engine.ASSISTANT_NAMESPACES),\n"
        "    load('infer-aliases.py').GROUP_RE.pattern, load('build-roster.py')._LABEL_RE.pattern,\n"
        "    load('resolve-aliases.py')._LABEL_RE.pattern, load('infer-fullnames.py').GROUP_RE.pattern]))\n")
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-1500:]
    skip, diary, ns, group, label_roster, label_aliases, group_full = json.loads(r.stdout.strip().splitlines()[-1])
    assert skip == [] and ns == [] and diary == ["Diary", "Daily"]
    assert group == group_full == '#|"|\\||\\d{4}'
    assert label_roster == label_aliases == "[^\\w\\s'’-]|\\d"


def test_environment_still_overrides_for_one_run(tmp_path):
    env = {**os.environ, "GRAPH_TOOLS_ASK_SKIP_DIRS": "A/, B/", "GRAPH_TOOLS_ASSISTANT_NS": "tg_1,tg_2"}
    code = (f"import sys; sys.path[:0] = [{str(ROOT / 'graph-tools')!r}, {str(ROOT / 'config')!r}]\n"
            "import ask, engine; print(ask.SKIP_DIRS, sorted(engine.ASSISTANT_NAMESPACES))")
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-1500:]
    assert r.stdout.strip().endswith("('A/', 'B/') ['tg_1', 'tg_2']")
