# SPDX-License-Identifier: AGPL-3.0-only
"""Services shown before they move, with main's real old code, byte for byte: tests/fixtures/old-connector/files holds
51 files of commit 0b5720c6, and a1 holds the connector of faa27c6f (A1), its last change before this step. The other 50
files are the same in both. pr44 holds the connectors_more.py of 3130cb4f, main's commit for #44. Its other 50 files
are faa27c6f's. #44's own commit, d8181321, has the same tree, so no file can tell the two apart: the comparison with
git uses main's. manifest.json has each one's path, git blob id and SHA-256.

What this proves of the copies: the hash check always runs, and shows only that they match the recorded hashes. That
those hashes came from main is shown only by the comparison with git, which needs those commits in the checkout. CI's
unit jobs do not have them, so THERE THE COMPARISON WITH GIT IS SKIPPED; it runs in a full clone.

Each mix of old and new files is a whole tree in a temporary directory, loaded by a process of its own
(tests/connector_process.py, a test check and not a sandbox): no server, container or other program is started. Of the
copied files, only connector.py and connectors_more.py differ between these versions, so a process that starts while
files are replaced has one of three forms of the first and one of two of the second, with any mix of the others. No
answer here depends on what #44 changed, so each process must show that it opened the connectors_more.py chosen for
it. The schema and the descriptions are separate choices, but their files are the same in all old versions and this
one: those mixes add no different old content. Only the call that the scheduler makes to the tree's own jobs.py is
run, not its loop."""
import hashlib
import json
import pathlib
import shutil
import subprocess

import pytest

from test_shown_processes import CAL, READER, ROOT, SETTINGS, SHOWN, ask

OLD = ROOT / "tests" / "fixtures" / "old-connector"
MANIFEST = json.loads((OLD / "manifest.json").read_text())
FILES = OLD / "files"
A1 = MANIFEST["a1"]
PR44 = MANIFEST["pr44"]
COPIES = {"0b5720c6": (FILES, MANIFEST["commit"], MANIFEST["files"]), "a1": (OLD / "a1", A1["commit"], A1["files"]),
          "pr44": (OLD / "pr44", PR44["commit"], PR44["files"])}
CONNECTOR = "scripts/connector.py"
OLDER = ("old", "a1")
MORE = "scripts/connectors_more.py"
MORES = {"old": FILES / MORE, "pr44": OLD / "pr44" / MORE}
TODAY = json.loads((ROOT / "tests/fixtures/extensions/golden/today/by-modules.json").read_text())["jobs_by_modules"]
LISTED = {name for names in TODAY.values() for name in names}
SCHEMA = "connectors/schema.json"
DESCRIPTIONS = ("connectors/catalog", "connectors/platform")
NO_HISTORY = ("commit {} is not in this checkout, so the copies are NOT compared with main here: the hash check, "
              "which always runs, shows only that they match the recorded hashes, not that those came from main. "
              "CI's unit jobs have no history; run this in a full clone")


# ── the copies ───────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("which", COPIES)
def test_the_copies_match_the_recorded_hashes(which):
    """Always runs. It does not show that the recorded hashes came from main (see above)."""
    folder, commit, recorded = COPIES[which]
    there = {str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file() or p.is_symlink()}
    assert there - {p for p in there if "__pycache__" in p} == set(recorded) and len(commit) == 40
    for path, want in recorded.items():
        raw = (folder / path).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == want["sha256"], path
        assert hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest() == want["blob"], path


@pytest.mark.parametrize("which", COPIES)
def test_the_copies_are_mains_files(which):
    """The only check that they came from main. Skipped without that commit, as in CI's unit jobs."""
    folder, commit, recorded = COPIES[which]

    def git(*args):
        return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True)

    def blob(path):
        return git("rev-parse", f"{commit}:{path}").stdout.decode().strip()
    try:
        known = git("cat-file", "-e", commit + "^{commit}").returncode == 0
    except OSError:
        known = False
    if not known:
        pytest.skip(NO_HISTORY.format(commit))
    for path, want in recorded.items():
        shown = git("show", f"{commit}:{path}")
        assert shown.returncode == 0 and shown.stdout == (folder / path).read_bytes(), path
        assert blob(path) == want["blob"], path
    if which == "a1":
        others = set(MANIFEST["files"]) - set(recorded)
        assert len(others) == 50
        for path in others:
            assert blob(path) == MANIFEST["files"][path]["blob"], f"{path} is the same in both"
    if which == "pr44":
        others = {**MANIFEST["files"], **A1["files"]}
        del others[MORE]
        assert len(others) == 50
        for path, want in others.items():
            assert blob(path) == want["blob"], f"{path} is faa27c6f's"


def test_the_copy_of_44_is_another_version():
    """One copy in place of the other would still pass every mix below."""
    assert set(PR44["files"]) == {MORE} and MORES["old"].read_bytes() != MORES["pr44"].read_bytes()


# ── the mixes ────────────────────────────────────────────────────────────────────────────────────
def replace(root: pathlib.Path, part: str) -> None:
    """`part` of the tree as this checkout has it."""
    source, to = ROOT / part, root / part
    if source.is_dir():
        shutil.rmtree(to, ignore_errors=True)
        shutil.copytree(source, to, ignore=shutil.ignore_patterns("__pycache__"), symlinks=True)
    else:
        shutil.copy(source, to)


