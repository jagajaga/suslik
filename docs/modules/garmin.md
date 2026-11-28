# Module `garmin`: your Garmin health data

The assistant's `garmin` skill (openclaw/skills/garmin) answers "how did I sleep", "my HRV this
week", "am I recovered" and writes a daily health report, from a store of your Garmin Connect data:
sleep, HRV, resting heart rate, Body Battery, stress, steps, weight and body composition, workouts,
VO2max, training readiness. Every 30 minutes the connectors tick (one scheduler for every connector; it honours a pause in the apps, Memory ▸ garmin) fills any missing day of the last
year, then refreshes yesterday and today. It is a connector of the connector framework
(connectors/catalog/garmin): the sync runs in the connector sandbox, which reaches only Garmin's own hosts
(scripts/connectors_run.py tick → scripts/garmin_run.py).

**State: experimental.** The sign-in, the sync and the migration are tested with a stand-in for Garmin.

## No plain-text password, session first

Your Garmin password is **sealed** (AES-256-GCM, scripts/connector_vault.py) and no file on disk holds it
in plain text, before or after you sign in; a test scans the whole state directory for its bytes after a
sign-in, a migration, a sync and a password re-sign-in. The sync **signs in from the saved session** (Garmin's own
tokens) and does not open the sealed password at all. Only when Garmin rejects the session does the
orchestrator open the sealed email and password and run once more with them. If Garmin then asks for its
emailed code, or Garmin refuses the password (a wrong password, for example after you changed it), the background run
cannot go on, so the connector shows **Sign in to Garmin again** and no further run tries the password (each try would email another code) until you sign in again in the app; runs from a
saved session go on.

## Setup

From the Suslik app: Settings ▸ Connections ▸ Add a Connector ▸ Garmin (also offered at the end of
the app's first-run setup). Type your Garmin Connect email and password; when Garmin emails you a
code (two-step verification), the app asks for it next. The connector (scripts/connectors_more.py) runs
garmin-sync/login.py, which signs in once, keeps only the session, and says "done"; the connector then seals the
email and password itself:

| Where | What |
|---|---|
| `…/suslik/connectors/garmin/sealed/` (mode 700; key in `state/secrets/connector-vault.key`, mode 600) | the sealed email and password |
| `…/connectors/garmin/state/tokens/` | the saved session, which the sandbox refreshes |
| `…/connectors/garmin/out/store.sqlite` | the sandbox's copy of the store |
| `OPENCLAW_CONFIG_DIR/garmin/garmin.sqlite` | the same store, published after every good run, which the assistant reads; `sync-status.json` beside it says how the last run went |

Signing in switches the module on (`MODULES` gains `garmin`), turns the connector on and starts the first
sync at once. Disconnect in the same place: the sealed login and the session are deleted and the module goes
off; the synced data stays (delete `OPENCLAW_CONFIG_DIR/garmin/` to remove it).

**Sign in again.** When the app shows "Sign in to Garmin again" (the saved session was rejected and the sealed
password did not get a new one, for example after a password change or a code request), open the same place and
type the email and password again (and the code, if Garmin asks).

Memory is off by default like every connector: turn it on on the Memory page to have a daily summary
(steps, resting heart rate, sleep, HRV, workouts) and weekly facts (steps, sleep time, resting heart rate, HRV, each
against the week before) remembered.

## Moving from the older layout

Earlier versions kept the login in plain text in `…/suslik/garmin/credentials.json`. The first run of the new code
moves it in place (scripts/garmin_migrate.py): it copies the file to `credentials.json.pre-vault` (mode 600), seals the
email and password and reads them back, moves the session to the connector's directory, runs one sync from the
vault, and only then deletes `credentials.json`, the old session and the backup (the backup is itself a plain
password, so it goes as soon as a run proved the vault works). If any step fails the old files stay and the next
run tries again. The skill's notes and saved reports, which live in `garmin.sqlite`, are carried over: each run
takes them from the published file before fetching.

## What runs where

| Step | Where | Has |
|---|---|---|
| sign-in | the connector (`suslik-connect`) | the password, once, passed to the helper on stdin and sealed after; never logged or answered back |
| sync | the connector sandbox, started by the connectors tick | the saved session (the password only after a rejected session); Garmin's hosts, through the egress proxy |
| answers | the assistant (`openclaw-gateway`) | the store only: never the login, and it cannot change anything in your Garmin account |

On an installation without the stack (no stack network, so no sandbox) the same script runs from its own user timer,
`garmin-sync/garmin-sync.timer`, whose unit sets `SUSLIK_GARMIN_HOST_MODE=1`, and the adapter runs **in that process** as trusted catalog code, with the same rules
(session first, sealed password only after a rejected session, the store published the same way; no memory episodes,
those need the sandbox). Only that flag allows it: on the stack a missing sandbox is an error, never an unsandboxed run. The script uses `garmin-sync/.venv/bin/python` when it exists, so that venv needs `garminconnect`
and `cryptography` (`garmin-sync/.venv/bin/pip install garminconnect==0.3.2 cryptography`). `garmin-sync/sync.py` is a thin
entry to the same code and takes the same lock.

Things to know: Garmin rate-limits sign-ins ("wait before signing in again"); the app says so, and a
try an hour later works.
