# SPDX-License-Identifier: AGPL-3.0-only
"""CI jobs share one Docker daemon and one user (~/.docker) on the CI server: a job may stop or remove only
what it created, named by itself. Two ways this broke (2026-11-24):

- `docker/setup-buildx-action` with its default `use: true` writes the job's builder into the
  shared ~/.docker/buildx/current. Every build-push step without `builder:` then built on the
  builder of whichever job set it last, and when that job ended, its `docker buildx rm` stopped
  the others' builds (`failed to receive status: rpc error: code = Unavailable`).
- A cancelled install test left its Docker-in-Docker container running: the runner SIGKILLs the
  orphaned script, so its EXIT trap never ran.

And one more (2026-11-25): the always() step that removed it ran, but `docker rm -f` of the nested
daemon returned 500 ("tried to kill container, but did not receive an exit event") after 12 s, the
error went to /dev/null, the container exited 137 seconds later with nobody to remove it, and its
19 GB volume stayed "in use" (runs 45536829875, 45583307828, 45671470183). Every removal now goes
through scripts/ci-containers.sh, which tries again until the container is gone, and the tests
below run it against a stand-in docker and gh.
"""
import os
import re
import subprocess
import textwrap
import time

import pytest

yaml = pytest.importorskip("yaml")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WF = os.path.join(ROOT, ".github", "workflows")
NAMES = sorted(n for n in os.listdir(WF) if n.endswith(".yml")) if os.path.isdir(WF) else []
pytestmark = pytest.mark.skipif(not NAMES, reason="this tree has no workflows")

# Scripts the workflows run on the runner itself, against the shared daemon (`make e2e` is
# scripts/dev e2e, which runs the install test and its modules).
HOST_SCRIPTS = ["scripts/ci-image-scan.sh", "scripts/ci-browsers.sh", "scripts/ci-zbar.sh",
                "scripts/release-assets.sh", "setup/gate/scripts/check-axioms.sh",
                "setup/gate/scripts/check-subset.sh", "scripts/dev", "scripts/e2e-install-test.sh",
                "scripts/e2e-modules.sh", "setup/gate/wasm/build.sh", "scripts/ci-containers.sh",
                "telegram-backup/tools/release-build.sh", "scripts/ci-buildkit.sh", "scripts/ci-tmpfs.sh",
                "scripts/ci-slot.sh", "scripts/ci-images.sh", "scripts/ci-janitor.sh", "tests/federation_kat.sh",
                "scripts/ci-push-base.sh", "scripts/ci-offline-browser.sh", "scripts/ci-venv.sh"]

# A stop, kill or removal whose target is computed (a filter, a list, a project, a prune) instead of
# a name the job gave its own container.
DANGEROUS = [
    (r"\bdocker(?:-compose|\s+compose)\b[^\n;|&]*\s(?:down|stop|kill|rm|restart)\b", "compose down/stop/kill/rm"),
    (r"\bdocker\s+(?:\w+\s+)?prune\b", "docker ... prune"),
    (r"\bxargs\b[^\n;|&]*\bdocker\b", "xargs into docker"),
    (r"\bdocker\s+(?:container\s+)?(?:stop|kill|rm|restart|pause)\b[^\n;|&]*(?:\$\(|`|--filter|\s-a\b)",
     "docker stop/kill/rm of a computed list"),
    (r"\bdocker\s+buildx\s+(?:use|rm|stop|prune)\b", "docker buildx use/rm/stop/prune (the shared current builder)"),
    (r"\bdocker\s+buildx\s+create\b[^\n;|&]*--use\b", "docker buildx create --use"),
]


def _load(name):
    with open(os.path.join(WF, name), encoding="utf-8") as f:
        return yaml.safe_load(f)


def _host_lines(text):
    """The script's lines that talk to the host daemon: comments dropped, the e2e test's
    commands run in its own nested daemon (`inside ...`, `sh_in ...`) left out, and a call through
    ci-containers.sh's time-bounded wrapper (`dk rm ...`) read as the docker call it is."""
    for line in text.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", line)
        line = re.sub(r"(?<![\w-])dk\s", "docker ", line)
        if re.match(r"\s*(inside|sh_in)\s", line):
            continue
        yield line


def dangerous(text):
    """Every dangerous docker command in a shell text, as (what, line)."""
    found = []
    for line in _host_lines(text):
        for rx, what in DANGEROUS:
            if re.search(rx, line):
                found.append((what, line.strip()))
    return found


def _sources():
    for name in NAMES:
        for job, spec in _load(name)["jobs"].items():
            for step in spec.get("steps", []):
                if "run" in step:
                    yield f"{name}:{job}:{step.get('name', '')}", step["run"]
    for path in HOST_SCRIPTS:
        with open(os.path.join(ROOT, path), encoding="utf-8") as f:
            yield path, f.read()


def test_every_script_a_workflow_runs_is_checked():
    named = set()
    for where, text in _sources():
        if where.endswith(".yml") or ".yml:" in where:
            # a script in command position: first on a line, after ; & | ( or after bash/sh/then/do
            run = r"(?:^\s*|[;&|(]\s*|\b(?:bash|sh|exec|then|do|else)\s+)((?:\./)?[\w./-]+\.sh)\b"
            named |= {os.path.basename(m) for m in re.findall(run, text, re.M)}
            named |= {"dev"} if re.search(r"\bscripts/dev\b|\bmake\s+e2e", text) else set()
    named -= {"elan-init.sh"}           # downloaded and checked by sha256, starts no container
    assert named <= {os.path.basename(p) for p in HOST_SCRIPTS}, named - {os.path.basename(p) for p in HOST_SCRIPTS}


def test_no_ci_command_stops_containers_it_did_not_name():
    bad = [(where, what, line) for where, text in _sources() for what, line in dangerous(text)]
    assert not bad, bad


@pytest.mark.parametrize("cmd", [
    "docker compose -p suslik down -v", "docker-compose stop", "docker compose --profile x rm -f",
    "docker system prune -af", "docker container prune -f", "docker volume prune", "docker builder prune -f",
    "docker ps -q --filter name=x | xargs -r docker stop", "docker stop $(docker ps -q)",
    "docker rm -f `docker ps -aq`", "docker kill --filter label=a", "docker buildx use builder-1",
    "docker buildx rm builder-1", "docker buildx prune -af", "docker buildx create --name b --use",
])
def test_the_guard_catches(cmd):
    assert dangerous(cmd), cmd


