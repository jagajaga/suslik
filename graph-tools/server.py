# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools MCP server — exposes the roster-grounded retrieval engine to the bot over Streamable
HTTP MCP (same transport as graphiti-mcp). The `advise`/`people` skills compose these tools with
graphiti's semantic search to answer relational + contextual questions over the grounded graph.

Reached by the gateway at http://graph-tools-proxy:8000/mcp (a Caddy sidecar rewrites Host to satisfy
the MCP SDK's DNS-rebinding allowlist, exactly like graphiti). Tools return readable markdown that the
calling model reasons over — every line is a real graph fact it can cite.
"""
import os
import re
import subprocess

import anyio
from mcp.server.fastmcp import FastMCP

import sys

import engine as _engine
import vault_search as _vault_search
import ask as _ask
import cards as _cards
import graphs_api as _graphs_api

ENG = _engine.from_env()
_VAULT_DIR = _vault_search.vault_dir()
import rawindex as _rawindex
import vault_messages as _vault_messages
import threading as _threading
import time as _time

# The raw-text index (rawindex.py), in graph-tools' own state directory (RAW_INDEX_DB; empty: off). One updater
# thread keeps it in step with the vault: a full pass at start, then every RAW_INDEX_EVERY_S seconds only what changed.
_RAW_DB = os.environ.get("RAW_INDEX_DB", "/rawindex/raw.sqlite")
_RAW = _rawindex.RawIndex(_VAULT_DIR, _RAW_DB, _ask.SKIP_DIRS) if _RAW_DB else None


def _raw_updater():
    every = int(os.environ.get("RAW_INDEX_EVERY_S") or "600")
    while True:
        try:
            st = _RAW.update()
            if st.get("error"):
                print(f"raw index: update failed ({st['error']})", file=sys.stderr)
            elif st.get("added") or st.get("changed") or st.get("removed"):
                print(f"raw index: +{st['added']} ~{st['changed']} -{st['removed']} files, {st['chunks']} units",
                      file=sys.stderr)
        except Exception as e:  # noqa: BLE001 - the server keeps answering without passages
            print(f"raw index: update failed ({type(e).__name__})", file=sys.stderr)
        _time.sleep(every)


if _RAW is not None:
    _threading.Thread(target=_raw_updater, name="raw-index", daemon=True).start()

# One identity across namespaces (identity.py): canonical_id on graph entities, written by one thread, first
# GRAPH_IDENTITY_DELAY_S after start, then every GRAPH_IDENTITY_EVERY_H hours (0: off). No AI calls.
def _identity_runner():
    import identity as _identity
    import people_link as _pl
    _time.sleep(int(os.environ.get("GRAPH_IDENTITY_DELAY_S") or "900"))
    every = float(os.environ.get("GRAPH_IDENTITY_EVERY_H") or "24")
    while True:
        try:
            pl = _pl.from_env()
            if pl is not None:
                s = _identity.run(ENG.driver, pl, True)
                print("identity: " + ", ".join(f"{k} {v}" for k, v in s.items()), file=sys.stderr)
        except Exception as e:  # noqa: BLE001 - the server keeps answering without it
            print(f"identity: pass failed ({type(e).__name__})", file=sys.stderr)
        _time.sleep(every * 3600)


if float(os.environ.get("GRAPH_IDENTITY_EVERY_H") or "24") > 0:
    _threading.Thread(target=_identity_runner, name="identity", daemon=True).start()

_ASKER = _ask.Asker(_VAULT_DIR, engine=ENG, lexicon=_ask.default_lexicon(_VAULT_DIR, ENG), raw=_RAW)
_threading.Thread(target=_ASKER.cards.warm, args=(_ASKER.lex.embedder,), name="cards", daemon=True).start()

# Every message of the vault, for search_messages and read_messages: without the cards (ask gives them), what was thrown
# away, and the assistant's own chat unless it is named.
_MESSAGES = _vault_messages.Vault(_VAULT_DIR, skip=(_ask.SUMMARY_DIR.split("/")[0], *_rawindex.ALWAYS_SKIP),
                                  only_asked=_ask.SKIP_DIRS,
                                  answers=os.path.join(_VAULT_DIR, _ask.SUMMARY_DIR, "Cards", _vault_messages.ANSWERS))

# Rides on the RETURNED DATA, not on a skill's instructions — because the agent frequently answers
# straight from these tools without invoking the advise skill, which is where the verification mandate
# used to live. An opt-in guard the caller can skip is not a guard. Verified failure this prevents:
# from a generic "Your parcel is on its way" notice plus an unrelated delivery address, the model
# produced a fully-specified MUSTERHOF shipment with the tracking number "XX0 000 000 000" — a string that
# exists nowhere in the vault. ground_check() flags all of it; nothing had called it.
_VERIFY_FOOTER = (
    "\n\n⚠ BEFORE you state ANY specific taken from the above — a phone, address, tracking or booking "
    "number, date/time, price — call ground_check([...]) with it and DROP every ✗ UNSUPPORTED. The lines "
    "above are real, but COMBINING them into a story is where invention happens: a plausible tracking "
    "number, a date borrowed from a different thread, two separate matters merged into one. State a "
    "specific only if it appears verbatim above or ground_check confirms it."
)
# A tool that returns text says structured_output=False: without it the server sends the same text twice, once more as
# {"result": …}, and the bot reads both.
mcp = FastMCP("graph-tools", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))

# Shared gazetteer — built once from the roster file at startup (same file Engine uses).
_ROSTER_PATH = os.environ.get("GRAPH_TOOLS_ROSTER", "/roster/roster.json")

try:
    import context_reflex as _cr
    _GAZ = _cr.build_gaz_from_roster_path(_ROSTER_PATH)
    _CONTEXT_REFLEX_OK = True
except Exception as _cr_exc:
    _cr = None; _GAZ = {}; _CONTEXT_REFLEX_OK = False
    print(f"context_reflex unavailable, context_pointers disabled: {_cr_exc}", file=sys.stderr)


@mcp.tool(structured_output=False)
def ask(question: str, terms: list[str] | None = None, past: bool = False, guesses: list[str] | None = None) -> str:
    """START HERE for any question about the user's own life: a person (who is X, what do I know
    about X, X's email/phone, when did I last talk to X), a meeting (what did we decide with X), a trip or
    event (when did I go to Y, where did I stay), an email or chat, his notes/diary, or a count (how many
    meetings/emails with X). Pass the user's question VERBATIM as `question` — any language, names in
    any case form.

    `terms`: ALWAYS pass 4-8 short search queries (1-4 words each) that would find the answer in his raw
    chats, emails and diary, in EVERY language his records are written in, with names in every script they are
    written in and likely synonyms, e.g. for "when did I get my new flat?": ["new flat", "moved flat", "flat keys",
    "rent contract"] and the same queries in each of his other languages. Half of the passages are found by these
    words, half by the meaning of the question and `guesses`. Each pack starts by naming the languages of his records (each by its most frequent words)
    and any your terms found no passage in: call ask again with terms in those.

    `guesses`: ALWAYS pass 3 different full sentences that say what the answer might be, the way a fact about him is
    written down: third person, his full name for "I" and the full names of others, in each language his records are
    written in. Say the kind of thing, never an invented name, brand, place or number. E.g. for "where do I know Robin
    from?": ["Alex Example has known Robin since school.", "Alex Example met Robin at work.", the same idea in his
    other language]. They find messages that say the same in other words, and are never evidence.

    `past`: true when the question is about how things were ("where did X live before"). The graph's facts that are
    over are left out otherwise.

    One call fans out to every store: the people registry (identity, emails, phones, Telegram), People
    notes (last contact), recorded meetings (summary, decisions, action items), the calendar, Gmail,
    Telegram/WhatsApp chats, the diary, raw full-text and the graph — and returns one evidence pack where
    every line has a date and a [source path]. Its first section, PASSAGES, is his own records (the ground truth):
    read them first and answer from them, naming the source in plain words ("your chat with X on 3 May 2022").
    If any part of the answer is not there, look for it with search_messages and read_messages before saying his records
    don't have it."""
    return _ASKER.ask(question, terms=terms, past=past, guesses=guesses)


