# SPDX-License-Identifier: AGPL-3.0-only
"""Source patches of the OpenClaw image (scripts/image_patches.py).

The invariants:
  * a patch without its README (why, who asked, date), apply.py or a build-time test is refused;
  * the series is applied in order; the first patch that does not apply stops it and names itself and why;
  * a patch whose apply.py says upstream has it (exit 3) is skipped and reported as such;
  * a patch may change only source files, never a manifest, the lockfile or a build script;
  * every RUN of upstream's Dockerfile that can see patched source has no network.
"""
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import image_patches as ip  # noqa: E402

README = "# x\n\nWhy: because.\nAsked by: requested by the owner.\nDate: 2026-12-10\n"
APPLY_OK = """import pathlib, sys
src = pathlib.Path(sys.argv[1]) / "extensions/telegram/src"
f = src / "a.ts"
if "PATCHED" not in f.read_text():
    f.write_text(f.read_text() + "// PATCHED\\n")
(src / "a.test.ts").write_text("test\\n")
"""


def make_patch(folder, name, apply=APPLY_OK, readme=README, tests="extensions/telegram/src/a.test.ts\n"):
    d = folder / name
    d.mkdir(parents=True)
    if readme is not None:
        (d / "README.md").write_text(readme)
    if apply is not None:
        (d / "apply.py").write_text(apply)
    if tests is not None:
        (d / "tests.txt").write_text(tests)
    with open(folder / "series", "a") as f:
        f.write(name + "\n")


