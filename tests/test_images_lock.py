# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/images_lock.py: a release's own images pinned by digest, pulled by digest, and built only
when a pull fails, which the log says (nothing here starts a container: `run` is a fake)."""
import importlib.util
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("images_lock_t", os.path.join(ROOT, "scripts", "images_lock.py"))
il = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(il)
pins = il.pins

NAMES = [i["name"] for i in pins.build_matrix(ROOT)]
STACK = "/opt/suslik/scripts/stack"


def digest(n):
    return "sha256:" + format(n, "x").rjust(64, "0")


def lock_text(names=NAMES, prefix="ghcr.io/jagajaga/suslik"):
    return "# comment\n" + "".join(f"{n} {prefix}/{n}@{digest(i + 1)}\n" for i, n in enumerate(names))


class Run:
    """docker and scripts/stack as a server answers them: nothing is here, every pull works."""

    def __init__(self, services=("openclaw-gateway", "graphiti-mcp", "graph-tools", "memgraph", "scheduler")):
        self.calls, self.services, self.present, self.fail_pull, self.build_rc = [], services, set(), set(), 0

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[1:] == ["config", "--services"]:
            return 0, "\n".join(self.services) + "\n"
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0, "sha256:x") if argv[-1] in self.present else (1, "No such image")
        if argv[:2] == ["docker", "pull"]:
            return (1, "Error response from daemon: denied") if any(f"/{n}@" in argv[-1] for n in self.fail_pull) else (0, "ok")
        if argv[1:2] == ["build"]:
            return self.build_rc, "built"
        return 0, ""


def test_a_lock_parses_and_names_its_images_by_digest():
    lock = il.parse(lock_text(), "v1.2.3")
    assert lock.prefix == "ghcr.io/jagajaga/suslik" and set(lock.images) == set(NAMES)
    assert lock.ref("openclaw") == f"ghcr.io/jagajaga/suslik/openclaw@{lock.images['openclaw']}"
    assert lock.local("openclaw") == "ghcr.io/jagajaga/suslik/openclaw:v1.2.3"
    assert il.parse("embedder localhost:5000/e2e/bot/embedder@" + digest(1)).prefix == "localhost:5000/e2e/bot"


@pytest.mark.parametrize("text", [
    "",                                                                         # names nothing
    "openclaw ghcr.io/jagajaga/suslik/openclaw:v1\n",                          # a tag, not a digest
    "openclaw ghcr.io/jagajaga/suslik/openclaw@sha256:abc\n",                  # a short digest
    f"openclaw ghcr.io/jagajaga/suslik/embedder@{digest(1)}\n",                # the name and the image differ
    f"openclaw ghcr.io/a/b/openclaw@{digest(1)}\nembedder ghcr.io/c/d/embedder@{digest(2)}\n",   # two namespaces
    f"openclaw ghcr.io/a/b/openclaw@{digest(1)}\nopenclaw ghcr.io/a/b/openclaw@{digest(2)}\n",   # twice
    f"openclaw ghcr.io/a/b/openclaw@{digest(1)} extra\n",
])
def test_anything_else_is_not_a_lock(text):
    with pytest.raises(ValueError):
        il.parse(text)


def test_a_checkout_without_a_lock_has_none_and_the_tag_comes_from_version(tmp_path):
    assert il.read(str(tmp_path)) is None
    (tmp_path / "images.lock").write_text(lock_text())
    with pytest.raises(ValueError):
        il.read(str(tmp_path))                               # a lock needs the release's VERSION
    (tmp_path / "VERSION").write_text("1.2.3\n")
    assert il.read(str(tmp_path)).tag == "v1.2.3"


def test_the_settings_name_the_lock_s_images_and_only_those_apply():
    lock = il.parse(lock_text(), "v1.2.3")
    s = il.settings(lock)
    assert s == {"IMAGE_SOURCE": "pull", "IMAGE_REGISTRY": "ghcr.io", "IMAGE_NAMESPACE": "jagajaga/suslik"}
    assert il.applies(lock, s) and il.applies(lock, {**s, "IMAGE_TAG": "v1.2.3"})
    assert not il.applies(None, s)
    assert not il.applies(lock, {**s, "IMAGE_SOURCE": "build"})
    assert not il.applies(lock, {**s, "IMAGE_TAG": "latest"})               # someone chose a tag: theirs
    assert not il.applies(lock, {**s, "IMAGE_NAMESPACE": "someone/fork"})
    assert not il.applies(lock, {**s, "IMAGE_REGISTRY": "registry.example"})
    assert il.applies(lock, {k: v for k, v in s.items() if k != "IMAGE_REGISTRY"})   # ghcr.io is the default


def test_own_images_are_the_services_that_run_the_stack_s_images():
    mine = il.own_images(ROOT)
    assert mine["openclaw-gateway"] == "openclaw" and mine["graphiti-mcp"] == "graphiti-memgraph"
    assert "memgraph" not in mine and "edge" not in mine
    assert set(NAMES) <= set(mine.values())


def test_fetch_pulls_by_digest_and_tags_with_the_stack_s_name():
    lock, run, log = il.parse(lock_text(), "v1.2.3"), Run(), []
    assert il.fetch(lock, ROOT, STACK, run, log.append) == []
    pulls = [c[-1] for c in run.calls if c[:2] == ["docker", "pull"]]
    assert sorted(pulls) == sorted(lock.ref(n) for n in ("openclaw", "graphiti-memgraph", "graph-tools", "scheduler"))
    assert all("@sha256:" in p for p in pulls)                             # never a tag
    assert ["docker", "tag", lock.ref("openclaw"), "ghcr.io/jagajaga/suslik/openclaw:v1.2.3"] in run.calls
    assert not [c for c in run.calls if c[1:2] == ["build"]]
    assert not [l for l in log if "FALLBACK" in l]


def test_an_image_already_here_is_not_pulled_again():
    lock, run = il.parse(lock_text(), "v1.2.3"), Run()
    run.present = {lock.local("openclaw")}
    il.fetch(lock, ROOT, STACK, run, lambda t: None)
    assert not [c for c in run.calls if c[:2] == ["docker", "pull"] and "/openclaw@" in c[-1]]


@pytest.mark.parametrize("prefix", [
    "ghcr.io/another/suslik", "ghcr.io/jagajaga/suslik/private", "ghcr.io/jagajaga/suslik-dev",
    "registry.example/jagajaga/suslik", "ghcr.io:5000/jagajaga/suslik",
])
def test_custom_images_are_never_requested_from_the_public_package(prefix):
    lock, run = il.parse(lock_text(prefix=prefix), "v1.2.3"), Run(("graph-tools",))
    run.fail_pull = {"graph-tools"}
    with pytest.raises(RuntimeError, match="denied"):
        il.fetch(lock, ROOT, STACK, run, lambda t: None, build=False)
    assert [c[-1] for c in run.calls if c[:2] == ["docker", "pull"]] == [lock.ref("graph-tools")]


def test_a_failed_pull_builds_that_image_only_and_says_so():
    lock, run, log = il.parse(lock_text(), "v1.2.3"), Run(), []
    run.fail_pull = {"graph-tools", "suslik-stable"}
    assert il.fetch(lock, ROOT, STACK, run, log.append) == ["graph-tools"]
    builds = [c for c in run.calls if c[1:2] == ["build"]]
    assert builds == [[STACK, "build", "graph-tools"]]
    fallback = [l for l in log if "FALLBACK TO BUILDING graph-tools" in l]
    assert fallback and "denied" in fallback[0] and lock.ref("graph-tools") in fallback[0]
    assert any("built graph-tools from this checkout instead of pulling" in l for l in log)


def test_an_image_the_lock_does_not_name_is_built():
    lock, run, log = il.parse(lock_text([n for n in NAMES if n != "scheduler"]), "v1.2.3"), Run(), []
    assert il.fetch(lock, ROOT, STACK, run, log.append) == ["scheduler"]
    assert [c for c in run.calls if c[1:2] == ["build"]] == [[STACK, "build", "scheduler"]]
    assert any("images.lock has no scheduler" in l for l in log)


def test_a_build_that_fails_after_a_failed_pull_fails_the_fetch():
    lock, run = il.parse(lock_text(), "v1.2.3"), Run()
    run.fail_pull, run.build_rc = {"openclaw", "suslik-stable"}, 1
    with pytest.raises(RuntimeError, match="openclaw") as e:
        il.fetch(lock, ROOT, STACK, run, lambda t: None)
    # the registry's reason comes first: the apps show this message (v1.0.0-rc2: ghcr said "unauthorized")
    assert str(e.value).startswith("could not download openclaw (denied), ")
    assert str(e.value).endswith("and building them here failed (exit 1)")


def test_named_services_fetch_only_their_images():
    lock, run = il.parse(lock_text(), "v1.2.3"), Run()
    il.fetch(lock, ROOT, STACK, run, lambda t: None, services=("whatsapp-importer",))
    assert not [c for c in run.calls if c[1:] == ["config", "--services"]]
    assert [c[-1] for c in run.calls if c[:2] == ["docker", "pull"]] == [lock.ref("whatsapp-importer")]


def test_check_wants_exactly_the_images_this_tree_builds():
    assert set(il.check(lock_text(), ROOT).images) == set(NAMES)
    with pytest.raises(ValueError, match="missing: openclaw"):
        il.check(lock_text([n for n in NAMES if n != "openclaw"]), ROOT)
    with pytest.raises(ValueError, match="not built here: extra"):
        il.check(lock_text(NAMES + ["extra"]), ROOT)


def test_make_turns_the_digest_files_into_a_checked_lock(tmp_path):
    d = tmp_path / "digests"
    d.mkdir()
    for i, n in enumerate(NAMES):
        (d / n).write_text(f"{n} ghcr.io/jagajaga/suslik/{n}@{digest(i + 1)}\n")
    cli = [sys.executable, os.path.join(ROOT, "scripts", "images_lock.py")]
    r = subprocess.run([*cli, "make", str(d)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert il.parse(r.stdout).images == il.parse(lock_text()).images
    (tmp_path / "images.lock").write_text(r.stdout)
    assert subprocess.run([*cli, "check", str(tmp_path / "images.lock")], capture_output=True).returncode == 0
    (d / NAMES[0]).unlink()                                    # one image did not report its digest
    r = subprocess.run([*cli, "make", str(d)], capture_output=True, text=True)
    assert r.returncode == 1 and f"missing: {NAMES[0]}" in r.stderr


def test_without_build_a_failed_pull_raises_and_builds_nothing():
    # an update (scripts/update_release.py) never builds on the server: it stops with what failed
    lock, run, log = il.parse(lock_text([n for n in NAMES if n != "scheduler"]), "v1.2.3"), Run(), []
    run.fail_pull = {"graph-tools", "suslik-stable"}
    with pytest.raises(RuntimeError) as e:
        il.fetch(lock, ROOT, STACK, run, log.append, build=False)
    assert str(e.value) == "could not download graph-tools, scheduler (denied)"
    assert not [c for c in run.calls if c[1:2] == ["build"]]
    assert any("images.lock has no scheduler" in l for l in log) and not [l for l in log if "FALLBACK" in l]
