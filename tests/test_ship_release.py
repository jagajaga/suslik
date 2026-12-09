# SPDX-License-Identifier: AGPL-3.0-only
"""Updating the server from a release (scripts/ship-release, docs/UPDATES.md).

The invariants:
  * the server never builds an image and its stack is never taken `down`: it is started with
    `up -d --no-build`, from images built on the build machine;
  * the server runs a public commit plus its declared changes (scripts/patches.py) and nothing else: anything
    else stops the update, the declared changes move to the release with it, and one that would conflict stops
    the update before anything on the server has changed;
  * the images that ran before are kept as :prev (a second run does not overwrite them), and
    --rollback puts them and the checkout back;
  * every remote script reaches the other machine as `bash -s`, whatever its login shell.
The remote halves run here against a real git checkout and a fake docker; nothing is contacted.
"""
import json
import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHIP = os.path.join(ROOT, "scripts", "ship-release")
TARGET = os.path.join(ROOT, "scripts", "updates", "ship-target.sh")


# Invented hosts. The real ones live only in each dev box's git-ignored config/ship.local, which the
# tests never read (SHIP_CONFIG points away from it).
SETTINGS = {"SHIP_BUILD_HOST": "builder.example", "SHIP_TARGET": "suslik.example", "SHIP_TARGET_DIR": "/srv/suslik"}
NO_SETTINGS = {k: v for k, v in os.environ.items() if not k.startswith("SHIP_")} | {"SHIP_CONFIG": os.devnull}


def ship(*args, env=None):
    return subprocess.run([SHIP, *args], capture_output=True, text=True, cwd=ROOT, timeout=60,
                          env=NO_SETTINGS | SETTINGS if env is None else env)


def commands(out: str) -> list[str]:
    """The command lines of a dry run (indented under each step)."""
    return [line.strip() for line in out.splitlines() if line.startswith("   ")]


# ----------------------------------------------------------------------------- the dry run

def test_dry_run_prints_every_step_on_the_configured_hosts_and_contacts_nothing():
    r = ship("--dry-run", "v1.2.3")
    assert r.returncode == 0, r.stderr
    steps = re.findall(r"^== \d+\. \[([^\]]+)\] (.*) ==$", r.stdout, re.M)
    t, b = "suslik.example", "builder.example"
    assert [host for host, _ in steps] == [t, t, b, b, t, f"{b} -> {t}", t, t, t]
    out = r.stdout
    order = ["settings /srv/suslik", "preflight /srv/suslik", "git archive", "ship-build.sh build",
             "rotate mybot/NAME:latest", "docker save", "tag v1.2.3", "update /srv/suslik",
             "scripts/stack up -d --no-build", "health /srv/suslik 600"]
    assert [out.index(s) for s in order] == sorted(out.index(s) for s in order)
    assert "dry run: nothing was contacted or changed" in out


def test_dry_run_never_builds_on_the_server_never_runs_down_and_sends_scripts_as_bash_s():
    for args in (["v1.2.3"], ["origin/main"], ["--rollback"]):
        cmds = commands(ship("--dry-run", *args).stdout)
        assert cmds
        assert not [c for c in cmds if re.search(r"\bdown\b", c)]
        assert all("--no-build" in c for c in cmds if "stack up" in c)
        for c in cmds:
            if c.startswith("ssh suslik.example"):
                assert "bash -s" in c and "build" not in c.split("<")[0], c
            if c.startswith("ssh builder.example") and "docker save" not in c:
                assert "bash -s" in c, c
        assert not [c for c in cmds if re.match(r"ssh suslik\.example .*ship-build\.sh", c)]


def test_dry_run_takes_the_hosts_and_directories_given():
    r = ship("--dry-run", "--build-host", "builder.lan", "--target", "me@box", "--target-dir", "/srv/s",
             "--build-dir", "work/ship", "--health-timeout", "30", "v2.0.0")
    assert r.returncode == 0, r.stderr
    assert "builder.example" not in r.stdout and "suslik.example" not in r.stdout and "/srv/suslik" not in r.stdout
    assert "ssh builder.lan bash -s < scripts/updates/ship-build.sh build $HOME/work/ship/trees/v2.0.0-" in r.stdout
    assert "ship-target.sh update /srv/s" in r.stdout and "health /srv/s 30" in r.stdout
    assert "| ssh me@box 'gzip -dc | docker load'" in r.stdout