@mcp.tool(structured_output=False)
def people_for(terms: list[str], limit: int = 15) -> str:
    """Find the user's REAL CONTACTS connected to a place or topic, ranked, each with evidence facts.
    Noise (Ferraris, channels, one-off mentions) is auto-filtered by grounding against the user's roster.
    `terms` is a list — EXPAND it yourself with synonyms and both scripts before calling, e.g.
    ['Berlin','Берлин'] or ['cycling','gravel','велоспорт','MTB']. After calling, JUDGE each contact's true
    link from the evidence (lives there / visits / only did logistics / declined) — don't just list them.
    Use for: 'who do I know in <place>?', 'who's into <topic>?', 'who should I see in <city>?'."""
    return ENG.people_for(terms, limit=limit)


@mcp.tool(structured_output=False)
def relationship(a: str, b: str, limit: int = 25) -> str:
    """How two people/entities relate — facts mentioning BOTH, grouped by WHOSE chat they came from
    (the perspective). Use for 'what is X to Y?', 'what does X think about Y?', 'how do X and Y know each
    other?'. Opinions are rarely stated outright: report the interactions and be honest about whose
    vantage they are from (e.g. 'mostly from Y's chat, so it's Y's side').
    Each side may be a name or a people-registry person id (`p_…`); a person is matched across ALL their
    chats/emails and every name they go by. An ambiguous name returns a list of people with ids — ask
    the user which one, then call again with the id."""
    return ENG.relationship(a, b, limit=limit)


