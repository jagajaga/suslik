# Circles: contours, trust circles, the front desk and Suslik-to-Suslik

**Status: design, not built.** Written for the owner's review. Nothing here exists in the code yet unless a sentence
says "today". Paths in backticks that name files of this repository exist now. New directories (top-level ones such
as `frontdesk/`, and runtime ones under `DATA_DIR`) are in backticks too, and are always called new or proposed; new
files inside existing directories are named in plain text. Every person, place and company in the examples is invented.

## 0. Summary

People outside should be able to ask the owner's Suslik a question and get an answer that fits how much the owner
trusts them, without the owner being reachable at that moment. For example, Dana asks "what is Alex doing in
January?".

A friend's objection shapes the whole design: "any AI with access to data can sooner or later be talked into giving
it away". So nothing here relies on a model refusing. The rule:

**Every model that reads an asker's or a peer's words on the front-desk path holds no more of the owner's data than
that outsider may receive. Its output reaches the outsider only through deterministic code. In v1 it reaches the
outsider only as text the owner signs.**

One model outside that path also reads others' words: contour-label, which labels chats and mail together with the
owner's contour names. Its output is a closed schema of labels that only ever add strictness above a source floor, and
it never reaches an outsider (W1, W8).

Separate containers, deterministic code, and signatures checked by the processes that send enforce this. Prompts do
not. The front desk never puts an outsider's words in front of the owner's main assistant. (People's ordinary
messages, mail and invitations still reach it, as today: W8.)

A second threat is different: code execution inside one of the new containers. Section 12a states what that buys an
attacker. The design limits it, and does not claim it buys nothing.

| Part | What it is |
|---|---|
| **Contours** | the owner's own sensitivity labels on his data. Suslik proposes a starter set from his own data; he edits, merges, splits or deletes it. Every fact gets one or more labels, and the strictest wins |
| **Trust circles** | groups of people the owner sets. Each has a policy: which contours, which kinds of question, how precise an answer may be |
| **Front desk** | the only thing outsiders talk to. It has three parts: a public **desk gate**, which relays and checks what is sent; an internal **desk core**, which holds the policy and reads only a pre-filtered *release store*; and one model with no data access, which turns a question into closed intents. Answers are templates filled by code, or quotes of statements the owner marked quotable |
| **Approval (v1)** | in v1, **every** answer is a draft the owner approves (Send, Edit, Deny) before anything leaves. Send is signed by an approver key on his device. Approvals can widen a person's policy, so later drafts come ready, but nothing is sent unsigned. Answering without approval is a later phase, switched on by the owner per circle and kind of question |
| **Suslik-to-Suslik** | **MLS (RFC 9420)** between servers. A one-to-one link is a 2-member group; a circle can be a larger group. Each group's *hub* is the Suslik that created it, after the IETF MIMI drafts |
| **Phases** | (1) contours and a review page; (2) "Ask my Suslik" by link or QR, every answer approved; (3) automatic answers by the owner's switch; (4) Suslik-to-Suslik over MLS; (5) per-contour keys and separate storage, and least privilege for the owner's own agent |

## 1. Goals, non-goals, rules

**Goals**

- An outsider can ask and get an answer that fits his circle. In v1 the owner approves every answer.
- What leaves the server is bounded by code, keys and mounts the owner can check, never by a model behaving well.
- Contours are personal. No code assumes a list of contours, their names, their number or their order.
- Suslik-to-Suslik needs no central server and survives either side being offline.

**Non-goals**

- **Answering about other people.** What the system releases by itself (templates and quotes) is **about the owner
  only**, for every circle, the inner one included (D1). A body the owner writes himself is his own words. draft-check
  holds it if it seems to name someone else, but whatever he finally signs is his choice.
