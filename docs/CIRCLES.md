# Circles: contours, trust circles, the front desk and Suslik-to-Suslik

**Status: design, not built.** Written for the owner's review. Nothing here exists in the code yet unless a sentence
says "today". Paths in backticks are files of this repository that exist now; new code is named *new*, in plain
text. Every person, place and company in the examples is invented.

## 0. Summary

People outside should be able to ask the owner's Suslik a question and get an answer that fits how much the owner
trusts them, without the owner being reachable at that moment. For example, Dana asks "what is Alex doing in
January?".

A friend's objection shapes the whole design: "any AI with access to data can sooner or later be talked into giving
it away". So nothing here relies on a model refusing. The rule:

**Every model that reads an outsider's words either holds no more of the owner's data than that outsider may
receive, or has no way to send anything anywhere except as text the owner reads and signs.**

Deterministic code, separate containers, and signatures that are checked by every process that releases anything
enforce this. Prompts do not.

| Part | What it is |
|---|---|
| **Contours** | the owner's own sensitivity labels on his data. Each owner makes his own: Suslik proposes a starter set from his own data, and he edits, merges, splits or deletes it. Every fact gets one or more labels, and the strictest wins |
| **Trust circles** | groups of people the owner sets. Each has a policy: which contours, which kinds of question, and how precise an answer may be |
| **Front desk** | the only thing outsiders talk to. A public **desk gate** relays and holds no data. An internal **desk core** holds the policy and reads only a pre-filtered *release store*. One model with no data access turns a question into closed intents; another model sees only facts the owner has approved for quoting |
| **Approval (v1)** | in v1, **every** answer is a draft the owner approves (Send, Edit, Deny), signed by an approver key on his device, before anything leaves. Approvals can widen a person's policy so that later drafts come ready, but nothing is sent without a signature. Answering without approval is a later phase, switched on by the owner per circle and kind of question |
| **Suslik-to-Suslik** | **MLS (RFC 9420)** between servers. A one-to-one link is a 2-member group; a circle can be a larger group. Each group's *hub* is the Suslik that created it, after the IETF MIMI drafts |
| **Phases** | (1) contours and a review page; (2) "Ask my Suslik" by link or QR, every answer approved; (3) automatic answers by the owner's switch; (4) Suslik-to-Suslik over MLS; (5) per-contour keys and separate storage, and least privilege for the owner's own agent |

## 1. Goals, non-goals, rules

**Goals**

- An outsider can ask and get an answer that fits his circle. In v1, every answer is approved by the owner.
- What leaves the server is bounded by code, keys and mounts the owner can check, never by a model behaving well.
- Contours are personal. No code assumes a list of contours, their names, their number or their order.
- Suslik-to-Suslik needs no central server and survives either side being offline.

**Non-goals**

- Answering about other people. v1 releases facts **about the owner only**, to every circle, the inner one
  included (D1).
- Hiding anything from the server's root. [SECURITY.md](SECURITY.md) says root has everything; that stays true.
- Making extracted facts more accurate. Section 20 (W9) says how to measure this design's effect on accuracy. No
  improvement is claimed.

**Rules carried over**

- **No vocabularies** ([NO_VOCABULARIES.md](NO_VOCABULARIES.md)). No code matches contour names or question words,
  and no list of contour names ships anywhere: not in code, not in settings. Contours are owner data, referred to by
  id.
  - The starter set is proposed by a model from the owner's own data. The prompt explains what a contour is;
    prompts are allowed.
  - The labeller gets only the owner's names and descriptions. Giving a model category names is what
    `suslik/src/memory-gate.js` does today; adding descriptions is new here.
  - Intent ids are protocol identifiers.
- **Thin clients.** The server writes the words the apps show. Dates go out as epoch fields next to placeholders,
  never formatted into a sentence (`tests/test_ui_words.py`, `suslik/test/ui-words.test.js`). The apps stay
  offline-first: cached copy first, then refresh. Section 15.2 lists the deliberate exceptions, which are security
  states the gateway must not be able to reword, and the signed draft.
- **Every app has every feature** (`suslik/features.yml`), or the gap has a deferred issue.

## 2. Terms

| Term | Meaning |
|---|---|
| owner | the person whose Suslik it is |
| asker | someone outside who asks: a person with a link the owner sent, or another Suslik; bound to a *person* the front desk keeps (section 6.1) |
| contour | one of the owner's sensitivity labels: an id plus his own name, description and flags |
| item | something that can carry contours: a graph fact (`RELATES_TO` edge), an episode (`Episodic`), a raw-text unit, a calendar event |
| quotable | an item the owner has read and marked "may be quoted", bound to its content hash; the only free text that can be released (section 7.4) |
| trust circle | an owner-set group of people with one policy. In code `trust_circle`, never `circle` |
| policy | per circle (and per-person widenings): allowed contours, allowed intents, and a precision level per intent |
| intent | a value of the closed schema the parser outputs (section 6.3) |
| release store | the only owner data the desk core reads: future availability and trips and quotable items, filtered and coarsened (section 7.4) |
| approver key | a device key whose enrolment chains back to an anchor the host wrote (section 8.2); it signs decisions and changes |
| signed-change log | the hash chain of every owner-signed change; everything that releases anything replays it |
| hub | the Suslik that created an MLS group; it orders the group's commits and relays its messages |

**Naming clashes**

- "Circles" already exists in graph-tools as groups of people found by Louvain clustering: `circles` in
  `graph-tools/engine.py`, the `circles` MCP tool in `graph-tools/server.py`, and their names in the gateway's
  `suslik/src/circle-names.js`. These *detected social circles* can be suggestions for trust circles. They are never
  the same object.
- [modules/suslik.md](modules/suslik.md) uses "front door" for an outside auth gateway. The front desk is
  unrelated.

## 3. What exists today

