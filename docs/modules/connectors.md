# Module `connectors`: bring a source of your own into Suslik

A **connector** reads one outside source on a schedule (your sleep tracker, a weather service, a flight feed),
turns what it fetched into short written notes, and, if you allow it, lets the assistant's memory learn from
them. A connector is not a program you install: it is a small description (`connector.json`) that a fixed
engine runs inside a sandbox. The engine, not the description, decides what is possible, so a description can
only ask for things the engine is willing to do.

There are two kinds:

| | Catalog connectors | Your own connectors |
|---|---|---|
| Where they come from | shipped with Suslik (`connectors/catalog/`): Oura, Garmin, Slack, Fireflies, flights | proposed by the assistant, or by you in the app, and approved by you |
| Id | any (`oura`) | always starts with `my-` (`my-weather`) |
| Sign in | OAuth, a personal token, a form, or nothing | a pasted token, a form, or nothing (no OAuth) |
| Code | may bring a reviewed adapter module | may bring a small `transform.py`, shown to you in full before you approve |

Everything on this page is about the connector service (`scripts/connectors_registry.py` keeps the list,
`scripts/connectors_run.py` runs them). The apps' side is in `suslik/docs/API.md`, section "Connectors".

## Connecting Oura

Settings ▸ Connections ▸ More Connectors ▸ Oura offers two ways in.

**Sign in with Oura (OAuth).** Register an application of your own at Oura's developer site, and set its
redirect address to

```
https://<your public host>/api/v1/connect/oauth/callback
```

where `<your public host>` is the https name your Suslik server is reachable on. (Without a public https name the
app says so: a provider cannot send your browser back to a server it cannot reach.) Then open Settings ▸ Secrets
and paste the application's client id as `OURA_CLIENT_ID` and its secret as `OURA_CLIENT_SECRET`. Back in
Connections, press Sign in with Oura, agree on Oura's page, and the browser returns to a page that says you can
close it. The tokens Oura gives are sealed in the vault (below), never shown and never given to the assistant.

**Use a personal token.** Make a personal access token on Oura's site and paste it into the field the app shows.
It is checked against the shape Oura's tokens have, sealed, and never answered back.

Either way the connector then fetches your daily sleep, readiness and activity and your sleep sessions every six
hours, going back a year on its first run.

## Your own connector

You can ask the assistant for a connector ("keep an eye on the weather where I live, from Open-Meteo"). The
assistant writes a definition and **proposes** it; it cannot turn it on. An Inbox item "Approve the Weather
connector?" appears in the app, and you decide on the **approval sheet**. The sheet is built by the server from
the definition itself, never from the assistant's words (the assistant's note is shown apart, as its own words):

- what it will fetch, in plain sentences;
- which internet hosts it may talk to (and no others);
- how often it runs;
- what it stores, and what it needs from you (a token, a form);
- if it carries a `transform.py`, the script, line by line.

Approve or reject. If you approve and the connector needs a token, **the app asks for the token there**, in a
field only you can see. The token is never typed into the chat, never passed through the assistant and never
logged. The approval is a signed request from your device; the assistant has no route to approve, turn on or
delete anything. A proposal that changes later (a new version of the same connector) is a new sheet and a new
approval, and one that has changed since you read it is refused as stale rather than activated. Proposals expire
after 7 days, at most 10 can be made an hour and 5 can wait at once.

Turn a connector **off** from the same place at any time: it stops running and keeps what it already fetched.
**Delete** removes it, with a choice: keep what it put in memory, or forget it too.

### Memory is opt-in

A new connector writes notes ("episodes") but does not feed them into the assistant's memory until you turn its
memory on, on the Memory page. Until then the notes wait, counted as "ready". When on, they go in through the same
memory import as your mail and chats, and **under the same cap** you set in Memory ▸ Your cap (a share of the
week, or dollars a day or a month): the import stops at the cap and goes on after it resets, so a connector with
a year of history cannot run up a bill. Each note's name and body are limited in length, and a note that is
unchanged is not sent twice.

## Add-ons

An **add-on** is a small automation of your own that you ask for in plain words: "back up all the text in my Slack
every day", "save every email from my bank to a folder", "mirror my data to my Dropbox". The assistant writes it
(openclaw/skills/addons), Suslik checks it, and you approve it in the app. It is one of your own connectors (a `my-` id,
in `MYBOT_STATE_DIR/connectors/<id>/`, your data folder, never the checkout) whose description has an `addon` block:

```json
"addon": {
  "schedule": {"at": "03:00"},
  "inputs":  [{"slack": {"workspaces": ["demo"]}}],
  "outputs": [{"vault": {"folder": "Slack"}}]
}
```

