# SPDX-License-Identifier: AGPL-3.0-only
"""What a pull request's CI runs (scripts/ci-changes.py) and the shards of the unit tests
(tests/conftest.py): nothing a change can break is skipped, and every test runs in one shard."""
import ast
import contextlib
import fnmatch
import glob
import io
import json
import importlib.util
import os
import re
import subprocess
import sys

import conftest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("ci_changes", os.path.join(ROOT, "scripts", "ci-changes.py"))
cc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cc)

IMAGES = [{"name": "graph-tools", "context": "graph-tools", "args": {}},
          {"name": "openclaw", "context": "stack/gateway", "args": {"OPENCLAW_BASE": "x:1@sha256:a"}},
          {"name": "backup", "context": "stack/backup", "args": {}}]


def plan(*changed, base=None):
    return cc.plan(list(changed), IMAGES, IMAGES if base is None else base)


def ran(p):
    return {k for k in ("gateway", "meetings", "compose", "go", "setup", "install") if p[k]} | {i["name"] for i in p["images"]}


def test_not_a_pull_request_runs_everything():
    p = cc.plan(None, IMAGES)
    assert p["pythons"] == ["3.11", "3.12"] and ran(p) == {"gateway", "meetings", "compose", "go", "setup", "install"}


def test_a_docs_only_change_runs_the_suite_once_and_nothing_heavy():
    p = plan("docs/INSTALL.md", "README.md", "graph-tools/CONTEXT_ENGINE.md")
    assert p["pythons"] == ["3.12"] and ran(p) == set() and not p["site"]
    # one job, of the test files that read those docs
    assert p["shards"] == ["1/1"] and 0 < len(p["pytests"].split()) <= cc.DOCS_TESTS_MAX


def test_a_docs_change_runs_the_tests_that_name_the_doc_and_those_that_walk_the_tree(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "scripts").mkdir()
    for name, body in {"test_names_it.py": 'open("docs/GUIDE.md")\n',
                       "test_by_helper.py": "import readme_helper\n",
                       "test_walks.py": 'subprocess.run(["git", "ls-files"])\n',
                       "test_globs.py": 'ROOT.glob("*.md")\n',
                       "test_by_script.py": 'run("scripts/docs_check.py")\n',
                       "test_comment_only.py": "# docs/GUIDE.md says so\nx = 1\n",
                       "test_unrelated.py": "x = 1\n",
                       "readme_helper.py": 'GUIDE = "GUIDE.md"\n'}.items():
        (tmp_path / "tests" / name).write_text(body)
    (tmp_path / "scripts" / "docs_check.py").write_text('open("docs/GUIDE.md")\n')
    assert cc.docs_tests(["docs/GUIDE.md"], str(tmp_path)) == [
        "tests/test_by_helper.py", "tests/test_by_script.py", "tests/test_globs.py", "tests/test_names_it.py",
        "tests/test_walks.py"]


def test_the_docs_tests_are_real_test_files_and_a_doc_named_in_one_selects_it():
    picked = cc.docs_tests(["docs/NO_VOCABULARIES.md"])
    assert all(os.path.isfile(os.path.join(ROOT, f)) and re.fullmatch(r"tests/test_\w+\.py", f) for f in picked)
    assert "tests/test_check_vocabularies.py" in picked


def test_a_landing_page_change_runs_the_site_job_and_no_unit_shard():
    p = plan("site/index.html", "site/style.css", "site/img/x.webp")
    assert p["site"] and p["shards"] == [] and p["pytests"] == "" and ran(p) == set()
    # with docs: only the docs' tests
    p = plan("site/index.html", "docs/INSTALL.md")
    assert p["site"] and p["shards"] == ["1/1"] and p["pytests"] and ran(p) == set()
    # with anything else: the whole suite
    assert plan("site/index.html", "scripts/check_vocabularies.py")["shards"] == cc.SHARD_SPECS
    assert not plan("suslik/src/server.js")["site"] and plan(".github/workflows/test.yml")["site"]
    assert cc.plan(None, IMAGES)["site"] is True


def test_no_python_test_reads_the_landing_page():
    # what makes a site/-only pull request safe to run no unit shard: tests/test_*.py and the helpers of tests/ never
    # name site/ (its own tests are site/test/, run by the site job)
    site = re.compile(r"""(?<![\w.-])site/(?!test/)|["']site["']\s*[,)/]""")
    for path in sorted(glob.glob(os.path.join(ROOT, "tests", "*.py"))):
        if os.path.basename(path) in ("test_ci_changes.py", "test_ci_tools.py", "test_workflows.py", "test_ci_containers.py"):
            continue                                  # they name site/ as a path to plan or a job, not a file they read
        code = cc._code(path)
        assert not site.search(code), f"{os.path.relpath(path, ROOT)} reads site/: drop site/ from scripts/ci-changes.py LIGHT_AREAS"


def test_a_gateway_change_runs_the_gateway_suite_only():
    p = plan("suslik/src/server.js")
    assert p["pythons"] == ["3.12"] and ran(p) == {"gateway"}
    assert ran(plan("suslik/meetings/server/app.py")) == {"meetings"}


def gateway_plan(*changed):
    images = [*IMAGES, {"name": "suslik-gateway", "context": "./suslik", "args": {}}]
    return cc.plan(list(changed), images, images)


def test_the_gateway_s_tests_run_without_building_its_image():
    p = gateway_plan("suslik/test/deploy.test.js")
    assert ran(p) == {"gateway"} and p["images"] == []
    # anything else in its folder still builds it, also together with a test
    for f in ("suslik/src/server.js", "suslik/Dockerfile", "suslik/.dockerignore", "suslik/package.json",
              "suslik/testing.js", "suslik/src/test/x.js"):
        for changed in ([f], ["suslik/test/deploy.test.js", f]):
            assert {"gateway", "suslik-gateway", "install"} <= ran(gateway_plan(*changed)), changed
    # another image built from the tests' own folder still counts them
    other = [{"name": "other", "context": "./suslik/test", "args": {}}]
    assert cc.plan(["suslik/test/x.js"], other, other)["images"] == other


def test_a_moved_or_deleted_file_counts_at_its_old_path(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    git("init", "-q")
    for f in ("src/moved.js", "src/deleted.js", "test/old.js"):
        (tmp_path / "suslik" / f).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "suslik" / f).write_text(f"// {f}\n" * 20)
    git("add", ".")
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")
    monkeypatch.setattr(cc, "ROOT", str(tmp_path))

    def changed(*steps):
        git("reset", "-q", "--hard", base)
        for step in steps:
            git(*step)
        git("commit", "-q", "-m", "change")
        return cc.changed_files(base, "HEAD")

    moved = changed(("mv", "suslik/src/moved.js", "suslik/test/moved.js"))
    assert sorted(moved) == ["suslik/src/moved.js", "suslik/test/moved.js"]
    deleted = changed(("rm", "-q", "suslik/src/deleted.js"))
    assert deleted == ["suslik/src/deleted.js"]
    for files in (moved, deleted):
        assert {"suslik-gateway", "install"} <= ran(gateway_plan(*files)), files
    out = changed(("mv", "suslik/test/old.js", "suslik/src/new.js"))
    assert sorted(out) == ["suslik/src/new.js", "suslik/test/old.js"]
    assert {"suslik-gateway", "install"} <= ran(gateway_plan(*out))
    for step in (("rm", "-q", "suslik/test/old.js"), ("mv", "suslik/test/old.js", "suslik/test/new.js")):
        assert ran(gateway_plan(*changed(step))) == {"gateway"}, step


