#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Phase-2 entity resolver — anchor same-name graph nodes to a stable Telegram user_id.

The decisive disambiguation signal (a Telegram user_id) is NOT in the graph; it lives in the
backup store's `<USER_ID>__<display_name>` chat dirs. A person who has their OWN 1:1 chat is
anchorable: a node named "Кирилл" that is mentioned inside the 1:1 chat literally named
"Kirill Vetrov" inherits that chat's user_id. Two same-name nodes anchored to the SAME user_id
are provably the same person -> a DETERMINISTIC, LLM-free, high-precision merge.

This pass emits only those anchored merges into the people_merge review queue (still human-signed
off, never auto-applied). Non-anchored / fuzzy same-name cases are left to the LLM proposal pass.

Read-only over the backup store and the graph. Writes proposals to graph-ui/data/review-queue.json
(preserving any already-done/dismissed clusters). Re-runnable.
"""
import hashlib
import json
import os
import re
import subprocess

from anyascii import anyascii

import sys
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
STORE = os.environ.get("TG_STORE") or os.path.join(settings.get("TELEGRAM_BACKUP_DIR"), "data/messages")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUEUE = os.path.join(ROOT, "graph-ui", "data", "review-queue.json")
GID = os.environ.get("GRAPHITI_GROUP_ID", "main")
GRAPH_CONTAINER = os.environ.get("GRAPH_CONTAINER") or "{}-memgraph-1".format(
    settings.get("COMPOSE_PROJECT_NAME", "suslik"))

# A word the owner's own chats write in lower case mid-sentence is a common noun ("мама", "фильм",
# "врач"), not one person's name: such a name is never anchored. The share is measured on the chat
# the node would be anchored to, so it needs no word list and works in any language.
COMMON_NOUN_SHARE = 0.5     # lower-case share of the mid-sentence uses above which a word is a noun
COMMON_NOUN_MIN_USES = 3    # fewer uses than this: no evidence either way (a name stays anchorable)


def translit(s: str) -> str:
    """Any script -> ASCII (anyascii), so "Кирилл" matches a chat named "Kirill ..."."""
    return anyascii(s).lower()


def norm(s: str) -> str:
    """Transliterated, lowercased, alnum-only — for fuzzy name<->chat matching."""
    return re.sub(r"[^a-z0-9]", "", translit(s or ""))


def cy(q: str) -> str:
    """Rows of q, one per line, through Memgraph's own mgconsole (a header line, then each string
    value in double quotes). The credentials are the container's own, read inside it."""
    cmd = ["docker", "exec", "-i", GRAPH_CONTAINER, "sh", "-c",
           'mgconsole --username "$MEMGRAPH_USER" --password "$MEMGRAPH_PASSWORD" --output-format=csv']
    return subprocess.run(cmd, input=q + "\n", capture_output=True, text=True).stdout   # mgconsole runs a line


def chat_to_id() -> dict[str, str]:
    """Map a chat display-name (spaces) -> stable id, from the backup store dirs."""
    out: dict[str, str] = {}
    for d in os.listdir(STORE):
        m = re.match(r"^(-?\d+)__(.+)$", d)
        if m:
            out[m.group(2).replace("_", " ").strip()] = m.group(1)
    return out


def _rows(q: str, width: int):
    """Tab-delimited rows of cy(q) whose first field is a uuid (names contain commas/quotes, so
    CSV parsing is unsafe). cypher-shell prints the tab itself; mgconsole quotes the string twice
    and writes the tab as the two characters '\\t'."""
    for line in cy(q).splitlines():
        parts = line.strip().strip('"').replace("\\t", "\t").split("\t")
        if len(parts) == width and re.match(r"[0-9a-f-]{36}", parts[0]):
            yield parts


def ambiguous_nodes() -> dict[str, dict]:
    """Every entity whose normalized name is shared by >1 node, with the set of chats it's
    mentioned in. Returns {uuid: {"name":.., "nm":.., "chats":[..]}}.
    Names are normalized in Python: Memgraph's toLower() leaves Cyrillic as it is, so grouping by
    toLower(trim(n.name)) in Cypher would keep 'Кирилл' and 'кирилл' apart."""
    by_nm: dict[str, int] = {}
    for _uuid, name in _rows("MATCH (n:Entity {group_id:'%s'}) "
                             "RETURN n.uuid + '\\t' + coalesce(n.name,'') AS row;" % GID, 2):
        nm = name.strip().lower()
        by_nm[nm] = by_nm.get(nm, 0) + 1
    q = ("MATCH (e:Episodic {group_id:'%s'})-[:MENTIONS]->(n:Entity {group_id:'%s'}) "
         "WITH n, split(e.name,' \\u00b7 ')[1] AS chat, count(*) AS mc "
         "RETURN n.uuid + '\\t' + coalesce(n.name,'') + '\\t' + coalesce(chat,'') AS row "
         "ORDER BY mc DESC;" % (GID, GID))
    nodes: dict[str, dict] = {}
    for uuid, name, chat in _rows(q, 3):
        nm = name.strip().lower()
        if by_nm.get(nm, 0) < 2:
            continue
        n = nodes.setdefault(uuid, {"name": name, "nm": nm, "chats": []})
        if chat and chat not in n["chats"]:
            n["chats"].append(chat)
    return nodes