def tree(tmp_path, name="tree", new=(), connector="old", more="old") -> pathlib.Path:
    """The old files with one of the three connectors and one of the two connectors_more.py, and the parts in `new`
    as this checkout has them."""
    root = tmp_path / name
    shutil.copytree(FILES, root, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(MORES[more], root / MORE)
    if connector == "a1":
        shutil.copy(OLD / "a1" / CONNECTOR, root / CONNECTOR)
    elif connector == "new":
        replace(root, CONNECTOR)
    for part in new:
        replace(root, part)
    return root


def used(out, root, more) -> bool:
    """The process opened its tree's connectors_more.py, and that is this copy (ask() checks that no file changed)."""
    return MORE in out["loaded"] and (root / MORE).read_bytes() == MORES[more].read_bytes()


def jobs_are_todays(out) -> bool:
    return {value: sorted(LISTED & set(names)) for value, names in out["jobs"].items()} == TODAY


def ids(out) -> list[str]:
    return [e["id"] for e in out["extensions"]]


@pytest.mark.parametrize("more", MORES)
@pytest.mark.parametrize("descriptions", ["old", "new"])
@pytest.mark.parametrize("schema", ["old", "new"])
@pytest.mark.parametrize("added", [(), (SHOWN,), (READER,), (SHOWN, READER)], ids=["none", "folder", "reader", "both"])
@pytest.mark.parametrize("connector", [*OLDER, "new"])
def test_no_mix_of_old_and_new_files_changes_anything(tmp_path, connector, added, schema, descriptions, more):
    new = [*added, *((SCHEMA,) if schema == "new" else ()), *(DESCRIPTIONS if descriptions == "new" else ())]
    root = tree(tmp_path, new=new, connector=connector, more=more)
    out = ask(root, tmp_path, modules=sorted(TODAY))
    assert used(out, root, more)
    row = connector == "new" and set(added) == {SHOWN, READER}
    assert ids(out) and (CAL in ids(out)) is row
    assert [status for status, _ in out["answers"]] == ([200] + [501] * 4 if row else [404] * 5)
    assert jobs_are_todays(out), "the same jobs run for each MODULES value, each once"
    if connector != "new":
        assert not {p for p in out["loaded"] if p == READER or p.startswith(SHOWN)}, "it never looks there"


@pytest.mark.parametrize("more", MORES)
@pytest.mark.parametrize("connector", OLDER)
@pytest.mark.parametrize("modules", ["suslik,gmail,calendar", "suslik,gmail", "suslik,calendar", "suslik"])
def test_old_code_lists_the_same_services_with_the_new_folder_there(tmp_path, modules, connector, more):
    settings = {**SETTINGS, "MODULES": modules}
    roots = [tree(tmp_path, name, new, connector, more) for name, new in (("without", ()), ("with", (SHOWN, READER)))]
    outs = [ask(root, tmp_path, settings) for root in roots]
    assert all(used(out, root, more) for out, root in zip(outs, roots))
    assert outs[0]["extensions"] == outs[1]["extensions"] and outs[0]["answers"] == outs[1]["answers"]


@pytest.mark.parametrize("more", MORES)
@pytest.mark.parametrize("on", [True, False])
def test_todays_google_switch_is_the_same_in_every_mix(tmp_path, on, more):
    settings = {**SETTINGS, "MODULES": "suslik" if on else "suslik,gmail,calendar"}
    seen = []
    for connector in (*OLDER, "new"):
        for new in ((), (SHOWN, READER)):
            root = tree(tmp_path, f"{connector}-{len(new)}", new, connector, more)
            out = ask(root, tmp_path, settings, switch=on, modules=sorted(TODAY))
            assert used(out, root, more)
            seen.append(out["switch"])
            assert jobs_are_todays(out)
            row = next((e for e in out["extensions"] if e["id"] == CAL), None)
            shown = connector == "new" and new
            assert (row and row["state"]) == (("connected" if on else "off") if shown else None)
    assert all(s == seen[0] for s in seen) and seen[0]["busy"] is None and seen[0]["result"]["google"]["ok"]
    assert sorted(seen[0]["modules"].split(",")) == (["calendar", "gmail", "suslik"] if on else ["suslik"])


@pytest.mark.parametrize("connector, more, new_more", [
    *((connector, "old", new_more) for new_more in MORES for connector in OLDER), ("a1", "pr44", "pr44")])
@pytest.mark.parametrize("modules", ["suslik,gmail,calendar", "suslik"], ids=["google on", "google off"])
def test_going_to_the_new_code_and_back_leaves_nothing_behind(tmp_path, modules, connector, more, new_more):
    """ask() checks that each of them changes no file of the state, which they share. The new code has #44's file,
    from each old version; the cases with the older one are from before #44 was on main."""
    settings = {**SETTINGS, "MODULES": modules}
    old = tree(tmp_path, "old", (), connector, more)
    new = tree(tmp_path, "new", (SHOWN, READER), "new", new_more)
    outs = [ask(root, tmp_path, settings, modules=sorted(TODAY)) for root in (old, new, old, new)]
    assert all(used(out, root, m) for out, root, m in zip(outs, (old, new) * 2, (more, new_more) * 2))
    assert outs[0]["extensions"] == outs[2]["extensions"] and outs[1]["extensions"] == outs[3]["extensions"]
    assert CAL not in ids(outs[2]) and CAL in ids(outs[3]) and all(map(jobs_are_todays, outs))