Three parts, and only one of them is the add-on's own code:

- **Inputs** are read by Suslik (`scripts/addons.py`), never by the add-on: `slack` (the workspaces it names, with read
  methods only: `auth.test`, `conversations.list`, `conversations.history`, `conversations.replies`, `users.info`; whole
  UTC days that have something new, at most 5,000 messages and 5 minutes a run, the rest next run) and `vault` (a copy
  of one top-level vault folder: plain `.md`/`.txt` notes, nothing reached through a link, no hidden files, at most
  2,000 notes and 50 MB). They are written fresh for each run into `connectors/<id>/in/`, which only this side writes;
  the sandbox sees it read-only at `/in`. **The add-on never gets your Slack sign-in.** `gmail` (one linked Google
  account, `from` the senders it names or anyone) hands over the emails that came since the last run (the first run
  starts at your approval; with `existing`, also the newest 200 already there), at most 50 a run, through the
  `google-actions` service, which answers these operations only to the scheduler and the connector on their own
  `addonmail` network. **The add-on never gets your Google sign-in.** `files` (one folder of a linked Google Drive the
  assistant may read, with the folders in it; `match` names the paths) hands over the files that are new or changed
  since the last run (with `existing`, also those already there) through the same service, which refuses any file outside
  that folder. At most 2,000 files, 2 GB and 10 minutes a run, the rest next run; a file over `maxFileMB` (500) is left
  out and the run says so; the server's disk always keeps 3 GB free. The copies are deleted when the run ends. `list`
  names files it gets only the id, path, name, type, size and time of (photos, say): all of them in every run, never a
  copy, so a note can show one as `drive:<account>/<id>`. `look` names the photos and videos among them whose content it
  gets in words ("What is in the photos", below). `again` is a whole number the assistant raises when a new
  version needs what was read already: when it differs from the one of the last good run, the whole folder is read from
  the start once (a failed run does not use it up), and the Update sheet says so.
- **The step** is its `addon.py`, one function `run` of Python of at most 32 KB, run by the engine
  (`connectors/engine/addon.py`) in the same sandbox as connectors: no capabilities, 256 MB, 64 processes, read-only
  root, ten minutes. It has **no network** unless its description names hosts (`domains`), and an add-on that reads
  your data may not name any, so nothing it reads can leave. Its only key is one you paste on the approval sheet
  (`auth` token), sent only to those hosts. The libraries it imports are the ones its description lists (`packages`),
  every one with its exact version, theirs included: the sheet shows them and an update that adds one says so. Suslik
  (`scripts/addon_packages.py`) unpacks them from PyPI, wheels only, so none of their code runs outside the sandbox,
  into `connectors/<id>/lib`, which the sandbox sees read-only; at most 300 MB together.
- **Outputs** are written by Suslik: `vault` notes go under `Add-ons/<folder>/` of your vault through `owned_notes`
  (a note you edited is never replaced, nothing is ever deleted; what Obsidian would run is defused: a fenced block's
  language, `=`/`$=` inline queries, Templater tags), read from what the run left without following any link; at most
  512 MB an add-on. A `.json` file is data for a widget: same folder, limits and proof of ownership, written as it is, and
  refused when it is not JSON. Vault search reads only `.md`. `message` puts up to 3 messages a run (12 a day) in your Inbox as "From your add-on <title>",
  links to other hosts removed. The notes feeder never feeds `Add-ons/` (memory stays off). `mailForward` forwards,
  whole with their text and attachments, the emails the run asks for with `ctx.forward`: only emails its `gmail` input
  handed it this run, from a sender that input names (google-actions checks the sender again), only to the one to
  five addresses the description names, each email once (an id is written in the add-on's ledger before it is sent,
  so even a crash never sends one twice), at most `perDay` (default 50) a day. With more waiting past that, Suslik
  pauses the add-on and puts a notice in your Inbox; the emails left come when you turn it on again. Each forward is
  logged (when, which email id). Sending must be on (`GOOGLE_ACTIONS_SEND=on`).

**What is in the photos.** With `"look": ["**/*.jpg", "**/*.mp4"]` beside `list`, Suslik (`scripts/addon_look.py`) looks at
each of those photos and videos **once** and gives the add-on a description of one or two sentences with the file's name
(`seen`); the add-on writes it into its notes, where search finds it. The add-on stays sealed and gets only the text.

- What is sent: Google's own small picture of the file (1,024 pixels; of a video one moment, so what happens in the rest of
  it is not known), without its name, to Claude. The approval sheet says so, and an update that adds `look` too.
