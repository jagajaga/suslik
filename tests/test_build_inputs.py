# SPDX-License-Identifier: AGPL-3.0-only
"""The installer rebuilds an image only when what it is built from changed (scripts/build_inputs.py), so a
re-run or `module add` keeps every image ID and recreates no container (install job 142515823543)."""
import importlib.util
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import build_inputs as bi  # noqa: E402

spec = importlib.util.spec_from_file_location("installer_bi", os.path.join(ROOT, "scripts/installer.py"))
ins = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ins)


def test_copy_sources_reads_every_form():
    text = ("FROM x AS a\n# COPY nothing\nCOPY --from=a /x /y\nCOPY a.py b.py ./\nCOPY [\"c d.txt\", \"/e\"]\n"
            "ADD --chmod=755 tools/ /t/\nCOPY one \\\n     two /z/\n")
    assert bi.copy_sources(text) == ["a.py", "b.py", "c d.txt", "tools/", "one", "two"]
    for unknown in ("COPY ${X} /y\n", "ADD https://example.org/f /f\n", "COPY <<EOF /f\n"):
        assert bi.copy_sources(unknown) is None


def _ctx(tmp_path):
    c = tmp_path / "ctx"
    (c / "data").mkdir(parents=True)
    (c / "pkg" / "__pycache__").mkdir(parents=True)
    (c / "Dockerfile").write_text("FROM x\nCOPY app.py ./\nCOPY pkg /pkg\n")
    (c / "app.py").write_text("print(1)\n")
    (c / "pkg" / "m.py").write_text("x = 1\n")
    return c


def test_only_what_the_dockerfile_copies_counts(tmp_path):
    c = _ctx(tmp_path)
    first = bi.source_hash(str(c))
    (c / "data" / "runtime.db").write_text("written by the running service")
    (c / "pkg" / "__pycache__" / "m.cpython-312.pyc").write_bytes(b"\0")
    (c / "notes.md").write_text("not copied")
    assert bi.source_hash(str(c)) == first
    (c / "pkg" / "m.py").write_text("x = 2\n")
    assert bi.source_hash(str(c)) != first
    second = bi.source_hash(str(c))
    assert bi.source_hash(str(c), args={"STAGE": "b"}) != second
    assert bi.source_hash(str(c), target="t") != second
    (c / "Dockerfile").write_text("FROM y\nCOPY app.py ./\nCOPY pkg /pkg\n")
    assert bi.source_hash(str(c)) != second


def test_an_unreadable_copy_counts_the_whole_context(tmp_path):
    c = _ctx(tmp_path)
    (c / "Dockerfile").write_text("FROM x\nARG W=app.py\nCOPY ${W} ./\n")
    first = bi.source_hash(str(c))
    (c / "notes.md").write_text("now it counts")
    assert bi.source_hash(str(c)) != first


def test_every_dockerfile_of_the_stack_is_read_exactly():
    """The stack's own Dockerfiles name their COPY sources plainly, and each exists: no whole-context fallback.
    A source is read from the build context compose names (the keyring's is the repository root), else from the
    Dockerfile's own directory."""
    pspec = importlib.util.spec_from_file_location("pins_for_build_inputs", os.path.join(ROOT, "scripts", "pins.py"))
    pins = importlib.util.module_from_spec(pspec)
    pspec.loader.exec_module(pins)
    contexts = {os.path.normpath(os.path.join(ROOT, m["context"], m["dockerfile"])): os.path.join(ROOT, m["context"])
                for m in pins.build_matrix()}
    for d, _, files in os.walk(ROOT):
        if "Dockerfile" in files and "/tests/" not in d + "/" and "/docs/" not in d + "/" and "node_modules" not in d:
            text = open(os.path.join(d, "Dockerfile"), encoding="utf-8").read()
            sources = bi.copy_sources(text)
            assert sources is not None, d
            context = contexts.get(os.path.normpath(os.path.join(d, "Dockerfile")), d)
            for s in sources:
                if os.path.relpath(d, ROOT) == "telegram-backup" and s.startswith("prebuilt"):
                    continue                                  # setup.sh puts the release's tools there
                assert os.path.exists(os.path.join(context, s.rstrip("/"))), (d, s)


class _Docker:
    """`scripts/stack config` and `docker image inspect` stand-ins: a build gives the image a new ID, always."""

    def __init__(self, tmp_path, monkeypatch, ctx):
        self.builds, self.ids, self.n = [], {}, 0
        config = {"services": {
            "app": {"image": "mybot/app:latest", "build": {"context": str(ctx), "dockerfile": "Dockerfile"}},
            "proxy": {"image": "caddy:2"}}}
        monkeypatch.setattr(ins.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(config), ""))
        monkeypatch.setattr(ins, "stack", self.stack)
        monkeypatch.setattr(ins, "out_of", lambda cmd: self.ids.get(cmd[-1], ""))
        monkeypatch.setattr(ins, "say", lambda *a, **k: None)
        self.settings = {"STATE_DIR": str(tmp_path / "state")}

    def stack(self, *args, **kw):
        assert args[0] == "build"
        self.builds.append(args[1:])
        self.n += 1
        self.ids["mybot/app:latest"] = f"sha256:{self.n}"


def test_an_unchanged_image_is_not_rebuilt(tmp_path, monkeypatch):
    c = _ctx(tmp_path)
    d = _Docker(tmp_path, monkeypatch, c)
    assert ins.build_changed(d.settings) == ["app"]
    assert ins.build_changed(d.settings) == []                # the re-run: nothing built, the ID stays
    assert ins.build_changed(d.settings, ("app",)) == []      # module add asking for it by name: the same
    assert d.builds == [("app",)]
    (c / "app.py").write_text("print(2)\n")
    assert ins.build_changed(d.settings) == ["app"]
    d.ids["mybot/app:latest"] = "sha256:other"               # rebuilt or removed by hand: built again
    assert ins.build_changed(d.settings) == ["app"]
    del d.ids["mybot/app:latest"]
    assert ins.build_changed(d.settings) == ["app"]


def test_a_service_compose_does_not_show_is_built_as_before(tmp_path, monkeypatch):
    d = _Docker(tmp_path, monkeypatch, _ctx(tmp_path))
    ins.build_changed(d.settings)
    assert ins.build_changed(d.settings, ("telegram-backup",)) == ["telegram-backup"]
    assert d.builds[-1] == ("telegram-backup",)


def test_without_the_compose_config_everything_is_built(tmp_path, monkeypatch):
    d = _Docker(tmp_path, monkeypatch, _ctx(tmp_path))
    monkeypatch.setattr(ins.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "no"))
    ins.build_changed(d.settings)
    ins.build_changed(d.settings)
    assert d.builds == [(), ()]


@pytest.mark.parametrize("broken", ["{", "[]"])
def test_a_broken_record_means_a_build(tmp_path, monkeypatch, broken):
    d = _Docker(tmp_path, monkeypatch, _ctx(tmp_path))
    ins.build_changed(d.settings)
    (tmp_path / "state" / "image-sources.json").write_text(broken)
    assert ins.build_changed(d.settings) == ["app"]
