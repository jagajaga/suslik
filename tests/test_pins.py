# SPDX-License-Identifier: AGPL-3.0-only
"""Everything third-party is pinned by version and digest (scripts/pins.py, docs/DEVELOPMENT.md)."""
import importlib.util
import os
import re

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("pins", os.path.join(ROOT, "scripts", "pins.py"))
pins = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pins)


def test_references_split_into_name_tag_and_digest():
    d = "sha256:" + "a" * 64
    assert pins.split(f"ghcr.io/x/y:2026.10.2@{d}") == ("ghcr.io/x/y", "2026.10.2", d)
    assert pins.split("caddy:2.8") == ("caddy", "2.8", "") and pins.split("caddy") == ("caddy", "", "")
    assert pins.version_of(f"tailscale/tailscale:v1.104.1@{d}") == "1.104.1"
    assert pins.version_of("zepai/knowledge-graph-mcp:1.0.2-standalone") == "1.0.2"
    assert pins.defaults("${A:-${B:-x}/y:${C:-1}}") == "x/y:1" and pins.defaults("${A}/y") == "${A}/y"


def test_every_third_party_image_has_a_version_tag_and_a_digest():
    found = pins.image_pins()
    assert len(found) >= 20
    assert pins.unpinned() == []
    for p in found:
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", p["digest"]), p
        assert re.search(r"\d+\.\d+", p["tag"]), p


def test_one_image_has_one_digest_per_tag():
    """Two files pinning the same tag must mean the same bytes."""
    seen = {}
    for p in pins.image_pins():
        assert seen.setdefault((p["name"], p["tag"]), p["digest"]) == p["digest"], p


def test_a_reference_without_a_digest_or_on_a_moving_tag_is_reported(tmp_path):
    (tmp_path / "stack").mkdir()
    (tmp_path / "stack" / "compose.yml").write_text(
        "services:\n  a:\n    image: caddy:2.8\n  b:\n    image: tailscale/tailscale:latest@sha256:" + "b" * 64 + "\n"
        "  c:\n    build:\n      context: ./c\n      args:\n        X_BASE: ${X:-alpine:3.20.1@sha256:" + "c" * 64 + "}\n"
        "    image: ${IMAGE_PREFIX:-mybot}/c:${IMAGE_TAG:-latest}\n", encoding="utf-8")
    (tmp_path / "c").mkdir()
    (tmp_path / "c" / "Dockerfile").write_text(
        "ARG X_BASE=alpine:3.20.0@sha256:" + "c" * 64 + "\nFROM ${X_BASE} AS one\nFROM one\nFROM python:3.12\n", encoding="utf-8")
    problems = "\n".join(pins.unpinned(str(tmp_path)))
    assert "caddy:2.8 — no @sha256 digest" in problems
    assert "tailscale/tailscale:latest@" in problems and "no version tag" in problems
    assert "python:3.12 — no @sha256 digest" in problems
    assert "X_BASE default differs from c/Dockerfile:1" in problems
    assert "mybot" not in problems and ": one " not in problems
    assert [m["name"] for m in pins.build_matrix(str(tmp_path))] == ["c"]


def test_the_line_reader_agrees_with_a_yaml_parser():
    yaml = pytest.importorskip("yaml")
    with open(os.path.join(ROOT, pins.COMPOSE), encoding="utf-8") as f:
        real = yaml.safe_load(f)["services"]
    mine = pins.compose_services()
    assert set(mine) == set(real)
    for name, svc in real.items():
        assert mine[name].get("image") == svc.get("image"), name
        assert mine[name]["profiles"] == (svc.get("profiles") or []), name
        build = svc.get("build")
        assert bool(mine[name]["build"]) == bool(build), name
        if build:
            assert mine[name]["build"]["context"] == build["context"].removeprefix("./"), name
            assert {k: v for k, (v, _) in mine[name]["build"]["args"].items()} == {
                k: str(v) for k, v in (build.get("args") or {}).items()}, name


def test_the_build_matrix_covers_every_dockerfile_of_the_public_tree():
    built = {os.path.normpath(os.path.join(m["context"], m["dockerfile"])) for m in pins.build_matrix()}
    # the A/B feeder image and the first host's browser image belong to its own compose file (the
    # first host's LinkedIn MCP image is built from files outside this repository)
    # the examples of the owner's own modules are his to build (tests/test_owner_modules.py)
    assert {d for d in pins.dockerfiles() if not d.startswith(pins.OWN_PROJECTS + pins.NOT_OURS)} - built <= {
        "graphiti-feeder/Dockerfile.anthropic", "openclaw-browser/Dockerfile"}
    # the graph's MCP server and feeders run graphiti-core patched for Memgraph, built here
    assert "graphiti/memgraph/Dockerfile" in built
    # the Suslik server's two images are built by suslik/deploy/deploy.sh, and their bases are pinned
    assert {d for d in pins.dockerfiles() if d.startswith(pins.OWN_PROJECTS)} == {
        "suslik/Dockerfile", "suslik/meetings/server/Dockerfile", "suslik/photo-plan/Dockerfile"}
    assert len({m["name"] for m in pins.build_matrix()}) == len(pins.build_matrix())