def test_a_pull_request_behind_its_base_is_planned_from_the_base_as_it_is_now(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    def commit(path, msg):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(msg)
        git("add", ".")
        git("commit", "-q", "-m", msg)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    old = commit("README.md", "old base")                   # the event's base.sha: where the branch was based
    git("checkout", "-q", "-b", "change")
    pr = commit("docs/GUIDE.md", "the change")
    git("checkout", "-q", "main")
    now = commit("stack/backup/Dockerfile", "main since")   # main moved on: an image's context changed
    git("merge", "-q", "--no-ff", "-m", "Merge the change into main", pr)   # GitHub's refs/pull/N/merge
    monkeypatch.setattr(cc, "ROOT", str(tmp_path))
    assert cc.current_base(old, "HEAD") == now
    assert cc.changed_files(cc.current_base(old, "HEAD"), "HEAD") == ["docs/GUIDE.md"]
    assert cc.changed_files(old, "HEAD") == ["docs/GUIDE.md", "stack/backup/Dockerfile"]   # what the stale base saw
    assert cc.current_base(old, pr) == old                  # not a merge: kept
    assert cc.current_base(pr, "HEAD") == pr                # a base the merge's first parent does not contain: kept
    # main() plans a pull request from it, and only a pull request
    seen = []
    monkeypatch.setattr(cc, "_pins", lambda: type("P", (), {"build_matrix": staticmethod(lambda root: [])}))
    monkeypatch.setattr(cc, "_base_images", lambda pins, base: seen.append(base) or [])
    for event, want in (("pull_request", now), ("workflow_dispatch", old)):
        seen.clear()
        assert cc.main(["--event", event, "--base", old]) == 0
        assert seen == [want], event


def test_a_moved_file_s_old_path_only_adds_jobs():
    paths = ["suslik/test/a.js", "suslik/src/a.js", "suslik/meetings/a.py", "docs/a.md", "graph-tools/a.py", "setup/a.ts",
             "stack/compose.yml", "telegram-backup/tools/a.go", "tests/setup-e2e/a.mjs", "Makefile", "scripts/pins.py", "a.py"]
    for new in paths:
        for old in paths:
            one, both = gateway_plan(new), gateway_plan(new, old)
            assert ran(one) <= ran(both) and set(one["pythons"]) <= set(both["pythons"]), (old, new)
            assert both["harness"] or not one["harness"], (old, new)
            assert _unit_cover(one) <= _unit_cover(both), (old, new)
            if one["pytests"] and both["pytests"]:
                assert set(one["pytests"].split()) <= set(both["pytests"].split()), (old, new)


def _unit_cover(p):
    """How much of the unit suite a plan runs: none, the docs' tests, every shard."""
    return 2 if p["shards"] == cc.SHARD_SPECS and not p["pytests"] else 1 if p["shards"] else 0


def text(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


def takes_in_tests(dockerfile, ignore):
    """Why the gateway's image may hold suslik/test/, or ""."""
    rules = [r.strip() for r in ignore.splitlines() if r.strip() and not r.startswith("#")]
    if "test" not in rules or any(r.startswith("!") for r in rules):
        return "ignore"
    for line in dockerfile.splitlines():
        words = line.split()
        if not words or words[0].startswith("#"):
            continue
        if line.rstrip().endswith("\\") and words[0].upper() in ("COPY", "ADD") or "type=bind" in line or "<<" in line:
            return line
        if words[0].upper() in ("COPY", "ADD"):
            for source in [w for w in words[1:] if not w.startswith("--")][:-1]:
                name = os.path.normpath(source)
                if not re.fullmatch(r"[\w./-]+", source) or name in (".", "/") or name.startswith("..") \
                        or name.lstrip("/").split("/")[0] == "test":
                    return line
    return ""


def test_the_gateway_s_image_does_not_take_in_its_tests():
    dockerfile, ignore = text("suslik/Dockerfile"), text("suslik/.dockerignore")
    assert takes_in_tests(dockerfile, ignore) == ""
    # an ignore file of the Dockerfile's own would replace .dockerignore; another build context could hold the tests
    assert not os.path.exists(os.path.join(ROOT, "suslik", "Dockerfile.dockerignore"))
    services = yaml.safe_load(text("stack/compose.yml"))["services"]
    build = services["suslik-gateway"]["build"]
    assert build["context"] == "./suslik" and set(build) <= {"context", "labels"}     # no other Dockerfile or context
    for line in ("COPY test ./test", "COPY . .", "COPY ./test/x.js ./", "COPY t* ./", "ADD ../ /x", "COPY src \\",
                 'COPY ["test", "./"]', "copy test ./test", "RUN --mount=type=bind,target=/x true", "COPY <<EOF /x"):
        assert takes_in_tests(dockerfile + line + "\n", ignore) == line, line
    for other in (ignore.replace("test\n", ""), ignore + "!test\n", ignore + "!test/x.js\n"):
        assert takes_in_tests(dockerfile, other) == "ignore", other


def test_the_gateway_s_suite_runs_when_the_plan_says_so():
    job = yaml.safe_load(text(".github/workflows/test.yml"))["jobs"]["suslik"]
    assert job["uses"] == "./.github/workflows/suslik.yml" and job["with"]["gateway"] == "${{ needs.changes.outputs.gateway == 'true' }}"
    assert job["with"]["quick"] == "${{ needs.changes.outputs.tier == 'fast' }}"       # the gate's: on the quick runners


def test_a_pull_request_runs_the_newest_python_and_main_runs_both():
    assert plan("graph-tools/engine.py")["pythons"] == ["3.12"]
    assert plan("tests/test_pins.py")["pythons"] == ["3.12"]
    for f in sorted(cc.PYTHON_FILES):
        assert plan(f)["pythons"] == ["3.11", "3.12"], f
    assert cc.plan(None, IMAGES)["pythons"] == ["3.11", "3.12"]


def test_an_image_context_change_builds_that_image_and_runs_the_install():
    p = plan("graph-tools/engine.py")
    assert [i["name"] for i in p["images"]] == ["graph-tools"] and p["install"]


def test_the_edge_s_configurations_and_its_live_test_rebuild_and_test_the_edge_image():
    """test.yml's image job runs tests/test_public_edge_live.py on the public-edge image it has just built: a change
    to the configurations it tests, or to the test, builds that image even though neither is in its context."""
    images = IMAGES + [{"name": "public-edge", "context": "stack/public-edge", "args": {}}]
    for f in cc.IMAGE_ALSO["public-edge"]:
        p = cc.plan([f], images, images)
        assert [i["name"] for i in p["images"]] == ["public-edge"] and p["install"], f
    assert os.path.exists(os.path.join(ROOT, "tests", "test_public_edge_live.py"))
    # the asker host's block that job validates: what renders it and the page that shows it, even a docs-only change
    assert {"scripts/experimental.py", "docs/modules/circles.md"} <= set(cc.IMAGE_ALSO["public-edge"])
    # what the live test renders the edge's Caddyfile with, the compose file it takes the stock Caddy from, and the
    # overlay that runs the edge as desk-edge
    for f in ("scripts/stack-init.py", "stack/compose.yml", "stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml"):
        assert os.path.exists(os.path.join(ROOT, f)), f
        assert "public-edge" in [i["name"] for i in cc.plan([f], images, images)["images"]], f
    docs_only = cc.plan(["docs/modules/circles.md"], images, images)
    assert [i["name"] for i in docs_only["images"]] == ["public-edge"], docs_only
    job = yaml.safe_load(open(os.path.join(ROOT, ".github", "workflows", "test.yml"), encoding="utf-8"))["jobs"]["image"]
    live = [s for s in job["steps"] if "test_public_edge_live.py" in s.get("run", "")]
    assert len(live) == 1 and live[0]["if"] == "matrix.image.name == 'public-edge'"
    assert live[0]["env"]["EDGE_IMAGE"] == "scan/${{ matrix.image.name }}:ci-${{ github.run_id }}-${{ github.run_attempt }}"


def test_the_front_desk_s_isolation_runs_live_when_what_it_is_built_from_changes():
    """test.yml's isolation job runs tests/test_circles_isolation_live.py on the CI server: for a change to compose's
    networks and services, the overlay's desk-edge, the edge, the front desk, stack-init or the test, and on main."""
    for f in ("stack/compose.yml", "stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml", "scripts/stack-init.py",
              "frontdesk/gate.py", "frontdesk/Dockerfile", "stack/public-edge/Dockerfile",
              "stack/public/asker-edge.Caddyfile", "tests/test_circles_isolation_live.py", "scripts/ci-slot.sh",
              "frontdesk/requirements.txt", "tests/frontdesk_core_kit.py", ".github/workflows/test.yml", "scripts/ci-changes.py"):
        assert plan(f)["isolation"], f
    for f in ("frontdesk/COMPOSE-NOTES.md", "selfadmin/execute.py", "graph-tools/engine.py", "docs/INSTALL.md"):
        assert not plan(f)["isolation"], f
    assert cc.plan(None, IMAGES)["isolation"]
    wf = yaml.safe_load(open(os.path.join(ROOT, ".github", "workflows", "test.yml"), encoding="utf-8"))
    job = wf["jobs"]["isolation"]
    assert wf["jobs"]["changes"]["outputs"]["isolation"] == "${{ steps.plan.outputs.isolation }}"
    assert job["if"].endswith(" && needs.changes.outputs.isolation == 'true'") and "isolation" in wf["jobs"]["verdict"]["needs"]
    steps = {s.get("name"): s for s in job["steps"]}
    live = steps["The front desk's isolation, live"]
    assert live["run"] == "python -m pytest -p no:cacheprovider -m docker tests/test_circles_isolation_live.py"
    run = "${{ github.run_id }}-${{ github.run_attempt }}"
    assert live["env"] == {"CIRCLES_LIVE": "1", "CIRCLES_LIVE_PROJECT": f"circles-iso-{run}",
                           "CIRCLES_LIVE_EDGE_IMAGE": f"circles-iso/public-edge:ci-{run}",
                           "CIRCLES_LIVE_FRONT_IMAGE": f"circles-iso/frontdesk:ci-{run}",
                           # the slot the browsers run in: what caps our containers beside the other runners'
                           "CIRCLES_LIVE_CGROUP_PARENT": "ghr-browsers.slice"}
    # one at a time on the box (fixed addresses), the slot given back and the image removed however the job ends
    names = [s.get("name") for s in job["steps"]]
    take = steps["Wait for the box's isolation slot"]
    assert take["run"].startswith("scripts/ci-slot.sh take circles-isolation 1 ") and take["run"].endswith(' >> "$GITHUB_ENV"')
    assert names.index("Wait for the box's isolation slot") < names.index("The front desk's isolation, live")
    give, rm = steps["Give the isolation slot back"], steps["Remove this run's images"]
    assert give["if"] == rm["if"] == "always()" and give["run"] == 'scripts/ci-slot.sh give "${CI_SLOT_PID:-}"'
    assert rm["run"] == 'scripts/ci-images.sh remove "circles-iso/public-edge:ci-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT" ' \
                        '"circles-iso/frontdesk:ci-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"'
    # the test itself caps, labels and places every container, and names the project and image as told
    src = open(os.path.join(ROOT, "tests", "test_circles_isolation_live.py"), encoding="utf-8").read()
    for needle in ('os.environ.get("CIRCLES_LIVE_PROJECT")', 'os.environ.get("CIRCLES_LIVE_EDGE_IMAGE")',
                   'cap["cgroup_parent"] = CGROUP_PARENT', '"suslik.ci": os.environ["GITHUB_RUN_ID"]',
                   '"labels": {"suslik.test": "circles-isolation", **CI_LABEL}', '"image": EDGE_IMAGE',
                   '"labels": {**CI_LABEL}}', 'sh("docker", "image", "rm", EDGE_IMAGE',
                   'os.environ.get("CIRCLES_LIVE_FRONT_IMAGE")', 'sh("docker", "image", "rm", FRONT_IMAGE',
                   '"docker", "build", "-q", *labels', '"docker", "run", "--rm", *labels'):
        assert needle in src, needle


def test_a_changed_build_arg_in_compose_rebuilds_that_image_only():
    base = [dict(i) for i in IMAGES]
    base[1] = dict(base[1], args={"OPENCLAW_BASE": "x:0@sha256:b"})
    p = plan("stack/compose.yml", base=base)
    assert [i["name"] for i in p["images"]] == ["openclaw"]
    assert p["compose"] and p["install"]


def test_the_scan_gate_or_images_workflow_rebuilds_every_image():
    for f in ("scripts/ci-scan-gate.py", ".github/workflows/images.yml", "scripts/ci-image-scan.sh", "scripts/pins.py"):
        assert {i["name"] for i in plan(f)["images"]} == {"graph-tools", "openclaw", "backup"}, f


def test_the_install_surface_runs_the_install():
    for f in ("install", "scripts/installer.py", "scripts/stack-init.py", "scripts/e2e-install-test.sh",
              "config/instance.example.env", "tests/e2e/mock_services.py", ".github/workflows/install.yml",
              "scripts/ci-buildkit.sh"):
        assert plan(f)["install"], f
    assert not plan("selfadmin/execute.py")["install"]


def test_ci_plumbing_runs_every_cheap_job():
    for f in (".github/workflows/test.yml", ".github/workflows/setup.yml", "scripts/ci-changes.py", "scripts/dev",
              "scripts/ci-tmpfs.sh"):
        assert {"gateway", "meetings", "compose", "go"} <= ran(plan(f)), f
    # but the page's browsers only for its own plumbing: the run's longest job, one CI change is no reason for it
    assert "setup" in ran(plan(".github/workflows/setup.yml"))
    for f in (".github/workflows/test.yml", "scripts/ci-changes.py", "scripts/dev", "scripts/ci-tmpfs.sh"):
        assert "setup" not in ran(plan(f)), f


def test_setup_change_runs_setup_only():
    p = plan("setup/src/cloud.js")
    assert p["setup"] is True and p["gateway"] is False and ran(p) == {"setup"}


def test_the_setup_ci_scripts_run_setup():
    for f in ("scripts/ci-browsers.sh", "scripts/ci-zbar.sh"):
        assert ran(plan(f)) == {"setup"}, f


# setup.yml's page job drives the page with the e2e harness: a change to the harness runs it too.
def test_the_setup_e2e_harness_runs_setup():
    assert "setup" in ran(plan("tests/setup-e2e/lib/page.mjs"))
    assert "setup" in ran(plan("tests/setup-e2e/fixtures/fake-page/fake.js"))


# The harness's own tests run when it or what it reads changed, and not for other code.
def test_the_harness_tests_run_for_the_harness_and_what_it_reads():
    for f in ("tests/setup-e2e/lib/page.mjs", "setup/src/app.js", "scripts/release-assets.sh", "suslik/package.json",
              ".github/workflows/test.yml", "tests/asker-page/page.test.mjs", "stack/public/asker/app.js",
              "frontdesk/gate.py", "scripts/ci-offline-browser.sh"):
        assert plan(f)["harness"], f
    for f in ("scripts/installer.py", "suslik/src/server.js", "docs/INSTALL.md"):
        assert not plan(f)["harness"], f


# The page is built with the server's look and mascot, and setup/test/look.test.mjs holds the pairing page to it.
def test_the_shared_look_runs_setup_and_the_gateway():
    for f in ("suslik/assets/look.css", "suslik/assets/mascot.webp", "suslik/src/pair-page.js"):
        assert {"setup", "gateway"} <= ran(plan(f)), f


def test_the_gate_readme_runs_setup_because_the_proof_check_reads_it():
    assert ran(plan("setup/gate/README.md")) == {"setup"}


def test_docs_change_does_not_run_setup():
    assert "setup" not in ran(plan("docs/INSTALL.md", "README.md"))


def test_push_runs_setup():
    assert cc.plan(None, IMAGES)["setup"] is True


# federation.yml: the Rust workspace, the wire vectors it is held to, what its end-to-end driver signs with, its own
# scripts and its workflow; nothing else (main and the nightly run it anyway).
def test_the_federation_jobs_run_for_federation_its_vectors_and_its_workflow():
    for f in ("federation/server/src/api.rs", "federation/Cargo.lock", "federation/Dockerfile", "frontdesk/vectors/envelope.json",
              ".github/workflows/federation.yml", "tests/federation_kat.sh", "tests/federation-e2e/run.py",
              "tests/federation-e2e/compose.yml", "tests/federation-e2e/desk_egress.py", "frontdesk/proto.py",
              "tests/frontdesk_kit.py", "stack/cxegress/proxy.py", "frontdesk/Dockerfile", "frontdesk/core.py",
              "frontdesk/core_db.py", "frontdesk/core_decide.py", "frontdesk/core_routes.py", "frontdesk/peers.py"):
        assert plan(f)["federation"] is True, f
    for f in ("frontdesk/PROTOCOL.md", "suslik/src/server.js", "stack/compose.yml", "docs/CIRCLES.md", "setup/src/app.js",
              ".github/workflows/test.yml", "tests/test_desk_egress.py"):
        assert plan(f)["federation"] is False, f
    assert cc.plan(None, IMAGES)["federation"] is True


def test_go_tools():
    p = plan("telegram-backup/tools/getmedia/main.go")
    assert "go" in ran(p) and p["pythons"] == ["3.12"]


def test_the_cli_prints_every_output_on_a_real_diff():
    head = subprocess.run(["git", "-C", ROOT, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    if not head:
        import pytest
        pytest.skip("not a git checkout")
    out = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "ci-changes.py"), "--event", "push"],
                         capture_output=True, text=True, check=True).stdout
    keys = {line.split("=", 1)[0] for line in out.splitlines()}
    assert keys == {"pythons", "shards", "pytests", "gateway", "meetings", "compose", "go", "setup", "harness", "site",
                    "install", "isolation", "federation", "images", "visual", "deferred"}


def test_a_manual_run_given_a_base_is_planned_like_a_pull_request():
    # dependabot-licences.yml starts test.yml by hand, with the pull request's base, for its commit
    head = subprocess.run(["git", "-C", ROOT, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    if not head:
        import pytest
        pytest.skip("not a git checkout")
    out = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "ci-changes.py"), "--event", "workflow_dispatch",
                          "--base", head], capture_output=True, text=True, check=True).stdout
    p = dict(line.split("=", 1) for line in out.splitlines())
    assert p["setup"] == "false" and p["install"] == "false" and p["images"] == "[]"   # no change: nothing optional


