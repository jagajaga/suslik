# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools MCP server — exposes the roster-grounded retrieval engine to the bot over Streamable
HTTP MCP (same transport as graphiti-mcp). The `advise`/`people` skills compose these tools with
graphiti's semantic search to answer relational + contextual questions over the grounded graph.

Reached by the gateway at http://graph-tools-proxy:8000/mcp (a Caddy sidecar rewrites Host to satisfy
the MCP SDK's DNS-rebinding allowlist, exactly like graphiti). Tools return readable markdown that the
calling model reasons over — every line is a real graph fact it can cite.
"""
import os

from mcp.server.fastmcp import FastMCP

import sys

import engine as _engine
import vault_search as _vault_search
import ask as _ask
import graphs_api as _graphs_api

ENG = _engine.from_env()
_VAULT_DIR = _vault_search.vault_dir()

# A read-only copy of the main graph (GRAPH_READ_ONLY_COPY=1, the experimental instance): nothing is read from it until
# a pass has deleted the sealed items of the owner's separately kept contours from it and marked it (sealed_copy.py).
# Every route and tool below asks first; a reload, an error or a newer sealed item refuses until the next pass.
import sealed_copy as _sealed_copy


def _new_pass():
    """Another clean graph: no answer cached from the last one is served (graphs_api drops its own on the new id)."""
    ENG.forget_network()


_COPY_GATE = (_sealed_copy.Gate(os.path.join(os.environ.get("CIRCLES_DIR", "/circles"), "sealed"), ENG.driver,
                                _new_pass) if _sealed_copy.active() else None)
COPY_REFUSAL = "Your memory is being prepared after its nightly reload. Try again in a few minutes."


def _copy_refusal() -> str | None:
    """None when the graph may be read; why not, otherwise (logged, never shown: it says only that it is not ready)."""
    if _COPY_GATE is None:
        return None
    try:
        _COPY_GATE.check()
        return None
    except _sealed_copy.NotClean as e:
        print(f"copy gate: {e}", file=sys.stderr)
        return str(e)
import rawindex as _rawindex
import threading as _threading
import time as _time

# On a read-only copy the vault is read without the raw-text units of the locked-away contours (the sealed store's,
# _COPY_GATE.units): the raw-text index never stores one and serves nothing while one is there (rawindex.py), and
# every other reader of the vault blanks their lines (vault_search.View).
if _COPY_GATE is not None:
    _vault_search.VIEW = _vault_search.View(_VAULT_DIR, _COPY_GATE.units)

# The raw-text index (rawindex.py), in graph-tools' own state directory (RAW_INDEX_DB; empty: off). One updater
# thread keeps it in step with the vault: a full pass at start, then every RAW_INDEX_EVERY_S seconds only what changed,
# and on a read-only copy at once when units are sealed (checked every RAW_INDEX_SEALED_S seconds).
_RAW_DB = os.environ.get("RAW_INDEX_DB", "/rawindex/raw.sqlite")
_RAW = _rawindex.RawIndex(_VAULT_DIR, _RAW_DB, _ask.SKIP_DIRS,
                          withheld=_COPY_GATE.units if _COPY_GATE is not None else None) if _RAW_DB else None


def _raw_updater():
    every = int(os.environ.get("RAW_INDEX_EVERY_S") or "600")
    sealed = max(1, int(os.environ.get("RAW_INDEX_SEALED_S") or "15"))
    while True:
        try:
            st = _RAW.update()
            if st.get("error"):
                print(f"raw index: update failed ({st['error']})", file=sys.stderr)
            elif st.get("added") or st.get("changed") or st.get("removed") or st.get("withheld"):
                print(f"raw index: +{st['added']} ~{st['changed']} -{st['removed']} files, {st['chunks']} units, "
                      f"{st['withheld']} withheld", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 - the server keeps answering without passages
            print(f"raw index: update failed ({type(e).__name__})", file=sys.stderr)
        waited = 0
        while waited < every:
            _time.sleep(min(sealed, every - waited))
            waited += sealed
            if _RAW.withheld is not None and _RAW.behind():
                break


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
# Least privilege for the owner's own agent (profiles.py; docs/CIRCLES.md §12b): every tool below is wrapped. With
# SUSLIK_TASK_PROFILES=on a call must have been claimed by the gateway for a task, and its answer is cut to what that
# task may see; without it nothing changes, except that items of the owner's sealed contours are never shown in clear.
import profiles as _profiles

if _COPY_GATE is not None:
    _profiles.copy_gate = _COPY_GATE.check


def _ask_fallback(args):
    """ask() for a restricted task: no raw passages, only the graph's facts the task may see."""
    terms = list(args.get("terms") or []) or [str(args.get("question") or "")]
    return ENG.recall(terms, limit=25)


