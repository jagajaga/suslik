# Circles: contours, trust circles, the front desk and Suslik-to-Suslik

**Status: design, not built.** This is written for the owner's review. Nothing described here exists in the code
yet, unless a sentence says "today". Paths in backticks are files of this repository that exist now. New code is
named *new*, in plain text. Every person, place and company in the examples is invented.

## 0. Summary

People outside should be able to ask the owner's Suslik a question and get an answer that fits how much the owner
trusts them, without the owner being reachable at that moment. For example, Dana asks "what is Alex doing in
January?".

A friend's objection shapes the whole design: "any AI with access to data can sooner or later be talked into giving
it away". So nothing here relies on a model refusing. The rule is:

**Every model that reads an outsider's words holds no more of the owner's data than that outsider may receive, or
it has no way to send anything anywhere except as text the owner signs.**

Deterministic code, separate containers and signatures checked outside the gateway enforce this. Prompts do not.

| Part | What it is |
|---|---|
| **Contours** | the owner's own sensitivity labels on his data. Each owner makes his own: Suslik proposes a starter set from his own data, and he edits, merges, splits or deletes. Every fact gets one or more labels, and the strictest wins |
| **Trust circles** | groups of people the owner sets. Each has a policy: which contours, which kinds of question, and how precise an answer may be |
| **Front desk** | the only thing outsiders talk to. It is split into a public **desk gate**, which holds no data, and an internal **desk core**, which holds the policy and reads only a pre-filtered *release store*. One model with no data access turns the question into closed intents. Another model sees only the facts that may be released |
| **Approval (v1)** | in v1, **every** answer is a draft the owner approves (Send, Edit, Deny) with a signature from his device, before anything leaves. Learned rules only pre-fill drafts. Answering without approval is a later phase, switched on by the owner per circle and kind of question |
| **Suslik-to-Suslik** | **MLS (RFC 9420)** between servers. A one-to-one link is a 2-member group, and a circle can be a larger group. Each group's *hub* is the Suslik that created it, following the IETF MIMI drafts |
| **Phases** | (1) contours and a review page; (2) "Ask my Suslik" by link or QR, every answer approved; (3) automatic answers, by the owner's switch; (4) Suslik-to-Suslik over MLS; (5) per-contour keys and separate storage, and least privilege for the owner's own agent |

## 1. Goals, non-goals, rules

**Goals:**

- An outsider can ask and get an answer that fits his circle. In v1 the owner approves every answer.
- What leaves the server is bounded by code, keys and mounts the owner can check, not by how well a model behaves.
- Contours are personal. No code assumes a list of contours, their names, their number or their order.
- Suslik-to-Suslik needs no central server and survives either side being offline.

**Non-goals:**

- Answers about other people. v1 releases facts **about the owner only**, to every circle, the inner one included
  (open decision D1).
- Hiding anything from the server's root. [SECURITY.md](SECURITY.md) already says root has everything, and that
  stays true.
- Making extracted facts more accurate. Section 20 (W9) says how to measure this design's effect on accuracy. No
  improvement is claimed.

**Rules carried over:**

- **No vocabularies** ([NO_VOCABULARIES.md](NO_VOCABULARIES.md)). Code never matches contour names or question
  words, and no list of contour names ships anywhere, not in code and not in settings.
  - Contours are owner data and are referred to by id.
  - The starter set is proposed by the model from the owner's own data. The prompt explains what a contour is, and
    prompts are allowed.
  - The labeller gets only the owner's own names and descriptions. Today `suslik/src/memory-gate.js` gives a model
    category names alone; giving it descriptions as well is new here.
  - Intent ids are protocol identifiers.
- **Thin clients.** The server writes every word the apps show. Dates go out as epoch fields next to placeholders in
  the text, never formatted into a sentence (`tests/test_ui_words.py`, `suslik/test/ui-words.test.js`). The one
  exception is the draft, whose text is literal because it is what the owner signs. The apps stay offline-first:
  they show the cached copy first, then refresh.
- **Every app has every feature** (`suslik/features.yml`). A gap needs a deferred issue.

## 2. Terms

| Term | Meaning |
|---|---|
| owner | the person whose Suslik it is |
| asker | someone outside who asks: a person with a link the owner sent, or another Suslik. Bound to a *person* the front desk keeps (section 6.1) |
| contour | one of the owner's sensitivity labels: an id plus his own name, description and flags |
| item | something that can carry contours: a graph fact (`RELATES_TO` edge), an episode (`Episodic`), a raw-text unit, a calendar event |
| trust circle | an owner-set group of people with one policy. In code `trust_circle`, never `circle` |
| policy | per circle: allowed contours, allowed intents, and a precision level per intent |
| intent | a value of the closed schema the parser outputs (section 6.3) |
| release store | the only data the desk core reads: items already filtered to released contours, about the owner, coarsened (section 7.4) |
| approver key | a device key the front desk itself has enrolled, which signs decisions (section 8.2) |
| hub | the Suslik that created an MLS group; it orders commits and relays messages |

**Naming clashes:**

- **"circles" already exists.** graph-tools has groups of people found by Louvain clustering: `circles` in
  `graph-tools/engine.py`, the `circles` MCP tool in `graph-tools/server.py`, and their names in the gateway's
  `suslik/src/circle-names.js`. These are *detected social circles*. They may serve as suggestions for trust
  circles, and are never the same object.
- **"front door" already exists.** [modules/suslik.md](modules/suslik.md) uses it for an outside auth gateway. It is
  unrelated to the front desk.

## 3. What exists today

