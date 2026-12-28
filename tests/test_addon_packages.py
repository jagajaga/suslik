# SPDX-License-Identifier: AGPL-3.0-only
"""The Python libraries an add-on lists (scripts/addon_packages.py): installed for its proof and its runs, all of them
named by version before he approves, wheels only, from PyPI only."""
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_addons as T  # noqa: E402
from test_addons import addons, definition, orch  # noqa: E402

import addon_packages as ap  # noqa: E402

parts = T.parts


class Index:
    """PyPI: {name: (version, requires)}; a library is a module that says its version."""

    def __init__(self, **libs):
        self.libs, self.asked = libs, []

    def __call__(self, wanted, target):
        self.asked.append(list(wanted))
        for w in wanted:
            name = w.split("=")[0].split("<")[0].split(">")[0]
            version, requires = self.libs[name.replace("-", "_")]
            mod = name.replace("-", "_")
            Path(target, f"{mod}.py").write_text(f"VERSION = {version!r}\n")
            info = Path(target, f"{mod}-{version}.dist-info")
            info.mkdir()
            (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
                                           + "".join(f"Requires-Dist: {r}\n" for r in requires))


def test_a_complete_list_is_installed_once(tmp_path):
    index = Index(alpha=("1.0", ["beta-two>=2", 'gone; python_version < "3"', 'more; extra == "all"']), beta_two=("2.1", []))
    want = ["beta-two==2.1", "alpha==1.0"]
    ap.ensure(str(tmp_path), want, index)
    ap.ensure(str(tmp_path), list(reversed(want)), index)
    assert len(index.asked) == 1 and (tmp_path / "lib" / "alpha.py").exists()
    ap.ensure(str(tmp_path), [], index)
    assert not (tmp_path / "lib").exists()


def test_what_a_library_needs_has_to_be_listed_and_the_refusal_gives_the_list(tmp_path):
    index = Index(alpha=("1.0", ["beta-two>=2"]), beta_two=("2.1", ["gamma"]), gamma=("3", []))
    with pytest.raises(ap.Refused) as e:
        ap.ensure(str(tmp_path), ["alpha==1.0"], index)
    full = json.loads(e.value.sentence.split("is: ")[1])
    assert full == ["alpha==1.0", "beta-two==2.1", "gamma==3"]
    assert not (tmp_path / "lib").exists() and not (tmp_path / "lib.new").exists()
    ap.ensure(str(tmp_path), full, index)
    assert (tmp_path / "lib" / "gamma.py").exists()


@pytest.mark.parametrize("needs, why", [("evil @ http://10.0.0.1/evil.whl", "outside PyPI"),
                                        ("beta-two>=3", "but the list has beta-two==2.1")])
def test_a_library_cannot_point_elsewhere_or_clash(tmp_path, needs, why):
    with pytest.raises(ap.Refused, match=why):
        ap.ensure(str(tmp_path), ["alpha==1.0", "beta-two==2.1"], Index(alpha=("1.0", [needs]), beta_two=("2.1", [])))


def test_pip_is_asked_for_wheels_from_pypi_and_nothing_else(tmp_path, monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, env=kw["env"])
        return type("R", (), {"returncode": 1, "stderr": "ERROR: No matching distribution found for x==1\n"})()
    monkeypatch.setattr(ap.subprocess, "run", run)
    monkeypatch.setenv("PIP_INDEX_URL", "https://evil.example.com")
    with pytest.raises(ap.Refused, match="No matching distribution"):
        ap.pip(["x==1"], str(tmp_path / "lib"))
    assert {"--only-binary=:all:", "--no-deps", "--isolated"} <= set(seen["cmd"])
    assert seen["cmd"][seen["cmd"].index("--index-url") + 1] == "https://pypi.org/simple"
    assert sorted(seen["env"]) == ["HOME", "PATH", "TMPDIR"]


CODE = '''import alpha


def run(ctx):
    top = ctx.folder()
    found = sorted(p.relative_to(top).as_posix() for p in top.rglob("*.json"))
    ctx.write("a.md", alpha.VERSION + " " + " ".join(found) + " " + str(sum(len(p.read_text()) > 0 for p in top.rglob("*.json"))))
    ctx.did("Done.")
'''
TEST = "import addon\n\n\ndef test_it(ctx):\n    addon.run(ctx)\n    assert ctx.written['a.md'].startswith('1.0 ')\n"


def test_an_add_on_imports_what_it_lists_in_its_proof_and_its_runs(parts):
    text, files = T.example("export-likes")
    d = json.loads(text)
    d["addon"]["packages"] = ["alpha==1.0"]
    files = {**files, "addon.py": CODE, "addon_test.py": TEST}
    parts.env.pip = Index(alpha=("1.0", []))
    d["addon"].pop("inputs")
    files.pop("samples/files.json")
    got = parts.reg.propose(json.dumps(d), None, "assistant", files)
    proof = parts.reg.prove(got["id"])
    assert proof["state"] == "passed", proof
    parts.reg.approve(got["id"], got["digest"])
    assert orch.run(d["id"], reason="test", env=parts.env).state == "ok"
    body = parts.docker.created[-1][1] if hasattr(parts, "docker") else None
    assert body is None or any(b.endswith(":/packages:ro") for b in body["HostConfig"]["Binds"])


def test_a_missing_library_fails_the_proof_with_the_list(parts):
    text, files = T.example("export-likes")
    d = json.loads(text)
    d["addon"]["packages"] = ["alpha==1.0"]
    parts.env.pip = Index(alpha=("1.0", ["beta-two"]), beta_two=("2.1", []))
    got = parts.reg.propose(json.dumps(d), None, "assistant", files)
    proof = parts.reg.prove(got["id"])
    assert proof["state"] == "failed" and '["alpha==1.0", "beta-two==2.1"]' in proof["tests"]["failure"]


def test_the_sheet_names_every_library_and_an_update_that_adds_one_says_so():
    old = definition.load(T.example("export-likes")[0], custom=True)
    new = json.loads(json.dumps(old))
    new["addon"]["packages"] = ["alpha==1.0", "beta-two==2.1"]
    assert addons.card(new)["gets"] == ["No keys or passwords.", "Python libraries from PyPI, other people's code: "
                                        "alpha 1.0 and beta-two 2.1."]
    assert addons.changes(old, new) == ["Now also uses: Python libraries from PyPI, other people's code: alpha 1.0 and "
                                        "beta-two 2.1."]
    new["addon"]["packages"] = ["alpha>=1.0"]
    assert any("a library and its version" in r for r in T.reasons(new))


def test_files_with_one_name_or_a_dotted_path_stay_inside_the_folder(tmp_path):
    from connectors.engine import addon as engine
    d = definition.load(T.example("export-likes")[0], custom=True)
    given = [engine.File({"path": p}, None, t) for p, t in (("a/x.json", "1"), ("a/x.json", "2"), ("../../y.json", "3"))]
    top = engine.Context(d, {"files": given}, tmp_path).folder()
    assert sorted(p.relative_to(top).as_posix() for p in top.rglob("*.json")) == ["_/_/y.json", "a/_x.json", "a/x.json"]
