# SPDX-License-Identifier: AGPL-3.0-only
"""The promises the workflows make, checked on their text: nothing is published by default,
no secret is needed, every action is pinned, every command is one a contributor can run
(.github/workflows/, docs/DEVELOPMENT.md)."""
import importlib.util
import os
import pathlib
import re
import subprocess
import sys
import tempfile

import pytest

yaml = pytest.importorskip("yaml")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WF = os.path.join(ROOT, ".github", "workflows")
NAMES = sorted(n for n in os.listdir(WF) if n.endswith(".yml")) if os.path.isdir(WF) else []
# The owner guard every self-hosted job starts its `if:` with (scripts/check_workflows.py).
GUARD = ("github.repository_owner == 'jagajaga' && (github.event_name != 'pull_request' || "
         "github.event.pull_request.head.repo.full_name == github.repository)")
POOL = ["self-hosted", "suslik-linux"]
# test.yml: a run started by a label other than full-ci does nothing, in a group of its own (it cancels no run)
FULL_CI = "(github.event.action != 'labeled' || github.event.label.name == 'full-ci')"
VERDICT_NAME = ("${{ (github.event.action == 'labeled' && github.event.label.name != 'full-ci' && 'no run (another label)') || "
                "(contains(needs.*.result, 'cancelled') && 'no verdict (cancelled)') || "
                "(needs.changes.outputs.tier == 'fast' && 'CI verdict') || (needs.changes.outputs.tier == 'full' && 'full verdict') || "
                "'no verdict (stopped before the plan)' }}")
# the gate (the fast tier) is "CI verdict", the one check a merge needs (owner, 18 Dec 2026); the full tier "full verdict"
# a run cancelled before its plan (a newer push, a full-ci label) has no tier: its failed verdict must not be called
# "CI verdict", or a stale red check of that name sits on the head next to the real one
# a cancelled run (a newer push replaced it) has no red verdict either: its verdict is skipped and named apart
# The two tiers in two groups: a full-ci label (or ready for review) starts the full run without cancelling the push's
# fast run (#131, 14 Dec); a push cancels the older heads' runs of both itself (the tier step)
FULL_GROUP = ("${{ github.event_name == 'pull_request' && github.event.action == 'labeled' && github.event.label.name == 'full-ci' "
              "&& '-full' || '' }}")   # ready_for_review runs the gate, in the gate's group
GROUP = ("test-${{ github.ref }}${{ (github.event_name == 'schedule' || inputs.nightly) && '-nightly' || '' }}${{ github.event.action == 'labeled' && "
         "github.event.label.name != 'full-ci' && format('-label-{0}', github.run_id) || '' }}" + FULL_GROUP)
# test.yml's short jobs, a minute or two each, on runners of their own (a plan or a verdict never waits behind the
# pool's long jobs); nothing else runs there
QUICK = ["self-hosted", "suslik-quick"]
QUICK_JOBS = {("test.yml", j) for j in ("changes", "lint", "guard", "history", "verdict", "shards-once", "nightly-experimental",
                                                    "nightly-alarm")}
# the unit tests: the gate's shards ("g", and "m" with pytests set) and a docs change's chosen files (pytests set, at
# most four shards) on the quick runners, all eight shards on the pool (tests/test_ci_changes.py pins that a fast plan
# without pytests and without "g" shards is the whole suite), but a shard that passed already for this tree, which only
# says so (the job shards-once)
TIERED = "${{ (needs.changes.outputs.tier == 'fast' || contains(fromJSON(needs.shards-once.outputs.passed || '[]'), format('{0} {1}', matrix.python, matrix.shard))) && fromJSON('[\"self-hosted\", \"suslik-quick\"]') || fromJSON('[\"self-hosted\", \"suslik-linux\"]') }}"
# a job the fast tier keeps (scripts/ci-changes.py FAST_KEEP): on the quick runners in the fast tier, the pool's in the full
KEPT = "${{ needs.changes.outputs.tier == 'fast' && fromJSON('[\"self-hosted\", \"suslik-quick\"]') || fromJSON('[\"self-hosted\", \"suslik-linux\"]') }}"
# suslik.yml's suites, which the gate keeps too: on the quick runners when test.yml's gate calls it (input quick)
SUSLIK_QUICK = "${{ inputs.quick && fromJSON('[\"self-hosted\", \"suslik-quick\"]') || fromJSON('[\"self-hosted\", \"suslik-linux\"]') }}"
pytestmark = pytest.mark.skipif(not NAMES, reason="this tree has no workflows")


E2E_WORKFLOWS = {"setup-e2e.yml", "setup-e2e-sweep.yml"}


def _text(name):
    with open(os.path.join(WF, name), encoding="utf-8") as f:
        return f.read()


def _load(name):
    data = yaml.safe_load(_text(name))
    data["on"] = data.pop(True, data.get("on"))        # YAML reads the key `on` as a boolean
    return data


def _steps(workflow):
    return [(job, step) for job, spec in workflow["jobs"].items() for step in spec.get("steps", [])]


def test_the_nineteen_workflows_exist():
    assert NAMES == ["cancel-closed-full.yml", "cancel-closed.yml", "circles-e2e.yml", "cla.yml", "dependabot-licences.yml", "experimental.yml", "federation.yml", "full-ci.yml", "images.yml", "install.yml", "janitor.yml", "promote.yml", "release-draft.yml", "release.yml", "setup-e2e-sweep.yml",
                     "setup-e2e.yml", "setup.yml", "suslik.yml", "test.yml"]


@pytest.mark.parametrize("name", NAMES)
def test_every_action_is_pinned_to_a_commit_with_its_version_noted(name):
    uses = re.findall(r"^\s*-?\s*uses:\s*(\S+)(.*)$", _text(name), re.M)
    assert uses or name in ("release.yml", "cancel-closed.yml", "cancel-closed-full.yml", "promote.yml")
    for ref, rest in uses:
        if re.fullmatch(r"\./\.github/workflows/[\w-]+\.yml", ref):     # a workflow of this repository, at this commit
            assert os.path.basename(ref) in NAMES, ref
            continue
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref), f"{name}: {ref}"
        assert re.search(r"#\s*v\d+\.\d+\.\d+", rest), f"{name}: {ref} has no version comment"




@pytest.mark.parametrize("name", NAMES)
def test_no_secret_but_the_workflow_s_own_token(name):
    found = set(re.findall(r"\$\{\{[^}]*\bsecrets\.(\w+)", _text(name)))
    if name in E2E_WORKFLOWS:
        # the real keys of the setup end-to-end run: only these two workflows, only the E2E_ ones, and every
        # job runs in the `setup-e2e` environment (scripts/check_workflows.py also pins the triggers)
        assert all(k.startswith("E2E_") or k == "GITHUB_TOKEN" for k in found), name
        assert all(spec.get("environment") == "setup-e2e" for spec in _load(name)["jobs"].values()), name
    else:
        assert found <= {"GITHUB_TOKEN"}, name
    assert not re.search(r"\$\{\{[^}]*\bsecrets\s*[\[)}]|toJSON\(secrets", _text(name)), name   # nor all of them at once


@pytest.mark.parametrize("name", NAMES)
def test_permissions_are_read_only_unless_a_job_says_why(name):
    wf = _load(name)
    assert wf["permissions"] == {"contents": "read"}, name
    writers = {job: w for job, spec in wf["jobs"].items()
               if (w := {k for k, v in (spec.get("permissions") or {}).items() if v == "write"})}
    assert writers == {"images.yml": {"build": {"packages", "id-token", "attestations"},
                                      # only names the release's pushed digests vX.Y.Z and latest
                                      "tags": {"packages"}},
                       # Reusable call only. The ceiling must match test.yml including skipped jobs.
                       "full-ci.yml": {"full": {"contents", "actions", "pull-requests", "issues",
                                                 "packages", "id-token", "attestations"}},
                       "release.yml": {"release": {"contents"}},
                       # publish the locked images before changing the release to stable
                       "promote.yml": {"promote": {"contents", "packages"}},
                       # the upstream build of a green main: what release-draft.yml, which it calls, needs
                       "test.yml": {"upstream": {"contents", "packages", "id-token", "attestations"},
                                    # a push to a pull request takes its label full-ci off (the full tier's trigger)
                                    # and cancels the runs of the heads before it (actions: write)
                                    "changes": {"pull-requests", "actions"},
                                    # main's nightly run starts experimental's (GitHub schedules run on main only)
                                    "nightly-experimental": {"actions"},
                                    # a red nightly run: its issue, the revert's branch and pull request, the failed
                                    # jobs' logs and the revert's gate run (scripts/ci-nightly.py)
                                    "nightly-alarm": {"contents", "issues", "pull-requests", "actions"}},
                       # the experimental channel (docs/CHANNELS.md): the scratch merge branch, the tests on it and an
                       # issue when main conflicts; the fast forward of experimental; images.yml's build (its images by
                       # digest); the pre-release exp-N
                       "experimental.yml": {"sync": {"contents", "actions", "issues"}, "advance": {"contents"},
                                            "images": {"packages", "id-token", "attestations"}, "release": {"contents"}},
                       # contents: write to create the release (and its tag) and attach the assets;
                       # images: what images.yml's build job needs, which it calls for a full release
                       "release-draft.yml": {"assets": {"contents"},
                                             "images": {"packages", "id-token", "attestations"}},
                       # contents: write only to publish and delete the run's `-e2e.` pre-release
                       "setup-e2e.yml": {"e2e": {"contents"}},
                       # actions: write only to cancel the runs of merged or closed pull requests
                       "janitor.yml": {"janitor": {"actions"}},
                       "setup-e2e-sweep.yml": {"sweep": {"contents"}},
                       "cla.yml": {"cla": {"contents", "pull-requests", "actions", "statuses"}},
                       # contents: write for the one regenerated file, actions: write to run test.yml on it
                       "dependabot-licences.yml": {"regenerate": {"contents", "actions"}}}.get(name, {})


@pytest.mark.parametrize("name", NAMES)
def test_no_pull_request_text_is_pasted_into_a_shell(name):
    for _job, step in _steps(_load(name)):
        assert not re.search(r"\$\{\{\s*github\.(event\.|head_ref)", step.get("run", "")), step.get("name")
    # The one exception runs a pinned action and no step of its own: the CLA check, which must
    # comment on pull requests from forks (test_the_cla_check_is_dormant_and_runs_no_contributed_code).
    assert "pull_request_target" not in _text(name) or name == "cla.yml"


def test_images_are_pushed_only_by_digest_for_a_full_release():
    wf, text = _load("images.yml"), _text("images.yml")
    plan = next(s for _j, s in _steps(wf) if s.get("id") == "plan")
    # the one place that decides: a full release named by the caller (release-draft.yml), nothing else
    rule = '[[ "${RELEASE:-}" =~ ^v[0-9]+\\.[0-9]+\\.[0-9]+(-rc\\.?[0-9]+)?$ ]]; then publish=true; else publish=false; fi'
    assert rule in plan["run"]
    # the same rule in bash: a full release and a release candidate publish, a setup pre-release never
    for release, publish in (("v1.0.0", True), ("v1.0.0-rc1", True), ("v1.0.0-rc.2", True), ("v0.9.0-setup.17", False),
                             ("v1.0.0-beta1", False), ("v1.0.0-rc", False), ("1.0.0", False)):
        r = subprocess.run(["bash", "-c", "if " + rule.split("; then")[0] + '; then echo true; else echo false; fi'],
                           env={"RELEASE": release}, capture_output=True, text=True)
        assert r.stdout.strip() == str(publish).lower(), release
    assert plan["env"] == {"RELEASE": "${{ inputs.release }}", "CACHED": "${{ inputs.cached }}"}
    assert wf["on"]["workflow_call"]["inputs"]["release"]["required"] is True
    assert wf["jobs"]["build"]["env"]["PUBLISH"] == "${{ needs.plan.outputs.publish }}"
    builds = [s for _j, s in _steps(wf) if "docker/build-push-action" in s.get("uses", "")]
    assert len(builds) == 3
    scan, multi, again = builds
    assert scan["with"].get("push") is None and scan["with"]["load"] is True and scan["with"]["platforms"] == "linux/amd64"
    # ghcr now and then refuses one push token of a release run: the push is tried exactly once more, the
    # same build, only when publishing and only when the first failed; nothing else may swallow a failure
    assert multi["with"] == again["with"] and multi.get("env") == again.get("env")
    assert multi["continue-on-error"] == "${{ env.PUBLISH == 'true' }}" and "continue-on-error" not in again
    assert again["if"] == "env.PUBLISH == 'true' && steps.build.outcome == 'failure'"
    assert [s.get("name") for _j, s in _steps(wf) if "continue-on-error" in s] == [multi["name"]]
    assert "steps.build.outputs.digest }}" not in text
    assert text.count("${{ steps.build.outputs.digest || steps.build-again.outputs.digest }}") == 5   # attest x2, label check, record, summary
    for push in (multi, again):
        # by digest, never a tag: a release cannot move an earlier release's images
        assert push["with"].get("push") is None and push["with"].get("tags") is None
        assert push["with"]["outputs"] == ("${{ env.PUBLISH == 'true' && format('type=image,name={0},push-by-digest=true,"
                                           "name-canonical=true,push=true', env.IMAGE) || 'type=cacheonly' }}")
        assert push["with"]["platforms"] == "${{ env.PLATFORMS }}"
        # an experimental build writes its own cache scope, never main's multi-architecture one
        assert push["with"]["cache-to"] == ("type=gha,mode=max,scope=${{ matrix.image.name }}-"
                                            "${{ env.EXPERIMENTAL == 'true' && 'exp' || 'multi' }}")
    # both architectures for a release; an experimental build (exp-N) is published too, for amd64 only, from the cache
    exp_rule = 'if [[ "${RELEASE:-}" =~ ^exp-[0-9]+$ ]]; then experimental=true publish=true; else experimental=false; fi'
    assert exp_rule in plan["run"]
    assert 'if [ "$experimental" = true ]; then platforms=linux/amd64; else platforms=linux/amd64,linux/arm64; fi' in plan["run"]
    for release, publish, exp in (("exp-12", "true", "true"), ("exp-", "false", "false"), ("exp-1a", "false", "false"),
                                  ("v1.0.0", "true", "false"), ("experimental", "false", "false")):
        r = subprocess.run(["bash", "-c", "if " + rule + "\n" + exp_rule + '\necho "$publish $experimental"'],
                           env={"RELEASE": release}, capture_output=True, text=True)
        assert r.stdout.split() == [publish, exp], release
    assert _load("experimental.yml")["jobs"]["images"]["with"]["cached"] is True
    assert scan["with"]["cache-to"].endswith("-${{ env.EXPERIMENTAL == 'true' && 'exp' || 'amd64' }}")
    assert wf["jobs"]["build"]["env"]["PLATFORMS"] == "${{ needs.plan.outputs.platforms }}"
    # everything in the build that talks to the registry, signs or records a digest is behind the same switch
    for _job, step in [(j, s) for j, s in _steps(wf) if j == "build"]:
        if re.search(r"login-action|attest-", step.get("uses", "")) or "digest" in step.get("name", "").lower():
            # GitHub's attestation store refuses a user-owned private repository: skipped while private
            want = "env.PUBLISH == 'true'" + (" && !github.event.repository.private" if "attest-" in step.get("uses", "") else "")
            assert step.get("if") == want, step.get("name")
    assert "push: " not in text and "docker push" not in text
    # the scan comes before the push, and the gate is the repository's own script
    order = [s.get("name", s.get("uses", "")) for _j, s in _steps(wf)]
    assert order.index("Scan with Trivy") < order.index("Build (linux/amd64 + linux/arm64); push only when publishing")
    assert "scripts/ci-scan-gate.py" in text and "sbom: " in text and "provenance: " in text
    # names (vX.Y.Z, latest) only on a full release's tag, once published, and only for the locked digests
    tags = wf["jobs"]["tags"]
    assert tags["if"].endswith("&& github.ref_type == 'tag' && !contains(github.ref_name, '-') && vars.PUBLISH_IMAGES == 'true'")
    run = "\n".join(s.get("run", "") for s in tags["steps"])
    assert "sha256sum -c" in run and "images_lock.py check" in run and "imagetools create" in run
    assert not [s for s in tags["steps"] if "build-push-action" in s.get("uses", "")]


