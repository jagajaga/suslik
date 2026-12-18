# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/stack's `run --pull` on a docker-compose whose `run` has no such flag (2.28.0: "unknown flag: --pull",
exit 16). On 2026-12-17 that stopped an experimental instance's graph refresh before its pass over the sealed items
started; the same flag reaches compose from circles' jobs and from `./install module login circles`. Each caller's own
arguments are run here through scripts/stack against a stand-in for docker, and each mutant at the end breaks one rule
of the fix in a copy of scripts/stack, which these checks must then catch."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

OLD_HELP = ("      --no-deps               Don't start linked services\n"
            "      --quiet-pull            Pull without printing progress information\n"
            "      --rm                    Automatically remove the container when it exits\n")
NEW_HELP = OLD_HELP + "      --pull string           Pull image before running (\"always\"|\"missing\"|\"never\")\n"

FAKE = r'''#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
for last; do :; done
case "$*" in
  "compose version") exit 0 ;;
  "compose run --help") printf '%s' "$RUN_HELP"; exit 0 ;;
  "image inspect "*) [ -n "$IMAGE_HERE" ]; exit $? ;;
  *" config --images "*) echo "registry.example/someone/bot/$last:v1"; exit 0 ;;
esac
exit 0
'''

# each caller's arguments as it gives them (the guard below keeps them equal to the source), and what must reach
# compose after `run` on a compose without `run --pull`
REFRESH = (["run", "--rm", "--no-deps", "contour-seal", "--prune"], "--rm --no-deps contour-seal --prune", "contour-seal")
JOBS = (["run", "--rm", "--no-deps", "--pull", "never", "--label", "suslik.circles-job=desk-export", "desk-export"],
        "--rm --no-deps --label suslik.circles-job=desk-export desk-export", "desk-export")
LOGIN = (["run", "--rm", "--no-deps", "--pull", "never", "--name", "circles-login-7", "circles-login", "genesis.py", "login",
          "--pull", "x"], "--rm --no-deps --name circles-login-7 circles-login genesis.py login --pull x", "circles-login")


def stack(tmp: Path, args, root: Path = ROOT, help_text: str = OLD_HELP, here: bool = True):
    """(exit code, output, docker's calls) of scripts/stack ARGS with the stand-in docker; images pulled (IMAGE_SOURCE)."""
    tmp.mkdir(parents=True, exist_ok=True)
    (tmp / "bin").mkdir(exist_ok=True)
    (tmp / "bin" / "docker").write_text(FAKE, encoding="utf-8")
    (tmp / "bin" / "docker").chmod(0o755)
    log = tmp / "calls"
    log.write_text("")
    (tmp / "instance.env").write_text("STACK_LAYOUT=hardened\nMODULES=auth\nIMAGE_SOURCE=pull\n"
                                      "IMAGE_NAMESPACE=someone/bot\nIMAGE_TAG=v1\n", encoding="utf-8")
    env = {"PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "MYBOT_INSTANCE_ENV": str(tmp / "instance.env"),
           "HOME": str(tmp), "FAKE_LOG": str(log), "RUN_HELP": help_text, "IMAGE_HERE": "1" if here else ""}
    r = subprocess.run([str(root / "scripts" / "stack"), *args], capture_output=True, text=True, env=env, timeout=60)
    return r.returncode, r.stdout + r.stderr, log.read_text().splitlines()


def runs(calls):
    """What reached compose after the project's own flags, for each `run` that was started."""
    return [c.split(" --profile embedder run ", 1)[1] for c in calls if " --profile embedder run " in c]


# ----------------------------------------------------------------------------- the checks

def check_old_compose_runs_each_caller_without_the_flag(tmp: Path, root: Path = ROOT):
    for i, (args, want, service) in enumerate((REFRESH, JOBS, LOGIN)):
        rc, out, calls = stack(tmp / f"c{i}", args, root)
        assert rc == 0, out
        assert runs(calls) == [want], (args, calls)
        # the images of the service itself were looked for, and none was pulled: they are here
        assert any(c.endswith(f" config --images {service}") for c in calls), calls
        assert f"image inspect registry.example/someone/bot/{service}:v1" in calls, calls
        assert not any(" pull " in f" {c} " for c in calls), calls


def check_never_with_the_image_missing_starts_and_pulls_nothing(tmp: Path, root: Path = ROOT):
    for i, (args, _, _) in enumerate((JOBS, LOGIN)):
        rc, out, calls = stack(tmp / f"n{i}", args, root, here=False)
        assert rc != 0 and "--pull never" in out, out
        assert runs(calls) == [] and not any(" pull " in f" {c} " for c in calls), calls