def _chat_texts(cid: str):
    """Message texts of every store dir of chat id cid."""
    for d in os.listdir(STORE):
        if not d.startswith(cid + "__"):
            continue
        path = os.path.join(STORE, d)
        for fn in os.listdir(path):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(path, fn), encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError):
                continue
            for m in data.get("messages", []):
                text = (m.get("raw") or {}).get("Message") or ""
                if text:
                    yield text


def is_common_noun(word: str, cid: str, texts=None) -> bool:
    """True when the chat writes `word` mostly in lower case where it is not the first word of a
    sentence (a name is capitalised there, a common noun is not). Single words only."""
    if not word or " " in word.strip():
        return False
    rx = re.compile(r"(?<=[\w,;:])\s+(" + re.escape(word) + r")(?!\w)", re.I)
    lower = upper = 0
    for text in (texts if texts is not None else _chat_texts(cid)):
        for m in rx.finditer(text):
            w = m.group(1)
            if w[:1].islower():
                lower += 1
            elif w[:1].isupper():
                upper += 1
    uses = lower + upper
    return uses >= COMMON_NOUN_MIN_USES and lower / uses > COMMON_NOUN_SHARE


def anchored_uid(node_name: str, chats: list[str], c2id: dict[str, str]) -> str | None:
    """The id of a 1:1 chat NAMED AFTER this node (i.e. the person's own chat). None if only
    mentioned inside other people's / group chats."""
    nn = norm(node_name)
    # F-032: too-short names anchor spuriously ("Ан" is inside almost any chat). Require >=3 chars.
    if len(nn) < 3:
        return None
    for chat in chats:
        cid = c2id.get(chat)
        if not cid:
            continue
        # F-032: the node-name must equal the WHOLE normalized chat-name OR one of its whitespace
        # tokens — NOT any substring of the space-stripped chat. `nn in cn` wrongly anchored "ани"
        # to "Аничкин" ("anichkin"), merging two different people into one high-confidence cluster.
        tokens = {norm(t) for t in chat.split()}
        tokens.discard("")
        if nn == norm(chat) or nn in tokens:
            return cid
    return None


def main() -> None:
    c2id = chat_to_id()
    nodes = ambiguous_nodes()
    # group node uuids by normalized name
    by_name: dict[str, list[str]] = {}
    for uuid, n in nodes.items():
        by_name.setdefault(n["nm"], []).append(uuid)
    proposals = []
    anchored_total = 0
    for nm, uuids in by_name.items():
        if len(uuids) < 2:
            continue
        by_uid: dict[str, list[str]] = {}
        for u in uuids:
            uid = anchored_uid(nodes[u]["name"], nodes[u]["chats"], c2id)
            if uid:
                anchored_total += 1
                by_uid.setdefault(uid, []).append(u)
        for uid, members in by_uid.items():
            if len(members) >= 2 and is_common_noun(nm, uid):
                continue            # "мама" in the chat named "Мама": a word, not that chat's person
            if len(members) >= 2:   # 2+ same-name nodes anchored to the SAME user_id = same person
                proposals.append({"canonical_name": nodes[members[0]]["name"], "member_uuids": members,
                                  "confidence": "high", "anchor_uid": uid,
                                  "rationale": f"Anchored to the same Telegram chat id {uid} "
                                               f"(each appears in the 1:1 chat named after them) — "
                                               f"a deterministic same-person match, no LLM."})
    print(f"ambiguous nodes: {len(nodes)} | same-name groups: {sum(1 for v in by_name.values() if len(v)>1)} "
          f"| nodes anchored to a user_id: {anchored_total}")
    # merge into the queue, preserving done/dismissed and not duplicating existing member sets
    try:
        with open(QUEUE, encoding="utf-8") as f:
            queue = json.load(f)
    except (OSError, json.JSONDecodeError):
        queue = []
    # self-cleaning: drop our own prior (not-yet-actioned) anchored proposals so re-runs reflect fixes
    queue = [c for c in queue if not (str(c.get("id", "")).startswith("uid") and not c.get("done"))]
    existing_sets = [set(c.get("member_uuids", [])) for c in queue]
    added = 0
    for p in proposals:
        ms = set(p["member_uuids"])
        if any(ms <= es or ms == es for es in existing_sets):
            continue
        # F-024: stable, content-derived id (not a per-run counter that collided with kept 'done'
        # proposals). Same cluster -> same id across runs; distinct clusters -> distinct ids.
        p["id"] = "uid" + hashlib.sha1((",".join(sorted(p["member_uuids"]))).encode()).hexdigest()[:10]
        p["done"] = False
        queue.append(p)
        added += 1
    tmp = QUEUE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(queue, f, ensure_ascii=False)
    os.replace(tmp, QUEUE)
    print(f"user_id-anchored merge proposals: {len(proposals)} | "
          f"added to queue (new): {added} | queue total: {len(queue)}")


if __name__ == "__main__":
    main()
