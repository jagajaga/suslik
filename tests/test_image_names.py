# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/image_names.py: a missing name goes back on exactly the image its container runs, and nothing else moves."""
import json
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import image_names  # noqa: E402

A, B, C = ("sha256:" + x * 64 for x in "abc")


class FakeDocker:
    """Containers {id: (project, name it was made from, image it runs, created)} and the names that exist."""

    def __init__(self, containers, names, tag_status=201):
        self.containers, self.names, self.tag_status, self.calls = containers, dict(names), tag_status, []

    def request(self, method, path, body=None, timeout=30):
        self.calls.append((method, path))
        u = urllib.parse.urlsplit(path)
        if method == "GET" and u.path == "/containers/json":
            want = json.loads(urllib.parse.parse_qs(u.query)["filters"][0])["label"][0].split("=", 1)[1]
            # the daemon's label filter; a container that lies about it is still checked by inspect
            return 200, [{"Id": cid} for cid, c in self.containers.items() if c[0] == want or cid.startswith("liar")]
        if method == "GET" and u.path.startswith("/containers/"):
            project, name, image, created = self.containers[u.path.split("/")[2]]
            return 200, {"Config": {"Image": name, "Labels": {"com.docker.compose.project": project}},
                         "Image": image, "Created": created}
        if method == "GET" and u.path.startswith("/images/"):
            name = urllib.parse.unquote(u.path[len("/images/"):-len("/json")])
            return (200, {"Id": self.names[name]}) if name in self.names else (404, {"message": "No such image"})
        if method == "POST" and u.path.endswith("/tag"):
            q = urllib.parse.parse_qs(u.query)
            if self.tag_status == 201:
                self.names[f"{q['repo'][0]}:{q['tag'][0]}"] = u.path.split("/")[2]
            return self.tag_status, None if self.tag_status == 201 else {"message": "refused"}
        raise AssertionError(f"unexpected call {method} {path}")


def test_a_missing_name_goes_back_on_the_image_its_container_runs_and_an_existing_one_stays():
    d = FakeDocker({"c1": ("std", "mybot/scheduler:latest", A, "2026-12-27"),
                    "c2": ("std", "mybot/suslik-gateway:latest", B, "2026-12-28"),
                    "c3": ("std", "mybot/graph-ui:latest", C, "2026-12-26")},
                   {"mybot/suslik-gateway:latest": B, "mybot/graph-ui:latest": A})
    said = []
    assert image_names.restore(d, "std", said.append) == ["mybot/scheduler:latest"]
    assert d.names["mybot/scheduler:latest"] == A
    assert d.names["mybot/graph-ui:latest"] == A, "a name that exists was moved"
    assert ("POST", f"/images/{A}/tag?repo=mybot%2Fscheduler&tag=latest") in d.calls
    assert len([c for c in d.calls if c[0] == "POST"]) == 1 and "mybot/scheduler:latest" in said[0]


def test_only_this_projects_containers_and_only_plain_names_count():
    d = FakeDocker({"c1": ("exp", "mybot/scheduler:latest", A, "2026-12-27"),
                    "liar": ("exp", "mybot/embedder:latest", A, "2026-12-27"),
                    "c3": ("std", B, B, "2026-12-27"),
                    "c4": ("std", "caddy:2@sha256:" + "d" * 64, C, "2026-12-27"),
                    "c5": ("std", "no-tag", C, "2026-12-27")}, {})
    assert image_names.restore(d, "std", lambda _: None) == []
    assert not [c for c in d.calls if c[0] == "POST"]


def test_the_newer_container_decides_when_one_name_was_given_to_two_images():
    d = FakeDocker({"old": ("std", "mybot/secrets-panel:latest", A, "2026-12-21T10:00:00Z"),
                    "new": ("std", "mybot/secrets-panel:latest", B, "2026-12-25T10:00:00Z")}, {})
    assert image_names.restore(d, "std", lambda _: None) == ["mybot/secrets-panel:latest"]
    assert d.names["mybot/secrets-panel:latest"] == B


def test_a_refused_tag_is_said_and_nothing_is_claimed():
    d = FakeDocker({"c1": ("std", "mybot/scheduler:latest", A, "x")}, {}, tag_status=403)
    said = []
    assert image_names.restore(d, "std", said.append) == []
    assert "could not be restored (403) refused" in said[0]


def test_without_a_project_nothing_is_asked():
    d = FakeDocker({}, {})
    assert image_names.restore(d, "", lambda _: None) == [] and d.calls == []


def test_the_command_never_fails_what_it_runs_before(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/no.sock")          # no daemon: quiet, compose says so
    assert image_names.main(["restore", "--project", "std"]) == 0 and capsys.readouterr().err == ""
    monkeypatch.setenv("DOCKER_HOST", "ftp://x")                              # anything else wrong: said
    assert image_names.main(["restore", "--project", "std"]) == 0
    assert "could not be checked (ValueError)" in capsys.readouterr().err
