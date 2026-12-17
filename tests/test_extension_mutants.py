# SPDX-License-Identifier: AGPL-3.0-only
"""Every guard of the one extension standard can fail (docs: the one extension standard, §10, D22): each test copies
only the files its guard reads into a temporary tree, plants one violation and asserts the guard reports it. The ids a
mutant plants are read from the copied descriptions at test time, never written here; letters of another script are
built with chr(), so no such text sits in the tree."""
import functools
import json
import os
import re
import shutil
import subprocess

import pytest

import extension_guards as G

ROOT = G.ROOT
COPIED = ("scripts", "connectors", "config", "suslik/src", "suslik/connectors", "graph-tools/graphs_api.py", "stack",
          "tests/fixtures/extensions/golden", "tests/fixtures/instance.env")
IGNORE = shutil.ignore_patterns("__pycache__", "node_modules", "*.pyc")


class Tree:
    """A copy of the files the guards read, to plant one violation in."""

    def __init__(self, root):
        self.root = root
        for rel in COPIED:
            src, dst = ROOT / rel, root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, dst, ignore=IGNORE)
            else:
                shutil.copy2(src, dst)

    def path(self, rel):
        return self.root / rel

    def text(self, rel):
        return self.path(rel).read_text(encoding="utf-8")

    def write(self, rel, text):
        self.path(rel).parent.mkdir(parents=True, exist_ok=True)
        self.path(rel).write_text(text, encoding="utf-8")

    def append(self, rel, text):
        self.write(rel, self.text(rel) + text)

    def replace(self, rel, old, new):
        text = self.text(rel)
        assert old in text, (rel, old)
        self.write(rel, text.replace(old, new, 1))

    def json(self, rel):
        return json.loads(self.text(rel))

    def write_json(self, rel, doc):
        self.write(rel, json.dumps(doc, indent=1, ensure_ascii=False))

    def any_catalog_id(self):
        return sorted(p.parent.name for p in self.path("connectors/catalog").glob("*/connector.json"))[0]

    def catalog_file(self):
        return f"connectors/catalog/{self.any_catalog_id()}/connector.json"


@pytest.fixture
def tree(tmp_path):
    return Tree(tmp_path / "tree")


def _unlined(finding):
    return re.sub(r":\d+:", ":", finding, count=1)


@functools.cache
def _today(guard):
    """What a guard finds in the checkout itself (G2 and G5 have findings today: tests/test_extension_standard.py)."""
    return frozenset(map(_unlined, guard(ROOT)))


def planted(guard, tree):
    """What the guard finds in the tree that it does not find in the checkout: what the mutant planted."""
    return [f for f in guard(tree.root) if _unlined(f) not in _today(guard)]


def _another_script(n=3):
    """Letters of a script other than Latin, made from code points at test time."""
    return "".join(chr(0x0421 + i) for i in range(n))


# ── the copy itself is clean, so each mutant below is what makes its guard fail ───────────────────────────────
def test_the_unchanged_copy_passes_every_guard(tree):
    for guard in G.STRUCTURAL:
        assert sorted(map(_unlined, guard(tree.root))) == sorted(_today(guard)), guard.__name__


# ── G1: no source list by hand ────────────────────────────────────────────────────────────────────────────────
def test_g1_catches_a_hand_written_source(tree):
    tree.append("scripts/sources.py", f'\nEXTRA = {{"{tree.any_catalog_id()}": 1}}\n')
    assert planted(G.g1_source_tables, tree)


def test_g1_catches_a_hand_written_list_in_the_gateway(tree):
    tree.append("suslik/src/sources.js", f"\nexport const EXTRA = ['{tree.any_catalog_id()}'];\n")
    found = planted(G.g1_source_tables, tree)
    assert any("suslik/src/sources.js" in f for f in found), found


def test_g1_catches_a_described_source_id(tree):
    p = next(p for p in sorted(tree.path("connectors/catalog").glob("*/connector.json"))
             if json.loads(p.read_text()).get("memory", {}).get("source"))
    d = json.loads(p.read_text())
    d["memory"]["source"] = "invented-source"
    p.write_text(json.dumps(d))
    tree.append("graph-tools/graphs_api.py", '\nEXTRA = ("invented-source",)\n')
    assert planted(G.g1_source_tables, tree)


