---
name: connectors
description: "Draft a connector for the owner's approval: a small definition that fetches something from a web API he uses (weather, a scale, a tracker) into his memory on a schedule. Use when he asks you to connect a new service that has an https API and is not already in Settings > Connections. You only propose; he approves in the app."
user-invocable: false
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] }
      }
  }
---

# connectors

A **connector** is a short JSON definition (and rarely a small script) that tells Suslik which web API to
read, how often, and how to turn what comes back into memory episodes and weekly or monthly summaries. You
draft it; **the owner approves it in the app**. Nothing you write runs until he does, and it then runs in a
sandbox that can reach only the hosts the definition lists.

## When to use it

- He asks to bring a service's data into his memory ("track my weight from this scale", "keep the weather
  where I live") and it has an https API that returns JSON.
- Not for a service that is already in Settings > Connections (Garmin, Oura, Slack, Fireflies, flights): tell
  him to switch that one on there.
- Not for sending, writing or changing anything at the other service: connectors only read.
- Not when there is no API (a website only); say so and offer a different route.

## The definition

One JSON object. This one is complete and accepted as is (Open-Meteo needs no sign-in); copy its shape:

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

How to read it:

- `id` starts with `my-`; `title` and `blurb` are what he sees. `version` is 1 (raise it when you re-propose).
- `domains` lists **every** host the connector talks to, nothing more. Each `fetch[].url` is on one of them.
- `auth` says how it signs in: `{"kind": "none"}`, or `{"kind": "token", "label", "header", "format": "Bearer {token}", "field": {"label", "pattern"}}`.
- `fetch[]` is one request each: `url`, optional `query`, `items` (where the list is in the answer) or `zip`
  (parallel arrays, as above), `key` (what makes an item unique), `every` (`30m`, `6h`, `1d`).
- `episodes[]` turns items into memory entries with templates: `{field}` and `{field|round1}`.
- `facts[]` adds weekly or monthly summaries (`mean`, `count`, `min`, `max`, `trend`) of one number.
- `memory.group` is `cx_` plus the id with underscores.

## Rules

1. **https only.** Every URL starts with `https://`. No plain http, no IP addresses, no local hosts.
2. **List every host in `domains`**, and keep it to the API's own hosts.
3. The id starts with **`my-`**.
4. **No OAuth** in a custom connector: only `none` or `token`.
5. **Prefer templates.** Episodes and facts are templates; most services need nothing else.
6. Add a **`transform.py` only when templates cannot say it** (a value that must be computed or reshaped), and
   then set `"transform": true`. Standard library only, at most 16 KB, one function:
   `def transform(fetched, ctx)` returning a list of `{key, name, body, when}` (all text; `when` an ISO date).
7. **No lists of words** anywhere (no keyword tables, no "if the title contains one of these"): the guard
   refuses a definition or script that holds one. Say what was fetched, do not classify by word lists.
8. **NEVER ask for, accept or write a token, key or password** in the chat, the definition, the note or the
   script. If the service needs one, declare the `token` auth with its `field` and tell him: "The app will ask
   for the token on the approval sheet." He pastes it there; it is sealed and you never see it.

## Proposing it

Write the definition to a file (and the script, if any), then:

```bash
python3 {baseDir}/propose.py --file connector.json [--transform transform.py] [--note "what it is for"]
```

- On success it prints `✅ proposed (id …)`. **Tell him to open the Inbox item "Approve the <title> connector?"
  to read the summary and approve.** Say what it will read and how often, in a sentence. Nothing is on until he
  approves; memory for it stays off until he turns it on.
- On refusal it prints `⚠️` and the reasons. Fix exactly those and propose again (a changed proposal for the
  same connector replaces the open one). Do not argue with a reason; do not work around it.
- Limits: at most 5 open proposals, 10 proposals an hour; a proposal expires after 7 days.

## Checking on it

```bash
python3 {baseDir}/propose.py --status <id>
```

Prints `waiting`, `approved`, `rejected` or `expired`. Report it plainly. After `approved` the first fetch
starts on its own; if it later fails, he sees it in Settings > Connections.