# An upstream or experimental build (cached) builds only the images whose inputs changed and reuses the digests of
# the rest from the newest published release of its kind (scripts/image_reuse.py, tests/test_image_reuse.py); a
# release by hand (not cached) and every run that publishes nothing build every image, as before.
def test_an_upstream_build_reuses_only_unchanged_images_and_a_release_by_hand_none():
    wf = _load("images.yml")
    job = wf["jobs"]["plan"]
    plan = next(s for s in job["steps"] if s.get("id") == "plan")
    rule = 'if [ "$publish" = true ] && [ "${CACHED:-false}" = true ]; then reuse=true; else reuse=false; fi'
    assert rule in plan["run"]
    for publish, cached, reuse in (("true", "true", "true"), ("true", "false", "false"), ("false", "true", "false"),
                                   ("true", "", "false")):
        r = subprocess.run(["bash", "-c", f"publish={publish}\n{rule}\necho $reuse"], env={"CACHED": cached},
                           capture_output=True, text=True)
        assert r.stdout.strip() == reuse, (publish, cached)
    images = next(s for s in job["steps"] if s.get("id") == "images")
    run = images["run"]
    assert images["env"]["REUSE"] == "${{ steps.plan.outputs.reuse }}" and 'if [ "$REUSE" = true ]; then' in run
    assert ('python3 scripts/image_reuse.py plan --platforms "$PLATFORMS" --image-prefix "$REGISTRY/$NAMESPACE" "${from[@]}"'
            in run)
    # the earlier release: published (never a draft), of the same kind, both files checked against its SHA256SUMS
    assert "select(.draft | not)" in run and 'select(any(.assets[]; .name == \\"images.inputs\\"))' in run
    assert "grep -E '^[0-9a-f]{64} [ *]images\\.(lock|inputs)$' SHA256SUMS | sha256sum -c -" in run
    kinds = [k.replace("\\\\", "\\") for k in re.findall(r"kind='([^']+)'", run)]
    assert len(kinds) == 2
    for tag, kind in (("v1.0.303", 0), ("v1.0.0", 0), ("v1.0.0-rc1", 0), ("v1.0.0-rc.2", 0), ("exp-12", 1)):
        assert re.search(kinds[kind], tag) and not re.search(kinds[1 - kind], tag), tag
    for tag in ("v0.9.0-setup.17", "v1.0.0-e2e.3", "exp-", "v1.0", "experimental"):
        assert not any(re.search(k, tag) for k in kinds), tag
    assert job["outputs"]["matrix"] == "${{ steps.images.outputs.matrix }}"
    # only the images to build are in the matrix, and with none there is no build job at all
    assert wf["jobs"]["build"]["if"] == GUARD + " && needs.plan.outputs.matrix != '[]'"
    # a reused digest goes where a built one goes (release-draft.yml and experimental.yml take every digest-*)
    kept = next(s for s in job["steps"] if s.get("name") == "Keep the reused digests")
    assert kept["if"] == "steps.images.outputs.reused != '0'" and kept["with"]["name"] == "digest-reused"
    inputs = next(s for s in job["steps"] if s.get("name") == "Keep images.inputs")
    assert inputs["if"].startswith("steps.plan.outputs.publish == 'true'") and inputs["with"]["name"] == "images-inputs"
    for consumer in (_load("release-draft.yml")["jobs"]["assets"], _load("experimental.yml")["jobs"]["release"]):
        digests = next(s for s in consumer["steps"] if s.get("name") == "The images' digests")
        assert digests["with"]["pattern"] == "digest-*" and digests["with"]["merge-multiple"] is True
    # it asks the registry whether a digest is still there with a login of its own, and only when it reuses
    login = next(s for s in job["steps"] if "docker/login-action" in s.get("uses", ""))
    assert login["if"] == "steps.plan.outputs.reuse == 'true'"
    assert job["permissions"] == {"contents": "read", "packages": "read"}
    # and a release by hand is built from scratch: release-draft.yml caches (so reuses) only for an upstream build
    assert _load("release-draft.yml")["jobs"]["images"]["with"]["cached"] == "${{ inputs.upstream }}"
    assert wf["on"]["workflow_call"]["inputs"]["cached"]["default"] is False


def test_a_full_release_pins_its_images_and_a_pre_release_does_not():
    wf, text = _load("release-draft.yml"), _text("release-draft.yml")
    images = wf["jobs"]["images"]
    assert images["uses"] == "./.github/workflows/images.yml" and images["with"] == {"release": "v${{ inputs.version }}",
                                                                                   "cached": "${{ inputs.upstream }}"}
    assert "!inputs.prerelease" in images["if"] and "secrets" not in images
    assets = wf["jobs"]["assets"]
    # the images, the Telegram tools and the gate are built side by side; the assets job waits for all three
    assert assets["needs"] == ["images", "tools", "gate"]
    assert "(needs.images.result == 'success' || (needs.images.result == 'skipped' && inputs.prerelease))" in assets["if"]
    assert assets["if"].endswith("&& needs.tools.result == 'success' && needs.gate.result == 'success'")
    assert "needs" not in wf["jobs"]["tools"] and "needs" not in wf["jobs"]["gate"]
    steps = {s.get("name"): s for s in assets["steps"]}
    assert steps["images.lock"]["if"] == "env.PRERELEASE != 'true'"
    assert 'scripts/images_lock.py make "$RUNNER_TEMP/digests"' in steps["images.lock"]["run"]
    # images.inputs (what each image is built from, for the next upstream build) goes with exactly the lock's images
    assert 'scripts/image_reuse.py check "$RUNNER_TEMP/inputs/images.inputs" "$RUNNER_TEMP/images.lock"' in steps["images.lock"]["run"]
    assert steps["The images' inputs"]["with"] == {"name": "images-inputs", "path": "${{ runner.temp }}/inputs"}
    assert 'a full release needs images.lock' in steps["Build setup.sh, the tarball and SHA256SUMS"]["run"]
    assert 'a full release needs images.inputs' in steps["Build setup.sh, the tarball and SHA256SUMS"]["run"]
    assert "[ ! -f dist/images.lock ] || files+=(dist/images.lock)" in text
    assert "[ ! -f dist/images.inputs ] || files+=(dist/images.inputs)" in text


def test_no_other_workflow_can_push_an_image_or_write_packages():
    for name in NAMES:
        if name != "images.yml":
            text = _text(name)
            assert ("login-action" in text) == (name == "promote.yml"), name
            assert "docker push" not in text and "imagetools" not in text, name
            # release-draft.yml grants it only to the job that calls images.yml; test.yml only to the job that
            # calls release-draft.yml (the upstream build of a green main)
            jobs = {j for j, spec in _load(name)["jobs"].items() if "packages" in spec.get("permissions", {})}
            assert jobs == {"release-draft.yml": {"images"}, "test.yml": {"upstream"}, "full-ci.yml": {"full"},
                            "experimental.yml": {"images"}, "promote.yml": {"promote"}}.get(name, set()), name
    assert _load("test.yml")["jobs"]["upstream"]["uses"] == "./.github/workflows/release-draft.yml"
    exp = _load("experimental.yml")["jobs"]["images"]
    assert exp["uses"] == "./.github/workflows/images.yml" and exp["with"]["release"] == "exp-${{ github.run_number }}"


# GitHub fires this repository's schedules hours late or not at all (none on 14 Dec 2026), so a green push to main
# starts the sync too, once main's oldest commit that experimental lacks has waited MIN_LAG_HOURS: about one merge
# (and one full test run of it) a day, not one per push.
@pytest.mark.parametrize("oldest_hours_ago, action", [(21, "sync"), (1, "none"), (None, "none")])
def test_a_green_push_to_main_syncs_experimental_once_main_has_waited(tmp_path, oldest_hours_ago, action):
    import datetime
    wf = _load("experimental.yml")
    step = wf["jobs"]["plan"]["steps"][0]
    bindir = tmp_path / "bin"
    bindir.mkdir()
    oldest = "" if oldest_hours_ago is None else (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=oldest_hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (bindir / "gh").write_text(f"#!/bin/sh\ncase \"$*\" in *compare/experimental...main*) echo '{oldest}';; *) exit 1;; esac\n")
    (bindir / "gh").chmod(0o755)
    out, summary = tmp_path / "out", tmp_path / "summary"
    env = {"PATH": f"{bindir}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary),
           "GITHUB_REPOSITORY": "o/r", "EVENT": "workflow_run", "RUN_BRANCH": "main", "RUN_EVENT": "push",
           "RUN_RESULT": "success", "RUN_REPO": "o/r", "RUN_SHA": "a" * 40, "MIN_LAG_HOURS": step["env"]["MIN_LAG_HOURS"]}
    subprocess.run(["bash", "-c", step["run"]], env=env, check=True)
    assert f"action={action}\n" in out.read_text()
    assert step["env"]["MIN_LAG_HOURS"] == "20"
    # main's runs wait in a group of their own: one waiting run per group, and theirs must never cancel a waiting build
    group = wf["concurrency"]["group"]
    assert group.startswith("experimental${{") and "head_branch == 'main' && '-after-main'" in group


def test_experimental_follows_main_only_through_a_green_merge_and_publishes_only_exp_pre_releases():
    wf, text = _load("experimental.yml"), _text("experimental.yml")
    jobs = wf["jobs"]
    assert wf["on"]["workflow_run"] == {"workflows": ["test"], "types": ["completed"],
                                        "branches": ["experimental", "experimental-sync", "main"]}
    plan = jobs["plan"]["steps"][0]["run"]
    # only this repository's own green runs; experimental's green nightly full run builds (a push runs only the gate,
    # owner 18 Dec 2026), the tested merge advances
    assert '[ "$RUN_REPO" = "$GITHUB_REPOSITORY" ] && [ "$RUN_RESULT" = success ]' in plan
    assert '[ "$RUN_BRANCH" = experimental ] && [ "$RUN_EVENT" = workflow_dispatch ]; then action=build' in plan
    assert '[ "$RUN_EVENT" = push ]; then action=build' not in plan
    assert '[ "$RUN_BRANCH" = experimental-sync ] && [ "$RUN_EVENT" = workflow_dispatch ]; then action=advance' in plan
    sync = jobs["sync"]["steps"][1]["run"]
    assert "merge -q --no-ff" in sync and "git merge --abort" in sync and "gh issue create" in sync
    assert '"HEAD:refs/heads/experimental-sync"' in sync and "push -f" in sync and "test.yml/dispatches" in sync
    advance = jobs["advance"]["steps"][1]["run"]
    # a fast forward from experimental as the merge found it, never forced
    assert '"$(git rev-parse "$SHA^1")" != "$(git rev-parse origin/experimental)"' in advance
    assert '"$SHA:refs/heads/experimental"' in advance and "push -f" not in advance and "--force" not in advance
    # every job checks out the commit it was given: in a workflow_run, github.sha is main's
    for name in ("advance", "release"):
        assert jobs[name]["steps"][0]["with"]["ref"] == "${{ needs.plan.outputs.sha }}", name
    assert jobs["images"]["with"]["ref"] == "${{ needs.plan.outputs.sha }}"
    release = "\n".join(s.get("run", "") for s in jobs["release"]["steps"])
    assert '--prerelease --latest=false' in release and 'gh release create "$TAG" --target "$SHA"' in release
    assert jobs["release"]["env"]["TAG"] == "exp-${{ github.run_number }}"
    assert "sha256sum -c SHA256SUMS" in release and 'test("^exp-[0-9]+$")' in release   # deletes only its own
    assert "setup.sh" not in text and "latest=true" not in text


def test_the_install_test_is_quick_on_pull_requests_and_full_nightly_and_on_tags():
    wf = _load("install.yml")
    # pull requests and main reach it through test.yml (test_one_verdict_...)
    # nightly: from each branch's nightly run (test.yml), so that its verdict and alarm cover it; no cron of its own
    assert set(wf["on"]) == {"workflow_call", "push", "workflow_dispatch"}
    install = _load("test.yml")["jobs"]["install"]
    assert install["if"] == "needs.changes.outputs.install == 'true'"
    assert install["with"] == {"full": "${{ github.event_name == 'schedule' || inputs.nightly == true }}"}
    assert wf["on"]["push"]["tags"] == ["v*"]
    full = wf["jobs"]["e2e"]["env"]["FULL"]
    assert "github.event_name == 'schedule'" in full and "startsWith(github.ref, 'refs/tags/v')" in full
    run = next(s["run"] for _j, s in _steps(wf) if s.get("name") == "make e2e")
    assert 'if [ "$FULL" = 1 ]; then make e2e-full; else make e2e; fi' in run


def test_every_make_target_a_workflow_runs_exists_and_goes_through_scripts_dev():
    with open(os.path.join(ROOT, "Makefile"), encoding="utf-8") as f:
        makefile = f.read()
    targets = dict(re.findall(r"^([a-z0-9-]+):\s*;\s*(.+)$", makefile, re.M))
    used = set()
    for name in NAMES:
        for _job, step in _steps(_load(name)):
            used |= set(re.findall(r"\bmake ([a-z0-9-]+)", step.get("run", "")))
    assert used >= {"lint", "test", "guard", "compose", "go", "e2e", "e2e-full"}
    for target in used:
        assert targets.get(target, "").startswith("scripts/dev "), target


def test_the_unit_job_runs_both_pythons_with_the_pinned_scratch_graph():
    import importlib.util
    spec = importlib.util.spec_from_file_location("pins_for_workflows", os.path.join(ROOT, "scripts", "pins.py"))
    pins = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pins)
    unit = _load("test.yml")["jobs"]["unit"]
    assert unit["strategy"]["matrix"]["python"] == "${{ fromJSON(needs.changes.outputs.pythons) }}"
    spec = importlib.util.spec_from_file_location("ci_changes_for_workflows", os.path.join(ROOT, "scripts", "ci-changes.py"))
    changes = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(changes)
    assert changes.PYTHONS == ["3.11", "3.12"] and changes.plan(None, [])["pythons"] == ["3.11", "3.12"]
    assert "services" not in unit                      # the scratch graph is a step (it needs flags)
    scratch = next(s for s in unit["steps"] if s.get("name") == "Start a scratch Memgraph")
    assert scratch["env"]["IMAGE"] == pins.compose_image("memgraph")
    names = [s.get("name") for s in unit["steps"]]
    assert names.index("Start a scratch Memgraph") < names.index("make test")
    # the variable the live people-graph tests read, pointed at the port the step publishes
    make_test = next(s for s in unit["steps"] if s.get("name") == "make test")
    # (a port of the host's choosing on the shared CI box, handed on through GITHUB_ENV)
    assert "PEOPLE_GRAPH_TEST_BOLT" not in make_test["env"]
    assert "-p 127.0.0.1::7687" in scratch["run"]
    assert 'echo "PEOPLE_GRAPH_TEST_BOLT=bolt://$(docker port "$name" 7687/tcp' in scratch["run"]
    with open(os.path.join(ROOT, "tests", "test_people_graph.py"), encoding="utf-8") as f:
        assert 'os.environ.get("PEOPLE_GRAPH_TEST_BOLT")' in f.read()


def test_only_the_shard_holding_the_graph_tests_starts_the_scratch_graph():
    unit = _load("test.yml")["jobs"]["unit"]
    names = [s.get("name") for s in unit["steps"]]
    decide = next(s for s in unit["steps"] if s.get("id") == "graph")
    assert names.index(decide["name"]) < names.index("Start a scratch Memgraph")
    # it loads tests/conftest.py, which imports pytest: only once the job's virtualenv is there
    venv = next(s["name"] for s in unit["steps"] if s.get("run", "").startswith("scripts/ci-venv.sh "))
    assert names.index(venv) < names.index(decide["name"]) and "python - <<'PY'" in decide["run"]
    assert next(s for s in unit["steps"] if s.get("name") == "Start a scratch Memgraph")["if"] == \
        "steps.passed.outputs.cache-hit != 'true' && (steps.graph.outputs.need == 'true')"
    script = decide["run"].split("<<'PY' >> \"$GITHUB_OUTPUT\"\n", 1)[1].rsplit("PY", 1)[0]
    spec = importlib.util.spec_from_file_location("conftest_for_workflows", os.path.join(ROOT, "tests", "conftest.py"))
    conftest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conftest)
    # the test files that read the scratch graph's address (test_people_graph.py, test_graph_text_index.py, the
    # read-only copy's route tests and their mutants): their shards, and only theirs, start one
    readers = []
    for name in sorted(os.listdir(os.path.join(ROOT, "tests"))):
        if name.startswith("test_") and name.endswith(".py"):
            with open(os.path.join(ROOT, "tests", name), encoding="utf-8") as f:
                if re.search(r'^\w+ = os\.environ\.get\("PEOPLE_GRAPH_TEST_BOLT"\)', f.read(), re.M):
                    readers.append(f"tests/{name}")
    assert {"tests/test_people_graph.py", "tests/test_graph_text_index.py", "tests/test_sealed_copy_routes.py"} <= set(readers)
    assert any(conftest.MUTANT_FILE.search(f) for f in readers)    # a mutant reader, which a gate shard never holds
    for kind, total in (("", 3), ("", 4), ("", 8), ("g", 8), ("g", 3)):     # "g": the gate's shards (no mutant file)
        said = []
        for index in range(1, total + 1):
            r = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, check=True,
                               env={**os.environ, "PYTEST_SHARD": f"{kind}{index}/{total}", "PYTEST_FILES": ""})
            said.append(r.stdout.strip())
        held = [f for f in readers if kind != "g" or not conftest.MUTANT_FILE.search(f)]
        holding = {conftest.shard_of(f, total, kind) for f in held}
        # and the shard that collects a reader is the one that starts the graph (a mismatch would skip it silently)
        for f in held:
            assert conftest.shards_of(conftest._test_files(kind) + [f], total)[f] in holding
        assert said == ["need=true" if i in holding else "need=false" for i in range(1, total + 1)], (said, holding)
        if total > len(held):                               # a shard without the graph tests starts none
            assert "need=false" in said, said


def test_dependabot_covers_every_place_a_pin_lives():
    with open(os.path.join(ROOT, ".github", "dependabot.yml"), encoding="utf-8") as f:
        conf = yaml.safe_load(f)
    by = {u["package-ecosystem"]: u for u in conf["updates"]}
    assert set(by) == {"github-actions", "docker", "docker-compose", "pip", "gomod"}
    assert all(u["schedule"]["interval"] == "weekly" for u in by.values())
    import importlib.util
    spec = importlib.util.spec_from_file_location("pins_for_dependabot", os.path.join(ROOT, "scripts", "pins.py"))
    pins = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pins)
    # dependabot finds a Dockerfile in the directory it is given: the one holding it, which is not the build
    # context when compose names another (the keyring's Dockerfile is in keyring/, its context the root)
    built = {"/" + os.path.normpath(os.path.dirname(os.path.join(m["context"], m["dockerfile"])))
             for m in pins.build_matrix()}
    assert set(by["docker"]["directories"]) == built
    import subprocess
    tracked = subprocess.run(["git", "-C", ROOT, "ls-files"], capture_output=True, text=True).stdout.split("\n")
    locks = {"/" + os.path.dirname(p) for p in tracked if re.fullmatch(r"(.*/)?requirements(-dev)?\.in", p)
             and not p.startswith(("voice/", "eval/"))}
    assert set(by["pip"]["directories"]) == locks
    mods = {"/" + os.path.dirname(p) for p in tracked if os.path.basename(p) == "go.mod"}
    assert set(by["gomod"]["directories"]) == mods



