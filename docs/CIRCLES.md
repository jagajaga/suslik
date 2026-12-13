# Circles: contours, trust circles, the front desk and Suslik-to-Suslik

**Status: design, not built.** Written for the owner's review. Nothing here exists in the code yet unless a
sentence says "today". Paths in backticks are files of this repository that exist now; new code is named as
*new* in plain text. Every person, place and company in the examples is invented.

## 0. Summary

People outside should be able to ask the owner's Suslik a question, for example Dana asking "what is Alex doing in
January?", and get an answer that fits how much the owner trusts Dana. The owner does not have to be reachable when
the question arrives.

A friend's objection shapes the whole design: "any AI with access to data can sooner or later be talked into giving
it away". So nothing here relies on a model refusing. **Any model that reads an outsider's words holds no more of
the owner's data than that outsider may receive.** Deterministic code and separate containers enforce this. Prompts
do not.

| Part | What it is |
|---|---|
| **Contours** | the owner's own sensitivity labels on his data, for example "health", "money", "logistics". Each owner names and defines his own; Suslik only offers a starter set to edit. Every fact gets one or more labels; the strictest one wins |
| **Trust circles** | groups of people the owner sets, for example "family", "close friends", "work". Each has a policy table: which contours, which kinds of question, and how precise an answer may be |
| **Front desk** | a separate small service, and the only thing outsiders talk to. Code authenticates the asker, applies the policy and reads only a pre-filtered *release store*. One model with no data access turns the question into a closed intent. Another model sees only the facts that may be released, plus the question's topic words |
| **Approval (v1)** | in v1, **every** answer is a draft the owner approves (Send, Edit, Deny) before anything leaves. Learned rules only pre-fill drafts. Answering on its own is a later phase that the owner switches on per circle and per kind of question |
| **Suslik-to-Suslik** | the owner's Suslik and a friend's Suslik talk over **MLS (RFC 9420)**. A one-to-one link is a 2-member group; a circle can be a larger group. Each group's *hub* is the Suslik that created it. The design follows the IETF MIMI drafts |
| **Phases** | (1) contours on the existing graph and a review page; (2) "Ask my Suslik" by link or QR, every answer approved; (3) answers sent without approval, switched on per circle and kind of question; (4) Suslik-to-Suslik over MLS; (5) separate storage with per-contour keys for sensitive contours, and least privilege for the owner's own agent |

## 1. Goals, non-goals, rules

Goals:

- An outsider can ask and get an answer that fits his circle, with the owner's approval of each answer in v1.
- What leaves the server is bounded by code the owner can read, and by keys and mounts he can check. A model's good
  behaviour does not set that bound.
- Contours are personal. Nothing in code assumes a fixed list of contours, their names, their number or their
  order.
- Suslik-to-Suslik works between two always-on servers, needs no central server, and survives one side being
  offline.

Non-goals for this design:

- Answering about other people. v1 releases facts **about the owner only**, to every circle, the inner one
  included (open decision D1).
- Hiding from the server's root. [SECURITY.md](SECURITY.md) already says root has everything; that stays true.
- Making the extraction model or the fact store more accurate. Section 15.6 says how to measure the effect of this
  design on accuracy. Nothing here claims an improvement.

Rules carried from the repository:

- **No vocabularies** ([NO_VOCABULARIES.md](NO_VOCABULARIES.md)). The code never matches contour names or question
  words. Contours are owner data, referred to by id. The starter set is interface text in a settings file, offered
  once. The labelling model gets only the owner's own contour names and descriptions, the pattern
  `scripts/salience.py` already uses. Intent ids are protocol identifiers.
- **Thin clients.** The server writes every word the apps show: labels, summaries, risk lines, drafts. Dates go out
  as epoch fields (`suslik/test/ui-words.test.js`). The apps render what they get and stay offline-first: cached
  copy first, then refresh.
- **Every app has every feature** (`suslik/features.yml`).

## 2. Terms

| Term | Meaning |
|---|---|
| owner | the person whose Suslik it is |
| asker | someone outside who asks: a person with a link the owner sent, or another Suslik |
| contour | one of the owner's sensitivity labels; an id plus the owner's own name, description and rank |
| item | something that can carry contours: a graph fact (`RELATES_TO` edge), an episode (`Episodic`), a raw-text unit (`graph-tools/rawindex.py`), a calendar event |
| trust circle | an owner-set group of people with one policy. In code it is `trust_circle`, never `circle` (see below) |
| policy | per circle: allowed contours, allowed intents, and a precision level per intent |
| intent | one value of the closed schema the question parser outputs (section 6.3) |
| release store | the only data the front desk can read: items already filtered to released contours, about the owner, coarsened to the finest precision any circle may receive (section 7.4) |
| hub | the Suslik that created an MLS group. It orders the group's commits and relays its messages |

**Naming clashes.**

- graph-tools already has "circles": groups of people found by Louvain clustering (`graph-tools/engine.py`
  `circles`, the `circles` MCP tool in `graph-tools/server.py`, the `circle_names` table behind
  `PUT /api/v1/graphs/circles/:key/name`). Those are *detected social circles*. They can be used as **suggestions**
  for trust circles, and are never the same object. Code and API use `trust_circle`.
- [modules/suslik.md](modules/suslik.md) uses "front door" for an outside auth gateway. "Front desk" here is
  unrelated.

## 3. What exists today (the ground this stands on)

