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

## Sharing a connector with the catalog (planned)

Not built yet. The design is opt-in at every step and sends nothing by itself. On one of your own connectors
that has run well for 7 days, an explicit action ("Share with the catalog") would show you **exactly what would
leave the server**: the definition and the transform script, as text, and nothing else (no secrets, no saved
state, no logs, no fetched data). Only on a **second confirmation** would Suslik open a **pull request draft**
against the catalog, from the definition as shown. Nothing is sent automatically, a connector you do not share
never leaves your server, and a draft is only a proposal: it is reviewed like any other contribution before it can
join the catalog.
