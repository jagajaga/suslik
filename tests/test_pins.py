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
        build = svc.get("build")
        assert bool(mine[name]["build"]) == bool(build), name
        if build:
            assert mine[name]["build"]["context"] == build["context"].removeprefix("./"), name
            assert {k: v for k, (v, _) in mine[name]["build"]["args"].items()} == {
                k: str(v) for k, v in (build.get("args") or {}).items()}, name


def test_the_build_matrix_covers_every_dockerfile_of_the_public_tree():
    built = {os.path.join(m["context"], m["dockerfile"]) for m in pins.build_matrix()}
    # the A/B feeder image, the first host's browser image and its Memgraph-capable Graphiti image
    # (docs/MEMGRAPH.md; new installs stay on Neo4j) belong to its own compose file
    assert {d for d in pins.dockerfiles() if not d.startswith(pins.OWN_PROJECTS)} - built <= {
        "graphiti-feeder/Dockerfile.anthropic", "openclaw-browser/Dockerfile", "graphiti/memgraph/Dockerfile"}
    # the Suslik server's two images are built by suslik/deploy/deploy.sh, and their bases are pinned
    assert {d for d in pins.dockerfiles() if d.startswith(pins.OWN_PROJECTS)} == {
        "suslik/Dockerfile", "suslik/meetings/server/Dockerfile"}
    assert len({m["name"] for m in pins.build_matrix()}) == len(pins.build_matrix())


def test_downloads_carry_a_checksum_for_both_architectures():
    by_name = {d["name"]: d for d in pins.downloads()}
    assert set(by_name) >= {"rclone", "tdl", "bridge"}
    for name in ("rclone", "tdl"):
        assert set(by_name[name]["sums"]) == {"amd64", "arm64"}, name
        assert all(re.fullmatch(r"[0-9a-f]{64}", v) for v in by_name[name]["sums"].values())
    assert re.fullmatch(r"[0-9a-f]{40}", by_name["bridge"]["sums"]["commit"])


def test_update_check_reads_its_pinned_versions_from_the_tree():
    versions = pins.pinned_versions()
    assert set(versions) >= {"openclaw", "neo4j", "caddy", "authelia", "couchdb", "graphiti", "tailscale"}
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