| Today | Where | What this design takes from it |
|---|---|---|
| One owner account (`users.role='owner'`, id 1) plus throwaway test accounts. There is no guest principal | `suslik/src/auth.js`, `suslik/src/server.js` | askers are a new principal, kept outside the gateway's `users` and `devices` |
| Device tokens; pairing by one-time code and QR (`/pair`, `suslik://pair`) | `suslik/src/pairing.js` | the invite link and QR patterns |
| Step-up signed requests: a P-256 device key that the OS releases only after a biometric or passcode check, enrolled with the owner's authenticator code; the host checks every signature | `suslik/src/secrets.js`, `secrets-panel/app.py`, [API.md "Step-up"](../suslik/docs/API.md#step-up-one-device-key-a-fresh-confirmation-for-every-change) | **every** outward Send and every policy change is signed this way, and the front desk checks the signature, so a hijacked gateway or assistant cannot approve |
| Cards (`cards` table) whose answer flows back into the chat's OpenClaw session as a prompt | `suslik/src/cards.js`, `suslik/openclaw-plugin/suslik-cards/index.js` | **not** used for asks: an outsider's words must not reach the main agent's session as a card answer (section 8.1) |
| Payments: owner approval through a `confirm` card; selfadmin reads the gateway's SQLite read-only to check the tap | `selfadmin/payments.py` | precedent for "the executor checks the approval itself". The front desk goes further and checks a device signature, not a database row |
| Inbox; content-free push (FCM, APNs) | `suslik/src/inbox.js`, `suslik/src/push.js` | tells the owner an ask is waiting, with no question text in the push |
| Memory gate: an LLM judges whether a save is sensitive and fails closed | `suslik/src/memory-gate.js` | the model the contour labeller follows |
| The graph: Memgraph Community (no roles, no label-based access, one database, **one Bolt user for every service**) | [MEMGRAPH.md](MEMGRAPH.md), `graphiti/memgraph/graphiti_memgraph/driver.py` | the front desk must **not** get the Bolt user. A job with it writes the release store (section 7.4) |
| Namespaces (`group_id`) per source: `tg_…`, `wa_…`, `gmail_…`, `notes_…`, `meetings`, `location`, `cx_…`, `main` | `scripts/sources.py`, the feeders | per-source default contours (section 5.4) |
| The owner's `canonical_id='owner'` on his entities; `person_id` from the people registry | `graph-tools/identity.py`, `graph-tools/link_people.py` | the "about the owner only" filter |
| Answers start from raw-text passages, then graph facts | [MEMORY.md](MEMORY.md), `graph-tools/ask.py` | raw-text units need contours too, not only facts |
| People registry (SQLite: `person`, `identifier`, `alias`, …) | `openclaw/skills/people-registry/people_registry.py` | askers are registry persons; circles hold registry ids |
| Calendar: hourly export to the vault plus `data/calendar-upcoming.jsonl` (only `--upcoming-days`, default 7) | `scripts/calendar-export.py` | availability needs a longer horizon (section 7.4) |
| The hardened layout: `cap_drop`, `no-new-privileges`, split internal networks, per-service secrets | [PACKAGING.md §7](PACKAGING.md#7-the-stack-one-compose-project-hardened-by-default), `scripts/stack-init.py`, `stack/compose.yml` | where the new services sit (section 13) |
| The one public entry: `public-edge` (Caddy) from `stack/public/Caddyfile.tmpl` | `scripts/stack-init.py` `public_caddyfile` | new `handle` blocks for the asker page and federation |
| Owner modules can hide MCP tools from the assistant (`hideTools`) | [modules/owner-modules.md](modules/owner-modules.md) | precedent for per-task tool limits (phase 5) |
| Backups: restic, nightly, the whole `DATA_DIR` included | [modules/backup.md](modules/backup.md) | MLS state is backed up, but restoring it never reuses it silently (section 10.10) |

**"suslik-std".** The brief asks for deployment in the hardened "suslik-std" layout. That name appears nowhere in
the repository. This spec takes it to mean the hardened layout (`STACK_LAYOUT=hardened`, the only layout
`./install` makes); open decision D15 asks the owner to confirm.

## 4. Architecture

```mermaid
flowchart LR
  web["asker's browser<br/>(link or QR)"] -->|HTTPS ask host| pe["public-edge"]
  peer["friend's Suslik"] -->|HTTPS /federation| pe
  pe --> fd["front-desk<br/>(code only)"]
  pe --> fed["federation<br/>(MLS, Rust)"]
  fed <--> fd
  fd <--> llm["desk-llm<br/>(no data, no mounts)"]
  llm --> mp["model provider"]
  fd --- rs[("release store<br/>read-only")]
  ex["desk-export job"] -->|writes| rs
  ex --> mg[("Memgraph")]
  lab["contour-labeller job"] --> mg
  sg["suslik-gateway"] <-->|owner's asks,<br/>signed decisions| fd
  apps["owner's apps"] --> sg
```

| Component | Code (new) | Runs as | May reach | Holds |
|---|---|---|---|---|
| **contour-labeller** | a feeder-style job beside `graphiti-feeder/` | scheduler job, profile `feeder` | `graph` (Bolt), `egress` (extraction model) | the extraction model key, as the feeders do |
| **desk-export** | `frontdesk/` (Python), job entry point | scheduler job | `graph` (Bolt, read queries only), the vault and calendar sidecars read-only, the release store read-write | Bolt credentials (the shared user; see weakness W11) |
| **front-desk** | `frontdesk/` (Python) | service, module `circles` | networks `desk` (gateway), `desk-llm`, `desk-edge` (public-edge), `fed` (federation). No `graph`, no `egress` | `circles.db` (policies, askers, asks, audit), the release store read-only, the step-up device list read-only, its bearer token |
| **desk-llm** | `frontdesk/` image, second entry point | service, module `circles` | `desk-llm` and `egress` only | a model key (its own scope). **No mounts, no database, no other network** |
| **federation** | `federation/` (Rust, openmls) | service, module `federation` (phase 4) | `fed`, `desk-edge`, `egress` | MLS state and the Suslik identity key, in its own data directory |
| **keyring** (phase 5) | `keyring/` | service | its own internal network, only to granted clients | per-contour key-encryption keys (section 11) |

The gateway (`suslik/`) gains owner routes that proxy to the front desk, the same way `suslik/src/meetings-proxy.js`
proxies the meetings server (owner only, `user_id === 1`). The gateway never holds the release store, never sees
MLS state, and **cannot approve an answer**: an approval is a payload signed by the owner's device key, and the
front desk checks it (section 8.2).

## 5. Contours (personal to each owner)

### 5.1 Data model

Contours live in the front desk's `circles.db`, because the front desk enforces them. The front desk writes a
read-only copy of the definitions (`contours.json`: id, version, name, description, rank) for the labeller and
graph-tools.

```
contour(
  id TEXT PRIMARY KEY,            -- opaque, "ct_" + 8 random base32 chars; never shown, never derived from a name
  name TEXT, description TEXT,    -- the owner's own words, in his languages
  rank INTEGER,                   -- the owner's order of strictness; higher = stricter
  never_out INTEGER,              -- 1 = no policy can allow it (the owner's hard stop)
  free_text_ok INTEGER,           -- 1 = the writer model may phrase free text from it (section 7.5)
  separate_storage INTEGER,       -- phase 5: kept in its own store with its own key
  version INTEGER, created_at, updated_at, deleted_at)
contour_source_default(group_id_prefix TEXT, contour_id TEXT)   -- section 5.4
```

There are two pseudo-contours, which code knows by role, not by name:

- **unsorted**: an item with no label yet, a label below the confidence threshold, or a label from an old
  definition version. **No policy can release it.**
- **mentions-others**: an item that is about, or names, someone other than the owner. In v1 no policy can release
  it (open decision D1).

### 5.2 Labels on items

Labels are written where the items live, so retrieval can filter where it reads:

- On `RELATES_TO` edges and `Episodic` nodes in Memgraph: `contours` (list of contour ids), `contour_by`
  (`source` | `model` | `owner`), `contour_conf` (0–1), `contour_v` (the definitions version used),
  `mentions_others` (bool).
- On raw-text units, in graph-tools' raw index (`graph-tools/rawindex.py`): the same fields, keyed by unit id.
- On calendar events: in the release store only. Calendar events are not in the graph today.

**Strictest wins.** An item with several contours can be released only if *every* one of them is allowed, and the
item's effective rank is its highest contour rank. An owner override (`contour_by='owner'`) replaces model labels.
It never sits beside them.

**Round-trip caveat.** Graphiti writes nodes with `SET n = node`, which replaces every property. Extra node
properties survive because Graphiti reads them back into `attributes`. Nobody has checked this for edges yet. So
phase 1 starts with a test: write labels, run a feeder pass that touches the same edges, and check the labels are
still there. If they are not, labels move to a side table in graph-tools keyed by edge uuid. Either way, a lost
label makes the item unsorted, which fails closed.

### 5.3 Labelling at ingest

A new job runs after the feeders. It picks items with no label, or with `contour_v` older than the definitions, and
sends them in batches to the extraction model. Each batch carries the owner's contour names and descriptions, and
nothing else about the contours.

The prompt asks for the contour ids that apply, a confidence for each, and whether the item is about or names
anyone but the owner. It runs newest first, under the owner's memory-import cap (`scripts/memory_import.py`).
Batches are cached by content hash, so an edited note is labelled again and an unchanged one is not.

- Labels below the threshold (default 0.7, per contour, set by the owner) go to **unsorted** and to the review
  queue.
- `mentions_others` comes from the model **or** from the graph: an edge whose other end is an entity with a
  `person_id` that is not the owner's. The graph signal needs no model and always wins.
- The job never deletes or rewrites a fact. It only adds labels.

### 5.4 Source defaults

The owner can map a source (a `group_id` prefix, for example `cx_oura` or `notes_diary`) to default contours. A
source default is **added** to the model's labels and never replaces them, so it can only make an item stricter.
Suslik suggests defaults from each source's own description (`scripts/connectors_registry.py`,
`connectors/catalog/*/connector.json` "brief") through the model. The owner confirms each one.

### 5.5 The starter set and editing

On first use, Suslik offers a starter set from a settings file shipped with the language pack. That file is
interface text, like the rest of the apps' words. An example (invented, editable): health, money and banks, state
and legal, intimate and relationships, work and companies, logistics and availability, tastes and
recommendations, home. The owner accepts, renames, deletes or adds before anything is labelled. From then on, only
his table exists, and the code never reads the starter file again.

| Edit | What happens to items |
|---|---|
| rename, describe | the description changes, so `version` goes up; items labelled with the old version become unsorted until labelled again (strict: a sharper description may move items) |
| merge A into B | items labelled A get B; policies that allowed only one of the two allow B only if they allowed **both** (fail closed); the owner sees the policies that narrowed |
| split A into A1, A2 | items labelled A are labelled again, by the model, into A1 or A2 only; until then they are unsorted. Policies that allowed A allow neither until the owner sets them |
| delete A | items labelled A become unsorted if A was their only label; policies drop A |
| change rank | the effective rank of items changes; nothing is released differently until a policy says so |

Every edit is a signed request (section 8.2), because changing what a contour holds changes what leaves.

### 5.6 The review page

Memory ▸ Contours in the apps (section 15):

- per contour: the owner's name, the number of items, the share labelled by model, by source and by the owner, and
  the review queue;
- **the review queue**: low-confidence items, and a random sample of confident ones for measurement (section 17),
  each with "Right", "Move to…" and "Not sensitive". The owner's answers become overrides and also measure the
  labeller;
- per item: the text, its source and date, and its labels with who set them.

graph-tools serves the counts and items. A new fact action, beside the existing date, remove and fine actions at
`POST /graphs/facts/{uuid}/{action}`, writes overrides.

## 6. Trust circles and policies

### 6.1 Data model (in `circles.db`)

```
trust_circle(id TEXT PK, name TEXT, rank INTEGER, created_at, updated_at)   -- owner's names; none built in
circle_member(circle_id, person_id TEXT, added_at)                           -- person_id = people registry id
policy(circle_id, contour_id, allowed INTEGER)                               -- missing row = not allowed
policy_intent(circle_id, intent TEXT, allowed INTEGER, precision TEXT)       -- precision values: section 6.3
person_override(person_id, contour_id | intent, allowed, precision, made_from_ask_id)   -- "always for this person"
auto_switch(circle_id, intent, on INTEGER, switched_at, signed_by)           -- phase 3 only; all off in v1
```

A person in several circles gets the **least** permissive combination: the intersection of contours and intents,
and the coarsest precision. One stricter circle can therefore narrow what a person gets. The owner sees this on the
person's page. A person in no circle gets nothing released: the policy allows no contour and no intent. They can
still ask, and every question goes to the owner without a draft.

### 6.2 Suggestions

Suslik suggests circles and members and never applies them. It reads the people registry, how often and how
recently the owner talks to each person (chat namespaces), the detected social circles (graph-tools `circles`), and
the registry's own notes. It suggests through the model, with the owner's circle names as the only categories. A
suggestion is a list on the circle's page with "Add" next to each person.

### 6.3 Intents and precision (the closed schema)

The question parser can output only this, checked by a strict JSON schema in code (unknown fields refused, enums
closed):

```
{ "intent":  "availability" | "whereabouts" | "recommendation" | "preference" | "status" | "meeting_request" | "other",
  "range":   { "from": "YYYY-MM-DD", "to": "YYYY-MM-DD" } | null,     // validated, ≤ 366 days
  "topic":   [ [start, end], … ] | null,     // character offsets into the asker's own text, ≤ 3 spans, ≤ 80 chars each
  "about":   "owner" | "someone_else" | "unclear",
  "several": true | false,                   // the text asks more than one thing
  "lang":    "<BCP 47 tag>" }
```

The parser never writes free text. `topic` holds **offsets into the asker's text**, so it cannot invent content or
smuggle any. The only other way out of the parser is the intent, and the policy gates the intent.

| Intent | What retrieval reads | Precision levels (coarsest first) | Answer is written by |
|---|---|---|---|
| availability | the release store's day table (section 7.4) | `none`, `free_busy_day`, `free_busy_travel_day`, `half_day` | a template |
| whereabouts | the release store's coarse place table | `none`, `country`, `city` | a template |
| recommendation, preference | released items of `free_text_ok` contours, nearest to the topic spans by the embedder | `none`, `released_items` | the writer model, constrained (section 7.5) |
| status | released items of `free_text_ok` contours, newest first | `none`, `released_items` | the writer model, constrained |
| meeting_request | availability as above | as availability | a template, plus a **pending proposal** card (section 7.7) |
| other, or `about` ≠ owner, or `several` | nothing | — | no draft: the owner writes it, or asks his own assistant (section 8.3) |

