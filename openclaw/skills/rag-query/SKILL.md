---
name: rag-query
description: "Search the user's personal Obsidian vault (their own notes, journals, saved quotes, past writing) and return a grounded answer WITH citations. Use whenever the user says 'my notes'/'my vault' or asks what they have written, saved, or thought about something. Their notes live in the vault, NOT in your memory files."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] },
        "primaryEnv": "LIGHTRAG_API_KEY",
      },
  }
---

# rag-query

Retrieve grounded, **cited** answers from the user's personal document index
(LightRAG over their Obsidian vault). Use this whenever a question is likely
answerable from the user's *own* notes, past writing, quotes, journals, or
personal history — e.g. "what do my notes say about X", "summarize my notes on
Y", "have I written anything about Z", "remind me what I thought about …".

**Important:** when the user says "my notes" or "my vault", they mean THIS
vault — not your `MEMORY.md` / session memory. Their personal knowledge is large
and lives only here, so check it before saying you don't know. Do **not** use
this skill for general world knowledge the user did not author.

**Always actually RUN the command** for vault questions. Never claim the index is
down or unreachable without running `query.py` *this turn* — do not rely on a
failure from an earlier message; conditions change. If a run genuinely fails,
retry once, then report the exact `⚠️` line the script printed.

## How to run

```bash
python3 {baseDir}/query.py --mode hybrid "<the user's question, verbatim or lightly rephrased>"
```

Pick a retrieval `--mode`:

- `hybrid` (default) — best general choice; combines vector + graph retrieval.
- `local` — entity/detail-centric questions ("what did I say about <person/thing>").
- `global` — themes / big-picture overview ("what topics do my notes cover").
- `mix` — broadest; use when hybrid misses.
- `naive` — plain vector search; rarely needed.

Optional: `--top-k <n>` to widen/narrow retrieved chunks.

## Using the result

The script prints the answer followed by a `Sources:` list of vault file paths.

- Relay the answer and **keep the citations** — name the source notes so the
  user can verify. Grounding in their real notes is the whole point.
- Do **not** add facts beyond what was retrieved. If retrieval is thin, say so.
- If the script prints a line starting with `⚠️ rag-query` (a soft-fail, e.g.
  "not configured" or "failed: HTTP …"), the index is unavailable — tell the
  user plainly and do not invent an answer. Configuration (the LightRAG API
  key) is set via the secured control panel / gateway env, never in chat.

## Configuration (operator)

Reads two env vars, injected per skill turn via `skills.entries["rag-query"]`
in `openclaw.json`:

- `LIGHTRAG_URL` — default `http://host.docker.internal:9621` (host service).
- `LIGHTRAG_API_KEY` — required; supplied as a SecretRef from the gateway env.