def _sealed_section(terms) -> str:
    """The owner's sealed contours that this call's task holds keys for (the keyring decides, per task)."""
    prof = _profiles.current.get()
    if prof is None:
        return ""
    lines = _profiles.sealed_lines(terms, prof, _profiles.View())
    return ("\n\n── From your separately kept contours ──\n" + "\n".join(lines)) if lines else ""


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


@mcp.tool()
@_profiles.guard("ask", _profiles.DENY, fallback=_ask_fallback)
def ask(question: str, terms: list[str] | None = None) -> str:
    """START HERE for any question about the user's own life: a person (who is X, what do I know
    about X, X's email/phone, when did I last talk to X), a meeting (what did we decide with X), a trip or
    event (when did I go to Y, where did I stay), an email or chat, his notes/diary, or a count (how many
    meetings/emails with X). Pass the user's question VERBATIM as `question` — any language, names in
    any case form.

    `terms`: ALWAYS pass 4-8 short search queries (1-4 words each) that would find the answer in his raw
    chats, emails and diary, in EVERY language his records are written in, with names in every script they are
    written in and likely synonyms, e.g. for "when did I get my new flat?": ["new flat", "moved flat", "flat keys",
    "rent contract"] and the same queries in each of his other languages. The passages section finds only what
    these words match. Each pack starts by naming the languages of his records (each by its most frequent words)
    and any your terms found no passage in: call ask again with terms in those.

    One call fans out to every store: the people registry (identity, emails, phones, Telegram), People
    notes (last contact), recorded meetings (summary, decisions, action items), the calendar, Gmail,
    Telegram/WhatsApp chats, the diary, raw full-text and the graph — and returns one evidence pack where
    every line has a date and a [source path]. Its first section, PASSAGES, is his own records (the ground truth):
    read them first and answer from them, naming the source in plain words ("your chat with X on 3 May 2022").
    If the answer is not there, call ask again with other `terms` before saying you don't know; use
    about/vault_search/trajectory only to dig further."""
    return _ASKER.ask(question, terms=terms) + _sealed_section(list(terms or []) or [question])


@mcp.tool()
@_profiles.guard("people_for", _profiles.FILTER)
def people_for(terms: list[str], limit: int = 15) -> str:
    """Find the user's REAL CONTACTS connected to a place or topic, ranked, each with evidence facts.
    Noise (Ferraris, channels, one-off mentions) is auto-filtered by grounding against the user's roster.
    `terms` is a list — EXPAND it yourself with synonyms and both scripts before calling, e.g.
    ['Berlin','Берлин'] or ['cycling','gravel','велоспорт','MTB']. After calling, JUDGE each contact's true
    link from the evidence (lives there / visits / only did logistics / declined) — don't just list them.
    Use for: 'who do I know in <place>?', 'who's into <topic>?', 'who should I see in <city>?'."""
    return ENG.people_for(terms, limit=limit)


@mcp.tool()
@_profiles.guard("relationship", _profiles.FILTER)
def relationship(a: str, b: str, limit: int = 25) -> str:
    """How two people/entities relate — facts mentioning BOTH, grouped by WHOSE chat they came from
    (the perspective). Use for 'what is X to Y?', 'what does X think about Y?', 'how do X and Y know each
    other?'. Opinions are rarely stated outright: report the interactions and be honest about whose
    vantage they are from (e.g. 'mostly from Y's chat, so it's Y's side').
    Each side may be a name or a people-registry person id (`p_…`); a person is matched across ALL their
    chats/emails and every name they go by. An ambiguous name returns a list of people with ids — ask
    the user which one, then call again with the id."""
    return ENG.relationship(a, b, limit=limit)


@mcp.tool()
@_profiles.guard("about", _profiles.FILTER)
def about(person: str, limit: int = 30) -> str:
    """A contact's profile from the graph: summary + facts from THEIR OWN chat, plus how OTHER chats
    refer to them, with current facts separated from superseded ones. Use for 'what do you know about
    <person>?'. Prefer this over a flat search for a single known person.
    `person` may be a name (any script/order) or a people-registry person id (`p_…`). The profile joins
    ALL of that person's Telegram chats and email threads under one identity. If the name matches several
    people you get a short list (name — hint (p_…)): ask the user which one, then call about(p_…)."""
    return ENG.about(person, limit=limit)


