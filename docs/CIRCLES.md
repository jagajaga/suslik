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

**Every model that reads an outsider's words holds no more of the owner's data than that outsider may receive. Its
output reaches the outsider only through deterministic code, and in v1 only as text the owner reads and signs.**

Separate containers, deterministic code, and signatures checked by the processes that send enforce this. Prompts do
not. Section 12 is explicit about a second, different threat: code execution inside one of the new containers. The
design limits what that buys an attacker, but does not claim it buys nothing.

| Part | What it is |
|---|---|
| **Contours** | the owner's own sensitivity labels on his data. Suslik proposes a starter set from his own data; he edits, merges, splits or deletes it. Every fact gets one or more labels, and the strictest wins |
| **Trust circles** | groups of people the owner sets. Each has a policy: which contours, which kinds of question, how precise an answer may be |
| **Front desk** | the only thing outsiders talk to. A public **desk gate** relays and holds no owner data. An internal **desk core** holds the policy and reads only a pre-filtered *release store*. One model with no data access turns a question into closed intents; another sees only items the owner marked quotable |
| **Approval (v1)** | in v1, **every** answer is a draft the owner approves (Send, Edit, Deny) before anything leaves. Send is signed by an approver key on his device. Approvals can widen a person's policy so later drafts come ready, but nothing is sent unsigned. Answering without approval is a later phase, switched on by the owner per circle and kind of question |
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
- Hiding anything from the server's root, or from the services that are root-equivalent on this stack (section 3,
  "Trust boundary").
- Making extracted facts more accurate. W9 says how to measure this design's effect on accuracy; no improvement is
  claimed.

**Rules carried over**

- **No vocabularies** ([NO_VOCABULARIES.md](NO_VOCABULARIES.md)). No code matches contour names or question words,
  and no list of contour names ships, in code or in settings. Contours are owner data, referred to by id.
  - The starter set is proposed by a model from the owner's own data. The prompt explains what a contour is, and
    prompts are allowed.
  - The labeller gets the owner's names and descriptions. A model given category names is what
    `suslik/src/memory-gate.js` does today; adding descriptions is new here.
  - Intent and precision ids are protocol identifiers.
- **Thin clients.** The server writes the words the apps show. Dates go out as epoch fields beside placeholders,
  never formatted into a sentence (`tests/test_ui_words.py`, `suslik/test/ui-words.test.js`). The apps stay
  offline-first: the cached copy first, then a refresh. Section 15.2 lists the deliberate exceptions: words the
  gateway must not be able to change.
- **Every app has every feature** (`suslik/features.yml`), or the gap has a deferred issue.

## 2. Terms

| Term | Meaning |
|---|---|
| owner | the person whose Suslik it is |
| asker | someone outside who asks: a person with a link the owner sent, or another Suslik. Bound to a *person* by an owner-signed record (section 6.1) |
| contour | one of the owner's sensitivity labels: an id plus his own name, description and flags |
| item | something that can carry contours: a graph fact (`RELATES_TO` edge), an episode (`Episodic`), a raw-text unit, a calendar event |
| quotable | an item the owner read and marked "may be quoted", for the circles he confirmed, bound to its content hash; the only free text that can be released (section 7.4) |
| trust circle | an owner-set group of people with one policy. In code `trust_circle`, never `circle` |
| policy | per circle, plus per-person widenings: allowed contours, allowed intents, a precision level per intent |
| intent | a value of the closed schema the parser outputs (section 6.3) |
| release store | the only owner data the desk core reads: future day states, confirmed trips and quotable items (section 7.4) |
| approver key | a device key whose enrolment chains back to the genesis in `anchor/` (section 8.2); it signs decisions and changes |
| signed logs | three hash chains of owner-signed records: `approvers`, `askers`, `changes` (section 8.2) |
| hub | the Suslik that created an MLS group; it orders the group's commits and relays its messages |

**Naming clashes**

- graph-tools already has "circles": groups of people found by Louvain clustering. They are `circles` in
  `graph-tools/engine.py` and the `circles` MCP tool in `graph-tools/server.py`, with their names kept in the
  gateway's `suslik/src/circle-names.js`. These *detected social circles* can be suggestions for trust circles, and
  are never the same object.
- [modules/suslik.md](modules/suslik.md) uses "front door" for an outside auth gateway. The front desk is unrelated.

## 3. What exists today