# ── G2: no per-service branch in the integration platform ─────────────────────────────────────────────────────
def test_g2_catches_a_per_service_branch(tree):
    cid = tree.any_catalog_id()
    tree.append("scripts/connector.py", f'\ndef _x(c):\n    return c == "{cid}"\n')
    assert planted(G.g2_branches, tree)


def test_g2_catches_a_membership_test_and_a_match_case(tree):
    cid = tree.any_catalog_id()
    tree.append("scripts/jobs.py", f'\ndef _x(c):\n    match c:\n        case "{cid}":\n            return 1\n')
    assert planted(G.g2_branches, tree)
    tree2 = Tree(tree.root.parent / "again")
    tree2.append("scripts/installer.py", f'\ndef _y(c):\n    return c in ("{cid}", "x")\n')
    assert planted(G.g2_branches, tree2)


def test_g2_catches_a_branch_in_the_gateway(tree):
    cid = tree.any_catalog_id()
    tree.append("suslik/src/connect.js", f"\nexport function x (c) {{ if (c.id === '{cid}') return 1; return 0; }}\n")
    found = planted(G.g2_branches, tree)
    assert any("suslik/src/connect.js" in f for f in found), found


def test_g2_exempts_the_extensions_own_code(tree):
    cid = tree.any_catalog_id()
    tree.append("scripts/connector.py", f'\ndef _x(c):\n    return c == "{cid}"\n')
    d = tree.json(tree.catalog_file())
    d["owns"] = ["scripts/connector.py"]
    tree.write_json(tree.catalog_file(), d)
    assert not [f for f in planted(G.g2_branches, tree) if "scripts/connector.py" in f]


# ── G2k: dispatchers grow only schema kinds ───────────────────────────────────────────────────────────────────
def test_g2k_catches_a_case_that_is_not_a_kind(tree):
    tree.append("scripts/extension_api.py", '\nclass PigeonSignIn(SignIn):\n    kind = "carrier-pigeon"\n\n\n'
                                            'HANDLERS[PigeonSignIn.kind] = PigeonSignIn\n')
    assert planted(G.g2k_dispatchers, tree)


def test_g2k_catches_a_handler_key_that_is_not_a_kind(tree):
    tree.append("scripts/extension_api.py", '\nHANDLERS["carrier-pigeon"] = SignIn\n')
    assert planted(G.g2k_dispatchers, tree)


def test_g2k_catches_a_kind_comparison_that_is_not_a_kind(tree):
    tree.append("scripts/connectors_registry.py", '\ndef _x(a):\n    return a["role"] == "carrier-pigeon"\n')
    assert planted(G.g2k_dispatchers, tree)


# ── G3: jobs come from descriptions ───────────────────────────────────────────────────────────────────────────
def test_g3_catches_a_service_job_in_the_manifest(tree):
    tree.append("config/jobs.toml", f'\n[jobs.x]\nmodule = "{tree.any_catalog_id()}"\nevery = "1h"\nrun = ["true"]\n')
    assert planted(G.g3_jobs, tree)


def test_g3_catches_a_job_that_runs_an_extensions_own_code(tree):
    d = tree.json(tree.catalog_file())
    d["owns"] = ["scripts/vault-snapshot.sh"]
    tree.write_json(tree.catalog_file(), d)
    assert any("vault-snapshot.sh" in f for f in planted(G.g3_jobs, tree))


def test_g3_catches_a_generated_job_that_is_not_its_golden(tree):
    golden = tree.path("tests/fixtures/extensions/golden/jobs")
    name = sorted(golden.glob("*.json"))[0].stem
    d = tree.json(tree.catalog_file())
    d["runs"] = [{"id": "copy", "role": "copy", "job": name, "run": ["true"], "schedule": {"every": "6h"}}]
    tree.write_json(tree.catalog_file(), d)
    tree.write("config/jobs.toml", "\n".join(_without_job(tree.text("config/jobs.toml"), name)))
    assert any(name in f for f in planted(G.g3_jobs, tree))