@pytest.mark.parametrize("cmd", [
    'docker rm -f "$MIRROR" >/dev/null 2>&1 || true', 'docker volume rm "$E2E_NAME-docker"',
    'docker stop -t 5 "$cname"', "inside sh -c 'docker ps -aq | xargs -r docker rm -f'",
    "docker run --rm alpine:3 true", "# docker system prune", 'docker compose -f x.yml config -q',
])
def test_the_guard_lets_through(cmd):
    assert not dangerous(cmd), cmd


def _buildx_jobs():
    for name in NAMES:
        for job, spec in _load(name)["jobs"].items():
            steps = spec.get("steps", [])
            if any("docker/setup-buildx-action" in s.get("uses", "") or "docker/build-push-action" in s.get("uses", "")
                   for s in steps):
                yield f"{name}:{job}", steps


def test_every_image_build_names_its_own_builder_and_never_switches_the_shared_one():
    jobs = list(_buildx_jobs())
    assert {where for where, _ in jobs} == {"images.yml:build", "test.yml:image"}
    for where, steps in jobs:
        own = set()
        for step in steps:
            uses = step.get("uses", "")
            if "docker/setup-buildx-action" in uses:
                # `use: true` (the action's default) rewrites ~/.docker/buildx/current for every job
                assert step.get("id") and str(step.get("with", {}).get("use")).lower() == "false", where
                # a fresh builder has no cache: without the mirror the CI server's runners hit Docker Hub's
                # anonymous limit (429 on the base image) whenever a run builds several images
                assert re.search(r'\[registry\."docker\.io"\]\s*mirrors\s*=\s*\["mirror\.gcr\.io"\]',
                                 step.get("with", {}).get("buildkitd-config-inline", "")), where
                own.add(step["id"])
            elif "docker/build-push-action" in uses:
                builder = step.get("with", {}).get("builder", "")
                m = re.fullmatch(r"\$\{\{\s*steps\.([\w-]+)\.outputs\.name\s*\}\}", builder)
                assert m and m.group(1) in own, f"{where}: {step.get('name')} builds on someone else's builder"


HELPER = "scripts/ci-containers.sh"


def _steps(name, job):
    return _load(name)["jobs"][job]["steps"]


def _named(steps, name):
    return next(s for s in steps if s.get("name") == name)


def test_a_cancelled_install_test_still_removes_its_nested_daemon():
    job = _load("install.yml")["jobs"]["e2e"]
    assert job["env"]["E2E_NAME"] == "suslik-e2e-${{ github.run_id }}-${{ github.run_attempt }}"
    names = [s.get("name") for s in job["steps"]]
    step = _named(job["steps"], "Remove the nested daemon and its volume")
    # however the job ended (success, failure, cancelled, timed out), with its own short limit
    assert step.get("if") == "always()" and 0 < step.get("timeout-minutes", 0) <= 10
    assert names.index(step["name"]) > names.index("make e2e")
    # through the helper that tries until both are gone and fails when they are not: no `|| true`
    assert step["run"].strip() == f'{HELPER} remove-own "$E2E_NAME" "$E2E_NAME-docker"'


def _install_callers():
    """The workflow files whose runs make suslik-e2e containers: install.yml and every caller."""
    found = {".github/workflows/install.yml"}
    for name in NAMES:
        for job, spec in _load(name)["jobs"].items():
            if spec.get("uses") == "./.github/workflows/install.yml":
                found.add(f".github/workflows/{name}")
                assert spec.get("permissions", {}).get("actions") == "read", f"{name}:{job} must let the sweep read runs"
    return found


def test_the_install_test_first_sweeps_leftovers_of_finished_runs_only():
    job = _load("install.yml")["jobs"]["e2e"]
    names = [s.get("name") for s in job["steps"]]
    sweep = _named(job["steps"], "Remove install-test containers of finished earlier runs")
    # before anything of this job is started, and bounded
    assert names.index(sweep["name"]) < names.index("Start the pull-through mirror") < names.index("make e2e")
    assert "if" not in sweep and 0 < sweep.get("timeout-minutes", 0) <= 10
    args = sweep["run"].split()
    assert args[:2] == [HELPER, "sweep-e2e"], sweep["run"]
    # never a container that could still be running: older than the job may live
    assert int(args[2]) >= job["timeout-minutes"]
    assert set(args[3:]) == _install_callers()
    assert sweep["env"]["GH_TOKEN"] == "${{ github.token }}" and job["permissions"]["actions"] == "read"


# Every container a workflow starts by name is removed by that name in an always() step of the
# same job, through the helper. The chown containers run for seconds in the foreground with --rm.
ALWAYS_REMOVED = {
    ("install.yml", "e2e"): ('--name "$MIRROR"', 'remove-own "$MIRROR"'),
    ("setup.yml", "browsers"): ('--name "setup-browsers-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"',
                                'remove-own "setup-browsers-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"'),
    ("setup.yml", "page"): ('--name "setup-harness-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"',
                            'remove-own "setup-harness-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"'),
    ("setup-e2e.yml", "e2e"): ('--name "$name"', 'remove-own "$name"'),
    ("test.yml", "unit"): ('--name "$name"', 'remove-own "$MEMGRAPH"'),
    ("test.yml", "site"): ('--name "site-browser-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"',
                           'remove-own "site-browser-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"'),
}
SECONDS_LONG = re.compile(r'docker run --rm (?:--label "suslik\.ci=\$GITHUB_RUN_ID" )?(?:--cgroup-parent ghr-jobs\.slice --cpus 1 )?'
                          r'--name "(?:setup|test)-chown-[\w-]+-\$GITHUB_RUN_ID-\$GITHUB_RUN_ATTEMPT"')