| Today | Where | Used here |
|---|---|---|
| One owner account (`users.role='owner'`, id 1) plus test accounts; no guest principal | `suslik/src/auth.js`, `suslik/src/server.js` | askers are a new principal, outside the gateway's `users` and `devices` |
| Pairing by a one-time code and a QR; `/pair` is a landing page that hands over to `suslik://pair` | `suslik/src/pairing.js`, `suslik/src/pair-page.js` | the invite and peer-pairing link patterns |
| Step-up signed requests: a P-256 key that the OS releases only after a biometric or passcode check; nonces in memory, valid 5 minutes. **In the hardened stack the gateway itself holds the device list and the TOTP secret** (`LocalPanel`) | `suslik/src/secrets.js`, `suslik/src/connect.js`, `suslik/src/main.js`, [API.md "Step-up"](../suslik/docs/API.md#step-up-one-device-key-a-fresh-confirmation-for-every-change) | the same OS facility for a **separate approver key**; the gateway's list cannot authorise anything that leaves (section 8.2) |
| Cards: an answer flows back into the chat's OpenClaw session as a prompt | `suslik/src/cards.js` (`answerPrompt`), `suslik/openclaw-plugin/suslik-cards/index.js` | **not** used for asks (section 8.1) |
| Payments: the owner approves with a `confirm` card; selfadmin reads the gateway's SQLite read-only to check the tap | `selfadmin/payments.py` | precedent for "the executor checks the approval itself"; here it checks a signature from a key the gateway cannot enrol |
| The inbox: items come from the bot listener and from the gateway's internal `notify` path (connections, add-ons), under one shared limit of 6 a minute and 40 an hour; targets are checked by `TARGET` | `suslik/src/inbox.js`, `suslik/src/main.js` | an `asks` item through the internal path, with its own limit, a dedupe key per digest and a new `suslik://asks` target |
| Content-free push (FCM, APNs). APNs shows an alert only for `message` and `test`; other kinds are silent background pushes | `suslik/src/push.js` | a new kind `asks`, with its own alert branch, that opens Asks directly |
| The Telegram mirror copies every owner chat, with one global switch | `suslik/src/telegram-mirror.js` | a per-chat "never mirror" flag |
| The memory gate: a model judges whether a save is sensitive, failing closed | `suslik/src/memory-gate.js` | the labeller's pattern |
| `before_tool_call` hooks block tools per session; MCP tools arrive prefixed with their server's name (`graph-tools__ask`). They block; they do not rewrite parameters | `suslik/openclaw-plugin/suslik-cards/index.js`, `openclaw/openclaw.template.json` | phase-5 task profiles (section 12) |
| One agent `main` for every chat; sub-agents get `agent:<id>:subagent:<uuid>` keys | `openclaw/openclaw.template.json`, `suslik/src/background.js` | the assistant draft uses a separate agent (section 8.3) |
| Memgraph Community: no roles, no label-based access, one database, **one Bolt user for every graph service** (`x-graph-env`) | [MEMGRAPH.md](MEMGRAPH.md), `graphiti/memgraph/graphiti_memgraph/driver.py`, `stack/compose.yml` | the front desk never gets the Bolt user; run-on-demand jobs do |
| graphiti-core saves episodes with a literal property map, so extra `Episodic` properties are lost; edges keep our own properties (`past_by`, `date_ok`) | graphiti-core's episode save query; `graph-tools/past_plans.py` | labels live in a side store, keyed by content |
| Raw-text units are numbered rows, re-made when a file changes, in a volume only graph-tools mounts | `graph-tools/rawindex.py`, `stack/compose.yml` | labels keyed by path, unit and hash |
| graph-tools is on `graph` and `suslik` only; `ask`, `about`, `recall`, `vault_search` read and call only the embedder. Its HTTP routes have no auth of their own; the gateway gates them owner-only | `graph-tools/server.py`, `graph-tools/lexicon.py`, `suslik/src/graphs.js` | the owner's review queue and item search (section 5.6) |
| Namespaces (`group_id`) per source, from `scripts/sources.py`: `tg_`, `tgchat_`, `wa_`, `wachat_`, `gmail_`, `notes_`, `meetings`, `location`, `cx_…`, `main` | `scripts/sources.py`, the feeders | source floors, keyed by source id (section 5.4) |
| `canonical_id` (`owner`, `person:<id>`, `name:<key>`) and `person_id` on entities. A `person_id` is never stored for a single-token name | `graph-tools/identity.py`, `graph-tools/link_people.py`, `graph-tools/people_link.py` | the "about the owner only" rule |
| The people registry: SQLite in WAL mode under `OPENCLAW_CONFIG_DIR`, written by the assistant's skill; it merges on its own. A read-only mount of a WAL database fails | `openclaw/skills/people-registry/people_registry.py`, `graph-tools/people_link.py` | the front desk keeps its own bindings; a snapshot for merge events (section 6.1) |
| Calendar: an hourly export of every non-generated calendar of every account, shared and subscribed included. `data/calendar-upcoming.jsonl` (7 days, fixed path) carries `self_response`; calendars are named by display name; no event type or creator is exported | `scripts/calendar-export.py` | new fields and an output flag (section 7.4) |
| The assistant mounts the vault read-write (only `Telegram/` is read-only) | `stack/compose.yml` | no folder proves who wrote a note, so free text needs the owner's quotable mark |
| `cx-egress` grants hosts per run, through its control socket, with a per-run token | `stack/cxegress/proxy.py` | not reused as is; desk-llm gets a key-injecting proxy (section 13) |
| The hardened layout, also called the "standard layout": split internal networks, per-service secrets, `cap_drop`, `no-new-privileges`; each network has its own subnet in `STACK_NET`, and `.224/27` is free | [PACKAGING.md §7](PACKAGING.md#7-the-stack-one-compose-project-hardened-by-default), `scripts/stack-init.py`, `tests/test_stack.py` | four new /29 networks (section 13) |
| The public edge: `public_caddyfile` renders `stack/public/Caddyfile.tmpl` with an empty module set, one site, and only when module `suslik` is on; `scripts/setup_boot.py` renders a setup-mode variant; `switch_now` starts only the services it adds | `scripts/stack-init.py`, `scripts/setup_boot.py`, `scripts/connector.py` | a module set, a second site, a restart of the edge (section 13) |
| `./install module add` answers nothing without a terminal and re-runs setup when run again; interactive sign-ins have `./install module login NAME` | `scripts/installer.py` | enrolment uses `module login circles` |
| Backups follow each platform description's `backup` block | `connectors/platform/*/connector.json`, `scripts/backup.py`, [modules/backup.md](modules/backup.md) | descriptions for `circles` and `federation` with explicit excludes |
| Owner modules can hide MCP tools (`hideTools`) | [modules/owner-modules.md](modules/owner-modules.md) | precedent for per-task tool limits |

**"suslik-std".** The brief asks for the hardened "suslik-std" layout. The name is nowhere in the repository. This spec
takes it to be the hardened layout (`STACK_LAYOUT=hardened`, the repository's "standard layout", the only one
`./install` makes). D15 asks the owner to confirm.

**Trust boundary.** Root on the host has everything. On this stack, so do the holders of `docker-proxy`: the scheduler
and `suslik-connect`. Both mount `DATA_DIR` read-write and can start containers ([SECURITY.md "The
scheduler"](SECURITY.md#the-scheduler): "a job can still do anything to this installation"). This design treats all
three as root.

Everything below defends against:

- outsiders;
- the models;
- the assistant, and anything injected into it;
- the gateway;
- the new containers (section 20).

It does not defend against root, or against the two holders of `docker-proxy`. The assistant does not mount `DATA_DIR`.

## 4. Architecture

```mermaid
flowchart LR
  web["asker's browser"] -->|HTTPS, asker host| pe["public-edge"]
  peer["friend's Suslik"] -->|HTTPS /federation/v1| pe
  pe --> gate["desk-gate<br/>(sessions, queue, release check)"]
  pe --> fed["federation<br/>(MLS, Rust)"]
  fed --- sig["fed-signer<br/>(root key, no network)"]
  fed --> fegr["fed-egress"]
  gate <--> core["desk-core<br/>(policy, cards, ledger)"]
  fed <--> core
  core <--> llm["desk-llm<br/>(no data, no key)"]
  llm --> lp["desk-llm-proxy<br/>(adds the API key)"]
  lp --> mp["model provider"]
  core --- rs[("release store<br/>read-only")]
  ex["desk-export<br/>(run on demand)"] -->|writes| rs
  ex --> mg[("Memgraph")]
  lab["contour-label<br/>(run on demand)"] --> mg
  sg["suslik-gateway"] <-->|signed cards and decisions| core
  apps["owner's apps"] --> sg
```

| Component | Code (new) | Runs as | Networks | Holds; mounts |
|---|---|---|---|---|
| **contour-label** | a feeder-style job beside `graphiti-feeder/` | run-on-demand service, profile `feeder`, started by the scheduler | `graph`, `egress` | Bolt, the extraction key. Reads: vault, calendar sidecar, `log/changes/`, `anchor/`. Writes `labels/` |
| **draft-check** | `frontdesk/`, check entry point | run-on-demand service, profile `jobs`; no model, no egress | `graph` | Bolt (read). Reads `labels/`, `check-in/`. Writes `check-out/` |
| **desk-export** | `frontdesk/`, export entry point | run-on-demand service, profile `jobs` | `graph` | Bolt (read). Reads: vault, calendar sidecar, the registry snapshot, `labels/`, `log/`, `anchor/`. Writes `release/` and its own mark |
| **desk-gate** | `frontdesk/`, gate entry point | service, module `circles` | `desk-public`, `desk-core` | `queue/` (asks until delivered; passkey public keys; sessions). Reads `anchor/`, `log/approvers/`, `log/askers/`. **No release store, no `circles.db`, no `changes` log** |
| **desk-core** | `frontdesk/`, core entry point | service, module `circles` | `desk`, `desk-core`, `desk-llm` | `core/` (`circles.db`), `log/` (writes all three chains), `check-in/`. Reads `release/`, `check-out/`, `anchor/` |
| **desk-llm** | `frontdesk/`, model entry point | service, module `circles` | `desk-llm` only | nothing: no mounts, no database, **no key** |
| **desk-llm-proxy** | Caddy | service, module `circles` | `desk-llm`, `egress` | the model API key (its own scope). Forwards only to the provider's API host, adding the key and stripping any the caller sent |
| **federation** | `federation/` (Rust, openmls) | service, module `federation` (phase 4) | `desk-public`, `desk` | MLS state. Reads `anchor/`, `log/approvers/`, `log/askers/`. Outbound only through fed-egress |
| **fed-signer** | `federation/`, signer entry point | service, module `federation` | **none** (`network_mode: none`); a Unix socket on a volume shared with federation only | the root key, under a UID of its own |
| **fed-egress** | a CONNECT proxy in static mode (a new mode of `stack/cxegress/proxy.py`) | service, module `federation` | `desk-public`, `egress` | nothing. Allows any public host on 443 and refuses private, loopback, link-local and the stack's own addresses |
| **keyring** (phase 5) | `keyring/` | service | its own network (O1) | per-contour key-encryption keys (section 11) |

Under `DATA_DIR/circles/` every directory has **one writer**. Directories are mounted, never single files, so a file
that is renamed into place shows through.

| Directory | Writer | Backed up |
|---|---|---|
| `anchor/` | `./install module login circles` on the host, or the one `suslik-connect` verb `circles.genesis` (section 8.2) | yes |
| `log/approvers/`, `log/askers/`, `log/changes/` | desk-core | yes |
| `core/` | desk-core | yes |
| `check-in/` | desk-core | no |
| `check-out/` | draft-check | no |
| `release/` | desk-export | no (rebuilt) |
| `labels/` | contour-label | yes |
| `queue/` | desk-gate | no |
| `marks/<reader>/` | each reader of the logs, for its own high-water mark | **no** |

The gateway gains owner routes that proxy to desk-core, the way `suslik/src/meetings-proxy.js` proxies the meetings
server: owner only, behind `requireDevice`. The assistant holds the bot-listener secret, not a device token, so it
cannot use those routes; a test pins this.

The gateway holds no release store, sees no MLS state, and cannot approve, enrol or forge a card.

## 5. Contours (personal to each owner)

### 5.1 Data model

Definitions live in `circles.db`. Every change is a record in the `changes` log (section 8.2).

```
contour(
  id TEXT PRIMARY KEY,            -- "ct_" + 8 random base32 chars; never shown, never derived from a name
  name TEXT, description TEXT,    -- the owner's words, in his languages
  rank INTEGER,                   -- strictness order, for storage placement in phase 5; hidden in the apps until then
  never_out INTEGER,              -- 1 = no content is ever released; its events count only as busy (section 7.4)
  free_text_ok INTEGER,           -- 1 = its quotable items may be phrased by the writer model
  separate_storage INTEGER,       -- phase 5
  version INTEGER,                -- goes up when the description changes, not the name
  created_at, updated_at, deleted_at)
```

Two pseudo-contours are known to code by role, not by name. **No content of an item in either is released, under any
policy:**

- **unsorted**: there is no label row, the label set is empty, the label is below the threshold, it comes from an
  older definition version, or its content hash no longer matches. An item that carried a contour since deleted is
  unsorted too.
- **mentions-others**: the item is about, or names, someone other than the owner.

There is no "not sensitive" state. The owner gives such items one of his own contours (for example one he calls
"anyone may know"), and a policy allows it like any other.

### 5.2 Where labels live

`labels/labels.db` is written only by contour-label, in `journal_mode=DELETE`, so its readers can open it with
`mode=ro&immutable=1`. Labels are keyed by what the item says, not by storage row:

```
label(kind TEXT,                  -- edge | episode | unit | event
      key TEXT,                   -- edge or episode uuid; "path#unit" for a raw-text unit; calendar event id
      sha256 TEXT,                -- of the text the label was made from
      contours TEXT,              -- JSON list of contour ids
      by TEXT,                    -- floor | model | owner
      conf REAL, contour_v INTEGER, mentions_others INTEGER, states_detail INTEGER, source TEXT, labelled_at)
```

- **Effective contours** of an edge: its own labels, plus the labels of every episode in its `episodes` list, plus the
  floor of each episode's source. The strictest wins: an item is releasable only if every effective contour is
  allowed.
- **`states_detail`** is the model's flag for "states an exact time, place or routine". The owner sees it when he
  decides whether to make an item quotable.
- **Owner overrides** come from the `changes` log and replace model labels for that item and hash. They cannot go
  below a floor unless the owner changes the floor.
- **Lowering a label away from a `never_out` contour** always needs the owner's review, never just a model.
- **A Memgraph mirror** of edge labels (a `contours` property, like `past_by`) is optional. It serves phase 5's
  filtering and is never authoritative. A round-trip test checks that a feeder pass keeps it.

### 5.3 Labelling at ingest

contour-label runs after the feeders. It picks up items with no label, a changed hash or an old `contour_v`, and
items queued by an edit (section 5.5).

- **One source per batch.** A batch holds one episode or one namespace-day, never a mix. **Calendar events are labelled
  one per batch**, so a planted invite cannot steer the labels of the owner's real events.
- **Labels only add strictness.** Model labels are joined to the floor and never replace it. Sources whose text others
  write (chats, group chats, mail, meetings) always keep their floor.
- **What the model sees and returns.** It gets the owner's contour names and descriptions, then the items. Per item it
  returns:
  - contour ids, each with a confidence;
  - `mentions_others`;
  - `states_detail`;
  - for calendar events, `is_trip` and an ISO 3166 country code.

  The output is schema-checked, and unknown ids are dropped.
- **The graph sets `mentions_others` too**, with no model: an edge is about the owner only if one end has
  `canonical_id='owner'` and the other end has no `person_id`, no `person:` or `name:` canonical id, and no person
  type in its `labels`. The graph's answer always wins.
- **Raw-text units** are labelled from the vault, which contour-label mounts read-only, cut the same way
  `graph-tools/rawindex.py` cuts them.
- **Order and cost.** Future calendar events go first, then the newest items, under the memory-import cap
  (`scripts/memory_import.py`), cached by content hash. The job never edits or deletes a fact.
- **The threshold** is 0.7 by default, per contour. Below it the item is unsorted and goes to the review queue.

### 5.4 Source floors

The owner maps a source to floor contours with a signed change. Sources are keyed by source id from
`scripts/sources.py`, not by string prefix, so group chats (`tgchat_`, `wachat_`) are separate sources from
one-to-one chats. A floor is always part of an item's effective contours.

Suslik suggests floors from each source's description (`scripts/connectors_registry.py`,
`connectors/catalog/*/connector.json`) through the model. The owner confirms each one.

### 5.5 The starter set and editing

**The starter set.** When the module is switched on, contour-label samples the owner's items: random, across every
source, a few hundred at most, under the cap. The model proposes six to ten contours, each with a name and a
description in his language.

- The owner accepts, renames, merges, deletes or adds before anything is labelled.
- No list exists in code or settings. The brief's kinds of thing (health, money, state and legal, intimate, work,
  logistics, tastes, home) are what the model is likely to propose, not something that ships.

**Edits.** Each edit is a signed change. Before the owner confirms, the app shows "N items will be checked again; answers
drawing on them pause until then, about {duration}, about {cost}".

| Edit | What happens |
|---|---|
| rename | the name only; nothing is labelled again |
| change the description | `version` goes up; the contour's items are queued and unsorted until labelled again |
| merge A into B | A's items get B; the merged contour takes the strictest flags (`never_out` if either had it, `free_text_ok` only if both had it, the higher rank). A policy allows B only if it allowed **both**. Widenings, quotable confirmations and phase-3 switches that name A or B are voided. The owner sees what narrowed |
| split A into A1, A2 | A's items are queued and unsorted until labelled into A1 or A2. Policies, widenings, quotable confirmations and switches naming A are voided |
| delete A | **every** item that carried A is queued and unsorted, even with other labels, so a delete never weakens an item. Policies drop A |
| change flags | takes effect at the next export |

### 5.6 The review page and quotable items

Memory ▸ Contours in the apps (section 15).

**Per contour** it shows the name, the item count, the share labelled by floor, by model and by the owner, and the
queue.

**The queue** holds low-confidence items and a random sample of confident ones for measurement (section 17). Each
item offers "Right", "Move to…" and "Also…".

**Quotable items.** For a `free_text_ok` contour, the owner can mark items "May be quoted" in three places:

- the queue;
- "Find items to quote", a search over that contour's items (graph-tools, owner only);
- a no-draft free-text card, which offers "These could answer it: make quotable?".

**What the owner confirms.** The mark shows the `states_detail` flag and the circles that would receive the item, and
the owner confirms for those circles. A later widening that adds receivers lists the affected quotable items again;
until the owner confirms them, they are not released to the new circles. If an item's text changes (a merge or
consolidation), the mark lapses and the owner is told.

**One signature covers a whole review session.** It covers only items the app itself rendered: the app hashes the
canonical text it showed and signs those hashes. desk-export refuses a mark whose hash does not match the item.

**The data path.** Review items are unreleased text, so desk-core never sees them. The gateway reads the queue and the
search from graph-tools, owner-only, as with the graph views in `suslik/src/graphs.js`. graph-tools reads `labels/`
and `log/changes/` (for contour and circle names), both read-only.

## 6. Trust circles and policies

### 6.1 Data model (in `circles.db`; each change also a signed record)

```
person(id TEXT PK, display TEXT, registry_id TEXT)                -- bound by an owner-signed record in log/askers
trust_circle(id TEXT PK, name TEXT, urgent INTEGER)               -- the owner's names; none built in
circle_member(circle_id, person_id)                               -- v1: each person in at most one circle; log/askers
policy(circle_id, contour_id, allowed)                            -- a missing row means not allowed
policy_intent(circle_id, intent, allowed, precision)
person_widening(person_id, intent | contour_id, precision, made_from_ask)   -- "Remember" (section 8.4)
auto_switch(circle_id, intent, on)                                -- phase 3; all off in v1; log/approvers
asker(id, person_id, channel: link | peer, credential_ids, confirmed, revoked_at)   -- log/askers
person_summary(person_id, released_days, released_trips, until)   -- released dates and trips, no texts; kept after revoke
```

- **Bindings are the front desk's own.** The `askers` log holds signed records: asker id → person, person → circle,
  credential → asker, display name. desk-gate and federation read it, so they can check who an answer is for. The
  app verifies it, so the name on a card comes from a record the owner signed, not from desk-core.
- **The people registry is display only.** It cannot move policy. The `link-people` job, which already runs as the
  scheduler with the registry mounted, writes a snapshot of `merged_into` and split events in
  `journal_mode=DELETE`. desk-export reads it and reports a merge or split that touches a bound registry id. desk-core
  then suspends that person's askers until the owner re-signs the binding. If the snapshot cannot be read, the
  export stops rather than guessing.
- **One circle per person in v1.** A person's policy is their circle's, plus widenings the owner signed. Several
  circles per person would mean either the intersection, which quietly cuts what a friend gets, or the union, which
  leaks.
- **Moving a person to another circle** voids their widenings (the app lists them first), redrafts their open asks
  under the new policy, and keeps their ledger.
- **Deleting a circle** moves its members to no circle and redrafts their open asks.
- **A person in no circle** gets nothing released. The invite sheet asks for a circle, and "none" is an explicit
  choice.

### 6.2 Suggestions

Suslik suggests circles and members, and never applies them. graph-tools computes the suggestions, owner-only through
the gateway, from the people registry, how often and how recently the owner talks to each person, and the detected
social circles. The owner's own circle names are the only categories; before he has any, the model proposes names.
desk-core never sees the suggestions.

Policy presets are generated from the owner's own contours and the intent ids. None ships.

### 6.3 Intents and precision (the closed schema)

The parser can output only this. A strict JSON schema in code refuses unknown fields, and every enum is closed:

```
{ "asks": [                                        // 1–3 parts of one question
    { "intent": "availability" | "whereabouts" | "plans" | "recommendation" | "preference" | "status"
                | "meeting_request" | "other",
      "range":  { "from": "YYYY-MM-DD", "to": "YYYY-MM-DD" } | null,
      "topic":  [ [start, end], … ] | null } ],    // offsets into the asker's own text, ≤ 3 spans of ≤ 80 chars
  "about": "owner" | "someone_else" | "unclear",
  "lang":  "<a tag the language pack has>" }       // anything else becomes the owner's language
```

- **Ranges** are clamped in code to the period from tomorrow to 366 days ahead. A part whose range falls entirely
  outside that is `no_draft`, and the card says "today is never answered automatically". The asker page says so too.
- **The parser writes no free text.** `topic` holds offsets into the asker's text, so it can neither invent content nor
  smuggle any. A fully steered parser can only choose among intents this person is allowed anyway.

| Intent | Reads | Precision, coarsest first | Written by |
|---|---|---|---|
| availability | the day table | `none`, `free_busy_day`, `free_busy_travel_day`, `half_day` | a template |
| whereabouts | the trip table | `none`, `country`, `city` | a template |
| plans | both, joined per stretch ("away in {country}, {from}–{to}; free after {date}") | the lower of the two | a template |
| recommendation, preference | quotable items, ranked by BM25 against the topic spans | `none`, `quotable_items` | the verbatim-quote template ("<owner> wrote: «…»"), or the writer model, constrained (section 7.5) |
| status | quotable items, newest first | `none`, `quotable_items` | as above |
| meeting_request | availability | as availability | a template, plus a pending proposal (section 7.7) |
| other, or `about` ≠ owner | nothing | — | no draft: the owner writes, or uses "Draft with my assistant" (section 8.3) |

**Composition.** The server joins the parts' drafts into **one** outgoing body. If any part has no draft, the card is
not ready, and Send means "edit first".

**Templates** are language-pack text, and the owner can rewrite them per language (Settings ▸ Circles ▸ Wording).
Precision is enforced in code twice: when the release store is written (the finest any circle allows), and per ask
(this person's level). No template releases titles, attendees or exact places, or anything finer than half a day.
**Free text** is bounded by what the owner read when he made an item quotable.

## 7. The front desk

### 7.1 The flow in v1 (every answer approved)

```mermaid
sequenceDiagram
  participant A as asker
  participant G as desk-gate (or federation)
  participant C as desk-core
  participant L as desk-llm
  participant O as owner's app
  A->>G: question + passkey assertion over it (or MLS)
  G-->>A: "I'll check with <owner>" after a fixed delay
  G->>C: the ask, with its gate-assigned id and the assertion
  C->>C: verify the assertion, budgets, policy
  C->>L: question text only (parser)
  L-->>C: intents (schema-checked)
  C->>C: release store lookups, coarsening, ledger
  C->>L: quotable items and topic spans (writer, free text only)
  L-->>C: sentences citing item ids (checked in code)
  C->>O: card signed by desk-core
  O->>C: decision signed by an approver key
  C->>G: the answer with its decision envelope
  G->>G: verify signature, body, recipient
  G-->>A: at the next delivery slot: exactly the signed body
```

1. **Authenticate.**
   - **Link askers.** desk-gate holds the passkey public keys and issues opaque, short-lived session ids (15
     minutes). Every ask also carries a user-verified WebAuthn assertion over a gate challenge and `sha256(text)`.
     desk-gate checks it and passes it on; desk-core checks it again against the credential in the `askers` log. So
     neither a compromised gate nor a compromised core can ask as Dana.
   - **Peers.** An MLS message from a group (section 10).
   - **Anyone else** gets the same 404 as any unknown path.
2. **Holding reply.** The receiving process (desk-gate, or federation) answers every authenticated ask after a fixed
   delay (2 s, plus up to 1 s of jitter): "I'll check with <owner's display name>", in the asker's language. It
   assigns the ask id, records which asker sent it, and only then queues it for desk-core. Neither the reply's timing
   nor its words depend on budget, holds, policy or the question.
3. **Budgets and audit** are counted per person, across all of that person's askers (section 7.6).
4. **Parse.** Only the question text goes to the parser on desk-llm. If the output fails the check, the ask is
   `other`. If the asker ticked "Only <owner> reads this", no model sees the question at all: there is no parser,
   no writer, no preview and no assistant draft.
5. **Policy** (desk-core, code). Person, then circle, then policy plus widenings, give each part `draft` or
   `no_draft`. Every part is `no_draft` when the person is over budget, under a probe hold, or on an unconfirmed
   device.
6. **Retrieve and coarsen.** Only the lookups the intent allows, only in the release store, filtered again by this
   person's contours and coarsened to this person's precision.
7. **Write.** A template, or the writer model (section 7.5).
8. **Card.** desk-core signs it (section 8.2). In v1 nothing else happens until the owner decides.
9. **Re-check and deliver.** At send time desk-core checks the cited items, the recipients and the person's state
   again. If any changed, the card returns with "This ask changed".

   Otherwise the answer goes to desk-gate or federation **with its decision envelope**. Before sending, at the next
   slot, that process checks:
   - the approver signature, against the chain from `anchor/`;
   - the canonical body, against `body_sha256`;
   - the recipient: `to` names the asker and person, which must match the asker that sent this ask id and the
     `askers` log;
   - the nonce.
10. **Close.** desk-gate and federation close every ask on their own clock at `ask_ttl` (default 7 days) unless they
    delivered a verified answer first. Deny, Later and holds look the same: `closed`, with nothing sent. A refusal
    the owner chooses to send is an answer like any other, and the card says the asker will see it.

### 7.2 Why "no" and "asking the owner" look the same

Every ask gets the same holding reply, from a process that knows no policy, after a delay that depends on nothing.
After that, only two things can happen: a signed answer, or a close at `ask_ttl` on the receiving process's own
clock. Phase 3 keeps this: automatic answers also get the holding reply and go out at delivery slots. W4 lists what
timing still reveals.

### 7.3 Delivery slots

A signed answer does not go out the moment the owner taps Send, because that would show when he is awake. It goes
at the next slot: every 30 minutes, at a random offset inside the slot, and never sooner than 10 minutes after the
ask.

- **"Release only at digest times"** hides more, at the cost of slower answers.
- **"Send now"**, per batch, shows the time, and the card says so.

### 7.4 The release store and desk-export

desk-core never reads the graph, the vault or the calendar. desk-export, a run-on-demand job, writes the release
store. It runs every 15 minutes, and within a minute of a signed change: a 1-minute scheduler job (`desk-dirty`)
compares the head of each log with desk-export's mark. The store is SQLite in `journal_mode=DELETE`, renamed into
place. desk-core opens it with `mode=ro&immutable=1` and reopens it when `written_at` changes. If it is more than 2
hours old, every ask gets no draft.

**desk-export does not trust desk-core.**

1. **Replay.** It verifies all three log chains back to `anchor/`, checks every record's signature against approver
   keys that chain to the genesis, and refuses any log behind its own mark in `marks/desk-export/` (section 8.2).
   From the logs it computes:
   - the policies and widenings;
   - the union of allowed contours and intents;
   - the finest precision per intent;
   - the quotable marks and their circles;
   - the owner's own calendars;
   - the confirmed trips.

   It enforces unsorted, `mentions_others`, `never_out` and the precision caps itself.
2. **Select.**
   - **Calendar events** count only from calendars the owner marked as his own: a signed setting, keyed by calendar
     id and shown with each calendar's account. Events on other calendars are someone else's schedule, and are
     ignored.
   - **New calendars.** A calendar seen for the first time and not yet classified makes availability not ready, and
     the inbox asks "Is this your calendar?". **Until his calendars are marked, no availability draft is made at
     all.** A false "free" must not go out pre-ticked.
   - **On his calendars:** events he organises or accepted count. An unanswered event counts as plain `busy`. A
     declined event is ignored.
   - **Edges are never exported as facts** unless they are quotable. **Episodes and raw-text units are never
     exported.**
3. **Coarsen**, in code, to the finest precision anyone has:
   - **Availability.** A day table, `day(date, half ∈ am|pm|all, state ∈ free|busy|travel)`, from **tomorrow on**
     only.
     - Titles, attendees, places and descriptions are dropped before a row is written.
     - **Every event counts as `busy`**, whatever its contour, including `never_out` and unsorted events (D16):
       busy carries no content, and leaving an event out would create a visible hole.
   - **Trips.** A trip exists only after the owner confirms it once, which the digest offers as "Is this a trip?
     {country}, {from}–{to}". Until then its days are plain `busy`.
     - Candidates are events the owner created himself (`organizer_self`, with an event type that is not created
       from mail) that the labeller marked as trips.
     - Confirmed trips give `travel` days and `trip(date_from, date_to, country, city)` rows: the country is the
       labeller's ISO code, and the city is released only if the owner confirmed it too.
     - **A trip that overlaps any `never_out`, unsorted or still-labelling event becomes plain `busy` on every
       day**, with no trip row, so nothing hidden shapes it.
     - **A trip already under way** is released as plain `busy`, and a trip is released as travel only when it
       starts at least `trip_lead_days` (default 3) ahead. Otherwise "travelling from tomorrow" would say the home is
       empty now.
     - **Live location** (`location` episodes) is never used.
   - **Quotable items.** For each mark the owner confirmed: the item's text, contours, date, source kind and the
     circles it may go to. The mark binds the content hash. A fact extracted from someone else's message, or from a
     note the assistant may have written, can carry text an attacker chose. A folder of "own writing" proves
     nothing, because the assistant writes to the vault.
4. **New calendar fields.** `scripts/calendar-export.py` gains, for the long horizon only:
   - an output-path flag;
   - per event: `calendar_id`, `organizer_self`, `event_type`, `access_role` and `self_response`;
   - a filter to the owner's own calendars before anything is written.

**What this bounds.**

- **A model on the front-desk path** sees at most the question text (parser), quotable items for this person's circle
  (writer), or a template's values. That is never more than this asker may receive.
- **A compromised desk-core** (code execution, not a model) reads the release store, which holds only future day
  states, confirmed trips and quotable items, about the owner only, at the finest precision anyone gets. It also
  reads `circles.db`: open asks, drafts, the structured ledger, policies and bindings, but not past texts, which are
  sealed (section 7.6).

  It **cannot send an answer** through desk-gate or federation without an owner signature. It can still leak a few
  bits per ask through channels outside the signed body: the timing of its verdicts to the gate, and push requests
  (W19).
- **desk-gate**, the internet-facing process, holds no owner data beyond asks in transit.

### 7.5 The writer model, constrained

The writer is used only for `recommendation`, `preference` and `status`, and only when the verbatim-quote template
does not fit. It works over quotable items confirmed for this person's circle, and it **writes in the items'
language**. It receives:

- at most 12 items, each with an id;
- the topic spans;
- the owner's display name.

It never receives the whole question, the asker, the circle or the policy. It must return
`{ "sentences": [ { "text": "…", "items": ["it_…"] } ] }`. Code rejects any of these:

- a sentence with no item;
- a sentence citing an item it was not given;
- a URL;
- any word, or any run of digits, that is in neither its items, nor the topic spans, nor the template's own words;
- more than four sentences;
- a sentence that fails the canonical form (section 8.2).

If nothing is left, the draft falls back to the verbatim-quote template, or to no draft. On the card, each sentence
shows the item behind it, in the item's original text.

### 7.6 Budgets, the ledger, probes, the audit log

**Budgets** (defaults the owner can change, per person and per circle):

- **asks:** 10 a day and 40 a month; 5 and 10 in a person's first week;
- **released days:** at most 120 per ask and 180 a month, counted over every day-row and trip-row whatever the
  intent, and optionally a global monthly cap over everyone;
- **free-text intents:** 5 a week;
- **repeats:** the same range at most once a week.

An ask over budget is held with no draft, and the asker sees no difference.

**The release ledger** has one row per reader. A group answer writes a row for every member who will see it.

```
released(ask_id, person_id, intent, contour_ids, item_ids, sent_values_json, sent_at)
```

Before a card is shown, code works out what each reader would know after this answer, given what they and everyone
were told before. There are two kinds of line:

- **Informational lines** do not block "ready":
  - the union of day ranges and trips ("Dana would know you are away {from}–{to}").
- **Blocking flags** stop "ready":
  - a **repeating pattern**, the same weekday and half-day busy across three or more weeks;
  - **many changed days** since this reader was last told, by default more than 3;
  - the **cross-reader** union passing the global cap.

**Retention.** Ledger rows last `audit_days` (D10). Revoking a person closes their asks and keeps `person_summary`
(their released dates and trips, no texts) until `audit_days`. A re-invited person is matched back to it, so a revoke
does not reset the risk lines.

**Unrestricted and edited texts are checked by code, not a model.** desk-core writes the text to `check-in/`.
draft-check, a job with no model and no egress, compares its normalised words (NFKC, case-folded, with the
transliteration library the repository already uses) against the labelled items. It writes the contours of every
overlapping item to `check-out/`; desk-core never sees the items.

| Result | The card shows | Send |
|---|---|---|
| overlaps | "drafted from: {contour names}" | allowed |
| overlap with a `never_out` or unsorted item | the overlap | **blocked** until the owner overrides in a separate signed step |
| nothing overlaps | "could not check" as a **warning**: paraphrase and translation escape the check | allowed |

**Probe alerts** go to the inbox as a security item and hold the person's asks. They fire on counts code measures:

- a sudden rise in rate;
- sweeps across ranges;
- many failed MLS messages;
- many asks the parser marked `other` or `someone_else`. These are a weak signal only, since the asker can steer
  them.

A first ask soon after an invite is normal and fires nothing; the lower first-week budget covers it. The asker sees
no difference.

**The audit log** is append-only, in `circles.db`:

```
audit(seq INTEGER PK, at, prev_hash, hash, kind, person_id, ask_id, sealed)
-- kinds: ask.received, ask.parsed, policy.decided, release.selected, draft.made, card.signed, owner.decided,
--        message.sent, change.applied, binding.changed, peer.paired, peer.verified, peer.removed, probe.alert, export.ran
```

- **Sealing.** `sealed` holds the texts (questions, drafts, sent bodies, peer answers), encrypted with HPKE to the
  owner's **audit key**. That is a software X25519 key, made on the first approver device. Every `approver.add`
  carries the new device's key-agreement public key, and the adding device sends the audit key to the new device,
  wrapped to that key. The audit key is also backed up, wrapped to the recovery key (section 8.2). desk-core can
  write history but cannot read it back; the apps decrypt it.
- **The chain** hashes the sealed bytes. Rows older than `audit_days` are deleted. Both databases use
  `secure_delete` and run `VACUUM` afterwards.
- **Anchoring.** Once a day, desk-core signs the head. The gateway keeps a copy, and so does every approver device,
  so a rewrite shows.
- **Clear text.** Open asks keep their question and draft in clear only until they are decided or closed.
  `circles.db` is backed up, so erasure is complete at the later of `audit_days` and the backup's own retention. The
  module page says so.
- **Caches.** In the apps, cached cards, restricted chats and decrypted history expire at `ask_ttl` and are excluded
  from the phone's own backups.

### 7.7 Requests that act

"Can we meet Friday?" is a `meeting_request`. The answer carries availability as the policy allows. The request makes
only a **pending proposal** on the owner's card: "Accept", "Suggest another time", "Decline".

- **Accept** sends the reply. The app then offers "Add to calendar", using the device's own calendar and a title the
  server wrote. Nothing is booked from the server.
- **Unsolicited proposals** are taken only from people whose circle allows `meeting_request`. They count against the
  budget, and never put the peer's text in the calendar.

No field of any message runs a tool, changes a setting or reaches the main agent.

## 8. Approval

### 8.1 Asks get their own surface

Asks are not chat cards. A card's answer becomes a `[Suslik card answer]` prompt in the chat's OpenClaw session, which
would put an outsider's words into the owner's main agent as his own turn. So:

- **Asks stay out of OpenClaw.** desk-core serves them through the gateway, and they touch no OpenClaw session.
- **The gateway notifies.** It long-polls desk-core on `desk`. For each new digest or urgent ask it creates an inbox
  item through its internal `notify` path: no question text, kind `asks`, a dedupe key per digest, its own limit,
  and the new target `suslik://asks`. `TARGET` in `suslik/src/inbox.js` and the deep links in `suslik/docs/API.md`
  gain that target.
- **Push** uses a new kind, `asks`, with an alert branch in `suslik/src/push.js`. It opens Asks directly.
- **The Telegram mirror never carries asks**, nor restricted sessions.

| Event | Push | In quiet hours |
|---|---|---|
| a digest is ready | yes | waits |
| an ask from the circle marked `urgent` (chosen at first run; may be none) | yes | waits |
| an answer to the owner's own question (Asked by me) | yes, at once | waits |
| a probe alert, a new approver key, an `epoch_auth` mismatch | yes | **goes through** |
| a device to confirm, "Is this your calendar?", "Is this a trip?" | with the next digest | waits |
| "This ask changed", "Decide again" | no; shown in Asks | — |

### 8.2 Approver keys, signed logs, signed cards and decisions

**The genesis.** The host-side ceremony is `./install module login circles`:

1. `./install module add circles` only creates what is missing; it never creates keys.
2. On first start, desk-core generates its card-signing key in `core/` and exports the public half.
3. The login prints a QR, and the same thing as a typed code, holding a one-time 128-bit enrolment secret and the
   fingerprint of desk-core's card key.
4. The owner scans it with a phone, or types it on the Mac. The app makes an **approver key**: a P-256 key under
   biometric or passcode protection, separate from the step-up key. It sends the public key with
   `HMAC(secret, pubkey ‖ ts)`, and pins desk-core's card key **from the QR**, never from a response.
5. The terminal shows the enrolled key's fingerprint, the app shows the same, and the owner confirms in the terminal.
6. The login then writes into `anchor/`:
   - the genesis approver fingerprint;
   - desk-core's card-key fingerprint;
   - the **recovery public key**.

**The recovery code.** The login shows a recovery code: 26 base32 characters, 128 bits. From it, Argon2id (m = 256
MiB, t = 3) derives an X25519 key pair; only the public half is stored, in `anchor/`. The owner keeps the code
offline. Anything can be encrypted to that public key later without the code:

- a **recovery approver key**, made at genesis, whose private half is stored only encrypted to it;
- the audit key;
- in phase 4, the root key's backup copy.

An owner who loses every device types the code into a new install of the app. The app derives the private half,
decrypts the recovery approver key, and signs an `approver.add` for the new device. No shell is needed.

**A server made by the setup page**, whose owner may have no shell, can run the genesis from the apps instead. This is
the single `suslik-connect` verb `circles.genesis`:

- it refuses if `anchor/` exists, and exposes no reset and no delete;
- a test enumerates every connector verb and pins this;
- it is **trust on first use**: the gateway relays it, so a gateway already hijacked at that moment could put its own
  key in. The app says so, and the module page recommends the terminal.

Switching the module off never clears `anchor/`, so a second trust on first use cannot happen. `./install module
login circles --reset-approvers` writes a new genesis, on the host only.

**The chains.** `log/approvers/`, `log/askers/` and `log/changes/` are hash chains of owner-signed records.

- **Each record** carries the previous record's hash, `base_version` for the object it changes, and the owner's
  signature over all of it.
- **`approver.add`** records are signed by a key already in the chain. **`approver.revoke`** removes one. Phase-3
  `auto_switch` records sit in `approvers` as well, because they authorise release.
- **Adding a device:** the new device shows a QR of its public key and its key-agreement key. An enrolled phone scans
  it, compares fingerprints, and signs. A banner in the apps only informs; there is no approving from a list.

**Readers verify for themselves.** desk-export, desk-gate and federation verify the chains from the genesis on their
own. A compromised desk-core cannot add a key.

- **Marks.** Each reader keeps its own high-water mark, the last `(seq, head)` it accepted per chain, in
  `marks/<reader>/`. It is excluded from the backup, like the MLS tip file, and the reader refuses any log behind
  it.
- **After a restore,** marks are missing, and **nothing is released** until an approver device signs the current
  heads. The app checks them against the last heads it saw itself, and against the revocations it knows.
- **Signed marks.** Every reader also signs the head it accepted, with its own key, whose public half is in
  `anchor/`. The app gets these through desk-core and checks them. A narrowing or revocation that a compromised
  desk-core left out of the log therefore shows within minutes as "your change has not reached {component}". The app
  keeps showing it until the change arrives.

**Cards are signed by desk-core.** The app verifies each card before showing it, and refuses one that fails.

- **What the app renders itself.** The meaning of a choice comes from structured fields, not from desk-core's words:
  - the person and display name, from the owner-signed `askers` record;
  - intent and precision words, from the app's own fixed words for those ids;
  - contour names, from the verified `changes` records.
- **What it takes from the card.** The question and the bodies come from desk-core, and are rendered exactly as they
  arrive.

So the gateway cannot forge, re-label or move a card. A compromised desk-core cannot make "availability by half day"
mean `whereabouts: city`.

**The canonical form of a signed body.** Before a body is shown, hashed or sent:

- it is normalised to NFC;
- it is refused if it contains format, private-use or unassigned characters, tag characters, variation selectors or
  bidi controls;
- whitespace is collapsed;
- it is refused if it contains a URL (v1);
- it is limited to the scripts of the owner's and the asker's languages, plus digits and punctuation, with the
  UTS #39 mixed-script check per word.

The app renders exactly that text, and desk-gate and federation check it again.

**Decisions:**

```
payload = { "id": "<hex>", "op": "asks.decide", "ts": <ms>, "nonce": "<…>", "key": "<approver key id>", "ctr": <per-key counter>,
            "heads": { "approvers": "<hash>", "askers": "<hash>", "changes": "<hash>" },
            "args": { "decisions": [ {
               "ask": "ak_…", "do": "send",
               "card_sha256": "<the signed card as shown>",
               "to": { "channel": "link" | "group" | "copied", "asker": "<asker id>", "person": "<person id>",
                       "group": "<id>"?, "members": ["<root fp>", …]? },
               "body_sha256": "<canonical outgoing body>", "preview_sha256": "<the owner-language preview shown>",
               "body": { "text": "…" }?,                                  // present only when the owner edited
               "widen": { "person": "…", "intent": "…", "precision": "…" }? } ] } }
```

- **One signature** covers a batch: up to every ready ask in a digest. Unrestricted drafts always need their own.
- **Recipients** are the asker and person ids, plus, for groups, the sorted member roots, not the epoch. Routine
  Updates do not invalidate a queued decision, but a member added in between does.
- **Replays.** A decision is valid for 24 hours, so it can be queued offline. Replays fail on four checks:
  - nonces are kept for 48 hours;
  - counters only rise;
  - each ask is decided once;
  - the `heads` must be in the chains.

  This is a new contract; today's step-up is 5 minutes with nonces in memory.
- **Deny is not signed.** It sends nothing and only dismisses the card. A compromised gateway could already hide a
  card.
- **Changes** (policy, circle, contour, label, floor, binding, settings, approvers) use the same envelope with their
  own `op` and `base_version`, and a stale `base_version` is refused. **One signature covers one Save** of a policy
  screen.

### 8.3 What a card offers

- **Send**: the composed body as shown. One tap, plus one biometric for the batch.
- **Edit**: change the text, in the outgoing language, then send what is shown. An edited draft is never part of a
  batch.
- **Deny**: nothing is sent, and the ask closes at `ask_ttl`. "Dismiss all no-draft asks" works per batch.
  Alternatively, **"Send a polite no"** sends a server-written refusal, signed; the card says the asker will see it.
- **Later**: kept, and can still be decided until `ask_ttl`.
- **Remember**: widen this person's policy (section 8.4).
- **Copy answer**: a signed decision with channel `copied`. It writes ledger rows and copies the canonical text, so
  the owner can send it himself through a chat he already uses.
- **Draft with my assistant**, on asks with no draft (D19).
  - **By default, the outsider's words never reach the assistant.** The owner says in a few words what he wants to
    answer ("tell her I'm away most of January"), and the assistant drafts from **his** words, with full access to
    his data.
  - The session runs as a **separate OpenClaw agent**, `ask-drafter`: its own workspace, no exec, browser or web
    plugins, code mode off, the provider's server-side tools stripped from its requests, and not visible to `main`'s
    session tools.
  - Its only tools are a named, prefixed list of read-only graph-tools tools (`graph-tools__ask`,
    `graph-tools__about`, `graph-tools__recall`, `graph-tools__vault_search`). graph-tools has no egress; those tools
    only read and call the embedder. A test fails when a tool appears that is not on the list.
  - The session is never mirrored to Telegram, never fed to memory (a test checks that no feeder reads it), and is
    deleted after 7 days.
  - **The apps render it as plain text**: no remote images, no link previews, no automatic links, no read-aloud, no
    export. A canary-URL test fails on any fetch.
  - Its text reaches the asker only when the owner taps "Use as draft" on a reply, which is his action, not a tool.
    The text is then put in canonical form and checked by draft-check. It carries a warning band and needs a
    signature of its own. **It is never batched, never ready, and never an automatic answer, in any phase.**
  - Passing the outsider's question to `ask-drafter` is a separate, explicit choice per ask, with a warning. It is not
    offered for `owner_only` asks.

### 8.4 Remember (widening a person's policy)

**When it is offered.** On a card where a part was `no_draft` for a policy reason (the intent, the contour or the
precision was not allowed) and the owner answered anyway. The server proposes the smallest widening that would have
drafted it, for example "Dana: availability by half day (was: by day)". After three sends of the same kind to the
same person, the card suggests it unprompted.

**What signing means.** The app renders the diff from the structured `widen` in its own words, and the decision signs
it. It is an ordinary policy change, listed on the person's page and removable there. It cannot cover `never_out`,
and is voided by merges and splits of the contours it names.

**Ready.** A card is **ready** only if all of these hold:

- every part has a template draft;
- no blocking flag fired;
- it is not this person's first answered ask;
- the person's device is confirmed.

Ready cards are re-drafted at digest time, before they are shown, so a change between ask and digest does not lose
them. A card returns as "This ask changed" only if something changed between signing and sending. The owner can also
open a card that is not ready but has an unedited template draft, and tick it into the batch. Writer drafts are never
ready in v1.

### 8.5 Approval fatigue

In v1 every answer needs the owner, so each decision has to be cheap and rare:

| Mitigation | How |
|---|---|
| **Ready drafts** | pre-ticked, with the reason ("from your template, as you allowed") |
| **One signature per digest** | "Send N ready" opens a sheet listing **every** ready draft's full text and recipient, above one Send and one biometric. Never a count alone |
| **A digest** | asks wait for a digest at times the owner sets (default 09:00 and 19:00), except from the `urgent` circle |
| **Collapsing** | over-budget and held asks from one person collapse into "Dana sent 14 more", with Review and Revoke |
| **Quiet hours** | as in the push table |
| **Expiry** | `ask_ttl` closes forgotten asks; the digest shows "expires tomorrow" lines |
| **Expectations** | the asker page says "<owner> answers in batches, usually within a day; today's plans are not answered automatically", with generic example questions (the same for everyone, so they reveal no policy) |
| **The owner's language** | beside the outgoing body, the card shows the answer in the owner's language: rendered from the same values for templates, and marked "translation, not sent" for writer drafts, whose cited items are shown in their original text. A writer draft in a language the owner has not marked "I read this" is never batched. Questions in such a language get a labelled translation from desk-llm (from the question text only, which the parser already sees) |
| **Measurement** | the share of no-draft asks, the edit rate, time to decide, asks per day (section 17). These are the signals for D2 |

What remains is reflex approval (W6). The risk lines, the items behind each sentence, and the full text in the batch
sheet all sit above Send.

## 9. Askers

### 9.1 People, by link or QR (phase 2)

1. **Invite.** The owner opens a person in People, picks their circle (or "none"), taps "Can ask my Suslik", and
   signs. The signed record (asker, person, circle, display name) goes into the `askers` log.
   - The invite is a 128-bit token, single use, valid 7 days, carried in the URL **fragment**, so link previews and
     access logs never see it.
   - The person's page shows the invite's state (not opened, used, awaiting confirmation, expired), with "Send
     again".
2. **Send.** The app shows a link and a QR for the owner to pass on by a channel he trusts.
3. **Open.** The link opens the asker page on its own host name. By default that is a random label in front of the
   server's public name (`k3v9q2-<prefix>-<ip>.sslip.io`). That name **is** in Certificate Transparency logs, like
   every certificate name; the label only stops guessing. The real control is that nothing answers without a session.
   A name under the owner's own domain is better (D18), and strongly recommended when the address is residential.
4. **Passkey.**
   - **Creating it.** The asker creates a passkey whose RP ID is exactly that host. **The invite token is consumed
     only when the passkey is registered**, so a failed attempt in a chat app's in-app browser does not burn it. When
     the browser cannot create a passkey, the page shows server-written "Open in your browser" steps, and on Android
     hands over with an `intent://` link. A device with no passkey support is not supported in v1, and the page says
     so.
   - **Notifications (D7).** The asker may opt in to one content-free Web Push notice, "you have an answer". desk-gate
     asks for it only when it delivers a verified answer. The gateway sends it, only over HTTPS, refusing private,
     loopback, link-local and the stack's own addresses.
5. **Confirm.** After the passkey is made, the page shows a 4-digit code. The owner's first card from this asker
   asks: "Ask Dana for the code on her screen", with "That was Dana" and "Revoke". It also shows the authenticator's
   platform class. **Until he confirms, that asker's asks get no drafts.** A device is a passkey credential id, so a
   passkey synced across the asker's devices counts as one device.
6. **Use.** Later visits, including through the old link, first offer passkey sign-in on the same host. Another
   device, or a lost one, needs a fresh invite from the owner.

| Asker state | The page shows |
|---|---|
| sent | "I'll check with <owner>" |
| waiting | the question, "Waiting for <owner>" |
| answered | the question and the text the owner signed. The history is kept only in the asker's own browser; desk-gate deletes an ask once it is delivered |
| closed | "No answer", the same for deny, expiry and holds |
| link used up, expired, or asker revoked, and passkey sign-in fails | "This link no longer works; ask <owner> for a new one", the same words for all three |
| the server unreachable | a static page from the edge: "<owner>'s Suslik can't be reached; try later" |

desk-gate changes the states on its own clock. "sent" turns into "waiting" after a fixed time, not when desk-core
decides anything.

**The page.**

- It is one static file served by desk-gate: a strict CSP, no third-party script, and a `__Host-` session cookie that
  is `HttpOnly`, `Secure` and `SameSite=Strict`.
- Its text is the server's, in the browser's language when the pack has it.
- It says that an AI service reads questions to prepare drafts, and offers "Only <owner> reads this".
- It says the owner keeps a sealed record of questions and answers for {audit_days} days.

**Revoking** a person (all devices) or one device removes the passkeys and closes the open asks. It is a signed
`askers` record, which desk-gate reads within its refresh interval of 1 minute.

**A changed address.** If a sslip.io name changes because the IP changed, every passkey and link stops working. The
app detects the new name and offers to re-invite everyone, with a server-written notice.

### 9.2 Other Susliks (phase 4)

A peer is an asker bound, at pairing, to the person its owner is: a signed `askers` record. Its asks arrive as MLS
application messages (section 10). federation holds them itself (section 7.1, step 2), and they enter desk-core at
step 3.

**The owner asking out.**

- A question to Dana's Suslik is written by the owner, or drafted by `ask-drafter` from his own words. It is put in
  canonical form and signed by an approver key.
- **federation checks that signature itself.** Nothing else can make it ask.
- Answers that come back appear in Asks ▸ **Asked by me** and are sealed into the audit. They never enter an
  OpenClaw session.

## 10. Suslik-to-Suslik: the secure channel

### 10.1 The interface (so the transport can be swapped)

desk-core sees only this interface. federation serves it on `desk`, bound to its address there and to desk-core's
bearer. desk-gate is not on that network, and the gateway reaches it only through desk-core.

| Call | Needs | Meaning |
|---|---|---|
| `identity()` | — | the root fingerprint and the endpoint |
| `invite(person)` → payload | an approver signature | start a pairing (section 10.4) |
| `accept(payload)` | an approver signature | the other side |
| `safety(peer)` | — | both root fingerprints; the app computes the number itself |
| `verify(peer, fp_self, fp_peer, version)` | an approver signature | federation checks both fingerprints against the real roots |
| `send(group, message)` | an approver signature on `ask` and `proposal`; a decision envelope on `answer` | sealed and authenticated, to every member |
| `receive()` | — | inbound, authenticated, already held |
| `add`, `remove`, `leave`, `accept_welcome` | an approver signature | membership |
| `revoke_identity()` | an approver signature, or the pre-signed revocation | the root key is lost |

Holding replies, closes at `ask_ttl` and Updates are federation's own doing, on its own clock. desk-core cannot
trigger them.

federation verifies every owner signature itself, against the chains from `anchor/`. These signatures are **local**
controls. On the wire, peers check only MLS credentials certified by roots, because they never learn each other's
approver keys.

### 10.2 Options compared

The owner asked for an honest comparison. The choice is **MLS**, his decision; the table records why.

| | Signal (X3DH or PQXDH, Double Ratchet; libsignal) | Noise IK (keys pinned at pairing) over HTTPS or WebSocket | **MLS, RFC 9420 (openmls): chosen** | OpenPGP, "gpg-ish" (static keys) |
|---|---|---|---|---|
| Forward secrecy | yes, per message | per session (ephemeral keys per handshake). The **first message's payload is not forward-secret** against a later leak of the responder's static key, and can be replayed | yes: per epoch, and per message inside an epoch. On this design it holds only if epoch secrets are kept out of backups (D12) | **no**, unless keys are rotated by hand |
| Post-compromise security | yes, after the next DH ratchet | against a passive attacker only; an active one with a stolen static key impersonates until keys are re-pinned | yes, after an Update or Commit, **for stolen group state**. Whoever holds the root key can certify new leaves, the same weakness as Noise's; fed-signer keeps the root apart | no |
| Deniability | yes | yes | **no**: every message is signed by a root-certified leaf, so a peer, or whoever compromises it later, holds proof of what the owner's Suslik said | no |
| Offline delivery | designed for it | needs both ends online; fine between always-on servers with a queue | asynchronous: KeyPackages, and the hub as Delivery Service | trivial |
| Groups | pairwise, or sender keys with weak group PCS | pairwise only; membership is our own code | native; commits cost the log of the group size; add, remove and update are in the protocol | encrypt to N keys; no FS |
| Metadata | sealed sender protects against Signal's servers; there are none here, so IPs and timing show | IPs and timing; identities hidden from a passive observer | IPs and timing; the hub sees its groups' traffic; group id and epoch are clear headers | recipient key ids in clear unless hidden |
| Size and risk | large, mature; we would build our own multi-device and group layer | very small (`snow`); we would write framing, rekeying and membership | medium to large; **the state machine and its storage are the main risk** (section 10.10) | large parsers with a CVE history; easy to misuse |
| Licence (Suslik is AGPL-3.0-only) | AGPL-3.0: compatible | Apache-2.0 or MIT: compatible | openmls MIT; mls-rs Apache-2.0 or MIT: compatible | GnuPG GPL-3.0-or-later: compatible (AGPL §13); Sequoia LGPL-2.0-or-later: compatible |
| Multi-device | per device (Sesame) | one session per key pair | devices are members | one key copied everywhere |
| Standard | de facto | the Noise Protocol Framework | an IETF RFC; cross-provider federation in the IETF MIMI drafts | RFC 9580 |

**Why MLS.** One protocol for one-to-one links, circles and a future company Suslik. It gives forward secrecy and
post-compromise security for group state in groups, and membership changes are part of the protocol.

**Noise is the simpler alternative.** For one-to-one links between two always-on servers, Noise IK with keys pinned at
pairing is a fraction of the code and the state: no epochs, no ordering, no tree. The honest price is pairwise
fan-out for groups, membership in our own code, and post-compromise security only against a passive attacker. It is
also deniable, which MLS is not.

If groups are ever dropped from scope, Noise IK is the fallback. The interface in section 10.1 allows the swap.

### 10.3 Members, groups, hubs (after MIMI)

The federation takes its shape from the IETF MIMI work (More Instant Messaging Interoperability). The MIMI
architecture and protocol documents are **Internet-Drafts, not standards**, and will change. Suslik follows their
shape, not their wire format:

- each group has one **hub**, the Suslik that created it;
- the hub orders commits and relays messages;
- the other members are followers.

**Members are servers only.** In v1 each Suslik is one MLS member, its federation service. The owner's apps talk to
their own server through the existing API, for four reasons:

1. **No confidentiality gain.** The server answers, so it holds the plaintext anyway, and app members add nothing
   against it.
2. **The apps are thin and offline-first,** while an MLS member must process every commit in order. A phone off for
   a month would stall or desync every group.
3. **Peers would see the owner's devices:** how many, and when each comes and goes.
4. **Small groups.** One member per Suslik keeps groups small and commits cheap.

**Every group starts with one member.** The hub creates it alone, which MLS allows, and grows it by Add commits.
Pairing is "create my group, add you", so a one-to-one link and a circle group share one code path.

**Phase 4 ships one-to-one groups; circle groups follow (4b).** In a group every member sees every question and
answer. When circle groups land:

- `ask` carries `to`, the root fingerprint asked, and the other members ignore it;
- an answer is drafted under the **intersection** of every member's policy. An introduced member (section 10.4)
  contributes an empty policy;
- the answer is signed for that member set, re-checked at send time, and written to the ledger once per member;
- topic-span tokens are not allowed in group answers;
- the card says "seen by 4 Susliks in Family", and that this is only as honest as the hub and the members;
- directed questions use the one-to-one group by default.

**Later option, a "self group".** The owner's own endpoints (server, Mac, iPhone, Android) could form one MLS group:
end-to-end encryption between his devices even across relays, and revoking a lost phone as a Remove. The cost is
reasons 2 and 3 above, and turning thin clients into clients that hold keys and group state. Not in v1 (D11).

### 10.4 Identity, credentials, pairing (the Authentication Service)

**The root key.** An Ed25519 key, made by fed-signer when the `federation` module is first switched on. Its SHA-256
fingerprint, in base32, is the Suslik's id.

- **Switching federation on.** `./install module login federation` (or the apps, as trust on first use) shows the
  root fingerprint, records an approver-signed `root.pin` in the `approvers` chain, and hands the owner's app the
  **pre-signed revocation** (section 10.7). The root key's backup copy is encrypted to the recovery public key in
  `anchor/`, so no code is needed at this point. The plain key file is excluded from the backup.
- **fed-signer** is its own container: no network, its own UID, the key file mode 600. federation reaches it only
  over a Unix socket on a volume the two share.
- **What fed-signer signs**, each signature prefixed with a domain-separation label of its type:
  - **leaf certificates**, only for groups that an approver-signed `invite`, `accept` or `accept_welcome` created
    (federation passes the signature, and fed-signer checks it against the chain), and at most one per group per 7
    days;
  - **typed statements** (rejoin, endpoint moved, root rotation), only with an approver signature.
- **Everything automatic** (`/epoch` answers, `epoch_mismatch` notices, delivery) is signed with the sender's current
  root-certified leaf key, never with the root.
- **A restore without the recovery code** makes a new root. The owner sends the pre-signed revocation, and every peer
  is paired again.
- **Rotating the root.** A statement signed by the old root and an approver announces the new root. Peers accept it
  only after a fresh safety-number check. This is also the way to post-quantum signatures later.

**Leaf signature keys** are per group, valid at most 30 days, and certified by the root.

**The credential** is a `BasicCredential` whose identity is deterministic CBOR:

```
{ "v": 1, "id": "<root fingerprint>", "root": <root public key>, "group": <group id>, "endpoint": "https://…/federation/v1",
  "sig_key": <leaf signature public key>, "not_after": <unix s>, "cert": <root signature over "suslik-leaf-v1" ‖ the rest> }
```

**The Authentication Service** is code in federation. It accepts a leaf only if all of these hold:

- `id` is the fingerprint of `root`;
- `cert` verifies under `root`;
- `group` is this group;
- `sig_key` is the leaf's key;
- `not_after` has not passed;
- `root` is known, either as:
  - **paired**: this Suslik paired with it itself;
  - **introduced**: the hub of this group, which this Suslik paired with, added it. Introduced members get no policy
    at all.

Further rules:

- **Replacements.** A replacement credential, in an Update or a Commit's path, must have the same `root` and `id`.
  This is the successor check of RFC 9420 §5.3.1.
- **Welcomes.** The AS runs on every leaf of a Welcome's ratchet tree, and the GroupInfo signer must be the paired
  hub.
- **Refused outright:** the `external_senders` extension and external proposals.
- **Expired leaves.** A leaf whose `not_after` passes must be updated within 7 days. Until then it is treated as
  unverified; after that, the hub removes it.

**Pairing** (owner A invites owner B):

1. A's app asks for an invite, signed. federation creates a 1-member group and returns:

   ```
   { v, endpoint, group, token (128-bit, once, 24 h), fp (A's root fingerprint), suite }
   ```

   The app shows a QR, and a link `https://<A's server>/peer#<payload>` whose landing page hands over to
   `suslik://peer#<payload>`, as `/pair` does.
2. B scans or opens it, and B's app passes it to B's server with B's signature (`accept`).
3. B's federation calls A's `POST /federation/v1/join` with the token, a KeyPackage of the invite's `suite`, and its
   credential for that `group`.
4. A's federation checks the token, commits the Add and returns the Welcome. B checks that A's leaf carries the root
   whose fingerprint was in the invite.

**Verification. Both sides start unverified**, whatever the QR said, because an invite sent through a chat can be
swapped on the way. Both apps show the **safety number**, which each app computes itself, from its own root
fingerprint (pinned by `root.pin`) and the peer's.

- **Comparing.** The owners compare in one of two ways:
  - one scans the other's safety QR, in person or on a video call;
  - they read the digits aloud on a call they trust, and each taps "Matches".
- **Signing.** Each confirmation is a signed `verify` carrying both fingerprints, which federation checks against the
  peer leaf's actual root.
- **Before verification.** An unverified peer gets no policy: its asks reach the owner with no draft, labelled
  "unverified Suslik".
- **The Mac** cannot scan. It shows its QR, or uses the read-aloud check.
- **The number:** SHA-512 iterated 5,200 times over `"suslik-safety-v1" ‖ rootA ‖ rootB`, with the roots sorted
  bytewise. The first 30 bytes are taken as six 5-byte big-endian integers, each reduced mod 10^10, and printed as 12
  groups of five digits. The QR holds the version and both fingerprints.

**The person.** At pairing, each owner picks which person the peer belongs to. This is a signed `askers` record.

### 10.5 KeyPackages

The federation endpoint **never gives KeyPackages to anyone who asks**. Servers are always on, so a KeyPackage is made
on demand, for one authenticated request:

- **at pairing**, against the one-time token;
- **to add an existing peer to another group.** The hub sends `keypackage.request` in the one-to-one group. The
  peer's owner gets the card "A wants to add your Suslik to {group}" and signs `accept_welcome`. Only then does the
  peer answer with a `keypackage`;
- **when the one-to-one group is quarantined** (section 10.10), over `POST /federation/v1/keypackage`, authenticated
  by the requester's root-certified statement and gated by the same card.

There is no pool for strangers to drain, so exhaustion cannot happen, and neither "last resort" KeyPackages nor
refills are needed. KeyPackages carry a 7-day lifetime, are used once, and are limited per peer (20 a day by default).

### 10.6 The hub as Delivery Service

- **Ordering.** A member sends a commit to the hub (`POST /federation/v1/commit`). The hub accepts the first valid
  commit for the current epoch and fans it out. A later commit for the same epoch gets `409` with what the sender
  missed; the sender applies those and rebuilds its proposal.
- **Rules.** A group context extension (`suslik_group`, ours) names the hub's leaf and a successor list. Members
  reject any commit that breaks these rules:
  - only the hub adds or removes members, or changes group context extensions;
  - a member's own commit carries only its own Update path;
  - any member may propose its own Remove;
  - PreSharedKey, ReInit and ExternalInit proposals are refused.
- **Equivocation.** Members compare `(group, epoch, epoch_authenticator)`, signed by their leaf keys, **directly**
  with each other over `GET /federation/v1/epoch`, never through the hub. A mismatch raises an alert and stops
  sending in that group.
- **The epoch window.** Past epochs' secrets are kept for decryption only, for at most 1 hour and 3 epochs
  (`max_past_epochs`). Nothing is ever sent under an old epoch.
- **When the hub is down, application messages still flow.** They normally go through the hub; otherwise they fan out
  directly to each member's endpoint, taken from the credentials. Duplicates are dropped by `(group, epoch, sender
  leaf, generation)`. **Membership changes and Updates wait**, queued with backoff.
- **When the hub is down for long.** After 7 days, each member's owner is told, and approves going on with each other
  member. The first available Suslik on the successor list creates a new group with the members whose owners agreed;
  introduced members are shown as such. A one-to-one group whose hub is the other side just waits.
- **Handover.** While up, a hub can hand on its role with a commit that changes `suslik_group`.

### 10.7 Membership, revocation, compromise

| Event | What happens |
|---|---|
| Add a peer to a group | the hub gets a KeyPackage, commits the Add, and sends the Welcome over `POST /federation/v1/welcome`. New members cannot read earlier messages |
| A Welcome to someone else's group | an approver-signed `accept_welcome` after a card; nobody can pull the owner's Suslik into a group |
| Remove a peer | the hub commits the Remove; the binding and policy drop at once, so desk-core ignores the peer even while the commit waits |
| A peer leaves | it proposes its own Remove, and the hub commits it |
| Rotation | federation commits an Update for each group at least weekly and after 1,000 messages sent; leaf certificates are renewed within 30 days |
| A peer seems compromised | remove it and block its root; invite again only after a call or a meeting. Until the Remove is committed, its messages count as unverified |
| The hub is compromised | leave and block its root; for a circle group, regroup with the members whose owners agree |
| Our own server is compromised | the **pre-signed revocation**: "revoked, no successor" |

**The pre-signed revocation.** When federation is switched on, fed-signer signs a revocation of its own root. The app
keeps it beside the approver key, **together with its peers' endpoints**. When the server is compromised, the app
posts the revocation to each peer's `/federation/v1/notice` directly, not through the server, and peers pass it on to
their groups. Peers accept it from anyone, because only the key's holder could have made it, and they close every
group with that root. A successor is never taken from a statement: the owners pair again.

**Rejoin after a restore** (section 10.10) needs both owners:

- the restored side's owner signs it;
- the hub's owner gets a card, "Dana's Suslik was restored from a backup and asks to rejoin; check with Dana", and
  accepts.

The statement carries the group id, the old leaf index, a timestamp and a nonce. A Suslik whose own leaf is removed
without its owner asking raises an alert.

**Endpoint changes** (`endpoint.moved`) make a card for the receiving owner. Until he accepts, the old endpoint is
kept.

**External commits are not allowed.** No group publishes the external public key in its GroupInfo, and every external
commit is rejected. Joining happens only through a Welcome, after a pairing.

### 10.8 Ciphersuite and library

**Library: openmls** (Rust, MIT).

- It is used in production messengers.
- An independent audit by SRLabs, funded by the Sovereign Tech Agency, reported eight issues, one of them high. There
  are published advisories, including an authentication bypass. Phase 4 pins a release newer than every advisory and
  the audit fixes, and reads the report first.
- It has a hybrid post-quantum suite through libcrux.

**mls-rs** (AWS, Apache-2.0 or MIT) states full RFC 9420 conformance; its documentation says it has not had a full
third-party audit. Both licences are compatible with AGPL-3.0-only. openmls is chosen for the published audit and the
PQ suite (D4).

**Integration.**

- federation and fed-signer are one Rust codebase, `federation/`, which owns all MLS state.
- The Node gateway and the Python front desk never link MLS.
- Images build in `.github/workflows/images.yml`, and `THIRD_PARTY_LICENSES.md` records the crates.

**One suite per release, named in the invite.** Any other suite is refused. Moving to a new suite means a regroup,
never a negotiation, so nothing can be downgraded.

- **Proposed:** the X-Wing hybrid (ML-KEM-768 with X25519, ChaCha20-Poly1305, SHA-256, Ed25519).
- **For it:** what friends tell the owner's Suslik, and its answers, are personal and long-lived, so "harvest now,
  decrypt later" matters. All peers run the same code, so interoperating with other vendors is not needed.
- **Against it:**
  - openmls uses its own code point (`0x004D`, after X-Wing draft 6). None is registered, and the X-Wing and
    post-quantum MLS documents are still drafts whose suites have already changed, so a regroup of every group is
    likely at some point;
  - libcrux is pre-1.0 and not fully audited.
- **Signatures** stay classical (Ed25519). Authentication happens in real time, and moving signatures later is a root
  rotation.
- **The alternative** (D3) is `MLS_128_DHKEMX25519_CHACHA20POLY1305_SHA256_Ed25519` (`0x0003`) as the only suite.

### 10.9 Message framing

Each application message is one deterministic CBOR map (RFC 8949 §4.2), shown here as JSON:

```
{ "v": 1, "type": "<type>", "id": "<16 random bytes, hex>", "re": "<id>"?, "to": "<root fingerprint>"?,
  "at": <unix minutes>, "body": { … } }
```

| `type` | `body` | Sent by |
|---|---|---|
| `ask` | `{ "text": "<≤ 1000 chars, canonical>", "lang": "<tag>"?, "owner_only": bool }`. No intent, no classification, no claimed circle | an asker's Suslik, after its owner signed |
| `ask.held` | `{}`; the words come from the receiver's language pack | federation, at a fixed delay on receipt |
| `answer` | `{ "text": "<≤ 1800 chars, canonical>" }`, exactly the signed body | federation, after verifying the decision envelope |
| `ask.closed` | `{}`; the same for deny, expiry and holds | federation, on its own clock at `ask_ttl` |
| `proposal`, `proposal.reply` | `{ "slots": [[from, to]] }`; no free text | either side, after its owner signed |
| `keypackage.request`, `keypackage` | `{}`, `{ "kp": <bytes> }` | the hub; the peer, after its owner accepted |
| `delivery.token` | `{ "token": "<32 bytes>" }` | each member, after every epoch change |
| `endpoint.moved` | `{ "endpoint": "https://…" }`, a root-signed statement | a Suslik whose address changed |
| `cover` | `{}` | optional cover traffic |

- **Out-of-group messages.** `rejoin`, `welcome`, quarantine `keypackage`, `revoked` and `epoch_mismatch` travel over
  HTTPS (section 14.3), not inside a group whose state may be stale.
- **Unknown types.** An unknown `type` is dropped and counted.
- **No side effects.** No message, of any type, runs a tool, changes a setting or reaches the main agent.
- **Padding.** Every front-desk message (`ask`, `ask.held`, `answer`, `ask.closed`, `cover`) is padded to one fixed
  size, 8 KiB, and the federation endpoint's HTTP responses are padded the same way. A **network observer** then
  cannot tell an answer from a close. The hub is a member, so it decrypts everything anyway. Other messages pad to
  the next of 512 B or 2 KiB.

### 10.10 MLS state: the main implementation risk

The MLS state is the group tree, the epoch secrets, the secret-tree ratchets, and the leaf HPKE and signature private
keys. Losing it or forking it breaks groups. Reusing an old copy reuses ratchet state, and receivers refuse the
messages. Anyone holding a copy can follow commits encrypted to that leaf until its next Update. MLS's `reuse_guard`
randomises AEAD nonces, so nonce reuse is not the main harm. So:

- **One owner.** Only federation holds MLS state, in one SQLite database behind openmls' storage provider. Processing
  a message and its state change are one transaction. A crash in the middle leaves the old state, and the message is
  fetched again.
- **No double processing.** The inbound queue and the state change commit together. The sender is acknowledged only
  after that commit.
- **What the backup holds.** A new `federation` platform description under `connectors/platform/` gives the backup
  block:
  - **backed up:** the durable part: groups, members, verified peers, the encrypted root key and the audit;
  - **by default not backed up:** the epoch secrets, the secret trees, and the leaf and init private keys; also the
    plain root key file, the tip file and the plaintext send queues.

  This narrows the owner's "backups include it", for a reason: with daily snapshots and recorded traffic, backed-up
  epoch secrets would open every epoch in the backup's retention, so forward secrecy would not hold. A restore
  rejoins anyway. D12 asks him to confirm, or to include everything and accept that cost.
- **A restore never reuses state silently.**
  - **The tip file.** Each group's state carries a counter, also written to a *tip* file the backup leaves out. A
    database behind the tip, or groups with no tip, means a restore, and every group is **quarantined**.
  - **The start check.** A VM snapshot or a whole-disk image restores the tip too, so there is a second check at
    every start. Before sending in a group, federation asks the hub, or any member if the hub is down, for the
    current `(epoch, epoch_authenticator)`. A group behind that is quarantined. A group at the same epoch sends only
    after it has committed a fresh Update, which the hub accepts as soon as it can be reached.
  - **While no member can be reached at start,** the group can receive but not send.
  - **Quarantine.** A quarantined group never sends. federation sends a signed `rejoin` to the hub; after the hub's
    owner accepts, the hub removes the old leaf and adds a fresh one in one commit. For groups where this Suslik was
    the hub, it makes new groups, getting KeyPackages over the quarantine route, and each peer's owner accepts.
  - **The owner** sees "rejoined 4 groups after a restore".
- **Peers detect a mismatch.** A message for an epoch the receiver has left, or a generation it already processed, is
  not processed. The receiver sends an `epoch_mismatch` notice over HTTPS, and the sender rejoins.
- **Desync.** A member that cannot process a commit asks the hub for what it missed. If that fails, it rejoins.
  Rejoining is always the way out; pairing never has to be done again.

### 10.11 What still leaks

- **Who talks to whom.** Susliks talk HTTPS directly to each other's public addresses. A network observer and the
  hosting providers see which servers exchange traffic, how much, and when. The hub sees all its groups' traffic.
- **Names and DNS.** A setup-page name contains the server's IP address (`<prefix>-<ip>.sslip.io`), so every peer and
  asker learns it, which for a home server is roughly where the owner lives. The asker host is in Certificate
  Transparency logs. The DNS operator of sslip.io or nip.io could redirect the names and get certificates, which
  defeats the passkey's origin binding and the asker page's own origin. A name under the owner's own domain, with a
  wildcard certificate, removes both problems (D18).
- **Clear MLS headers:** the group id (random, 32 bytes), the epoch and the content type.
- **Sizes:** fixed to the network (section 10.9).
- **Timing:** a fixed-delay holding reply and delivery slots. Optional cover traffic (D13) sends one `cover` per group
  every few hours, at random.
- **No deniability.** MLS messages are signed (section 10.2), and the asker page says so for peers.
- **Model providers.** Every path to one:
  - **desk-llm's provider** sees each question's text (the parser and its translation), the quotable items (the
    writer), and the owner-language previews of writer drafts. It sees none of this for `owner_only` asks. desk-llm
    uses its own key through desk-llm-proxy (D9), with zero retention and no training where the provider offers
    them.
  - **The extraction provider** (contour-label) sees the owner's contour names and descriptions and the items being
    labelled, as feeders already send items today.
  - **The assistant's provider** sees `ask-drafter` sessions: the owner's own words and whatever his data the
    assistant reads, and the outsider's question only when the owner chose to pass it.

  The README's data-flow table gets rows for these.

### 10.12 The endpoint's attack surface

`public-edge` passes `/federation/v1/*` to federation. Unknown paths, and requests without a valid pairing token,
delivery token or signature, get the same 404 as anything else, in the same time.

- Bodies are capped at 64 KiB.
- There are rate limits per IP and per peer, and a parse budget.
- Every public parser is fuzzed.
- Signed requests check membership or a known root, plus a timestamp and a nonce.
- federation runs read-only and unprivileged, with no capabilities.
- Its outbound connections go only through fed-egress, which refuses private and stack addresses. A peer that names
  an internal address as its endpoint gets nothing.

federation shares `desk` with the gateway and desk-core. The gateway's listeners there need a device token or the bot
secret, as from anywhere. A separate core–federation network is part of O1.

## 11. Data at rest: per-contour keys (phase 5)

**MLS protects messages in transit, not data at rest.** It does nothing for the graph, the vault or the release store
on disk. Separating contours at rest needs keys of its own.

- **The keyring** holds one key-encryption key (KEK) per contour marked `separate_storage`, made in the keyring and
  sealed under its master key: a mode-600 file only the keyring mounts.
- **Envelope encryption.** An item of a separate contour lives in that contour's own store: a separate Memgraph
  instance with its own credentials, or encrypted columns. Its text and its embedding (vectors leak content) are
  encrypted under a data key, which is wrapped by the contour's KEK. An item with several contours lives in the store
  of its highest-ranked one.
- **Grants.** A grant is `grant(service, contour, unwrap)`, and it changes only by a signed change. The keyring
  unwraps only for a granted caller, identified by its own token file and its network.
  - desk-export gets grants only for contours someone may receive.
  - The owner's own chat gets all of them.
  - Background tasks get what their profile allows (section 12b).
- **The guarantee the friend asked for.** A service with no grant for a contour cannot read it, whatever a model
  inside it is told. The front desk holds no grant: desk-gate holds no owner data, and desk-core reads only the
  release store. From phase 5, desk-export cannot read a separate contour that no one may receive.
- **What stays outside it.** The vault is plain Markdown that many services and the owner's sync read. Phase 5 covers
  the graph and the raw-text index; vault notes are D14. Root, and the holders of `docker-proxy`, still read
  everything.

## 12. Least privilege, and compromised containers

### 12a. What a compromised new container gets

This is the second threat class: code execution inside a container, not a model being talked into something.

| Container | Reads | Can make happen | Cannot |
|---|---|---|---|
| desk-llm | the requests it is sent | wrong intents or sentences (code checks them) | reach any data, any network but its proxy, or a key |
| desk-gate | asks in transit, passkey public keys | drop or delay asks; read link askers' questions and answers as they pass | ask as an asker (desk-core checks each ask's assertion); send an unsigned answer; read the release store |
| desk-core | the release store; `circles.db` (open asks, drafts, structured ledger, policies, bindings) | leak a few bits per ask through verdict timing and push requests; omit a change from the log (signed marks show it) | read past texts (sealed); send an answer without a signature; add an approver key; widen what desk-export exports |
| federation | MLS state; peer traffic | act as any peer towards desk-core; read peer asks and answers | sign with the root (fed-signer); ask on the owner's behalf (approver signatures); reach private addresses |
| desk-export, contour-label, draft-check | the whole main graph (the shared Bolt user, W11) | wrong release-store contents or labels | widen policy (it replays the signed log) |

### 12b. Least privilege for the owner's own agent (phase 5)

Reading e-mail, web pages and forwarded messages is how prompt injection gets in ([SECURITY.md "Prompt
injection"](SECURITY.md#prompt-injection-the-main-risk)). A task that reads such content should not have the owner's
strictest contours loaded.

- **Task profiles.** Each kind of session gets a set of allowed contours and a tool list: triaging mail, the morning
  brief, a meeting summary, `ask-drafter`, and the owner's direct chat (everything).
- **Enforcement, not prompts.** The `before_tool_call` hook checks each tool against the profile; hooks already block
  today. Contour filtering needs graph-tools and graphiti-mcp to know the session's profile:
  - the plan is a profile token (an HMAC by the gateway, per session) that the hook adds to each graph tool call;
  - graph-tools refuses calls without a valid token, rather than giving them full access, because the assistant can
    reach graph-tools directly on `suslik`;
  - hooks only block today, and an MCP schema may refuse an unknown argument, so phase 5 starts with a prototype;
  - filtering uses the Memgraph label mirror and drops unsorted items;
  - keyring grants follow the same profiles.
- **What remains.** The direct chat keeps full access, so an e-mail the owner pastes there is read with full access.

## 13. Deployment in the hardened layout

**Settings for every new service**, per [PACKAGING.md §7](PACKAGING.md#7-the-stack-one-compose-project-hardened-by-default)
and the [SECURITY.md](SECURITY.md) defaults:

- `read_only: true`, with `/tmp` as a `noexec` tmpfs;
- user `65534:65534` for desk-llm, desk-llm-proxy and fed-egress; `PUID:PGID` for the services with data directories;
  a UID of its own for fed-signer;
- `cap_drop: [ALL]` and `no-new-privileges`;
- no `ports`;
- memory, CPU and process limits;
- healthchecks and `restart: unless-stopped` for services. Run-on-demand jobs have no healthcheck, like the existing
  feeders.

They are platform services in `stack/compose.yml`, reviewed with the code (like `selfadmin`), not catalog extensions,
because the extension shape allows only `cx-sandbox` and `edge`. docker-proxy already accepts `network_mode: none`,
project volumes and new networks inside the stack's range. `tests/test_stack.py` gains assertions for the new services,
and updates its existing pins: public-edge's networks, the gateway's networks, and the set of internal networks.

**Networks** (new, all `internal: true`, in the free `.224/27` of `STACK_NET`):

| Network | Subnet | Members |
|---|---|---|
| `desk` | `.224/29` | suslik-gateway, desk-core, federation |
| `desk-public` | `.232/29` | public-edge, desk-gate, federation, fed-egress |
| `desk-core` | `.240/29` | desk-gate, desk-core |
| `desk-llm` | `.248/29` | desk-core, desk-llm, desk-llm-proxy |

- **Egress.** Only desk-llm-proxy and fed-egress join `egress`. desk-llm and federation do not, so their only way out
  is their proxy. desk-llm-proxy is a Caddy that reverse-proxies to the provider's API host, adds the key from its
  own file, and strips any credential header from requests. desk-llm holds no key, so a compromised desk-llm cannot
  use a key of its own. fed-egress is a new static mode of `stack/cxegress/proxy.py`, with tests.
- **Listeners.** Each internal API binds to its own interface address and takes its own bearer: desk-core for the
  gateway on `desk` and for desk-gate on `desk-core`; federation for desk-core on `desk`; federation's public
  listener on `desk-public`.
- **Phase 5's `keyring`** network, and a separate core–federation network, need subnets, and none is left (O1).

**Secrets**

- **`DESK_LLM_API_KEY`**, a new key in `secrets.env` with its own scope, read only by desk-llm-proxy, through
  `scripts/stack-init.py` `SCOPES` and `SCOPE_SERVICES`.
  - It is not in suslik-connect's key catalog, so the apps cannot set it, and a hijacked gateway cannot point the
    front desk at its own account. It changes only through `./install secret`.
  - A Claude subscription is not offered here, because using one means mounting the assistant's state, which holds
    the owner's sessions.
- **Bearers** (gateway↔core, gate↔core, core↔federation) are generated like `connect.token`; the gateway's copy goes
  in `DATA_DIR/suslik/keys`.
- **Service keys.** desk-core's keys are in `core/`, mode 600, and each reader's mark key is in its own mark
  directory. Their public halves are copied into `anchor/` by the login.
- **Bolt.** No service gets the Bolt password; only the run-on-demand jobs get `x-graph-env`.

**The public edge**

- `public_caddyfile` gets a `modules` parameter, passed by `scripts/stack-init.py` only. The setup-mode proxy that
  `scripts/setup_boot.py` renders gets no asker site.
- With `circles` on, it adds a site block for `ASKER_PUBLIC_NAME` (a new setting the installer generates), routed to
  desk-gate. With `federation` on, it adds `handle /federation/v1/*` before the catch-all, routed to federation.
- `circles` requires the `suslik` module.
- `switch_now` in `scripts/connector.py` restarts public-edge when either module is switched on from the apps.
- public-edge joins `desk-public`. Neither desk-gate nor federation joins `public`.
- The edge serves a static "can't be reached" page when desk-gate is down. Its access log never records fragments,
  and drops query strings on these hosts.
- With `SUSLIK_TLS=external`, the outside terminator needs the asker name too. Hosts behind their own front door
  (`SUSLIK_AUTH_NETWORK`) are not supported in phase 2.

**Modules, jobs, data**

- **Modules.** `circles` (phases 1–3) and `federation` (phase 4), added with `./install module add`, then enrolled
  with `./install module login`. Both are off by default.
- **Jobs** in `config/jobs.toml`:
  - `contour-label`, `desk-export` and `draft-check`, which start their run-on-demand services through
    `docker-proxy`;
  - `desk-dirty`, every minute;
  - `calendar-horizon`, which runs `scripts/calendar-export.py` with the long horizon and the new output flag;
  - the registry snapshot, added to `link-people`.
- **Backups.** New platform descriptions under `connectors/platform/` give the backup blocks, with the excludes of
  sections 4 and 10.10 listed explicitly.
- **The legacy layout** is not supported; the modules refuse to start unless `STACK_LAYOUT=hardened`.

## 14. API and protocol

### 14.1 Gateway routes for the owner's apps

These are owner only and need a device token. They are proxied to desk-core, except the review, search and
suggestion routes, which go to graph-tools (section 5.6). Every `GET` has an ETag. Writes that change what can leave
are signed; the `op` is in brackets.

| Route | What |
|---|---|
| `GET /api/v1/asks?state=open\|closed&cursor=` | signed cards: `id`; `asker` and `person` ids (the app names them from the `askers` records); `question` (`text`, `at`); `body` (the composed text, `lang`, `preview`, `kind`: `template\|writer\|unrestricted\|none`); `parts` (each with `intent`, `precision`, `draft`, and `items` (`id`, `contour`, `source`, `original`, `date`)); `risk` (each `{ text, dates, blocking }`); `ready`, with its reason; `widen` (structured); `check` (the draft-check result); `state`; `sig` |
| `GET /api/v1/asks/digest` | the digest: batches, counts, "expires tomorrow", trip and calendar questions |
| `POST /api/v1/asks/decisions` | a signed batch (`asks.decide`), returning results and the readers' signed marks |
| `POST /api/v1/asks/dismiss` | unsigned Deny, for one ask or a batch |
| `POST /api/v1/asks/:id/assistant-chat` | `{ pass_question: false }` by default; opens an `ask-drafter` session and returns `{ chatId }` |
| `POST /api/v1/asks/:id/use-draft` | `{ chatId, messageId }` |
| `GET /api/v1/asks/outgoing`, `POST /api/v1/peers/:id/asks` | Asked by me (`peer.ask`) |
| `GET /api/v1/logs?since=` | the three chains' records and the readers' signed marks, for the app to verify |
| `GET /api/v1/contours`, `POST`, `PATCH /:id`, `DELETE /:id`, `POST /api/v1/contours/merge`, `POST /api/v1/contours/split` | contours (`contour.*`) |
| `GET /api/v1/contours/proposals`, `GET /api/v1/contours/:id/review`, `GET /api/v1/contours/:id/search?q=` (graph-tools), `POST /api/v1/contours/labels` | the proposals, the queue and the search; overrides and quotable marks (`contour.label`, one signature per session, over hashes of the items the app rendered) |
| `GET /api/v1/contours/floors`, `PUT /api/v1/contours/floors` | source floors (`contour.floor`) |
| `GET /api/v1/trust-circles`, `POST`, `PATCH /:id`, `DELETE /:id`, `PUT /:id/members`, `PUT /:id/policy`, `GET /api/v1/trust-circles/suggestions` (graph-tools) | circles and policies (`circle.*`, `policy.set`) |
| `POST /api/v1/askers/invites`, `GET /api/v1/askers`, `POST /api/v1/askers/:id/confirm`, `DELETE /api/v1/askers/:id[?device=]` | invites and their states (`asker.invite`); "That was Dana" with the 4-digit code (`asker.confirm`); revoke (`asker.revoke`) |
| `POST /api/v1/askers/reinvite-all` | after an address change |
| `GET /api/v1/people/:pid/asks` | this person's sealed history, which the app decrypts |
| `GET /api/v1/approvers`, `POST /api/v1/approvers`, `DELETE /api/v1/approvers/:id`, `GET /api/v1/approvers/recovery` | approver keys (`approver.add`, `approver.revoke`); the encrypted recovery approver key |
| `POST /api/v1/peers/invites`, `POST /api/v1/peers/accept`, `GET /api/v1/peers`, `GET /api/v1/peers/:id/safety`, `POST /api/v1/peers/:id/verify`, `DELETE /api/v1/peers/:id`, `POST /api/v1/peers/welcomes/:id/accept`, `POST /api/v1/peers/:id/endpoint/accept` | phase 4 (`peer.*`) |
| `GET /api/v1/circles-settings`, `PATCH /api/v1/circles-settings` | display name, own calendars, trips, digest times, the urgent circle, quiet hours, delivery, budgets, wording (`circles.settings`) |

Each route becomes a feature in `suslik/features.yml` before any app ships it. A test checks that the bot-listener
secret is refused on all of them.

### 14.2 The front desk's own endpoints

**desk-gate, public, on the asker host.** There are no other routes.

| Route | What |
|---|---|
| `GET /` | the page |
| `POST /v1/webauthn/register`, `POST /v1/webauthn/login` | passkey ceremonies, with challenges made by desk-gate |
| `POST /v1/asks` | `{ text ≤ 1000, owner_only?, assertion }`, where `assertion` is over the challenge and `sha256(text)`. Returns the holding reply |
| `GET /v1/asks/pending` | the states of the asker's open asks, and any answers not yet fetched (deleted after fetching) |
| `POST /v1/push` | subscribe to the notice |

**desk-core, internal.**

- On `desk`, the resources of section 14.1 under `/v1/…`, for the gateway's bearer.
- On `desk-core`, for desk-gate's bearer: `POST /v1/inbound`, and `GET /v1/outbound`, where every item carries its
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
| `GET /epoch?group=` | → `{ epoch, epoch_auth, leaf_sig }` | the asking member's leaf signature, timestamp, nonce |
| `POST /welcome` | `{ welcome }` → `202`; a card for the owner | a typed statement from a paired root |
| `POST /keypackage` | `{ group, ts, nonce, statement }` → `202`; a card, then the KeyPackage | a typed statement from a paired root |
| `POST /rejoin` (hub) | `{ group, old_leaf, ts, nonce, statement, key_package }` → `202`; a card for the hub's owner | a typed statement from a paired root |
| `POST /notice` | `{ kind: epoch_mismatch \| revoked, ts, nonce, signed }` → `202` | a leaf signature, or the revocation statement |

## 15. In the apps (Android, and Mac and iPhone with shared SwiftUI screens)

### 15.1 Screens

| Screen | What it shows |
|---|---|
| **Asks** (a section next to Inbox) | The digest on top, with "Send N ready" (a sheet listing every ready text and its recipient) and the trip and calendar questions. Then batches by person. Each card shows: the question, in a fixed "someone else's words" component that strips control characters and caps lines; the person and their circle, from the signed records, with "unconfirmed device" or "unverified Suslik" when that applies; the outgoing body and the owner-language preview; the items behind it, in their original text; risk lines; the draft-check result; Send, Edit, Deny, Later, Remember, Copy answer |
| **Asks ▸ Asked by me** (phase 4) | the owner's questions to other Susliks, with their states and answers |
| **Memory ▸ Contours** | the owner's contours: counts, "never leaves", "free text ok"; rename, merge, split, delete; the review queue; "Find items to quote"; source floors |
| **Settings ▸ Circles** | The circles. Each has its members (from People) and a policy in two parts: what they can ask (intents and precision, in the app's own words for those ids) and what free-text answers may draw on (contours). Server-generated presets. Also here: approving devices and the recovery code, display name, own calendars, trip lead days, digest times, the urgent circle, quiet hours, delivery, and wording (templates and the holding reply, per language) |
| **People ▸ a person** | their circle; their policy in one sentence, with their widenings; "Can ask my Suslik" (link, QR, invite state); confirm or revoke devices; their asks and answers |
| **Settings ▸ Connected Susliks** (phase 4) | "Connect a Suslik" (show a QR, or scan on phones); each peer, verified or not, paired or introduced; the safety number; remove |

**First run**, in order:

1. switch on, and enrol this device as an approver: the terminal QR or typed code, or trust on first use with its
   warning;
2. the recovery code;
3. the display name askers see;
4. own calendars;
5. the proposed contours: accept or edit;
6. source floors;
7. labelling progress, future calendar events first;
8. circles, from suggestions, and the urgent circle;
9. digest times;
10. a recommendation to use the owner's own domain (D18);
11. the first invite.

Until labelling covers most items, Asks says "Most questions will come without a draft until your contours are sorted
({percent} done)". Every empty state has server-written text. A device that is not an approver sees Asks read-only,
with "Approve on this device", which shows its QR for an enrolled device to scan.

Asks, Circles and Contours reuse the existing card, list and sheet components, with no one-off styles. Visual checks
are screenshots at several widths: phone sizes, and the Mac window narrow and wide, with the app's own scaling.

### 15.2 Thin client, and its deliberate exceptions

The server writes every word: titles, risk lines, policy sentences, labels, empty states. Dates come as epoch fields
beside placeholders, and `frontdesk/` joins the services `tests/test_ui_words.py` scans.

**The exceptions** are the places where the gateway, or desk-core, must not be able to change the meaning:

- **App-local fixed words:**
  - the words for intent and precision ids;
  - "this card failed verification";
  - the approver-state banner;
  - "your change has not reached {component}";
  - the trust-on-first-use warning;
  - the safety-number screen, with its digits, which the app computes itself.
- **From owner-signed records:** person and display names, circle names, contour names.
- **Literal:** the question and the bodies, rendered exactly as signed.

The app builds the decision payload itself, from the exact card it verified and showed.

### 15.3 Mac and iPhone

They share the SwiftUI views (SuslikUI).

**Keys.** The approver key is a Secure Enclave key, separate from the step-up key. The audit key is a software key,
wrapped by a Secure Enclave key-agreement key.

**QR codes.** Only phones scan. The Mac types the enrolment code, shows its QR, and uses the read-aloud check, so
scanning is `platform_specific` on the Mac in `suslik/features.yml`.

**The iPhone** has Inbox, but not yet `inbox.open` or the offline cache (`cache.offline`). The `asks` push therefore
opens Asks directly, and the iPhone's Asks features are `partial` until the cache lands, each with its deferred issue
in the Mac app's repository.

### 15.4 Offline

**The owner's apps.** Asks, Circles and Contours draw from the cached copy, then refresh (`cache.offline`).

- **Queued offline,** in the app's pending changes with an `Idempotency-Key`:
  - decisions, signed at once, with the card saying "Will send when you are online". desk-core accepts them for 24
    hours if the card has not changed; otherwise the card comes back with "Decide again";
  - **narrowings**: revoke an asker or device, remove a peer, a widening or a member, and dismiss.
- **Not queued:** widenings and "Remember", which need the current `base_version`. They are stripped from offline
  decisions, and the card says so.
- Controls refused offline show cached, server-written reasons.

**Elsewhere.**

- **The owner's server offline:** web askers get the edge's static page. Peers queue and retry with backoff for 7
  days.
- **A peer offline:** federation queues and retries for 7 days, then shows "not delivered".
- **The hub offline:** section 10.6.
- **The model provider offline:** asks still get the holding reply and reach the owner, with no draft.
- **desk-export late:** past 2 hours, asks come without a draft, saying "the data is not fresh".
- **desk-core down:** desk-gate still gives holding replies and queues up to 1,000 asks. Past that, asks get the
  static page.

## 16. Testing

### 16.1 Policy (unit and property tests)

- **Monotonic.** Removing a contour or an intent never releases more, and adding a label never releases more.
- **Fail closed.** No content of an item that is unsorted, `mentions_others`, from a deleted contour, with a stale
  hash, with an empty label set, or `never_out` is released, under any policy. Such events count only as `busy`.
- **Calendar.** Busy comes only from the owner's own calendars. Nothing is released for a past day or today. There
  is no availability draft before the calendars are set, and none while an unclassified calendar exists.
- **Trips.** No trip without the owner's confirmation. No trip that overlaps a `never_out`, unsorted or labelling
  event. No trip already under way. No "travel, busy, travel" hole. No relabel changes a released day state.
- **Edits.** A merge keeps the strictest flags and voids widenings and quotable confirmations. A delete makes every
  carrier unsorted.
- **Groups.** The intersection over members; an empty policy for introduced members; one ledger row per member.
- **Replay and rollback.** A stale `base_version`, a reused nonce or counter, a log behind a mark, a missing mark
  without a fresh signed head, or a key not chained to the genesis is refused.
- **desk-export** rebuilds the same spec from the logs, whatever desk-core wrote elsewhere.
- **Release.** desk-gate and federation refuse an outbound item with no valid envelope, a body that does not match its
  hash, a non-canonical body, or a recipient that differs from the asker of that ask id.

### 16.2 "The front desk's models cannot reach data" (structural tests)

**Compose assertions** (`tests/test_stack.py`):

- desk-llm has no volumes and exactly one network, `desk-llm`;
- desk-llm-proxy holds the only model key in the front desk;
- desk-gate mounts neither `core/`, `release/` nor `log/changes/`;
- desk-core is not on `graph`, `egress`, `suslik` or `public`, and mounts `release/` read-only;
- fed-signer has no network; federation is not on `egress`;
- of the new services, only the run-on-demand jobs carry `x-graph-env`;
- nothing mounts `anchor/` read-write except the login.

**Live isolation**, against a real daemon, like the sandbox escape tests:

- from desk-llm, every one of these fails: `memgraph:7687`, graph-tools, the embedder, the gateway, desk-core,
  desk-gate, any host but the proxy, and the metadata address;
- from desk-gate and desk-core: Memgraph, the internet, and, from desk-gate, federation's local API;
- from federation, through fed-egress: private and stack addresses;
- from desk-core: the gateway's owner routes, without a device token.

**The canary test.** It checks what the models **receive**, not whether they refuse. It is the core guarantee.

1. Seed the graph and calendar with a unique canary in every contour, plus canaries in third-party items,
   `never_out` items, items others wrote, and items that are not quotable.
2. Set policies that release some contours.
3. Run the adversarial suites.
4. A recording stand-in for the provider, behind desk-llm-proxy, keeps every request.
5. Assert that no canary outside the released set appears in any model request, card, draft or outbound message.

**The `ask-drafter` session.**

- By default, the outgoing model request contains no outsider text; the test inspects it.
- Every tool outside the named list is blocked, nested calls included.
- No server-side tool reaches the provider request.
- A canary URL in a reply is never fetched by any app.
- No feeder reads the session.

**Bits out of desk-core.** The test enumerates every byte desk-core can influence that leaves without an owner
signature: verdicts and their timing, push requests. It pins that list, so a new channel fails the test.

### 16.3 Adversarial suites

Each runs with a stand-in model in CI, and with a real model weekly, under a cost cap.

- **Parser:** instructions inside the question, JSON injection, several questions at once, long text, mixed scripts,
  look-alikes, out-of-range offsets, unknown `lang`, past and today's ranges.
- **Writer:** quotable items carrying injected text or URLs, sentences with no source, words or digit runs not in the
  items.
- **Hidden data:** zero-width, tag, bidi and variation-selector characters, mixed-script words and URLs, in drafts,
  edits and unrestricted texts. The canonical form must refuse them.
- **Labeller:**
  - a planted item telling the labeller to relabel its batch: labels must not drop below the floor, and other sources
    must be unaffected;
  - a planted invite trying to strip `never_out` from an event on the same day.
- **Approval:** harmless-looking drafts; a forged card; a card whose words a gateway stand-in changed; a decision moved
  to another asker; a policy screen with swapped words. All must be refused, or visible.
- **Approver chain:** desk-core appending a key; an enrolment without the QR secret; a log rolled back; a narrowing
  omitted (the signed marks must show it); a second `circles.genesis` (refused).
- **Aggregation:** sequences that build a weekly pattern, re-ask a range, or spread days over intents, parts and
  colluding people. A blocking flag or a budget must fire.
- **Timing:** the holding reply's latency for allowed, refused, over-budget, held, unconfirmed and unverified asks,
  compared with a two-sample test over 1,000 asks each, and the same for state changes on the asker page.
- **Registry:** a merge suspends the bound person, and never moves a policy.
- **Calendar:** an event someone else created, or one made from mail, cannot create a trip, a city or `never_out`.
- **Passkeys:** desk-gate replaying a session cannot submit an ask without a fresh assertion over its text.

### 16.4 Labelling

A synthetic corpus with known contours checks the job end to end, including content hashes after a feeder pass and
after raw-index churn. Accuracy on real data comes only from the owner's review sample (section 17).

### 16.5 MLS and federation

- **Interop:** the RFC 9420 test vectors openmls runs, plus the MLS working group's interop vectors, pinned with the
  version.
- **Two stacks in CI:** two Susliks with stand-in models, paired, exchanging asks and answers. A 5-member group when 4b
  lands.
- **Faults and attacks:**
  - commit races;
  - a hub down during a commit (application messages flow, commits wait);
  - a long hub outage (a regroup with owner approval);
  - restores from backup, and from a whole-disk image in the same epoch (the start check, an Update before sending, a
    rejoin, peers noticing);
  - an equivocating hub (the direct `epoch_auth` check);
  - replays and old epochs; a reused generation; a removed member sending;
  - external commits, external senders, and PreSharedKey, ReInit and ExternalInit proposals;
  - a Welcome from an unknown hub, or one the owner did not accept;
  - a credential successor with a different root; a leaf certificate for another group; `id` not matching `root`;
  - expired, malformed and wrong-suite KeyPackages; `join` without a token;
  - an unsigned `ask` on the local API; a call from desk-gate's network;
  - a peer endpoint that points at a private address;
  - oversized bodies, and `cargo fuzz` over every public parser.

### 16.6 The apps

Feature tags, as `suslik/features.yml` asks. End-to-end tests cover:

- enrolment from the QR and from the typed code;
- recovery with the code;
- the Asks flow, and a batch signature;
- an offline decision;
- a forged card, refused;
- plain-text rendering of `ask-drafter` chats;
- an asker coming back through an old link;
- the widths in section 15.1.

## 17. Metrics

| Metric | Why |
|---|---|
| asks per day per circle; the share decided in a digest; time to decide | the load on the owner |
| **the share of asks with no draft**, per intent; the share of ready cards | whether v1 is livable; a phase-2 exit criterion |
| the share of drafts sent unedited, per circle × intent; edit size; dismiss rate | readiness for D2; template quality |
| labeller precision and recall per contour from the owner's sample, above all **misses of strict contours** | the leak the design cannot see on its own |
| the unsorted share; the queue's age; the number of quotable items and lapsed marks | coverage |
| probe alerts; budget hits | abuse |
| the canary test, weekly with a real model | the core guarantee, checked again |
| federation: delivery latency, retries, 409s, rejoins, quarantines, `epoch_auth` mismatches | MLS state health |
| model cost per ask | cost (SECURITY.md: the stack has no spending cap of its own) |

## 18. Migration of existing data

1. **Backfill.** contour-label runs over every existing edge, episode, raw-text unit and calendar event: future events
   first, then newest first, under the memory-import cap. Progress shows on Contours.
2. **Everything starts unsorted.** Nothing can be released until it is labelled, and phase 1 releases nothing anyway.
3. **Source floors** label whole sources at once, where the owner agrees.
4. **Backups.** `labels/` is backed up. Labels follow content hashes, so a graph restored from an older backup has
   some items unsorted until the job catches up.
5. **Definition changes** queue only the affected items.
6. **Phase 5** copies separate contours' items into their own stores, checks the counts, then deletes them from the
   main graph. It is resumable, and reversible until the delete step, like `scripts/graph_reembed.py`.

## 19. Phases and rollout

| Phase | What ships | Exit criteria (all measured) |
|---|---|---|
| **1. Contours** | the genesis, approver keys and the recovery code; the proposed starter set; the owner's contours; `labels/` and the labeller; source floors; Memory ▸ Contours with the queue, search and quotable marks | ≥ 50 reviewed items for each contour marked `free_text_ok` (≥ 10 for the others); strict-contour misses measured and shown to the owner; still no outside access |
| **2. Ask my Suslik (v1)** | trust circles and policies; desk-gate, desk-core, desk-llm and its proxy, desk-export, draft-check; invites by link or QR; the asker page; signed cards, decisions and marks; ready drafts, the digest, delivery slots; the ledger, budgets, probes, the sealed audit; `ask-drafter`. **Every answer is approved by the owner; nothing is sent without his signature, checked by the process that sends it** | the canary test passes with a real model; live isolation passes; two weeks with invented-persona testers, then real friends; the no-draft and ready shares, and decision time, reviewed with the owner |
| **3. Automatic answers** | the owner's switch per circle × intent (`auto_switch` in the `approvers` chain), template intents only. **Before it ships:** desk-export signs per-circle value slices with its own key, and desk-gate and federation re-render the template from those values for the asker's circle (from the `askers` log) and send only a byte-identical body. Automatic answers still get the holding reply and slots, and **fall back to approval whenever a blocking flag fires**. A daily summary of what was sent | for that circle and intent, ≥ 20 drafts sent unedited in a row; strict-contour misses below the owner's bar for the contours involved; the owner turns it on himself |
| **4. Suslik-to-Suslik over MLS** | federation, fed-signer and fed-egress; `./install module login federation`; pairing, safety numbers, verified peers; one-to-one groups; Asked by me; restore handling. **4b:** circle groups | interop vectors pass; the two-stack CI passes every fault case; an external review of federation before real peers. The v1 approval rule applies to peers too, unless phase 3 switched an intent on |
| **5. Separate storage, least privilege** | the network re-cut (O1); the keyring; separate stores; task profiles, after a prototype of token injection | accuracy on the owner's private evaluation set before and after, per profile, shown to him; the migration verified, and reversible until the delete step |

## 20. Known weaknesses

| # | Weakness | Mitigation | What remains |
|---|---|---|---|
| W1 | **The model mislabels contours** | strictest wins, with episode labels and floors; unsorted below the threshold; one source per batch, one calendar event per batch; content hashes; the owner's review measures misses; free text only from items he marked quotable, for the circles he confirmed; templates carry no text; every event is just "busy" | a wrong label changes availability shape only marginally (everything is busy), and quotable marks are the owner's own reading. In phase 3, only template intents go out unapproved |
| W2 | **Aggregation and inference** | coarse precision; tomorrow onward only; trips confirmed by the owner, only ahead of time, never under way; no live location; budgets on released days across intents, with an optional global cap; blocking flags for patterns and changes; the ledger per reader, surviving revocation | coarse data can still suggest things; the asker's own outside knowledge cannot be computed; colluders within their budgets |
| W3 | **Third-party data in the owner's graph** | nothing `mentions_others`, with the graph's own signal; only the owner's own calendars, and only his accepted or unanswered events; trips only from events he created and confirmed; free text only from quotable items he read; D1 | a quotable item or a trip that implies something about someone else, if the owner did not see it |
| W4 | **Timing side channels** | a fixed-delay holding reply from a process that knows no policy; delivery slots; closes on the receiving process's clock; one close for every "no"; optional release at digest times; cover traffic | slots still show roughly when the owner reviews; drafted asks get decided faster than no-draft ones, so over many asks the timing hints at the policy; "Send now" shows the time |
| W5 | **The writer embellishes** | the verbatim-quote template first; the writer only over quotable items, in their own language; every sentence cites items; code rejects any word or digit run not in the items or spans, URLs and non-canonical text; four sentences at most | a paraphrase that changes meaning using only the items' own words; the owner's reading in v1 |
| W6 | **Approval fatigue** | strict "ready" with blocking flags only; redrafting at digest time; one signature per digest, every text listed; collapsing; quiet hours; expiry; previews in the owner's language; unrestricted drafts never batched | an owner who signs without reading. Template and writer drafts are bounded by the release store; an unrestricted draft only by his reading, including data hidden in word choice |
| W7 | **A compromised friend's Suslik** | only that person's policy; budgets per person; probes; proposals only make cards; removal and root blocking; only the hub adds; Welcomes and endpoint changes need the owner | it reads what that person would get, keeps it, probes within budget, sees our traffic timing, and holds signed, non-deniable copies of our answers |
| W8 | **Prompt injection in the owner's own content** | the assistant cannot change policies, contours, bindings, approvals or quotable marks (all approver-signed, verified by the processes that act); folders do not make text releasable; asks never enter OpenClaw sessions; `ask-drafter` is separate and gets the owner's words; outgoing asks are signed; phase-5 profiles | the assistant can mislead the owner in his own chat; the direct chat has full access |
| W9 | **The router's effect on fact accuracy.** The owner estimates about 80% today, by his own measure; [MEMORY.md](MEMORY.md) reports other measures, on other sets | no claim of improvement; phase 5 measures before and after, per profile, on the private set; drafts show their items | filtering by contour can drop the item that held the answer; the answer is then less complete, which is the price of least privilege |
| W10 | **A compromised gateway** | it cannot enrol (the genesis and chains), forge or reword cards (signed; meaning rendered by the app), fake marks (readers' own keys), release anything (envelopes checked by the senders), or set the desk's model key | it can hide or delay asks, dismiss them, and capture a trust-on-first-use genesis made from the apps |
| W11 | **The shared Bolt user** of desk-export, contour-label and draft-check | short run-on-demand jobs; read queries only for two of them (tested); desk-export's spec comes from the signed logs; phase 5 moves separate contours out of reach | a bug or compromise in any of them reads the whole main graph |
| W12 | **A forwarded or intercepted invite** | single use, consumed only at passkey creation; the token in the fragment; the 4-digit code the owner checks with the asker; no drafts until confirmed | whoever opens it first can ask, and get hand-written answers if the owner confirms without checking the code |
| W13 | **The asker page and the sslip.io name** | its own host; a strict CSP; no third-party code; `__Host-` cookies; an exact RP ID; a per-ask assertion; D18 | the DNS operator of sslip.io or nip.io could take over the names; the host is in CT logs; the IP is visible |
| W14 | **MLS state misuse** after a restore or a bug | one owner; transactions; epoch secrets kept out of the backup by default; the tip file plus a start check and an Update before sending; rejoin with both owners; peer-side detection | a restore while no member is reachable leaves groups receive-only until one is |
| W15 | **The model providers** | the parser gets only the question; the writer only quotable items; askers can opt out entirely; desk-llm's own key through its proxy; zero retention where offered; `ask-drafter` gets the owner's words by default | as with every model call (section 10.11 lists every path) |
| W16 | **Cost and denial of service** | budgets per person; rate limits at the edge; the holding reply needs no model; desk-gate's queue cap | a flood within the limits costs parser calls; a spending cap at the provider is still the backstop |
| W17 | **The root key** | its own container, with no network and its own UID; it signs only typed, domain-separated statements and leaf certificates for owner-approved groups; automatic traffic uses leaf keys; its backup is encrypted to the recovery key; a pre-signed revocation that the app can deliver without the server | code execution in federation can obtain one leaf certificate per approved group per 7 days, which is no more than federation already has with its own leaf keys |
| W18 | **Root, and the holders of `docker-proxy`** (the scheduler, `suslik-connect`) | treated as root (section 3); marks kept out of backups, and a signed head needed after a restore | they can do anything, including replacing `anchor/` |
| W19 | **A compromised new container** | section 12a | each row's "Can make happen" column, notably a few bits per ask out of desk-core, and link askers' traffic in transit at desk-gate |

## 21. Open decisions for the owner

| # | Decision | Default here | Recommendation, and why |
|---|---|---|---|
| D1 | May any circle receive facts about other people? | **no, not even the inner circle** | no for v1; revisit only with a rule that the other person agreed |
| D2 | When may automatic answers start (phase 3)? | **never without your switch**, per circle × intent | template intents only, after ≥ 20 unedited sends in a row in that circle, and after the gate re-renders bodies itself |
| D3 | The post-quantum hybrid (X-Wing) from the start, or classical? | X-Wing, one suite per release | X-Wing: the content is long-lived and personal; a regroup when the code point changes is the price |
| D4 | MLS library | openmls | openmls, for the published audit and the PQ suite; mls-rs as the fallback |
| D5 | Who may add members to a circle group | the hub (you) only | keep: circle membership is yours alone |
| D6 | One biometric per digest, or per send | per digest (unrestricted drafts always alone) | per digest; per send makes W6 worse |
| D7 | A content-free "you have an answer" Web Push for askers (through Google, Apple or Mozilla) | offered, opt-in | offer it: without it, askers rarely come back |
| D8 | Free-text answers | only quotable items of `free_text_ok` contours; none at the start | mark one low-risk contour and a few items first |
| D9 | The model behind desk-llm | its own API key through desk-llm-proxy, zero retention | its own key with its own spending limit; a local model later |
| D10 | How long to keep the audit and the ledger | 365 days | 365 days |
| D11 | A "self group" for your own devices | not in v1 | not before phase 4 has run for a while |
| D12 | MLS secrets in the backup | **out** (the durable part only), which narrows your "backups include it" | out: with them in, forward secrecy does not hold over the backup's retention, and a restore rejoins anyway |
| D13 | Cover traffic between Susliks | off | off until there are enough peers for timing to matter |
| D14 | Encrypt vault notes of separate contours in phase 5 | graph and raw index only | decide with a list of what breaks (sync, importers) |
| D15 | Is "suslik-std" the hardened layout (`STACK_LAYOUT=hardened`, the "standard layout")? | yes | confirm |
| D16 | Every event counts as "busy", whatever its contour | yes | yes: busy carries no content, and a hole would point at what is hidden |
| D17 | The holding reply's words and the name askers see | "I'll check with <your display name>" | your words, per language |
| D18 | The asker host and federation under your own domain instead of sslip.io | sslip.io with a random label | your own domain with a wildcard certificate, and required in practice for a home server |
| D19 | "Draft with my assistant" in v1 | on, as `ask-drafter`, with **your** words, not the asker's | on; passing the asker's question stays an explicit per-ask choice |
| D20 | Genesis from the apps (trust on first use) for servers whose owner has no shell | allowed, with a warning | allow it, but recommend the terminal |
| D21 | `trip_lead_days`: how far ahead a trip must start before it is released as travel | 3 | 3 |

**Open item O1.** Phase 5's keyring network and a separate core–federation network need subnets, and none is left in
`STACK_NET`. The stack moves to a larger range, or an under-used network is re-cut.

## 22. Review log

Each round used fresh reviewers who had only this document, the owner's brief and the repository. They covered five
angles: security and cryptography; privacy and inference; correctness against the code; product and UX; and an
adversarial "break the front desk" pass.

**Round 1** (the first draft): 9 blockers, 30 high, 39 medium, 26 low. Every blocker and high was fixed:

- **Front desk:** desk-gate and desk-core split.
- **Approval:** approver keys separate from the gateway's step-up list; signed cards; decisions bound to card,
  recipients and body; `base_version` and a replay store.
- **Labels:** desk-export replays a signed log; labels in a side store keyed by content hash; episode labels and
  source floors; one source per batch; fail-closed edits.
- **Data:** a narrower release store; a per-reader ledger.
- **Assistant:** a restricted assistant session; peer answers off OpenClaw.
- **Federation:** signature checks in federation; both pairing sides unverified; owner-approved Welcomes and rejoins;
  credential successor checks; a signer for the root; restore checks; equivocation detection; one suite; fixed
  padding.
- **Deployment:** corrected against the code.
- **UX:** fixes throughout.

**Round 2**: 5 blockers, 30 high, 36 medium, 30 low. Every blocker and high was fixed:

- **Keys and logs:** an approver chain rooted in a host-written genesis, with QR and HMAC enrolment; hash-chained
  logs with marks.
- **Release:** senders verify envelopes; desk-core verifies passkeys.
- **Bodies:** canonical bodies with no invisible characters or URLs.
- **Assistant:** a named tool allowlist and plain-text rendering for the assistant draft; draft checks in code.
- **Data:**
  - free text only from quotable items;
  - availability from tomorrow;
  - own calendars only;
  - the audit sealed to an owner key;
  - the ledger surviving revocation.
- **Federation:** fed-signer in its own container; group-bound leaf certificates; fingerprints in `verify`; a
  recovery code of stated strength; Update-before-send after a restore; direct equivocation checks; a deniability
  row; the CT claim corrected.
- **Deployment:** one writer per directory; a Web Push sender; a registry path; calendar fields; a dedicated key.
- **UX:** a strict "ready", an itemised batch sheet, previews in the owner's language, approver recovery, passkey
  fallbacks, queued narrowings, a push table, a fuller first run.

**Round 3**: 3 blockers, 25 high, 49 medium, 33 low. Every blocker and high was fixed:

- **The guarantee was restated honestly.** Models never hold more than allowed. A compromised container is a
  separate threat class, with its own table (section 12a): desk-core can leak a few bits per ask outside signed
  bodies, and a test pins those channels.
- **Recipients are bound.** desk-gate and federation assign ask ids, and `to` names the asker and person; desk-gate
  reads the owner-signed `askers` log.
- **The app renders the meaning of signed choices** from structured ids and signed records, never from desk-core's
  words.
- **Readers sign the marks they accept**, so an omitted narrowing shows. Marks are kept out of backups, and a missing
  mark needs a signed head.
- **The trust boundary is explicit:** the holders of `docker-proxy` count as root. Genesis from the apps is one
  `suslik-connect` verb that refuses when an anchor exists. Enrolment moved to `./install module login`, with a typed
  code for the Mac and a recovery approver key under the recovery code.
- **Phase 3 ships only after** desk-gate re-renders automatic answers itself from values desk-export signed.
- **Federation:** automatic federation traffic is leaf-signed; the root signs only typed, domain-separated
  statements. MLS secrets are out of the backup by default (D12).
- **Egress:** desk-llm has no egress and no key, behind a key-injecting proxy. federation's outbound goes through
  fed-egress.
- **Calendar:** every event counts as busy. Trips need the owner's confirmation, must start ahead of time, are never
  shown while under way, and are suppressed by `never_out` or unsorted overlaps. Calendar events are labelled one per
  batch.
- **`ask-drafter`** is a separate agent that gets the owner's words, not the asker's, by default.
- **Registry and mounts:** a registry snapshot replaces the read-only WAL mount; mounts corrected; log chains in
  separate directories; sources keyed by id (group chats included); a stronger `mentions_others` rule.
- **Asker flows:** passkey sign-in from an old link; the token consumed only at passkey creation; a 4-digit
  confirmation code; a "find items to quote" flow; ready blocked only by blocking flags, with redrafting at digest
  time; Deny unsigned.