def test_downloads_carry_a_checksum_for_both_architectures():
    by_name = {d["name"]: d for d in pins.downloads()}
    assert set(by_name) >= {"rclone", "bridge"}
    assert "tdl" not in by_name          # built from its Go module, which go.sum pins (telegram-backup/tools/tdl)
    for name in ("rclone",):
        assert set(by_name[name]["sums"]) == {"amd64", "arm64"}, name
        assert all(re.fullmatch(r"[0-9a-f]{64}", v) for v in by_name[name]["sums"].values())
    assert re.fullmatch(r"[0-9a-f]{40}", by_name["bridge"]["sums"]["commit"])


def test_update_check_reads_its_pinned_versions_from_the_tree():
    versions = pins.pinned_versions()
    assert set(versions) >= {"openclaw", "memgraph", "caddy", "authelia", "couchdb", "graphiti", "tailscale"}
    assert all(re.fullmatch(r"\d+(\.\d+)+", v) for v in versions.values()), versions


def test_an_image_built_from_another_repository_is_not_in_the_build_matrix(tmp_path):
    # a build context named by a variable (the meetings server: MEETINGS_SERVER_DIR) or outside the tree
    (tmp_path / "stack").mkdir()
    (tmp_path / "stack" / "compose.yml").write_text(
        "services:\n  m:\n    build:\n      context: ${MEETINGS_SERVER_DIR:-../suslik-gateway/meetings/server}\n"
        "    image: ${IMAGE_PREFIX:-mybot}/m:${IMAGE_TAG:-latest}\n"
        "  o:\n    build:\n      context: ../other\n    image: mybot/o:latest\n"
        "  c:\n    build:\n      context: ./c\n    image: mybot/c:latest\n", encoding="utf-8")
    (tmp_path / "c").mkdir()
    (tmp_path / "c" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    assert [m["name"] for m in pins.build_matrix(str(tmp_path))] == ["c"]


# ── pins.py verify: what a registry answers, and what that means ────────────────────────────────

D_OLD, D_NEW = "sha256:" + "1" * 64, "sha256:" + "2" * 64


class _Registry:
    """A fake urlopen: `script` maps a URL (without query) to a list of answers, one per request:
    (status, headers) or an exception. The last answer repeats."""

    def __init__(self, script):
        self.script, self.seen = script, []

    def __call__(self, req, timeout=None):
        import email.message
        import io
        import urllib.error
        url = req.full_url.split("?")[0]
        self.seen.append((req.get_method(), url, req.get_header("Authorization")))
        answers = self.script[url]
        ans = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(ans, Exception):
            raise ans
        status, headers, body = (*ans, b"")[:3]
        msg = email.message.Message()
        for k, v in headers.items():
            msg[k] = v
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "x", msg, io.BytesIO(b""))
        resp = io.BytesIO(body)
        resp.status, resp.headers = status, msg
        return resp


ECR = "https://public.ecr.aws/v2/docker/library/python/manifests/3.12.15-slim-trixie"
HUB = "https://registry-1.docker.io/v2/library/caddy/manifests/2.11.7"


def test_registry_names_map_to_their_hosts():
    assert pins.registry_of("caddy") == ("registry-1.docker.io", "library/caddy")
    assert pins.registry_of("memgraph/memgraph") == ("registry-1.docker.io", "memgraph/memgraph")
    assert pins.registry_of("docker.io/library/python") == ("registry-1.docker.io", "library/python")
    assert pins.registry_of("public.ecr.aws/docker/library/python") == ("public.ecr.aws", "docker/library/python")
    assert pins.registry_of("ghcr.io/openclaw/openclaw") == ("ghcr.io", "openclaw/openclaw")