@mcp.tool(structured_output=False)
def about(person: str, limit: int = 30) -> str:
    """A contact's profile from the graph: summary + facts from THEIR OWN chat, plus how OTHER chats
    refer to them, with current facts separated from superseded ones. Use for 'what do you know about
    <person>?'. Prefer this over a flat search for a single known person.
    `person` may be a name (any script/order) or a people-registry person id (`p_…`). The profile joins
    ALL of that person's Telegram chats and email threads under one identity. If the name matches several
    people you get a short list (name — hint (p_…)): ask the user which one, then call about(p_…)."""
    return ENG.about(person, limit=limit)


@mcp.tool()
def verify(refs: list[str], group_id: str | None = None) -> dict:
    """Verify fact ids before citing them.

    Pass the fact ids (the short tokens from the ⟦…⟧ citation markers) you are
    about to cite. Drop any id returned as invalid — never cite a fact id that is
    not confirmed present in the graph. Optionally scope to a group_id namespace.

    Returns {"valid": [...], "invalid": [...]}.
    """
    return ENG.verify(refs, group_id=group_id)


@mcp.tool(structured_output=False)
def recall(terms: list[str], limit: int = 25, past: bool = False) -> str:
    """General fact recall about a topic, each labelled with whose chat — and the user's OWN facts pulled
    out separately. Use to GROUND a task (an incoming email, a plan) in what the graph already knows about
    the user, e.g. recall(['camping','tent','hiking','trail']) before answering a gear-shop email.
    EXPAND terms with synonyms / both scripts yourself. Facts that matter and still hold; `past` true adds those
    that are over.

    HYBRID: this also blends in raw full-text hits from the vault notes (emails/chats) under a
    "Raw notes" heading — details the entity graph never extracted (addresses, order/ticket
    confirmations, one-off brand names). Treat those raw lines as real evidence and FOLLOW their
    LEADS (a raw hit naming a new brand/place → search it again with vault_search)."""
    out = ENG.recall(terms, limit=limit, past=past)
    raw = _vault_search.search(_VAULT_DIR, terms)
    if raw:
        out += "\n\n── Raw notes (full-text; specifics the graph didn't extract — verify & follow leads) ──\n" + raw
        # Auto-bridge: pull rare identifying literals (an address, a booking ref, a tracking id) out
        # of those raw hits and report which OTHER sources share them. This is the cross-source join
        # the graph cannot make — it has no cross-namespace edges at all. Hubs are refused, so
        # this adds a link or adds nothing.
        bridges = _vault_search.auto_bridges(_VAULT_DIR, raw)
        if bridges:
            out += ("\n\n── Bridges (rare literals shared across sources — the cross-source join) ──\n"
                    + bridges)
    return out + _VERIFY_FOOTER