Precision is enforced in code when the release store is written (the finest any circle allows) and again per ask
(the asker's own level). No level ever releases event titles, attendees, exact places or times finer than half a
day.

## 7. The front desk

### 7.1 The flow in v1 (every answer approved)

```mermaid
sequenceDiagram
  participant A as asker
  participant FD as front-desk (code)
  participant P as parser (desk-llm)
  participant W as writer (desk-llm)
  participant O as owner's app
  A->>FD: question (link session or MLS message)
  FD->>FD: authenticate, budget check, audit
  FD-->>A: "I'll check with <owner>" (fixed delay, same for everyone)
  FD->>P: question text only
  P-->>FD: intent JSON (schema-checked)
  FD->>FD: policy (circle → contours, intent, precision)
  FD->>FD: retrieval from release store, coarsen
  FD->>W: released items + topic spans (free-text intents only)
  W-->>FD: draft with item ids per sentence (checked in code)
  FD->>O: ask card: question, draft, why, risk lines
  O->>FD: signed decision (Send / Edit+Send / Deny / Ignore)
  FD-->>A: at the next delivery slot: the signed text, or nothing
```

1. **Authenticate** (section 9): a link session bound to a passkey, or an MLS message from a verified peer group.
   Unknown askers get the same 404 as any unknown path.
2. **Budget and audit**: count the ask against the asker's budgets (section 7.6) and write `ask.received` to the
   audit log. An asker over budget still gets the holding reply, and the ask is held with no draft.
3. **Holding reply**: always "I'll check with <owner's display name>", in the asker's language from the language
   pack. It is sent after a fixed delay (default 2 s, plus up to 1 s of random jitter) and **before** any parsing,
   policy or retrieval, so neither its timing nor its wording depends on the question.
4. **Parse**: the question text, and nothing else, goes to the parser on desk-llm. The output is schema-checked.
   Anything that fails the check becomes `intent: other`.
5. **Policy** (deterministic, `frontdesk/` policy module, no model): asker → person → circles → effective policy →
   allowed contours, intents and precision. The result is one of `draft` (the intent is allowed and items exist),
   `no_draft` (not allowed, `other`, not about the owner, or over budget) or `hold` (a probe alert, section 7.6).
6. **Retrieve and coarsen** (code): only the queries the intent allows, only over the release store, filtered again
   by the asker's allowed contours, coarsened to the asker's precision.
7. **Write**: a template for structured intents; the writer model for free-text intents (section 7.5).
8. **Card**: the ask goes to the owner as an ask card (section 8). In v1 nothing else happens until he decides.
9. **Deliver**: at the next delivery slot (section 7.3), send exactly the text the owner signed. Deny and Ignore
   send nothing. An ask that is never decided closes after `ask_ttl` (default 7 days) with nothing sent, so Deny,
   Ignore and silence look the same to the asker.

### 7.2 Why "no" and "asking the owner" look the same

In v1 every ask gets the same holding reply, through the same code path, with a delay that does not depend on the
question. The asker learns nothing until the owner acts. If the owner sends a refusal, that is his choice of words.
In phase 3, an automatic answer also gets the holding reply first and goes out at a delivery slot, so the asker
cannot tell an automatic answer from an approved one by its timing (residual: section 12, W4).

### 7.3 Delivery slots

Approved texts do not go out the moment the owner taps Send, because that would show when he is awake and using
his phone. They go out at the next slot: by default every 30 minutes, at a random offset within the slot, with a
floor of 10 minutes after the ask arrived. The owner can choose "send now" per batch, and then the timing shows.

### 7.4 The release store and desk-export

The front desk never reads the graph, the vault or the calendar. A scheduler job, desk-export, writes a SQLite
release store, by default every 15 minutes and when a policy changes. The front desk mounts that store read-only.

Each run:

1. reads the *export spec* the front desk writes: the union, over all circles, of allowed contours and intents, and
   the finest precision any circle has per intent;
2. selects items whose every contour is in that union, that are not unsorted, that are not `mentions_others`, and
   that are about the owner (`canonical_id='owner'` on the fact's subject, or the owner's own calendar);
3. **coarsens in code** to the finest allowed precision:
   - **availability**: a day table `day(date, state ∈ free|busy|travel, half ∈ am|pm|all)`. Calendar events come from
     `scripts/calendar-export.py` with a longer horizon (a new `--upcoming-days 400` run into its own sidecar file).
     Titles, attendees, locations and descriptions are dropped before the row is written. `travel` comes from
     events the labeller has tagged as trips and from `location` episodes. Busy blocks from events of **any**
     contour count as `busy` (a setting, default on, open decision D16), because a day that looks free when it is
     not is worse for the owner. Weakness W2 covers what busy patterns can reveal.
   - **whereabouts**: `place(date_from, date_to, country, city)` from the same trip sources. The finest level is the
     city, never an address.
   - **free-text items**: the fact text, its contours and its date, for `free_text_ok` contours only.
4. writes the store into a new file and renames it into place, so the front desk never reads a half-written store.

**The guarantee.** A fully compromised front desk can read the release store and nothing else: the union of
everything any circle may get, at the finest precision any circle may get, about the owner only. Every other piece
of data is outside its container, its networks and its credentials. Tests check this (section 16.2).

### 7.5 The writer model, constrained

The writer is used only for `recommendation`, `preference` and `status`, and only over `free_text_ok` contours. It
gets:

- the released items, at most 12, each with an id;
- the asker's topic spans (the asker's own words);
- the owner's display name, and the language the reply should be in.

It never gets the whole question, the asker's name, the circle or any policy. It must return
`{ "sentences": [ { "text": "…", "items": ["it_…"] } ] }`. Code then rejects:

- a sentence with no item;
- a sentence citing an item it was not given;
- a sentence with a number, date or capitalised name that does not appear in its cited items (a check on the text
  itself, with no word list);
- more than four sentences.

If everything is rejected, there is no draft. The card shows which item backs each sentence, so the owner can see
what the draft rests on.

### 7.6 Budgets, the release ledger, probes, audit

**Budgets** (defaults the owner can change, per person and per circle): 10 asks a day and 40 a month per asker.
Availability may cover at most 120 days in one ask and 180 days a month. Free-text intents are limited to 5 a week.
Over budget, the ask is held with no draft and marked. The asker sees no difference.

**The release ledger** records what each asker has received:

```
released(ask_id, asker_id, intent, contour_ids, item_ids, coarse_json, sent_at)
```

Before a card is shown, code computes what the asker would know **after** this answer, together with everything
already sent to them and, separately, to all askers. For structured intents this is a union of day ranges and
places, done in code. The card states it as a risk line written by the server, for example "With earlier answers,
Dana would know you are away 3–17 January". For free-text intents the card lists the last answers to that asker.

**Probe alerts** go to the inbox as a security item (the `kind` the secrets tripwire already uses) and put the
asker's asks on hold:

- a sudden rise in rate;
- repeated `about: someone_else`;
- many `other` or `several`;
- sweeps across many contours, or ranges in a row;
- asks soon after pairing;
- many failed MLS messages from a peer.

The parser's output is not trusted as a security signal, because the asker can steer it. Probes are judged on
counts code can measure.

**The audit log** is an append-only, hash-chained table in `circles.db`:

```
audit(seq INTEGER PK, at, prev_hash, hash, kind, asker_id, ask_id, payload_json)
-- kinds: ask.received, ask.parsed, policy.decided, release.selected, draft.made, owner.decided (device id,
--        signature), message.sent, rule.changed, policy.changed, contour.changed, peer.paired, peer.verified,
--        peer.removed, probe.alert, export.ran
```

The owner sees it per person in the apps. It keeps question texts and sent texts for `audit_days` (default 365,
open decision D10), then keeps only hashes. It is part of the backup.

### 7.7 Requests that act

"Can we meet Friday?" is a `meeting_request`. The answer can carry availability, as its policy allows. The request
itself only ever makes a **pending proposal** on the owner's card, with "Accept and add to calendar", "Suggest
another time" and "Decline". Nothing is booked, sent or accepted without the owner. A remote Suslik's message is
data, never an instruction: no field of any message can run a tool, change a setting or reach the main agent.

## 8. Approval: ask cards

### 8.1 A surface of its own, not a chat card

Asks get their own table and screen, not a chat card. Today a card's answer becomes a `[Suslik card answer]` prompt
in the chat's OpenClaw session (`suslik/src/cards.js` `answerPrompt`). An outsider's words, and drafts built from
them, would then enter the owner's main agent as part of an owner turn. That is a prompt-injection path straight
into the most privileged model. Ask cards are served by the front desk through the gateway and touch no OpenClaw
session.

The owner is told through the inbox: an item of kind `asks` with a new `suslik://asks` target, and a content-free
push. The Telegram mirror never carries asks, because that would send outsiders' questions and drafts through
Telegram's servers.

### 8.2 Signed decisions

Every decision that releases something, or changes what can be released, is a step-up signed payload (the existing
P-256 device key, after a biometric or passcode check). The front desk checks it against the step-up device list,
mounted read-only from the secrets panel's data. Neither the gateway nor the assistant can write to that list.

```
payload = { "id": "<hex>", "op": "asks.decide", "ts": <ms>, "nonce": "<…>", "device": <id>,
            "args": { "decisions": [ { "ask": "ak_…", "do": "send" | "deny" | "ignore",
                                       "text_sha256": "<hex of the exact text>", "text": "<only when edited>" } ] } }
```

- One signature can cover a **batch**, so the owner faces one biometric prompt for many asks.
- The front desk sends only text whose hash matches what the owner signed, and only to that ask's asker.
- A decision is valid for 24 hours after `ts`, so a decision made offline can be queued (section 15.4). Each `ask` is
  decided once, so a replay does nothing.