@mcp.tool()
@_profiles.guard("verify", _profiles.VERIFY)
def verify(refs: list[str], group_id: str | None = None) -> dict:
    """Verify fact ids before citing them.

    Pass the fact ids (the short tokens from the ⟦…⟧ citation markers) you are
    about to cite. Drop any id returned as invalid — never cite a fact id that is
    not confirmed present in the graph. Optionally scope to a group_id namespace.

    Returns {"valid": [...], "invalid": [...]}.
    """
    return ENG.verify(refs, group_id=group_id)


@mcp.tool()
@_profiles.guard("recall", _profiles.FILTER)
def recall(terms: list[str], limit: int = 25) -> str:
    """General fact recall about a topic, each labelled with whose chat — and the user's OWN facts pulled
    out separately. Use to GROUND a task (an incoming email, a plan) in what the graph already knows about
    the user, e.g. recall(['camping','tent','hiking','trail']) before answering a gear-shop email.
    EXPAND terms with synonyms / both scripts yourself.

    HYBRID: this also blends in raw full-text hits from the vault notes (emails/chats) under a
    "Raw notes" heading — details the entity graph never extracted (addresses, order/ticket
    confirmations, one-off brand names). Treat those raw lines as real evidence and FOLLOW their
    LEADS (a raw hit naming a new brand/place → search it again with vault_search)."""
    out = ENG.recall(terms, limit=limit) + _sealed_section(terms)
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


@mcp.tool()
@_profiles.guard("vault_search", _profiles.DENY)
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


@mcp.tool()
@_profiles.guard("bridge", _profiles.DENY)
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


@mcp.tool()
@_profiles.guard("ground_check", _profiles.DENY)
def ground_check(claims: list[str]) -> str:
    """Verify — BEFORE stating them — that concrete specifics are literally in the vault. Pass EVERY
    specific your answer will assert: a phone, email, street address, building/room, appointment
    date/time, price. Each is normalized (spacing/punctuation ignored, so '+49 3011 22-33444' matches
    a signature stored '22 33 444') and confirmed against the raw notes. DROP every ✗ UNSUPPORTED
    result — it is CONFABULATED or CONFLATED from another thread, not a real fact, no matter how
    plausible it feels. Run this as the last step before answering, alongside verify() for graph
    citations. This is the guard against inventing phone numbers, buildings, or appointment times."""
    return _vault_search.ground_check(_VAULT_DIR, claims)


@mcp.tool()
@_profiles.guard("trajectory", _profiles.FILTER)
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


@mcp.tool()
@_profiles.guard("staleness", _profiles.FILTER)
def staleness(days: int = 90) -> str:
    """List roster contacts whose newest graph fact is older than `days` days.

    Returns each person with the date of their last recorded fact. Use for
    'what's gone quiet?', 'who haven't we heard about in a while?',
    'what are the gaps in the graph?', 'what don't we know any more?'.
    Default threshold is 90 days.
    """
    return ENG.staleness(days=days)


@mcp.tool()
@_profiles.guard("connection", _profiles.FILTER)
def connection(person: str, source: str | None = None, limit: int = 5) -> str:
    """How the user is connected to `person` (or how `source` is): the chats/emails/groups/meetings
    where they meet, mutual contacts, and if there is no direct tie the shortest chain of people —
    each with cited facts. Joins every source by the people registry. Use for 'how do I know X?',
    'who could introduce me to X?', 'how are X and Y connected?'. Names or registry ids (`p_…`)."""
    return ENG.connection(person, source=source, limit=limit)


@mcp.tool()
@_profiles.guard("circles", _profiles.FILTER)
def circles(person: str | None = None, limit: int = 8) -> str:
    """The user's social circles: groups of people linked to EACH OTHER (work, school, a group chat
    crowd), with where they meet and the people bridging circles. With `person`: their circle and
    direct ties. Use for 'what are my circles/clusters?', 'which crowd is X from?'."""
    return ENG.circles(person, limit=limit)


@mcp.tool()
@_profiles.guard("key_people", _profiles.FILTER)
def key_people(scope: str | None = None, limit: int = 15) -> str:
    """Who matters. No scope: the most-linked people and the bridges in the user's whole network.
    scope = a group chat's name, a namespace id or 'meetings': the people with the most facts there,
    each with their newest fact. For a TOPIC or place use people_for instead."""
    return ENG.key_people(scope, limit=limit)


@mcp.tool()
@_profiles.guard("related_meetings", _profiles.FILTER)
def related_meetings(meeting: str, limit: int = 5) -> str:
    """Recorded meetings that share the most people and topics with one meeting, picked by words of
    its title and/or its date (YYYY-MM-DD; the latest if several match). Use for 'what else did we
    discuss about this?', 'earlier meetings like the one with X'."""
    return ENG.related_meetings(meeting, limit=limit)


