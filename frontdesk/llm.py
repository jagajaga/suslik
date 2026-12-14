# SPDX-License-Identifier: AGPL-3.0-only
"""desk-llm (docs/CIRCLES.md §4, §12a): the parser's front, with no data and no key.

One read-only mount, keys/desk-llm/, holding its bearers: `core.bearer` (what desk-core presents) and `proxy.bearer`
(what it presents to desk-llm-proxy). One network, `desk-llm`. Each request runs in a fresh worker process
(`python3 -I -m llm --worker`), which forwards the body to the proxy unchanged and exits, so nothing one request leaves
in memory reaches the next. It reads, writes and holds nothing else.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))    # run with -I: only the image's own modules
import fdhttp as H  # noqa: E402

WORKER_TIMEOUT_S = 90


def worker() -> int:
    req = json.loads(sys.stdin.read())
    proxy = os.environ["PROXY_URL"].rstrip("/") + "/v1/parse"
    with open(os.environ["PROXY_BEARER_FILE"], encoding="ascii") as f:
        bearer = f.read().strip()
    status, out = H.call(proxy, "POST", req, bearer=bearer, timeout=WORKER_TIMEOUT_S - 5)
    sys.stdout.write(json.dumps({"status": status, "body": out}))
    return 0


def router(proxy_url: str, proxy_bearer_file: str) -> H.Router:
    r = H.Router()

    def parse(req):
        body = req["body"]
        if not isinstance(body, dict) or set(body) != {"text_obj", "signature"}:
            raise H.HttpError(400, "fields")
        env = {"PROXY_URL": proxy_url, "PROXY_BEARER_FILE": proxy_bearer_file, "PATH": "/usr/bin:/bin",
               "PYTHONPATH": os.path.dirname(os.path.abspath(__file__))}
        try:
            p = subprocess.run([sys.executable, "-I", os.path.abspath(__file__), "--worker"], input=json.dumps(body),
                               capture_output=True, text=True, timeout=WORKER_TIMEOUT_S, env=env)
            out = json.loads(p.stdout)
        except (subprocess.TimeoutExpired, ValueError) as e:
            raise H.HttpError(502, "worker") from e
        return out["status"], out["body"]
    r.add("POST", "/v1/parse", parse)
    return r


def main() -> None:
    keys = H.env("DESK_LLM_KEYS", "/keys")
    host, port = H.listen_addr(H.env("LLM_LISTEN", "0.0.0.0:8791"))
    H.serve(router(H.env("PROXY_URL"), os.path.join(keys, "proxy.bearer")), host, port,
            H.read_bearer(os.path.join(keys, "core.bearer")), "desk-llm")
    H._log("desk-llm: listening")
    import threading
    threading.Event().wait()


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        sys.exit(worker())
    main()