def _without_job(text, name):
    kept, skip = [], False
    for line in text.splitlines():
        if line.startswith("["):
            skip = line == f"[jobs.{name}]"
        if not skip:
            kept.append(line)
    return kept


# ── G4: containers and secrets inside the standard ────────────────────────────────────────────────────────────
def test_g4_catches_a_declared_key_left_in_scopes(tree):
    d = next(json.loads(p.read_text()) for p in sorted(tree.path("connectors/catalog").glob("*/connector.json"))
             if "skill" in json.loads(p.read_text()))
    scope, key = d["skill"]["scope"], d["skill"]["keys"][0]
    start = tree.text("scripts/stack-init.py").index("SCOPES: dict[str, list[str]] = {")
    entry = tree.text("scripts/stack-init.py").index(f'"{scope}": [', start)
    text = tree.text("scripts/stack-init.py")
    tree.write("scripts/stack-init.py", text[:entry] + f'"{scope}": ["{key}", ' + text[entry + len(scope) + 5:])
    assert planted(G.g4_containers, tree)


def test_g4_catches_a_fragment_outside_the_extension_shape(tree):
    shutil.copytree(ROOT / "tests/fixtures/extensions/tree/catalog/recorder", tree.path("connectors/catalog/recorder"))
    assert planted(G.g4_containers, tree) == []                                  # the fixture's fragment has the shape
    tree.replace("connectors/catalog/recorder/compose.yml", "read_only: true", "read_only: false")
    assert any("read-only" in f for f in planted(G.g4_containers, tree))


# ── G5: every description complete ────────────────────────────────────────────────────────────────────────────
def test_g5_catches_an_unbacked_store(tree):
    d = tree.json("connectors/platform/vault/connector.json")
    d["stores"].append({"name": "x", "what": "X", "at": "data:x"})
    tree.write_json("connectors/platform/vault/connector.json", d)
    assert planted(G.g5_complete, tree)


def test_g5_catches_a_description_that_does_not_load(tree):
    d = tree.json(tree.catalog_file())
    d["title"] = ""
    tree.write_json(tree.catalog_file(), d)
    assert planted(G.g5_complete, tree)


def test_g5_catches_an_owns_path_that_is_missing_or_owned_twice(tree):
    d = tree.json(tree.catalog_file())
    d["owns"] = ["scripts/no-such-file.py"]
    tree.write_json(tree.catalog_file(), d)
    assert any("no-such-file" in f for f in planted(G.g5_complete, tree))
    files = sorted(tree.path("connectors/catalog").glob("*/connector.json"))
    for p in files[:2]:
        e = json.loads(p.read_text())
        e["owns"] = ["scripts/jobs.py"]
        p.write_text(json.dumps(e))
    assert any("scripts/jobs.py" in f for f in planted(G.g5_complete, tree))


def test_g5_catches_a_namespace_with_two_owners(tree):
    prefix = tree.json("connectors/platform/vault/connector.json")["memory"]["prefixes"][0]
    d = tree.json("connectors/platform/graph/connector.json")
    d["memory"]["prefixes"] = [prefix]
    tree.write_json("connectors/platform/graph/connector.json", d)
    assert any(prefix in f for f in planted(G.g5_complete, tree))


def test_g5_catches_a_setting_with_two_owners(tree):
    files = sorted(tree.path("connectors/catalog").glob("*/connector.json"))
    for p in files[:2]:
        e = json.loads(p.read_text())
        e["settings"] = [{"key": "INVENTED_SETTING", "type": "text", "label": "Invented"}]
        p.write_text(json.dumps(e))
    assert any("INVENTED_SETTING" in f for f in planted(G.g5_complete, tree))


# ── G6: the backup lists no path by hand ──────────────────────────────────────────────────────────────────────
def test_g6_catches_a_path_literal(tree):
    tree.append("scripts/backup.py", '\nX = f"{DATA_DIR}/somewhere"\n')
    assert planted(G.g6_backup_paths, tree)