def test_no_host_or_directory_is_built_in(tmp_path):
    for args, says in ((["v1.0.0"], "SHIP_TARGET"), (["--target", "s.example", "v1.0.0"], "SHIP_TARGET_DIR"),
                       (["--target", "s.example", "--target-dir", "/srv/s", "v1.0.0"], "SHIP_BUILD_HOST")):
        r = ship("--dry-run", *args, env=NO_SETTINGS)
        assert r.returncode == 2 and says in r.stderr and "==" not in r.stdout, (r.stdout, r.stderr)
    # a rollback needs no build machine
    assert ship("--dry-run", "--rollback", "--target", "s.example", "--target-dir", "/srv/s",
                env=NO_SETTINGS).returncode == 0


def test_the_local_config_is_read_and_the_environment_and_options_win(tmp_path):
    conf = tmp_path / "ship.local"
    conf.write_text("# mine\nSHIP_BUILD_HOST=b.example\nSHIP_TARGET='t.example'\n\nSHIP_TARGET_DIR=\"/srv/conf\"\n")
    env = NO_SETTINGS | {"SHIP_CONFIG": str(conf)}
    out = ship("--dry-run", "v1.0.0", env=env).stdout
    assert "built on b.example, shipped to t.example:/srv/conf" in out
    out = ship("--dry-run", "v1.0.0", env=env | {"SHIP_TARGET": "e.example"}).stdout
    assert "shipped to e.example:/srv/conf" in out
    out = ship("--dry-run", "--target", "o.example", "v1.0.0", env=env | {"SHIP_TARGET": "e.example"}).stdout
    assert "shipped to o.example:/srv/conf" in out


def test_the_local_config_is_read_never_run(tmp_path):
    conf = tmp_path / "ship.local"
    conf.write_text(f"touch {tmp_path}/ran\n")
    r = ship("--dry-run", "v1.0.0", env=NO_SETTINGS | {"SHIP_CONFIG": str(conf)})
    assert r.returncode == 2 and "not a SHIP_BUILD_HOST" in r.stderr and not (tmp_path / "ran").exists()


def test_the_local_config_is_git_ignored():
    r = subprocess.run(["git", "check-ignore", "-q", "config/ship.local"], cwd=ROOT)
    assert r.returncode == 0


def test_only_a_release_gets_a_version_tag():
    assert "tag them v1.2.3 as well" in ship("--dry-run", "v1.2.3").stdout
    for ref in ("origin/main", "v1.2.3-rc.1", "v0.9.0-setup.17"):
        r = ship("--dry-run", ref)
        assert r.returncode == 0, r.stderr
        assert "as well" not in r.stdout and " tag v" not in r.stdout


def test_a_ref_is_resolved_to_its_commit_here():
    head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=ROOT).stdout.strip()
    r = ship("--dry-run", "HEAD")
    assert f"preflight /srv/suslik {head}" in r.stdout


def test_rollback_dry_run():
    r = ship("--dry-run", "--rollback")
    assert r.returncode == 0, r.stderr
    assert "ship-target.sh rollback /srv/suslik" in r.stdout
    assert "docker tag mybot/NAME:prev mybot/NAME:latest" in r.stdout
    assert "ship-build" not in r.stdout and "docker save" not in r.stdout


# ----------------------------------------------------------------------------- arguments

