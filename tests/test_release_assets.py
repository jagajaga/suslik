# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/release-assets.sh VERSION OUTDIR: the server tarball, setup.sh and SHA256SUMS (contract §6)."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "release-assets.sh")
V = "1.2.3"
ORIGIN = "https://setup.example.test"


def _gitleaks_dir():
    r = subprocess.run([os.path.join(ROOT, "scripts", "dev"), "gitleaks"], capture_output=True, text=True, cwd=ROOT)
    lines = r.stdout.strip().splitlines()
    return os.path.dirname(lines[-1]) if r.returncode == 0 and lines else ""


@pytest.fixture(scope="module")
def gl_dir():
    return _gitleaks_dir()


@pytest.fixture
def fixture_tree(tmp_path):
    t = tmp_path / "export"
    (t / "scripts").mkdir(parents=True)
    (t / "docs").mkdir()
    (t / "README.md").write_text("hello\n")
    (t / "docs" / "a.md").write_text("a\n")
    (t / "zeta.txt").write_text("z\n")
    (t / "scripts" / "setup.sh.in").write_text(
        open(os.path.join(ROOT, "scripts", "setup.sh.in"), encoding="utf-8").read())
    return t


def run(tree, out, gl_dir, version=V, origin=ORIGIN, extra=None):
    env = {**os.environ, "RELEASE_ASSETS_TEST": "1", "RELEASE_ASSETS_EXPORT_DIR": str(tree),
           "SOURCE_DATE_EPOCH": "1700000000", "REPO": "someone/suslik",
           "PATH": (gl_dir + ":" if gl_dir else "") + os.environ["PATH"]}
    env.pop("GITHUB_REPOSITORY", None)
    if origin is None:
        env.pop("SETUP_PAGE_ORIGIN", None)
    else:
        env["SETUP_PAGE_ORIGIN"] = origin
    env.update(extra or {})
    return subprocess.run([SCRIPT, version, str(out)], env=env, capture_output=True, text=True)


def sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def test_assets_are_the_three_files(fixture_tree, tmp_path, gl_dir):
    out = tmp_path / "out"
    r = run(fixture_tree, out, gl_dir)
    assert r.returncode == 0, r.stderr
    assert sorted(os.listdir(out)) == sorted(["SHA256SUMS", f"suslik-{V}.tar.gz", "setup.sh"])
    assert os.stat(out / "setup.sh").st_mode & 0o777 == 0o755


def test_sums_match_and_setup_pins_the_tarball(fixture_tree, tmp_path, gl_dir):
    out = tmp_path / "out"
    assert run(fixture_tree, out, gl_dir).returncode == 0
    lines = (out / "SHA256SUMS").read_text().splitlines()
    assert len(lines) == 2
    for line in lines:
        m = re.fullmatch(r"([0-9a-f]{64})  (\S+)", line)
        assert m and sha(out / m.group(2)) == m.group(1)
    setup = (out / "setup.sh").read_text()
    assert f"TARBALL_SHA256='{sha(out / f'suslik-{V}.tar.gz')}'" in setup
    assert f"VERSION='{V}'" in setup
    assert f"SETUP_PAGE_ORIGIN='{ORIGIN}'" in setup
    assert "REPO='someone/suslik'" in setup
    assert not re.search(r"@(VERSION|TARBALL_SHA256|REPO|SETUP_PAGE_ORIGIN)@", setup)


def test_tarball_layout_and_reproducibility(fixture_tree, tmp_path, gl_dir):
    out1, out2 = tmp_path / "o1", tmp_path / "o2"
    assert run(fixture_tree, out1, gl_dir).returncode == 0
    assert run(fixture_tree, out2, gl_dir).returncode == 0
    tb = out1 / f"suslik-{V}.tar.gz"
    with tarfile.open(tb) as tar:
        members = tar.getmembers()
        names = [m.name for m in members]
        assert names == sorted(names)
        for m in members:
            assert m.name == f"suslik-{V}" or m.name.startswith(f"suslik-{V}/"), m.name
            assert (m.uid, m.gid) == (0, 0)
            assert m.mtime == 1700000000
        assert tar.extractfile(f"suslik-{V}/VERSION").read().decode().strip() == V
    assert open(tb, "rb").read()[:4] == b"\x1f\x8b\x08\x00" and open(tb, "rb").read()[4:8] == b"\0\0\0\0"
    assert sha(tb) == sha(out2 / f"suslik-{V}.tar.gz")


