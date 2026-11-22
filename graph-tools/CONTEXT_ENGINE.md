# Context Engine — design notes

## What was shipped here

`context_pointers` is an **MCP tool** registered in `graph-tools/server.py`.  The LLM calls it
explicitly at the start of a turn (guided by a one-line note in `advise/SKILL.md` and
`people/SKILL.md`).  It runs `gazetteer.find_mentions` + one Cypher lookup per mention, returns an
advisory block like:

```
Known contacts mentioned (pull their profile before answering):
- Николай — lives in Riga, works in shipping
- Илья Бобриков — carpenter at a boatyard, keen on sailing
```

Zero LLM calls.  Fail-open (any exception → "").  Capped at 3 pointers by default.

This is the safest ship path — it does not touch the live bot, requires no OpenClaw config change,
and the model can start using it as soon as the graph-tools container restarts.

---

## People registry: one identity across namespaces

The graph is split per source on purpose (anti-fusion): `tg_<uid>`, `gmail_<email>`, `tgchat_<id>`,
`meetings`, `main`, `notes_*`. The people registry (`openclaw/skills/people-registry`, SQLite) knows
which of those are one human. `graph-tools/people_link.py` bridges them, read-only and fail-open
(registry missing/broken → the roster-only behaviour, unchanged).

- **Resolve** (`about`, `trajectory`, `relationship`, `people_for`, `context_pointers`): a query is a
  person id `p_…`, an identifier (email/phone/tg id), or a name that matches an alias EXACTLY after
  folding (any script/order/spelling). Partial names never resolve («Мадрид» is not «Carl Madrigal»).
  Several exact matches → the single one with a Telegram chat (unmerged duplicates), else a short
  list `Name (p_…) — hint` for the model to ask the user about.
- **Anchors** of a person: every `tg_<uid>` + every `gmail_<email>` namespace (their own chats/emails),
  every alias for the partner node there, and their 2+-token aliases for other namespaces.
- **Linker** (`link_people.py`, `link-people.timer` twice a day after the feeders) stores
  `person_id`/`person_rule` on Entity nodes: `own` = partner node in their own namespace by a 2+-token
  alias; `name` = any namespace, 2+-token name that is an alias of exactly ONE active person. Never a
  bare first name. Idempotent; removes stale links after merges/splits/alias removal. `--dry-run`
  prints counts + examples and writes nothing. Graphiti keeps the property when it re-saves a node;
  new nodes arrive unlinked until the next run (the read path applies the same rules live meanwhile).
- **Deploy**: graph-tools mounts the registry code (`:ro`) and the DB dir — the dir must be writable
  because a WAL reader needs `people.db-shm`; the DB is opened `?mode=ro`. `GRAPH_TOOLS_PEOPLE=0`
  turns the registry off.

---

## The ideal form — OpenClaw context engine (not deployed)

gbrain (the reference implementation) registers a **context engine** via `contracts.contextEngines`
in its `context-engine.ts`.  A context engine is invoked by the OpenClaw runtime **every turn**,
before the model sees the user message, and its output is injected into the system prompt
automatically.  The model never needs to call it — it just appears as extra context.

Shape of a gbrain context engine registration (TypeScript, illustrative):

```typescript
// contracts.contextEngines (gbrain pattern)
{
  name: "roster-pointer",
  invoke: async (ctx: TurnContext): Promise<string> => {
    const mentions = findMentions(ctx.userMessage, gaz);
    return formatPointerBlock(mentions, engine);   // zero-LLM
  },
}
```

---

## What `openclaw.json` currently supports

The deployed `openclaw.json` (checked 2026-06-25) does **not** have a `contextEngines` or
`contextEngine` key.  The config surface it exposes is:

| Key | Purpose |
|-----|---------|
| `agents` | Model selection, identity |
| `channels` | Telegram DM allowlist |
| `gateway` | Auth, proxy settings |
| `skills` | Custom instruction skills (enabled/disabled) |
| `mcp.servers` | MCP tool servers (graphiti, graph-tools) |

There is no first-class context-engine injection hook in the public OpenClaw config schema at this
version.  Skills are instruction files executed by the model; they cannot auto-inject pre-turn
context without a runtime hook.

---

## Wiring step to enable true per-turn auto-injection (future)

When/if OpenClaw exposes a `contextEngines` extension point (equivalent to gbrain's pattern), the
wiring would be:

1. Write a small Python/Node shim that the runtime can exec or HTTP-call:
   ```
   STDIN: {"text": "<user message>"}
   STDOUT: "<pointer block or empty string>"
   ```
   The shim calls `context_reflex.pointers(text, gaz, engine)` and prints the result.

2. Register it in `openclaw.json`:
   ```jsonc
   contextEngines: [
     {
       name: "roster-pointer",
       exec: "/app/graph-tools/context_reflex_shim.py",
       // or: url: "http://graph-tools-proxy:8000/context_pointers"
       injectAs: "system",   // prepend to system prompt
       failOpen: true,
     }
   ]
   ```

3. The runtime would call the shim/endpoint before each turn and prepend the returned string to the
   system prompt — no skill change needed.

Until that hook exists, **the MCP tool form shipped here is the correct approach**: the model calls
`graph-tools__context_pointers(text)` as its first action when it receives a message that might name
people, guided by the skill notes.

---

## File map

| File | Role |
|------|------|
| `graph-tools/context_reflex.py` | Core logic: `pointers()`, `build_gaz_from_roster_path()` |
| `graph-tools/server.py` | MCP tool registration: `context_pointers(text)` |
| `openclaw/skills/advise/SKILL.md` | One-line note to call at turn start |
| `openclaw/skills/people/SKILL.md` | One-line note to call before `about()` |
| `tests/test_context_reflex.py` | Unit tests (fake engine/gaz) + live smoke |
| `graphiti-feeder/gazetteer.py` | Reused: `build_gazetteer`, `find_mentions` |
| `graph-tools/engine.py` | Reused: `Engine` + `uid2canon`; registry-aware `person_for_uid`, `registry_mentions` |
| `graph-tools/people_link.py` | Registry ↔ graph identity: resolver, anchors, linker rules (read-only) |
| `graph-tools/link_people.py` | Linker CLI: writes `person_id` on Entity nodes (`--dry-run`) |
| `tests/test_people_graph.py` | Resolver/linker unit tests + engine/linker tests on a scratch Memgraph |