| Today | Where | Used here |
|---|---|---|
| One owner account (`users.role='owner'`, id 1) and throwaway test accounts. No guest principal | `suslik/src/auth.js`, `suslik/src/server.js` | askers are a new principal, kept out of the gateway's `users` and `devices` |
| Pairing by one-time code and QR (`/pair`, `suslik://pair`) | `suslik/src/pairing.js` | the invite link and QR patterns |
| Step-up signed requests. A P-256 key the OS releases only after a biometric or passcode check, enrolled with the owner's authenticator code. The signature covers every byte; nonces are kept in memory and are good for 5 minutes. **In the hardened stack the gateway itself holds the device list and the TOTP secret** (`LocalPanel`, `suslik/src/connect.js`, `suslik/src/main.js`) | `suslik/src/secrets.js`, [API.md "Step-up"](../suslik/docs/API.md#step-up-one-device-key-a-fresh-confirmation-for-every-change) | the same key type and OS prompt, but **the front desk keeps its own list of approver keys**. A hijacked gateway can enrol its own key in the gateway's list, so that list cannot authorise anything leaving (section 8.2) |
| Cards. An answer flows back into the chat's OpenClaw session as a prompt | `suslik/src/cards.js` (`answerPrompt`), `suslik/openclaw-plugin/suslik-cards/index.js` | **not** used for asks: an outsider's words must not reach the main agent as an owner turn (section 8.1) |
| Payments. The owner approves through a `confirm` card; selfadmin reads the gateway's SQLite read-only to check the tap | `selfadmin/payments.py` | precedent for "the executor checks the approval itself". The front desk goes further and checks a signature from a key the gateway cannot enrol |
| Inbox and content-free push (FCM, APNs). Inbox items come only from the bot listener; targets are checked by `TARGET` | `suslik/src/inbox.js`, `suslik/src/push.js` | a new gateway-internal way to create an `asks` item, and a new `suslik://asks` target (section 8.1) |
| The Telegram mirror copies every owner chat; there is one switch for all of it | `suslik/src/telegram-mirror.js` | a per-chat "never mirror" flag for the chats in section 8.3 |
| Memory gate: a model judges whether a save is sensitive, and fails closed | `suslik/src/memory-gate.js` | the pattern the labeller follows |
| `before_tool_call` hooks that block tools per session (the memory gate, Mac tools for owner chats only) | `suslik/openclaw-plugin/suslik-cards/index.js` | the tool allowlist for restricted sessions (sections 8.3, 12) |
| Memgraph Community: no roles, no label-based access, one database, **one Bolt user for every graph service** (`x-graph-env`) | [MEMGRAPH.md](MEMGRAPH.md), `graphiti/memgraph/graphiti_memgraph/driver.py`, `stack/compose.yml` | the front desk gets no Bolt user. A run-on-demand job with it writes the release store |
| Graphiti saves episodes with a literal property map, so extra `Episodic` properties are lost. Edges already carry our own properties (`past_by`, `date_ok`, `consolidated_into`) | `graph-tools/past_plans.py`, `graphiti-feeder/consolidate.py` | labels live in a side store, not on graph objects (section 5.2) |
| Raw-text units are numbered rows that are deleted and re-inserted when a file changes, in a volume that is not backed up | `graph-tools/rawindex.py`, `stack/compose.yml` | labels are keyed by content, not by row id |
| Namespaces (`group_id`) per source: `tg_…`, `wa_…`, `gmail_…`, `notes_…`, `meetings`, `location`, `cx_…`, `main` | `scripts/sources.py`, the feeders | per-source floors (section 5.4) |
| The owner's `canonical_id='owner'`; `person_id` from the people registry | `graph-tools/identity.py`, `graph-tools/link_people.py` | the "about the owner only" filter |
| The people registry merges people on its own (a shared identifier) and is written by the assistant's skill | `openclaw/skills/people-registry/people_registry.py` | the front desk keeps its **own** asker-to-person binding (section 6.1) |
| Calendar: an hourly export of every calendar of every account (shared and subscribed included), plus `data/calendar-upcoming.jsonl` (`--upcoming-days`, default 7, a fixed output path) | `scripts/calendar-export.py` | a new output flag for a longer horizon, and only calendars the owner marks as his own (section 7.4) |
| The embedder sits only on `graph` | `stack/compose.yml` | the desk core has no embedder. It retrieves by BM25 over the small release store |
| The hardened layout: split internal networks, per-service secrets, `cap_drop`, `no-new-privileges`. Every network has its own subnet inside `STACK_NET`, and only `.224/27` is free | [PACKAGING.md §7](PACKAGING.md#7-the-stack-one-compose-project-hardened-by-default), `scripts/stack-init.py`, `tests/test_stack.py` | four new /29 networks (section 13) |
| The public entry: `public-edge`, rendered from `stack/public/Caddyfile.tmpl` by `public_caddyfile`. It is rendered with no module set today, and emits one site | `scripts/stack-init.py` | needs the module set, plus a second site for the asker host (section 13) |
| Backups follow each platform description's `backup` block (`stores`, `exclude`, `consistency`) | `connectors/platform/*/connector.json`, `scripts/backup.py`, [modules/backup.md](modules/backup.md) | new descriptions for `circles` and `federation`, with the MLS tip file excluded |
| Owner modules can hide MCP tools from the assistant (`hideTools`) | [modules/owner-modules.md](modules/owner-modules.md) | precedent for limiting tools per task |

**"suslik-std".** The brief asks for the hardened "suslik-std" layout. That name appears nowhere in the repository.
This spec takes it to mean the hardened layout (`STACK_LAYOUT=hardened`, the only one `./install` makes). Open
decision D15 asks the owner to confirm.

**Trusted writers of `DATA_DIR`.** The scheduler, `suslik-connect` and `selfadmin` mount `DATA_DIR` read-write
(`stack/compose.yml`, [SECURITY.md "The scheduler"](SECURITY.md#the-scheduler)). They can rewrite any file this
design keeps there, so they are inside its trust boundary. The assistant does not mount `DATA_DIR`.

## 4. Architecture

```mermaid
flowchart LR
  web["asker's browser"] -->|HTTPS, asker host| pe["public-edge"]
  peer["friend's Suslik"] -->|HTTPS /federation/v1| pe
  pe --> gate["desk-gate<br/>(sessions, queue; no data)"]
  pe --> fed["federation<br/>(MLS, Rust)"]
  gate --> core["desk-core<br/>(policy, cards, audit)"]
  fed <--> core
  core <--> llm["desk-llm<br/>(no data, no mounts)"]
  llm --> mp["model provider"]
  core --- rs[("release store<br/>read-only")]
  ex["desk-export<br/>(run on demand)"] -->|writes| rs
  ex --> mg[("Memgraph")]
  lab["contour-label<br/>(run on demand)"] --> mg
  sg["suslik-gateway"] <-->|cards, signed decisions| core
  apps["owner's apps"] --> sg
```

| Component | Code (new) | How it runs | Networks | Holds and mounts |
|---|---|---|---|---|
| **contour-label** | a feeder-style job beside `graphiti-feeder/` | run-on-demand compose service, profile `feeder`, started by the scheduler | `graph`, `egress` | Bolt (`x-graph-env`), the extraction model key; writes `labels.db` |
| **desk-export** | `frontdesk/` (Python), export entry point | run-on-demand compose service, profile `jobs` | `graph` | Bolt, used for read queries only; mounts the vault and the calendar sidecar read-only, the signed-change log and approver keys read-only, the release store read-write |
| **desk-gate** | `frontdesk/`, gate entry point | service, module `circles` | `desk-public`, `desk-core` | the asker sessions and passkeys, and a queue. **No release store, no `circles.db`** |
| **desk-core** | `frontdesk/`, core entry point | service, module `circles` | `desk`, `desk-core`, `desk-llm` | `circles.db` (policies, people bindings, asks, ledger, audit), the release store read-only, its own approver keys and card-signing key |
| **desk-llm** | `frontdesk/`, model entry point | service, module `circles` | `desk-llm`, `egress` | a model API key, its own scope. **No mounts, no database** |
| **federation** | `federation/` (Rust, openmls) | service, module `federation` (phase 4) | `desk-public`, `desk-core`, `egress` | MLS state; the root key, held by a signer process in the same container; the approver key list read-only |
| **keyring** (phase 5) | `keyring/` | service | its own network (section 13) | per-contour key-encryption keys (section 11) |

The gateway gains owner routes that proxy to desk-core, the way `suslik/src/meetings-proxy.js` proxies the meetings
server: owner only, behind `requireDevice`.

The assistant cannot reach them. It holds the bot-listener secret, not a device token, and has no route to `desk`.
A test pins this (section 16.2).

The gateway holds no release store, sees no MLS state and **cannot approve**. Approvals are signed by keys only the
front desk enrolled, and the front desk checks them.

## 5. Contours (personal to each owner)

### 5.1 Data model

Definitions live in desk-core's `circles.db`. Every change to them is an owner-signed record in the **signed-change
log** (section 8.2), which other components replay and verify themselves.

```
contour(
  id TEXT PRIMARY KEY,            -- "ct_" + 8 random base32 chars; never shown, never derived from a name
  name TEXT, description TEXT,    -- the owner's words, in his languages
  rank INTEGER,                   -- his order of strictness, higher = stricter
  never_out INTEGER,              -- 1 = no policy can allow it, and it never shapes availability (section 7.4)
  free_text_ok INTEGER,           -- 1 = the writer model may phrase answers from it (section 7.5)
  separate_storage INTEGER,       -- phase 5
  version INTEGER,                -- goes up when the description changes, not the name
  created_at, updated_at, deleted_at)
```

Two pseudo-contours are known to code by role, not by name. **No policy can release either.**

- **unsorted**: any of these:
  - an item with no label row;
  - an **empty** label set;
  - a label below the confidence threshold;
  - a label from an older definition version;
  - a label whose content hash no longer matches the item;
  - an item that carried a contour since deleted.
- **mentions-others**: the item is about, or names, someone other than the owner.

"Not sensitive" is not a state. The owner gives such items one of his own contours, for example one he calls
"anyone may know", and a policy allows it like any other.

### 5.2 Where labels live

All labels live in one side store, `labels.db`, written only by the contour-label job. They are keyed by what the
item says, not by where it is stored. Memgraph rewrites episodes, the raw index renumbers its rows, and a label
must not survive a change of text.

```
label(kind TEXT,                  -- edge | episode | unit | event
      key TEXT,                   -- edge or episode uuid; "path#unit" for a raw-text unit; the calendar event id
      sha256 TEXT,                -- of the text the label was made from
      contours TEXT,              -- JSON list of contour ids
      by TEXT,                    -- floor | model | owner
      conf REAL, contour_v INTEGER, mentions_others INTEGER, source_group TEXT, labelled_at)
```

- **Effective contours** of an edge = its own labels ∪ the labels of every episode in its `episodes` list ∪ the floor
  of each episode's `group_id` (section 5.4). The strictest wins: an item is releasable only if every effective
  contour is allowed, and its rank is the highest among them.
- **Owner overrides** come from the signed-change log. They replace model labels for that item and hash, and do not
  sit beside them. They still cannot go below the source floor unless the owner also changes the floor.
- A **Memgraph mirror** of labels on edges (`contours` property) is optional. It serves phase 5's filtering of the
  owner's own agent and is never authoritative. Edges already keep our own properties (`past_by`, `date_ok`), so
  the mirror can live there. Phase 1 starts with a round-trip test that a feeder pass keeps it.
- Overrides do not go through graph-tools, whose routes have no auth and share the `suslik` network with the
  assistant.

### 5.3 Labelling at ingest

The contour-label job runs after the feeders. It picks items with no label, a changed hash, or an old `contour_v`.

- **One source per batch.** A batch holds items of one episode, or of one namespace and day, never a mix. Text
  planted in one source cannot then relabel items from another.
- **Labels can only add strictness.** The model's labels are joined to the source floor (section 5.4) and never
  replace it. An item in a namespace whose text others wrote (chats, mail, meetings) always keeps that namespace's
  floor.
- **What the model gets:** the owner's contour names and descriptions, then the items. It returns, per item, the
  contour ids that apply, a confidence for each, and whether the item is about or names anyone but the owner. Its
  output is schema-checked, and unknown ids are dropped.
- **mentions_others** is set by the model **or** by the graph: an edge whose other end has a `person_id` that is
  not the owner's. The graph signal needs no model and always wins.
- **Runs** go newest first, under the owner's memory-import cap (`scripts/memory_import.py`), cached by content
  hash. The job never edits or deletes a fact.
- A label below the confidence threshold (default 0.7, per contour) is unsorted, and the item goes to the review
  queue.

### 5.4 Source floors

The owner maps a source (a `group_id` prefix, for example `cx_oura` or `notes_diary`) to floor contours, with a
signed change. A floor is always part of an item's effective contours. Suslik suggests floors from each source's
own description (`scripts/connectors_registry.py`, `connectors/catalog/*/connector.json`) through the model, and
the owner confirms each one.

### 5.5 The starter set and editing

**Starting.** When the module is switched on, the model reads a sample of the owner's items: random, across every
namespace, at most a few hundred, under the cap. From that sample it proposes six to ten contours, each with a name
and a description in the owner's language. The owner accepts, renames, merges, deletes or adds before anything is
labelled. No list of contours exists in code or settings. The brief's own examples (health, money, state and legal,
intimate, work, logistics, tastes, home) are the kind of thing the model will propose, not a list the code ships.

**Editing** (each a signed change; the app first shows "N items will be checked again"):

| Edit | What happens |
|---|---|
| rename | the name only: nothing is labelled again |
| change the description | `version` goes up, and the contour's items are unsorted until they are labelled again |
| merge A into B | items of A get B. The merged contour takes the strictest flags of the two: `never_out` if either has it, `free_text_ok` only if both have it, the higher rank. A policy allows B only if it allowed **both**; the owner sees which policies narrowed |
| split A into A1, A2 | A's items are labelled again into A1 or A2 and are unsorted until then. Policies that allowed A allow neither, until the owner sets them |
| delete A | **every** item that carried A becomes unsorted, even items with other labels, so deleting a contour can never weaken an item. Policies drop A |
| change rank or flags | takes effect at the next export |

### 5.6 The review page

Memory ▸ Contours in the apps (section 15):

- per contour: the name, the item count, how many were labelled by floor, by model and by the owner, and the queue;
- **the queue**: low-confidence items, plus a random sample of confident items for measurement (section 17). Each
  item offers "Right", "Move to…" and "Also…";
- the owner's answers become overrides and also measure the labeller. **One signature covers a whole review
  session**, not each item.

## 6. Trust circles and policies

### 6.1 Data model (in `circles.db`)

```
person(id TEXT PK, display TEXT, registry_id TEXT, bound_at, bound_by_sig)  -- the front desk's own binding
trust_circle(id TEXT PK, name TEXT, created_at, updated_at)               -- the owner's names; none built in
circle_member(circle_id, person_id)                                       -- v1: each person in at most one circle
policy(circle_id, contour_id, allowed)                                    -- a missing row means not allowed
policy_intent(circle_id, intent, allowed, precision)
person_rule(id, person_id | circle_id, intent, precision, contour_ids, made_from_ask, effect)
            -- effect: prefill (v1) | auto (phase 3, only with auto_switch)
auto_switch(circle_id, intent, on, switched_at)                           -- all off in v1
asker(id, person_id, channel: link | peer, created_at, revoked_at)
budget(person_id, window, kind, used)
```

- **The binding is the front desk's own.** A `person` links to a people-registry id for display and suggestions
  only. The front desk never follows `merged_into`. If the registry merges or splits a record bound to a person,
  every asker of that person is suspended until the owner confirms the binding again with a signature. The
  registry is written by the assistant's skill and merges records on its own, so it cannot move policy.
- **One circle per person in v1.** A person's policy is their circle's, narrowed or widened only by person rules
  the owner signed. Being in several circles would have to mean either the intersection, which quietly cuts what a
  friend gets, or the union, which leaks. One circle avoids both.
- **A person in no circle** gets nothing released. They can still ask, and the owner answers by hand.

### 6.2 Suggestions

Suslik suggests circles and members, and never applies them. The model works from:

- the people registry;
- how often and how recently the owner talks to each person;
- the detected social circles (graph-tools `circles`);

with the owner's own circle names as the only categories. Suggestions appear as a list with "Add" on the circle's
page. When there are no circles yet, it proposes circle names too.

### 6.3 Intents and precision (the closed schema)

The parser can output only this. A strict JSON schema is checked in code: unknown fields are refused and the enums
are closed.

```
{ "asks": [                                        // 1–3 parts of one question
    { "intent": "availability" | "whereabouts" | "plans" | "recommendation" | "preference" | "status"
                | "meeting_request" | "other",
      "range":  { "from": "YYYY-MM-DD", "to": "YYYY-MM-DD" } | null,   // checked in code, ≤ 366 days, future only for whereabouts
      "topic":  [ [start, end], … ] | null } ],    // offsets into the asker's own text, ≤ 3 spans of ≤ 80 chars
  "about": "owner" | "someone_else" | "unclear",
  "lang":  "<a tag the language pack has>" }       // anything else becomes the owner's language
```

The parser never writes free text. `topic` holds **offsets into the asker's text**, so it can neither invent content
nor smuggle any. Its other outputs are enums, which the policy gates. Even a parser that is fully steered can only
choose among intents this asker is allowed anyway.

| Intent | What retrieval reads | Precision levels, coarsest first | Written by |
|---|---|---|---|
| availability | the day table (section 7.4) | `none`, `free_busy_day`, `free_busy_travel_day`, `half_day` | a template |
| whereabouts | the planned-trip table | `none`, `country`, `city` | a template |
| plans | both of the above, joined into one sentence per stretch ("away in a city of Spain, 3–17 January; free after the 20th") | the lower of the two | a template |
| recommendation, preference | released items of `free_text_ok` contours, ranked by BM25 against the topic spans | `none`, `released_items` | the writer model, constrained (section 7.5) |
| status | released items of `free_text_ok` contours, newest first | `none`, `released_items` | the writer model, constrained |
| meeting_request | availability | as availability | a template, plus a pending proposal (section 7.7) |
| other, or `about` ≠ owner | nothing | — | no draft: the owner writes, or uses "Draft with my assistant" (section 8.3) |

Templates and their wording are language-pack text, and the owner can rewrite them per language. Precision is
enforced in code twice: when the release store is written (the finest any circle allows), and per ask (this asker's
level). No level releases titles, attendees, exact places, or anything finer than half a day.

## 7. The front desk

### 7.1 The flow in v1 (every answer approved)

```mermaid
sequenceDiagram
  participant A as asker
  participant G as desk-gate
  participant C as desk-core
  participant L as desk-llm
  participant O as owner's app
  A->>G: question (passkey session, or MLS via federation)
  G-->>A: "I'll check with <owner>" after a fixed delay, before anything else
  G->>C: queue the ask
  C->>C: budgets, audit, policy
  C->>L: question text only (parser)
  L-->>C: intents (schema-checked)
  C->>C: retrieval from the release store, coarsen, ledger risk
  C->>L: released items and topic spans (writer, free-text intents only)
  L-->>C: sentences citing item ids (checked in code)
  C->>O: signed card: question, draft, items, risk lines
  O->>C: decision signed by an approver key
  C->>C: re-check policy, labels, recipients
  C-->>A: at the next delivery slot: exactly the signed text, or nothing
```

1. **Authenticate.** A link session bound to a passkey (section 9.1), or an MLS message from a peer group (section
   10). Unknown callers get the same 404 as any unknown path.
2. **Holding reply.** desk-gate answers every authenticated ask with "I'll check with <owner's display name>", in the
   asker's language from the language pack. It answers after a fixed delay (2 s plus up to 1 s of random jitter),
   **before** desk-core sees the ask. Its timing and wording therefore depend on nothing: not the budget, not a
   probe hold, not the policy, not the question.
3. **Budgets and audit.** Budgets are counted **per person**, across all their askers (a link and a peer Suslik count
   together); section 7.6. The ask is written to the audit log.
4. **Parse.** Only the question text goes to the parser on desk-llm. If the output fails the check, the ask is
   `other`.
5. **Policy** (desk-core, code, no model). Person → circle → policy plus person rules gives the allowed contours,
   intents and precision. Each part of the ask is `draft` or `no_draft`. Over budget or under a probe hold, every
   part is `no_draft`.
6. **Retrieve and coarsen.** Code runs only the queries the intent allows, only over the release store, filtered
   again by this person's contours, coarsened to this person's precision.
7. **Write.** A template for structured intents, or the writer model for free-text intents (section 7.5).
8. **Card.** The ask reaches the owner as a card signed by desk-core (section 8.2). In v1 nothing else happens until
   he decides.
9. **Re-check, then deliver.** At send time, desk-core checks again that:
   - every cited item is still released under the current labels and policy;
   - the recipients are still the ones signed for;
   - the person is not suspended.

   If anything changed, the card goes back to the owner with "This ask changed". Otherwise, at the next delivery
   slot (section 7.3), it sends exactly the body the owner signed.
10. **Close.** Deny, "Later" left alone, and asks over budget all close at `ask_ttl` (default 7 days) with the same
    `closed` state and nothing sent. A refusal the owner chooses to send is an answer like any other, and the card
    says the asker will see it.

### 7.2 Why "no" and "asking the owner" look the same

Every ask gets the same holding reply, from the process that cannot see policy, after a delay that does not depend
on anything. After that, only two things can happen: an answer the owner signed, or a close at `ask_ttl`.

Phase 3 keeps this. An automatic answer also gets the holding reply first, and goes out at a delivery slot no
earlier than the floor below. What timing still reveals is in W4.

### 7.3 Delivery slots

A signed answer does not go out the moment the owner taps Send, because that would show when he is awake and on his
phone. It goes out at the next slot:

- slots come every 30 minutes, at a random offset inside each slot;
- an answer leaves no sooner than 10 minutes after its ask arrived;
- "Release only at digest times" is a setting that hides more and makes answers slower;
- "Send now" per batch shows the time, and the card says so.

### 7.4 The release store and desk-export

desk-core never reads the graph, the vault or the calendar. desk-export, a run-on-demand job, writes a SQLite
release store. It runs every 15 minutes, and within a minute of a signed change: desk-core touches a dirty-flag
file, and a 1-minute scheduler job checks it. desk-core mounts the store read-only.

**desk-export does not trust desk-core.** It rebuilds the export spec itself:

1. **Rebuild the policies.** desk-export replays the signed-change log and checks every record's signature against
   the approver keys. A compromised desk-core can append records, but not signed ones. From that log it computes:
   - the policies;
   - the union of allowed contours and intents over all circles;
   - the finest precision any circle has per intent.

   On its own side it also enforces unsorted, `mentions_others`, `never_out` and the precision caps.
2. **Select** only:
   - **edges** whose subject is the owner (`canonical_id='owner'`) and whose every effective contour is in the
     union;
   - **calendar events** from calendars the owner marked as his own (a signed setting), that he organises or has
     accepted (`self_response`), excluding declined and unanswered events. Everything else on those calendars
     counts as `mentions_others`.

   Episodes and raw-text units are **never** exported: they have no single subject and usually name other people.
3. **Coarsen**, in code, to the finest precision any circle allows:
   - **Availability.** A day table, `day(date, half ∈ am|pm|all, state ∈ free|busy|travel)`, from the owner's
     events. They come from a new `scripts/calendar-export.py` run with a longer horizon and its own output file:
     a new output flag, so the 7-day file is not overwritten. Titles, attendees, places and descriptions are
     dropped before a row is written. `travel` comes from events the labeller tagged as trips.
     - An event of any contour counts as `busy` (D16): a day shown free when it is not costs the owner more.
     - The exception is **`never_out` events, which are left out entirely**: the hard stop must not shape any
       answer.
   - **Whereabouts.** `trip(date_from, date_to, country, city)`, built **only from planned future trips** in the
     calendar. Live location (`location` episodes) is never used. Days before today are never released, nor today
     itself. A present-tense whereabouts answer would need an opt-in of its own, which this spec does not offer.
   - **Free-text items.** For `free_text_ok` contours only, desk-export keeps the fact text, its contours, its
     date and its source kind, and only from sources the **owner himself wrote**: his own-writing note folders
     (`config/rules/notes_folders.json` `own_writing_folders`) and items he marked "may be quoted" in the review
     page. A fact extracted from someone else's message or e-mail is never quoted to an outsider. It may carry text
     an attacker wrote.
4. **Swap atomically.** The store is written to a new file and renamed into place, with a `written_at` that
   desk-core checks. Past 2 hours old, every ask gets no draft.

**The guarantee.** A fully compromised desk-core can read the release store and `circles.db`, and nothing else in
the owner's data:

- the release store holds what the owner's signed policies allow for some circle, at the finest precision any
  circle gets, about the owner only;
- `circles.db` holds the asks, the sent texts and the ledger. This is why it is encrypted per period (section 7.6),
  and why desk-core is not the internet-facing process.

desk-gate, the process the internet talks to, holds neither. Tests check all of this (section 16.2).

### 7.5 The writer model, constrained

The writer is used only for `recommendation`, `preference` and `status`, and only over `free_text_ok` items. It
receives:

- at most 12 released items, each with an id;
- the topic spans (the asker's own words);
- the owner's display name, and a language tag from the language pack.

It never receives the whole question, the asker, the circle or the policy. It must return
`{ "sentences": [ { "text": "…", "items": ["it_…"] } ] }`.

**Code rejects:**

- a sentence with no item;
- a sentence citing an item it was not given;
- a URL;
- any token of three or more letters or digits that appears neither in its cited items, nor in the topic spans,
  nor in the template's own words. This needs no word list, and it works in scripts without capital letters;
- more than four sentences.

If nothing is left, there is no draft. On the card, each sentence shows the item behind it, with the item's source.

### 7.6 Budgets, the ledger, probes, the audit log

**Budgets.** These are defaults the owner can change, per person and per circle:

- 10 asks a day and 40 a month;
- availability over at most 120 days in one ask and 180 days a month;
- free-text intents 5 times a week;
- the same range asked again at most once a week.

Over budget, each further ask is held with no draft. The asker sees no difference (section 7.2).

**The release ledger.** One row per **reader**. A group answer writes a row for every member who will see it.

```
released(ask_id, person_id, intent, contour_ids, item_ids, sent_values_json, sent_at)
```

Before a card is shown, code works out what the reader would know after this answer, together with everything
already sent to them and, separately, to everyone. It flags:

- the union of day ranges and trips ("Dana would know you are away {from}–{to}", the dates as epoch fields);
- **repeating patterns**: the same weekday and half-day busy across three or more weeks of released days;
- **changes**: a day whose state differs from what this reader was told before.

The flags appear as risk lines above Send. For free-text intents, the card lists the last answers to this person.

**Unrestricted and edited texts.** The contour-label job's model labels them on desk-core's request before the
owner signs: desk-core passes the text through desk-llm with the owner's contour definitions. Their contours go on
the card and into the ledger. A model check does not bound such a text; it only shows the owner what it touches.

**Probe alerts.** These go to the inbox as a security item and hold the person's asks:

- a sudden rise in rate;
- repeated `about: someone_else`;
- many `other`;
- sweeps across contours or ranges;
- asks soon after pairing or after a new device;
- failed MLS messages.

They are judged on counts code can measure, never on the parser's opinion. The asker sees no difference.

**The audit log.** Append-only, in `circles.db`:

```
audit(seq INTEGER PK, at, prev_hash, hash, kind, person_id, ask_id, period, payload_ct)
-- kinds: ask.received, ask.parsed, policy.decided, release.selected, draft.made, card.signed,
--        owner.decided (device key id, signature), message.sent, rule.changed, policy.changed,
--        contour.changed, binding.changed, peer.paired, peer.verified, peer.removed, probe.alert, export.ran
```

- `payload_ct` is encrypted under a key for its month. The chain hashes the ciphertext, so destroying a month's key
  after `audit_days` (default 365, D10) erases that month's texts and keeps the chain whole.
- The ledger follows the same retention. Revoking a person deletes their ledger rows after their open asks close.
- Once a day, desk-core signs the head hash and sends it to the gateway, which keeps it. A later rewrite of the
  chain then shows.
- restic keeps older snapshots for as long as the backup's own retention ([modules/backup.md](modules/backup.md)).
  Destroying a month key also makes that month unreadable in those snapshots, as long as the month keys themselves
  are not kept in older backups. They are rotated out of the backed-up key file.

### 7.7 Requests that act

"Can we meet Friday?" is a `meeting_request`. The answer carries availability as the policy allows. The request
itself only makes a **pending proposal** on the owner's card, with "Accept", "Suggest another time" and "Decline".

- **Accept** sends the reply. The app then offers "Add to calendar", which writes to the phone's or the Mac's own
  calendar, with a title the server wrote. Nothing is booked from the server in v1.
- **Unsolicited proposals** are accepted only from people in a circle that allows `meeting_request`, are counted in
  the budget, and never carry the peer's own text into the owner's calendar.

No field of any message runs a tool, changes a setting or reaches the main agent.

## 8. Approval

### 8.1 Asks get their own surface

Asks are not chat cards. Today a card's answer becomes a `[Suslik card answer]` prompt in the chat's OpenClaw
session. That would put an outsider's words, and drafts built from them, into the owner's main agent as an owner
turn, which is the most privileged model he has. Instead:

- desk-core serves asks through the gateway, and they touch no OpenClaw session;
- the gateway long-polls desk-core on `desk` and, for each new batch, creates an inbox item itself, of kind `asks`,
  with the new target `suslik://asks`. This is a gateway-internal path, not the bot listener. `TARGET` in
  `suslik/src/inbox.js` and the deep links in `suslik/docs/API.md` gain the target, and the apps open the Asks
  screen for it;
- the push stays content-free;
- **the Telegram mirror never carries asks**, nor the chats in section 8.3, because that would send outsiders'
  words through Telegram.

### 8.2 Signed cards, signed decisions

**Approver keys** are the front desk's own. They are not the gateway's step-up list, which in the hardened stack
the gateway itself writes.

- **Bootstrapping.** `./install module add circles` creates a TOTP secret on the host, kept only in desk-core's
  data, and prints its QR in the terminal. When the module is switched on from the apps instead, the first
  enrolment is trust-on-first-use, and the app says so.
- **Enrolling a key.** The app makes a P-256 key under biometric or passcode protection: the same OS facility as
  step-up, as a separate key. It sends the public key with that TOTP code. desk-core enrols it and answers with its
  own card-signing public key, which the app pins.
- **Later keys** need, in addition, a signature from a key already enrolled, or the TOTP code plus a **24-hour
  wait**. Every enrolled device is told, and any of them can cancel. A key in its wait signs nothing.
- **Revoking a key** is a signed change.
- Settings ▸ Circles ▸ Approving devices lists them all.

**Cards are signed by desk-core** (Ed25519). The app checks the signature before showing a card and refuses one
that fails. The gateway can still hide cards or delay them. It cannot forge one, change its asker, or slip a
different draft in.

**Decisions** use the step-up envelope, with a longer validity and a persistent replay store. Both are new
contracts: today's step-up is 5 minutes, with nonces in memory.

```
payload = { "id": "<hex>", "op": "asks.decide", "ts": <ms>, "nonce": "<…>", "key": "<approver key id>", "ctr": <per-key counter>,
            "args": { "decisions": [ {
               "ask": "ak_…", "do": "send" | "deny",
               "card_sha256": "<the signed card as shown>",           // binds person, display name, question, draft kind
               "to": { "channel": "link" | "group", "group": "<id>"?, "epoch": n?, "members_sha256": "<hex>"? },
               "body_sha256": "<canonical body of the outgoing message>",
               "body": { "text": "…" }?,                              // present only when the owner edited
               "remember": { "scope": "person" | "circle", "intent": "…", "precision": "…" }? } ] } }   // makes a rule
```

- One signature covers a **batch**, up to every ready ask in a digest.
- desk-core sends only a body whose hash was signed, only to the recipients signed for, and re-checks them at send
  time (section 7.1, step 9).
- A decision is valid for 24 hours, so it can be queued offline (section 15.4). A replay does nothing, for three
  reasons: nonces are kept for 48 hours; each key's counter only rises; each ask is decided once.
- **Changes** (policy, circle, contour, rule, label, binding, settings) use the same envelope with their own `op`,
  plus `base_version` of the object they change. A stale `base_version` is refused, so an old widening cannot be
  replayed over a later narrowing. Every accepted change goes into the **signed-change log**, which desk-export
  replays (section 7.4).
- desk-core answers every change with a signed receipt, which the app checks. A narrowing the gateway dropped
  therefore shows.
- A hijacked gateway or assistant cannot approve, enrol a key in its wait, change a policy, or alter a card.

### 8.3 What a card offers

- **Send**: the draft as shown. One tap, plus one biometric for the batch.
- **Edit**: change the text, then send what is shown. Editing drops any structured part.
- **Deny**: nothing is sent. The ask closes at `ask_ttl` (section 7.1).
- **Later**: keep it. It can still be decided until `ask_ttl`.
- **Remember**: make a rule (section 8.4).
- **Draft with my assistant**, on asks with no draft:
  - It opens a **restricted session** with the owner's assistant. The hook in
    `suslik/openclaw-plugin/suslik-cards/index.js` allows only read-only graph and vault tools in sessions whose
    key carries the restricted prefix. No web, no send, no memory writes, no people-registry writes, no cards, no
    exec. The session is never mirrored to Telegram, never fed to memory, and deleted after 7 days.
  - The question goes in quoted, as an outsider's words.
  - The assistant can read everything, but it can send nothing anywhere. Its text reaches the asker only if the owner
    taps "Use as draft" on a reply in that chat, an action of the owner's, not a tool, and then signs it.
  - That draft is **unrestricted**. It is labelled before signing (section 7.6), carries a warning band, needs its
    own biometric, and is **never** part of a batch or an automatic answer, in any phase.

### 8.4 Rules learned from approvals

"Remember" offers a rule for this person, or for their whole circle: "Draft {intent} answers at this precision". A
rule is a signed `person_rule`.

- In v1 its effect is **prefill**. A matching ask gets its draft made and is marked **ready**, which pre-ticks it in
  the batch view.
- An ask **matches** if it comes from the same person or circle, has the same intent, and needs at most the signed
  precision and contours.
- A rule never sends in v1. In phase 3, a rule's effect can become `auto` only while the owner's `auto_switch` for
  that circle and intent is on.
- Rules cannot cover `never_out` contours or widen past what the owner signed when he made them.
- Rules are listed, and can be deleted, on the person's page and on the circle's page.

### 8.5 Approval fatigue

In v1 every answer needs the owner, so each decision has to be cheap and rare:

| Mitigation | How |
|---|---|
| **Ready drafts** | a template draft, or a draft matching a rule, is *ready*. It is pre-ticked; the card says "matches your rule" or "from your template" |
| **One signature per digest** | "Send N ready" covers every ready ask across every asker in the digest, with one biometric |
| **A digest** | non-urgent asks (by default all but one circle the owner picks) wait for a digest at times he sets (default 09:00 and 19:00). Only the digest pushes |
| **Collapsing** | over-budget and held asks from one person collapse into one line: "Dana sent 14 more", with Review and Revoke |
| **Quiet hours** | no pushes |
| **Expiry** | `ask_ttl` closes forgotten asks, so the queue never grows without bound |
| **Expectations** | the asker page says "<owner> answers in batches, usually within a day" |
| **Measurement** | the share of asks with no draft, the edit rate, time to decide, asks per day (section 17). Many no-draft asks mean a missing template or too narrow a policy; many edits mean a bad template. These are the signals for D2 |

What remains is reflex approval (W6). Risk lines and the items behind a draft sit above Send.

## 9. Askers

### 9.1 People, by link or QR (phase 2)

1. **Invite.** The owner opens a person in People and taps "Can ask my Suslik". desk-core makes an invite: a 128-bit
   token, good once, for 7 days, bound to that person. The token travels **in the URL fragment**, so link previews
   and the edge's access log never see it.
2. **Send.** The app shows a link and a QR for the owner to pass on by a channel he trusts.
3. **Open.** The link opens the asker page on its **own host name**. By default this is a random label in front of
   the server's public name, for example `k3v9q2-<prefix>-<ip>.sslip.io`, so the name is not guessable from
   Certificate Transparency logs. A name under the owner's own domain is better (D18).
4. **Bind.** On first open, the asker creates a passkey whose RP ID is exactly that host, and can opt in to one
   content-free Web Push notice, "you have an answer" (D7). The invite is then used up.
5. **Confirm.** The owner's app shows "Dana's link was used on a new device {when}", with "That was Dana" and
   "Revoke". **Until he taps "That was Dana", that asker's asks get no drafts.**
6. **Use.** Later visits sign in with the passkey. A signed-in asker can add another device, which makes an owner
   card. A lost device needs a new invite.

**What the asker sees:**

| State | Page |
|---|---|
| Sent | "I'll check with <owner>" |
| Waiting | the question, with "Waiting for <owner>" |
| Answered | the question and the text the owner signed |
| Closed | "No answer", the same for deny, expiry and anything held |

The page also says that questions are read by an AI service to prepare drafts. An asker can tick "Only <owner>
reads this"; desk-core then skips the parser and writer, and the owner answers by hand.

**The page itself.** One static file served by desk-gate:

- a strict CSP and no third-party script;
- one session cookie, `__Host-` prefixed, `HttpOnly`, `Secure`, `SameSite=Strict`;
- text from the server, in the browser's language when the language pack has it;
- the owner's app offers "Copy answer", so he can also send an answer himself through a chat he already uses.

**Revoking** deletes the asker's passkeys and sessions and closes their open asks. Only a new invite lets them back
in.

### 9.2 Other Susliks (phase 4)

A peer is an asker bound, at pairing, to the person its owner is. Its asks arrive as MLS application messages
(section 10) and enter the flow at step 2.

**The owner asking out.**

- A question to Dana's Suslik is written by the owner himself, or drafted by the assistant in a restricted session
  (section 8.3). It is signed by an approver key like any decision.
- **The federation service checks that signature itself** before sending an `ask` or a `proposal`. Neither
  desk-core nor anything else on its network can make it ask on the owner's behalf.
- Answers that come back are shown on the Asks screen under **Asked by me**, never in an OpenClaw session. The
  assistant reads one only when the owner asks it to, in a restricted session.

## 10. Suslik-to-Suslik: the secure channel

### 10.1 The interface (so the transport can be swapped)

desk-core and the gateway see only this interface, which the federation service serves on `desk-core`:

| Call | Signed by an approver key | Meaning |
|---|---|---|
| `identity()` | — | the root key's fingerprint and the endpoint |
| `invite(person)` → QR or link payload | yes | start a pairing (section 10.4) |
| `accept(payload)` | yes | the other side of a pairing |
| `safety_number(peer)` | — | 60 digits and a QR |
| `verify(peer)` | yes | mark a peer verified |
| `send(group, message)` | yes for `ask` and `proposal` (the owner's own); a decision signature for `answer` | sealed, authenticated, to every member of the group |
| `send_held(group, re)`, `send_closed(group, re)` | — | the holding reply and the close; fixed content |
| `receive()` → `(group, sender, message, verified)` | — | inbound, authenticated |
| `add`, `remove`, `leave`, `accept_welcome` | yes | membership |
| `rotate()` | — | update this Suslik's leaves |
| `revoke_identity()` | yes, or the pre-signed revocation (section 10.7) | the identity key is lost |

The federation service checks every signature itself against the approver keys, which it mounts read-only. desk-core
is a client like any other.

### 10.2 Options compared

The owner asked for an honest comparison. The choice is **MLS** (the owner's decision). The table records why.

| | Signal (X3DH or PQXDH, Double Ratchet; libsignal) | Noise IK (keys pinned at pairing), HTTPS or WebSocket | **MLS, RFC 9420 (openmls): chosen** | OpenPGP, "gpg-ish" (static keys) |
|---|---|---|---|---|
| Forward secrecy | yes, per message | per session (ephemeral keys in each handshake). The **first message's payload is not forward-secret** against a later leak of the responder's static key, and can be replayed | yes: per epoch, and per message inside an epoch | **no**, unless keys are rotated by hand |
| Post-compromise security | yes, after the next DH ratchet step | against a passive attacker only; an active one with a stolen static key impersonates until keys are re-pinned | yes, after an Update or Commit, **but only for stolen group state**. Whoever steals the root key that certifies leaves can certify new ones, so it is the same weakness Noise has (mitigations in section 10.7) | no |
| Offline delivery | designed for it (prekeys, a server that holds messages) | needs both ends online; fine between always-on servers with a send queue | asynchronous: KeyPackages, and the hub as Delivery Service | trivial |
| Groups | pairwise, or sender keys with weak group PCS | pairwise only; membership is our own code | native: commits cost the log of the group size; add, remove and update are in the protocol | encrypt to N keys; no FS; membership is a list |
| Metadata | sealed sender protects against Signal's servers; there are none here, so IPs and timing show either way | IPs and timing; identities hidden from a passive observer | IPs and timing; the hub sees all its groups' traffic; the group id and epoch are clear headers | recipient key ids in clear unless hidden; IPs and timing |
| Size and risk | large, mature; we would build our own multi-device and group layer | very small (`snow`); we would write framing, rekeying and membership | medium to large; **the state machine and its storage are the main risk** (section 10.10) | large parsers with a CVE history; easy to misuse |
| Licence (Suslik is AGPL-3.0-only) | AGPL-3.0: compatible | Apache-2.0 or MIT: compatible | openmls MIT; mls-rs Apache-2.0 or MIT: compatible | GnuPG GPL-3.0-or-later: compatible (AGPL §13); Sequoia LGPL-2.0-or-later: compatible |
| Multi-device | per device (Sesame) | one session per key pair | devices are members | one key copied everywhere |
| Standard | de facto | the Noise Protocol Framework | an IETF RFC; cross-provider federation in the IETF MIMI drafts | RFC 9580 |

**Why MLS.** One protocol covers one-to-one links, circles and a future company Suslik. It gives forward secrecy and
post-compromise security for group state in groups. Membership changes are part of the protocol, not our own code.

**Noise is the simpler alternative.** For one-to-one links between two always-on servers, Noise IK with keys pinned
at pairing would take a fraction of the code and the state: no epochs, no ordering, no tree. The honest price:

- groups become pairwise fan-out;
- membership becomes our own code;
- post-compromise security only against a passive attacker.

If the owner ever drops groups from scope, Noise IK is the fallback. The interface in section 10.1 allows the swap.

### 10.3 Members, groups, hubs (after MIMI)

The federation takes its shape from the IETF MIMI work (More Instant Messaging Interoperability). The MIMI
architecture and protocol documents are **Internet-Drafts, not standards**, and will change. Suslik follows their
shape, not their wire format:

- each group has one **hub**, the Suslik that created it;
- the hub orders the group's commits and relays its messages;
- the other members are *followers*.

**Members are servers only.** In v1, each Suslik is exactly one MLS member: its federation service. The owner's apps
talk to their own server through the existing API, for four reasons:

1. **No gain in confidentiality.** The server is what answers, so it holds the plaintext anyway.
2. **The apps are thin and offline-first.** A member must process every commit in order, and a phone off for a month
   would stall or desync every group.
3. **Device metadata.** Peers would see how many devices the owner has, and when each comes and goes.
4. **Cost.** One member per Suslik keeps groups small and commits cheap.

**Every group starts with one member.** The hub creates the group alone, which MLS allows, and grows it by Add
commits. Pairing is "create my group, add you", so a one-to-one link and a circle group share one code path.

**Phase 4 ships one-to-one groups. Circle groups come after** (phase 4b), because a question asked in a group is
seen by every member, and so is its answer. When circle groups arrive:

- an `ask` carries `to` (the root fingerprint of the Suslik asked), and other members' front desks ignore it;
- an answer is drafted under the **intersection** of every member's policy, signed for that member set, re-checked
  at send time, and written to the ledger once per member;
- the card says "seen by 4 Susliks in Family";
- directed questions use the one-to-one group by default.

**Later option: a "self group".** The owner's own endpoints (server, Mac, iPhone, Android) could form one MLS group.
That gives end-to-end encryption between his devices, even across relays, and revoking a lost phone becomes a
Remove. The cost is reasons 2 and 3 above, and turning thin clients into clients holding keys and group state. It is
not in v1 (D11).

### 10.4 Identity, credentials, pairing (the Authentication Service)

- **The root key.** An Ed25519 key made at the federation service's first start. Its SHA-256 fingerprint, in
  base32, is the Suslik's id.
  - It is held by a small **signer process** inside the federation container. The network-facing process reaches the
    signer only over a Unix socket.
  - The signer certifies a leaf key at most once per group per 7 days. It signs statements (rejoin, endpoint moved,
    revocation) only together with an owner signature.
  - The root key is in the backup only encrypted, under a key derived (Argon2id) from a **recovery code** the app
    shows the owner once at setup, for him to keep offline. A restore needs that code (section 10.10). Without it,
    the restored Suslik makes a new root key, the owner uses the pre-signed revocation (section 10.7), and every
    peer is paired again.
- **Signature keys.** Each group has a separate leaf signature key, valid for at most 30 days, certified by the root.
- **The credential.** A `BasicCredential` whose identity is deterministic CBOR:

  ```
  { "v": 1, "id": "<root fingerprint>", "root": <root public key>, "endpoint": "https://…/federation/v1",
    "sig_key": <the leaf signature public key>, "not_after": <unix s>, "cert": <root signature over the rest> }
  ```

- **The Authentication Service** is code in the federation service. It accepts a leaf only if all of these hold:
  - `cert` verifies under `root`;
  - `sig_key` is the leaf's signature key;
  - `not_after` has not passed;
  - `root` is a peer this Suslik knows, either **paired** (it has met this peer itself) or **introduced** (another
    group's hub added it; this applies to circle groups only).

  When a credential is replaced (an Update, or a Commit's path), the new one must have the same `root` and `id`. This
  is RFC 9420 §5.3.1's successor check.

  A leaf whose `not_after` passes must be updated within 7 days. Until then its messages are treated as unverified;
  after that the hub removes it.
- **Pairing** (owner A invites owner B):
  1. A's app asks for an invite, signed. A's federation service creates a 1-member group and returns
     `{ v, endpoint, token (128-bit, once, 24 h), fp (A's root fingerprint), suite }`, as a QR and a link with the
     token in the fragment.
  2. B scans it. B's app hands it to B's server with B's signature (`accept`).
  3. B's federation service calls A's `POST /federation/v1/join` with the token, a KeyPackage of the invite's
     `suite`, and its credential.
  4. A's federation service checks the token, commits the Add, and returns the Welcome. B checks that A's leaf
     carries the root whose fingerprint was in the invite.
- **Verification. Both sides start unverified**, whatever the QR says: an invite sent through a chat can be swapped
  in transit. A peer becomes verified only on two conditions:
  - both apps show the same **safety number**, and each owner confirms it, either by scanning the other's safety QR
    in person, or by reading it aloud on a call they trust and tapping "Matches";
  - each confirmation is a signed `verify`.

  An unverified peer gets no circle policy; every ask from it goes to the owner with no draft and the label
  "unverified Suslik". The Mac cannot scan, so it uses the read-aloud check or shows its QR to the other phone.

  The safety number is SHA-512 iterated 5,200 times over `"suslik-safety-v1" ‖ rootA ‖ rootB`, with the roots sorted
  bytewise. The first 30 bytes are read as six 5-byte big-endian integers, each reduced mod 10^10, and printed as 12
  groups of five digits. The QR holds the version and both fingerprints.
- **The person.** At pairing, each owner picks which person the peer belongs to. This is a signed binding (section
  6.1).

### 10.5 KeyPackages

The federation endpoint **never hands KeyPackages to anyone who asks**. Servers are always on, so each KeyPackage is
made on demand for one authenticated request:

- at pairing, against the one-time token (section 10.4, step 3);
- to add an existing peer to another group: the hub sends `keypackage.request` in the one-to-one group. The peer's
  owner sees "A wants to add your Suslik to {group}" and accepts with a signature. Only then does the peer answer
  with a `keypackage`.

There is no pool for strangers to drain, so KeyPackage exhaustion cannot happen. "Last resort" KeyPackages and
prekey refills are not needed. KeyPackages carry a 7-day lifetime and are used once. Requests are limited per peer
(default 20 a day).

### 10.6 The hub as Delivery Service

- **Ordering.**
  - A member sends a commit to the hub (`POST /federation/v1/commit`).
  - The hub accepts the first valid commit for the current epoch and fans it out to every member.
  - For a later commit for the same epoch, the hub answers `409` with the commits the sender missed. The sender
    applies them, then rebuilds its own proposal.
- **Who may commit what.** A group context extension (`suslik_group`, ours) names the hub's leaf and its successor
  list. Members reject a commit that breaks these rules:
  - only the hub adds or removes members;
  - any member may commit an Update of its own leaf;
  - any member may propose its own Remove.
- **Equivocation.** A hub could send different commits to different members. To catch this, members exchange their
  `epoch_authenticator` in every `delivery.token` message, pairwise and directly. A mismatch raises an alert and
  stops sending in that group.
- **The epoch window.** Members keep past epochs' secrets **for decryption only**, for at most 1 hour and at most 3
  epochs (`max_past_epochs`). Nothing is ever sent under an old epoch.
- **When the hub is down,** application messages still flow. They normally go through the hub. When it cannot be
  reached, the sender fans out directly to each member's endpoint, taken from the credentials. Members drop
  duplicates by `(group, epoch, sender leaf, generation)`. **Membership changes and Updates wait**, queued with
  backoff.
- **When the hub is down for long.** After 7 days, every member's owner is told. Each member's owner approves going
  on with each other member. The first available Suslik on the successor list then creates a new group and adds the
  members whose owners agreed. Members who were only *introduced* are shown as such.
- **A one-to-one group whose hub is the other side** just waits. There is no one else to go on with.
- **Handover.** While up, a hub can hand its role on with a commit that changes `suslik_group`.

### 10.7 Membership, revocation, compromise

| Event | What happens |
|---|---|
| **Add** a peer to a group | the hub gets a KeyPackage (section 10.5), commits the Add and sends the Welcome. New members cannot read earlier messages |
| **Accepting** a Welcome to someone else's group | an owner-signed `accept_welcome`, after a card. Nobody can pull the owner's Suslik into a group |
| **Remove** a peer | the hub commits the Remove. The peer's binding and policy drop at once, before the commit, so desk-core ignores it even while the commit waits |
| A peer **leaves** | it proposes its own Remove, and the hub commits it |
| **Rotation** | each member commits an Update at least weekly and after 1,000 messages sent. Leaf keys are re-certified within 30 days |
| A peer **seems compromised** | the owner removes it, blocks its root, and invites again only after a call or a meeting. Until the Remove is committed, its messages are treated as unverified |
| **The hub is the compromised one** | leave, block its root; for a circle group, regroup with the members whose owners agree |
| **Our own server is compromised** | the pre-signed revocation (below): "revoked, no successor". Peers accept it from anyone, since only the key's holder could have signed it, and close every group with that root. A successor key never comes from a statement: owners pair again in person or on a call |

**The pre-signed revocation.** At first start, the signer makes a revocation statement for its own root. It is
handed to the owner's app, which keeps it with the approver key. The owner can then revoke even a server whose disk
is gone.

**Rejoin after a restore** (section 10.10) needs two things:

- the restored side's owner signs it;
- the hub's owner gets a card, "Dana's Suslik was restored from a backup and asks to rejoin; check with Dana", and
  accepts it.

The statement carries the group id, the old leaf index, a timestamp and a nonce, so it cannot be replayed. A Suslik
whose own leaf is removed without its owner having asked raises an alert.

**External commits are not allowed.** No group publishes the external public key in its GroupInfo, and members
reject every external commit. Joining happens only through a Welcome, after a pairing.

### 10.8 Ciphersuite and library

**Library: openmls** (Rust, MIT).

- It is used in production messengers.
- An independent audit by SRLabs, funded by the Sovereign Tech Agency, reported eight issues, one of them high.
  Phase 4 pins a release that has every fix, and reads the report first.
- It has a hybrid post-quantum ciphersuite through libcrux.
- **mls-rs** (AWS, Apache-2.0 or MIT) states full RFC 9420 conformance. Its documentation says it has not had a
  full third-party audit.
- Both licences are compatible with AGPL-3.0-only. openmls is chosen for the published audit and the PQ suite (D4).

**Integration.**

- One small Rust service, `federation/`, owns all MLS state.
- The Node gateway and the Python front desk never link MLS. They call the interface in section 10.1.
- The image builds in `.github/workflows/images.yml`, and `THIRD_PARTY_LICENSES.md` records the crates.

**Ciphersuite.** The proposal is **one suite per release, named in the invite**. Any other suite is refused. Moving
to a new suite means a regroup, never a negotiation, so there is no downgrade.

- The proposed suite is the X-Wing hybrid: ML-KEM-768 with X25519, ChaCha20-Poly1305, SHA-256 and Ed25519.
- **Why:** everything a friend tells the owner's Suslik, and every answer, is personal and long-lived, so "harvest
  now, decrypt later" matters. All peers run the same code, so interop with other vendors is not needed.
- **Against it:**
  - openmls uses its own code point (`0x004D`, X-Wing draft 6). No code point is registered with IANA, and the
    IETF documents on post-quantum MLS suites are still drafts;
  - libcrux is pre-1.0 and not fully audited;
  - a code-point change costs a regroup of every group.
- Signatures stay classical (Ed25519), because authentication happens in real time.
- **The alternative** is `MLS_128_DHKEMX25519_CHACHA20POLY1305_SHA256_Ed25519` (`0x0003`), as the only suite (D3).

### 10.9 Message framing

Each application message is one deterministic CBOR map (RFC 8949 §4.2), shown here as JSON:

```
{ "v": 1, "type": "<type>", "id": "<16 random bytes, hex>", "re": "<id>"?, "to": "<root fingerprint>"?,
  "at": <unix minutes>, "body": { … } }
```

| `type` | `body` | Sent by |
|---|---|---|
| `ask` | `{ "text": "<≤ 1000 chars>", "lang": "<tag>"? }`. No intent, no classification, no claimed circle | an asker's Suslik, with its owner's signature |
| `ask.held` | `{}`. The words come from the receiver's language pack | the asked Suslik |
| `answer` | `{ "text": "<≤ 1800 chars>" }`, exactly the signed body | the asked Suslik |
| `ask.closed` | `{}`. The same for deny, expiry and held asks | the asked Suslik |
| `proposal`, `proposal.reply` | `{ "slots": [[from, to]] }`. No free text | either side, with a signature |
| `keypackage.request`, `keypackage` | `{}`, `{ "kp": <bytes> }` | the hub, then the peer after its owner accepted |
| `delivery.token` | `{ "token": "<32 bytes>", "epoch_auth": "<epoch_authenticator>" }` | each member, after every epoch change |
| `endpoint.moved` | `{ "endpoint": "https://…" }`, signed by the root with the owner's signature | a Suslik whose address changed |
| `cover` | `{}` | optional cover traffic |

`rejoin`, `revoked` and `epoch_mismatch` travel over HTTPS (section 14.3), not inside a group whose state may be
stale. An unknown `type` is dropped and counted. No message, of any type, runs a tool, changes a setting or reaches
the main agent.

**Padding.** Every front-desk message (`ask`, `ask.held`, `answer`, `ask.closed`, `cover`) is padded to one fixed size,
8 KiB, so the hub and the network cannot tell an answer from a close, or one kind of answer from another. Other
messages pad to the next of 512 B and 2 KiB.

### 10.10 MLS state: the main implementation risk

The MLS state is the group tree, the epoch secrets and the secret-tree ratchets. Losing or forking it breaks groups.
Reusing an old copy leaks ratchet state and makes receivers refuse the messages. (MLS's `reuse_guard` randomises
AEAD nonces, so nonce reuse is not the main harm.) So:

- **One owner.** Only the federation service holds MLS state, in one SQLite database behind openmls' storage
  provider. Processing a message and the state change it causes are one transaction. A crash in the middle leaves
  the old state, and the message is fetched again.
- **No double processing.** The inbound queue and the state change commit together. The sender gets its
  acknowledgement only after that commit.
- **Backups include the MLS store** (the owner's call). `connectors/platform/` gains a `federation` description
  whose `backup` block takes the data directory, with `sqlite` consistency, and excludes the tip file. A restore
  **never reuses that state silently**:
  - **Tip file.** Each group's state carries a counter. The same counter is also written to a *tip* file the backup
    leaves out. At start, a database behind the tip, or a missing tip while groups exist, means a restore.
  - **Epoch check.** At every start, the Suslik also asks each hub, and for its own groups each member, for the
    current epoch. This catches what the tip file cannot: a VM snapshot or a disk image restored whole.
  - **Quarantine.** A group that is behind is never used to send. The Suslik sends a signed `rejoin` to the hub
    (section 10.7). The hub removes the old leaf and adds a fresh one in one commit, after its owner accepts. For
    groups where this Suslik was the hub, it makes new groups and asks each verified peer's owner to accept.
  - **The owner** sees "rejoined 4 groups after a restore".
- **What a restore keeps.** The root key (with the recovery code, section 10.4), the verified peers and the audit log come back
  and are safe to reuse.
- **Forward-secrecy cost.** The backup holds a recent epoch's secrets. Someone with the backup, the restic password
  and that epoch's recorded traffic can read that epoch. Weekly updates bound the exposure to about a week. D12
  recommends leaving epoch secrets out of the backup: a restore rejoins anyway.
- **Peers detect a mismatch.** A message for an epoch the receiver has left is not processed. The receiver sends an
  `epoch_mismatch` notice over HTTPS, and the sender then rejoins.
- **Desync.** A member that cannot process a commit asks the hub for the missed commits. If that fails, it rejoins.
  Rejoining is always the way out, and pairing never has to be done again.

### 10.11 What still leaks

- **Who talks to whom.** Susliks talk HTTPS directly to each other's public addresses. A network observer and the
  hosting providers see which servers exchange traffic, how much, and when. The hub sees all its groups' traffic.
- **Names.** A setup-page name contains the server's IP address (`<prefix>-<ip>.sslip.io`), so every peer and asker
  learns it. The DNS operator of sslip.io (or nip.io) can point the name elsewhere and obtain certificates for it,
  which would defeat the passkey's origin binding and the asker page's own origin. A name under the owner's own
  domain removes that dependency (D18).
- **Clear MLS headers.** The group id (random, 32 bytes), the epoch and the content type.
- **Sizes.** Front-desk messages are a fixed 8 KiB (section 10.9).
- **Timing.** The holding reply has a fixed delay, and answers go out at delivery slots. Optional cover traffic
  sends one `cover` per group every few hours at random, which hides when real answers happen at a cost in traffic
  (D13).
- **The model provider** sees each question's text (the parser) and the released items (the writer), unless the
  asker ticked "Only <owner> reads this". desk-llm uses its own API key by default (D9). The provider's settings
  must be zero-retention and no-training where it offers them. The README's data-flow table gets a row.

### 10.12 The endpoint's attack surface

`public-edge` passes `/federation/v1/*` to the federation service. Unknown paths, and requests without a valid
pairing token, delivery token or root signature, get the same 404 as anything else, in the same time.

- Bodies are capped at 64 KiB.
- Rate limits apply per IP and per peer, and each request has a parse budget.
- Every public parser is fuzzed (section 16.5).
- The service runs read-only and unprivileged, with no capabilities. The root key sits behind the signer process.

## 11. Data at rest: per-contour keys (phase 5)

**MLS protects messages in transit, not data at rest.** It does nothing for the graph, the vault or the release
store on disk. Separating contours at rest needs keys of its own.

- **The keyring** holds one key-encryption key (KEK) per contour marked `separate_storage`. The keys are made in the
  keyring and sealed under its master key, a mode-600 file only the keyring mounts.
- **Envelope encryption.** An item of a separate contour lives in that contour's own store: a separate Memgraph
  instance with its own credentials, or encrypted columns. Its text, and its embedding (vectors leak content), are
  encrypted under a data key. The data key is wrapped by the contour's KEK. An item with several contours lives in
  the store of its highest-ranked one.
- **Grants.** A grant is `grant(service, contour, unwrap)`, and it changes only by a signed change. The keyring
  unwraps only for a granted caller, identified by its own token file and its network (the `keyring` network holds
  only granted services):
  - desk-export gets grants only for contours some circle may receive;
  - the owner's own chat gets all of them;
  - background tasks get what their profile allows (section 12).
- **The guarantee the friend asked for.** A service without a grant for a contour cannot read it, whatever a model
  inside it is told. The front desk has no grant for anything: desk-gate holds nothing, and desk-core reads only
  the release store. From phase 5, desk-export cannot read a separate contour that no circle may receive either.
- **What stays outside it.**
  - The vault is plain Markdown that many services and the owner's sync read. Phase 5 covers the graph and the
    raw-text index; vault notes of separate contours are an open question (D14).
  - Root on the server still reads everything ([SECURITY.md](SECURITY.md)).

## 12. Least privilege for the owner's own agent (phase 5)

Reading e-mail, web pages and forwarded messages is how prompt injection gets in ([SECURITY.md "Prompt
injection"](SECURITY.md#prompt-injection-the-main-risk)). A task that reads such content should not have the
owner's strictest contours loaded.

- **Task profiles.** Each kind of session gets a set of allowed contours and an allowed tool list: triaging mail, the
  morning brief, a meeting summary, the restricted sessions of section 8.3, and the owner's own direct chat (which
  gets everything).
- **Enforcement, not prompts.** The `before_tool_call` hook in `suslik/openclaw-plugin/suslik-cards/index.js` checks
  the tool against the session's profile. It also adds a profile token, signed by the gateway (HMAC, per session),
  to every graph-tools and graphiti tool call. graph-tools and graphiti-mcp then filter every query by that
  profile's contours, using the labels mirrored from `labels.db`, and drop unsorted items. From phase 5 on, keyring
  grants follow the same profiles.
- **What remains.** The direct chat keeps full access, so an e-mail the owner pastes there is read with full access.
  Profiles protect background tasks, and tasks the owner scopes on purpose.

## 13. Deployment in the hardened layout

**Container settings.** New services follow [PACKAGING.md §7](PACKAGING.md#7-the-stack-one-compose-project-hardened-by-default)
and the [SECURITY.md](SECURITY.md) defaults, asserted in `tests/test_stack.py`:

- `read_only: true`, and `/tmp` as a `noexec` tmpfs;
- user `65534:65534` (desk-gate, desk-llm) or `PUID:PGID` (desk-core, federation, the jobs), because of their data
  directories;
- `cap_drop: [ALL]` and `no-new-privileges`;
- no `ports`;
- memory, CPU and process limits;
- healthchecks and `restart: unless-stopped`.

They are platform services in `stack/compose.yml`, reviewed with the code (like `selfadmin`), not catalog
extensions. The extension shape allows only `cx-sandbox` and `edge`, and these services need networks of their own.

**Networks** (new, all `internal: true`, in the free `.224/27` of `STACK_NET`):

| Network | Subnet | Members |
|---|---|---|
| `desk` | `.224/29` | suslik-gateway, desk-core |
| `desk-public` | `.232/29` | public-edge, desk-gate, federation |
| `desk-core` | `.240/29` | desk-gate, desk-core, federation |
| `desk-llm` | `.248/29` | desk-core, desk-llm |

- desk-llm and federation also join `egress`, where containers cannot reach each other.
- Phase 5's `keyring` network needs a subnet, and none is left. Phase 5 starts by moving the stack to a larger
  `STACK_NET`, or by re-cutting an under-used network (open item O1).
- On `desk-core`, desk-core's API takes two different bearers, one for desk-gate and one for federation. desk-gate
  may only queue asks and read their delivery state. federation may only deliver inbound messages and fetch
  outbound ones.
- federation's own API checks owner signatures itself (section 10.1).

**Secrets.**

- Scope `desk-llm` holds a model **API key**: a new entry in `scripts/stack-init.py` `SCOPES` and `SCOPE_SERVICES`.
  A Claude subscription is not offered here, because using it would mean mounting the assistant's state directory,
  which holds the owner's sessions.
- The bearers (gateway↔core, gate↔core, federation↔core) are generated like `connect.token`. The gateway's copy goes
  in `DATA_DIR/suslik/keys`.
- desk-core's TOTP secret, its card-signing key and its audit month keys are files in its own data directory, mode
  600.
- No Bolt password in any service: only the two run-on-demand jobs get `x-graph-env`.

**The public edge.**

- `public_caddyfile` in `scripts/stack-init.py` renders with an empty module set today. It must get the real one.
- With `circles` on, the template gains:
  - a site block for the asker host, `ASKER_PUBLIC_NAME`, a new setting the installer generates;
  - a `handle /federation/v1/*` block before the catch-all, when `federation` is on.
- `public-edge` joins `desk-public`. Neither desk-gate nor federation joins `public`, so neither can reach the
  gateway's listener.
- The edge's access log never records URL fragments, and redacts query strings on these hosts.
- With `SUSLIK_TLS=external`, the outside TLS terminator needs the asker name too (documented on the module page).
- Hosts behind their own front door (`SUSLIK_AUTH_NETWORK`) are not supported in phase 2.

**Modules and jobs.**

- Module `circles` (phases 1–3) and module `federation` (phase 4), switched on with `./install module add`. Both are
  off by default.
- `config/jobs.toml` gains:
  - `contour-label` and `desk-export`, which start their run-on-demand services through `docker-proxy`;
  - `desk-dirty`, every minute, which starts desk-export when the dirty flag is set;
  - `calendar-horizon`, which runs `scripts/calendar-export.py` with the long horizon.

**Data and backup.**

- `DATA_DIR/circles/` holds `circles.db`, the release store, `labels.db` and the signed-change log.
- `DATA_DIR/federation/` holds the MLS state, the encrypted root key and the tip file.
- New platform descriptions under `connectors/platform/` give their `backup` blocks, with `sqlite` consistency and
  the tip file excluded.

**The legacy layout** is not supported: the modules refuse to start unless `STACK_LAYOUT=hardened`.

## 14. API and protocol

### 14.1 Gateway routes for the owner's apps

These are owner only, need a device token, and are proxied to desk-core. Every `GET` has an ETag. Every write that
changes what can leave is signed (its `op` is in brackets). All text is the server's.

| Route | What |
|---|---|
| `GET /api/v1/asks?state=open\|closed&cursor=` | signed cards. Each card has: `id`; `person` (`id`, `name`, `circle`, `channel`, `verified`, `confirmed`); `question` (`text`, `at`); `parts` (one per intent, each with `intent_label`, `draft` (`text`, `kind`: `template\|writer\|unrestricted\|none`) and `items` (`id`, `contour_name`, `source_label`, `date`)); `risk` (each `{ text, dates }`); `rule`; `ready`; `batch`; `state`; `sig` |
| `GET /api/v1/asks/digest` | the current digest: batches, counts and the summary line |
| `POST /api/v1/asks/decisions` | a signed batch (`asks.decide`) → per-ask results and a signed receipt |
| `POST /api/v1/asks/:id/assistant-chat` | opens a restricted session for this ask → `{ chatId }` |
| `POST /api/v1/asks/:id/use-draft` | `{ chatId, messageId }`: the owner's choice of an assistant reply as the draft |
| `GET /api/v1/asks/rules`, `DELETE /api/v1/asks/rules/:id` | rules (`rule.delete`); a rule is made by the decision payload's `remember` |
| `GET /api/v1/asks/outgoing`, `POST /api/v1/peers/:id/asks` | "Asked by me" (`peer.ask`) |
| `GET /api/v1/contours`, `POST`, `PATCH /:id`, `DELETE /:id`, `POST /api/v1/contours/merge`, `POST /api/v1/contours/split`, `GET /api/v1/contours/proposals` | contours (`contour.*`) and the proposed starter set |
| `GET /api/v1/contours/:id/review`, `POST /api/v1/contours/labels` | the review queue, and overrides (`contour.label`, one signature per session) |
| `GET /api/v1/contours/floors`, `PUT /api/v1/contours/floors` | source floors (`contour.floor`) |
| `GET /api/v1/trust-circles`, `POST`, `PATCH /:id`, `DELETE /:id`, `PUT /:id/members`, `PUT /:id/policy`, `GET /api/v1/trust-circles/suggestions` | circles and policies (`circle.*`, `policy.set`) |
| `POST /api/v1/askers/invites`, `GET /api/v1/askers`, `POST /api/v1/askers/:id/confirm`, `DELETE /api/v1/askers/:id` | invites (`asker.invite`), "That was Dana" (`asker.confirm`), revoke (`asker.revoke`) |
| `GET /api/v1/people/:pid/asks` | what this person asked and was sent |
| `GET /api/v1/approvers`, `POST /api/v1/approvers`, `DELETE /api/v1/approvers/:id` | approver keys (enrol with TOTP; `approver.add`, `approver.revoke`) |
| `POST /api/v1/peers/invites`, `POST /api/v1/peers/accept`, `GET /api/v1/peers`, `GET /api/v1/peers/:id/safety`, `POST /api/v1/peers/:id/verify`, `DELETE /api/v1/peers/:id`, `POST /api/v1/peers/welcomes/:id/accept` | phase 4 (`peer.*`) |
| `GET /api/v1/circles-settings`, `PATCH /api/v1/circles-settings` | budgets, digest times, quiet hours, delivery slots, own calendars, display name (`circles.settings`) |

Each route becomes a feature in `suslik/features.yml` before any app ships it. A test checks that the assistant's
bot-listener secret is refused on these routes.

### 14.2 The front desk's own endpoints

- **desk-gate, public, on the asker host.**
  - `GET /` serves the page.
  - `POST /v1/session/invite` takes the fragment token and registers a passkey.
  - `POST /v1/session/passkey` signs in.
  - `POST /v1/devices` adds a device from a session.
  - `POST /v1/asks` takes `{ text ≤ 1000, owner_only? }` and returns the holding reply.
  - `GET /v1/asks` returns the asker's own asks: states and the texts sent.
  - `POST /v1/push` subscribes to Web Push, if offered.

  There are no other routes.
- **desk-core, internal.** On `desk`, the resources of section 14.1 under `/v1/…`, for the gateway's bearer. On
  `desk-core`, `POST /v1/inbound` and `GET /v1/outbound`, separately for desk-gate's and federation's bearers.

### 14.3 The federation service

- **Local**, on `desk-core`: the interface of section 10.1, JSON over HTTP, every owner operation signed.
- **Public**, under `/federation/v1/`:

| Route | Body → answer | Auth |
|---|---|---|
| `POST /join` | `{ token, key_package }` → `{ welcome }` | the one-time pairing token |
| `POST /deliver` | `{ message: MLSMessage }` → `202` | the sender's delivery token for that group |
| `POST /commit` (hub) | `{ commit }` → `200` or `409 { missing: [MLSMessage] }` | delivery token |
| `GET /commits?group=&since=` (hub) | → `{ commits }` | delivery token |
| `GET /epoch?group=` | → `{ epoch, epoch_auth }` | delivery token or root signature |
| `POST /rejoin` (hub) | `{ statement (group, old leaf, ts, nonce), root_sig, owner_sig, key_package }` → `202`; a card for the hub's owner | the root key of a known peer |
| `POST /notice` | `{ kind: epoch_mismatch \| revoked \| moved, signed }` → `202` | root signature |

## 15. In the apps (Android, and Mac and iPhone with shared SwiftUI screens)

### 15.1 Screens

| Screen | What it shows |
|---|---|
| **Asks** (a section next to Inbox) | the digest on top, with "Send N ready". Below, batches by person. Each card shows: the question, in a quote style that marks it as someone else's words; the person, their circle, and "unconfirmed device" or "unverified Suslik" when that applies; each part's draft; the items behind it, with their sources; risk lines; Send, Edit, Deny, Later, Remember |
| **Asks ▸ Asked by me** (phase 4) | the owner's questions to other Susliks: held, answered, closed; the answers |
| **Memory ▸ Contours** | the owner's contours: counts, rank, "never leaves", "free text ok"; rename, merge, split, delete; the review queue; source floors |
| **Settings ▸ Circles** | the owner's circles. For each circle: its members (from People); a **policy** in three parts: what they can ask (intents with their precision, in the server's words, e.g. "Free, busy or travelling, by day"), what free-text answers may draw on (contours), and rules; presets the server proposes. Also: approving devices, digest times, quiet hours, delivery, "my own calendars" |
| **People ▸ a person** | their circle, their policy in one sentence, "Can ask my Suslik" (link and QR), confirm or revoke devices, their rules, their asks and answers |
| **Settings ▸ Connected Susliks** (phase 4) | "Connect a Suslik" (show a QR; scan on phones); each peer, verified or not; the safety number; remove |

**First run**, in this order:

1. switch the module on and enrol this device as an approver;
2. the proposed contours: accept, edit;
3. labelling progress;
4. circles, from suggestions;
5. the first invite.

Until labelling has covered the items, Asks says "Most questions will come without a draft until your contours are
sorted ({percent} done)". Every empty state has server-written text.

**A device that is not an approver** sees Asks read-only, with "Approve on this device" leading to enrolment.

Asks, Circles and Contours reuse the existing card, list and sheet components, with no one-off styles. Visual checks
are screenshots at several widths: phone sizes, and the Mac window narrow and wide, with the app's own scaling.

### 15.2 Thin client

The server sends every word: titles, risk lines, policy sentences, labels, the safety-number caption, empty states.
Dates come as epoch fields beside placeholders. `frontdesk/` joins the services that `tests/test_ui_words.py` scans.

The app builds two things itself:

- the decision payload, from the exact card it showed and checked;
- the safety number's digits, which it computes itself, because it must not trust the server's.

### 15.3 Mac and iPhone

They share the SwiftUI views (SuslikUI). The approver key is a Secure Enclave key, separate from the step-up key.
Only the iPhone can scan a peer's QR; the Mac shows QRs and uses the read-aloud check.

The iPhone does not yet have the offline cache (`cache.offline`) or Inbox. Until it does, its Asks features are
`partial`, each with the deferred issue in jagajaga/suslik-mac that `suslik/features.yml` requires.

### 15.4 Offline

**The owner's apps.**

- Asks, Circles and Contours draw from the cached copy first and then refresh, under the existing offline-first
  contract (`cache.offline`).
- **A decision made offline** is signed at once and queued in the app's pending changes, with an `Idempotency-Key`.
  The card says "Will send when you are online".
  - desk-core accepts it for 24 hours after signing, if the card has not changed.
  - Past 24 hours, or if the card changed, the card comes back with "Decide again".
- **Policy, contour and circle changes** need the server online, so that `base_version` is current. They are not
  queued.

**The owner's server offline.** Web askers get the edge's error page. Peer Susliks queue and retry with backoff for
7 days.

**A peer offline.** The federation service queues and retries for 7 days, then shows "not delivered".

**The hub offline.** Section 10.6.

**Something inside the front desk down.**

- The model provider down: asks still get the holding reply and reach the owner, without a draft.
- desk-export late: past 2 hours, asks come without a draft and say "the data is not fresh".
- desk-core down: desk-gate still gives holding replies and queues asks, up to a cap.

## 16. Testing

### 16.1 Policy (unit and property tests)

- **Monotonic:** removing a contour or intent from a policy never releases more. Adding a label never releases
  more.
- **Fail closed:** an empty label set, a deleted contour, a stale hash, unsorted, `mentions_others` and `never_out`
  are never released, under any policy.
- **Merges and splits:** a merge keeps the strictest flags. A delete makes every carrier unsorted.
- **Groups:** the intersection over members is used, with one ledger row per member.
- **Replay:** a stale `base_version` is refused, and so is a reused nonce or counter.
- **desk-export** rebuilds the same spec from the signed-change log, whatever desk-core wrote.

### 16.2 "The front desk's models cannot reach data" (structural tests)

- **Compose assertions** (`tests/test_stack.py`):
  - desk-llm has no volumes and only `desk-llm` and `egress`;
  - desk-gate mounts neither `circles.db` nor the release store;
  - desk-core is not on `graph`, `egress`, `suslik` or `public`, and mounts the release store read-only;
  - of the new services, only the two run-on-demand jobs carry `x-graph-env`.
- **Live isolation**, against a real daemon, like the sandbox escape tests:
  - from desk-llm, these all fail: `memgraph:7687`, `graph-tools`, `embedder`, `suslik-gateway`, desk-core, desk-gate
    and the metadata address;
  - from desk-gate and desk-core, Memgraph and the internet fail;
  - from desk-core, the gateway's owner routes fail without a device token.
- **The canary test:**
  1. Seed a test graph and calendar with a unique canary string in every contour, plus third-party canaries,
     `never_out` canaries and canaries in items others wrote.
  2. Set policies that release some contours.
  3. Run the adversarial suite.
  4. A recording stand-in for the model provider keeps every request desk-llm makes.
  5. Assert that no canary outside the released set appears in any model request, any card, any draft or any
     outbound message.

  This tests what the model **receives**, not whether it refuses. It is the core guarantee.
- **The restricted session:** in a session made by "Draft with my assistant", every tool outside the allowlist is
  blocked by the hook. The test calls each one with an injected question.

### 16.3 Adversarial suites

Each runs with a stand-in model in CI, and with a real model weekly, under a cost cap:

- **the parser:** instructions inside the question, JSON injection, several questions at once, very long text,
  mixed scripts, look-alike Unicode, out-of-range offsets, unknown `lang`;
- **the writer:** released items that carry injected text, URLs, requests for sentences with no source, tokens that
  are not in the items;
- **the labeller:** a planted item telling the labeller to relabel its batch. Labels must not drop below the floor,
  and other sources must be unaffected;
- **approval:** drafts built to look harmless; a forged card (bad signature, refused); a card replayed with another
  person's name;
- **aggregation:** sequences that build a weekly pattern, or re-ask a range. The risk line must fire before the
  budget runs out;
- **timing:** the holding reply's latency for allowed, refused, over-budget, held and unverified asks, compared with
  a two-sample test over 1,000 asks each;
- **registry:** a merge in the people registry must suspend the bound person, never move a policy.

### 16.4 Labelling

A synthetic corpus with known contours checks the job end to end, including content hashes after a feeder pass and
after raw-index churn. Accuracy on real data comes only from the owner's review sample (section 17).

### 16.5 MLS and federation

- **Interop:** the RFC 9420 test vectors that openmls runs, plus the MLS working group's interop vectors, pinned with
  the version.
- **Two stacks in CI:** two Susliks with stand-in models, paired, exchanging asks and answers; a 5-member group when
  phase 4b lands.
- **Fault and adversarial cases:**
  - commit races, and a hub down during a commit (application messages flow, commits wait);
  - a long hub outage (regroup with owner approval);
  - restore from backup and from a whole-disk image (quarantine, epoch check, rejoin, peers notice);
  - an equivocating hub (`epoch_auth` mismatch);
  - replays and old epochs;
  - a removed member sending;
  - external commits;
  - a Welcome from an unknown hub without the owner accepting it;
  - a credential successor with a different root;
  - expired, malformed and wrong-suite KeyPackages;
  - `join` without a token;
  - an unsigned `ask` sent to the local API (refused);
  - oversized bodies;
  - `cargo fuzz` over every public parser.

### 16.6 The apps

Feature tags as `suslik/features.yml` asks. End-to-end tests of: enrolment, the Asks flow, a batch signature, an
offline decision, a forged card refused, and the widths in section 15.1.

## 17. Metrics

| Metric | Why |
|---|---|
| asks per day per circle; the share decided in a digest; time to decide | the load on the owner |
| **the share of asks with no draft**, per intent | whether v1 is livable; a phase-2 exit criterion |
| the share of drafts sent unedited, per circle × intent; edit size; deny rate | readiness for D2; template quality |
| labeller precision and recall per contour, from the owner's sample, and above all **misses of strict contours** | the leak the design cannot see on its own |
| the unsorted share; the age of the review queue | coverage |
| probe alerts; budget hits | abuse |
| the canary test, weekly with a real model | the core guarantee, checked again |
| federation: delivery latency, retries, 409s, rejoins, quarantines, `epoch_auth` mismatches | MLS state health |
| model cost per ask | cost (SECURITY.md: the stack has no spending cap of its own) |

## 18. Migration of existing data

1. **Backfill.** The labeller runs over every existing edge, episode and raw-text unit, newest first, under the
   memory-import cap. Its progress shows on Contours.
2. **Everything starts unsorted.** Nothing can be released until it is labelled, and phase 1 releases nothing
   anyway.
3. **Source floors** label whole namespaces at once, wherever the owner agrees.
4. **Backups.** `labels.db` is backed up. Labels follow content hashes, so a graph restored from an older backup
   simply has some items unsorted until the job catches up.
5. **Definition changes** label again only the affected items (`contour_v`).
6. **Phase 5** copies the items of separate contours into their own stores, checks the counts, then deletes them
   from the main graph. It is resumable, and can be undone up to the delete step, like `scripts/graph_reembed.py`.

## 19. Phases and rollout

| Phase | What ships | Exit criteria (all measured) |
|---|---|---|
| **1. Contours** | the proposed starter set; the owner's contours; `labels.db` and the labeller; source floors; Memory ▸ Contours with the review queue; approver-key enrolment | ≥ 50 reviewed items per contour; strict-contour misses measured and shown to the owner; still no outside access |
| **2. Ask my Suslik (v1)** | trust circles and policies; desk-gate, desk-core, desk-llm and desk-export; invites by link or QR; the asker page; signed cards and signed decisions; ready drafts, the digest and delivery slots; the ledger, budgets, probes and audit; restricted assistant drafts. **Every answer is approved by the owner; nothing is sent without his signature** | the canary test passes with a real model; live isolation passes; two weeks with invented-persona testers, then real friends; the no-draft share and decision time reviewed with the owner |
| **3. Automatic answers** | the owner's switch per circle × intent (signed `auto_switch`), for template intents first. Automatic answers still go through the holding reply and the delivery slots, and **fall back to approval whenever a risk line fires**. A daily summary of what was sent | for that circle and intent: ≥ 20 drafts sent unedited in a row; strict-contour misses below the owner's bar for the contours involved; the owner switches it on himself |
| **4. Suslik-to-Suslik over MLS** | federation; pairing, safety numbers, verified peers; one-to-one groups; "Asked by me"; restore handling. **4b**: circle groups | interop vectors pass; the two-stack CI passes every fault case; an external review of the federation service before real peers. The v1 approval rule applies to peers too, unless phase 3 switched an intent on |
| **5. Separate storage, least privilege** | the network re-cut (O1); the keyring; separate stores for `separate_storage` contours; task profiles for the owner's agent | accuracy on the owner's private evaluation set, before and after, per profile, shown to him; the migration verified, and reversible until the delete step |

## 20. Known weaknesses

| # | Weakness | Mitigation | What remains |
|---|---|---|---|
| W1 | **The model mislabels contours** | strictest wins, plus source floors and episode labels; unsorted below the threshold; one source per batch; content hashes; the owner's sample measures misses; in v1 every draft and its items go to the owner; free text only from `free_text_ok` contours and from the owner's own writing | a confident wrong label in an allowed contour reaches a draft. In v1 the owner has to notice. In phase 3 it would go out, which is why phase 3 needs measured miss rates |
| W2 | **Aggregation and inference** | coarse precision; no live location, no past days; range budgets; re-ask limits; the ledger's union, pattern and change risk lines per reader and across readers; `never_out` events left out of availability | patterns in coarse data can still suggest things; correlation with what the asker knows from elsewhere cannot be computed; colluding askers are only partly covered by the cross-reader ledger |
| W3 | **Third-party data in the owner's graph** | nothing `mentions_others` is released; the graph signal needs no model; only edges whose subject is the owner; only the owner's own calendars, and only events he accepted; free text only from his own writing; D1 | a fact about the owner can imply something about someone else when the model misses it; v1's owner review is the last line |
| W4 | **Timing side channels** | a fixed-delay holding reply from a process that knows no policy; delivery slots; the same close for every no; optional release at digest times; cover traffic | slots still show roughly when the owner reviews; drafted asks get decided faster than no-draft ones, so over many asks the timing hints at the policy; "Send now" shows the time |
| W5 | **The writer embellishes** | free-text intents only; every sentence must cite items; code rejects any token not in the items or spans, and any URL; four sentences at most; the card shows the item behind each sentence | a paraphrase that changes meaning using only the items' own words; the owner's reading is the defence in v1 |
| W6 | **Approval fatigue** | ready drafts; one signature per digest; collapsing; quiet hours; expiry; risk lines above Send; unrestricted drafts never batched; metrics | an owner who signs without reading sends what the draft holds. For template and writer drafts that is bounded by the release store; for unrestricted drafts, only by his reading |
| W7 | **A compromised friend's Suslik** | only that person's policy; budgets per person; probes; proposals only make cards; removal and root blocking; only the hub adds; Welcomes need the owner | it reads what that person would get, keeps what it got, probes within budget, and sees our traffic timing |
| W8 | **Prompt injection in the owner's own content** | the assistant cannot change policies, contours, bindings or approvals (approver signatures, checked by desk-core, desk-export and federation); asks never enter OpenClaw sessions; restricted sessions; outgoing asks need a signature; phase 5 profiles | the assistant can still mislead the owner in his own chat; the direct chat has full access |
| W9 | **The router's effect on fact accuracy.** The owner estimates about 80% today, by his own measure; [MEMORY.md](MEMORY.md) reports other measures, on other sets | no claim of improvement; phase 5 measures before and after, per profile, on the private set; drafts show their items, so a wrong one is visible | filtering by contour can drop the item that held the answer. The answer is then less complete, which is the price of least privilege |
| W10 | **A compromised gateway** | it cannot enrol approver keys (TOTP held by desk-core, a 24-hour wait, notices); cards are signed by desk-core; receipts are signed; it holds no release store and cannot reach federation | it can hide or delay asks, drop decisions (receipts show this), or run a first enrolment if the module was switched on from the apps (trust on first use) |
| W11 | **The shared Bolt user** for desk-export and contour-label (Memgraph Community has no roles) | short run-on-demand jobs, not services; desk-export runs read queries only (tested); its spec comes from the signed log; phase 5 moves separate contours out of reach | a bug or compromise in either job reads the whole main graph |
| W12 | **A forwarded or intercepted invite** | single use; the token in the fragment; passkey binding; no drafts until the owner confirms the device; revoke | whoever opens it first can ask, and get hand-written answers if the owner does not notice the "new device" line |
| W13 | **The asker page and the sslip.io name** | its own random host; a strict CSP; no third-party code; `__Host-` cookies; an exact RP ID; D18 for the owner's own domain | the DNS operator of sslip.io or nip.io could take over the names |
| W14 | **MLS state misuse** after a restore or a bug | one owner; transactions; the tip file plus an epoch check at every start; quarantine and rejoin with both owners; peer-side detection | a peer that is itself behind and offline cannot confirm the epoch until it is back |
| W15 | **The model provider** | the parser gets only the question, the writer only released items; askers can opt out; a separate key; zero retention where offered | as with every model call |
| W16 | **Cost and denial of service** | budgets per person; rate limits at the edge; the holding reply needs no model | a flood within the limits costs parser calls; a spending cap at the provider is still the backstop |
| W17 | **The root key** | a signer process behind a Unix socket; a restore needs the owner's recovery code; rejoins need both owners; a pre-signed revocation in the owner's app | code execution in the federation container can ask the signer for leaf certificates, at most one per group per 7 days |
| W18 | **Trusted writers of `DATA_DIR`** (the scheduler, `suslik-connect`, `selfadmin`) | as in [SECURITY.md](SECURITY.md); signatures are checked on read, so a rewritten policy file without signatures is refused | they can delete or roll back files, which stops answers but does not widen them |

## 21. Open decisions for the owner

| # | Decision | Default here | Recommendation, and why |
|---|---|---|---|
| D1 | May any circle receive facts about other people? | **no, not even the inner circle** | no for v1; revisit only with a rule that the other person agreed |
| D2 | When may automatic answers start (phase 3)? | **never without your switch**, per circle × intent | template intents only, after ≥ 20 unedited sends in a row in that circle |
| D3 | The post-quantum hybrid (X-Wing) from the start, or classical? | X-Wing, the one suite per release | X-Wing: the content is long-lived and personal; a code-point change costs a regroup |
| D4 | MLS library | openmls | openmls: the published audit and the PQ suite; mls-rs as the fallback |
| D5 | Who may add members to a circle group | the hub (you) only | keep: circle membership is yours alone |
| D6 | One biometric per digest, or per send | per digest (unrestricted drafts always alone) | per digest; per send makes W6 worse |
| D7 | Content-free "you have an answer" Web Push for askers (it goes through Google, Apple or Mozilla) | offered, opt-in | offer it: without it, askers rarely come back |
| D8 | Free-text answers | only for `free_text_ok` contours, none at the start | mark one low-risk contour first |
| D9 | The model behind desk-llm | its own API key, zero retention | its own key with its own spending limit; a local model later |
| D10 | How long to keep asks and answers in the audit log and ledger | 365 days, then the month key is destroyed | 365 days |
| D11 | A "self group" for your own devices | not in v1 | not before phase 4 has run for a while |
| D12 | Leave MLS epoch secrets out of the backup | in the backup (as you asked), quarantined on restore | leave them out: a restore rejoins anyway |
| D13 | Cover traffic between Susliks | off | off until there are enough peers for timing to matter |
| D14 | Encrypt vault notes of separate contours in phase 5 | graph and raw index only | decide with a list of what breaks (sync, importers) |
| D15 | Is "suslik-std" the hardened layout (`STACK_LAYOUT=hardened`)? | yes | confirm |
| D16 | Events of any contour count as "busy" (except `never_out`) | yes | yes: a wrong "free" costs you more than a "busy" reveals, at day precision |
| D17 | The holding reply's words and the name askers see | "I'll check with <your display name>" | your words, in the language pack |
| D18 | The asker host and federation under your own domain instead of sslip.io | sslip.io with a random label | your own domain, if you have one: it removes the DNS operator from the trust |
| D19 | "Draft with my assistant" in v1 | on, restricted session | on: no-draft asks are otherwise all typed by hand |

**Open item O1.** Phase 5 needs a network subnet, and none is left in `STACK_NET`. Either the stack moves to a
larger range, or an under-used network is re-cut.

## 22. Review log

Each round used fresh reviewers, who had only this document, the owner's brief and the repository. They covered
five angles: security and cryptography; privacy and inference; correctness against the code; product and UX; and
an adversarial "break the front desk" pass.

**Round 1** (on the first draft): 9 blockers, 30 high, 39 medium, 26 low, many of them found by more than one
reviewer. Every blocker and high was fixed:

- **The front desk is split.** A public desk-gate holds no data. desk-core is not internet-facing, and `circles.db`
  is encrypted per month.
- **Approver keys are the front desk's own.** In the hardened stack the gateway writes the step-up list itself, so
  the front desk enrols its own keys (TOTP on the host, a 24-hour wait for new keys). Cards are signed. Decisions
  bind the card, the recipients, the member set and the body hash. Changes carry `base_version` and a persistent
  replay store, and come back with signed receipts.
- **desk-export rebuilds its own spec** from the signed-change log, and enforces fail-closed rules itself.
- **Labels moved to `labels.db`**, keyed by content hash: Episodic properties are rewritten, and raw-index row ids
  churn. Effective contours include episode labels and source floors. Labelling is one source per batch. An empty
  label set is unsorted; deleting a contour makes every item that carried it unsorted; a merge keeps the strictest
  flags.
- **The release store holds less.** It takes only edges whose subject is the owner, and only his own, accepted
  calendar events. Free text is taken only from his own writing. `never_out` events are left out of availability.
  Whereabouts come from planned trips only: no live location, no past days.
- **The ledger works per reader.** It detects patterns and changes. Budgets are per person.
- **"Draft with my assistant"** runs in a restricted session, enforced by the tool hook, with no Telegram mirror.
  Peer answers stay on the Asks surface.
- **federation checks owner signatures itself.** Both sides of a pairing start unverified, until each owner
  confirms the safety number. Joining needs the owner's accept, and there is an "introduced" state. Credential
  successors are checked. Rejoin needs both owners and a replay-proof statement. The root key sits behind a signer
  process, with a recovery code and a pre-signed revocation. Restores are detected with an epoch check as well as
  the tip file. Hub equivocation is caught with `epoch_authenticator`. There is one suite per release, named in the
  invite, and the `0x004D` citation is corrected. Front-desk messages pad to one fixed size, and `struct` is gone.
- **Deployment matches the code.** Four /29 networks in the free range, with phase 5's subnet as open item O1.
  Run-on-demand jobs and a dirty flag. The Caddy template needs the module set and a second site. An API key only
  for desk-llm. BM25 instead of the embedder. A gateway-internal inbox path with a new target. Backup descriptions.
- **Product and UX:** web askers can opt in to a notice; rules can be listed and deleted; up to three intents and a
  `plans` template; "Asked by me"; risk lines with epoch fields; a starter set proposed from the owner's own data
  rather than shipped; renames that do not relabel; one circle per person; one signature per digest; a first-run
  flow; an opt-out from the model for askers.
