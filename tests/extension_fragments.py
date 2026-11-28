# SPDX-License-Identifier: AGPL-3.0-only
"""Test helper: an extension's compose fragment as compose hands it to the Docker API (POST /containers/create), so
the docker proxy's extension policy is checked against the fragment itself rather than a hand-written body. Covers the
keys the extension shape uses; a key it does not know is an error, so a fragment cannot slip past by using one."""
import re

import yaml

_VAR = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)(?::?[-?]([^}]*))?\}")
_SIZE = {"b": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}
KNOWN = {"image", "profiles", "labels", "user", "read_only", "tmpfs", "cap_drop", "cap_add", "security_opt", "restart",
         "mem_limit", "cpus", "pids_limit", "networks", "volumes", "secrets", "healthcheck", "environment", "group_add",
         "ports"}


def load(text: str, env: dict) -> dict:
    """The fragment with ${VAR}, ${VAR:-default} filled from `env` (compose's interpolation)."""
    return yaml.safe_load(_VAR.sub(lambda m: env.get(m.group(1)) or (m.group(2) or ""), text))


def _size(v) -> int:
    v = str(v).strip().lower()
    return int(float(v[:-1]) * _SIZE[v[-1]]) if v[-1] in _SIZE else int(v)


def _labels(raw) -> dict:
    if isinstance(raw, list):
        return dict(str(x).split("=", 1) for x in raw)
    return {str(k): str(v) for k, v in (raw or {}).items()}


def create_body(doc: dict, name: str, project: str) -> dict:
    """The create body of service `name` of the fragment `doc` in compose project `project`."""
    svc = doc["services"][name]
    unknown = set(svc) - KNOWN
    if unknown:
        raise ValueError(f"keys the helper does not model: {sorted(unknown)}")
    nets = list(svc.get("networks") or [])
    hc = {"ReadonlyRootfs": svc.get("read_only") is True, "CapDrop": list(svc.get("cap_drop") or []),
          "CapAdd": list(svc.get("cap_add") or []), "SecurityOpt": list(svc.get("security_opt") or []),
          "NetworkMode": f"{project}_{nets[0]}" if nets else "", "Binds": [], "Mounts": []}
    if svc.get("group_add"):
        hc["GroupAdd"] = [str(g) for g in svc["group_add"]]
    if svc.get("ports"):
        hc["PortBindings"] = {str(p): [{}] for p in svc["ports"]}
    if svc.get("restart"):
        hc["RestartPolicy"] = {"Name": svc["restart"]}
    if "mem_limit" in svc:
        hc["Memory"] = _size(svc["mem_limit"])
    if "cpus" in svc:
        hc["NanoCpus"] = int(float(svc["cpus"]) * 1_000_000_000)
    if "pids_limit" in svc:
        hc["PidsLimit"] = int(svc["pids_limit"])
    tmpfs = {}
    for t in svc.get("tmpfs") or []:
        path, _, opts = str(t).partition(":")
        tmpfs[path] = opts
    if tmpfs:
        hc["Tmpfs"] = tmpfs
    for v in svc.get("volumes") or []:
        parts = str(v).split(":")
        hc["Binds"].append(":".join(parts) if len(parts) == 3 else f"{parts[0]}:{parts[1]}:rw")
    for s in svc.get("secrets") or []:
        hc["Mounts"].append({"Type": "bind", "Source": doc["secrets"][s]["file"], "Target": f"/run/secrets/{s}",
                             "ReadOnly": True})
    env = svc.get("environment") or {}
    body = {"Image": svc.get("image", ""), "User": str(svc.get("user", "")),
            "Labels": {**_labels(svc.get("labels")), "com.docker.compose.project": project,
                       "com.docker.compose.service": name, "com.docker.compose.oneoff": "False"},
            "Env": [f"{k}={v}" for k, v in env.items()] if isinstance(env, dict) else list(env),
            "NetworkingConfig": {"EndpointsConfig": {f"{project}_{n}": {} for n in nets}}, "HostConfig": hc}
    if svc.get("healthcheck"):
        body["Healthcheck"] = {"Test": list(svc["healthcheck"].get("test") or [])}
    return body