def test_every_named_container_of_a_workflow_is_removed_by_name_however_the_job_ends():
    seen = set()
    for name in NAMES:
        for job, spec in _load(name)["jobs"].items():
            steps = spec.get("steps", [])
            for i, step in enumerate(steps):
                for line in step.get("run", "").splitlines():
                    if not re.search(r"\bdocker run\b.*--name\b", line) or SECONDS_LONG.search(line):
                        continue
                    assert (name, job) in ALWAYS_REMOVED, f"{name}:{job} starts {line.strip()!r} and nothing removes it"
                    start, remove = ALWAYS_REMOVED[(name, job)]
                    assert start in line, (name, job, line)
                    later = [s for s in steps[i + 1:] if s.get("if") == "always()" and f"{HELPER} {remove}" in s.get("run", "")]
                    assert later and all(0 < s.get("timeout-minutes", 0) <= 10 for s in later), (name, job)
                    seen.add((name, job))
    assert seen == set(ALWAYS_REMOVED)


# The same for the containers scripts/ci-offline-browser.sh starts under the name it is given.
OFFLINE = re.compile(r'scripts/ci-offline-browser\.sh "([\w-]+-\$GITHUB_RUN_ID-\$GITHUB_RUN_ATTEMPT)" ')


def test_every_offline_browser_container_is_removed_by_name_however_its_job_ends():
    names = []
    for wf in NAMES:
        for job, spec in _load(wf)["jobs"].items():
            steps = spec.get("steps", [])
            for i, step in enumerate(steps):
                run = step.get("run", "")
                if "ci-offline-browser.sh" not in run:
                    continue
                m = OFFLINE.search(run)
                assert m and run.count("ci-offline-browser.sh") == 1, (wf, job, run)
                # always(), or always() under the same condition as the start (a matrix job's own suite)
                always = {"always()", f"always() && {step['if']}"} if step.get("if") else {"always()"}
                assert any(s.get("if") in always and 0 < s.get("timeout-minutes", 0) <= 10
                           and s.get("run") == f'{HELPER} remove-own "{m[1]}"' for s in steps[i + 1:]), (wf, job, m[1])
                names.append(m[1])
    assert names and len(names) == len(set(names))


# The Go builds run in the foreground with --rm from scripts, not from a workflow line. A job killed at its time limit
# kills the docker client, not the container, and --rm never fires: on 14 Dec four go jobs cancelled at 20 minutes
# left their builds running on every core of the box, and the box's other jobs timed out. So in CI each is named by
# its job, and every job that starts one removes it by that name in an always() step.
SCRIPT_CONTAINERS = {
    # the script, the start of its name, what in a job's step runs it
    "scripts/dev": ("go-check", re.compile(r"\bmake go(?![\w-])")),
    "telegram-backup/tools/release-build.sh": ("go-build", re.compile(r"\bmake go-proof\b|release-build\.sh")),
}


def test_a_go_build_is_removed_by_name_however_its_job_ends():
    for script, (prefix, runs_it) in SCRIPT_CONTAINERS.items():
        with open(os.path.join(ROOT, script), encoding="utf-8") as f:
            text = f.read()
        if script == "scripts/dev":
            text = re.search(r"^cmd_go\(\) \{$.*?^\}$", text, re.S | re.M).group(0)
        runs = [c for c in _commands(text) if re.search(r"\bdocker run\b", c.split("#", 1)[0])]
        assert runs, script
        job_part = "-${GITHUB_JOB:-job}" if prefix == "go-build" else ""
        for c in runs:
            # in the runners' job slice with its cap, and named and run under an init, in one expansion: CI only
            assert (f'${{GITHUB_RUN_ID:+--cgroup-parent ghr-jobs.slice --cpus 6 --init --name '
                    f'"{prefix}{job_part}-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"}}') in c, (script, c.strip())
        callers = set()
        for name in NAMES:
            for job, spec in _load(name)["jobs"].items():
                steps = spec.get("steps", [])
                starts = [i for i, st in enumerate(steps) if runs_it.search(st.get("run", ""))]
                if not starts:
                    continue
                callers.add((name, job))
                want = f'{HELPER} remove-own "{prefix}{"-" + job if job_part else ""}-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"'
                later = [st for st in steps[starts[-1] + 1:] if st.get("if") == "always()" and st.get("run", "").strip() == want]
                assert later and all(0 < st.get("timeout-minutes", 0) <= 10 for st in later), (script, name, job, want)
        assert callers, script
    assert {(n, j) for n in NAMES for j, sp in _load(n)["jobs"].items()
            if any(SCRIPT_CONTAINERS["telegram-backup/tools/release-build.sh"][1].search(st.get("run", ""))
                   for st in sp.get("steps", []))} == {("test.yml", "go-proof"), ("release-draft.yml", "tools")}


def test_only_the_helper_and_the_install_test_remove_a_volume_and_only_by_its_exact_name():
    # the e2e test's messages (say "...") and the commands its proxy must refuse (deny "..." "...") run nothing here
    said = re.compile(r'\b(?:say|deny)\s+"[^"]*"(?:\s+"[^"]*")?')
    lines = [(where, line.strip()) for where, text in _sources() for line in _host_lines(text)
             if re.search(r"\bdocker\s+volume\s+(?:rm|remove)\b", said.sub("", line))]
    assert sorted(lines) == sorted([
        ("scripts/ci-containers.sh", 'out="$(docker volume rm "$name")" || echo "docker volume rm $name: $out (trying again)"'),
        ("scripts/e2e-install-test.sh", 'docker volume rm "$NAME-docker" >/dev/null 2>&1 || true'),
        ("scripts/e2e-install-test.sh", 'docker volume rm "$NAME-docker" >/dev/null 2>&1 || true'),
    ]), lines


def test_the_dind_container_removes_itself_once_it_exits_unless_kept():
    with open(os.path.join(ROOT, "scripts/e2e-install-test.sh"), encoding="utf-8") as f:
        text = f.read()
    assert 'rm_on_exit=--rm; [ "${E2E_KEEP:-0}" = 1 ] && rm_on_exit=' in text
    assert re.search(r'docker run -d \$\{rm_on_exit:\+"\$rm_on_exit"\} \$\{GITHUB_RUN_ID:\+--label "suslik\.ci=\$GITHUB_RUN_ID"\} '
                     r'\$\{GITHUB_RUN_ID:\+--cgroup-parent ghr-jobs\.slice --cpus 6\} \\\n\s+--privileged --name "\$NAME"', text)


