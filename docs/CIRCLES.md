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
output reaches the outsider only through deterministic code. In v1 it reaches the outsider only as text the owner
signs.**

What enforces this is separate containers, deterministic code, and signatures checked by the processes that send.
Prompts do not. The system never puts an outsider's words in front of the owner's main assistant.

A second threat is different: code execution inside one of the new containers. Section 12a states what that buys an
attacker. The design limits it and does not claim it buys nothing.

| Part | What it is |
|---|---|
| **Contours** | the owner's own sensitivity labels on his data. Suslik proposes a starter set from his own data, and he edits, merges, splits or deletes it. Every fact gets one or more labels, and the strictest wins |
| **Trust circles** | groups of people the owner sets. Each has a policy: which contours, which kinds of question, how precise an answer may be |
| **Front desk** | the only thing outsiders talk to. A public **desk gate** relays, checks what is sent, and holds no store of owner data. An internal **desk core** holds the policy and reads only a pre-filtered *release store*. One model with no data access turns a question into closed intents. Answers are templates filled by code, or verbatim quotes of items the owner marked quotable |
| **Approval (v1)** | in v1, **every** answer is a draft the owner approves (Send, Edit, Deny) before anything leaves. Send is signed by an approver key on his device. Approvals can widen a person's policy so later drafts come ready, but nothing is sent unsigned. Answering without approval is a later phase, switched on by the owner per circle and kind of question |
| **Suslik-to-Suslik** | **MLS (RFC 9420)** between servers. A one-to-one link is a 2-member group; a circle can be a larger group. Each group's *hub* is the Suslik that created it, after the IETF MIMI drafts |
| **Phases** | (1) contours and a review page; (2) "Ask my Suslik" by link or QR, every answer approved; (3) automatic answers by the owner's switch; (4) Suslik-to-Suslik over MLS; (5) per-contour keys and separate storage, and least privilege for the owner's own agent |

## 1. Goals, non-goals, rules

**Goals**

- An outsider can ask and get an answer that fits his circle. In v1 the owner approves every answer.
- What leaves the server is bounded by code, keys and mounts the owner can check, never by a model behaving well.
- Contours are personal. No code assumes a list of contours, their names, their number or their order.
- Suslik-to-Suslik needs no central server and survives either side being offline.

**Non-goals**

- Answering about other people. v1 releases facts **about the owner only**, to every circle, the inner one included
  (D1).
