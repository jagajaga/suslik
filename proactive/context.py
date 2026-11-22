# SPDX-License-Identifier: AGPL-3.0-only
"""Per-person context for the brief and the nudges: last chat, last recorded meeting, graph summary.

Facts are gathered deterministically; the LLM only condenses them into one line per person.
"""
import json
import subprocess
from collections import defaultdict, deque

import common as C
import world as W

GRAPH_CONTAINER = C.settings.get("COMPOSE_PROJECT_NAME", "suslik") + "-graph-tools-1"
GRAPH_SNIPPET = """
import sys, json
from engine import from_env
e = from_env()
out = {}
for p in json.load(sys.stdin):
    try:
        out[p] = e.about(p, limit=8)[:1500]
    except Exception as x:
        out[p] = ""
print(json.dumps(out, ensure_ascii=False))
"""


def graph_about(pids: list[str]) -> dict[str, str]:
    """graph-tools about() for several people in one docker exec; {} when unavailable."""
    if not pids:
        return {}
    try:
        r = subprocess.run(["docker", "exec", "-i", GRAPH_CONTAINER, "python", "-c", GRAPH_SNIPPET],
                           input=json.dumps(pids), capture_output=True, text=True, timeout=120)
        return json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 and r.stdout.strip() else {}
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError) as e:
        C.log("graph about: " + str(e))
        return {}


class Facts:
    """Lazily built indexes shared by every person lookup in one run."""

    def __init__(self):
        self._chats = None
        self._meetings = None
        self._wa = None
        self.owner = C.owner()
        self.owner_names = {self.owner["name"], *[a for a in self.owner["aliases"] if " " in a]}

    @property
    def chats(self):
        if self._chats is None:
            self._chats = W.telegram_chats()
        return self._chats

    @property
    def meetings(self):
        if self._meetings is None:
            self._meetings = W.all_meetings()
            for m in self._meetings:
                m["people"] = W.meeting_people(m["meta"], m["voices"])
        return self._meetings

    @property
    def wa_recent(self):
        """pid -> last 20 WhatsApp messages (one pass over the export)."""
        if self._wa is None:
            self._wa = defaultdict(lambda: deque(maxlen=20))
            jid_pid = {}
            for r in W.whatsapp_messages():
                jid = r["jid"]
                if jid not in jid_pid:
                    jid_pid[jid] = W.wa_person(jid)
                if jid_pid[jid]:
                    self._wa[jid_pid[jid]].append(
                        {"at": W.wa_at(r), "from": "me" if r.get("from_me") else (r.get("sender") or "them"),
                         "text": (r.get("text") or "")[:200]})
            for q in self._wa.values():           # export order isn't guaranteed chronological
                ordered = sorted(q, key=lambda x: x["at"])
                q.clear()
                q.extend(ordered)
        return self._wa

    def tg_ids(self, pid: str) -> list[str]:
        return [r["value"] for r in C.registry().db.execute(
            "SELECT value FROM identifier WHERE person_id=? AND kind='tg'", (pid,))]

    def person(self, pid: str, n_msgs: int = 12) -> dict:
        """Raw facts about one person (no LLM)."""
        out = {"id": pid, "name": C.person_name(pid), "last_chat": "", "recent_messages": [],
               "last_meeting": None}
        best = None
        for cid in self.tg_ids(pid):
            chat = self.chats.get(cid)
            if not chat:
                continue
            msgs = W.last_messages(chat, n_msgs)
            if msgs and (best is None or msgs[-1]["at"] > best[-1]["at"]):
                best = msgs
        recent = []
        if best:
            recent = [{"at": m["at"], "from": "me" if m["sender"] in self.owner_names else m["sender"],
                       "text": m["text"][:200], "via": "Telegram"} for m in best]
        wa = [dict(m, via="WhatsApp") for m in self.wa_recent.get(pid, ())][-n_msgs:]
        if wa and (not recent or wa[-1]["at"] > recent[-1]["at"]):
            recent = wa
        if recent:
            out["last_chat"] = recent[-1]["at"][:10] + " (" + recent[-1]["via"] + ")"
            out["recent_messages"] = recent
        ms = [m for m in self.meetings if pid in m["people"]]
        if ms:
            m = max(ms, key=lambda x: x["start"])
            out["last_meeting"] = {"date": m["date"], "title": m["title"], "summary": m["description"][:400]}
        return out


CONTEXT_SYSTEM = """You write one line of context per person for {owner}'s Telegram brief, so he remembers who
someone is right before meeting or messaging them. Use only the facts given. Each line <= 170 chars, in
English, no greeting, no "you" padding: who they are to {owner} (role/company/how they know each other)
and when and about what they last talked ("last chat Oct 3: Project A"; "met Sep 21
in Paris re Lantern Foundation"). Prefer what helps before a meeting (work, shared projects, open
threads) over private details (health, money, family). If the facts are thin, say so briefly ("new contact — no history yet").
Never invent facts."""

CONTEXT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["people"],
    "properties": {"people": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["id", "line"],
        "properties": {"id": {"type": "string"}, "line": {"type": "string"}}}}}}


def fallback_line(f: dict) -> str:
    bits = []
    if f.get("last_chat"):
        bits.append("last chat " + f["last_chat"])
    if f.get("last_meeting"):
        bits.append("last recorded meeting " + f["last_meeting"]["date"] + " «" + f["last_meeting"]["title"] + "»")
    return "; ".join(bits) or "no history yet"


def context_lines(facts: list[dict], purpose: str, extra: str = "") -> dict[str, str]:
    """{person_id: line}. Falls back to a deterministic line when the LLM is unavailable."""
    if not facts:
        return {}
    graph = graph_about([f["id"] for f in facts])
    payload = []
    for f in facts:
        g = graph.get(f["id"], "")
        if g.startswith("Nothing in the graph"):
            g = ""
        payload.append({**f, "graph": g})
    try:
        res = C.llm_json(purpose, CONTEXT_SYSTEM.format(owner=C.owner()["name"]) + extra,
                         json.dumps(payload, ensure_ascii=False), CONTEXT_SCHEMA, max_tokens=2000)
        lines = {p["id"]: p["line"].strip() for p in res.get("people") or [] if p.get("line")}
    except C.LLMUnavailable as e:
        C.log(purpose + ": LLM unavailable: " + str(e))
        lines = {}
    return {f["id"]: lines.get(f["id"]) or fallback_line(f) for f in facts}