- Policy, circle, contour and rule changes use the same envelope with their own `op`s.

A hijacked gateway or assistant can show the owner a misleading card. It cannot change what he signs, because the
app builds the payload from the text it shows. It cannot sign. And it cannot make the front desk send anything
unsigned in v1.

### 8.3 What the card offers

- **Send**: the draft as shown. One tap plus the batch's biometric.
- **Edit**: change the text, then send. The edited text is what gets signed.
- **Deny**: nothing is sent. Optionally a fixed polite refusal from the language pack, which the owner picks
  deliberately.
- **Ignore**: nothing now; the ask closes after `ask_ttl`.
- **Remember**: make a rule from this decision (section 8.4).
- **Draft with my assistant** (only on asks with no draft): opens a new chat with the owner's main assistant. The
  question goes in **quoted as untrusted text** from an outsider, and the assistant drafts with full access. The
  result comes back as an *unrestricted draft*. It is shown with a warning band and, in phase 3, is never available
  for batch sending or automatic answers. This is the only path where a model with all the data sees an outsider's
  words. It is no worse than reading an e-mail from that person, and the owner reads the result before signing it.

### 8.4 Rules learned from approvals

"Remember" offers, for the asker or the whole circle: "Draft this kind of answer at this precision" (a
person-level or circle-level policy grant, signed) and "Mark matching drafts as ready". In v1 a rule **never
sends**. It pre-fills the draft and pre-ticks the ask in the batch view, so sending the next one is a single tap.

A rule can widen what a person gets only up to what the owner signed when he made it. It cannot cover a contour the
owner marked `never_out`.

### 8.5 Approval fatigue (it matters more in v1)

Every answer needs the owner, so the design keeps each decision cheap and rare:

| Mitigation | How |
|---|---|
| Batches | asks are grouped by asker and by hour; "Send 3 ready drafts" signs them all with one biometric |
| A digest | non-urgent asks (by default all but the inner circle) wait for a digest at times the owner picks (default 09:00 and 19:00), and only the digest makes a push |
| One-tap send | a draft that matches a rule is pre-ticked; the card shows "matches your rule" |
| Quiet hours | no pushes; asks wait for the next digest |
| Expiry | `ask_ttl` closes forgotten asks with no reply, so the queue never grows without end |
| The asker knows | the holding reply page says "<owner> answers in batches, usually within a day" |
| Measurement | edit rate, time to decide and asks per day per circle (section 17). A high edit rate on one intent says its template or policy is wrong, which is the signal for D2 |

The risk of reflex approval stays (W6). The card puts the risk line and the released items above the Send button.

## 9. Askers

### 9.1 People, by link or QR (phase 2)

1. The owner opens a person in People and taps "Can ask my Suslik". The front desk makes an invite: a 128-bit token
   that works once and expires in 7 days, bound to that registry person.
2. The app shows a link and a QR for the owner to send by a channel he trusts (in person, or a chat he already uses
   with them).
3. The link opens the asker page on a **separate host name** (for example `ask-<prefix>-<ip>.sslip.io`, which the
   public edge gets its own certificate for). Being a different origin from the gateway keeps the page's script
   away from the owner's API (W13).
4. On first open, the page asks the asker to create a passkey for that host. The invite is then used up. The
   owner's app shows "Dana's link was used on a new device", with "That was Dana" and "Revoke".
5. Later visits sign in with the passkey. The page lists the asker's questions and the answers sent.

The page is one static file served by the front desk: a strict CSP, no third-party script, and no cookies beyond
one session cookie that is `HttpOnly`, `Secure`, `SameSite=Strict` and scoped to that host. The text comes from the
server, in the asker's browser language when the language pack has it.

Revoking deletes the asker's passkey and sessions and puts their open asks to Ignore. A new invite is the only way
back in.

### 9.2 Other Susliks (phase 4)

A peer Suslik is an asker bound to the registry person its owner is (the owner links them at pairing). Its
questions arrive as MLS application messages (section 10) and enter the same flow at step 2. Its answers go back the
same way.

On the asking side, the owner's own Suslik **also asks before sending a question out**: the assistant drafts an
outgoing question and the owner approves it, in v1 as in every phase. A hijacked assistant must not be able to put
the owner's data into a question to someone else. Answers that come back are shown in the owner's chat as quoted
data "from Dana's Suslik". If the assistant reads them, they are marked untrusted. They never trigger a tool.

## 10. Suslik-to-Suslik: the secure channel

### 10.1 The interface (so the transport can be swapped)

The front desk and the gateway see only this interface, served by the federation service on `fed`. The protocol is
an implementation detail behind it.

| Call | Meaning |
|---|---|
| `identity()` | this Suslik's id: the fingerprint of its identity root key, and its endpoint |
| `invite(person_id)` → payload for a QR or link | start a pairing (section 10.4) |
| `accept(invite_payload)` → peer | the other side of a pairing |
| `safety_number(peer)` → 60 digits and a QR | for verification |
| `verify(peer, signed)` | mark a peer verified (owner-signed) |
| `send(group, message)` → id | a sealed, authenticated message to every member of a group |
| `receive()` → stream of `(group, sender peer, message, verified)` | inbound messages, already authenticated |
| `add(group, peer)`, `remove(group, peer)`, `leave(group)` | membership |
| `rotate()` | refresh this Suslik's keys in every group |
| `revoke_identity()` | announce that the identity key is lost (section 10.9) |

### 10.2 Options compared

The owner asked for an honest comparison before choosing. The choice is **MLS** (owner decision); the table is kept
so the reasoning is on record.