# ---- the helper itself, against a stand-in docker and gh -------------------------------------

FAKE_DOCKER = r"""#!/usr/bin/env bash
# containers: $S/c/<name> holds the created time, $S/c/<name>.fail how many removals still fail
[ "$1" = --fake ] && { echo "fake docker"; exit 0; }
echo "docker $*" >> "$S/log"
nf() { echo "Error response from daemon: No such $1: $2" >&2; exit 1; }
case "$1 $2" in
  "container inspect") n="${@: -1}"; [ -f "$S/c/$n" ] || nf container "$n"; cat "$S/c/$n"; exit 0 ;;
  "volume inspect") n="${@: -1}"; [ -f "$S/v/$n" ] || nf volume "$n"; echo "$n"; exit 0 ;;
  "volume rm") n="$3"
    for c in "$S"/c/*; do [ "${c##*/}-docker" = "$n" ] && { echo "volume is in use" >&2; exit 1; }; done
    rm -f "$S/v/$n"; exit 0 ;;
  "volume ls") ls "$S/v"; exit 0 ;;
  "ps -a") ls "$S/c" | grep -v '\.fail$' | grep -v '\.hang$'; exit 0 ;;
esac
if [ "$1" = rm ]; then
  n="${@: -1}"; [ -f "$S/c/$n" ] || nf container "$n"
  h=$(cat "$S/c/$n.hang" 2>/dev/null || echo 0)       # dockerd waiting for an exit event that does not come
  if [ "$h" -gt 0 ]; then echo $((h-1)) > "$S/c/$n.hang"; exec sleep 40; fi
  k=$(cat "$S/c/$n.fail" 2>/dev/null || echo 0)
  if [ "$k" -gt 0 ]; then echo $((k-1)) > "$S/c/$n.fail"
    echo "could not kill container: tried to kill container, but did not receive an exit event" >&2; exit 1; fi
  rm -f "$S/c/$n" "$S/c/$n.fail"; exit 0
fi
echo "fake docker: unexpected $*" >&2; exit 99
"""

FAKE_GH = r"""#!/usr/bin/env bash
# gh api repos/R/actions/runs/<run>/attempts/<n> --jq ...: $S/runs/<run>-<n> holds "status path"
[ "$1" = --fake ] && { echo "fake gh"; exit 0; }
echo "gh $*" >> "$S/log"
[[ "$2" =~ ^repos/o/r/actions/runs/([0-9]+)/attempts/([0-9]+)$ ]] || { echo "fake gh: unexpected $*" >&2; exit 99; }
f="$S/runs/${BASH_REMATCH[1]}-${BASH_REMATCH[2]}"
[ -f "$f" ] || { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }
cat "$f"
"""


FAKES = {"docker": FAKE_DOCKER, "gh": FAKE_GH}
# What the helper and the fakes need. Only these and the fakes are on its PATH.
TOOLS = ["bash", "cat", "date", "grep", "ls", "rm", "sleep", "timeout"]


def system(tool):
    found = [p for p in (f"/usr/bin/{tool}", f"/bin/{tool}") if os.path.exists(p)]
    assert found, f"{tool} is needed to run the helper"
    return found[0]


def check_fakes(bin_dir):
    """Each fake must be a regular, executable file that answers as a fake."""
    for tool in FAKES:
        path = bin_dir / tool
        assert path.is_file() and not path.is_symlink() and os.access(path, os.X_OK), f"the fake {tool} cannot run"
        r = subprocess.run([str(path), "--fake"], env={"PATH": str(bin_dir)}, capture_output=True, text=True, timeout=60)
        assert r.stdout == f"fake {tool}\n", f"the fake {tool} did not answer"


@pytest.fixture
def box(tmp_path):
    bin_dir = tmp_path / "bin"
    for d in ("bin", "c", "v", "runs"):
        (tmp_path / d).mkdir()
    for tool in TOOLS:
        (bin_dir / tool).symlink_to(system(tool))
    for tool, body in FAKES.items():
        (bin_dir / tool).write_text(textwrap.dedent(body))
        (bin_dir / tool).chmod(0o755)
    (tmp_path / "log").write_text("")

    class Box:
        path = tmp_path

        def container(self, name, hours_old=3, fails=0, hangs=0):
            created = time.strftime("%Y-%m-%dT%H:%M:%S.123456789Z", time.gmtime(time.time() - hours_old * 3600))
            (tmp_path / "c" / name).write_text(created + "\n")
            if fails:
                (tmp_path / "c" / f"{name}.fail").write_text(str(fails))
            if hangs:
                (tmp_path / "c" / f"{name}.hang").write_text(str(hangs))

        def volume(self, name):
            (tmp_path / "v" / name).write_text("")

        def run_status(self, run, attempt, status, path=".github/workflows/test.yml"):
            (tmp_path / "runs" / f"{run}-{attempt}").write_text(f"{status} {path}\n")

        def left(self, kind):
            return sorted(p.name for p in (tmp_path / kind).iterdir() if not p.name.endswith((".fail", ".hang")))

        def calls(self, prefix):
            return [line for line in (tmp_path / "log").read_text().splitlines() if line.startswith(prefix)]

        def run(self, *args, unchecked=False, **env):
            """`unchecked` starts the helper even when a fake cannot run, to show that nothing takes its place."""
            own = {"PATH": str(bin_dir), "HOME": str(tmp_path), "S": str(tmp_path)}
            assert not {*own, "BASH_ENV", "GH_TOKEN"} & set(env), "a test does not set these"
            full = {"GITHUB_RUN_ID": "500", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": "o/r",
                    "E2E_NAME": "suslik-e2e-500-1", "REMOVE_RETRY_SECONDS": "0", **env, **own}
            assert full["PATH"] == str(bin_dir), "the helper has only the test's tools"
            if not unchecked:
                check_fakes(bin_dir)
            r = subprocess.run([system("bash"), "--noprofile", "--norc", os.path.join(ROOT, HELPER), *args], env=full,
                               capture_output=True, text=True, timeout=60)
            if not unchecked:
                check_fakes(bin_dir)
            return r

    return Box()