@pytest.mark.parametrize("origin", [None, "", "http://setup.example.test", "setup.example.test", "https://Setup.Example.test"])
def test_refuses_without_an_https_origin(fixture_tree, tmp_path, gl_dir, origin):
    out = tmp_path / "out"
    r = run(fixture_tree, out, gl_dir, origin=origin)
    assert r.returncode != 0
    assert not out.exists() or os.listdir(out) == []


def test_the_page_url_gives_setup_sh_its_origin(fixture_tree, tmp_path, gl_dir):
    # release-draft.yml passes the page's URL; setup.sh lets that URL's origin read the status
    out = tmp_path / "out"
    r = run(fixture_tree, out, gl_dir, origin=None, extra={"SETUP_PAGE_URL": "https://page.example.test:8443/a/setup"})
    assert r.returncode == 0, r.stderr
    assert "SETUP_PAGE_ORIGIN='https://page.example.test:8443'\n" in (out / "setup.sh").read_text()


@pytest.mark.parametrize("url", ["http://page.example.test/setup", "page.example.test/setup", "https://Page.example.test/",
                                 "https://page.example.test/a'b", "https://page.example.test/a b"])
def test_refuses_a_page_url_that_is_not_https(fixture_tree, tmp_path, gl_dir, url):
    out = tmp_path / "out"
    r = run(fixture_tree, out, gl_dir, origin=ORIGIN, extra={"SETUP_PAGE_URL": url})
    assert r.returncode != 0 and "SETUP_PAGE_URL" in r.stderr
    assert not out.exists() or os.listdir(out) == []


def test_refuses_a_firebase_key_in_the_export(fixture_tree, tmp_path, gl_dir):
    (fixture_tree / "docs" / "my-app-firebase-adminsdk-abc.json").write_text("{}")
    out = tmp_path / "out"
    r = run(fixture_tree, out, gl_dir)
    assert r.returncode != 0 and "firebase" in r.stderr.lower()
    assert not out.exists() or os.listdir(out) == []


def test_refuses_a_leftover_placeholder(fixture_tree, tmp_path, gl_dir):
    p = fixture_tree / "scripts" / "setup.sh.in"
    p.write_text(p.read_text() + "\nEXTRA='@NOT_FILLED@'\n")
    r = run(fixture_tree, tmp_path / "out", gl_dir)
    assert r.returncode != 0 and "@NOT_FILLED@" in r.stderr


def test_refuses_when_gitleaks_finds_a_secret(fixture_tree, tmp_path, gl_dir):
    if not gl_dir:
        pytest.skip("no pinned gitleaks")
    key = "AKIA" + "QYLPMN5HFIQR7XYZ"
    (fixture_tree / "leak.txt").write_text(f"aws_access_key_id = {key}\n")
    r = run(fixture_tree, tmp_path / "out", gl_dir)
    assert r.returncode != 0
    assert key not in r.stdout + r.stderr



# ---- a full release pins its images by digest: images.lock in the tarball (setup.sh pins the tarball) and beside it

def _lock_tree(fixture_tree):
    """The export with what `images_lock.py check --root` reads: the script, pins.py and the compose file."""
    for f in ("images_lock.py", "pins.py"):
        shutil.copy(os.path.join(ROOT, "scripts", f), fixture_tree / "scripts" / f)
    (fixture_tree / "stack").symlink_to(os.path.join(ROOT, "stack"))
    names = subprocess.run(["python3", os.path.join(ROOT, "scripts", "pins.py"), "images"], capture_output=True,
                           text=True, check=True).stdout
    return [i["name"] for i in json.loads(names)]


def test_images_lock_goes_into_the_tarball_and_sha256sums(fixture_tree, tmp_path, gl_dir):
    names = _lock_tree(fixture_tree)
    lock = tmp_path / "images.lock"
    lock.write_text("".join(f"{n} ghcr.io/someone/suslik/{n}@sha256:{format(i + 1, 'x').rjust(64, '0')}\n"
                            for i, n in enumerate(names)))
    out = tmp_path / "out"
    r = run(fixture_tree, out, gl_dir, extra={"IMAGES_LOCK": str(lock)})
    assert r.returncode == 0, r.stderr
    assert sorted(os.listdir(out)) == sorted(["SHA256SUMS", f"suslik-{V}.tar.gz", "setup.sh", "images.lock"])
    assert f"{sha(out / 'images.lock')}  images.lock" in (out / "SHA256SUMS").read_text()
    with tarfile.open(out / f"suslik-{V}.tar.gz") as tar:
        assert tar.extractfile(f"suslik-{V}/images.lock").read() == lock.read_bytes()
    assert f"TARBALL_SHA256='{sha(out / f'suslik-{V}.tar.gz')}'" in (out / "setup.sh").read_text()


