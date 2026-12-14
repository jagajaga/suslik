# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/image_reuse.py: an upstream build reuses an image's digest only when nothing it is built from changed,
and builds every image whose context, Dockerfile, build arguments, platforms or recipe did (images.yml)."""
import importlib.util
import json
import os
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("image_reuse_t", os.path.join(ROOT, "scripts", "image_reuse.py"))
ir = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ir)
images_lock = ir.images_lock

PREFIX = "ghcr.io/someone/suslik"
PLATFORMS = "linux/amd64,linux/arm64"
NOW = 1_800_000_000
PY = "python:3.12.16-slim-trixie@sha256:" + "a" * 64
PY_NEW = "python:3.12.16-slim-trixie@sha256:" + "b" * 64

COMPOSE = """services:
  alpha:
    build:
      context: ./alpha
      args:
        BASE_IMAGE: {base}
    image: ${{IMAGE_PREFIX:-mybot}}/alpha:${{IMAGE_TAG:-latest}}
  beta:
    build:
      context: ./beta
    image: ${{IMAGE_PREFIX:-mybot}}/beta:${{IMAGE_TAG:-latest}}
  memgraph:
    image: memgraph/memgraph:3.1.0@sha256:{mg}
"""


def _write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, mode)


@pytest.fixture(params=["git", "plain"])
def tree(tmp_path, request):
    """A small stack: two images built from ./alpha and ./beta, a third-party one, a recipe, a file elsewhere."""
    t = str(tmp_path / "tree")
    _write(f"{t}/stack/compose.yml", COMPOSE.format(base=PY, mg="c" * 64))
    _write(f"{t}/alpha/Dockerfile", f"ARG BASE_IMAGE={PY}\nFROM ${{BASE_IMAGE}}\nCOPY app.py /app/\n")
    _write(f"{t}/alpha/app.py", "print('alpha')\n")
    _write(f"{t}/alpha/lib/util.py", "X = 1\n")
    _write(f"{t}/beta/Dockerfile", f"FROM {PY}\nCOPY . /app/\n")
    _write(f"{t}/beta/run.sh", "#!/bin/sh\necho beta\n", 0o755)
    _write(f"{t}/.github/workflows/images.yml", "name: images\n")
    _write(f"{t}/scripts/ci-scan-gate.py", "# gate\n")
    _write(f"{t}/README.md", "hello\n")
    if request.param == "git":
        subprocess.run(["git", "init", "-q", t], check=True)
        subprocess.run(["git", "-C", t, "add", "-A"], check=True)
        subprocess.run(["git", "-C", t, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-qm", "x"],
                       check=True)
    return t


def _digest(n):
    return "sha256:" + format(n, "x").rjust(64, "0")


def _release(root, platforms=PLATFORMS, now=NOW, prefix=PREFIX):
    """What a first build publishes: every image built, its digest in images.lock, its hash in images.inputs."""
    current = ir.inputs(platforms, root)
    plan = ir.decide(current, prefix, now)
    assert plan.build == sorted(current) and not plan.reuse
    lock = images_lock.parse("".join(f"{n} {prefix}/{n}@{_digest(i + 1)}\n" for i, n in enumerate(sorted(current))))
    return lock, ir.parse_inputs(ir.render_inputs(plan.record))


def _again(root, lock, record, platforms=PLATFORMS, now=NOW + 3600, exists=lambda ref: True, prefix=PREFIX):
    return ir.decide(ir.inputs(platforms, root), prefix, now, lock, record, exists)


def test_the_tree_builds_the_two_images_and_not_the_third_party_one(tree):
    assert sorted(ir.inputs(PLATFORMS, tree)) == ["alpha", "beta"]


# The guarantee that makes an upstream build fast: an image whose inputs did not change is never built again.
def test_an_unchanged_image_is_reused_and_never_rebuilt(tree):
    lock, record = _release(tree)
    _write(f"{tree}/README.md", "changed outside every build context\n")
    plan = _again(tree, lock, record)
    assert plan.build == []
    assert plan.reuse == {"alpha": lock.ref("alpha"), "beta": lock.ref("beta")}
    assert plan.record == record                                   # each keeps the time its digest was built
    assert set(plan.why.values()) == {"unchanged: reused"}


def _change_alpha_file(t):
    _write(f"{t}/alpha/app.py", "print('alpha 2')\n")


def _add_alpha_file(t):
    _write(f"{t}/alpha/lib/new.py", "Y = 2\n")


def _remove_alpha_file(t):
    os.remove(f"{t}/alpha/lib/util.py")


def _chmod_alpha_file(t):
    os.chmod(f"{t}/alpha/app.py", 0o755)


def _alpha_dockerfile(t):
    _write(f"{t}/alpha/Dockerfile", f"ARG BASE_IMAGE={PY}\nFROM ${{BASE_IMAGE}}\nCOPY app.py /srv/\n")


def _alpha_base_digest(t):
    # the pinned base moves: compose's build argument and the Dockerfile's default together (scripts/pins.py check)
    _write(f"{t}/stack/compose.yml", COMPOSE.format(base=PY_NEW, mg="c" * 64))
    _write(f"{t}/alpha/Dockerfile", f"ARG BASE_IMAGE={PY_NEW}\nFROM ${{BASE_IMAGE}}\nCOPY app.py /app/\n")


def _alpha_build_arg_only(t):
    _write(f"{t}/stack/compose.yml", COMPOSE.format(base=PY_NEW, mg="c" * 64))


def _beta_base_in_dockerfile(t):
    _write(f"{t}/beta/Dockerfile", f"FROM {PY_NEW}\nCOPY . /app/\n")


def _beta_dockerignore(t):
    _write(f"{t}/beta/.dockerignore", "run.sh\n")


# The other half: a change to anything an image is built from builds it, and never reuses the old digest.
@pytest.mark.parametrize("change, rebuilt", [
    (_change_alpha_file, {"alpha"}), (_add_alpha_file, {"alpha"}), (_remove_alpha_file, {"alpha"}),
    (_chmod_alpha_file, {"alpha"}), (_alpha_dockerfile, {"alpha"}), (_alpha_base_digest, {"alpha"}),
    (_alpha_build_arg_only, {"alpha"}), (_beta_base_in_dockerfile, {"beta"}), (_beta_dockerignore, {"beta"}),
    # the recipe that builds, labels and scans every image
    (lambda t: _write(f"{t}/.github/workflows/images.yml", "name: images\n# changed\n"), {"alpha", "beta"}),
    (lambda t: _write(f"{t}/scripts/ci-scan-gate.py", "# stricter gate\n"), {"alpha", "beta"}),
])
def test_a_changed_image_is_rebuilt_and_never_reused(tree, change, rebuilt):
    lock, record = _release(tree)
    change(tree)
    plan = _again(tree, lock, record)
    assert set(plan.build) == rebuilt
    assert not set(plan.reuse) & rebuilt
    assert set(plan.reuse) == {"alpha", "beta"} - rebuilt
    for name in rebuilt:
        assert plan.record[name].hash != record[name].hash and plan.record[name].built == NOW + 3600
        assert plan.why[name] == "changed"


def test_other_platforms_build_every_image(tree):
    lock, record = _release(tree)                                   # amd64 and arm64: an upstream build
    plan = _again(tree, lock, record, platforms="linux/amd64")      # amd64 only: an experimental build
    assert plan.build == ["alpha", "beta"] and not plan.reuse
    assert ir.inputs("linux/arm64,linux/amd64", tree) == ir.inputs(PLATFORMS, tree)   # the order does not count


def test_a_digest_older_than_a_week_is_built_again_from_the_nightly_refreshed_cache(tree):
    lock, record = _release(tree)
    week = ir.MAX_AGE_DAYS * 86400
    assert _again(tree, lock, record, now=NOW + week).build == []
    plan = _again(tree, lock, record, now=NOW + week + 1)
    assert plan.build == ["alpha", "beta"] and plan.record["alpha"].built == NOW + week + 1
    assert plan.why["alpha"] == f"built more than {ir.MAX_AGE_DAYS} days ago"


def test_a_digest_the_registry_no_longer_serves_is_built_again(tree):
    lock, record = _release(tree)
    asked = []

    def exists(ref):
        asked.append(ref)
        return "/beta@" not in ref
    plan = _again(tree, lock, record, exists=exists)
    assert plan.build == ["beta"] and plan.reuse == {"alpha": lock.ref("alpha")}
    assert sorted(asked) == sorted([lock.ref("alpha"), lock.ref("beta")])


def test_nothing_is_reused_from_another_registry_or_without_an_earlier_release(tree):
    lock, record = _release(tree, prefix="ghcr.io/other/suslik")
    assert _again(tree, lock, record).build == ["alpha", "beta"]
    assert ir.decide(ir.inputs(PLATFORMS, tree), PREFIX, NOW, lock, None).build == ["alpha", "beta"]
    assert ir.decide(ir.inputs(PLATFORMS, tree), PREFIX, NOW, None, record).build == ["alpha", "beta"]


def test_a_new_image_is_built(tree):
    lock, record = _release(tree)
    del record["beta"]
    assert _again(tree, lock, record).build == ["beta"]
    lock2 = images_lock.parse(f"alpha {lock.ref('alpha')}\n")
    record2 = ir.parse_inputs(ir.render_inputs({"alpha": record["alpha"]}))
    assert _again(tree, lock2, record2).build == ["beta"]


def test_images_inputs_round_trips_and_is_strict():
    rec = {"a": ir.Recorded("1" * 64, NOW), "b-2": ir.Recorded("f" * 64, NOW - 5)}
    assert ir.parse_inputs(ir.render_inputs(rec)) == rec
    for bad in ("", "a 123 1800000000\n", f"a {'1' * 64}\n", f"A {'1' * 64} {NOW}\n",
                f"a {'1' * 64} {NOW}\na {'2' * 64} {NOW}\n"):
        with pytest.raises(ValueError):
            ir.parse_inputs(bad)


def test_images_inputs_must_name_exactly_the_images_of_the_lock():
    lock = f"a {PREFIX}/a@{_digest(1)}\nb {PREFIX}/b@{_digest(2)}\n"
    ir.check(f"a {'1' * 64} {NOW}\nb {'2' * 64} {NOW}\n", lock)
    with pytest.raises(ValueError, match="different images: b"):
        ir.check(f"a {'1' * 64} {NOW}\n", lock)


def test_the_plan_command_writes_the_digests_as_the_build_job_does_and_builds_the_rest(tree, tmp_path, monkeypatch, capsys):
    lock, record = _release(tree, now=NOW)
    prev = tmp_path / "prev"
    prev.mkdir()
    (prev / "images.lock").write_text("# lock\n" + "".join(f"{n} {lock.ref(n)}\n" for n in sorted(lock.images)))
    (prev / "images.inputs").write_text(ir.render_inputs(record))
    _change_alpha_file(tree)
    monkeypatch.setattr(ir, "registry_has", lambda ref: True)
    args = ["plan", "--root", tree, "--platforms", PLATFORMS, "--image-prefix", PREFIX, "--previous", str(prev),
            "--digests", str(tmp_path / "reused"), "--inputs", str(tmp_path / "images.inputs"), "--now", str(NOW + 60)]
    assert ir.main(args) == 0
    out, err = capsys.readouterr()
    assert [i["name"] for i in json.loads(out)] == ["alpha"]
    assert "alpha: changed" in err and "beta: unchanged: reused" in err
    assert os.listdir(tmp_path / "reused") == ["beta"]
    assert (tmp_path / "reused" / "beta").read_text() == f"beta {lock.ref('beta')}\n"
    new = ir.parse_inputs((tmp_path / "images.inputs").read_text())
    assert new["beta"] == record["beta"] and new["alpha"].built == NOW + 60
    # the reused digest and the one the build job will record make an images.lock, and images.inputs goes with it
    (tmp_path / "reused" / "alpha").write_text(f"alpha {PREFIX}/alpha@{_digest(99)}\n")
    made = images_lock.make(str(tmp_path / "reused"))
    ir.check((tmp_path / "images.inputs").read_text(), made)
    # without an earlier release: every image, and a record of all of them
    shutil.rmtree(tmp_path / "reused")
    assert ir.main(args[:6] + args[8:]) == 0
    assert [i["name"] for i in json.loads(capsys.readouterr().out)] == ["alpha", "beta"]
    assert not os.listdir(tmp_path / "reused")


def test_every_image_of_this_tree_has_its_own_stable_hash():
    first, second = ir.inputs(PLATFORMS), ir.inputs(PLATFORMS)
    assert first == second and set(first) == {i["name"] for i in ir.pins.build_matrix(ROOT)}
    assert len(set(first.values())) == len(first)
    assert all(len(h) == 64 for h in first.values())