def test_remove_own_tries_again_until_the_slow_container_and_then_its_volume_are_gone(box):
    box.container("suslik-e2e-500-1", fails=3)        # dockerd's 500 three times, as on 2026-11-25
    box.volume("suslik-e2e-500-1-docker")
    r = box.run("remove-own", "suslik-e2e-500-1", "suslik-e2e-500-1-docker")
    assert r.returncode == 0, r.stdout + r.stderr
    assert box.left("c") == [] and box.left("v") == []
    assert len(box.calls("docker rm -f -v suslik-e2e-500-1")) == 4
    assert box.calls("docker volume rm") == ["docker volume rm suslik-e2e-500-1-docker"]   # only once the container is gone


def test_remove_own_fails_loudly_when_the_container_stays(box):
    box.container("suslik-e2e-500-1", fails=10_000)
    box.volume("suslik-e2e-500-1-docker")
    r = box.run("remove-own", "suslik-e2e-500-1", "suslik-e2e-500-1-docker", REMOVE_DEADLINE="1")
    assert r.returncode == 1 and "::error::the container suslik-e2e-500-1 is still there" in r.stdout
    assert "::error::the volume suslik-e2e-500-1-docker is still there" in r.stdout


# 2026-12-05, run 47483665054: on the CI box at load 55 `docker rm -f` of the scratch Memgraph hung past the whole
# 3-minute step, which was killed with every test passed and nothing said about the container.
def test_a_docker_call_that_hangs_is_cut_off_and_tried_again(box):
    box.container("scratch-memgraph-500-1-3", hangs=1)
    t0 = time.monotonic()
    r = box.run("remove-own", "scratch-memgraph-500-1-3", DOCKER_CALL_SECONDS="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "did not answer within 1 s (trying again)" in r.stdout and box.left("c") == []
    assert time.monotonic() - t0 < 15


def test_a_docker_that_never_answers_still_ends_by_the_deadline_saying_what_is_left(box):
    box.container("scratch-memgraph-500-1-3", hangs=10_000)
    t0 = time.monotonic()
    r = box.run("remove-own", "scratch-memgraph-500-1-3", REMOVE_DEADLINE="3")      # each call 30 s, but never past 3 s
    assert r.returncode == 1 and "::error::the container scratch-memgraph-500-1-3 is still there" in r.stdout, r.stdout
    assert time.monotonic() - t0 < 3 + 5 + 5


def test_remove_own_fails_when_a_container_without_a_volume_stays(box):
    box.container("hub-mirror-500-1", fails=10_000)
    r = box.run("remove-own", "hub-mirror-500-1", REMOVE_DEADLINE="1")
    assert r.returncode == 1 and "::error::the container hub-mirror-500-1 is still there" in r.stdout


def test_remove_own_is_quiet_and_green_when_there_was_nothing(box):
    r = box.run("remove-own", "hub-mirror-500-1")
    assert r.returncode == 0 and box.calls("docker rm") == []
    assert box.calls("docker") == ["docker container inspect --format {{.Name}} hub-mirror-500-1"]   # the fake was asked


@pytest.mark.parametrize("broken", sorted(FAKES))
def test_a_fake_that_cannot_run_stops_the_test_and_nothing_takes_its_place(box, tmp_path, monkeypatch, broken):
    others, ran = tmp_path / "others", tmp_path / "ran"
    others.mkdir()
    for tool in FAKES:
        (others / tool).write_text(f"#!/bin/sh\necho {tool} >> '{ran}'\n")
        (others / tool).chmod(0o755)
        subprocess.run([str(others / tool)], env={}, check=True, timeout=60)
        assert ran.read_text() == f"{tool}\n"          # a marker records that it ran
        ran.unlink()
    monkeypatch.setenv("PATH", f"{others}{os.pathsep}{os.environ['PATH']}")
    (box.path / "bin" / broken).chmod(0o644)
    box.container("suslik-e2e-1-1")
    box.run_status(1, 1, "completed")
    args = {"docker": ["remove-own", "hub-mirror-500-1"], "gh": ["sweep-e2e", "90", ".github/workflows/test.yml"]}[broken]
    with pytest.raises(AssertionError, match=f"the fake {broken} cannot run"):
        box.run(*args, REMOVE_DEADLINE="1")
    assert box.calls("") == []                          # the helper did not start
    r = box.run(*args, unchecked=True, REMOVE_DEADLINE="1")
    # docker is started by `timeout` inside the helper's dk(), gh by bash itself
    denied = {"docker": "failed to run command 'docker': Permission denied", "gh": "/gh: Permission denied"}[broken]
    assert denied in r.stdout + r.stderr, r.stdout + r.stderr
    if broken == "docker":
        assert r.returncode == 1 and "::error::the container hub-mirror-500-1 is still there" in r.stdout
        assert box.calls("") == []
    else:
        assert r.returncode == 0 and "suslik-e2e-1-1 left alone: GitHub could not say" in r.stdout
        assert box.calls("gh") == [] and box.calls("docker rm") == []
    assert box.left("c") == ["suslik-e2e-1-1"]
    assert not ran.exists()                             # neither marker ran


@pytest.mark.parametrize("args", [
    ["suslik-e2e-499-1", "suslik-e2e-499-1-docker"],     # another run's
    ["suslik-e2e-500-2"],                                # another attempt's
    ["suslik-e2e-500-1", "suslik-e2e-499-1-docker"],     # not its own volume
    ["suslik-e2e-500-1", "dockerhub-mirror"],
    ["hub-mirror-500-1", "hub-mirror-500-1-docker"],     # only the install test has a volume
    ["dockerhub-mirror"], [],
])
def test_remove_own_touches_nothing_that_is_not_this_job_s(box, args):
    for n in ("suslik-e2e-499-1", "suslik-e2e-500-2", "suslik-e2e-500-1", "dockerhub-mirror", "hub-mirror-500-1"):
        box.container(n)
    for v in ("suslik-e2e-499-1-docker", "dockerhub-mirror", "hub-mirror-500-1-docker"):
        box.volume(v)
    r = box.run("remove-own", *args)
    assert r.returncode == 2, r.stdout + r.stderr
    assert box.calls("docker rm") == [] and box.calls("docker volume rm") == []


def test_remove_own_needs_to_know_its_run(box):
    box.container("suslik-e2e-500-1")
    r = box.run("remove-own", "suslik-e2e-500-1", GITHUB_RUN_ID="")
    assert r.returncode == 2 and box.calls("docker rm") == []


def test_the_sweep_removes_only_containers_of_finished_runs_and_never_a_volume(box):
    box.container("suslik-e2e-1-1")                                   # finished, old: removed
    box.container("suslik-e2e-6-2", fails=2)                          # finished, old, slow to die: removed
    box.run_status(1, 1, "completed")
    box.run_status(6, 2, "completed", ".github/workflows/install.yml")
    box.container("suslik-e2e-2-1"); box.run_status(2, 1, "in_progress")            # still running
    box.container("suslik-e2e-3-1", hours_old=0.5); box.run_status(3, 1, "completed")  # younger than the limit
    box.container("suslik-e2e-4-1")                                                 # GitHub does not know it (404)
    box.container("suslik-e2e-5-1"); box.run_status(5, 1, "completed", ".github/workflows/other.yml")
    box.container("suslik-e2e-6-1"); box.run_status(6, 1, "in_progress")            # attempt 1 of a run on attempt 2
    box.container("suslik-e2e-500-1"); box.run_status(500, 1, "completed")         # this job's own
    for odd in ("suslik-e2e-7-1-x", "suslik-e2e-x-1", "dockerhub-mirror", "hub-mirror-1-1"):
        box.container(odd); box.run_status(7, 1, "completed")
    for v in ("suslik-e2e-1-1-docker", "suslik-e2e-4-1-docker", "suslik-e2e-9-1-docker", "dockerhub-mirror"):
        box.volume(v)
    r = box.run("sweep-e2e", "90", ".github/workflows/install.yml", ".github/workflows/test.yml")
    assert r.returncode == 0, r.stdout + r.stderr
    assert box.left("c") == sorted(["suslik-e2e-2-1", "suslik-e2e-3-1", "suslik-e2e-4-1", "suslik-e2e-5-1",
                                    "suslik-e2e-6-1", "suslik-e2e-500-1", "suslik-e2e-7-1-x", "suslik-e2e-x-1",
                                    "dockerhub-mirror", "hub-mirror-1-1"])
    assert {c.split()[-1] for c in box.calls("docker rm")} == {"suslik-e2e-1-1", "suslik-e2e-6-2"}
    # each one removed only after GitHub said its attempt is finished
    log = (box.path / "log").read_text().splitlines()
    for name, run in (("suslik-e2e-1-1", "1/attempts/1"), ("suslik-e2e-6-2", "6/attempts/2")):
        asked = next(i for i, line in enumerate(log) if line.startswith("gh api") and line.split()[2].endswith(run))
        assert asked < next(i for i, line in enumerate(log) if line == f"docker rm -f -v {name}")
    # volumes: listed for the owner, none removed
    assert box.calls("docker volume rm") == [] and len(box.left("v")) == 4
    assert "volume suslik-e2e-1-1-docker" in r.stdout and "volume suslik-e2e-9-1-docker" in r.stdout
    assert "suslik-e2e-4-1 left alone: GitHub could not say" in r.stdout


def test_the_sweep_needs_its_age_and_workflows(box):
    box.container("suslik-e2e-1-1"); box.run_status(1, 1, "completed")
    for args in (["sweep-e2e"], ["sweep-e2e", "90"], ["sweep-e2e", "x", ".github/workflows/test.yml"]):
        assert box.run(*args).returncode == 2
    assert box.calls("docker rm") == []


def test_every_python_job_installs_into_its_own_virtualenv_with_its_own_pip_cache():
    # the CI server's runners share /opt/hostedtoolcache and one HOME: a job installing other versions into
    # the toolcache's interpreter took pytest away from another mid-run (2026-11-24)
    seen = 0
    for name in NAMES:
        for job, spec in _load(name)["jobs"].items():
            steps = spec.get("steps", [])
            at = [i for i, s in enumerate(steps) if "actions/setup-python" in s.get("uses", "")]
            for i in at:
                seen += 1
                where = f"{name}:{job}"
                before = " ".join(s.get("run", "") for s in steps[:i])
                assert 'PIP_CACHE_DIR=$RUNNER_TEMP/' in before, f"{where}: pip cache in the shared HOME"
                after = steps[i + 1].get("run", "") if i + 1 < len(steps) else ""
                # or the unit job's warm one: made once per lock and interpreter under a lock, only read after
                assert 'python -m venv "$RUNNER_TEMP/venv"' in after and '"$RUNNER_TEMP/venv/bin" >> "$GITHUB_PATH"' in after \
                    or after.startswith("scripts/ci-venv.sh ") and job == "unit", \
                    f"{where}: the step after setup-python must switch to the job's own virtualenv"
    assert seen >= 4


# What CI makes on the build server's shared daemon is labelled suslik.ci (scripts/ci-janitor.sh removes a killed
# job's leftovers by it, and never what has no such label: the box's other tenants') and removed by the job itself:
# a container by --rm (or by name, scripts/ci-containers.sh remove-own, which takes its anonymous volumes too), an
# image it builds under a tag of its own run, removed at the end (scripts/ci-images.sh). On 7 Dec the box's disk
# was full: hundreds of nameless images of fixed tags rebuilt (suslik-gateway:ci, scan/NAME:ci) and 157 GB of the
# scratch Memgraphs' anonymous volumes, left by `docker rm -f` without -v.
def _commands(text):
    """Each shell command line of text with its backslash-continued lines joined."""
    return re.sub(r"\\\n\s*", " ", text).splitlines()


MAKERS = re.compile(r"(?<![\w-])docker\s+(run|build|create|volume\s+create)\b")


def test_every_container_image_and_volume_ci_makes_is_labelled_and_removed():
    sources = list(_sources()) + [("scripts/dev", open(os.path.join(ROOT, "scripts", "dev"), encoding="utf-8").read())]
    found = 0
    for where, text in sources:
        for line in _commands(text):
            code = line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""
            m = MAKERS.search(code)
            # `inside docker ...` and the e2e's deny probes run in the install test's nested daemon, not the box's
            if not m or re.search(r"\binside\s+(sh -c\s+')?docker|^deny ", code.strip()) or "buildx" in code:
                continue
            found += 1
            assert "suslik.ci" in code, (where, code.strip())
            if m.group(1) == "run":
                # --rm, or detached and removed by name: in a workflow by remove-own in an always() step (the test
                # above), in a script by its own trap (`docker rm -f -v`), or the kept BuildKit (--restart)
                removed = "--rm" in code or re.search(r"\s-d\s", code)
                assert removed, (where, code.strip())
    assert found >= 15
    for wf in NAMES:
        for step in [st for job in _load(wf)["jobs"].values() for st in job.get("steps", [])]:
            w = step.get("with") or {}
            if str(step.get("uses", "")).startswith("docker/build-push-action@") and w.get("load"):
                assert "suslik.ci=" in str(w.get("labels", "")), (wf, step.get("name"))
                assert "github.run_id" in str(w.get("tags", "")), (wf, step.get("name"))


def test_the_removals_take_anonymous_volumes_and_built_images_are_removed():
    with open(os.path.join(ROOT, "scripts", "ci-containers.sh"), encoding="utf-8") as f:
        assert 'dk rm -f -v "$name"' in f.read()
    for wf in ("suslik.yml", "images.yml", "test.yml"):
        with open(os.path.join(WF, wf), encoding="utf-8") as f:
            text = f.read()
        for tag in re.findall(r"-t \"([^\"]+:ci-\$GITHUB_RUN_ID-\$GITHUB_RUN_ATTEMPT)\"", text):
            assert f'scripts/ci-images.sh remove "{tag}"' in text, (wf, tag)
        if "load: true" in text:
            assert 'scripts/ci-images.sh remove "scan/$NAME:ci-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"' in text, wf


def test_the_janitor_never_prunes_and_spares_builders():
    with open(os.path.join(ROOT, "scripts", "ci-janitor.sh"), encoding="utf-8") as f:
        text = f.read()
    assert "prune" not in text.split("set -uo pipefail", 1)[1]
    assert "--filter label=suslik.ci" in text and "builder" in text and "suslik-ship-" in text and "buildx_buildkit_" in text


def test_every_registry_login_lives_in_its_own_jobs_docker_config():
    """docker/login-action logs out when its job ends (`logout: true`). In the shared ~/.docker that took the ghcr.io
    login of every other job still building, and a release's images failed to attest (2026-12-13). Every job that
    logs in first points DOCKER_CONFIG at a directory under its own RUNNER_TEMP."""
    logins = []
    for name in NAMES:
        for job, spec in _load(name)["jobs"].items():
            steps = spec.get("steps", [])
            at = [i for i, s in enumerate(steps) if "docker/login-action" in s.get("uses", "")]
            if not at:
                continue
            logins.append(f"{name}:{job}")
            own = [i for i, s in enumerate(steps)
                   if re.search(r'DOCKER_CONFIG=\$RUNNER_TEMP/home/\.docker"? >> "\$GITHUB_ENV"', s.get("run", ""))]
            assert own and own[0] < at[0], f"{name}:{job} logs in to a registry in the shared ~/.docker"
            # nothing that uses Docker runs before the job has its own config
            assert all("docker/" not in s.get("uses", "") for s in steps[:own[0]]), f"{name}:{job}"
    # plan: an upstream build asks the registry whether a digest it would reuse is still there
    assert set(logins) == {"images.yml:plan", "images.yml:build", "images.yml:tags"}


def test_every_attestation_pushed_to_a_registry_reads_its_jobs_own_login():
    """actions/attest reads only $HOME/.docker/config.json (it ignores DOCKER_CONFIG), so with the login in the job's
    own config it found none: "No credentials found for registry ghcr.io" (2026-12-13, run 49155582245)."""
    seen = 0
    for name in NAMES:
        for job, spec in _load(name)["jobs"].items():
            for step in spec.get("steps", []):
                if step.get("uses", "").startswith("actions/attest") and step.get("with", {}).get("push-to-registry"):
                    seen += 1
                    home = str(step.get("env", {}).get("HOME", "")).split("#")[0].strip()
                    assert home == "${{ runner.temp }}/home", f"{name}:{job}: {step.get('name')}"
    assert seen == 2


# Every container a CI job starts on the box's daemon runs in one of the runners' own slices (ghr-jobs.slice, or
# ghr-browsers.slice for a browser; the kept BuildKit in ghr.slice) with a cap on its cores (docs/DEVELOPMENT.md,
# "Runners"). In Docker's default place, system.slice, none of the runners' weights or limits held: on 14 Dec the go
# tools' build kept 55 threads runnable and the install test's nested daemon 22, on the box's 20 cores.
SLICED = re.compile(r'--cgroup-parent (?:ghr-(?:jobs|browsers)\.slice|"\$CGROUP_PARENT")[\s}]')
CAPPED = re.compile(r'--cpus (?:[1-8]\b|"\$CPUS"|"\$\{FEDERATION_CPUS:-[1-8]\}")')   # the federation jobs' default


def test_the_federation_jobs_cpu_setting_stays_within_the_cap():
    """CAPPED trusts `--cpus "${FEDERATION_CPUS:-N}"`: a workflow that sets FEDERATION_CPUS must keep it to 1..8 too."""
    seen = 0
    for name in NAMES:
        with open(os.path.join(WF, name), encoding="utf-8") as f:
            text = f.read()
        for found in re.findall(r"FEDERATION_CPUS:\s*[\"']?([^\"'\s#]+)", text):
            seen += 1
            assert found.isdigit() and 1 <= int(found) <= 8, (name, found)
    assert seen >= 1


def test_every_container_ci_starts_runs_in_a_runners_slice_with_a_cap_on_its_cores():
    found = browsers = 0
    for where, text in _sources():
        for line in _commands(text):
            code = line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""
            if not re.search(r"(?<![\w-])docker\s+(run|create)\b", code):
                continue
            # `inside docker ...` and the e2e's deny probes run in the install test's nested daemon, not the box's
            if re.search(r"\binside\s+(sh -c\s+')?docker|^deny ", code.strip()):
                continue
            found += 1
            assert SLICED.search(code) and CAPPED.search(code), (where, code.strip())
            # a browser's software GL (Mesa's llvmpipe) starts a thread per core of the box in every browser, whatever
            # the cap: one setup suite kept 55 threads runnable on 3 cores (14 Dec)
            if "ghr-browsers.slice" in code:
                browsers += 1
                assert "-e LP_NUM_THREADS=2 " in code, (where, code.strip())
    assert found >= 18 and browsers == 5   # with the asker page's browser (test.yml harness)
    with open(os.path.join(ROOT, "scripts", "ci-buildkit.sh"), encoding="utf-8") as f:
        text = f.read()
    assert "\nCGROUP_PARENT=ghr.slice\n" in text and re.search(r"\nCPUS=[1-8]\n", text)


# A job's buildx builder: buildx sets a cgroup parent only on a cgroupfs daemon (the box's is systemd), so the builder
# lands in system.slice whatever it is asked; a CPU quota holds it to 6 cores. Named by the job, so the janitor can
# remove what a killed job left (24 builders, 6 to 11 days old, on 14 Dec), and nothing of anyone else's.
def test_every_jobs_builder_is_capped_and_named_by_the_job():
    builders = 0
    for where, steps in _buildx_jobs():
        for step in steps:
            if "docker/setup-buildx-action" not in step.get("uses", ""):
                continue
            builders += 1
            w = step["with"]
            assert w["name"] == "suslik-ci-${{ github.run_id }}-${{ github.run_attempt }}-${{ matrix.image.name }}", where
            opts = set(w["driver-opts"].split())
            assert opts == {"cpu-period=100000", "cpu-quota=600000"}, where
    assert builders == 2
    with open(os.path.join(ROOT, "scripts", "ci-janitor.sh"), encoding="utf-8") as f:
        text = f.read()
    rule = re.search(r'\[\[ "\$name" =~ (\S+) \]\]', text).group(1)
    for name, ours in (("buildx_buildkit_suslik-ci-49239058572-1-telegram-backup0", True),
                       ("buildx_buildkit_suslik-ci-49239058572-2-suslik-gateway0", True),
                       ("buildx_buildkit_builder-26bcc9a8-29b4-4374-82a0-889a272f12a40", False),
                       ("buildx_buildkit_suslik-ship-4505dbee0", False), ("suslik-ci-buildkit-1e8a591ef0", False),
                       ("buildx_buildkit_suslik-ci-x-1-a0", False)):
        r = subprocess.run(["bash", "-c", f'name="$1"; [[ "$name" =~ {rule} ]]', "_", name])
        assert (r.returncode == 0) == ours, name


JANITOR_DOCKER = r"""#!/usr/bin/env bash
echo "$*" >> "$CALLS"
case "$1 $2" in
  "ps -a")
    case "$*" in
      *name=^buildx_buildkit_suslik-ci-*) printf 'old1\tbuildx_buildkit_suslik-ci-100-1-backup0\nnew1\tbuildx_buildkit_suslik-ci-200-1-backup0\nodd1\tbuildx_buildkit_suslik-ci-x0\n' ;;
    esac ;;
  "inspect -f")
    case "$4" in old1) echo 2020-01-01T00:00:00Z ;; *) date -u +%Y-%m-%dT%H:%M:%SZ ;; esac ;;
  "volume inspect") [ "$3" = buildx_buildkit_suslik-ci-100-1-backup0_state ] ;;
  "info -f") echo /var/lib/docker ;;
esac
exit 0
"""


def test_the_janitor_removes_a_killed_jobs_old_builder_and_its_state_only(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(JANITOR_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    (bin_dir / "df").write_text("#!/bin/sh\necho 'Filesystem 1G-blocks Used Available'\necho '/dev/x 900G 100G 800G'\n")
    (bin_dir / "df").chmod(0o755)
    calls = tmp_path / "calls"
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CALLS": str(calls)}
    r = subprocess.run([os.path.join(ROOT, "scripts", "ci-janitor.sh")], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    done = calls.read_text().splitlines()
    assert "rm -f -v old1" in done and "volume rm buildx_buildkit_suslik-ci-100-1-backup0_state" in done
    assert not any(c.startswith("rm") and ("new1" in c or "odd1" in c) for c in done), done


# The unit job's warm virtualenv (scripts/ci-venv.sh): one per interpreter and requirement files, made once and found
# again, another for other requirements, and a job's environment pointed at it.
def test_the_warm_virtualenv_is_made_once_per_lock_and_found_again(tmp_path):
    import subprocess
    import sys
    req = tmp_path / "req.txt"
    req.write_text("# nothing\n")
    env = {**os.environ, "SUSLIK_CI_VENVS": str(tmp_path / "venvs"), "PYTHON": sys.executable,
           "GITHUB_ENV": str(tmp_path / "env"), "GITHUB_PATH": str(tmp_path / "path")}

    def run():
        subprocess.run([os.path.join(ROOT, "scripts", "ci-venv.sh"), str(req)], env=env, check=True, capture_output=True)
        venv = (tmp_path / "env").read_text().splitlines()[-1].split("=", 1)[1]
        assert (tmp_path / "path").read_text().splitlines()[-1] == venv + "/bin"
        return venv
    first = run()
    made = os.stat(os.path.join(first, "pyvenv.cfg")).st_mtime_ns
    assert os.path.exists(os.path.join(first, ".complete")) and os.path.exists(os.path.join(first, "bin", "python"))
    assert run() == first and os.stat(os.path.join(first, "pyvenv.cfg")).st_mtime_ns == made   # found, not made again
    req.write_text("# another lock\n")
    assert run() != first and len(list((tmp_path / "venvs").glob("*/.complete"))) == 2


# No job keeps pip's cache in GitHub's: on a miss setup-python saves it after the job, and on 18 Dec that save held
# the meetings job, and the gate's verdict with it, 233 s after its tests had passed.
def test_no_python_job_saves_pip_s_cache_to_github():
    for name in NAMES:
        for job, spec in _load(name)["jobs"].items():
            for s in spec.get("steps", []):
                if "actions/setup-python" in s.get("uses", ""):
                    assert "cache" not in s.get("with", {}), f"{name}:{job}"