@pytest.mark.parametrize("args,says", [
    ([], "scripts/ship-release [OPTIONS] vX.Y.Z"),
    (["--dry-run"], "scripts/ship-release [OPTIONS] vX.Y.Z"),
    (["--frobnicate", "v1.0.0"], "unknown option --frobnicate"),
    (["v1.0.0", "v1.0.1"], "one release or ref only"),
    (["--rollback", "v1.0.0"], "--rollback takes no release or ref"),
    (["--target"], "--target needs a value"),
    (["--target", "", "v1.0.0"], "--target needs a value"),
    (["--target", "a;reboot", "v1.0.0"], "bad target"),
    (["--build-host", "$(id)", "v1.0.0"], "bad build host"),
    (["--target-dir", "relative/dir", "v1.0.0"], "absolute plain path"),
    (["--target-dir", "/srv/a b", "v1.0.0"], "absolute plain path"),
    (["--build-dir", "/abs", "v1.0.0"], "under the build machine's home"),
    (["--build-dir", "../up", "v1.0.0"], "under the build machine's home"),
    (["--health-timeout", "soon", "v1.0.0"], "takes seconds"),
    (["v1.0.0;id"], "bad release or ref"),
    (["-x"], "unknown option -x"),
])
def test_bad_arguments_are_refused_before_anything_runs(args, says):
    r = ship("--dry-run", *args) if "--dry-run" not in args and args else ship(*args)
    assert r.returncode == 2, (r.stdout, r.stderr)
    assert says in r.stderr
    assert "==" not in r.stdout


def test_an_unknown_ref_is_refused_outside_a_dry_run(tmp_path):
    env = NO_SETTINGS | SETTINGS | {"PATH": f"{tmp_path}:{os.environ['PATH']}"}
    (tmp_path / "ssh").write_text("#!/bin/sh\necho contacted >&2; exit 99\n")
    (tmp_path / "ssh").chmod(0o755)
    r = subprocess.run([SHIP, "no-such-branch-anywhere"], capture_output=True, text=True, cwd=ROOT, env=env)
    assert r.returncode == 1 and "unknown release or ref" in r.stderr and "contacted" not in r.stderr


# ----------------------------------------------------------------------------- the server's half

FAKE_DOCKER = r"""#!/usr/bin/env bash
# A docker with an image store of files: $DOCKER_STATE/<name with / as %> holds the image's id.
f() { printf '%s/%s' "$DOCKER_STATE" "${1//\//%}"; }
echo "docker $*" >> "$LOG"
case "$1 $2" in
  "image inspect") [ -f "$(f "$5")" ] && cat "$(f "$5")" || exit 1 ;;
  "image ls") for p in "$DOCKER_STATE"/*; do n="${p##*/}"; n="${n//%//}"; [[ $n == mybot/*:prev ]] && echo "$n"; done; true ;;
  tag*) cp "$(f "$2")" "$(f "$3")" ;;
  *) exit 0 ;;
esac
"""
FAKE_STACK = """#!/usr/bin/env bash
echo "stack $*" >> "$LOG"
if [ "$1" = ps ]; then printf 'scheduler\\trunning\\thealthy\\tmybot/scheduler:latest\\nedge\\trunning\\t\\tcaddy:2\\n'; fi
"""


GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, env=GIT_ENV,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def server(tmp_path):
    """origin with main at A then release v1.1.0 at B; the server's checkout at A plus one declared change."""
    origin, seed, co = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "suslik"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(seed))
    (seed / "scripts").mkdir()
    (seed / "scripts" / "stack").write_text(FAKE_STACK)
    (seed / "scripts" / "stack").chmod(0o755)
    shutil.copy(os.path.join(ROOT, "scripts", "changelog.py"), seed / "scripts" / "changelog.py")
    shutil.copy(os.path.join(ROOT, "scripts", "patches.py"), seed / "scripts" / "patches.py")
    (seed / "config").mkdir()
    (seed / "config" / "instance_settings.sh").write_text("instance_settings_file() { :; }\n")
    (seed / "skill.md").write_text("upstream\n")
    git(seed, "add", "-A"); git(seed, "commit", "-qm", "A"); git(seed, "push", "-q", "origin", "main")
    git(tmp_path, "clone", "-q", str(origin), str(co))
    git(co, "switch", "-q", "-c", "server-std")
    patches = tmp_path / "patches"
    patches.mkdir()
    (patches / "01-owner-edit.patch").write_text(
        "diff --git a/local.md b/local.md\nnew file mode 100644\n--- /dev/null\n+++ b/local.md\n@@ -0,0 +1 @@\n+the owner's edit\n")
    (patches / "01-owner-edit.json").write_text(json.dumps({"title": "the owner's edit", "reason": "his own", "state": "applied"}))
    (co / "local.md").write_text("the owner's edit\n")
    (seed / "release.txt").write_text("1.1.0\n")
    git(seed, "add", "-A"); git(seed, "commit", "-qm", "B", "-m", "Changelog: You can pin a chat\nto the top."); git(seed, "tag", "v1.1.0")
    git(seed, "push", "-q", "origin", "main", "v1.1.0")
    bin_ = tmp_path / "bin"; bin_.mkdir()
    (bin_ / "docker").write_text(FAKE_DOCKER); (bin_ / "docker").chmod(0o755)
    state = tmp_path / "docker"; state.mkdir()
    env = {**GIT_ENV, "PATH": f"{bin_}:{os.environ['PATH']}", "DOCKER_STATE": str(state),
           "LOG": str(tmp_path / "log"), "SUSLIK_PATCHES_DIR": str(patches)}
    return {"co": co, "seed": seed, "env": env, "state": state, "log": tmp_path / "log", "patches": patches,
            "release": git(seed, "rev-parse", "v1.1.0")}


def target(s, *args):
    """ship-target.sh sent the way ship-release sends it: arguments in front, through `bash -s`."""
    script = "set -- " + " ".join(f"'{a}'" for a in args) + "\n" + open(TARGET, encoding="utf-8").read()
    return subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True, env=s["env"], timeout=60)


def image(s, name, id_=None):
    p = s["state"] / name.replace("/", "%")
    if id_ is not None:
        p.write_text(id_ + "\n")
    return p.read_text().strip() if p.exists() else None


def log(s):
    return s["log"].read_text() if s["log"].exists() else ""


def test_preflight_fits_the_declared_changes_without_touching_the_checkout(server):
    head = git(server["co"], "rev-parse", "HEAD")
    r = target(server, "preflight", str(server["co"]), server["release"])
    assert r.returncode == 0, r.stderr
    assert "01-owner-edit" in r.stdout and "applies" in r.stdout
    assert git(server["co"], "rev-parse", "HEAD") == head
    assert (server["co"] / "local.md").read_text() == "the owner's edit\n"
    assert git(server["co"], "worktree", "list").count("\n") == 0        # no throwaway one left


def test_a_declared_change_that_conflicts_holds_the_update_with_nothing_changed(server):
    co, seed = server["co"], server["seed"]
    (server["patches"] / "02-skill.patch").write_text(
        "diff --git a/skill.md b/skill.md\n--- a/skill.md\n+++ b/skill.md\n@@ -1 +1 @@\n-upstream\n+owner\n")
    (server["patches"] / "02-skill.json").write_text(json.dumps({"title": "owner edits the skill", "reason": "r"}))
    (co / "skill.md").write_text("owner\n")
    (seed / "skill.md").write_text("release\n"); git(seed, "commit", "-qam", "C"); git(seed, "tag", "v1.2.0")
    git(seed, "push", "-q", "origin", "main", "v1.2.0")
    head = git(co, "rev-parse", "HEAD")
    r = target(server, "preflight", str(co), git(seed, "rev-parse", "v1.2.0"))
    assert r.returncode == 4 and "waits" in r.stderr and "Nothing was changed" in r.stderr, r.stderr
    assert "02-skill" in r.stdout and "blocked" in r.stdout
    waiting = json.loads((server["patches"] / "status.json").read_text())["waiting"]
    assert waiting["patch"] == "02-skill" and waiting["release"] == "v1.2.0"      # the apps show it
    assert git(co, "rev-parse", "HEAD") == head and (co / "skill.md").read_text() == "owner\n"
    assert "stack" not in log(server)


