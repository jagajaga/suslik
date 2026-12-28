# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/update_release.py: a release install updated in place to a newer release, and rolled back.

Two small release trees (invented files) stand in for /opt/suslik and the unpacked new release; every
command (docker, scripts/stack, the installer's helpers) is a fake that records what it was asked, so
nothing starts a container. What a server must keep is checked byte for byte: its own files, its
settings, its state."""
import fcntl
import hashlib
import importlib.util
import json
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("update_release_t", os.path.join(ROOT, "scripts", "update_release.py"))
ur = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ur)

COMPOSE = """services:
  scheduler:
    build:
      context: ./stack/scheduler
    image: ${IMAGE_PREFIX:-mybot}/scheduler:${IMAGE_TAG:-latest}
  graph-tools:
    build:
      context: ./graph-tools
    image: ${IMAGE_PREFIX:-mybot}/graph-tools:${IMAGE_TAG:-latest}
  memgraph:
    image: memgraph/memgraph:3.0.0@sha256:%s
  telegram-backup:
    profiles: ["telegram"]
    build:
      context: ./telegram-backup
    image: ${IMAGE_PREFIX:-mybot}/telegram-backup:${IMAGE_TAG:-latest}
"""


def lock(ns="example/suslik", n=1):
    return "".join(f"{name} ghcr.io/{ns}/{name}@sha256:{format(n + i, 'x').rjust(64, '0')}\n"
                   for i, name in enumerate(("graph-tools", "scheduler", "telegram-backup")))


def write(root, files):
    for rel, content in files.items():
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if isinstance(content, tuple) and content[0] == "link":
            os.symlink(content[1], p)
            continue
        mode = 0o644
        if isinstance(content, tuple):
            content, mode = content
        with open(p, "w") as f:
            f.write(content)
        os.chmod(p, mode)


OLD = {
    "VERSION": "1.0.0\n",
    "images.lock": lock(),
    "stack/compose.yml": COMPOSE % ("a" * 64),
    "config/instance.example.env": "STACK_LAYOUT=hardened\nMODULES=suslik\n",
    "scripts/app.py": "print('old')\n",
    "scripts/run.sh": ("echo old\n", 0o644),
    "docs/same.md": "same\n",
    "docs/gone/only.md": "dropped by the new release\n",
    "docs/current.md": ("link", "same.md"),
    "telegram-backup/prebuilt/SHA256SUMS": f"{'1' * 64}  tdl-linux-amd64\n",
}
NEW = {
    "VERSION": "1.1.0\n",
    "images.lock": lock(n=10),
    "stack/compose.yml": COMPOSE % ("b" * 64),
    "config/instance.example.env": "STACK_LAYOUT=hardened\nMODULES=suslik\nNEW_SETTING=on\nEMPTY_ONE=\n",
    "scripts/app.py": "print('new')\n",
    "scripts/run.sh": ("echo new\n", 0o750),       # the tarball's mode wins
    "docs/same.md": "same\n",
    "docs/added.md": "new in 1.1.0\n",
    "docs/deep/er/file.md": "new directories\n",
    "docs/current.md": ("link", "added.md"),
    "telegram-backup/prebuilt/SHA256SUMS": f"{'2' * 64}  tdl-linux-amd64\n",
}
# The server's own: what setup and the running stack wrote into the checkout (no manifest lists them).
LOCAL = {
    "config/instance.env": ("STACK_LAYOUT=hardened\nMODULES=suslik\nIMAGE_SOURCE=pull\nIMAGE_REGISTRY=ghcr.io\n"
                            "IMAGE_NAMESPACE=example/suslik\nNEW_SETTING=mine\n", 0o640),
    "secrets.env": ("ANTHROPIC_API_KEY=sk-invented-0000\n", 0o600),
    ".env": ("NEO4J_PASSWORD=invented\n", 0o600),
    "state/auth/Caddyfile": "rendered\n",
    "data/memory-import/book.sqlite": "\x00live data\x01",
    "openclaw/openclaw.json": "{}\n",
    "scripts/__pycache__/app.cpython-313.pyc": "bytecode",
    "telegram-backup/prebuilt/tdl-linux-amd64": ("old tool", 0o755),
}


def snapshot(root):
    out = {}
    for top, dirs, files in os.walk(root):
        for name in files + [d for d in dirs if os.path.islink(os.path.join(top, d))]:
            p = os.path.join(top, name)
            rel = os.path.relpath(p, root)
            out[rel] = ("link", os.readlink(p)) if os.path.islink(p) else (open(p, "rb").read(), os.stat(p).st_mode & 0o777)
    return out


class Crash(Exception):
    """The machine stopped here (power, OOM, a killed unit)."""


class World:
    def __init__(self, tmp_path, old=None, new=None, local=None):
        self.tmp = tmp_path
        self.checkout = str(tmp_path / "opt" / "suslik")
        self.state = str(tmp_path / "var" / "suslik-setup")
        self.data_root = str(tmp_path / "opt" / "suslik-data")
        self.staged = self.state + ".private/update/v1.1.0"
        os.makedirs(self.state)
        os.makedirs(self.data_root)
        for root, files in ((self.checkout, old or OLD), (self.staged, new or NEW)):
            write(root, files)
            with open(os.path.join(root, ur.MANIFEST), "w") as f:
                f.write(ur.make_manifest(root))
        write(self.checkout, local if local is not None else LOCAL)
        write(self.staged, {"telegram-backup/prebuilt/tdl-linux-amd64": ("new tool", 0o755)})
        self.calls, self.events, self.reexec, self.chowned = [], [], [], []
        self.ps = [{"Service": s, "State": "running", "Health": h} for s, h in
                   (("scheduler", "healthy"), ("graph-tools", "healthy"), ("memgraph", "healthy"), ("selfadmin", ""))]
        self.fail_pull, self.required = set(), {}
        self.crash_on = None              # (predicate(argv), ) raise Crash once
        self.t = [1000.0]

    # effects
    def run(self, argv, input=None, cwd=None):
        argv = list(argv)
        self.calls.append(argv)
        if self.crash_on and self.crash_on(argv):
            self.crash_on = None
            raise Crash(" ".join(argv[:3]))
        stack = argv[0].endswith("scripts/stack")
        if stack and argv[1:] == ["profiles"]:
            return 0, "suslik\nembedder\n"
        if stack and argv[1:2] == ["ps"]:
            return 0, json.dumps(self.ps)
        if stack and argv[1] in ("stop", "up"):
            self.events.append((argv[1], open(os.path.join(self.checkout, "VERSION")).read().strip(),
                                open(os.path.join(self.checkout, "scripts", "app.py")).read()))
            return 0, ""
        if argv[:3] == ["docker", "image", "inspect"]:
            return 1, "No such image"
        if argv[:2] == ["docker", "pull"]:
            return (1, "Error response from daemon: denied") if any(f in argv[-1] for f in self.fail_pull) else (0, "")
        if argv[:2] == ["docker", "tag"]:
            return 0, ""
        if argv[1:3] == ["-I", "-c"]:                  # the release's required secrets, by its own installer
            return 0, json.dumps(sorted(self.required.get(argv[-1], set())))
        if "stack-init.py" in " ".join(argv) or "render-openclaw.py" in " ".join(argv) or argv[1:2] == ["-c"]:
            self.events.append((os.path.basename(argv[1]) if argv[1] != "-c" else "ownership",))
            return 0, ""
        raise AssertionError(f"unexpected command {argv}")

    def updater(self, **kw):
        return ur.Updater(self.checkout, self.state, self.data_root, run=self.run, out=lambda t: None,
                          sleep=lambda s: self.t.__setitem__(0, self.t[0] + s), clock=lambda: self.t[0],
                          chown=lambda p, u, g: self.chowned.append(p), disk_free=lambda p: 1 << 40,
                          execv=lambda exe, argv: self.reexec.append(argv), **kw)

    def update(self):
        return self.updater().update(self.staged)

    def finish(self):
        assert self.reexec and self.reexec[-1][1] == os.path.join(self.checkout, "scripts", "update_release.py")
        assert self.reexec[-1][2:4] == ["--finish", "--checkout"]
        return self.updater().finish()

    def full(self):
        assert self.update() == 0
        return self.finish()

    def pulls(self):
        return [c[-1] for c in self.calls if c[:2] == ["docker", "pull"]]


def expected_after(w):
    want = {}
    want.update(snapshot(w.staged))
    for rel, v in snapshot(w.checkout).items():
        if rel not in want and not rel.startswith(("docs/gone",)) and rel != "scripts/run.sh":
            want[rel] = v
    return want


# ---- the manifest

def test_the_manifest_lists_files_and_links_and_drift_is_what_differs(tmp_path):
    write(str(tmp_path), {"a": "1\n", "d/b": "2\n", "l": ("link", "a"), "dl": ("link", "d")})
    text = ur.make_manifest(str(tmp_path))
    m = ur.parse_manifest(text)
    assert list(m) == ["a", "d/b", "dl", "l"]
    assert m["a"] == hashlib.sha256(b"1\n").hexdigest()
    assert m["l"] == hashlib.sha256(b"symlink\0a").hexdigest()
    (tmp_path / "MANIFEST.sha256").write_text(text)
    assert ur.make_manifest(str(tmp_path)) == text                 # it never lists itself
    assert ur.drift(str(tmp_path), m) == []
    (tmp_path / "d" / "b").write_text("changed\n")
    os.unlink(tmp_path / "a")                                      # deleted: not drift
    assert ur.drift(str(tmp_path), m) == ["d/b"]
    assert ur.main(["drift", str(tmp_path)]) == 1


@pytest.mark.parametrize("line", ["x  a", f"{'0' * 64}  /etc/passwd", f"{'0' * 64}  ../up", f"{'0' * 64}  a/../../b",
                                  f"{'0' * 64} a", f"{'0' * 64}  MANIFEST.sha256"])
def test_a_manifest_line_that_could_reach_outside_the_tree_is_refused(line):
    with pytest.raises(ValueError):
        ur.parse_manifest(line + "\n")


def test_release_order_puts_release_candidates_before_their_release():
    order = ["0.9", "1.0.0-rc1", "1.0.0-rc2", "1.0.0-rc10", "1.0.0", "1.0.1", "1.2.0", "1.10.0"]
    assert sorted(order, key=ur.version_key) == order
    assert ur.version_key("1.0") == ur.version_key("1.0.0")


# ---- a whole update

def test_an_update_replaces_the_release_files_in_place_and_keeps_everything_else(tmp_path):
    w = World(tmp_path)
    before = snapshot(w.checkout)
    want = expected_after(w)
    assert w.full() == 0
    got = snapshot(w.checkout)
    # every file of the new release with its bytes and mode, every file of the server's own as it was
    assert got == want
    assert got["scripts/run.sh"] == (b"echo new\n", 0o750)
    assert got["docs/current.md"] == ("link", "added.md")
    assert got["telegram-backup/prebuilt/tdl-linux-amd64"] == (b"new tool", 0o755)
    # the dropped file went, and the directory it left empty
    assert not os.path.exists(os.path.join(w.checkout, "docs", "gone"))
    for rel in LOCAL:
        if rel != "telegram-backup/prebuilt/tdl-linux-amd64":
            assert got[rel] == before[rel], rel
    # no release file differs from the new manifest
    assert ur.drift(w.checkout, ur.read_manifest(w.checkout)) == []
    assert open(os.path.join(w.checkout, "VERSION")).read() == "1.1.0\n"
    # the journal and the unpacked release are gone; the backup stays for --rollback
    assert not os.path.exists(w.state + ".private/update.json") and not os.path.exists(w.staged)
    backup = os.path.join(w.data_root, "update-backup", "v1.0.0")
    assert open(os.path.join(backup, "files", "scripts", "app.py")).read() == "print('old')\n"
    assert open(os.path.join(backup, "files", "docs", "gone", "only.md")).read() == "dropped by the new release\n"
    assert open(os.path.join(backup, "files", "telegram-backup/prebuilt/tdl-linux-amd64")).read() == "old tool"
    assert not os.path.exists(os.path.join(backup, "files", "docs", "same.md"))      # unchanged: nothing to keep
    assert oct(os.stat(os.path.join(w.data_root, "update-backup")).st_mode & 0o777) == "0o700"


def test_a_setting_the_new_release_adds_gets_its_default_and_one_the_server_has_is_kept(tmp_path):
    local = dict(LOCAL)
    local["config/instance.env"] = ("STACK_LAYOUT=hardened\nMODULES=suslik\nIMAGE_SOURCE=pull\n"
                                    "IMAGE_REGISTRY=ghcr.io\nIMAGE_NAMESPACE=example/suslik\n", 0o640)
    w = World(tmp_path, local=local)
    assert w.full() == 0
    env = ur.parse_env(open(os.path.join(w.checkout, "config", "instance.env")).read())
    assert env["NEW_SETTING"] == "on" and "EMPTY_ONE" not in env and env["IMAGE_NAMESPACE"] == "example/suslik"
    w2 = World(tmp_path / "two")
    assert w2.full() == 0
    assert ur.parse_env(open(os.path.join(w2.checkout, "config", "instance.env")).read())["NEW_SETTING"] == "mine"


def test_images_first_then_the_writers_stop_then_the_files_then_every_container_is_recreated(tmp_path):
    w = World(tmp_path)
    assert w.full() == 0
    first_stop = next(i for i, c in enumerate(w.calls) if c[0].endswith("scripts/stack") and c[1] == "stop")
    pulls = [i for i, c in enumerate(w.calls) if c[:2] == ["docker", "pull"]]
    assert pulls and max(pulls) < first_stop
    # the new release's own images by digest, and its changed third-party pin; never a build
    assert sorted(w.pulls()) == sorted([f"ghcr.io/example/suslik/graph-tools@sha256:{format(10, 'x').rjust(64, '0')}",
                                        f"ghcr.io/example/suslik/scheduler@sha256:{format(11, 'x').rjust(64, '0')}",
                                        f"memgraph/memgraph:3.0.0@sha256:{'b' * 64}"])
    assert not [c for c in w.calls if "build" in c]
    # the writers that run (selfadmin, scheduler) stopped while the files were still the old release's
    stop = next(c for c in w.calls if c[0].endswith("scripts/stack") and c[1] == "stop")
    assert stop[2:] == ["scheduler", "selfadmin"]
    assert w.events[0] == ("stop", "1.0.0", "print('old')\n")
    # then from the new code: the generated config, the owner, and every container recreated, never `down`
    assert [e[0] for e in w.events[1:]] == ["stack-init.py", "ownership", "render-openclaw.py", "up"]
    assert w.events[-1][1:] == ("1.1.0", "print('new')\n")
    up = next(c for c in w.calls if c[0].endswith("scripts/stack") and c[1] == "up")
    assert up[1:] == ["up", "-d", "--remove-orphans", "--force-recreate", "--no-build"]
    assert not [c for c in w.calls if "down" in c]
    render = next(c for c in w.calls if "render-openclaw.py" in " ".join(c))
    assert render[2:] == ["--update", os.path.join(w.checkout, "openclaw", "openclaw.json")]


def test_new_files_belong_to_the_checkout_s_owner(tmp_path):
    w = World(tmp_path)
    assert w.full() == 0
    names = {os.path.basename(p) for p in w.chowned}
    assert ".app.py.suslik-update" in names and "deep" in names and "er" in names
    assert not [p for p in w.chowned if "update-backup" in p]


# ---- what stops an update before anything changes

def _refused(w, said):
    before = snapshot(w.checkout)
    with pytest.raises(ur.Refused) as e:
        w.update()
    assert said in str(e.value), str(e.value)
    assert snapshot(w.checkout) == before
    assert not [c for c in w.calls if c[0].endswith("scripts/stack") and c[1] in ("stop", "up")]
    return str(e.value)


def test_a_release_file_changed_on_the_server_stops_the_update_and_is_named(tmp_path):
    w = World(tmp_path)
    for rel in ("scripts/app.py", "docs/gone/only.md"):
        os.unlink(os.path.join(w.checkout, rel))
    write(w.checkout, {"scripts/app.py": "print('my fix')\n", "docs/gone/only.md": "edited too\n"})
    msg = _refused(w, "changed on this server")
    assert "scripts/app.py" in msg and "docs/gone/only.md" in msg and "docs/same.md" not in msg
    assert not w.pulls() and not os.path.exists(w.state + ".private/update.json")


def test_a_release_file_deleted_on_the_server_is_put_back(tmp_path):
    w = World(tmp_path)
    os.unlink(os.path.join(w.checkout, "docs", "same.md"))
    assert w.full() == 0
    assert open(os.path.join(w.checkout, "docs", "same.md")).read() == "same\n"


@pytest.mark.parametrize("local", [{"docs/added.md": "my own notes\n"}, {"docs/deep": ("link", "/srv")},
                                   {"docs/deep": "a file where the release has a directory\n"}])
def test_a_file_of_the_server_where_the_new_release_puts_one_stops_the_update(tmp_path, local):
    w = World(tmp_path, local={**LOCAL, **local})
    msg = _refused(w, "puts its own file where this server has one of its own")
    assert next(iter(local)) in msg
    assert not w.pulls()


def test_a_pull_that_fails_changes_nothing_and_builds_nothing(tmp_path):
    w = World(tmp_path)
    w.fail_pull = {"scheduler@"}
    _refused(w, "could not download scheduler (denied); nothing on this server was changed")
    assert not [c for c in w.calls if "build" in c]
    assert not os.path.exists(os.path.join(w.data_root, "update-backup", "v1.0.0", "files"))


@pytest.mark.parametrize("settings,said", [
    ("IMAGE_SOURCE=build\n", "this server builds its own images"),
    ("IMAGE_SOURCE=pull\nIMAGE_NAMESPACE=someone/else\n", "names images of its own choosing"),
    ("IMAGE_SOURCE=pull\nIMAGE_NAMESPACE=example/suslik\nIMAGE_TAG=edge\n", "names images of its own choosing"),
])
def test_a_server_that_does_not_run_the_release_s_own_images_is_left_alone(tmp_path, settings, said):
    w = World(tmp_path, local={**LOCAL, "config/instance.env": "STACK_LAYOUT=hardened\nMODULES=suslik\n" + settings})
    _refused(w, said)
    assert not w.pulls()


def test_a_new_release_without_images_lock_is_refused(tmp_path):
    new = {k: v for k, v in NEW.items() if k != "images.lock"}
    _refused(World(tmp_path, new=new), "v1.1.0 has no images.lock")


def test_a_key_the_new_release_newly_needs_stops_the_update_before_anything_changes(tmp_path):
    w = World(tmp_path)
    w.required = {w.staged: {"ANTHROPIC_API_KEY", "NEW_MODULE_KEY", "OLD_MISSING_KEY"},
                  w.checkout: {"ANTHROPIC_API_KEY", "OLD_MISSING_KEY"}}
    msg = _refused(w, "v1.1.0 needs NEW_MODULE_KEY, which this server does not have")
    assert "OLD_MISSING_KEY" not in msg and "ANTHROPIC_API_KEY" not in msg     # already so before; has it


def test_too_little_disk_is_refused(tmp_path):
    w = World(tmp_path)
    u = w.updater()
    u.disk_free = lambda p: 1 << 20
    with pytest.raises(ur.Refused, match="MB free"):
        u.update(w.staged)
    assert not w.pulls()


def test_an_older_release_is_never_installed_over_a_newer_one(tmp_path):
    w = World(tmp_path, old={**OLD, "VERSION": "1.2.0\n"})
    _refused(w, "v1.1.0 is older than this server's v1.2.0")


def test_a_git_checkout_is_refused(tmp_path):
    w = World(tmp_path)
    os.mkdir(os.path.join(w.checkout, ".git"))
    _refused(w, "is a git checkout")


def test_a_second_update_waits_for_none_and_is_refused_while_one_runs(tmp_path):
    w = World(tmp_path)
    os.makedirs(w.state + ".private", exist_ok=True)
    fd = os.open(w.state + ".private/update.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        _refused(w, "another update or rollback is running")
    finally:
        os.close(fd)
    assert w.full() == 0


# ---- a run that stopped half way resumes

@pytest.mark.parametrize("where", ["pull", "stop", "mid-write", "reexec", "up"])
def test_an_update_that_stopped_anywhere_finishes_when_run_again(tmp_path, where):
    w = World(tmp_path)
    want = expected_after(w)
    copies = []
    real_copy = ur._copy
    if where == "pull":
        w.crash_on = lambda argv: argv[:2] == ["docker", "pull"]
    elif where == "stop":
        w.crash_on = lambda argv: argv[0].endswith("scripts/stack") and argv[1] == "stop"
    elif where == "up":
        w.crash_on = lambda argv: argv[0].endswith("scripts/stack") and argv[1] == "up"

    def copy(src, dst, owner, chown):
        if owner is not None:                            # a file of the checkout, not of the backup
            if where == "mid-write" and len(copies) == 3:
                copies.append("crash")
                raise Crash(dst)
            copies.append(dst)
        real_copy(src, dst, owner, chown)
    ur._copy = copy
    try:
        if where == "reexec":
            assert w.update() == 0                        # stopped before --finish ran
        elif where == "up":
            assert w.update() == 0
            with pytest.raises(Crash):
                w.finish()
        else:
            with pytest.raises(Crash):
                w.update()
        assert os.path.exists(w.state + ".private/update.json")
        w.reexec.clear()
        if where in ("reexec", "up"):
            # the checkout says v1.1.0 now: `setup.sh update` runs --finish of the checkout's own code
            w.reexec.append([None, os.path.join(w.checkout, "scripts", "update_release.py"), "--finish", "--checkout"])
            assert w.finish() == 0
        else:
            assert w.full() == 0
    finally:
        ur._copy = real_copy
    got = snapshot(w.checkout)
    assert {k: v for k, v in got.items() if k != "config/instance.env"} == {k: v for k, v in want.items() if k != "config/instance.env"}
    assert ur.drift(w.checkout, ur.read_manifest(w.checkout)) == []
    # the backup holds the OLD release's bytes, never the new ones a first run had already written
    backup = os.path.join(w.data_root, "update-backup", "v1.0.0", "files")
    kept = snapshot(backup)
    old = {**OLD, "telegram-backup/prebuilt/tdl-linux-amd64": ("old tool", 0o755)}
    assert sorted(kept) == sorted(r for r in old if r not in ("docs/same.md",))
    for rel, value in kept.items():
        want = old[rel]
        assert value == (want if want[0] == "link" else
                         (want[0].encode(), want[1]) if isinstance(want, tuple) else (want.encode(), 0o644)), rel
    assert not os.path.exists(w.state + ".private/update.json")


def test_a_stopped_update_to_another_release_is_not_mixed_with_this_one(tmp_path):
    w = World(tmp_path)
    os.makedirs(w.state + ".private", exist_ok=True)
    with open(w.state + ".private/update.json", "w") as f:
        json.dump({"to": "1.0.5", "staged": "/elsewhere", "phase": ur.WRITING}, f)
    _refused(w, "an update to v1.0.5 stopped half way")


# ---- health, and going back

def test_not_healthy_after_the_update_says_so_and_rolls_nothing_back_by_itself(tmp_path):
    w = World(tmp_path)
    assert w.update() == 0
    w.ps = [{"Service": "scheduler", "State": "running", "Health": "unhealthy"}]
    said = []
    u = w.updater()
    u.out = said.append
    assert u.finish() == 1
    assert any("scheduler (running/unhealthy)" in s for s in said)
    assert any("update_release.py --rollback" in s for s in said)
    assert open(os.path.join(w.checkout, "VERSION")).read() == "1.1.0\n"


def test_rollback_puts_the_old_release_back_and_keeps_the_server_s_own_files(tmp_path):
    w = World(tmp_path)
    original = snapshot(w.checkout)
    assert w.full() == 0
    write(w.checkout, {"state/auth/after-update.txt": "written by the new release's stack\n"})
    w.calls.clear()
    w.events.clear()
    assert w.updater().rollback() == 0
    got = snapshot(w.checkout)
    assert got.pop("state/auth/after-update.txt") == (b"written by the new release's stack\n", 0o644)
    env_now, env_before = got.pop("config/instance.env"), original.pop("config/instance.env")
    assert env_now[0].startswith(env_before[0])
    assert got == original
    assert ur.drift(w.checkout, ur.read_manifest(w.checkout)) == []
    assert [e[0] for e in w.events] == ["stop", "stack-init.py", "ownership", "render-openclaw.py", "up"]
    up = next(c for c in w.calls if c[0].endswith("scripts/stack") and c[1] == "up")
    assert "--force-recreate" in up
    with pytest.raises(ur.Refused, match="no update of v1.0.0 to roll back"):
        w.updater().rollback()                            # one step back only


def test_update_can_get_private_release_images_from_the_stable_package(tmp_path):
    w = World(tmp_path, new={**NEW, "images.lock": lock("jagajaga/suslik", 10)})
    w.fail_pull = {"ghcr.io/jagajaga/suslik/graph-tools", "ghcr.io/jagajaga/suslik/scheduler"}
    assert w.full() == 0
    for i, name in enumerate(("graph-tools", "scheduler")):
        stable = "ghcr.io/jagajaga/suslik/images@sha256:" + format(10 + i, "064x")
        assert stable in w.pulls()
        assert ["docker", "tag", stable, f"ghcr.io/jagajaga/suslik/{name}:v1.1.0"] in w.calls


def test_a_new_image_namespace_is_written_and_a_rollback_puts_the_old_one_back(tmp_path):
    w = World(tmp_path, new={**NEW, "images.lock": lock("example/moved", 10)})
    assert w.full() == 0
    env = ur.parse_env(open(os.path.join(w.checkout, "config", "instance.env")).read())
    assert env["IMAGE_NAMESPACE"] == "example/moved" and env["IMAGE_SOURCE"] == "pull"
    assert all("ghcr.io/example/moved/" in p for p in w.pulls() if "memgraph" not in p)
    assert w.updater().rollback() == 0
    env = ur.parse_env(open(os.path.join(w.checkout, "config", "instance.env")).read())
    assert env["IMAGE_NAMESPACE"] == "example/suslik"


def test_the_exit_status_is_left_for_setup_sh(tmp_path):
    w = World(tmp_path)
    w.fail_pull = {"graph-tools@"}
    effects = dict(run=w.run, out=lambda t: None, sleep=lambda s: None, clock=lambda: 0.0,
                   chown=lambda *a: None, disk_free=lambda p: 1 << 40, execv=lambda *a: None)
    rc = ur.main(["--staged", w.staged, "--checkout", w.checkout, "--state", w.state, "--data-root", w.data_root], **effects)
    assert rc == 1
    assert open(w.state + ".private/update.result").read().strip() == "1"


def test_a_failure_while_applying_keeps_the_journal_so_the_same_command_finishes_it(tmp_path):
    w = World(tmp_path)
    assert w.update() == 0
    w.crash_on = None
    real = w.run

    def failing(argv, input=None, cwd=None):
        if "stack-init.py" in " ".join(argv):
            return 1, "stack-init: secrets.env lacks a key"
        return real(argv, input=input, cwd=cwd)
    w.run = failing
    with pytest.raises(ur.Refused, match="Put right what failed and run the same update command again") as e:
        w.finish()
    assert "secrets.env lacks a key" in str(e.value) and "--rollback" in str(e.value)
    assert json.load(open(w.state + ".private/update.json"))["phase"] == ur.WRITTEN
    w.run = real
    assert w.finish() == 0
