# Dropbox

The assistant finds and reads your Dropbox folders and files. It has no way to change or delete anything there.

## Turn it on

Open Suslik ▸ Settings ▸ Connections ▸ Dropbox.

- **Your server uses Dropbox already** (your backups go there): tap **Turn on**. Nothing else is asked.
- **It doesn't**: tap **Sign in to Dropbox**, allow it in the browser, and you are done.

Dropbox asks you to allow *rclone*. That is the tool Suslik reads files with; it has its own registration at Dropbox, so
you don't have to make a Dropbox app or copy keys. (Dropbox's own MCP server takes only programs it has approved.)

## What the assistant can do

`list_folder`, `find` and `read_text` (the first 200 KB of a text file). There is no tool that writes.

## Where things are

| what | where |
|---|---|
| the sign-in | `DATA_DIR/home/.local/state/suslik/cloud/dropbox-files/rclone.conf`, mode 600. Only the `dropbox-files` service mounts it; the assistant never sees it. It reaches the service through `connectors-proxy`, which adds a key |
| the service | `dropbox-files` in `stack/compose.yml`, module `dropbox-files` (`stack/dropbox/server.py`), in the backup's image |
| the sign-in's code | `scripts/cloud_signin.py` |

What Dropbox gives rclone is access to the whole Dropbox, for reading and writing. That Suslik only reads is decided by
the service, which has no tool that writes.

## Turn it off

**Turn off** stops the service. **Disconnect** also deletes the sign-in from the server. To end the access at Dropbox
too, remove rclone at dropbox.com ▸ Settings ▸ Connected apps (backups that go to Dropbox use the same registration).