def test_a_rate_limited_registry_is_asked_again_with_backoff_and_its_retry_after():
    reg = _Registry({ECR: [(429, {"Retry-After": "7"}), (503, {}), (200, {"Docker-Content-Digest": D_OLD})]})
    slept = []
    assert pins.resolve(f"public.ecr.aws/docker/library/python:3.12.15-slim-trixie@{D_OLD}",
                        opener=reg, sleep=slept.append) == D_OLD
    assert len(reg.seen) == 3 and all(m == "HEAD" for m, _, _ in reg.seen)
    assert 7 <= slept[0] < 8 and 4 <= slept[1] < 5          # Retry-After wins over 2 s; then 2 * 2 s


def test_the_anonymous_token_dance():
    token = "https://auth.docker.io/token"
    reg = _Registry({
        HUB: [(401, {"WWW-Authenticate": f'Bearer realm="{token}",service="registry.docker.io",'
                                          'scope="repository:library/caddy:pull"'}),
              (200, {"Docker-Content-Digest": D_NEW})],
        token: [(200, {}, b'{"token": "t0k"}')],
    })
    assert pins.resolve(f"caddy:2.11.7@{D_OLD}", opener=reg, sleep=lambda s: None) == D_NEW
    assert reg.seen[-1] == ("HEAD", HUB, "Bearer t0k")


def test_a_digest_is_computed_from_the_manifest_when_the_registry_names_none():
    body = b'{"schemaVersion": 2}'
    import hashlib
    reg = _Registry({HUB: [(200, {}), (200, {}, body)]})
    assert pins.resolve("caddy:2.11.7", opener=reg, sleep=lambda s: None) == "sha256:" + hashlib.sha256(body).hexdigest()
    assert [m for m, _, _ in reg.seen] == ["HEAD", "GET"]


def _verify(answers):
    """verify() over fake answers per reference: a digest, or an exception to raise."""
    lines = []

    def resolver(ref):
        a = answers[ref]
        if isinstance(a, Exception):
            raise a
        return a
    return pins.verify(answers, resolver=resolver, out=lines.append), lines


def test_verify_moved_and_vanished_tags_fail_a_silent_registry_only_warns(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    same, moved = f"caddy:2.11.7@{D_OLD}", f"memgraph/memgraph:3.14.0@{D_OLD}"
    silent = f"public.ecr.aws/docker/library/python:3.12.15-slim-trixie@{D_OLD}"
    rc, lines = _verify({same: D_OLD, silent: pins.Unanswered("HTTP 429")})
    assert rc == 0 and any(l.startswith("WARNING public.ecr.aws/docker/library/python") for l in lines)
    assert lines[-1] == "pins: 1 unchanged, 0 moved, 0 gone, 1 not answered"
    rc, lines = _verify({same: D_OLD, moved: D_NEW, silent: pins.Unanswered("HTTP 429")})
    assert rc == 1 and any(l.startswith("MOVED   memgraph/memgraph:3.14.0") for l in lines)
    rc, lines = _verify({same: D_OLD, moved: pins.TagGone("memgraph/memgraph:3.14.0 is not there")})
    assert rc == 1 and any(l.startswith("GONE") for l in lines)
    # nothing answered: nothing was checked, so that is not a pass
    rc, _ = _verify({silent: pins.Unanswered("timeout")})
    assert rc == 1


def test_verify_warnings_are_annotations_on_github(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    rc, lines = _verify({f"caddy:2.11.7@{D_OLD}": D_OLD,
                         f"public.ecr.aws/docker/library/python:3.12.15-slim-trixie@{D_OLD}": pins.Unanswered("HTTP 429")})
    assert rc == 0 and lines[0].startswith("::warning title=pin not verified::public.ecr.aws/")


def test_a_registry_that_never_answers_is_unanswered_after_every_attempt():
    reg = _Registry({HUB: [(429, {})]})
    slept = []
    with pytest.raises(pins.Unanswered):
        pins.resolve("caddy:2.11.7", opener=reg, sleep=slept.append)
    assert len(reg.seen) == pins.ATTEMPTS and len(slept) == pins.ATTEMPTS - 1
    reg = _Registry({HUB: [(404, {})]})
    with pytest.raises(pins.TagGone):
        pins.resolve("caddy:2.11.7", opener=reg, sleep=slept.append)
    assert len(reg.seen) == 1                                  # "no such tag" is an answer: no retry


def test_photo_geometry_is_a_separate_offline_build():
    from pathlib import Path
    import yaml

    root = Path(pins.ROOT, "suslik/photo-plan")
    service = yaml.safe_load((root / "compose.yml").read_text())["services"]["geometry"]
    assert (root / service["build"] / "Dockerfile").is_file()
    assert service["network_mode"] == "none"
    assert service["read_only"] and service["cap_drop"] == ["ALL"]
    assert not service.get("ports")
    assert [v["target"] for v in service["volumes"]] == ["/run/vision"]
