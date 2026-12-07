# SPDX-License-Identifier: AGPL-3.0-only
"""What a pull request's CI runs (scripts/ci-changes.py) and the shards of the unit tests
(tests/conftest.py): nothing a change can break is skipped, and every test runs in one shard."""
import glob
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
    assert p["pythons"] == ["3.12"] and ran(p) == set()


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


def test_a_moved_file_s_old_path_only_adds_jobs():
    paths = ["suslik/test/a.js", "suslik/src/a.js", "suslik/meetings/a.py", "docs/a.md", "graph-tools/a.py", "setup/a.ts",
             "stack/compose.yml", "telegram-backup/tools/a.go", "tests/setup-e2e/a.mjs", "Makefile", "scripts/pins.py", "a.py"]
    for new in paths:
        for old in paths:
            one, both = gateway_plan(new), gateway_plan(new, old)
            assert ran(one) <= ran(both) and set(one["pythons"]) <= set(both["pythons"]), (old, new)
            assert both["harness"] or not one["harness"], (old, new)
            assert one["shards"] == both["shards"], (old, new)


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


def test_a_pull_request_runs_the_newest_python_and_main_runs_both():
    assert plan("graph-tools/engine.py")["pythons"] == ["3.12"]
    assert plan("tests/test_pins.py")["pythons"] == ["3.12"]
    for f in sorted(cc.PYTHON_FILES):
        assert plan(f)["pythons"] == ["3.11", "3.12"], f
    assert cc.plan(None, IMAGES)["pythons"] == ["3.11", "3.12"]


def test_an_image_context_change_builds_that_image_and_runs_the_install():
    p = plan("graph-tools/engine.py")
    assert [i["name"] for i in p["images"]] == ["graph-tools"] and p["install"]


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
        assert {"gateway", "meetings", "compose", "go", "setup"} <= ran(plan(f)), f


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
              ".github/workflows/test.yml"):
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
    assert keys == {"pythons", "shards", "gateway", "meetings", "compose", "go", "setup", "harness", "install", "images", "visual"}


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


# The setup page's pictures (setup/e2e/visual.spec.mjs): a pull request pictures the screens its changes draw, plus the
# smoke screens; the look, the layout, the suite and anything not mapped picture every screen; main pictures all.
def _states():
    with open(os.path.join(ROOT, "setup", "e2e", "visual.spec.mjs"), encoding="utf-8") as f:
        text = f.read()
    body = text[text.index("const STATES = {"):text.index("\n};\n", text.index("const STATES = {"))]
    return set(re.findall(r"^  '?([a-z][a-z-]*)'?: ", body, re.M))


def test_the_visual_plan_names_only_screens_the_suite_has():
    states = _states()
    assert {"hero", "done", "cloud", "keys-open"} <= states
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


def test_the_look_the_layout_the_suite_and_main_picture_every_screen():
    for f in ("setup/style.css", "suslik/assets/look.css", "setup/src/main.js", "setup/src/ui.js", "setup/index.html",
              "setup/build.mjs", "setup/vendor/coaurora/src/gl.js", "setup/e2e/visual.spec.mjs",
              "setup/e2e/playwright.config.mjs", "setup/e2e/mock/providers.mjs", "scripts/ci-browsers.sh",
              ".github/workflows/setup.yml", "setup/src/a-new-module.js"):
        assert plan(f)["visual"] == "all", f
    assert plan("setup/src/mac.js", "setup/style.css")["visual"] == "all"
    assert cc.plan(None, IMAGES)["visual"] == "all"