def test_preflight_refuses_an_undeclared_edit_a_local_commit_and_a_commit_origin_lacks(server):
    co = server["co"]
    (co / "skill.md").write_text("half done\n")
    r = target(server, "preflight", str(co), server["release"])
    assert r.returncode == 4 and "not the public code plus its declared changes" in r.stderr and "skill.md" in r.stderr
    git(co, "checkout", "-q", "skill.md")
    (co / "other.md").write_text("x\n"); git(co, "add", "other.md"); git(co, "commit", "-qm", "a local commit")
    r = target(server, "preflight", str(co), server["release"])
    assert r.returncode == 4 and "on no branch of the public repository" in r.stderr
    git(co, "reset", "-q", "--hard", "HEAD~1"); (co / "local.md").write_text("the owner's edit\n")
    r = target(server, "preflight", str(co), "0" * 40)
    assert r.returncode == 1 and "not on origin" in r.stderr


def test_settings_refuse_the_older_layout(server):
    r = target(server, "settings", str(server["co"]))
    assert r.returncode == 3 and "hardened layout only" in r.stderr
    server["env"].update(STACK_LAYOUT="hardened", MODULES="auth,sync", OPENCLAW_IMAGE="mybot/openclaw-browser:2026.11.4",
                         NEO4J_PASSWORD="secret-value")
    r = target(server, "settings", str(server["co"]))
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == ["STACK_LAYOUT=hardened", "MODULES=auth,sync",
                                     "OPENCLAW_IMAGE=mybot/openclaw-browser:2026.11.4"]


def test_settings_name_the_gateway_image_the_openclaw_update_wrote_into_dot_env(server):
    server["env"].update(STACK_LAYOUT="hardened", MODULES="auth")
    (server["co"] / ".env").write_text("# derived image\nOPENCLAW_IMAGE=mybot/openclaw-browser:2026.11.4\nNEO4J_PASSWORD=x\n")
    r = target(server, "settings", str(server["co"]))
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == ["STACK_LAYOUT=hardened", "MODULES=auth", "OPENCLAW_IMAGE=mybot/openclaw-browser:2026.11.4"]


def test_update_moves_to_the_release_with_the_declared_changes_and_starts_without_building(server):
    co = server["co"]
    git(co, "fetch", "-q", "--tags", "origin")
    r = target(server, "update", str(co), server["release"])
    assert r.returncode == 0, r.stderr
    assert git(co, "rev-parse", "HEAD") == server["release"], "exactly the public commit: no local commit"
    assert (co / "local.md").read_text() == "the owner's edit\n", "the declared change is on the files again"
    assert git(co, "symbolic-ref", "--short", "HEAD") == "server-std"
    assert log(server).splitlines() == ["stack up -d --no-build"]
    baked = json.loads((co / ".git" / "suslik-whats-new.json").read_text())   # Settings > Updates, no network needed
    assert baked["commit"] == git(co, "rev-parse", "--short", "HEAD") and baked["since"] == "v1.1.0" and baked["days"] == []


def test_rotate_keeps_the_running_images_as_prev_once(server):
    image(server, "mybot/scheduler:latest", "sha256:old")
    r = target(server, "rotate", "mybot/scheduler:latest=sha256:new", "mybot/backup:latest=sha256:b")
    assert r.returncode == 0, r.stderr
    assert image(server, "mybot/scheduler:prev") == "sha256:old"
    assert image(server, "mybot/backup:prev") is None                    # nothing ran before
    image(server, "mybot/scheduler:latest", "sha256:new")                 # loaded; a second run
    target(server, "rotate", "mybot/scheduler:latest=sha256:new")
    assert image(server, "mybot/scheduler:prev") == "sha256:old"
    r = target(server, "rotate", "mybot/openclaw-browser:2026.11.4=sha256:x")
    assert r.returncode == 1 and "refusing" in r.stderr


def test_tag_takes_only_a_release_version(server):
    image(server, "mybot/scheduler:latest", "sha256:new")
    assert target(server, "tag", "v1.1.0", "mybot/scheduler:latest").returncode == 0
    assert image(server, "mybot/scheduler:v1.1.0") == "sha256:new"
    assert target(server, "tag", "main", "mybot/scheduler:latest").returncode == 1


