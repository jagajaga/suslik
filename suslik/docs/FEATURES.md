# Feature registry: the Android, Mac and iPhone apps stay the same

**Rule: every app has every feature.** A new user-facing feature lands on Android, the Mac and the iPhone together,
or the registry says, for each app that lacks it, one of two things:

- it is **app-specific on purpose**: `platform_specific` on the apps it doesn't belong to, with the feature's
  `platform_specific: <reason>` (the Mac's menu bar, Android's recorder folder, the App Store updating the iPhone app);
- it is a **gap being worked on**: `missing` or `partial`, with `<platform>_deferred: "jagajaga/<app repo>#N <what>"`
  naming an open issue in that app's repository (Android: `jagajaga/suslik-android`; Mac and iPhone:
  `jagajaga/suslik-mac`). CI checks that the issue is open, and every README lists the gaps by id, so the count only
  goes down by landing the feature.

Nothing else may differ. There is no "by design" gap and no `n/a`.

[`features.yml`](../features.yml) is the one list. Each feature is one user action with a stable id
(`people.voices.sample_split`), a one-line title, a status per platform (`android`, `mac`, `ios`: `done`, `partial`,
`missing` or `platform_specific`) and, when it talks to the server, the gateway routes it uses (`gateway:`). It lives
here because every app talks to this gateway and a cross-app feature usually changes it too.

## What CI enforces

`scripts/features.py` (Python 3.9 standard library). Each rule has a test that breaks it
(`tests/test_features_registry.py`).

Here (`scripts/dev suslik gateway`, and the registry test in every Python run):

- the registry is well formed, ids are unique, every gap has its issue and every app-specific feature its reason
  (`features.py lint`);
- every route the gateway serves, and every route of the meetings service behind its proxy
  (`/api/v1/meetings/<its path>`), is named by a feature's `gateway:` or listed in `gateway_internal:` with why no app
  screen uses it; every route named there exists; a route registered with a path the reader cannot see fails
  (`features.py lint --server .`);
- every issue a deferral names is open (`features.py issues`, reads GitHub).

In each app (`check-features.sh` in the app repository, on its CI):

- **markers in screen code only.** The screen that shows a feature carries `// feature: <id>`. Markers count only
  in Android's `app/src/main/java/me/jagajaga/suslik/`, the Mac's `Sources/Suslik` and `Sources/SuslikUI`, and the
  iPhone's `iOS/App` plus the SuslikUI files its screens open (directly or through other SuslikUI views). A marker in
  `sus/` or `SuslikKit` is an error. Android is built on the Telegram X fork, whose screens draw some Suslik features
  with no Suslik screen of their own (the chat list, the chat): there a marker counts only in the fork files the
  feature's `android_screen_in_fork:` names, on the code Suslik added or changed; anywhere else in the fork it is an
  error. Every feature done/partial on the app needs a marker there, and
  every marker names a feature done/partial there (in SuslikUI: on either Apple app);
- **gateway calls.** The app lists the routes it calls (`gateway-calls.txt` on Android, `gateway-calls-mac.txt` and
  `gateway-calls-ios.txt` in the Mac repository). Each must be a route in the registry; calling a route whose features
  are all missing or app-specific on that app fails (the registry is wrong); a feature done on the app whose routes
  it never calls fails too;
- **tests.** Every feature done on the app has a test tagged `// feature: <id>` in that app's tests (Android
  `app/src/test`, `app/src/androidTest`, `sus/src/test`, `tests`; Mac `Tests`; iPhone `iOS/Tests`, `iOS/Flows`). For
  now a warning listing the untested ones; `--strict-tests` makes it an error once the gaps are tagged;
- **open issues** for that app's deferrals (`features.py issues --platform`);
- **the vendored copy agrees with this repository's `main`** (`features.py vendored`; `features.py` itself must be
  byte-identical). A row may differ from `main` only in this app's own columns (status, `_deferred`, `_notes`,
  `android_screen_in_fork`), and only in status:
  - *ahead* of `main` (missing or partial here, more done in the copy): the app pull request that lands the code flips
    the row, and the checks above hold it to its markers, routes and tests. On the app's `main` branch it is a warning
    until this repository's `main` syncs the flip;
  - *behind* `main` (`main` says done, the branch has an older status): another app pull request's feature merged
    first. A warning (pending) on a pull request; an error on the app's `main` branch, where the copy must have it;
  - the same status with other notes or issue: the pull request's progress on a partial row; a warning to sync;
  - anything else (another app's columns, a title, routes, a row added or dropped, `platform_specific`) fails: change
    it here first, then sync.
  Not being able to read `main` fails (`SUSLIK_FEATURES_STRICT=0` turns it into a warning for offline work).

## Shipping a feature

1. Here: add the feature to `features.yml` (a status for every platform; an issue for each app that does not have it
   yet; its routes). Merge to `main`. A feature the server serves first, before any app has it, is `missing` on every
   app with its issues and names its routes; so is a feature only some apps will have (a Mac-only one), `missing` on
   those and `platform_specific` on the rest (`lint` refuses a feature on no app otherwise).
2. In the app's pull request that implements it: `sync-features.sh` (`SUSLIK_SERVER_DIR=<jagajaga/suslik
   checkout>/suslik` for a local branch), then flip the row in the vendored copy (`done`, drop the `_deferred`), put
   `// feature: <id>` on the screen that shows it and on a test of it, list new routes in the app's gateway calls
   file, run `check-features.sh`. Never mark an app done here before its code is merged: every other pull request of
   that app would then fail for the missing code.
3. Right after the app pull request merges: a small pull request here copies the flip into `features.yml` (the app's
   `main` warns until it does), and closes the issue when no other feature names it.

`scripts/parity-report [android|mac|ios]` prints each platform's gaps; `features.py table --platform P` the README table.
