# SPDX-License-Identifier: AGPL-3.0-only
"""What a pull request's CI runs (scripts/ci-changes.py) and the shards of the unit tests
(tests/conftest.py): nothing a change can break is skipped, and every test runs in one shard."""
import glob
import importlib.util
import os
import subprocess
import sys

import conftest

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


def test_code_runs_both_pythons():
    assert plan("graph-tools/engine.py")["pythons"] == ["3.11", "3.12"]
    assert plan("tests/test_pins.py")["pythons"] == ["3.11", "3.12"]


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
    assert keys == {"pythons", "shards", "gateway", "meetings", "compose", "go", "setup", "harness", "install", "images"}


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