def test_every_test_file_lands_in_exactly_one_shard():
    files = sorted(os.path.relpath(f, ROOT) for f in glob.glob(os.path.join(ROOT, "tests", "test_*.py")))
    total = cc.SHARDS
    shards = {f: conftest.shard_of(f, total) for f in files}
    assert set(shards.values()) == set(range(1, total + 1))         # no shard is empty
    assert [f"{i}/{total}" for i in range(1, total + 1)] == cc.SHARD_SPECS



def unweighted_mutant_files(weights: dict) -> list:
    """The mutant files (tests/test_*mutants*.py, each part file too) with no measured time in tests/shard-weights.json.
    The planner counts such a file as 1 s, so a mutant list that grows past a shard's 20 minutes lands beside a full
    shard's worth of other files and the job times out: #140's shard 1, its 311 core mutants counted as 1 s."""
    files = glob.glob(os.path.join(ROOT, "tests", "test_*mutants*.py"))
    return sorted(f for f in (os.path.relpath(p, ROOT).replace(os.sep, "/") for p in files) if f not in weights)


def test_every_mutant_file_has_a_measured_weight():
    with open(os.path.join(ROOT, "tests", "shard-weights.json"), encoding="utf-8") as f:
        weights = json.load(f)
    assert unweighted_mutant_files(weights) == []