def test_a_lock_that_misses_an_image_is_refused(fixture_tree, tmp_path, gl_dir):
    names = _lock_tree(fixture_tree)
    lock = tmp_path / "images.lock"
    lock.write_text("".join(f"{n} ghcr.io/someone/suslik/{n}@sha256:{'a' * 64}\n" for n in names[1:]))
    r = run(fixture_tree, tmp_path / "out", gl_dir, extra={"IMAGES_LOCK": str(lock)})
    assert r.returncode != 0 and f"missing: {names[0]}" in r.stderr and not (tmp_path / "out").exists()


def _lock_and_inputs(fixture_tree, tmp_path):
    names = _lock_tree(fixture_tree)
    lock, inputs = tmp_path / "images.lock", tmp_path / "images.inputs"
    lock.write_text("".join(f"{n} ghcr.io/someone/suslik/{n}@sha256:{format(i + 1, 'x').rjust(64, '0')}\n"
                            for i, n in enumerate(names)))
    inputs.write_text("# inputs\n" + "".join(f"{n} {'e' * 64} 1800000000\n" for n in names))
    return names, lock, inputs


# images.inputs (scripts/image_reuse.py: what each image is built from) is an asset beside images.lock, listed in
# SHA256SUMS, never in the tarball: the next upstream build reads it to reuse an unchanged image.
def test_images_inputs_is_an_asset_in_sha256sums_and_not_in_the_tarball(fixture_tree, tmp_path, gl_dir):
    _names, lock, inputs = _lock_and_inputs(fixture_tree, tmp_path)
    out = tmp_path / "out"
    r = run(fixture_tree, out, gl_dir, extra={"IMAGES_LOCK": str(lock), "IMAGES_INPUTS": str(inputs)})
    assert r.returncode == 0, r.stderr
    assert sorted(os.listdir(out)) == sorted(["SHA256SUMS", f"suslik-{V}.tar.gz", "setup.sh", "images.lock", "images.inputs"])
    assert (out / "images.inputs").read_bytes() == inputs.read_bytes()
    assert f"{sha(out / 'images.inputs')}  images.inputs" in (out / "SHA256SUMS").read_text()
    with tarfile.open(out / f"suslik-{V}.tar.gz") as tar:
        assert not [n for n in tar.getnames() if n.endswith("images.inputs")]


def test_images_inputs_must_go_with_the_lock(fixture_tree, tmp_path, gl_dir):
    names, lock, inputs = _lock_and_inputs(fixture_tree, tmp_path)
    short = tmp_path / "short.inputs"                     # one image fewer than the lock names
    short.write_text("".join(f"{n} {'e' * 64} 1800000000\n" for n in names[1:]))
    r = run(fixture_tree, tmp_path / "out", gl_dir, extra={"IMAGES_LOCK": str(lock), "IMAGES_INPUTS": str(short)})
    assert r.returncode != 0 and "IMAGES_INPUTS does not go with IMAGES_LOCK" in r.stderr and not (tmp_path / "out").exists()
    r = run(fixture_tree, tmp_path / "out", gl_dir, extra={"IMAGES_INPUTS": str(inputs)})
    assert r.returncode != 0 and "IMAGES_INPUTS needs IMAGES_LOCK" in r.stderr and not (tmp_path / "out").exists()


def test_without_images_lock_there_is_none(fixture_tree, tmp_path, gl_dir):
    out = tmp_path / "out"
    assert run(fixture_tree, out, gl_dir).returncode == 0
    with tarfile.open(out / f"suslik-{V}.tar.gz") as tar:
        assert f"suslik-{V}/images.lock" not in tar.getnames()


# ---- the Telegram backup's prebuilt Go tools (TELEGRAM_TOOLS): assets in SHA256SUMS, their lines in the tarball

TOOL_ASSETS = [f"{t}-linux-{a}" for a in ("amd64", "arm64") for t in ("getmedia", "getcontacts", "getchatmembers", "tdl")]


def _tools(tmp_path, names=TOOL_ASSETS):
    d = tmp_path / "tools"
    d.mkdir()
    for n in names:
        (d / n).write_bytes(b"\x7fELF " + n.encode())
    return d