- Who pays: your Claude subscription, under the same weekly cap as all background work
  (`SUBSCRIPTION_FEEDER_SHARE_7D`, or your cap in Memory), and never an API key. It needs
  `GRAPH_LLM_PROVIDER=claude-subscription`; without it nothing is sent, and the sheet, the assistant and the run's result
  say why. About 600 photos took 1% of a week.
- How many: at most 200 files and five minutes a run (other connectors wait meanwhile), newest first, the rest in the next
  runs; the run's result says how many wait. A run never fails because looking did. A file that could not be looked at is
  tried in three runs, then left until its content changes.
- What is kept: `connectors/<id>/trusted/seen.json`, saved after every request. It outlives updates, `again` and a rollback
  and goes away with the add-on. The same bytes under another name or in a newer export are not looked at again.

`seen.json` can be written by hand (while the add-on is paused) to bring in descriptions made elsewhere, so that they are
not paid for twice:

```json
{"files": {"<Drive file id>": {"seen": "A red car by a lake."}}}
```

The next run takes an entry without `stamp` as true for the file as it is then and adds its `stamp` (Drive's `md5Checksum`,
or `modifiedTime` when there is none). A file that could not be looked at has `tries` and `why` instead of `seen`; take its
entry out to have it tried again.

**Before you approve.** The proposal brings `addon_test.py` and invented `samples/`. Suslik runs the tests and a trial
of `run(ctx)` on the samples in a sandbox of its own (`connectors/proof-<proposal>/`, no network, no key, under the
same one-at-a-time lock), and lists the trial's notes itself. The sheet shows, built from the description (the
assistant's own words are only the title and, marked as such, `notes`): what it reads, what it writes where, when, what it can reach, what it holds, that it runs
sealed off, the assistant's own tests and the trial ("A trial on sample data would save 3 notes: …"), the code in
full, the samples, and for an update what it may now do that it could not before, then the code's diff. Approve is the
signed `connector.approve` for the digest of the definition, the code, the tests and the samples; it is refused until
the proof passed for exactly that digest.