@mcp.tool()
@_profiles.guard("graph_view", _profiles.DENY)
def graph_view(mode: str = "person", subject: str | None = None, source: str | None = None,
               limit: int = 40, lang: str = "en") -> dict:
    """A PICTURE of part of the user's network, as an interactive widget for the Suslik chat. Use when
    he wants to SEE it: 'show/draw how I know X' (mode=connection, subject=X; source=Y for 'how are
    X and Y connected'), 'show my circles' (mode=circles), 'draw my network around X' / 'X's circle'
    (mode=person, subject=X), 'what meetings connect to this one' (mode=meeting, subject=words of the
    title and/or YYYY-MM-DD). limit = nodes (3-60, default 40); lang is ignored (the widget is in English).

    Returns {ok, summary, widget: {title, html, height}, graph}. Pass `widget` to suslik_widget
    unchanged and do NOT read or print the html (it is ~25 KB): in code mode
    `const v = JSON.parse((await MCP.graphTools.graphView({...})).content[0].text);
     const [w] = await catalog.search("suslik_widget"); return {summary: v.summary, ok: v.ok && await w(v.widget)};`
    Then reply with one line from `summary`. ok=false: say `summary` in text, no widget. Taps on a
    dot show who/what it is; its buttons send the owner's follow-up ('Tell me about X') to you."""
    return ENG.graph_view(mode, subject=subject, source=source, limit=limit, lang=lang)


@mcp.tool()
@_profiles.guard("context_pointers", _profiles.DENY)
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
if _COPY_GATE is not None:
    _GRAPHS.epoch = _COPY_GATE.check
    _GRAPHS.not_ready = COPY_REFUSAL
# Built at start and kept warm while the apps look; a request is served the last answer at once (graphs_api).
if os.environ.get("GRAPHS_BACKGROUND", "1") != "0":
    _GRAPHS.start_background()


def _served(handler):
    """Every plain route: who may ask is checked first (a caller without the right bearer learns nothing, not even
    whether the copy is ready); then, on a read-only copy, nothing until the copy's gate passes (sealed_copy.py)."""
    import functools
    refuse = _circles_refused if handler.__name__.startswith("circles_") else _plain_refused

    @functools.wraps(handler)
    async def wrapper(request):
        import anyio
        from starlette.responses import JSONResponse
        if (refused := refuse(request)) is not None:
            return refused
        if await anyio.to_thread.run_sync(_copy_refusal) is not None:
            return JSONResponse({"error": COPY_REFUSAL, "not_ready": "copy"}, status_code=503)
        return await handler(request)
    wrapper.copy_gated = True
    return wrapper


def _circles_refused(request):
    """The circles routes answer the gateway only (its bearer); with circles off, like an unknown path."""
    from starlette.responses import JSONResponse
    token = _circles_api.bearer()
    if not token:
        return JSONResponse({"error": "not found"}, status_code=404)
    if not _circles_api.authorised(request.headers.get("authorization", ""), token):
        return JSONResponse({"error": "not allowed"}, status_code=401)
    return None


def _plain_refused(request):
    """With task profiles on, graph-tools's plain routes, like its MCP tools, answer only the gateway (its circles
    bearer): the assistant reaches graph-tools on the same network and must not read memory around the profiles."""
    if not _profiles.enforced():
        return None
    from starlette.responses import JSONResponse
    if _circles_api.authorised(request.headers.get("authorization", ""), _circles_api.bearer()):
        return None
    return JSONResponse({"error": "not allowed"}, status_code=401)


@mcp.custom_route("/graphs/{view}", methods=["GET"])
@_served
async def graphs(request):
    import anyio
    from starlette.responses import JSONResponse
    if (refused := _plain_refused(request)) is not None:
        return refused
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
@_served
async def memory_ask(request):
    """ask's evidence pack over plain HTTP, for the Suslik gateway's live call assistant (suslik/src/live-memory.js):
    the same search the bot's ask tool runs, read-only and without model calls. ?q=<question>&term=<query>…"""
    import anyio
    from starlette.responses import JSONResponse
    if (refused := _plain_refused(request)) is not None:
        return refused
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


@mcp.custom_route("/graphs/facts/{uuid}/{action}", methods=["POST"])
@_served
async def graphs_fact(request):
    """The owner's fix of one fact from the apps' review of dates (date, remove, fine): graphs_api.fact_action."""
    import anyio
    from starlette.responses import JSONResponse
    if (refused := _plain_refused(request)) is not None:
        return refused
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