- Hiding anything from root, or from the services that are root-equivalent on this stack (section 3, "Trust
  boundary").
- Making extracted facts more accurate. W9 says how to measure this design's effect on accuracy. No improvement is
  claimed.

**Rules carried over**

- **No vocabularies** ([NO_VOCABULARIES.md](NO_VOCABULARIES.md)).
  - Code never matches contour names or question words.
  - No list of contour names ships, in code or in settings.
  - The starter set is proposed by a model from the owner's own data. The prompt explains what a contour is;
    prompts are allowed.
  - The labeller gets the owner's names and descriptions. Giving a model category names is what
    `suslik/src/memory-gate.js` does today; adding descriptions is new.
  - Intent and precision ids are protocol identifiers.
- **Thin clients.**
  - The server writes the words the apps show.
  - Dates go out as epoch fields beside placeholders, never formatted into a sentence (`tests/test_ui_words.py`,
    `suslik/test/ui-words.test.js`).
  - The apps stay offline-first: the cached copy first, then a refresh.
  - Section 15.2 lists the deliberate exceptions: words, and checks, that the gateway and desk-core must not be able
    to change.
- **Every app has every feature** (`suslik/features.yml`), or the gap has a deferred issue.

## 2. Terms

| Term | Meaning |
|---|---|
| owner | the person whose Suslik it is |
| asker | someone outside who asks: a person with a link the owner sent, or another Suslik. Bound to a *person* by an owner-signed record |
| contour | one of the owner's sensitivity labels: an id plus his own name, description and flags |
| item | something that can carry contours: a graph fact (`RELATES_TO` edge), an episode (`Episodic`), a raw-text unit, a calendar event |
| quotable | a graph fact the owner read and marked "may be quoted", for the circles or people he confirmed, bound to its content hash. It is the only free text that can be released |
| trust circle | an owner-set group of people with one policy. In code it is `trust_circle`, never `circle` |
| policy | per circle, plus per-person widenings: allowed contours, allowed intents, and a precision level per intent |
| intent | a value of the closed schema the parser outputs (section 6.3) |
| release store | the only owner data the desk core reads: future day states, confirmed trips, quotable facts (section 7.4) |
| slice | the release-store rows one person may receive, signed per day by desk-export, so the sending process can check a body |
| approver key | a device key whose enrolment chains back to the genesis in `anchor/`; it signs decisions and changes |
| component key | a key of desk-export, desk-gate, federation or fed-signer, enrolled by an approver-signed record |
| signed logs | three hash chains of owner-signed records: `approvers`, `askers` and `changes` |
| hub | the Suslik that created an MLS group; it orders commits and relays messages |

**Naming clashes**

- graph-tools already has "circles": groups of people found by Louvain clustering (`circles` in
  `graph-tools/engine.py`, the `circles` MCP tool in `graph-tools/server.py`, names kept in the gateway's
  `suslik/src/circle-names.js`). These *detected social circles* can be suggestions for trust circles, and are never
  the same object.
- [modules/suslik.md](modules/suslik.md) uses "front door" for an outside auth gateway. The front desk is unrelated.

## 3. What exists today

| Today | Where | Used here |
|---|---|---|
| One owner account (`users.role='owner'`, id 1) and test accounts; no guest principal | `suslik/src/auth.js`, `suslik/src/server.js` | askers are a new principal, outside the gateway's `users` and `devices` |
| Pairing by one-time code and QR; `/pair` is a landing page that hands over to `suslik://pair` | `suslik/src/pairing.js`, `suslik/src/pair-page.js` | the invite and peer-pairing link patterns |
| Step-up signed requests: a P-256 key the OS releases after a biometric or passcode; nonces in memory, valid 5 minutes. **In the hardened stack the gateway itself holds the device list and the TOTP secret** (`LocalPanel`) | `suslik/src/secrets.js`, `suslik/src/connect.js`, `suslik/src/main.js`, [API.md "Step-up"](../suslik/docs/API.md#step-up-one-device-key-a-fresh-confirmation-for-every-change) | the same OS facility for a **separate approver key**. The gateway's list cannot authorise anything that leaves |
| Cards: an answer flows back into the chat's OpenClaw session as a prompt | `suslik/src/cards.js` (`answerPrompt`), `suslik/openclaw-plugin/suslik-cards/index.js` | **not** used for asks (section 8.1) |
| Payments: the owner approves with a `confirm` card; selfadmin reads the gateway's SQLite read-only to check the tap | `selfadmin/payments.py` | precedent for "the executor checks the approval itself" |
| The inbox: items from the bot listener and from the gateway's internal `notify` path, under one limit (6 a minute, 40 an hour); targets checked by `TARGET` | `suslik/src/inbox.js`, `suslik/src/main.js` | an `asks` item through the internal path, with its own limit, a dedupe key per digest and a new `suslik://asks` target |
| Content-free push (FCM, APNs). APNs alerts only for `message` and `test`; other kinds are silent | `suslik/src/push.js` | a new kind `asks`, with an alert branch, that opens Asks directly |
| The Telegram mirror copies every owner chat, with one global switch | `suslik/src/telegram-mirror.js` | asks never reach it, since they are not chats |
| The memory gate: a model judges whether a save is sensitive, and fails closed | `suslik/src/memory-gate.js` | the labeller's pattern |
| `before_tool_call` hooks block tools per session; MCP tools arrive prefixed with their server's name (`graph-tools__ask`). Whether OpenClaw lets a hook rewrite parameters is not shown in this repository | `suslik/openclaw-plugin/suslik-cards/index.js`, `openclaw/openclaw.template.json` | phase-5 task profiles (section 12b) |
| Memgraph Community: no roles, no label-based access, one database, **one Bolt user for every graph service** (`x-graph-env`). Any holder can read, change or delete the graph | [MEMGRAPH.md](MEMGRAPH.md), `graphiti/memgraph/graphiti_memgraph/driver.py`, `stack/compose.yml` | the front desk never gets the Bolt user; run-on-demand jobs do, and section 12a says what that means |
| graphiti-core saves episodes with a literal property map, so extra `Episodic` properties are lost; edges keep our own (`past_by`, `date_ok`) | graphiti-core's episode save query; `graph-tools/past_plans.py` | labels live in a side store, keyed by content |
| Raw-text units are numbered rows, rebuilt when a file changes, in a volume only graph-tools mounts | `graph-tools/rawindex.py`, `stack/compose.yml` | labels keyed by path, unit and hash |
| graph-tools is on `graph` and `suslik` only; `ask`, `about`, `recall`, `vault_search` read and call only the embedder; its HTTP routes have no auth of their own, and the gateway gates them owner-only | `graph-tools/server.py`, `graph-tools/lexicon.py`, `suslik/src/graphs.js` | the review queue and item search (section 5.6) |
| Sources and their namespace prefixes: `telegram` (`tg_`, `tgchat_`), `whatsapp` (`wa_`, `wachat_`), `gmail_`, `meetings`, `location`, `cx_…`; notes (`notes_`) come from the vault platform description; `main` is graphiti's default group | `scripts/sources.py`, `connectors/platform/vault/connector.json`, the feeders | source floors, keyed by source **and** prefix, so group chats get their own floor |
| `canonical_id` (`owner`, `person:<id>`, `name:<key>`) and `person_id`. Neither is set for a single-word given name, and feeders pass no entity types | `graph-tools/identity.py`, `graph-tools/link_people.py`, `graphiti-feeder/feeder.py` | the graph's "about someone else" signal can only add strictness (section 5.3) |
| The people registry: SQLite in WAL mode under `OPENCLAW_CONFIG_DIR`, written by the assistant's skill, merging on its own. A read-only mount of it fails | `openclaw/skills/people-registry/people_registry.py`, `graph-tools/people_link.py` | the front desk keeps its own bindings, and reads a snapshot for merge events |
| Calendar: an hourly export of every non-generated calendar of every account. `data/calendar-upcoming.jsonl` (7 days, fixed path) carries `self_response`; calendars are named by display name; no event type, creator or transparency is exported | `scripts/calendar-export.py` | new fields and an output flag (section 7.4) |
| The assistant mounts the vault read-write (only `Telegram/` read-only), and `google-actions` creates calendar events for it | `stack/compose.yml`, `openclaw/skills/google-actions/sidecar.py` | no folder proves who wrote a note; assistant-made events are tagged and held back (section 7.4) |
| `cx-egress` grants hosts per run, with a per-run token, through its control socket | `stack/cxegress/proxy.py` | fed-egress needs a new static mode |
| The hardened layout, also called the "standard layout": split internal networks, per-service secrets, `cap_drop`, `no-new-privileges`; one subnet per network in `STACK_NET`, with `.224/27` free | [PACKAGING.md §7](PACKAGING.md#7-the-stack-one-compose-project-hardened-by-default), `scripts/stack-init.py`, `tests/test_stack.py` | four new /29 networks (section 13) |
| The public edge: `public_caddyfile` renders `stack/public/Caddyfile.tmpl` with an empty module set, one site, only when module `suslik` is on. `scripts/setup_boot.py` renders a setup-mode variant. `switch_now` starts only the services it adds | `scripts/stack-init.py`, `scripts/setup_boot.py`, `scripts/connector.py` | a module set, a second site and a restart (section 13) |
| `./install module add` re-runs setup on a second call and answers nothing without a terminal; interactive sign-ins use `./install module login NAME`. suslik-connect's routes include `/v1/logins/<conn>` | `scripts/installer.py`, `scripts/connector.py` | enrolment is `module login circles`, from the host or as a `circles` login from the apps |
| Backups follow each platform description's `backup` block | `connectors/platform/*/connector.json`, `scripts/backup.py`, [modules/backup.md](modules/backup.md) | descriptions for `circles` and `federation`, with explicit excludes |
| Owner modules can hide MCP tools (`hideTools`) | [modules/owner-modules.md](modules/owner-modules.md) | precedent for per-task tool limits |

**"suslik-std".** The brief asks for the hardened "suslik-std" layout. The name is nowhere in the repository. This spec
takes it to be the hardened layout (`STACK_LAYOUT=hardened`), which the repository calls the "standard layout" and
which is the only one `./install` makes. D15 asks the owner to confirm.

**Trust boundary.** Root on the host has everything, and so do the three holders of `docker-proxy`:

- the scheduler;
- `suslik-connect`;
- `selfadmin`, gated by the owner's TOTP on the host.

They mount the checkout or `DATA_DIR` read-write and can start containers ([SECURITY.md "The
scheduler"](SECURITY.md#the-scheduler): "a job can still do anything to this installation"). This design treats all
of them as root.

It defends against outsiders, the models, the assistant and anything injected into it, the gateway, and the new
containers, each as far as section 12a says. It does not defend against root or the holders of `docker-proxy`. The
assistant does not mount `DATA_DIR`.

## 4. Architecture

```mermaid
flowchart LR
  web["asker's browser"] -->|HTTPS, asker host| pe["public-edge<br/>(serves the asker page)"]
  peer["friend's Suslik"] -->|HTTPS /federation/v1| pe
  pe -->|/v1 API| gate["desk-gate<br/>(sessions, release check)"]
  pe --> fed["federation<br/>(MLS, Rust)"]
  fed --- sig["fed-signer<br/>(root key, no network)"]
  fed --> fegr["fed-egress"]
  gate <--> core["desk-core<br/>(policy, cards, ledger)"]
  fed <--> core
  core <--> llm["desk-llm<br/>(parser; no data, no key)"]
  llm --> lp["desk-llm-proxy<br/>(adds the key, filters requests)"]
  lp --> mp["model provider"]
  core --- rs[("release store<br/>read-only")]
  ex["desk-export<br/>(run on demand)"] -->|writes| rs
  ex --> mg[("Memgraph")]
  lab["contour-label<br/>(run on demand)"] --> mg
  sg["suslik-gateway"] <-->|signed cards and decisions| core
  apps["owner's apps"] --> sg
```

| Component | Code (new) | Runs as | Networks | Holds and mounts |
|---|---|---|---|---|
| **contour-label** | a feeder-style job beside `graphiti-feeder/` | run-on-demand, profile `feeder` | `graph`, `egress` | Bolt and the extraction key, like the feeders. Reads the vault, `calendar/`, `log/changes/` and `anchor/`. Publishes `labels/` |
| **draft-check** | `frontdesk/`, check entry point | run-on-demand, profile `jobs`; no model, no egress | `graph` | Bolt. Reads `labels/`, the vault, `calendar/`, `check-in/`, `anchor/` and `log/approvers/`. Writes `check-out/` (sealed results) |
| **desk-export** | `frontdesk/`, export entry point | run-on-demand, profile `jobs` | `graph` | Bolt. Reads the vault, `calendar/`, `registry/`, `labels/`, `log/` and `anchor/`. Writes `release/`. Its component key is in `desk-export/` |
| **desk-gate** | `frontdesk/`, gate entry point | service, module `circles` | `desk-public`, `desk-core` | `queue/` (asks until delivered, passkey public keys, sessions, its per-person released-days ledger). Reads `anchor/`, `log/approvers/`, `log/askers/` and the language pack's templates. **No release store, no `circles.db`, no `changes` log** |
| **desk-core** | `frontdesk/`, core entry point | service, module `circles` | `desk`, `desk-core`, `desk-llm` | `core/` (`circles.db`), writes all of `log/` and `check-in/`. Reads `release/`, `check-out/` and `anchor/` |
| **desk-llm** | `frontdesk/`, parser entry point | service, module `circles`; one fresh worker process per request | `desk-llm` only | nothing: no mounts, no database, **no key** |
| **desk-llm-proxy** | `frontdesk/`, a small proxy entry point | service, module `circles` | `desk-llm`, `egress` | the model API key. Forwards only to the provider's messages endpoint. It rebuilds each request from an allowed schema (model pinned; system, messages and limits only; no tools, no server-side tools, no files, no beta headers) and strips any credential the caller sent |
| **federation** | `federation/` (Rust, openmls) | service, module `federation` (phase 4) | `desk-public`, `desk` | MLS state. Reads `anchor/`, `log/approvers/` and `log/askers/`. Outbound only through fed-egress |
| **fed-signer** | `federation/`, signer entry point | service, module `federation` | **none** (`network_mode: none`); a Unix socket on a volume shared with federation only | the root key, under a UID of its own. Reads `anchor/` and `log/approvers/`, and keeps its own mark |
| **fed-egress** | a new static mode of `stack/cxegress/proxy.py` | service, module `federation` | `desk-public`, `egress` | a bearer only federation holds. Allows public hosts on 443; refuses private, loopback, link-local and the stack's own addresses |
| **keyring** (phase 5) | `keyring/` | service | its own network (O1) | per-contour key-encryption keys (section 11) |

**Directories.** Under `DATA_DIR/circles/`, every directory has **one writer**. Directories are mounted, never single
files. Every SQLite file a reader opens is written as a new file and renamed into place; readers check the path's
inode and reopen when it changes.

| Directory | Writer | Backed up |
|---|---|---|
| `anchor/` | `./install module login circles` on the host, or the `circles` login route of suslik-connect (once, section 8.2) | yes |
| `log/approvers/`, `log/askers/`, `log/changes/` | desk-core | yes |
| `core/` | desk-core | yes |
| `check-in/` | desk-core (deleted after the check) | no |
| `check-out/` | draft-check | no |
| `release/` | desk-export | no (rebuilt) |
| `labels/` | contour-label (a snapshot published after each run) | yes |
| `calendar/` | the `calendar-horizon` job | no |
| `registry/` | the `link-people` job (a snapshot of merges and splits) | no |
| `queue/` | desk-gate | no |
| `desk-export/`, `desk-gate-key/`, `federation/keys/`, `fed-signer/` | each component, for its own component key | yes |
| `marks/<reader>/` | each reader of the logs, for its high-water mark | **no** |

**The gateway** gains owner routes that proxy to desk-core, the way `suslik/src/meetings-proxy.js` proxies the meetings
server: owner only, behind `requireDevice`. The assistant holds the bot-listener secret, not a device token, so it
cannot use them; a test pins this. The gateway holds no release store, sees no MLS state, and cannot approve, enrol,
or forge a card.

## 5. Contours (personal to each owner)

### 5.1 Data model

Definitions live in `circles.db`. Every change is a record in the `changes` log (section 8.2).

```
contour(
  id TEXT PRIMARY KEY,            -- "ct_" + 8 random base32 chars; never shown, never derived from a name
  name TEXT, description TEXT,    -- the owner's words, in his languages
  rank INTEGER,                   -- strictness order, for storage placement in phase 5; hidden in the apps until then
  never_out INTEGER,              -- 1 = no content is ever released; its events count only as busy
  quotable_ok INTEGER,            -- 1 = facts of this contour may be marked quotable
  separate_storage INTEGER,       -- phase 5
  version INTEGER,                -- goes up when the description changes, not the name
  created_at, updated_at, deleted_at)
```

Two pseudo-contours are known to code by role, not by name. **No content of an item in either is ever released, under
any policy.**

- **unsorted**: there is no label row, the label set is empty, the label is below the threshold, it comes from an older
  definition version, or its content hash no longer matches. An item that carried a contour since deleted is unsorted
  too.
- **mentions-others**: the item is about, or names, someone other than the owner. While D1 is "no", no override can
  clear it.

There is no "not sensitive" state. The owner gives such items one of his own contours (for example one he calls
"anyone may know"), and a policy allows it like any other.

Contour names and descriptions are themselves sensitive. The starter-set prompt asks for generic descriptions. Section
12a lists where the names and descriptions are visible.

### 5.2 Where labels live

contour-label keeps its working database privately and publishes a snapshot, `labels/labels.db`, after each run.
Labels are keyed by what the item says, not by storage row:

```
label(kind TEXT,                  -- edge | episode | unit | event
      key TEXT,                   -- edge or episode uuid; "path#unit" for a raw-text unit; calendar event id
      sha256 TEXT,                -- of the text the label was made from
      contours TEXT,              -- JSON list of contour ids
      by TEXT,                    -- floor | model | owner
      conf REAL, contour_v INTEGER, mentions_others INTEGER, states_detail INTEGER, source TEXT, labelled_at)
```

- **Effective contours.** An edge's effective contours are its own labels, plus the labels of every episode in its
  `episodes` list, plus the floor of each episode's source. The strictest wins: an item is releasable only if every
  effective contour is allowed.
- **`states_detail`** is the model's flag for "states an exact time, place or routine". The owner sees it when he
  decides whether a fact is quotable.
- **Owner overrides** come from the `changes` log and replace model labels for that item and hash. They cannot go below
  a floor unless the owner changes the floor, and they cannot clear `mentions_others` (D1).
- **`never_out` is sticky.** Lowering a label away from a `never_out` contour always needs the owner's review.
- **A Memgraph mirror** of edge labels (a `contours` property, like `past_by`) is optional. It serves phase 5 and is
  never authoritative. A round-trip test checks that a feeder pass keeps it.

### 5.3 Labelling at ingest

contour-label runs after the feeders, on items with no label, a changed hash or an old `contour_v`, and on items queued
by an edit (section 5.5).

- **One source per batch.** A batch holds one episode or one namespace-day, never a mix. **Calendar events are labelled
  one per batch.** A planted text or invite cannot steer the labels of other items.
- **Labels only add strictness.** Model labels are joined to the floor and never replace it. Sources whose text others
  write (chats, group chats, mail, meetings) always keep their floor.
- **What the model sees and returns.** It gets the owner's contour names and descriptions, then the items. For each
  item it returns:
  - contour ids, each with a confidence;
  - `mentions_others`;
  - `states_detail`;
  - for calendar events, `is_trip` and an ISO 3166 country code.

  Output is schema-checked; unknown ids are dropped.
- **`mentions_others`** is the model's flag **or** the graph's. The graph's signal is: the edge has no end with
  `canonical_id='owner'`, or its other end has a `person_id`, a `person:` or `name:` canonical id, or a name whose
  folded form matches one of the registry's names. That last check is the registry name folding
  `graph-tools/identity.py` uses. The graph can add the flag; it can never clear it.
- **Raw-text units** are labelled from the vault, which contour-label mounts read-only, cut the same way
  `graph-tools/rawindex.py` cuts them.
- **Order and cost.** Future calendar events go first, then the newest items, all under the memory-import cap
  (`scripts/memory_import.py`) and cached by content hash. The job never edits or deletes a fact.
- **The threshold** is 0.7 by default, per contour. Below it, an item is unsorted and goes to the review queue.

### 5.4 Source floors

The owner maps a source to floor contours with a signed change. A floor is keyed by source **and** namespace prefix,
as `scripts/sources.py` and the platform descriptions list them. So `telegram` group chats (`tgchat_`) can have a
stricter floor than one-to-one chats (`tg_`). A floor is always part of an item's effective contours.

Suslik suggests floors from each source's description (`scripts/connectors_registry.py`,
`connectors/catalog/*/connector.json`) through the model, and the owner confirms each one.

### 5.5 The starter set and editing

**The starter set.** When the module is switched on, contour-label samples the owner's items: random, across every
source, a few hundred at most, under the cap. The model proposes six to ten contours, each with a name and a generic
description in his language. The owner accepts, renames, merges, deletes or adds before anything is labelled.

No list of contours exists in code or settings. The brief's kinds of thing (health, money, state and legal, intimate,
work, logistics, tastes, home) are what the model is likely to propose, not something that ships.

Before the owner switches the module on, the app shows an estimate of the backfill's cost and duration.

**Edits.** Each edit is a signed change. Before confirming, the app shows "N items will be checked again; answers
drawing on them pause until then, about {duration}, about {cost}".

| Edit | What happens |
|---|---|
| rename | the name only; nothing is labelled again |
| change the description | `version` goes up; the contour's items are queued, and unsorted until they are labelled again |
| merge A into B | A's items get B. The merged contour takes the strictest flags: `never_out` if either had it, `quotable_ok` only if both had it, the higher rank. A policy allows B only if it allowed **both**. Widenings, quotable confirmations and phase-3 switches that name A or B are voided, and the owner sees what narrowed |
| split A into A1, A2 | A's items are queued, and unsorted until they are labelled into A1 or A2. Policies, widenings, quotable confirmations and switches that name A are voided |
| delete A | **every** item that carried A is queued and unsorted, even if it has other labels, so a delete never weakens an item. Policies drop A |
| change flags | takes effect at the next export |

### 5.6 The review page and quotable facts

Memory ▸ Contours in the apps (section 15).

**What it shows.** Per contour: the name, the item count, the share labelled by floor, by model and by the owner, and
a **queue**. The queue holds low-confidence items, plus a random sample of confident ones for measurement (section
17). Each offers "Right", "Move to…" and "Also…".

**Quotable facts.** For a `quotable_ok` contour, the owner can mark graph facts (edges, not passages or episodes) "May
be quoted". He can do it in the queue, or in "Find items to quote", a search over that contour's facts (graph-tools,
owner only). The mark shows the `states_detail` flag and the circles, or single people, who would receive the fact;
the owner confirms those.

- **A widening that adds receivers** lists the affected quotable facts again. Until the owner confirms them, they are
  not released to the new receivers.
- **A changed text** (by merge or consolidation) makes the mark lapse. Lapses are listed in the digest, not pushed.
- **From a no-draft card.** A card for a no-draft free-text ask may show "Facts that could answer this", from a
  graph-tools search over the asker's topic spans. It shows only facts of contours this person's policy already
  allows. The offer sits outside the card's Send flow. Marking one triggers an export, then a redraft of that card.

**Signing.** One signature covers a whole review session, and only items the app itself rendered. The app hashes the
canonical text it showed, and signs those hashes. desk-export refuses a mark whose hash does not match the fact.

**The data path.** Review items are unreleased text, so desk-core never sees them. The gateway reads the queue and the
search from graph-tools, owner-only, as it does for the graph views in `suslik/src/graphs.js`. graph-tools reads
`labels/` and `log/changes/` (for contour and circle names), both read-only. Overrides and marks travel the other
way, as signed changes through desk-core into the log.

## 6. Trust circles and policies

### 6.1 Data model (in `circles.db`; each change also a signed record)

```
person(id TEXT PK, display TEXT, registry_id TEXT)                 -- bound by an owner-signed record in log/askers
trust_circle(id TEXT PK, name TEXT, urgent INTEGER)                -- the owner's names; none built in
circle_member(circle_id, person_id)                                -- v1: each person in at most one circle; log/askers
policy(circle_id, contour_id, allowed)                             -- a missing row means not allowed
policy_intent(circle_id, intent, allowed, precision)
person_widening(person_id, intent | contour_id, precision, made_from_ask)   -- "Remember" (section 8.4)
auto_switch(circle_id, intent, on)                                 -- phase 3; all off in v1; log/approvers
asker(id, person_id, channel: link | peer, credential_ids, confirmed, revoked_at)   -- log/askers
person_summary(person_id, released_days, released_trips, until)    -- released dates and trips, no texts; kept after revoke
```

- **Bindings are the front desk's own.** The `askers` log holds signed records mapping asker → person, person →
  circle, credential → asker, and the display name. desk-gate and federation read it, so they know who an answer is
  for. The app verifies it, so names on a card come from a record the owner signed, not from desk-core.
- **The people registry is display only.** The `link-people` job, which already runs with the registry mounted, writes
  a snapshot of `merged_into` and split events to `registry/`. desk-export reads it, and reports a merge or split
  touching a bound registry id. desk-core then suspends that person's askers until the owner re-signs the binding. If
  the snapshot cannot be read, the export stops rather than guessing.
- **One circle per person in v1.** A person's policy is their circle's, plus widenings the owner signed. Several
  circles per person would mean either the intersection, which quietly cuts what a friend gets, or the union, which
  leaks.
- **Moving a person to another circle** voids their widenings (the app lists them first), redrafts their open asks, and
  keeps their ledger.
- **Deleting a circle** moves its members to no circle and redrafts their open asks.
- **A person in no circle** gets nothing released. The invite sheet asks for a circle, and "none" is an explicit
  choice.

### 6.2 Suggestions

Suslik suggests circles and members, and never applies them. graph-tools computes the suggestions, owner-only through
the gateway, from:

- the people registry;
- how often and how recently the owner talks to each person;
- the detected social circles.

The owner's own circle names are the only categories; before he has any, the model proposes names. desk-core never
sees the suggestions. Policy presets are generated from the owner's own contours and the intent ids, and none ships.

### 6.3 Intents and precision (the closed schema)

The parser can output only this; a strict JSON schema in code refuses unknown fields and closes every enum:

```
{ "asks": [                                        // 1–3 parts of one question
    { "intent": "availability" | "whereabouts" | "plans" | "recommendation" | "preference" | "status"
                | "meeting_request" | "other",
      "range":  { "from": "YYYY-MM-DD", "to": "YYYY-MM-DD" } | null,
      "topic":  [ [start, end], … ] | null } ],    // offsets into the asker's own text, ≤ 3 spans of ≤ 80 chars
  "about": "owner" | "someone_else" | "unclear",
  "lang":  "<a tag the language pack has>" }       // anything else becomes the owner's language
```

- **Ranges** are clamped in code to the period from today to 366 days ahead.
  - **Today** gets a template draft that is **never ready**, with a warning band, because today's answers are the most
    revealing.
  - **Past days** are never answered.
- **The parser writes no free text.** `topic` holds offsets into the asker's text, so it can neither invent content
  nor smuggle any. A fully steered parser can only choose among intents this person is allowed anyway.

| Intent | Reads | Precision, coarsest first | Written by |
|---|---|---|---|
| availability | the day table | `none`, `free_busy_day`, `free_busy_travel_day`, `half_day` | a template |
| whereabouts | the trip table | `none`, `country`, `city` | a template |
| plans | both, joined per stretch ("away in {country}, {from}–{to}; free after {date}") | the lower of the two | a template |
| recommendation, preference, status | quotable facts confirmed for this person, ranked by BM25 against the topic spans (status: newest first) | `none`, `quotable` | the **verbatim-quote** template: "<owner> wrote: «{fact}»", up to three facts |
| meeting_request | availability | as availability | a template, plus a pending proposal (section 7.7) |
| other, or `about` ≠ owner | nothing | — | no draft: the owner writes the answer himself |

**Composition.** The server joins the parts' drafts into **one** outgoing body. If any part has no draft, the card is
not ready, and Send means "edit first".

**Templates** are language-pack text, shipped with the front-desk image. The owner can add his own wording per language
in Settings ▸ Circles ▸ Wording; it is a signed change, so the sending process knows it.

- **Enforcing precision.** It is enforced in code three times: when the release store is written (the finest any
  circle allows), when the slice is signed (this person's level), and by the sending process, which re-renders the
  template from the signed slice (section 7.1, step 9).
- **What templates never release:** titles, attendees, exact places, or anything finer than half a day.
- **Quotes** are bounded by what the owner read when he marked a fact quotable.

**No writer model in v1.** A model that writes free sentences from released facts is deferred (D8). Verbatim quotes
cover the same questions and need no model.

## 7. The front desk

### 7.1 The flow in v1 (every answer approved)

```mermaid
sequenceDiagram
  participant A as asker (static page from public-edge)
  participant G as desk-gate (or federation)
  participant C as desk-core
  participant L as desk-llm
  participant O as owner's app
  A->>G: {text, owner_only, lang} + passkey assertion over them
  G-->>A: "I'll check with <owner>" after a fixed delay
  G->>C: the ask, its gate-assigned id, the assertion
  C->>C: verify the assertion, budgets, policy
  C->>L: question text only (parser)
  L-->>C: intents (schema-checked)
  C->>C: release-store lookups, template, ledger
  C->>O: card signed by desk-core
  O->>C: decision signed by an approver key
  C->>G: answer + decision envelope + the signed slice rows it used
  G->>G: verify signature, recipient, re-render the template, own ledger
  G-->>A: at the next delivery slot: exactly the signed body
```

1. **Authenticate.**
   - **Link askers.** The asker page is a static, hash-pinned file served by public-edge, not by desk-gate, so no new
     container controls what the page signs. Every ask carries a user-verified WebAuthn assertion. Its challenge is
     `H(gate_nonce ‖ ts ‖ sha256(canonical {text, owner_only, lang}))`.
   - **Checks.** desk-gate checks the assertion against the passkey public key it holds. desk-core checks it again,
     against the credential in the `askers` log, with its own replay set and a 5-minute window on `ts`. Neither a
     compromised gate nor a compromised core can ask as Dana, or strip `owner_only`.
   - **Peers** arrive as MLS messages from a group (section 10).
   - **Anyone else** gets the same 404 as any unknown path.
2. **Holding reply.** The receiving process (desk-gate, or federation) answers every authenticated ask after a fixed
   delay (2 s plus up to 1 s of jitter) with "I'll check with <owner's display name>", in the asker's language. It
   assigns the ask id and records which asker sent it before queuing the ask for desk-core. Neither timing nor words
   depend on the budget, holds, policy or the question.
3. **Budgets and audit** are counted per person, across all of their askers (section 7.6).
4. **Parse.** Only the question text goes to the parser. Output that fails the check makes the ask `other`. With "Only
   <owner> reads this", no model sees the question at all.
5. **Policy** (desk-core, code). The person's circle, policy and widenings give each part `draft` or `no_draft`. Every
   part is `no_draft` when the person is over budget, under a probe hold, or on an unconfirmed device.
6. **Retrieve and fill.** Only the lookups the intent allows, only in the release store, coarsened to this person's
   precision, filled into the template.
7. **Card.** desk-core signs the card (section 8.2). In v1 nothing else happens until the owner decides.
8. **Re-check.** At send time desk-core checks the cited rows, recipients and the person's state again. If anything
   changed, the card returns with "This ask changed".
9. **Release, checked by the sender.** The answer goes to desk-gate or federation with:
   - its decision envelope;
   - for template bodies, the slice rows it used, each signed by desk-export's component key.

   Before sending, at the next slot, the sender checks:
   - the approver signature, against the chain from `anchor/`;
   - the recipient: `to` names the asker and person, and must match the asker that sent this ask id, and the
     `askers` log;
   - for a template body, that the body and the owner-language preview are **byte for byte** what the template renders
     from those signed rows, for this person and this ask's range;
   - for an owner-written body (`kind: owner`), only the canonical form (section 8.2). That body is the owner's own
     text, signed on its own;
   - its own per-person ledger of released days, against the budget (section 7.6).

   desk-core cannot pass release-store data off as a template answer, because the sender re-renders it. It cannot
   overshoot a person's budget either.
10. **Close.** desk-gate and federation close every ask on their own clock, at `ask_ttl` (default 7 days) plus a random
    offset within a slot, unless they delivered a verified answer first. Deny, Later and holds all look the same:
    `closed`, with nothing sent. A refusal the owner chooses to send is an answer like any other, and the card says
    the asker will see it.

### 7.2 Why "no" and "asking the owner" look the same

Every ask gets the same holding reply, from a process that knows no policy, after a delay that depends on nothing.
After that, only two things can happen: a signed answer, or a close at `ask_ttl` on the receiving process's clock.
Phase 3 keeps this. W4 lists what timing still reveals.

### 7.3 Delivery slots

A signed answer does not leave the moment the owner taps Send, because that would show when he is awake. It goes at
the next slot: every 30 minutes, at a random offset inside the slot, and never sooner than 10 minutes after the ask.

- **"Release only at digest times"** hides more, but answers come slower.
- **"Send now"** works per batch. It shows the time, and the card says so.

### 7.4 The release store and desk-export

desk-core never reads the graph, the vault or the calendar. desk-export, a run-on-demand job, writes the release
store:

- every 15 minutes;
- within a minute of a signed change. A 1-minute scheduler job (`desk-dirty`) compares each log's head with
  desk-export's mark.

desk-export publishes the store as a new SQLite file, renamed into place. desk-core reopens it when the inode changes.
Past 2 hours old, every ask gets no draft.

**desk-export does not trust desk-core.**

1. **Replay.** It verifies the three chains back to `anchor/`, checks every record's signature against approver keys
   that chain to the genesis, and refuses any log behind its mark. From the logs it computes:
   - the policies and widenings;
   - the quotable marks and their receivers;
   - the owner's own calendars;
   - the confirmed and manually added trips;
   - the owner's working hours.

   It enforces unsorted, `mentions_others`, `never_out` and the precision caps itself.
2. **The calendar list and events.**
   - The `calendar-horizon` job writes to `calendar/` the **full list** of calendars: id, account, display name,
     access role, unfiltered. It writes events only for the calendars the owner marked as his own.
   - A calendar that is not yet classified has its events counted as plain `busy`. Availability drafts are then not
     ready, and the digest asks "Is this your calendar?". Until the owner has classified his calendars once, no
     availability draft is made.
   - Calendars marked "not mine" are ignored: they are someone else's schedule.
   - On his own calendars, an event counts if he organises it, accepted it, or has not answered it. A declined event,
     or one marked transparent ("show as free"), is ignored.
3. **Coarsen**, in code, to the finest precision anyone has:
   - **Availability.** A day table, `day(date, half ∈ am|pm|all, state ∈ free|busy|travel)`, from today on.
     - **Busy** means events cover at least half of the owner's working hours in that half-day (a setting, default
       09:00–19:00). An all-day event makes the whole day busy.
     - Titles, attendees, places and descriptions are dropped before any row is written.
     - **Every counted event is busy, whatever its contour**, including `never_out` and unsorted events (D16): busy
       carries no content, and leaving events out would make a visible hole.
     - **Held back:** events the assistant created through `google-actions` are tagged with a private extended
       property (new in the sidecar). They are counted only once the owner has seen them listed in a digest.
   - **Trips.** A trip exists only once the owner confirms it ("Is this a trip? {country}, {from}–{to}", in the digest)
     or adds it by hand (Settings ▸ Circles ▸ Trips, a signed record). Until then its days are plain `busy`.
     - **Candidates** are events on his own calendars that the labeller marked as trips, including events made from
       booking mail. His confirmation is the gate. Assistant-made events are never candidates.
     - A confirmed trip gives `travel` days, and a `trip(date_from, date_to, country, city)` row. The city appears
       only if he confirmed it too.
     - A trip overlapping any `never_out`, unsorted or still-labelling event becomes plain `busy` on every day, with no
       trip row.
     - A trip already under way, or starting within `trip_lead_days` (default 3), is plain `busy`, so that "travelling
       from tomorrow" does not announce an empty home.
     - Live location is never used.
   - **Quotable facts.** For each mark: the fact's text, contours and date, its source kind, and the people it may go
     to. The mark binds the content hash. A fact extracted from someone else's message, or from a note the assistant
     may have written, can carry text an attacker chose; only the owner's reading makes it quotable.
4. **Sign the slices.** For every person, desk-export signs that person's rows, one signature per day and per trip or
   quote, at that person's precision, with its component key. desk-core attaches these to answers. The sender verifies
   them and re-renders (section 7.1, step 9).
5. **New calendar fields.** `scripts/calendar-export.py` gains, for the long horizon only:
   - an output-path flag;
   - the unfiltered calendar list;
   - per event: `calendar_id`, `organizer_self`, `event_type`, `transparency`, `self_response` and the assistant tag;
   - events only for the owner's calendars.

**What this bounds.**

- **Models on the front-desk path.** The only one is the parser, and it sees only the question text. No model ever
  sees owner data on this path.
- **A compromised desk-core** (code execution, not a model) reads the release store. That is future and today's day
  states, confirmed trips and quotable facts, about the owner only, at the finest precision anyone gets. It also reads
  `circles.db`: open asks, the structured ledger, policies, bindings, and contour, circle and calendar names. It does
  not read past texts, which are sealed (section 7.6).

  It **cannot send** anything beyond what a template renders from a person's signed slice, or a body the owner wrote
  and signed. It can still leak a few bits per ask through the timing of its verdicts, and through push requests
  (section 12a).
- **desk-gate,** the internet-facing process, holds no store of owner data: only asks and answers in transit, and its
  ledger of released dates.

### 7.5 (Deferred) A writer model

A model that writes sentences from quotable facts is not in v1 (D8). If it comes later, it gets only facts confirmed
for that person, writes in the facts' own language, and must cite a fact for every sentence. Every word and digit
must appear in its facts, and its bodies are `kind: writer`: never ready, never batched, never automatic.

### 7.6 Budgets, the ledger, probes, the audit log

**Budgets** are defaults the owner can change, per person and per circle:

- **asks:** 10 a day and 40 a month; 5 and 10 in a person's first week;
- **released days:** 120 per ask and 180 a month, counted over every released day-row and trip-row whatever the
  intent. An optional global monthly cap counts across all people;
- **quotes:** 5 a week;
- **repeats:** the same range at most once a week.

desk-core enforces all of these. desk-gate and federation enforce the released-days budget again, from their own
per-person ledgers. Over budget, an ask is held with no draft. The asker sees no difference.

**The release ledger** has one row per reader; a group answer writes a row for each member.

```
released(ask_id, person_id, intent, contour_ids, row_ids, sent_values_json, sent_at)
```

Before a card is shown, code works out what each reader would know after this answer, together with what they and
everyone were told before. Two kinds of line come out of it.

**Informational lines** do not block "ready":

- the union of day ranges and trips ("Dana would know you are away {from}–{to}");
- a weekly pattern built from events of allowed contours;
- days that changed since this reader was last told.

**Blocking flags** stop "ready":

- a weekly pattern, or a run of three or more all-day busy days, that comes from `never_out`, unsorted or withheld
  trip events. desk-export marks such rows with a withheld-origin bit;
- the cross-reader union passing the global cap.

**Retention.**

- Ledger rows last `audit_days` (D10).
- Revoking a person closes their asks and keeps `person_summary`: released dates and trips, no texts, kept until
  `audit_days`. A re-invited person is matched back to it.
- desk-gate's ledger holds only dates and counts, for `audit_days`.

**Owner-written bodies** are checked by code, not a model. When the owner signs an edited body, desk-core passes the
signed text to draft-check through `check-in/`. draft-check:

- **accepts only** texts with an approver signature over their hash, so desk-core cannot use it to look things up;
- **compares** their normalised words (NFKC, case-folded, transliterated with the library the repository already
  uses) against labelled facts, vault notes and calendar entries;
- **writes a result sealed to the approver devices**, which desk-core only relays. It never returns overlapping text.

| Result | The app shows | Send |
|---|---|---|
| overlaps | "touches: {contour names}" | proceeds |
| overlaps a `never_out` or unsorted item | the contours | **held**, until the owner confirms in a second signed step |
| nothing overlaps | "could not check", as a warning (paraphrase and translation escape the check) | proceeds |

**Probe alerts** go to the inbox as a security item and hold the person's asks. They fire on counts code measures:

- a sudden rise in rate;
- sweeps across ranges;
- many failed MLS messages;
- many `other` or `someone_else` results from the parser. These are weak signals, because an asker can steer them.

A first ask soon after an invite is normal and fires nothing. The asker sees no difference.

**The audit log** is append-only, in `circles.db`:

```
audit(seq INTEGER PK, at, prev_hash, hash, kind, person_id, ask_id, sealed)
-- kinds: ask.received, ask.parsed, policy.decided, release.selected, draft.made, card.signed, owner.decided,
--        message.sent, change.applied, binding.changed, peer.paired, peer.verified, peer.removed, probe.alert, export.ran
```

- **Sealing.** `sealed` holds the texts (questions, drafts, sent bodies, peer answers), encrypted with HPKE to the
  owner's **audit key**. That is a software X25519 key, made in the first approver device's app.
  - **On each device** it is wrapped by a hardware key: a Secure Enclave key-agreement key on Apple devices, a
    Keystore key on Android.
  - **A new device gets it** through its `approver.add` record. That record carries the new device's key-agreement
    public key, and the adding device sends the audit key wrapped to it.
  - **A backup copy** is wrapped to the recovery key (section 8.2).
  - **The public half** is in the `approvers` chain, so a substituted key is detected.

  desk-core can write history but cannot read it back. The apps decrypt it.
- **The chain** hashes the sealed bytes. Rows older than `audit_days` are deleted, and both databases use
  `secure_delete` and `VACUUM` afterwards.
- **Anchoring.** Once a day desk-core signs the head. The gateway and every approver device keep a copy.
- **Clear text.** Open asks keep their question and draft in clear only until decided or closed. Because `circles.db`
  is backed up, erasure is complete at the later of `audit_days` and the backup's retention; the module page says so.
- **Caches.** In the apps, cached cards and decrypted history expire at `ask_ttl`, and are excluded from the phone's
  and the Mac's own backups.

### 7.7 Requests that act

"Can we meet Friday?" is a `meeting_request`. The answer carries availability as the policy allows. The request makes
only a **pending proposal** on the owner's card: "Accept", "Suggest another time", "Decline".

- **Accept** sends the reply. The app then offers "Add to calendar", using the device's own calendar and a title the
  server wrote. Nothing is booked from the server.
- **Unsolicited proposals** come only from people whose circle allows `meeting_request`. They count against the budget,
  and never put the peer's text in the calendar.
- **No field of any message** runs a tool, changes a setting or reaches the main agent.

## 8. Approval

### 8.1 Asks get their own surface

Asks are not chat cards. A card's answer becomes a `[Suslik card answer]` prompt in the chat's OpenClaw session, which
would put an outsider's words into the owner's main agent as his own turn.

- **No OpenClaw session.** desk-core serves asks through the gateway, and they touch no OpenClaw session.
- **The inbox.** The gateway long-polls desk-core on `desk`. For each new digest or urgent ask, it creates an inbox item
  through its internal `notify` path: no question text, kind `asks`, its own limit, a dedupe key per digest, and the
  new target `suslik://asks`. `TARGET` in `suslik/src/inbox.js` and the deep links in `suslik/docs/API.md` gain that
  target.
- **Push** uses a new kind, `asks`, which gets an alert branch in `suslik/src/push.js` and opens Asks directly.
- **The owner's own chat.** If he asks his assistant there to help write an answer, that is his own act in his own
  chat, with the exposure [SECURITY.md](SECURITY.md) describes. The system never copies an outsider's words there.

| Event | Push | In quiet hours |
|---|---|---|
| a digest is ready | yes | waits |
| an ask from the circle marked `urgent` (chosen at first run; may be none) | yes | waits |
| a device to confirm | yes, at once | waits |
| an answer to the owner's own question (Asked by me) | yes, at once | waits |
| a probe alert, a new approver key, an `epoch_auth` mismatch, a restore that needs signed heads | yes | **goes through** |
| "Is this your calendar?", "Is this a trip?", lapsed marks | in the next digest | — |
| "This ask changed", "Decide again" | no; shown in Asks | — |

### 8.2 Keys, logs, signed cards and decisions

**The genesis** is `./install module login circles` on the host. `./install module add circles` only creates what is
missing, and never makes keys.

1. desk-core, on its first start, makes its card-signing key in `core/` and exports the public half.
2. The login prints a QR, and the same as a typed code, holding a one-time 128-bit enrolment secret and desk-core's
   card-key fingerprint.
3. The owner scans it with a phone, or types it on the Mac. **The app** makes:
   - the **approver key**: a P-256 key under biometric or passcode protection, separate from the step-up key;
   - the audit key;
   - a **recovery code** of 26 base32 characters (128 bits). From the code, Argon2id (m = 256 MiB, t = 3) derives an
     X25519 recovery key pair and a symmetric key;
   - a **recovery approver key**, whose private half the app encrypts, with the audit key and the pins (genesis and
     card-key fingerprints), under that symmetric key, as an authenticated blob.

   The app sends the server only public halves and that blob, with `HMAC(secret, pubkey ‖ ts)`. It pins desk-core's
   card key **from the QR**, never from a response.
4. The terminal shows the enrolled key's fingerprint, the app shows the same, and the owner confirms in the terminal.
5. The login writes into `anchor/`: the genesis approver and recovery approver fingerprints, desk-core's card-key
   fingerprint, the recovery public key, and the blob.

The owner writes the recovery code down at that point. **Losing both the code and every device means circles must be
reset from the host shell**, and the app says so plainly.

**Recovery.** On a new device the owner types the code. The app fetches the blob, which is authenticated by a key only
the code gives, so the gateway cannot forge it. The app decrypts the recovery approver key and the pins, and signs an
`approver.add` for the new device. No shell is needed.

**A server made by the setup page**, whose owner may have no shell, runs the genesis from the apps instead. This is
suslik-connect's `circles` login route (`/v1/logins/circles`), the same path other sign-ins use.

- It writes `anchor/` only if it does not exist, and has no reset and no delete. A test over suslik-connect's
  `_route` pins this.
- It is **trust on first use**. The gateway relays it, so a gateway already hijacked at that moment could put its own
  key in. The recovery code and the keys are still made in the app, so the gateway never sees the code. The app says
  so, and the module page recommends the terminal.
- Switching the module off never clears `anchor/`, so a second trust on first use cannot happen.
  `./install module login circles --reset-approvers` writes a new genesis, on the host only.

**Adding a device works both ways.**

- **A phone enrolling another device.** The new device shows a QR of its public keys; the enrolled phone scans it.
- **The Mac, or any device that cannot scan, enrolling another.** The enrolled device shows a QR and a typed code with a
  one-time secret, its fingerprint and the pins. The new device scans or types it.

Either way, the two devices compare fingerprints, and the enrolled one signs `approver.add`. The new device takes the
pins from the enrolled device, never from the server. A banner in the apps only informs; nothing is approved from a
list.

**Component keys.** desk-export, desk-gate, federation and fed-signer each make a key in their own directory, which is
backed up. Each key is enrolled by an approver-signed `component.add` record in the `approvers` chain; the app shows
"Enrol {component}" with its fingerprint. These keys sign slices, marks and co-signatures.

**The chains.** `log/approvers/`, `log/askers/` and `log/changes/` are hash chains of owner-signed records. Each record
carries the previous record's hash, a `base_version` for the object it changes, and the owner's signature over all of
it.

- `approver.add` is signed by a key already in the chain; `approver.revoke` removes one.
- `component.add` and phase-3 `auto_switch` records sit in `approvers` too, because they authorise release.

**Readers verify for themselves.** desk-export, desk-gate, federation, fed-signer and draft-check verify the chains from
the genesis, so a compromised desk-core cannot add a key.

- **Marks.** Each reader keeps a high-water mark, the last `(seq, head)` it accepted per chain, in `marks/<reader>/`.
  The mark is excluded from the backup, and the reader refuses any log behind it.
- **After a restore,** the marks are missing, and nothing is released until an approver device signs the current heads.
  The app checks them against the heads it last saw, and against the revocations it knows.
- **Signed marks.** Every reader signs the head it accepted with its component key. The app collects these and checks
  them, so a narrowing that desk-core left out shows within minutes as "your change has not reached {component}".
- **A narrowing path around desk-core.** Approver-signed narrowings can also be posted by the app **directly**, to
  `https://<asker host>/v1/narrow` for desk-gate and to `/federation/v1/narrow` for federation, bypassing both the
  gateway and desk-core. These are: revoke an asker or device, `approver.revoke`, `auto_switch` off, and "stop all
  release". The receivers keep them, wherever they fall in the chain.

**Cards are signed by desk-core.** The app verifies each card, and refuses one that fails.

- The app renders a choice's meaning itself, from structured fields:
  - the person and display name, from the signed `askers` record;
  - intent and precision words, from the app's own words for those ids;
  - contour and circle names, from verified `changes` records.
- The question and the body are shown exactly as they arrive. For template bodies, the sender re-renders them from
  signed rows before anything leaves (section 7.1, step 9).

**The canonical form of a body.** The server canonicalises; the app re-hashes and displays exactly that text; the
sender checks it again. Shared test vectors, in the repository, keep the three implementations the same.

- normalised to NFC;
- refused if it contains format, private-use or unassigned characters, tag characters, variation selectors or bidi
  controls;
- whitespace collapsed;
- refused if it contains a URL (v1);
- limited to the scripts of the owner's and the asker's languages, plus digits and punctuation, with the UTS #39
  mixed-script check per word.

**Decisions:**

```
payload = { "id": "<hex>", "op": "asks.decide", "ts": <ms>, "nonce": "<…>", "key": "<approver key id>", "ctr": <per-key counter>,
            "heads": { "approvers": "<hash>", "askers": "<hash>", "changes": "<hash>" },
            "args": { "decisions": [ {
               "ask": "ak_…", "do": "send", "kind": "template" | "owner",
               "card_sha256": "<the signed card as shown>",
               "to": { "channel": "link" | "group" | "copied", "asker": "<asker id>", "person": "<person id>",
                       "group": "<id>"?, "members": ["<root fp>", …]? },
               "body_sha256": "<canonical outgoing body>", "preview_sha256": "<owner-language preview>",
               "body": { "text": "…" }?,                              // present for kind "owner"
               "widen": { "person": "…", "intent": "…", "precision": "…" }? } ] } }
```

- **One signature** covers a batch: up to every ready template ask in a digest. Owner-written bodies are signed one at
  a time.
- **Recipients** are the asker and person ids, plus, for groups, the sorted member roots. Routine Updates do not
  invalidate a queued decision, but a member added in between does. A sender refuses a decision whose `channel` is not
  its own.
- **Validity.** A decision is valid for 24 hours, so it can be queued offline. Replays fail on four checks: nonces are
  kept for 48 hours, counters only rise, each ask is decided once, and the `heads` must be in the chains. This is a
  new contract; today's step-up is 5 minutes, with nonces in memory.
- **Deny is not signed.** It sends nothing, and only dismisses. A compromised gateway could already hide a card.
- **Changes** (policy, circle, contour, label, floor, binding, settings, approvers) use the same envelope with their own
  `op` and `base_version`, and a stale one is refused. One signature covers one Save of a policy screen.

### 8.3 What a card offers

- **Send**: the composed body, as shown. One tap, plus one biometric for the batch.
- **Edit**: the owner writes or changes the text in the outgoing language. It becomes `kind: owner`, is checked by
  draft-check, is never part of a batch, and is signed on its own.
- **Deny**: nothing sent; closed at `ask_ttl`. "Dismiss all no-draft asks" works per batch. "Send a polite no" sends a
  server-written refusal, signed; the card says the asker will see it.
- **Later**: kept; it can still be decided until `ask_ttl`.
- **Remember**: widen this person's policy (section 8.4).
- **Copy answer**: a signed decision with channel `copied`. It writes ledger rows and copies the canonical text, for the
  owner to send himself through a chat he already uses.

### 8.4 Remember (widening a person's policy)

**When it is offered.** On a card where a part was `no_draft` for a policy reason (the intent, contour or precision was
not allowed) and the owner answered anyway. The server proposes the smallest widening that would have drafted it, for
example "Dana: availability by half day (was: by day)". After three sends of the same kind to the same person, the
card suggests it on its own.

**What it is.** The app renders the diff from the structured `widen`, in its own words, and the decision signs it. It
is an ordinary policy change, listed on the person's page and removable there. It cannot cover `never_out`. Merges and
splits of the contours it names void it.

**Ready.** A card is **ready** only if all of these hold:

- every part has a template draft;
- no blocking flag fired;
- it is not this person's first answered ask;
- the person's device is confirmed;
- no part is about today.

Ready cards are re-drafted at digest time, so a change between the ask and the digest does not lose them. A card
returns as "This ask changed" only if something changes between signing and sending. The owner may also open a card
that is not ready but has an unedited template draft, and tick it into the batch.

### 8.5 Approval fatigue

In v1 every answer needs the owner, so each decision has to be cheap and rare:

| Mitigation | How |
|---|---|
| **Ready drafts** | pre-ticked, with the reason ("from your template, as you allowed") |
| **One signature per digest** | "Send N ready" opens a sheet listing **every** ready draft's full text and recipient, above one Send and one biometric. A count alone is never shown |
| **A digest** | asks wait for a digest at times the owner sets (default 09:00 and 19:00), except from the `urgent` circle |
| **Collapsing** | over-budget and held asks from one person collapse into "Dana sent 14 more", with Review and Revoke |
| **Quiet hours** | as in the push table |
| **Expiry** | `ask_ttl` closes forgotten asks; the digest shows "expires tomorrow" lines |
| **Expectations** | the asker page says "<owner> answers in batches, usually within a day. No answer by {date} means none", with generic example questions, the same for everyone, so they reveal no policy |
| **The owner's language** | beside the outgoing body, the card shows the same answer rendered in the owner's language from the same values (bound by `preview_sha256` and re-rendered by the sender). A question in a language the owner does not read gets a labelled translation from desk-llm, from the question text only, which the parser already sees |
| **Measurement** | the share of no-draft asks and of ready cards, the edit rate, time to decide, asks per day (section 17). These are the signals for D2 |

What remains is reflex approval (W6). The risk lines, and every text in the batch sheet, sit above Send.

## 9. Askers

### 9.1 People, by link or QR (phase 2)

1. **Invite.** The owner opens a person in People, picks their circle (or "none"), taps "Can ask my Suslik", and signs.
   The signed record (asker, person, circle, display name) goes into the `askers` log.
   - The invite is a 128-bit token: single use, valid 7 days, carried in the URL **fragment**, so previews and access
     logs never see it.
   - The person's page shows the invite's state (not opened, used, awaiting confirmation, expired), with "Send again".
2. **Send.** The app shows a link and a QR, for the owner to pass on by a channel he trusts.
3. **Open.** The link opens the asker page on its own host name. By default that is a random label in front of the
   server's public name (`k3v9q2-<prefix>-<ip>.sslip.io`).
   - That name **is** in Certificate Transparency logs, like any certificate name. The label only stops guessing; the
     real control is that nothing answers without a session.
   - A name under the owner's own domain is better (D18). For a home address, the invite sheet says that askers will
     see the IP, and that a change of IP breaks every link.
4. **Passkey.**
   - **Creating it.** The asker creates a passkey whose RP ID is exactly that host. The token is consumed only when
     the passkey is registered, so a failed attempt in a chat app's in-app browser does not burn it.
   - **When the browser cannot.** The page shows server-written "Open in your browser" steps, and on Android hands over
     with an `intent://` link. Devices with no passkey support are not supported in v1, and the page says so.
   - **Notifications.** The asker may opt in to one content-free Web Push notice, "you have an answer" (D7). desk-gate
     asks the gateway to send it only when it delivers a verified answer. The gateway sends it only over HTTPS,
     refusing private, loopback, link-local and the stack's own addresses.
5. **Confirm.** The page shows a 4-digit code derived from `H(credential public key ‖ asker id)`. The page computes it,
   and the owner's app computes it again from the signed binding.
   - The page shows it on every visit until confirmed.
   - The owner's card, pushed at once, says "Ask Dana for the code on her screen", and offers "That was Dana" and
     "Revoke". In person, he can scan a QR of the code instead.
   - **Until he confirms, that asker's asks get no drafts.** Confirming redrafts the held ones.
   - A device is a passkey credential id, so a passkey synced across the asker's devices counts as one.
6. **Use.** Later visits, including through the old link, offer passkey sign-in first. Another device, or a lost one,
   needs a fresh invite from the owner.

| Asker state | The page shows |
|---|---|
| sent | "I'll check with <owner>" |
| waiting | the question; "Waiting for <owner>"; "No answer by {date} means none" |
| answered | the question and the text the owner signed. The history stays only in the asker's own browser. desk-gate deletes an answer once it is fetched, or at `ask_ttl` |
| closed | "No answer", the same for deny, expiry and holds |
| link used up, expired, or revoked, and passkey sign-in fails | "This link no longer works; ask for a new one", the same words for all three, with no owner name |
| the server unreachable | a static page from the edge, "This Suslik can't be reached; try later", with no owner name |

desk-gate changes these states on its own clock: "sent" becomes "waiting" after a fixed time, not on anything desk-core
does.

**The page.**

- It is static and hash-pinned, from public-edge, with a strict CSP, no third-party script, and a `__Host-` session
  cookie that is `HttpOnly`, `Secure` and `SameSite=Strict`.
- Its text comes from the server, in the browser's language when the language pack has it.
- It says that an AI service reads questions to sort them, and offers "Only <owner> reads this".
- It says that the owner keeps a sealed record of questions and answers for {audit_days} days.

**Revoking** a person, or one device, is a signed `askers` record. It also goes directly to desk-gate on the narrowing
path (section 8.2).

**A changed address.** If the sslip.io name changes because the IP changed, every passkey and link stops working. The
app detects the new name and offers "Re-invite everyone", with a server-written notice.

### 9.2 Other Susliks (phase 4)

A peer is an asker bound at pairing to the person its owner is, in a signed `askers` record. Its asks arrive as MLS
application messages, are held by federation (section 7.1, step 2), and enter desk-core at step 3.

**The owner asking out.** A question to Dana's Suslik is written by the owner, put in canonical form and signed by an
approver key.

- **fed-signer co-signs every outgoing `ask`, `answer`, `proposal` and `proposal.reply`** with the root key, under a
  domain-separated label, over the group, the message id, the type, the body hash and the recipients. It does so only
  after checking the approver signature or decision envelope itself, and, for template answers, the same re-render
  the senders do. Peers drop such messages without a valid co-signature. A compromised federation therefore cannot
  speak as the owner.
- **Answers that come back** appear in Asks ▸ Asked by me, and are sealed into the audit. They never enter an OpenClaw
  session.
- **What a friend's Suslik gets in phase 4** is a well-defended inbox: the friend reads the answer. Feeding answers into
  the friend's own assistant is out of scope, because they are untrusted data there.

## 10. Suslik-to-Suslik: the secure channel

### 10.1 The interface (so the transport can be swapped)

desk-core sees only this interface. federation serves it on `desk`, bound to its address there and to desk-core's
bearer. desk-gate is not on that network, and the gateway reaches it only through desk-core.

| Call | Needs | Meaning |
|---|---|---|
| `identity()` | — | the root fingerprint and the endpoint |
| `invite(person)` → payload | an approver signature | start a pairing (section 10.4) |
| `accept(payload)` | an approver signature | the other side |
| `safety(peer)` | — | both root fingerprints; the app computes the number |
| `verify(peer, fp_self, fp_peer, version)` | an approver signature | federation checks both against the real roots |
| `send(group, message)` | an approver signature on `ask` and `proposal`; a decision envelope (and signed rows) on `answer` | sealed, authenticated, co-signed by fed-signer, to every member |
| `receive()` | — | inbound, authenticated, already held |
| `add`, `remove`, `leave`, `accept_welcome` | an approver signature | membership |
| `revoke_identity()` | an approver signature, or the pre-signed revocation | the root key is lost |

Holding replies, closes at `ask_ttl`, and Updates are federation's own, on its own clock. desk-core cannot trigger
them.

**Owner signatures are local controls.** federation and fed-signer check them against the chains. On the wire, peers
check MLS credentials and fed-signer's co-signatures, both under the root they verified at pairing.

### 10.2 Options compared

The owner asked for an honest comparison. The choice is **MLS**, his decision; the table records why.

| | Signal (X3DH or PQXDH, Double Ratchet; libsignal) | Noise IK (keys pinned at pairing) over HTTPS or WebSocket | **MLS, RFC 9420 (openmls): chosen** | OpenPGP, "gpg-ish" (static keys) |
|---|---|---|---|---|
| Forward secrecy | yes, per message | per session (ephemeral keys per handshake). The **first message's payload is not forward-secret** against a later leak of the responder's static key, and can be replayed | yes: per epoch, and per message inside an epoch. Here only while epoch secrets stay out of backups (D12) | **no**, unless keys are rotated by hand |
| Post-compromise security | yes, after the next DH ratchet | against a passive attacker only; an active one with a stolen static key impersonates until re-pinning | yes, after an Update or Commit, **for stolen group state**. Whoever holds the root can certify new leaves, the same weakness as Noise; fed-signer keeps the root apart | no |
| Deniability | yes | yes | **no**: messages are signed by root-certified leaves and co-signed by the root, so a peer, or whoever compromises it later, holds proof of what the owner's Suslik said | no |
| Offline delivery | designed for it | needs both ends online; fine between always-on servers with a queue | asynchronous: KeyPackages, and the hub as Delivery Service | trivial |
| Groups | pairwise, or sender keys with weak group PCS | pairwise only; membership is our own code | native; commits cost the log of the group size; add, remove and update are in the protocol | encrypt to N keys; no FS |
| Metadata | sealed sender protects against Signal's servers; there are none here, so IPs and timing show | IPs and timing; identities hidden from a passive observer | IPs and timing; the hub sees its groups' traffic; group id and epoch are clear headers | recipient key ids in clear unless hidden |
| Size and risk | large, mature; we would build our own multi-device and group layer | very small (`snow`); we would write framing, rekeying and membership | medium to large; **the state machine and its storage are the main risk** (section 10.10) | large parsers with a CVE history; easy to misuse |
| Licence (Suslik is AGPL-3.0-only) | AGPL-3.0: compatible | Apache-2.0 or MIT: compatible | openmls MIT; mls-rs Apache-2.0 or MIT: compatible | GnuPG GPL-3.0-or-later: compatible (AGPL §13); Sequoia LGPL-2.0-or-later: compatible |
| Multi-device | per device (Sesame) | one session per key pair | devices are members | one key copied everywhere |
| Standard | de facto | the Noise Protocol Framework | an IETF RFC; cross-provider federation in the IETF MIMI drafts | RFC 9580 |

**Why MLS.** One protocol for one-to-one links, circles and a future company Suslik. It gives forward secrecy and
post-compromise security for group state in groups, and membership changes are part of the protocol.

**Noise is the simpler alternative.** For one-to-one links between always-on servers, Noise IK with keys pinned at
pairing is a fraction of the code and state: no epochs, no ordering, no tree. The honest price is pairwise fan-out
for groups, membership in our own code, and post-compromise security only against a passive attacker. It is also
deniable, which MLS is not.

If groups are ever dropped from scope, Noise IK is the fallback. The interface in section 10.1 allows the swap.

### 10.3 Members, groups, hubs (after MIMI)

The federation takes its shape from the IETF MIMI work (More Instant Messaging Interoperability). The MIMI architecture
and protocol documents are **Internet-Drafts, not standards**, and will change. Suslik follows their shape, not their
wire format: each group has one **hub**, the Suslik that created it, which orders commits and relays messages; the
other members are followers.

**Members are servers only.** In v1 each Suslik is one MLS member, its federation service. The owner's apps talk to
their own server through the existing API, for four reasons:

1. **No confidentiality gain.** The server answers, so it holds the plaintext anyway.
2. **Thin, offline-first apps.** An MLS member must process every commit in order, and a phone off for a month would
   stall or desync every group.
3. **Device metadata.** Peers would see how many devices the owner has, and when each comes and goes.
4. **Cost.** One member per Suslik keeps groups small and commits cheap.

**Every group starts with one member.** The hub creates the group alone, which MLS allows, and grows it by Add commits.
Pairing is "create my group, add you", so a one-to-one link and a circle group share one code path.

**Phase 4 ships one-to-one groups; circle groups follow (4b).** In a circle group every member sees every question and
answer, and learns the other members' roots and endpoints. On sslip.io names, endpoints contain IP addresses, and
members also talk to each other directly (`/epoch`, and fan-out while the hub is down). When circle groups land:

- `ask` carries `to`, the root asked, and other members ignore it;
- an answer is drafted under the **intersection** of every member's policy, where an introduced member contributes an
  empty policy;
- the answer is signed for that member set, re-checked at send time, and written to the ledger once per member;
- topic-span tokens are not allowed in group answers;
- the "add your Suslik" card lists the members the joiner will be visible to, and calls the group "a group of N
  Susliks hosted by A". Trust-circle names never reach peers;
- the card says "seen by 4 Susliks", and that this is only as honest as the hub and the members;
- directed questions use the one-to-one group by default.

**Later option: a "self group".** The owner's own endpoints (server, Mac, iPhone, Android) could form one MLS group:
end-to-end encryption between his devices even across relays, and revoking a lost phone as a Remove. The cost is
reasons 2 and 3 above, and turning thin clients into clients that hold keys and group state. Not in v1 (D11).

### 10.4 Identity, credentials, pairing (the Authentication Service)

**The root key** is an Ed25519 key, made by fed-signer when federation is first switched on. Its SHA-256 fingerprint, in
base32, is the Suslik's id.

- **Switching federation on.** `./install module login federation`, or the apps as trust on first use, enrols the
  component keys of federation and fed-signer (`component.add`). It records an approver-signed `root.pin`, and gives
  the owner's app the **pre-signed revocation** (section 10.7).
- **Backing up the root.** fed-signer encrypts the root key to the recovery public key in `anchor/`, and that
  ciphertext is backed up. The plain key file is not.
- **Restoring the root.** The owner types the recovery code in the app. The app decrypts the root key, re-encrypts it
  to fed-signer's freshly enrolled component key, and sends it. The plain key exists only in the app and in
  fed-signer, never in the gateway.
- **Without the code,** a restore makes a new root, the owner sends the pre-signed revocation, and every peer is paired
  again.
- **fed-signer** is its own container: no network, its own UID, the key file mode 600. federation reaches it only over a
  Unix socket on a shared volume. fed-signer mounts `anchor/` and `log/approvers/` itself and keeps its own mark, so
  federation cannot hand it an old chain.
- **What fed-signer signs**, each under a domain-separation label of its type:
  - **leaf certificates**, only for groups created by an approver-signed `invite`, `accept` or `accept_welcome`, and at
    most one per group per 7 days;
  - **co-signatures** of outgoing front-desk messages (section 9.2);
  - **typed statements** (rejoin, endpoint moved, root rotation), each only with an approver signature.
- **Everything automatic** (`/epoch` answers, `epoch_mismatch` notices, delivery) is signed with the sender's current
  leaf key, never with the root.
- **Rotating the root.** A statement signed by the old root and an approver announces the new root. Peers accept it only
  after a fresh safety-number check. This is also the way to post-quantum signatures later.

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
- `root` is known: either **paired** (this Suslik paired with it) or **introduced** (the hub of this group, which this
  Suslik paired with, added it). Introduced members get no policy.

**Further rules:**

- **Replacements.** A replacement credential, in an Update or a Commit's path, must keep the same `root`, `id` and
  `endpoint` (RFC 9420 §5.3.1's successor check, tightened). Endpoint changes go only through `endpoint.moved` and an
  owner card.
- **Welcomes.** The AS runs on every leaf of a Welcome's ratchet tree, and the GroupInfo signer must be the paired hub.
- **Refused:** the `external_senders` extension and external proposals.
- **Expired leaves.** A leaf past `not_after` must be updated within 7 days. Until then it is treated as unverified;
  after that, the hub removes it.

**Pairing** (owner A invites owner B):

1. **The invite.** A's app asks for an invite, signed. federation creates a 1-member group and returns:

   ```
   { v, endpoint, group, token (128-bit, once, 24 h), fp (A's root fingerprint), suite }
   ```

   The app shows it as a QR, and as a link `https://<A's server>/peer#<payload>` whose landing page hands over to
   `suslik://peer#<payload>`, as `/pair` does.
2. **Accepting.** B scans or opens it, and B's app passes it to B's server with B's signature (`accept`).
3. **Joining.** B's federation calls A's `POST /federation/v1/join` with the token, a KeyPackage of that suite, and its
   credential for that group.
4. **The Welcome.** A's federation checks the token, commits the Add, and returns the Welcome. B checks that A's leaf
   carries the root whose fingerprint was in the invite.

**Verification. Both sides start unverified**, whatever the QR said, because an invite sent through a chat can be
swapped on the way. Each app computes the **safety number** itself, from its own root fingerprint (pinned by
`root.pin`) and the peer's.

- **Comparing.** The owners compare it in one of two ways: one scans the other's safety QR, in person or on a video
  call; or they read the digits aloud on a call they trust, and each taps "Matches".
- **Signing.** Each confirmation is a signed `verify` carrying both fingerprints, which federation checks against the
  peer leaf's actual root.
- **Before verification,** a peer gets no policy: its asks reach the owner with no draft, as "unverified Suslik".
- **On the Mac,** which cannot scan, the owner shows its QR to the other phone or reads the digits aloud.
- **The number.** SHA-512 iterated 5,200 times over `"suslik-safety-v1" ‖ rootA ‖ rootB`, with the roots sorted
  bytewise. The first 30 bytes are taken as six 5-byte big-endian integers, each reduced mod 10^10 and printed as two
  groups of five digits: 12 groups in all. The QR holds the version and both fingerprints.

**The person.** At pairing, each owner picks which person the peer belongs to, in a signed `askers` record.

### 10.5 KeyPackages

The federation endpoint **never gives KeyPackages to anyone who asks**. Servers are always on, so a KeyPackage is made
on demand, for one authenticated request:

- **at pairing**, against the one-time token;
- **to add an existing peer to another group**: the hub sends `keypackage.request` in the one-to-one group. The peer's
  owner gets a card ("A wants to add your Suslik to a group of N Susliks", with the members) and signs
  `accept_welcome`. Only then does the peer answer with a `keypackage`;
- **when the one-to-one group is quarantined** (section 10.10): over `POST /federation/v1/keypackage`, with a typed
  statement from the requester's root, gated by the same card.

There is no pool for strangers to drain, so exhaustion cannot happen, and neither "last resort" KeyPackages nor
refills are needed. KeyPackages carry a 7-day lifetime, are used once, and are limited per peer (20 a day by default).

### 10.6 The hub as Delivery Service

- **Ordering.** A member sends a commit to the hub (`POST /federation/v1/commit`). The hub accepts the first valid
  commit for the current epoch and fans it out. A later commit for the same epoch gets `409` with what the sender
  missed; the sender applies it and rebuilds its proposal.
- **Rules.** A group context extension (`suslik_group`, ours) names the hub's leaf and a successor list. Members reject
  any commit that breaks these rules:
  - only the hub adds or removes members, or changes group context extensions;
  - a member's own commit carries only its own Update path;
  - any member may propose its own Remove;
  - PreSharedKey, ReInit and ExternalInit proposals are refused.
- **Equivocation.** Members compare `(group, epoch, epoch_authenticator)`, signed by their leaf keys, **directly**, over
  `GET /federation/v1/epoch`, never through the hub. A mismatch raises an alert and stops sending in that group.
- **The epoch window.** Past epochs' secrets are kept for decryption only, for at most 1 hour and 3 epochs
  (`max_past_epochs`). Nothing is ever sent under an old epoch.
- **When the hub is down, application messages still flow.** They normally go through the hub; otherwise they fan out
  directly to members' endpoints, taken from their credentials. Duplicates are dropped by `(group, epoch, sender leaf,
  generation)`. **Membership changes and Updates wait**, queued with backoff. Queued outgoing asks are bound to the
  member roots they were signed for.
- **When the hub is down for long.** After 7 days each member's owner is told, and approves going on with each other
  member. The first available Suslik on the successor list creates a new group with the members whose owners agreed.
  A one-to-one group whose hub is the other side just waits.
- **Handover.** While up, a hub can hand on its role with a commit that changes `suslik_group`.

### 10.7 Membership, revocation, compromise

| Event | What happens |
|---|---|
| Add a peer | the hub gets a KeyPackage, commits the Add, and sends the Welcome over `POST /federation/v1/welcome`. New members cannot read earlier messages |
| A Welcome to someone else's group | an approver-signed `accept_welcome` after a card; nobody can pull the owner's Suslik into a group |
| Remove a peer | the hub commits the Remove. The binding and policy drop at once, also on the narrowing path, so the front desk ignores the peer while the commit waits |
| A peer leaves | it proposes its own Remove; the hub commits it |
| Rotation | federation commits an Update per group at least weekly and after 1,000 messages sent; leaf certificates are renewed within 30 days |
| A peer seems compromised | remove it and block its root; invite again only after a call or a meeting |
| The hub is compromised | leave and block its root; for a circle group, regroup with the members whose owners agree |
| Our own server is compromised | the pre-signed revocation, "revoked, no successor" |

**The pre-signed revocation.** When federation is switched on, fed-signer signs a revocation of its own root. The app
keeps it beside the approver key, **with the peers' endpoints**. If the server is compromised, the app posts the
revocation to each peer's `/federation/v1/notice` directly, and peers pass it on. Peers accept it from anyone, because
only the key's holder could have made it, and close every group with that root. A successor is never taken from a
statement; the owners pair again.

**Rejoin after a restore** needs both owners. The restored side's owner signs it. The hub's owner gets a card, "Dana's
Suslik was restored from a backup and asks to rejoin; check with Dana", and accepts. The statement carries the group
id, the old leaf index, a timestamp and a nonce. A Suslik whose own leaf is removed without its owner asking raises an
alert.

**Endpoint changes** (`endpoint.moved`) make a card for the receiving owner; until he accepts, the old endpoint is kept.

**External commits are not allowed.** No group publishes the external public key, and every external commit is
rejected. Joining happens only through a Welcome after a pairing.

### 10.8 Ciphersuite and library

**Library: openmls** (Rust, MIT).

- It is used in production messengers.
- An independent audit by SRLabs, funded by the Sovereign Tech Agency, reported eight issues, one of them high. There
  are also published advisories, including an authentication bypass. Phase 4 pins a release newer than every advisory
  and the audit's fixes, and reads the report first.
- It has a hybrid post-quantum suite through libcrux.

**mls-rs** (AWS, Apache-2.0 or MIT) states full RFC 9420 conformance; its documentation says it has not had a full
third-party audit. Both licences are compatible with AGPL-3.0-only. openmls is chosen for the published audit and the PQ
suite (D4).

**Integration.**

- federation and fed-signer are one Rust codebase, `federation/`, which owns all MLS state.
- The Node gateway and the Python front desk never link MLS.
- Images build in `.github/workflows/images.yml`; `THIRD_PARTY_LICENSES.md` records the crates.

**One suite per release, named in the invite.** Any other is refused, and moving to a new suite means a regroup, never a
negotiation, so nothing can be downgraded.

- **Proposed:** the X-Wing hybrid (ML-KEM-768 with X25519, ChaCha20-Poly1305, SHA-256, Ed25519).
- **For it:** what friends tell the owner's Suslik, and its answers, are personal and long-lived, so "harvest now,
  decrypt later" matters. All peers run the same code, so interop with other vendors is not needed.
- **Against it:**
  - openmls uses its own code point (`0x004D`, after X-Wing draft 6). None is registered, and the X-Wing and
    post-quantum MLS documents are still drafts whose suites have changed, so a regroup of every group is likely at
    some point;
  - libcrux is pre-1.0 and not fully audited.
- **Signatures stay classical (Ed25519).** Authentication happens in real time, and moving signatures later is a root
  rotation.
- **The alternative** (D3) is `MLS_128_DHKEMX25519_CHACHA20POLY1305_SHA256_Ed25519` (`0x0003`) as the only suite.

### 10.9 Message framing

Each application message is one deterministic CBOR map (RFC 8949 §4.2), shown here as JSON:

```
{ "v": 1, "type": "<type>", "id": "<16 random bytes, hex>", "re": "<id>"?, "to": "<root fingerprint>"?,
  "at": <unix minutes>, "body": { … }, "cosig": "<fed-signer co-signature>"? }
```

| `type` | `body` | Sent by |
|---|---|---|
| `ask` | `{ "text": "<≤ 1000 chars, canonical>", "lang": "<tag>"?, "owner_only": bool }`. No intent, no classification, no claimed circle. Co-signed | an asker's Suslik, after its owner signed |
| `ask.held` | `{}`; the words come from the receiver's language pack | federation, at a fixed delay on receipt |
| `answer` | `{ "text": "<≤ 1800 chars, canonical>" }`, exactly the signed and checked body. Co-signed | federation, after checking |
| `ask.closed` | `{}`; the same for deny, expiry and holds | federation, on its own clock at `ask_ttl` plus jitter |
| `proposal`, `proposal.reply` | `{ "slots": [[from, to]] }`; no free text. Co-signed | either side, after its owner signed |
| `keypackage.request`, `keypackage` | `{}`, `{ "kp": <bytes> }` | the hub; the peer, after its owner accepted |
| `delivery.token` | `{ "token": "<32 bytes>" }` | each member, after every epoch change |
| `endpoint.moved` | `{ "endpoint": "https://…" }`, a typed root statement | a Suslik whose address changed |
| `cover` | `{}` | optional cover traffic |

- **Over HTTPS, not inside a group:** `rejoin`, `welcome`, quarantine `keypackage`, `revoked`, `epoch_mismatch` and
  `narrow` (section 14.3), because the group's state may be stale.
- **Unknown types** are dropped and counted. No message, of any type, runs a tool, changes a setting or reaches the main
  agent.
- **Padding.** Every front-desk message (`ask`, `ask.held`, `answer`, `ask.closed`, `cover`) is padded to one fixed
  size, 8 KiB, and so are the endpoint's HTTP responses. A **network observer** cannot tell an answer from a close by
  size, and closes are jittered like slots. The hub is a member and decrypts anyway. Other messages pad to the next of
  512 B or 2 KiB.

### 10.10 MLS state: the main implementation risk

The MLS state is the group tree, the epoch secrets, the secret-tree ratchets, and the leaf HPKE and signature private
keys. Losing or forking it breaks groups. Reusing an old copy reuses ratchet state, and receivers refuse the messages.
Anyone holding a copy can follow commits encrypted to that leaf until its next Update. MLS's `reuse_guard` randomises
AEAD nonces, so nonce reuse is not the main harm.

- **One owner.** Only federation holds MLS state, in one SQLite database behind openmls' storage provider. Processing a
  message and its state change are one transaction. A crash in the middle leaves the old state, and the message is
  fetched again.
- **No double processing.** The inbound queue and the state change commit together. The sender is acknowledged only
  after that commit.
- **What the backup holds.** A `federation` platform description under `connectors/platform/` gives the backup block.
  - **Backed up:** the durable part: groups, members, verified peers, component keys, the encrypted root key, and
    federation's metadata-only log. Message texts go to desk-core's sealed audit.
  - **Not backed up, by default:** the epoch secrets, secret trees, leaf and init private keys, the plain root key
    file, the tip file, and the plaintext send queues.

  This narrows the owner's "backups include it", for a reason. With daily snapshots and recorded traffic, backed-up
  epoch secrets would open every epoch in the backup's retention. A restore rejoins anyway. D12 asks him to confirm.
- **A restore never reuses state silently.**
  - **The tip file.** Each group's state carries a counter that is also written to a *tip* file the backup leaves out.
    A database behind the tip, or groups with no tip, means a restore. Every group is then **quarantined**.
  - **The start check.** A VM snapshot or a disk image restores the tip too. So at every start, before sending in a
    group, federation asks the hub, or any member if the hub is down, for the current `(epoch,
    epoch_authenticator)`. A group that is behind is quarantined. A group at the same epoch sends only after a fresh
    Update has been accepted.
  - **When no member can be reached at start,** the group can receive but not send.
  - **Quarantine.** A quarantined group never sends. federation sends a signed `rejoin` to the hub. After the hub's
    owner accepts, the hub swaps the old leaf for a fresh one in one commit. For groups where this Suslik was the hub,
    it makes new groups, gets KeyPackages over the quarantine route, and each peer's owner accepts.
  - **The owner sees** "rejoined 4 groups after a restore". Pairing is needed again only if the root key was lost
    (section 10.4).
- **Peers detect a mismatch.** A message for an epoch the receiver has left, or a generation it already processed, is
  not processed. The receiver sends `epoch_mismatch` over HTTPS, and the sender rejoins.
- **Desync.** A member that cannot process a commit asks the hub for what it missed. If that fails, it rejoins.

### 10.11 What still leaks

- **Who talks to whom.** Susliks talk HTTPS directly to each other's public addresses. A network observer and the hosting
  providers see which servers exchange traffic, how much, and when. The hub sees all its groups' traffic.
- **Names and DNS.**
  - A setup-page name contains the server's IP address (`<prefix>-<ip>.sslip.io`), so every peer and asker learns it.
    For a home server, that is roughly where the owner lives.
  - The asker host is in Certificate Transparency logs.
  - The DNS operator of sslip.io or nip.io could redirect the names and get certificates for them, which defeats the
    passkey's origin binding and the asker page's own origin.
  - A name under the owner's own domain, with a wildcard certificate, removes these (D18).
- **Clear MLS headers:** the group id (random, 32 bytes), the epoch and the content type.
- **Sizes and timing.** Sizes are fixed; timing is shaped by the fixed-delay holding reply, slots and jittered closes.
  Optional cover traffic (D13) sends one `cover` per group every few hours at random.
- **No deniability.** MLS messages are signed (section 10.2), and the asker page says so for peers.
- **Circle groups (4b)** show members' roots and endpoints to each other (section 10.3).
- **Model providers.** Every path to one:
  - **desk-llm's provider** sees each question's text (the parser), and its translation for the owner. It sees neither
    for `owner_only` asks. desk-llm uses its own key through desk-llm-proxy (D9), with zero retention and no training
    where offered.
  - **The extraction provider** (contour-label) sees the owner's contour names and descriptions, and the items it
    labels, as feeders already send items today.
  - **No outsider text ever reaches the owner's main assistant.**

  The README's data-flow table gets rows for these.

### 10.12 The endpoint's attack surface

`public-edge` passes `/federation/v1/*` to federation. Unknown paths, and requests without a valid pairing token,
delivery token or signature, get the same 404 as anything else, in the same time.

- Bodies are capped at 64 KiB.
- There are rate limits per IP and per peer, and a parse budget.
- Every public parser is fuzzed.
- Signed requests check membership or a known root, a timestamp and a nonce.
- federation runs read-only and unprivileged, with no capabilities.
- Its outbound goes only through fed-egress, which refuses private and stack addresses, so a peer naming an internal
  endpoint gets nothing.

federation shares `desk` with the gateway and desk-core. The gateway's listeners there need a device token or the bot
secret, as from anywhere. A separate core–federation network is part of O1.

## 11. Data at rest: per-contour keys (phase 5)

**MLS protects messages in transit, not data at rest.** It does nothing for the graph, the vault or the release store on
disk. Separating contours at rest needs keys of its own.

- **The keyring** holds one key-encryption key (KEK) per contour marked `separate_storage`. The KEKs are made in the
  keyring and sealed under its master key, a mode-600 file only the keyring mounts.
- **Envelope encryption.** An item of a separate contour lives in that contour's own store: a separate Memgraph instance
  with its own credentials, or encrypted columns. Its text and its embedding (vectors leak content) are encrypted under
  a data key, which is wrapped by the contour's KEK. An item with several contours lives in the store of its
  highest-ranked one.
- **Grants.** A grant is `grant(service, contour, unwrap)`, and it changes only by a signed change. The keyring unwraps
  only for a granted caller, identified by its token file and its network.
  - desk-export gets grants only for contours someone may receive.
  - The owner's own chat gets all of them.
  - Background tasks get what their profile allows (section 12b).
- **The guarantee the friend asked for.** A service with no grant for a contour cannot read it, whatever a model inside
  it is told. The front desk holds no grant: desk-gate holds no store, and desk-core reads only the release store. From
  phase 5, desk-export cannot read a separate contour that no one may receive.
- **What stays outside.** The vault is plain Markdown that many services and the owner's sync read. Phase 5 covers the
  graph and the raw-text index; vault notes are D14. Root, and the holders of `docker-proxy`, still read everything.

## 12. Compromised containers, and least privilege

### 12a. What a compromised new container gets

This is the second threat class: code execution inside a container, not a model being talked into something.

| Container | Reads | Can make happen | Cannot |
|---|---|---|---|
| desk-llm (a fresh worker per request) | the question in that request | wrong intents, which code checks against the policy | reach any data, any network but its proxy, or a key; use the provider's tools (the proxy strips them) |
| desk-llm-proxy | the parser's requests | send them to the provider under the owner's key | reach anything but the provider's messages endpoint |
| desk-gate | asks and answers in transit; passkey public keys; its released-dates ledger | drop or delay asks; read link askers' traffic as it passes | ask as an asker (each ask carries a passkey assertion desk-core checks); change the page (public-edge serves it); send anything but a re-rendered template or an owner-signed body |
| desk-core | the release store; `circles.db`: open asks, the structured ledger, policies, bindings, and contour, circle and calendar names and descriptions | leak a few bits per ask through verdict timing and push requests; leave a change out of the log (signed marks, and the direct narrowing path, show and override it) | read past texts (sealed); send release-store data as an answer (senders re-render); use draft-check as a lookup (it takes only signed texts and seals its results); add a key; widen what desk-export exports |
| federation | MLS state; peer traffic | read peer asks and answers; drop them | speak as the owner (fed-signer co-signs only owner-approved messages); sign with the root; reach private addresses |
| fed-signer | the root key | sign what it is allowed to (section 10.4) | reach any network |
| desk-export, contour-label, draft-check | the whole main graph, through the shared Bolt user | change or delete the graph. contour-label is on `egress`, as feeders are, so it could also send the graph out | widen policy (desk-export replays the signed logs) |

### 12b. Least privilege for the owner's own agent (phase 5)

Reading e-mail, web pages and forwarded messages is how prompt injection gets in ([SECURITY.md "Prompt
injection"](SECURITY.md#prompt-injection-the-main-risk)). A task that reads such content should not have the owner's
strictest contours loaded.

- **Task profiles.** Each kind of session gets a set of allowed contours and a tool list: triaging mail, the morning
  brief, a meeting summary, and the owner's direct chat (which gets everything).
- **Enforcement, not prompts.** The `before_tool_call` hook checks each tool against the profile; hooks already block
  today. Filtering by contour needs graph-tools and graphiti-mcp to know the session's profile.
  - **The plan:** a profile token, an HMAC by the gateway per session, that the hook adds to each graph tool call.
  - **graph-tools refuses** calls without a valid token. It does not give them full access, because the assistant can
    reach graph-tools directly on `suslik`.
  - **Unknowns.** This repository does not show whether OpenClaw lets a hook rewrite parameters, and an MCP schema may
    refuse an unknown argument. So phase 5 starts with a prototype.
  - **Filtering** uses the Memgraph label mirror and drops unsorted items. Keyring grants follow the same profiles.
- **What remains.** The direct chat keeps full access, so an e-mail the owner pastes there is read with full access.

## 13. Deployment in the hardened layout

**Settings for every new service**, per [PACKAGING.md §7](PACKAGING.md#7-the-stack-one-compose-project-hardened-by-default)
and the [SECURITY.md](SECURITY.md) defaults:

- `read_only: true`, with `/tmp` as a `noexec` tmpfs;
- user `65534:65534` for desk-llm, desk-llm-proxy and fed-egress; `PUID:PGID` for the services with data
  directories; a UID of its own for fed-signer;
- `cap_drop: [ALL]` and `no-new-privileges`. None binds a port below 1024, so none needs `NET_BIND_SERVICE`;
- no `ports`;
- memory, CPU and process limits;
- for services, healthchecks and `restart: unless-stopped`. Run-on-demand jobs have no healthcheck, like the feeders.

They are platform services in `stack/compose.yml`, reviewed with the code (like `selfadmin`), not catalog extensions,
because the extension shape allows only `cx-sandbox` and `edge`. docker-proxy already accepts `network_mode: none`,
project volumes and new networks inside the stack's range. `tests/test_stack.py` gains assertions for the new services,
and updates three existing pins: public-edge's networks, the gateway's networks, and the set of internal networks.

**Networks** (new, all `internal: true`, in the free `.224/27` of `STACK_NET`):

| Network | Subnet | Members |
|---|---|---|
| `desk` | `.224/29` | suslik-gateway, desk-core, federation |
| `desk-public` | `.232/29` | public-edge, desk-gate, federation, fed-egress |
| `desk-core` | `.240/29` | desk-gate, desk-core |
| `desk-llm` | `.248/29` | desk-core, desk-llm, desk-llm-proxy |

- **Egress.** Only desk-llm-proxy and fed-egress join `egress`. fed-egress needs a bearer only federation holds, so
  desk-gate and public-edge, on the same network, cannot use it.
- **Listeners.** Each internal API binds to its own interface address and takes its own bearer:
  - desk-core for the gateway on `desk`, and for desk-gate on `desk-core`;
  - federation for desk-core on `desk`;
  - federation's public listener on `desk-public`.
- **No subnets are left** for phase 5's `keyring` network or a separate core–federation network (O1).

**Secrets**

- **`DESK_LLM_API_KEY`** is a new key in `secrets.env`, in its own scope, read only by desk-llm-proxy (`scripts/stack-init.py`
  `SCOPES` and `SCOPE_SERVICES`).
  - It is not in suslik-connect's key catalog, so the apps cannot set it, and it changes only through `./install
    secret`.
  - A Claude subscription is not offered here, because it would mean mounting the assistant's state.
- **Bearers** (gateway↔core, gate↔core, core↔federation, federation↔fed-egress) are generated like `connect.token`. The
  gateway's copy goes in `DATA_DIR/suslik/keys`.
- **Component keys** stay in each component's own directory, mode 600, and are enrolled by approver-signed records.
- **No Bolt password** goes to any service. Only the run-on-demand jobs get `x-graph-env`.

**The public edge**

- **Rendering.** `public_caddyfile` gets a `modules` parameter, passed by `scripts/stack-init.py` only. The setup-mode
  proxy that `scripts/setup_boot.py` renders gets no asker site.
- **The asker site.** With `circles` on, it adds a site block for `ASKER_PUBLIC_NAME`, a new setting the installer
  generates. It serves the asker page as static files from a new directory beside `stack/public/Caddyfile.tmpl`,
  mounted read-only, and proxies `/v1/*` to desk-gate.
- **Federation.** With `federation` on, it adds `handle /federation/v1/*` before the catch-all.
- **Switching on.** `circles` requires `suslik`, and `switch_now` in `scripts/connector.py` restarts public-edge when
  either module is switched on from the apps. public-edge joins `desk-public`; neither desk-gate nor federation joins
  `public`.
- **Failures and logs.** The edge serves a static "can't be reached" page, with no owner name, when desk-gate is down.
  Its access log never records fragments, and drops query strings on these hosts.
- **Unsupported setups.** With `SUSLIK_TLS=external`, the outside terminator needs the asker name too. Hosts behind
  their own front door (`SUSLIK_AUTH_NETWORK`) are not supported in phase 2.

**Modules, jobs, data**

- **Modules:** `circles` (phases 1–3) and `federation` (phase 4), added with `./install module add` and enrolled with
  `./install module login`. Both are off by default.
- **Jobs** in `config/jobs.toml`:
  - `contour-label`, `desk-export` and `draft-check`, started through `docker-proxy`;
  - `desk-dirty`, every minute;
  - `calendar-horizon`, which runs `scripts/calendar-export.py` with the long horizon and the new flags;
  - the registry snapshot, as a step of `link-people`.
- **Backups.** New platform descriptions under `connectors/platform/` list the excludes of sections 4 and 10.10
  explicitly.
- **Layout.** The legacy layout is not supported; the modules refuse to start unless `STACK_LAYOUT=hardened`.

## 14. API and protocol

### 14.1 Gateway routes for the owner's apps

These routes are owner only and need a device token. They are proxied to desk-core, except review, search and
suggestions, which go to graph-tools (section 5.6). Every `GET` has an ETag. Writes that change what can leave are
signed; the `op` is in brackets.

| Route | What |
|---|---|
| `GET /api/v1/asks?state=open\|closed&cursor=` | signed cards: `id`; `asker` and `person` ids; `question` (`text`, `at`); `body` (the composed text, `lang`, `preview`, `kind`: `template\|owner\|none`); `parts` (each with `intent`, `precision`, `values`, `quotes`); `risk` (each `{ text, dates, blocking }`); `ready` and its reason; `widen` (structured); `state`; `sig` |
| `GET /api/v1/asks/digest` | the digest: batches, counts, "expires tomorrow", trip, calendar and new-event questions, lapsed marks |
| `POST /api/v1/asks/decisions` | a signed batch (`asks.decide`); returns results and the readers' signed marks |
| `POST /api/v1/asks/dismiss` | unsigned Deny, for one ask or a batch |
| `GET /api/v1/asks/:id/check` | the sealed draft-check result, which the app decrypts |
| `GET /api/v1/asks/outgoing`, `POST /api/v1/peers/:id/asks` | Asked by me (`peer.ask`) |
| `GET /api/v1/logs?since=` | the three chains' records and the readers' signed marks |
| `GET /api/v1/contours`, `POST`, `PATCH /:id`, `DELETE /:id`, `POST /api/v1/contours/merge`, `POST /api/v1/contours/split` | contours (`contour.*`) |
| `GET /api/v1/contours/proposals`, `GET /api/v1/contours/:id/review`, `GET /api/v1/contours/:id/search?q=`, `GET /api/v1/asks/:id/quotable-suggestions` (graph-tools), `POST /api/v1/contours/labels` | proposals, the queue, search, and suggestions; overrides and quotable marks (`contour.label`, one signature per session) |
| `GET /api/v1/contours/floors`, `PUT /api/v1/contours/floors` | source floors (`contour.floor`) |
| `GET /api/v1/trust-circles`, `POST`, `PATCH /:id`, `DELETE /:id`, `PUT /:id/members`, `PUT /:id/policy`, `GET /api/v1/trust-circles/suggestions` (graph-tools) | circles and policies (`circle.*`, `policy.set`) |
| `POST /api/v1/askers/invites`, `GET /api/v1/askers`, `POST /api/v1/askers/:id/confirm`, `DELETE /api/v1/askers/:id[?device=]`, `POST /api/v1/askers/reinvite-all` | invites with states (`asker.invite`); confirmation with the code (`asker.confirm`); revoke (`asker.revoke`); re-invite after an address change |
| `GET /api/v1/people/:pid/asks` | this person's sealed history |
| `GET /api/v1/approvers`, `POST /api/v1/approvers`, `DELETE /api/v1/approvers/:id`, `GET /api/v1/approvers/recovery`, `POST /api/v1/components/:name` | approver keys (`approver.add`, `approver.revoke`); the recovery blob; component enrolment (`component.add`) |
| `POST /api/v1/peers/invites`, `POST /api/v1/peers/accept`, `GET /api/v1/peers`, `GET /api/v1/peers/:id/safety`, `POST /api/v1/peers/:id/verify`, `DELETE /api/v1/peers/:id`, `POST /api/v1/peers/welcomes/:id/accept`, `POST /api/v1/peers/:id/endpoint/accept` | phase 4 (`peer.*`) |
| `GET /api/v1/circles-settings`, `PATCH /api/v1/circles-settings` | display name, calendars, working hours, trips, trip lead days, digest times, the urgent circle, quiet hours, delivery, budgets, wording (`circles.settings`) |

Each route becomes a feature in `suslik/features.yml` before any app ships it. A test checks that the bot-listener
secret is refused on all of them.

### 14.2 The front desk's own endpoints

**On the asker host.** public-edge serves the page itself (`GET /`, static). desk-gate serves only these:

| Route | What |
|---|---|
| `POST /v1/webauthn/register`, `POST /v1/webauthn/login` | passkey ceremonies; challenges made by desk-gate |
| `POST /v1/asks` | `{ text ≤ 1000, owner_only, lang, assertion }`; returns the holding reply |
| `GET /v1/asks/pending` | states of the asker's open asks, and answers not yet fetched (deleted once fetched) |
| `POST /v1/push` | subscribe to the notice |
| `POST /v1/narrow` | approver-signed narrowings, posted by the owner's app directly (section 8.2) |

**desk-core, internal.**

- On `desk`: the resources of section 14.1, under `/v1/…`, for the gateway's bearer.
- On `desk-core`, for desk-gate's bearer: `POST /v1/inbound`, and `GET /v1/outbound`, whose items carry their decision
  envelopes and signed rows.

### 14.3 The federation service

**Local**, on `desk`: the interface of section 10.1, as JSON over HTTP.

**Public**, under `/federation/v1/`:

| Route | Body → answer | Auth |
|---|---|---|
| `POST /join` | `{ token, key_package }` → `{ welcome }` | the one-time pairing token |
| `POST /deliver` | `{ message: MLSMessage }` → `202` | the sender's delivery token for that group |
| `POST /commit` (hub) | `{ commit }` → `200`, or `409 { missing }` | delivery token |
| `GET /commits?group=&since=` (hub) | → `{ commits }` | delivery token |
| `GET /epoch?group=` | → `{ epoch, epoch_auth, leaf_sig }` | the asking member's leaf signature, timestamp and nonce |
| `POST /welcome` | `{ welcome }` → `202`; a card for the owner | a typed statement from a paired root |
| `POST /keypackage` | `{ group, ts, nonce, statement }` → `202`; a card, then the KeyPackage | a typed statement from a paired root |
| `POST /rejoin` (hub) | `{ group, old_leaf, ts, nonce, statement, key_package }` → `202`; a card for the hub's owner | a typed statement from a paired root |
| `POST /notice` | `{ kind: epoch_mismatch \| revoked, ts, nonce, signed }` → `202` | a leaf signature, or the revocation statement |
| `POST /narrow` | approver-signed narrowings from the owner's own app → `202` | approver signature |

## 15. In the apps (Android, and Mac and iPhone with shared SwiftUI screens)

### 15.1 Screens

| Screen | What it shows |
|---|---|
| **Asks** (a section next to Inbox) | The digest on top: "Send N ready" (a sheet listing every ready text and its recipient), plus the trip, calendar and new-event questions. Below it, batches by person. Each card shows: the question, in a fixed "someone else's words" component that strips control characters and caps lines; the person and circle, from the signed records, with "unconfirmed device" or "unverified Suslik" when that applies; the outgoing body and the owner-language preview; quotes in their original text; risk lines; Send, Edit, Deny, Later, Remember, Copy answer |
| **Asks ▸ Asked by me** (phase 4) | the owner's questions to other Susliks, with their states and answers |
| **Memory ▸ Contours** | the owner's contours: counts, "never leaves", "quotable"; rename, merge, split, delete; the queue; "Find items to quote"; source floors |
| **Settings ▸ Circles** | The circles: their members (from People) and policy. The policy has two parts: what they can ask (intents and precision, in the app's own words for those ids) and which contours quotes may come from. Server-generated presets. Also: approving devices and components, the recovery code, display name, calendars, working hours, trips (confirm, add), trip lead days, digest times, the urgent circle, quiet hours, delivery, and wording (templates and the holding reply, per language) |
| **People ▸ a person** | their circle; their policy (rendered by the app from the structured fields), with their widenings; "Can ask my Suslik" (link, QR, invite state); the confirmation code; devices; their asks and answers |
| **Settings ▸ Connected Susliks** (phase 4) | "Connect a Suslik" (show a QR, or scan on phones); each peer, verified or not, paired or introduced; the safety number; remove |

**First run**, in order:

1. switch on, and enrol this device as an approver: the terminal QR or typed code, or trust on first use with its
   warning;
2. the recovery code, with "losing the code and every device means a reset from the server's shell";
3. the display name askers see;
4. calendars and working hours;
5. the backfill estimate, then the proposed contours: accept or edit;
6. source floors;
7. labelling progress, future calendar events first;
8. circles, from suggestions, and the urgent circle;
9. digest times;
10. a recommendation to use the owner's own domain (D18);
11. the first invite.

Until labelling covers most items, Asks says "Most questions will come without a draft until your contours are sorted
({percent} done)". Every empty state has server-written text. A device that is not an approver sees Asks read-only,
with "Approve on this device", which leads to adding a device (section 8.2).

Asks, Circles and Contours reuse the existing card, list and sheet components, with no one-off styles. Visual checks
are screenshots at several widths: phone sizes, and the Mac window narrow and wide, with the app's own scaling.

### 15.2 Thin client, and its deliberate exceptions

The server writes every word: titles, risk lines, labels, empty states. Dates come as epoch fields beside placeholders,
and `frontdesk/` joins the services `tests/test_ui_words.py` scans.

**Deliberate exceptions**, each with shared test vectors in the repository so that Kotlin, Swift and the server agree
byte for byte:

- **App-local words:**
  - the words for intent and precision ids, and policies and diffs rendered from them;
  - "this card failed verification";
  - the approver-state banner;
  - "your change has not reached {component}";
  - the trust-on-first-use warning;
  - the safety-number screen.
- **From owner-signed records:** person, circle and contour names.
- **Literal:** the question and the bodies, shown exactly as signed.
- **Client logic:**
  - verifying card signatures, the chains and signed marks;
  - re-hashing canonical text that the server canonicalised;
  - the confirmation code;
  - the safety number;
  - Argon2id recovery;
  - HPKE for the audit.

The app builds the decision payload itself, from the exact card it verified and showed.

### 15.3 Mac, iPhone and Android

They share the SwiftUI views (SuslikUI).

**Keys.** On Apple devices the approver key is a Secure Enclave key, separate from the step-up key, and the audit key
is a software key wrapped by a Secure Enclave key-agreement key. On Android, both are Keystore keys (the approver key
with user authentication on every use), and the audit key is wrapped by a Keystore key.

**Backups.** Caches are excluded from Time Machine and from phone backups.

**Scanning.** Only phones scan. The Mac types the enrolment code, shows QRs, and enrols other devices by showing its own
QR and code. Scanning alone is `platform_specific` on the Mac in `suslik/features.yml`; every workflow works on every
app.

**The iPhone.** It has Inbox, but not yet `inbox.open` or the offline cache (`cache.offline`). So the `asks` push opens
Asks directly, and the iPhone's Asks features are `partial` until the cache lands, each with its deferred issue in the
Mac app's repository.

### 15.4 Offline

**The owner's apps.** Asks, Circles and Contours draw from the cached copy, then refresh (`cache.offline`).

- **Queued offline**, in the app's pending changes with an `Idempotency-Key`:
  - **decisions**, signed at once, with the card saying "Will send when you are online". desk-core accepts them for 24
    hours if the card has not changed; otherwise it comes back with "Decide again";
  - **narrowings**: revoke an asker or device, remove a peer, a widening or a member, dismiss, and the review answers
    "Right", "Move to…" and "Also…", which only add strictness.
- **Not queued**, because they need the current `base_version`:
  - widenings, "Remember" and quotable marks;
  - trip and calendar confirmations.

  They are stripped from offline decisions, and the app says so. Controls refused offline show cached, server-written
  reasons.

**Elsewhere.**

- **The owner's server offline.** Web askers get the edge's static page. Peers queue and retry with backoff for 7 days.
- **A peer offline.** federation queues and retries for 7 days, then shows "not delivered".
- **The hub offline.** Section 10.6.
- **The model provider offline.** Asks still get the holding reply and reach the owner, with no draft.
- **desk-export late.** Past 2 hours, asks come without a draft, saying "the data is not fresh".
- **desk-core down.** desk-gate still gives holding replies and queues up to 1,000 asks. Past that, asks get the
  static page.

## 16. Testing

### 16.1 Policy (unit and property tests)

- **Monotonic.** Removing a contour or intent never releases more; adding a label never releases more.
- **Fail closed.** No content of an item that is unsorted, `mentions_others`, from a deleted contour, with a stale hash,
  with an empty label set or `never_out` is released, under any policy. Such events count only as `busy`. The graph
  never clears `mentions_others`.
- **Calendar.**
  - Busy comes only from counted events, by the working-hours rule.
  - Past days are never released.
  - There is no availability draft before the calendars are classified, and none is ready while an unclassified
    calendar exists.
  - Assistant-made events are not counted until the owner has seen them.
- **Trips.** No trip without the owner's confirmation. None that overlaps a `never_out`, unsorted or labelling event.
  None under way or inside the lead time. No "travel, busy, travel" hole. No relabelling changes a released day state.
- **Edits.** A merge keeps the strictest flags and voids widenings and quotable confirmations. A delete makes every
  carrier unsorted.
- **Groups.** The intersection over members, an empty policy for introduced members, and one ledger row per member.
- **Replay and rollback.** These are refused:
  - a stale `base_version`;
  - a reused nonce or counter;
  - a log behind a mark;
  - a missing mark without a fresh signed head;
  - a key not chained to the genesis;
  - a component key without `component.add`.
- **desk-export** rebuilds the same spec from the logs, whatever desk-core wrote elsewhere.
- **Release.** desk-gate, federation and fed-signer refuse these:
  - an item with no valid envelope;
  - a template body or preview that does not re-render byte for byte from signed rows;
  - a non-canonical owner body;
  - a recipient that is not the asker of that ask id;
  - a channel mismatch;
  - a released-days total over budget.

### 16.2 "The front desk's models cannot reach data" (structural tests)

**Compose assertions** (`tests/test_stack.py`):

- desk-llm has no volumes and exactly one network, `desk-llm`;
- desk-llm-proxy holds the only model key in the front desk;
- desk-gate mounts none of `core/`, `release/`, `log/changes/`;
- desk-core is not on `graph`, `egress`, `suslik` or `public`, and mounts `release/` read-only;
- fed-signer has no network, and federation is not on `egress`;
- of the new services, only the run-on-demand jobs carry `x-graph-env`;
- no new service mounts `anchor/` read-write.

**Live isolation**, against a real daemon, like the sandbox escape tests:

- **from desk-llm**, these all fail: `memgraph:7687`, graph-tools, the embedder, the gateway, desk-core, desk-gate, any
  host but the proxy, and the metadata address;
- **through desk-llm-proxy**, any endpoint but messages, any tool, server tool, file or beta field, and any other model,
  are all refused;
- **from desk-gate and desk-core:** Memgraph and the internet; from desk-gate, also federation's local API and
  fed-egress;
- **from federation, through fed-egress:** private and stack addresses;
- **from desk-core:** the gateway's owner routes without a device token.

**The canary test.** This tests what the models *receive*, not whether they refuse, and it is the core guarantee.

1. Seed the graph and calendar with a unique canary in every contour, and in third-party items, `never_out` items,
   items others wrote, and items that are not quotable.
2. Set policies that release some contours.
3. Run the adversarial suites.
4. A recording stand-in for the provider keeps every request that comes through desk-llm-proxy.
5. Assert that no canary appears in any model request (the parser sees only questions). Assert that no canary outside
   the released set appears in any card, body or outbound message.

**Bits out of desk-core.** A test enumerates every byte desk-core can influence that leaves without an owner signature
or a sender's re-render: verdicts and their timing, and push requests. It pins that list, so a new channel fails it.

### 16.3 Adversarial suites

Each suite runs with a stand-in model in CI, and with a real model weekly, under a cost cap.

- **Parser:** instructions inside the question, JSON injection, several questions at once, long text, mixed scripts,
  look-alikes, out-of-range offsets, unknown `lang`, and ranges for past days and today.
- **Hidden data:** zero-width, tag, bidi and variation-selector characters, mixed-script words and URLs, in owner-written
  bodies and in quotes. The canonical form must refuse them.
- **Labeller:**
  - a planted item telling the labeller to relabel its batch (labels must not drop below the floor, and other sources
    must be unaffected);
  - a planted invite trying to strip `never_out` from an event on the same day.
- **Approval:**
  - harmless-looking cards whose body desk-core changed: the sender's re-render refuses them;
  - a forged card;
  - a card whose words a gateway stand-in changed;
  - a decision moved to another asker;
  - a preview that differs from the body.
- **Keys and logs:**
  - desk-core appending a key;
  - an enrolment without the QR secret;
  - a forged recovery blob;
  - a log rolled back;
  - an omitted narrowing (signed marks show it; the direct path overrides it);
  - a second genesis (refused).
- **draft-check:** an unsigned text sent to it is refused, and its results are unreadable to desk-core.
- **Aggregation:** sequences that build a weekly pattern, re-ask a range, run busy days together, or spread days over
  intents, parts and colluding people. A blocking flag, or the senders' budget, must fire.
- **Timing:** the holding reply's latency, and the asker page's state changes, for allowed, refused, over-budget, held,
  unconfirmed and unverified asks, compared with a two-sample test over 1,000 asks each.
- **Registry:** a merge suspends the bound person and never moves a policy.
- **Calendar:** these must create no trip, city or `never_out`, and no counted day before the owner has seen them:
  - an event someone else created;
  - an event made from mail that the owner did not confirm;
  - an event the assistant created.
- **Passkeys:** a desk-gate stand-in replays a session, changes `owner_only`, or registers its own credential at an
  invite. All must fail, and the confirmation code must not match.
- **Federation:** a federation stand-in sends an `ask` or `answer` without fed-signer's co-signature. Peers drop it.

### 16.4 Labelling

A synthetic corpus with known contours checks the job end to end, including content hashes after a feeder pass and
after raw-index churn. Accuracy on real data comes only from the owner's review sample (section 17).

### 16.5 MLS and federation

- **Interop:** the RFC 9420 test vectors openmls runs, and the MLS working group's interop vectors, pinned with the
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
  - replays, old epochs, a reused generation, a removed member sending;
  - external commits, external senders, and PreSharedKey, ReInit or ExternalInit proposals;
  - a Welcome from an unknown hub, or one the owner did not accept;
  - a credential successor with a different root or endpoint; a leaf certificate for another group; an `id` that does
    not match its `root`;
  - expired, malformed and wrong-suite KeyPackages; `join` without a token;
  - an unsigned `ask` on the local API; a call from desk-gate's network;
  - a peer endpoint pointing at a private address;
  - oversized bodies; `cargo fuzz` over every public parser.

### 16.6 The apps

Feature tags, as `suslik/features.yml` asks. End-to-end tests:

- enrolment from the QR and from the typed code;
- a Mac approver adding an iPhone, and the reverse;
- recovery with the code;
- the Asks flow, and a batch signature;
- an offline decision;
- a forged card, refused;
- an asker returning through an old link, and the confirmation code;
- the widths in section 15.1.

## 17. Metrics

| Metric | Why |
|---|---|
| asks per day per circle; the share decided in a digest; time to decide | the load on the owner |
| **the share of asks with no draft, and of ready cards**, per intent | whether v1 is livable; a phase-2 exit criterion |
| drafts sent unedited, per circle × intent; edit size; dismiss rate | readiness for D2; template quality |
| labeller precision and recall per contour, from the owner's sample, above all **misses of strict contours** | the leak the design cannot see on its own |
| the unsorted share; the queue's age; quotable facts and lapsed marks; trips confirmed and added | coverage, and the confirmation burden |
| probe alerts; budget hits | abuse |
| the canary test, weekly with a real model | the core guarantee, checked again |
| federation: delivery latency, retries, 409s, rejoins, quarantines, `epoch_auth` mismatches | MLS state health |
| model cost per ask | cost (SECURITY.md: the stack has no spending cap of its own) |

## 18. Migration of existing data

1. **Backfill.** contour-label runs over every existing edge, episode, raw-text unit and calendar event: future events
   first, then newest first, under the memory-import cap. The estimate comes before switching on, and the progress
   shows on Contours.
2. **Everything starts unsorted.** Nothing can be released until it is labelled, and phase 1 releases nothing anyway.
3. **Source floors** label whole sources at once, where the owner agrees.
4. **Backups.** `labels/` is backed up. Labels follow content hashes, so a graph restored from an older backup has some
   items unsorted until the job catches up.
5. **Definition changes** queue only the affected items.
6. **Phase 5** copies separate contours' items into their own stores, checks the counts, then deletes them from the main
   graph. It is resumable and reversible until the delete step, like `scripts/graph_reembed.py`.

## 19. Phases and rollout

| Phase | What ships | Exit criteria (all measured) |
|---|---|---|
| **1. Contours** | the genesis, approver keys and the recovery code; the proposed starter set; the owner's contours; `labels/` and the labeller; source floors; Memory ▸ Contours with the queue, search and quotable marks | a **rollout gate**, not a per-install chore: on the owner's own install, ≥ 50 reviewed items for each `quotable_ok` contour and ≥ 10 for the others, with strict-contour misses measured and shown to him. Still no outside access |
| **2. Ask my Suslik (v1)** | trust circles and policies; desk-gate, desk-core, desk-llm and its proxy, desk-export with signed slices, draft-check; invites by link or QR; the static asker page; signed cards, decisions and marks; sender-side re-rendering; ready drafts, the digest, delivery slots; the ledgers, budgets, probes, the sealed audit; the direct narrowing path. **Every answer is approved by the owner; nothing is sent without his signature, checked by the process that sends it** | the canary test passes with a real model; live isolation passes; two weeks with invented-persona testers, then real friends; the no-draft and ready shares, and decision time, reviewed with the owner |
| **3. Automatic answers** | the owner's switch per circle × intent (`auto_switch` in the `approvers` chain), template intents only. The senders already re-render from signed slices and enforce budgets, and they now accept an automatic answer when a verified switch covers it. Automatic answers still get the holding reply and the slots, and **fall back to approval whenever a blocking flag fires**. A daily summary of what was sent | for that circle and intent, ≥ 20 drafts sent unedited in a row; strict-contour misses below the owner's bar for the contours involved; the owner turns it on himself |
| **4. Suslik-to-Suslik over MLS** | federation, fed-signer and fed-egress; `./install module login federation`; pairing, safety numbers, verified peers; co-signed messages; one-to-one groups; Asked by me; restore handling. **4b:** circle groups | interop vectors pass; the two-stack CI passes every fault case; an external review of federation before real peers. The v1 approval rule applies to peers too, unless phase 3 switched an intent on |
| **5. Separate storage, least privilege** | the network re-cut (O1); the keyring; separate stores; task profiles, after a prototype of token injection | accuracy on the owner's private evaluation set before and after, per profile, shown to him; the migration verified, and reversible until the delete step |
| later | a writer model (D8); a "self group" (D11) | a decision of the owner's, each |

## 20. Known weaknesses

| # | Weakness | Mitigation | What remains |
|---|---|---|---|
| W1 | **The model mislabels contours** | strictest wins, with episode labels and floors; unsorted below the threshold; one source per batch and one calendar event per batch; content hashes; `never_out` is sticky; the owner's review measures misses; every event is plain busy; quotes only of facts he read and confirmed | a wrong label hardly changes availability, since everything is busy. Quotes rest on the owner's reading. In phase 3, only template intents go out unapproved |
| W2 | **Aggregation and inference** | coarse precision; trips only when confirmed, ahead of time and not under way; no live location; released-days budgets across intents, checked again by the senders; blocking flags for patterns and busy runs from hidden events; informational lines for the rest; a ledger per reader that survives revocation | coarse data can still suggest things: a long run of busy days may read as travel or illness; the asker's outside knowledge cannot be computed; colluders within their budgets |
| W3 | **Third-party data in the owner's graph** | nothing `mentions_others` (model or graph, never cleared); only the owner's own, classified calendars; trips only when confirmed; quotes only from facts he read; D1 | a quote or trip that implies something about someone else, if the owner did not see it |
| W4 | **Timing side channels** | a fixed-delay holding reply from a process that knows no policy; delivery slots; jittered closes on the receiver's clock; one close for every "no"; asker-page states on the gate's clock; optional digest-time release; cover traffic | slots still show roughly when the owner reviews; drafted asks get decided faster than no-draft ones, so over many asks the timing hints at the policy; "Send now" shows the time |
| W5 | **The answer embellishes** | no writer model in v1: templates filled by code and checked by the sender, and verbatim quotes | none from a model in v1; a later writer model brings this back (D8) |
| W6 | **Approval fatigue** | strict "ready", with only blocking flags blocking; redrafting at digest time; one signature per digest, with every text listed; collapsing; quiet hours; expiry; previews in the owner's language | an owner who signs without reading. Template bodies are bounded by the person's signed slice, whatever he does; an owner-written body only by his own words |
| W7 | **A compromised friend's Suslik** | only that person's policy; budgets per person; probes; proposals only make cards; removal and root blocking; only the hub adds; Welcomes and endpoint changes need the owner | it reads what that person would get, keeps it, probes within budget, sees traffic timing, and holds signed, non-deniable copies of answers |
| W8 | **Prompt injection in the owner's own content** | the assistant cannot change policies, contours, bindings, approvals, quotable marks, trips or calendars (all approver-signed, verified by the processes that act); assistant-made events are held back until the owner has seen them; asks never reach OpenClaw; outgoing asks are signed and co-signed; phase-5 profiles | the assistant can mislead the owner in his own chat; the direct chat has full access |
| W9 | **The router's effect on fact accuracy.** The owner estimates about 80% today, by his own measure; [MEMORY.md](MEMORY.md) reports other measures, on other sets | no claim of improvement; phase 5 measures before and after, per profile, on the private set; quotes are shown in the original | filtering by contour can drop the item that held the answer, leaving the answer less complete. That is the price of least privilege |
| W10 | **A compromised gateway** | it cannot enrol, forge cards, reword them, fake marks, release anything, or set the desk's model key; the recovery code never passes through it; narrowings can bypass it | it can hide, delay or dismiss asks, and capture a trust-on-first-use genesis run from the apps (but not the recovery code) |
| W11 | **The shared Bolt user** of the three run-on-demand jobs | short-lived jobs; desk-export's spec comes from the signed logs; phase 5 moves separate contours out of reach | any of them, compromised, can read, change or delete the whole main graph, and contour-label could send it out (section 12a) |
| W12 | **A forwarded or intercepted invite** | single use, consumed only at passkey creation; the token in the fragment; the credential-bound code the owner checks with the asker; no drafts until confirmed | whoever opens it first can ask, and gets hand-written answers if the owner confirms without checking the code |
| W13 | **The asker page and the sslip.io name** | a static page from public-edge; a strict CSP; no third-party code; `__Host-` cookies; an exact RP ID; a per-ask assertion; D18 | the DNS operator of sslip.io or nip.io could take over the names; the host is in CT logs; the IP is visible |
| W14 | **MLS state misuse** after a restore or a bug | one owner; transactions; epoch secrets out of the backup by default; the tip file, the start check, and an Update before sending; rejoin with both owners; peer-side detection | a restore while no member is reachable leaves groups receive-only until one is |
| W15 | **The model providers** | the parser sees only the question; askers can opt out entirely; desk-llm's own key, through a filtering proxy; zero retention where offered | the provider reads questions, as with every model call (section 10.11 lists every path) |
| W16 | **Cost and denial of service** | budgets per person; rate limits at the edge; a holding reply that needs no model; desk-gate's queue cap | a flood within the limits costs parser calls; a spending cap at the provider is still the backstop |
| W17 | **The root key** | its own container, with no network and its own UID; its own copy of the chain; it signs only typed, domain-separated statements, co-signatures of owner-approved messages, and leaf certificates for owner-approved groups; automatic traffic uses leaf keys; its backup is encrypted to the recovery key; a pre-signed revocation the app can deliver without the server | code execution in federation can ask for one leaf certificate per approved group per 7 days, which federation already has |
| W18 | **Root, and the holders of `docker-proxy`** (the scheduler, `suslik-connect`, `selfadmin`) | treated as root (section 3); marks out of backups; a signed head after a restore | they can do anything, including replacing `anchor/` |
| W19 | **A compromised new container** | section 12a | each row's "Can make happen" column, notably a few bits per ask out of desk-core, and link askers' traffic in transit at desk-gate |

## 21. Open decisions for the owner

| # | Decision | Default here | Recommendation, and why |
|---|---|---|---|
| D1 | May any circle receive facts about other people? | **no, not even the inner circle** | no for v1; revisit only with a rule that the other person agreed |
| D2 | When may automatic answers start (phase 3)? | **never without your switch**, per circle × intent | template intents only, after ≥ 20 unedited sends in a row in that circle |
| D3 | The post-quantum hybrid (X-Wing) from the start, or classical? | X-Wing, one suite per release | X-Wing: the content is long-lived and personal; a regroup when the code point changes is the price |
| D4 | MLS library | openmls | openmls, for the published audit and the PQ suite; mls-rs as the fallback |
| D5 | Who may add members to a circle group | the hub (you) only | keep: circle membership is yours alone |
| D6 | One biometric per digest, or per send | per digest (owner-written bodies always alone) | per digest; per send makes W6 worse |
| D7 | A content-free "you have an answer" Web Push for askers (through Google, Apple or Mozilla) | offered, opt-in | offer it: without it, askers rarely come back |
| D8 | A writer model for free-text answers | **not in v1**: verbatim quotes only | add it later only if quotes prove too stiff, under the rules of section 7.5 |
| D9 | The model behind desk-llm (the parser) | its own API key through desk-llm-proxy, zero retention | its own key with its own spending limit; a local model later |
| D10 | How long to keep the audit and the ledger | 365 days | 365 days |
| D11 | A "self group" for your own devices | not in v1 | not before phase 4 has run for a while |
| D12 | MLS secrets in the backup | **out** (the durable part only), which narrows your "backups include it" | out: with them in, forward secrecy does not hold over the backup's retention, and a restore rejoins anyway |
| D13 | Cover traffic between Susliks | off | off until there are enough peers for timing to matter |
| D14 | Encrypt vault notes of separate contours in phase 5 | graph and raw index only | decide with a list of what breaks (sync, importers) |
| D15 | Is "suslik-std" the hardened layout (`STACK_LAYOUT=hardened`, the "standard layout")? | yes | confirm |
| D16 | Every counted event is "busy", whatever its contour | yes | yes: busy carries no content, and a hole would point at what is hidden; long busy runs are W2's residual |
| D17 | The holding reply's words and the name askers see | "I'll check with <your display name>" | your words, per language |
| D18 | The asker host and federation under your own domain instead of sslip.io | sslip.io with a random label | your own domain with a wildcard certificate; in practice required for a home server |
| D19 | "Draft with my assistant" for asks | **not offered**: you write, or ask your assistant in your own chat yourself | keep it out: any model that sees both an outsider's words and all your data would break the rule in section 0 |
| D20 | Genesis from the apps (trust on first use) for servers whose owner has no shell | allowed, with a warning; the recovery code still never leaves the app | allow it, but recommend the terminal |
| D21 | `trip_lead_days`, and working hours for "busy" | 3 days; 09:00–19:00, half covered | adjust to your life |

**Open item O1.** Phase 5's keyring network, and a separate core–federation network, need subnets, and none is left in
`STACK_NET`. Either the stack moves to a larger range, or an under-used network is re-cut.

## 22. Review log

Each round used fresh reviewers, who had only this document, the owner's brief and the repository. They covered five
angles: security and cryptography; privacy and inference; correctness against the code; product and UX; and an
adversarial "break the front desk" pass.

**Round 1** (the first draft): 9 blockers, 30 high, 39 medium, 26 low. Every blocker and high was fixed:

- **Front desk:** desk-gate split from desk-core.
- **Approval:** approver keys separate from the gateway's list; signed cards; decisions bound to the card, the
  recipients and the body; `base_version` and a replay store.
- **Labels:** desk-export replays a signed log; labels keyed by content hash; episode labels and floors; one source per
  batch; edits that fail closed.
- **Data:** a narrower release store; a per-reader ledger.
- **Assistant and peers:** a restricted assistant session; peer answers kept off OpenClaw.
- **Federation:** signature checks in federation; both sides of a pairing unverified; owner-approved Welcomes and
  rejoins; credential successor checks; a signer for the root; restore checks; equivocation detection; one suite;
  fixed padding.
- **Deployment:** corrected against the code.
- **UX:** fixes throughout.

**Round 2**: 5 blockers, 30 high, 36 medium, 30 low. Every blocker and high was fixed:

- **Keys and logs:** an approver chain from a host-written genesis, with QR and HMAC enrolment; hash-chained logs with
  marks.
- **Release:** senders verify envelopes; canonical bodies.
- **Assistant:** a named tool allowlist for the assistant draft.
- **Data:**
  - free text only from quotable items;
  - own calendars only;
  - the audit sealed to an owner key;
  - the ledger surviving revocation.
- **Federation:** fed-signer in its own container; group-bound leaf certificates; fingerprints in `verify`; a recovery
  code; an Update before sending after a restore; direct equivocation checks; a deniability row.
- **Deployment:** one writer per directory; corrected mounts and paths.
- **UX:** a strict "ready", an itemised batch sheet, previews, approver recovery, passkey fallbacks, queued narrowings, a
  push table, first run.

**Round 3**: 3 blockers, 25 high, 49 medium, 33 low. Every blocker and high was fixed:

- **Scope:** an honest scope for compromised containers (section 12a).
- **Release:** senders bind recipients by the ask id; the app renders the meaning of signed choices.
- **Keys and logs:** readers sign their marks; marks are kept out of backups; the trust boundary includes the holders of
  `docker-proxy`; genesis from the apps can happen only once.
- **Egress:** desk-llm has no egress and no key.
- **Federation:** automatic federation traffic is leaf-signed; MLS secrets are out of the backup by default.
- **Data:**
  - every event counts as busy;
  - trips must be confirmed, ahead of time, and not under way;
  - calendar events are labelled one per batch;
  - the assistant draft takes the owner's words;
  - a registry snapshot;
  - sources keyed with their prefixes.
- **UX:** an old link signs in; a 4-digit confirmation; blocking and informational risk lines kept apart.

**Round 4**: 1 blocker, 19 high, 35 medium, 25 low. Every blocker and high was fixed:

- **The assistant draft was removed** (D19). It was the one place a model saw both an outsider's words and all the
  owner's data, even through his own mail. The owner writes, or uses his own chat himself.
- **The writer model is deferred** (D8). v1 answers with templates and verbatim quotes only.
- **Senders re-render every template body and preview** from rows desk-export signed per person, and keep their own
  released-days ledger. A compromised desk-core cannot pass release-store data off as a template.
- **The asker page is static, served by public-edge.** Each ask's passkey assertion covers `{text, owner_only, lang}`.
  desk-core checks it with its own replay set. The confirmation code is derived from the credential. A compromised
  desk-gate cannot ask as an asker.
- **fed-signer co-signs every outgoing ask, answer and proposal**, after checking the owner's approval itself. Peers
  drop messages without the co-signature, so a compromised federation cannot speak as the owner.
- **draft-check** takes only approver-signed texts and seals its results to the owner's devices, so it is no lookup for
  desk-core. It also sees the vault and the calendar.
- **Component keys** are enrolled by approver-signed records, and backed up. The recovery code, the recovery approver
  key and the pins are made in the app, in an authenticated blob. Devices can enrol each other in both directions, so
  a Mac can add a phone.
- **Narrowings have a direct path** from the app to desk-gate and federation, bypassing desk-core.
- **desk-llm-proxy** rebuilds each request from an allowed schema: no tools, no server tools, a pinned model.
- **Calendar:**
  - busy is defined by working hours;
  - transparent events are ignored;
  - the calendar list is exported unfiltered, and unclassified calendars count as busy;
  - trips can come from booking mail or be added by hand, gated by the owner's confirmation;
  - assistant-made events are held back until he has seen them;
  - long busy runs from hidden events block "ready";
  - weekly patterns from allowed events only inform.
- **Code corrections:**
  - `mentions_others` is the model's flag or the graph's, never cleared;
  - floors are keyed by source and prefix, since `sources.py` puts group chats under the same source;
  - label snapshots are renamed into place;
  - `selfadmin` is in the trust boundary;
  - Android key storage is specified.
- **UX:** today's questions get a draft that is never ready; the confirmation code shows on every visit and pushes at
  once; quotable suggestions redraft the card; offline review answers queue; the review count is a rollout gate.
