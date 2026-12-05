# SPDX-License-Identifier: AGPL-3.0-only
"""The mirror guard (scripts/backup.py check_mirror) against REAL restic and rclone, on invented data.

Not part of the pytest run (it needs the tools). Run it in the backup image with python3 added:
    docker build -t suslik-backup-real -f - stack/backup <<'EOF'
    FROM <the image stack/backup/Dockerfile builds>
    RUN apk add --no-cache python3
    EOF
    docker run --rm -v "$PWD:/w:ro" suslik-backup-real python3 /w/tests/real/mirror_guard_real.py
Each scenario runs for a plain folder and for an rclone remote of type local. A refused mirror must be byte for byte
what it was; a synced one must open with this backup's password and pass `restic check`.
"""
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "scripts"))
import backup as b  # noqa: E402

ROOT = tempfile.mkdtemp(prefix="mirror-real-")
PW, OTHER_PW = f"{ROOT}/pw", f"{ROOT}/pw-other"
open(PW, "w").write("invented password one\n")
open(OTHER_PW, "w").write("invented password two\n")
os.environ["RCLONE_CONFIG_LOC_TYPE"] = "local"     # an rclone remote "loc:" that is a local disk
b.HARDENED, b.RESTIC, b.RCLONE = False, "restic", "rclone"
b.PASSWORD_FILE, b.CACHE_DIR = PW, f"{ROOT}/cache"
failures = []


def sh(*cmd, pw=PW, repo=None, ok=True):
    env = dict(os.environ, RESTIC_PASSWORD_FILE=pw, RESTIC_CACHE_DIR=f"{ROOT}/cache")
    if repo:
        env["RESTIC_REPOSITORY"] = repo
    r = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if ok and r.returncode != 0:
        raise RuntimeError(f"{cmd}: {r.stderr[-400:]}")
    return r


def fingerprint(path):
    if not os.path.exists(path):
        return None
    h = hashlib.sha256()
    for d, _, files in sorted(os.walk(path)):
        for f in sorted(files):
            p = os.path.join(d, f)
            h.update(os.path.relpath(p, path).encode())
            h.update(open(p, "rb").read())
    return h.hexdigest()


def new_source(version=2):
    src = tempfile.mkdtemp(dir=ROOT)
    repo = f"{src}/restic"
    sh("restic", "init", "--repository-version", str(version), repo=repo)
    data = tempfile.mkdtemp(dir=ROOT)
    for i in range(3):
        open(f"{data}/note-{i}.md", "w").write(f"invented note {i}\n" * 200)
    sh("restic", "backup", data, "--host", "h", repo=repo)
    b.BUCKET, b.REPOSITORY = src, f"rclone:{repo}"
    return repo, data


def mirror_sync():
    """The mirror step of a nightly run: the check, then exactly the sync the backup runs."""
    st, why = b.check_mirror()
    if st == "ok":
        b.mirror_config_in_step()
    if st in ("ok", "new"):
        r = b.rclone(["sync", f"{b.BUCKET}/restic", b.MIRROR, "--size-only", "--transfers", "4",
                      "--max-delete", str(b.mirror_max_delete()), "-q"], check=False, capture=True)
        if r.returncode:
            raise RuntimeError("sync failed: " + r.stderr[-300:])
    return st, why


def opens(mirror_dir):
    return sh("restic", "check", repo=mirror_dir, ok=False).returncode == 0 and \
        sh("restic", "snapshots", repo=mirror_dir, ok=False).returncode == 0


def expect(name, kind, got, want, mirror_dir, before=None, must_open=False):
    st = got[0]
    line = f"{kind:6} {name:52} {st:9}"
    bad = st != want
    if want in ("refused", "unchecked") and before is not None and fingerprint(mirror_dir) != before:
        bad, line = True, line + " CHANGED"
    if must_open and not opens(mirror_dir):
        bad, line = True, line + " DOES NOT OPEN"
    print(("FAIL " if bad else "ok   ") + line + ("" if not bad else f" (wanted {want}: {got[1]})"))
    if bad:
        failures.append(name)


for kind in ("folder", "remote"):
    def place():
        d = tempfile.mkdtemp(dir=ROOT)
        m = f"{d}/mirror"
        b.MIRROR = m if kind == "folder" else f"loc:{m}"
        return m

    repo, data = new_source()
    m = place()
    expect("missing folder: first copy", kind, mirror_sync(), "new", m, must_open=True)
    open(f"{data}/note-9.md", "w").write("later\n")
    sh("restic", "backup", data, "--host", "h", repo=repo)
    expect("this backup: synced", kind, mirror_sync(), "ok", m, must_open=True)

    m = place(); os.makedirs(f"{m}/lost+found")
    expect("fresh disk (lost+found only): first copy", kind, mirror_sync(), "new", m, must_open=True)

    m = place(); os.makedirs(m)
    sh("restic", "init", pw=OTHER_PW, repo=m)
    before = fingerprint(m)
    expect("another repository, another password: untouched", kind, mirror_sync(), "refused", m, before)

    m = place(); os.makedirs(m)
    sh("restic", "init", repo=m)
    before = fingerprint(m)
    expect("another repository, same password: untouched", kind, mirror_sync(), "refused", m, before)

    m = place(); os.makedirs(f"{m}/Photos")
    open(f"{m}/Photos/cat.jpg", "wb").write(os.urandom(2048))
    before = fingerprint(m)
    expect("a folder of photos: untouched", kind, mirror_sync(), "refused", m, before)

    # An interrupted first copy: config and data/ arrive before keys/ (sorted order), and a killed rclone leaves .partial.
    m = place()
    shutil.copytree(repo, m, ignore=shutil.ignore_patterns("keys", "index", "snapshots"))
    first = next(d for d in sorted(os.listdir(f"{m}/data")) if os.listdir(f"{m}/data/{d}"))
    pack = sorted(os.listdir(f"{m}/data/{first}"))[0]
    shutil.copy(f"{m}/data/{first}/{pack}", f"{m}/data/{first}/{pack}.3fa9c1.partial")
    expect("interrupted first copy (config, data, .partial): completed", kind, mirror_sync(), "new", m, must_open=True)

    # An interrupted copy, then a prune on the source removed packs the half copy has.
    m = place()
    shutil.copytree(repo, m, ignore=shutil.ignore_patterns("keys", "snapshots"))
    snaps = sh("restic", "snapshots", "--json", repo=repo).stdout
    import json
    oldest = json.loads(snaps)[0]["id"]
    sh("restic", "forget", oldest, "--prune", repo=repo)
    expect("interrupted copy, then a prune on the source: completed", kind, mirror_sync(), "new", m, must_open=True)

    # A format upgrade on the source: the mirror's config differs in bytes, the id is the same.
    repo, data = new_source(version=1)
    m = place()
    expect("v1 repository: first copy", kind, mirror_sync(), "new", m, must_open=True)
    sh("restic", "migrate", "upgrade_repo_v2", repo=repo)
    open(f"{data}/note-8.md", "w").write("after the upgrade\n")
    sh("restic", "backup", data, "--host", "h", repo=repo)
    expect("after upgrade_repo_v2 on the source: still this backup", kind, mirror_sync(), "ok", m, must_open=True)
    v = sh("restic", "cat", "config", repo=m).stdout
    if '"version": 2' not in v and '"version":2' not in v:
        failures.append("upgrade config"); print("FAIL the mirror's config is still version 1:", v[:80])

print(f"\n{len(failures)} failed" if failures else "\nall scenarios passed")
shutil.rmtree(ROOT, ignore_errors=True)
sys.exit(1 if failures else 0)