def test_the_weight_guard_fails_when_an_entry_is_deleted():
    with open(os.path.join(ROOT, "tests", "shard-weights.json"), encoding="utf-8") as f:
        weights = json.load(f)
    mutant_files = [f for f in weights if re.fullmatch(r"tests/test_.*mutants.*\.py", f)]
    assert len(mutant_files) >= 15, mutant_files
    for f in mutant_files:
        assert unweighted_mutant_files({k: v for k, v in weights.items() if k != f}) == [f]


# The gate's shards (scripts/ci-changes.py GATE_SPECS): "g" shards hold every test file but the mutant files, each once;
# "m" shards only the mutant files the run names, dealt among themselves; a plain shard every file, as before.
class _Item:
    def __init__(self, f, name="test_x"):
        self.nodeid = f"{f}::{name}"


class _Config:
    class hook:
        @staticmethod
        def pytest_deselected(items):
            pass


def _kept(monkeypatch, spec, files):
    monkeypatch.setenv("PYTEST_SHARD", spec)
    items = [_Item(f) for f in files]
    conftest.pytest_collection_modifyitems(_Config, items)
    return [i.nodeid.split("::")[0] for i in items]


# A long mutant file's tests (its chunks) are dealt one by one over the "m" shards, so they run side by side: every
# test in exactly one shard, and one file with as many tests as shards in all of them.
def test_the_mutant_shards_deal_tests_not_files(monkeypatch, tmp_path):
    (tmp_path / "w.json").write_text(json.dumps({"tests/test_long_mutants.py": 80.0, "tests/test_a_mutants.py": 5.0}))
    monkeypatch.setenv("SHARD_WEIGHTS", str(tmp_path / "w.json"))

    def kept(spec, nodes):
        monkeypatch.setenv("PYTEST_SHARD", spec)
        items = [_Item(f, n) for f, n in nodes]
        conftest.pytest_collection_modifyitems(_Config, items)
        return [i.nodeid for i in items]
    nodes = [("tests/test_long_mutants.py", f"test_caught[{i}]") for i in range(8)] + [("tests/test_a_mutants.py", "test_y")]
    got = [kept(f"m{i}/4", nodes) for i in range(1, 5)]
    assert sorted(n for g in got for n in g) == sorted(f"{f}::{n}" for f, n in nodes)
    assert all(any(n.startswith("tests/test_long_mutants.py::") for n in g) for g in got)


def test_the_gate_deals_every_non_mutant_file_once_and_the_named_mutant_files_apart(monkeypatch):
    files = sorted(os.path.relpath(f, ROOT).replace(os.sep, "/") for f in glob.glob(os.path.join(ROOT, "tests", "test_*.py")))
    mutants = [f for f in files if conftest.MUTANT_FILE.search(f)]
    plain = [f for f in files if f not in mutants]
    assert mutants and plain and all(re.search(r"mutant", f) for f in mutants)
    assert cc.GATE_SPECS == [f"g{i}/{cc.GATE_SHARDS}" for i in range(1, cc.GATE_SHARDS + 1)]
    got = [f for spec in cc.GATE_SPECS for f in _kept(monkeypatch, spec, files)]
    assert sorted(got) == plain                                                   # each non-mutant file once, no mutant
    assert all(_kept(monkeypatch, spec, files) for spec in cc.GATE_SPECS)          # no gate shard is empty
    named = mutants + ["tests/test_extra_mutants_1.py", "tests/test_extra_mutants_2.py"]
    got = [f for spec in ("m1/2", "m2/2") for f in _kept(monkeypatch, spec, named + plain[:3])]
    assert sorted(got) == sorted(named)                                           # only mutant files, each once
    assert all(_kept(monkeypatch, spec, named) for spec in ("m1/2", "m2/2"))      # dealt among themselves: none empty
    alone = conftest.shards_of(named, 3)                                          # exactly as if they were the suite
    for i in (1, 2, 3):
        assert sorted(_kept(monkeypatch, f"m{i}/3", named + plain)) == sorted(f for f in named if alone[f] == i)
    got = [f for i in range(1, cc.SHARDS + 1) for f in _kept(monkeypatch, f"{i}/{cc.SHARDS}", files)]
    assert sorted(got) == files                                                   # the full tier: every file, as before
    assert conftest.shard_spec("g3/8") == ("g", 3, 8) and conftest.shard_spec("m1/2") == ("m", 1, 2)
    assert conftest.shard_spec("2/8") == ("", 2, 8)
    for bad in ("g9/8", "m0/2", "x1/2"):
        with __import__("pytest").raises((AssertionError, ValueError)):
            conftest.shard_spec(bad)


