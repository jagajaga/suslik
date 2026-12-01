# Feature registry: the Android, Mac and iPhone apps stay the same

**Rule: a feature lands on every app, or the registry says why not.**

[`features.yml`](../features.yml) is the one list of user-visible Suslik features. Each has a stable id
(`chat.comments.selection`), a one-line title and a status per platform (`android`, `mac`, `ios`): `done`,
`partial`, `missing` or `n/a`. It lives here because every app talks to this gateway and a cross-app feature usually
changes it too.

## Why a platform lacks a feature

A feature that is `missing` on a platform while another has it `done` or `partial` needs a reason for that platform:

- `<platform>_by_design: <reason>`: it will never come there (for example `ios_by_design:` for a theme picker when
  the app follows the system's look). When it makes no sense there at all, use `n/a` instead: no reason needed.
- `<platform>_deferred: <work item>`: it comes later. Name the pull request or the work item
  (`ios_deferred: "suslik-mac feat/ios-people: ..."`).

`deferred:` or `by_design:` without a platform covers every platform that lacks the feature. A deferred reason may
also explain a `partial` status. CI refuses a reason on a platform that is `done`, a deferred one on `n/a`, and both
kinds for one platform.

## What CI enforces

`scripts/features.py` (Python 3.9 standard library):

- here: the registry is well formed, ids are unique, and every gap has its reason (`python3 scripts/features.py
  lint`, in the gateway job);
- in each app (`check-features.sh` in the app repository's `scripts/`, on the self-hosted runners: the Linux build
  server in the Android app's `ci.yml`, the Mac builder in the Mac app's `ci.yml`): the same rules, plus every feature
  that is done/partial for that app has a `// feature: <id>` comment at its implementation, and every such comment
  names a known id that is done/partial for that app.

The iPhone app lives in the Mac repository (`iOS/App`) and builds the code it shares with the Mac app
(`Sources/SuslikUI`, `Sources/SuslikKit`). The Mac repository's guards run `features.py check --platform mac` over
`Sources` and `features.py check --platform ios` over `iOS/App` and the shared code. A marker in the shared code serves
both Apple apps: it may name a feature that is done/partial on either of them, and it counts for both. So set `ios:
done` only when the iPhone app really shows the feature (its own screens, or a shared view its shell opens), not
because the shared code has a marker.

The apps carry a vendored copy (`features.yml`, `scripts/features.py`), so their CI needs no network or token for the
private jagajaga/suslik repo. The app's `check-features.sh` also compares the copy with this repo's `main` when it can
fetch it (`gh` or a token): a difference is a warning, or an error with `SUSLIK_FEATURES_STRICT=1`.

## Shipping a feature

1. Here: add or update the feature in `features.yml` (a status for every platform; `<platform>_deferred:` or
   `<platform>_by_design:` for each side that does not get it). Merge to `main`.
2. In each app: `sync-features.sh` (or `SUSLIK_SERVER_DIR=<jagajaga/suslik checkout> scripts/sync-features.sh`
   there), put `// feature: <id>` above the code that implements it, run the app's `check-features.sh`, commit both.
3. When another app catches up: set its status to `done`, drop its reason, sync and mark that app too.

`scripts/parity-report [android|mac|ios]` prints each platform's gaps against the others.