def test_g6_catches_a_joined_path_under_the_checkout(tree):
    tree.append("scripts/backup.py", '\nX = os.path.join(REPO_DIR, "somewhere")\n')
    assert planted(G.g6_backup_paths, tree)


def test_g6_catches_a_plan_that_is_not_its_golden(tree):
    rel = "tests/fixtures/extensions/golden/backup/hardened.json"
    golden = tree.json(rel)
    golden["sources"] = golden["sources"][1:]
    tree.write_json(rel, golden)
    assert any("hardened" in f for f in planted(G.g6_backup_paths, tree))


# ── G9: English only ──────────────────────────────────────────────────────────────────────────────────────────
def test_g9_catches_another_script(tree):
    d = tree.json(tree.catalog_file())
    d["blurb"] = _another_script()
    tree.write_json(tree.catalog_file(), d)
    assert planted(G.g9_english_only, tree)


def test_g9_catches_another_script_in_a_step_of_a_sign_in(tree):
    p = next(p for p in sorted(tree.path("connectors/catalog").glob("*/connector.json"))
             if any("steps" in a for a in json.loads(p.read_text()).get("auth", [])))
    d = json.loads(p.read_text())
    next(a for a in d["auth"] if "steps" in a)["steps"].append("Then " + _another_script(4) + ".")
    p.write_text(json.dumps(d, ensure_ascii=False))
    assert planted(G.g9_english_only, tree)


def test_g9_catches_a_translation_file(tree):
    cid = tree.any_catalog_id()
    tree.write_json(f"connectors/catalog/{cid}/strings.json", {"title": "x", "blurb": "y"})
    assert planted(G.g9_english_only, tree)


def test_g9_catches_a_nested_translation_file(tree):
    tree.write_json("connectors/platform/vault/i18n.json", {"other": {"title": "x"}})
    assert planted(G.g9_english_only, tree)


def test_g9_catches_a_language_parameter_in_the_gateway(tree):
    tree.replace("suslik/src/extensions.js", "(x, req) => x.one(req.params.id)",
                 "(x, req) => x.one(req.params.id, req.headers['accept-language'])")
    assert planted(G.g9_english_only, tree)


def test_g9_catches_a_language_parameter_on_the_host(tree):
    tree.replace("scripts/connector.py", "                    return ext.one(rest[0])",
                 "                    return ext.one(rest[0], self.headers.get('accept-language'))")
    assert planted(G.g9_english_only, tree)


# ── G10: no secret's bytes outside sealed/ and the destination's own repository ───────────────────────────────
def test_g10_catches_a_secret_outside_sealed(tmp_path):
    secret = os.urandom(8).hex().encode()
    (tmp_path / "state" / "sealed").mkdir(parents=True)
    (tmp_path / "state" / "sealed" / "blob").write_bytes(b"x" + secret)
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "pack").write_bytes(secret)
    assert G.g10_no_leak(tmp_path, [secret], repositories=[tmp_path / "repo"]) == []
    (tmp_path / "state" / "status.json").write_bytes(b'{"x": "' + secret + b'"}')
    assert G.g10_no_leak(tmp_path, [secret], repositories=[tmp_path / "repo"]) == ["state/status.json"]


# ── shrink-only, against the merge base ───────────────────────────────────────────────────────────────────────
def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "Example", "GIT_AUTHOR_EMAIL": "dev@example.com",
                        "GIT_COMMITTER_NAME": "Example", "GIT_COMMITTER_EMAIL": "dev@example.com"})


@pytest.fixture
def history(tree, monkeypatch):
    """The tree as a repository: one base commit; SHRINK_BASE names it."""
    _git(tree.root, "init", "-q")
    _git(tree.root, "add", "-A")
    _git(tree.root, "commit", "-q", "-m", "base")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tree.root, capture_output=True, text=True).stdout.strip()
    monkeypatch.setenv("SHRINK_BASE", base)
    return tree