def test_a_gate_shard_does_not_even_collect_a_mutant_file(monkeypatch, tmp_path):
    import pathlib
    monkeypatch.setenv("PYTEST_SHARD", "g1/8")
    assert conftest.pytest_ignore_collect(pathlib.Path(ROOT, "tests", "test_extension_mutants.py"), None) is True
    assert conftest.pytest_ignore_collect(pathlib.Path(ROOT, "tests", "test_ci_changes.py"), None) is None
    monkeypatch.setenv("PYTEST_SHARD", "m1/1")
    assert conftest.pytest_ignore_collect(pathlib.Path(ROOT, "tests", "test_extension_mutants.py"), None) is None
    monkeypatch.setenv("PYTEST_SHARD", "1/8")
    assert conftest.pytest_ignore_collect(pathlib.Path(ROOT, "tests", "test_extension_mutants.py"), None) is None


# The setup page's pictures (setup/e2e/visual.spec.mjs): a pull request pictures the screens its changes draw, plus the
# smoke screens; the look, the layout, the suite and anything not mapped picture every screen; the nightly run all.
def _states():
    with open(os.path.join(ROOT, "setup", "e2e", "visual.spec.mjs"), encoding="utf-8") as f:
        text = f.read()
    body = text[text.index("const STATES = {"):text.index("\n};\n", text.index("const STATES = {"))]
    return set(re.findall(r"^  '?([a-z][a-z-]*)'?: ", body, re.M))


def test_the_visual_plan_names_only_screens_the_suite_has():
    states = _states()
    assert {"hero", "done", "cloud", "services-open"} <= states
    named = set(cc.VISUAL_SMOKE) | {s for v in cc.VISUAL_SCREENS.values() for s in v}
    assert named <= states, named - states


def test_every_page_module_is_mapped_to_screens_or_has_no_pixels():
    # a new module of the page pictures every screen until it is mapped here: say which, or that it has none
    for path in sorted(glob.glob(os.path.join(ROOT, "setup", "src", "*.js"))):
        rel = os.path.relpath(path, ROOT)
        mapped = rel in cc.VISUAL_SCREENS or rel.startswith(cc.VISUAL_NONE)
        assert mapped or cc.visual([rel]) == "all", rel


def test_a_pull_request_pictures_the_screens_it_draws_and_the_smoke_screens():
    assert plan("setup/src/cloud.js")["visual"] == "backups-hetzner cloud done hero other progress step-server token"
    assert plan("setup/src/mac.js")["visual"] == "done hero mac"
    assert plan("setup/gate/Gate/Rules.lean")["visual"] == "done hero"
    assert plan("site/index.html", "tests/setup-e2e/lib/page.mjs")["visual"] == "done hero"


def test_a_push_to_main_never_pictures_every_screen_the_nightly_run_does():
    # main's full set held the one browsers slot for 40 minutes while pull requests waited (12 Dec)
    assert cc.push_visual(["setup/style.css"]) == "done hero" and cc.push_visual(None) == "done hero"
    assert cc.push_visual(["setup/src/mac.js"]) == "done hero mac" and cc.push_visual(["README.md"]) == "done hero"
    head = subprocess.run(["git", "-C", ROOT, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    if head:
        out = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "ci-changes.py"), "--event", "push",
                              "--push-base", "0" * 40], capture_output=True, text=True, check=True).stdout
        p = dict(line.split("=", 1) for line in out.splitlines())
        assert p["visual"] == "done hero" and p["setup"] == "true" and p["shards"] != "[]"   # no readable base: all
        out = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "ci-changes.py"), "--event", "schedule"],
                             capture_output=True, text=True, check=True).stdout
        assert "visual=all" in out.splitlines()


def test_a_push_runs_the_page_only_when_its_own_diff_touched_it():
    everything = cc.plan(None, IMAGES)
    assert everything["setup"] is True
    assert cc.for_push(everything, ["graph-tools/server.py", ".github/workflows/test.yml"])["setup"] is False
    assert cc.for_push(everything, ["setup/src/mac.js"])["setup"] is True
    assert cc.for_push(everything, [".github/workflows/setup.yml"])["setup"] is True
    assert cc.for_push(everything, None)["setup"] is True          # the push's base cannot be read: everything
    assert cc.for_push(everything, ["README.md"])["visual"] == "done hero"


def test_the_look_the_layout_the_suite_and_main_picture_every_screen():
    for f in ("setup/style.css", "suslik/assets/look.css", "setup/src/main.js", "setup/src/ui.js", "setup/index.html",
              "setup/build.mjs", "setup/vendor/coaurora/src/gl.js", "setup/e2e/visual.spec.mjs",
              "setup/e2e/playwright.config.mjs", "setup/e2e/mock/providers.mjs", "scripts/ci-browsers.sh",
              ".github/workflows/setup.yml", "setup/src/a-new-module.js"):
        assert plan(f)["visual"] == "all", f
    assert plan("setup/src/mac.js", "setup/style.css")["visual"] == "all"
    assert cc.plan(None, IMAGES)["visual"] == "all"


def test_a_push_is_checked_from_the_branch_s_last_passing_push_run(tmp_path):
    """scripts/ci-push-base.sh: the head of the newest passing push run when HEAD descends from it, else BEFORE."""
    repo, stub = tmp_path / "repo", tmp_path / "bin"
    repo.mkdir(), stub.mkdir()

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    git("init", "-q", "-b", "main")
    shas = []
    for n in range(3):
        (repo / "f").write_text(str(n))
        git("add", "f")
        git("commit", "-q", "-m", str(n))
        shas.append(git("rev-parse", "HEAD"))
    passed, cancelled, head = shas            # the run of `cancelled` was cancelled by the push of `head`
    git("checkout", "-q", "--orphan", "other")
    (repo / "f").write_text("other")
    git("add", "f")
    git("commit", "-q", "-m", "other")
    unrelated = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")

    def base(answer, before=cancelled):
        (stub / "gh").write_text(f"#!/bin/sh\n{answer}\n")
        (stub / "gh").chmod(0o755)
        env = {**os.environ, "PATH": f"{stub}:{os.environ['PATH']}", "GITHUB_REPOSITORY": "o/r", "GITHUB_REF_NAME": "main"}
        return subprocess.run([os.path.join(ROOT, "scripts", "ci-push-base.sh"), before], cwd=repo, env=env,
                              capture_output=True, text=True, check=True).stdout.strip()

    assert base(f"echo {passed}") == passed               # the cancelled run's commit is checked again
    assert base(f"echo {head}") == head
    assert base("exit 1") == cancelled                     # GitHub not answering: the push's own before
    assert base("echo") == cancelled                       # no passing run yet
    assert base(f"echo {unrelated}") == cancelled         # not an ancestor of HEAD (history rewritten)
    assert base("echo 0123456789abcdef0123456789abcdef01234567") == cancelled   # unknown here
    assert base("echo '; rm -rf /'") == cancelled