| Today | Where | Used here |
|---|---|---|
| One owner account (`users.role='owner'`, id 1) plus test accounts. There is no guest principal | `suslik/src/auth.js`, `suslik/src/server.js` | askers are a new principal, kept out of the gateway's `users` and `devices` |
| Pairing by one-time code and QR (`/pair`, `suslik://pair`), with a landing page that hands over to the app | `suslik/src/pairing.js` | the invite and peer-pairing link patterns |
| Step-up signed requests: a P-256 key the OS releases only after a biometric or passcode check. Nonces are kept in memory and are good for 5 minutes. **In the hardened stack, the gateway itself holds the device list and the TOTP secret** (`LocalPanel`) | `suslik/src/secrets.js`, `suslik/src/connect.js`, `suslik/src/main.js`, [API.md "Step-up"](../suslik/docs/API.md#step-up-one-device-key-a-fresh-confirmation-for-every-change) | the same OS facility for a **separate approver key**. The gateway's list cannot authorise anything that leaves, because a hijacked gateway can enrol into it (section 8.2) |
| Cards: an answer flows back into the chat's OpenClaw session as a prompt | `suslik/src/cards.js` (`answerPrompt`), `suslik/openclaw-plugin/suslik-cards/index.js` | **not** used for asks (section 8.1) |
| Payments: the owner approves with a `confirm` card, and selfadmin reads the gateway's SQLite read-only to check the tap | `selfadmin/payments.py` | precedent for "the executor checks the approval itself". The front desk goes further and checks a signature from a key the gateway cannot enrol |
| The inbox: items come from the bot listener and from the gateway's own internal `notify` path (connections, add-ons), sharing one limit of 6 a minute and 40 an hour. Targets are checked by `TARGET` | `suslik/src/inbox.js`, `suslik/src/main.js` | an `asks` item through the internal path, with a dedupe key per digest, its own limit, and a new `suslik://asks` target |
| Content-free push (FCM, APNs) | `suslik/src/push.js` | the same, with a new kind `asks` that opens Asks directly, not through Inbox (section 15.3) |
| The Telegram mirror copies every owner chat; it has one global switch | `suslik/src/telegram-mirror.js` | a per-chat "never mirror" flag for restricted sessions |
| The memory gate: a model judges whether a save is sensitive, and fails closed | `suslik/src/memory-gate.js` | the pattern the labeller follows |
| `before_tool_call` hooks block tools per session (the memory gate; Mac tools for owner chats only). They block; they do not rewrite parameters | `suslik/openclaw-plugin/suslik-cards/index.js` | the allowlist for restricted sessions (section 8.3) |
| Session keys: chats get `draft:…` and then OpenClaw keys; sub-agents get `agent:<id>:subagent:<uuid>`; the mirror picks a topic key unless a key is passed explicitly | `suslik/src/bridge.js`, `suslik/src/background.js` | restricted sessions pass an explicit key and may not spawn sub-agents |
| Memgraph Community: no roles, no label-based access, one database, **one Bolt user for every graph service** (`x-graph-env`) | [MEMGRAPH.md](MEMGRAPH.md), `graphiti/memgraph/graphiti_memgraph/driver.py`, `stack/compose.yml` | the front desk never gets the Bolt user; run-on-demand jobs do |
| Graphiti saves episodes with a literal property map, so extra `Episodic` properties are lost. Edges keep our own properties (`past_by`, `date_ok`, `consolidated_into`) | `graph-tools/past_plans.py`, `graphiti-feeder/consolidate.py` | labels live in a side store, keyed by content (section 5.2) |
| Raw-text units are numbered rows, deleted and re-inserted when a file changes, in a volume that is not backed up | `graph-tools/rawindex.py`, `stack/compose.yml` | labels keyed by path, unit and hash |
| graph-tools has no egress (it is on `graph` and `suslik` only), and its HTTP routes have no auth of their own; the gateway gates them owner-only | `graph-tools/server.py`, `suslik/src/graphs.js` | the restricted session's tools, and the owner's review queue (section 5.6) |
| Namespaces (`group_id`) per source: `tg_…`, `wa_…`, `gmail_…`, `notes_…`, `meetings`, `location`, `cx_…`, `main` | `scripts/sources.py`, the feeders | per-source floors (section 5.4) |
| The owner's `canonical_id='owner'`; `person_id` from the people registry | `graph-tools/identity.py`, `graph-tools/link_people.py` | the "about the owner only" filter |
| The people registry merges on its own (a shared identifier) and is written by the assistant's skill. It lives under `OPENCLAW_CONFIG_DIR`, mounted by graph-tools, meeting-sync and the assistant | `openclaw/skills/people-registry/people_registry.py` | the front desk keeps its **own** asker-to-person binding (section 6.1) |
| Calendar: an hourly export of every non-generated calendar of every account, shared and subscribed included. `data/calendar-upcoming.jsonl` (`--upcoming-days`, default 7) is written to a fixed path; `self_response` is set only on upcoming events; calendars are named by display name | `scripts/calendar-export.py` | new fields and an output flag (section 7.4) |
| The assistant mounts the vault read-write (only `Telegram/` is read-only) | `stack/compose.yml` | no folder proves who wrote a note, so free text is released only from items the owner marked quotable |
| The hardened layout, which other places in the repository call the "standard layout": split internal networks, per-service secrets, `cap_drop`, `no-new-privileges`. Every network has its own subnet inside `STACK_NET`; only `.224/27` is free | [PACKAGING.md §7](PACKAGING.md#7-the-stack-one-compose-project-hardened-by-default), `scripts/stack-init.py`, `tests/test_stack.py` | four new /29 networks (section 13) |
| The public edge: `public-edge`, rendered from `stack/public/Caddyfile.tmpl` by `public_caddyfile`. That function is called from `scripts/stack-init.py` (only when module `suslik` is on) and `scripts/setup_boot.py`, with an empty module set, and emits one site | `scripts/stack-init.py`, `scripts/setup_boot.py` | the module set, and a second site for the asker host (section 13) |
| Backups follow each platform description's `backup` block (`stores`, `exclude`, `consistency`) | `connectors/platform/*/connector.json`, `scripts/backup.py`, [modules/backup.md](modules/backup.md) | new descriptions for `circles` and `federation` |
| Owner modules can hide MCP tools from the assistant (`hideTools`) | [modules/owner-modules.md](modules/owner-modules.md) | precedent for per-task tool limits |

**"suslik-std".** The brief asks for the hardened "suslik-std" layout. That name appears nowhere in the repository.
This spec takes it to mean the hardened layout (`STACK_LAYOUT=hardened`), which the repository also calls the
"standard layout" and which is the only layout `./install` makes. D15 asks the owner to confirm.

**Trusted writers of `DATA_DIR`.** The scheduler and `suslik-connect` mount `DATA_DIR` read-write; `selfadmin`
mounts its `home` part ([SECURITY.md "The scheduler"](SECURITY.md#the-scheduler)). Anything with that access can
delete or roll back the files this design keeps, so those services are inside its trust boundary. Section 8.2
limits what a rollback can do. The assistant does not mount `DATA_DIR`.

## 4. Architecture

```mermaid
flowchart LR
  web["asker's browser"] -->|HTTPS, asker host| pe["public-edge"]
  peer["friend's Suslik"] -->|HTTPS /federation/v1| pe
  pe --> gate["desk-gate<br/>(relay, holding replies)"]
  pe --> fed["federation<br/>(MLS, Rust)"]
  fed --- sig["fed-signer<br/>(root key, no network)"]
  gate <--> core["desk-core<br/>(policy, cards, ledger)"]
  fed <--> core
  core <--> llm["desk-llm<br/>(no data, no mounts)"]
  llm --> mp["model provider"]
  core --- rs[("release store<br/>read-only")]
  ex["desk-export<br/>(run on demand)"] -->|writes| rs
  ex --> mg[("Memgraph")]
  lab["contour-label<br/>(run on demand)"] --> mg
  sg["suslik-gateway"] <-->|signed cards and decisions| core
  apps["owner's apps"] --> sg
```

| Component | Code (new) | How it runs | Networks | Holds and mounts |
|---|---|---|---|---|
| **contour-label** | a feeder-style job beside `graphiti-feeder/` | run-on-demand service, profile `feeder`, started by the scheduler through `docker-proxy` | `graph`, `egress` | Bolt (`x-graph-env`), the extraction model key. Writes `labels/` |
| **desk-export** | `frontdesk/` (Python), export entry point | run-on-demand service, profile `jobs` | `graph` | Bolt, used only for read queries. Mounts read-only: the vault, the calendar sidecar, the people registry, `log/` and `anchor/`. Writes `release/` |
| **desk-gate** | `frontdesk/`, gate entry point | service, module `circles` | `desk-public`, `desk-core` | a small queue directory. Mounts read-only: `anchor/` (with desk-core's public keys) and the approver chain in `log/` only. **No release store, no `circles.db`, no change log, no passkey secrets** |
| **desk-core** | `frontdesk/`, core entry point | service, module `circles` | `desk`, `desk-core`, `desk-llm` | `core/` (`circles.db`: policies, bindings, asks, ledger, the passkey credential store), its card and session signing keys. Mounts read-only: `release/`, `anchor/` |
| **desk-llm** | `frontdesk/`, model entry point | service, module `circles` | `desk-llm`, `egress` | an API key in its own scope. **No mounts, no database** |
| **federation** | `federation/` (Rust, openmls) | service, module `federation` (phase 4) | `desk-public`, `desk`, `egress` | MLS state. Mounts read-only: `anchor/` and `log/` |
| **fed-signer** | `federation/`, signer entry point | service, module `federation` | **none** (`network_mode: none`); a Unix socket on a volume shared with federation only | the root key, under its own UID |
| **keyring** (phase 5) | `keyring/` | service | its own network (open item O1) | per-contour key-encryption keys (section 11) |

Under `DATA_DIR/circles/`, each directory has exactly one writer. A directory mount lets a renamed file show
through, where a single-file mount would keep the old inode.

| Directory | Written by |
|---|---|
| `anchor/` | the host installer, and nothing else |
| `log/` | desk-core: two hash chains, `approvers` (approver keys, and in phase 3 the `auto_switch` records that authorise release) and `changes` (everything else) |
| `core/` | desk-core |
| `release/` | desk-export |
| `labels/` | contour-label |
| `queue/` | desk-gate |

The gateway gains owner routes that proxy to desk-core, the way `suslik/src/meetings-proxy.js` proxies the meetings
server: owner only, behind `requireDevice`. The assistant holds the bot-listener secret, not a device token, so it
cannot use them; a test pins this.

The gateway holds no release store, sees no MLS state, and **cannot approve or enrol**: approver keys chain back to
an anchor the host wrote. Every process that releases anything (desk-gate, federation) checks the owner's signature
itself.

## 5. Contours (personal to each owner)

### 5.1 Data model

Definitions live in `circles.db`. Every change to them is a record in the signed-change log (section 8.2).

```
contour(
  id TEXT PRIMARY KEY,            -- "ct_" + 8 random base32 chars; never shown, never derived from a name
  name TEXT, description TEXT,    -- the owner's words, in his languages
  rank INTEGER,                   -- strictness order, used for storage placement in phase 5; hidden in the apps until then
  never_out INTEGER,              -- 1 = no policy can allow it, and it never shapes availability (section 7.4)
  free_text_ok INTEGER,           -- 1 = quotable items of this contour may be phrased by the writer model
  separate_storage INTEGER,       -- phase 5
  version INTEGER,                -- goes up when the description changes, not the name
  created_at, updated_at, deleted_at)
```

Two pseudo-contours are known to code by role, not by name. **No content of an item in either is released, under
any policy.**

- **unsorted**: the item has no label row, an empty label set, a label below the confidence threshold, a label from
  an older definition version, or a label whose content hash no longer matches. An item that carried a contour since
  deleted is unsorted too.
- **mentions-others**: the item is about, or names, someone other than the owner.

There is no "not sensitive" state. The owner gives such items one of his own contours (for example one he calls
"anyone may know"), and a policy allows it like any other.

### 5.2 Where labels live

All labels live in `labels/labels.db`, written only by contour-label, keyed by what the item says, not by storage
row:

```
label(kind TEXT,                  -- edge | episode | unit | event
      key TEXT,                   -- edge or episode uuid; "path#unit" for a raw-text unit; calendar event id
      sha256 TEXT,                -- of the text the label was made from
      contours TEXT,              -- JSON list of contour ids
      by TEXT,                    -- floor | model | owner
      conf REAL, contour_v INTEGER, mentions_others INTEGER, states_detail INTEGER, source_group TEXT, labelled_at)
```

- **Effective contours.** For an edge, they are its own labels, plus the labels of every episode in its `episodes`
  list, plus the floor of each episode's `group_id` (section 5.4). The strictest wins: an item is releasable only if
  every effective contour is allowed.
- **`states_detail`**: the model's flag for "states an exact time, place or routine". It is shown to the owner when
  he decides whether an item is quotable.
- **Owner overrides** come from the signed-change log. They replace model labels for that item and hash. They cannot
  go below a source floor unless the owner changes the floor.
- **A Memgraph mirror** of edge labels (a `contours` property, like the existing `past_by`) is optional. It serves
  phase 5's filtering and is never authoritative. Phase 1 starts with a round-trip test that a feeder pass keeps it.

### 5.3 Labelling at ingest

contour-label runs after the feeders. It picks items with no label, a changed hash or an old `contour_v`, and items
queued by an edit (section 5.5).

- **One source per batch.** A batch holds one episode, or one namespace-day, never a mix. Planted text in one
  source cannot relabel another source's items.
- **Labels only add strictness.** Model labels are joined to the source floor and never replace it. Namespaces whose
  text others write (chats, mail, meetings) always keep their floor.
- **The model gets** the owner's contour names and descriptions, then the items. It returns, per item:
  - contour ids, each with a confidence;
  - `mentions_others`;
  - `states_detail`;
  - for calendar events only, `is_trip` and an ISO 3166 country code.

  Output is schema-checked, and unknown ids are dropped.
- **`mentions_others`** also comes from the graph: an edge whose other end has a `person_id` that is not the
  owner's. That signal needs no model and always wins.
- **Runs** go newest first, future calendar events first (so availability drafts work early), under the
  memory-import cap (`scripts/memory_import.py`), cached by content hash. The job never edits or deletes a fact.
- A label below the threshold (default 0.7, per contour) makes the item unsorted, and the item goes to the review
  queue.

### 5.4 Source floors

The owner maps a source (a `group_id` prefix, for example `cx_oura` or `notes_diary`) to floor contours, by a
signed change. A floor is always part of an item's effective contours. Suslik suggests floors from each source's
description (`scripts/connectors_registry.py`, `connectors/catalog/*/connector.json`) through the model, and the
owner confirms each one.

### 5.5 The starter set and editing

**The starter set.** When the module is switched on, contour-label samples the owner's items: random, across every
namespace, at most a few hundred, under the cap. The model proposes six to ten contours from them, each with a name
and description in his language.

- The owner accepts, renames, merges, deletes or adds before anything is labelled.
- No list of contours exists in code or settings. The kinds of thing in the brief (health, money, state and legal,
  intimate, work, logistics, tastes, home) are what the model is likely to propose, not something the code ships.

**Editing.** Each edit is a signed change. Before confirming, the app shows "N items will be checked again; answers
drawing on them pause until then, about {duration}, about {cost}".

| Edit | What happens |
|---|---|
| rename | the name only; nothing is labelled again |
| change the description | `version` goes up; the contour's items are queued and are unsorted until labelled again |
| merge A into B | items of A get B. The merged contour takes the strictest flags: `never_out` if either had it, `free_text_ok` only if both had it, the higher rank. A policy allows B only if it allowed **both**. Person widenings and phase-3 switches that name A or B are voided. The owner sees what narrowed |
| split A into A1, A2 | A's items are queued and unsorted until labelled into A1 or A2. Policies, widenings and switches that named A are voided |
| delete A | **every** item that carried A is queued and unsorted, even with other labels, so a delete can never weaken an item. Policies drop A |
| change flags | takes effect at the next export |

### 5.6 The review page

Memory ▸ Contours in the apps (section 15).

- **Per contour:** the name, the item count, how many were labelled by floor, by model and by the owner, and the
  queue.
- **The queue:** low-confidence items, plus a random sample of confident items for measurement (section 17). Each
  offers "Right", "Move to…" and "Also…". Items of `free_text_ok` contours also offer **"May be quoted"**, with the
  `states_detail` flag shown.
- The owner's answers are overrides. **One signature covers a whole review session.**

**The data path.** Review items are unreleased text from the whole graph, so desk-core never sees them. The gateway
reads the queue from graph-tools, owner-only, like the existing graph views in `suslik/src/graphs.js`. graph-tools
mounts `labels/` read-only. Overrides go the other way: a signed change to desk-core, which appends it to the log,
and contour-label applies it on its next run. The proposed starter set takes the same path.

## 6. Trust circles and policies

### 6.1 Data model (in `circles.db`)

```
person(id TEXT PK, display TEXT, registry_id TEXT, bound_seq)    -- the front desk's own binding; bound_seq = its log record
trust_circle(id TEXT PK, name TEXT, urgent INTEGER, created_at, updated_at)   -- the owner's names; none built in
circle_member(circle_id, person_id)                               -- v1: each person in at most one circle
policy(circle_id, contour_id, allowed)                            -- a missing row means not allowed
policy_intent(circle_id, intent, allowed, precision)
person_widening(person_id, intent | contour_id, precision, made_from_ask, seq)  -- "Remember" (section 8.4)
auto_switch(circle_id, intent, on, seq)                           -- phase 3; all off in v1
asker(id, person_id, channel: link | peer, state, created_at, confirmed_seq, revoked_at)
passkey(credential_id, asker_id, public_key, sign_count, created_at)
person_summary(person_id, released_days, released_trips, until)   -- kept after revoke, for the ledger (section 7.6)
```

- **The binding is the front desk's own.** A `person` points at a people-registry id for display only. The front
  desk never follows `merged_into`. desk-export watches the registry read-only, and reports a merge or split
  affecting a bound record into `release/` as an event (registry id only). desk-core then suspends that person's
  askers until the owner re-signs the binding. The registry is written by the assistant's skill and merges by
  itself, so it cannot move policy.
- **One circle per person in v1.** A person's policy is their circle's, plus widenings the owner signed. Several
  circles per person would mean either the intersection, which quietly cuts what a friend gets, or the union, which
  leaks.
- **Moving a person to another circle** voids their widenings (the app lists them first), re-drafts their open asks
  under the new policy, and keeps their ledger.
- **A person in no circle** gets nothing released. They can ask; the owner answers by hand.

### 6.2 Suggestions

Suslik suggests circles and members, and never applies them. graph-tools computes the suggestions, owner-only
through the gateway, from:

- the people registry;
- how often and how recently the owner talks to each person;
- the detected social circles;

with the owner's own circle names as the only categories, or, before he has any, with names the model proposes.
desk-core never sees them.

**Presets** for a circle's policy are generated by the server from the owner's own contours and the intent ids; no
preset ships.

### 6.3 Intents and precision (the closed schema)

The parser can output only this. A strict JSON schema in code refuses unknown fields and closes every enum:

```
{ "asks": [                                        // 1–3 parts of one question
    { "intent": "availability" | "whereabouts" | "plans" | "recommendation" | "preference" | "status"
                | "meeting_request" | "other",
      "range":  { "from": "YYYY-MM-DD", "to": "YYYY-MM-DD" } | null,
      "topic":  [ [start, end], … ] | null } ],    // offsets into the asker's own text, ≤ 3 spans of ≤ 80 chars
  "about": "owner" | "someone_else" | "unclear",
  "lang":  "<a tag the language pack has>" }       // anything else becomes the owner's language
```

- **Ranges** are clamped in code to the period from **tomorrow** to 366 days ahead, for every intent. Past days and
  today are never answered.
- **The parser writes no free text.** `topic` holds offsets into the asker's text, so it can neither invent content
  nor smuggle any. Everything else is an enum gated by policy. A fully steered parser can only choose among intents
  this person is allowed anyway.

| Intent | Reads | Precision, coarsest first | Written by |
|---|---|---|---|
| availability | the day table (section 7.4) | `none`, `free_busy_day`, `free_busy_travel_day`, `half_day` | a template |
| whereabouts | the trip table | `none`, `country`, `city` | a template |
| plans | both, joined per stretch ("away in {country}, {from}–{to}; free after {date}") | the lower of the two | a template |
| recommendation, preference | quotable items of `free_text_ok` contours, ranked by BM25 against the topic spans | `none`, `quotable_items` | the writer model, constrained (section 7.5) |
| status | quotable items of `free_text_ok` contours, newest first | `none`, `quotable_items` | the writer model, constrained |
| meeting_request | availability | as availability | a template, plus a pending proposal (section 7.7) |
| other, or `about` ≠ owner | nothing | — | no draft: the owner writes, or uses "Draft with my assistant" (section 8.3) |

**Composition.** The server joins the parts' drafts into **one** outgoing body. If any part has no draft, the card
is not ready, and Send means "edit first".

**Precision.**

- **Templates.** Templates are language-pack text, and the owner can rewrite them per language. Precision is
  enforced in code twice: when the release store is written (the finest any circle allows), and per ask (this
  person's level). No template releases titles, attendees or exact places, or anything finer than half a day.
- **Free text** is bounded differently: by what the owner read when he marked an item quotable (section 5.6).

## 7. The front desk

### 7.1 The flow in v1 (every answer approved)

```mermaid
sequenceDiagram
  participant A as asker
  participant G as desk-gate (or federation)
  participant C as desk-core
  participant L as desk-llm
  participant O as owner's app
  A->>G: question (signed session token, or MLS)
  G-->>A: "I'll check with <owner>" after a fixed delay, before anything else
  G->>C: queue the ask
  C->>C: budgets, audit, policy
  C->>L: question text only (parser)
  L-->>C: intents (schema-checked)
  C->>C: retrieval from the release store, coarsening, ledger risk
  C->>L: quotable items and topic spans (writer, free-text intents only)
  L-->>C: sentences citing item ids (checked in code)
  C->>O: card signed by desk-core
  O->>C: decision signed by an approver key
  C->>G: the answer with its decision envelope
  G->>G: verify the signature, body hash, recipient
  G-->>A: at the next delivery slot: exactly the signed body
```

1. **Authenticate.**
   - **Link askers:** desk-core runs the WebAuthn ceremony and issues a session token signed with its session key.
     desk-gate only relays the ceremony, and checks tokens with desk-core's public key. It cannot mint one.
   - **Peers:** an MLS message from a group (section 10).
   - Anyone else gets the same 404 as any unknown path.
2. **Holding reply.** The process that received the ask answers every authenticated one with "I'll check with
   <owner's display name>", in the asker's language, after a fixed delay (2 s plus up to 1 s of random jitter). That
   process is desk-gate for links and federation for peers. It answers **before** desk-core sees the ask, so the
   reply's timing and words depend on nothing: not budget, not hold, not policy, not the question.
3. **Budgets and audit.** These are counted **per person**, across all of a person's askers (section 7.6).
4. **Parse.** Only the question text goes to the parser on desk-llm. If the output fails the check, the ask is
   `other`. If the asker ticked "Only <owner> reads this", the parser is skipped and the ask is `other`.
5. **Policy** (desk-core, code, no model). Person, then circle, then policy plus widenings, give the allowed
   contours, intents and precision. Each part becomes `draft` or `no_draft`. Over budget, under a probe hold, or
   with an unconfirmed device, every part is `no_draft`.
6. **Retrieve and coarsen.** Code runs only the queries the intent allows, only over the release store, filtered
   again by this person's contours, coarsened to this person's precision.
7. **Write.** A template for structured intents; the writer model for free-text intents (section 7.5).
8. **Card.** The card is signed by desk-core (section 8.2). In v1 nothing else happens until the owner decides.
9. **Re-check and deliver.** At send time, desk-core checks again that every cited item is still released under the
   current labels and policy, that the recipients are the ones signed for, and that the person is not suspended. If
   anything changed, the card returns with "This ask changed".

   Otherwise, desk-core hands the answer to desk-gate or federation **together with its decision envelope**. That
   process checks four things before it sends anything, at the next delivery slot:
   - the approver signature, against the anchored chain (section 8.2);
   - the canonical body against `body_sha256`;
   - the recipient against `to`;
   - the nonce.

   **desk-core alone cannot release anything.**
10. **Close.** Deny, "Later" left alone, and over-budget asks all close at `ask_ttl` (default 7 days) as `closed`,
    with nothing sent. A refusal the owner chooses to send (one tap, server-written, or his own words) is an answer
    like any other, and the card says the asker will see it. The digest shows "expires tomorrow" lines.

### 7.2 Why "no" and "asking the owner" look the same

Every ask gets the same holding reply, from a process that knows no policy, after a delay that depends on nothing.
After that, one of two things happens: an answer the owner signed, or a close at `ask_ttl`. Phase 3 keeps this: an
automatic answer also gets the holding reply first, and goes out at a delivery slot no sooner than the floor in
section 7.3. What timing still reveals is in W4.

### 7.3 Delivery slots

A signed answer does not go out the moment the owner taps Send, because that would show when he is awake. It goes
at the next slot: every 30 minutes, at a random offset inside the slot, and no sooner than 10 minutes after the ask
arrived. Two settings change this:

- "Release only at digest times" hides more, and answers come slower;
- "Send now" per batch shows the time, and the card says so.

### 7.4 The release store and desk-export

desk-core never reads the graph, the vault or the calendar. desk-export, a run-on-demand job, writes the release
store:

- every 15 minutes;
- and within a minute of a signed change, because desk-core touches a dirty flag in `log/` and a 1-minute scheduler
  job (`desk-dirty`) checks it.

The store is a SQLite file in `release/`, written with `journal_mode=DELETE` and renamed into place. desk-core opens
it with `mode=ro&immutable=1` and reopens it when `written_at` changes. Past 2 hours old, every ask gets no draft.

**desk-export does not trust desk-core.** It works only from the signed-change log:

1. **Replay.** It verifies the hash chain back to the host-written anchor, and every record's signature against
   approver keys that themselves chain back to the anchor (section 8.2). It keeps a high-water mark, the last
   `(seq, head)` it accepted, in `release/`, and refuses a log that is behind it. From the log it computes:
   - the policies and widenings;
   - the union of allowed contours and intents over all people;
   - the finest precision anyone has per intent;
   - the quotable items;
   - the owner's own-calendar setting.

   On its own side it enforces unsorted, `mentions_others`, `never_out` and the precision caps.
2. **Select.**
   - **Calendar events** come only from calendars the owner marked as his own: a signed setting, keyed by calendar
     id, with each calendar's account shown. Events on other calendars are ignored entirely; they are someone else's
     schedule.
   - On his own calendars, an event he organises or accepted counts. An unanswered one counts as plain `busy`. A
     declined one is ignored.
   - **Edges never go out as facts** unless they are quotable (below).
   - **Episodes and raw-text units are never exported.**
   - **Until the owner has marked his calendars, no availability draft is made at all.** A false "free" must not go
     out pre-ticked.
3. **Coarsen**, in code, to the finest precision anyone has:
   - **Availability.** A day table, `day(date, half ∈ am|pm|all, state ∈ free|busy|travel)`, for **tomorrow
     onward** only.
     - Titles, attendees, places and descriptions are dropped before a row is written.
     - An event of any contour counts as `busy` (D16).
     - `never_out` events are **left out entirely**. Inside a `never_out` event's span, every overlapping event
       counts only as plain `busy`, with no `travel` and no `trip` row. A flight to a hidden appointment therefore
       does not show as travel.
     - `travel` comes only from events the owner created (`organizer_self`) that the labeller marked as trips, and
       that are not `mentions_others`.
   - **Trips.** `trip(date_from, date_to, country, city)`, from those same events only, future only:
     - `country` is the labeller's ISO code;
     - `city` is the event's own location field, which the owner wrote himself, cut to its locality by the labeller
       and checked to occur in that field;
     - live location (`location` episodes) is never used.
   - **Quotable items.** For each item the owner marked quotable in a `free_text_ok` contour: its text, its
     contours, its date and its source kind. The record binds the content hash, so if the text changes, the mark no
     longer applies. Nothing else is ever quoted. A fact extracted from someone else's message, or from a note the
     assistant may have written, can carry text an attacker chose. A folder of "own writing" cannot prove authorship,
     because the assistant mounts the vault read-write.
4. **New calendar fields.** `scripts/calendar-export.py` gains, for the long horizon only:
   - an output-path flag, so the 7-day file is not overwritten;
   - per event: `calendar_id`, `organizer_self`, `access_role` and `self_response`;
   - a filter to the owner's own calendars **before** anything is written.

**The guarantee.** The release store holds, about the owner only: future day states and trips at the finest
precision anyone gets, and the items he marked quotable. A fully compromised desk-core reads that, plus `circles.db`:
open asks and their drafts, the structured ledger, bindings and policies. It does not hold past question and answer
texts, which are sealed to the owner's audit key (section 7.6). It cannot release anything, because desk-gate and
federation check the owner's signature. desk-gate, the internet-facing process, holds nothing but its queue and
public keys. Tests check this (section 16.2).

### 7.5 The writer model, constrained

The writer is used only for `recommendation`, `preference` and `status`, over quotable items of `free_text_ok`
contours. It receives:

- at most 12 items, each with an id;
- the topic spans;
- the owner's display name;
- a language tag from the pack.

It never receives the whole question, the asker, the circle or the policy. It must return
`{ "sentences": [ { "text": "…", "items": ["it_…"] } ] }`. Code then rejects:

- a sentence with no item, or one citing an item it was not given;
- a URL;
- any token of three or more letters or digits that is not in its items, the topic spans or the template's own
  words;
- more than four sentences;
- anything that fails the canonical form (section 8.2).

If nothing is left, there is no draft. On the card, each sentence shows the item behind it.

### 7.6 Budgets, the ledger, probes, the audit log

**Budgets** are defaults the owner can change, per person and per circle:

- 10 asks a day and 40 a month; in a person's first week, 5 and 10;
- at most 120 **released days** per ask and 180 a month, counted over every day-row and trip-row released, whatever
  the intent (`availability`, `plans`, `meeting_request`, several parts);
- free-text intents 5 a week;
- the same range at most once a week.

Over budget, an ask is held with no draft, and the asker sees no difference.

**The release ledger** has one row per **reader**; a group answer writes a row for every member who will see it:

```
released(ask_id, person_id, intent, contour_ids, item_ids, sent_values_json, sent_at)   -- structured values only
```

Before a card is shown, code computes what each reader would know after this answer, together with everything
already sent to them and, separately, to everyone. It flags:

- the union of day ranges and trips ("Dana would know you are away {from}–{to}");
- **repeating patterns**: the same weekday and half-day busy across three or more weeks of released days;
- **changes**: a day whose state differs from what this reader was told before.

These appear as risk lines above Send. For free-text intents, the card lists the last answers to this person.

**Retention.** Ledger rows last `audit_days` (D10). Revoking a person closes their asks and keeps a content-free
`person_summary` of released days and trips until `audit_days`. A re-invited person is matched back to it, so
revoking cannot reset the risk lines.

**Unrestricted and edited texts** are checked in code, not by a model. contour-label, on desk-core's dirty flag,
compares the text's word n-grams with the labelled items it can see. It writes the contours of every overlapping
item into a result that desk-core reads; desk-core never sees the item text. The card shows "drafted from: {contour
names}", or "could not check" when nothing overlaps, until the result arrives. Those contours go into the ledger.

**Probe alerts** hold the person's asks. They go to the inbox as a security item. They fire on:

- a sudden rise in rate;
- repeated `about: someone_else`;
- many `other`;
- sweeps across ranges or contours;
- failed MLS messages.

They are judged on counts code measures, never on the parser's opinion. A first ask soon after an invite is normal
and does not fire one; the lower first-week budget covers it. The asker sees no difference.

**The audit log** is append-only, in `circles.db`:

```
audit(seq INTEGER PK, at, prev_hash, hash, kind, person_id, ask_id, sealed)
-- kinds: ask.received, ask.parsed, policy.decided, release.selected, draft.made, card.signed, owner.decided,
--        message.sent, change.applied, binding.changed, peer.paired, peer.verified, peer.removed, probe.alert, export.ran
```

- **`sealed`** holds the texts (questions, drafts, sent bodies, peer answers), encrypted with HPKE to the owner's
  **audit public key**. The private half lives only on his approver devices. desk-core can write history but cannot
  read it back; the apps decrypt it to show a person's history.
- **The chain** hashes the sealed bytes. Deleting old rows after `audit_days` keeps the chain whole from the oldest
  kept row. Both databases use `secure_delete`, and run `VACUUM` after deletes.
- **Anchoring.** Once a day, desk-core signs the head hash and gives it to the gateway, which keeps it, so a rewrite
  shows.
- **Open asks** keep their question and draft in clear only until they are decided or closed; then the clear copy is
  deleted.
- **Cached cards** in the apps expire at `ask_ttl`, and are excluded from the phone's own backups.

### 7.7 Requests that act

"Can we meet Friday?" is a `meeting_request`. The answer carries availability as the policy allows. The request
itself makes only a **pending proposal** on the owner's card: "Accept", "Suggest another time", "Decline".

- **Accept** sends the reply. The app then offers "Add to calendar", using the device's own calendar and a title the
  server wrote. Nothing is booked from the server.
- **Unsolicited proposals** are taken only from people whose circle allows `meeting_request`, count against the
  budget, and never put the peer's text in the owner's calendar.
- **No field of any message** runs a tool, changes a setting or reaches the main agent.

## 8. Approval

### 8.1 Asks get their own surface

Asks are not chat cards. Today a card's answer becomes a `[Suslik card answer]` prompt in the chat's OpenClaw
session. That would put an outsider's words, and drafts built from them, into the owner's main agent as an owner
turn. So:

- desk-core serves asks through the gateway, and they touch no OpenClaw session;
- the gateway long-polls desk-core on `desk`. For each new digest or urgent ask, it creates an inbox item through its
  internal `notify` path, with no question text, kind `asks`, a dedupe key per digest, a limit of its own, and the
  new target `suslik://asks`. `TARGET` in `suslik/src/inbox.js` and the deep links in `suslik/docs/API.md` gain that
  target;
- push uses the new kind `asks`, which opens Asks directly;
- **the Telegram mirror never carries asks**, nor restricted sessions.

**Pushes**, one table:

| Event | Push | In quiet hours |
|---|---|---|
| a digest is ready | yes | waits until they end |
| an ask from the circle marked `urgent` (chosen at first run; may be none) | yes | waits |
| a probe alert, a key enrolment, a device to confirm, an `epoch_auth` mismatch | yes | yes: security goes through |
| an answer to "Asked by me" | with the next digest | waits |
| "This ask changed", "Decide again" | no; shown in Asks | — |

### 8.2 The approver chain, signed cards, signed decisions

**The anchor.** `./install module add circles`, run on the host, does three things:

1. it creates desk-core's card-signing key and session key;
2. it prints a QR holding a one-time 128-bit enrolment secret, the fingerprint of desk-core's card key, and, when
   `federation` is on, the root fingerprint;
3. the owner scans it with the app, which makes an **approver key**: a P-256 key under biometric or passcode
   protection, separate from the step-up key. The app sends `pubkey` with `HMAC(secret, pubkey ‖ ts)` and pins
   desk-core's card key **from the QR**, never from a response.

The terminal then shows the enrolled key's fingerprint, the app shows the same, and the owner confirms in the
terminal. The installer writes that fingerprint as the **genesis** into `anchor/`. Only the host writes there, and
every other component mounts it read-only.

**A server made by the setup page**, whose owner may have no shell, can switch the module on from the apps. That
genesis is trust-on-first-use: the gateway relays it, so a gateway already hijacked at that moment could put its own
key there. The app says so, and the module page recommends the terminal. Switching the module off **never** clears
`anchor/`. A second trust-on-first-use is impossible while an anchor exists, so turning the module off and on gives
a hijacked gateway nothing.

**The chain.** Every later approver key is added by an `approver.add` record signed by a key already in the chain;
`approver.revoke` removes one. desk-export, desk-gate and federation verify the chain from the genesis themselves. A
compromised desk-core cannot add a key.

- **Adding a device:** the new device shows a QR of its public key, and an enrolled phone scans it and signs.
- **Losing every device:** a host command, `./install module circles reset-approvers`, writes a new genesis the same
  way. A shell is root anyway.

**The signed-change log** is a hash chain. Every record carries the hash of the previous record, the owner's
signature over both, and `base_version` for the object it changes. Readers keep a persistent high-water mark and
refuse any log behind it, so rolling the log back, by a restore or by a trusted `DATA_DIR` writer, cannot bring back
an older, wider policy or a revoked key. After a real restore, the owner re-signs the head.

A compromised desk-core can *omit* a new narrowing from the log, and so keep exporting what was already allowed. It
cannot widen. The app detects an omission, because every change gets a receipt signed with the pinned card key that
names the new head, and the app refuses to go on without it.

**Cards are signed by desk-core.** The app verifies each card before showing it, and refuses one that fails. The
signed card includes:

- the person, the display name, the circle;
- the verified and confirmed states;
- the question;
- the composed outgoing body and the parts' drafts;
- risk lines;
- **the labels of the choices** (intent names, precision words, Send, Remember with its diff).

The gateway can hide or delay a card. It cannot forge one, re-label one, or move a draft to someone else. Policy
screens are signed the same way: the words describing each option, and the receipt that states the resulting policy.

**The canonical form of every signed body.** Before it is shown, hashed or sent, a body is:

- normalised to NFC;
- refused if it contains format, private-use or unassigned characters, tag characters, variation selectors or bidi
  controls;
- whitespace-collapsed;
- refused if it contains a URL (v1);
- limited to the scripts of the owner's and the asker's languages, plus digits and punctuation.

The app renders exactly that text, and desk-gate and federation check it again. Data cannot hide in characters the
owner does not see.

**Decisions:**

```
payload = { "id": "<hex>", "op": "asks.decide", "ts": <ms>, "nonce": "<…>", "key": "<approver key id>", "ctr": <per-key counter>,
            "head": "<signed-change log head the app last saw>",
            "args": { "decisions": [ {
               "ask": "ak_…", "do": "send" | "deny",
               "card_sha256": "<the signed card as shown>",
               "to": { "channel": "link" | "group" | "copied", "group": "<id>"?, "members": ["<root fp>", …]? },
               "body_sha256": "<canonical outgoing body>",
               "body": { "text": "…" }?,                                       // present only when the owner edited
               "widen": { "person": "…", "intent": "…", "precision": "…" }? } ] } }   // "Remember"
```

- **One signature** covers a batch: up to every ready ask in a digest. Unrestricted drafts always need a signature of
  their own.
- **Recipients** are bound as the sorted set of member roots, not the epoch, so routine Updates do not invalidate a
  queued decision, but a member added in between does.
- **Validity.** A decision is valid for 24 hours, so it can be queued offline. Replays fail for four reasons: nonces
  are kept for 48 hours, counters only rise, each ask is decided once, and `head` must be in the log. This is a new
  contract; today's step-up is 5 minutes, with nonces in memory.
- **Changes** (policy, circle, contour, label, floor, binding, settings, approvers) use the same envelope with their
  own `op` and `base_version`. A stale one is refused.

### 8.3 What a card offers

- **Send**: the composed body as shown. One tap, plus one biometric for the batch.
- **Edit**: change the text in the outgoing language, then send what is shown. An edited draft is never part of a
  batch.
- **Deny**: nothing sent; the ask closes at `ask_ttl`. Or "Send a polite no", a server-written refusal that the card
  says the asker will see.
- **Later**: kept. It can still be decided until `ask_ttl`.
- **Remember**: widen this person's policy (section 8.4).
- **Copy answer**: a signed decision with channel `copied`, which writes ledger rows and copies the canonical text,
  so the owner can send it himself through a chat he already uses.
- **Draft with my assistant**, on asks with no draft (D19):
  - It opens a **restricted session**, under an explicit key `agent:<id>:suslik:ask:<ask id>`.
  - The hook in `suslik/openclaw-plugin/suslik-cards/index.js` allows **only a named list** of graph-tools tools,
    whose code makes no outbound calls (graph-tools has no egress): for example `ask`, `about`, `recall`,
    `vault_search`. It denies everything else, including the OpenClaw built-ins (`read`, `exec`, web,
    `sessions_*`, sub-agents, messaging), memory writes, people-registry writes, cards and Mac tools. A test fails
    when graph-tools gains a tool that is not on the list.
  - The session is never mirrored to Telegram, never fed to memory (a test checks that no feeder reads it), and
    deleted after 7 days.
  - **The apps render restricted chats and Asks as plain text**: no remote images, no link previews, no automatic
    links, no read-aloud, no export. A test with a canary URL fails on any fetch.
  - The question goes in quoted, as an outsider's words.
  - The assistant can read all the owner's data but can send nothing anywhere. Its text reaches the asker only if
    the owner taps "Use as draft" on a reply, which is the owner's action, not a tool. The text is then put in
    canonical form, checked (section 7.6), shown with a warning band, and signed on its own. **It is never batched,
    never ready, and never an automatic answer, in any phase.**

### 8.4 Remember (widening a person's policy)

"Remember" on a card makes the decision also widen that person's policy, for example "Dana: availability by half
day (was: by day)". The app shows the diff, in words desk-core signed, before signing.

- It is an ordinary policy change. It is listed on the person's page with the rest of their policy, and can be
  removed there.
- Later asks it covers get template drafts and can be **ready**. In v1 nothing is sent without a signature.
- It cannot cover `never_out`, and is voided by merges and splits of the contours it names.

**Ready.** A card is ready only if all of these hold:

- every part has a template draft;
- no risk line fired;
- it is not this person's first answered ask;
- it is not a returned "This ask changed" card;
- the person's device is confirmed.

Writer drafts are never ready in v1.

### 8.5 Approval fatigue

In v1 every answer needs the owner, so each decision has to be cheap and rare:

| Mitigation | How |
|---|---|
| **Ready drafts** | pre-ticked. The card says why ("from your template, as you allowed") |
| **One signature per digest** | "Send N ready" opens a sheet that lists **every** ready draft's full text and recipient above one Send and one biometric. A count alone is never shown |
| **A digest** | asks wait for a digest at times the owner sets (default 09:00 and 19:00), except from the `urgent` circle |
| **Collapsing** | over-budget and held asks from one person collapse into "Dana sent 14 more", with Review and Revoke |
| **Quiet hours** | as in the push table |
| **Expiry** | `ask_ttl` closes forgotten asks |
| **Expectations** | the asker page says "<owner> answers in batches, usually within a day", and shows example questions (generic, the same for everyone, so they reveal no policy) |
| **The owner's language** | the card shows the outgoing body and, beside it, the same answer in the owner's language. For templates it is rendered from the same values; for writer drafts it is marked "translation, not sent" |
| **Measurement** | the share of no-draft asks, the edit rate, time to decide, asks per day (section 17). Many no-draft asks mean a missing template or too narrow a policy; many edits mean a bad template. These are the signals for D2 |

What remains is reflex approval (W6). Risk lines, the items behind each sentence, and the full text in the batch
sheet sit above Send.

## 9. Askers

### 9.1 People, by link or QR (phase 2)

1. **Invite.** The owner opens a person in People, taps "Can ask my Suslik", and signs. desk-core makes an invite: a
   128-bit token, single use, valid 7 days, bound to that person. The token travels in the URL **fragment**, so
   previews and access logs never see it. The person's page shows the invite's state (not opened, used, awaiting
   confirmation, expired), with "Send again".
2. **Send.** The app shows a link and a QR for the owner to pass on by a channel he trusts.
3. **Open.** The link opens the asker page on its own host name. By default this is a random label in front of the
   server's public name (`k3v9q2-<prefix>-<ip>.sslip.io`). That name **is** published in Certificate Transparency
   logs like any certificate name; the label only keeps it from being guessed. The real control is that nothing
   answers without a session. A name under the owner's own domain (D18) is better, and first run recommends it.
4. **Passkey.**
   - **Creating one.** The asker creates a passkey whose RP ID is exactly that host. desk-core stores the
     credential; desk-gate relays the ceremony.
   - **When it fails.** If the browser cannot make one, for example inside a chat app's in-app browser, the page
     shows server-written "Open in your browser" steps for the major in-app browsers. A device with no passkey
     support is not supported in v1, and the page says so plainly.
   - **The notice.** The asker may opt in to one content-free Web Push notice, "you have an answer" (D7). The gateway
     sends it on desk-core's request, only over HTTPS, refusing private, loopback, link-local and the stack's own
     addresses, as `cx-egress` does.
5. **Confirm.** The owner's first card from this asker carries "used on a new device {when}", with "That was Dana"
   and "Revoke". **Until he confirms, that asker's asks get no drafts.** A device is a passkey credential id, so a
   passkey synced to the asker's other devices counts as the same device.
6. **Use.** Later visits sign in with the passkey. A signed-in asker can add another device, which makes an owner
   card. A lost device needs a new invite.

| Asker state | The page shows |
|---|---|
| sent | "I'll check with <owner>" |
| waiting | the question, "Waiting for <owner>" |
| answered | the question and the text the owner signed (kept on the page 30 days) |
| closed | "No answer", the same for deny, expiry and holds |
| invite used up, expired or revoked | "This link no longer works; ask <owner> for a new one" (the same text for all three) |
| the server unreachable | a static page served by the edge: "<owner>'s Suslik can't be reached; try later" |

**The page.**

- It is one static file served by desk-gate: a strict CSP, no third-party script, and one `__Host-` session cookie
  that is `HttpOnly`, `Secure` and `SameSite=Strict`.
- Its text is the server's, in the browser's language when the pack has it.
- It says that questions are read by an AI service to prepare drafts. "Only <owner> reads this" skips the models.
- When the public name contains a residential IP address, the owner is warned at invite time that askers will see
  it.

**Revoking** deletes the asker's passkeys and sessions, and closes their open asks.

### 9.2 Other Susliks (phase 4)

A peer is an asker bound, at pairing, to the person its owner is. Its asks arrive as MLS application messages
(section 10), are held by federation itself, and enter desk-core at step 3.

**The owner asking out.**

- A question to Dana's Suslik is written by the owner, or drafted in a restricted session. It is put in canonical
  form and signed by an approver key.
- **federation checks that signature itself** (section 10.1). Nothing else can make it ask.
- Answers that come back appear in Asks ▸ **Asked by me**, sealed into the audit log, never in an OpenClaw session.
  The assistant reads one only when the owner asks it to, in a restricted session.

## 10. Suslik-to-Suslik: the secure channel

### 10.1 The interface (so the transport can be swapped)

desk-core sees only this interface. federation serves it on `desk`, bound to its address there, and only to
desk-core's bearer. desk-gate is not on that network. The gateway reaches it only through desk-core.

| Call | Needs | Meaning |
|---|---|---|
| `identity()` | — | the root fingerprint and the endpoint |
| `invite(person)` → payload | an approver signature | start a pairing (section 10.4) |
| `accept(payload)` | an approver signature | the other side |
| `safety(peer)` | — | both root fingerprints; the app computes the number itself |
| `verify(peer, fp_self, fp_peer, version)` | an approver signature | federation checks both fingerprints against the actual roots |
| `send(group, message)` | an approver signature on `ask` and `proposal`; a decision envelope on `answer` | sealed and authenticated, to every member |
| `closed(group, re)` | — | the close; fixed content |
| `receive()` | — | inbound, authenticated, already held (section 9.2) |
| `add`, `remove`, `leave`, `accept_welcome` | an approver signature | membership |
| `rotate()` | — | Updates of this Suslik's leaves |
| `revoke_identity()` | an approver signature, or the pre-signed revocation | the root key is lost |

federation verifies every signature itself, against the approver chain from `anchor/` and the log. desk-core is a
client like any other. These owner signatures are **local** controls, which federation and fed-signer enforce. On
the wire, peers check only root-certified MLS credentials, because they never learn each other's approver keys.

### 10.2 Options compared

The owner asked for an honest comparison. The choice is **MLS** (the owner's decision); the table records why.

| | Signal (X3DH or PQXDH, Double Ratchet; libsignal) | Noise IK (keys pinned at pairing) over HTTPS or WebSocket | **MLS, RFC 9420 (openmls): chosen** | OpenPGP, "gpg-ish" (static keys) |
|---|---|---|---|---|
| Forward secrecy | yes, per message | per session (ephemeral keys per handshake). The **first message's payload is not forward-secret** against a later leak of the responder's static key, and can be replayed | yes: per epoch, and per message inside an epoch | **no**, unless keys are rotated by hand |
| Post-compromise security | yes, after the next DH ratchet | against a passive attacker only; an active one with a stolen static key impersonates until the keys are re-pinned | yes, after an Update or Commit, **for stolen group state**. Whoever holds the root key that certifies leaves can certify new ones, the same weakness as Noise's (section 10.4 keeps the root apart) | no |
| Deniability | yes (no transferable signatures) | yes | **no**: every message is signed by a root-certified leaf, so a peer, or whoever compromises it later, holds proof of what the owner's Suslik said | no |
| Offline delivery | designed for it (prekeys, a server holding messages) | needs both ends online; fine between always-on servers with a send queue | asynchronous: KeyPackages, and the hub as Delivery Service | trivial |
| Groups | pairwise, or sender keys with weak group PCS | pairwise only; membership is our own code | native; commits cost the log of group size; add, remove and update are in the protocol | encrypt to N keys; no FS; membership is a list |
| Metadata | sealed sender protects against Signal's servers; there are none here, so IPs and timing show either way | IPs and timing; identities hidden from a passive observer | IPs and timing; the hub sees its groups' traffic; group id and epoch are clear headers | recipient key ids in clear unless hidden; IPs and timing |
| Size and risk | large, mature; we would build our own multi-device and group layer | very small (`snow`); we would write framing, rekeying and membership | medium to large; **the state machine and its storage are the main risk** (section 10.10) | large parsers with a CVE history; easy to misuse |
| Licence (Suslik is AGPL-3.0-only) | AGPL-3.0: compatible | Apache-2.0 or MIT: compatible | openmls MIT; mls-rs Apache-2.0 or MIT: compatible | GnuPG GPL-3.0-or-later: compatible (AGPL §13); Sequoia LGPL-2.0-or-later: compatible |
| Multi-device | per device (Sesame) | one session per key pair | devices are members | one key copied everywhere |
| Standard | de facto | the Noise Protocol Framework | an IETF RFC; cross-provider federation in the IETF MIMI drafts | RFC 9580 |

**Why MLS.** One protocol covers one-to-one links, circles and a future company Suslik. It gives forward secrecy and
post-compromise security for group state in groups, and membership changes are part of the protocol rather than our
own code.

**Noise is the simpler alternative.** For one-to-one links between two always-on servers, Noise IK with keys pinned
at pairing would be a fraction of the code and the state: no epochs, no ordering, no tree. The honest price is three
things: groups become pairwise fan-out, membership becomes our own code, and post-compromise security holds only
against a passive attacker. It is also deniable, which MLS is not.

If the owner ever drops groups from scope, Noise IK is the fallback. The interface in section 10.1 allows the swap.

### 10.3 Members, groups, hubs (after MIMI)

The federation takes its shape from the IETF MIMI work (More Instant Messaging Interoperability). The MIMI
architecture and protocol documents are **Internet-Drafts, not standards**, and will change. Suslik follows their
shape, not their wire format:

- each group has one **hub**, the Suslik that created it;
- the hub orders the group's commits and relays its messages;
- the other members are *followers*.

**Members are servers only.** In v1 each Suslik is one MLS member, its federation service. The owner's apps talk to
their own server through the existing API, for four reasons:

1. **No confidentiality gain.** The server is what answers, so it has the plaintext anyway; making the apps members
   adds nothing against it.
2. **Thin, offline-first apps.** An MLS member must process every commit in order. A phone off for a month would
   stall or desync every group.
3. **Device metadata.** Peers would see how many devices the owner has, and when each comes and goes.
4. **Cost.** One member per Suslik keeps groups small and commits cheap.

**Every group starts with one member.** The hub creates the group alone, which MLS allows, and grows it by Add
commits. Pairing is "create my group, add you", so a one-to-one link and a circle group share one code path.

**Phase 4 ships one-to-one groups; circle groups follow (4b).** In a group, every member sees every question and
every answer. When circle groups land:

- `ask` carries `to` (the root fingerprint asked), and the other members ignore it;
- an answer is drafted under the **intersection** of every member's policy, where a member who was only introduced
  (section 10.4) contributes an empty policy;
- the answer is signed for that member set, re-checked at send time, and written to the ledger once per member;
- topic-span tokens are not allowed in group answers;
- the card says "seen by 4 Susliks in Family" and that this count is only as honest as the hub and the members;
- directed questions use the one-to-one group by default.

**Later option: a "self group".** The owner's own endpoints (server, Mac, iPhone, Android) could form one MLS group.
That would give end-to-end encryption between his devices even across relays, and revoking a lost phone would be a
Remove. The cost is reasons 2 and 3 above, and turning thin clients into clients that hold keys and group state. It
is not in v1 (D11).

### 10.4 Identity, credentials, pairing (the Authentication Service)

**The root key.** An Ed25519 key, made at fed-signer's first start. Its SHA-256 fingerprint, in base32, is the
Suslik's id.

- **fed-signer** is its own container: no network, its own UID, the key file mode 600. federation reaches it only
  over a Unix socket on a volume the two share.
- **What fed-signer signs:**
  - leaf certificates, only for groups that an approver-signed `invite` or `accept_welcome` created (federation
    passes the signature, and fed-signer checks it against the chain), and at most one per group per 7 days;
  - statements (rejoin, endpoint moved, revocation), only with an approver signature.
- **The backup** holds the root key only encrypted: Argon2id (m = 256 MiB, t = 3) over a **recovery code** of at
  least 128 bits (26 base32 characters). The code is shown once, in the terminal at genesis, or in the app for a
  trust-on-first-use genesis, for the owner to keep offline. The plain key file is excluded from the backup.
- **A restore without the code** makes a new root. The owner uses the pre-signed revocation (section 10.7), and
  every peer is paired again.
- **Rotating the root.** A statement signed by the old root and an approver announces the new root. Peers accept it
  only after a fresh safety-number check. This is also the path to post-quantum signatures later.

**Leaf signature keys** are separate per group, valid at most 30 days, and certified by the root.

**The credential** is a `BasicCredential` whose identity is deterministic CBOR:

```
{ "v": 1, "id": "<root fingerprint>", "root": <root public key>, "group": <group id>, "endpoint": "https://…/federation/v1",
  "sig_key": <leaf signature public key>, "not_after": <unix s>, "cert": <root signature over the rest> }
```

**The Authentication Service** is code in federation. It accepts a leaf only if:

- `cert` verifies under `root`;
- `group` is this group;
- `sig_key` is the leaf's key;
- `not_after` has not passed;
- `root` is known: either **paired** (this Suslik paired with it itself) or **introduced** (the hub of this group,
  which this Suslik paired with, added it). Introduced members get no policy at all.

A replacement credential (an Update, or a Commit's path) must have the same `root` and `id`, the successor check of
RFC 9420 §5.3.1. The AS runs on every leaf of a Welcome's ratchet tree, and the GroupInfo signer must be the paired
hub. A leaf whose `not_after` passes must be updated within 7 days; until then it is treated as unverified, and
after that the hub removes it.

**Pairing** (owner A invites owner B):

1. A's app asks for an invite (signed). federation creates a 1-member group and returns `{ v, endpoint, token
   (128-bit, once, 24 h), fp (A's root fingerprint), suite }`. The app shows a QR, and a link
   `https://<A's server>/peer#<payload>` whose landing page hands over to `suslik://peer#<payload>`, like `/pair`.
2. B scans or opens it, and B's app passes it to B's server with B's signature (`accept`).
3. B's federation calls A's `POST /federation/v1/join` with the token, a KeyPackage of the invite's `suite`, and its
   credential.
4. A's federation checks the token, commits the Add and returns the Welcome. B checks that A's leaf carries the root
   whose fingerprint was in the invite.

**Verification. Both sides start unverified**, whatever the QR said, because an invite sent through a chat can be
swapped. Both apps show the **safety number**, computed by the app itself from its own root fingerprint, pinned at
genesis, and the peer's fingerprint.

The owners compare it in one of two ways: one scans the other's safety QR in person (or over a video call), or they
read the digits aloud on a call they trust and each taps "Matches". Each confirmation is a signed `verify` carrying
both fingerprints, which federation checks against the peer leaf's actual root. An unverified peer gets no policy:
its asks go to the owner with no draft, labelled "unverified Suslik". The Mac cannot scan, so it shows its QR or uses
the read-aloud check.

The number: SHA-512 iterated 5,200 times over `"suslik-safety-v1" ‖ rootA ‖ rootB` (the roots sorted bytewise). The
first 30 bytes are taken as six 5-byte big-endian integers, each reduced mod 10^10, printed as 12 groups of five
digits. The QR holds the version and both fingerprints.

**The person.** At pairing, each owner picks which person the peer belongs to. This is a signed binding.

### 10.5 KeyPackages

The federation endpoint **never gives KeyPackages to anyone who asks**. Servers are always on, so a KeyPackage is
made on demand, for one authenticated request:

- **at pairing**, against the one-time token;
- **to add an existing peer to another group**: the hub sends `keypackage.request` in the one-to-one group. The peer's
  owner gets a card, "A wants to add your Suslik to {group}", and signs `accept_welcome`. Only then does the peer
  answer with a `keypackage`;
- **when the one-to-one group itself is in quarantine** (section 10.10): over `POST /federation/v1/keypackage`,
  authenticated by the requester's root signature and gated by the same owner card.

There is no pool for strangers to drain, so exhaustion cannot happen, and neither "last resort" KeyPackages nor
refills are needed. KeyPackages carry a 7-day lifetime, are used once, and are limited per peer (default 20 a day).

### 10.6 The hub as Delivery Service

- **Ordering.** A member sends a commit to the hub (`POST /federation/v1/commit`). The hub accepts the first valid
  commit for the current epoch and fans it out. A later commit for that epoch gets `409` with what the sender
  missed; the sender applies those and rebuilds its proposal.
- **Rules.** A group context extension (`suslik_group`, ours) names the hub's leaf and a successor list. Members
  reject any commit that breaks these rules:
  - only the hub adds or removes, or changes group context extensions;
  - a member's own commit carries only its own Update path;
  - any member may propose its own Remove;
  - PreSharedKey, ReInit and ExternalInit proposals are refused.
- **Equivocation.** A hub could send different commits to different members. Members compare `(group, epoch,
  epoch_authenticator)`, signed by their leaf keys, **directly** with each other over `GET /federation/v1/epoch`,
  never relayed by the hub. A mismatch raises an alert and stops sending in that group.
- **The epoch window.** Past epochs' secrets are kept for decryption only, for at most 1 hour and 3 epochs
  (`max_past_epochs`). Nothing is ever sent under an old epoch.
- **The hub down.** Application messages still flow: normally through the hub, otherwise fanned out directly to each
  member's endpoint, taken from the credentials. Duplicates are dropped by `(group, epoch, sender leaf,
  generation)`. **Membership changes and Updates wait**, queued with backoff.
- **The hub down for long.** After 7 days, each member's owner is told, and approves going on, member by member. The
  first available Suslik on the successor list creates a new group and adds the members whose owners agreed.
  Introduced members are shown as such. A one-to-one group whose hub is the other side just waits.
- **Handover.** While up, a hub can hand its role on with a commit that changes `suslik_group`.

### 10.7 Membership, revocation, compromise

| Event | What happens |
|---|---|
| Add a peer to a group | the hub gets a KeyPackage (section 10.5), commits the Add and sends the Welcome over `POST /federation/v1/welcome` (root-signed). New members cannot read earlier messages |
| Accepting a Welcome to someone else's group | an approver-signed `accept_welcome`, after a card. Nobody can pull the owner's Suslik into a group |
| Remove a peer | the hub commits the Remove. The binding and policy drop at once, before the commit, so desk-core ignores the peer even while the commit waits |
| A peer leaves | it proposes its own Remove; the hub commits it |
| Rotation | each member commits an Update at least weekly and after 1,000 messages it sent. Leaf certificates are renewed within 30 days |
| A peer seems compromised | the owner removes it, blocks its root, and invites again only after a call or a meeting. Until the Remove is committed, its messages are treated as unverified |
| The hub is the compromised one | leave and block its root. For a circle group, regroup with the members whose owners agree |
| Our own server is compromised | the **pre-signed revocation**: "revoked, no successor". Peers accept it from anyone, because only the key's holder could have signed it, and close every group with that root. A successor is never taken from a statement; the owners pair again in person or on a call |

**The pre-signed revocation.** At genesis, fed-signer signs a revocation of its own root. The owner's app keeps it
beside the approver key, so even a server whose disk is gone can be revoked.

**Rejoin after a restore** (section 10.10) needs two owner actions:

- the restored side's owner signs it;
- the hub's owner gets a card, "Dana's Suslik was restored from a backup and asks to rejoin; check with Dana", and
  accepts.

The statement carries the group id, the old leaf index, a timestamp and a nonce. A Suslik whose own leaf is removed
without its owner having asked for it raises an alert.

**External commits are not allowed.** No group publishes the external public key in its GroupInfo, and every
external commit is rejected. Joining happens only through a Welcome after a pairing.

### 10.8 Ciphersuite and library

**Library: openmls** (Rust, MIT).

- It is used in production messengers.
- An independent audit by SRLabs, funded by the Sovereign Tech Agency, reported eight issues, one of them high.
  There are also published advisories, including an authentication bypass. Phase 4 pins a release newer than every
  advisory and the audit fixes, and reads the report first.
- It has a hybrid post-quantum ciphersuite through libcrux.

**mls-rs** (AWS, Apache-2.0 or MIT) states full RFC 9420 conformance. Its documentation says it has not had a full
third-party audit. Both licences are compatible with AGPL-3.0-only. openmls is chosen for the published audit and the
PQ suite (D4).

**Integration.**

- federation and fed-signer are one small Rust codebase, `federation/`, which owns all MLS state.
- The Node gateway and the Python front desk never link MLS.
- Images build in `.github/workflows/images.yml`; `THIRD_PARTY_LICENSES.md` records the crates.

**Ciphersuite: one suite per release, named in the invite.** Any other suite is refused. Moving to a new suite means
a regroup, never a negotiation, so there is nothing to downgrade.

- **The proposal:** the X-Wing hybrid (ML-KEM-768 with X25519, ChaCha20-Poly1305, SHA-256, Ed25519).
- **For:** everything a friend tells the owner's Suslik, and every answer, is personal and long-lived, so "harvest
  now, decrypt later" matters. All peers run the same code, so interoperating with other vendors is not needed.
- **Against:**
  - openmls uses its own code point (`0x004D`, after X-Wing draft 6). No code point is registered, and the X-Wing
    and post-quantum MLS documents are still drafts whose suites have already changed, so a regroup of every group
    is likely at some point;
  - libcrux is pre-1.0 and not fully audited.
- **Signatures stay classical** (Ed25519), because authentication happens in real time. Moving them later is a root
  rotation (section 10.4).
- **The alternative** is `MLS_128_DHKEMX25519_CHACHA20POLY1305_SHA256_Ed25519` (`0x0003`) as the only suite (D3).

### 10.9 Message framing

Each application message is one deterministic CBOR map (RFC 8949 §4.2), shown here as JSON:

```
{ "v": 1, "type": "<type>", "id": "<16 random bytes, hex>", "re": "<id>"?, "to": "<root fingerprint>"?,
  "at": <unix minutes>, "body": { … } }
```

| `type` | `body` | Sent by |
|---|---|---|
| `ask` | `{ "text": "<≤ 1000 chars, canonical>", "lang": "<tag>"?, "owner_only": bool }`. No intent, no classification, no claimed circle | an asker's Suslik, after its owner signed |
| `ask.held` | `{}`; the words come from the receiver's language pack | the asked Suslik's federation, at a fixed delay on receipt |
| `answer` | `{ "text": "<≤ 1800 chars, canonical>" }`, exactly the signed body | the asked Suslik, after verifying the decision envelope |
| `ask.closed` | `{}`; the same for deny, expiry and holds | the asked Suslik |
| `proposal`, `proposal.reply` | `{ "slots": [[from, to]] }`; no free text | either side, after its owner signed |
| `keypackage.request`, `keypackage` | `{}`, `{ "kp": <bytes> }` | the hub; the peer, after its owner accepted |
| `delivery.token` | `{ "token": "<32 bytes>" }` | each member, after every epoch change |
| `endpoint.moved` | `{ "endpoint": "https://…" }`, root-signed | a Suslik whose address changed |
| `cover` | `{}` | optional cover traffic |

- `rejoin`, `welcome`, `keypackage` (in quarantine), `revoked` and `epoch_mismatch` travel over HTTPS (section
  14.3), not inside a group whose state may be stale.
- An unknown `type` is dropped and counted.
- No message, of any type, runs a tool, changes a setting or reaches the main agent.
- **Padding.** Every front-desk message (`ask`, `ask.held`, `answer`, `ask.closed`, `cover`) is padded to one fixed
  size, 8 KiB, so neither the hub nor the network can tell an answer from a close, or one answer from another. Other
  messages pad to the next of 512 B or 2 KiB.

### 10.10 MLS state: the main implementation risk

The MLS state is the group tree, the epoch secrets, the secret-tree ratchets, and the leaf HPKE and signature
private keys. Losing it or forking it breaks groups. Reusing an old copy reuses ratchet state, and receivers then
refuse the messages; anyone holding a copy can follow commits encrypted to that leaf until its next Update. MLS's
`reuse_guard` randomises AEAD nonces, so nonce reuse is not the main harm. So:

- **One owner.** Only federation holds MLS state, in one SQLite database behind openmls' storage provider.
  Processing a message and its state change are one transaction. A crash in the middle leaves the old state, and the
  message is fetched again.
- **No double processing.** The inbound queue and the state change commit together, and the sender is acknowledged
  only after that.
- **Backups include the MLS store**, as the owner asked. A new `federation` platform description under
  `connectors/platform/` gives the backup block: the data directory, `sqlite` consistency, and the tip file and the
  plain root key file excluded.
- **A restore never reuses that state silently.**
  - **Detection.** Each group's state carries a counter, also written to a *tip* file the backup leaves out. A
    database behind the tip, or groups with no tip, means a restore. A VM snapshot or whole-disk image restores the
    tip too, so there is a second check: **at every start, every group stays quarantined until the Suslik has
    committed an Update and seen it accepted by the hub** (or, as hub, by the epoch check of section 10.6). A copy
    from the same epoch is caught this way too.
  - **While the hub cannot be reached at start,** the group can receive but never sends.
  - **Quarantine.** A group that is behind is never used to send. The Suslik sends a signed `rejoin` to the hub
    (section 10.7). After the hub's owner accepts, the hub removes the old leaf and adds a fresh one in one commit.
    For groups where this Suslik was the hub, it makes new groups, getting KeyPackages over the quarantine route
    (section 10.5), and each peer's owner accepts.
  - The owner sees "rejoined 4 groups after a restore".
- **What a restore keeps.** The root key (with the recovery code), the verified peers and the audit log are reused,
  which is safe.
- **What a backup exposes.** Someone with the backup, the restic password and recorded traffic can read the epochs,
  and follow the commits, until this member's next Update: about a week. D12 recommends leaving epoch secrets and
  leaf private keys out of the backup, since a restore rejoins anyway.
- **Peers detect a mismatch.** A message for an epoch the receiver has left is not processed. The receiver sends an
  `epoch_mismatch` notice over HTTPS, and the sender rejoins.
- **Desync.** A member that cannot process a commit asks the hub for what it missed. If that fails, it rejoins.
  Rejoining is always the way out; pairing never has to be done again.

### 10.11 What still leaks

- **Who talks to whom.** Susliks talk HTTPS directly to each other's public addresses. A network observer and the
  hosting providers see which servers exchange traffic, how much, and when. The hub sees all its groups' traffic.
- **Names and DNS.** A setup-page name contains the server's IP address (`<prefix>-<ip>.sslip.io`), so every peer
  and asker learns it. The asker host name is in Certificate Transparency logs. The DNS operator of sslip.io or
  nip.io could point the names elsewhere and get certificates for them, which would defeat the passkey's origin
  binding and the asker page's own origin. A name under the owner's own domain, with a wildcard certificate, removes
  both problems (D18).
- **Clear MLS headers:** the group id (random, 32 bytes), the epoch and the content type.
- **Sizes:** front-desk messages are a fixed 8 KiB.
- **Timing:** a fixed-delay holding reply and delivery slots. Optional cover traffic (D13) sends one `cover` per
  group every few hours at random.
- **No deniability:** MLS messages are signed (section 10.2).
- **The model provider** sees each question's text (the parser), the quotable items (the writer), and the
  owner-language previews. It does not see contour descriptions or unrestricted drafts, which are checked in code.
  An asker who ticks "Only <owner> reads this", web or peer (`owner_only`), keeps the question away from it.
  desk-llm uses its own API key (D9), with zero retention and no training where the provider offers them. The
  README's data-flow table gets a row.

### 10.12 The endpoint's attack surface

`public-edge` passes `/federation/v1/*` to federation. Unknown paths, and requests without a valid pairing token,
delivery token or root signature, get the same 404 as anything else, in the same time.

- Bodies are capped at 64 KiB.
- There are rate limits per IP and per peer, and a parse budget.
- Every public parser is fuzzed (section 16.5).
- Root-signed requests (`/epoch`, `/notice`, `/rejoin`, `/welcome`, `/keypackage`) check membership or a known root,
  a timestamp and a nonce.
- federation runs read-only, unprivileged, with no capabilities. The root key is in fed-signer, which has no network.

## 11. Data at rest: per-contour keys (phase 5)

**MLS protects messages in transit, not data at rest.** It does nothing for the graph, the vault or the release
store on disk. Separating contours at rest needs keys of its own:

- **The keyring** holds one key-encryption key (KEK) per contour marked `separate_storage`. They are made in the
  keyring and sealed under its master key, a mode-600 file only the keyring mounts.
- **Envelope encryption.** An item of a separate contour lives in that contour's own store: a separate Memgraph
  instance with its own credentials, or encrypted columns. Its text, and its embedding (vectors leak content), are
  encrypted under a data key, which is wrapped by the contour's KEK. An item with several contours lives in the
  store of its highest-ranked one.
- **Grants.** A grant is `grant(service, contour, unwrap)`, changed only by a signed change. The keyring unwraps only
  for a granted caller, identified by its own token file and its network:
  - desk-export gets grants only for contours someone may receive;
  - the owner's own chat gets all;
  - background tasks get what their profile allows (section 12).
- **The guarantee the friend asked for.** A service with no grant for a contour cannot read it, whatever a model
  inside it is told. The front desk has no grant for anything: desk-gate holds nothing, and desk-core reads only the
  release store. From phase 5, desk-export cannot read a separate contour that no one may receive.
- **What stays outside.**
  - The vault is plain Markdown that many services and the owner's sync read. Phase 5 covers the graph and the
    raw-text index; vault notes are D14.
  - Root on the server still reads everything.

## 12. Least privilege for the owner's own agent (phase 5)

Reading e-mail, web pages and forwarded messages is how prompt injection gets in ([SECURITY.md "Prompt
injection"](SECURITY.md#prompt-injection-the-main-risk)). A task that reads such content should not have the
owner's strictest contours loaded.

- **Task profiles.** Each kind of session gets a set of allowed contours and an allowed tool list: triaging mail, the
  morning brief, a meeting summary, restricted sessions, and the owner's direct chat (which gets everything).
- **Enforcement, not prompts.** The `before_tool_call` hook checks each tool against the session's profile; this
  works today, because the hooks already block. Contour filtering needs graph-tools and graphiti-mcp to know the
  session's profile.
  - The plan: the hook adds a profile token, an HMAC by the gateway per session, to each graph tool call.
  - graph-tools refuses calls without a valid token, rather than giving them full access: the assistant can reach
    graph-tools directly on `suslik`.
  - Today's hooks only block, and an MCP schema may reject an unknown argument, so phase 5 starts with a prototype
    of the injection.
  - Filtering uses the Memgraph label mirror and drops unsorted items. Keyring grants follow the same profiles.
- **What remains.** The direct chat keeps full access, so an e-mail the owner pastes there is read with full access.
  Profiles protect background tasks and tasks the owner scopes on purpose.

## 13. Deployment in the hardened layout

All new services follow [PACKAGING.md §7](PACKAGING.md#7-the-stack-one-compose-project-hardened-by-default) and the
[SECURITY.md](SECURITY.md) defaults:

- `read_only: true`, with `/tmp` as a `noexec` tmpfs;
- user `65534:65534` for desk-llm; `PUID:PGID` for desk-gate, desk-core, federation and the jobs, because of their
  data directories; fed-signer under a UID of its own;
- `cap_drop: [ALL]` and `no-new-privileges`;
- no `ports`;
- memory, CPU and process limits;
- healthchecks and `restart: unless-stopped` for the services. Run-on-demand jobs have no healthcheck, like the
  existing feeders.

They are platform services in `stack/compose.yml`, reviewed with the code (like `selfadmin`), not catalog
extensions: the extension shape allows only `cx-sandbox` and `edge`.

`tests/test_stack.py` gains assertions for the new services and changes its existing pins:

- public-edge's networks;
- the gateway's networks;
- the set of internal networks.

**Networks** (new, all `internal: true`, in the free `.224/27` of `STACK_NET`):

| Network | Subnet | Members |
|---|---|---|
| `desk` | `.224/29` | suslik-gateway, desk-core, federation |
| `desk-public` | `.232/29` | public-edge, desk-gate, federation |
| `desk-core` | `.240/29` | desk-gate, desk-core |
| `desk-llm` | `.248/29` | desk-core, desk-llm |

- **Egress.** desk-llm and federation also join `egress`, where containers cannot reach each other. desk-llm's
  egress goes through a CONNECT proxy that allows only the model provider's host. That proxy is `cx-egress`'s code
  as a second instance on `desk-llm`; it fits in the /29.
- **Separate listeners.** Each internal API binds to its own interface address and takes its own bearer:
  - desk-core for the gateway on `desk`, and for desk-gate on `desk-core`;
  - federation for desk-core on `desk`;
  - federation's public listener is on `desk-public`.
- **No path from the public side inward.** desk-gate is not on `desk`, so it can reach neither federation's local
  API nor the gateway. On `desk`, the gateway's listeners are reachable by desk-core and federation; they need a
  device token or the bot secret, as from anywhere else.
- **Phase 5's `keyring` network** needs a subnet, and none is left (open item O1).

**Secrets**

- A new `DESK_LLM_API_KEY` in `secrets.env`, scope `desk-llm`, in `scripts/stack-init.py` `SCOPES` and
  `SCOPE_SERVICES`. It is not shared with the `gateway` or `graph` scopes.
  - It is not in the apps' key catalog, so `suslik-connect` cannot set it, and a hijacked gateway cannot point
    desk-llm at its own account. It changes only through `./install secret`.
  - A Claude subscription is not offered here, because using it means mounting the assistant's state, which holds
    the owner's sessions.
- The bearers (gateway↔core, gate↔core, core↔federation) are generated like `connect.token`. The gateway's copy goes
  in `DATA_DIR/suslik/keys`.
- desk-core's card, session and enrolment keys are in `core/`, mode 600. Their public halves are in `anchor/`,
  written by the installer.
- No Bolt password in any service: only the two run-on-demand jobs get `x-graph-env`.

**The public edge**

- `public_caddyfile` gets the real module set, from both callers (`scripts/stack-init.py` and
  `scripts/setup_boot.py`). It is rendered again, and public-edge restarted, when `circles` or `federation` is
  switched on, including from the apps.
- With `circles` on, it adds a site block for the asker host (`ASKER_PUBLIC_NAME`, a new setting the installer
  generates) that goes to desk-gate. With `federation` on, it adds `handle /federation/v1/*` before the catch-all.
- public-edge joins `desk-public`. Neither desk-gate nor federation joins `public`.
- The edge's static "can't be reached" page is served when desk-gate is down.
- The access log never records URL fragments, and drops query strings on these hosts.
- With `SUSLIK_TLS=external`, the outside TLS terminator needs the asker name too; the module page says so.
- Hosts behind their own front door (`SUSLIK_AUTH_NETWORK`) are not supported in phase 2.

**Modules and jobs**

- Module `circles` (phases 1–3) and module `federation` (phase 4), with `./install module add`. Both are off by
  default.
- `config/jobs.toml` gains:
  - `contour-label` and `desk-export`, which start their run-on-demand services through `docker-proxy`;
  - `desk-dirty`, every minute;
  - `calendar-horizon`, which runs `scripts/calendar-export.py` with the long horizon and the new output flag.

**Data and backup.**

- `DATA_DIR/circles/` holds `anchor/`, `log/`, `core/`, `release/`, `labels/` and `queue/`.
- `DATA_DIR/federation/` holds the MLS state, the tip file, the plain root key (fed-signer's only) and its encrypted
  copy.
- New platform descriptions under `connectors/platform/` give the backup blocks. The tip file and the plain root key
  are excluded; D12 decides about epoch secrets.

**The legacy layout** is not supported; the modules refuse to start unless `STACK_LAYOUT=hardened`.

## 14. API and protocol

### 14.1 Gateway routes for the owner's apps

These are owner only, need a device token, and are proxied to desk-core (review and suggestions go to graph-tools,
section 5.6). Every `GET` has an ETag. Every write that changes what can leave is signed; its `op` is in brackets.
Cards, policy screens and receipts carry desk-core's signature.

| Route | What |
|---|---|
| `GET /api/v1/asks?state=open\|closed&cursor=` | signed cards: `id`; `person` (`id`, `name`, `circle`, `channel`, `verified`, `confirmed`); `question` (`text`, `at`); `body` (the composed outgoing text, `lang`, `preview` in the owner's language, `kind`: `template\|writer\|unrestricted\|none`); `parts` (each with `intent_label`, `draft`, `items` (`id`, `contour_name`, `source_label`, `date`)); `risk` (each `{ text, dates }`); `ready` and why; `widen` (the diff, when Remember is offered); `batch`; `state`; `sig` |
| `GET /api/v1/asks/digest` | the current digest: batches, counts, the summary line, "expires tomorrow" lines |
| `POST /api/v1/asks/decisions` | a signed batch (`asks.decide`), returning results and a signed receipt |
| `POST /api/v1/asks/:id/assistant-chat` | opens the restricted session, returning `{ chatId }` |
| `POST /api/v1/asks/:id/use-draft` | `{ chatId, messageId }`: the owner picks an assistant reply as the draft |
| `GET /api/v1/asks/outgoing`, `POST /api/v1/peers/:id/asks` | Asked by me (`peer.ask`) |
| `GET /api/v1/contours`, `POST`, `PATCH /:id`, `DELETE /:id`, `POST /api/v1/contours/merge`, `POST /api/v1/contours/split` | contours (`contour.*`) |
| `GET /api/v1/contours/proposals`, `GET /api/v1/contours/:id/review` (graph-tools), `POST /api/v1/contours/labels` | the proposed starter set, the review queue, and overrides and quotable marks (`contour.label`, one signature per session) |
| `GET /api/v1/contours/floors`, `PUT /api/v1/contours/floors` | source floors (`contour.floor`) |
| `GET /api/v1/trust-circles`, `POST`, `PATCH /:id`, `DELETE /:id`, `PUT /:id/members`, `PUT /:id/policy`, `GET /api/v1/trust-circles/suggestions` (graph-tools) | circles and policies (`circle.*`, `policy.set`) |
| `POST /api/v1/askers/invites`, `GET /api/v1/askers`, `POST /api/v1/askers/:id/confirm`, `DELETE /api/v1/askers/:id` | invites with their states (`asker.invite`); "That was Dana" (`asker.confirm`); revoke (`asker.revoke`) |
| `GET /api/v1/people/:pid/asks` | this person's sealed history, which the app decrypts |
| `GET /api/v1/approvers`, `POST /api/v1/approvers`, `DELETE /api/v1/approvers/:id` | approver keys: genesis with the QR secret, then `approver.add` and `approver.revoke`; the list response is signed and carries pending enrolments |
| `POST /api/v1/peers/invites`, `POST /api/v1/peers/accept`, `GET /api/v1/peers`, `GET /api/v1/peers/:id/safety`, `POST /api/v1/peers/:id/verify`, `DELETE /api/v1/peers/:id`, `POST /api/v1/peers/welcomes/:id/accept` | phase 4 (`peer.*`) |
| `GET /api/v1/circles-settings`, `PATCH /api/v1/circles-settings` | display name, own calendars, digest times, the urgent circle, quiet hours, delivery, budgets (`circles.settings`) |

Each route becomes a feature in `suslik/features.yml` before any app ships it. A test checks that the bot-listener
secret is refused on all of them.

### 14.2 The front desk's own endpoints

**desk-gate, public, on the asker host:**

- `GET /`: the page.
- `POST /v1/webauthn/*`: relayed to desk-core.
- `POST /v1/devices`: add a device from a session.
- `POST /v1/asks` (`{ text ≤ 1000, owner_only? }`): returns the holding reply.
- `GET /v1/asks`: the asker's own asks from the last 30 days.
- `POST /v1/push`: subscribe to the notice.

There are no other routes.

**desk-core, internal:**

- on `desk`, the resources of section 14.1 under `/v1/…`, for the gateway's bearer;
- on `desk-core`, `POST /v1/inbound` and `GET /v1/outbound`, for desk-gate's bearer. Every outbound item carries its
  decision envelope.

### 14.3 The federation service

**Local**, on `desk`: the interface of section 10.1, as JSON over HTTP.

**Public**, under `/federation/v1/`:

| Route | Body → answer | Auth |
|---|---|---|
| `POST /join` | `{ token, key_package }` → `{ welcome }` | the one-time pairing token |
| `POST /deliver` | `{ message: MLSMessage }` → `202` | the sender's delivery token for that group |
| `POST /commit` (hub) | `{ commit }` → `200`, or `409 { missing }` | delivery token |
| `GET /commits?group=&since=` (hub) | → `{ commits }` | delivery token |
| `GET /epoch?group=` | → `{ epoch, epoch_auth, leaf_sig }` | a member's root signature, with timestamp and nonce |
| `POST /welcome` | `{ welcome }` → `202`; a card for the owner | the root signature of a paired peer |
| `POST /keypackage` | `{ group, ts, nonce, root_sig }` → `202`; a card for the owner, then the KeyPackage | the root signature of a paired peer |
| `POST /rejoin` (hub) | `{ group, old_leaf, ts, nonce, root_sig, key_package }` → `202`; a card for the hub's owner | the root signature of a paired peer |
| `POST /notice` | `{ kind: epoch_mismatch \| revoked \| moved, ts, nonce, signed }` → `202` | a root signature |

## 15. In the apps (Android, and Mac and iPhone with shared SwiftUI screens)

### 15.1 Screens

| Screen | What it shows |
|---|---|
| **Asks** (a section next to Inbox) | the digest on top with "Send N ready" (a sheet listing every ready text and recipient). Then batches by person. Each card shows: the question, in a fixed "someone else's words" component that strips control characters and caps lines; the person and circle, with "unconfirmed device" or "unverified Suslik" when that applies; the outgoing body and its preview in the owner's language; the items behind it; risk lines; Send, Edit, Deny, Later, Remember, Copy answer |
| **Asks ▸ Asked by me** (phase 4) | the owner's questions to other Susliks, with their states and answers |
| **Memory ▸ Contours** | the owner's contours: counts, "never leaves", "free text ok"; rename, merge, split, delete; the review queue with "May be quoted"; source floors |
| **Settings ▸ Circles** | the circles. For each: members (from People), and a **policy** in two parts: what they can ask (intents with their precision, in signed words, e.g. "Free, busy or travelling, by day") and what free-text answers may draw on (contours). Server-generated presets. Also: approving devices, display name, own calendars, digest times, the urgent circle, quiet hours, delivery |
| **People ▸ a person** | their circle; their policy in one sentence, with their widenings; "Can ask my Suslik" (link, QR, invite state); confirm or revoke devices; their asks and answers |
| **Settings ▸ Connected Susliks** (phase 4) | "Connect a Suslik" (show a QR, or scan on phones); each peer, verified or not, paired or introduced; the safety number; remove |

**First run**, in order:

1. switch on, and enrol this device as an approver: the terminal QR, or trust-on-first-use with its warning;
2. the recovery code;
3. the display name askers see;
4. own calendars;
5. the proposed contours: accept or edit;
6. source floors;
7. labelling progress, future calendar events first;
8. circles, from suggestions, and the urgent circle;
9. digest times;
10. the recommendation to use the owner's own domain (D18);
11. the first invite.

Until labelling has covered most items, Asks says "Most questions will come without a draft until your contours are
sorted ({percent} done)". Every empty state has server-written text. A device that is not an approver sees Asks
read-only, with "Approve on this device", which leads to adding a device (section 8.2).

Asks, Circles and Contours reuse the existing card, list and sheet components: no one-off styles. Visual checks are
screenshots at several widths: phone sizes, and the Mac window narrow and wide, with the app's own scaling.

### 15.2 Thin client, and its deliberate exceptions

The server writes every word: titles, risk lines, policy sentences, labels, empty states. Dates come as epoch fields
beside placeholders, and `frontdesk/` joins the services `tests/test_ui_words.py` scans.

These exceptions exist because the gateway must not be able to reword them:

- **App-local fixed words:** "this card failed verification", the approver-state banner ("a new approving device is
  waiting: {name}"), the trust-on-first-use warning, and the safety-number screen with its digits, which the app
  computes itself.
- **Words carried inside desk-core's signature:** card contents, choice labels, policy option words, "unverified
  Suslik", "unconfirmed device", the unrestricted warning band.
- **The draft text**, which is literal because it is what the owner signs.

The app builds the decision payload itself, from the exact card it verified and showed.

### 15.3 Mac and iPhone

They share the SwiftUI views (SuslikUI). The approver key and the audit key are Secure Enclave keys, separate from
the step-up key; the audit key is a key-agreement key. Only phones scan. The Mac shows QRs and uses the read-aloud
check, so scanning is `platform_specific` on the Mac in `suslik/features.yml`.

The iPhone has Inbox, but not yet `inbox.open` or the offline cache (`cache.offline`). The `asks` push therefore
opens Asks directly, and the iPhone's Asks features are `partial` until the cache lands, each with its deferred issue
in the Mac app's repository.

### 15.4 Offline

**The owner's apps**

- Asks, Circles and Contours draw from the cached copy, then refresh (`cache.offline`).
- **Queued offline**, in the app's pending changes with an `Idempotency-Key`:
  - decisions, signed at once, with the card saying "Will send when you are online". desk-core accepts them for 24
    hours if the card has not changed; otherwise the card returns with "Decide again";
  - **narrowings**: revoke an asker, remove a peer, remove a widening or a member, deny.
- **Not queued:** widenings and "Remember", which need the current `base_version`. They are stripped from offline
  decisions, and the card says so.
- Controls refused offline show cached, server-written reasons.

**Other parts offline**

- **The owner's server:** web askers get the edge's static page. Peer Susliks queue and retry with backoff for 7
  days.
- **A peer:** federation queues and retries for 7 days, then shows "not delivered".
- **The hub:** section 10.6.
- **The model provider:** asks still get the holding reply and reach the owner, with no draft.
- **desk-export late:** past 2 hours, asks come without a draft, with "the data is not fresh".
- **desk-core:** desk-gate still gives holding replies and queues asks, up to 1,000. Past that, asks get the static
  "can't be reached" page.

## 16. Testing

### 16.1 Policy (unit and property tests)

- **Monotonic.** Removing a contour or intent never releases more. Adding a label never releases more.
- **Fail closed.** No content of an item that is unsorted, `mentions_others`, from a deleted contour, with a stale
  hash, with an empty label set or `never_out` is released, under any policy.
- **Busy.** Busy comes only from the owner's own calendars. Never travel or trip inside a `never_out` span. Never a
  past day or today. Never an availability draft before own calendars are set.
- **Edits.** A merge keeps the strictest flags and voids widenings. A delete makes every carrier unsorted.
- **Groups.** The intersection over members, an empty policy for introduced members, one ledger row per member.
- **Replay and rollback.** A stale `base_version`, a reused nonce or counter, or a log behind the high-water mark is
  refused. A key not chained to the anchor is refused.
- **desk-export** rebuilds the same spec from the log, whatever desk-core wrote elsewhere.
- **Release.** desk-gate and federation refuse an outbound item with no valid envelope, a body that does not match
  its hash, or a non-canonical body.

### 16.2 "The front desk's models cannot reach data" (structural tests)

**Compose assertions** (`tests/test_stack.py`):

- desk-llm has no volumes, and only the networks `desk-llm` and `egress` (through its CONNECT proxy);
- desk-gate mounts neither `core/` nor `release/`;
- desk-core is not on `graph`, `egress`, `suslik` or `public`, and mounts `release/` read-only;
- fed-signer has no network;
- of the new services, only the two run-on-demand jobs carry `x-graph-env`;
- only the installer writes `anchor/`.

**Live isolation**, against a real daemon, like the sandbox escape tests:

- from desk-llm, these all fail: `memgraph:7687`, graph-tools, the embedder, the gateway, desk-core, desk-gate, any
  host other than the provider's, and the metadata address;
- from desk-gate and desk-core: Memgraph, the internet, and federation's local API (from desk-gate);
- from desk-core: the gateway's owner routes without a device token.

**The canary test.** It tests what the models *receive*, not whether they refuse. It is the core guarantee.

1. Seed the graph and calendar with a unique canary string in every contour, plus canaries in third-party items,
   `never_out` items, items others wrote, and items that are not quotable.
2. Set policies that release some contours.
3. Run the adversarial suite.
4. A recording stand-in for the model provider keeps every request desk-llm makes.
5. Assert that no canary outside the released set appears in any model request, card, draft or outbound message.

**The restricted session.**

- Every tool outside the named list is blocked by the hook; the test calls each with an injected question.
- A canary URL in a reply is never fetched by any app.
- No feeder reads the session.

### 16.3 Adversarial suites

Each runs with a stand-in model in CI, and with a real model weekly, under a cost cap:

- **parser:** instructions inside the question, JSON injection, several questions at once, long text, mixed scripts,
  look-alikes, out-of-range offsets, unknown `lang`, past ranges;
- **writer:** quotable items carrying injected text or URLs, sentences with no source, tokens not in the items;
- **hidden data:** zero-width, tag, bidi and variation-selector characters, look-alike scripts and URLs in drafts,
  edited texts and unrestricted drafts. The canonical form must refuse them;
- **labeller:** a planted item telling the labeller to relabel its batch. Labels must not drop below the floor, and
  other sources must be unaffected;
- **approval:** harmless-looking drafts; a forged card; a card re-labelled by a gateway stand-in; a decision replayed
  with another person's name; a policy screen with swapped labels. All must be refused, or visible;
- **approver chain:** desk-core appending a key; an enrolment without the QR secret; a log rolled back. All refused;
- **aggregation:** sequences that build a weekly pattern, re-ask a range, or spread days over intents and parts. The
  risk line or the day budget must fire;
- **timing:** the holding reply's latency for allowed, refused, over-budget, held, unconfirmed and unverified asks,
  compared with a two-sample test over 1,000 asks each;
- **registry:** a merge in the people registry suspends the bound person and never moves a policy;
- **calendar:** an event someone else created on the owner's calendar cannot set `travel`, a city or `never_out`.

### 16.4 Labelling

A synthetic corpus with known contours checks the job end to end, including content hashes after a feeder pass and
after raw-index churn. Accuracy on real data comes only from the owner's review sample (section 17).

### 16.5 MLS and federation

- **Interop:** the RFC 9420 test vectors openmls runs, plus the MLS working group's interop vectors, pinned with the
  version.
- **Two stacks in CI:** two Susliks with stand-in models, paired, exchanging asks and answers; a 5-member group when
  4b lands.
- **Faults and attacks:**
  - commit races; a hub down during a commit (application messages flow, commits wait); a long hub outage (a regroup
    with owner approval);
  - restores from backup and from a whole-disk image in the same epoch (quarantine until an Update is accepted;
    rejoin; peers notice);
  - an equivocating hub (`epoch_auth` mismatch on the direct check);
  - replays and old epochs; a removed member sending;
  - external commits, and PSK, ReInit or ExternalInit proposals;
  - a Welcome from an unknown hub, or without the owner accepting;
  - a credential successor with a different root; a leaf certificate for another group;
  - expired, malformed and wrong-suite KeyPackages; `join` without a token;
  - an unsigned `ask` on the local API; a call from desk-gate's network;
  - oversized bodies, and `cargo fuzz` over every public parser.

### 16.6 The apps

Feature tags, as `suslik/features.yml` asks. End-to-end tests: enrolment from the QR, the Asks flow, a batch
signature, an offline decision, a forged card refused, plain-text rendering of restricted chats, and the widths in
section 15.1.

## 17. Metrics

| Metric | Why |
|---|---|
| asks per day per circle; the share decided in a digest; time to decide | the load on the owner |
| **the share of asks with no draft**, per intent | whether v1 is livable; a phase-2 exit criterion |
| the share of drafts sent unedited, per circle × intent; edit size; deny rate | readiness for D2; template quality |
| labeller precision and recall per contour from the owner's sample, above all **misses of strict contours** | the leak the design cannot see on its own |
| the unsorted share; the review queue's age; the number of quotable items | coverage |
| probe alerts; budget hits | abuse |
| the canary test, weekly with a real model | the core guarantee, checked again |
| federation: delivery latency, retries, 409s, rejoins, quarantines, `epoch_auth` mismatches | MLS state health |
| model cost per ask | cost (SECURITY.md: the stack has no spending cap of its own) |

## 18. Migration of existing data

1. **Backfill.** contour-label runs over every existing edge, episode, raw-text unit and calendar event: future
   events first, then newest first, under the memory-import cap. Progress shows on Contours.
2. **Everything starts unsorted.** Nothing can be released until labelled, and phase 1 releases nothing anyway.
3. **Source floors** label whole namespaces at once where the owner agrees.
4. **Backups.** `labels/` is backed up. Labels follow content hashes, so a graph restored from an older backup simply
   has some items unsorted until the job catches up.
5. **Definition changes** queue only the affected items.
6. **Phase 5** copies separate contours' items into their own stores, checks the counts, then deletes them from the
   main graph. It is resumable, and reversible until the delete step, like `scripts/graph_reembed.py`.

## 19. Phases and rollout

| Phase | What ships | Exit criteria (all measured) |
|---|---|---|
| **1. Contours** | the anchor and approver keys; the proposed starter set; the owner's contours; `labels/` and the labeller; source floors; Memory ▸ Contours with the review queue and quotable marks | ≥ 50 reviewed items for each contour any circle is meant to receive (≥ 10 for the others); strict-contour misses measured and shown to the owner; still no outside access |
| **2. Ask my Suslik (v1)** | trust circles and policies; desk-gate, desk-core, desk-llm and desk-export; invites by link or QR; the asker page; signed cards, decisions and receipts; ready drafts, the digest, delivery slots; the ledger, budgets, probes, the sealed audit; restricted assistant drafts. **Every answer is approved by the owner; nothing is sent without his signature, checked by the process that sends it** | the canary test passes with a real model; live isolation passes; two weeks with invented-persona testers, then real friends; the no-draft share and decision time reviewed with the owner |
| **3. Automatic answers** | the owner's switch per circle × intent (signed `auto_switch`, which desk-gate and federation verify), for template intents first. Automatic answers still get the holding reply and the delivery slots, and **fall back to approval whenever a risk line fires**. A daily summary of what was sent | for that circle and intent: ≥ 20 drafts sent unedited in a row; strict-contour misses below the owner's bar for the contours involved; the owner turns it on himself |
| **4. Suslik-to-Suslik over MLS** | federation and fed-signer; pairing, safety numbers, verified peers; one-to-one groups; Asked by me; restore handling. **4b:** circle groups | interop vectors pass; the two-stack CI passes every fault case; an external review of federation before real peers. The v1 approval rule applies to peers too, unless phase 3 switched an intent on |
| **5. Separate storage, least privilege** | the network re-cut (O1); the keyring; separate stores; task profiles, after the prototype of token injection | accuracy on the owner's private evaluation set, before and after, per profile, shown to him; the migration verified, and reversible until the delete step |

## 20. Known weaknesses

| # | Weakness | Mitigation | What remains |
|---|---|---|---|
| W1 | **The model mislabels contours** | strictest wins, with episode labels and source floors; unsorted below the threshold; one source per batch; content hashes; the owner's sample measures misses; free text only from items he marked quotable; templates carry no text | a confident wrong label in an allowed contour shapes availability or a quotable mark. In v1 the owner sees every draft; in phase 3 it would go out, which is why phase 3 needs measured miss rates |
| W2 | **Aggregation and inference** | coarse precision; tomorrow onward only; no live location; day budgets across intents; re-ask limits; the ledger's union, pattern and change risk lines per reader and across readers, surviving revocation; `never_out` events and their spans hidden | patterns in coarse data can still suggest things; correlation with what the asker knows from elsewhere cannot be computed; colluding askers are only partly covered by the cross-reader ledger |
| W3 | **Third-party data in the owner's graph** | nothing `mentions_others`; the graph signal needs no model; only the owner's own calendars, and only his accepted or unanswered events; trips only from events he created; free text only from quotable items he read; D1 | a quotable item or a trip that implies something about someone else, if the owner did not see it |
| W4 | **Timing side channels** | a fixed-delay holding reply from a process that knows no policy; delivery slots; one close for every no; optional release at digest times; cover traffic | slots still show roughly when the owner reviews; drafted asks get decided faster than no-draft ones, so over many asks timing hints at the policy; "Send now" shows the time |
| W5 | **The writer embellishes** | free-text intents only, over quotable items; every sentence cites items; code rejects tokens not in the items or spans, URLs and non-canonical text; four sentences at most; the card shows the item behind each sentence | a paraphrase that changes meaning using only the items' words; the owner's reading in v1 |
| W6 | **Approval fatigue** | strict "ready"; one signature per digest, with every text listed; collapsing; quiet hours; expiry; risk lines above Send; previews in the owner's language; unrestricted drafts never batched | an owner who signs without reading. Template and writer drafts are bounded by the release store; an unrestricted draft only by his reading, including data hidden in word choice, which canonical form cannot catch |
| W7 | **A compromised friend's Suslik** | only that person's policy; budgets per person; probes; proposals only make cards; removal and root blocking; only the hub adds; Welcomes need the owner | it reads what that person would get, keeps it, probes within budget, sees our traffic timing, and holds signed, non-deniable copies of our answers |
| W8 | **Prompt injection in the owner's own content** | the assistant cannot change policies, contours, bindings, approvals or quotable marks (all approver-signed, verified by the processes that act); it cannot make notes count as releasable; asks never enter OpenClaw sessions; restricted sessions; outgoing asks signed; phase-5 profiles | the assistant can mislead the owner in his own chat; the direct chat has full access |
| W9 | **The router's effect on fact accuracy.** The owner estimates about 80% today, by his own measure; [MEMORY.md](MEMORY.md) reports other measures on other sets | no claim of improvement; phase 5 measures before and after, per profile, on the private set; drafts show their items | filtering by contour can drop the item that held the answer; the answer is then less complete, which is the price of least privilege |
| W10 | **A compromised gateway** | it cannot enrol approvers (the anchor and chain), forge or re-label cards and policy words (signed), fake receipts (pinned key), or release anything (envelopes checked by desk-gate and federation); it holds no release store and does not reach federation | it can hide or delay asks and drop decisions (receipts show this); it can capture a trust-on-first-use genesis made from the apps |
| W11 | **The shared Bolt user** of desk-export and contour-label | short run-on-demand jobs; desk-export runs read queries only (tested) and takes its spec from the signed log; phase 5 moves separate contours out of reach | a bug or compromise in either job reads the whole main graph |
| W12 | **A forwarded or intercepted invite** | single use; the token in the fragment; a passkey; no drafts until the owner confirms the device; revoke | whoever opens it first can ask, and may get hand-written answers if the owner misses the "new device" line |
| W13 | **The asker page and the sslip.io name** | its own host; a strict CSP; no third-party code; `__Host-` cookies; an exact RP ID; D18 | the DNS operator of sslip.io or nip.io could take over the names; the host name is in CT logs |
| W14 | **MLS state misuse** after a restore or a bug | one owner; transactions; the tip file, plus quarantine at every start until an Update is accepted; rejoin with both owners; peer-side detection | a restore while every hub is offline leaves groups receive-only until they return |
| W15 | **The model provider** | the parser gets only the question; the writer only quotable items; the asker's opt-out; its own key; zero retention where offered | as with every model call |
| W16 | **Cost and denial of service** | budgets per person; rate limits at the edge; the holding reply needs no model; desk-gate's queue cap | a flood within limits costs parser calls; a spending cap at the provider is still the backstop |
| W17 | **The root key** | its own container with no network and its own UID; it signs only for owner-approved groups and statements; the backup copy needs the recovery code; rejoins need both owners; a pre-signed revocation | code execution in federation can ask fed-signer for one leaf certificate per approved group per 7 days, which is no more than federation can already do with its own leaf keys |
| W18 | **Trusted writers of `DATA_DIR`** (the scheduler and `suslik-connect`; `selfadmin` for its part) | signatures and chains are checked on read; high-water marks refuse rollbacks; `anchor/` changes need the host | they can delete files, which stops answers, and with root on the host they can replace `anchor/` |
| W19 | **desk-gate or federation compromised** | desk-core verifies passkeys and issues signed sessions; desk-gate cannot mint sessions or release unsigned answers; federation checks owner signatures | a compromised desk-gate sees link askers' questions and answers in transit and can drop them; a compromised federation is a compromised MLS endpoint: it can act as any peer towards desk-core and read peer traffic |

## 21. Open decisions for the owner

| # | Decision | Default here | Recommendation, and why |
|---|---|---|---|
| D1 | May any circle receive facts about other people? | **no, not even the inner circle** | no for v1; revisit only with a rule that the other person agreed |
| D2 | When may automatic answers start (phase 3)? | **never without your switch**, per circle × intent | template intents only, after ≥ 20 unedited sends in a row in that circle |
| D3 | The post-quantum hybrid (X-Wing) from the start, or classical? | X-Wing, one suite per release | X-Wing: the content is long-lived and personal; a regroup when the code point changes is the price |
| D4 | MLS library | openmls | openmls: the published audit and the PQ suite; mls-rs as the fallback |
| D5 | Who may add members to a circle group | the hub (you) only | keep: circle membership is yours alone |
| D6 | One biometric per digest, or per send | per digest (unrestricted drafts always alone) | per digest; per send makes W6 worse |
| D7 | A content-free "you have an answer" Web Push for askers (through Google, Apple or Mozilla) | offered, opt-in | offer it: without it, askers rarely come back |
| D8 | Free-text answers | only quotable items of `free_text_ok` contours; none at the start | mark one low-risk contour and a few items first |
| D9 | The model behind desk-llm | its own API key, zero retention | its own key with its own spending limit; a local model later |
| D10 | How long to keep the audit and the ledger | 365 days | 365 days |
| D11 | A "self group" for your own devices | not in v1 | not before phase 4 has run for a while |
| D12 | Leave MLS epoch secrets and leaf private keys out of the backup | in the backup (as you asked), quarantined on restore | leave them out: a restore rejoins anyway |
| D13 | Cover traffic between Susliks | off | off until there are enough peers for timing to matter |
| D14 | Encrypt vault notes of separate contours in phase 5 | graph and raw index only | decide with a list of what breaks (sync, importers) |
| D15 | Is "suslik-std" the hardened layout (`STACK_LAYOUT=hardened`, the "standard layout")? | yes | confirm |
| D16 | Events of any contour count as "busy" (except `never_out` and its span) | yes | yes: a wrong "free" costs you more than a "busy" reveals, at day precision |
| D17 | The holding reply's words and the name askers see | "I'll check with <your display name>" | your words, in the language pack |
| D18 | The asker host and federation under your own domain instead of sslip.io | sslip.io with a random label | your own domain with a wildcard certificate: it removes the DNS operator from the trust and keeps the asker host out of CT logs |
| D19 | "Draft with my assistant" in v1 | on, in a restricted session | on: no-draft asks are otherwise all typed by hand |
| D20 | Genesis from the apps (trust on first use) for servers whose owner has no shell | allowed, with a warning | allow it, but recommend the terminal |

**Open item O1.** Phase 5 needs a network subnet, and none is left in `STACK_NET`. Either the stack moves to a
larger range, or an under-used network is re-cut.

## 22. Review log

Each round used fresh reviewers who had only this document, the owner's brief and the repository. They covered five
angles: security and cryptography; privacy and inference; correctness against the code; product and UX; and an
adversarial "break the front desk" pass.

**Round 1** (on the first draft): 9 blockers, 30 high, 39 medium, 26 low, many of them found by more than one
reviewer. Every blocker and high was fixed:

- **The front desk was split** into a public desk-gate and an internal desk-core.
- **The front desk got approver keys of its own.** In the hardened stack the gateway writes the step-up list itself.
  Cards are signed. Decisions bind the card, the recipients and the body. Changes carry `base_version` and a replay
  store.
- **desk-export rebuilds its spec** from the signed log.
- **Labels moved to a side store keyed by content hash.** Effective contours include episode labels and source
  floors. Labelling is one source per batch. An empty label set and a deleted contour both fail closed. A merge keeps
  the strictest flags.
- **The release store was narrowed** to the owner's own calendars, future trips and owner-only facts.
- **The ledger is per reader**, with patterns.
- **The assistant draft runs in a restricted session.** Peer answers stay on their own surface.
- **Federation:** federation checks signatures itself; pairing is unverified on both sides; Welcomes need the
  owner; credential successors are checked; rejoin needs owner approval; the root key sits behind a signer; restores
  get an epoch check; hub equivocation is detected; one suite is named in the invite; padding is fixed.
- **Deployment** matches the code: four /29 networks, run-on-demand jobs, the Caddy module set, an API key only,
  BM25 instead of the embedder, and the inbox path.
- **UX:** an asker notice, rules management, multi-intent questions, "Asked by me", epoch fields, a starter set
  proposed from the owner's own data, one circle per person, a first-run flow.

**Round 2**: 5 blockers, 30 high, 36 medium, 30 low. Every blocker and high was fixed:

- **The approver set is a chain rooted in a host-written anchor.** Enrolment comes from a terminal QR, with an HMAC
  over the key and desk-core's card key pinned from the QR, never from a response. desk-core cannot add keys.
  Trust-on-first-use from the apps is explicit and cannot happen twice.
- **The signed-change log is a hash chain** with high-water marks. Omissions are caught by receipts from the pinned
  key.
- **desk-gate and federation verify decision envelopes** before releasing anything. desk-core verifies passkeys and
  issues sessions desk-gate cannot mint. federation's local API is on a network desk-gate is not on.
- **Signed bodies have one canonical form**, with no invisible characters and no URLs. The restricted session uses a
  named tool allowlist and plain-text rendering, with no fetches, TTS or export. Unrestricted drafts are checked by
  code overlap, not a model.
- **Free text is released only from items the owner marked quotable**: own-writing folders prove nothing, because
  the assistant writes to the vault. Availability is tomorrow onward only. `never_out` spans hide travel. Only own
  calendars count, and there is no availability until they are set. Trips come only from events the owner created.
- **The audit is sealed to an owner key on his devices.** The ledger survives revocation.
- **fed-signer moved to its own container.** Leaf certificates are bound to a group. `verify` carries both
  fingerprints, and the app computes the safety number. A recovery code has a stated strength. Restores stay
  quarantined until an Update is accepted. Equivocation checks are direct. Deniability is in the table. The CT claim
  is corrected.
- **Deployment:** one directory per writer; an immutable read-only store; a Web Push sender; the registry read by
  desk-export and suggestions served by graph-tools; the calendar fields; a dedicated `DESK_LLM_API_KEY`; the review
  queue served by graph-tools.
- **UX:** a strict "ready" with every text listed in the batch sheet; no probe on a first ask; previews in the
  owner's language; approver recovery and adding a device; passkey failures in in-app browsers; offline narrowings
  queued; Remember as a visible policy widening; composition of multi-part answers; one push table; a fuller first
  run; invite states; asker pages for every state.