def test_dependabot_bumps_caddy_through_the_edge_s_dockerfile_only():
    """compose's Caddy pins must equal stack/public-edge's runtime (tests/test_stack.py), and Dependabot cannot group
    a docker and a docker-compose bump into one pull request: so caddy comes only from the docker entry that reads
    stack/public-edge/Dockerfile, and the docker-compose entry ignores it (that pull request sets compose's lines)."""
    with open(os.path.join(ROOT, ".github", "dependabot.yml"), encoding="utf-8") as f:
        text = f.read()
    by = {u["package-ecosystem"]: u for u in yaml.safe_load(text)["updates"]}
    assert {"dependency-name": "caddy"} in by["docker-compose"].get("ignore", [])
    assert "/stack/public-edge" in by["docker"]["directories"]
    assert not any(i.get("dependency-name") == "caddy" for i in by["docker"].get("ignore", []))
    assert ("# caddy is bumped via stack/public-edge; set compose's caddy lines to the same pin in that PR "
            "(test_only_the_two_proxies_publish_ports)") in text

def test_dependabot_never_proposes_a_node_major():
    """Node 26 breaks universal search (RangeError in suslik/src/find.js): every Dockerfile on node must have
    its majors ignored, so Dependabot proposes only patches and minors there."""
    with open(os.path.join(ROOT, ".github", "dependabot.yml"), encoding="utf-8") as f:
        conf = yaml.safe_load(f)
    import subprocess
    tracked = subprocess.run(["git", "-C", ROOT, "ls-files"], capture_output=True, text=True).stdout.split("\n")
    on_node = set()
    for p in tracked:
        if os.path.basename(p) == "Dockerfile":
            with open(os.path.join(ROOT, p), encoding="utf-8") as f:
                if re.search(r"^FROM\s+node:", f.read(), re.M):
                    on_node.add("/" + os.path.dirname(p))
    assert on_node, "no Dockerfile on node any more: drop this test and the ignore"
    for u in conf["updates"]:
        if u["package-ecosystem"] != "docker" or not on_node & set(u.get("directories") or [u.get("directory")]):
            continue
        assert {"dependency-name": "node", "update-types": ["version-update:semver-major"]} in u.get("ignore", [])


def test_the_licence_regeneration_runs_only_for_dependabot_and_none_of_the_branch_s_code():
    wf = _load("dependabot-licences.yml")
    assert list(wf["on"]) == ["pull_request"]
    job = wf["jobs"]["regenerate"]
    cond = job["if"]
    for term in ("github.actor == 'dependabot[bot]'", "github.event.pull_request.user.login == 'dependabot[bot]'",
                 "startsWith(github.head_ref, 'dependabot/')"):
        assert f" && {term}" in cond, term
    assert "||" not in cond[len(GUARD):]
    steps = job["steps"]
    assert steps[0]["with"]["persist-credentials"] is False
    run = "\n".join(s.get("run", "") for s in steps)
    # the generator is the base commit's; nothing from the branch is installed
    assert 'git checkout "$BASE" -- scripts/third-party-licenses.py scripts/pins.py' in run
    assert "pip" not in run and "npm" not in run and "make" not in run and "--force" not in run and " -f " not in run
    # the dispatched run is planned like the pull request
    test = _load("test.yml")
    assert "base" in test["on"]["workflow_dispatch"]["inputs"]
    assert "inputs.base" in test["jobs"]["changes"]["steps"][-1]["env"]["BASE"]
    assert "inputs.base != ''" in test["jobs"]["image"]["if"]


def cla_switched_on(text):
    """cla.yml as switching the check on makes it: its commented pull_request_target trigger restored."""
    on = "  # pull_request_target:\n  #   types: [opened, closed, synchronize]\n"
    assert text.count(on) == 1, "cla.yml no longer holds its pull_request_target trigger, commented out"
    return text.replace(on, "  pull_request_target:\n    types: [opened, closed, synchronize]\n")


def test_the_cla_check_is_dormant_and_runs_no_contributed_code():
    wf = _load("cla.yml")
    assert wf["jobs"]["cla"]["if"].startswith("vars.CLA_CHECK == 'on' && ")
    assert all("actions/checkout" not in step.get("uses", "") and "run" not in step for _, step in _steps(wf))


# GitHub refuses pull_request_target on a public repository unless the owner allows it in an Actions policy, and a
# workflow listing it then fails at startup on every pull request (cla.yml, until 14 Dec 2026). Dormant, the check
# lists no such trigger; the comment above the trigger says what switching it on takes, and restoring the trigger
# gives the check its pull request events back, guarded as before.
def test_the_dormant_cla_check_lists_no_trigger_github_refuses():
    text = _text("cla.yml")
    assert "pull_request_target" not in yaml.load(text, Loader=yaml.BaseLoader)["on"]
    assert "Settings -> Actions -> Policies" in text
    on = yaml.load(cla_switched_on(text), Loader=yaml.BaseLoader)
    assert on["on"]["pull_request_target"] == {"types": ["opened", "closed", "synchronize"]}
    assert on["jobs"]["cla"]["if"] == _load("cla.yml")["jobs"]["cla"]["if"]
    assert "github.event_name == 'pull_request_target'" in on["jobs"]["cla"]["if"]


def test_every_job_runs_on_the_ci_pool_behind_the_owner_guard():
    # While the repository is private there are no GitHub-hosted runners: a job asking for one
    # would wait forever. cla.yml is dormant and never runs a job (pull_request_target).
    for name in NAMES:
        if name == "cla.yml":
            continue
        for job_name, job in _load(name)["jobs"].items():
            if "uses" in job:
                continue
            want = (QUICK if (name, job_name) in QUICK_JOBS else TIERED if (name, job_name) == ("test.yml", "unit")
                    else KEPT if name == "test.yml" and job_name in ("compose", "go", "site", "harness")
                    else SUSLIK_QUICK if name == "suslik.yml" else POOL)
            assert job["runs-on"] == want, (name, job_name)
            assert str(job.get("if", "")).startswith(GUARD), (name, job_name)


def test_one_verdict_waits_for_every_job_of_a_pull_request():
    wf = _load("test.yml")
    assert set(wf["on"]) >= {"pull_request", "push"} and wf["on"]["push"]["branches"] == ["main", "experimental"]
    jobs = wf["jobs"]
    verdict = jobs["verdict"]
    assert verdict["name"] == VERDICT_NAME
    assert verdict["if"] == GUARD + " && always() && " + FULL_CI + " && !contains(needs.*.result, 'cancelled')"
    # (file-times: the nightly run's unit test times, kept for the shard weights; shards-once: where a shard runs, and
    # the unit job, which the verdict waits for, runs whatever becomes of it. They judge nothing)
    assert set(verdict["needs"]) == set(jobs) - {"verdict", "pins-moved", "upstream", "file-times", "shards-once",
                                                 "nightly-experimental", "nightly-alarm"}
    # the upstream build: only after a green verdict of main's nightly full run (a push runs only the gate, owner 18 Dec
    # 2026), one at a time, never for a pull request
    up = jobs["upstream"]
    assert up["needs"] == "verdict" and "needs.verdict.result == 'success'" in up["if"]
    assert "github.event_name == 'schedule'" in up["if"] and "refs/heads/main" in up["if"]
    assert "'push'" not in up["if"]
    # a newer green push cancels an older upstream build; always(), or a skipped job anywhere in the chain skips it
    assert up["with"]["upstream"] is True and up["concurrency"]["cancel-in-progress"] is True
    assert up["if"].startswith("always() && ")
    # an upstream build reuses the build cache; a release by hand, a tag and the nightly build start from scratch
    scan = next(s for _j, s in _steps(_load("images.yml")) if s.get("name") == "Build (linux/amd64, for the scan)")
    assert scan["with"]["no-cache"] == ("${{ github.ref_type == 'tag' || github.event_name == 'schedule' || "
                                        "(env.PUBLISH == 'true' && !inputs.cached) }}")
    assert _load("images.yml")["on"]["workflow_call"]["inputs"]["cached"]["default"] is False
    assert '("failure", "cancelled")' in verdict["steps"][0]["run"]
    # suslik/, federation/ and the install test run inside this run, so the verdict covers them
    assert jobs["suslik"]["uses"] == "./.github/workflows/suslik.yml"
    assert jobs["federation"]["uses"] == "./.github/workflows/federation.yml"
    assert jobs["federation"]["if"] == "needs.changes.outputs.federation == 'true'"
    assert jobs["changes"]["outputs"]["federation"] == "${{ steps.plan.outputs.federation }}"
    assert jobs["install"]["uses"] == "./.github/workflows/install.yml"
    # ... and not a second time on their own
    for name in ("suslik.yml", "federation.yml", "install.yml", "images.yml"):
        on = _load(name)["on"]
        assert "pull_request" not in on and "main" not in on.get("push", {}).get("branches", []) or name == "images.yml", name
    assert "pull_request" not in _load("images.yml")["on"]


# A pull request of docs and site/ alone runs no unit shard (or only the docs' tests): the unit job is skipped when the
# plan has no shard, and the verdict takes that skip, and only that one, as a pass.
def test_the_unit_job_is_skipped_only_when_the_plan_has_no_shard_and_the_verdict_knows_it():
    jobs = _load("test.yml")["jobs"]
    assert jobs["unit"]["if"].endswith("&& needs.changes.outputs.shards != '[]'")
    make_test = next(s for s in jobs["unit"]["steps"] if s.get("name") == "make test")
    # the plan's files, but never for a gate's "g" shard: those take every file but the mutant files (tests/conftest.py)
    assert make_test["env"]["PYTEST_ADDOPTS"].endswith(" ${{ !startsWith(matrix.shard, 'g') && needs.changes.outputs.pytests || '' }}")
    graph = next(s for s in jobs["unit"]["steps"] if s.get("id") == "graph")
    assert graph["env"]["PYTEST_FILES"] == "${{ !startsWith(matrix.shard, 'g') && needs.changes.outputs.pytests || '' }}"
    verdict = jobs["verdict"]["steps"][0]
    assert verdict["env"]["SHARDS"] == "${{ needs.changes.outputs.shards }}"
    # the mutant files the gate left to the nightly run are named in the verdict check itself
    assert verdict["env"]["DEFERRED"] == "${{ needs.changes.outputs.deferred }}"
    assert jobs["changes"]["outputs"]["deferred"] == "${{ steps.plan.outputs.deferred }}"
    assert 'os.environ.get("DEFERRED", "")' in verdict["run"] and "GITHUB_STEP_SUMMARY" in verdict["run"]
    assert 'k == "unit" and needs[k] == "skipped" and os.environ.get("SHARDS") == "[]"' in verdict["run"]
    site = jobs["site"]
    assert site["if"] == GUARD + " && needs.changes.outputs.site == 'true'" and "site" in jobs["verdict"]["needs"]
    runs = " ".join(s.get("run", "") for s in site["steps"])
    assert "ci-quarantine.py node --title \"node --test site/test\" -- site/test/*.test.mjs" in runs and "node site/build.mjs" in runs and "site/test/browser.mjs" in runs
    assert "ci-slot" not in runs and "--cpus 2" in runs and "--cgroup-parent ghr-browsers.slice" in runs


# Main's pushes never picture every screen of the setup page (they held the one browsers slot for 40 minutes while a
# pull request waited, 12 Dec); the nightly run does, in a group of its own, and stands aside for pull requests.
def test_every_screen_is_pictured_nightly_and_a_full_run_stands_aside_for_shorter_ones():
    wf = _load("test.yml")
    crons = [c["cron"] for c in (wf.get("on") or wf.get(True))["schedule"]]
    assert len(crons) == 1 and crons[0].split()[2:] == ["*", "*", "*"]          # every day
    assert "schedule" not in wf["jobs"]["setup"]["if"]
    plan = next(s for s in wf["jobs"]["changes"]["steps"] if s.get("id") == "plan")
    assert plan["env"]["PUSH_BASE"] == "${{ github.event_name == 'push' && github.event.before || '' }}"
    assert '--push-base "$PUSH_BASE"' in plan["run"]
    run = _step(_load("setup.yml"), "npx playwright test (in the Playwright image)")
    assert run["env"]["RANK"] == "${{ (inputs.visual || 'all') == 'all' && '6' || '2' }}"
    assert 'scripts/ci-slot.sh outranked setup-browsers "$RANK"' in run["run"] and '[ "$RANK" -ge 6 ]' in run["run"]
    # two suites at a time (three, with the emulators, ran the box at a load of 87); each one's CPUs: below
    assert 'remove-own "$name"' in run["run"] and 'ci-slot.sh take setup-browsers 2 5400 9000 "$RANK"' in run["run"]
    # a suite's slot is held as long as its step may run, or a slow suite runs on without one (14 Dec: four at once);
    # the first take and the take again after standing aside alike
    takes = [s for _j, s in _steps(_load("setup.yml")) if "ci-slot.sh take setup-browsers" in s.get("run", "")
             and '"$RANK"' in s["run"]]
    holds = [int(h) for s in takes for h in re.findall(r"take setup-browsers \d+ \d+ (\d+) ", s["run"])]
    assert len(holds) == 2 and all(h >= run["timeout-minutes"] * 60 for h in holds), (holds, run["timeout-minutes"])
    assert all("take setup-browsers 2 " in s["run"] for _j, s in _steps(_load("setup.yml"))
               if "ci-slot.sh take setup-browsers" in s.get("run", ""))



# No one job or matrix takes the general runners or the box's CPU (14 Dec: the box at a load of 80 to 140 on its 20
# CPUs for hours, 38% of its runner-minutes in runs cancelled later): image jobs four at a time, in a pull request's
# run and in images.yml alike (13 at once had every other job waiting, p90 35 min), and a browser suite on 8 of the
# 20 CPUs, two suites at a time (on 6, a pull request's screenshots took 50% longer and one ran out of its 120 s).
def test_no_burst_of_jobs_holds_the_general_runners():
    for name, job in (("test.yml", "image"), ("images.yml", "build")):
        strategy = _load(name)["jobs"][job]["strategy"]
        assert strategy["max-parallel"] == 4, f"{name} {job}: {strategy}"
        assert "matrix" in strategy and strategy["fail-fast"] is False
    run = _step(_load("setup.yml"), "npx playwright test (in the Playwright image)")["run"]
    assert re.findall(r"--cpus (\S+)", run) == ["8"], "the browser suite runs on 8 CPUs"
    assert "--cgroup-parent ghr-browsers.slice --cpus 8 " in run


# Every job of both tiers (test.yml and the workflows it calls) has its own time limit, so no stuck job holds a runner
# or a browsers slot for hours (#133's browser suite ran 2 h, 14 Dec): the limit is 1.5 times the job's slowest
# passing run, measured. The browser suite's is 143 min except in the nightly full run, which stands aside for
# pull requests and so keeps 240.
def _called(name, seen):
    if name in seen:
        return
    seen.add(name)
    for job in _load(name)["jobs"].values():
        uses = job.get("uses", "")
        if uses.startswith("./.github/workflows/"):
            _called(uses.rsplit("/", 1)[1], seen)


def test_every_job_of_both_tiers_has_a_time_limit():
    names = set()
    _called("test.yml", names)
    assert {"test.yml", "setup.yml", "suslik.yml", "install.yml"} <= names
    missing = [f"{n}: {j}" for n in sorted(names) for j, job in _load(n)["jobs"].items()
               if "uses" not in job and not job.get("timeout-minutes")]
    assert missing == []
    browsers = _load("setup.yml")["jobs"]["browsers"]["timeout-minutes"]
    assert browsers == "${{ github.event_name == 'schedule' && 240 || 143 }}"
    assert _load("setup.yml")["jobs"]["page"]["timeout-minutes"] <= 105

def test_the_publish_guards_run_on_every_pull_request():
    jobs = _load("test.yml")["jobs"]
    for job in ("lint", "guard", "history"):
        # never skipped by the change plan (only the owner guard: never a fork's pull request)
        assert jobs[job].get("if") == GUARD + " && " + FULL_CI and "needs" not in jobs[job], job
    assert "make guard" in jobs["guard"]["steps"][-1]["run"]
    assert "gitleaks" in jobs["history"]["steps"][1]["run"]
    verdict = jobs["verdict"]["steps"][0]["run"]
    assert '("changes", "lint", "guard", "history", "unit")' in verdict and '!= "success"' in verdict


def test_the_guard_job_checks_the_shrink_only_tables_against_the_merge_base():
    """tests/extension_guards.py shrink_only needs the history and the base (§10: CI fetches the history it needs)."""
    guard = _load("test.yml")["jobs"]["guard"]
    checkout = next(s for s in guard["steps"] if "actions/checkout" in s.get("uses", ""))
    assert checkout["with"]["fetch-depth"] == 0
    shrink = next(s for s in guard["steps"] if "tests/test_extension_standard.py -k shrink" in s.get("run", ""))
    assert shrink["env"]["SHRINK_BASE"] == "${{ github.event.pull_request.base.sha || github.event.before }}"


