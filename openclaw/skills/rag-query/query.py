#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""LightRAG query client for the OpenClaw ``rag-query`` skill (Phase 3).

Queries the user's existing LightRAG instance (document RAG over the Obsidian
vault) and prints a grounded answer plus its source citations. Standard library
only — the gateway image has python3 but no ``requests``/``jq``.

Verified LightRAG contract (recorded in HANDOFF.md):
    POST {LIGHTRAG_URL}/query
    header  X-API-Key: <key>
    body    {"query": "...", "param": {"mode": "hybrid"}}
    ->      {"response": "...",
             "references": [{"reference_id", "file_path", "content"}, ...]}

Config (host env, injected per skill turn via skills.entries["rag-query"].env):
    LIGHTRAG_URL       default http://host.docker.internal:9621
    LIGHTRAG_API_KEY   required

Every failure soft-fails: a clear one-line message on stderr and a non-zero
exit code, never a traceback that would derail the agent turn.
"""

import argparse
import json
import sys
import urllib.error
from urllib.request import Request, urlopen

DEFAULT_URL = "http://host.docker.internal:9621"
# LightRAG retrieval modes (semantic + graph). See LightRAG /query docs.
VALID_MODES = ("naive", "local", "global", "hybrid", "mix")


class RagConfigError(Exception):
    """Raised when required configuration (e.g. the API key) is absent."""


def resolve_config(env, url_override=None, key_override=None):
    """Resolve (url, api_key) from CLI overrides then env. Raises RagConfigError
    if no API key can be found."""
    url = (url_override or env.get("LIGHTRAG_URL") or DEFAULT_URL).rstrip("/")
    api_key = key_override or env.get("LIGHTRAG_API_KEY")
    if not api_key:
        raise RagConfigError("LIGHTRAG_API_KEY is not set")
    return url, api_key


def query_rag(query_text, mode="hybrid", *, url, api_key, timeout=30.0, top_k=None):
    """POST a query to LightRAG and return the parsed JSON dict.

    Raises urllib errors on transport/HTTP failures and ValueError on a
    non-JSON body. Callers (main) translate those into soft-fail messages.
    """
    base = url.rstrip("/")
    param = {"mode": mode}
    if top_k is not None:
        param["top_k"] = top_k
    payload = json.dumps({"query": query_text, "param": param}).encode("utf-8")
    req = Request(
        base + "/query",
        data=payload,
        method="POST",
        headers={
            "X-API-Key": api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"LightRAG returned a non-JSON response: {exc}") from exc


def format_result(data):
    """Render the answer plus deduplicated source citations for the agent.

    Sources are deduped by ``file_path`` (the human-meaningful citation), each
    annotated with the first LightRAG ``reference_id`` seen for that document.
    """
    if not isinstance(data, dict):
        data = {}
    response = (data.get("response") or "").strip()
    references = data.get("references") or []

    lines = [response if response else "(LightRAG returned no answer text.)", ""]

    seen = set()
    sources = []
    for ref in references:
        if not isinstance(ref, dict):
            continue
        file_path = ref.get("file_path") or "(unknown source)"
        if file_path in seen:
            continue
        seen.add(file_path)
        ref_id = ref.get("reference_id")
        sources.append(f"- [{ref_id}] {file_path}" if ref_id is not None else f"- {file_path}")

    if sources:
        lines.append("Sources:")
        lines.extend(sources)
    else:
        lines.append("(no sources returned)")
    return "\n".join(lines)


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="rag-query",
        description="Query the user's LightRAG document index and print a cited answer.",
    )
    parser.add_argument("query", nargs="+", help="The natural-language question.")
    parser.add_argument(
        "--mode",
        default="hybrid",
        help=f"Retrieval mode ({', '.join(VALID_MODES)}). Default: hybrid.",
    )
    parser.add_argument("--top-k", type=int, default=None, help="Max retrieved chunks.")
    parser.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout (s).")
    parser.add_argument("--url", default=None, help="Override LIGHTRAG_URL.")
    parser.add_argument("--api-key", default=None, help="Override LIGHTRAG_API_KEY.")
    return parser


def main(argv=None, env=None):
    import os

    env = os.environ if env is None else env
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse usage error -> soft, deterministic code
        return int(exc.code) if exc.code is not None else 2

    if args.mode not in VALID_MODES:
        print(
            f"⚠️ rag-query: invalid --mode '{args.mode}'. Valid: {', '.join(VALID_MODES)}",
            file=sys.stderr,
        )
        return 2

    try:
        url, api_key = resolve_config(env, args.url, args.api_key)
    except RagConfigError as exc:
        print(f"⚠️ rag-query not configured: {exc}", file=sys.stderr)
        return 1

    query_text = " ".join(args.query)
    try:
        data = query_rag(
            query_text, mode=args.mode, url=url, api_key=api_key,
            timeout=args.timeout, top_k=args.top_k,
        )
    except urllib.error.HTTPError as exc:
        print(f"⚠️ rag-query failed: HTTP {exc.code} from LightRAG", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 — soft-fail any transport/parse error
        print(f"⚠️ rag-query failed: {exc}", file=sys.stderr)
        return 1

    print(format_result(data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