def test_rollback_puts_the_images_and_the_checkout_back(server):
    co = server["co"]
    before = git(co, "rev-parse", "HEAD")
    git(co, "fetch", "-q", "--tags", "origin")
    assert target(server, "update", str(co), server["release"]).returncode == 0
    image(server, "mybot/scheduler:prev", "sha256:old")
    image(server, "mybot/scheduler:latest", "sha256:new")
    r = target(server, "rollback", str(co))
    assert r.returncode == 0, r.stderr
    assert image(server, "mybot/scheduler:latest") == "sha256:old"
    assert git(co, "rev-parse", "HEAD") == before
    assert (co / "local.md").read_text() == "the owner's edit\n"
    assert log(server).splitlines()[-1] == "stack up -d --no-build"
    assert not [line for line in log(server).splitlines() if re.search(r"\bdown\b", line)]


def test_rollback_without_prev_images_changes_nothing(server):
    r = target(server, "rollback", str(server["co"]))
    assert r.returncode == 1 and "nothing to roll back" in r.stderr and log(server).count("stack") == 0


def test_health_prints_the_services_when_all_are_up(server):
    r = target(server, "health", str(server["co"]), "5")
    assert r.returncode == 0, r.stderr
    assert "every service is up" in r.stdout and "scheduler" in r.stdout and "mybot/scheduler:latest" in r.stdout


def test_the_build_never_takes_the_gateway_and_the_build_is_capped():
    text = open(os.path.join(ROOT, "scripts", "updates", "ship-build.sh"), encoding="utf-8").read()
    assert r'mybot/[a-z0-9][a-z0-9._-]*:latest' in text                  # never OPENCLAW_IMAGE's tag
    assert "memory=$MEMORY" in text and "cpu-quota=$((CPUS * 100000))" in text and "nice -n 10" in text
    assert re.search(r"^MEMORY=(\d+)g$", text, re.M) and int(re.search(r"^MEMORY=(\d+)g$", text, re.M)[1]) <= 50
    assert int(re.search(r"^CPUS=(\d+)$", text, re.M)[1]) <= 16


def test_the_build_takes_the_job_only_images_too():
    """backup, telegram-backup and whatsapp-importer are in the `jobs` profile: never up, but run by jobs, so a
    release that left them out would keep the server's old (and, for the image clean-up, unlabelled) builds."""
    text = open(os.path.join(ROOT, "scripts", "updates", "ship-build.sh"), encoding="utf-8").read()
    assert '"$tree/scripts/stack" --profile jobs config --format json' in text
    assert '"$tree/scripts/stack" --profile jobs build --builder' in text


def test_the_first_ship_onto_a_checkout_from_before_the_list_runs_the_releases_own_copy(server):
    """A server whose checkout predates scripts/patches.py (and so has nothing declared) is checked and moved with
    the copy in the release being shipped."""
    co, seed = server["co"], server["seed"]
    # The checkout at a commit without patches.py, nothing declared; the release has it.
    git(seed, "rm", "-q", "scripts/patches.py"); git(seed, "commit", "-qm", "old"); git(seed, "push", "-q", "origin", "main")
    shutil.copy(os.path.join(ROOT, "scripts", "patches.py"), seed / "scripts" / "patches.py")
    git(seed, "add", "-A"); git(seed, "commit", "-qm", "D"); git(seed, "push", "-q", "origin", "main")
    release = git(seed, "rev-parse", "HEAD")
    git(co, "fetch", "-q", "origin"); git(co, "reset", "-q", "--hard", "origin/main~1")
    (co / "local.md").unlink(missing_ok=True)
    for f in server["patches"].iterdir():
        f.unlink()
    assert not (co / "scripts" / "patches.py").exists()
    r = target(server, "preflight", str(co), release)
    assert r.returncode == 0, r.stderr
    r = target(server, "update", str(co), release)
    assert r.returncode == 0, r.stderr
    assert git(co, "rev-parse", "HEAD") == release and (co / "scripts" / "patches.py").exists()