# A newer push replaces the run of the one before on main and experimental too (14 Dec: two full runs of main stacked
# while pull requests waited for runners); the nightly run is never cancelled. What a cancelled run would have checked,
# the newer one checks: every check of "what is new" in a push starts from the branch's last passing push run.
def test_a_newer_push_replaces_a_running_one_and_checks_everything_since_the_last_pass():
    wf = _load("test.yml")
    assert wf["concurrency"] == {"group": GROUP, "cancel-in-progress": "${{ github.event_name != 'schedule' && !inputs.nightly }}"}
    jobs = wf["jobs"]
    users = {"changes": next(s for s in jobs["changes"]["steps"] if s.get("id") == "plan"),
             "guard": next(s for s in jobs["guard"]["steps"] if "-k shrink" in s.get("run", "")),
             "history": _step(wf, "gitleaks on the new commits")}
    for job, step in users.items():
        var = {"changes": "PUSH_BASE", "guard": "SHRINK_BASE", "history": "BASE"}[job]
        first = step["run"].strip().splitlines()[0]
        assert first.startswith('if [ "$GITHUB_EVENT_NAME" = push ]; then ') and \
            f'{var}="$(scripts/ci-push-base.sh "${var}")"' in first, job
        assert step["env"]["GH_TOKEN"] == "${{ github.token }}", job
        assert jobs[job]["permissions"] == {"contents": "read", "actions": "write" if job == "changes" else "read",
                                            **({"pull-requests": "write"} if job == "changes" else {})}, job
    assert {j for j, s in jobs.items() for st in s.get("steps", []) if "ci-push-base.sh" in st.get("run", "")} == set(users)


def test_a_pull_request_scans_its_images_like_a_release_and_writes_no_cache():
    pr = _load("test.yml")["jobs"]["image"]
    assert pr["if"].startswith(GUARD + " && (github.event_name == 'pull_request' || inputs.base != '')")
    build = next(s for s in pr["steps"] if "docker/build-push-action" in s.get("uses", ""))
    assert build["with"]["platforms"] == "linux/amd64" and build["with"]["load"] is True
    assert "cache-to" not in build["with"] and "push" not in build["with"]
    release = next(s for _j, s in _steps(_load("images.yml")) if s.get("name") == "Build (linux/amd64, for the scan)")
    for key in ("context", "file", "build-args", "tags", "cache-from"):
        assert build["with"][key] == release["with"][key], key
    scans = [s["run"] for _j, s in _steps(_load("images.yml")) + [("image", s) for s in pr["steps"]]
             if s.get("name") == "Scan with Trivy"]
    assert scans == ['scripts/ci-image-scan.sh "$NAME" "$BASE" "$GITHUB_STEP_SUMMARY"'] * 2
    assert _load("test.yml")["env"]["TRIVY_IMAGE"] == _load("images.yml")["env"]["TRIVY_IMAGE"]


def _step(wf, name):
    return next(s for _j, s in _steps(wf) if s.get("name") == name)


def test_the_setup_e2e_browser_tests_run_in_the_harness_job_and_fail_without_chromium():
    jobs = _load("test.yml")["jobs"]
    harness = jobs["harness"]
    assert "needs.changes.outputs.harness == 'true'" in harness["if"] and harness["needs"] == "changes"
    assert not any("setup-e2e" in s.get("run", "") for s in jobs["lint"]["steps"]), "not in lint any more"
    runs = [(s.get("run", ""), s.get("working-directory"), s.get("env", {})) for s in harness["steps"]]
    assert ("npm ci", "tests/setup-e2e", {}) in runs
    unit = next(r for r in runs if r[0].endswith(" scripts/dev setup-e2e unit"))
    assert unit[0].startswith("scripts/ci-offline-browser.sh ")
    assert unit[2] == {"SUSLIK_TEST_RETRIES": "${{ needs.changes.outputs.tier == 'full' && '1' || '0' }}"}
    # its two suites side by side, a job each: each step that runs or cleans up a suite only in that suite's job
    assert harness["strategy"] == {"fail-fast": False, "matrix": {"suite": ["setup-e2e", "asker-page"]}}
    for s in harness["steps"]:
        for suite, mark in (("setup-e2e", "harness-unit-"), ("asker-page", "asker-page")):
            if mark in s.get("run", "") or suite == "asker-page" and "venv" in s.get("run", ""):
                assert s["if"] in (f"matrix.suite == '{suite}'", f"always() && matrix.suite == '{suite}'"), s.get("name")


# Chromium drops its waiting requests, localhost's too, whenever an interface it sees comes or goes
# (net::ERR_NETWORK_CHANGED), and on the box every container of every job does that: pages never loaded in 3 of 48
# tests of run 50034485586, and in run 45667015926 before. So no job runs a browser on the box itself: each is in a
# container, with its own interfaces, and the tests that need no network have none at all.
def test_no_job_runs_a_browser_on_the_box_itself():
    for name in NAMES:
        text = _text(name)
        assert "playwright install" not in text and "PLAYWRIGHT_BROWSERS_PATH" not in text, name
        for job, step in _steps(_load(name)):
            run = step.get("run", "").replace("\\\n", " ")   # a command over two lines is one
            # what drives a browser: node --test of the pages' browser tests, the harness's tests and dry run
            for line in re.findall(r".*(?:setup-e2e unit|tests/asker-page/|site/test/browser\.mjs|run\.mjs --dry|playwright test).*", run):
                assert "ci-offline-browser.sh" in line or re.search(r'docker run [\s\S]*"\$PLAYWRIGHT_IMAGE"', run), (name, job, line)
            assert "--network host" not in run and "--net=host" not in run and "--net host" not in run, (name, job)


def test_the_offline_browser_has_only_its_own_loopback_and_the_jobs_tools():
    import json
    with open(os.path.join(ROOT, "scripts", "ci-offline-browser.sh"), encoding="utf-8") as f:
        text = f.read()
    run = text[text.index("exec docker run "):]
    assert "--rm --init" in run and " --network none " in run and run.rstrip().endswith('"$PLAYWRIGHT_IMAGE" "$@"')
    assert "--cgroup-parent ghr-browsers.slice --cpus 4 " in run and '--user "$(id -u):$(id -g)"' in run
    assert " -e HOME=/tmp " in run and " --tmpfs /tmp:exec,mode=1777,size=1g " in run     # no test waits for the box's disk
    assert "-e TMPDIR" not in run and ":/tmp" not in run
    assert "-e E2E_REQUIRE_BROWSER=1 " in run and "-e SUSLIK_TEST_RETRIES " in run        # no browser: a failure, not a skip
    # the tests' own Playwright (npm ci'd on the box, mounted) is the image's version, in every workflow the same image
    version = re.search(r"playwright:v([\d.]+)-", _load("test.yml")["env"]["PLAYWRIGHT_IMAGE"]).group(1)
    with open(os.path.join(ROOT, "tests", "setup-e2e", "package.json"), encoding="utf-8") as f:
        assert json.load(f)["dependencies"]["@playwright/test"] == version


# Chromium on the box dropped its waiting requests, localhost's too, whenever another job's container came or went
# (net::ERR_NETWORK_CHANGED): a page of these tests never loaded in runs 50034485586 and 50044724155.
def test_the_asker_pages_browser_tests_run_with_no_network_but_their_own():
    steps = _load("test.yml")["jobs"]["harness"]["steps"]
    runs = [s for s in steps if "tests/asker-page/" in s.get("run", "")]
    assert [s["name"] for s in runs] == ["node --test tests/asker-page"]
    assert runs[0]["run"] == (
        'ASKER_PYTHON="$RUNNER_TEMP/venv/bin/python" scripts/ci-offline-browser.sh '
        '"asker-page-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT" \\\n'
        "  node --test --test-concurrency=8 tests/asker-page/*.test.mjs\n")
    assert runs[0]["env"] == {"ASKER_SHOTS": "${{ runner.temp }}/asker-shots"} and runs[0]["timeout-minutes"] == 8


def test_the_setup_e2e_run_leaves_its_cleanup_time_and_passes_signals_to_node():
    wf = _load("setup-e2e.yml")
    job = wf["jobs"]["e2e"]
    run, cleanup = _step(wf, "Run the scenarios"), _step(wf, "Delete everything this run made")
    assert run["timeout-minutes"] + cleanup["timeout-minutes"] < job["timeout-minutes"]
    assert re.search(r'^\s*exec node bin/run\.mjs "\$\{args\[@\]\}"\s*$', run["run"], re.M)
    assert cleanup["if"] == "always()" and cleanup["run"].startswith("exec node bin/cleanup.mjs ")


# Chromium of the real run lives in the Playwright image, on Docker's bridge network: on the CI box
# Docker adds and removes host interfaces all the time, and a host Chromium failed requests with
# net::ERR_NETWORK_CHANGED (run 45667015926). The harness on the host connects to its server
# (tests/setup-e2e/lib/browser.mjs); the container is removed whatever happened, and only by name.
def test_the_setup_e2e_browser_runs_in_the_playwright_image_and_is_always_removed():
    wf, text = _load("setup-e2e.yml"), _text("setup-e2e.yml")
    assert wf["env"]["PLAYWRIGHT_IMAGE"] == _load("setup.yml")["env"]["PLAYWRIGHT_IMAGE"]
    steps = wf["jobs"]["e2e"]["steps"]
    names = [s.get("name") for s in steps]
    start, run = _step(wf, "Start Chromium in the Playwright image"), _step(wf, "Run the scenarios")
    remove = _step(wf, "Remove the browser's container")
    name = 'name="setup-e2e-browser-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"'
    assert name in start["run"] and name in remove["run"]
    # the server is the job's own npm ci'd Playwright (the client's version), published on the loopback only
    assert '-v "$PWD/node_modules:/pw/node_modules:ro"' in start["run"] and "node /pw/browser-server.mjs" in start["run"]
    # the server's path is its password: a random 0600 file mounted read-only, in no argv, env var or log
    assert "run-server" not in start["run"] and "--path" not in start["run"] and "--env-file" not in start["run"]
    assert "umask 077" in start["run"] and "randomBytes(32)" in start["run"] and 'chmod 600 "$wsfile"' in start["run"]
    assert '-v "$wsfile:/run/ws-path:ro"' in start["run"] and 'E2E_BROWSER_WS_FILE=$wsfile' in start["run"]
    assert "cat " not in start["run"] and "echo \"$(" not in start["run"]
    assert "set -x" not in start["run"] and "-e E2E_BROWSER" not in start["run"] and "ws-path" not in str(run.get("env", ""))
    assert "-p 127.0.0.1::3000" in start["run"] and "--network" not in start["run"]
    assert '--user "$(id -u):$(id -g)"' in start["run"] and '"$PLAYWRIGHT_IMAGE"' in start["run"] and "--rm" in start["run"]
    assert 'echo "E2E_BROWSER_WS=ws://127.0.0.1:$port/" >> "$GITHUB_ENV"' in start["run"]
    assert GATE_STEPS[-1] in names and names.index(GATE_STEPS[-1]) < names.index(start["name"]) == names.index(run["name"]) - 1
    # no Chromium on the host, and none the run could fall back to
    assert "playwright install" not in text and "PLAYWRIGHT_BROWSERS_PATH" not in text
    assert 'rm -f "$RUNNER_TEMP/browser-ws-path"' in remove["run"]
    assert remove["if"] == "always()" and 'scripts/ci-containers.sh remove-own "$name"' in remove["run"] and "docker system prune" not in text and "container prune" not in text
    assert names.index(remove["name"]) > names.index(run["name"])
    assert names.index(remove["name"]) < names.index("The test project afterwards (nothing but the marker key)")


def _js_ms(rel, name):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        m = re.search(rf"^export const {name} = ([0-9_]+);", f.read(), re.M)
    assert m, f"{name} not found in {rel}"
    return int(m.group(1).replace("_", ""))


# The cleanup's work is bounded (tests/setup-e2e/lib/cleanup.mjs): retries, polls and passes stop at
# CLEANUP_BUDGET_MS; on top come one request still in flight and the final listing (a request per
# kind), each at most REQUEST_TIMEOUT_MS, plus a minute for node to start and gh to drop releases.
# That must fit both steps that run it, or a pathological project times the step out half done.
def test_the_cleanup_budget_fits_the_steps_that_run_it():
    budget = _js_ms("tests/setup-e2e/lib/cleanup.mjs", "CLEANUP_BUDGET_MS")
    request = _js_ms("tests/setup-e2e/lib/hcloud.mjs", "REQUEST_TIMEOUT_MS")
    kinds = 5
    worst = budget + (1 + kinds) * request + 60_000
    for wf, name in (("setup-e2e.yml", "Delete everything this run made"), ("setup-e2e-sweep.yml", "Sweep the test project")):
        step = _step(_load(wf), name)
        assert worst <= step["timeout-minutes"] * 60_000, (wf, worst, step["timeout-minutes"])


def test_the_setup_e2e_run_has_the_pinned_gitleaks_on_path_before_it_builds_the_assets():
    wf = _load("setup-e2e.yml")
    steps = wf["jobs"]["e2e"]["steps"]
    names = [s.get("name") for s in steps]
    gl = names.index("Pinned gitleaks (the export's secret scan needs it)")
    assert gl < names.index("Run the scenarios")
    assert steps[gl]["working-directory"] == "."
    assert 'gl="$(scripts/dev gitleaks)"' in steps[gl]["run"] and 'dirname "$gl" >> "$GITHUB_PATH"' in steps[gl]["run"]
    assert "env" not in steps[gl]


GATE_STEPS = ("Cache the Lean toolchain", "Install elan (pinned, checked by sha256)", "Put elan on the path",
              "Cache wasi-sdk (wasm/build.sh checks its sha256 either way)", "lake build (every theorem is checked here)",
              "lake build GateTests", "Theorems rest on no axiom but propext, Classical.choice, Quot.sound",
              "The run-time Lean stays in its subset", "wasm/build.sh (gate.wasm and connect-src.txt)",
              "The page's connect-src is the one Lean writes")


# A page built for the run (source=ref, and every scheduled run) needs gate.wasm: setup-e2e re-checks
# and builds the gate with release-draft.yml's own steps, so the two cannot drift apart; a run of
# source=release tests the release's own page and builds nothing.
def test_the_setup_e2e_run_builds_the_gate_as_the_release_does_before_it_builds_a_page():
    wf, draft, setup = _load("setup-e2e.yml"), _load("release-draft.yml"), _load("setup.yml")
    for key in ("ELAN_VERSION", "ELAN_INIT_SHA256", "SUSLIK_WASI_SDK_CACHE"):
        assert wf["env"][key] == setup["env"][key], key
    steps = wf["jobs"]["e2e"]["steps"]
    names = [s.get("name") for s in steps]
    run_at = names.index("Run the scenarios")
    for name in GATE_STEPS:
        mine, theirs = _step(wf, name), _step(draft, name)
        assert names.index(name) < run_at, name
        assert mine["if"].startswith("inputs.source != 'release'"), name
        for key in ("uses", "with", "id"):
            assert mine.get(key) == theirs.get(key), (name, key)
        if "run" in theirs:
            assert mine["run"].strip().removeprefix("set -euo pipefail").strip() == theirs["run"].strip().removeprefix("set -euo pipefail").strip(), name
            # the job's default directory is tests/setup-e2e: every gate command says where it runs
            assert mine.get("working-directory") == theirs.get("working-directory", "."), name
    assert names.index("Pinned gitleaks (the export's secret scan needs it)") < names.index(GATE_STEPS[0])
    install = _step(wf, "Install elan (pinned, checked by sha256)")
    assert "steps.elan-cache.outputs.cache-hit != 'true'" in install["if"] and 'ELAN_HOME="$RUNNER_TEMP/elan"' in install["run"]
    # every command has its own limit, and they all fit the job's: however slow the gate's build, the
    # cleanup at the end still has its time before the job is killed
    commands = [s for s in steps if "run" in s]
    assert all(s.get("timeout-minutes") for s in commands), [s.get("name") for s in commands if not s.get("timeout-minutes")]
    assert sum(s["timeout-minutes"] for s in commands) <= wf["jobs"]["e2e"]["timeout-minutes"]


# The run's screenshots are its one upload: masked (tests/setup-e2e/lib/shots.mjs), short-lived, never a
# trace or a video. The harness takes them nowhere else.
def test_the_setup_e2e_run_uploads_only_its_masked_screenshots_for_a_week():
    wf, text = _load("setup-e2e.yml"), _text("setup-e2e.yml")
    steps = wf["jobs"]["e2e"]["steps"]
    uploads = [s for s in steps if "upload-artifact" in str(s.get("uses", ""))]
    assert len(uploads) == 1 and text.count("upload-artifact") == 1
    up = uploads[0]
    shots = _step(wf, "Run the scenarios")["env"]["E2E_SHOTS_DIR"]
    assert shots == "${{ runner.temp }}/e2e-shots"
    assert up["with"]["path"].rstrip("/") == shots and 0 < up["with"]["retention-days"] <= 7
    assert up["if"] == "always()" and steps.index(up) > steps.index(_step(wf, "Delete everything this run made"))
    # after the cleanup, whatever happened: the whole project holds nothing but the marker key
    inv = _step(wf, "The test project afterwards (nothing but the marker key)")
    assert inv["if"] == "always()" and inv["run"] == "exec node bin/inventory.mjs"
    assert steps.index(_step(wf, "Delete everything this run made")) < steps.index(inv) < steps.index(up)
    assert set(up["with"]) == {"name", "path", "if-no-files-found", "retention-days"}
    harness = os.path.join(ROOT, "tests", "setup-e2e")
    for sub in ("bin", "lib"):
        for f in os.listdir(os.path.join(harness, sub)):
            with open(os.path.join(harness, sub, f), encoding="utf-8") as fh:
                code = fh.read()
            assert not re.search(r"recordVideo|recordHar|tracing\.start|\btrace\s*:", code), f
            calls = re.findall(r"\.screenshot\(([^)]*)\)", code)
            if f == "shots.mjs":
                assert calls and all("mask:" in c and "path" not in c for c in calls), calls
            elif f == "page.mjs":
                assert calls == [""], calls          # the QR, decoded in memory, never written
            else:
                assert not calls, f