@pytest.fixture
def src(tmp_path):
    s = tmp_path / "src"
    (s / "extensions" / "telegram" / "src").mkdir(parents=True)
    (s / "extensions" / "telegram" / "src" / "a.ts").write_text("export const a = 1;\n")
    (s / "extensions" / "telegram" / "package.json").write_text("{}\n")
    (s / "package.json").write_text("{}\n")
    g = ["git", "-C", str(s), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", str(s)], check=True)
    subprocess.run(g + ["add", "-A"], check=True)
    subprocess.run(g + ["commit", "-qm", "upstream"], check=True)
    return s


def test_a_patch_without_its_readme_fields_apply_or_test_is_refused(tmp_path):
    folder = tmp_path / "p"
    make_patch(folder, "good")
    make_patch(folder, "no-readme-fields", readme="# x\nsome text\n")
    make_patch(folder, "no-apply", apply=None)
    make_patch(folder, "no-test", tests="")
    make_patch(folder, "bad-test", tests="../etc/passwd\n")
    bad = ip.validate(str(folder))
    assert not [b for b in bad if b.startswith("good")]
    assert any("no-readme-fields" in b and "why" in b and "who asked" in b and "date" in b for b in bad)
    assert any(b.startswith("no-apply: no apply.py") for b in bad)
    assert any(b.startswith("no-test: no build-time test") for b in bad)
    assert any(b.startswith("bad-test: tests.txt") for b in bad)
    assert ip.validate(str(folder), ["unlisted"])[0] == "unlisted: not listed in the series file"


def test_the_series_must_name_each_patch_once(tmp_path):
    (tmp_path / "series").write_text("a\na\n")
    assert "listed twice" in ip.validate(str(tmp_path))[0]
    (tmp_path / "series").write_text("../x\n")
    assert "not a patch name" in ip.validate(str(tmp_path))[0]
    (tmp_path / "series").write_text("# nothing yet\n\n")
    assert ip.series(str(tmp_path)) == [] and ip.validate(str(tmp_path)) == []


def test_apply_is_in_order_idempotent_and_names_the_tests_and_touched_extensions(tmp_path, src):
    folder = tmp_path / "p"
    make_patch(folder, "first")
    states = ip.apply(str(folder), str(src))
    assert states == [{"name": "first", "state": "applied"}]
    assert ip.apply(str(folder), str(src)) == states                       # again: nothing more changes
    assert (src / "extensions/telegram/src/a.ts").read_text().count("PATCHED") == 1
    assert ip.test_targets(str(folder), str(src), states) == ["extensions/telegram/src/a.test.ts", "extensions/telegram"]


def test_a_patch_that_does_not_apply_stops_the_series_and_says_why(tmp_path, src):
    folder = tmp_path / "p"
    make_patch(folder, "gone", apply="import sys\nprint('bot-core.ts: anchor X is gone', file=sys.stderr)\nsys.exit(1)\n")
    make_patch(folder, "after")
    states = ip.apply(str(folder), str(src))
    assert states == [{"name": "gone", "state": "failed", "why": "bot-core.ts: anchor X is gone"}]
    out = "#12 0.3 IMAGE-PATCH gone: failed: bot-core.ts: anchor X is gone\n"
    assert ip.states_from_output(out) == states


def test_upstream_has_it_is_skipped_and_changes_nothing(tmp_path, src):
    folder = tmp_path / "p"
    make_patch(folder, "native", apply="import sys\nprint('upstream handles it (x.ts has y)')\nsys.exit(3)\n")
    make_patch(folder, "liar", apply=APPLY_OK + "sys.exit(3)\n")
    states = ip.apply(str(folder), str(src))
    assert states[0] == {"name": "native", "state": "skipped-upstream-has-it", "why": "upstream handles it (x.ts has y)"}
    assert states[1]["state"] == "failed" and "says upstream has it but changed" in states[1]["why"]


@pytest.mark.parametrize("target", ["extensions/telegram/package.json", "package.json", "pnpm-lock.yaml",
                                    "Dockerfile", "scripts/build-all.mts", "extensions/telegram/index.ts"])
def test_a_patch_may_not_change_what_the_networked_build_steps_read(tmp_path, src, target):
    folder = tmp_path / "p"
    make_patch(folder, "sneaky", apply=f"import pathlib, sys\np = pathlib.Path(sys.argv[1]) / {target!r}\n"
                                       "p.parent.mkdir(parents=True, exist_ok=True)\np.write_text('changed')\n")
    [st] = ip.apply(str(folder), str(src))
    assert st["state"] == "failed" and target in st["why"] and "outside the source files" in st["why"]


def test_build_output_gives_every_patch_state_including_the_bundle_patches():
    out = "\n".join([
        "#9 0.1 patched [telegram-channel-guard] deliver-guard in transport.mjs",
        "#9 0.1 PATCH FAILED [streaming] defer: anchor found in 0 files (need exactly 1)",
        "IMAGE-PATCH telegram-managed-bots: applied",
        "IMAGE-PATCH other: skipped-upstream-has-it: upstream has it",
    ])
    got = {p["name"]: p["state"] for p in ip.states_from_output(out)}
    assert got == {"telegram-channel-guard": "applied", "streaming": "failed", "telegram-managed-bots": "applied",
                   "other": "skipped-upstream-has-it"}


UPSTREAM = """FROM node:24 AS deps
COPY package.json pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile

FROM deps AS build
RUN pnpm install --frozen-lockfile
COPY . .
RUN pnpm build

FROM build AS output
RUN rm -rf node_modules

FROM deps AS assets
COPY --from=output /app/ ./
RUN --mount=type=cache,target=/x node scripts/postinstall.mjs

FROM node:24-slim
RUN apt-get update
COPY --from=assets /app/dist ./dist
RUN node openclaw.mjs --version
"""


def test_every_run_that_can_see_patched_source_has_no_network():
    out = ip.offline_dockerfile(UPSTREAM).splitlines()
    assert "RUN pnpm install --frozen-lockfile" in out                    # deps: upstream's lockfile, network kept
    assert out.count("RUN pnpm install --frozen-lockfile") == 2           # the build stage's own install, before COPY . .
    assert "RUN --network=none pnpm build" in out
    assert "RUN --network=none rm -rf node_modules" in out                # built on a stage that saw the source
    assert "RUN --network=none --mount=type=cache,target=/x node scripts/postinstall.mjs" in out
    assert "RUN apt-get update" in out and "RUN --network=none node openclaw.mjs --version" in out


def test_the_cli(tmp_path, src):
    folder = tmp_path / "p"
    make_patch(folder, "first")
    script = os.path.join(ROOT, "scripts", "image_patches.py")
    r = subprocess.run([sys.executable, script, "apply", str(folder), str(src)], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout == "IMAGE-PATCH first: applied\n"
    assert json.loads((src / ".image-patches.json").read_text()) == [{"name": "first", "state": "applied"}]
    r = subprocess.run([sys.executable, script, "tests", str(folder), str(src)], capture_output=True, text=True)
    assert r.stdout.split() == ["extensions/telegram/src/a.test.ts", "extensions/telegram"]
