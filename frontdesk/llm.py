# SPDX-License-Identifier: AGPL-3.0-only
"""desk-llm (docs/CIRCLES.md §4, §12a): the parser's front, with no data and no key.

One read-only mount, keys/desk-llm/, holding its bearers: `core.bearer` (what desk-core presents) and `proxy.bearer`
(what it presents to desk-llm-proxy). One network, `desk-llm`. Two routes, the parse's and the draft's (ROUTES), each
checking only its body's fields. Each request runs in a fresh worker process (`python3 -I -m llm --worker <path>`),
which forwards the body to the same path of the proxy unchanged and exits, so nothing one request leaves
in memory reaches the next. It reads, writes and holds nothing else. What it reads is SETTINGS, below; `python3 -m
llm --check` is its health check (exit 0 when its listener answers; it starts nothing).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))    # run with -I: only the image's own modules
import fdhttp as H  # noqa: E402

WORKER_TIMEOUT_S = 90

SETTINGS = {
    "env": {
        "DESK_LLM_KEYS": {"required": False, "default": "/keys", "about": "its bearers' directory (read-only)"},
        "LLM_LISTEN": {"required": True, "default": None, "about": "its listener, on `desk-llm` (host:port)"},
        "PROXY_URL": {"required": True, "default": None, "about": "desk-llm-proxy, on `desk-llm`"},
    },
    "files": {
        "core_bearer": {"under": "DESK_LLM_KEYS", "path": "core.bearer", "when": "LLM_LISTEN",
                        "about": "what desk-core presents"},
        "proxy_bearer": {"under": "DESK_LLM_KEYS", "path": "proxy.bearer", "when": "PROXY_URL",
                         "about": "what desk-llm presents to desk-llm-proxy"},
    },
}
# the worker's own environment, set by the server for each request and nothing a compose file gives
WORKER_ENV = ("PROXY_URL", "PROXY_BEARER_FILE")


# each route's body, exactly these fields, forwarded unchanged to the same path of the proxy
ROUTES = {"/v1/parse": {"text_obj", "signature"},
          "/v1/draft": {"text_obj", "signature", "rows", "manifest", "hisdays", "parse"}}


def worker(path: str = "/v1/parse") -> int:
    req = json.loads(sys.stdin.read())
    proxy = os.environ["PROXY_URL"].rstrip("/") + path
    with open(os.environ["PROXY_BEARER_FILE"], encoding="ascii") as f:
        bearer = f.read().strip()
    status, out = H.call(proxy, "POST", req, bearer=bearer, timeout=WORKER_TIMEOUT_S - 5)
    sys.stdout.write(json.dumps({"status": status, "body": out}))
    return 0


def router(proxy_url: str, proxy_bearer_file: str) -> H.Router:
    r = H.Router()

    def forward(req):
        body, path = req["body"], req["path"]
        if not isinstance(body, dict) or set(body) != ROUTES[path]:
            raise H.HttpError(400, "fields")
        env = {"PROXY_URL": proxy_url, "PROXY_BEARER_FILE": proxy_bearer_file, "PATH": "/usr/bin:/bin",
               "PYTHONPATH": os.path.dirname(os.path.abspath(__file__))}
        try:
            p = subprocess.run([sys.executable, "-I", os.path.abspath(__file__), "--worker", path],
                               input=json.dumps(body), capture_output=True, text=True, timeout=WORKER_TIMEOUT_S, env=env)
            out = json.loads(p.stdout)
        except (subprocess.TimeoutExpired, ValueError) as e:
            raise H.HttpError(502, "worker") from e
        return out["status"], out["body"]
    for path in ROUTES:
        r.add("POST", path, forward)
    return r


def check() -> int:
    """`--check`: the listener answers, or 1. Starts no server."""
    return H.check_listener(*H.own_listen(SETTINGS, "LLM_LISTEN"))


def main() -> None:
    host, port = H.own_listen(SETTINGS, "LLM_LISTEN")
    H.serve(router(H.setting(SETTINGS, "PROXY_URL"), H.setting_file(SETTINGS, "proxy_bearer")), host, port,
            H.read_bearer(H.setting_file(SETTINGS, "core_bearer")), "desk-llm")
    H._log("desk-llm: listening")
    import threading
    threading.Event().wait()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"] and len(sys.argv) == 3 and sys.argv[2] in ROUTES:
        sys.exit(worker(sys.argv[2]))
    if sys.argv[1:] == ["--check"]:
        sys.exit(check())
    main()