def test_the_sweep_is_the_backstop_every_2_h_without_the_enable_switch():
    wf = _load("setup-e2e-sweep.yml")
    assert wf["on"]["schedule"] == [{"cron": "17 */2 * * *"}]
    assert wf["on"]["workflow_dispatch"]["inputs"]["older_than_hours"]["default"] == "2"
    job = wf["jobs"]["sweep"]
    assert job["if"] == GUARD and "vars.E2E_ENABLED" not in _text("setup-e2e-sweep.yml")
    sweep = _step(wf, "Sweep the test project")
    assert '--older-than-hours "${OLDER_THAN_HOURS:-2}"' in sweep["run"] and "exec node bin/cleanup.mjs --sweep" in sweep["run"]
    # without the owner's setup it ends green with a notice: every later step waits for the token check
    check = _step(wf, "Is the test project configured?")
    assert check["env"] == {"E2E_HCLOUD_TOKEN": "${{ secrets.E2E_HCLOUD_TOKEN }}"} and "::notice" in check["run"]
    assert all(s.get("if") == "steps.configured.outputs.yes == 'true'" for s in job["steps"][1:])
    assert all(s.get("timeout-minutes") for s in job["steps"] if "run" in s and s is not check)


def test_the_release_draft_builds_the_assets_once_by_hand_and_publishing_uploads_nothing():
    wf, text = _load("release-draft.yml"), _text("release-draft.yml")
    assert set(wf["on"]) == {"workflow_dispatch", "workflow_call"}      # no push, no pull_request
    assert set(wf["on"]["workflow_dispatch"]["inputs"]) == set(wf["on"]["workflow_call"]["inputs"]) == {"version", "prerelease", "upstream"}
    assert wf["on"]["workflow_dispatch"]["inputs"]["upstream"]["default"] is False
    assert wf["on"]["workflow_dispatch"]["inputs"]["prerelease"]["default"] is False
    # the only artifacts: the tools and the gate, handed to the assets job of the same run for a day; the release's
    # own files never pass through one (the assets job builds them, checks them and uploads them to the draft)
    uploads = [(j, s["with"]) for j, s in _steps(wf) if "upload-artifact" in s.get("uses", "")]
    assert uploads == [("tools", {"name": "release-telegram-tools", "path": "${{ runner.temp }}/telegram-tools/",
                                  "if-no-files-found": "error", "retention-days": 1}),
                       ("gate", {"name": "release-gate", "path": "${{ runner.temp }}/gate/",
                                 "if-no-files-found": "error", "retention-days": 1})]
    job = wf["jobs"]["assets"]
    # the inputs reach the shell only through the environment
    assert job["env"]["VERSION"] == "${{ inputs.version }}" and job["env"]["PRERELEASE"] == "${{ inputs.prerelease }}"
    assert not re.search(r"\$\{\{\s*inputs\.", "\n".join(s.get("run", "") for s in job["steps"]))
    check = _step(wf, "Check the version, refuse an existing release or tag")["run"]
    assert "^[0-9][0-9A-Za-z.+_-]*$" in check                           # the regex of release-assets.sh
    assert 'grep -qxF "v$VERSION"' in check and "git/ref/tags/v$VERSION" in check and check.count("exit 1") == 7   # 2: an upstream build
    build = _step(wf, "Build setup.sh, the tarball and SHA256SUMS")["run"]
    assert 'scripts/release-assets.sh "$VERSION" dist' in [line.strip() for line in build.splitlines()]
    with open(os.path.join(ROOT, "scripts", "release-assets.sh"), encoding="utf-8") as f:
        assert "^[0-9][0-9A-Za-z.+_-]*$" in f.read()
    # the page: only when setup/build.mjs exists; a public release refuses without it, a pre-release says so
    page = _step(wf, "Build the page")["run"]
    assert "[ ! -f setup/build.mjs ]" in page and "::notice::" in page and "GITHUB_STEP_SUMMARY" in page
    assert re.search(r'if \[ "\$PRERELEASE" = true \]; then.*?exit 0.*?fi\s+echo "a public release must carry the page.*?exit 1', page, re.S)
    assert '--release "v$VERSION"' in page and '--setup-url "$setup_url"' in page
    # the public page names the public download URL; a pre-release's names setup.sh by the API asset
    # URL of the draft (the one a token can download from while the repositories are private)
    assert 'setup_url="https://github.com/jagajaga/suslik/releases/download/v$VERSION/setup.sh"' in page
    assert re.search(r'if \[ "\$PRERELEASE" = true \]; then\s+flags\+=\(--prerelease\)\s+.*?setup_url="\$\(gh release view "v\$VERSION" --json assets '
                     r'--jq \'\.assets\[\] \| select\(\.name == "setup\.sh"\) \| \.apiUrl\'\)"', page, re.S)
    assert "^https://api\\.github\\.com/repos/jagajaga/suslik/releases/assets/[0-9]+$" in page
    assert "--out dist/suslik-setup.html" in page
    assert "sha256sum suslik-setup.html >> SHA256SUMS" in page
    assert "sha256sum -c SHA256SUMS" in _step(wf, "Verify SHA256SUMS")["run"]
    assert "sha256sum -c SHA256SUMS" in _step(wf, "Verify SHA256SUMS of the tarball and setup.sh")["run"]
    # a draft first, in both modes, with only the tarball and setup.sh: nothing is public yet
    create = _step(wf, "Create the release as a draft, with the tarball and setup.sh")["run"]
    assert 'gh release create "v$VERSION" --draft --target "$GITHUB_SHA" --title "v$VERSION" --notes-file notes.md' in create
    assert '"dist/suslik-$VERSION.tar.gz" dist/setup.sh' in create and "--prerelease" not in create and "--draft=false" not in create
    upload = _step(wf, "Upload the page, the Telegram tools and SHA256SUMS to the draft")["run"]
    assert 'gh release upload "v$VERSION" "${files[@]}"' in upload and "--clobber" not in upload
    # the Telegram backup's Go tools: built once by the script CI's go job runs, given to release-assets.sh, attached
    tools = _step(wf, "Build the Telegram backup's Go tools (both architectures, reproducibly)")["run"]
    assert 'telegram-backup/tools/release-build.sh "$RUNNER_TEMP/telegram-tools"' in tools
    assert _step(wf, "The Telegram tools")["with"] == {"name": "release-telegram-tools", "path": "${{ runner.temp }}/telegram-tools"}
    assert _step(wf, "Build setup.sh, the tarball and SHA256SUMS")["env"] == {"TELEGRAM_TOOLS": "${{ runner.temp }}/telegram-tools"}
    assert '[ -d "${TELEGRAM_TOOLS:-}" ] || {' in build
    assert "files=(dist/SHA256SUMS dist/*-linux-amd64 dist/*-linux-arm64)" in upload
    with open(os.path.join(ROOT, "scripts", "dev"), encoding="utf-8") as f:
        assert 'telegram-backup/tools/release-build.sh "$out"' in f.read()
    held = _step(wf, "The draft holds exactly what SHA256SUMS lists")["run"]
    assert 'gh release download "v$VERSION" --dir "$got"' in held and "sha256sum -c SHA256SUMS" in held and "diff <(" in held
    # only a pre-release is published here; a draft is left for a person (publishing it uploads nothing)
    publish = _step(wf, "Publish the pre-release")
    assert publish["if"] == "env.PRERELEASE == 'true'"
    assert 'gh release edit "v$VERSION" --draft=false --prerelease' in publish["run"]
    # ... and an upstream build, as a pre-release that never becomes latest (promote.yml makes it stable)
    up = _step(wf, "Publish the upstream build (a pre-release, never latest)")
    assert up["if"] == "env.UPSTREAM == 'true'"
    assert 'gh release edit "v$VERSION" --draft=false --prerelease --latest=false' in up["run"]
    assert sum("--draft=false" in s.get("run", "") for s in job["steps"]) == 2
    assert "scripts/changelog.py" in _step(wf, "Notes")["run"]
    # a failed run deletes its draft, and only a draft
    drop = _step(wf, "Delete the unfinished draft")
    assert drop["if"] == "(failure() || cancelled()) && steps.draft.outputs.made == 'true'" and '--json isDraft --jq .isDraft' in drop["run"] and '= true ]' in drop["run"]
    made = _step(wf, "Create the release as a draft, with the tarball and setup.sh")
    assert made["id"] == "draft" and made["run"].index('echo "made=true" >> "$GITHUB_OUTPUT"') < made["run"].index("gh release create")
    assert 'gh release delete "v$VERSION" --yes' in drop["run"] and "--cleanup-tag" not in drop["run"]
    names = [s.get("name", s.get("uses", "")) for s in job["steps"]]
    order = ["The images' digests", "The images' inputs", "images.lock", "The Telegram tools",
             "Build setup.sh, the tarball and SHA256SUMS", "The gate", "Notes", "Verify SHA256SUMS of the tarball and setup.sh",
             "Create the release as a draft, with the tarball and setup.sh", "Build the page", "Verify SHA256SUMS",
             "Upload the page, the Telegram tools and SHA256SUMS to the draft", "The draft holds exactly what SHA256SUMS lists",
             "Publish the pre-release", "Delete the unfinished draft"]
    assert [names.index(n) for n in order] == sorted(names.index(n) for n in order)
    assert names.index("Check the version, refuse an existing release or tag") == 1 and "actions/checkout" in names[0]
    assert text.startswith("# SPDX" "-License-Identifier: AGPL-3.0-only\n")
    # the checks fail closed: strict shell, and only a 404 means "no such tag"
    assert check.startswith("set -euo pipefail") and "elif ! grep -q 'HTTP 404'" in check
    assert '[ ! -f setup/build.mjs ]' in check and '"$PRERELEASE" != true' in check
    for name in ("Pinned gitleaks (the export's secret scan needs it)", "Build setup.sh, the tarball and SHA256SUMS",
                 "Build the Telegram backup's Go tools (both architectures, reproducibly)",
                 "Build the page", "Verify SHA256SUMS", "Notes", "Verify SHA256SUMS of the tarball and setup.sh",
                 "Create the release as a draft, with the tarball and setup.sh", "Upload the page, the Telegram tools and SHA256SUMS to the draft",
                 "The draft holds exactly what SHA256SUMS lists", "Publish the pre-release", "Delete the unfinished draft"):
        assert _step(wf, name)["run"].lstrip().startswith("set -euo pipefail"), name
    assert 'gl="$(scripts/dev gitleaks)"' in _step(wf, "Pinned gitleaks (the export's secret scan needs it)")["run"]
    assert "rm -rf dist" in build and "diff <(awk" in _step(wf, "Verify SHA256SUMS")["run"]
    assert '[ "$tagged" = "$GITHUB_SHA" ]' in publish["run"]


def test_the_release_draft_builds_a_freshly_proven_gate_before_the_page():
    wf, setup = _load("release-draft.yml"), _load("setup.yml")
    for key in ("ELAN_VERSION", "ELAN_INIT_SHA256", "SUSLIK_WASI_SDK_CACHE"):
        assert wf["env"][key] == setup["env"][key], key
    gate = wf["jobs"]["gate"]
    steps = gate["steps"]

    def at(pred, what):
        hits = [i for i, s in enumerate(steps) if pred(s)]
        assert hits, what
        return hits[0]

    def runs(s, needle):
        return needle in s.get("run", "")

    order = [
        at(lambda s: s.get("id") == "gate-key", "the key"),
        at(lambda s: s.get("id") == "gate-cache", "the earlier gate"),
        at(lambda s: runs(s, "elan-init.sh") and runs(s, "sha256sum -c"), "elan install"),
        at(lambda s: s.get("run", "").strip() == "lake build", "lake build"),
        at(lambda s: runs(s, "scripts/check-axioms.sh"), "check-axioms"),
        at(lambda s: runs(s, "scripts/check-subset.sh"), "check-subset"),
        at(lambda s: s.get("run", "").strip() == "wasm/build.sh", "wasm/build.sh"),
        at(lambda s: runs(s, "lake exe gate-csp"), "connect-src"),
        at(lambda s: runs(s, "setup/gate/.lake/build/gate.wasm"), "keep the outputs"),
        at(lambda s: str(s.get("uses", "")).startswith("actions/cache/save@"), "save"),
        at(lambda s: str(s.get("uses", "")).startswith("actions/upload-artifact@"), "hand over"),
    ]
    assert order == sorted(order) and len(set(order)) == len(order)
    # every proof and build step runs unless the commit has no page, or the gate of these very sources was proven before
    for i in order[2:-1]:
        assert "hashFiles('setup/build.mjs') != ''" in steps[i]["if"], steps[i]
        assert "steps.gate-cache.outputs.cache-hit != 'true'" in steps[i]["if"], steps[i]
        if "run" in steps[i] and steps[i].get("name") not in ("Install elan (pinned, checked by sha256)",
                                                              "Keep gate.wasm and connect-src.txt (never .lake)"):
            assert steps[i]["working-directory"] == "setup/gate"
    # reused only by an upstream build, only for the same setup/gate tree (the Lean toolchain, the wasi-sdk pin and
    # the build scripts are in it) and elan; a release by hand proves the gate again
    key, restore = steps[order[0]], steps[order[1]]
    assert 'echo "key=gate-$(git rev-parse HEAD:setup/gate)-$ELAN_VERSION" >> "$GITHUB_OUTPUT"' in key["run"]
    assert restore["uses"].startswith("actions/cache/restore@") and "inputs.upstream" in restore["if"]
    assert restore["with"] == {"path": "${{ runner.temp }}/gate", "key": "${{ steps.gate-key.outputs.key }}"}
    assert steps[order[-2]]["with"] == restore["with"]
    # what is kept is the two outputs, never .lake: every proof of a new tree is re-checked
    keep = steps[order[-3]]["run"]
    assert 'cp setup/gate/.lake/build/gate.wasm setup/gate/.lake/build/connect-src.txt "$RUNNER_TEMP/gate/"' in keep
    caches = [s for s in steps if str(s.get("uses", "")).startswith("actions/cache")]
    assert any(c["with"]["key"].startswith("wasi-sdk-") and c["with"]["path"] == "${{ env.SUSLIK_WASI_SDK_CACHE }}" for c in caches)
    assert any(c["with"]["path"] == "${{ runner.temp }}/elan" for c in caches)
    assert not any(".lake" in c["with"]["path"] or ".lake" in c["with"]["key"] for c in caches)
    assert gate["timeout-minutes"] >= 60
    # the page is built in the assets job, from the gate this run handed over, for this commit
    page = _step(wf, "Build the page")
    assets = wf["jobs"]["assets"]["steps"]
    assert page in assets and '--commit "$GITHUB_SHA"' in page["run"] and '--gate-dir "$RUNNER_TEMP/gate"' in page["run"]
    got = _step(wf, "The gate")
    assert got in assets and got["with"] == {"name": "release-gate", "path": "${{ runner.temp }}/gate"}
    assert assets.index(got) < assets.index(page)


# An upstream build reuses the Telegram tools of an earlier build only when their sources are the same: the git tree
# of telegram-backup/tools (the programs and release-build.sh) and the golang image the Dockerfile pins. The reused
# files are checked against the sums written when they were built; a release by hand builds them again.
def test_the_telegram_tools_are_reused_only_from_the_same_sources():
    wf = _load("release-draft.yml")
    steps = wf["jobs"]["tools"]["steps"]
    key = next(s for s in steps if s.get("id") == "key")["run"]
    assert "$(git rev-parse HEAD:telegram-backup/tools)" in key
    assert "grep -E '^FROM --platform=.BUILDPLATFORM golang:' telegram-backup/Dockerfile" in key
    restore = next(s for s in steps if s.get("id") == "cache")
    assert restore["uses"].startswith("actions/cache/restore@") and restore["if"] == "inputs.upstream"
    assert restore["with"] == {"path": ".ci-cache/telegram-tools", "key": "${{ steps.key.outputs.key }}"}
    build = _step(wf, "Build the Telegram backup's Go tools (both architectures, reproducibly)")
    assert build["if"] == "steps.cache.outputs.cache-hit != 'true'"
    assert "sha256sum -- *-linux-* > SHA256SUMS" in build["run"]
    save = next(s for s in steps if str(s.get("uses", "")).startswith("actions/cache/save@"))
    assert save["if"] == build["if"] and save["with"] == restore["with"]
    reused = _step(wf, "The reused tools are the bytes that were built")
    assert reused["if"] == "steps.cache.outputs.cache-hit == 'true'" and "sha256sum -c SHA256SUMS" in reused["run"]
    names = [s.get("name") for s in steps]
    assert names.index(reused["name"]) < names.index("Hand the tools to the assets job")


def test_release_yml_never_touches_assets_or_the_state_of_an_existing_release():
    run = _step(_load("release.yml"), "Create the release")["run"]
    edit = next(l for l in run.splitlines() if "gh release edit" in l)
    assert "--notes-file notes.md" in edit and not re.search(r"--(prerelease|draft|latest)|\bdist\b", edit)
    assert "gh release upload" not in _text("release.yml") and "--clobber" not in _text("release.yml")


def test_the_setup_browsers_run_in_the_playwright_image_of_the_pinned_version():
    import json
    image = _load("setup.yml")["env"]["PLAYWRIGHT_IMAGE"]
    m = re.fullmatch(r"mcr\.microsoft\.com/playwright:v([\d.]+)-noble@sha256:[0-9a-f]{64}", image)
    assert m, "pin the Playwright image by version and digest: " + image
    with open(os.path.join(ROOT, "setup", "e2e", "package.json"), encoding="utf-8") as f:
        assert json.load(f)["devDependencies"]["@playwright/test"] == m.group(1)
    run = _step(_load("setup.yml"), "npx playwright test (in the Playwright image)")["run"]
    assert '--name "setup-browsers-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"' in run and "--rm" in run
    assert "prune" not in run


