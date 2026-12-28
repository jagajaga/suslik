#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Stand-ins for the two outside services the assistant talks to, for the install test:
a Telegram Bot API and an OpenAI-compatible chat endpoint. Stdlib only, one port.

    /bot<token>/<method>        Telegram: getMe, getUpdates (long poll), sendMessage, ... 
    /v1/chat/completions        the model: always answers REPLY (streamed or whole)
    /v1/models, /v1/embeddings  enough for clients that probe
    /v1/messages                Anthropic Messages with a JSON-schema output (the proactive jobs):
                                answers with JSON that fits the schema, built from the request; with a forced
                                tool (graphiti's extraction), a tool_use whose input fits the tool's schema, and
                                for graphiti's entity and edge steps the capitalised words of the episode and one
                                fact joining the first two, so a saved memory can be searched for. Every answer
                                carries the subscription's weekly rate-limit headers (set by /_ratelimit)
    /_inject   POST {"from_id": 1, "text": "ping"}   queue a message "sent to the bot"
    /_calls    GET                                   every Telegram call and model request so far
    /slack/api/<method>                          Slack's Web API for the add-ons' Slack reader (SLACK_API_ROOT): one
                                                 invented workspace, two channels and a DM; read methods only
    /_slack    POST {"channel": "C1", "text": "…"}   a new message in the fake workspace

The model has one script: a user message holding ADDON_CUE ("back up all the text in my Slack") is answered with a
call of the assistant's exec tool that runs the add-ons skill on the example folder put at ADDON_DIR, and the turn
after that tool's result with a sentence that names the proposal. Everything else is REPLY.
    /_ratelimit POST {"util": 0.3, "reset": 1795629600, "status": "allowed"}   the headers /v1/messages sends

Nothing here checks tokens or keys: it only records what arrived.
"""
import json
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPLY = "E2E-PONG from the stub model"
ADDON_CUE = "back up all the text in my Slack"
ADDON_DIR = "/tmp/e2e-addon-slack"
ADDON_DONE = "E2E-ADDON: proposed; open the Inbox item to approve it."
SLACK_TOKEN = "xoxp-e2e-fake-token"
SLACK_DAY = (int(time.time()) // 86400 - 1) * 86400 + 9 * 3600 + 15 * 60.0   # yesterday 09:15 UTC: inside the reader's first 30 days
SLACK = {"C1": [{"ts": f"{SLACK_DAY:.6f}", "user": "U1", "text": "Boat inspection moved to 11:00."},
                {"ts": f"{SLACK_DAY + 2820:.6f}", "user": "U2", "text": "Thanks, noted."}],
         "C2": [{"ts": f"{SLACK_DAY - 86400:.6f}", "user": "U2", "text": "Lake house keys are with Bella."}],
         "D1": [{"ts": f"{SLACK_DAY + 60:.6f}", "user": "U1", "text": "Note to self: renew the boat licence."}]}
SLACK_NAMES = {"U1": "Alex Example", "U2": "Bella Fictional"}
LOCK = threading.Condition()
UPDATES: list = []          # queued Telegram updates
CALLS: list = []            # {"kind": "telegram"|"llm", "method": ..., "params": {...}}
COUNTER = {"update": 1000, "message": 5000}
RATELIMIT = {"util": 0.30, "reset": int(time.time()) + 3 * 86400, "status": "allowed"}
EPISODE_TAGS = ("CURRENT MESSAGE", "CURRENT_MESSAGE", "TEXT", "JSON")


def telegram(method: str, params: dict) -> dict:
    now = int(time.time())
    if method == "getMe":
        return {"id": 4242, "is_bot": True, "first_name": "E2E Bot", "username": "e2e_install_bot",
                "can_join_groups": True, "can_read_all_group_messages": False, "supports_inline_queries": False}
    if method == "getUpdates":
        offset, wait = int(params.get("offset") or 0), min(int(params.get("timeout") or 0), 10)
        deadline = time.time() + wait
        with LOCK:
            while True:
                UPDATES[:] = [u for u in UPDATES if u["update_id"] >= offset]
                if UPDATES or time.time() >= deadline:
                    return list(UPDATES)
                LOCK.wait(max(0.05, deadline - time.time()))
    if method in ("sendMessage", "editMessageText", "sendMessageDraft"):
        COUNTER["message"] += 1
        chat = params.get("chat_id")
        return {"message_id": COUNTER["message"], "date": now, "text": str(params.get("text", "")),
                "chat": {"id": int(chat) if str(chat).lstrip("-").isdigit() else 0, "type": "private"},
                "from": {"id": 4242, "is_bot": True, "first_name": "E2E Bot"}}
    if method in ("getMyCommands", "getChatAdministrators"):
        return []
    if method == "getWebhookInfo":
        return {"url": "", "has_custom_certificate": False, "pending_update_count": 0}
    if method == "getChat":
        return {"id": int(params.get("chat_id") or 0), "type": "private"}
    return True


def inject(from_id: int, text: str) -> int:
    with LOCK:
        COUNTER["update"] += 1
        COUNTER["message"] += 1
        UPDATES.append({"update_id": COUNTER["update"], "message": {
            "message_id": COUNTER["message"], "date": int(time.time()), "text": text,
            "from": {"id": from_id, "is_bot": False, "first_name": "Tester", "language_code": "en"},
            "chat": {"id": from_id, "type": "private", "first_name": "Tester"}}})
        LOCK.notify_all()
        return COUNTER["update"]


def slack(method: str, params: dict, auth: str) -> dict:
    """Slack's Web API, read methods only (a write method is answered not_allowed and recorded)."""
    if auth != f"Bearer {SLACK_TOKEN}":
        return {"ok": False, "error": "invalid_auth"}
    if method == "auth.test":
        return {"ok": True, "team": "Demo Team", "user": "alex"}
    if method == "conversations.list":
        return {"ok": True, "channels": [{"id": "C1", "name": "general", "is_member": True},
                                         {"id": "C2", "name": "boats", "is_member": True, "is_private": True},
                                         {"id": "D1", "is_im": True, "user": "U1"}]}
    if method == "conversations.history":
        oldest = float(params.get("oldest") or 0)
        with LOCK:
            return {"ok": True, "messages": [m for m in SLACK.get(params.get("channel"), []) if float(m["ts"]) >= oldest]}
    if method == "conversations.replies":
        return {"ok": True, "messages": []}
    if method == "users.info":
        return {"ok": True, "user": {"profile": {"display_name": SLACK_NAMES.get(params.get("user"), "someone")}}}
    return {"ok": False, "error": "not_allowed"}


def addon_turn(params: dict):
    """The scripted turn of the add-ons e2e: (tool call, None), (None, text) or None for every other request. The call
    is made once per asking: when anything after the owner's message is the assistant's call or a tool's result, the
    turn ends with ADDON_DONE."""
    msgs = [m for m in params.get("messages", []) if isinstance(m, dict)]
    asked = [i for i, m in enumerate(msgs) if m.get("role") == "user" and ADDON_CUE in json.dumps(m)]
    if not asked:
        return None
    later = msgs[asked[-1] + 1:]
    if any(m.get("role") == "tool" or m.get("tool_calls") for m in later):
        return None, ADDON_DONE
    if any(m.get("role") == "assistant" for m in later):     # answered already: some later turn
        return None
    tools = [t.get("function", {}).get("name") for t in params.get("tools") or [] if isinstance(t, dict)]
    name = next((n for n in tools if n == "exec"), None) or next((n for n in tools if n and "exec" in n), None)
    if not name:
        return None
    cmd = (f"python3 /home/node/.openclaw/skills/addons/addons.py propose --dir {ADDON_DIR} --chat agent:main:main "
           "--note 'You asked me to back up the text of your Slack every day.'")
    return {"id": "call_e2e_addon", "type": "function", "function": {"name": name, "arguments": json.dumps({"command": cmd})}}, None


def fill(schema: dict, hint=None, ident: str = ""):
    """The smallest value that satisfies a JSON schema, with one courtesy: when the request's
    own payload (`hint`) is a list of objects carrying "id" or "cid", an array of objects with
    that key is answered item by item and affirmatively, so the caller's matching by id, its
    confidence threshold and its text are exercised."""
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), "null")
    if "enum" in schema:
        return schema["enum"][0]
    if kind == "object":
        props = schema.get("properties") or {}
        out = {k: fill(props[k], hint, ident) for k in (schema.get("required") or props)}
        if ident:
            for key, value in (("line", f"E2E-LINE {ident}"), ("text", f"E2E-TEXT {ident}"), ("is_promise", True),
                               ("keep", True), ("confidence", 0.9), ("due", ""), ("due_text", "")):
                if key in props:
                    out[key] = value
        return out
    if kind == "array":
        item = schema.get("items") or {}
        props = item.get("properties") or {}
        key = next((k for k in ("id", "cid") if k in props), "")
        rows = [x for x in hint if isinstance(x, dict) and key in x] if key and isinstance(hint, list) else []
        return [{**fill(item, None, str(x[key])), key: x[key]} for x in rows]
    return {"string": "", "integer": 0, "number": 0, "boolean": False}.get(kind)


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content or [] if isinstance(b, dict))