# The fast tier (the PR gate): every non-mutant test for a change to code, the tests that read them for docs alone,
# nothing long.
def test_the_gate_takes_every_non_mutant_test_for_code_and_the_readers_for_docs(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "scripts").mkdir()
    for name, body in {"test_reads_tool.py": 'load("scripts/tool.py")\n', "test_imports_mod.py": "from pkg.mod import x\n",
                       "test_walks.py": 'subprocess.run(["git", "ls-files"])\n', "test_other.py": "pass\n",
                       "test_changed.py": "pass\n"}.items():
        (tmp_path / "tests" / name).write_text(body)
    assert cc.fast_tests(["scripts/tool.py"], str(tmp_path)) == ["tests/test_reads_tool.py", "tests/test_walks.py"]
    assert cc.fast_tests(["pkg/mod.py"], str(tmp_path)) == ["tests/test_imports_mod.py", "tests/test_walks.py"]
    assert cc.fast_tests(["tests/test_changed.py"], str(tmp_path)) == ["tests/test_changed.py", "tests/test_walks.py"]
    assert cc.fast_tests(["tests/conftest.py"], str(tmp_path)) is None              # what every test loads: all
    assert cc.fast_tests(["requirements-dev.txt"], str(tmp_path)) is None
    full = cc.plan(["scripts/tool.py", "setup/index.html", "telegram-backup/tools/x.go", "graph-tools/x.py"], IMAGES, [])
    assert full["images"] and full["setup"] and full["go"] and full["shards"] == cc.SHARD_SPECS
    fast = cc.for_fast(full, ["scripts/tool.py"], str(tmp_path))
    assert fast["images"] == [] and fast["pythons"] == cc.PYTHONS[-1:]
    switches = [k for k, v in full.items() if isinstance(v, bool)]
    assert len(switches) >= 8 and not any(fast[k] for k in switches if k not in cc.FAST_KEEP)
    # about 2 minutes each at most: kept when needed, beside the unit shards
    assert cc.FAST_KEEP == {"compose", "go", "gateway", "meetings", "site", "harness"} and fast["compose"] == full["compose"]
    with_compose = cc.plan(["stack/docker-compose.yml", "scripts/tool.py"], IMAGES, IMAGES)
    assert with_compose["compose"] and cc.for_fast(with_compose, ["scripts/tool.py"], str(tmp_path))["compose"]
    assert fast["shards"] == cc.GATE_SPECS and fast["pytests"] == ""     # code: every test but the mutant files
    # what every test loads: every non-mutant test in the gate's shards (8 processes each), not the full tier's plain
    # shards of one process (5 to 8 min, 18 Dec); and every mutant file that fits, the rest named for the nightly run
    (tmp_path / "tests" / "test_short_mutants.py").write_text("pass\n")
    (tmp_path / "tests" / "test_long_mutants.py").write_text("pass\n")
    (tmp_path / "tests" / "shard-weights.json").write_text(json.dumps({"tests/test_short_mutants.py": 100.0,
                                                                       "tests/test_long_mutants.py": 900.0}))
    shared = cc.for_fast(full, ["tests/conftest.py"], str(tmp_path))
    assert shared["shards"] == cc.GATE_SPECS + ["m1/1"] and shared["pytests"] == "tests/test_short_mutants.py"
    assert "tests/test_long_mutants.py" in shared["deferred"].split() and shared["scope"] == ""
    for f in ("test_short_mutants.py", "test_long_mutants.py", "shard-weights.json"):
        (tmp_path / "tests" / f).unlink()
    many = [f"tests/test_m{i}.py" for i in range(30)]
    for f in many:
        (tmp_path / f).write_text("pass\n")
    assert cc.for_fast(full, many, str(tmp_path))["shards"] == cc.GATE_SPECS
    more = [f"tests/test_n{i}.py" for i in range(30)]
    for f in more:
        (tmp_path / f).write_text("pass\n")
    assert cc.for_fast(full, many + more, str(tmp_path))["shards"] == cc.GATE_SPECS
    # a docs change alone: only the tests that read it, in one job
    (tmp_path / "tests" / "test_reads_doc.py").write_text('open("docs/X.md")\n')
    docs_only = cc.plan(["docs/X.md"], IMAGES, IMAGES)
    gated = cc.for_fast(docs_only, ["docs/X.md"], str(tmp_path))
    assert docs_only["pytests"] and not any(x.startswith("g") for x in gated["shards"]) and gated["pytests"]
    site = cc.plan(["site/index.html"], IMAGES, IMAGES)
    assert site["shards"] == [] and cc.for_fast(site, ["site/index.html"], str(tmp_path))["shards"] == []
    # test.yml puts a fast run's unit jobs on the quick runners for the gate's shards or when its pytests are set, on
    # the pool otherwise: the gate's shards (and at most FAST_SHARDS mutant shards), at most FAST_SHARDS jobs for a
    # docs change's files, the whole suite or nothing
    docs = cc.plan(["docs/DEVELOPMENT.md"], IMAGES, IMAGES)
    for base, changed in ((full, ["scripts/tool.py"]), (full, ["tests/conftest.py"]), (full, many), (full, many + more),
                          (site, ["site/index.html"]), (docs, ["docs/DEVELOPMENT.md"])):
        fast = cc.for_fast(base, changed, str(tmp_path))
        if any(x.startswith("g") for x in fast["shards"]):
            rest = fast["shards"][len(cc.GATE_SPECS):]
            assert fast["shards"][:len(cc.GATE_SPECS)] == cc.GATE_SPECS and len(rest) <= cc.MUTANT_SHARDS, changed
            assert all(x.startswith("m") for x in rest) and bool(rest) == bool(fast["pytests"]), changed
            assert all(conftest.MUTANT_FILE.search(f) for f in fast["pytests"].split()), changed
        elif fast["pytests"]:
            assert 1 <= len(fast["shards"]) <= cc.FAST_SHARDS, changed
        else:
            assert fast["shards"] in ([], cc.SHARD_SPECS), changed