def test_the_setup_browsers_leave_no_root_owned_file_in_the_workspace():
    # The checkout is the runner's: in the container git must not run as root (dubious ownership),
    # and nothing may be written there as root, or the next job's checkout cannot delete it.
    # Every job heals the shared workspace before its checkout, whichever job lands on the box.
    for name, job in _load("setup.yml")["jobs"].items():
        first, second = job["steps"][0], job["steps"][1]
        assert first["name"].startswith("Give root-owned leftovers") and first.get("working-directory") == ".", name
        assert second.get("uses", "").startswith("actions/checkout@"), name
        assert 'chown -R "$(id -u):$(id -g)" /w' in first["run"] and '! -user "$(id -u)"' in first["run"], name
        assert '-v "$GITHUB_WORKSPACE:/w" "$PLAYWRIGHT_IMAGE"' in first["run"] and "--rm" in first["run"], name
        assert f'--name "setup-chown-{name}-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"' in first["run"] and "prune" not in first["run"], name
    run = _step(_load("setup.yml"), "npx playwright test (in the Playwright image)")["run"]
    assert '-e SETUP_COMMIT="$GITHUB_SHA"' in run
    with open(os.path.join(ROOT, "setup", "e2e", "playwright.config.mjs"), encoding="utf-8") as f:
        assert "process.env.SETUP_COMMIT" in f.read()
    with open(os.path.join(ROOT, "scripts", "ci-browsers.sh"), encoding="utf-8") as f:
        script = f.read()
    # root installs packages into the container only, then hands over to the runner's uid
    assert 'setpriv --reuid="$HOST_UID" --regid="$HOST_GID"' in script and "chown" not in script
    # the motion screenshots run alone, before the other browsers, whose results land apart
    # (each through run(), which judges it: tests/test_ci_quarantine.py)
    visual = script.index("\nrun visual --project=chromium-visual ")
    rest = script.index("\nrun browsers --project=chromium --project=firefox --project=webkit --output test-results/browsers")
    assert visual < rest


def test_the_first_job_of_every_run_heals_the_workspace_before_checkout():
    wf = _load("test.yml")
    assert wf["env"]["PLAYWRIGHT_IMAGE"] == _load("setup.yml")["env"]["PLAYWRIGHT_IMAGE"]
    first, second = wf["jobs"]["changes"]["steps"][:2]
    assert first["name"].startswith("Give root-owned leftovers") and first.get("working-directory") == "."
    assert second.get("uses", "").startswith("actions/checkout@")
    assert 'chown -R "$(id -u):$(id -g)" /w' in first["run"] and '! -user "$(id -u)"' in first["run"]
    assert '-v "$GITHUB_WORKSPACE:/w" "$PLAYWRIGHT_IMAGE"' in first["run"] and "--rm" in first["run"]
    assert '--name "test-chown-changes-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"' in first["run"] and "prune" not in first["run"]


def test_no_workflow_caches_into_the_shared_home():
    # The CI box's runners share one $HOME. A cache restored into it overwrites files that another
    # job is using at that moment: a running lean crashed with exit 139, and Chromium failed to
    # start. Caches go into the job's own ${{ runner.temp }} (or the workspace).
    bad = []
    for name in sorted(n for n in os.listdir(WF) if n.endswith(".yml")):
        for job in (_load(name).get("jobs") or {}).values():
            for step in job.get("steps") or []:
                if str(step.get("uses", "")).startswith(("actions/cache@", "actions/cache/restore@")):
                    for path in str(step["with"]["path"]).split("\n"):
                        path = path.strip()
                        if path.startswith(("~", "$HOME", "${{ env.HOME")):
                            bad.append(f"{name}: {path}")
    assert not bad, bad


def test_no_workflow_publishes_to_github_pages():
    # The setup page is served from https://jagajaga.me/suslik/setup (the release's own suslik-setup.html,
    # checked against its SHA256SUMS there). GitHub Pages of this repository would sit under the user
    # site's custom domain, which points at that same server: never a working URL.
    for name in NAMES:
        text = _text(name)
        assert "deploy-pages" not in text and "upload-pages-artifact" not in text and "github-pages" not in text, name


def test_setup_sh_is_built_for_the_official_page_origin_unless_the_repository_says_otherwise():
    job = _load("release-draft.yml")["jobs"]["assets"]
    assert job["env"]["SETUP_PAGE_URL"] == "${{ vars.SETUP_PAGE_URL || 'https://jagajaga.me/suslik/setup' }}"


# scripts/ci-containers.sh remove-own retries until REMOVE_DEADLINE (default 180 s) and then says what is left; each
# docker call is cut off after 30 s (+5 s to kill it) and never starts past the deadline. A step that ends sooner is
# killed mid-retry and reports nothing: on 2026-12-05 "Stop the scratch Memgraph" had 3 minutes for a 180 s deadline,
# `docker rm -f` hung on a loaded box, and main went red with every test passed and no word about the container.
def test_every_step_that_removes_its_containers_outlasts_the_helper_s_deadline():
    found = 0
    for wf in NAMES:
        for _job, step in _steps(_load(wf)):
            if "ci-containers.sh remove-own" not in str(step.get("run", "")):
                continue
            found += 1
            deadline = int((step.get("env") or {}).get("REMOVE_DEADLINE", 180))
            assert step.get("timeout-minutes"), (wf, step.get("name"))
            assert step["timeout-minutes"] * 60 >= deadline + 30 + 5 + 25, (wf, step.get("name"), step["timeout-minutes"], deadline)
    assert found >= 5


# The repository's Actions cache holds 10 GB. A pull request that saves its own copy of a cache main has lost (an
# 800 MB Lean toolchain, a 370 MB wasi-sdk, a 300 MB Chromium) pushed it to 12 GB on 7 Dec: GitHub then evicted
# caches and every run saved them again, minutes per job. In what pull requests run, a cache is restored
# everywhere and saved by main only (actions/cache/restore, then actions/cache/save off pull requests). The one
# exception: the mark that a unit shard passed, a commit's name (300 bytes), which only the same pull request reads.
def test_pull_requests_restore_caches_and_only_main_saves_them():
    for wf in ("test.yml", "setup.yml", "install.yml", "suslik.yml", "federation.yml"):
        assert "uses: actions/cache@" not in _text(wf), wf
        for _job, step in _steps(_load(wf)):
            if str(step.get("uses", "")).startswith("actions/cache/save@"):
                if (wf, step["with"]["path"]) == ("test.yml", ".ci-marks/unit-passed"):
                    continue
                # the mark of a passed gate, by the tree it tested: a push of that tree runs nothing again
                if (wf, step["with"]["path"]) == ("test.yml", "${{ runner.temp }}/gate-passed"):
                    assert step["with"]["key"] == "gate-passed-${{ steps.tree.outputs.tree }}"
                    continue
                assert "github.event_name != 'pull_request'" in step.get("if", ""), (wf, step.get("name"))

# A merged or closed pull request's CI stops at once: cancel-closed.yml joins test.yml's group for that pull request
# with cancel-in-progress, and its own job never runs (so it waits for no runner).
def test_a_closed_pull_request_cancels_its_runs():
    wf, test = _load("cancel-closed.yml"), _load("test.yml")
    assert (wf.get("on") or wf.get(True))["pull_request"]["types"] == ["closed"]
    # test.yml's group for a pull request is test-refs/pull/N/merge; github.ref names the base branch on a merged pull
    # request's `closed` event, so the group is spelled with the number (a group of github.ref cancelled main's runs)
    # (the nightly run has a group of its own, or main's pushes would queue behind it)
    assert test["concurrency"]["group"] == GROUP
    assert wf["concurrency"] == {"group": "test-refs/pull/${{ github.event.pull_request.number }}/merge", "cancel-in-progress": True}
    # and the full tier's group (GROUP's "-full"), by a run of its own: a workflow is in one group
    full = _load("cancel-closed-full.yml")
    assert (full.get("on") or full.get(True)) == (wf.get("on") or wf.get(True)) and full["jobs"] == wf["jobs"]
    assert full["concurrency"] == {"group": "test-refs/pull/${{ github.event.pull_request.number }}/merge-full",
                                   "cancel-in-progress": True}
    for job in wf["jobs"].values():
        assert job["if"].endswith("&& github.event_name != 'pull_request'")


# A sparse checkout stays in the runner's workspace, which every workflow of this repository on that runner shares:
# the next job's checkout then lacked every file but the sparse ones (janitor.yml, suslik-linux-10, 7 Dec).
def test_no_workflow_checks_out_sparsely():
    for wf in NAMES:
        assert "sparse-checkout" not in _text(wf), wf


def test_a_pull_requests_full_browsers_run_never_stands_aside():
    """A pull request's own full run that stood aside for other pull requests waited behind each of them and
    ran out of time (#98), and so did a merge of main into experimental: only the nightly full run stands aside, and
    the step has a time limit."""
    step = next(s for job, s in _steps(_load("setup.yml"))
                if job == "browsers" and "outranked" in s.get("run", ""))
    assert re.search(r'if \[ "\$GITHUB_EVENT_NAME" = schedule \] && \[ "\$RANK" -ge 6 \]', step["run"])
    assert step["env"]["CI_SLOT_PR"] == "${{ github.event.pull_request.number }}"
    assert 0 < int(step["timeout-minutes"]) <= 150


# federation.yml (docs/CIRCLES.md §16.5): every job runs a scripts/dev command, capped, with what it starts named by
# its run and removed by that name however the job ended; the Rust toolchain is the one federation/Dockerfile pins.
def test_federation_runs_its_three_parts_through_scripts_dev_capped_and_cleans_up_by_name():
    wf = _load("federation.yml")
    assert set(wf["on"]) == {"workflow_call", "workflow_dispatch"}
    assert wf["env"]["FEDERATION_CPUS"] == "4" and wf["env"]["FEDERATION_MEMORY"] == "8g"
    jobs = wf["jobs"]
    assert set(jobs) == {"rust", "kat", "e2e"}
    for job, part in (("rust", "rust"), ("kat", "kat"), ("e2e", "e2e")):
        run = next(s for s in jobs[job]["steps"] if s.get("run") == f"scripts/dev federation {part}")
        assert run["timeout-minutes"] < jobs[job]["timeout-minutes"], job
        last = jobs[job]["steps"].index(run)
        removal = [s for s in jobs[job]["steps"][last + 1:] if s.get("if") == "always()" and "ci-containers.sh remove-own" in s["run"]]
        assert removal, job
    assert 'remove-own "federation-rust-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"' in str(jobs["rust"]["steps"])
    assert 'remove-own "federation-kat-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"' in str(jobs["kat"]["steps"])
    cleanup = _step(wf, "Remove the two Susliks' containers, networks and image")["run"]
    with open(os.path.join(ROOT, "tests", "federation-e2e", "compose.yml"), encoding="utf-8") as f:
        compose = yaml.safe_load(f)
    # every container and network the compose file names is removed by that name
    for svc, spec in compose["services"].items():
        assert spec["container_name"] == f"fede2e-{svc}-${{E2E_RUN:?}}", svc
        assert f" {svc} " in f" {cleanup.split('for s in ', 1)[1].split(';', 1)[0]} ", svc
    for net, spec in compose["networks"].items():
        assert spec["name"] == f"fede2e-{net}-${{E2E_RUN:?}}" and spec["labels"] == {"suslik.ci": "${E2E_LABEL:?}"}, net
        assert f" {net} " in f" {cleanup.split('for n in ', 1)[1].split(';', 1)[0]} ", net
    assert all(spec["labels"] == {"suslik.ci": "${E2E_LABEL:?}"} for spec in compose["services"].values())
    for image in ("suslik-federation", "suslik-frontdesk"):
        assert f'scripts/ci-images.sh remove "{image}:ci-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"' in cleanup
    with open(os.path.join(ROOT, "scripts", "dev"), encoding="utf-8") as f:
        dev = f.read()
    assert '--name "federation-rust-${GITHUB_RUN_ID:-dev}-${GITHUB_RUN_ATTEMPT:-$$}"' in dev
    assert "AS build$/\\1/p' federation/Dockerfile" in dev
    with open(os.path.join(ROOT, "tests", "federation_kat.sh"), encoding="utf-8") as f:
        kat = f.read()
    assert '--name "$name"' in kat and 'name="federation-kat-${GITHUB_RUN_ID:-dev}-${GITHUB_RUN_ATTEMPT:-$$}"' in kat


