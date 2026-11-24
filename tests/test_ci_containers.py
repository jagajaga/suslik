# SPDX-License-Identifier: AGPL-3.0-only
"""CI jobs share one Docker daemon and one user (~/.docker) on the CI server: a job may stop or remove only
what it created, named by itself. Two ways this broke (2026-11-24):

- `docker/setup-buildx-action` with its default `use: true` writes the job's builder into the
  shared ~/.docker/buildx/current. Every build-push step without `builder:` then built on the
  builder of whichever job set it last, and when that job ended, its `docker buildx rm` stopped
  the others' builds (`failed to receive status: rpc error: code = Unavailable`).
- A cancelled install test left its Docker-in-Docker container running: the runner SIGKILLs the
  orphaned script, so its EXIT trap never ran.
"""
import os
import re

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
                "scripts/e2e-modules.sh", "setup/gate/wasm/build.sh"]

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
    """The script's lines that talk to the host daemon: comments dropped, and the e2e test's
    commands run in its own nested daemon (`inside ...`, `sh_in ...`) left out."""
    for line in text.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", line)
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


def test_a_cancelled_install_test_still_removes_its_nested_daemon():
    job = _load("install.yml")["jobs"]["e2e"]
    assert job["env"]["E2E_NAME"] == "suslik-e2e-${{ github.run_id }}-${{ github.run_attempt }}"
    names = [s.get("name") for s in job["steps"]]
    step = next(s for s in job["steps"] if s.get("name") == "Remove the nested daemon and its volume")
    assert step.get("if") == "always()" and names.index(step["name"]) > names.index("make e2e")
    assert 'docker rm -f "$E2E_NAME"' in step["run"] and 'docker volume rm "$E2E_NAME-docker"' in step["run"]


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
                assert 'python -m venv "$RUNNER_TEMP/venv"' in after and '"$RUNNER_TEMP/venv/bin" >> "$GITHUB_PATH"' in after, \
                    f"{where}: the step after setup-python must switch to the job's own virtualenv"
    assert seen >= 4