@mcp.tool(structured_output=False)
async def search_messages(pattern: str, who: str = "", since: str = "", until: str = "", folder: str = "",
                          order: str = "newest", limit: int = 40) -> str:
    """Search every message he sent or got, and every mail, note, diary entry, calendar day and meeting transcript, one
    message at a time: each hit with its date, sender, file and words. THE way to look for a detail `ask` did not bring
    (a sum, a date, a reason, a name) and to follow a matter to its end; better than grep, which loses who said it and
    when.

    `pattern`: a case-insensitive extended regular expression matched inside one message. Give word stems and
    alternatives in every language and spelling his circle uses, e.g. "rent|deposit|loyer|caution". Two words that must
    both appear need both orders: "a.*b|b.*a".
    `who`: only messages by this sender (part of the name; his own by his name). `since`, `until`: YYYY-MM-DD.
    `folder`: a part of the vault, e.g. "Gmail", "Real Meetings", "Telegram/<chat>".
    `order`: "newest", "oldest" or "spread" (over the whole time). `limit`: up to 120.

    The answer starts with how many match, in which years and in which files: too many, narrow it; none, use other
    words. A whole week of one chat: pattern "." with folder, since and until."""
    try:
        return await anyio.to_thread.run_sync(lambda: _MESSAGES.search(         # seconds: other questions go on meanwhile
            pattern, folder=folder, who=who, since=since, until=until, order=order, limit=limit))
    except (ValueError, OSError, re.error, subprocess.TimeoutExpired) as e:
        return f"The search failed: {str(e)[:300]}"


@mcp.tool(structured_output=False)
async def read_messages(file: str, when: str, around: str = "", before: int = 15, after: int = 25) -> str:
    """Read one chat, mail, note or transcript around a moment: who said what before it and what was answered. `file` as
    a passage or search_messages gives it, `when`: YYYY-MM-DD or YYYY-MM-DD HH:MM, `around`: a few words of the
    message to read around, needed in a recording or a note, where every line has the same date. `before` and `after`:
    how many messages."""
    try:
        return await anyio.to_thread.run_sync(lambda: _MESSAGES.read(file, when, before, after, around))
    except (ValueError, OSError) as e:
        return f"It cannot be read: {str(e)[:300]}"


@mcp.tool(structured_output=False)
def vault_search(terms: list[str], limit: int = 8) -> str:
    """Raw full-text search across ALL the user's notes (emails, Telegram, WhatsApp, own notes) — the
    exact-string layer the entity graph lacks. Use whenever recall/about/people_for come back thin or
    return facts that DON'T join into an answer, or when you need a SPECIFIC detail — an address, order
    number, booking/ticket, shop/clinic name, a confirmation — that lives verbatim in a raw email or
    message. Terms are OR-matched; a note matching MORE of them ranks first. FOLLOW LEADS: a hit often
    names an unexpected entity (a brand, shop, place, person the graph never captured) that you then
    search AGAIN to complete the chain. EXPAND terms with synonyms + both scripts yourself, e.g.
    ['tent','Zelt','tente','палатка','trailgear']. NEVER report 'I don't have
    that' before trying this."""
    block = _vault_search.search(_VAULT_DIR, terms, max_files=limit, per_file=4)
    if not block:
        return f"(no raw vault notes matched: {', '.join(terms)})"
    return block + _VERIFY_FOOTER


