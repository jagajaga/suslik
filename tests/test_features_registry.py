# SPDX-License-Identifier: AGPL-3.0-only
"""suslik/scripts/features.py: the feature registry's rules for three apps (Android, Mac, iPhone). Everything is a
temporary registry and a temporary tree; the real registry must hold too."""
import importlib.util
import pathlib
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent / "suslik"
spec = importlib.util.spec_from_file_location("features", ROOT / "scripts" / "features.py")
features = importlib.util.module_from_spec(spec)
spec.loader.exec_module(features)


def lint(tmp_path, body):
    p = tmp_path / "features.yml"
    p.write_text("version: 1\nfeatures:\n  - id: a.b\n    title: \"A\"\n" + body)
    fs, errs = features.parse(str(p))
    return errs + features.lint(fs, str(p)), fs


def test_the_registry_holds():
    fs, errs = features.parse(str(ROOT / "features.yml"))
    assert errs + features.lint(fs, "features.yml") == []
    assert all(f.get("ios") in features.STATUSES for f in fs)


@pytest.mark.parametrize("body, ok", [
    ("    android: done\n    mac: done\n    ios: done\n", True),
    ("    android: done\n    mac: done\n    ios: missing\n", False),
    ("    android: done\n    mac: done\n    ios: missing\n    ios_deferred: \"suslik-mac#1\"\n", True),
    ("    android: done\n    mac: done\n    ios: missing\n    ios_by_design: \"never\"\n", True),
    ("    android: done\n    mac: done\n    ios: n/a\n", True),
    ("    android: done\n    mac: missing\n    ios: missing\n    ios_deferred: \"x\"\n", False),  # mac has none
    ("    android: done\n    mac: missing\n    ios: missing\n    deferred: \"x\"\n", True),  # covers both
    ("    android: missing\n    mac: done\n    ios: done\n    android_deferred: \"x\"\n", True),
    ("    android: done\n    mac: done\n    ios: done\n    ios_deferred: \"x\"\n", False),  # nothing to explain
    ("    android: done\n    mac: done\n    ios: n/a\n    ios_deferred: \"x\"\n", False),
    ("    android: done\n    mac: done\n    ios: partial\n    ios_deferred: \"x\"\n", True),
    ("    android: done\n    mac: done\n    ios: missing\n    ios_deferred: \"x\"\n    ios_by_design: \"y\"\n", False),
    ("    android: done\n    mac: done\n    ios: done\n    deferred: \"x\"\n", False),
    ("    android: done\n    mac: done\n", False),  # no ios
])
def test_a_gap_needs_its_platform_reason(tmp_path, body, ok):
    errs, _ = lint(tmp_path, body)
    assert (errs == []) == ok, errs


def test_ios_check_counts_shared_code_for_both_apple_apps(tmp_path):
    reg = ("    android: done\n    mac: done\n    ios: missing\n    ios_deferred: \"x\"\n"
           "  - id: c.d\n    title: \"C\"\n    android: done\n    mac: done\n    ios: done\n")
    _, fs = lint(tmp_path, reg)
    tree = tmp_path / "repo"
    for rel, text in {"Sources/SuslikUI/A.swift": "// feature: a.b, c.d\n", "iOS/App/B.swift": "// feature: c.d\n"}.items():
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_text(text)
    subprocess.run(["git", "init", "-q", str(tree)], check=True)
    paths = features.DEFAULT_PATHS["ios"]
    assert features.check(fs, "ios", str(tree), paths)[0] == []  # a.b in shared code serves the Mac
    (tree / "iOS/App/C.swift").write_text("// feature: a.b\n")  # the iPhone's own code claims what it lacks
    errs = features.check(fs, "ios", str(tree), paths)[0]
    assert len(errs) == 1 and "iOS/App/C.swift" in errs[0]
    (tree / "iOS/App/B.swift").write_text("\n")
    (tree / "Sources/SuslikUI/A.swift").write_text("// feature: a.b\n")
    assert any("c.d is done on ios but no" in e for e in features.check(fs, "ios", str(tree), paths)[0])