def _tagged(text: str, tag: str) -> str:
    m = re.search(rf"<{tag}>\s*(.*?)\s*</{tag}>", text, re.S)
    return m.group(1) if m else ""


def graphiti_tool(name: str, prompt: str):
    """graphiti's two steps that make a fact, answered from the prompt; None for any other tool."""
    episode = next((t for t in (_tagged(prompt, tag) for tag in EPISODE_TAGS) if t), "")
    if name == "ExtractedEntities":
        names = list(dict.fromkeys(re.findall(r"\b[A-Z][a-z]{2,}\b", episode)))[:3]
        return {"extracted_entities": [{"name": n, "entity_type_id": 0} for n in names]}
    if name == "ExtractedEdges":
        try:
            nodes = json.loads(_tagged(prompt, "ENTITIES") or "[]")
        except ValueError:
            nodes = []
        names = [n.get("name") for n in nodes if isinstance(n, dict) and n.get("name")]
        if len(names) < 2:
            return {"edges": []}
        return {"edges": [{"source_entity_name": names[0], "target_entity_name": names[1],
                           "relation_type": "MENTIONED_WITH", "fact": " ".join(episode.split())[:300],
                           "valid_at": None, "invalid_at": None}]}
    return None


def anthropic(params: dict) -> dict:
    tools = params.get("tools") or []
    forced = (params.get("tool_choice") or {}).get("name")
    tool = next((t for t in tools if isinstance(t, dict) and t.get("name") == forced), None)
    if tool:
        prompt = "".join(_text_of(m.get("content")) for m in params.get("messages", []) if isinstance(m, dict))
        answer = graphiti_tool(forced, prompt)
        if answer is None:
            answer = fill(tool.get("input_schema") or {})
        return {"id": "msg_e2e", "type": "message", "role": "assistant", "model": params.get("model") or "e2e-model",
                "content": [{"type": "tool_use", "id": "toolu_e2e", "name": forced, "input": answer}],
                "stop_reason": "tool_use", "usage": {"input_tokens": 10, "output_tokens": 5}}
    schema = ((params.get("output_config") or {}).get("format") or {}).get("schema") or {}
    user = "".join(m.get("content", "") for m in params.get("messages", [])
                   if isinstance(m, dict) and isinstance(m.get("content"), str))
    try:
        hint = json.loads(user)
    except ValueError:
        hint = None
    text = json.dumps(fill(schema, hint)) if schema else REPLY
    return {"id": "msg_e2e", "type": "message", "role": "assistant", "model": params.get("model") or "e2e-model",
            "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 5}}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _params(self) -> dict:
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        kind = self.headers.get("Content-Type", "")
        if raw and "json" in kind:
            try:
                body = json.loads(raw)
                if isinstance(body, dict):
                    query.update(body)
            except ValueError:
                pass
        elif raw and "urlencoded" in kind:
            query.update(dict(urllib.parse.parse_qsl(raw.decode("utf-8", "replace"))))
        elif raw:
            query["_raw_bytes"] = len(raw)
        return query

    def _json(self, obj, status: int = 200, headers=None) -> None:
        body = json.dumps(obj).encode()
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        params = self._params()
        if path == "/_calls":
            return self._json(CALLS)
        if path == "/_ratelimit":
            RATELIMIT.update({k: params[k] for k in ("util", "reset", "status") if k in params})
            return self._json(RATELIMIT)
        if path == "/_inject":
            return self._json({"update_id": inject(int(params["from_id"]), str(params["text"]))})
        if path.startswith("/slack/api/"):
            method = path.rsplit("/", 1)[-1]
            CALLS.append({"kind": "slack", "method": method, "params": {k: v for k, v in params.items() if k != "token"}})
            return self._json(slack(method, params, self.headers.get("Authorization", "")))
        if path == "/_slack":
            with LOCK:
                lst = SLACK.setdefault(str(params.get("channel") or "C1"), [])
                ts = max([float(m["ts"]) for m in lst] or [SLACK_DAY]) + 60
                lst.append({"ts": f"{ts:.6f}", "user": "U1", "text": str(params.get("text") or "")})
            return self._json({"ok": True, "ts": f"{ts:.6f}"})
        if path.startswith("/bot"):
            method = path.rsplit("/", 1)[-1]
            if method != "getUpdates":
                CALLS.append({"kind": "telegram", "method": method, "params": params})
            return self._json({"ok": True, "result": telegram(method, params)})
        if path.endswith("/v1/messages"):
            auth = self.headers.get("Authorization", "")
            CALLS.append({"kind": "llm", "method": "messages", "params": {
                "model": params.get("model"), "system": str(params.get("system", ""))[:120],
                "tool": (params.get("tool_choice") or {}).get("name"),
                # how it was authorised, never the secret itself
                "auth": "bearer" if auth.startswith("Bearer ") else ("api-key" if self.headers.get("x-api-key") else ""),
                "beta": self.headers.get("anthropic-beta", "")}})
            return self._json(anthropic(params), headers={
                "anthropic-ratelimit-unified-7d-utilization": f"{float(RATELIMIT['util']):.2f}",
                "anthropic-ratelimit-unified-7d-reset": str(int(RATELIMIT["reset"])),
                "anthropic-ratelimit-unified-status": str(RATELIMIT["status"])})
        if path.endswith("/models"):
            return self._json({"object": "list", "data": [{"id": "e2e-model", "object": "model"}]})
        if path.endswith("/embeddings"):
            return self._json({"object": "list", "data": [{"object": "embedding", "index": 0, "embedding": [0.0] * 1536}],
                               "model": "stub", "usage": {"prompt_tokens": 1, "total_tokens": 1}})
        if path.endswith("/chat/completions"):
            last = [m for m in params.get("messages", []) if isinstance(m, dict) and m.get("role") == "user"][-1:]
            turn = addon_turn(params)
            CALLS.append({"kind": "llm", "method": "chat.completions", "params": {
                "model": params.get("model"), "stream": bool(params.get("stream")),
                "tools": len(params.get("tools") or []), "last_user": json.dumps(last)[:400],
                "roles": [m.get("role") for m in params.get("messages", []) if isinstance(m, dict)][-6:],
                "tool_result": next((str(m.get("content"))[:300] for m in reversed(params.get("messages", []))
                                     if isinstance(m, dict) and m.get("role") == "tool"), ""),
                **({"addon": "tool" if turn[0] else "done"} if turn else {})}})
            base = {"id": "chatcmpl-e2e", "created": int(time.time()), "model": params.get("model") or "e2e-model"}
            usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
            call, text = turn if turn else (None, REPLY)
            if not params.get("stream"):
                msg = {"role": "assistant", "content": None, "tool_calls": [call]} if call else {"role": "assistant", "content": text}
                return self._json({**base, "object": "chat.completion", "usage": usage, "choices": [
                    {"index": 0, "finish_reason": "tool_calls" if call else "stop", "message": msg}]})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            chunk = {**base, "object": "chat.completion.chunk"}
            steps = ((({"role": "assistant", "content": None, "tool_calls": [dict(call, index=0)]}, None), ({}, "tool_calls"))
                     if call else (({"role": "assistant", "content": ""}, None), ({"content": text}, None), ({}, "stop")))
            for delta, finish in steps:
                event = {**chunk, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")
            self.wfile.write(b"data: " + json.dumps({**chunk, "choices": [], "usage": usage}).encode() + b"\n\n")
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            self.close_connection = True
            return None
        CALLS.append({"kind": "other", "method": f"{self.command} {path}", "params": {}})
        return self._json({"error": "not mocked"}, 404)

    do_GET = do_POST = _serve

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8099
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