@pytest.fixture
def history_before_circles_jobs(tree, monkeypatch):
    """A base whose manifest has none of the allowed jobs yet (as this branch's merge base), then today's file."""
    today = tree.text("config/jobs.toml")
    names = "|".join(map(re.escape, G.SHRINK_ONLY_ALLOWED["jobs"]))
    before, n = re.subn(rf"^\[jobs\.(?:{names})\]\n(?:[^\[\n].*\n)*", "", today, flags=re.M)
    assert n == len(G.SHRINK_ONLY_ALLOWED["jobs"])
    tree.write("config/jobs.toml", before)
    _git(tree.root, "init", "-q")
    _git(tree.root, "add", "-A")
    _git(tree.root, "commit", "-q", "-m", "base")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tree.root, capture_output=True, text=True).stdout.strip()
    monkeypatch.setenv("SHRINK_BASE", base)
    tree.write("config/jobs.toml", today)
    return tree


def _commit(tree):
    _git(tree.root, "commit", "-q", "-am", "head")


def test_shrink_finds_nothing_when_nothing_grew(history):
    assert [f for f in G.shrink_only(history.root) if not f.startswith(G.SKIPPED_PREFIX)] == []


def test_shrink_catches_a_key_added_to_a_legacy_table(history):
    history.replace("scripts/sources.py", "LEGACY_SPEC: dict[str, dict] = {",
                    'LEGACY_SPEC: dict[str, dict] = {\n    "invented": {},')
    _commit(history)
    assert any("LEGACY_SPEC" in f and "invented" in f for f in G.shrink_only(history.root))


def test_shrink_catches_a_key_added_to_the_gateways_legacy_table(history):
    history.replace("suslik/src/sources.js", "export const LEGACY_SPEC = {", "export const LEGACY_SPEC = {\n  invented: {},")
    assert any("invented" in f for f in G.shrink_only(history.root))


def test_shrink_catches_a_new_module_a_new_job_and_a_new_profile(history):
    history.replace("scripts/installer.py", "MODULES: dict[str, dict] = {",
                    'MODULES: dict[str, dict] = {\n    "invented": {"what": "x", "secrets": [], "requires": []},')
    history.append("config/jobs.toml", '\n[jobs.invented-job]\nmodule = "core"\nevery = "1h"\nrun = ["true"]\n')
    history.replace("stack/compose.yml", 'profiles: ["auth"]', 'profiles: ["auth", "invented-profile"]')
    found = G.shrink_only(history.root)
    for word in ("invented", "invented-job", "invented-profile"):
        assert any(f.endswith(f": {word}") for f in found), (word, found)


def test_shrink_lets_through_only_the_allowed_names(history):
    """SHRINK_ONLY_ALLOWED holds exact names: each passes, and a name beside it still fails."""
    module, profile = next(iter(G.SHRINK_ONLY_ALLOWED[G.MODULES_TABLE])), next(iter(G.SHRINK_ONLY_ALLOWED["profiles"]))
    history.replace("scripts/installer.py", "MODULES: dict[str, dict] = {",
                    f'MODULES: dict[str, dict] = {{\n    "{module}": {{"what": "x", "secrets": [], "requires": []}},'
                    f'\n    "{module}x": {{"what": "x", "secrets": [], "requires": []}},')
    history.replace("stack/compose.yml", 'profiles: ["auth"]', f'profiles: ["auth", "{profile}", "{profile}x"]')
    found = G.shrink_only(history.root)
    assert not any(f.endswith(f": {module}") or f.endswith(f": {profile}") for f in found), found
    assert any(f.endswith(f": {module}x") for f in found) and any(f.endswith(f": {profile}x") for f in found), found