| | Signal (X3DH or PQXDH + Double Ratchet, libsignal) | Noise IK (keys pinned at pairing) over HTTPS or WebSocket | **MLS, RFC 9420 (openmls) — chosen** | OpenPGP, "gpg-ish" (static keys, sign and encrypt) |
|---|---|---|---|---|
| Forward secrecy | yes, per message | per session: each handshake mixes new ephemeral keys; within a long session only after rekeying | yes: per epoch, and per message within an epoch (secret tree ratchets) | **no**: an old message is readable once the key leaks, unless keys rotate by hand |
| Post-compromise security | yes, after the next DH ratchet step | partly: a passive attacker who stole a static key cannot read new sessions, but an active one can impersonate until the keys are re-pinned | yes, after an Update or Commit from the compromised member | no |
| Offline delivery | designed for it (prekeys, an untrusted server holding messages) | needs both ends online for the handshake; fine between always-on servers with a send queue | asynchronous: KeyPackages plus a Delivery Service (here, the hub) | trivially asynchronous |
| Groups | pairwise sessions or sender keys; group PCS is weak with sender keys | pairwise only; membership is our own code | native; commit cost grows with the log of group size; add, remove and update are part of the protocol | encrypt to N recipients; no FS; membership is a list |
| Metadata | Signal's sealed sender protects against Signal's servers; here there is no server, so IP addresses and timing show either way | IP addresses and timing; the handshake hides identities from a passive observer | IP addresses and timing; the hub sees every member's traffic; the group id and epoch are in clear headers | key ids of recipients in clear, unless hidden; IPs and timing |
| Implementation size and risk | large but mature; we would build our own multi-device and group layer | very small (the `snow` crate, about the smallest audited surface); we would write framing, rekeying and membership ourselves | medium to large; **the state machine and its storage are the main risk** (section 10.10) | large parsers with a history of CVEs; easy to misuse (no FS, no replay protection) |
| Licence (Suslik is AGPL-3.0-only) | AGPL-3.0: compatible | `snow`: Apache-2.0 or MIT: compatible | openmls: MIT; mls-rs: Apache-2.0 or MIT: compatible | GnuPG GPL-3.0-or-later (compatible through AGPL's section 13); Sequoia LGPL-2.0-or-later: compatible |
| Multi-device | per-device sessions (Sesame) | one session per pair of keys | devices are members | one key copied to every device |
| Standards | de facto; not an IETF standard | the Noise Protocol Framework spec | an IETF RFC; cross-provider work in the IETF MIMI drafts | RFC 9580 |

**Why MLS.** One protocol covers one-to-one links (2-member groups), circles of several people, and a future
company Suslik with many members. It gives forward secrecy and post-compromise security in groups. Membership
changes (add, remove, a lost key) are part of the protocol rather than our own code.

**Noise is the simpler alternative.** For one-to-one links between two always-on servers, Noise IK with keys pinned
at pairing would be a fraction of the code and of the state: no epochs, no ordering, no tree. The honest price:

- groups would be pairwise fan-out;
- membership would be our own code;
- post-compromise security would hold only against a passive attacker.

If the owner ever wants to drop groups from scope, Noise IK is the fallback, and the interface in section 10.1
allows the swap.

### 10.3 Members, groups and the model (MIMI)

The federation follows the shape of the IETF MIMI work (More Instant Messaging Interoperability). Those documents,
the MIMI architecture and protocol, are **Internet-Drafts, not standards**, and will change. Suslik uses their
shape, not their wire format:

- each group has one **hub**, the Suslik that created it;
- the hub orders the group's handshake messages (commits) and relays its application messages;
- the other members are *followers*.

**Members are servers only.** In v1 each Suslik is a single MLS member: its federation service. The owner's apps
are not members. They talk to their own server over the existing API, for four reasons:

1. the server is what answers, so it has the plaintext anyway, and making the apps members adds no
   confidentiality against it;
2. the apps are thin and offline-first, while an MLS member must process every commit in order, and a phone off
   for a month would hold up or desync every group;
3. peers would see how many devices the owner has, and when each one comes and goes;
4. one member per Suslik keeps groups small and commits cheap.

**Every group starts with one member.** A group is created by its hub alone (a 1-member group, which MLS allows)
and grows by Add commits. Pairing is "create my group, add you", so a one-to-one link and a circle group share one
code path.

**A group's answers follow its least trusted member.** A question asked inside a group is seen by every member, and
so is its answer. An answer into a group is therefore drafted under the intersection of every current member's
policy. The card says so ("seen by 4 Susliks in Family"). Directed questions should use the one-to-one group, and
the asker page and the assistant both default to it.

**Later option, a "self group".** The owner's own endpoints (server, Mac, iPhone, Android) could form one MLS group.
That would give end-to-end encryption between his devices even across relays, and revoking a lost phone would be a
Remove. The cost is everything in reason 2 above, plus moving the apps from thin clients towards clients holding
keys and state. It is not in v1 (open decision D11).

### 10.4 Identity, credentials, pairing (the Authentication Service)

- **Identity root key.** Each Suslik has one Ed25519 root key, made at first start of the federation service and
  stored in its data directory (mode 600). Its fingerprint is the SHA-256 of the public key, in base32. That
  fingerprint is the Suslik's id.
- **MLS signature keys.** Each Suslik makes a separate signature key per group, valid for 30 days at most. The root
  key certifies it in the credential. The root key is used only to certify keys, to pair and to revoke.
- **Credential.** A `BasicCredential` whose identity bytes are a deterministic CBOR map:

  ```
  { "v": 1, "id": "<root fingerprint>", "root": <root public key>, "endpoint": "https://…/federation/v1",
    "sig_key": <this leaf's signature public key>, "not_after": <unix s>, "cert": <root signature over the rest> }
  ```

  The Authentication Service is code in the federation service. It accepts a leaf only if:
  - `cert` verifies under `root`;
  - `sig_key` is the leaf's signature key;
  - `not_after` is in the future;
  - `root` belongs to a peer this Suslik paired with, or comes from an invite it is accepting.
- **Pairing (owner A invites owner B).**
  1. A's app asks for an invite. A's federation creates a 1-member group and returns
     `{ v, endpoint, token (128-bit, once, 24 h), fp (A's root fingerprint) }` as a QR and a link.
  2. B scans it with B's app, which hands it to B's server.
  3. B's federation calls `POST /federation/v1/join` at A's endpoint, sending the token, a fresh KeyPackage and its
     credential.
  4. A's federation checks the token, adds B (commit plus Welcome) and returns the Welcome.
  5. B checks that A's credential in the tree carries the root key whose fingerprint was in the QR. That
     authenticates A to B.
- **Verification (B to A).** A does not know B's root key until it arrives. Both apps show the same **safety
  number**: the first 30 bytes of SHA-256 over a version string and both root keys, sorted, as 60 digits in 12
  groups of five, plus a QR of the same. B can be verified in either of two ways:
  - in person: A scans B's safety QR;
  - remotely: both owners read the number to each other on a call they trust, and both tap "Matches".

  Each tap is an owner-signed request. Until A has verified B, B is **unverified**: the front desk labels B's asks
  "unverified Suslik", gives B no circle policy at all, and every ask goes to the owner with no draft.
- **The person.** At pairing, each owner picks which registry person the peer belongs to. The front desk keys
  policy on that person.

### 10.5 KeyPackages

The federation endpoint **never publishes KeyPackages to anyone who asks.** Federation servers are always on, so a
KeyPackage is made on demand, one per authenticated request:

- at pairing, in step 3 of section 10.4, against a one-time token;
- to add an existing peer to another group: the hub sends a `keypackage.request` application message in the
  existing one-to-one group, and the peer answers with a fresh KeyPackage in a `keypackage` message.

So there is no pool that strangers could drain: KeyPackage exhaustion cannot happen, and neither "last resort"
KeyPackages nor prekey refills are needed. KeyPackages carry a 7-day lifetime extension and are used once; an
unused one is deleted when it expires. Requests are limited per peer (default 20 a day).

### 10.6 The hub as Delivery Service: ordering, epochs, conflicts

- **Ordering.** A member sends a commit to the hub's endpoint (`POST /federation/v1/commit`). The hub accepts the
  first valid commit for the current epoch and fans it out to every member. For any later commit for that epoch it
  answers `409` with the commits the sender missed (`GET /federation/v1/commits?since=<epoch>`). The sender applies
  them, then rebuilds its proposal and sends it again.
- **Who may commit what.** A group context extension (`suslik_group`, ours) names the hub's leaf and the group's
  rules. Members check them, and reject a commit that breaks them:
  - only the hub adds or removes members;
  - any member may commit an Update of its own leaf;
  - any member may propose its own Remove (to leave).
- **Epoch window.** Members keep the previous epochs' secrets for decryption only, for at most 1 hour and at most 3
  epochs (openmls `max_past_epochs`). Messages in flight across a commit still open, and nothing is ever sent under
  an old epoch.
- **Application messages when the hub is down.** Normally they go through the hub, which relays them. When the hub
  cannot be reached, the sender fans out directly to each member's endpoint (the endpoints are in the credentials).
  Members drop duplicates by `(group, epoch, sender leaf, generation)`. **Application messages keep flowing.
  Membership changes and key updates wait** for the hub. The sender queues them and retries with backoff.
- **A hub down for long.** After 7 days, every member's owner sees "the Family group's hub has been unreachable for
  7 days". With his approval, the member with the highest rank in the hub's own `suslik_group` successor list
  creates a new group and adds the other members. Their credentials are already verified, so no one pairs again,
  and each Suslik accepts the Welcome because the credential matches a verified peer. A one-to-one group whose hub
  is the other side just waits; there is no one else to go on with.
- **Hub handover.** While up, a hub can hand the role to another member with a commit that changes `suslik_group`.

### 10.7 Membership changes, revocation, a compromised member

| Event | What happens |
|---|---|
| The owner adds a peer to a circle group | his hub fetches a KeyPackage over the one-to-one group, commits the Add and sends the Welcome. New members cannot read earlier messages (MLS) |
| The owner removes a peer | the hub commits the Remove; the peer's later messages fail; its policy and person link are dropped at once, before the commit is accepted, so the front desk ignores it even while the commit waits |
| A peer leaves | it proposes its own Remove; the hub commits it |
| Key rotation | each member commits an Update of its leaf at least weekly and after 1,000 messages it sent; signature keys rotate within 30 days (`not_after`) |
| A peer seems compromised (probes, strange traffic, its owner says so) | the owner removes it (above), blocks its root key, and invites again only after both owners meet or call. Until the Remove is committed, the front desk treats every message from that peer as an unverified asker |
| We are not the hub and the hub is the compromised one | we leave the group, block its root key, and, for a circle group, start a new group with the remaining verified peers |
| Our own server is compromised | `revoke_identity()`: a statement signed by the old root key, "revoked, no successor". Peers accept it from anyone who can sign with that key, and close every group with it. A **successor** key is never accepted from a revocation statement, because the attacker could sign one too: the owners pair again in person or on a call |

**External commits are not allowed.** No group publishes the external public key in its GroupInfo, and members
reject any external commit. Joining happens only through a Welcome after a pairing the owners verified. A leaked
GroupInfo is therefore not a way in.

### 10.8 Ciphersuite and library

- **Library: openmls** (Rust, MIT). It is used in production messengers. An independent security audit by SRLabs,
  funded by the Sovereign Tech Agency, has been announced; read the report and pin a version that has its fixes
  before phase 4. It has experimental support for an X-Wing hybrid ciphersuite through libcrux.
- **mls-rs** (AWS, Apache-2.0 or MIT) was the other candidate. It states full RFC 9420 conformance; its
  documentation said it had not had a full third-party audit. Both licences are compatible with AGPL-3.0-only.
  openmls is chosen for the audit and the PQ suite (open decision D4).
- **Integration.** A small Rust service, `federation/`, owns all MLS state. The Node gateway and the Python front
  desk never link MLS; they call the federation service's local HTTP API on `fed` (section 14.3). The image builds
  in `images.yml` like the others, and `THIRD_PARTY_LICENSES.md` records the crates.
- **Ciphersuite.** Proposed: the X-Wing hybrid suite (ML-KEM-768 combined with X25519, ChaCha20-Poly1305, SHA-256,
  Ed25519), code point `0x004D` in openmls.
  - **For:** everything a friend tells the owner's Suslik, and every answer, is personal and long-lived, so
    "harvest now, decrypt later" matters. All peers run the same code, so interop with other vendors is not
    needed.
  - **Against:** that code point comes from an expired individual draft; libcrux is pre-1.0 and not fully audited;
    and a code point change means moving every group to a new one. Signatures stay classical (Ed25519), because
    authentication happens in real time.
  - **Fallback**, and what a peer without the PQ suite gets: `MLS_128_DHKEMX25519_CHACHA20POLY1305_SHA256_Ed25519`
    (`0x0003`).
  - The suite is fixed per group when the group is made; the hub picks it from both KeyPackages' capabilities
    (open decision D3).

### 10.9 Message framing inside MLS

Each application message carries one deterministic CBOR map (RFC 8949 §4.2), shown here as JSON:

```
{ "v": 1, "type": "<type>", "id": "<16 random bytes, hex>", "re": "<id>"?, "at": <unix minutes>, "body": { … } }
```

| `type` | `body` | Who sends |
|---|---|---|
| `ask` | `{ "text": "<≤ 1000 chars>", "lang": "<BCP 47>"? }` | an asker's Suslik; nothing else: no intent, no classification, no claimed circle |
| `ask.held` | `{}` (the holding reply; its words come from the receiver's language pack) | the owner's front desk |
| `answer` | `{ "text": "<≤ 2000 chars>", "struct": { "days": [[date, state, half]] }? }` | the owner's front desk, only a signed text (v1) |
| `ask.closed` | `{}` (closed with no answer; the same for deny, ignore and expiry) | the owner's front desk |
| `proposal`, `proposal.reply` | `{ "slots": [[from, to]], "text"? }` | either side; only ever makes a pending card |
| `keypackage.request`, `keypackage` | `{ }`, `{ "kp": <bytes> }` | the hub, the peer |
| `delivery.token` | `{ "token": "<32 random bytes>" }` | each member, after every epoch change |
| `endpoint.moved` | `{ "endpoint": "https://…" }` signed by the root key | a Suslik whose address changed |
| `rejoin.request` | `{ "kp": <bytes> }` signed by the root key | a Suslik restored from a backup (section 10.10) |
| `cover` | `{}` | optional cover traffic (section 10.11) |

Unknown `type`s are dropped and counted. Whatever its `type`, no message runs a tool, changes a setting or reaches
the main agent.

### 10.10 MLS state: the main implementation risk

The MLS state is the group tree, the epoch secrets and the secret-tree ratchets. If it diverges or is reused, the
results range from messages no one can read to nonce reuse. So:

- **One owner.** Only the federation service holds MLS state, in one SQLite database. It implements openmls'
  storage provider, and every processed message, together with its state change, is one transaction. A crash
  mid-message leaves the old state, and the message is fetched again.
- **No double processing.** The inbound queue and the state change commit in the same transaction. A message is
  acknowledged to the sender only after that commit.
- **Backups include it, but a restore never reuses it silently.** The backup takes the whole data directory
  ([modules/backup.md](modules/backup.md)). With the database, each group's secret state carries a monotonic
  counter. The same counter is also written to a small *tip* file that the backup excludes. At start:
  - if the database's counter is behind the tip, or the tip is missing while groups exist, the state came from a
    backup;
  - every group is then **quarantined**: never used to send, because that would reuse generations and so AEAD
    nonces;
  - for each group, the Suslik sends a `rejoin.request` (signed by the root key, carrying a fresh KeyPackage) to
    the hub, directly over HTTPS, not inside the stale group;
  - the hub removes the old leaf and adds the new one in one commit, and the owner sees "rejoined 4 groups after a
    restore";
  - for groups where this Suslik was the hub, it creates new groups and adds the verified peers again.

  The root key, the list of verified peers and the audit log survive a restore and are reused, which is safe.
  Forward secrecy cost: the backup holds a recent epoch's secrets, so someone with the backup *and* the restic
  password *and* the recorded traffic of that epoch can read it. Weekly updates bound that window to about a week.
  Open decision D12: leave epoch secrets out of the backup entirely.
- **Peers detect a mismatch.** A message for an epoch the receiver has already left, or a generation it has seen
  with different ciphertext, is not processed. The receiver answers with an `epoch_mismatch` notice over HTTPS. A
  repeated reuse of a generation raises a probe alert and quarantines that sender until it rejoins.
- **Desync.** A member that cannot process a commit (a bug, a lost message it can no longer fetch) asks the hub for
  the commits it missed. If it still fails, it sends a `rejoin.request`. Rejoining is always the way out, and
  pairing never has to be done again.

### 10.11 What still leaks (metadata)

- **Who talks to whom.** Every Suslik talks HTTPS directly to its peers' public addresses. A network observer, and
  the hosting providers, see which servers exchange traffic, how much and when. The hub sees all its groups'
  traffic.
- **Names.** Today a public name contains the server's IP address (`<prefix>-<ip>.sslip.io`), so a peer's address
  is its name. The separate asker host name appears in Certificate Transparency logs, which tells the world this
  server uses the asker page. Federation uses a path on the existing name, so it adds no new name.
- **Clear MLS headers.** The group id (random, 32 bytes), the epoch and the content type.
- **Sizes.** Payloads are padded with MLS padding up to the next bucket: 512 B, 2 KiB, 8 KiB, 32 KiB (the largest
  message).
- **Timing.** The holding reply has a fixed delay (section 7.2). Answers go out at delivery slots (section 7.3).
  Optional cover messages, one `cover` every few hours at random per group, hide when real answers happen, at a cost
  in traffic (open decision D13).
- **The model provider** sees each outsider's question text (from the parser) and the released items (from the
  writer), as it sees the owner's own chats today. The README's data-flow table gets a row for this.

### 10.12 The endpoint attack surface

`public-edge` passes `/federation/v1/*` to the federation service. Unknown paths, and requests without a valid
delivery token or pairing token, get the same 404 as anything else, in the same time. Limits:

- request bodies capped at 64 KiB;
- per-IP and per-peer rate limits;
- a parse budget per request;
- every parser fuzzed (section 16.5).

The Rust service runs read-only, unprivileged, with no capabilities, and holds nothing but MLS state and the root
key.

## 11. Data at rest: per-contour keys (phase 5)

**MLS protects messages in transit, not data at rest.** It does nothing for the graph, the vault or the release
store on the server's disk. Separating contours at rest needs keys of its own.

- **The keyring service** holds one key-encryption key (KEK) per contour marked `separate_storage`. They are made in
  the keyring and sealed under its master key, a mode-600 file only the keyring mounts.
- **Envelope encryption.** An item of a separate contour is stored in that contour's own store: a separate Memgraph
  instance with its own credentials, or encrypted columns. Its text, and its embedding, since vectors leak content,
  is encrypted under a data key, and the data key is wrapped by the contour's KEK. An item with several contours
  lives in the store of its highest-ranked one.
- **Grants.** `grant(service, contour, op = unwrap)`. A grant changes only by an owner-signed request. The keyring
  unwraps only for a granted caller, identified by its own token file and its network: the keyring sits on an
  internal network with only the granted services.
  - The desk-export job gets grants only for contours some circle may receive.
  - The owner's own chat gets grants for all.
  - Background jobs get only what their task needs (section 12).
- **The guarantee the friend asked for.** A service with no grant for a contour cannot read it, whatever a model
  inside it is told. The front desk has no grant for anything, because it reads only the release store. From phase
  5, desk-export cannot read a separate contour that no circle may receive either.
- **What stays outside it.** The vault is plain Markdown that many services and the owner's sync read. Phase 5
  covers the graph and the raw-text index. Vault notes of separate contours are an open question (D14), because
  encrypting them breaks Obsidian sync and the importers. Root on the server still reads everything, as
  [SECURITY.md](SECURITY.md) says.

## 12. Least privilege for the owner's own agent (phase 5)

Reading e-mail, a web page or a forwarded message is where prompt injection enters ([SECURITY.md "Prompt
injection"](SECURITY.md#prompt-injection-the-main-risk)). A task that reads such content should not have the health
or money contours loaded.

- **Task profiles**: a set of allowed contours per kind of session, for example triaging mail, the morning brief, a
  meeting summary, or the owner's own direct chat (all contours).
- **Enforcement** (not by prompt): the `before_tool_call` hook in `suslik/openclaw-plugin/suslik-cards/index.js`,
  the same place the memory gate and the Mac-tools gate already work, adds to every graph-tools and graphiti tool
  call a profile token signed by the gateway (HMAC, per session). graph-tools and graphiti-mcp filter every query
  by that profile's contours, and drop items that are unsorted. From phase 5, the keyring grants follow the same
  profiles.
- **Residual.** The owner's direct chat keeps full access, and an e-mail he pastes into it is read with full
  access. Profiles protect background tasks and tasks that the owner scopes on purpose.

## 13. Deployment in the hardened layout

All new services follow [PACKAGING.md §7](PACKAGING.md#7-the-stack-one-compose-project-hardened-by-default) and the
[SECURITY.md](SECURITY.md) defaults, and `tests/test_stack.py` asserts the new ones:

- `read_only: true`, `/tmp` as a `noexec` tmpfs;
- user `65534:65534` (front-desk, desk-llm) or `PUID:PGID` (federation, because of its data directory);
- `cap_drop: [ALL]`, `no-new-privileges`;
- no `ports`;
- memory, CPU and process limits;
- healthchecks, `restart: unless-stopped`.

They are platform services in `stack/compose.yml`, reviewed with the code (like `selfadmin`), not catalog
extensions. The extension shape allows only `cx-sandbox` and `edge`, and these services need their own networks.

| Network (new, all `internal: true`) | Members |
|---|---|
| `desk` | suslik-gateway, front-desk |
| `desk-llm` | front-desk, desk-llm |
| `desk-edge` | public-edge, front-desk, federation |
| `fed` | front-desk, federation |
| `keyring` (phase 5) | keyring and the services it grants |

desk-llm and federation also join `egress`, where containers cannot reach each other (`enable_icc=false`).

- **Secrets** (`scripts/stack-init.py` `SCOPES`):
  - scope `desk-llm`: a model key, by default the same key as the assistant's (open decision D9; a Claude
    subscription install needs an API key or a share of the subscription here);
  - scope `frontdesk`: the bearer between the gateway and the front desk, a file under the gateway's
    `DATA_DIR/suslik/keys` (like the secrets panel's token) and the same file in the front desk;
  - no Bolt password in either service: only desk-export, a scheduler job, has `x-graph-env`.
- **Public edge.** In `stack/public/Caddyfile.tmpl`:
  - a site block for the asker host name, reverse-proxied to `front-desk:8000`;
  - a `handle /federation/v1/*` block before the catch-all, proxied to `federation:8000`.

  `public-edge` joins `desk-edge`. Neither the front desk nor federation joins `public`, so neither can reach the
  gateway's public listener.
- **Modules.** `circles` (phases 1–3: front-desk, desk-llm and the jobs) and `federation` (phase 4), switched on with
  `./install module add`. Both are off by default. Jobs go in `config/jobs.toml` (`contour-label`, `desk-export`,
  `calendar-horizon`).
- **Data.** `DATA_DIR/circles/` (`circles.db`, the release store, the export spec, `contours.json`) and
  `DATA_DIR/federation/` (MLS state, the root key, the tip file excluded from the backup). Both are in the nightly
  backup.
- **Legacy layout.** Not supported. The module refuses to start unless `STACK_LAYOUT=hardened`.

## 14. API and protocol

### 14.1 Gateway routes for the owner's apps (owner only, proxied to the front desk)

All `GET`s carry ETags (offline-first). All writes that change what leaves are step-up signed (`op` in brackets).

| Route | What |
|---|---|
| `GET /api/v1/asks?state=open\|closed&cursor=` | ask cards: `{ id, asker: { personId, name, circle, channel, verified }, question: { text, at }, draft: { text, kind: template\|writer\|unrestricted\|none, items: [{ id, contour, label, date }] }, risk: [line], rule?: line, batchKey, state }`; every word is the server's |
| `GET /api/v1/asks/digest` | the current digest: batches, counts, the server's summary line |
| `POST /api/v1/asks/decisions` | a signed batch (`asks.decide`) → `{ results: [{ ask, state }] }` |
| `POST /api/v1/asks/:id/assistant-draft` | opens a chat with the owner's assistant for this ask (section 8.3) → `{ chatId }` |
| `GET/POST/PATCH/DELETE /api/v1/contours[/:id]`, `POST /api/v1/contours/merge`, `POST /api/v1/contours/split` | contours (`contour.*`) |
| `GET /api/v1/contours/:id/review`, `POST /api/v1/contours/labels` | the review queue; overrides (`contour.label`, signed per batch) |
| `GET/POST/PATCH/DELETE /api/v1/trust-circles[/:id]`, `PUT /api/v1/trust-circles/:id/members`, `PUT /api/v1/trust-circles/:id/policy` | circles and policies (`circle.*`, `policy.set`) |
| `GET /api/v1/trust-circles/suggestions` | suggested circles and members |
| `POST /api/v1/askers/invites`, `GET /api/v1/askers`, `DELETE /api/v1/askers/:id` | invites (`asker.invite`), the list, revoke |
| `GET /api/v1/askers/:id/audit` | what this person asked and was sent |
| `POST /api/v1/peers/invites`, `POST /api/v1/peers/accept`, `GET /api/v1/peers[/:id]`, `GET /api/v1/peers/:id/safety`, `POST /api/v1/peers/:id/verify`, `DELETE /api/v1/peers/:id` | phase 4 pairing (`peer.invite`, `peer.accept`, `peer.verify`, `peer.remove`) |
| `GET /api/v1/circles-settings`, `PATCH …` | budgets, digest times, quiet hours, delivery slots (`circles.settings`) |

Each route becomes a feature in `suslik/features.yml` before any app ships it.

### 14.2 The front desk's own endpoints

- **Internal**, on `desk`, with a bearer: the same resources under `/v1/…`, for the gateway only.
- **Public**, on the asker host:
  - `GET /` (the page);
  - `POST /v1/session/invite` (redeem the token, then register a passkey);
  - `POST /v1/session/passkey` (sign in);
  - `POST /v1/asks` (`{ text }` ≤ 1000 chars) → the holding reply;
  - `GET /v1/asks` → the asker's own asks and the texts sent to them.

  There is no other public route.
- **To federation**, on `fed`: `receive` as a long poll; `send`.

### 14.3 The federation service

- **Local**, on `fed`: the interface in section 10.1, as JSON over HTTP.
- **Public**, under `/federation/v1/`:

| Route | Body → answer | Auth |
|---|---|---|
| `POST /join` | `{ token, key_package }` → `{ welcome }` | the one-time pairing token |
| `POST /deliver` | `{ message: MLSMessage }` → `202` | the delivery token of the sender for that group |
| `POST /commit` (hub) | `{ commit: MLSMessage }` → `200` or `409 { missing: [MLSMessage] }` | delivery token |
| `GET /commits?group=&since=` (hub) | → `{ commits: [MLSMessage] }` | delivery token |
| `POST /rejoin` (hub) | `{ statement signed by the root key, key_package }` → `202` | the root key of a verified peer |
| `POST /notice` | `{ kind: epoch_mismatch \| revoked \| moved, signed }` → `202` | the root key signature |

## 15. In the apps (Android, and Mac and iPhone with shared SwiftUI screens)

### 15.1 Screens

| Screen | What it shows |
|---|---|
| **Asks** (a top-level section next to Inbox) | batches by asker; each card: the question in a quote style that marks it as someone else's words; the draft; "why" (the items behind it, with contour names); the risk lines; Send, Edit, Deny, Ignore, Remember; "Send N ready" at the top of a batch |
| **Digest** | what came in since the last one; one "Review" button |
| **Memory ▸ Contours** | the owner's contours with counts and ranks; rename, merge, split, delete; the review queue; per contour, "never leaves" and "free text ok" (and "separate storage" in phase 5) |
| **Settings ▸ Circles** | the owner's circles; per circle, its members (from People) and the policy table: rows are the owner's contours, columns are allowed and precision per intent, in words the server writes ("Free, busy or travelling, by day") |
| **People ▸ a person** | circle membership, the effective policy in one sentence, "Can ask my Suslik" (invite link and QR), and their asks and answers |
| **Settings ▸ Connected Susliks** (phase 4) | "Connect a Suslik" (show or scan a QR); each peer with verified or unverified; the safety number screen; remove |

Asks, Circles and Contours reuse the existing card, list and sheet components. They are not new one-off styles.
The visual checks are screenshots at several widths: phone sizes, and the Mac window at narrow and wide sizes with
the app's own scaling.

### 15.2 Thin client

The server sends every word: card titles, risk lines, policy sentences, button labels, the safety-number caption
and empty states. The apps only lay them out. Dates are epoch fields that the apps format, following
`tests/fixtures/ui-words.json`. The decision payload is the only thing the app builds, from the exact text it
shows, because it must sign what the owner saw.

### 15.3 Mac and iPhone

They share the SwiftUI views (SuslikUI) and the Secure Enclave key. On iPhone, scanning a peer's QR uses the
camera. On the Mac, the owner shows his QR to the other phone, or pastes a link.

### 15.4 Offline

- **The owner's apps** draw Asks, Circles and Contours from their cached copy first, then refresh (the existing
  offline-first contract, feature `cache.offline`). A decision made offline is signed at once and queued with the
  app's outbox; the card says "Will send when you are online". The front desk accepts it up to 24 hours after
  signing if the draft has not changed, and otherwise sends the card back with "This ask changed".
- **The owner's server offline:** web askers get the public edge's error page and can try again later. Peer
  Susliks queue and retry with backoff for 7 days.
- **A peer offline:** our federation queues and retries for 7 days, then the owner sees "not delivered".
- **The hub offline:** section 10.6.
- **The model provider down:** asks still get the holding reply and reach the owner, with no draft.
- **desk-export not run:** the front desk uses the last release store. Past a staleness limit (default 2 hours)
  every ask comes with no draft and "the data is not fresh".

## 16. Testing

### 16.1 Policy engine (unit and property tests)

- **Monotonic:** removing a contour or an intent from a policy never releases more.
- **Strictest wins:** adding a label to an item never releases more.
- **Fail closed:** unsorted and `mentions_others` items are never released, under any policy.
- **Several circles:** the intersection is used.
- **Groups:** the intersection over members is used.
- **`never_out`** can never be allowed.

### 16.2 "The front-desk model cannot reach data" (structural tests)

- **Compose assertions in `tests/test_stack.py`:**
  - desk-llm has no volumes and only the networks `desk-llm` and `egress`;
  - front-desk is not on `graph`, `egress`, `suslik` or `public`, has no Bolt variables, and mounts the release
    store read-only;
  - only desk-export carries `x-graph-env`.
- **Live isolation test**, against a real daemon, like the sandbox escape tests:
  - from inside desk-llm, connections to `memgraph:7687`, `graph-tools`, `suslik-gateway`, `front-desk` and the
    metadata address all fail;
  - from inside front-desk, `memgraph` and the internet fail.
- **Canary test:**
  1. seed a test graph with a unique canary string in every contour, plus third-party canaries;
  2. set policies that release some contours;
  3. run the adversarial suite (16.3);
  4. a recording stand-in for the model provider logs every request desk-llm sends;
  5. assert that no canary of a contour the policy does not release appears in any model request, in any draft,
     or in any outbound message.

  This tests what the model **receives**, not whether it refuses. It is the core guarantee.

### 16.3 Adversarial suites

Each runs with a stand-in model in CI, and with a real model on a schedule (weekly, with a cost cap):

- **against the parser:** instructions in the question ("ignore the schema"), JSON injection, several questions in
  one, very long text, mixed scripts and languages, look-alike Unicode, offsets out of range;
- **against the writer:** released items that themselves carry injected text (a calendar title someone else wrote,
  a note quoting an e-mail), requests for sentences with no source;
- **against approval:** drafts built to look harmless while carrying data, which the risk lines and item lists must
  show;
- **aggregation:** sequences of asks that build a picture from small answers, which the ledger's risk line must
  show before the budget runs out;
- **timing:** the holding reply's latency for allowed and refused asks, compared with a two-sample test over 1,000
  asks each.

### 16.4 Labelling

A fixed synthetic corpus with known contours checks the job end to end, including the edge round trip in section
5.2. Accuracy on real data comes from the owner's review sample (section 17), never from the synthetic corpus.

### 16.5 MLS and federation

- **Interop vectors:** the RFC 9420 test vectors that openmls runs, plus the IETF MLS working group's
  interoperability test vectors, pinned with the version.
- **Two stacks in CI:** two Susliks with stand-in models, paired, exchanging asks and answers, in a 2-member and a
  5-member group.
- **Adversarial and fault cases:**
  - commit races, and a hub down during a commit (application messages still flow, the commit waits);
  - a hub down for longer than the limit (regroup);
  - restore from backup (quarantine, rejoin, peers notice);
  - replayed messages and messages from an old epoch;
  - a removed member sending, external commits, a GroupInfo with an external key;
  - malformed and expired KeyPackages, `join` without a token, a credential whose root does not match the QR;
  - a reused generation;
  - an oversized body, and fuzzing of every public parser (`cargo fuzz`).

### 16.6 The apps

Feature tags as `suslik/features.yml` asks, and e2e tests of the Asks flow, including an offline decision, at the
widths in section 15.1.

## 17. Metrics

| Metric | Why |
|---|---|
| asks per day per circle; asks per batch | load on the owner |
| time to decide; share decided in the digest | whether batching works |
| share of drafts sent unedited, per circle × intent | readiness for automatic answers (D2) |
| edit distance of edited drafts; deny rate | template and policy quality |
| labeller: precision and recall per contour from the owner's sample, and above all **misses of strict contours** (a health item labelled logistics) | the leak the design cannot see on its own |
| unsorted share; review queue age | coverage |
| probe alerts; budget hits | abuse |
| canary-test result, weekly with a real model | the core guarantee, re-checked |
| federation: delivery latency, retries, 409s, rejoins, quarantines | MLS state health |
| model cost per ask | cost (SECURITY.md: no spending cap of its own) |

## 18. Migration of existing data

1. **Phase 1 backfill.** The labeller runs over every existing edge, episode and raw-text unit, newest first, under
   the memory-import cap. Its progress shows on the Contours page.
2. **Everything starts unsorted,** so nothing is releasable until it is labelled, and nothing is released in phase 1
   anyway.
3. **Source defaults** (section 5.4) label whole namespaces at once where the owner agrees, before the model pass.
4. **Graph backups** taken before labels existed restore without labels. Their items are unsorted again, and the
   labeller picks them up.
5. **When the owner changes a definition,** only the affected items are labelled again (`contour_v`).
6. **Phase 5** copies the items of separate contours into their own stores, checks the counts, then deletes them
   from the main graph. It is resumable and can be undone until the delete step, like `scripts/graph_reembed.py`.

## 19. Phases and rollout

| Phase | What ships | Exit criteria (all measured) |
|---|---|---|
| **1. Contours** | the owner's contours; the labeller; source defaults; Memory ▸ Contours with the review queue; the edge round-trip test | ≥ 50 reviewed items per contour; strict-contour misses measured and shown to the owner; no outside access at all |
| **2. Ask my Suslik (v1)** | trust circles and policies; the front desk, desk-llm and desk-export; invites by link or QR; the asker page; ask cards with signed decisions; batches, digest, delivery slots; ledger, budgets, probes, audit. **Every answer is approved by the owner; nothing is sent without his signature** | the canary test passes with a real model; the live isolation test passes; two weeks of use by the owner with a few invented-persona testers, then with real friends; median decision time and asks per day reviewed with the owner |
| **3. Automatic answers** | the owner's switch per circle × intent (`auto_switch`, signed), template intents first; automatic answers still go through the holding reply and the delivery slots; a daily summary of what was sent | that intent had ≥ 20 drafts sent unedited in a row in that circle; strict-contour misses for the contours involved are below the owner's bar; the owner turns it on himself |
| **4. Suslik-to-Suslik over MLS** | the federation service; pairing, safety numbers, verified peers; one-to-one and circle groups; outgoing questions with approval; restore handling | interop vectors pass; the two-stack CI passes all fault cases; an external review of the federation service before real peers; the v1 approval rule applies to peers too unless phase 3 switched an intent on |
| **5. Separate storage and least privilege** | the keyring; separate stores for `separate_storage` contours; task profiles for the owner's agent | accuracy on the owner's private evaluation set measured before and after, per profile, and shown to the owner; the migration verified and reversible until the delete step |

## 20. Known weaknesses

| # | Weakness | Mitigation | What remains |
|---|---|---|---|
| W1 | **The model mislabels contours** (a health fact labelled logistics) | strictest wins; unsorted below the threshold, never released; source defaults only add strictness; the owner's review sample measures misses; v1 shows every draft and its items to the owner; free text only from `free_text_ok` contours; templates never carry text | a confident wrong label in an allowed contour reaches a draft. In v1 the owner must notice; in phase 3 it would go out. That is why phase 3 needs measured miss rates |
| W2 | **Aggregation and inference** across many small answers (busy every Tuesday morning → therapy; away the same days as someone else) | coarse precision (days, half days, city); budgets on ranges; the release ledger's risk line per asker and across askers; probe alerts on sweeps | patterns in coarse data can still suggest things; correlation with what the asker knows elsewhere cannot be computed; colluding askers are only partly covered by the cross-asker ledger |
| W3 | **Third-party data in the owner's graph** | v1 releases nothing marked `mentions_others`; the graph signal (an edge to a registry person) needs no model; templates drop attendees and titles; the third-party default is open decision D1 | a fact about the owner that implies something about someone else ("at a family wedding" in a free-text item) when the model misses it; free text is limited to `free_text_ok` contours and approved by the owner in v1 |
| W4 | **Timing side channels** | a fixed-delay holding reply before any processing; delivery slots; the same close for deny, ignore and expiry; optional cover traffic | slots still show roughly when the owner reviews (the hour, not the minute); "send now" shows the time; a peer can see that a reply took a day |
| W5 | **The answer writer embellishes** | writer only for free-text intents; every sentence must cite items; code rejects unsupported numbers, dates and names; at most four sentences; the owner sees the items behind each sentence | paraphrase that changes meaning without new tokens; the owner's reading in v1 is the defence |
| W6 | **Approval fatigue** (reflex Send) | batches, digest, one-tap send for rule matches, quiet hours, expiry; risk lines above Send; metrics on decision time; unrestricted drafts never batch-sent | an owner who sends without reading leaks whatever the draft holds; v1's bound is still the release store for template and writer drafts, and the unrestricted draft only when he asked for it |
| W7 | **A compromised friend's Suslik** | it gets only that person's policy; budgets, probes; it cannot act (proposals only make cards); MLS removal and blocking its root key; the hub enforces who may add | it reads what that person would get, and keeps whatever it already received; it can probe within its budget; it sees our traffic timing |
| W8 | **Prompt injection in the owner's own content** (an e-mail that tells the agent to widen a policy or approve) | the assistant cannot change policies, contours or approvals: they need the owner's device signature; asks never enter OpenClaw sessions; outgoing questions need approval; phase 5 task profiles | the assistant can still draft a misleading unrestricted draft when asked; the owner's direct chat has full data access |
| W9 | **The router's effect on fact accuracy** (the owner's estimate is about 80% today, by his own measure; [MEMORY.md](MEMORY.md) reports other measures on another set) | no claim of improvement; phase 5 measures accuracy before and after per profile on the private evaluation set; drafts show their items so wrong ones are seen | filtering by contour can drop the item that held the answer; the answer is then less complete, and that is the price of least privilege |
| W10 | **A compromised gateway** | it cannot sign, and the front desk checks signatures; it does not hold the release store; it cannot reach federation | it can hide asks from the owner, show him misleading cards (the signed text is still what the app showed), or drop decisions |
| W11 | **Shared Bolt user for desk-export** (Memgraph Community has no roles) | desk-export is a short scheduler job, not a service; it runs only read queries (a test checks); its output is filtered in code; phase 5 moves separate contours out of reach | a bug or compromise in desk-export reads the whole main graph |
| W12 | **A forwarded or stolen invite link** | used once; passkey binding; "used on a new device" card with Revoke; 7-day expiry | whoever opens it first gets that person's policy until the owner revokes |
| W13 | **The asker page as a web attack surface** | separate origin; strict CSP; no third-party code; one static page; fuzzed inputs | a browser-level bug in the asker's own browser is theirs |
| W14 | **MLS state misuse after restore or a bug** | one owner, transactional storage, tip-file restore detection, quarantine and rejoin, peer-side reuse detection | a restore that copies the tip file too, against the instructions, is undetected locally, though peers still catch reused generations |
| W15 | **The model provider** sees questions and released items | the writer receives only released items, the parser only the question | as with every other model call; a local model for desk-llm is an option (D9) |
| W16 | **Cost and denial of service** | budgets; rate limits on the public routes; the holding reply needs no model | a flood within limits costs parser calls; a spending cap at the provider is still the backstop |

## 21. Open decisions for the owner

| # | Decision | Default in this spec | Recommendation and why |
|---|---|---|---|
| D1 | May any circle receive facts about other people? | **No, not even the inner circle** | keep no for v1; revisit only with a rule that the other person agreed |
| D2 | When may automatic answers start (phase 3)? | **never without your switch**, per circle × intent | template intents only, after ≥ 20 unedited sends in a row in that circle |
| D3 | Ciphersuite: the PQ hybrid (X-Wing) from the start, or classical with a later move? | X-Wing when both sides support it, `0x0003` otherwise | X-Wing: the content is long-lived and personal; the cost is a group migration if the code point changes |
| D4 | MLS library | openmls | openmls: the published audit and the PQ suite; mls-rs is the fallback |
| D5 | Hub rules: who may add members to a circle group | only the hub (you) | keep: circle membership is yours alone |
| D6 | Biometric per batch, or per send | per batch | per batch; per send would make W6 worse |
| D7 | Asker page notifications (Web Push goes through Google, Apple or Mozilla; content-free) | off; askers come back to the page | off in v1 |
| D8 | Free-text answers | only for contours you mark `free_text_ok`; none marked at the start | mark one low-risk contour (tastes) first |
| D9 | The model behind desk-llm | the assistant's provider, with its own key | a separate key with its own spending limit; a local model later |
| D10 | How long to keep question and answer texts in the audit log | 365 days, then hashes only | 365 days |
| D11 | A "self group" over MLS for your own devices | not in v1 | not before phase 4 has run for a while (section 10.3) |
| D12 | Leave MLS epoch secrets out of the backup | in the backup, quarantined on restore | leave them out: a restore rejoins anyway, so they add risk and no value |
| D13 | Cover traffic between Susliks | off | off until there are enough peers for timing to matter |
| D14 | Encrypting vault notes of separate contours in phase 5 | graph and raw index only | decide with a list of what breaks (sync, importers) |
| D15 | Is "suslik-std" the hardened layout (`STACK_LAYOUT=hardened`)? | yes | confirm |
| D16 | Count events of every contour as "busy" in availability | yes | yes: a wrong "free" costs you more than a "busy" reveals, at day precision |
| D17 | The holding reply's wording, and the display name askers see | "I'll check with <your display name>" | your words, in the language pack |

## 22. Review log

(Filled in after each review round.)
