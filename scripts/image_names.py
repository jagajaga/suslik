#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Gives a container's image its name back when the name is gone but the image is still there.

The stack's services are started from names (mybot/scheduler:latest, mybot/suslik-gateway:latest, ...), and so are
the add-on sandboxes (CX_IMAGE). A `docker image prune -a` run by hand can take those names away while the containers
keep running on the images. Nothing looks broken until the next start: compose cannot find the name and tries to
pull or build it, and every add-on run fails with "No such image". (2026-12-29: one prune took 15 names, and the
add-ons stopped until the names were put back by hand.)

restore() puts each missing name back on exactly the image the container runs, for this compose project's
containers only. It never moves a name that exists, never pulls or builds, and never touches another project.
scripts/stack calls it before compose starts anything, and the add-on runner calls it when its sandbox image is
missing. Inside the scheduler the calls go through the Docker proxy, which allows this one kind of tag
(Policy.name_restore_ok).

  image_names.py restore [--project NAME]   (default: COMPOSE_PROJECT_NAME) says what it restored on stderr
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import sys
import urllib.parse

PROJECT_LABEL = "com.docker.compose.project"


class _Unix(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("docker", timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


class Client:
    """The Docker API at DOCKER_HOST (unix:// or tcp://), with the request() of connectors_run.Docker."""

    def __init__(self, host: str = ""):
        u = urllib.parse.urlsplit(host or os.environ.get("DOCKER_HOST") or "unix:///var/run/docker.sock")
        if u.scheme == "unix":
            self._unix, self._addr = u.path, None
        elif u.scheme == "tcp" and u.hostname:
            self._unix, self._addr = None, (u.hostname, u.port or 2375)
        else:
            raise ValueError("DOCKER_HOST must be tcp://host:port or unix:///path")

    def request(self, method: str, path: str, body=None, timeout: float = 30):
        conn = _Unix(self._unix, timeout) if self._unix else http.client.HTTPConnection(*self._addr, timeout=timeout)
        try:
            data = json.dumps(body).encode() if body is not None else None
            conn.request(method, path, body=data, headers={"Content-Type": "application/json"} if data else {})
            r = conn.getresponse()
            raw = r.read()
            try:
                return r.status, (json.loads(raw) if raw else None)
            except ValueError:
                return r.status, None
        finally:
            conn.close()


def split_name(name: str) -> tuple[str, str] | None:
    """('mybot/scheduler', 'latest') for a plain repository:tag; None for an id, a digest or no tag."""
    if not name or name.startswith("sha256:") or "@" in name:
        return None
    repo, sep, tag = name.rpartition(":")
    if not sep or not repo or "/" in tag:
        return None
    return repo, tag


def wanted(docker, project: str) -> dict[str, str]:
    """{name: image id} for this project's containers whose name is missing. When two containers were made from one
    name and now run different images, the newer container's image gets it (the name pointed there last)."""
    filters = urllib.parse.quote(json.dumps({"label": [f"{PROJECT_LABEL}={project}"]}))
    status, listed = docker.request("GET", f"/containers/json?all=1&filters={filters}")
    if status != 200 or not isinstance(listed, list):
        return {}
    newest: dict[str, tuple[str, str]] = {}
    for c in listed:
        if not isinstance(c, dict) or not c.get("Id"):
            continue
        status, info = docker.request("GET", f"/containers/{c['Id']}/json")
        if status != 200 or not isinstance(info, dict):
            continue
        if (info.get("Config") or {}).get("Labels", {}).get(PROJECT_LABEL) != project:
            continue
        name, image = (info.get("Config") or {}).get("Image") or "", info.get("Image") or ""
        if not split_name(name) or not image.startswith("sha256:"):
            continue
        created = str(info.get("Created") or "")
        if name not in newest or created > newest[name][0]:
            newest[name] = (created, image)
    out = {}
    for name, (_, image) in newest.items():
        status, _ = docker.request("GET", f"/images/{urllib.parse.quote(name, safe='/:')}/json")
        if status == 404:
            out[name] = image
    return out


def restore(docker, project: str, say=lambda line: print(line, file=sys.stderr)) -> list[str]:
    """Puts every missing name of this project's containers back on its image; the names it restored."""
    done = []
    if not project:
        return done
    for name, image in sorted(wanted(docker, project).items()):
        repo, tag = split_name(name)
        query = urllib.parse.urlencode({"repo": repo, "tag": tag})
        status, data = docker.request("POST", f"/images/{image}/tag?{query}")
        if status in (200, 201):
            done.append(name)
            say(f"image-names: {name} was missing; it names {image[7:19]} again, the image its container runs")
        else:
            note = (data or {}).get("message", "") if isinstance(data, dict) else ""
            say(f"image-names: {name} could not be restored ({status}) {str(note)[:160]}")
    return done


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("restore")
    r.add_argument("--project", default=os.environ.get("COMPOSE_PROJECT_NAME", ""))
    args = ap.parse_args(argv)
    try:
        restore(Client(), args.project)
    except (FileNotFoundError, ConnectionRefusedError):
        pass  # no daemon to ask: what runs next says so itself
    except (OSError, ValueError, http.client.HTTPException) as e:
        # Never in the way of what was asked: a start goes on, and says why nothing was restored.
        print(f"image-names: the names could not be checked ({type(e).__name__})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