def test_shrink_lets_each_allowed_name_through_its_own_table_only(history_before_circles_jobs):
    """An allowed name is allowed in its own table: circles as a job, or a job's name as a module, is still a finding,
    and so is a near name. The entry holds exactly the names the owner approves, each with its §13 reason."""
    history = history_before_circles_jobs
    history.replace("scripts/installer.py", "MODULES: dict[str, dict] = {",
                    'MODULES: dict[str, dict] = {\n    "circles": {"what": "x", "secrets": [], "requires": []},\n'
                    '    "desk-dirty": {"what": "x", "secrets": [], "requires": []},')
    history.append("config/jobs.toml", '\n[jobs.circles]\nmodule = "core"\nevery = "1h"\nrun = ["true"]\n')
    history.replace("stack/compose.yml", 'profiles: ["auth"]', 'profiles: ["auth", "experimental-circles", "experimental-circle"]')
    found = [f for f in G.shrink_only(history.root) if not f.startswith(G.SKIPPED_PREFIX)]
    assert sorted(f.split(" ", 1)[0] + " " + f.rsplit(": ", 1)[1] for f in found) == [
        "config/jobs.toml circles", "scripts/installer.py desk-dirty", "stack/compose.yml experimental-circle"], found
    assert {t: set(names) for t, names in G.SHRINK_ONLY_ALLOWED.items()} == {
        G.MODULES_TABLE: {"circles", "federation"},
        "profiles": {"circles", "experimental-circles", "federation", "experimental-federation"},
        "jobs": {"desk-dirty", "calendar-horizon"}}
    assert all("§13" in why for names in G.SHRINK_ONLY_ALLOWED.values() for why in names.values())


def test_a_third_new_built_in_module_still_fails_beside_the_allowed_two(tree, monkeypatch):
    """The owner's exception names circles and federation, exactly: a base without either, then a head adding both,
    a third, and near names (one starting with an allowed name, one with it inside), finds those three and nothing
    else in installer.MODULES."""
    allowed = sorted(G.SHRINK_ONLY_ALLOWED[G.MODULES_TABLE])
    assert allowed == ["circles", "federation"]
    near = ["invented-third", f"{allowed[0]}-extra", f"pre-{allowed[1]}"]
    head = tree.text("scripts/installer.py")
    entry = lambda name: f'\n    "{name}": {{"what": "x", "secrets": [], "requires": []}},'  # noqa: E731
    base = head
    for name in allowed:                                    # the base has neither of them as a module
        base = re.sub(rf'\n    "{name}": \{{', f'\n    "{name}-before": {{', base)
    assert all(f'\n    "{name}": {{' not in base for name in allowed)
    tree.write("scripts/installer.py", base)
    _git(tree.root, "init", "-q")
    _git(tree.root, "add", "-A")
    _git(tree.root, "commit", "-q", "-m", "base")
    monkeypatch.setenv("SHRINK_BASE", subprocess.run(["git", "rev-parse", "HEAD"], cwd=tree.root, capture_output=True,
                                                     text=True).stdout.strip())
    grown = head.replace("MODULES: dict[str, dict] = {", "MODULES: dict[str, dict] = {" + "".join(
        entry(n) for n in [*(n for n in allowed if f'\n    "{n}": {{' not in head), *near]), 1)
    tree.write("scripts/installer.py", grown)
    found = [f for f in G.shrink_only(tree.root) if f.startswith(f"{G.INSTALLER} {G.MODULES_TABLE}")]
    assert [f.rsplit(": ", 1)[1] for f in found] == near, found


def test_shrink_catches_a_grown_legacy_part(history):
    history.replace("scripts/backup.py", "LEGACY_PARTS = {", 'LEGACY_PARTS = {\n    "invented": {"legacy": {}},')
    assert any("LEGACY_PARTS" in f and "invented" in f for f in G.shrink_only(history.root))


def test_shrink_without_history_says_it_was_skipped(tree, monkeypatch):
    monkeypatch.delenv("SHRINK_BASE", raising=False)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tree.root.parent))
    assert G.merge_base(tree.root) is None
    assert G.shrink_only(tree.root) == [G.SKIPPED]


def test_g2_shrink_catches_a_branch_the_base_does_not_have(history, tmp_path):
    new, tolerated = G.g2_shrink(history.root, tmp_path / "base")
    assert new == [] and sorted(map(_unlined, tolerated)) == sorted(_today(G.g2_branches))
    history.append("scripts/connector.py", f'\ndef _x(c):\n    return c == "{history.any_catalog_id()}"\n')
    new, _ = G.g2_shrink(history.root, tmp_path / "again")
    assert len(new) == 1 and "scripts/connector.py" in new[0], new