def test_the_gate_plans_from_the_whole_pull_request_not_this_push(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    def commit(path, body):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(body)
        git("add", ".")
        git("commit", "-q", "-m", path)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    commit("tests/test_a.py", "pass\n")
    base = commit("tests/test_extension_mutants.py", "pass\n")
    before = commit("scripts/tool.py", "x = 1\n")         # an earlier push changes what the mutant file breaks
    head = commit("tests/test_b.py", "assert 1\n")        # this push changes a test only
    monkeypatch.setattr(cc, "ROOT", str(tmp_path))
    monkeypatch.setattr(cc, "_pins", lambda: type("P", (), {"build_matrix": staticmethod(lambda root: [])}))
    monkeypatch.setattr(cc, "_base_images", lambda pins, b: [])

    def run(*extra):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert cc.main(["--event", "pull_request", "--base", base, *extra]) == 0
        return dict(line.split("=", 1) for line in buf.getvalue().splitlines())

    for gate in (run("--tier", "fast", "--fast-since", before, "--pr-head", head), run("--tier", "fast")):
        assert gate["pytests"] == "tests/test_extension_mutants.py"                 # the earlier push's mutants too
        assert json.loads(gate["shards"]) == cc.GATE_SPECS + ["m1/1"]
    full = run()
    assert full["pytests"] == "" and json.loads(full["shards"]) == cc.SHARD_SPECS   # the full tier: everything


# The mutant harnesses copy what they break instead of importing it: the planner knows their sources from
# MUTANT_TARGETS, and every mutant file of the tree must be there, with every source it breaks under one of its prefixes.
def test_every_mutant_file_names_its_sources_for_the_planner():
    mutants = sorted(os.path.relpath(p, cc.ROOT).replace(os.sep, "/") for p in glob.glob(os.path.join(cc.ROOT, cc.MUTANT_FILES)))
    assert mutants, "no mutant file: the pattern is stale"
    for rel in mutants:
        entries = [k for k in cc.MUTANT_TARGETS if fnmatch.fnmatchcase(rel, k)]
        assert len(entries) == 1, (rel, entries)
        prefixes = cc.MUTANT_TARGETS[entries[0]]
        for t in prefixes:
            assert os.path.exists(os.path.join(cc.ROOT, t.rstrip("/"))), (rel, t)
        names = {}
        for node in ast.walk(ast.parse(open(os.path.join(cc.ROOT, rel), encoding="utf-8").read())):
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                with contextlib.suppress(ValueError, TypeError, SyntaxError):
                    names[node.targets[0].id] = ast.literal_eval(node.value)
        # what it breaks: MUTANTS' file names (relative to the tree it copies), or the paths it copies
        sources = {m[1] for m in names.get("MUTANTS", []) if re.fullmatch(r"[\w./-]+\.py", str(m[1]))}
        sources |= set(names.get("COPIED", ()))
        assert sources or names.get("TESTS"), rel
        for src in sources:
            assert any(t.rstrip("/") == src or t.endswith("/" + src) or src.startswith(t)
                       or (t.endswith("/") and os.path.exists(os.path.join(cc.ROOT, t, src))) for t in prefixes), (rel, src)


def test_a_change_to_what_a_mutant_file_breaks_takes_that_file(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "frontdesk").mkdir()
    for name in ("test_frontdesk_mutants.py", "test_frontdesk_release_mutants_sender.py", "test_keyring_mutants.py",
                 "test_other.py"):
        (tmp_path / "tests" / name).write_text("pass\n")
    (tmp_path / "tests" / "shard-weights.json").write_text(json.dumps(
        {"tests/test_frontdesk_mutants.py": 40.0, "tests/test_frontdesk_release_mutants_sender.py": 400.0}))
    assert cc.mutant_tests(["frontdesk/gate.py"], str(tmp_path)) == [
        "tests/test_frontdesk_mutants.py", "tests/test_frontdesk_release_mutants_sender.py"]
    assert cc.mutant_tests(["keyring/krstore.py"], str(tmp_path)) == ["tests/test_keyring_mutants.py"]
    assert cc.mutant_tests(["keyringx/a.py", "frontdesk.md"], str(tmp_path)) == []            # a prefix is a path
    # the fast tier takes the short ones and leaves the long ones to the full tier
    assert cc.fast_mutants(["frontdesk/gate.py"], str(tmp_path)) == (
        ["tests/test_frontdesk_mutants.py"], ["tests/test_frontdesk_release_mutants_sender.py"])
    assert "tests/test_frontdesk_mutants.py" in cc.fast_tests(["frontdesk/gate.py"], str(tmp_path))
    assert "tests/test_frontdesk_release_mutants_sender.py" not in cc.fast_tests(["frontdesk/gate.py"], str(tmp_path))
    # a short mutant file alone gets as many jobs as its seconds need
    many = {f"tests/test_frontdesk_release_mutants_{i}.py": 170.0 for i in range(5)}
    for f in many:
        (tmp_path / f).write_text("pass\n")
    (tmp_path / "tests" / "shard-weights.json").write_text(json.dumps(many))
    taken, left = cc.fast_mutants(["frontdesk/gate.py"], str(tmp_path))
    # (the two unweighted at 60 s, two of 170 s: three jobs' worth, the fourth job for the other tests; the rest wait)
    assert len(taken) == 4 and len(left) == 3 and all(many.get(t) == 170.0 for t in left)
    # what waits is named in the plan's "deferred", which the verdict prints; the full tier defers nothing
    # (after the jobs the gate leaves to the nightly run: the front desk's live isolation)
    assert cc.for_fast(cc.plan(["frontdesk/gate.py"], IMAGES, IMAGES), ["frontdesk/gate.py"], str(tmp_path))["deferred"].split() == [
        "job:isolation"] + sorted(left)
    assert cc.plan(["frontdesk/gate.py"], IMAGES, IMAGES)["deferred"] == "" and cc.plan(None, IMAGES)["deferred"] == ""
    full = cc.plan(["frontdesk/gate.py"], IMAGES, IMAGES)
    # a change to a mutant file itself runs that file, however long: no "g" shard runs it, and nothing else would
    (tmp_path / "tests" / "test_keyring_mutants.py").write_text("pass\n")
    (tmp_path / "tests" / "shard-weights.json").write_text(json.dumps({**many, "tests/test_keyring_mutants.py": 900.0}))
    own = cc.for_fast(full, ["tests/test_keyring_mutants.py"], str(tmp_path))
    assert own["pytests"] == "tests/test_keyring_mutants.py" and own["shards"] == cc.GATE_SPECS + [f"m{i}/6" for i in range(1, 7)]
    assert cc.for_fast(full, ["tests/test_gone_mutants.py"], str(tmp_path))["pytests"] == ""     # deleted: nothing to run
    (tmp_path / "tests" / "shard-weights.json").write_text(json.dumps(many))
    # the gate: every non-mutant test, and the four short mutant files in shards of their own: 460 s (unweighted
    # 60 s), in shards of MUTANT_SHARD_SECONDS
    gate = cc.for_fast(full, ["frontdesk/gate.py"], str(tmp_path))
    assert gate["shards"] == cc.GATE_SPECS + ["m1/4", "m2/4", "m3/4", "m4/4"] and gate["pytests"].split() == sorted(taken)
    # its mutant shards get the changed files (the scope); the full tier none, so every mutant runs there
    assert gate["scope"] == "frontdesk/gate.py" and cc.plan(["frontdesk/gate.py"], IMAGES, IMAGES).get("scope", "") == ""
    huge = [f"frontdesk/f{i}.py" for i in range(cc.SCOPE_MAX_FILES + 1)]
    assert cc.for_fast(full, huge, str(tmp_path))["scope"] == ""                      # too many: every mutant
    # the full tier runs every shard for such a change
    assert cc.plan(["frontdesk/gate.py"], IMAGES, IMAGES)["shards"] == cc.SHARD_SPECS


# A gate's mutant shard runs only the mutants its change can reach (tests/mutant_scope.py): the file a mutant breaks,
# its tests and kits, the mutant file itself, a helper under tests/. No scope: every one.
def test_a_mutant_is_taken_when_the_change_can_reach_it(monkeypatch):
    import mutant_scope as MS
    me = os.path.join(ROOT, "tests", "test_some_mutants.py")
    mutant = dict(broken="core_decide.py", tests=["test_circles_reading.py::test_x"], kits=["gate_kit.py"])
    monkeypatch.delenv("SUSLIK_MUTANT_SCOPE", raising=False)
    assert MS.wanted(me, **mutant)
    for changed, taken in [("frontdesk/core_decide.py", True), ("frontdesk/core_desk.py", False),
                           ("tests/test_circles_reading.py", True), ("tests/test_circles_e2e.py", False),
                           ("tests/gate_kit.py", True), ("tests/test_some_mutants.py", True),
                           ("tests/cpus.py", True), ("docs/X.md frontdesk/gate.py", False)]:
        monkeypatch.setenv("SUSLIK_MUTANT_SCOPE", changed)
        assert MS.wanted(me, **mutant) is taken, changed
    monkeypatch.setenv("SUSLIK_MUTANT_SCOPE", "")
    assert MS.wanted(me, **mutant)                                                   # empty: every mutant


# A gate shard's files in GATE_PROCS pytest processes (scripts/ci-unit-parallel.py): every file of the shard in exactly
# one part, the scratch graph's readers all in the first (one Memgraph per job), and a failing part fails the job.
_par_spec = importlib.util.spec_from_file_location("ci_unit_parallel", os.path.join(ROOT, "scripts", "ci-unit-parallel.py"))
par = importlib.util.module_from_spec(_par_spec)
_par_spec.loader.exec_module(par)


def test_a_gate_shard_s_processes_split_its_files_exactly_and_keep_the_graph_in_one(monkeypatch, tmp_path):
    assert cc.GATE_PROCS >= 2 and cc.GATE_SHARDS * cc.GATE_PROCS >= 8
    readers = set()
    for spec in cc.GATE_SPECS:
        got = par.parts(spec, cc.GATE_PROCS)
        flat = [f for p in got for f in p]
        assert len(got) <= cc.GATE_PROCS and all(got) and len(flat) == len(set(flat))
        whole = [f for f in flat if "::" not in f]
        split = {f.split("::")[0] for f in flat if "::" in f}
        assert not split & set(whole) and all(sorted(n.split("::")[1] for n in flat if n.startswith(f + "::"))
                                              == sorted(par.tests_of(f)) for f in split)    # a split file: all its tests
        assert sorted(whole + list(split)) == sorted(_kept(monkeypatch, spec, conftest._test_files("g")))  # the shard, exactly
        reads = {f for f in whole if par.READS_GRAPH.search(open(os.path.join(ROOT, f), encoding="utf-8").read())}
        assert reads <= set(got[0]), spec
        readers |= reads
    assert {"tests/test_people_graph.py", "tests/test_graph_text_index.py"} <= readers
    with __import__("pytest").raises(AssertionError):
        par.parts("1/8", 4)                                                     # only a gate shard
    # files measured at 0 s (on another branch, or skipped there) are spread, not all piled into one part
    zero = tmp_path / "w.json"
    zero.write_text(json.dumps({f: 0.0 for f in conftest._test_files("g")}))
    monkeypatch.setenv("SHARD_WEIGHTS", str(zero))
    got = [len(p) for p in par.parts(cc.GATE_SPECS[0], cc.GATE_PROCS)]
    assert len(got) == cc.GATE_PROCS and max(got) <= -(-sum(got) // len(got)) + len(conftest._test_files("g")) // 20, got
    # a long file is dealt by its tests, so it does not set the shard's time alone; one whose tests cannot all be
    # named so (imported, or a module-scoped fixture) stays whole
    spec = cc.GATE_SPECS[0]
    named = {k.split("::")[0] for k in conftest.weights() if "::" in k}          # files whose tests have weights
    long = next(f for f in _kept(monkeypatch, spec, conftest._test_files("g")) if len(par.tests_of(f)) >= cc.GATE_PROCS
                and f not in named and not par.READS_GRAPH.search(open(os.path.join(ROOT, f), encoding="utf-8").read()))
    rest = {f: 0.0 for f in conftest._test_files("g")}                          # every other file a second at most
    zero.write_text(json.dumps({**rest, long: 1000.0}))
    got = par.parts(spec, cc.GATE_PROCS)
    assert all(any(n.startswith(long + "::") for n in p) for p in got) and long not in [n for p in got for n in p]
    # a test's own measured time ("file::test" in the weights) counts instead of an equal share of the file's
    first = f"{long}::{par.tests_of(long)[0]}"
    zero.write_text(json.dumps({**rest, long: 1000.0, first: 900.0}))
    assert [first] in par.parts(spec, cc.GATE_PROCS)
    mod = tmp_path / "m.py"
    mod.write_text("import pytest\n@pytest.fixture(scope='module')\ndef s(): pass\ndef test_a(s): pass\ndef test_b(s): pass\n")
    assert par.tests_of(str(mod)) == [] and par.tests_of("tests/test_ci_weights.py")
    mod.write_text("from x import test_a\ndef test_b(): pass\n")
    assert par.tests_of(str(mod)) == []


def test_a_failing_part_fails_the_gate_shard_and_every_part_is_printed(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(par, "parts", lambda spec, procs: [["a"], ["b"], ["c"]])
    calls = []

    class Proc:
        def __init__(self, cmd, cwd, env, stdout, stderr):
            calls.append((cmd, env))
            stdout.write(f"ran {cmd[-1]}\n")
            self.rc = 3 if cmd[-1] == "b" else 0

        def wait(self):
            return self.rc
    monkeypatch.setattr(par.subprocess, "Popen", Proc)
    monkeypatch.setenv("PYTEST_SHARD", "g1/2")
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "t"))
    (tmp_path / "t").mkdir()
    assert par.main(["x"]) == 3
    out = capsys.readouterr().out
    assert all(f"ran {x}" in out for x in "abc") and out.index("part 1") < out.index("part 2") < out.index("part 3")
    assert calls[0][0][:2] == ["scripts/dev", "test"] and calls[1][0][1:3] == ["-m", "pytest"]   # node tests once
    homes = {env["HOME"] for _, env in calls}
    assert len(homes) == 3 and all("PYTEST_SHARD" not in env for _, env in calls)
    # the job's TMPDIR, unchanged: a longer one broke the unix sockets of tests/test_dockerproxy.py (AF_UNIX path too long)
    assert {env["TMPDIR"] for _, env in calls} == {str(tmp_path / "t")}
    # each its own pytest basetemp: with one shared, a process cleaned up the numbered directories of the others
    assert sorted(env["PYTEST_ADDOPTS"].split()[-1] for _, env in calls) == sorted(
        f"--basetemp={tmp_path / 't'}/p{i}" for i in range(1, len(calls) + 1))


# Nothing a change needs falls through the gate (reviewer, #200): for a real file of every top-level directory of the
# tree, every job the full plan turns on is either run by the gate or named in its verdict as left to the nightly run
# ("deferred": job:NAME, image:NAME), and so is every image the change rebuilds.
def test_every_path_s_jobs_are_run_by_the_gate_or_named_in_its_verdict():
    files = subprocess.run(["git", "-C", ROOT, "ls-files"], capture_output=True, text=True).stdout.split()
    if not files:
        import pytest
        pytest.skip("not a git checkout")
    heads = {}
    for f in files:
        heads.setdefault(f.split("/")[0] if "/" in f else ".", f)
    samples = sorted(set(heads.values()) | {"site/index.html", "setup/index.html", "telegram-backup/tools/go.mod",
                                            "suslik/package.json", "stack/compose.yml", "install"})
    images = cc._pins().build_matrix(ROOT)
    seen = set()
    for f in samples:
        full = cc.plan([f], images, images)
        gate = cc.for_fast(full, [f])
        named = set(gate["deferred"].split())
        for k, v in full.items():
            if v is True:
                assert gate[k] is True or f"job:{k}" in named, (f, k)
                seen.add(k)
        for i in full["images"]:
            assert f"image:{i['name']}" in named, (f, i["name"])
        assert all(x.startswith(("job:", "image:", "tests/")) for x in named), (f, named)
    assert {"site", "gateway", "go", "setup", "install"} <= seen          # the samples reach the jobs that matter
    # the cheap ones run in the gate itself; the setup page and the install are named, never silently skipped
    assert cc.for_fast(cc.plan(["site/index.html"], images, images), ["site/index.html"])["site"] is True
    setup = cc.for_fast(cc.plan(["setup/index.html"], images, images), ["setup/index.html"])
    assert setup["setup"] is False and "job:setup" in setup["deferred"].split()


def test_a_push_of_a_tree_the_gate_passed_plans_nothing(capsys):
    p = cc.tested(cc.for_fast(cc.plan(None, IMAGES), ["scripts/ci-changes.py"]))
    assert p["shards"] == [] and p["pytests"] == "" and p["images"] == [] and p["deferred"] == ""
    assert not [k for k, v in p.items() if v is True]
    assert cc.main(["--event", "push", "--tier", "fast", "--tested"]) == 0
    out = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    assert out["shards"] == "[]" and out["pytests"] == "" and out["deferred"] == ""
    assert all(out[k] == "false" for k in ("compose", "go", "gateway", "meetings", "site", "harness", "install"))
