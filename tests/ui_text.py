# SPDX-License-Identifier: AGPL-3.0-only
"""The UI text of the Python services and connector descriptions, for tests/test_ui_words.py.

A literal is UI text when it has at least three words and a space and is not a docstring, a log line (a call that
tests/fixtures/ui-words.json `logCalls` names) or an argument of a call that takes code or keys (`notText`: a query,
a regex, a command line, a dict lookup). An f-string is read as one sentence: each `{…}` becomes `{}`, a date
formatted into it (`dateExpr`) becomes `{DATE}`, and an exception's own text (`rawError`) becomes `{RAW}`, so the
terms in ui-words.json can name them. suslik/test/ui-words.test.js reads the same file for the gateway."""
from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RULES = json.loads((ROOT / "tests" / "fixtures" / "ui-words.json").read_text(encoding="utf-8"))
WORD = re.compile(r"[^\W\d_]{2,}")


@dataclass(frozen=True)
class Text:
    file: str
    line: int
    text: str


def prose(s: str) -> bool:
    return " " in s and len(WORD.findall(s)) >= 3


def _callee(call: ast.Call) -> str:
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")


def _render(node: ast.JoinedStr, src: str) -> str:
    raw, date = re.compile(RULES["rawError"]["python"]), re.compile(RULES["dateExpr"]["python"])
    out = []
    for v in node.values:
        if isinstance(v, ast.Constant):
            out.append(str(v.value))
            continue
        expr = ast.get_source_segment(src, v.value) or ""
        spec = "".join(str(c.value) for c in getattr(v.format_spec, "values", []) if isinstance(c, ast.Constant))
        if raw.search(expr):
            out.append("{RAW}")
        elif date.search(expr) or re.search(r"%[HMdYmb]", spec):
            out.append("{DATE}")
        else:
            out.append("{}")
    return "".join(out)


def python_texts(rel: str) -> list[Text]:
    src = (ROOT / rel).read_text(encoding="utf-8")
    tree = ast.parse(src)
    parents: dict = {}
    for p in ast.walk(tree):
        for ch in ast.iter_child_nodes(p):
            parents[ch] = p
    docs = {n.body[0].value for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body
            and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    logs, code = re.compile(RULES["logCalls"]), re.compile(RULES["notText"])
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.JoinedStr):
            text = _render(n, src)
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and n not in docs \
                and not isinstance(parents.get(n), (ast.JoinedStr, ast.FormattedValue)):
            text = n.value
        else:
            continue
        p, skip = parents.get(n), False
        while p is not None and not skip:
            if isinstance(p, ast.Call) and (logs.match(_callee(p)) or code.match(_callee(p))):
                skip = True
            p = parents.get(p)
        if not skip and prose(text):
            out.append(Text(rel, n.lineno, text))
    return out


def connector_texts(rel: str) -> list[Text]:
    """The fields of a connector description the apps show (`connectorFields`), wherever they sit in it."""
    fields, out = set(RULES["connectorFields"]), []

    def walk(node, key: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, k)
        elif isinstance(node, list):
            for v in node:
                walk(v, key)
        elif isinstance(node, str) and key in fields and prose(node):
            out.append(Text(rel, 0, node))
    walk(json.loads((ROOT / rel).read_text(encoding="utf-8")), "")
    return out


def skipped() -> set[str]:
    return {s["file"] for s in RULES["skip"]}


def scanned() -> list[Text]:
    skip = skipped()
    out = [t for f in RULES["python"] if f not in skip for t in python_texts(f)]
    for p in sorted((ROOT / "connectors").rglob("connector.json")):
        rel = p.relative_to(ROOT).as_posix()
        if rel not in skip:
            out += connector_texts(rel)
    return out


def allowed(t: Text, rule: str) -> bool:
    return any(a["file"] == t.file and a["rule"] == rule and a["text"] in t.text for a in RULES["allow"])


def findings(texts: list[Text], group: str) -> list[tuple[Text, str]]:
    """(text, rule id) for each text that breaks a rule of `group` ("terms" or "time") and is not allowed."""
    out = []
    for t in texts:
        for r in RULES[group]:
            if re.search(r["pattern"], t.text, re.I if r.get("anyCase") else 0) \
                    and not allowed(t, r["id"]):
                out.append((t, r["id"]))
    return out


def broken_lines(texts: list[Text]) -> list[Text]:
    pat = re.compile(RULES["newline"]["pattern"])
    return [t for t in texts if pat.search(t.text) and not allowed(t, "newline")]
