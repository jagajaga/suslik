# Module `sync`: the vault on your devices

Runs CouchDB and a bridge that keeps an [Obsidian Self-hosted LiveSync] database and the
vault directory on the server in step. Notes the assistant writes appear on your phone;
notes you write reach the assistant.

> **Licence: requires upstream licence; build-from-source at your own discretion.** The bridge
> is [livesync-bridge](https://github.com/vrtmrz/livesync-bridge), whose author has published
> no licence for it. This project does not ship it: `./install` clones it at a pinned commit on
> your machine and applies `stack/sync/bridge/bridge.patch`, which holds this project's changes
> but also quotes about a hundred upstream lines as context. Without a licence from its author,
> nobody — including this project — can grant you rights to that code; whether to build and run
> it is your decision. The installer shows this notice when you switch `sync` on and asks you to
> confirm. The project has asked upstream to add a licence; when that happens this notice goes.
> Everything else in this module (CouchDB, the configuration, `reconcile-deletions.py`, the
> entrypoint) is this project's or Apache-2.0.

```
./install module add sync
./install module login sync      # prints the address and where the credentials are
./install doctor sync
```

## On each device

1. Install Obsidian, create or open a vault, install the community plugin
   **Self-hosted LiveSync**.
2. In the plugin's setup choose "CouchDB" and enter:

| Field | Value |
|---|---|
| URI | domain mode: `https://sync.DOMAIN` (set `SYNC_DOMAIN` to change it; it needs its own DNS record). Local mode: `http://127.0.0.1:8080/sync` through an SSH tunnel |
| Username, password | `COUCHDB_USER`, `COUCHDB_PASSWORD` in `.env` in the checkout |
| Database name | `LIVESYNC_DB` (`obsidian`) |
| End-to-end encryption | on, passphrase `LIVESYNC_PASSPHRASE` from `.env`; path obfuscation **off** (the bridge needs readable paths) |

3. Let the first device upload or download, then repeat on the next device and choose
   "fetch from remote".

A phone cannot use an SSH tunnel comfortably: for phones use domain mode, or put the server
on a private network (Tailscale) and use its address there.

## What you should know

- **Audio and video stay on the server** by default (`BRIDGE_IGNORE` in `.env`; `""` syncs
  everything). Meeting recordings would otherwise fill a phone.
- **The reconcile pass** deletes database entries whose file is gone. It refuses to run on a
  vault with fewer files than `RECONCILE_MIN_FS_FILES` (the installer sets `1` for a new
  vault; raise it to about half your file count once the vault is established — it is the
  guard against an unmounted or emptied vault directory wiping every device).
- A file written to the vault in the first seconds after the bridge starts (after its scan,
  before it is watching) is not noticed until it changes again or the next reconcile pass.
- **The bridge** is built from upstream at a pinned commit plus a local patch, checked at
  build time (`stack/sync/bridge/README.md`).
- CouchDB holds your notes encrypted with the passphrase; the vault directory on the server
  holds them in plain text, because the assistant reads them.

## Checked by the install test (`E2E_FULL=1`)

The bridge image builds from the pinned commit with the patch and its checksums; a note
written into the vault directory appears in CouchDB. Not checked: a real Obsidian client.

[Obsidian Self-hosted LiveSync]: https://github.com/vrtmrz/obsidian-livesync