# ── Contours: the owner's review (circles_api.py; docs/CIRCLES.md §5.6) ──────────────────────────────────────────
# For the gateway's /api/v1/contours/* only, with its bearer (CIRCLES_BEARER_FILE), which the assistant does not hold.
# Unset (circles off): every route answers 404, like an unknown path.
import circles_api as _circles_api

_CIRCLES = _circles_api.CirclesApi(os.environ.get("CIRCLES_DIR", "/circles"), _circles_api.Texts(ENG.driver))


# The parts' counts (GET /api/v1/trust-circles asks on every open of the app's circles page) are worked out as soon as
# a new labels snapshot or new definitions are there, so no open waits the seconds that takes at 270k facts.
def _parts_warmer():
    while True:
        try:
            _CIRCLES._part_facts()
        except Exception as e:  # noqa: BLE001 - the routes work it out themselves then
            print(f"parts count: not worked out ({type(e).__name__})", file=sys.stderr)
        _time.sleep(30)


_threading.Thread(target=_parts_warmer, name="parts-count", daemon=True).start()


async def _circles(request, fn):
    import anyio
    from starlette.responses import JSONResponse
    if (refused := _circles_refused(request)) is not None:
        return refused
    try:
        body = await request.json() if request.method == "POST" else {}
    except Exception:
        body = {}
    try:
        return JSONResponse(await anyio.to_thread.run_sync(fn, body if isinstance(body, dict) else {}))
    except _circles_api.CirclesError as e:
        return JSONResponse({"error": e.message}, status_code=e.status)
    except Exception as e:                               # a query slip must not look like "nothing to review"
        print(f"circles {request.url.path}: {type(e).__name__}: {e}", file=sys.stderr)
        return JSONResponse({"error": "the review could not be read"}, status_code=502)


def _limit(request, default):
    try:
        return max(1, min(100, int(request.query_params.get("limit") or default)))
    except ValueError:
        return default


@mcp.custom_route("/circles/summary", methods=["GET"])
@_served
async def circles_summary(request):
    return await _circles(request, lambda _: _CIRCLES.summary())


@mcp.custom_route("/circles/review/{contour}", methods=["GET"])
@_served
async def circles_review(request):
    c = request.path_params.get("contour", "")
    return await _circles(request, lambda _: _CIRCLES.review(c, _limit(request, _circles_api.REVIEW_LIMIT)))


@mcp.custom_route("/circles/search/{contour}", methods=["GET"])
@_served
async def circles_search(request):
    c, q = request.path_params.get("contour", ""), request.query_params.get("q", "")[:200]
    return await _circles(request, lambda _: _CIRCLES.search(c, q, _limit(request, _circles_api.SEARCH_LIMIT)))


@mcp.custom_route("/circles/resolve", methods=["POST"])
@_served
async def circles_resolve(request):
    return await _circles(request, lambda b: _CIRCLES.resolve(list(b.get("items") or [])))


@mcp.custom_route("/circles/contact", methods=["POST"])
@_served
async def circles_contact(request):
    """How often the owner writes to people who asked his Suslik for the first time: the circle to suggest and why
    (graphs_api.Graphs.contact), for the gateway's GET /api/v1/asks. Registry ids in, nothing of a message out."""
    return await _circles(request, lambda b: _GRAPHS.contact(list(b.get("ids") or [])))


@mcp.custom_route("/circles/part-people", methods=["POST"])
@_served
async def circles_part_people(request):
    return await _circles(request, lambda b: _CIRCLES.part_people(list(b.get("parts") or [])))


@mcp.custom_route("/circles/part-facts/{contour}", methods=["GET"])
@_served
async def circles_part_facts(request):
    """The facts of one part, newest first, a page at a time (circles_api.CirclesApi.part_facts)."""
    c, cursor = request.path_params.get("contour", ""), request.query_params.get("cursor", "")[:200]
    try:
        n = int(request.query_params.get("limit") or _circles_api.PART_FACTS_LIMIT)
    except ValueError:
        n = _circles_api.PART_FACTS_LIMIT
    return await _circles(request, lambda _: _CIRCLES.part_facts(c, cursor, n))


@mcp.custom_route("/circles/part-counts", methods=["GET"])
@_served
async def circles_part_counts(request):
    return await _circles(request, lambda _: _CIRCLES.part_counts())


@mcp.custom_route("/circles/check", methods=["POST"])
@_served
async def circles_check(request):
    return await _circles(request, lambda b: _CIRCLES.check(str(b.get("text") or "")[:2000]))


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