@mcp.tool(structured_output=False)
def bridge(literal: str, df_gate: int = 5) -> str:
    """Find which OTHER sources share a RARE literal — the cross-source join the graph cannot make.

    The graph has ZERO cross-namespace edges (by design): each chat and each email correspondent is
    its own island, so no traversal links a trip to the shop it is for. But the raw text still holds
    the join key — a rare string both sides quote verbatim, which per-episode extraction dropped.

    Pass ONE identifying literal: a street address, booking/order reference, tracking number, email,
    or distinctive brand. Rare (low document-frequency) literals ARE the join keys; common ones carry
    no information and are refused as hubs. Measured here: 'Erika-Mustermann-Weg' → DF=2, and those two
    files are exactly the email and the chat that needed connecting; the owner's first name → DF in the thousands, refused.

    Use it when two threads must be connected and no fact links them: take a distinctive literal from
    one side and see who else says it. Do NOT pass generic words — pass the identifier."""
    return _vault_search.bridge(_VAULT_DIR, literal, df_gate=df_gate)


@mcp.tool(structured_output=False)
def ground_check(claims: list[str]) -> str:
    """Verify — BEFORE stating them — that concrete specifics are literally in the vault. Pass EVERY
    specific your answer will assert: a phone, email, street address, building/room, appointment
    date/time, price. Each is normalized (spacing/punctuation ignored, so '+49 3011 22-33444' matches
    a signature stored '22 33 444') and confirmed against the raw notes. DROP every ✗ UNSUPPORTED
    result — it is CONFABULATED or CONFLATED from another thread, not a real fact, no matter how
    plausible it feels. Run this as the last step before answering, alongside verify() for graph
    citations. This is the guard against inventing phone numbers, buildings, or appointment times."""
    return _vault_search.ground_check(_VAULT_DIR, claims)


@mcp.tool(structured_output=False)
def trajectory(person: str, kind: str | None = None) -> str:
    """Temporal progression of facts for a known contact — ordered oldest to newest.

    Returns a dated list of facts from the person's own chat namespace, with the
    current fact marked '← current' and earlier ones marked '(superseded)'.

    Use for temporal questions: 'where does X live now?', 'what changed about X?',
    'show me X's history with Y', 'what happened to X's project over time?'.
    Optional `kind` filters facts by a keyword (e.g. kind='city' or kind='job').
    `person` may be a name or a people-registry person id (`p_…`); an ambiguous name returns a list of
    people with ids to choose from.
    """
    return ENG.trajectory(person, kind=kind)


@mcp.tool(structured_output=False)
def staleness(days: int = 90) -> str:
    """List roster contacts whose newest graph fact is older than `days` days.

    Returns each person with the date of their last recorded fact. Use for
    'what's gone quiet?', 'who haven't we heard about in a while?',
    'what are the gaps in the graph?', 'what don't we know any more?'.
    Default threshold is 90 days.
    """
    return ENG.staleness(days=days)


@mcp.tool(structured_output=False)
def connection(person: str, source: str | None = None, limit: int = 5) -> str:
    """How the user is connected to `person` (or how `source` is): the chats/emails/groups/meetings
    where they meet, mutual contacts, and if there is no direct tie the shortest chain of people —
    each with cited facts. Joins every source by the people registry. Use for 'how do I know X?',
    'who could introduce me to X?', 'how are X and Y connected?'. Names or registry ids (`p_…`)."""
    return ENG.connection(person, source=source, limit=limit)


@mcp.tool(structured_output=False)
def circles(person: str | None = None, limit: int = 8) -> str:
    """The user's social circles: groups of people linked to EACH OTHER (work, school, a group chat
    crowd), with where they meet and the people bridging circles. With `person`: their circle and
    direct ties. Use for 'what are my circles/clusters?', 'which crowd is X from?'."""
    return ENG.circles(person, limit=limit)


@mcp.tool(structured_output=False)
def key_people(scope: str | None = None, limit: int = 15) -> str:
    """Who matters. No scope: the most-linked people and the bridges in the user's whole network.
    scope = a group chat's name, a namespace id or 'meetings': the people with the most facts there,
    each with their newest fact. For a TOPIC or place use people_for instead."""
    return ENG.key_people(scope, limit=limit)


