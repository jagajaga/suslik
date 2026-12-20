# SPDX-License-Identifier: AGPL-3.0-only
"""A promotion exposes exactly one release's locked indexes, with no tag lookup on the source."""
import hashlib
from pathlib import Path
import subprocess
import sys
from unittest.mock import call, Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import promote_images as publish

NAMES = [entry["name"] for entry in publish.images_lock.pins.build_matrix()]
DIGESTS = {name: "sha256:" + hashlib.sha256(name.encode()).hexdigest() for name in NAMES}
LOCK = "".join(f"{name} ghcr.io/jagajaga/suslik/{name}@{digest}\n" for name, digest in DIGESTS.items())


def assets(path, lock=LOCK):
    (path / "images.lock").write_text(lock)
    (path / "SHA256SUMS").write_text(f"{'a' * 64}  setup.sh\n{hashlib.sha256(lock.encode()).hexdigest()}  images.lock\n")


@pytest.fixture
def registry(monkeypatch, tmp_path):
    assets(tmp_path)
    run = Mock()
    inspect = Mock(side_effect=[d for d in DIGESTS.values() for _ in range(2)])
    monkeypatch.setattr(publish.subprocess, "run", run)
    monkeypatch.setattr(publish, "anonymous_digest", inspect)
    return run, inspect


def test_only_the_lock_is_copied_and_checked_by_tag_and_digest(registry, tmp_path):
    run, inspect = registry
    publish.promote("v1.0.10", "v1.0.9", tmp_path)
    assert run.call_args_list == [
        call(["docker", "buildx", "imagetools", "create", "--prefer-index=false", "--tag",
              f"ghcr.io/jagajaga/suslik-stable:{name}-v1.0.10",
              f"ghcr.io/jagajaga/suslik/{name}@{digest}"], check=True)
        for name, digest in DIGESTS.items()]
    assert inspect.call_args_list == [call(ref) for name, d in DIGESTS.items() for ref in (f"{name}-v1.0.10", d)]


@pytest.mark.parametrize("tag", ["exp-123", "v1.0.10-alpha", "v1.0.10\n", "v1.0.8", "v1.0.9"])
def test_historical_and_experimental_tags_are_refused_before_any_copy(registry, tmp_path, tag):
    with pytest.raises(ValueError):
        publish.promote(tag, "v1.0.9", tmp_path)
    registry[0].assert_not_called()


@pytest.mark.parametrize("lock", [LOCK.replace("jagajaga/suslik", "jagajaga/other"),
                                   LOCK.replace("@sha256:", ":latest@sha256:"),
                                   LOCK + f"other ghcr.io/jagajaga/suslik/other@sha256:{'a' * 64}\n",
                                   LOCK.split("\n", 1)[1], LOCK + LOCK])
def test_malformed_or_untrusted_lock_copies_nothing(registry, tmp_path, lock):
    assets(tmp_path, lock)
    with pytest.raises(ValueError):
        publish.promote("v2.0.0", "v1.0.9", tmp_path)
    registry[0].assert_not_called()


@pytest.mark.parametrize("checksum", ["", "wrong  images.lock\n", "duplicate"])
def test_missing_wrong_or_duplicate_checksum_copies_nothing(registry, tmp_path, checksum):
    sums = tmp_path / "SHA256SUMS"
    sums.write_text(sums.read_text() * 2 if checksum == "duplicate" else checksum)
    with pytest.raises(ValueError, match="checksum"):
        publish.promote("v2.0.0", "v1.0.9", tmp_path)
    registry[0].assert_not_called()


def test_failed_copy_stops_promotion(registry, tmp_path):
    run, inspect = registry
    run.side_effect = subprocess.CalledProcessError(1, ["docker"])
    with pytest.raises(subprocess.CalledProcessError):
        publish.promote("v2.0.0", "v1.0.9", tmp_path)
    inspect.assert_not_called()


@pytest.mark.parametrize("error", ["wrong", PermissionError()])
def test_anonymous_pull_must_work_and_match(registry, tmp_path, error):
    run, inspect = registry
    inspect.side_effect = [DIGESTS[NAMES[0]], error]
    with pytest.raises((ValueError, PermissionError)):
        publish.promote("v2.0.0", "v1.0.9", tmp_path)
    assert run.call_count == 1


def test_public_check_hashes_the_index_without_runner_credentials(monkeypatch):
    from io import BytesIO

    monkeypatch.setenv("GH_TOKEN", "runner")
    index = b'{"schemaVersion":2, "manifests":[]}'
    get = Mock(side_effect=[BytesIO(b'{"token":"public"}'), BytesIO(index)])
    monkeypatch.setattr(publish.urllib.request, "urlopen", get)
    assert publish.anonymous_digest("db-v1.0.10") == "sha256:" + hashlib.sha256(index).hexdigest()
    token, manifest = get.call_args_list
    assert token.args[0] == "https://ghcr.io/token?service=ghcr.io&scope=repository:jagajaga/suslik-stable:pull"
    assert manifest.args[0].full_url == "https://ghcr.io/v2/jagajaga/suslik-stable/manifests/db-v1.0.10"
    assert manifest.args[0].get_header("Authorization") == "Bearer public"