def test_g2_shrink_without_history_says_it_was_skipped(tree, tmp_path, monkeypatch):
    monkeypatch.delenv("SHRINK_BASE", raising=False)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tree.root.parent))
    assert G.g2_shrink(tree.root, tmp_path / "base") == ([G.SKIPPED], [])


def test_shrink_catches_a_brand_new_legacy_table(history):
    kept = next(k for k in G._py_table(history.root, "scripts/sources.py", "LEGACY_SPEC"))     # a literal at the base
    history.append("scripts/sources.py", f'\nLEGACY_INVENTED = {{"{kept}": 1, "invented-key": 2}}\n')
    found = [f for f in G.shrink_only(history.root) if "LEGACY_INVENTED" in f]
    assert len(found) == 1 and found[0].endswith(": invented-key"), found


def test_shrink_reads_the_legacy_tables_of_the_platform_modules(history):
    text = history.text("scripts/connector.py")
    cid = next(i for i in sorted(G.service_names(history.root)) if f'"{i}"' not in text and f"'{i}'" not in text)
    history.append("scripts/connector.py", f'\nLEGACY_ROUTES = {{"{cid}": 1}}\n')
    assert not [f for f in G.g2_branches(history.root) if "LEGACY_ROUTES" in f or f"'{cid}'" in f]   # G2 exempts it
    assert any("LEGACY_ROUTES" in f and f.endswith(f": {cid}") for f in G.shrink_only(history.root))


def test_g2_shrink_counts_a_tolerated_literal_written_once_more(history, tmp_path):
    _, tolerated = G.g2_shrink(history.root, tmp_path / "base")
    rel, lit = next((f.split(":", 1)[0], f.split("'")[1]) for f in tolerated
                    if f.split(":", 1)[0].endswith(".py") and "a collection element" in f)
    history.append(rel, f'\nEXTRA = ("{lit}", "x")\n')
    new, _ = G.g2_shrink(history.root, tmp_path / "again")
    assert len(new) == 1 and new[0].startswith(rel) and f"'{lit}'" in new[0], new


def test_g5_a_glob_exclude_does_not_cover_a_store(tree):
    d = tree.json("connectors/platform/vault/connector.json")
    d["stores"].append({"name": "x", "what": "X", "at": "data:x"})
    d["backup"]["exclude"].append({"store": "x", "glob": "tmp"})
    tree.write_json("connectors/platform/vault/connector.json", d)
    assert any("the store x" in f for f in planted(G.g5_complete, tree))
    d["backup"]["exclude"][-1] = {"store": "x", "why": "It is made again on every run."}
    tree.write_json("connectors/platform/vault/connector.json", d)
    assert planted(G.g5_complete, tree) == []


@pytest.fixture
def history_before_legacy_parts(tree, monkeypatch):
    """A base whose backup.py has no LEGACY_PARTS yet (as this branch's merge base), then today's file."""
    today = tree.text("scripts/backup.py")
    tree.write("scripts/backup.py", today.replace("LEGACY_PARTS", "NOT_YET_PARTS"))
    _git(tree.root, "init", "-q")
    _git(tree.root, "add", "-A")
    _git(tree.root, "commit", "-q", "-m", "base")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tree.root, capture_output=True, text=True).stdout.strip()
    monkeypatch.setenv("SHRINK_BASE", base)
    tree.write("scripts/backup.py", today)
    return tree


def test_a_new_legacy_parts_holds_only_todays_paths(history_before_legacy_parts):
    tree = history_before_legacy_parts
    assert [f for f in G.shrink_only(tree.root) if "LEGACY_PARTS" in f] == []
    tree.replace("scripts/backup.py", '"connectors": {"legacy": {}},',
                 '"connectors": {"legacy": {"sources": ["{DATA_DIR}/invented-place"]}},')
    found = [f for f in G.shrink_only(tree.root) if "LEGACY_PARTS" in f]
    assert found and all("invented-place" in f and "connectors/legacy/sources" in f for f in found), found
