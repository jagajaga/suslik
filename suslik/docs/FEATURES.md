# Feature registry: the Android and Mac apps stay the same

**Rule: a feature lands on both apps, or the registry says why not.**

[`features.yml`](../features.yml) is the one list of user-visible Suslik features. Each has a stable id
(`chat.comments.selection`), a one-line title and a status per platform: `done`, `partial`, `missing` or `n/a`.
It lives here because both apps talk to this gateway and a cross-app feature usually changes it too.

What CI enforces (`scripts/features.py`, Python 3.9 standard library):

- here: the registry is well formed, ids are unique, and a feature that is done/partial on one platform and
  `missing` on the other has `deferred: <reason>` (`python3 scripts/features.py lint`);
- in each app (`check-features.sh` in the app repository's `scripts/`, on the self-hosted runners: the Linux build server in the
  Android app's `ci.yml`, the Mac builder in the Mac app's `ci.yml`): the same rules, plus every feature that is done/partial for
  that app has a `// feature: <id>` comment at its implementation, and every such comment names a known id that is
  done/partial for that app.

The apps carry a vendored copy (`features.yml`, `scripts/features.py`), so their CI needs no network or token for the
private jagajaga/suslik repo. The app's `check-features.sh` also compares the copy with this repo's `main` when it can fetch it
(`gh` or a token): a difference is a warning, or an error with `SUSLIK_FEATURES_STRICT=1`.

## Shipping a feature

1. Here: add or update the feature in `features.yml` (status for both platforms; `deferred:` for the side that does
   not get it yet, naming the work item or the reason it will not come). Merge to `main`.
2. In the app: `sync-features.sh` (or `SUSLIK_SERVER_DIR=<jagajaga/suslik checkout> scripts/sync-features.sh` there),
   put `// feature: <id>` above the code that implements it, run the app's `check-features.sh`, commit both.
3. When the other app catches up: set its status to `done`, drop `deferred:`, sync and mark that app too.

`scripts/parity-report [android|mac]` prints the gaps per platform.
