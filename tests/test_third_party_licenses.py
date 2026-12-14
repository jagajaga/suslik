# SPDX-License-Identifier: AGPL-3.0-only
"""THIRD_PARTY_LICENSES.md names every third-party component the tree pins, with its licence,
and is regenerated, not edited (scripts/third-party-licenses.py)."""
import importlib.util
import os
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("third_party", os.path.join(ROOT, "scripts", "third-party-licenses.py"))
tp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tp)


@pytest.fixture(scope="module")
def checkout():
    if subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True).returncode != 0:
        pytest.skip("not a git checkout")


def test_every_dependency_has_a_licence(checkout):
    assert tp.unknown(ROOT) == [], "add a row to the tables in scripts/third-party-licenses.py"


def test_the_file_is_up_to_date(checkout):
    with open(os.path.join(ROOT, tp.OUT), encoding="utf-8") as f:
        assert f.read() == tp.render(ROOT), "run scripts/third-party-licenses.py"


def test_no_agpl_or_gpl_go_module():
    """The helpers are covered by the commercial licence only while they link nothing copyleft."""
    assert not [n for n, lic in tp.GO.items() if "GPL" in lic]


def test_a_new_dependency_fails(tmp_path, monkeypatch):
    (tmp_path / "svc").mkdir()
    (tmp_path / "svc" / "requirements.txt").write_text(
        "fastapi==1.0 \\\n    --hash=sha256:00\nnew-thing==2.0 \\\n    --hash=sha256:00\n", encoding="utf-8")
    (tmp_path / "svc" / "Dockerfile").write_text(
        "RUN apt-get install -y --no-install-recommends \\\n      jq brand-new-tool \\\n && rm -rf x\n"
        'RUN uv pip install "anthropic<1" && pip install --no-cache-dir -r /tmp/requirements.txt\n', encoding="utf-8")
    monkeypatch.setattr(tp, "_tracked", lambda root: ["svc/requirements.txt", "svc/Dockerfile"])
    py = tp.python_packages(str(tmp_path))
    assert sorted(py) == ["anthropic", "fastapi", "new-thing"] and py["anthropic"]["versions"] == {"<1"}
    assert sorted(tp.debian_packages(str(tmp_path))) == ["brand-new-tool", "jq"]
    monkeypatch.setattr(tp, "go_modules", lambda root: {"example.org/x/new": {"v1.0.0"}, "github.com/gotd/td": {"v1"}})
    monkeypatch.setattr(tp, "programs", lambda root: {"tdl": {}, "someimage": {}})
    assert tp.unknown(str(tmp_path)) == ["debian package brand-new-tool", "go module example.org/x/new",
                                         "image or program someimage", "python package new-thing"]


def test_every_crate_of_the_federation_lock_is_listed(checkout):
    crates = tp.rust_crates(ROOT)
    assert crates["openmls"] == {"versions": {"0.9.2"}, "where": {"federation"}}
    assert "federation" not in crates and "fed-signer" not in crates          # the workspace's own crates
    assert "| `openmls` | 0.9.2 | MIT | federation |" in tp.render(ROOT).splitlines()


def test_a_new_crate_fails(tmp_path, monkeypatch):
    (tmp_path / "federation").mkdir()
    reg = 'source = "registry+https://github.com/rust-lang/crates.io-index"'
    (tmp_path / "federation" / "Cargo.lock").write_text(
        f'version = 4\n\n[[package]]\nname = "federation"\nversion = "0.1.0"\n\n'
        f'[[package]]\nname = "openmls"\nversion = "0.9.2"\n{reg}\n\n'
        f'[[package]]\nname = "brand-new-crate"\nversion = "1.0.0"\n{reg}\n', encoding="utf-8")
    assert sorted(tp.rust_crates(str(tmp_path))) == ["brand-new-crate", "openmls"]
    for f in ("python_packages", "go_modules", "programs", "debian_packages"):
        monkeypatch.setattr(tp, f, lambda root: {})
    assert tp.unknown(str(tmp_path)) == ["rust crate brand-new-crate"]