@mcp.tool(structured_output=False)
def related_meetings(meeting: str, limit: int = 5) -> str:
    """Recorded meetings that share the most people and topics with one meeting, picked by words of
    its title and/or its date (YYYY-MM-DD; the latest if several match). Use for 'what else did we
    discuss about this?', 'earlier meetings like the one with X'."""
    return ENG.related_meetings(meeting, limit=limit)


@mcp.tool()
def graph_view(mode: str = "person", subject: str | None = None, source: str | None = None,
               limit: int = 40, lang: str = "en") -> dict:
    """A PICTURE of part of the user's network, as an interactive widget for the Suslik chat. Use when
    he wants to SEE it: 'show/draw how I know X' (mode=connection, subject=X; source=Y for 'how are
    X and Y connected'), 'show my circles' (mode=circles), 'draw my network around X' / 'X's circle'
    (mode=person, subject=X), 'what meetings connect to this one' (mode=meeting, subject=words of the
    title and/or YYYY-MM-DD). limit = nodes (3-60, default 40); lang is ignored (the widget is in English).

    Returns {ok, summary, widget: {title, html, height}, graph}. Pass `widget` to suslik_widget
    unchanged and do NOT read or print the html (it is ~25 KB). Follow the current exec interface.
    With ALL_TOOLS (Codex), use `const v = JSON.parse((await tools.graph_tools__graph_view({...})).content[0].text);
     text({summary: v.summary, ok: v.ok && await tools.suslik_widget(v.widget)});`
    With catalog.search, use
    `const v = JSON.parse((await MCP.graphTools.graphView({...})).content[0].text);
     const [w] = await catalog.search("suslik_widget"); return {summary: v.summary, ok: v.ok && await w(v.widget)};`
    Then reply with one line from `summary`. ok=false: say `summary` in text, no widget. Taps on a
    dot show who/what it is; its buttons send the owner's follow-up ('Tell me about X') to you."""
    return ENG.graph_view(mode, subject=subject, source=source, limit=limit, lang=lang)


@mcp.tool(structured_output=False)
def context_pointers(text: str) -> str:
    """Call at the start of a turn with the user's message to surface known contacts you should pull
    profiles for before answering.  Returns an advisory block listing roster contacts found in the
    message with a one-line graph recall each — so you know a profile exists and can call
    ``graph-tools__about(name)`` proactively.  Returns empty string when no known contacts are named.

    The block is advisory — zero LLM calls, fail-open (never errors).  Example output:
        Known contacts mentioned (pull their profile before answering):
        - Николай — lives in Riga, works in shipping
        - Илья Бобриков — carpenter at a boatyard, keen on sailing

    Prefer calling this at turn start when the user's message names people, before retrieving
    more detailed data with ``about``, ``people_for``, or ``recall``."""
    if not _CONTEXT_REFLEX_OK:
        return ""
    return _cr.pointers(text, _GAZ, ENG)


# ── JSON graphs for the Suslik apps (graphs_api.py) ─────────────────────────────────────────────────
# A plain HTTP route next to /mcp, for the Suslik gateway only (it joins this compose network and
# serves them as /api/v1/graphs/*, owner only). Not an MCP tool: the bot draws with graph_view.
_GRAPHS = _graphs_api.Graphs(ENG, _VAULT_DIR)
_GRAPHS.cards = _ASKER.cards
# Built at start and kept warm while the apps look; a request is served the last answer at once (graphs_api).
if os.environ.get("GRAPHS_BACKGROUND", "1") != "0":
    _GRAPHS.start_background()


@mcp.custom_route("/graphs/{view}", methods=["GET"])
async def graphs(request):
    from starlette.responses import JSONResponse
    view = request.path_params.get("view", "")
    try:
        body = await anyio.to_thread.run_sync(_GRAPHS.handle, view, dict(request.query_params))
        return JSONResponse(body)
    except _graphs_api.ApiError as e:
        return JSONResponse({"error": e.message, **e.extra}, status_code=e.status)
    except Exception as e:                               # a query slip must not look like "no data"
        print(f"graphs {view}: {type(e).__name__}: {e}", file=sys.stderr)
        return JSONResponse({"error": "the graph query failed"}, status_code=502)