**After.** It runs on its schedule (`at` in your time zone, optionally `on` some weekdays; or `every` 30 minutes to 7
days; an add-on that reads only mail, `every` 30 seconds and up, run as soon as it is due by the same job's `fast` step) from the `connectors`
job. When you say stop in chat, the assistant pauses it (`addons.py pause`; pausing needs no signature, turning on
again is yours). Settings ▸ Connections ▸ Your add-ons shows each one: what its last run did ("Saved
1,240 Slack messages from 14 channels") or why it failed, its next run, Run now, Pause, Change in chat, Roll back
(signed `addon.rollback`: the version before its last update, kept in `previous/`) and Remove (signed
`connector.delete`; the notes it wrote stay). A pause during a run writes nothing of that run. The health monitor
warns on `addon:<id>` (docs/HEALTH.md).

**What the assistant knows of it.** `addon.notes` says in at most 240 characters what the add-on keeps and which questions
that answers. The assistant gets that text, with the folder, in the prompt of **every turn** while the add-on is on, so
it opens the notes by itself: the connector service writes `addon-notes.md` in the assistant's home whenever an add-on is
approved, paused or removed (and at every tick), and the `addon-notes` hook (openclaw/hooks) puts it into the context.
Group chats do not get it. An add-on without `notes` is told by its title, blurb and folder.

**The assistant checks its own work.** After the first good run of a version you approved, the chat the add-on was
proposed in gets the line "Suslik: the add-on "…" has run. Check what it made.", and the assistant compares the notes with the source, answers one real
question from them, proposes a fix when something is wrong and tells you in a line or two. A run that failed is asked
about at once and then at most once a day. Nothing else starts a check, and only your approval makes a new version, so it
cannot go round in circles. If that chat is gone, a new one named after the add-on is used.

**Why something failed.** A proof that could not run, and a run that could not start, keep the error itself (its class and
message, without the server's paths or anything that could be a key): the assistant reads it in `addons.py status` and
`addons.py list`, and the service's log has it. What the add-on's own code raised in a run is named only by its class and
line, since its message could hold what it read.

**Recipes.** A copy of your backups in Dropbox needs trusted machinery (rclone, your Dropbox sign-in) that no sandbox
may hold. Such an add-on names a reviewed recipe of the checkout instead of code: `"recipe": "backup-copy"`, with
`"with": {"kind": "dropbox"}`, the schedule `{"after": "backup"}` and the output `backupCopy`, run by
`scripts/addon_recipes.py`. It is
proposed, shown, approved, listed, paused and removed like every other add-on; its sign-in and its signed turn-on stay
its own step after approval, because they bind an account the approval cannot know.

Complete examples, with their tests and samples: `connectors/examples/addons/slack-backup/`,
`connectors/examples/addons/export-likes/` (a folder of Google Drive) and
`connectors/examples/addons/bank-mail/`, which keeps every email from your bank that the Gmail import put in
your vault.

## The sandbox, in plain words

Every run is a fresh, short-lived container, thrown away afterwards:

- it has **no network of its own**: the only thing it can talk to is a small proxy, `cx-egress`
  (`stack/cxegress/proxy.py`);
- the proxy lets through **only `CONNECT host:443`** to the hosts listed in that connector's `domains`, with a
  token valid for that one run. It refuses private, loopback, link-local and similar addresses, the stack's own
  network and the server's own public address, an IP address written instead of a name, and a TLS name that
  differs from the name asked for. A definition can only use port 443 and `https://`;
- it has **no Docker access, no environment secrets**, a read-only root, an unprivileged user, no extra
  capabilities, at most 256 MB of memory, half a CPU and 64 processes, and a non-executable scratch space;
- it sees only its own definition (and script), its own saved state, and a place to write its output; never the
  sealed secrets directory, never other connectors, never your vault of notes;
- the one secret it needs arrives on its standard input for that run and lives in memory only;
- a definition cannot compute: its templates only fill in fields (`{score}`, `{day}`) and apply a small fixed set
  of formatters. A `transform.py`, when you approve one, runs inside this same sandbox, with no way out and no
  secret.

What reads a connector's output (the memory feeder) is trusted code that treats it as untrusted: it opens only
the output folder, checks every record, and never opens sealed or saved state. The full list of rules and the
tests that assert them are in [SECURITY.md](../SECURITY.md); the network is in [ARCHITECTURE.md](../ARCHITECTURE.md).

## The vault

Long-lived secrets a connector needs (a refresh token, a Garmin password) are **sealed**, not kept in plain text:
AES-256-GCM, one file per secret under `connectors/<id>/sealed/`, bound to its connector and name so a copied file
does not open elsewhere (`scripts/connector_vault.py`). The sandbox never gets the sealed folder.

The **key** is a separate 32-byte file, `state/secrets/connector-vault.key` (mode 600, made when the stack is
first set up), in the secrets scope that backups treat apart from data. This split is deliberate: a copy of the
data alone cannot open a sealed secret. It also means **you must back the key up separately**, next to your other
secrets. Without it, sealed secrets cannot be recovered: you sign in to each connector again. With it but
without the data, there is nothing to open. See [backup.md](backup.md) for what is backed up and where.

## Garmin

Garmin has no public sign-in for a private account, so its connector signs in with your Garmin email and
password. The password is sealed at once and **no file holds it in plain text**; the sync runs from the saved
Garmin **session first** and opens the sealed password only when Garmin rejects that session. If Garmin then asks
for a code or refuses the password, the connector shows **Sign in to Garmin again** and stops trying (each try can
email another code) until you sign in again in the app. The details are in [garmin.md](garmin.md).

## Adding a connector to the catalog

For contributors. A catalog connector is a directory `connectors/catalog/<id>/` holding `connector.json`, and
optionally an `adapter.py` for a source whose fetching a definition cannot describe (Garmin's is one). Most
sources need only the definition. The authority is `connectors/schema.json` plus the rules
`connectors/engine/definition.py` adds; the same rules run in the apps' server, so a definition one accepts is
accepted by the other. When a definition is refused the reasons are plain sentences naming the field.

### Definition format

Top level (a field not listed is refused):

| Field | Meaning |
|---|---|
| `id`, `version`, `title`, `blurb` | required. `id`: 2 to 24 lowercase letters, digits or hyphens, starting with a letter; catalog ids never start with `my-`. `version`: a whole number you raise on change. `title` up to 60 and `blurb` up to 240 characters |
| `reads` | one sentence saying what it reads and that it changes nothing |
| `steps`, `link`, `multiple` | what the app shows on the connector's page |
| `order` | catalog only: where the apps list it |
| `kind` | catalog only: `fetch` (default, the engine runs it), or `mcp` / `keys` for metadata of connectors that run elsewhere |
| `keys` | catalog only, kind `keys`: names of the secrets needed |
| `adapter` | catalog only: a Python module next to the definition that fetches in place of `fetch[]` |
| `transform` | own connectors only: `true` when a `transform.py` accompanies it |
| `domains` | 1 to 16 host names (`api.example.com`, or one wildcard level `*.example.com`). Every URL in the definition must be `https://` on port 443 and inside this list; no IP addresses, no private names |
| `auth` | 1 to 4 ways to sign in, each one of the shapes below |
| `fetch` | 1 to 16 requests (below) |
| `episodes` | 1 to 16 notes made from fetched items |
| `facts` | 1 to 16 weekly or monthly summaries |
| `brief` | catalog only: one line for the morning brief, from named fetches |
| `memory` | `group` (`cx_` and lowercase letters, digits, underscores) and `kind`: where its notes go in memory |

`auth` shapes:

| `kind` | Fields |
|---|---|
| `oauth2` | catalog only. `label`, `authorize`, `token` (URLs), `scopes`, `pkce`, `clientKeys: {id, secret}` (names of the secrets in Settings ▸ Secrets, in capitals), `steps` |
| `token` | `label`, `header` (`Authorization` or one starting `X-`), `format` (text holding `{token}` once, such as `Bearer {token}`), `field: {label, pattern, hint, placeholder}`, `steps` |
| `form` | `label`, `fields: [{name, label, secret, pattern, hint, placeholder}]`, `steps` |
| `none` | for an open source; `label` optional |

A field's `pattern` is checked against what you paste; it is capped in length and refused if it could take very
long to check.

A `fetch` is `{id, url, query, items | zip, next, key, every, backfillDays, overlapDays}`:

- `url` and the values in `query` are templates; the engine fills `{window.start}` and `{window.end}` (dates,
  UTC) so a request asks only for the days it needs;
- `items`: where the list sits in the answer (a dotted path such as `data`; empty if the answer is the list);
  `zip`: an object of parallel arrays, zipped into one item per position (Open-Meteo answers that way);
- `next`: paging. The value at `from` goes into query parameter `query`; without `query` it is the next page's URL;
- `key`: a template that gives an item its identity (`{day}`, `{id}`); the item's day is how it is kept;
- `every`: how often, a number and a unit (`6h`; between `30m` and `7d`);
- `backfillDays` (up to 730): how far back the first run goes; `overlapDays` (up to 30): how far before the
  last complete end each later run starts again, to catch late corrections.

An `episode` is `{from, name, when, key, body}` and a `fact` is `{from, every: week|month, value, name, body}`.
`from` names a fetch's `id`. Facts are made only for complete weeks (Monday to Sunday) and months, and say
what changed against the period before. Templates are `{field.path}` with an optional `{field|filter}` and nothing
else: no conditions, no loops. A missing field reads "unknown", never an empty hole. The filters are `round`,
`round1`, `minutes` (seconds as hours and minutes), `date` and `percent`. A fact's template can also use `{mean}`,
`{min}`, `{max}`, `{count}`, `{trend}`, `{previous.mean}`, and `{week.start}`/`{week.end}` or
`{month.start}`/`{month.end}`; a brief line can use `{<fetch>.mean7}` and `{<fetch>.trend7}`.

The engine is `connectors/engine/` (`definition.py` checks, `fetch.py` fetches, `run.py` runs one connector,
`facts.py` summarises, `template.py` renders, `store.py` and `out.py` keep what is fetched and written).

### Example: Open-Meteo

`connectors/examples/open-meteo/connector.json` is a complete own connector. It reads one host, needs no sign-in,
asks for the last week's daily values, and says one sentence a day:

```json
{
  "id": "my-weather",
  "version": 1,
  "title": "Weather",
  "blurb": "The last week's highs, lows and rain where you live, from Open-Meteo.",
  "domains": ["api.open-meteo.com"],
  "auth": [{"kind": "none"}],
  "fetch": [
    {"id": "daily", "url": "https://api.open-meteo.com/v1/forecast",
     "query": {"latitude": "52.52", "longitude": "13.41",
               "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum",
               "past_days": "7", "forecast_days": "1", "timezone": "UTC"},
     "zip": "daily", "key": "{time}", "every": "6h"}
  ],
  "episodes": [
    {"from": "daily", "name": "Weather · {time}", "when": "{time}",
     "body": "High {temperature_2m_max|round1} °C, low {temperature_2m_min|round1} °C, rain {precipitation_sum|round1} mm."}
  ],
  "memory": {"group": "cx_my_weather", "kind": "weather"}
}
```

The coordinates are an invented place; an owner puts in their own. A catalog connector looks the same, with
the catalog-only fields (`order`, `reads`, OAuth, `brief`); `connectors/catalog/oura/connector.json` is the fullest.

### Tests to add

- Put the definition under `tests/fixtures/connectors/valid/` (own connectors named `my-...`); the loader test
  `tests/test_connector_definition.py` loads every file there, and the gateway's twin test in
  `suslik/test/connector-def.test.js` runs the same fixtures, so the two validators cannot drift.
- For a definition that must be refused, add a fixture under `tests/fixtures/connectors/invalid/` and its reason
  in `reasons.json`.
- Add fixtures of the source's answers (invented data, never a real account's) and a run of the engine against a
  stand-in server, as `tests/test_connector_engine.py` does for Oura: paging, the first run's backfill, a second run
  that sends nothing twice, a missing field.
- If you bring an adapter, test its sign-in and that no secret reaches a file or a log.
- Run `scripts/check_vocabularies.py` on your files, and `python3 scripts/docs_check.py` if you touch a document.

### The vocabulary rule

Suslik does not decide by lists of words ([NO_VOCABULARIES.md](../NO_VOCABULARIES.md)), and that applies to
definitions. A list of four or more word-like strings (in an array, or spelled out in a template as "a, b, c and
d") is refused; so is a pattern that is an alternation of words. A definition says where a value is and how to
phrase it, and leaves meaning to the model. Names of fields, hosts, scopes and secrets are identifiers, not
words, and are fine.

## The extension standard

Every service Suslik runs or shows (not only the sources above) is described in the same format and listed
once. A description is called an **extension**: one `connector.json` with **facets**, each facet being one thing
the extension does. The registry reads the descriptions and generates what used to be written by hand: the Memory
list, the backup lists, the scheduler's jobs, the secrets each container gets, the compose fragments, the
assistant's channels and skills, and the apps' rows (`/api/v1/connect/ext`, in `suslik/docs/API.md`, section
"Extensions"). The authority is `connectors/schema.json`; the annotations in it (`x-catalog`, `x-platform`,
`x-hosted`, `x-facets`, `x-kinds`) say who may use a field and where its code runs.

### Facets

| Facet | What it is | Runs in |
|---|---|---|
| `fetch`, `adapter` | the engine (or a reviewed adapter) fetches in the sandbox, as above | sandbox run |
| `runs` | commands in the extension's own image: sign-in, copy, sync, import, memory, check | sandboxed job container |
| `service` | a long-running container, defined in the extension's own compose fragment | sandboxed service container |
| `tools` | an MCP server for the assistant, reached through `connectors-proxy` | the proxy, egress through `cx-egress` |
| `upload` | files the owner sends go to the extension's inbox | inbox, then a run |
| `memory` | one memory source: its namespaces, prefixes, feeder run, watermark files, cap | trusted feeder |
| `backup` | what of its data is backed up and how | the backup run |
| `channel`, `skill`, `network` | the assistant talks through it; keys that switch a skill on; network plumbing | outside the sandbox (see [SECURITY.md](../SECURITY.md#what-each-facet-kind-may-reach)) |
| `destination` | a place backups go | the backup run |

An extension may have any mix. The `kind` field says what sort of description it is: `fetch` (the default),
`account` (a shared sign-in the extensions name in `account`), `platform` or `destination`; the older `mcp` and
`keys` are spellings of the `tools` and `skill` facets.

### Places

A description lives in one of four **places**, set by the directory it is read from, never by a field:

| Place | Directory | Who writes it |
|---|---|---|
| `catalog` | `connectors/catalog/<id>/` | shipped with Suslik, reviewed |
| `platform` | `connectors/platform/<id>/` | the platform's own parts (graph, vault, vault history, the assistant's state, media, the connectors' state, backups, Suslik itself). Always on; carry only `memory` and `backup` |
| `destination` | `connectors/destinations/<id>/` | a place backups go (disk, S3, SFTP, WebDAV); not shipped in step 1, it arrives with the backups |
| `custom` | `MYBOT_STATE_DIR/connectors/my-<id>/` | proposed and approved by the owner, as above |

An id is one thing: if two places hold the same id, the first of platform, destination, catalog, custom wins and the
other is refused with a reason (`catalogue.refusals`). Which fields a custom definition may use is the table below.

| | Catalog | Custom (`my-*`) |
|---|---|---|
| `fetch`, `episodes`, `facts`, `memory{group,kind}`, `transform`, `domains`, `auth` none, token or form | yes | yes |
| `oauth2`, `device-link`, `embedded-web`, `keys` | yes | no |
| `image`, `runs`, `service`, `egress`, `owns`, `exports`, `settings`, `channel`, `skill`, `network` | yes | no |
| `tools` (one https upstream) | yes | yes |
| `upload` | yes | yes (inbox, then the engine's `transform`) |
| `backup` | declared, in `backup` | always on: `state/` and `out/` |

### Stores and locations

`stores[]` lists what an extension keeps: `name`, `what` (one sentence the sheet shows under "What Suslik keeps"),
`at` and optionally `seal` (`at-rest`: sealed between runs and opened only into a run; `live`: plain in its own
directory while a service runs; absent: data, not a credential). The backup, the migrations and the docker proxy read
stores, never paths written in code. `at` is one of:

- `state`: `connectors/<id>/state`;
- `data:<dir>`: `DATA_DIR/<dir>`;
- `vault:<folder>`: one vault folder;
- `checkout` or `checkout:<dir>`: the Suslik checkout or a directory in it (the platform's own parts only);
- `{setting, default}`: a path an installation already has in a setting (so no data moves), else the default, written
  `data:<dir>`, `checkout:<dir>` or `setting:NAME/sub` (the path in another path setting, then a sub-directory).

A store path may not overlap another extension's (G5). If a setting that a location needs is not set, the plan says
so and the backup records the run as failed (`backup:plan`) while still backing up the parts that resolve.

### Runs, generated jobs, memory sources

`runs[]` are commands inside the extension's `owns` paths: `id`, `role` (`signin`, `copy`, `sync`, `import`, `memory`
or `check`), `job`, `run`, `schedule` (`{cron: [...]}`, `{every: "15m"}` or `{on: "upload"}`), `after`, `timeout`,
`jitter`, `catch_up`, `on_failure`, `mounts` (store names), `feeds` and `legacy`. A run with a time schedule becomes a
**job** with module `ext:<id>`: it runs while the extension is on, and a `memory` run also only while its source is
not paused. The job's name is `job`, else `<id>-<run id>`; a migrated service keeps today's name, schedule, timeout and
systemd unit exactly. `config/jobs.toml` keeps the platform's own jobs; `scripts/jobs.py` reads both.

`memory` for a catalog extension names its `source` (the id the apps and settings already use), `prefixes` and
`namespaces` of the graph that are its own, the `feeder` run, the watermark `state` files, `since`, `priority` and
`default`. The Memory page, the cap, the graph's Data health and the stray-namespace check all read this one block.
Memory is off for anything new (`default: off`).

### Backup block

`backup` is `{stores, exclude, check, consistency, schedule, quiesce, none}`: the stores backed up, what is left out,
restore-test samples (`json`, `sqlite`, `nonempty`, `counts`), how to make the copy consistent (`sqlite`, `snapshot`,
`plain`), the default schedule, whether to wait for every writer to memory (`quiesce`, generated from the runs with a
`memory` role), or `none` with a reason when nothing is kept. An `exclude` is either a glob inside a store
(`{store, glob}`) or the whole store (`{store, why}`: never backed up, such as the backup's own key and scratch).
Every store must be in `stores` or excluded, or the description has `none` (G5). A host's own folders that are not
Suslik's go in the instance file `config/rules/backup-extra.json`, not in a description.

### A service that already runs: two releases

A service that already runs moves in two releases, so that an update never stops a job, runs one twice or turns
anything off, whatever order processes restart in.

**First release: show it and move nothing.** Its jobs stay where they are, unchanged. Its existing switch, sign-in,
settings and data work as before. If existing settings can show its state truthfully, it may have a row in
`connectors/shown/<id>/service.json`. That row has no actions or routes that change anything, and saves no service
state. Python may still save its cache. The file is not a catalogue description. No generator, scheduler or switch
reads it, it is not in the apps' bundled catalogue, and it has only the fields listed in `scripts/shown_services.py`.
The code from before Calendar's reader that was checked does not use that folder as service, job, setting, switch,
sign-in or description data. When backups are on, the daily backup copies the folder with the rest of the checkout, and
its database search can list it. If a truthful row is not possible, the first release has no row, only tests that pin
how the service works today.

**Second release: its own reviewed plan.** First, release a version whose processes all understand the new records,
without using them. Only after the server has shown that every running process understands them may it use a separate
switch or move a job. If it cannot show this, jobs and switches stay as they were. The plan must cover processes that
start while files are being replaced, skipped versions, lost files, which service owns each job, restarts in any
order, going back and upgrading again, on both layouts. Hand-written entries are deleted only when no supported older
process can still need them.

The second release always needs the old-to-new update check: start the old version, keep its containers running,
replace the files, run `./install`, check the jobs and the other services, and go back. The check never runs on a live
server. A new install is not an update.

Updating an install to a new service row is done by stopping the services, updating the code, running `./install` and
starting them again.

Calendar, Contacts and Gmail have this row. Gmail's row (`connectors/shown/gmail`, module `gmail`, connection
`google`) shows only the import. Maps has no row yet: it has no module or connection that could show its state
truthfully. Real builds of every app are checked before any app release shows these rows.

### Adding a catalog extension

For a service that is more than a fetch:

1. Make `connectors/catalog/<id>/connector.json` with `id`, `version`, `title` and `blurb`; every user-visible
   text is English only, in the description itself (no translation file, no other script, G9). List its `owns` (the paths
   that are its code; each path has exactly one owner), its `stores`, its `runs` (and `service` with
   `connectors/catalog/<id>/compose.yml` under the profile `ext-<id>`), `memory`, `backup`, and `keys` for the
   secrets it needs.
2. If it replaces a service that is already switched on somewhere (a **migrated** service), first follow the two
   releases above. In the second release, keep every id, job name, schedule, systemd unit name, graph namespace and
   prefix, watermark file, data path and secret name exactly as it is today. Say what it replaced in `legacy`:
   `{module}` (the old `MODULES` name, read for the first on-state and written alongside every later change, so going
   back to older code finds it consistent) and, per run, `{systemd | crontab}`. A description with `legacy.module`
   must say `memory.default: carry`, so that a source whose memory is on stays on; the validators refuse `off` beside
   it. Both are removed once the installation is on the standard layout.
3. Capture today's behavior first as goldens under `tests/fixtures/extensions/golden/` (jobs, sources, scopes,
   backup lists, assistant config) and make the generated output equal them field by field.
4. In the second release, when its plan allows it, delete the hand-written entry the description replaces (a
   `LEGACY_*` table key, a `LEGACY_PARTS` part, a `jobs.toml` job, a compose profile), so that each table only
   shrinks.
5. Regenerate the files below, then run the owner invariant (`tests/test_owner_invariant.py`, G11) and the guards.

### Generated files

`python3 scripts/extension_gen.py write` regenerates, and `python3 scripts/extension_gen.py check` fails (exit 1,
naming them) when any is out of date; a test compares them byte for byte:

| File | Read by |
|---|---|
| `connectors/catalog.json`, `connectors/enums.json` | the apps' builds (offline first paint, the schema's kinds) |
| `suslik/connectors/source-views.json` | the gateway image (the memory sources the apps show) |
| `graph-tools/described-health.json` | the graph-tools image (Data health) |

At run time the registry also writes `registry.json`, `state/extensions.compose.yml` (the fragments `scripts/stack`
includes) and the extensions' key files; those are state, not files in the checkout.

### Guards

Structural tests keep the standard from eroding. None holds a list of services or words: each reads its ids
from the descriptions and the schema when it runs, and each has a mutant test (`tests/test_extension_mutants.py`)
that plants the violation and asserts the guard fails. They live in `tests/extension_guards.py` and
`tests/test_extension_standard.py`.

| Guard | Fails when |
|---|---|
| G1 | a source list is written by hand in the source, memory import, graphs, health or backup modules |
| G2 | the integration platform compares, switches on, or keys a table by a described id (the extension's own `owns` and `connectors/catalog/<id>/` are exempt) |
| G2k | a dispatcher has a case that is not an enum value of the schema |
| G3 | `jobs.toml` holds a job of an extension, runs an extension's code, or a generated job differs from its golden |
| G4 | a compose fragment lacks the container shape, or `SCOPES` holds a key a description declares |
| G5 | a description is incomplete: it does not load, an `owns` path is missing or shared, a store is neither backed up nor excluded, a namespace, prefix or setting has two owners |
| G6 | `backup.py` holds a path by hand, or the generated plan differs from its golden |
| G9 | a description has text that is not Latin script, or a translation file |
| G10 | after a sign-in or a run (backup and key export join in step 2), a file outside `sealed/` holds a secret's bytes |
| G11 | someone already running Suslik would see a change: `tests/test_owner_invariant.py`; on a live server `scripts/extension_invariant.py snapshot` before a deploy and `compare` after it (exit 2 means inconclusive, which fails the deploy check) |

(The apps have their own G7 and G8 over their screens, in their repositories.)

**Shrink-only.** For the tables that exist only until each migration deletes its key (`LEGACY_*`, `LEGACY_PARTS`,
`installer.MODULES`, the job names of `jobs.toml`, the profiles of `stack/compose.yml`, and G2's tolerated findings),
the guard compares the table with the same file at the merge base (`git show <base>:<file>`): keys may go, never
come. CI sets `SHRINK_BASE` to the pull request's base commit (or the push's previous head); locally, without it, the
base is `origin/main`. With no history at all the test prints `skipped: no merge base` and is skipped, so it never
passes silently.

## Sharing a connector with the catalog (planned)

Not built yet. The design is opt-in at every step and sends nothing by itself. On one of your own connectors
that has run well for 7 days, an explicit action ("Share with the catalog") would show you **exactly what would
leave the server**: the definition and the transform script, as text, and nothing else (no secrets, no saved
state, no logs, no fetched data). Only on a **second confirmation** would Suslik open a **pull request draft**
against the catalog, from the definition as shown. Nothing is sent automatically, a connector you do not share
never leaves your server, and a draft is only a proposal: it is reviewed like any other contribution before it can
join the catalog.