def test_the_two_susliks_run_on_images_a_registry_has(monkeypatch):
    """The e2e pulls Caddy and Python. A service the stack builds itself has a name only that machine knows
    (public-edge, since it carries the rate limiter): the test starts from the same stock Caddy, by digest."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    path = os.path.join(ROOT, "tests", "federation-e2e", "run.py")
    spec = importlib.util.spec_from_file_location("federation_e2e_run", path)
    run = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run)
    caddy, py = run.pinned_images()
    assert re.fullmatch(r"caddy:[0-9.]+@sha256:[0-9a-f]{64}", caddy) and re.fullmatch(r"python:3\.12[^@]*@sha256:[0-9a-f]{64}", py)
    with open(os.path.join(ROOT, "stack", "public-edge", "Dockerfile"), encoding="utf-8") as f:
        assert [line.split()[1] for line in f if line.startswith("FROM ")][-1] == caddy
    for ref in ("mybot/public-edge:latest", "caddy:2", "", None, caddy[:-1]):
        with pytest.raises(SystemExit, match="not an image pinned by digest"):
            run.pinned(ref, "a test")


# Artifact names are one namespace per run, and a run of test.yml holds every workflow it calls (setup.yml uploads its
# own `gate`; release-draft.yml, called by the upstream job, once uploaded one of the same name and would have failed).
def test_no_two_jobs_of_one_run_upload_an_artifact_of_the_same_name():
    def tree(name):
        out = [name]
        for job in _load(name)["jobs"].values():
            uses = job.get("uses", "")
            if uses.startswith("./.github/workflows/"):
                out += tree(os.path.basename(uses))
        return out

    for top in NAMES:
        names = []
        for wf in tree(top):
            for _job, step in _steps(_load(wf)):
                if "actions/upload-artifact@" in step.get("uses", ""):
                    # a name with an expression counts by its fixed prefix (digest-<image>, scan-<image>)
                    names.append(re.sub(r"\$\{\{.*", "*", step["with"]["name"]))
        assert len(names) == len(set(names)), (top, sorted(n for n in names if names.count(n) > 1))
        stars = [n[:-1] for n in names if n.endswith("*")]
        # digest-reused sits beside digest-<image> (images.yml): no image may be called `reused`
        assert not [n for n in names if any(n != p + "*" and n.startswith(p) for p in stars)
                    and n != "digest-reused"], (top, names)
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import pins
    assert "reused" not in {i["name"] for i in pins.build_matrix(ROOT)}


# `make go` (12 minutes) ran on every change to CI's own files, and passed 20 minutes on a busy box for a pull request
# that changed no Go (#128). It runs once per set of inputs: main keeps a mark per key, any run finds it and skips; the
# key covers everything `make go` reads, and the nightly run always runs it.
# `make go` on pull requests and main is quick: verify, vet, tests and one amd64 build in the same container. The full
# proof (both architectures, built twice offline from a cold cache: 8 minutes quiet, past the go job's 20 on a busy box,
# 14 Dec) runs nightly and for a release only, and the nightly one keeps its tools where the release's tools job finds
# them for the same sources. It must not quietly leave the nightly run, nor come back to pull requests.
# GitHub fires this repository's schedules hours late or not at all (none on 14 Dec 2026), so no release may rest on the
# nightly proof having run. A release publishes the Go tools only from its own tools job, and that job either runs the
# full proof (release-build.sh: both architectures, built twice, the same bytes or it fails) or reuses tools kept under
# a key of exactly the proof's inputs, and they are kept only by a step after the proof passed in the same job.
def test_a_release_publishes_only_go_tools_proven_for_their_inputs():
    wf = _load("release-draft.yml")
    jobs = wf["jobs"]
    assets = jobs["assets"]
    assert "tools" in assets["needs"] and "needs.tools.result == 'success'" in assets["if"]
    steps = jobs["tools"]["steps"]
    key = next(st for st in steps if st.get("id") == "key")["run"]
    # the key is what release-build.sh reads: the tools' tree (their sources and the script) and the golang image
    assert "$(git rev-parse HEAD:telegram-backup/tools)" in key and "^FROM --platform=.BUILDPLATFORM golang:" in key
    with open(os.path.join(ROOT, "telegram-backup", "tools", "release-build.sh"), encoding="utf-8") as f:
        rb = f.read()
    assert "set -euo pipefail" in rb and '"$HERE/../Dockerfile"' in rb
    assert 'cmp /tmp/1.sum /tmp/2.sum || { echo "release-build.sh: two builds gave different bytes" >&2; exit 1; }' in rb
    restore = next(st for st in steps if st.get("id") == "cache")
    build = next(st for st in steps if "release-build.sh" in st.get("run", ""))
    assert build["if"] == "steps.cache.outputs.cache-hit != 'true'" and "continue-on-error" not in build
    reused = next(st for st in steps if st.get("if") == "steps.cache.outputs.cache-hit == 'true'" and "run" in st)
    assert "sha256sum -c SHA256SUMS" in reused["run"]
    hand = next(st for st in steps if str(st.get("uses", "")).startswith("actions/upload-artifact@"))
    assert hand["with"]["name"] == "release-telegram-tools" and "if" not in hand
    # the artifact holds only what the build step wrote or the checked reuse copied: nothing else writes there
    writers = [st.get("name") for st in steps if "telegram-tools" in st.get("run", "") and "$RUNNER_TEMP" in st.get("run", "")]
    assert set(writers) == {build["name"], reused["name"]}, writers
    # every keeper of these tools, in any workflow, saves them after release-build.sh passed in its job, under the key
    # this release restores
    keepers = []
    for name in sorted(os.listdir(WF)):
        if not name.endswith(".yml"):
            continue
        for job, spec in _load(name)["jobs"].items():
            st = spec.get("steps", [])
            for i, s in enumerate(st):
                if str(s.get("uses", "")).startswith("actions/cache/save@") and s["with"]["path"] == restore["with"]["path"]:
                    keepers.append((name, job))
                    before = [b for b in st[:i] if "release-build.sh" in b.get("run", "")]
                    assert before and "always()" not in str(s.get("if", "")) and "continue-on-error" not in s, (name, job)
                    assert all("continue-on-error" not in b for b in before), (name, job)
                    assert s["with"]["key"] == restore["with"]["key"], (name, job)
                    keyrun = next(b for b in st if b.get("id") == "key")["run"]
                    assert keyrun == key, (name, job)
    assert sorted(keepers) == [("release-draft.yml", "tools"), ("test.yml", "go-proof")], keepers


def test_the_full_go_proof_runs_nightly_and_for_a_release_and_not_on_pull_requests():
    with open(os.path.join(ROOT, "scripts", "dev"), encoding="utf-8") as f:
        dev = f.read()
    go = re.search(r"^cmd_go\(\) \{$\n(.*?)^\}$", dev, re.S | re.M).group(1)
    assert "release-build.sh" not in go and "arm64" not in go and "GOARCH=amd64 go build -o /dev/null ." in go
    assert go.count("docker run") == 1                      # the build reuses what vet and the tests compiled
    proof = re.search(r"^cmd_go_proof\(\) \{$\n(.*?)^\}$", dev, re.S | re.M).group(1)
    assert 'telegram-backup/tools/release-build.sh "$out"' in proof and "go-proof) cmd_go_proof ;;" in dev
    with open(os.path.join(ROOT, "telegram-backup", "tools", "release-build.sh"), encoding="utf-8") as f:
        rb = f.read()
    assert "for run in 1 2; do" in rb and "for arch in amd64 arm64; do" in rb and "GOPROXY=off" in rb
    assert "cmp /tmp/1.sum /tmp/2.sum" in rb
    # who runs the full proof: the nightly job and the release's tools job, nothing else
    proof_run = re.compile(r"release-build\.sh|\bmake go-proof\b|scripts/dev go-proof")
    runs = {(n, j) for n in sorted(os.listdir(WF)) if n.endswith(".yml")
            for j, spec in _load(n)["jobs"].items() if any(proof_run.search(st.get("run", "")) for st in spec.get("steps", []))}
    assert runs == {("test.yml", "go-proof"), ("release-draft.yml", "tools")}, runs
    jobs = _load("test.yml")["jobs"]
    nightly = jobs["go-proof"]
    assert nightly["if"] == GUARD + " && (github.event_name == 'schedule' || (github.event_name == 'workflow_dispatch' && inputs.base == ''))"
    assert nightly["timeout-minutes"] >= 30 and "go-proof" in jobs["verdict"]["needs"]
    assert "\n  schedule:\n" in _text("test.yml")
    steps = nightly["steps"]
    build = next(st for st in steps if "release-build.sh" in st.get("run", ""))
    assert "if" not in build                                 # every night, whatever is kept already
    assert "sha256sum -- *-linux-* > SHA256SUMS" in build["run"]
    # kept under the very key and path the release's tools job restores
    tools = _load("release-draft.yml")["jobs"]["tools"]["steps"]
    assert next(st for st in steps if st.get("id") == "key")["run"] == next(st for st in tools if st.get("id") == "key")["run"]
    restore = next(st for st in tools if st.get("id") == "cache")
    save = next(st for st in steps if str(st.get("uses", "")).startswith("actions/cache/save@"))
    assert save["with"] == restore["with"] and steps.index(build) < steps.index(save)
    kept = next(st for st in steps if st.get("id") == "kept")
    assert kept["with"] == {**restore["with"], "lookup-only": True} and save["if"] == "github.event_name != 'pull_request' && steps.kept.outputs.cache-hit != 'true'"
    # a cache's version is a hash of its path as written: under runner.temp (a path of each runner's own) it was
    # found only on the runner that kept it, so what one job keeps for another lives in the workspace
    for st in steps + tools + jobs["go"]["steps"]:
        if str(st.get("uses", "")).startswith(("actions/cache@", "actions/cache/restore@", "actions/cache/save@")):
            assert "runner.temp" not in st["with"]["path"] and not st["with"]["path"].startswith("/"), st


def test_the_go_check_runs_once_for_the_same_inputs():
    steps = _load("test.yml")["jobs"]["go"]["steps"]
    key = next(s for s in steps if s.get("id") == "key")["run"]
    for read in ("git rev-parse HEAD:telegram-backup/tools", "sed -n '/^cmd_go() {$/,/^}$/p' scripts/dev",
                 "grep -E '^GO_IMAGE=' scripts/dev", "grep -E '^go:' Makefile",
                 "grep -E '^FROM --platform=.BUILDPLATFORM golang:' telegram-backup/Dockerfile"):
        assert read in key, read
    checked = next(s for s in steps if s.get("id") == "checked")
    assert checked["uses"].startswith("actions/cache/restore@") and checked["if"] == "github.event_name != 'schedule'"
    assert checked["with"] == {"path": ".ci-marks/go-checked", "key": "${{ steps.key.outputs.key }}", "lookup-only": True}
    run = next(s for s in steps if s.get("run") == "make go")
    assert run["if"] == "steps.checked.outputs.cache-hit != 'true'"
    save = next(s for s in steps if str(s.get("uses", "")).startswith("actions/cache/save@"))
    assert save["with"] == {"path": ".ci-marks/go-checked", "key": "${{ steps.key.outputs.key }}"}
    assert save["if"].startswith("github.event_name != 'pull_request' && github.ref == 'refs/heads/main'")
    assert steps.index(run) < steps.index(save)          # only after `make go` passed in this job
    # the function the key reads is the whole of cmd_go: it begins and ends where the sed range says
    with open(os.path.join(ROOT, "scripts", "dev"), encoding="utf-8") as f:
        dev = f.read()
    body = re.search(r"^cmd_go\(\) \{$\n(.*?)^\}$", dev, re.S | re.M)
    assert body and "go vet" in body.group(1) and "\n}\n" not in body.group(1)
    with open(os.path.join(ROOT, "telegram-backup", "tools", "release-build.sh"), encoding="utf-8") as f:
        assert "$HERE/../Dockerfile" in f.read()          # the golang image it builds with: in the key above


def _pins(rel) -> dict:
    """{normalised name: version} of a hashed lock file."""
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return {re.sub(r"[-_.]+", "-", m.group(1)).lower(): m.group(2)
                for m in re.finditer(r"^([A-Za-z0-9_.-]+)==([^ \\\n]+)", f.read(), re.M)}


def _shared_pin_conflicts(locks) -> list:
    """The packages two of `locks` pin at different versions: pip refuses to install them in one call."""
    pins = {rel: _pins(rel) for rel in locks}
    out = []
    for i, a in enumerate(locks):
        for b in locks[i + 1:]:
            out += [f"{n}: {a} {pins[a][n]}, {b} {pins[b][n]}" for n in sorted(pins[a].keys() & pins[b].keys())
                    if pins[a][n] != pins[b][n]]
    return out


def _locks_installed_together(text) -> set:
    """The lock files each `pip install` of a workflow's text installs in one call, when it is more than one: its
    `-r`/`--requirement` arguments, also on the lines a trailing backslash continues it onto."""
    out = set()
    for line in re.sub(r"\\\n\s*", " ", text).splitlines():
        if "pip install" in line:
            locks = re.findall(r"(?:^|\s)(?:-r|--requirement)(?:\s+|=)(\S+)", line.split("pip install", 1)[1])
            if len(locks) > 1:
                out.add(tuple(locks))
    return out


def test_the_locks_installed_together_agree_on_every_shared_package():
    """A job that installs several locks in one pip call (`-r a -r b`) fails when two pin a package differently
    (a dev lock that pulled a newer idna than the scheduler's did)."""
    together = set()
    for name in sorted(os.listdir(os.path.join(ROOT, ".github", "workflows"))):
        together |= _locks_installed_together(_text(name))
    assert ("requirements-dev.txt", "stack/scheduler/requirements.txt") in together
    for locks in sorted(together):
        assert _shared_pin_conflicts(list(locks)) == [], locks


def test_a_pip_install_is_read_across_its_continuation_lines():
    text = ("      - run: |\n          pip install --require-hashes \\\n            -r requirements-dev.txt \\\n"
            "            --requirement=stack/scheduler/requirements.txt\n          pip install -r one.txt\n")
    assert _locks_installed_together(text) == {("requirements-dev.txt", "stack/scheduler/requirements.txt")}


def test_a_shared_package_pinned_twice_is_found(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("idna==3.20 \\\n    --hash=sha256:00\nruff==0.1\n")
    (tmp_path / "b.txt").write_text("IDNA==3.22 \\\n    --hash=sha256:11\nruff==0.1\n")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", str(tmp_path))
    assert _shared_pin_conflicts(["a.txt", "b.txt"]) == ["idna: a.txt 3.20, b.txt 3.22"]


# The box's heavy builds (the go tools, the install test, every image build) take one of its three `build` slots
# (scripts/ci-slot.sh), held to the end of the build and given back however the job ends: on 14 Dec, from two pull
# requests and main at once, the go tools' build alone kept 55 threads runnable and the install test's nested daemon 22,
# beside image builds of 20, on the box's 20 cores (a load of 100 to 170). Main's and a release's builds go first (rank
# 3), then pull requests' (5), the nightly ones last (7). A job's limit covers an hour of waiting on top of its work.
BUILD_SLOT_JOBS = {("test.yml", "go"), ("test.yml", "image"), ("install.yml", "e2e"), ("images.yml", "build")}
BUILD_RANK = "${{ github.event_name == 'pull_request' && '5' || github.event_name == 'schedule' && '7' || '3' }}"


def test_the_heavy_builds_share_the_boxs_build_slots_main_first():
    seen = set()
    for name in NAMES:
        for job, spec in _load(name)["jobs"].items():
            steps = spec.get("steps", [])
            takes = [i for i, s in enumerate(steps) if "ci-slot.sh take build " in s.get("run", "")]
            if not takes:
                continue
            seen.add((name, job))
            assert len(takes) == 1, (name, job)
            take = steps[takes[0]]
            m = re.fullmatch(r'scripts/ci-slot\.sh take build 3 3600 (\d+) "\$RANK" >> "\$GITHUB_ENV"', take["run"])
            assert m and take["env"]["RANK"] == BUILD_RANK, (name, job)
            assert 60 < take["timeout-minutes"] <= 65
            # the job's limit is the hour of waiting plus the hold (the work's own limit), and no step outlasts the hold
            assert spec["timeout-minutes"] * 60 == 3600 + int(m.group(1)), (name, job)
            assert all(s.get("timeout-minutes", 0) * 60 <= int(m.group(1)) for s in steps[takes[0] + 1:]), (name, job)
            gives = [s for s in steps[takes[0] + 1:]
                     if s.get("if") == "always()" and s.get("run") == 'scripts/ci-slot.sh give "${CI_SLOT_PID:-}"']
            assert len(gives) == 1, (name, job)
            if "CI_SLOT_PR" in take["env"]:
                assert take["env"]["CI_SLOT_PR"] == "${{ github.event.pull_request.number }}"
                assert spec["permissions"].get("pull-requests") == "read", (name, job)
    assert seen == BUILD_SLOT_JOBS
    # install.yml is called by test.yml: the caller grants what its slot needs
    assert _load("test.yml")["jobs"]["install"]["permissions"]["pull-requests"] == "read"


# The setup page's e2e harness draws four scenarios at once in Chromium on software GL. On the runner itself it had the
# CPU weight of one runner (100) beside the browsers' and the emulators' slices (2000 each): at a load of 100 every
# screenshot ran out of its 30 s and main went red (14 Dec, run 49233335359). Its Chromium runs in the Playwright image
# now, in the browsers' slice with 4 CPUs of its own, and in no Chromium of the runner's.
def test_the_page_jobs_harness_runs_in_the_browsers_slice():
    import json
    wf = _load("setup.yml")
    steps = wf["jobs"]["page"]["steps"]
    run = _step(wf, "The e2e harness drives a pre-release and a release build of this page")
    assert "--cgroup-parent ghr-browsers.slice --cpus 4" in run["run"] and '"$PLAYWRIGHT_IMAGE" sh -ec' in run["run"]
    assert '--name "setup-harness-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"' in run["run"] and "--rm" in run["run"]
    assert '--user "$(id -u):$(id -g)"' in run["run"] and run["run"].count("node tests/setup-e2e/bin/run.mjs --dry ") == 2
    assert not any("playwright install" in s.get("run", "") or "ms-playwright" in str(s) for s in steps)
    names = [s.get("name") for s in steps]
    assert names.index("Wait for one of the box's browsers slots") < names.index(run["name"])
    # the harness's own Playwright (npm ci'd on the host, mounted) is the image's version
    version = re.search(r"playwright:v([\d.]+)-", wf["env"]["PLAYWRIGHT_IMAGE"]).group(1)
    with open(os.path.join(ROOT, "tests", "setup-e2e", "package.json"), encoding="utf-8") as f:
        assert json.load(f)["dependencies"]["@playwright/test"] == version


# Two tiers (owner, 14 Dec 2026; the gate, 18 Dec 2026): every push, to a pull request or to main and experimental,
# runs the gate (the fast tier, "CI verdict", the check a merge needs: what changed, lint, the guards, gitleaks, every
# unit test but the mutant files, on the quick runners); ready_for_review, the label full-ci, the nightly and a manual
# run the full tier ("full verdict"). A push takes full-ci off again.
def test_every_push_runs_the_gate_and_a_merge_waits_for_its_verdict():
    wf = _load("test.yml")
    assert wf["on"]["pull_request"]["types"] == ["opened", "synchronize", "reopened", "ready_for_review"]
    jobs = wf["jobs"]
    tier = next(s for s in jobs["changes"]["steps"] if s.get("id") == "tier")
    assert jobs["changes"]["outputs"]["tier"] == "${{ steps.tier.outputs.tier }}"
    plan = next(s for s in jobs["changes"]["steps"] if s.get("id") == "plan")
    assert plan["env"]["TIER"] == "${{ steps.tier.outputs.tier }}" and '--tier "$TIER"' in plan["run"]
    assert plan["env"]["FAST_SINCE"] == "${{ github.event.action == 'synchronize' && github.event.before || '' }}"
    assert '--fast-since "$FAST_SINCE" --pr-head "$PR_HEAD"' in plan["run"]

    # labels: the event's; now: the pull request's when the step asks (None: the API fails); added: when full-ci was
    # last put on; the push at 12:00:00
    def tier_of(event, action="", labels=(), now=(), added="", base="", nightly=""):
        if (STUB / "calls").exists():
            (STUB / "calls").unlink()
        env = {**os.environ, "GITHUB_EVENT_NAME": event, "ACTION": action, "PR": "1",
               "HAS_FULL": "true" if "full-ci" in labels else "false", "PUSHED_AT": "2026-12-14T12:00:00Z",
               "STUB_LABELS": " ".join(now or ()), "STUB_FAIL": "1" if now is None else "", "STUB_ADDED": added,
               "HEAD_REF": "topic", "HEAD_SHA": "new", "DISPATCH_BASE": base, "NIGHTLY": nightly,
               "GITHUB_OUTPUT": os.devnull, "GITHUB_STEP_SUMMARY": os.devnull, "GITHUB_REPOSITORY": "o/r",
               "PATH": f"{STUB}:{os.environ['PATH']}"}
        out = subprocess.run(["bash", "-c", tier["run"]], env=env, capture_output=True, text=True, check=True).stdout
        calls = (STUB / "calls").read_text().splitlines() if (STUB / "calls").exists() else []
        return out.strip().splitlines()[-1], "removed" if "api -X DELETE repos/o/r/issues/1/labels/full-ci" in calls else "kept"

    fast, full = ("tier=fast", "kept"), ("tier=full", "kept")
    assert tier_of("pull_request", "opened") == fast
    assert tier_of("pull_request", "synchronize") == fast
    # a push takes off a label put on for the head before it...
    assert tier_of("pull_request", "synchronize", ["full-ci"], ["full-ci"], "2026-12-14T11:40:00Z") == ("tier=fast", "removed")
    assert tier_of("pull_request", "synchronize", ["full-ci"], None) == ("tier=fast", "removed")    # the API failed
    # ...even one put on a minute before it (its run was for the head before, and is cancelled): every head's gate runs
    assert tier_of("pull_request", "synchronize", ["full-ci"], ["full-ci"], "2026-12-14T11:59:10Z") == ("tier=fast", "removed")
    # put on after the push: its own run (the "-full" group) takes the full tier for this head; this one stays fast
    assert tier_of("pull_request", "synchronize", [], ["full-ci"], "2026-12-14T12:00:04Z") == fast
    assert tier_of("pull_request", "synchronize", ["full-ci"], ["full-ci"], "2026-12-14T12:00:04Z") == fast
    assert tier_of("pull_request", "synchronize", [], ["full-ci"], "") == ("tier=fast", "removed")  # no record of it
    assert tier_of("pull_request", "synchronize", ["full-ci"], []) == fast         # taken off since: nothing to do
    assert tier_of("pull_request", "reopened") == fast
    # with the label on, opened or reopened still run the gate: a head with no gate run could never merge
    assert tier_of("pull_request", "reopened", ["full-ci"]) == fast
    assert tier_of("pull_request", "opened", ["full-ci"]) == fast
    assert tier_of("pull_request", "ready_for_review") == fast      # no automatic full run on a pull request
    assert tier_of("pull_request", "labeled", ["full-ci"]) == full
    assert tier_of("push") == fast                                  # main and experimental: the gate; the rest nightly
    for event in ("schedule", "workflow_dispatch"):
        assert tier_of(event) == full, event
    assert tier_of("workflow_dispatch", nightly="false") == full                   # a manual run
    assert tier_of("workflow_dispatch", base="", nightly="true") == full           # experimental's nightly run
    assert tier_of("workflow_dispatch", base="abc", nightly="true") == full        # a nightly run is never the gate
    # a run planned like a pull request, started for a commit a workflow's token pushed (dependabot-licences.yml, the
    # nightly revert): that pull request's gate, whose "CI verdict" its merge needs
    assert tier_of("workflow_dispatch", base="abc", nightly="false") == fast
    assert tier_of("workflow_dispatch", base="abc") == fast
    assert tier["env"]["DISPATCH_BASE"] == "${{ inputs.base }}" and tier["env"]["NIGHTLY"] == "${{ inputs.nightly }}"
    # a push cancels the runs of the heads before it, in both tiers' groups, and nothing else
    tier_of("pull_request", "synchronize")
    calls = (STUB / "calls").read_text().splitlines()
    assert [c for c in calls if c.startswith("run cancel")] == ["run cancel -R o/r 11", "run cancel -R o/r 12", "run cancel -R o/r 14"]
    assert any(c.startswith("run list -R o/r --event pull_request --branch topic ") for c in calls)
    tier_of("pull_request", "opened")
    assert not (STUB / "calls").exists() or not [c for c in (STUB / "calls").read_text().splitlines() if c.startswith("run ")]
    # one verdict job named for its tier: no job of a fast run, skipped or not, is named "CI verdict" (a skipped required
    # check counts as passed); nor of a run started by another label
    assert jobs["verdict"]["name"] == VERDICT_NAME
    names = [str(j.get("name", n)) for n, j in jobs.items() if n != "verdict"]
    assert not any("CI verdict" in n for n in names)
    # every job that runs without the plan is skipped for a label other than full-ci
    for name, job in jobs.items():
        if "needs" not in job and name not in ("go-proof", "pins-moved", "nightly-experimental"):   # those: schedule only
            assert job["if"].endswith(FULL_CI), name


STUB = pathlib.Path(tempfile.mkdtemp())
# gh for the tier step: the labels now (STUB_LABELS, or a failure with STUB_FAIL), the label's last "labeled" event
# (STUB_ADDED); every call logged
(STUB / "gh").write_text(f'''#!/bin/sh
echo "$*" >> {STUB}/calls
case "$*" in
  *"-X DELETE"*) ;;
  *"/labels --jq"*) [ -z "$STUB_FAIL" ] || exit 1; for l in $STUB_LABELS; do echo "$l"; done ;;
  *"/events"*) [ -z "$STUB_ADDED" ] || echo "$STUB_ADDED" ;;
  "run list"*) printf '%s\n' "11 old in_progress" "12 old queued" "13 old completed" "14 old in_progress" "15 new in_progress" ;;
esac
''')
(STUB / "gh").chmod(0o755)


# Skip what already passed: a unit shard that a push run of main or experimental passed for exactly this tree, Python,
# shard and test list is not run again (a mark in actions/cache, written only by a push run after a pass).
def test_a_unit_shard_that_passed_for_this_tree_is_not_run_again():
    unit = _load("test.yml")["jobs"]["unit"]
    steps = unit["steps"]
    names = [s.get("name", s.get("uses", "")) for s in steps]
    key = steps[names.index("What this shard checks")]
    assert "git rev-parse 'HEAD^{tree}'" in key["run"]
    # the tree, Python, shard, test list and the plan's weights (scripts/ci-weights.py passed_key: the weights deal
    # the shard its files, tests/test_ci_weights.py)
    assert key["env"] == {"PYTHON_VERSION": "${{ matrix.python }}", "SHARD": "${{ matrix.shard }}",
                          "PYTESTS": "${{ needs.changes.outputs.pytests }}", "WEIGHTS": "${{ needs.changes.outputs.weights }}"}
    assert 'scripts/ci-weights.py passed-key "$(git rev-parse \'HEAD^{tree}\')" "$PYTHON_VERSION" "$SHARD" "$PYTESTS" "$WEIGHTS"' in key["run"]
    look = steps[names.index("Passed before for exactly this")]
    # never on a nightly run, scheduled or dispatched: each times every file (the measured weights)
    assert look["with"]["lookup-only"] is True and look["if"] == "github.event_name != 'schedule' && !inputs.nightly"
    first = names.index("Passed before for exactly this")
    for step in steps[first + 1:]:
        cond = str(step.get("if", ""))
        if step.get("name") in ("Say that it passed before",):
            assert cond == "steps.passed.outputs.cache-hit == 'true'"
        elif step.get("name") == "Keep the mark":
            assert cond == "steps.mark.outcome == 'success'"
        elif step.get("name") == "Remember that it passed":
            assert cond.startswith("success() && steps.passed.outputs.cache-hit != 'true' && ")
        elif cond != "always()":                                     # the cleanups: no-ops when nothing started
            assert cond.startswith("steps.passed.outputs.cache-hit != 'true'"), step.get("name")
    mark = steps[names.index("Remember that it passed")]
    # only a shard whose tests just passed leaves a mark: no always(), no tests whose failure the job outlives
    # (a shard that passed on a retry leaves none either: the fast tier, which has no retry, would pass on it)
    # nor a gate's mutant shard that ran only the mutants its change reaches (tests/mutant_scope.py)
    assert mark["if"] == ("success() && steps.passed.outputs.cache-hit != 'true' && "
                          "steps.tests.outputs.flaky != 'true' && "
                          "!(startsWith(matrix.shard, 'm') && needs.changes.outputs.scope != '') && (github.event_name == 'push' || "
                          "github.event_name == 'pull_request' && needs.changes.outputs.pytests == '')")
    tests = steps[names.index("make test")]
    assert tests["env"]["SUSLIK_MUTANT_SCOPE"] == "${{ startsWith(matrix.shard, 'm') && needs.changes.outputs.scope || '' }}"
    assert tests["id"] == "tests"                                    # the mark's condition reads its output
    # a gate shard runs its files in parallel processes (scripts/ci-unit-parallel.py), every other one `make test`
    assert "continue-on-error" not in tests and "continue-on-error" not in unit
    assert tests["run"] == 'if [[ "$PYTEST_SHARD" == g* ]]; then python scripts/ci-unit-parallel.py; else make test; fi'
    assert names.index("make test") < names.index("Remember that it passed")
    assert steps[names.index("Keep the mark")]["with"]["key"] == "${{ steps.passed-key.outputs.key }}"


# Quarantine (tests/quarantine.yml, scripts/ci-quarantine.py): a failed test runs once more in the full tier only, so a
# fast verdict never passes on a second try, and every suite that retries is told so (test.yml's own steps, and setup.yml
# and suslik.yml through their input; the browsers' container through its environment).
def test_a_failed_test_runs_again_in_the_full_tier_only():
    full_only = "${{ needs.changes.outputs.tier == 'full' && '1' || '0' }}"
    jobs = _load("test.yml")["jobs"]
    told = {(j, s.get("name")) for j, job in jobs.items() for s in job.get("steps", [])
            if "SUSLIK_TEST_RETRIES" in (s.get("env") or {})}
    assert told == {("unit", "make test"), ("harness", "scripts/dev setup-e2e unit"),
                    ("site", "The landing page's tests and build")}
    for j, name in told:
        step = next(s for s in jobs[j]["steps"] if s.get("name") == name)
        assert step["env"]["SUSLIK_TEST_RETRIES"] == full_only, (j, name)
    assert jobs["setup"]["with"]["retries"] == full_only and jobs["suslik"]["with"]["retries"] == full_only
    for name, steps in (("setup.yml", ["node --test setup/test/*.test.mjs", "npx playwright test (in the Playwright image)"]),
                        ("suslik.yml", ["scripts/dev suslik gateway"])):
        wf = _load(name)
        assert wf["on"]["workflow_call"]["inputs"]["retries"] == {"type": "string", "default": "0"}, name
        found = {s["name"]: s for job in wf["jobs"].values() for s in job.get("steps", []) if s.get("name") in steps}
        assert set(found) == set(steps), name
        for s in found.values():
            assert s["env"]["SUSLIK_TEST_RETRIES"] == "${{ inputs.retries || '0' }}", (name, s["name"])
    browsers = next(s for job in _load("setup.yml")["jobs"].values() for s in job.get("steps", [])
                    if s.get("name") == "npx playwright test (in the Playwright image)")["run"]
    assert '-e SUSLIK_TEST_RETRIES="${SUSLIK_TEST_RETRIES:-0}"' in browsers and "-e GITHUB_STEP_SUMMARY=" in browsers
    page = next(s for job in _load("setup.yml")["jobs"].values() for s in job.get("steps", [])
                if s.get("name") == "node --test setup/test/*.test.mjs")["run"]
    assert page.startswith("python3 scripts/ci-quarantine.py node ") and "node --test" not in page.split('"')[2]


# A push that needs the whole suite runs it in the fast tier, and full-ci on the same head in the full tier: from 14 to
# 17 Dec 11 of 31 such heads ran their eight shards twice (332 of 1222 runner-minutes), two at the same time. The full
# tier waits for the fast run's on a quick runner (scripts/ci-shards-once.py, tests/test_ci_shards_once.py), holding none
# of the pool's, and whatever that says, each shard is judged by its own job.
def test_a_full_tier_waits_for_the_same_heads_shards_and_then_judges_each_itself():
    jobs = _load("test.yml")["jobs"]
    once, unit = jobs["shards-once"], jobs["unit"]
    assert once["needs"] == "changes" and once["if"] == (
        GUARD + " && github.event_name == 'pull_request' && needs.changes.outputs.tier == 'full'"
        " && needs.changes.outputs.shards != '[]' && needs.changes.outputs.pytests == ''")
    assert once["permissions"] == {"contents": "read", "actions": "read"}
    assert once["steps"][0]["with"]["fetch-depth"] == 2              # HEAD^1: the base this merge was made on
    spec = importlib.util.spec_from_file_location("ci_shards_once", os.path.join(ROOT, "scripts", "ci-shards-once.py"))
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    assert script.LIMIT + 300 <= once["timeout-minutes"] * 60        # it stops waiting itself
    # its names for shards are the unit job's, and its test list and weights are the ones the shards' marks are named by
    name = unit["name"].replace("${{ matrix.python }}", "3.12").replace("${{ matrix.shard }}", "1/8")
    assert script.SHARD_JOB.match(name).groups() == ("3.12", "1/8")
    key = _step(_load("test.yml"), "What this shard checks")["env"]
    assert {k: once["steps"][1]["env"][k] for k in ("PYTESTS", "WEIGHTS")} == {k: key[k] for k in ("PYTESTS", "WEIGHTS")}
    # every shard of the plan keeps its job: the list only chooses the runner, and a skipped or failed shards-once skips none
    assert unit["needs"] == ["changes", "shards-once"]
    assert unit["if"] == GUARD + " && !cancelled() && needs.changes.result == 'success' && needs.changes.outputs.shards != '[]'"
    assert unit["strategy"]["matrix"]["shard"] == "${{ fromJSON(needs.changes.outputs.shards) }}"
    assert not any("shards-once" in str(s) for s in unit["steps"])


# A red nightly run (owner, 18 Dec 2026): an alarm, a revert, and a hold on the branch until it is green
# (scripts/ci-nightly.py; tests/test_ci_nightly.py tests the script itself).
def test_a_red_nightly_run_raises_the_alarm_and_the_gate_holds_its_branch():
    jobs = _load("test.yml")["jobs"]
    alarm = jobs["nightly-alarm"]
    assert alarm["needs"] == "verdict"
    # every nightly run, red, cancelled or green, of either branch; never a pull request's or a push's
    assert alarm["if"] == GUARD + " && always() && (github.event_name == 'schedule' || inputs.nightly)"
    step = alarm["steps"][-1]
    assert step["env"]["VERDICT"] == "${{ needs.verdict.result }}" and step["env"]["BRANCH"] == "${{ github.ref_name }}"
    assert 'if [ "$VERDICT" = success ]; then' in step["run"]
    assert 'ci-nightly.py green --branch "$BRANCH"' in step["run"]
    assert 'ci-nightly.py red --branch "$BRANCH" --run "$GITHUB_RUN_ID" --sha "$GITHUB_SHA"' in step["run"]
    assert alarm["steps"][0]["with"] == {"persist-credentials": False, "fetch-depth": 0}
    # the hold: the gate's verdict of a pull request (or of a run planned like one) fails while its base is red
    verdict = jobs["verdict"]
    assert verdict["permissions"] == {"contents": "read", "issues": "read", "pull-requests": "read"}
    hold = next(s for s in verdict["steps"] if "ci-nightly.py hold" in s.get("run", ""))
    when = "needs.changes.outputs.tier == 'fast' && (github.event_name == 'pull_request' || inputs.base != '')"
    assert hold["if"] == when and verdict["steps"][1]["if"] == when and verdict["steps"][1]["uses"].startswith("actions/checkout@")
    assert hold["run"] == 'python3 scripts/ci-nightly.py hold --pr "$PR" --head "$HEAD"'
    assert hold["env"]["PR"] == "${{ github.event.pull_request.number }}" and hold["env"]["HEAD"] == "${{ github.ref_name }}"
    assert verdict["steps"].index(hold) > 0                     # after "every job that ran passed"


# A push of a tree a pull request's gate passed (the merge commit that gate tested) runs nothing again: the gate's
# verdict leaves the mark gate-passed-TREE, the push's plan looks it up by name (owner, 18 Dec 2026).
def test_a_push_of_a_tree_the_gate_passed_runs_nothing_again():
    jobs = _load("test.yml")["jobs"]
    steps = jobs["changes"]["steps"]
    tested = next(s for s in steps if s.get("id") == "tested")
    plan = next(s for s in steps if s.get("id") == "plan")
    assert tested["if"] == "github.event_name == 'push'" and steps.index(tested) < steps.index(plan)
    assert "tree=$(git rev-parse 'HEAD^{tree}')" in tested["run"]
    assert 'actions/caches?key=gate-passed-$tree' in tested["run"] and 'grep -qx "gate-passed-$tree"' in tested["run"]
    assert plan["env"]["ALREADY_PASSED"] == "${{ steps.tested.outputs.tested == 'true' }}"
    assert 'again=(); if [ "$ALREADY_PASSED" = true ]; then again=(--tested); fi' in plan["run"] and ' "${again[@]}" ' in plan["run"]
    assert jobs["changes"]["outputs"]["tested"] == "${{ steps.tested.outputs.tested == 'true' }}"
    verdict = jobs["verdict"]["steps"]
    tree = next(s for s in verdict if s.get("id") == "tree")
    save = next(s for s in verdict if str(s.get("uses", "")).startswith("actions/cache/save@"))
    hold = next(s for s in verdict if "ci-nightly.py hold" in s.get("run", ""))
    when = "needs.changes.outputs.tier == 'fast' && (github.event_name == 'pull_request' || inputs.base != '')"
    assert tree["if"] == save["if"] == when and verdict.index(hold) < verdict.index(tree) < verdict.index(save)
    assert "git rev-parse 'HEAD^{tree}'" in tree["run"]


def test_labels_cannot_supersede_the_required_check_suite():
    gate = _load("test.yml")["on"]
    assert "labeled" not in gate["pull_request"]["types"]
    assert "workflow_call" in gate
    labels = _load("full-ci.yml")
    assert labels["on"] == {"pull_request": {"types": ["labeled"]}}
    job = labels["jobs"]["full"]
    assert job["uses"] == "./.github/workflows/test.yml"
    for name in (labels["name"], _load("test.yml")["name"]):
        assert f'.workflowName == "{name}"' in _text("test.yml")
    assert job["if"] == ("github.repository_owner == 'jagajaga' && "
                         "github.event.pull_request.head.repo.full_name == github.repository && "
                         "github.event.label.name == 'full-ci'")
    assert set(job) == {"if", "permissions", "uses"}
    assert set(labels["jobs"]) == {"full"}
    jobs = _load("test.yml")["jobs"]
    assert job["permissions"] == {scope: "write" for spec in jobs.values()
                                  for scope, level in spec.get("permissions", {}).items() if level == "write"}
    for job_id in ("nightly-experimental", "nightly-alarm", "upstream"):
        assert "github.event_name == 'schedule'" in jobs[job_id]["if"]
    assert "inputs.nightly" not in jobs["upstream"]["if"]

def test_only_manual_main_promotions_publish_the_selected_release_before_latest():
    workflow = _load("promote.yml")
    assert set(workflow["on"]) == {"workflow_dispatch"}
    job = workflow["jobs"]["promote"]
    assert job["if"] == GUARD + " && github.repository == 'jagajaga/suslik' && github.ref == 'refs/heads/main'"
    commands = "\n".join(step.get("run", "") for step in job["steps"])
    checks = [
        '[ "$pre" = true ] || { echo "$TAG is already a full release" >&2; exit 1; }',
        'gh release download "$TAG" -p images.lock -p SHA256SUMS -D "$RUNNER_TEMP/lock"',
        'echo "TAG=$TAG" >> "$GITHUB_ENV"',
        'latest="$(gh api "repos/$GH_REPO/releases/latest" --jq .tag_name)"',
        'python3 scripts/promote_images.py "$TAG" "$latest" "$RUNNER_TEMP/lock"',
        'gh release edit "$TAG" --prerelease=false --latest',
    ]
    positions = [commands.index(check) for check in checks]
    assert positions == sorted(positions)