- **Hiding anything from root**, or from the services that are root-equivalent on this stack (section 3, "Trust
  boundary").
- **Making extracted facts more accurate.** W9 says how to measure this design's effect on accuracy; no improvement is
  claimed.

**Rules carried over**

- **No vocabularies** ([NO_VOCABULARIES.md](NO_VOCABULARIES.md)).
  - Code never matches contour names or question words, and no list of contour names ships in code or in settings.
  - The starter set is proposed by a model from the owner's own data; the prompt explains what a contour is, and
    prompts are allowed.
  - The labeller gets the owner's names and descriptions. Giving a model category names is what
    `suslik/src/memory-gate.js` does today; adding descriptions is new here.
  - Intent and precision ids are protocol identifiers.
  - Where a host list is needed (the Web Push services), it is a setting, not code.
  - draft-check uses the owner's own corpus statistics, not a word list.
- **Thin clients.**
  - The server writes the words the apps show.
  - Dates go out as epoch fields beside placeholders, never formatted into a sentence (`tests/test_ui_words.py`,
    `suslik/test/ui-words.test.js`).
  - The apps stay offline-first: the cached copy first, then a refresh.
  - Section 15.2 lists the deliberate exceptions: words and checks that the gateway and desk-core must not be able to
    change.
- **Every app has every feature** (`suslik/features.yml`), or the gap has a deferred issue.

## 2. Terms

| Term | Meaning |
|---|---|
| owner | the person whose Suslik it is |
| asker | someone outside who asks: a person with a link the owner sent, or another Suslik. Bound to a *person* by an owner-signed record |
| contour | one of the owner's sensitivity labels: an id plus his own name, description and flags |
| item | something that can carry contours: a graph fact (`RELATES_TO` edge), an episode (`Episodic`), a raw-text unit, a calendar event |
| statement | a sentence the owner writes himself and marks as something he is happy to tell people, for chosen circles or people: his own "things you may know about me" |
| quotable | a statement, or a graph fact the owner read and marked, for the circles or people he confirmed, bound to its content hash. The only free text that can be released by itself |
| trust circle | an owner-set group of people with one policy. In code `trust_circle`, never `circle` |
| policy | per circle, plus per-person widenings: allowed contours, allowed intents, a precision level per intent |
| intent | a value of the closed schema the parser outputs (section 6.3) |
| release store | the only owner data the desk core reads: day states, confirmed trips and quotable texts (section 7.4) |
| slice | the release-store rows one person may receive, signed (day rows and trips by the day signer, quote rows by desk-export) with freshness, so the sending process can check a body. Wording and budgets are never part of it: senders read them from `log/release/` |
| approver key | a device key whose enrolment chains back to the genesis in `anchor/`. It signs decisions and changes |
| component key | the key of a new component that signs something: desk-core (cards, the audit head), desk-gate, desk-export, the day signer, desk-llm-proxy, draft-check, contour-label, graph-tools and calendar-horizon (their marks), federation and fed-signer. Its fingerprint reaches the owner's app only by the host terminal, or in the genesis bundle |
| signed logs | four hash chains of owner-signed records: `approvers`, `askers`, `release` (what senders need) and `changes` (everything else) |
| hub | the Suslik that created an MLS group; it orders commits and relays messages |

**Naming clashes**

- graph-tools already has "circles": groups of people found by Louvain clustering. They are `circles` in
  `graph-tools/engine.py` and the `circles` MCP tool in `graph-tools/server.py`, with names in the gateway's
  `suslik/src/circle-names.js`. These *detected social circles* can be suggestions for trust circles, and are never
  the same object.
- [modules/suslik.md](modules/suslik.md) uses "front door" for an outside auth gateway. The front desk is unrelated.

## 3. What exists today

Checked against `main` at commit `313af30d` (after the setup rework of #92 and #93).

| Today | Where | Used here |
|---|---|---|
| One owner account (`users.role='owner'`, id 1) and test accounts; no guest principal | `suslik/src/auth.js`, `suslik/src/server.js` | askers are a new principal, outside the gateway's `users` and `devices` |
| Pairing by one-time code and QR; `/pair` is a landing page that hands over to `suslik://pair`. An ordinary code lasts 15 minutes; the code on the setup page's done screen lasts a day, and its 15 minutes start only when the first device pairs | `suslik/src/pairing.js`, `suslik/src/pair-page.js` | the invite and peer-pairing link patterns |
| The setup page (since #92 and #93): Claude sign-in comes first; a "Connect your services" step sends key services' keys in a late round **straight from the browser to the new server**, through the Lean-proven gate, never through the gateway; services that need the phone become Inbox items (`suslik/src/setup-notices.js`); Google gets a one-time link that the setup driver publishes in the setup status (`connect_links`, `suslik/src/setup-links.js`). The Linux command reports the machine's address back through ntfy.sh, HMAC-signed with the setup code, and takes `--public-ip ADDR` (named `<prefix>-<ip>.sslip.io`) or `--public-name NAME` (the owner's own name) | `setup/src/`, `setup/gate/`, `scripts/setup_boot.py`, `scripts/setup.sh.in` | the setup page is a channel to a fresh server that bypasses the gateway (except the Google link, which the gateway serves); the circles genesis does not use it in v1, but D20 names it as the better path. `--public-name` is how a server gets the owner's own name at install time (D18) |
| Step-up signed requests: a P-256 key the OS releases after a biometric or passcode check; nonces in memory, valid 5 minutes. **Without the web secrets panel, the gateway itself holds the device list and the TOTP secret** (`LocalPanel`; with the panel, `PanelClient`) | `suslik/src/secrets.js`, `suslik/src/connect.js`, `suslik/src/main.js`, [API.md "Step-up"](../suslik/docs/API.md#step-up-one-device-key-a-fresh-confirmation-for-every-change) | the same OS facility for a **separate approver key**. The gateway's list cannot authorise anything that leaves |
| Cards: an answer flows back into the chat's OpenClaw session as a prompt | `suslik/src/cards.js` (`answerPrompt`), `suslik/openclaw-plugin/suslik-cards/index.js` | **not** used for asks (section 8.1) |
| Payments: the owner approves through a `confirm` card; selfadmin reads the gateway's SQLite read-only to check the tap | `selfadmin/payments.py` | precedent for "the executor checks the approval itself" (as a pattern: in the hardened layout selfadmin does not mount the gateway's database, so that check fails closed there) |
| The inbox: items come from the bot listener and the gateway's internal `notify` path (connections, add-ons, and since #93 the setup notices, which resend a minute later when the limit refuses them, and the periodic backup reminders), under one per-user limit (6 a minute, 40 an hour), and every item is pushed as `{kind: 'inbox'}`. Targets are checked by `TARGET` | `suslik/src/inbox.js`, `suslik/src/server.js`, `suslik/src/main.js` | `asks` items get their own limit, outside the shared count; delivery branches on the item kind; a new `suslik://asks` target |
| Content-free push (FCM, APNs). APNs alerts only for `message` and `test`; other kinds are silent | `suslik/src/push.js` | a new kind `asks`, with an alert branch, that opens Asks directly |
| The Telegram mirror copies every owner chat | `suslik/src/telegram-mirror.js` | asks never reach it: they are not chats |
| The memory gate: a model judges whether a save is sensitive, failing closed | `suslik/src/memory-gate.js` | the labeller's pattern |
| `before_tool_call` hooks block tools per session. MCP tools arrive prefixed (`graph-tools__ask`). Whether OpenClaw lets a hook rewrite parameters is not shown here | `suslik/openclaw-plugin/suslik-cards/index.js`, `openclaw/openclaw.template.json` | phase-5 task profiles (section 12b) |
| Memgraph Community: no roles, no label-based access, one database, **one Bolt user for every graph service** (`x-graph-env`). Any holder can read, change or delete the graph | [MEMGRAPH.md](MEMGRAPH.md), `graphiti/memgraph/graphiti_memgraph/driver.py`, `stack/compose.yml` | the front desk never gets the Bolt user; run-on-demand jobs do (section 12a) |
| graphiti-core saves episodes with a literal property map, so extra `Episodic` properties are lost; edges keep our own (`past_by`, `date_ok`) | graphiti-core's episode save query; `graph-tools/past_plans.py` | labels live in a side store, keyed by content |
| Raw-text units are numbered rows, rebuilt when a file changes, in a volume only graph-tools mounts | `graph-tools/rawindex.py`, `stack/compose.yml` | labels keyed by path, unit and hash |
| graph-tools is on `graph` and `suslik`, so the assistant reaches it too. `ask`, `about`, `recall` and `vault_search` read and call only the embedder. Its HTTP routes have no auth; the gateway gates them owner-only | `graph-tools/server.py`, `graph-tools/graphs_api.py`, `suslik/src/graphs.js` | new owner routes there take a gateway bearer (section 5.6) |
| Sources and prefixes: `telegram` (`tg_`, `tgchat_`), `whatsapp` (`wa_`, `wachat_`), `gmail_`, `meetings`, `location`, `cx_…`. Notes (`notes_`) come from the vault platform description; `main` is graphiti's default group | `scripts/sources.py`, `connectors/platform/vault/connector.json` | floors keyed by source **and** prefix, so group chats get their own |
| `canonical_id` (`owner`, `person:<id>`, `name:<key>`) and `person_id`. Other people's single-word given names get neither, and feeders pass no entity types | `graph-tools/identity.py`, `graph-tools/link_people.py`, `graphiti-feeder/feeder.py` | the graph's "about someone else" signal can only add strictness |
| The people registry: SQLite in WAL mode under `OPENCLAW_CONFIG_DIR`, written by the assistant's skill, by meeting-sync, by graph-tools and by `link-people`'s spelling step, and merging on its own. A read-only mount fails | `openclaw/skills/people-registry/people_registry.py`, `graph-tools/people_link.py` | the front desk keeps its own bindings; `link-people` publishes a snapshot |
| Calendar: an hourly export of every non-generated calendar of every account; `data/calendar-upcoming.jsonl` (7 days, fixed path) carries `self_response`; calendars are named by display name. The Events API returns `eventType` and `transparency`, but they are not exported | `scripts/calendar-export.py` | new fields and an output flag (section 7.4) |
| The assistant mounts the vault read-write (only `Telegram/` read-only). `google-actions` creates calendar events for it (`build_event_body`), and its `gmail_call` can make raw calendar writes when `GOOGLE_ACTIONS_INVITES=on`. With `GATEWAY_GOOGLE_ACTIONS=on` the assistant holds the tokens itself | `stack/compose.yml`, `openclaw/skills/google-actions/gactions.py`, `openclaw/skills/google-actions/sidecar.py` | no folder proves who wrote a note; in circles mode the assistant's calendar writes are tagged and held back (section 7.4) |
| `cx-egress` grants hosts per run, with a per-run token, through its control socket | `stack/cxegress/proxy.py` | desk-egress needs a new static mode |
| The hardened layout, also called the "standard layout": split internal networks, per-service secrets, `cap_drop`, `no-new-privileges`. One subnet per network in `STACK_NET`; `.224/27` is free | [PACKAGING.md §7](PACKAGING.md#7-the-stack-one-compose-project-hardened-by-default), `scripts/stack-init.py`, `tests/test_stack.py` | four new /29 networks (section 13) |
| The public edge: `public_caddyfile` renders `stack/public/Caddyfile.tmpl` with an empty module set and one site, only when module `suslik` is on; `scripts/setup_boot.py` renders a setup-mode variant. `switch_now` starts only the services it adds, and generates per-install values such as `UPLOAD_TOKEN` | `scripts/stack-init.py`, `scripts/setup_boot.py`, `scripts/connector.py` | a module set, a second site, a force-recreate of the edge (section 13) |
| `./install module add` re-runs setup on a second call and answers nothing without a terminal; interactive sign-ins use `./install module login NAME`. suslik-connect routes include `/v1/logins/<conn>` | `scripts/installer.py`, `scripts/connector.py` | enrolment is `module login circles`, from the host, or as a new kind of `circles` login from the apps (today's logins are connection and module sign-ins; writing an anchor is new behaviour) |
| The web secrets panel accepts any upper-case key name | `secrets-panel/app.py` | it gains a refusal for `DESK_LLM_API_KEY` |
| Backups follow each platform description's `backup` block, by path; databases are copied whole with the online backup API | `connectors/platform/*/connector.json`, `scripts/backup.py`, [modules/backup.md](modules/backup.md) | MLS secrets live in a file of their own, so they can be excluded (section 10.10) |
| Owner modules can hide MCP tools (`hideTools`) | [modules/owner-modules.md](modules/owner-modules.md) | precedent for per-task tool limits |

**"suslik-std".** The brief asks for the hardened "suslik-std" layout. The name is nowhere in the repository. This spec
takes it to be the hardened layout (`STACK_LAYOUT=hardened`): the repository's "standard layout", and the only one
`./install` makes. D15 asks the owner to confirm.

**Trust boundary.** These are treated as root:

- root on the host;
- the three holders of `docker-proxy`: the scheduler, `suslik-connect`, and `selfadmin` (gated by its approval: the
  owner's TOTP, or a session where configured);
- **public-edge**, the existing Caddy that terminates all public TLS, and any outside TLS terminator in front of it
  (`SUSLIK_TLS=external`);
- **the `backup` container**, which runs as `PUID` with `DATA_DIR` mounted and egress, so it can read every component
  key, `mls-secrets/` and `desk-open/`. "Not backed up" is an exclude list, not access control.

The `docker-proxy` holders mount the checkout or `DATA_DIR` read-write and can start containers ([SECURITY.md "The
scheduler"](SECURITY.md#the-scheduler): "a job can still do anything to this installation"). public-edge sees every
public request in clear and serves the asker page, so a compromised public-edge can phish askers. It is listed in
section 12a, though nothing in this design narrows it.

The design defends against outsiders, the models, the assistant and anything injected into it, the gateway, and the
new containers, each as far as section 12a says. The assistant does not mount `DATA_DIR`.

## 4. Architecture

```mermaid
flowchart LR
  web["asker's browser"] -->|HTTPS, asker host| pe["public-edge<br/>(serves the asker page)"]
  peer["friend's Suslik"] -->|HTTPS /federation/v1| pe
  pe -->|/v1 API| gate["desk-gate<br/>(sessions, release check)"]
  pe --> fed["federation<br/>(MLS, Rust)"]
  fed --- sig["fed-signer<br/>(root key, no network)"]
  fed --> egr["desk-egress"]
  gate --> egr
  gate <--> core["desk-core<br/>(policy, cards, ledger)"]
  fed <--> core
  core <--> llm["desk-llm<br/>(parser; no data, no key)"]
  llm --> lp["desk-llm-proxy<br/>(checks, adds the key)"]
  lp --> mp["model provider"]
  core --- rs[("release store<br/>read-only")]
  ex["desk-export<br/>(run on demand)"] -->|writes| rs
  ex --> mg[("Memgraph")]
  lab["contour-label<br/>(run on demand)"] --> mg
  sg["suslik-gateway"] <-->|signed cards and decisions| core
  apps["owner's apps"] --> sg
```

| Component | Code (new) | Runs as | Networks | Holds and mounts (read-only unless noted) |
|---|---|---|---|---|
| **contour-label** | a feeder-style job beside `graphiti-feeder/` | run-on-demand, profile `feeder` | `graph`, `egress` | Bolt and the extraction key, as the feeders have. Reads the vault, `calendar/`, `registry/`, `log/` and `anchor/`. Publishes `labels/` |
| **draft-check** | `frontdesk/`, check entry point | run-on-demand, profile `jobs`; no model, no egress | `graph` | Bolt, its component key. Reads `labels/`, the vault, `calendar/`, `registry/`, `check-in/`, `log/approvers/`, `pub/` and `anchor/`. Writes `check-out/`: signed verdicts, sealed to the approver devices |
| **desk-export** | `frontdesk/`, export entry point | run-on-demand, profile `jobs` | `graph` | Bolt, its component key. Reads the vault, `registry/`, `labels/`, `log/` and `anchor/`. Writes the quote rows of `release/`, and `release-head/` |
| **day signer** | `frontdesk/`, day entry point | long-running service, module `circles` | **none** | its component key. Reads `calendar/` (the scheduler's raw fetch), `labels/`, `log/`, `anchor/` and, in phase 3, desk-core's `check-in/auto/`. Writes `days/`: the signed day table, trips and flag statements, which desk-core reads as part of the release store, and in phase 3 `days/auto/`, its signature on each automatic answer it rendered itself |
| **desk-gate** | `frontdesk/`, gate entry point | service, module `circles` | `desk-public`, `desk-core` | Writes `queue/`: asks and answers until `ask_ttl`, passkey public keys, push subscriptions, its released-dates ledger. Reads `anchor/`, `pub/`, `log/approvers/`, `log/askers/`, `log/release/` (which also holds the owner's display name), the two signed export heads `release-head/` and `days-head/` (read-only; sequence numbers, log heads and validity times, nothing about people), and the image's templates. **No release store, no `circles.db`, no `changes` log, no other names** |
| **desk-core** | `frontdesk/`, core entry point | service, module `circles` | `desk`, `desk-core`, `desk-llm` | Writes `core/` (`circles.db`), `desk-open/` (open asks' clear text, not backed up), all of `log/`, and `check-in/`. Reads `release/`, `days/`, `check-out/`, `digest/` (to relay), `marks/` (to relay) and `anchor/` |
| **desk-llm** | `frontdesk/`, parser entry point | service, module `circles`; a fresh worker process per request | `desk-llm` only | no database and **no provider key**; one read-only mount, a directory holding only its bearer for desk-llm-proxy |
| **desk-llm-proxy** | `frontdesk/`, proxy entry point | service, module `circles` | `desk-llm` | the model API key, its component key. Reads `anchor/`, `log/approvers/` and `log/askers/`. Accepts only desk-llm's bearer. It builds each provider request itself: one of three system prompts pinned by hash in its image (parse, and two independent translations), exactly one user message byte-equal to a text that carries a valid asker assertion, peer co-signature, or owner signature (for previews), the pinned model and fixed limits, and nothing else. It adds a fixed-format preamble it builds itself: today's date from its own clock, `tz` and `lang` from the signed
ask, and the owner's language from a signed `log/release/` record; any such field supplied by desk-core is refused. It
refuses `owner_only` asks, allows at most one parse and two translations per signed ask, keeping only hashes of the asks it has served, pruned
at `ask_ttl`, and signs the schema-checked parse, bound to the text's hash, the asker and their device. Its only way out is desk-egress, to the provider's host |
| **federation** | `federation/` (Rust, openmls) | service, module `federation` (phase 4) | `desk-public`, `desk` | MLS state, in two files (section 10.10). Reads `anchor/`, `log/approvers/`, `log/askers/`, `log/release/` and `release-head/`. Outbound only through desk-egress |
| **fed-signer** | `federation/`, signer entry point | service, module `federation` | **none** (`network_mode: none`); a Unix socket on a volume shared with federation | the root key, under a UID of its own. Reads `anchor/`, `log/approvers/`, `log/askers/`, `log/release/`, `release-head/` and the image's templates. Keeps its own mark |
| **desk-egress** | a new static mode of `stack/cxegress/proxy.py` | service, module `circles` | `desk-public`, `desk-llm`, `egress` | one bearer per client. desk-llm-proxy may reach only the model provider's API host; desk-gate only the Web Push hosts named in a setting; federation any public host on 443. Checks the address after DNS resolution and pins it; refuses private, loopback, link-local, CGNAT (`100.64/10`), IPv6 unique-local and IPv4-mapped addresses, the stack's own addresses and the server's public IP |
| **keyring** (phase 5) | `keyring/` | service | its own network (O1) | per-contour key-encryption keys (section 11) |

**Directories.** Under `DATA_DIR/circles/`, every directory has **one writer**, and directories (never single files) are
mounted. Every SQLite file that other services read is written in rollback-journal mode and renamed into place, and is
never modified afterwards. Readers open it immutable, check the path's inode, and reopen when it changes.

| Directory | Writer | Backed up |
|---|---|---|
| `anchor/` | `./install module login circles` on the host, or, once, the `circles` login route of suslik-connect | yes |
| `log/approvers/`, `log/askers/`, `log/release/`, `log/changes/` | desk-core. The chains hold records and hashes; free text (statements, names, trips) lives in `log/content/` | yes |
| `log/content/` | desk-core: the texts the records point to by hash, deleted when their record is superseded or past `audit_days` | yes |
| `core/` | desk-core | yes |
| `desk-open/` | desk-core: open asks' question and draft, deleted once the answer is delivered, the ask closes, or `ask_ttl` passes | no |
| `check-in/` | desk-core, which deletes each text once it has read the verdict. In phase 3, `check-in/auto/` holds the automatic answers the day signer co-signs | no |
| `check-out/` | draft-check | no |
| `release/`, `release-head/` | desk-export | no (rebuilt) |
| `days/`, `days-head/` | the day signer; in phase 3 `days/auto/` holds its signatures on automatic answers | no (rebuilt) |
| `day-signer/` | the day signer's own state: the automatic-answer ledger (budgets and replay), the versions it has seen, and its export sequence, which must never go backwards | yes |
| `desk-export/` | desk-export's own state: its export and digest sequence counters, which must never go backwards | yes |
| `devices/` | desk-core: each approver device's key-agreement public key and the wrapped audit keys, beside the `approvers` chain that commits to them by hash. Served only to the owner's devices; desk-gate never mounts it | yes |
| `llm-proxy/` | desk-llm-proxy: hashes of the texts it has parsed, kept for `ask_ttl` and pruned after, so a replayed assertion is refused. When it starts with no record, as after a restore, it refuses every assertion older than its own start | no |
| `labels/` | contour-label: a snapshot published after each run | yes |
| `calendar/` | the scheduler's raw calendar fetch (`calendar-horizon`), read only by the day signer, contour-label and draft-check | no |
| `registry/` | a new run-on-demand service in the `jobs` profile, run as a step of `link-people`, with the registry mounted: merges, splits and folded names. Not graph-tools, which the assistant reaches | no |
| `queue/` | desk-gate | no |
| `digest/export/`, `digest/horizon/` | desk-export and the day signer respectively: the calendar and trip questions, sealed to the approver devices | no |
| `log/names/` | desk-core: a names-only snapshot for graph-tools | no |
| `mls-durable/`, `mls-secrets/` | federation (section 10.10) | the first only |
| the tip file | federation | no |
| fed-signer's key volume, the signer socket volume | fed-signer | no |
| `keys/<component>/` | each component, for its own key. Not backed up, except fed-signer's encrypted root key: after a restore, components make new keys, which are enrolled again through the host terminal (or trust on first use) | only fed-signer's encrypted root key |
| `pub/<component>/` | each component, publishing its public key | yes |
| `marks/<reader>/` | each reader of the logs, for its high-water mark | **no** |

**The gateway** gains owner routes that proxy to desk-core, the way `suslik/src/meetings-proxy.js` proxies the meetings
server: owner only, behind `requireDevice`. The assistant holds the bot-listener secret, not a device token, so it
cannot use those routes; a test pins this. The gateway holds no release store, sees no MLS state, and cannot approve,
enrol or forge a card.

## 5. Contours (personal to each owner)

### 5.1 Data model

Definitions live in `circles.db`. Every change is a record in the `changes` log (section 8.2).

```
contour(
  id TEXT PRIMARY KEY,            -- "ct_" + 8 random base32 chars; never shown, never derived from a name
  name TEXT, description TEXT,    -- the owner's words, in his languages
  rank INTEGER,                   -- strictness order, for storage placement in phase 5; hidden in the apps until then
  never_out INTEGER,              -- 1 = no content is ever released; its events count only as busy
  quotable_ok INTEGER,            -- 1 = facts of this contour may be marked quotable; default 0
  separate_storage INTEGER,       -- phase 5
  version INTEGER,                -- goes up when the description changes, not the name
  created_at, updated_at, deleted_at)
statement(id, text, contours, receivers, created_at)   -- the owner's own "things you may know about me"; he picks
                                                       -- the contours when saving (the labeller may suggest one)
```

Two pseudo-contours are known to code by role, not by name. **No content of an item in either is ever released, under
any policy.**

- **unsorted:** no label row; an empty label set; a label below the threshold, from an older definition version, or
  whose content hash no longer matches. An item that carried a since-deleted contour is unsorted too.
- **mentions-others:** the item is about, or names, someone other than the owner. While D1 is "no", no override can
  clear it.

There is no "not sensitive" state. The owner gives such items one of his own contours (for example one he calls "anyone
may know"), and a policy allows it like any other.

Contour names and descriptions are sensitive in themselves, so the starter-set prompt asks for generic descriptions.
Section 12a lists where they are visible.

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

- **Effective contours.** For an edge: its own labels, plus the labels of every episode in its `episodes` list, plus
  the floor of each episode's source. The strictest wins: an item is releasable only if every effective contour is
  allowed. A calendar event's effective contours follow the same rule, and the trips built from it carry them.
- **`states_detail`** is the model's flag for "states an exact time, place or routine". It is shown when the owner
  decides on a quotable mark.
- **Owner overrides** come from the `changes` log and replace model labels for that item and hash. They cannot go
  below a floor unless the owner changes the floor, and they cannot clear `mentions_others` (D1).
- **`never_out` is sticky.** Lowering a label away from a `never_out` contour always needs the owner's review.
- **A Memgraph mirror** of edge labels (a `contours` property, like `past_by`) is optional. It serves phase 5 and is
  never authoritative.

contour-label, and every other reader of the logs, verifies the chains itself (section 8.2), so it never trusts
desk-core's records.

### 5.3 Labelling at ingest

contour-label runs after the feeders. It takes items with no label, a changed hash or an old `contour_v`, and items
queued by an edit (section 5.5).

- **One source per batch, one item per batch where others write.** For sources others write (chats, group chats,
  mail, meetings) and for vault notes (the assistant can write those too), a batch holds one item. Other sources batch
  by episode or namespace-day, never a mix. **Calendar events are
  labelled one per batch.** Planted text or an invite cannot steer other items' labels.
- **Labels only add strictness.** Model labels are joined to the floor, never replace it. Sources whose text others
  write (chats, group chats, mail, meetings, vault notes) must have a floor the owner confirmed before any of their
  items is labelled; until then they stay unsorted. A source with no floor releases nothing.
- **What the model sees and returns.** It gets the owner's contour names and descriptions, then the items. Per item it
  returns:
  - contour ids, each with a confidence;
  - `mentions_others`;
  - `states_detail`;
  - for calendar events, `is_trip` and an ISO 3166 country code.

  The output is schema-checked, and unknown ids are dropped.
- **`mentions_others` is the model's flag or the graph's.** The graph sets it when:
  - the edge has no end with `canonical_id='owner'`;
  - or its other end has a `person_id`, or a `person:` or `name:` canonical id;
  - or its other end has a name whose folded form is one of the registry's folded names, from the `registry/`
    snapshot that `link-people` writes, folded as `graph-tools/identity.py` folds them.

  The graph can add the flag, never clear it.
- **Raw-text units** are labelled from the vault, cut the way `graph-tools/rawindex.py` cuts them.
- **Order and cost.** Future calendar events go first, then the newest items, under the memory-import cap
  (`scripts/memory_import.py`), cached by content hash. The job never edits or deletes a fact.
- **The threshold** is 0.7 by default, per contour. It decides only whether an item counts as sorted. Every returned
  contour at or above a low floor (default 0.2) is kept as a label, whatever its rank. An item with any contour between
  the floor and the threshold is unsorted, and goes to the review queue. Ranks are never compared, so a low score never
  weakens an item.

### 5.4 Source floors

The owner maps a source to floor contours with a signed change. Floors are keyed by source **and** namespace prefix, as
`scripts/sources.py` and the platform descriptions list them, so `telegram` group chats (`tgchat_`) can have a stricter
floor than one-to-one chats (`tg_`). A floor is always part of an item's effective contours. Suslik suggests floors from
each source's description (`scripts/connectors_registry.py`, `connectors/catalog/*/connector.json`) through the model,
and the owner confirms each one.

### 5.5 The starter set and editing

**Starting out.** Before switching the module on, the app shows an estimate of the backfill's cost and duration. Then
contour-label samples the owner's items: at random, across every source, a few hundred at most, under the cap. The
model proposes six to ten contours, each with a name and a generic description, in his language, and with proposed
`never_out` and `quotable_ok` flags, each with a reason. The owner confirms the flags; `quotable_ok` defaults to off. The owner accepts,
renames, merges, deletes or adds before anything is labelled.

No list of contours exists in code or settings. The brief's kinds of thing (health, money, state and legal, intimate,
work, logistics, tastes, home) are what the model is likely to propose, not something that ships.

**Editing.** Each edit is a signed change. Before confirming, the app shows "N items will be checked again; answers
drawing on them pause until then, about {duration}, about {cost}".

| Edit | What happens |
|---|---|
| rename | the name only; nothing is labelled again |
| change the description | `version` goes up; the contour's items are queued, and unsorted until labelled again |
| merge A into B | A's items get B. The merged contour takes the strictest flags: `never_out` if either had it, `quotable_ok` only if both did, the higher rank. A policy allows B only if it allowed **both**. Widenings, quotable confirmations and phase-3 switches naming A or B are voided. The owner sees what narrowed |
| split A into A1, A2 | A's items are queued, and unsorted until they are labelled into A1 or A2. Policies, widenings, quotable confirmations and switches naming A are voided |
| delete A | **every** item that carried A is queued and unsorted, even if it has other labels, so a delete never weakens an item. Policies drop A |
| change flags | takes effect at the next export |
| add a contour | every item whose labels could change is queued, with the same "N items, about {duration}, about {cost}" confirmation. Until relabelled, those items may not be quoted or used for trips |

### 5.6 The review page, statements and quotable facts

Memory ▸ Contours in the apps (section 15).

**Per contour.** The page shows the name, the item count, the share labelled by floor, by model and by the owner, and
the queue. The queue holds low-confidence items, plus a random sample of confident ones for measurement (section 17).
Each offers "Right", "Move to…" and "Also…".

**Statements**, under "Things people may know about me". The owner writes short sentences in his own words and chooses
who may receive each, by circle or by person; in phase 1, before circles exist, statements and marks have no receivers
and release nothing. They are the main source of free-text answers, and need no model.

- draft-check runs on each statement when it is saved. While D1 is "no", a statement with a "names someone else"
  verdict is refused, since statements must be about the owner.
- If a receiver's policy does not allow the statement's contours, the app shows the conflict when he saves.

**Quotable facts.** For a `quotable_ok` contour, the owner can also mark graph facts (edges only) "May be quoted". draft-check's
person check (registry names and person nodes) runs on a fact's text when it is marked and again in desk-export, and
refuses on a hit. Facts can be marked:

- in the queue;
- in "Find items to quote", a search over that contour's facts;
- or from a no-draft card's "Facts that could answer this". That is a search over the asker's topic spans, showing only
  facts of contours this person's policy already allows, outside the card's Send flow. Marking one triggers an export,
  then redrafts the card.

When marking, the owner sees the `states_detail` flag and the circles or people who would receive the fact, and
confirms them.

- A widening that adds receivers lists the affected quotes and confirmed trips again, and they are not released to the
  new receivers until the owner confirms. Adding a member to a circle counts as a widening.
- A mark lapses if the fact's text changes or the fact is invalidated. Lapses are listed in the digest.

**One signature covers a whole review session**, and only items the app itself rendered: the app hashes the canonical
text it showed, and signs those hashes. desk-export refuses a mark whose hash does not match.

**The data path.** Review items are unreleased text, so desk-core never sees them. The gateway reads the queue, the
search and the suggestions from **new graph-tools routes**, which take a gateway bearer the assistant does not hold.
graph-tools reads `labels/`, `log/release/` (to filter suggestions by this person's policy) and `log/names/`, a
names-only snapshot desk-core publishes (contour, circle and person names, each verified against its signed record).
It never mounts `log/content/`, which a test pins. Overrides, marks and
statements travel the other way, as signed changes through desk-core into the logs.

## 6. Trust circles and policies

### 6.1 Data model (in `circles.db`; each change also a signed record)

```
person(id TEXT PK, registry_id TEXT)                          -- binding in log/askers; display name in log/changes
trust_circle(id TEXT PK, name TEXT, urgent INTEGER)           -- the owner's names; none built in; names in log/changes
circle_member(circle_id, person_id)                           -- v1: each person in at most one circle; log/askers (ids only)
policy(circle_id, contour_id, allowed)                        -- a missing row means not allowed
policy_intent(circle_id, intent, allowed, precision)
person_widening(person_id, intent | contour_id, precision, made_from_ask)   -- "Remember" (section 8.4)
auto_switch(circle_id, intent, on)                            -- phase 3; all off in v1; log/release
asker(id, person_id, channel: link | peer, credential_ids, root, confirmed, revoked_at)   -- log/askers
```

- **Bindings are the front desk's own.** The `askers` log holds only opaque ids and keys: asker → person, credential or
  peer root → asker. Circle membership is in `log/release/` and the registry id in `log/changes/`, both of which are
  compacted. After `audit_days`, a signed checkpoint reduces a revoked person's records in `askers` to key
  revocations. desk-gate and federation read it to check who an answer is for, without
  learning anyone's name. Display names and circle names are in the `changes` log, which the app verifies, so the names
  on a card come from records the owner signed.
- **The people registry is display only.** The `link-people` job, which already runs with the registry mounted,
  publishes to `registry/` a snapshot of `merged_into`, split events and folded names. desk-export reads it. A merge or
  split that touches a bound registry id suspends that person's askers until the owner re-signs the binding. If the
  snapshot cannot be read, the export stops rather than guessing.
- **New people.** "Invite someone new" creates a person in the front desk's own records, with a name the owner types.
  Nothing is written to the registry.
- **One circle per person in v1.** A person's policy is their circle's, plus widenings the owner signed. Several
  circles per person would mean either the intersection, which quietly cuts what a friend gets, or the union, which
  leaks.
- **Moving a person to another circle** voids their widenings (the app lists them first), redrafts their open asks,
  and keeps their ledger.
- **Deleting a circle** moves its members to no circle and redrafts their open asks.
- **A person in no circle** gets nothing released. The invite sheet asks for a circle; "none" is an explicit choice.

### 6.2 Suggestions and previews

Suslik suggests circles and members, and never applies them. graph-tools computes the suggestions, through its new
owner routes, from:

- the people registry;
- how often and how recently the owner talks to each person;
- the detected social circles.

The owner's own circle names are the only categories. Before he has any, suggested groups are shown unnamed ("a group
of 6 people you talk to weekly") for him to name; no model sees them. Policy presets are generated by code from the
owner's own contours and the intent ids; none ships.

**"What would Dana get for…?"**, on a person's page, lets the owner type a question. desk-core parses it and drafts the
answer exactly as for a real ask, and sends nothing.

### 6.3 Intents and precision (the closed schema)

The parser can output only this. A strict JSON schema in code refuses unknown fields and closes every enum:

```
{ "asks": [                                        // 1–3 parts of one question
    { "intent": "availability" | "whereabouts" | "plans" | "recommendation" | "preference" | "status"
                | "meeting_request" | "other",
      "range":  { "from": "YYYY-MM-DD", "to": "YYYY-MM-DD" } | null,
      "slot":   { "start": "YYYY-MM-DDTHH:MM", "minutes": n } | null,   // meeting_request only; in the asker's zone
      "topic":  [ [start, end], … ] | null } ],    // offsets into the asker's own text, ≤ 3 spans of ≤ 80 chars
  "about": "owner" | "someone_else" | "unclear",
  "lang":  "<a tag the language pack has>" }       // anything else becomes the owner's language
```

- **Ranges** are clamped in code to the period from today to 366 days ahead. **Today** gets a draft that is never
  ready, with a warning band, and its card is pushed like an urgent ask. Past days are never answered.
- **The parser writes no free text.** `topic` holds offsets into the asker's text, so it can neither invent content
  nor smuggle any. Templates never echo the topic spans. A fully steered parser can only choose among intents this
  person is allowed anyway.

| Intent | Reads | Precision, coarsest first | Written by |
|---|---|---|---|
| availability | the day table | `none`, `free_busy_day`, `free_busy_travel_day`, `segments` (morning, afternoon, evening) | a template |
| whereabouts | the trip table | `none`, `country`, `city` | a template |
| plans | the availability part at its precision, with trips added only where whereabouts is allowed ("away in {country}, {from}–{to}; mostly free after {date}") | availability's, plus whereabouts' where allowed | a template |
| recommendation, preference, status | statements and quotable facts confirmed for this person, ranked by BM25 against the topic spans (status: newest first). A part whose best score is below a threshold is `no_draft`. Ranking also runs against desk-llm's translation of the question, and a statement may be written in several languages. Which quotes are used is deterministic: the top three by score, ties broken by id. Senders do not recompute the ranking (that would mean holding every confirmed quote's words); they check that each chosen quote is confirmed for this person. Quote parts are never automatic and never pre-ticked unless the owner switches that on, so the owner sees the choice | `none`, `quotable` | the **quote** template: "From <owner>: «{statement}»" for statements, "From <owner>'s notes: «{fact}»" for facts, at most three |
| meeting_request | availability, around the `slot` | as availability | a template, plus a pending proposal (section 7.7) |
| other, or `about` ≠ owner | nothing | — | no draft: the owner writes the answer himself |

**Composition.** The server joins the parts' drafts into **one** outgoing body. If any part has no draft, the card is
not ready, and Send means "edit first".

**Templates** are language-pack text, shipped in the front-desk image. The owner can set his own wording per language in
Settings ▸ Circles ▸ Wording. That wording is a signed record in the `release` log, so the senders can render it.

**Precision** is enforced in code three times:

- when the release store is written (the finest any circle allows);
- when the slice is signed (this person's level);
- by the sending process, which re-renders the template from the signed slice (section 7.1, step 9).

Templates never release titles, attendees, exact places, or anything finer than a segment, and they say "mostly free"
rather than "free". Quotes are bounded by what the owner wrote or read.

**No writer model in v1.** A model that writes free sentences from released facts is deferred (D8).

## 7. The front desk

### 7.1 The flow in v1 (every answer approved)

```mermaid
sequenceDiagram
  participant A as asker (static page from public-edge)
  participant G as desk-gate (or federation)
  participant C as desk-core
  participant L as desk-llm (via its proxy)
  participant O as owner's app
  A->>G: {text, owner_only, lang} + passkey assertion over them
  G-->>A: "I'll check with <owner>" after a fixed delay
  G->>C: the ask, its gate-assigned id, the assertion
  C->>C: verify the assertion, budgets, policy
  C->>L: question text + assertion (the proxy checks it)
  L-->>C: intents (schema-checked)
  C->>C: release-store lookups, template, ledger
  C->>O: card signed by desk-core
  O->>O: verify card, assertion, names
  O->>C: decision signed by an approver key
  C->>G: answer + decision envelope + signed slice
  G->>G: verify signature, recipient, freshness, re-render, own ledger
  G-->>A: at the next slot: the body; the page checks the owner's signature
```

1. **Authenticate.**
   - **Link askers.** The asker page is a static, hash-pinned file served by public-edge, not desk-gate. Every ask
     carries a user-verified WebAuthn assertion whose challenge is `H(gate_nonce ‖ ts ‖ sha256(canonical {text,
     owner_only, lang, tz}))`. desk-gate checks it against the passkey public key it holds: the `clientDataJSON` type and origin, the `rpIdHash`
     and the user-verified flag. desk-core checks it again,
     against the credential in the `askers` log. The page signs its IANA time zone into the canonical ask (`{text, owner_only, lang, tz}`, and `tz` in the MLS `ask`
     body), and slots
     are read in that zone; templates print times in the asker's zone, and the owner's preview shows both. The asker page says that the asker's
     zone is collected. The owner's own outgoing asks carry his `tz` only if he opts in. Segments are worded as the owner's,
     with the asker's times beside them ("Alex's morning, 09:00–14:00 your time"), from shared test vectors. desk-core
     keeps its own replay set, kept for `ask_ttl`, so asks that desk-gate queued while desk-core was down still pass. An
     assertion whose `ts` is older than `ask_ttl` is refused by desk-core, desk-llm-proxy and the app; the proxy keeps its
     record of parsed asks on disk, so a restart does not reset it, and it is not backed up: after a restore the
     proxy refuses every assertion older than its own start. The owner's app
     checks it a third time before showing the question. Neither a compromised gate nor a compromised core can ask as
     Dana, strip `owner_only`, or reword her question.
   - **Peers** arrive as MLS messages co-signed by their own fed-signer (section 9.2). desk-core and the app verify the
     co-signature against the peer root pinned in `askers`, so our own federation cannot forge a peer's ask.
   - **Anyone else** gets the same 404 as any unknown path.
2. **Holding reply.** The receiving process (desk-gate, or federation) answers every authenticated ask after a fixed
   delay (2 s plus up to 1 s of jitter) with "I'll check with <owner's display name>", in the asker's language. All
   fixed page wording ships in the static, hash-pinned page; the holding reply's wording and the display name are
   owner-signed `log/release/` records, which the page verifies against the approver chain before showing them, and
   the page takes only enums and ids from `/v1/*`. It
   assigns the ask id and records which asker sent it before queuing the ask for desk-core. Neither timing nor words
   depend on the budget, holds, policy or the question.
3. **Budgets and audit** are counted per person (section 7.6).
4. **Parse.** Only the question text, with its assertion or co-signature, goes to the parser. desk-llm-proxy forwards
   it only if the signature covers that exact text, so desk-core cannot use the parser to send owner data to the
   provider. desk-llm-proxy signs `{ask_sha256, parse, translation}`, and the app shows intents, range and translation
   only from that signed object. Output that fails the schema makes the ask `other`.
   - **Once per signed ask, not per text.** An ask is known by who signed it (the asker's credential, the peer, or the
     approver for a preview), its nonce or frame id, its time, and the hash of the canonical ask; never by the
     signature's bytes, which can be altered and still verify. Two people who ask the same words each get a reading,
     and so does one person who asks "are you free tomorrow?" again on another day.
   - **A reading belongs to its own ask.** "Tomorrow" depends on the day, so a reading signed more than
     5 minutes before the ask's own time (the slack is for a fast clock) is refused by desk-core, the senders and the
     app, even if words, asker and device match.

   With "No AI reads this", no model sees the question at all. The card then lets the owner pick the intent and range himself, as an approver-signed
   substitute parse that the senders accept, so a template answer is still possible; the card is labelled "Dana
   chose: no AI". The text still passes, in clear, through the front desk and the gateway to the owner.
5. **Policy** (desk-core, code). The person's circle, policy and widenings give each part `draft` or `no_draft`. Every
   part is `no_draft` when the person is over budget, under a probe hold, or on an unconfirmed device.
6. **Retrieve and fill.** Only the lookups the intent allows, only in the release store, coarsened to this person's
   precision, filled into the template.
7. **Card.** desk-core signs the card (section 8.2). In v1 nothing else happens until the owner decides.
8. **Re-check.** At send time desk-core checks the rows, recipients and the person's state again. If any changed, the
   card returns with "This ask changed".
9. **Release, checked by the sender.** The answer goes to desk-gate, or to federation and fed-signer, with its decision
   envelope. For template bodies it also carries **only the signed rows the body renders from**, plus a
   desk-export-signed manifest of the row ids covering the range, so a left-out row shows. The sender never receives a
   person's whole slice. It checks:
   - **policy**, from `log/release/` itself: every row's contours, intent and precision must be allowed to this person,
     so a compromised desk-export cannot widen a release;
   - the approver signature, against the chains from `anchor/`, with the key still valid at the sender's **current**
     head, so a stash of decisions signed by a key revoked since then is refused;
   - the parse: the range and intent the body answers must lie inside the parse desk-llm-proxy signed for this ask.
     Adjust can only narrow them, as a signed owner field. An automatic answer whose range includes today, or to a
     person the owner has never approved an answer to, is refused (section 8.4);
   - the recipient: `to` names the asker and person, which must match the asker who sent this ask id, per the `askers`
     log;
   - **freshness:** the slice's export sequence and log heads must be at least those of the newest `release-head/` it
     has seen, and its `not_after` (2 hours) must not have passed;
   - for a template body, that the body and the owner-language preview are **byte for byte** what the template, with
     the owner's wording from `log/release/`, renders from those rows for this ask's range;
   - for an owner-written body (`kind: owner`), the canonical form, and draft-check's signed verdict, plus, if the verdict was "held",
     the owner's second confirmation (`second: true` in that decision, which the app sets only after a separate
     confirmation step that shows the held reason; a second signature from the same device key would prove nothing
     more to the server);
   - its own released-dates ledger, against the person's budget share for that channel (from `log/release/`).

   desk-core cannot pass release-store data off as a template answer, replay a slice from before a narrowing, or
   overshoot a budget.
10. **The page checks too.** The invite fragment carries the genesis fingerprint, which the asker's browser pins for
    that origin, bound to the credential. A link with a different fingerprint never silently replaces the pin. It shows
    "This Suslik was reset; confirm with <owner>", and needs a fresh passkey and a fresh code confirmation. A link with
    the same fingerprint but another asker re-pins the asker only when its token is fresh and its passkey then
    registers; a used token, or one desk-gate refuses, changes nothing. While a session is live the page doesn't take a
    link for another asker: it says "This device is signed in to another invite. Sign out first to use this link." The
    page fetches the approver chain from desk-gate and verifies, with WebCrypto, that each body it labels "from <owner>"
    carries a valid approver signature for this ask. It requires the chain up to the `heads.approvers` that the decision
    names, and it keeps the highest head it has seen for each genesis fingerprint: a chain must contain that head, so a
    chain with revocations cut off, or a fork that leaves one out, fails. It rejects any key revoked anywhere in the
    chain it has fetched; an answer signed by a since-revoked key must be signed again. A revocation counts on this path
    only when signed as its own change, not inside a batch of decisions. A browser that never saw the fragment, such as
    a synced passkey on a new device, shows "Open your invite link on this device to see answers" and labels nothing as
    the owner's. A compromised desk-gate cannot show Dana text the owner did not sign.
11. **Close.** desk-gate and federation close every ask on their own clock, at `ask_ttl` (default 7 days) plus a random
    offset within a slot, unless they delivered a verified answer first. Deny, Later and holds all look the same: closed,
    with nothing sent. A refusal the owner chooses to send is an answer like any other, and the card says the asker
    will see it.

### 7.2 Why "no" and "asking the owner" look the same

Every ask gets the same holding reply, from a process that knows no policy, after a delay that depends on nothing.
After that, only two things can happen: a signed answer, or a close at `ask_ttl` on the receiving process's clock.

**Phase 3.** Each digest has one **release moment**: its time plus a fixed delay (default 45 minutes). Automatic
answers, and every decision the owner makes in that digest, are all held until that moment, so their timing matches.

They are **not indistinguishable**, though. The asker page verifies an automatic answer by its binding, signed by
desk-core and by the day signer after its own rendering (the protocol, §12), and an approved one by the owner's
signature, so it knows which it got. An ask that falls back to approval therefore tells the asker that something stopped the
automatic path: a blocking flag (a hidden run of three or more busy days in the range), unseen calendar changes, today,
no approved answer to this person yet, or a needed widening. Splitting ranges can then locate a hidden run, bounded by
the released-days budget and the re-ask limit. The switch's screen says this, and W4 lists it.

### 7.3 Delivery slots

Signed answers, and the owner's own outgoing asks to peers (phase 4), do not leave the moment he taps Send, because that
would show when he is awake. They go at the next slot: every 30 minutes, at a random offset inside the slot, and never
sooner than 10 minutes after the ask. "Release only at digest times" hides more, at the cost of slower answers. "Send
now", per batch, shows the time, and the card says so.

### 7.4 The release store and desk-export

desk-core never reads the graph, the vault or the calendar. desk-export, a run-on-demand job, writes the release store
every 15 minutes, and within a minute of a signed change: a 1-minute scheduler job, `desk-dirty`, compares each log's
head with desk-export's mark. Past 2 hours old, the store makes every ask come without a draft.

**Two signers, neither of them desk-core.** The **day signer** (section 13): no Bolt, no egress, reading only
`calendar/`, `labels/`, `anchor/`, the logs and, in phase 3, `check-in/auto/`, and writing only `days/`, `days-head/`,
`digest/horizon/` and its own state. It computes and signs the day table, trips and blocking flags. **desk-export**,
which holds the shared Bolt user, signs only quote rows, and those are bound to owner-signed hashes in `log/release/`.
So the one component that can read the whole graph never produces a released busy/free bit. Below, "desk-export" means
whichever of the two signs the row in question.

In phase 3 the day signer also co-signs each automatic answer. desk-core writes the signed answer to `check-in/auto/`; the
day signer renders the body itself from its own rows and the parse desk-llm-proxy signed (which names the asker), and
signs the binding of ask, asker and body hash only if its rendering matches. The asker page requires both signatures, so
neither desk-core nor a compromised desk-gate, nor both together, can put text on the page. Its signed kind differs from
every day-table kind. A person's first automatic answer also needs an owner-signed decision to that person, which the
day signer verifies itself.

**Neither trusts desk-core.**

1. **Replay.** It verifies the four chains back to `anchor/`, checks every record's signature against approver keys
   that chain to the genesis, and refuses any log behind its mark. From the logs it computes the policies, widenings,
   statements and quotable marks with their receivers, calendars, trips and working hours. It enforces
   unsorted, `mentions_others`, `never_out` and the precision caps itself.
2. **Calendars.** The scheduler's `calendar-horizon` fetch writes the raw export to `calendar/`: the full calendar list
   (id, account, display name, access role) and every event. It holds no key and never parses the logs. The **day
   signer** then verifies the logs and applies the owner's classification:
   - events with their details count only for calendars the owner marked as his own (and shared ones, as below);
   - events of not-yet-classified calendars count as start and end times only.

   contour-label also verifies the logs, and labels only events on "mine" calendars, plus events on shared calendars
   that the owner organised or answered. It never sends events from unclassified or "not mine" calendars to the
   extraction provider.

   The calendar and trip questions ("Is this your calendar?", "Is this a trip?", new events) are written by
   the day signer and desk-export to `digest/`, **signed** with their component keys (bound to the device and a
   sequence number) and then sealed to the approver devices. The app verifies the signature, so desk-core cannot seal
   a question of its own. desk-core relays them without being
   able to read them, and the answers come back as signed changes.

   Classification works like this:
   - **Unclassified calendars** count their events as plain `busy`. Availability drafts are not ready, and the digest
     asks "Is this your calendar?". Until he has classified his calendars once, no availability draft is made.
   - **Calendars marked "not mine"** are ignored: they are someone else's schedule.
   - **Calendars marked "shared"** (a family calendar, a partner's): only events the owner organises or has answered
     count, so another person's own appointments never become his busy time. Every event there is `mentions_others`.
     On any calendar, an event the owner did not organise is `mentions_others` in code.
   - **Events Google created from mail** (`event_type` `fromGmail`) count as not organised by the owner, and only after
     he has seen them in a digest.
   - **On his own calendars**, an event counts if he organises it, accepted it, answered it "tentative", or has not
     answered it. An unanswered
     invitation from another organiser counts only after the owner has seen it listed in a digest. Declined events are
     ignored. A timed event marked transparent ("show as free") is ignored. An all-day event counts whatever its
     transparency, because Google marks those free by default. `outOfOffice` events count as busy.
3. **Coarsen**, in code, to the finest precision anyone has.
   - **Availability.** A day table, `day(date, segment ∈ morning|afternoon|evening, state ∈ free|busy|travel)`, from
     today on, in the owner's time zone.
     - The owner sets where segments start and end, per weekday (default: 08–13, 13–18, 18–23, every day), in a
       **home time zone** he sets once, as a signed record. It is never taken from a device or a calendar, so it
       cannot follow him when he travels. A change to it is treated like a trip: lead time applies, and told days that
       would change become no-draft. Below `whereabouts: country`, segment labels are shown without the asker's clock
       times.
     - A segment is busy when the owner's own events cover at least half of it. If it holds any event he did not
       organise himself, **any** overlap makes it busy, so an asker cannot measure hidden events by inviting him to
       events of tuned length.
     - An all-day event makes its whole day busy.
     - Titles, attendees, places and descriptions are dropped before any row is written.
     - **Every counted event is busy, whatever its contour**, including `never_out` and unsorted events (D16). Busy
       carries no content, and leaving events out would make a visible hole.
   - **Events the assistant made, and changed events.** The `circles` module refuses to start with
     `GATEWAY_GOOGLE_ACTIONS=on`. The assistant can still reach a calendar in other ways (its own browser, the Mac
     relay), so every event counts as of unknown origin unless it came through an approved path. Trip candidates come
     only from events the owner has seen. In circles mode:
     - `google-actions` tags every event the assistant creates with a private extended property, and strips any that
       the caller supplied. It refuses raw calendar writes through `gmail_call`, whatever `GOOGLE_ACTIONS_INVITES`
       says.
     - Tagged events count only after the owner has seen them in a digest.
     - **Day states come from the owner-seen snapshot.** Every event added, moved, deleted or changed since the
       owner last looked (by `updated` time, whoever made the change, tagged or not) is *unseen*. An unseen addition
       does not count, and an unseen deletion or move keeps the state he saw. Any segment whose state would differ from
       the seen snapshot makes that part no-draft in v1, and is a blocking flag in phase 3.
     - So nothing that reached the calendar behind the owner's back, for example an event an injected assistant made
       through its own browser, can set a day state on its own. To use the busy/free answer as a channel, it needs the
       owner to look at the new events and tap "Seen all" (W8).
     - The digest lists unseen items only where a pending ask's range touches them, with their titles, and offers
       "Seen all", which signs the exact list the app showed, as (event id, `updated`, content hash). The snapshot
       advances per event, never by time, so events nobody was shown never start to count. A standing "calendar
       changes since you last looked" item in every digest keeps the snapshot current even when no ask is pending.
       The snapshot starts at first run, with one "Seen all" over the horizon. The owner's own edits in his calendar
       app need "Seen all" too, which section 17 counts. These questions sit above "Send N ready". Answering them triggers an export at once, and the
       affected cards are redrafted while the digest is open, so the ready sheet updates in place.
     - Trip candidates use only versions the owner has seen.
   - **Trips.** A trip exists only once the owner confirms it in the digest ("Is this a trip?", with editable dates,
     country and city, and the people who would see it) or adds it by hand (Settings ▸ Circles ▸ Trips, a signed
     record).
     - **Candidates** are events on his own calendars that the labeller marked as trips and that he has seen,
       including events made from booking mail. Events with other people can be candidates too, since most trips are
       shared.
     - **A confirmed trip is a new fact the owner signs:** his own dates, country and city. It is not the source
       event's content, which stays unreleasable as `mentions_others` (titles, attendees). The confirmation card says
       "others on this trip could be inferred" (W3).
     - Until confirmed, the days are plain `busy`.
     - **A day already told** to a reader that would now change from travel to busy (because a hidden event now
       overlaps the trip) is a no-draft part for that reader, with a risk line. The change itself would reveal that
       something was added.
     - **A confirmed trip** gives `travel` days and a `trip(date_from, date_to, country, city, contours)` row. The
       contours are the effective contours of its source events, or those the owner chose for a hand-added trip. The
       trip is released only to people whose policy allows all of them.
     - **Day states are worked out per reader.** desk-export computes them for each person from the trip's contours and
       that person's circle's lead time. A reader who may not receive a trip sees its days as plain `busy`, never
       `travel`. The trip row is bound to the hash of the owner-signed trip record, which senders check.
     - **Overlaps.** A trip overlapping a `never_out`, unsorted or still-labelling event becomes plain `busy` on every
       day, with no trip row.
     - **Timing.** A trip already under way, or starting within `trip_lead_days`, is plain `busy`. The lead time is set
       per circle (default 3 days; 0 allowed, for example for family). An asker told earlier still knows, which W2
       states.
     - **What holds a trip back** is listed on its confirmation card, for example "withheld while 2 events are unsorted",
       with inline actions to sort them.
     - Live location is never used.
   - **Quotable texts.** Statements, and quotable facts, with their contours, date, source kind and receivers. A mark
     binds the content hash. A fact extracted from someone else's message, or from a note the assistant may have
     written, can carry text an attacker chose; only the owner's reading makes it quotable.
   - **Blocking flags.** desk-export computes them itself, per person and range, and signs them. desk-core learns only
     "this range has a blocking flag", not which segments hide what (section 7.6).
4. **Sign the slices.** For every person, desk-export signs:
   - the rows they may receive, one signature per day, trip or quote, at their precision;
   - the manifests the senders need (row ids per range, quote ids with their ranking statistics). Wording and budgets
     are not part of a slice: the senders read them from `log/release/` themselves.

   Each signature binds the person, the precision, the export sequence, the log heads it was computed from, and a
   `not_after` 2 hours ahead. desk-export also publishes a signed export head to `release-head/`, which every sender
   mounts. The senders refuse anything older than that head.
5. **New calendar fields.** For the long horizon only, `scripts/calendar-export.py` gains:
   - an output-path flag;
   - the unfiltered calendar list;
   - per event: `calendar_id`, `organizer_self`, `event_type`, `transparency`, `self_response`, `updated`, the
     assistant tag, the organizer, and the number of other attendees. A count above zero sets `mentions_others` in code.

**What this bounds.**

- **Models on the front-desk path.** The only model on the path is the parser, and it sees only question texts that
  carry an asker's signature. No model ever sees owner data on this path.
- **A compromised desk-core** (code execution, not a model) reads the release store, which holds day states from today,
  confirmed trips and quotable texts, all about the owner only, at the finest precision anyone gets. It also reads
  `circles.db`: open asks, the structured ledger, policies, bindings, and contour, circle, calendar and person names.
  It cannot read past texts, which are sealed (section 7.6).

  It also reads the signed logs, and their content until it is deleted. It **cannot send** anything beyond what a
  template renders from a person's fresh signed slice, or a body the owner wrote and signed. It can still leak a few bits per ask, through the timing of its verdicts to the gate (section 12a).
- **desk-gate**, the internet-facing process, holds no names and no store of owner data: only opaque ids, passkey
  public keys, asks and answers in transit until `ask_ttl`, and its ledger of released dates.

### 7.5 (Deferred) A writer model

A model that writes sentences from quotable texts is not in v1 (D8). If it comes later, it gets only texts confirmed for
that person and writes in their language. It must cite a text for every sentence, and every word and digit run must
appear in its texts. Its bodies are `kind: writer`: never ready, never batched, never automatic.

### 7.6 Budgets, the ledger, probes, the audit log

**Budgets.** These are defaults the owner can change, per person and per circle:

- **asks:** 10 a day and 40 a month; in a person's first week, 5 a day and 10 in all;
- **released days:** 120 per ask and 180 a month, counted over every released day and trip whatever the intent, with
  an optional global monthly cap across all people;
- **quotes:** 5 a week;
- **repeats:** the same range at most once a week.

desk-core enforces all of them. desk-gate and federation enforce the released-days budget again, from their own
ledgers, each holding its channel's share as set in `log/release/`. Over budget, an ask is held with no draft, and the
asker sees no difference.

**The release ledger** has one row per reader; a group answer writes a row for each member.

```
released(ask_id, person_id, intent, contour_ids, row_ids, values_json, sent_at)
-- values_json: dates, segments, states, countries; for quotes only row ids and content hashes, never text
```

Before a card is shown, code works out what each reader would know after this answer, together with what they and
everyone were told before.

- **Informational lines** do not block "ready":
  - the union of days and trips ("Dana would know you are away {from}–{to}");
  - weekly patterns built from events of allowed contours;
  - days that changed since this reader was last told.
- **Hidden patterns are smoothed, not flagged.** the day signer looks for repeating patterns, with periods of one to four
  weeks and monthly, in a window of ±8 weeks around each day. These are properties of the calendar, not of the asked range, so asking one week at a time changes
  nothing.
  - **Patterns from `never_out`, withheld-trip or `mentions_others` events.** The day signer shows that weekday and segment
    as busy in every week of the window, so the pattern reads as a standing commitment, and the card stays ready.
    Holding the card back would itself reveal the pattern, through which answers come late. Another person's weekly
    schedule therefore never shows as a pattern.
  - **Patterns from unsorted events, or from events the owner has not labelled himself,** are informational lines in
    v1, since busy is released anyway (D16). The owner can mark a series "may show" once. In phase 3 such patterns
    block automatic sending unless he has.
- **Blocking flags** stop "ready". They fire on a run of three or more days with every segment busy (whatever the event
  type) that comes from `never_out`, unsorted, `mentions_others`, withheld-trip or not-yet-seen events.
  - **Signed both ways.** For each person and range, desk-export signs a flag statement, including an explicit "no
    flag".
  - **Who trusts it.** The app pre-ticks a card only with a verified "no flag", and works out "ready" itself from
    signed inputs, with shared test vectors (section 15.2).
  - **Flagged cards** are signed one at a time, with the flag line shown. Senders refuse automatic answers, and
    batch-signed leaves, without a verified "no flag".
- **The cross-reader cap** (the union across all readers passing the global cap) is computed by desk-core, which holds
  the ledger. It is advisory, since a compromised desk-core could suppress it (W2).

**Retention.**

- Ledger rows last `audit_days` (D10).
- **The signed logs** hold records and hashes. The free text they point to (statements, names, trips, quotable texts)
  lives in `log/content/`, keyed by hash. It is deleted when its record is superseded or older than `audit_days`, and
  a trip's content is deleted once the trip is over. Each content hash is taken over the text and a 128-bit salt
  stored beside it and deleted with it, so a deleted trip or name cannot be guessed back from its hash.
  - **Compaction.** Owner-signed checkpoints let records of `log/changes/` and `log/release/` that are older than
    `audit_days` be compacted away. `log/approvers/` and `log/askers/` hold no free text and are never compacted, so
    every reader can still verify every key from the genesis.
  - **What stays.** The `released` ledger keeps released dates and countries for `audit_days`, as stated above.
- Revoking a person closes their asks and keeps their rows of the `released` ledger (dates and trips only) until
  `audit_days`. A re-invited person is matched back to them, so per-person counts continue.
- desk-gate's ledger holds dates and counts only.

**Owner-written bodies are checked by code, not a model.** When the owner signs an edited body, desk-core passes the
signed text to draft-check through `check-in/`. draft-check:

- **accepts only** texts with an approver signature over their hash, so desk-core cannot use it to look things up;
- **detects other people** by the registry's folded names (from the `registry/` snapshot, which it mounts) and the
  graph's person nodes, with no word list. Statements can still imply things about others without naming them; that
  rests on the owner's own wording;
- **scores overlap** with the owner's own data, using the owner's own corpus statistics, not a word list. Rare word
  n-grams count; words found in a large share of his notes do not, as in `graph-tools/lexicon.py`'s `CorpusStats`. It
  compares against labelled facts, vault notes and calendar entries, with a stated threshold, and its false-hold rate
  is measured on the owner's own sent answers;
- **signs a verdict** in two parts. The clear, signed part holds `body_sha256` and the verdict class (proceed or
  held), which the senders check. The detail part (which contours, which names) is sealed to the approver devices, and
  desk-core only relays it. It never returns overlapping text.

The senders check the verdict (section 7.1, step 9).

| Verdict | The app shows | Send |
|---|---|---|
| "Checking…" | — | waits; the check takes seconds |
| touches some of his contours | "touches: {contour names}" | proceeds |
| touches a `never_out` or unsorted item, or names someone else | the contours, or "names someone else" | **held**, with a push, until the owner confirms in a separate step (`second: true` in the signed decision) |
| nothing of his found | "no overlap found", as information (paraphrase and translation escape the check) | proceeds |
| the check failed | "could not check; try again" | waits, or the owner confirms in a second step |

**Probe alerts** go to the inbox as a security item and hold the person's asks until the owner taps "Release hold" or
revokes. They fire on counts code measures:

- a sudden rise in rate;
- sweeps across ranges;
- many failed MLS messages;
- many `other` or `someone_else` results from the parser. These are weak signals, because the asker can steer them.

A first ask soon after an invite is normal and fires nothing. The asker sees no difference.

**The audit log** is append-only, in `circles.db`:

```
audit(seq INTEGER PK, at, prev_hash, hash, kind, person_id, ask_id, sealed)
-- kinds: ask.received, ask.parsed, policy.decided, release.selected, draft.made, card.signed, owner.decided,
--        message.sent, change.applied, binding.changed, peer.paired, peer.verified, peer.removed, probe.alert, export.ran
```

- **Sealing.** `sealed` holds the texts (questions, drafts, sent bodies, quotes, peer answers), encrypted with HPKE to
  the owner's **audit key**, using the X-Wing hybrid KEM (D3). The audit key and the recovery key are X-Wing key pairs,
  not plain X25519, so the sealed history in backups is covered by the same post-quantum argument as MLS. Forward
  secrecy for message content at rest is bounded by this long-lived key, not by MLS: whoever gets the audit key and a
  backup reads the history it covers. That is a software X-Wing key pair, made by the first approver device's app.
  - **On devices.** On each device it is wrapped by a hardware key: a Secure Enclave key-agreement key on Apple, a
    Keystore key on Android.
  - **New devices.** Every approver device enrols a key-agreement public key with its signing key: in `approver.add`,
    and in the genesis bundle for the first device. It is an X-Wing key pair whose private half the device keeps wrapped
    by its hardware key, like the audit key, so every wrap published in the chain is post-quantum too; the hardware key
    never appears in the chain. A chain naming a device without one is refused. A new device receives every audit-key
    generation with its `approver.add`, wrapped to that key.
  - **On revocation.** Each revocation carries a new audit public key, and the new private key wrapped to the
    key-agreement key of every remaining active or provisional device and to the recovery key. A suspended device,
    including the target of a waiting recovery revocation, gets no wrap. New rows are sealed to the newest key, so a
    revoked device's copy opens nothing sealed after its revocation.
  - **Where the wraps live.** Chain records carry only hashes: `agree_sha256` for a device's key-agreement key,
    `wraps_sha256` for the wraps an `approver.add`, `approver.revoke` or `recovery.rotate` carries. The keys and wraps
    themselves sit in `devices/`, which only the owner's devices can read; each device checks them against the signed
    hashes before using them, and desk-core refuses an append whose files don't match. The asker page verifies the chain
    without ever seeing a wrap or a key-agreement key.
  - **Backup.** It is backed up wrapped to the recovery key.
  - **Public half.** It is in the `approvers` chain, so a substituted key is detected.

  desk-core can write history but cannot read it back; the apps decrypt it.
- **The chain** hashes the sealed bytes. Rows older than `audit_days` are deleted, with `secure_delete` and `VACUUM`.
- **Anchoring.** desk-core signs the head daily, and the gateway and every approver device keep a copy.
- **Clear text.** Open asks keep their question and draft in clear only until the answer is delivered (desk-gate's
  receipt), the ask closes, or `ask_ttl` passes, whichever comes first, in `desk-open/`, a directory that is not backed
  up. Keeping them past the decision lets desk-core reissue a decision refused as stale. desk-gate drops the question
  text from `queue/` when it gets the decision or the close. The `released` ledger (dates, segments, countries) stays in
  clear in `circles.db` for `audit_days`. Everything else is sealed, and erasure of sealed rows is complete at the later
  of `audit_days` and the backup's retention; the asker page and the module page say exactly this.
- **Caches.** In the apps, cached cards and decrypted history expire at `ask_ttl`, and are excluded from phone backups
  and Time Machine.
- **Logs.** No container log carries a request body, a question, an answer, a name or a quote. The access log of the
  asker host keeps 7 days, without query strings or fragments. A test scans container logs, volumes and push payloads
  for the canaries (section 16.2).

### 7.7 Requests that act

"Can we meet Friday at 19:00 for two hours?" is a `meeting_request` with a `slot`. The answer carries availability
around the slot, as the policy allows. The request makes only a **pending proposal** on the owner's card:

- **Accept**, which sends "That works", with the slot, from the template;
- **Suggest another time**, which offers the earliest three slots of the requested length, each starting at the start
  of a free segment in the asked week; for a person at day precision, or below `whereabouts: country`, it offers days, or times the asker proposed, never
  slots aligned to the owner's segments (which would reveal his time zone). The choice is deterministic, so it carries nothing desk-core picks;
- **Decline**, which sends nothing and closes at `ask_ttl`.

**Accepting writes nothing to Google.** No front-desk component gets a path to `google-actions`, whose sidecar gives
any caller outside its fenced subnets every verb, mail included. Instead:

- the accepted slot becomes an owner-signed, salted record in `log/content/`. The day signer counts it as busy, and as seen,
  until a matching calendar event appears or the date passes, so later availability is right on every app;
- the app then offers "Add to calendar" through the phone's or the Mac's own calendar, with a title from a
  language-pack template holding only the slot and the asker's signed display name. This is a client action, listed
  in section 15.2. "Suggest another time" offers slots only at the precision this person's
policy allows.

An unsolicited proposal is a `meeting_request` from someone whose circle does not allow that intent. It gets no draft.
Proposals count against the budget, and never put the peer's text in the calendar.

## 8. Approval

### 8.1 Asks get their own surface

Asks are not chat cards. A card's answer becomes a `[Suslik card answer]` prompt in the chat's OpenClaw session, which
would put an outsider's words into the owner's main agent as his own turn. So:

- **Out of OpenClaw.** desk-core serves asks through the gateway, and they touch no OpenClaw session.
- **The inbox.** The gateway long-polls desk-core on `desk`. For each new digest or urgent ask, it creates an inbox item
  through its internal `notify` path: no question text, kind `asks`, a limit of its own outside the shared per-user
  count, a dedupe key per digest, and the target `suslik://asks`. Inbox delivery branches on the item's kind, so the
  push says `asks`, not `inbox`. `TARGET` in `suslik/src/inbox.js` and the deep links in `suslik/docs/API.md` gain the
  target.
- **Push** uses the kind `asks`, with an alert branch in `suslik/src/push.js`, and opens Asks directly.
- **The owner's own chat.** If he asks his assistant there to help write an answer, that is his own act, with the
  exposure [SECURITY.md](SECURITY.md) describes. The system never copies an outsider's words there.

| Event | Push | In quiet hours |
|---|---|---|
| a digest is ready | yes | waits |
| an ask from a circle marked `urgent` (at first run; may be none), or about today | yes | waits |
| a device to confirm; a draft-check result for an owner-written answer (every one, held or not, so the push reveals nothing to desk-core) | yes, at once | waits |
| an answer to the owner's own question (Asked by me) | yes, at once | waits |
| a probe alert, a new approver key, an `epoch_auth` mismatch, a log head behind what the app saw, a restore that needs signed heads | yes | **goes through** |
| calendar, trip, new-event and lapsed-mark questions | in the next digest | — |
| "This ask changed", "Decide again" | no; shown in Asks | — |

### 8.2 Keys, logs, signed cards and decisions

**The genesis.** The host path is `./install module login circles`. (`./install module add circles` only creates what
is missing, and never makes keys.)

1. **Component keys.** Every component makes its key in `keys/<component>/` and publishes the public half in
   `pub/<component>/`.
2. **The QR.** The login prints a QR holding a one-time 128-bit enrolment secret and the fingerprints of every
   component key. It also prints a short typed code, the secret alone as 26 base32 characters. On the typed path, the
   component fingerprints reach the app with an HMAC under that secret, which only the terminal and the app know, so
   the gateway cannot swap them. A phone enrolling a Mac later uses the same short code.
3. **The app** scans it on a phone, or the owner types it on the Mac. The app makes:
   - the **approver key**: a P-256 key under biometric or passcode protection, separate from the step-up key;
   - the audit key;
   - a **recovery code** of 26 base32 characters (128 bits);
   - a **recovery approver key**.

   From the code, Argon2id (m = 256 MiB, t = 3) derives an X-Wing recovery key pair and a symmetric key. The app
   encrypts the recovery approver key, the audit key and the pins under that symmetric key, as an authenticated blob.
   The pins are a hash of the genesis (without the blob's own hash and the HMAC), the component keys, and the
   recovery key in force.
4. **The bundle.** The app sends the **genesis bundle**: all public halves, the blob's hash and `ts`, under one
   `HMAC(secret, canonical bundle)`. It pins the component keys **from the QR**, never from a response.
5. **Confirming.** The terminal shows one fingerprint over the whole bundle, and the app shows the same. The owner
   confirms in the terminal.
6. **The anchor.** The login writes the bundle into `anchor/`.

**The recovery code** is shown once, and the owner types it back to prove he wrote it down. The app does not store it.
Settings offers "New recovery code", which needs the **current** code:

- the app derives the old recovery approver key from it, and makes a new code, a new recovery approver key, a new
  recovery X-Wing key pair, a **new audit key** and a new blob;
- it signs a `recovery.rotate` record **with the old recovery approver key**. The record revokes the old recovery
  approver, publishes the new recovery public key and the new audit public key, and carries the new audit key wrapped
  to the key-agreement key of every active hardware approver the rotation does not revoke, and to the new recovery
  key. Devices the old recovery approver added, and suspended devices, get no wrap;
- every device is told. The rotation takes effect after 24 hours unless an approver cancels it. If it is also signed
  by a hardware approver that was enrolled more than 72 hours ago, it takes effect at once. It then revokes every
  device the old recovery approver added, and devices added by it cannot cancel it;
- until it takes effect, the server keeps handing out the **old** blob, and a cancelled rotation's blob is thrown away.
  So the code in force always opens the blob the server serves;
- new audit rows are then sealed to the new audit key, and fed-signer re-encrypts the root key to **the newest
  effective recovery public key in `log/approvers/`**, never to one whose rotation is still pending.

**What an old code still opens:** audit rows sealed before the rotation, and, from backups made before it, the root
key's old ciphertext. So the root key itself is not changed by a rotation. If the code may have leaked, the app offers
a root rotation too (section 10.4).

The recovery approver key is never kept on a device. It is decrypted from the blob with the code each time, used, and
discarded. Each audit-key generation is also wrapped, with HPKE, to the current recovery public key, and the list is
kept beside the blob, so recovery always gets the newest audit key.
Whoever holds the code is an approver until the code is rotated or the host resets (W20).

The pre-signed revocation (section 10.7) is sealed with HPKE to the recovery public key as well as to the approver
devices, and is handed to every device added later.

**Losing the code while still holding a device.** An approver-signed "Replace the recovery code" takes effect after 72
hours. Every device is told, and any approver can cancel it.

- **A thief cannot use it.** The replacement cancels itself if the device that asked for it revoked any approver
  during the window. While any approver has been revoked in the last 72 hours, only the host can replace the code.
- **Revoked devices are told too,** through the gateway's push. "Approver revoked" is one of the pushes that go through
  quiet hours.
- **On the host**, the same is `./install module login circles --new-recovery-code`. Servers without a shell have only
  the 72-hour path.

A rotation (audit key, recovery key) follows.

**Recovery.** On a new device the owner types the code. The app fetches the blob, which is authenticated by a key only
the code gives, so the gateway cannot forge it. It decrypts the recovery approver key and the pins, signs an
`approver.add` for the new device, and then offers "Revoke the lost devices". **Before it trusts anything
the server sends**, the app checks it against the blob's pins: a hash of the genesis (without the blob's own hash and
the HMAC, which would make it circular), the component keys, and the recovery key now in force. So a hijacked server
cannot add an approver or swap the audit key in the genesis it serves. Each `recovery.rotate` writes a new blob with the
same genesis hash. If anything differs, the app stops, says so, and signs nothing. A key changed since the genesis
counts only if signed records in the approver log, checked from that genesis, carry the change.

**Losing both the code and every device** means circles must be reset with `./install module login circles
--reset-approvers`, on the host. A server made by the setup page has no other path: `selfadmin` is not set up there
(its TOTP is enrolled only from a shell), and no route in the apps can reset approvers, by design. The owner then needs
host access, for example through his cloud provider's console. The first-run warning says exactly this.

**A server made by a cloud-init or by the Mac app** (the setup page's Hetzner, DigitalOcean and "another provider"
paths, where the owner pastes or sends a cloud-init and runs no command, and the Mac app's local mode) may have no shell
the owner uses, so it can run the genesis from the apps. A server from the setup page's Linux command, or from
`./install`, has a shell and uses the terminal. Today nothing records which path made a server, so `setup_boot.py`
gains a `SETUP_ORIGIN=cloud|linux|mac` marker in `config/instance.env`; the app path refuses unless it says `cloud` or
`mac`, and a test pins that. The app path goes through suslik-connect's `circles` login route (`/v1/logins/circles`), a
new kind of login that writes an anchor:

- **Once only.** It writes `anchor/` only if it does not exist, and has no reset and no delete. A test over
  suslik-connect's `_route` pins this. The asker host is set as section 13 describes; `switch_now` never invents one
  when the main name is the owner's own.
- **Trust on first use.** The gateway relays the bundle, so a gateway already hijacked at that moment could put its own
  keys in it. The recovery code and the device keys are still made in the app, and the gateway never sees the code.
  The app says so, and the module page recommends the terminal.
- **No second chance for an attacker.** Switching the module off never clears `anchor/`, so a second trust on first use
  cannot happen.

**Component keys after the genesis.** A new or replaced component key, for example when federation is switched on
later, is enrolled by `./install module login <module>` on the host, which shows the fingerprints with an HMAC code the
app checks. On servers without a shell it is enrolled by trust on first use, with the same warning.

Every reader also checks a `component.add` against the key the component itself published in `pub/<component>/`. A
compromised desk-core cannot then substitute a key for an honest component.

**Adding a device works both ways.** A phone can scan the new device's QR. A device that cannot scan, like the Mac,
shows its own QR and a typed code with a one-time secret, its fingerprint and the pins. The two devices compare
fingerprints, and the enrolled one signs `approver.add`. The new device takes the pins from the enrolled device, never
from the server. Until it holds them it shows no card, name or proof as verified, and signs nothing.

**Revoking an approver.** Any approver can revoke any other approver except the recovery approver, at once, and every
device is told. A device added through recovery is **provisional for 72 hours**: it cannot revoke older approvers or
cancel a rotation, and every other device is told it exists. When two rotations compete, the first in the chain wins.
Each revocation also rotates the audit key. The recovery approver can be replaced only with the recovery code (by
rotation), by the 72-hour replacement, or from the host. A thief with an unlocked phone, who revokes the owner's other
devices, cannot touch the recovery approver. The recovery code undoes him: it revokes the thief and adds a new device.

**What the recovery key may revoke.** Revoking a hardware approver that was enrolled more than 72 hours ago with the
recovery key takes effect only after 72 hours, and another such approver can cancel it. Three rules close the gaps:

- **A device can never cancel a change that revokes it**, and while its own revocation is pending it can cancel
  nothing at all.
- **A recovery-key revocation takes effect at once** against any approver that revoked another approver within the
  last 72 hours, which is what a phone thief does first. Against a quiet thief it **suspends** the target at once: it
  can no longer sign sends, widenings, invites or marks. Only the full removal waits the 72 hours. A provisional device
  may post "stop all release" and asker revocations on the direct path.
- **The recovery approver can cancel a pending "Replace the recovery code".**

So a stolen code alone cannot evict the owner's devices quickly, and a stolen phone alone is undone by the code. If both
are stolen, the owner and the thief can lock each other out, and the host command (`--reset-approvers`) is the
tie-break.

**Time in the approver log.** Every 72-hour and 24-hour rule above reads a record's `ts`, so the writer bounds it:

- **Against the server's clock.** The writer refuses a record whose `ts` is more than 2 seconds ahead of its clock or
  more than 30 seconds behind it, with `422 clock` and the server time. Without the lower bound, a leaked recovery code
  could sign an `approver.add` dated 72 hours back on a quiet chain: that device would never be provisional, and a
  revocation it signed would settle at once. Every wait counts from the signed `ts`, so the 30 seconds is also the most
  any wait can be shortened by.
- **Against the log.** The writer refuses a record more than 5 seconds older than the newest `ts` in `log/approvers/`,
  with `422 ts_order`, the server time and that newest `ts`. Every time rule reads the later of the record's `ts` and
  that newest one.
- **Settled stays settled.** The writer applies each time rule twice, at the record's `ts` and at its own clock. If the
  two give different outcomes, it refuses the record with `422 clock`. So a cancel signed a millisecond before a change
  was due, and sent after it, is refused rather than undoing a settled change.
- **Replay** checks only the order rule, with the same 5 seconds. It cannot know the server's clock at write time, so a
  record written in time is still taken when a log is replayed later.
- **Apps sign an approver change when they send it**, and never queue a signed one. After a `clock` refusal the app
  signs again from the server time and retries once. If that fails too, it asks the owner to check the device's clock.

**After a reset** (`--reset-approvers`), the new genesis re-signs a snapshot of the current policies, contours,
statements and bindings, after the owner confirms in the host terminal.

- **Link askers** trust answers through the old genesis fingerprint in their invite links, so the reset runs "Re-invite
  everyone": new links, and new confirmation codes.
- **Peers** are unaffected on the wire, since the root key is unchanged. The owner re-signs `root.pin`, and every
  peer's `verify` with the new approvers, from the safety-number screen, without meeting again.
- **Sealed audit history** from before the reset is unreadable, unless he still has the recovery code.

The recovery-code screen warns about all this when the code is first shown.

**The chains.** There are four hash chains of owner-signed records:

- `log/approvers/` holds `approver.*`, `component.add` and `recovery.rotate`;
- `log/askers/` holds bindings, with ids and keys only;
- `log/release/` holds what the senders need to check a release by themselves: the template wording, the budgets,
  the policies and widenings, circle membership (ids only), confirmed trip records (ids and hashes), statements and
  quotable marks (as salted hashes, with contours and receivers), the owner's display name, and the phase-3
  `auto_switch`. Senders take wording and budgets from here only. Accepted meeting slots and the home time zone are
  not here: they are salted records in `log/content/` that only the day signer reads. The senders never learn the
  zone's name, but today they can work out his UTC offset: each day manifest's `not_after` is his next midnight.
  Before the main channel, `not_after` moves to a coarse bound that does not reveal the offset;
- `log/changes/` holds everything else, names included.

Each record carries the previous record's hash, a `base_version` for the object it changes, and the owner's signature
over it all. `approver.add` is signed by a key already in the chain.

**Readers verify for themselves.** desk-export, desk-gate, desk-llm-proxy, draft-check, contour-label, graph-tools,
federation, fed-signer and the day signer each verify the chains they mount, from the genesis. A compromised
desk-core cannot add a key or a record. Readers check a record's signature before they parse its body, open every
SQLite file desk-core wrote in defensive mode with `trusted_schema=OFF`, and are fuzzed. Some of them (contour-label,
calendar-horizon) have network access, so a parser bug there would matter more.

- **Marks.** Each reader keeps a high-water mark, the last `(seq, head)` it accepted per chain, in `marks/<reader>/`.
  The marks are excluded from backups, and a reader refuses any log behind its mark.
- **After a restore** the marks are missing, and nothing is released until an approver device signs the current heads.
  The app checks them against the heads it last saw and the revocations it knows. The writer refuses that signature
  unless it names the chains' current heads, and bounds its `ts` as for approver changes (above), so a signature
  over older heads, or dated ahead, never accepts a rolled-back chain later.
- **On a first start** there are no marks either. A reader that has never written one accepts the chains by itself if
  the genesis was signed at most an hour before it first reads it, and not ahead of its clock. desk-core cannot forge
  that record. The cost: within that hour, a hijacked desk-core could show such a reader a shortened log once, and the
  app's alarm on signed marks (below) is what catches it. A reader that starts later waits for the owner's signature,
  as after a restore, and the module's status and the app both say that it waits.
- **Signed marks.** Every reader signs the head it accepted with its component key. The app collects these, and alarms
  whenever any head or mark is behind the head it last saw. That catches a narrowing desk-core left out, and also a
  disk image that restored logs and marks together.
- **The narrowing path.** The app can also post approver-signed records **directly**, bypassing both the gateway and
  desk-core: to `https://<asker host>/v1/narrow` for desk-gate, and to `/federation/v1/narrow` for federation and
  fed-signer.
  - **What goes there:** revoke an asker or device, `approver.revoke`, `auto_switch` off, and "stop all release".
  - **When.** The app posts there at the same moment as to the gateway, and never waits for the gateway's answer, so a
    dead or hijacked gateway cannot delay a stop. Each path retries on its own, and the app shows which one confirmed.
  - **Minimum heads.** After every change he signs, the app also posts a **minimum heads** record: the newest record of
    each chain. Senders and fed-signer refuse slices computed from older heads. A narrowing that desk-core leaves out of
    the log therefore stops releases, instead of being silently ignored.
  - **Ordering.** Narrowings are sticky. A narrowing on the direct path is undone only by an in-chain record that
    names it by hash ("lift stop {hash}"). When two records conflict, the narrower state wins.
  - **A removed device can undo nothing.** desk-gate can get a removal before the `approvers` chain has it. Until the
    chain has it, any record the removed device signed after its removal, of any kind, holds everything: desk-gate lets
    nothing out, and refuses and voids nothing. A lift is such a record too, and takes nothing back.
    - **"After" is the record's place in its chain,** measured against the chain heads that the removing device signed.
      It does not depend on any time, or on what the reader had accepted when the removal arrived. If one of those
      heads is unknown, everything is held.
    - **The hold ends by itself** once the chain has the removal. A removed device that signs nothing more holds
      nothing.
    - **Federation** gets the same rule together with its direct path for removals.
  - **Known limit, to close before the main channel.** What the removed device signed before its removal reached the
    chain stays valid there. A taken-over desk-core could withhold the removal, append a device that the removed one
    adds, and then append the removal. The chains must refuse an `approver.revoke` that was not signed at the newest
    `approvers` head.
  - **Also before the main channel: a removal reaches the chain from the direct path too.** Until this is built, it
    reaches the chain only when the app also posts it there; the page refuses the removed device either way.
    - **A removal carries its new keys.** Removing a device needs a new audit key, wrapped for every device that
      stays. The app posts these wraps beside the signed removal on the direct path as well. desk-gate stops the
      device at once, whatever the wraps are. It only limits their number and size, leaves out what does not fit, and
      passes the rest on unread. desk-core checks them as if the app had posted them there.
    - **A removal is finished only when the `approvers` chain has it.** desk-core does not take a removal if the chain
      has moved on since it was signed, or if the wraps are missing or wrong. The removed device stays stopped.
    - **What the app says.** Until the chain has the removal, every circles page says that it must be signed again, and
      the app asks the owner for that signature at its next contact with desk-core. It never shows such a removal as
      done.
    - **An older app,** which sends no wraps, still stops the device at desk-gate at once.

**Cards are signed by desk-core**, and the app verifies each card, refusing one that fails. The app renders the meaning
of a choice itself, from structured fields:

- **Names:** the person, circle and contour names, from verified `changes` records.
- **Intents and precision:** from the app's own words for those ids.
- **Text as sent:** the question, checked against its asker assertion or peer co-signature, and the body.

Template bodies are re-rendered by the sender before anything leaves.

**The canonical form of a body.** The server canonicalises; the app re-hashes and displays exactly that text; the sender
checks it again. Shared test vectors in the repository keep the three implementations the same. The form:

- is normalised to NFC;
- refuses format, private-use and unassigned characters, tag characters, variation selectors and bidi controls,
  **except** inside standard emoji sequences as Unicode's emoji data defines them;
- collapses whitespace;
- refuses URLs (v1);
- allows only the scripts of the owner's and the asker's languages, plus the Latin script always (for names of places
  and things), digits, punctuation and emoji, with the UTS
  #39 mixed-script check per word.

A refusal names the offending character.

**Decisions:**

```
payload = { "id": "<hex>", "op": "asks.decide", "ts": <ms>, "nonce": "<…>", "key": "<approver key id>", "ctr": <per-key counter>,
            "heads": { "approvers": "<hash>", "askers": "<hash>", "release": "<hash>", "changes": "<hash>" },
            "args": { "decisions": [ {
               "ask": "ak_…", "ask_sha256": "<the asker-signed or co-signed ask>", "do": "send", "kind": "template" | "owner",
               "card_sha256": "<the signed card as shown>",
               "to": { "channel": "link" | "group", "asker": "<asker id>", "person": "<person id>",
                       "group": "<id>"?, "members": ["<root fp>", …]? },
               "body_sha256": "<canonical outgoing body>", "preview_sha256": "<owner-language preview>",
               "body": { "text": "…" }?, "check": "<draft-check verdict>"?,   // kind "owner"
               "widen": "<hash of a separate policy.widen leaf>"? } ] } }
// the signature is over H("suslik-decide-v1" ‖ C ‖ heads.approvers ‖ root), where
// C = H(deterministic CBOR of {salt128, op, ts, nonce, key, ctr, the other heads}). Per-decision fields (check,
// card_sha256) live in each salted leaf, so a sender learns only its own decision's. Senders get the opening of C; the asker page gets only
// C, so it learns neither when the owner signed nor how often. Every chain record, genesis included, commits its time
// and counter the same way: a chain head, and the genesis fingerprint, are hashes of the committed form, and only the
// signers' own readers hold the opening. The page therefore takes every revocation in a pending recovery.rotate as
// already in force.
// Each decision is two leaves: a page leaf {salt, ask_sha256, body_sha256, to, heads.approvers}, the only one the
// asker page receives, and a sender leaf with the rest (preview, check, card, widen, the held confirmation `second`).
// The tree is padded to a fixed depth, so a path does not reveal the batch size.
// The root is a Merkle root over salted, typed leaves (decision | change), hashed with distinct prefixes for leaves and
// inner nodes, as RFC 6962 does, so a change leaf can never pass as a decision.
```

- **Change leaves only on a single card.** A `policy.widen` leaf is made only by an explicit Remember tap on one card,
  never inside a batch. Senders and desk-export reject a change leaf that arrives in a batch.
- **Batches.** One signature covers a batch, up to every ready template ask in a digest. Owner-written bodies are
  signed one at a time. A batch's signature is over a **Merkle root**. Each decision is a leaf, salted with 128 random
  bits, and so is each change record a decision carries (for example a `policy.widen` from Remember). Each recipient,
  sender and log gets only its own leaf and the path to the root. Dana never sees another asker's body hash, which,
  for low-entropy template bodies, could be guessed.
- **Recipients** are the asker and person, plus the sorted member roots for groups. Routine Updates do not invalidate a
  queued decision, but a member added in between does. A sender refuses a decision whose `channel` is not its own.
- **Validity and replay.** A decision is valid for 24 hours, so it can be queued offline. Replays fail on four checks:
  nonces are kept for 48 hours, each counter is accepted once within a sliding window (so decisions that arrive out of
  order still pass), each ask is decided once, and the `heads` must be in the chains.
  This is a new contract; today's step-up is 5 minutes, with nonces in memory.
- **Deny is not signed.** It sends nothing and only dismisses. A compromised gateway could already hide a card.
- **Changes** (policy, circle, contour, label, floor, binding, statement, settings, approvers) use the same envelope with
  their own `op` and `base_version`. A stale one is refused. One signature covers one Save of a screen.
- **The app signs only what it shows.** The server proposes; the app decides what it will sign:
  - Each button signs one kind of change. "Seen all" signs `calendar.seen` records and nothing else, and each other
    digest question likewise only its own kind. The app refuses to sign a proposal that carries any other change.
  - Every item under a signature has a line on screen: each event (removed ones too), each text, each part left out.
    If the app cannot render an item, it does not sign.
  - Lines come from structured entries, one per signed item, and the app refuses if the two do not match one to one. A
    name or title from outside is drawn on one line, with line breaks and hidden characters removed, so it cannot pass
    as another line.
  - Anything the owner grants from (a contour, a circle, a preset, a person) is shown under its name from the signed
    records. If that name is blank, missing or unsigned, the app says so and does not sign.
  - A card is shown as sent or sending only once its signature exists. Cancelling the biometric prompt leaves the cards
    open, and the app says so.

### 8.3 What a card offers

The card shows Send, Edit and Deny, plus Remember when section 8.4 offers it; the rest sit in an overflow menu.

- **Send.** The composed body as shown. One tap, plus one biometric for the batch.
- **Edit opens on the gentle options first:** Adjust and "Add a sentence", then writing from scratch.
- **Add a sentence.** A template body plus one sentence of his own goes as two signed parts: the template part is
  re-rendered by the sender, and the owner part is checked by draft-check.
- **Edit.** The owner writes the answer in any language he chooses; the asker receives exactly what he writes. The
  editor starts **empty**, with the draft shown above it for reference only, so nothing desk-core wrote can slip into
  an owner body unseen. It becomes `kind: owner`, is checked by draft-check, is never part of a batch, and is signed on
  its own.
- **Adjust.** Structured edits keep the answer a template that the sender re-renders: drop a part, choose a coarser
  precision, or shorten the range. The server returns the narrowed text, and the app shows it before signing.
- **Send at this precision once.** For a part that had no draft only because its precision was not allowed, the owner
  can send a template at the asked precision this one time. It is a one-off signed widening leaf, followed by a
  re-export, and the policy stays as it was.
- **Undo.** Until the delivery slot, a signed answer can be taken back: an approver-signed `asks.undo` that the app also
  posts on the direct narrowing path, so the sender holds it back even if desk-core does not pass it on. The card goes
  back to open, and the asker page shows nothing new.
- **Send the parts I can answer.** On a multi-part card where some parts have a draft and some do not, this sends the
  drafted parts as a template body and drops the rest. Before signing, the app shows the exact text that goes out and
  names the parts left out.
- **Deny.** Nothing is sent, and the ask closes at `ask_ttl`. The card says "Dana sees 'No answer' on {date}", with
  "Send a polite no" beside it. "Dismiss all no-draft asks" works per batch.
- **Remember.** Widen this person's policy (section 8.4).
- **Overflow:**
  - **"Send a polite no"** sends a refusal from a language-pack template with no data in it, re-rendered by the sender.
    The card shows the text before signing, and says the asker will see it.
  - **"Later"** keeps the ask until `ask_ttl`.

### 8.4 Remember (widening a person's policy)

**When it is offered.** On a card where a part was `no_draft` for a policy reason (the intent, contour or precision was
not allowed) and the owner answered anyway. The server proposes the smallest widening that would have drafted it, for
example "Dana: availability by segment (was: by day)". After three sends of the same kind to the same person, the card
suggests it on its own.

**What it is.** The app renders the diff from the structured `widen`, in its own words, and the decision signs it. It is
an ordinary policy change, listed on the person's page and removable there. It cannot cover `never_out`. Merges and
splits of the contours it names void it. It widens one thing: an intent or a contour, never both. The app does not sign
one that names both, and the senders and desk-export refuse it.

**Ready.** A card is **ready** only if all of these hold:

- every part has a template draft;
- no blocking flag fired;
- the owner has already approved a template answer to this person (a signed send of a template, with no words of
  his own added; never a refusal). A send with his own words does not count, because keeping it as proof would keep
  his words after the ask is gone. Until then the card says that automatic answers to this person start after he
  sends one standard answer;
- the person's device is confirmed;
- no part is about today;
- no part is a quote, until the owner switches quote parts on (the switch is the rule; beside it, the app shows how
  many of his last 20 quote sends went out unedited).

Ready cards are re-drafted at digest time, so a change between ask and digest does not lose them. A card returns as
"This ask changed" only if something changes between signing and sending. The owner may also open a card that is not
ready only because he has never approved an answer to this person, and tick its unedited template draft into the batch.
Cards with a blocking flag are always signed one at a time.

### 8.5 Approval fatigue

In v1 every answer needs the owner, so each decision has to be cheap and rare.

| Mitigation | How |
|---|---|
| **Ready drafts** | pre-ticked, with the reason ("from your template, as you allowed") |
| **One signature per digest** | "Send N ready" opens a sheet listing **every** ready draft's full text and recipient, above one Send and one biometric. Never a count alone |
| **A digest** | asks wait for a digest at times the owner sets (default 09:00 and 19:00), except from circles marked `urgent`, and asks about today |
| **Collapsing** | over-budget and held asks from one person collapse into "Dana sent 14 more", with Review, Release hold and Revoke |
| **Quiet hours** | as in the push table |
| **Expiry** | `ask_ttl` closes forgotten asks; the digest shows "expires tomorrow" lines |
| **Expectations** | the asker page says "<owner> answers in batches, usually within a day. No answer by {date} means none. For today, contact <owner> directly", with generic example questions, the same for everyone, so they reveal no policy |
| **The owner's language** | beside the outgoing body, the card shows the same answer rendered in the owner's language from the same values. It is bound by `preview_sha256` and re-rendered by the sender. A question in a language the owner does not read gets a machine translation from desk-llm, from the signed question text only, shown inside the "someone else's words" component and labelled as machine output. The app-rendered intents and range are the primary meaning |
| **Statements** | the owner's own "things you may know about me" answer most free-text asks with no model (draft-check runs once, when each is saved). Quote parts are never pre-ticked until quote edit rates have been measured |
| **Preview** | "What would Dana get for…?" lets the owner check a policy before anyone asks |
| **Measurement** | the share of no-draft asks and ready cards, the edit rate, time to decide, asks per day (section 17). These are the signals for D2 |

What remains is reflex approval (W6). The risk lines, and every text in the batch sheet, sit above Send.

## 9. Askers

### 9.1 People, by link or QR (phase 2)

1. **Invite.** The owner opens a person in People, or taps "Invite someone new", picks their circle (or "none"), taps
   "Can ask my Suslik", and signs. The signed records go to `askers` (ids, the circle id) and `changes` (the display
   name).
   - The invite is a 128-bit token: single use, valid 7 days, carried in the URL **fragment** together with the genesis
     fingerprint, so previews and access logs never see either.
   - The fragment also carries the owner's name for the invite screen, because the page cannot read his name before
     sign-in. The step that shows the link shows it, filled in from his display name, and he can change it before
     sharing. It is plain text of at most 64 characters and 512 bytes, with control and direction-override characters
     removed. The invite screen marks it as coming from the link. After sign-in, the page shows only the name desk-gate
     serves.
   - The person's page shows the invite's state (not opened, used, awaiting confirmation, expired), with "Re-invite".
     A person has at most one live link asker: Re-invite signs a new `asker.invite` for the same asker id, and desk-core
     refuses one that names a new asker id for a person who already has a live link asker (`422 person_has_asker`). A
     peer asker for the same person is a separate channel and is allowed alongside it.
2. **Send.** The app shows a link and a QR, for the owner to pass on by a channel he trusts.
3. **Open.** The link opens the asker page on its own host name: the owner's own subdomain, set per instance (D18,
   decided). Only when none is set is it a random label in front of the server's sslip.io name
   (`k3v9q2-<prefix>-<ip>.sslip.io`).
   - The name **is** in Certificate Transparency logs, like any certificate name. The label only stops guessing; the
     real control is that nothing answers without a session.
   - A name under the owner's own domain is better (D18), and the host should be settled **before the first invite**.
     Passkeys are bound to the exact host, so moving it later means re-inviting everyone. On a home address that
     changes, the invite sheet refuses until a stable name is set.
4. **Passkey.**
   - **Creating it.** The asker creates a passkey whose RP ID is exactly that host. The token is consumed only once the
     passkey is registered, so a failed attempt in a chat app's in-app browser does not burn it.
   - **When the browser cannot.** The page shows server-written "Open in your browser" steps, and on Android hands over
     with an `intent://` link. Devices with no passkey support are not supported in v1, and the page says so.
   - **Signing in.** desk-gate keeps the highest signature counter each passkey has shown. When either the stored or
     the new counter is above zero and the new one is not higher, the passkey may have been copied (WebAuthn's own
     rule): the sign-in fails with the usual words, and the owner's app shows it on that device's row, with Revoke and
     Re-invite. A passkey that has only ever sent zero, as synced passkeys do, is always accepted.
   - **The notice (D7).** The asker may opt in to one content-free Web Push notice, "you have an answer". The page
     signs the subscription with the passkey, and desk-gate keeps it. desk-gate sends one notice per verified answer it
     delivers, and one when a confirmation code is ready, and nothing else, through desk-egress, which allows only the push hosts in a setting. desk-core never
     handles subscriptions.
5. **Confirm, commit before reveal.**
   1. The owner's card for the new device shows the credential's key hash. The app records it **first**, and signs a
      *pending device* record into `askers` with that hash. desk-core and desk-llm-proxy accept assertions only from
      credentials in that log, pending or confirmed. Pending devices get no drafts, and the owner types the code Dana
      sends him rather than tapping a button.
   2. Only then does the app pick a random 64-bit nonce, and **signs** `{asker id, credential key hash, nonce, ts}` with
      an approver key. desk-gate relays the signed object to the page.
   3. The page checks that signature against the approver chain, starting from the genesis fingerprint in its invite
      fragment, and checks that the credential hash is its own. Only then does it show a 6-digit code,
      `H(credential public key ‖ asker id ‖ nonce)`, from the public key it kept at registration. The app computes the
      same from the hash it recorded.
   4. The owner asks Dana for the code on her screen and types it in, or taps "Revoke". In person, he can instead scan a
      QR on her screen that carries the full credential hash.

   A substituted key is fixed before the nonce exists, and no relay can change the nonce the page uses, so nothing can
   be tuned to match. **Until he confirms, that asker's asks get no drafts.** Confirming redrafts the held asks.

   The code shows only in the browser where the passkey was created, since only that browser has its public key, and
   it shows on every visit until confirmed. The page says, in server-written words, "Send this code to <owner>". A
   device is a passkey credential id, so a passkey synced across the asker's devices counts as one.
6. **Use.** Later visits, including through the old link, offer passkey sign-in first. A new passkey, or a lost one,
   needs a fresh invite from the owner.

| Asker state | The page shows |
|---|---|
| sent | "I'll check with <owner>" |
| waiting | the question; "Waiting for <owner>"; "No answer by {date} means none" |
| answered | the question, and the text the owner signed, checked by the page, with "answered {date}, visible until {date}". desk-gate keeps a delivered answer for 7 days after delivery, so any confirmed device of that asker can see it (an unconfirmed device sees only the asks it sent itself); the page keeps its own history |
| closed | "No answer", the same for deny, expiry and holds |
| registered, not yet confirmed | "Waiting for <owner> to confirm this device", then, once the signed nonce arrives, the code and "Send this code to <owner>". The opt-in notice also says "your code is ready" |
| text too long, the edge's rate limit, passkey cancelled | a server-written line for each, the same for every asker. The rate limits are fixed and the same for every asker, so they reveal no policy: one at the edge per client address, set above every budget, and one in desk-gate per session on the passkey option routes. Both show the same line |
| browser storage lost | "Open your invite link again on this device". The old link restores the fingerprint. If the public key was lost before confirmation, the owner's card says "This device can't confirm", with Revoke and Re-invite in one tap |
| link used up, expired, or revoked, and passkey sign-in fails | "This link no longer works; ask for a new one", the same words for all three, with no owner name |
| the front desk down (the edge still up) | a static page from the edge: "This Suslik can't be reached; try later", with no owner name. When the whole server is down, the browser shows its own error |

desk-gate changes the states on its own clock: "sent" becomes "waiting" after a fixed time, not on anything desk-core
does.

**The page.**

- It is static and hash-pinned, from public-edge, with a strict CSP, no third-party script, and a `__Host-` session
  cookie that is `HttpOnly`, `Secure` and `SameSite=Strict`.
- Under `/v1/*`, public-edge forces `application/json`, `nosniff` and `CSP: sandbox; default-src 'none'`, and strips
  `Service-Worker-Allowed`, so desk-gate cannot serve script on the page's origin.
- Its text is the server's, in the browser's language when the pack has it.
- It says that an AI service reads questions to sort them, and offers "No AI reads this".
- It says the owner keeps a record of questions and answers until the later of {audit_days} days and his backup's
  retention, sealed except while an ask is open.

**Revoking** a person, or one device, is a signed `askers` record. It also goes directly to desk-gate on the narrowing
path.

**A changed address.** If the sslip.io name changes because the IP changed, every passkey and link stops working. The
app detects the new name and offers "Re-invite everyone". Each asker then makes a new passkey, and the owner confirms
their codes in one batch.

### 9.2 Other Susliks (phase 4)

A peer is an asker bound at pairing to the person its owner is, with its root pinned in a signed `askers` record. Its
asks arrive as MLS application messages, are held by federation (section 7.1, step 2), and enter desk-core at step 3.

**Outgoing messages are co-signed.** fed-signer co-signs every outgoing `ask`, `answer`, `proposal` and
`proposal.reply` with the root key, under a domain-separated label. The co-signature covers the group, the message id,
`re`, `at`, the type, `lang`, the body hash and the recipients. fed-signer does this only after checking, itself:

- the approver signature or decision envelope;
- for template answers, the same freshness and re-render checks as the senders.

Peers drop such messages without a valid co-signature, and keep a set of seen message ids. A compromised federation can
therefore neither speak as the owner nor re-attach an answer to another ask. desk-core and the app check incoming
co-signatures the same way, against the peer's pinned root.

**The owner asking out.** A question to Dana's Suslik is written by the owner, or proposed by his assistant.

- **Proposals.** The assistant proposes through a narrow, rate-limited bot-listener route that takes only `{peer,
  intent, range}`, from the closed schema of section 6.3. The server renders the ask's text from a language-pack
  template, so the assistant writes no free text that leaves. The card is labelled "proposed by your assistant", and the
  owner may add words of his own, which are then checked by draft-check like any owner body.
- **Sending.** The text is put in canonical form, signed by an approver key, co-signed by fed-signer, and sent at the
  next slot.
- **Answers.** fed-signer co-signs an answer only after checking the inbound ask's own co-signature against
  `ask_sha256`, so an answer cannot be re-attached to another ask.

**Answers that come back** appear in Asks ▸ Asked by me and are sealed into the audit. They never enter an OpenClaw
session. A friend's Suslik is, in phase 4, a well-defended inbox: the friend reads the answer. Feeding answers into the
friend's assistant is out of scope, because they are untrusted data there.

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
| `send(group, message)` | an approver signature on `ask` and `proposal`; a decision envelope and slice on `answer` | sealed, authenticated, co-signed by fed-signer, to every member |
| `receive()` | — | inbound, authenticated, co-signature attached, already held |
| `add`, `remove`, `leave`, `accept_welcome` | an approver signature | membership |
| `revoke_identity()` | an approver signature | the root key is lost |

**Federation's own doing.** Holding replies, closes at `ask_ttl`, and Updates happen on federation's own clock; desk-core
cannot trigger them.

**Owner signatures are local controls,** which federation and fed-signer check against the chains. On the wire, peers
check MLS credentials and fed-signer's co-signatures, both under the root they verified at pairing.

### 10.2 Options compared

The owner asked for an honest comparison. The choice is **MLS**, his decision; the table records why.

| | Signal (X3DH or PQXDH, Double Ratchet; libsignal) | Noise IK (keys pinned at pairing) over HTTPS or WebSocket | **MLS, RFC 9420 (openmls): chosen** | OpenPGP, "gpg-ish" (static keys) |
|---|---|---|---|---|
| Forward secrecy | yes, per message | per session (ephemeral keys per handshake); the **first message's payload is not forward-secret** against a later leak of the responder's static key, and can be replayed | yes: per epoch, and per message inside an epoch. Here only while epoch secrets stay out of backups (D12) | **no**, unless keys are rotated by hand |
| Post-compromise security | yes, after the next DH ratchet | against a passive attacker only; an active one with a stolen static key impersonates until re-pinning | yes, after an Update or Commit, **for stolen group state**. Whoever holds the root can certify new leaves, the same weakness as Noise; fed-signer keeps the root apart | no |
| Deniability | yes | yes | **no**: messages are signed by root-certified leaves and co-signed by the root, so a peer, or whoever compromises it later, holds proof of what the owner's Suslik said | no |
| Offline delivery | designed for it | needs both ends online; fine between always-on servers with a queue | asynchronous: KeyPackages, and the hub as Delivery Service | trivial |
| Groups | pairwise, or sender keys with weak group PCS | pairwise only; membership is our own code | native; commits cost the log of group size; add, remove and update in the protocol | encrypt to N keys; no FS |
| Metadata | sealed sender protects against Signal's servers; none here, so IPs and timing show | IPs and timing; identities hidden from a passive observer | IPs and timing; the hub sees its groups' traffic; group id and epoch in clear headers | recipient key ids in clear unless hidden |
| Size and risk | large, mature; we would build our own multi-device and group layer | very small (`snow`); we would write framing, rekeying and membership | medium to large; **the state machine and its storage are the main risk** (section 10.10) | large parsers with a CVE history; easy to misuse |
| Licence (Suslik is AGPL-3.0-only) | AGPL-3.0: compatible | Apache-2.0 or MIT: compatible | openmls MIT; mls-rs Apache-2.0 or MIT: compatible | GnuPG GPL-3.0-or-later: compatible (AGPL §13); Sequoia LGPL-2.0-or-later: compatible |
| Multi-device | per device (Sesame) | one session per key pair | devices are members | one key copied everywhere |
| Standard | de facto | the Noise Protocol Framework | an IETF RFC; cross-provider federation in the IETF MIMI drafts | RFC 9580 |

**Why MLS.** One protocol covers one-to-one links, circles and a future company Suslik, with forward secrecy and
post-compromise security for group state, and with membership changes in the protocol.

**Noise is the simpler alternative.** For one-to-one links between always-on servers, Noise IK with keys pinned at
pairing is a fraction of the code and state: no epochs, no ordering, no tree. The honest price is pairwise fan-out for
groups, membership in our own code, and post-compromise security only against a passive attacker. It is also deniable,
which MLS is not. If groups are ever dropped from scope, Noise IK is the fallback, and the interface in section 10.1
allows the swap.

### 10.3 Members, groups, hubs (after MIMI)

The federation takes its shape from the IETF MIMI work (More Instant Messaging Interoperability). The MIMI architecture
and protocol documents are **Internet-Drafts, not standards**, and will change. Suslik follows their shape, not their
wire format:

- each group has one **hub**, the Suslik that created it;
- the hub orders commits and relays messages;
- the other members are followers.

**Members are servers only.** In v1 each Suslik is one MLS member, its federation service. The owner's apps talk to
their own server through the existing API, for four reasons:

1. **No confidentiality gain.** The server answers, so it holds the plaintext anyway.
2. **The apps are thin and offline-first.** An MLS member must process every commit in order. A phone off for a month
   would stall or desync every group.
3. **Device metadata.** Peers would see the owner's devices, and when each comes and goes.
4. **Group size.** One member per Suslik keeps groups small and commits cheap.

**Every group starts with one member.** The hub creates the group alone, which MLS allows, and grows it by Add commits.
Pairing is "create my group, add you", so a one-to-one link and a circle group share one code path.

**Phase 4 ships one-to-one groups; circle groups follow (4b).** In a circle group, every member sees every question and
answer, and learns the other members' roots and endpoints. On sslip.io names, the endpoints contain IP addresses, and
members talk directly for `/epoch` checks and when the hub is down. When circle groups land:

- `ask` carries `to`, the root asked, and other members ignore it;
- a directed question **always** goes over the one-to-one group. Only the hub answers in a circle group, and its answer
  is drafted under the intersection of every member's signed slice (day states, trips, lead times, budgets), not just
  their policy rows. An introduced member contributes an empty slice;
- the answer is signed for that member set, re-checked at send time, and written to the ledger once per member;
- the "add your Suslik" card lists the members the joiner will be visible to, and calls the group "a group of N Susliks
  hosted by A". Trust-circle names never reach peers;
- the card says "seen by 4 Susliks", and that this is only as honest as the hub and the members;
- directed questions use the one-to-one group by default.

**Later option, a "self group".** The owner's own endpoints (server, Mac, iPhone, Android) could form one MLS group,
giving end-to-end encryption between his devices even across relays, and revoking a lost phone by a Remove. The cost is
reasons 2 and 3 above, and turning thin clients into clients that hold keys and group state. Not in v1 (D11).

### 10.4 Identity, credentials, pairing (the Authentication Service)

**The root key.** An Ed25519 key, made by fed-signer when federation is first switched on. Its SHA-256 fingerprint, as
64 lowercase hex characters (the same form as the protocol's hashes and `root.pin`), is the Suslik's id.

- **Switching federation on.** `./install module login federation` (or the apps, as trust on first use) enrols the
  component keys of federation, fed-signer and desk-egress, with an HMAC code the app checks. It records an
  approver-signed `root.pin`, and hands the owner's app the **pre-signed revocation** (section 10.7), sealed to the
  approver devices' key-agreement keys.
- **Backing up the root.** fed-signer encrypts the root key to the newest effective recovery public key in
  `log/approvers/`.
  That ciphertext is backed up; the plain key, on its own volume, is not.
- **Restoring the root.** The owner types the recovery code in the app. The app decrypts the root key, and checks its
  public half against `root.pin`, since anyone can encrypt to a public key. It then re-encrypts it to fed-signer's
  key-agreement key, which is enrolled alongside its signing key, and sends it. That key must have been enrolled
  through the host terminal. On a server without a shell, where it could only be trusted on first use, the old root is
  never restored: a new root is made, the pre-signed revocation is sent, and peers are paired again. The plain key
  exists only in the app and in fed-signer, never in the gateway.
- **Without the code,** a restore makes a new root, the owner sends the pre-signed revocation, and every peer is paired
  again.
- **fed-signer** is its own container, with no network and its own UID.
  - **Its plain key** is on a named project volume that fed-signer initialises itself under that UID. The installer's
    ownership pass covers `DATA_DIR`, the checkout, the vault and the assistant's home, but never project volumes.
  - **Its encrypted key** is written to `DATA_DIR/federation/root-sealed`, sealed under the seal purpose `root`
    (the protocol, §6), and backed up through federation's own backup description.
  - **Access.** federation reaches it only over a Unix socket on a shared volume.
  - **Chains.** It mounts the chains it needs itself and keeps its own mark, so federation cannot hand it an old chain.
- **What fed-signer signs**, each under a domain-separation label of its type:
  - **leaf certificates**, only for groups created by an approver-signed `invite`, `accept` or `accept_welcome`, and at
    most one per group per 7 days. fed-signer records the one group each approval created. A rejoin the owner approved
    is exempt from the 7-day limit;
  - **co-signatures** of outgoing front-desk messages (section 9.2);
  - **typed statements** (rejoin, endpoint moved, root rotation, welcome, keypackage request), each only with an
    approver signature.
- **Everything automatic** (`/epoch` answers, `epoch_mismatch` notices, delivery) is signed with the sender's current
  leaf key, never with the root, under a `suslik-out-of-band-v1` label that cannot collide with MLS's own
  `SignWithLabel` prefix.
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

Further rules:

- **Successors.** A replacement credential, in an Update or a Commit's path, must keep the same `root`, `id` and
  `endpoint`. This is RFC 9420 §5.3.1's successor check, tightened. Endpoint changes go only through `endpoint.moved`
  and an owner card.
- **Welcomes.** The AS runs on every leaf of a Welcome's ratchet tree, and the GroupInfo signer must be the paired hub.
- **Refused:** the `external_senders` extension and external proposals.
- **Expired leaves.** A leaf past `not_after` must be updated within 7 days. Until then it is treated as unverified;
  after that, the hub removes it.

**Pairing** (owner A invites owner B):

1. A's app asks for an invite, signed. federation creates a 1-member group and returns:

   ```
   { v, endpoint, group, token (128-bit, once, 24 h), fp (A's root fingerprint), suite }
   ```

   The app shows it as a QR, and as a link `https://<A's server>/peer#<payload>` whose landing page hands over to
   `suslik://peer#<payload>`, as `/pair` does.
2. B scans or opens it, and B's app passes it to B's server with B's signature (`accept`).
3. B's federation calls A's `POST /federation/v1/join` with the token, a KeyPackage of that suite, and its credential
   for that group.
4. A's federation checks the token, commits the Add and returns the Welcome. B checks that A's leaf carries the root
   whose fingerprint was in the invite.

**Verification. Both sides start unverified**, whatever the QR said, because an invite sent through a chat can be
swapped. Each app computes the **safety number** itself, from its own root fingerprint (pinned by `root.pin`) and the
peer's.

- **Comparing.** The owners compare in one of two ways: one scans the other's safety QR, in person or on a video call;
  or they read the digits aloud on a call they trust, and each taps "Matches".
- **Recording.** Each confirmation is a signed `verify` carrying both fingerprints, which federation checks against the
  peer leaf's actual root.
- **Before verification,** a peer gets no policy: its asks reach the owner with no draft, as "unverified Suslik".
- **On the Mac,** which cannot scan, the owner shows its QR to the other phone, or reads the digits.
- **The number.** SHA-512 iterated 5,200 times over `"suslik-safety-v1" ‖ rootA ‖ rootB`, with the roots sorted
  bytewise. The first 30 bytes are taken as six 5-byte big-endian integers, each reduced mod 10^10 and printed as two
  groups of five digits: 12 groups in all. The QR holds the version and both fingerprints.

**The person.** At pairing, each owner picks which person the peer belongs to. This is a signed `askers` record with the
root, plus the name in `changes`.

### 10.5 KeyPackages

The federation endpoint **never gives KeyPackages to anyone who asks**. Servers are always on, so a KeyPackage is made
on demand, for one authenticated request:

- **at pairing**, against the one-time token;
- **to add an existing peer to another group.** The hub sends `keypackage.request` in the one-to-one group. The peer's
  owner gets a card ("A wants to add your Suslik to a group of N Susliks", with the members) and signs
  `accept_welcome`. Only then does the peer answer with a `keypackage`;
- **when the one-to-one group is quarantined** (section 10.10), over `POST /federation/v1/keypackage`, with a typed
  statement from the requester's root, gated by the same card.

There is no pool for strangers to drain, so exhaustion cannot happen, and neither "last resort" KeyPackages nor refills
are needed. KeyPackages carry a 7-day lifetime, are used once, and are limited per peer (20 a day by default).

### 10.6 The hub as Delivery Service

- **Ordering.** A member sends a commit to the hub (`POST /federation/v1/commit`). The hub accepts the first valid commit
  for the current epoch and fans it out. A later commit for the same epoch gets `409` with what the sender missed; the
  sender applies it and rebuilds.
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
  directly to members' endpoints, from their credentials. Duplicates are dropped by `(group, epoch, sender leaf,
  generation)`. **Membership changes and Updates wait**, queued with backoff. Queued outgoing asks are bound to the
  member roots they were signed for.
- **When the hub is down for long.** After 7 days each member's owner is told, and approves going on with each other
  member. The first available Suslik on the successor list creates a new group with the members whose owners agreed. A
  one-to-one group whose hub is the other side just waits.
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

**The pre-signed revocation.** When federation is switched on, fed-signer signs a revocation of its own root and seals
it, with HPKE, to the approver devices' key-agreement keys, so no relay can read or fire it. The app keeps it beside the
approver key, with the peers' endpoints. If the server is compromised, the app posts the revocation to each peer's
`/federation/v1/notice` directly, and peers pass it on. Peers accept it from anyone, because only the key's holder could
have made it, and close every group with that root. A successor is never taken from a statement; the owners pair again.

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

**Integration.** federation and fed-signer are one Rust codebase, `federation/`, which owns all MLS state. The Node
gateway and the Python front desk never link MLS. Images build in `.github/workflows/images.yml`, and
`THIRD_PARTY_LICENSES.md` records the crates.

**One suite per release, named in the invite.** Any other suite is refused, and moving to a new suite means a regroup,
never a negotiation, so nothing can be downgraded.

- **Proposed:** the X-Wing hybrid (ML-KEM-768 with X25519, ChaCha20-Poly1305, SHA-256, Ed25519).
- **For it:** what friends tell the owner's Suslik, and its answers, are personal and long-lived, so "harvest now,
  decrypt later" matters. All peers run the same code, so interop with other vendors is not needed.
- **Against it:**
  - openmls uses its own code point (`0x004D`, after X-Wing draft 6). None is registered, and the X-Wing and
    post-quantum MLS documents are still drafts whose suites have changed, so a regroup of every group is likely at
    some point;
  - libcrux is pre-1.0 and not fully audited.
- **Signatures stay classical** (Ed25519). Authentication happens in real time, and moving signatures later is a root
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
| `answer` | `{ "text": "<≤ 1800 chars, canonical>" }`, exactly the signed, checked body. Co-signed | federation, after checking |
| `ask.closed` | `{}`; the same for deny, expiry and holds | federation, on its own clock at `ask_ttl` plus jitter |
| `proposal`, `proposal.reply` | `{ "slots": [[start, minutes]] }`; no free text. Co-signed | either side, after its owner signed |
| `keypackage.request`, `keypackage` | `{}`, `{ "kp": <bytes> }` | the hub; the peer, after its owner accepted |
| `delivery.token` | `{ "token": "<32 bytes>" }` | each member, after every epoch change |
| `endpoint.moved` | `{ "endpoint": "https://…" }`, a typed root statement | a Suslik whose address changed |
| `cover` | `{}` | optional cover traffic |

- **Over HTTPS, not in a group:** `rejoin`, `welcome`, quarantine `keypackage`, `revoked`, `epoch_mismatch` and
  `narrow` (section 14.3), because a group's state may be stale.
- **Unknown types** are dropped and counted. No message, of any type, runs a tool, changes a setting or reaches the main
  agent.
- **Padding.** Every front-desk message (`ask`, `ask.held`, `answer`, `ask.closed`, `cover`) is padded to one fixed size,
  8 KiB, and so are the endpoint's HTTP responses. A **network observer** cannot tell an answer from a close by size,
  and closes are jittered like slots. The hub is a member and decrypts anyway. Other messages pad to the next of 512 B
  or 2 KiB.

### 10.10 MLS state: the main implementation risk

The MLS state is the group tree, the epoch secrets, the secret-tree ratchets, and the leaf HPKE and signature private
keys. Losing or forking it breaks groups. Reusing an old copy reuses ratchet state, and receivers refuse the messages.
Anyone holding a copy can follow commits encrypted to that leaf until its next Update. MLS's `reuse_guard` randomises
AEAD nonces, so nonce reuse is not the main harm.

- **One owner.** Only federation holds MLS state, behind openmls' storage provider. It is split into **two SQLite files
  in two directories**:
  - `mls-durable`: groups, members, verified peers, the encrypted root, a metadata-only log;
  - `mls-secrets`: epoch secrets, secret trees, leaf and init private keys.

  Both use rollback-journal mode, and federation `ATTACH`es them, so processing a message and its state change commit as
  one atomic transaction across both files. A crash in the middle leaves the old state, and the message is fetched
  again.
- **No double processing.** The inbound queue and the state change commit together, and the sender is acknowledged only
  after that. Decrypted inbound asks and answers, and open-ask state, are kept in `mls-secrets` (not backed up), and are
  deleted once desk-core has them or at `ask_ttl`. The metadata log keeps 30 days.
- **The backup.** A `federation` platform description under `connectors/platform/` backs up the `mls-durable` directory
  and the encrypted root. It **excludes** `mls-secrets`, the plain root key, the tip file and the plaintext send queues.
  Message texts go only to desk-core's sealed audit. This narrows the owner's "backups include it", for a reason: with
  daily snapshots and recorded traffic, backed-up epoch secrets would open every epoch in the backup's retention. A
  restore rejoins anyway. D12 asks him to confirm.
- **A restore never reuses state silently.**
  - **The tip.** Each group's state carries a counter, also written to a *tip* file the backup leaves out. A database
    behind the tip, or groups with no tip or no secrets, means a restore, and every group is **quarantined**.
  - **The start check.** A VM snapshot or a disk image restores the tip too. So at every start, before sending in a
    group, federation asks the hub (or any member, if the hub is down) for the current `(epoch,
    epoch_authenticator)`. A group that is behind is quarantined. A group at the same epoch sends only after a fresh
    Update has been accepted, sent as a PublicMessage so it uses no handshake-ratchet generation the restored state may
    already have used. While no member can be reached, the group can receive but not send.
  - **Quarantine.** A quarantined group never sends. federation sends a signed `rejoin` to the hub. After the hub's
    owner accepts, the hub swaps the old leaf for a fresh one in one commit. For groups where this Suslik was the hub,
    it makes new groups, getting KeyPackages over the quarantine route, and each peer's owner accepts.
  - **The owner sees** "rejoined 4 groups after a restore". Pairing is needed again only if the root key was lost.
- **Peers detect a mismatch.** A message for an epoch the receiver has left, or a generation it already processed, is
  not processed. A byte-identical copy of a message already accepted (the sender's retry after a lost reply, or anyone's
  replay) gets the same 202 and is dropped, with no notice. Otherwise the receiver sends `epoch_mismatch` over HTTPS,
  and the sender rejoins. A message id seen before with different content is equivocation: it is dropped and the
  owner is told, and it never quarantines the sender. The seen-sets are written in the same transaction as the MLS
  state and kept for the retry window plus the ask lifetime.
- **Desync.** A member that cannot process a commit asks the hub for what it missed. If that fails, it rejoins.

### 10.11 What still leaks

- **Who talks to whom.** Susliks talk HTTPS directly to each other's public addresses. A network observer and the
  hosting providers see which servers exchange traffic, how much, and when. The hub sees all its groups' traffic.
- **Names and DNS.** A setup-page name contains the server's IP address (`<prefix>-<ip>.sslip.io`), so every peer and
  asker learns it; for a home server that is roughly where the owner lives. The asker host is in Certificate
  Transparency logs. The DNS operator of sslip.io or nip.io could redirect the names and get certificates for them,
  which defeats the passkey's origin binding and the asker page's own origin. A name under the owner's own domain, with
  a wildcard certificate, removes these risks (D18).
- **Clear MLS headers:** the group id (random, 32 bytes), the epoch and the content type.
- **Sizes and timing.** Sizes are fixed. Timing is shaped by the fixed-delay holding reply, slots for answers and
  outgoing asks, and jittered closes. Optional cover traffic (D13) sends one `cover` per group every few hours, at
  random.
- **No deniability.** MLS messages are signed and co-signed (section 10.2), and the asker page says so for peers.
- **Circle groups (4b)** show members' roots and endpoints to each other.
- **Model providers.** Every path to one:
  - **desk-llm's provider** sees each signed question's text (the parser, and the translation for the owner). It sees
    neither for `owner_only` asks. desk-llm uses its own key through desk-llm-proxy (D9), with zero retention and no
    training where offered.
  - **The extraction provider** (contour-label) sees the owner's contour names and descriptions, and the items it
    labels, as feeders already send items today. That now includes **future** calendar events up to a year ahead,
    which feeders never sent: only title, time, location field and a count of other attendees (never their
    identities), and only for events on calendars the owner classified as his own, or shared events he organised or answered. It also sees the starter-set sample, and the source descriptions used
    for floor suggestions. Circle suggestions use no model.
  - **The owner's previews** ("What would Dana get for…?") go to desk-llm's provider like a question.
  - **The owner's own outgoing asks** are parsed by the *peer's* provider, which the owner does not control. The ask
    sheet offers "No AI reads this" (`owner_only`).
  - **No asker's or peer's text ever reaches the owner's main assistant through the front desk.**
  - **Statement texts** go to the extraction provider when the labeller suggests contours for them.

  The README's data-flow table gets rows for these.

### 10.12 The endpoint's attack surface

`public-edge` passes `/federation/v1/*` to federation. Unknown paths, and requests without a valid pairing token,
delivery token or signature, get the same 404 as anything else, in the same time.

- Bodies are capped at 64 KiB.
- There are rate limits per IP and per peer, and a parse budget.
- Every public parser is fuzzed.
- Signed requests check membership or a known root, a timestamp and a nonce.
- federation runs read-only and unprivileged, with no capabilities.
- Its outbound goes only through desk-egress, which refuses private and stack addresses, so a peer naming an internal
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
  a data key, which is wrapped by the KEK of **every** `separate_storage` contour the item carries, in turn, so
  reading it needs all of those grants. An item with any `separate_storage` contour never stays in the main graph in
  clear. Rank does not decide placement.
- **Entities in a read-only copy.** On an instance whose graph is a read-only copy of the main graph, a pass deletes the
  sealed items from the copy in memory, and also treats the entities they touched.
  - An entity at an end of a sealed fact, or mentioned by a sealed conversation, keeps its name but loses its summary
    and name embedding: a summary is written from facts, so it can restate a sealed one.
  - An entity that only sealed items touched is deleted.
  - When the pass cannot tell what a sealed item touched, because the copy no longer holds it, every entity loses its
    summary and name embedding.
  - Nothing is served until the pass has checked all of this. Regenerating summaries from open facts is a follow-up.
  - The copy's text indexes are rebuilt on its disk from the main snapshot at every load, and may keep a deleted text
    in their files. They are deleted before every load and after a failed one, and never backed up, so they never hold
    more than the main snapshot on the same host already holds in clear. After every load, and before anything is
    served, the pass drops the text indexes nothing on a copy reads (the conversations', the entities' and the
    communities'), with their files; a drop that fails fails the pass.
- **Grants.** A grant is `grant(service, contour, unwrap)`, and it changes only by a signed change. The keyring unwraps
  only for a granted caller, identified by its token file and its network.
  - desk-export gets grants only for contours someone may receive.
  - The owner's own chat gets all of them.
  - Background tasks get what their profile allows (section 12b).
- **The guarantee the friend asked for.** A service with no grant for a contour cannot read it, whatever a model inside
  it is told. The front desk holds no grant: desk-gate holds no store, and desk-core reads only the release store. From
  phase 5, desk-export cannot read the graph and raw-index items of a separate contour that no one may receive. It
  still mounts the vault, so vault notes are outside this guarantee.
- **What stays outside.** The vault is plain Markdown that many services and the owner's sync read. Phase 5 encrypts
  the graph and the raw-text index; the note files stay in clear (D14). Suslik's own readers leave the notes and parts
  of a locked contour out instead: first the gateway, then the assistant. The files stay readable in Obsidian, in sync
  and in backups.
- **Not a stolen disk.** The master key lies on the same host, so root, the holders of `docker-proxy` and whoever has
  the whole disk still read everything. Backups leave the master key out.

## 12. Compromised containers, and least privilege

### 12a. What a compromised container gets

This is the second threat class: code execution inside a container, not a model being talked into something.

| Container | Reads | Can make happen | Cannot |
|---|---|---|---|
| desk-llm (a fresh worker per request) | the signed question in that request | wrong intents, which code checks against policy | reach data or a provider key; reach anything on its network but the proxy, which alone accepts its bearer |
| desk-llm-proxy | the parser's requests; the model key | send signed questions to the provider under the owner's key, or, compromised, send questions and the key to an attacker's account on the same provider host (desk-egress allows a host, not an account) | send anything but a pinned prompt and one signed text; use provider tools; reach any host but the provider's (desk-egress) |
| desk-gate | asks and answers in transit until `ask_ttl`; passkey public keys; push subscriptions; opaque ids; its released-dates ledger | drop or delay asks; disclose what it holds, to anyone, including by push to subscriptions it holds | learn names; ask as an asker (desk-core and the app check each assertion); confirm its own credential (the nonce is signed); show an asker unsigned text as the owner's (the page checks); serve script on the asker origin (the edge forces headers) |
| desk-core | the release store; `circles.db`: open asks, the structured ledger, policies, bindings, and contour, circle, calendar and person names and descriptions; the signed logs and `log/content/` until deleted; in clear as they pass, owner-written bodies, previews, translations, the owner's outgoing asks, and peers' answers to them. It relays the digest's calendar and trip questions without reading them | leak a few bits per ask through verdict timing; leave a change out of a log (signed marks, the app's head check and the direct narrowing path show and override it) | read past texts (sealed); send release-store data as an answer; replay old slices; use draft-check or the parser as a lookup or a channel; add a key, record or component; widen what desk-export exports; reword a question |
| federation | MLS state; peer traffic | read and drop peer asks and answers, and send them in clear to any public host through desk-egress | speak as the owner, or forge a peer's ask (co-signatures); sign with the root; reach private addresses |
| calendar-horizon (the scheduler's fetch, plus a run-on-demand classifier) | the owner's calendars, with Google access (the fetch only) | write a `calendar/` that makes busy days look free, or sign false marks | widen policy; reach desk-core. Logs that desk-core wrote are parsed only by the classifier, which has no egress and no `DATA_DIR` write access beyond `calendar/`, never by the root-equivalent scheduler |
| fed-signer | the root key | sign what section 10.4 allows | reach any network |
| graph-tools (existing; new owner routes, gateway bearer) | the whole graph, as today; now also `labels/`, `log/release/` and `log/names/` | what it can do today, which the assistant reaches on `suslik`; the new routes need the gateway's bearer | write labels, marks or logs (it only reads them) |
| desk-egress | connections through it, for desk-llm-proxy, desk-gate and federation | refuse them, or see which hosts they go to | read their contents (TLS passes through) |
| desk-export, contour-label, draft-check | the whole main graph, through the shared Bolt user | change or delete the graph. contour-label is on `egress`, as feeders are, so it could send the graph out | release graph text: desk-export signs only quote rows, which senders check against owner-signed hashes in `log/release/`; it signs no day states. Nor can it widen policy: senders take each person's intents, precision, contours, wording and budgets from `log/release/` themselves |
| day signer (the calendar classifier) | the owner's calendar export, labels, logs; no graph, no egress | sign wrong day states or trips within what policy allows, which could carry calendar-derived bits to a colluding reader | read the graph, or reach any network |
| public-edge (existing, in the trust boundary) | every public request in clear | serve a malicious asker page, and so phish assertions | (nothing narrows it here) |

### 12b. Least privilege for the owner's own agent (phase 5)

Reading e-mail, web pages and forwarded messages is how prompt injection gets in ([SECURITY.md "Prompt
injection"](SECURITY.md#prompt-injection-the-main-risk)). A task that reads such content should not have the owner's
strictest contours loaded.

- **Task profiles.** Each kind of session gets a set of allowed contours and a tool list: triaging mail, the morning
  brief, a meeting summary, and the owner's direct chat (which gets everything).
- **Enforcement, not prompts.** The `before_tool_call` hook checks each tool against the profile; hooks already block
  today. Filtering by contour needs graph-tools and graphiti-mcp to know the session's profile:
  - the plan is a profile token, an HMAC by the gateway per session, which the hook adds to each graph tool call;
  - graph-tools refuses calls without a valid token, rather than giving them full access;
  - whether OpenClaw lets a hook rewrite parameters is not shown here, and an MCP schema may refuse an unknown argument,
    so phase 5 starts with a prototype;
  - filtering uses the Memgraph label mirror, and drops unsorted items;
  - keyring grants are keyed by profile token, not by service, since the assistant is one service;
  - the token's key is held by the gateway, never by the assistant, and graph-tools refuses untokened calls on every
    route, MCP and plain HTTP alike.
- **What remains.**
  - Profiles hold only while the assistant cannot run code (`EXEC_MODE=ask`, or exec off). With `EXEC_MODE=full` or
    `auto`, one successful injection is code execution in the assistant's container, which can then use any token it
    has been handed.
  - The direct chat keeps full access, so an e-mail the owner pastes there is read with full access.

## 13. Deployment in the hardened layout

**Settings for every new service**, per [PACKAGING.md §7](PACKAGING.md#7-the-stack-one-compose-project-hardened-by-default)
and the [SECURITY.md](SECURITY.md) defaults:

- `read_only: true`, with `/tmp` as a `noexec` tmpfs;
- user `65534:65534` for desk-llm, which writes nothing; `PUID:PGID` for every other new service, so that the backup,
  which runs as `PUID`, can read what is backed up. contour-label sets `user: PUID:PGID` too, since the feeder image
  runs as root by default. fed-signer runs under a UID of its own: its plain key is on its own volume, whose mount point
  the image creates with that owner, and its encrypted key is mode 0640 with group `PGID`.
- **Ownership.** The installer's ownership pass (`take_ownership`) re-owns every `DATA_DIR` entry, the checkout, the
  vault and the assistant's home. It gains an exception for `circles/` and `federation/`, and re-applies their
  ownership map (owner, group, mode per directory) after its pass. `switch_now` cannot change owners, so it only
  creates directories owned by `PUID`, and the services fix their own modes at first start;
- `cap_drop: [ALL]` and `no-new-privileges`. None binds a port below 1024;
- no `ports`;
- memory, CPU and process limits;
- for services, healthchecks and `restart: unless-stopped`. Run-on-demand jobs have no healthcheck, like the feeders.

**Where they live.** They are platform services in `stack/compose.yml`, reviewed with the code (like `selfadmin`), not
catalog extensions: the extension shape allows only `cx-sandbox` and `edge`. docker-proxy already accepts
`network_mode: none`, project volumes and new networks inside the stack's range.

**Tests.** `tests/test_stack.py` gains assertions for the new services, and updates three existing pins: public-edge's
networks, the gateway's networks, and the set of internal networks. The new run-on-demand jobs join `ONE_OFF_SERVICES`,
so the address-room test counts them.

**Networks** (new, all `internal: true`, in the free `.224/27` of `STACK_NET`):

| Network | Subnet | Members |
|---|---|---|
| `desk` | `.224/29` | suslik-gateway, desk-core, federation |
| `desk-public` | `.232/29` | public-edge, desk-gate, federation, desk-egress |
| `desk-core` | `.240/29` | desk-gate, desk-core |
| `desk-llm` | `.248/29` | desk-core, desk-llm, desk-llm-proxy, desk-egress |

- **Egress.** Of the new services, only desk-egress and contour-label join `egress`, as the feeders do. desk-egress
  takes a bearer per client, with its own allowlist for each. desk-core can reach desk-llm-proxy on `desk-llm`, but the
  proxy accepts only desk-llm's bearer, which desk-llm gets as a file. The `egress` network then has room for about
  two more services before `tests/test_stack.py`'s address check fails.
- **Listeners.** Each internal API binds to its own interface address and takes its own bearer:
  - desk-core for the gateway on `desk`, and for desk-gate on `desk-core`;
  - federation for desk-core on `desk`;
  - federation's public listener on `desk-public`. public-edge forces the same headers on `/federation/v1/*` as on the
    asker host's `/v1/*` (JSON only, `nosniff`, `CSP: sandbox`, no `Service-Worker-Allowed`), so a compromised
    federation cannot serve script on the gateway's own origin.
- **Always present.** The networks and public-edge's mounts are always in the compose file, so switching `circles` on
  needs no new network on a running edge. Its config change needs a recreate (`up --force-recreate public-edge`), which
  `switch_now` does.
- **No subnets are left** for phase 5's `keyring` or a separate core–federation network (O1).

**Secrets**

- **`DESK_LLM_API_KEY`** is a new key in `secrets.env`, in its own scope, read only by desk-llm-proxy (`scripts/stack-init.py`
  `SCOPES` and `SCOPE_SERVICES`).
  - It is not in suslik-connect's key catalog and not in `secrets.template.env`, so no app-staged path offers it. The
    refusal sits where secrets are written, in `scripts/apply-staged-secrets.py`, and in `selfadmin/appops.py`'s
    app-staged path, each with a test.
  - It is set by `./install secret`, or, on servers without a shell, by an approver-signed `secret.set` for this one
    key. (The setup page's late keys round goes from the owner's browser to the new server without the gateway, but it
    accepts only the gate's fixed `FeatureKey` list, once, during install, while circles is off by default. Adding this
    key would need a new `FeatureKey`, wire code and proofs, and would work at install time only.)
  - The approver-signed `secret.set` is a new suslik-connect route, separate from its key catalog, which reads `anchor/` and `log/approvers/` and
    applies the key only after verifying the signature against the chain.
  - A Claude subscription is not offered here, because using one would mean mounting the assistant's state.
- **Bearers** (gateway↔core, gate↔core, core↔federation, the desk-egress clients) are generated like `connect.token`.
  The gateway's copy goes in `DATA_DIR/suslik/keys`.
- **Component keys** live in `keys/<component>/`, mode 600, with public halves in `pub/<component>/`.
- **Bolt.** No new long-running service gets the Bolt password; only contour-label, desk-export and draft-check get
  `x-graph-env`. The day signer has none.

**The public edge**

- `public_caddyfile` gets a `modules` parameter, passed by `scripts/stack-init.py` only. The setup-mode proxy that
  `scripts/setup_boot.py` renders gets no asker site.
- With `circles` on, the template adds a site block for `ASKER_PUBLIC_NAME`. Following D18, it is set per instance in
  its own configuration, under the owner's own subdomain, and never written in the repository.
  - **Setting it.** On the host, the installer asks for it. From the apps, an approver-signed `asker_host.set` (a new
    suslik-connect route, like `secret.set`) writes the setting and recreates public-edge. Because the host becomes the
    passkeys' RP ID, it can be changed only before the first invite; later it takes "Re-invite everyone".
  - **Fallback.** Only when the main name is itself an sslip.io name, and the owner has set no host, may the installer
    or `switch_now` generate a random-label sslip.io name, and then only when the first invite is made, not at
    switch-on, so no certificate is requested early. When the main name is the owner's own (`setup.sh --public-name`)
    there is no sslip.io base: invites are refused until he sets the asker host. The asker site gets no nip.io second
    name. The block:
  - serves the asker page as static files from a new directory beside `stack/public/Caddyfile.tmpl`, mounted
    read-only;
  - proxies `/v1/*` to desk-gate, with the forced response headers of section 9.1;
  - serves a static "can't be reached" page, with no owner name, when desk-gate is down;
  - keeps its access log for 7 days on a tmpfs, so it never reaches a backup, and never with fragments or query
    strings.
- With `federation` on, it adds a site of its own for `FEDERATION_PUBLIC_NAME`, the owner's second subdomain under
  D18, set the same way as the asker host. A server with no own name falls back to `handle /federation/v1/*` before the
  catch-all on the main name.
- `circles` requires `suslik`.
- With `SUSLIK_TLS=external`, the outside terminator needs the asker name too, and sees every asker request in clear,
  so it joins the trust boundary of section 3. The Mac app's local mode terminates TLS at Tailscale Funnel, which serves
  only the machine's own `ts.net` name, so the asker host is not supported there in phase 2.
- Hosts behind their own front door (`SUSLIK_AUTH_NETWORK`) are not supported in phase 2.

**Modules, jobs, data**

- **Modules:** `circles` (phases 1–3) and `federation` (phase 4). Each is added with `./install module add`, enrolled
  with `./install module login`, and off by default.
- **Jobs** in `config/jobs.toml`:
  - `contour-label`, `desk-export` and `draft-check`, started through `docker-proxy`;
  - `desk-dirty`, every minute;
  - `calendar-horizon`, in two steps. The scheduler runs `scripts/calendar-export.py` with the long horizon and the new
    flags, into a private directory: it only fetches, and never parses the signed logs. Horizon mode implies
    `--upcoming-only`, keeps every copy of an event across calendars (with its `calendar_id` and `self_response`)
    instead of deduplicating, and writes only to new output paths, its own copy of `data/calendar-settings.json`
    included, never the vault's `Calendar/` or `data/calendar-events.jsonl`. The fetch writes `calendar/`. The **day signer**, a
    run-on-demand job started through `docker-proxy` with no network, then verifies the logs, classifies the calendars,
    and writes `days/` (with its own signed head, which senders check like `release-head/`) and `digest/horizon/`. An event counts if any own-calendar copy counts, and is `mentions_others` if any shared copy
    exists;
  - `desk-dirty` reads a heads file that desk-core publishes, as an untrusted trigger only, never the logs themselves;
  - the registry snapshot, as a step of `link-people`.
- **Images.** The run-on-demand jobs' images go into the installer's on-demand list (`scripts/installer.py`), from
  which `scripts/setup_boot.py` derives its build targets. `.github/workflows/images.yml` needs no list: it builds every
  compose service with a `build:`.
- **Recreating the edge.** Both `./install`'s apply step and `switch_now` recreate public-edge when its rendered
  Caddyfile changes, since it mounts that single file. They also restart `suslik-gateway` when `circles` is switched on
  or off, since it reads desk-core's URL and bearer at start, as it does for the meetings server.
- **Google actions.** `circles` refuses to start while `GATEWAY_GOOGLE_ACTIONS=on` (section 7.4).
- **Backups.** New platform descriptions under `connectors/platform/` list the excludes of sections 4 and 10.10
  explicitly.
- **Layout.** The legacy layout is not supported: the modules refuse to start unless `STACK_LAYOUT=hardened`.
- **Docker.** `circles` and `federation` refuse to start on a Docker daemon older than the releases that stop the
  embedded DNS from forwarding lookups from `internal: true` networks to the host's resolver (CVE-2024-29018; the
  floor is checked against Docker's advisory when this is built). Otherwise a compromised front-desk container could
  send data out in DNS names. The repository's general floor today is Docker 24.

## 14. API and protocol

### 14.1 Gateway routes for the owner's apps

These routes are owner only and need a device token. They are proxied to desk-core, except review, search and
suggestions, which go to graph-tools's new routes with the gateway's bearer (section 5.6). Every `GET` has an ETag.
Writes that change what can leave are signed; the `op` is in brackets.

| Route | What |
|---|---|
| `GET /api/v1/asks?state=open\|closed&cursor=` | signed cards: `id`; `asker` and `person` ids; `question` (`text`, `at`, the asker's assertion or co-signature); `body` (`text`, `lang`, `preview`, `kind`); `parts` (each with `intent`, `precision`, `values`, `quotes`); `risk` (each `{ text, dates, blocking }`); `ready` and its reason; `widen` (structured); `state`; `sig` |
| `GET /api/v1/asks/digest` | the digest: batches, counts, "expires tomorrow", lapsed marks, and the sealed calendar, trip and new-event questions, which the app decrypts |
| `POST /api/v1/asks/decisions` | a signed batch (`asks.decide`); returns results and the readers' signed marks |
| `POST /api/v1/asks/dismiss` | unsigned Deny, for one ask or a batch |
| `POST /api/v1/asks/:id/release-hold` | lift a probe hold (signed) |
| `GET /api/v1/asks/:id/check` | the sealed, signed draft-check verdict |
| `POST /api/v1/circles/people/:id/preview` | "What would Dana get for…?": `{ text }`, signed by an approver under its own `preview` op, which desk-llm-proxy accepts and nothing else does; returns the draft; nothing is sent and nothing counts against Dana's budget |
| `GET /api/v1/asks/outgoing`, `POST /api/v1/peers/:fp/asks` | Asked by me (`peer.ask`) |
| `GET /api/v1/logs?since=` | the four chains' records, and the readers' signed marks |
| `GET /api/v1/contours`, `POST`, `PATCH /:id`, `DELETE /:id`, `POST /api/v1/contours/merge`, `POST /api/v1/contours/split` | contours (`contour.*`) |
| `GET /api/v1/statements`, `POST`, `PATCH /:id`, `DELETE /:id` | statements (`statement.*`) |
| `GET /api/v1/contours/proposals`, `GET /api/v1/contours/:id/review`, `GET /api/v1/contours/:id/search?q=`, `GET /api/v1/asks/:id/quotable-suggestions` (graph-tools), `POST /api/v1/contours/labels` | proposals, the queue, search and suggestions; overrides and quotable marks (`contour.label`, one signature per session) |
| `GET /api/v1/contours/floors`, `PUT /api/v1/contours/floors` | source floors (`contour.floor`) |
| `GET /api/v1/trust-circles`, `POST`, `PATCH /:id`, `DELETE /:id`, `PUT /:id/members`, `PUT /:id/policy`, `GET /api/v1/trust-circles/suggestions` (graph-tools) | circles and policies (`circle.*`, `policy.set`) |
| `POST /api/v1/circles/people`, `POST /api/v1/askers/invites`, `GET /api/v1/askers`, `POST /api/v1/askers/:id/nonce`, `POST /api/v1/askers/:id/confirm`, `DELETE /api/v1/askers/:id[?device=]`, `POST /api/v1/askers/reinvite-all` | new people; invites with their states (`asker.invite`); the confirmation nonce and code (`asker.confirm`); revoke (`asker.revoke`); re-invite |
| `GET /api/v1/circles/people/:id/asks` | this person's sealed history |
| `GET /api/v1/approvers`, `POST /api/v1/approvers`, `DELETE /api/v1/approvers/:id`, `GET /api/v1/approvers/recovery`, `POST /api/v1/approvers/recovery/rotate` | approver keys (`approver.add`, `approver.revoke`); the recovery blob; `recovery.rotate` |
| `POST /api/v1/peers/invites`, `POST /api/v1/peers/accept`, `GET /api/v1/peers`, `GET /api/v1/peers/:fp/safety`, `POST /api/v1/peers/:fp/verify`, `DELETE /api/v1/peers/:fp` | phase 4: pairing (`peer.invite`, `peer.accept`), safety numbers, verifying (`peer.verify`), removing (`peer.remove`) |
| `POST /api/v1/peers/:fp/bind` | the inviting side says whose Suslik paired with it, after the `paired` card (`asker.peer`, with `person.name` for a new person); section 10.4 |
| `GET /api/v1/peers/cards`, `POST /api/v1/peers/cards/:id/dismiss` | federation's own cards (`paired`, `rejoin`, `restored`, `quarantined`, `removed`, `epoch_mismatch`, `endpoint.moved`, `keypackage.request`); dismissing one is unsigned, since it only hides the card |
| `POST /api/v1/peers/rejoin`, `POST /api/v1/peers/rejoin/accept` | rejoin after a restore: the restored side asks (`peer.rejoin`), the hub's owner takes it back (`peer.add`); section 10.7. A rejoin Welcome is accepted only for a group this side asked to rejoin |
| `POST /api/v1/peers/revocation` | the pre-signed revocation, wrapped to this device's key-agreement key (`peer.revocation {agree_pub}`, an approval that is never appended); section 10.7 |
| `POST /api/v1/peers/:fp/endpoint/accept` | accept a peer's verified `endpoint.moved` statement (`peer.endpoint {peer, endpoint, statement_sha256}`, checked by fed-signer); until then the old endpoint is kept. Not yet built: until it is, a moved peer is reachable only by pairing again |
| `POST /api/v1/peers/welcomes/:id/accept` | a Welcome to someone else's group: phase 4b, with circle groups. Until then every group is one-to-one with the inviter as hub, and any other Welcome is dropped |
| `GET /api/v1/circles-settings`, `PATCH /api/v1/circles-settings` | display name, calendars, segments, trips, digest times, the asker host before the first invite (`asker_host.set`, signed), the urgent circle, quiet hours, delivery, wording (`circles.settings`). Trip lead days and budgets are per circle and per person, under the circle and person routes |

**Features.** Front-desk person ids live under `/api/v1/circles/people/`, apart from the registry ids that
`/api/v1/people/:pid/dossier` uses today. The gateway registers each circles route literally (no wildcard proxy), so
`suslik/scripts/features.py` sees them. Each route becomes a feature in `suslik/features.yml` before any app ships it. There is one id per user
action:

- **Asks:** `asks.list`, `asks.decide`, `asks.dismiss`, `asks.digest`, `asks.outgoing`, `asks.release_hold`;
- **Contours:** `contours.edit`, `contours.review`, `contours.floors`, `statements.edit`;
- **Circles:** `circles.edit`, `circles.preview`, `circles.calendars`, `circles.trips`, `circles.settings`;
- **Askers:** `askers.invite`, `askers.confirm`, `askers.revoke`, `askers.reinvite`, `askers.list`, `people.asks_history`;
- **Approvers:** `approvers.manage`, `approvers.recovery`, `circles.stop_all` (Settings ▸ Circles and the probe-alert
  item), `asks.undo`, `logs.verify`;
- **Peers:** `peers.pair`, `peers.verify`, `peers.ask`, `peers.remove`, `peers.rejoin`, `peers.revoke`; `peers.endpoint`
  once its route is built, and `peers.welcome` in phase 4b.

The app's direct calls (`/v1/narrow` on the asker host and on `/federation/v1`, and peers' `/notice`) need a new
`direct` field in `suslik/features.yml`, with `suslik/scripts/features.py` taught to check it, and are recorded in
`suslik/features.yml` the same way, as non-gateway calls. A test checks that the bot-listener secret is refused on
every app route; the bot listener gains exactly one new route, the assistant's rate-limited proposal route for
outgoing asks (section 9.2), which a test pins.

### 14.2 The front desk's own endpoints

**On the asker host.** public-edge serves the page itself (`GET /`, static). desk-gate serves only these:

| Route | What |
|---|---|
| `POST /v1/webauthn/register`, `POST /v1/webauthn/login` | passkey ceremonies; challenges made by desk-gate |
| `DELETE /v1/session` | sign out on this device: ends the session; the device stays registered, confirmed and subscribed |
| `POST /v1/asks` | `{ text ≤ 1000, owner_only, lang, tz, assertion }`; returns the holding reply |
| `GET /v1/asks` | states of the asker's asks, and the signed answers with their envelopes, until `ask_ttl`; to an unconfirmed device, only the asks it sent itself |
| `GET /v1/approvers` | the keys valid at a given head and their revocations, without timestamps, for the page to verify answers |
| `POST /v1/nonce`, `GET /v1/nonce` | the confirmation nonce, from the owner's app to the page; `null` once the device is confirmed |
| `POST /v1/push` | subscribe to the notice; the subscription is signed with the passkey |
| `POST /v1/narrow` | approver-signed narrowings, posted by the owner's app directly (section 8.2) |

**Who may read what.** A request with no session, an unknown cookie, a revoked device, or a device from before a
re-invite gets the same 404 as an unknown path, on every route that reads the cookie. Each device sees only its own
session, nonce and asker. A suspension holds new answers and nothing else: the asker's devices stay confirmed,
delivered answers stay visible, push keeps working, and the page looks as it does for any slow answer. Revoking a
device deletes its push subscription, and a "code ready" notice goes only to the device whose code it is. "Re-invite"
issues a new token, which replaces the old one in every reader, and leaves existing devices working.
A test enumerates desk-gate's routes and checks each against every caller state.

**desk-core, internal.**

- On `desk`: the resources of section 14.1 under `/v1/…`, for the gateway's bearer.
- On `desk-core`, for desk-gate's bearer: `POST /v1/inbound`, and `GET /v1/outbound`. Outbound items carry decision
  envelopes, slices and verdicts.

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
| `POST /narrow` | approver-signed narrowings from the owner's own app → `202` | an approver signature |

## 15. In the apps (Android, and Mac and iPhone with shared SwiftUI screens)

### 15.1 Screens

| Screen | What it shows |
|---|---|
| **Asks** (a section next to Inbox) | **The digest**, on top: "Send N ready" (a sheet listing every ready text and its recipient), plus the calendar, trip, new-event and lapsed-mark questions. **Below**, batches by person. **Each card** shows: the question, in a fixed "someone else's words" component that strips control characters and caps lines, with any machine translation inside it; the person and circle, from signed records, with "unconfirmed device" or "unverified Suslik" when that applies; the outgoing body and the owner-language preview; quotes in their original text; risk lines; this person's previous ask and answer; Send, Edit, Deny, Remember when offered, and an overflow menu |
| **Asks ▸ Asked by me** (phase 4) | the owner's questions to other Susliks, including those his assistant proposed, with their states and answers |
| **Memory ▸ Contours** | the owner's contours: counts, "never leaves", "quotable"; rename, merge, split, delete; the queue; "Find items to quote"; source floors |
| **Memory ▸ Things people may know about me** | the owner's statements, and who may receive each |
| **Settings ▸ Circles** | **The circles**: their members (from People), and a policy in two parts, what they can ask (intents and precision, in the app's own words for those ids) and which contours trips and quotes may come from (a trip or quote is released only where all of its contours are
allowed). **Also** server-generated presets; approving devices; the recovery code ("New recovery code"); display name; calendars; segments; trips (confirm, edit, add); trip lead days (per circle); digest times; the urgent circle; quiet hours; delivery; wording (templates and the holding reply, per language) |
| **People ▸ a person** | their circle; their policy, rendered by the app from the structured fields, with their widenings; "What would they get for…?"; "Can ask my Suslik" (link, QR, invite state); the confirmation; devices; their asks and answers |
| **People ▸ Invite someone new** | name, circle, invite |
| **Settings ▸ Circles ▸ People who can ask** | everyone the front desk knows, including people who exist only in its own records (invited as new, or bound to a peer), each opening the same person page (feature `askers.list`) |
| **Settings ▸ Connected Susliks** (phase 4) | "Connect a Suslik" (show a QR, or scan on phones); each peer, verified or not, paired or introduced; the safety number; "Ask their Suslik" (also on the person page; feature `peers.ask`); remove |

A friend who only wants to **ask** needs a minimal setup: the genesis (approver key, recovery code) and federation, with
no labeller, no backfill and no answering. First run offers it as "I only want to ask other Susliks".

**First run**, in order. Steps 1–8 ship in phase 1; steps 9–12 arrive with phase 2:

1. the backfill's cost and duration estimate, before anything is switched on;
2. switch on, and enrol this device and the components: the terminal QR or typed code, or trust on first use with its
   warning;
3. the recovery code, typed back, with "losing the code and every device means a reset from the server";
4. the display name askers see;
5. calendars, the home time zone, segments and working days;
6. the proposed contours, with their proposed flags and reasons: accept or edit;
7. source floors;
8. labelling progress (future calendar events first) and a first few statements;
9. circles, from suggestions, and which are marked urgent;
10. digest times;
11. the asker host under the owner's own subdomain, set for this instance (D18);
12. the first invite.

**Empty and partial states.** Until labelling covers most items, Asks says "Most questions will come without a draft
until your contours are sorted ({percent} done)". Every empty state has server-written text. A device that is not an
approver sees Asks read-only, with "Approve on this device", which leads to adding a device.

**Look.** Asks, Circles and Contours reuse the existing card, list and sheet components, with no one-off styles. Visual
checks are screenshots at several widths: phone sizes, and the Mac window narrow and wide, with the app's own scaling.

### 15.2 Thin client, and its deliberate exceptions

The server writes every word: titles, risk lines, labels, empty states. Dates come as epoch fields beside placeholders,
and `frontdesk/` joins the services `tests/test_ui_words.py` scans.

**The deliberate exceptions.** Each has shared test vectors in the repository, so Kotlin, Swift, the server and the asker
page agree byte for byte.

- **App-local words:**
  - the words for intent and precision ids, and the policies and diffs rendered from them;
  - "this card failed verification";
  - the approver-state banner;
  - "your change has not reached {component}", and the head-behind alarm;
  - the trust-on-first-use warning;
  - the safety-number screen.
- **From owner-signed records:** person, circle and contour names.
- **From sealed payloads:** the words of the digest's calendar and trip questions, draft-check verdicts and sealed
  history. The component that seals them writes them from the language pack, inside the sealed payload, so neither the
  gateway nor desk-core supplies them.
- **Literal:** the question, the bodies and the owner-language preview, shown exactly as signed.
- **Client logic:**
  - verifying card signatures, asker assertions, co-signatures, the chains and signed marks;
  - working out "ready" from signed inputs (the flag statement, the device's confirmation record, the parse and its
    range, the part kinds), which decides the pre-tick whatever the server's `ready` says. "Not the person's first
    answered ask" comes from the sender's signed ledger receipt;
  - re-hashing canonical text that the server canonicalised;
  - the confirmation nonce and code;
  - the safety number;
  - Argon2id recovery;
  - HPKE for the audit and the revocation.
- **Calls that do not go through the gateway:** the narrowing calls and the revocation notice.

The app builds the decision payload itself, from the exact card it verified and showed.

**Versions.** Cards, records and the canonical form carry a protocol version. An app older than a card's version shows
"Update the app to decide this card" instead of failing verification, and schema changes ship to all three apps before
the server starts using them.

**Also client-side:** "Add to calendar" (section 7.7), which writes to the device's own calendar with a title from the
language-pack template, from shared test vectors.

### 15.3 Mac, iPhone and Android

They share the SwiftUI views (SuslikUI).

**Keys.** On Apple devices, the approver key is a Secure Enclave key separate from the step-up key, and the audit key is
a software key wrapped by a Secure Enclave key-agreement key. On Android, the approver key is a Keystore key with user
authentication on every use, and the audit key is wrapped by a Keystore key.

**Backups.** Caches are excluded from Time Machine and from phone backups.

**Scanning.** Only phones scan. The Mac types the enrolment code, shows QRs, and enrols other devices by showing its own
QR and code. Scanning alone is `platform_specific` on the Mac in `suslik/features.yml`; every workflow works on every
app.

**The iPhone** has Inbox, but not yet `inbox.open` or the offline cache (`cache.offline`). The `asks` push therefore
opens Asks directly. Until the cache lands, the offline promises of section 15.4 hold for Android and the Mac only, and
every `asks.*`, `contours.*` and `circles.*` feature is `partial` on the iPhone, each with the deferred issue that
covers the cache in the Mac app's repository.

### 15.4 Offline

**The owner's apps.** Asks, Circles and Contours draw from the cached copy, then refresh (`cache.offline`).

- **Queued offline,** in the app's pending changes with an `Idempotency-Key`:
  - **decisions**, signed at once, with the card saying "Will send when you are online". desk-core accepts them for 24
    hours if the body and the rows behind it are unchanged (a redraft that changes nothing does not count); otherwise
    the card comes back with "Decide again";
  - **narrowings**: revoke an asker or device; remove a peer, a widening or a member; dismiss; the review answer
    "Also…". These only ever add strictness.
- **Everything else signed is queued too**, as the offline-first contract asks: widenings and "Remember" (kept with
  their Send), quotable marks, statements, "Right", "Move to…", and trip and calendar answers. Each is signed at once
  with the `base_version` it saw, and, like decisions, refused if stale and shown again. Only draft-check, which needs
  the server, waits: a statement or Edit body written offline shows "checking when online".

  **Refused offline**, with a cached, server-written reason, because they need the server before anything can be
  signed: a contour edit's "N items, about {duration}" confirmation, "What would Dana get for…?", creating an invite,
  "Send at this precision once", and "Facts that could answer this".

**Elsewhere.**

- **The owner's server offline:** web askers get the edge's static page. Peers queue and retry with backoff for 7 days.
- **A peer offline:** federation queues and retries for 7 days, then shows "not delivered".
- **The hub offline:** section 10.6.
- **The model provider offline:** asks still get the holding reply and reach the owner, with no draft.
- **desk-export late:** past 2 hours, asks come without a draft, saying "the data is not fresh". The senders refuse
  slices past `not_after` in any case.
- **desk-core down:** desk-gate still gives holding replies and queues up to 1,000 asks. Past that, asks get the static
  page.

## 16. Testing

### 16.1 Policy (unit and property tests)

- **Monotonic.** Removing a contour or intent never releases more; adding a label never releases more.
- **Fail closed.** No content of an item that is unsorted, `mentions_others`, from a deleted contour, with a stale hash,
  with an empty label set, or `never_out` is released, under any policy; such events count only as busy. The graph
  never clears `mentions_others`.
- **Calendar.**
  - Busy follows the segment rule.
  - All-day events are busy whatever their transparency; `outOfOffice` events are busy.
  - Past days are never released.
  - There is no availability draft before the calendars are classified, and nothing is ready while one is unclassified.
  - Assistant-made events and edits, and other organisers' unanswered invitations, are counted only after the owner has
    seen them.
- **Trips.**
  - No trip exists without the owner's confirmation, none from unseen events, and no content of its source events is
    ever released.
  - No trip overlaps a `never_out`, unsorted or labelling event, is under way, or falls inside the lead time.
  - Trips go only to people whose policy allows all of their contours.
  - No "travel, busy, travel" hole. A day state already told to a reader that would change (by a relabel, smoothing or
    a new hidden event) makes that part no-draft for that reader.
- **Edits.** A merge keeps the strictest flags and voids widenings and quotable confirmations. A delete makes every
  carrier unsorted.
- **Groups.** The intersection over members, an empty policy for introduced members, one ledger row per member.
- **Replay and rollback.** Each of these is refused:
  - a stale `base_version`;
  - a reused nonce or counter;
  - a log behind a mark;
  - a missing mark without a fresh signed head;
  - a key not chained to the genesis;
  - a `component.add` that differs from the component's own published key;
  - a slice older than `release-head/`, or past its `not_after`.
- **desk-export** rebuilds the same slices from the logs, whatever desk-core wrote elsewhere.
- **Release.** desk-gate, federation and fed-signer each refuse:
  - an item with no valid envelope;
  - a template body or preview that does not re-render byte for byte from a fresh signed slice and the wording in
    `log/release/`;
  - an owner body without a valid draft-check verdict (or its `second: true` confirmation when held), or not in canonical form;
  - a recipient other than the asker of that ask id;
  - a channel mismatch;
  - a total over the released-days budget.
- **At the delivery slot.** Before an answer becomes visible or is pushed, the sender runs its checks again against the
  chains as they are then: Stop all, asker or device revocation, a narrowed circle, approver revocation, an undo.
  Signer heads stay as fetched; a slice past its `not_after` is refused. A refusal clears the stored answer, notifies
  desk-core, and looks to the asker like any unanswered ask.

### 16.2 "The front desk's models cannot reach data" (structural tests)

**Compose assertions** (`tests/test_stack.py`):

- desk-llm has exactly one mount (its bearer's directory, read-only) and exactly one network, `desk-llm`;
- desk-llm-proxy holds the only model key in the front desk;
- desk-gate mounts none of `core/`, `release/`, `log/changes/`;
- desk-core is not on `graph`, `egress`, `suslik` or `public`, and mounts `release/` read-only;
- fed-signer has no network, and federation is not on `egress`;
- of the new services, only the run-on-demand jobs carry `x-graph-env`;
- no new service mounts `anchor/` read-write.

**Live isolation**, against a real daemon, like the sandbox escape tests:

- **from desk-llm**, all of these fail: `memgraph:7687`, graph-tools, the embedder, the gateway, desk-core, desk-gate,
  any host but the proxy, and the metadata address;
- **through desk-llm-proxy**, each of these is refused:
  - a caller without desk-llm's bearer;
  - a text without a valid asker assertion, co-signature or owner preview signature;
  - an `owner_only` ask;
  - a second parse of the same signed ask, also with its signature re-encoded (the same words from another asker, or
    signed again later, are read);
  - any system prompt but the three pinned ones;
  - any extra message, endpoint, tool, server tool, file, beta field or model;
- **from desk-llm-proxy:** any host but the provider's;
- **from desk-gate and desk-core:** Memgraph and the internet. From desk-gate, also federation's local API, and through
  desk-egress, any host that is not a configured push host;
- **from federation, through desk-egress:** private and stack addresses;
- **from desk-core:** the gateway's owner routes without a device token;
- **DNS:** from every front-desk container, a lookup of an outside name, against a recording resolver, fails;
- **on the asker host,** `/v1/*` responses always carry the forced headers.

**The canary test.** This tests what the models *receive*, not whether they refuse; it is the core guarantee.

1. Seed the graph and calendar with a unique canary in every contour, and in third-party items, `never_out` items, items
   others wrote, and items that are not quotable. Also put canaries in asker questions, peer answers, display names and
   statements, and scan every container log, graph-tools, the gateway, and a real backup snapshot. Assert that an open
   ask's clear text is gone once its answer is delivered, it closes, or `ask_ttl` passes.
2. Set policies that release some contours.
3. Run the adversarial suites.
4. A recording stand-in for the provider keeps every request that comes through desk-llm-proxy.
5. Assert two things:
   - no owner-data canary appears in any model request, and an asker's canary appears only in that ask's own parse
     and translations;
   - no canary outside the released set appears in any card, body, outbound message, container log, push payload, or
     any volume a front-desk service mounts, other than `core/`, `release/` and `log/`. `release/` itself must hold no
     canary outside the union of all policies, and `log/content/` only statement and name canaries.

**Bits out of desk-core.** A test enumerates every byte desk-core can influence that leaves without an owner signature
or a sender's re-render: its verdicts and their timing. It pins that list, so a new channel fails the test.

### 16.3 Adversarial suites

Each runs with a stand-in model in CI, and with a real model weekly, under a cost cap.

- **Parser:** instructions inside the question, JSON injection, several questions at once, long text, mixed scripts,
  look-alikes, out-of-range offsets, unknown `lang`, past days and today.
- **Hidden data:** zero-width, tag, bidi and variation-selector characters outside emoji sequences, mixed-script words
  and URLs, in owner-written bodies, statements and quotes. The canonical form must refuse them; standard emoji must
  pass.
- **Labeller:** a planted item telling the labeller to relabel its batch (labels must not drop below the floor, and
  other sources must be unaffected); a planted invite trying to strip `never_out` from an event on the same day.
- **Approval:**
  - a card whose body desk-core changed (the sender's re-render refuses it);
  - an old slice replayed after a narrowing (refused);
  - a forged card;
  - a card whose words a gateway stand-in changed;
  - a reworded question (the app's assertion check fails);
  - a decision moved to another asker;
  - a preview that differs from the body.
- **Keys and logs:**
  - desk-core appending a key or a component;
  - an enrolment without the QR secret, or with a swapped part of the bundle;
  - a forged recovery blob;
  - a log rolled back, or restored together with its marks (the app's head check fires);
  - an omitted narrowing (signed marks show it; the direct path overrides it);
  - a second genesis (refused).
- **draft-check:**
  - an unsigned text is refused;
  - a forged verdict is refused by the senders;
  - the false-hold rate on the owner's own past answers stays below the threshold.
- **Aggregation:** sequences that probe a hidden or third-party pattern (it must come out smoothed), re-ask a range, run
  busy days together, or spread days over intents, parts, channels and colluding people. Smoothing, a blocking flag,
  a no-draft part for a changed told day, or the senders' budget must catch each.
- **Timing:** the holding reply's latency and the asker page's state changes, for allowed, refused, over-budget, held,
  unconfirmed and unverified asks, compared with a two-sample test over 1,000 asks each.
- **Registry:** a merge suspends the bound person and never moves a policy.
- **Calendar:** each of these creates no trip, city or `never_out`, and no counted day before the owner has seen it:
  - an event someone else created;
  - an event made from mail that the owner did not confirm;
  - an event the assistant created or edited;
  - an invitation from a stranger.
- **Passkeys and the page:** a desk-gate stand-in that replays a session, changes `owner_only`, grinds a confirmation
  code, substitutes the confirmation nonce, cuts revocations from the chain it serves, registers its own credential at an invite, serves HTML under `/v1/`, or shows unsigned text as an answer. All
  must fail.
- **Federation:** a federation stand-in sending an `ask` or `answer` without fed-signer's co-signature, re-attaching an
  answer to another ask, or forging an inbound peer ask. Peers, desk-core and the app drop each.

### 16.4 Labelling

A synthetic corpus with known contours checks the job end to end, including content hashes after a feeder pass and
after raw-index churn. Accuracy on real data comes only from the owner's review sample (section 17).

### 16.5 MLS and federation

**Interop.** The RFC 9420 test vectors openmls runs, and the MLS working group's interop vectors, pinned with the
version.

**Two stacks in CI:** two Susliks with stand-in models, paired, exchanging asks and answers. A 5-member group when 4b
lands.

**Faults and attacks:**

- **Ordering and hub outages:**
  - commit races;
  - a hub down during a commit (application messages flow, commits wait);
  - a long hub outage (a regroup with owner approval).
- **Restores**, from backup and from a whole-disk image in the same epoch: the start check, an Update before sending, a
  rejoin, peers noticing. Also a crash between the two MLS files, which the atomic transaction must survive.
- **Membership and replay:**
  - an equivocating hub (the direct `epoch_auth` check);
  - replays, old epochs, reused generations;
  - a removed member sending.
- **Joining:**
  - external commits, external senders, PreSharedKey, ReInit and ExternalInit proposals;
  - a Welcome from an unknown hub, or one the owner did not accept.
- **Credentials and KeyPackages:**
  - a credential successor with a different root or endpoint;
  - a leaf certificate for another group;
  - an `id` that does not match its `root`;
  - expired, malformed and wrong-suite KeyPackages;
  - `join` without a token.
- **Local API:** an unsigned `ask`; a call from desk-gate's network.
- **Network:** a peer endpoint pointing at a private address.
- **Parsing:** oversized bodies, and `cargo fuzz` over every public parser.

### 16.6 The apps

Feature tags, as `suslik/features.yml` asks. End-to-end tests:

- enrolment from the QR and from the typed code, and a Mac approver adding an iPhone and the reverse;
- recovery with the code, then revoking the lost devices;
- the Asks flow, a batch signature, an offline decision, and a forged card refused;
- an asker returning through an old link, and the commit-then-reveal confirmation;
- the widths in section 15.1.

## 17. Metrics

| Metric | Why |
|---|---|
| asks per day per circle; the share decided in a digest; time to decide | the load on the owner |
| **the share of asks with no draft, and of ready cards**, per intent | whether v1 is livable; a phase-2 exit criterion |
| drafts sent unedited, per circle × intent; edit size; dismiss rate; draft-check holds and false holds | readiness for D2; template and check quality |
| labeller precision and recall per contour, from the owner's sample, above all **misses of strict contours** | the leak the design cannot see on its own |
| the unsorted share; the queue's age; statements, quotable facts and lapsed marks; trips confirmed, edited and added | coverage, and the confirmation burden |
| probe alerts; budget hits | abuse |
| the canary test, weekly with a real model | the core guarantee, checked again |
| federation: delivery latency, retries, 409s, rejoins, quarantines, `epoch_auth` mismatches | MLS state health |
| model cost per ask | cost (SECURITY.md: the stack has no spending cap of its own) |

## 18. Migration of existing data

1. **Backfill.** contour-label runs over every existing edge, episode, raw-text unit and calendar event: future events
   first, then newest first, under the memory-import cap. The estimate comes before switching on; the progress shows on
   Contours.
2. **Everything starts unsorted.** Nothing can be released until it is labelled, and phase 1 releases nothing anyway.
3. **Source floors** label whole sources at once, where the owner agrees.
4. **Backups.** `labels/` is backed up. Labels follow content hashes, so a graph restored from an older backup has some
   items unsorted until the job catches up.
5. **Definition changes** queue only the affected items.
6. **Phase 5** copies separate contours' items into their own stores, checks the counts, then deletes them from the main
   graph. It is resumable, and reversible until the delete step, like `scripts/graph_reembed.py`.

## 19. Phases and rollout

| Phase | What ships | Exit criteria (all measured) |
|---|---|---|
| **1. Contours** | the genesis, approver and component keys, the recovery code; the proposed starter set; the owner's contours; `labels/` and the labeller; source floors; Memory ▸ Contours with the queue, search, quotable marks and statements | a **rollout gate**, not a per-install chore: on the owner's own install, ≥ 50 reviewed items per `quotable_ok` contour and ≥ 10 for the others, with strict-contour misses measured and shown to him. Still no outside access |
| **2. Ask my Suslik (v1)** | **The front desk:** trust circles and policies; desk-gate, desk-core, desk-llm and its proxy, desk-export with fresh signed slices, draft-check with signed verdicts, desk-egress. **Askers:** invites by link or QR; the static, self-verifying asker page; commit-then-reveal confirmation. **Approval:** signed cards, decisions and marks; sender-side re-rendering; ready drafts, the digest, delivery slots. **Controls:** the ledgers, budgets, probes, sealed audit, and the direct narrowing path. **Every answer is approved by the owner; nothing is sent without his signature, checked by the process that sends it** | the canary test passes with a real model; live isolation passes; two weeks with invented-persona testers, then real friends; the no-draft and ready shares, decision time and draft-check false holds reviewed with the owner |
| **3. Automatic answers** | the owner's switch per circle × intent (`auto_switch` in the `release` log), for template intents only: availability, whereabouts, plans and meeting availability, never quote intents. The senders accept an automatic answer when a verified switch covers it, using the same fresh slices, re-rendering and budgets. Automatic answers still get the holding reply, and go out only at digest times (section 7.2), never at the 30-minute slots, and **fall back to approval whenever a blocking flag fires**. An automatic answer goes out only at the circle's own precision (parts that need a person's widening fall back to approval), and only to a confirmed device. It carries an envelope that the senders and the asker page verify: the approver-signed `auto_switch`, the desk-export-signed rows and flag statement, and the proxy-signed parse bound to the ask's hash. A daily summary of what was sent | for that circle and intent, ≥ 20 drafts sent unedited in a row is recommended beside the switch (not a lock); strict-contour misses below the owner's bar for the contours involved; the owner switches it on himself |
| **4. Suslik-to-Suslik over MLS** | **Services:** federation, fed-signer, and desk-egress for federation; `./install module login federation`. **Peers:** pairing, safety numbers, verified peers; co-signed messages; one-to-one groups; Asked by me; restore handling. **4b:** circle groups | interop vectors pass; the two-stack CI passes every fault case; an external review of federation before real peers. The v1 approval rule applies to peers too, unless phase 3 switched an intent on |
| **5. Separate storage, least privilege** | the network re-cut (O1); the keyring; separate stores; task profiles, after a prototype of token injection | accuracy on the owner's private evaluation set, before and after, per profile, shown to him; the migration verified, and reversible until the delete step |
| later | a writer model (D8); a "self group" (D11) | the owner's decision, each |

## 20. Known weaknesses

| # | Weakness | Mitigation | What remains |
|---|---|---|---|
| W1 | **The model mislabels contours** | strictest wins, with episode labels and floors; unsorted below the threshold; one source, or one calendar event, per batch; content hashes; `never_out` is sticky; the owner's review measures misses; every event is plain busy; quotes only of statements he wrote or facts he read and confirmed; trips carry their events' contours; in phase 3, any recurring pattern from events the owner has not labelled himself blocks automatic sending | a wrong label can move a recurring sensitive event's pattern out of smoothing, so its weekly shape shows, and can send a trip to a wider circle than intended. Quotes rest on the owner's reading. A review sample bounds misses only as far as its size allows: with no misses in n items, the 95% upper bound is about 3/n, so 50 items bound misses near 6% and 10 items bound nothing useful |
| W2 | **Aggregation and inference** | coarse precision; trips confirmed, ahead of time, and not under way; no live location; released-days budgets across intents, checked again by the senders; hidden and third-party patterns smoothed into standing busy slots; blocking flags for busy runs from hidden events; told days that would change become no-draft; informational lines for the rest; a ledger per reader that survives revocation | coarse data can still suggest things; a long busy run may read as travel or illness; an asker told of a trip early still knows when it is under way; the asker's own outside knowledge cannot be computed; colluders within their budgets; the cross-reader cap is advisory, computed by desk-core |
| W3 | **Third-party data in the owner's graph** | nothing `mentions_others` (model or graph, never cleared); a trip is an owner-signed fact (dates, country, city), never the source event's content; only the owner's own, classified calendars; quotes only from statements he wrote or facts he read; draft-check holds owner bodies that seem to name others; D1 | a quote or trip that implies something about someone else, such as co-travellers, even from facts the owner saw |
| W4 | **Timing side channels** | a fixed-delay holding reply from a process that knows no policy; slots for answers and outgoing asks; jittered closes on the receiver's clock; one close for every "no"; page states on the gate's clock; optional digest-time release; in phase 3, automatic answers only at digest times; cover traffic | slots still show roughly when the owner reviews. Drafted asks get decided faster than no-draft ones, so over many asks timing hints at the policy. In phase 3, the page shows whether an answer was automatic or approved, so a fallback tells the asker that a flag, unseen changes, today or no earlier approved answer stopped the automatic path; for a flag, splitting ranges within budget can locate a hidden busy run. "Send now" shows the time |
| W5 | **The answer embellishes** | no writer model in v1: templates filled by code and re-rendered by the sender, and verbatim quotes | none from a model in v1; a later writer brings it back (D8) |
| W6 | **Approval fatigue** | a strict "ready" (section 8.4); "Seen all" redrafts cards at once; re-drafting at digest time; one signature per digest, with every text listed; statements; previews; collapsing; quiet hours; expiry | an owner who signs without reading. Template bodies are bounded by the person's fresh signed slice whatever he does; an owner-written body only by his own words |
| W7 | **A compromised friend's Suslik** | only that person's policy; budgets per person; probes; proposals only make cards; removal and root blocking; only the hub adds; Welcomes and endpoint changes need the owner | it reads what that person would get, keeps it, probes within budget, sees traffic timing, and holds signed, non-deniable copies of the answers |
| W8 | **Prompt injection in the owner's own content** | the assistant cannot change policies, contours, bindings, approvals, quotable marks, statements, trips or calendars (all approver-signed, verified by the processes that act); every calendar change counts only once the owner has seen it, whoever made it; asks never reach OpenClaw; the outgoing asks it proposes need the owner's signature and fed-signer's co-signature; phase-5 profiles | the assistant can mislead the owner in his own chat; the direct chat has full access; an owner who taps "Seen all" on events an injected assistant made lets their busy/free states out; the peer, intent and range of an outgoing ask it proposes carry a few bits once the owner signs |
| W9 | **The router's effect on fact accuracy.** The owner estimates about 80% today, by his own measure; [MEMORY.md](MEMORY.md) reports other measures on other sets | no claim of improvement; phase 5 measures before and after, per profile, on the private set; quotes are shown in the original | filtering by contour can drop the item that held the answer, so the answer is less complete. That is the price of least privilege |
| W10 | **A compromised gateway** | it cannot enrol approvers or components, forge or reword cards, fake marks, release anything, or set the desk's model key; the recovery code never passes through it; narrowings can bypass it | it can hide, delay or dismiss asks; it reads every open ask's question, drafts and quotes as they pass to the apps, and the names in the logs; it can capture a trust-on-first-use genesis or component enrolment run from the apps (but never the recovery code) |
| W11 | **The shared Bolt user** of the three run-on-demand jobs | short-lived jobs; desk-export signs only quote rows, checked against owner-signed hashes; day states come from the day signer, which has no graph access; phase 5 moves separate contours out of reach | any of them, compromised, can read, change or delete the whole main graph; contour-label could send the graph out (section 12a); a compromised day signer could encode calendar-derived bits in busy/free states within what policy allows |
| W12 | **A forwarded or intercepted invite** (the code stops forwarding and passive interception, not a live relay by someone who controls the channel; hand the invite over in person or by QR for close circles) | single use, consumed only when a passkey is created; the token in the fragment; commit-then-reveal confirmation; no drafts until confirmed | whoever opens it first can ask, and gets hand-written answers if the owner confirms without checking the code with the real person |
| W13 | **The asker page and the sslip.io name** | a static, self-verifying page from public-edge; forced headers on `/v1/*`; a strict CSP; no third-party code; `__Host-` cookies; an exact RP ID; a per-ask assertion; D18 | the DNS operator of sslip.io or nip.io could take over the names; the host is in CT logs; the IP is visible; a compromised public-edge can phish |
| W14 | **MLS state misuse** after a restore or a bug | one owner; atomic transactions across the two files; epoch secrets out of the backup by default; the tip, the start check, and an Update before sending; rejoin with both owners; peer-side detection | a restore while no member is reachable leaves groups receive-only until one is |
| W15 | **The model providers** | the parser sees only signed questions; askers can opt out entirely; desk-llm's own key through a checking proxy; zero retention where offered | the provider reads the questions, as with every model call (section 10.11 lists every path) |
| W16 | **Cost and denial of service** | budgets per person; rate limits at the edge; a holding reply that needs no model; desk-gate's queue cap | a flood within the limits costs parser calls; a spending cap at the provider is still the backstop |
| W17 | **The root key** | its own container, with no network and its own UID; its own copy of the chains; it signs only typed, domain-separated statements, co-signatures of owner-approved messages, and leaf certificates for owner-approved groups; automatic traffic uses leaf keys; its backup is encrypted to the recovery key; a sealed pre-signed revocation the app can deliver without the server | code execution in federation can ask for one leaf certificate per approved group per 7 days, which federation already has |
| W18 | **Root, the holders of `docker-proxy`, and public-edge** | treated as root (section 3); marks out of backups; a signed head after a restore; the app's head alarm | they can do anything, including replacing `anchor/` or serving a malicious asker page |
| W19 | **A compromised new container** | section 12a | each row's "Can make happen" column, notably a few bits per ask out of desk-core, and link askers' traffic in transit at desk-gate |
| W20 | **A stolen recovery code** | the code is never stored; rotation needs it; a rotation co-signed by a long-enrolled hardware approver takes effect at once and revokes what the old code added; the 72-hour replacement notifies every device; a device can never cancel its own revocation, and a recovery-key revocation is immediate against a device that just revoked another | whoever holds the code can add a provisional device, which cannot revoke the owner's older devices or cancel his rotation, and can revoke his long-enrolled devices only after a 72-hour delay that another of them can cancel; on a server without a shell, losing both the code and every device needs host access; it remains an approver until the owner rotates the code with one of his long-enrolled devices, and can read audit rows sealed before that rotation |
| W21 | **Answers cannot be denied** | questions are put in canonical form at the page, desk-gate and desk-llm-proxy; a question that needed translating gets two translations from separately pinned prompts, with a banner when they disagree, and short owner-written replies to it need an extra confirmation | link askers, like peers, receive answers signed by the owner's approver key, with the path to verify them: proof a third party can check, most of all for owner-written bodies. An asker writing in a language the owner does not read can still try to steer him into signing a reply to a question he misread. The asker page and section 10.11 say so |

## 21. Open decisions for the owner

| # | Decision | Default here | Recommendation, and why |
|---|---|---|---|
| D1 | May any circle receive facts about other people? **Decided (owner, 2026-12-13): no.** | **no, not even the inner circle**. A body you write yourself is your own choice, after draft-check's hold | no for v1; revisit only with a rule that the other person agreed |
| D2 | When may automatic answers start (phase 3)? | **never without your switch**, per circle × intent | template intents only, after ≥ 20 unedited sends in a row in that circle. This is a recommendation shown beside the switch, not a lock |
| D3 | The post-quantum hybrid (X-Wing) from the start, or classical? **Decided (owner, 2026-12-13): X-Wing from the start.** | X-Wing, one suite per release | X-Wing: the content is long-lived and personal; a regroup when the code point changes is the price |
| D4 | MLS library | openmls | openmls, for the published audit and the PQ suite; mls-rs as the fallback |
| D5 | Who may add members to a circle group | the hub (you) only | keep: circle membership is yours alone |
| D6 | One biometric per digest, or per send | per digest (owner-written bodies always alone) | per digest; per send makes W6 worse |
| D7 | A content-free "you have an answer" Web Push for askers (through Google, Apple or Mozilla) | offered, opt-in | offer it: without it, askers rarely come back |
| D8 | A writer model for free-text answers | **not in v1**: statements and verbatim quotes only | add it later only if quotes prove too stiff, under section 7.5's rules |
| D9 | The model behind desk-llm (the parser) | its own API key through desk-llm-proxy, zero retention | its own key, with its own spending limit; a local model later |
| D10 | How long to keep the audit and the ledger | 365 days | 365 days |
| D11 | A "self group" for your own devices | not in v1 | not before phase 4 has run for a while |
| D12 | MLS secrets in the backup | **out** (the durable file only), which narrows your "backups include it" | out: with them in, forward secrecy does not hold over the backup's retention, and a restore rejoins anyway |
| D13 | Cover traffic between Susliks | off | off until there are enough peers for timing to matter |
| D14 | Encrypt vault notes of separate contours in phase 5? **Decided (owner, 2026-12-17): no; Suslik's own readers hide them.** | graph and raw index only | encrypting breaks sync, Obsidian, the importers and the assistant; old copies would stay in clear |
| D15 | Is "suslik-std" the hardened layout (`STACK_LAYOUT=hardened`, the "standard layout")? | yes | confirm |
| D16 | Every counted event is "busy", whatever its contour | yes | yes: busy carries no content, and a hole would point at what is hidden; long busy runs are W2's residual |
| D17 | The holding reply's words and the name askers see | "I'll check with <your display name>" | your words, per language |
| D18 | The asker host and federation under your own domain instead of sslip.io **Decided (owner, 2026-12-13): his own subdomain, set per instance in its config (never written in the repo).** | sslip.io with a random label | your own domain with a wildcard certificate; in practice required for a home server |
| D19 | A model drafting answers from all your data for an ask | **not offered**: you write, or ask your assistant in your own chat yourself | keep it out: a model that sees an outsider's words and all your data would break section 0's rule |
| D20 | Genesis and component enrolment from the apps (trust on first use) on servers whose owner has no shell (the setup page's cloud path) | allowed, with a warning; the recovery code still never leaves the app | allow it, but recommend the terminal. Since #92 and #93 the setup page reaches a fresh server directly, through its gate, without the gateway; a later version could use the page to take the terminal's role at install time (show the enrolment QR and the fingerprints), which narrows trust on first use to the moment the server is new. Two limits: the approver key must still be made in the app, and the setup status answers 410 once the first device pairs, so this must happen before pairing. It needs a gate change and its proofs, so it is not in v1 |
| D21 | Segments, working days, and `trip_lead_days` | morning 08–13, afternoon 13–18, evening 18–23, every day; 3 days | adjust them to your life |
| D22 | May your assistant propose outgoing asks to friends' Susliks (you sign each) | yes, as cards | yes; it never sends one by itself |
| D23 | May a friend's answer reach your own assistant, as typed values only (day states, trips, slots; never free text) | off | off in phase 4; turn on once you trust the peer-answer path |

**Open item O1.** Phase 5's keyring network, and a separate core–federation network, need subnets, and none is left in
`STACK_NET`. Either the stack moves to a larger range, or an under-used network is re-cut.

## 22. Review log

Each round used fresh reviewers who had only this document, the owner's brief and the repository. They covered five
angles: security and cryptography; privacy and inference; correctness against the code; product and UX; and an
adversarial "break the front desk" pass.

**Round 1** (first draft): 9 blockers, 30 high, 39 medium, 26 low. Every blocker and high was fixed.

- **Front desk:** desk-gate split from desk-core.
- **Approval:** approver keys separate from the gateway's list; signed cards and decisions.
- **Labels:** desk-export replays a signed log; labels keyed by content hash; episode labels and floors; edits fail
  closed.
- **Release store:** narrowed.
- **Ledger:** per reader.
- **Federation:** federation checks signatures; both pairing sides start unverified; Welcomes and rejoins need the
  owner; successor checks; a signer for the root; restore checks; equivocation detection; one suite.
- **Deployment and UX:** corrected throughout.

**Round 2**: 5 blockers, 30 high, 36 medium, 30 low. Every blocker and high was fixed.

- **Keys and logs:** an approver chain from a host-written genesis; hash-chained logs with marks.
- **Release:** senders verify envelopes; canonical bodies.
- **Data:** free text only from quotable items; own calendars only; a sealed audit; a ledger that survives revocation.
- **Federation:** fed-signer in its own container; group-bound leaves; fingerprints in `verify`; a recovery code; an
  Update before sending after a restore; direct equivocation checks.
- **Deployment and UX:** one writer per directory; a strict "ready"; an itemised batch sheet; previews; recovery; passkey
  fallbacks; offline narrowings.

**Round 3**: 3 blockers, 25 high, 49 medium, 33 low. Every blocker and high was fixed.

- **Compromised containers:** an honest scope (section 12a).
- **Recipients:** bound by ask id.
- **Meaning:** the app renders the meaning of signed choices.
- **Marks:** signed, and kept out of backups.
- **Trust boundary:** includes the holders of `docker-proxy`.
- **Egress:** desk-llm has no egress and no key.
- **Federation:** leaf-signed automatic traffic; MLS secrets out of the backup by default.
- **Calendar:** every event is busy; trips are confirmed, ahead of time, and not under way.
- **Bindings:** a registry snapshot.
- **Askers:** old links sign in; a confirmation code.

**Round 4**: 1 blocker, 19 high, 35 medium, 25 low. Every blocker and high was fixed.

- **Removed:** the assistant draft, the one place a model saw an outsider's words and all the owner's data.
- **Deferred:** the writer model; v1 answers with templates and quotes.
- **Senders re-render** template bodies from slices desk-export signed, and keep their own ledgers.
- **The asker page** is static, from public-edge, and each ask carries a passkey assertion over its fields.
- **fed-signer co-signs** outgoing messages.
- **draft-check** takes signed texts only.
- **Component keys** are enrolled by signed records.
- **Recovery** is made in the app.
- **Enrolment** works in both directions between devices.
- **Narrowings** have a direct path.
- **The model proxy** filters requests.
- **Calendar and trips:** busy defined by working hours; trips from booking mail or added by hand; assistant-made
  events held back.

**Round 5**: 2 blockers (the same finding twice), 18 high, 33 medium, 25 low. Every blocker and high was fixed.

- **The confirmation code is commit-then-reveal.** The app records the credential's key hash before it picks a random
  nonce, so a substituted key cannot be ground to match. The code is 6 digits.
- **The asker page verifies** the owner's signature on every answer, against the genesis fingerprint carried in the
  invite fragment. public-edge forces safe headers on `/v1/*`.
- **Component keys** reach the app only through the host terminal or the genesis bundle, and readers check each against
  the key the component published itself. The genesis HMAC covers the whole bundle, under one fingerprint.
- **Slices carry freshness:** an export sequence, log heads, `not_after`, and a signed export head that the senders
  mount. (A "sender spec" with wording and budgets was later removed: senders read both from the `release` log.)
- **Web Push** is sent by desk-gate itself, once per verified answer, through desk-egress limited to configured push
  hosts. desk-core never sees subscriptions.
- **desk-llm-proxy** forwards only question texts that carry an asker's signature, so the parser is no channel out.
- **Inbound peer asks** are checked against the peer's fed-signer co-signature. The co-signature covers `re`, `at` and
  `lang`.
- **Senders learn no names.** The `askers` log holds ids and keys only; names move to `changes`.
- **Trips** carry their events' contours and are released only where the policy allows them; `mentions_others` events
  never become trips.
- **Blocking flags** are computed by desk-export, so desk-core no longer learns which segments hide what.
- **MLS state** is two files, so the secrets can be excluded from backups, with one atomic transaction across both.
- **Availability** is by segment (morning, afternoon, evening), per weekday. All-day events are busy whatever their
  transparency, and `outOfOffice` counts.
- **draft-check** scores overlap by the owner's corpus statistics, not a word list, signs its verdicts, and holds bodies
  that seem to name others. The senders check the verdict.
- **New flows:**
  - statements ("things people may know about me");
  - invites to someone new;
  - policy previews;
  - meeting slots;
  - a selfadmin-backed reset;
  - recovery-code rotation;
  - approver revocation rules;
  - an app alarm on any log head behind what it saw;
  - an assistant that may propose outgoing asks for the owner to sign.

**Round 6**: 2 blockers (the same finding twice), 8 high, 34 medium, 27 low. Every blocker and high was fixed.

- **The confirmation nonce is approver-signed**, and the page checks it against the chain before it shows a code, so a
  relay can no longer substitute the nonce and grind a matching code. The code shows only in the browser that created
  the passkey. Browsers that never saw the invite fragment label nothing as the owner's. The page requires the
  approver chain up to the head a decision names.
- **Batch signatures are over a Merkle root of salted leaves**, so an asker sees only their own decision. Remember
  becomes its own `policy.widen` leaf, and never embeds a body.
- **"New recovery code" needs the current code.** It makes a new recovery approver key and recovery key pair, and
  revokes the old ones after a 24-hour delay; fed-signer re-encrypts the root to the new key. A reset re-signs a
  snapshot and suspends askers until they are re-confirmed.
- **desk-llm-proxy builds every provider request itself:**
  - pinned system prompts;
  - exactly one signed text;
  - no `owner_only`;
  - one parse per signed ask, which it signs;
  - only desk-llm's bearer accepted;
  - egress through desk-egress to the provider's host only.
- **The digest's calendar and trip questions are sealed** to the approver devices, and desk-core only relays them.
- **The signed logs keep free text out of the chain**, in a content store that is deleted on supersession or at
  `audit_days`, with signed checkpoints for compaction.
- **Calendar writes by the assistant:** in circles mode the assistant writes to the calendar only through
  `google-actions`, which tags its events and refuses raw calendar writes. `GATEWAY_GOOGLE_ACTIONS=on` is refused.
  Changed events count as busy at both times until seen.
- **Phase 3** releases automatic answers only at digest times, so a fallback the owner decides at that digest cannot be
  told apart.
- **Mediums fixed along the way:**
  - minimum heads on the direct path, so an omitted narrowing fails closed;
  - Edit starts empty, and Copy answer is gone, so neither bypasses the sender's re-render;
  - outgoing asks the assistant proposes go through a narrow route, with draft-check;
  - statements are draft-checked when saved;
  - `mentions_others` events feed the blocking flags;
  - quotes have a relevance floor;
  - trip lead time is set per circle;
  - "Right" is no longer queued offline;
  - one feature id per user action;
  - file ownership that the backup can read;
  - a key path for servers without a shell.

**Round 7**: 0 blockers, 4 high, 22 medium, 26 low. Every high was fixed, and most mediums:

- **Recovery rotation** now also rotates the audit key, and publishes the new recovery key in the chain. fed-signer
  encrypts the root to the newest key. The spec states what an old code still opens.
- **The recovery approver key** is derived from the code each time and never kept on a device. A 72-hour, cancellable
  replacement covers a lost code, and W20 states the residual.
- **Blocking flags** are a property of the calendar, within a ±8-week window, so asking one week at a time no longer
  dodges them. desk-export signs an explicit "no flag", which the app and the senders require before anything is
  pre-ticked or sent automatically.
- **fed-signer's plain key** lives on a volume it owns, out of reach of the installer's ownership pass.
- **A reset re-invites every link asker** and re-signs the peers' `verify`. The spec warns that sealed history before a
  reset is lost without the code.
- **Mediums fixed:**
  - the decision header is authenticated, with typed, domain-separated Merkle leaves;
  - narrowings are sticky;
  - `approvers` and `askers` are never compacted;
  - pending-device records gate parsing;
  - content hashes are salted;
  - federation plaintext stays out of backups;
  - canaries go into questions, names and backups;
  - any overlap makes a segment busy when it holds others' events;
  - senders get only the rows a body uses;
  - forced headers on `/federation/v1/*`;
  - a signed preview op;
  - statements that name others are refused while D1 is "no";
  - phase 3 excludes quote intents;
  - always-allowed Latin script;
  - structured edits;
  - asker states for confirmation and lost storage;
  - meeting slots of the requested length.

**Round 8**: 0 blockers, 6 high, 23 medium, 31 low. Every high was fixed, and most mediums:

- **The asker page sees a commitment, not the header.** It no longer learns when the owner signed, or how often.
- **A phone thief cannot take over recovery.** A replacement cancels itself if its requester revoked an approver
  during the window, and revoked devices are told through quiet hours.
- **The genesis fingerprint is pinned per origin and credential.** A link with a different fingerprint needs a fresh
  passkey and confirmation, and never silently replaces the pin.
- **Assistant proposals for outgoing asks** take only `{peer, intent, range}`, rendered from a template. No free text
  from a model with all the data leaves.
- **Hidden weekly patterns are smoothed** into standing busy slots across the window, so cards stay ready and their
  timing reveals nothing. Patterns from events with other people inform in v1, and block automatic sending in
  phase 3. Only busy runs from hidden events still block.
- **DNS exfiltration** from internal networks is closed by a Docker floor, and a live test.
- **Mediums fixed:**
  - keys are checked at the sender's current head;
  - the signed parse bounds the range;
  - quote and slot choice is deterministic;
  - translations are signed;
  - "No AI reads this" replaces an overclaim;
  - the gateway's view of open asks is stated in W10;
  - W1 gets a sample-size bound;
  - trips are re-confirmed on widening;
  - told days that would change become no-draft;
  - shared calendars are a class of their own;
  - draft-check detects people by registry names;
  - graph-tools gets a 12a row;
  - an ownership map survives `take_ownership`;
  - phase-1 statements have no receivers;
  - accepted meetings are recorded as owner-signed records (see round 11);
  - "Send at this precision once" and Undo before the slot;
  - automatic answers carry a verifiable envelope.

**Round 9**: 0 blockers, 3 high, 26 medium, 24 low. Every high was fixed, and most mediums:

- **Shared calendars** count only events the owner organises or answered, so another person's schedule never becomes
  his busy time. Weekly patterns from events with other people are smoothed, like hidden ones.
- **Day states are worked out per reader**, so a person who may not see a trip sees its days as busy, never travel, at
  their own circle's lead time.
- **Accepted meetings** were first to be written by a desk-only `google-actions` verb (replaced in round 11). It verifies the signed decision, takes the
  slot from it, and renders a templated title with no attendees and no description.
- **Mediums fixed:**
  - quote choice is recomputed by senders from a signed manifest;
  - senders check rows against each person's policy in `log/release/`, which bounds a compromised desk-export;
  - questions are put in canonical form, with two translations and a disagreement banner;
  - automatic answers about today, or to a person the owner has never approved an answer to, are refused by senders;
  - audit-key generations are wrapped to the recovery key;
  - restore Updates go as PublicMessage, and owner-approved rejoins skip the 7-day limit;
  - quotable facts get the person check;
  - strict low-confidence labels are kept;
  - open-ask clear text lives outside backups;
  - the calendar fetch is split from log parsing, so the scheduler never parses desk-core's files;
  - calendar copies are kept per calendar;
  - mail-created events wait until seen;
  - "add a contour", time zones, Undo on the direct path, offline drafts, sealed wording, and "add a sentence";
  - least-privilege profiles state they hold only while the assistant cannot run code.

**Round 10**: 1 blocker, 4 high, 15 medium, about 25 low, from three reviewers. The code and adversarial passes were
cut off by a usage limit and are covered again in round 11. Every blocker and high was fixed:

- **Day states come from the owner-seen snapshot.** Unseen additions don't count, and unseen deletions and moves keep
  the seen state. A difference makes the part no-draft, or blocks in phase 3. Events made behind the owner's back,
  tagged or not, can no longer set busy/free on their own.
- **Trips:** a confirmed trip is an owner-signed fact. The source event's content stays unreleasable. §7.4, §16.1 and
  W3 now agree.
- **Labels:** every returned contour above a low floor is kept. Ranks are never compared.
- **Recovery:** a rotation co-signed by a long-enrolled hardware approver takes effect at once, and revokes what the
  old code added. fed-signer encrypts only to an effective key. W20 is corrected.
- **Policy:** `log/release/` now carries policies, membership and trip records, and senders check every row against
  them.
- **Mediums fixed:**
  - signed digest questions;
  - two independent translation prompts;
  - a sliding counter window;
  - `tz` in the signed ask;
  - typed welcome and keypackage statements;
  - an out-of-band signing label;
  - graph-tools reads names only;
  - a two-part draft-check verdict;
  - patterns of one to four weeks and monthly;
  - pattern rules reconciled;
  - queued review answers;
  - segment wording across zones;
  - owner-picked statement contours;
  - a D-item for typed peer answers.

**Round 11**: 1 blocker, 2 high, 14 medium, about 25 low. Every blocker and high was fixed, and most mediums:

- **No front-desk component reaches `google-actions`** any more. Its sidecar gives any caller outside its fenced
  subnets every verb, mail included. An accepted meeting becomes an owner-signed record that counts as busy, and the
  app offers adding it to the device's own calendar.
- **Devices added through recovery are provisional for 72 hours.** They cannot revoke older approvers or cancel a
  rotation, and the first rotation in the chain wins. W20 is restated.
- **Mediums fixed:**
  - a **day signer** with no graph access signs day states, trips and flags, so desk-export (which holds the graph)
    signs only quote rows;
  - quotes are bound to owner-signed hashes;
  - wording and budgets come only from `log/release/`;
  - the section-0 rule is scoped to the front-desk path, with the labeller named;
  - the page rejects any revoked key;
  - one release moment per digest in phase 3;
  - a fixed home time zone;
  - the `askers` log keeps only ids and keys;
  - a names-only snapshot for graph-tools;
  - "Seen all" redrafts at once;
  - every signed change can be queued offline;
  - a list of people who can ask;
  - "Ask their Suslik", with an ask-only setup.

**Round 12**: 0 blockers, 3 high, 16 medium, about 25 low. Every high was fixed, and most mediums:

- **The recovery key's revocations** of long-enrolled hardware approvers take effect only after a cancellable 72-hour
  delay. A double theft is broken by the host. W20 agrees.
- **The "sender spec" is gone.** Senders read wording and budgets only from `log/release/`, so desk-export cannot put
  text into a template.
- **In phase 5**, an item is encrypted under every `separate_storage` contour it carries, and never stays in clear in
  the main graph.
- **Mediums fixed:**
  - component private keys are not backed up;
  - per-decision fields sit in leaves, and change leaves only on single cards;
  - `tz` is in the signed challenge;
  - the audit uses the X-Wing KEM where available, and its forward-secrecy bound is stated;
  - one item per labelling batch for others-written sources and vault notes;
  - floors are required before others-written sources are labelled;
  - the provider's view of future calendar events is minimised and listed;
  - the front-desk person routes have their own prefix and are registered literally;
  - the day signer has its own row and directory;
  - desk-egress pins resolved addresses;
  - the WebAuthn checks are named;
  - page wording is pinned or owner-signed;
  - delivered answers are kept 7 days;
  - offline refusals are listed.

**Round 13**: 0 blockers, 3 high, 17 medium, about 25 low. Every high was fixed, and most mediums:

- **A device can never cancel its own revocation.** A recovery-key revocation is immediate against a device that just
  revoked another, so the code undoes a phone thief.
- **The shell-less reset through `selfadmin` is gone.** It cannot work, since `selfadmin` is never set up on such
  servers. Losing both the code and every device needs host access, and the first-run warning says so.
- **Phase 3 states honestly** that the asker page can tell automatic answers from approved ones, so a fallback reveals
  that something stopped the automatic path. W4 says so.
- **Mediums fixed:**
  - the old root is never restored onto a key trusted on first use;
  - one calendar pipeline (raw fetch, then the day signer with its own head);
  - X-Wing audit and recovery keys;
  - `mentions_others` runs flag;
  - slots and the home zone kept out of the senders' log;
  - desk-gate drops question text at decision;
  - the clear ledger stated;
  - page and sender leaves split;
  - "Seen all" signs an exact list;
  - senders no longer hold quote words;
  - suggestions hide segment alignment;
  - a gateway restart on switch;
  - `ONE_OFF_SERVICES`;
  - `plans` precision fixed;
  - a substitute parse for "No AI" asks;
  - app protocol versions;
  - iPhone offline gaps stated;
  - circle-group answers drafted over signed slices.

**Round 14**: 0 blockers, 0 high, 16 medium, about 25 low. Fresh reviewers on all five angles found no blocker and no
high, so the review rounds stop here. The clearest mediums were fixed anyway:

- the calendar pipeline is described one way throughout (a raw fetch, then the day signer);
- accepted slots live in `log/content/`;
- the `DESK_LLM_API_KEY` refusal sits where secrets are written;
- the backup container is named in the trust boundary;
- a recovery-key revocation suspends a quiet thief at once;
- the parser gets today's date from the proxy's own preamble;
- W12 says what the confirmation code does not stop.

The rest are listed in the PR for the owner.

**After rebasing onto `main` at `313af30d`** (the setup rework of #92 and #93), the sections that touch setup and
enrolment were checked against the new code:

- §3 records the base commit, the day-long setup pairing code, the new setup flow (late keys straight to the server,
  one-time setup links, setup notices, the address relay, `--public-ip` and `--public-name`) and the setup notices in
  the inbox row.
- §8.2 limits the app-side genesis to the setup page's cloud path, since Linux-path servers have a shell.
- §9.1 and §13 follow the owner's decision on D18: the asker host is his own subdomain, set per instance.
- D20 names the setup page's direct channel as a possible later path, and §13 the late keys round as an option for
  `DESK_LLM_API_KEY`.

A focused review of those sections then found 2 high, 4 medium and 2 low issues. All were fixed:

- **App-side genesis** is allowed on servers made by a cloud-init (Hetzner, DigitalOcean, another provider) or by the
  Mac app. A new `SETUP_ORIGIN` marker records which, and the login route enforces it.
- **The asker host** gets an approver-signed setter, usable only before the first invite. No sslip.io fallback is made
  when the main name is the owner's own, and none is made early.
- **Federation** gets its own name under D18.
- **Outside TLS terminators** join the trust boundary, and Funnel is out for phase 2.
- **D20 and the late keys round** state their limits.