def check_missing_with_the_image_missing_pulls_it_before_the_run(tmp: Path, root: Path = ROOT):
    rc, out, calls = stack(tmp / "m", REFRESH[0], root, here=False)
    assert rc == 0, out
    pulled = [i for i, c in enumerate(calls) if c.endswith(" pull --quiet contour-seal")]
    started = [i for i, c in enumerate(calls) if " --profile embedder run " in c]
    assert pulled and started and pulled[0] < started[0], calls
    assert runs(calls) == [REFRESH[1]], calls


def check_a_compose_with_run_pull_gets_it_as_given(tmp: Path, root: Path = ROOT):
    rc, out, calls = stack(tmp / "new0", REFRESH[0], root, help_text=NEW_HELP)
    assert rc == 0 and runs(calls) == ["--pull missing --rm --no-deps contour-seal --prune"], calls
    rc, out, calls = stack(tmp / "new1", JOBS[0], root, help_text=NEW_HELP)
    assert rc == 0 and runs(calls) == [" ".join(JOBS[0][1:])], calls
    assert not any(c.startswith("image inspect") for c in calls), calls


CHECKS = {f.__name__: f for f in (check_old_compose_runs_each_caller_without_the_flag,
                                  check_never_with_the_image_missing_starts_and_pulls_nothing,
                                  check_missing_with_the_image_missing_pulls_it_before_the_run,
                                  check_a_compose_with_run_pull_gets_it_as_given)}


@pytest.mark.parametrize("name", sorted(CHECKS))
def test_run_pull(tmp_path, name):
    CHECKS[name](tmp_path)


def test_the_callers_arguments_here_are_those_in_the_source():
    def src(rel):
        return (ROOT / rel).read_text(encoding="utf-8")
    assert 'run("run", "--rm", "--no-deps", "contour-seal", "--prune",' in src("scripts/experimental.py")
    assert 'limited scripts/stack run --rm --no-deps --pull never --label "$LABEL=$name" "$@"' in src("scripts/circles-jobs.sh")
    assert 'stack("run", "--rm", "--no-deps", "--pull", "never", "--name", login, LOGIN_SERVICE, "genesis.py", "login",' \
        in src("scripts/installer.py")


# ----------------------------------------------------------------------------- mutants

PROBE = "! grep -qE '^[[:space:]]+--pull[[:space:]]' <<< \"$(\"${COMPOSE[@]}\" run --help 2>/dev/null)\""
OLD, NEVER, MISSING, NEW = ("check_old_compose_runs_each_caller_without_the_flag",
                            "check_never_with_the_image_missing_starts_and_pulls_nothing",
                            "check_missing_with_the_image_missing_pulls_it_before_the_run",
                            "check_a_compose_with_run_pull_gets_it_as_given")

# (what breaks, text in scripts/stack, replacement, the checks of which one must fail)
MUTANTS = [
    ("the probe takes --quiet-pull for --pull", "grep -qE '^[[:space:]]+--pull[[:space:]]'", "grep -q pull", [OLD]),
    ("no probe: the flag is always taken out", PROBE, "true", [NEW]),
    ("the flag is never taken out", PROBE, "false", [OLD]),
    ("never pulls a missing image", 'if [ "$pull_policy" = never ]; then', "if false; then", [NEVER]),
    ("the images are not looked for", 'if [ -n "$pull_policy" ] && [ -n "$service" ]; then', "if false; then",
     [NEVER, MISSING]),
    ("a missing image is not pulled first", '      "${project[@]}" pull --quiet "$service" || exit 1\n', "", [MISSING]),
    ("an option's value is taken for the service", "-e|--env|-l|--label|--name|", "-e|--env|", [OLD]),
    ("a --pull after the service is taken out too", '    if [ -n "$service" ]; then run_args+=("$arg"); continue; fi\n', "",
     [OLD]),
]


def mutated(dest: Path, text: str, repl: str) -> Path:
    (dest / "scripts").mkdir(parents=True)
    (dest / "config").mkdir()
    shutil.copy(ROOT / "config" / "instance_settings.sh", dest / "config")
    src = (ROOT / "scripts" / "stack").read_text(encoding="utf-8")
    assert src.count(text) == 1, text
    (dest / "scripts" / "stack").write_text(src.replace(text, repl), encoding="utf-8")
    (dest / "scripts" / "stack").chmod(0o755)
    return dest


def test_the_unbroken_copy_passes_every_check(tmp_path):
    root = mutated(tmp_path / "copy", "set -euo pipefail", "set -euo pipefail")
    for name, check in CHECKS.items():
        check(tmp_path / name, root)


@pytest.mark.parametrize("mutant", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_each_mutant_is_caught(tmp_path, mutant):
    what, text, repl, names = mutant
    root = mutated(tmp_path / "copy", text, repl)
    caught = []
    for name in names:
        try:
            CHECKS[name](tmp_path / name, root)
        except AssertionError:
            caught.append(name)
    assert caught, f"{what}: survived {names}"
