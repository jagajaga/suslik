# Module `garmin`: your Garmin health data

The assistant's `garmin` skill (openclaw/skills/garmin) answers "how did I sleep", "my HRV this
week", "am I recovered" and writes a daily health report, from a store of your Garmin Connect data:
sleep, HRV, resting heart rate, Body Battery, stress, steps, weight and body composition, workouts,
VO2max, training readiness. Every 30 minutes the `garmin-sync` job fills any missing day of the last
year, then refreshes yesterday and today (scripts/garmin-sync.sh → garmin-sync/sync.py).

**State: experimental.** The sign-in and the job are tested with a stand-in for Garmin; the sync
itself is the code that runs on the older layout.

## Setup

From the Suslik app: Settings ▸ Connections ▸ Add a Connector ▸ Garmin (also offered at the end of
the app's first-run setup). Type your Garmin Connect email and password; when Garmin emails you a
code (two-step verification), the app asks for it next. The connector (scripts/connectors_more.py) runs garmin-sync/login.py,
which signs in once and keeps:

| File | What |
|---|---|
| `DATA_DIR/home/.local/state/suslik/garmin/credentials.json` (mode 600) | email and password: Garmin's saved session expires, and the job signs in again with them |
| `…/garmin/tokens/` (mode 700) | the saved session |
| `OPENCLAW_CONFIG_DIR/garmin/garmin.sqlite` | the synced data, which the assistant reads |

Signing in switches the module on (`MODULES` gains `garmin`) and starts the first sync at once. Disconnect in
the same place: the login and the session are deleted and the module goes off; the synced data stays (delete
`OPENCLAW_CONFIG_DIR/garmin/` to remove it).

## What runs where

| Step | Where | Has |
|---|---|---|
| sign-in | the connector (`suslik-connect`) | the password, once, passed to the helper on stdin; never logged or answered back |
| sync | the scheduler's job `garmin-sync` | the login and the session; the internet |
| answers | the assistant (`openclaw-gateway`) | the store only: never the login, and it cannot change anything in your Garmin account |

On the older layout the same sync runs from its own user timer,
`garmin-sync/garmin-sync.timer`, with the login under `~/.local/state/suslik/garmin`.

Things to know: Garmin rate-limits sign-ins ("wait before signing in again"); the app says so, and a
try an hour later works.
