# SPDX-License-Identifier: AGPL-3.0-only
"""The author's speaker models are private: nothing in this repository may download them from, or upload them to,
its own releases, and no weight file may be tracked. Public installs fetch only public upstream models
(suslik/deploy/meetings-models.sha256); the author's server names its own in a manifest kept outside the repository
(SUSLIK_MEETINGS_MODELS_LOCAL)."""
import fnmatch
import os
import re
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PINS = os.path.join(ROOT, "suslik", "deploy", "meetings-models.sha256")
WEIGHTS = ("*.onnx", "*.pt", "*.pth", "*.safetensors", "*.ckpt", "*.gguf", "*.tflite", "*.bin")
# Where a public model may come from: upstream projects, never this project's own repositories or releases.
PUBLIC_SOURCES = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/",)
# ...or our own release of an export of PUBLIC weights, made byte for byte by the script that checks it against the pin.
PUBLIC_EXPORTS = {"redimnet2plus_b6.onnx": ("https://github.com/jagajaga/suslik/releases/download/public-models-v1/",
                                            "suslik/meetings/server/tools/export_public_redimnet2plus.sh")}
# Files that ship, release or install something: a workflow, the installer, the deploy and the stack.
SHIPPING = re.compile(r"^(\.github/workflows/|install$|scripts/|suslik/deploy/|stack/|Makefile$)")
WEIGHT_RE = re.compile(r"\.(onnx|pt|pth|safetensors|ckpt|gguf|tflite)\b|\bmodels?-v\d")
RELEASE_RE = re.compile(r"gh release (upload|download|create)|releases/(download|tags|assets)|action-gh-release|"
                        r"upload-release-asset")


def tracked():
    r = subprocess.run(["git", "-C", ROOT, "ls-files", "-z"], capture_output=True)
    if r.returncode != 0:
        pytest.skip("not a git checkout")
    return [p for p in r.stdout.decode().split("\0") if p]


def pins():
    rows = []
    with open(PINS, encoding="utf-8") as f:
        for line in f:
            if line.strip() and not line.startswith("#"):
                rows.append(line.split())
    return rows


def test_no_weight_file_is_tracked():
    bad = [p for p in tracked() if any(fnmatch.fnmatchcase(os.path.basename(p), w) for w in WEIGHTS)]
    assert not bad, f"model weights must stay out of git: {bad}"


def test_every_pinned_model_is_public_upstream():
    rows = pins()
    assert rows, "a public install needs at least one speaker model"
    for row in rows:
        assert len(row) == 3, f"'sha256 name url': {row}"
        sha, name, url = row
        assert re.fullmatch(r"[0-9a-f]{64}", sha), row
        assert url.endswith("/" + name), row
        if name in PUBLIC_EXPORTS and not url.startswith(PUBLIC_SOURCES):
            prefix, script = PUBLIC_EXPORTS[name]
            assert url == prefix + name, f"{name}: only the public export's release"
            with open(os.path.join(ROOT, script), encoding="utf-8") as f:
                text = f.read()
            # the script builds from the public upstream and fails unless its result has exactly this pin
            assert "https://github.com/lab260ru/redimnet2-plus" in text and "meetings-models.sha256" in text
            assert re.search(r"^WEIGHTS_SHA=[0-9a-f]{64}$", text, re.M) and re.search(r"^COMMIT=[0-9a-f]{40}$", text, re.M)
            continue
        assert url.startswith(PUBLIC_SOURCES), \
            f"{name}: only public upstream models are pinned here; your own go in SUSLIK_MEETINGS_MODELS_LOCAL"


def test_public_installs_get_both_fused_models():
    assert sorted(row[1] for row in pins()) == ["nemo_en_titanet_large.onnx", "redimnet2plus_b6.onnx"]


def test_nothing_ships_or_fetches_a_model_through_this_projects_releases():
    hits = []
    for path in tracked():
        if not SHIPPING.match(path) or path.endswith("meetings-models.sha256"):
            continue
        try:
            text = open(os.path.join(ROOT, path), encoding="utf-8").read()
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if WEIGHT_RE.search(line) and (RELEASE_RE.search(line) or "jagajaga/" in line):
                hits.append(f"{path}:{n}: {line.strip()[:120]}")
    assert not hits, "a model asset moves through this project's releases:\n" + "\n".join(hits)


def test_the_old_private_release_is_named_nowhere():
    me = os.path.relpath(__file__, ROOT)
    tag = re.compile(r"(?<![\w-])models" + "-v1")      # the private release; public-models-v1 is the public export
    bad = [p for p in tracked() if p != me and tag.search(open(os.path.join(ROOT, p), "rb").read().decode("utf-8", "replace"))]
    assert not bad, bad


def test_deploy_fetches_only_from_the_pins_and_the_local_manifest():
    with open(os.path.join(ROOT, "suslik", "deploy", "deploy.sh"), encoding="utf-8") as f:
        text = f.read()
    assert "deploy/meetings-models.sha256" in text and "SUSLIK_MEETINGS_MODELS_LOCAL" in text
    assert "api.github.com/repos" not in text and "GITHUB_REPOSITORY" not in text


@pytest.mark.parametrize("pattern", WEIGHTS)
def test_the_publish_list_leaves_weights_out(pattern):
    with open(os.path.join(ROOT, "config", "publish-exclude.txt"), encoding="utf-8") as f:
        assert "-" + pattern in {line.strip() for line in f}
