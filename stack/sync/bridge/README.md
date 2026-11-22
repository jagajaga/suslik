# LiveSync bridge

Builds the `bridge` service of the `sync` module: [livesync-bridge] with local changes.

| File | What it changes |
| --- | --- |
| `bridge.patch` | Applied to upstream when the image is built. In `PeerStorage.ts`: file dispatch with bounded concurrency (`BRIDGE_DISPATCH_CONCURRENCY`, keep it at 1), no delays in the bulk scan, and `BRIDGE_IGNORE` — a regex of paths that are never uploaded (default: audio and video, so meeting recordings stay on the server; `""` uploads everything). In `Hub.ts`, `Peer.ts`, `PeerCouchDB.ts`, `main.ts`: survival of the AsyncWrap crash and data-integrity fixes. |
| `reconcile-deletions.py` | Run by the entrypoint every 30 min: deletes CouchDB documents whose file is gone from the vault and touches files CouchDB lacks. Aborts on a vault smaller than `RECONCILE_MIN_FS_FILES` (default 1000 — lower it for a new vault) and on a mass delete. |
| `entrypoint.sh` | Writes the bridge config from the environment, creates the database on a fresh CouchDB, and exits when the bridge loses CouchDB so Docker restarts it. |

## Source revision

The image is built from upstream at commit `95e8ce6d567e1b928a1c269711c5df1330f2727d`
(`LIVESYNC_BRIDGE_REPO`, `LIVESYNC_BRIDGE_REF`) with `bridge.patch` applied by `git apply`;
the build then checks the five changed files against `patched.sha256`. It therefore fails,
instead of producing an untested mix, when upstream moves under the patch.

The patch holds this project's lines plus one line of context per change: the smallest form
`git apply` accepts. It still quotes upstream: the context lines and the lines it replaces
(about 100 in all) and a few upstream statements it moves. Upstream publishes no licence, so
even this patch is not ours alone to publish: docs/modules/sync.md says what that means for
the `sync` module.

**Moving the pin.** Check out the new upstream commit, apply the patch (`git apply --3way`),
resolve, re-create it with `git diff -U1 > bridge.patch`, refresh `patched.sha256` with
`sha256sum Hub.ts Peer.ts PeerCouchDB.ts PeerStorage.ts main.ts`, and set the new commit in
`stack/compose.yml`, the `Dockerfile` and `config/instance.example.env`. Then run a sync
round trip (`E2E_FULL=1 scripts/e2e-install-test.sh` does one).

[livesync-bridge]: https://github.com/vrtmrz/livesync-bridge