@mcp.custom_route("/memory/ask", methods=["GET"])
async def memory_ask(request):
    """ask's evidence pack over plain HTTP, for the Suslik gateway's live call assistant (suslik/src/live-memory.js):
    the same search the bot's ask tool runs, read-only and without model calls. ?q=<question>&term=<query>…"""
    from starlette.responses import JSONResponse
    q = (request.query_params.get("q") or "").strip()[:1000]
    terms = [t.strip()[:80] for t in request.query_params.getlist("term") if t.strip()][:8]
    if not q:
        return JSONResponse({"error": "q is required"}, status_code=400)
    t0 = _time.monotonic()
    try:
        text = await anyio.to_thread.run_sync(lambda: _ASKER.ask(q, terms=terms or None))
    except Exception as e:                               # a slip must not look like "nothing found"
        print(f"memory ask: {type(e).__name__}: {e}", file=sys.stderr)
        return JSONResponse({"error": "the search failed"}, status_code=502)
    return JSONResponse({"text": text, "ms": round(1000 * (_time.monotonic() - t0))})


def _name_words():
    people = _ASKER.people()
    return (lambda: people.name_words(_cards.folded)) if people else None


def _known(text: str, skip: list[str]) -> list[dict]:
    corpus = _ASKER.lex.corpus
    if hasattr(corpus, "ensure"):
        corpus.ensure()                                  # a day old: read again behind this answer
    return _ASKER.cards.known(text, corpus, _name_words(), skip)


@mcp.custom_route("/memory/now", methods=["GET"])
async def memory_now(request):
    """His life these days, from the cards, for the start of every chat of his (suslik/src/known.js). {text, ids}"""
    from starlette.responses import JSONResponse
    try:
        return JSONResponse(await anyio.to_thread.run_sync(lambda: _ASKER.cards.now(_name_words())))
    except Exception as e:
        print(f"memory now: {type(e).__name__}: {e}", file=sys.stderr)
        return JSONResponse({"error": "the cards could not be read"}, status_code=502)


@mcp.custom_route("/memory/known", methods=["POST"])
async def memory_known(request):
    """The cards a text names, for the Suslik gateway (suslik/src/known.js), which adds them to what the bot reads: names
    only, no search and no model. {text, skip: [card ids]} → {cards: [{id, line}], ms}."""
    from starlette.responses import JSONResponse
    try:
        body = await request.json()
        text, skip = body["text"], body.get("skip") or []
        if not isinstance(text, str) or not isinstance(skip, list):
            raise TypeError
    except Exception:
        return JSONResponse({"error": "text is required"}, status_code=400)
    t0 = _time.monotonic()
    try:
        cards = await anyio.to_thread.run_sync(lambda: _known(text, [str(s) for s in skip]))
    except Exception as e:
        print(f"memory known: {type(e).__name__}: {e}", file=sys.stderr)
        return JSONResponse({"error": "the cards could not be read"}, status_code=502)
    return JSONResponse({"cards": cards, "ms": round(1000 * (_time.monotonic() - t0))})


@mcp.custom_route("/graphs/facts/{uuid}/{action}", methods=["POST"])
async def graphs_fact(request):
    """The owner's fix of one fact from the apps' review of dates (date, remove, fine): graphs_api.fact_action."""
    from starlette.responses import JSONResponse
    uuid, action = request.path_params.get("uuid", ""), request.path_params.get("action", "")
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        out = await anyio.to_thread.run_sync(_GRAPHS.fact_action, uuid, action, body if isinstance(body, dict) else {})
        return JSONResponse(out)
    except _graphs_api.ApiError as e:
        return JSONResponse({"error": e.message, **e.extra}, status_code=e.status)
    except Exception as e:
        print(f"graphs fact {action}: {type(e).__name__}: {e}", file=sys.stderr)
        return JSONResponse({"error": "the fact could not be changed"}, status_code=502)


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
