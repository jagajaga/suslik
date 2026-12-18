# The knowledge graph on Memgraph

The Graphiti knowledge graph runs on **Memgraph 3.14 Community** (C++, the whole graph in memory). It is
the only graph database of the stack: no Neo4j server runs. The clients keep their `NEO4J_*` variable
names and the `neo4j` Python package because Memgraph speaks the same Bolt protocol.
How memory as a whole works (records, raw-text index, graph, how questions are answered): [MEMORY.md](MEMORY.md).

## What runs

| Piece | Where |
|---|---|
| `memgraph` service | `stack/compose.yml` (core, always on); image `memgraph/memgraph:3.14.0` pinned by digest; on the internal `graph` network only, no published port |
| Data | `DATA_DIR/memgraph/data` (snapshots, WAL, Tantivy text indexes) and `DATA_DIR/memgraph/log` |
| Auth | the stack's `NEO4J_USER` / `NEO4J_PASSWORD` (written to `.env` by `scripts/stack-init.py`), created by the image from `MEMGRAPH_USER` / `MEMGRAPH_PASSWORD` |
| Memory | `MEMGRAPH_MEMORY_LIMIT_MB` (Memgraph's own `--memory-limit`, default 1024) inside a container capped at `MEMGRAPH_MEM_LIMIT` (default `2g`) |
| Graphiti adapter | `graphiti/memgraph/` → image `${IMAGE_PREFIX}/graphiti-memgraph` (graphiti-mcp and every feeder) |
| Our own Cypher helpers | `config/graph_backend.py`, mounted by every image that talks to the graph |
| Backup and restore test | `scripts/backup.py`, module `backup`, with the `memgraph-restore` job ([modules/backup.md](modules/backup.md)) |

`GRAPH_BACKEND` is gone. A leftover value other than `memgraph` is refused at start
(`config/graph_backend.py`, `graphiti_memgraph/__init__.py`), so a stale setting fails loudly.

## The service's flags

The `memgraph` service's `command` in `stack/compose.yml`:

| Flag | Value | Why |
|---|---|---|
| `--memory-limit` | `MEMGRAPH_MEMORY_LIMIT_MB` | queries fail instead of the process growing. Keep the container cap well above it: some allocations are untracked |
| `--storage-properties-on-edges` | `true` | Graphiti keeps facts as edge properties |
| `--storage-wal-enabled` | `true` | every write is in the write-ahead log between snapshots |
| `--storage-snapshot-interval-sec` | `21600` | a snapshot every 6 h |
| `--storage-snapshot-retention-count` | `2` | two kept |
| `--storage-snapshot-on-exit` | `false` | the WAL covers a stop, and an exit snapshot of a large graph outlasts any stop timeout |
| `--storage-parallel-snapshot-creation` | `true` | the snapshot is written on several threads |
| `--storage-snapshot-thread-count` | `4` | those threads |
| `--storage-parallel-schema-recovery` | `true` | indexes and constraints are rebuilt in parallel at start |
| `--storage-recovery-thread-count` | `8` | threads for recovering the snapshot and WAL |
| `--query-execution-timeout-sec` | `600` | long maintenance queries finish; nothing runs forever |
| `--telemetry-enabled` | `false` | nothing leaves the machine |

With the parallel snapshot and recovery flags a large graph recovers in minutes instead of most of an hour.
Recovery still rebuilds the HNSW vector and Tantivy text indexes, so the health check's `start_period` is
300 s and the service has `stop_grace_period: 2m`. The graph tools fail while it recovers.

## The Graphiti adapter

graphiti-core 0.28.2 has no Memgraph driver and upstream takes no new backends, so
`graphiti/memgraph/graphiti_memgraph/` carries one:

- **`driver.py`**: `MemgraphDriver`, a `Neo4jDriver` subclass. `provider` stays `NEO4J`, so Graphiti
  keeps emitting its Neo4j Cypher.
- **`search.py`**: Graphiti's own `search_interface` hook, which covers all search paths.
  - Full-text goes to the Tantivy text indexes. The namespaces become a required clause, so BM25
    ranks inside them.
  - Vectors use exact cosine for small namespaces (up to 2,500 rows) and HNSW (f16) oversampled ×40 above
    that. The thresholds were measured on a full production-sized graph.
  - Scores are on the (1 + cos) / 2 scale Graphiti's thresholds were tuned on, so `min_score` keeps its
    meaning.
  - BFS uses the path's own relationships.
- **`rewrite.py`**: the few Neo4j-only constructs left outside search.
  - The vector property setters become plain `SET`.
  - Dynamic labels are dropped. Every entity is plain `:Entity`, and the labels stay in the
    `labels` property.
  - `vector.similarity.cosine` is mapped to the same scale.
  - `CALL {} IN TRANSACTIONS` deletes become one transaction.
  - Anything else Neo4j-only raises `UnsupportedQuery` instead of silently returning nothing.
- **`clients.py`**: the stack's own embedder (the `embedder` service, voyage-4-nano, 1024 dimensions) and a
  passthrough cross-encoder, instead of graphiti-core's OpenAI defaults; and, for a Graphiti given no LLM client,
  the owner's Claude subscription when `GRAPH_MCP_LLM_PROVIDER=claude-subscription` (`subscription.py`, the
  feeders' own client and cap), else a client that refuses extraction with one clear error.
- **`pending.py`**: graphiti-mcp's episode queue, kept on disk (the `graphiti_mcp_pending` volume) until each
  episode is in the graph, replayed after a restart, and held while the subscription's cap holds.
- **`patch_graphiti.py`**: patches `Graphiti.__init__` at image build, so `Graphiti(uri, user, password)`
  builds the Memgraph driver and the local embedder. The MCP server and the feeders therefore need no code
  change. It also swaps the MCP server's `QueueService` for `pending.durable(QueueService)`, one appended line
  checked against the server's exact method signatures.

**The image build fails** if any of these change, so a Graphiti upgrade is a deliberate project:

- the graphiti-core version;
- the patched lines;
- the inventory of Neo4j-only constructs in graphiti-core;
- the result of any build-time test (`test_build.py`).

Our own Cypher (graph-tools, graph-ui, the feeders' entity merge, consolidation, the mention pre-pass, …)
goes through the helpers in `config/graph_backend.py` for what Memgraph does differently: datetime
formatting, `toLower()` folding ASCII only, no Java regex, Tantivy full-text, the cosine scale.

## Memgraph traits worth knowing

Measured on a graph of a graph of a few hundred thousand entities, facts and vectors.

| | |
|---|---|
| Memory | Whole graph in RAM: about **2.5 GiB** resident at that size, the f16 HNSW index about half of it. Size `MEMGRAPH_MEMORY_LIMIT_MB` / `MEMGRAPH_MEM_LIMIT` for your graph; the health monitor warns at 85% of the limit (`memgraph:memory`, [HEALTH.md](HEALTH.md)) |
| Restart | Minutes for a large graph, because the vector and text indexes are rebuilt. Restarts are rare: backups are online |
| Snapshots | Large: vectors are stored as full doubles (restic compresses them to about a third). Every 6 h, 2 kept, plus WAL in between |
| Index DDL | Refused inside explicit transactions. Text indexes are refused in `IN_MEMORY_ANALYTICAL` mode |
| Text index | 3.14.0 leaves a field out of a text index, without an error, when it is declared after a field whose name the server saw later. `graphiti_memgraph/text_index.py` declares the fields in the server's order, read when the index is made, and graphiti-mcp and the feeders log an error at start for an index that finds nothing by one of its fields. To make such an index again: `DROP TEXT INDEX <name>` at a quiet hour (every query waits while an index is dropped or built), then restart graphiti-mcp, which makes the missing one. No data changes |
| Planner | An edge looked up by a property whose value comes from another variable (`-[e {uuid: x.uuid}]-`) is not served from the index, so avoid it in hot paths |
| Vector search | `vector_search.search` reports a wrong `similarity` for negative cosines. Use `distance` (= 1 − cos) |
| Bulk load | Never load with live text indexes. Create the vector indexes **before** the data: built afterwards, the plain float lists peak at ~10× the memory |

## Features in use

Measured on a scratch copy of a production-sized snapshot (Memgraph 3.14 plus MAGE in the
`memgraph-mage:3.14.0` image, same engine). Latencies are warm medians unless noted.

**Why most graph algorithms do not apply directly.** In grounded mode the graph has **no edges between
namespaces**, and one person is a different `:Entity` in every chat. Run on that graph, the algorithms only
rediscover the sources:

- Louvain (MAGE) returns about as many communities as there are namespaces.
- PageRank summed per `person_id` is just the fact count.

People only become comparable once their entities are joined by the people registry's `person_id`, and
Cypher cannot traverse a property join. So graph-tools builds a **person graph** read-only and runs
small algorithms on it in Python (`graph-tools/network.py`):

- **Input:** three aggregates, under a second together.
- **Ties:** a fact between two people, a person mentioned in someone's own chat, the same group chat, or
  the same meeting.
- **Cost:** about 1 s cold for some hundreds of people and a few thousand ties, rebuilt at most every
  10 min; a few MiB in graph-tools.

| Feature | Status | What it gives (measured) |
|---|---|---|
| Core BFS `[*BFS]` with a filter lambda | **Used**: `connection` evidence (`gb.shortest_path`) | The chain of facts linking two people inside one chat, never through the owner. 1 ms median, p95 3 ms. Most ties are a direct fact; about a third need 2–3 hops ("A invited X … A invited you …") |
| Person graph + Louvain (Python) | **Used**: `circles` | Recognisable circles (school, work, a hobby crowd), modularity about 0.6, a few ms. MAGE Louvain on the same graph is no better and slower; MAGE Leiden with defaults gives one blob |
| Betweenness (Python, Brandes) | **Used**: bridges in `circles` / `key_people` | Identical top 10 to MAGE `betweenness_centrality`; 0.3 s inside the cached build |
| Degree in a namespace (core Cypher) | **Used**: `key_people(scope)` | 22 ms median. In-namespace PageRank (MAGE) drifts to topics, because facts point subject → object |
| Shared mentions between meetings (core Cypher) | **Used**: `related_meetings` | 55 ms. A project's latest meeting finds the earlier ones on that project |
| MAGE image | **Not used** | Nothing it computes here beats the above. It costs +0.35–0.7 GiB resident and a restart |
| `nxalg.*` (NetworkX, already in the plain image) | **Not used** | `nxalg.pagerank` fails. `nxalg.betweenness_centrality` takes seconds to minutes on a large namespace |
| Link prediction (Adamic-Adar, Jaccard) | **Not used** | Hold-out of 10% of ties: AUC about 0.7, precision@20 4%. The top pairs are just two hubs |
| Topic-similar people (vector index, centroid of a person's facts) | **Not used** | 0.5 s. Hub-biased and mostly repeats the circles |
| node2vec | **Not used** | A star around the owner; the circles answer "similar people" with an explanation |
| Triggers (derived degree / last-seen) | **Not used** | Nothing needs them: the aggregates take a fraction of a second, and every feeder write would fire them |
| `ANALYZE GRAPH` | **Not used** | No measurable change |
| Metrics endpoint (`--metrics-port`, Prometheus) | **Not used** | `SHOW METRICS INFO` is Enterprise in 3.14. The health check already reads `SHOW STORAGE INFO` over Bolt |
| TTL, multi-tenancy, roles / label-based access | **Not available** | Enterprise. TTL would be wrong anyway: facts expire through `invalid_at`, never by deletion |
| Replication | **Not used** | Community supports it, but a replica doubles the RAM on one host; the backups are online snapshots |
| Streams (Kafka/Pulsar), Python query modules | **Not used** | Ingestion is Graphiti's LLM extraction, not a stream. In-DB Python would run inside the database process |
| Memgraph Lab | **Not deployed** | A Cypher console for a developer, not the owner; graph-ui covers the owner. If ever wanted: its own container behind the auth gateway, read-only user |

The tools, as the assistant calls them (`graph-tools/server.py`):

| Tool | The owner asks | Warm latency |
|---|---|---|
| `connection(person, source?)` | "how do I know Alex?", "who could introduce me to X?", "how are X and Y connected?" | 9 ms median, p95 33 ms |
| `circles(person?)` | "what are my circles?", "which crowd is X from?" | 1–3 ms |
| `key_people(scope?)` | "who matters in my network?", "who are the main people in this group / in my meetings?" | 1 ms; 22 ms with a scope |
| `related_meetings(meeting)` | "what else did we discuss about Project A?" | 55 ms |
| `graph_view(mode, subject?, source?)` | "show me how I know X", "show my circles", "draw my network around Y", "what meetings connect to this one?" | 1–10 ms; 50–80 ms for a meeting |

**Pictures in the chat (`graph_view`).** `graph_view` returns one self-contained page
(`graph-tools/graph_view.html`, about 20–30 KB, no library, no network). The assistant hands it to its
`suslik_widget` tool without reading it, and the Suslik apps show it under the reply. Four modes:

- `person`: a person and their strongest ties, plus the ties between those people.
- `connection`: you on the left and them on the right, with the chats they share, the mutual
  contacts or the chain of people in between.
- `circles`: the six biggest circles, grouped.
- `meeting`: the meeting, its people and topics, and the related meetings labelled by date.

Readability rules: at most 60 dots (40 by default); six colours, one per circle or kind, anything past the
sixth grey; names only where they fit. Tapping a dot opens its details; the buttons there (`suslik.send`)
ask the assistant after the owner confirms. Widgets can't open `suslik://` links: both apps allow only
http(s) links.

**JSON graphs for the Suslik apps (`graph-tools/graphs_api.py`).** The apps' Graphs section draws its own
pictures, so graph-tools also answers plain HTTP `GET /graphs/<view>` next to `/mcp`. The views are
network, person, path, meetings, pulse, health and issues. They serve the Suslik gateway only, which joins
the `suslik` network, and reuse the cached person graph. Every answer has at most 80 nodes. The assistant
does not call them.

**Evidence ladder (`graph-tools/evidence.py`).** The person graph joins people on anything said about them
together, which can make somebody merely named in one meeting's summary a "mutual contact". The JSON views
separate what ties people:

- *Strong*: a direct chat or email thread with the owner; a group of at most 25 members both are in (members
  from `GRAPHS_TELEGRAM_GROUPS`, default `/bot-data/telegram-groups.json` when mounted, or the senders in
  the vault's group notes); a recorded meeting both took part in (its episode's `Speakers:` and calendar
  `invited:` lines).
- *Weak*: being named together (a meeting, a fact, a chat or group they are not in).

Mutual contacts, chains, person networks and circles use strong ties only; path lists weak ones apart as
`summary.alsoMentioned`. Every edge carries `strength` and its `evidence` (kind, source id, title, dates,
link, instances).

The tools need the people registry. Its junk records (a platform's own name, a place, a chat title) show up
as people; merging or removing them in the People panel cleans every tool.

## Several feeders at once

The Telegram, WhatsApp and maps feeders write the graph side by side, Telegram and WhatsApp as `TG_LANES` /
`WA_LANES` feeders each (default 3; `feeder-incremental.sh`, `whatsapp-graph-incremental.sh`). Extraction
waits on the LLM, so throughput grows about linearly with the number of feeders.

Why it is safe:

- **Disjoint namespaces.** Grounded mode puts every chat in its own namespace (`tg_`, `tgchat_`, `wa_`,
  `wachat_`, `location`), and Graphiti's dedupe searches and writes only within the episode's namespace.
- **One feeder per namespace.** A lane feeds a chat only under a non-blocking flock on its namespace
  (`<state dir>/locks/<namespace>.lock`). A lane that finds it held leaves the chat to the holder. Every lane walks
  all chats, lane *i* of *K* starting (*i*-1)/*K* of the way in, so the work balances itself. Lanes refuse to
  run without grounded mode (`group_id=main` is one shared namespace).
- **Watermarks merge per chat.** Each chat's day-key watermark is re-read from disk under its namespace lock,
  and written back as a merge of that one key under the state file's lock. So a lane never feeds a chat
  another lane finished, and never overwrites another lane's progress.
- **Write conflicts are retried.** Memgraph reports a write-write conflict as a Bolt `TransientError`
  ("Cannot resolve conflicting transactions"). The driver's managed transactions retry it for up to 30 s
  (Graphiti writes an episode in one `execute_write`). What is left the feeder retries up to
  `FEEDER_CONFLICT_RETRIES` (4) times with backoff, first checking whether the episode is in after all.
- **The vector index is not transactional.** The HNSW index spans every namespace, so a search can return an
  entity another feeder is still creating. Reading it fails with "Trying to get a property from an object
  that doesn't exist" (a `ClientError`). With 3 lanes this hit about 3% of episodes in big namespaces. The
  feeder re-runs that query (5 tries, 0.5 s steps), and then the episode, like a write conflict.
- **Host guards** (`scripts/feeder-guard.sh`):
  - every pass holds one of `FEEDER_MAX_CONCURRENT` (6) host-wide slots;
  - a pass starts only with `FEEDER_MIN_AVAIL_MB` (3072, or a quarter of the machine when less) available,
    little swap-in, memory pressure (PSI) below 25 % and load below 2 × CPUs.
- **Cost.** The WhatsApp cap is per daily run for all lanes together: each pass reserves its budget first
  (`scripts/feeder_budget.py`).
- **Measured** (a fast extraction model, episodes written per minute, 30-minute windows): one sequential
  Telegram feeder 1.4; 3 Telegram lanes 5.6; 3 Telegram + 3 WhatsApp lanes 12.1. Zero duplicate episodes, no
  day deferred because of another feeder.
- **Stops between days.** A pass stops between days 10 minutes before its time limit (`FEEDER_STOP_AT`;
  WhatsApp at `WA_GRAPH_STOP_AT`), so it does not send half a day twice. `FEEDER_STOP_FILE` does the same on
  demand.

## Backups

`scripts/backup.py run` (module `backup`, [modules/backup.md](modules/backup.md)):

1. Waits for the graph writers to finish.
2. Runs `CREATE SNAPSHOT` online. There is **no downtime**.
3. Hard-links the new snapshot into `DATA_DIR/backups/staging/memgraph/memgraph.snapshot`. It is on the
   same disk, so nothing is copied, and Memgraph's own retention deleting its file later does not touch it.
4. The restore test restores it from restic, boots a throwaway, network-less Memgraph from it
   (`memgraph-restore`), and compares its counts with the live ones.

`DATA_DIR/memgraph` itself is never backed up as files. Restoring by hand: [modules/backup.md](modules/backup.md).

## Licence

Memgraph Community is **BSL 1.1**. Each release becomes Apache-2.0 four years after it ships.

- **Your own use is fine.** The Additional Use Grant allows production use for internal business purposes.
- **Not allowed:** offering Memgraph as a service, or distributing or embedding it for third parties.
- **A hosted offering** of this project for others needs Memgraph's own licence. The stack pulls the image
  from its publisher, unmodified, and reaches it over Bolt. Details: [LICENSING.md](LICENSING.md).