def test_the_telegram_tools_are_assets_listed_in_sha256sums_and_pinned_by_the_tarball(fixture_tree, tmp_path, gl_dir):
    out = tmp_path / "out"
    r = run(fixture_tree, out, gl_dir, extra={"TELEGRAM_TOOLS": str(_tools(tmp_path))})
    assert r.returncode == 0, r.stderr
    assert sorted(os.listdir(out)) == sorted(["SHA256SUMS", f"suslik-{V}.tar.gz", "setup.sh", *TOOL_ASSETS])
    sums = (out / "SHA256SUMS").read_text().splitlines()
    for name in TOOL_ASSETS:
        assert f"{sha(out / name)}  {name}" in sums
        assert (out / name).read_bytes() == (tmp_path / "tools" / name).read_bytes()
        assert os.stat(out / name).st_mode & 0o777 == 0o755
    # the tarball carries the same lines (setup.sh pins the tarball, so it pins the tools too)
    with tarfile.open(out / f"suslik-{V}.tar.gz") as tar:
        inside = tar.extractfile(f"suslik-{V}/telegram-backup/prebuilt/SHA256SUMS").read().decode().splitlines()
    assert inside == [l for l in sums if l.split("  ")[1] in TOOL_ASSETS] and len(inside) == 8
    assert f"TARBALL_SHA256='{sha(out / f'suslik-{V}.tar.gz')}'" in (out / "setup.sh").read_text()


@pytest.mark.parametrize("names,said", [
    (TOOL_ASSETS[1:], "TELEGRAM_TOOLS has no getmedia-linux-amd64"),
    (TOOL_ASSETS + ["rclone-linux-amd64"], "not the tools: rclone-linux-amd64"),
])
def test_telegram_tools_must_be_exactly_the_eight(fixture_tree, tmp_path, gl_dir, names, said):
    r = run(fixture_tree, tmp_path / "out", gl_dir, extra={"TELEGRAM_TOOLS": str(_tools(tmp_path, names))})
    assert r.returncode != 0 and said in r.stderr and not (tmp_path / "out").exists()


def test_without_telegram_tools_the_tarball_has_no_prebuilt_directory(fixture_tree, tmp_path, gl_dir):
    out = tmp_path / "out"
    assert run(fixture_tree, out, gl_dir).returncode == 0
    with tarfile.open(out / f"suslik-{V}.tar.gz") as tar:
        assert not any("/telegram-backup/prebuilt" in n for n in tar.getnames())


# ---- MANIFEST.sha256: every file of the tarball with its hash, so an update knows what is the release's

def test_the_manifest_lists_every_file_of_the_tarball_with_its_hash_and_not_itself(fixture_tree, tmp_path, gl_dir):
    (fixture_tree / "docs" / "with space.md").write_text("s\n")
    (fixture_tree / "docs" / "link.md").symlink_to("a.md")
    out = tmp_path / "out"
    r = run(fixture_tree, out, gl_dir, extra={"TELEGRAM_TOOLS": str(_tools(tmp_path))})
    assert r.returncode == 0, r.stderr
    with tarfile.open(out / f"suslik-{V}.tar.gz") as tar:
        top = f"suslik-{V}/"
        members = {m.name[len(top):]: m for m in tar.getmembers() if m.name.startswith(top)}
        lines = tar.extractfile(top + "MANIFEST.sha256").read().decode().splitlines()
        listed = dict(reversed(re.fullmatch(r"([0-9a-f]{64})  (.+)", line).groups()) for line in lines)
        files = {n: m for n, m in members.items() if m.isfile() or m.issym()}
        assert set(listed) == set(files) - {"MANIFEST.sha256"}
        assert [line.split("  ", 1)[1] for line in lines] == sorted(listed)
        for name, m in files.items():
            if name == "MANIFEST.sha256":
                continue
            want = (hashlib.sha256(b"symlink\0" + m.linkname.encode()).hexdigest() if m.issym()
                    else hashlib.sha256(tar.extractfile(m).read()).hexdigest())
            assert listed[name] == want, name
    # written last: VERSION and the tools' SHA256SUMS are in it, with what the tarball holds
    assert {"VERSION", "telegram-backup/prebuilt/SHA256SUMS", "docs/with space.md", "docs/link.md"} <= set(listed)


def test_an_export_with_its_own_manifest_is_refused(fixture_tree, tmp_path, gl_dir):
    (fixture_tree / "MANIFEST.sha256").write_text(f"{'0' * 64}  README.md\n")
    r = run(fixture_tree, tmp_path / "out", gl_dir)
    assert r.returncode != 0 and "own MANIFEST.sha256" in r.stderr and not (tmp_path / "out").exists()
