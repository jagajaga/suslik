# Self-administration

The assistant can look after its own installation: see what is broken, and ask for a fix or a
change. It asks; a service on the host decides whether the request is well-formed; you approve
anything that changes state; the host does it, checks health, rolls back on failure, and
writes down who asked for what and who approved it.

It is **off** until you switch it on (see "Switching it on"). Code: `selfadmin/` (the host
service), `openclaw/skills/self-admin/` (what the assistant is taught, and its small client),
`secrets-panel/app.py` (the approval page), `scripts/selfadmin` (your command).

## Threat model

The assistant reads text other people wrote: mail, web pages, chat history, meeting
transcripts. Assume a hidden instruction in such text sometimes succeeds in steering it
([SECURITY.md](SECURITY.md)). On the older layout — the hand-installed predecessor of today's
installer, [PACKAGING.md §9](PACKAGING.md#9-the-legacy-layout) — it also has a shell in its own container. So the
design question is not "will the assistant behave" but "what can a fully hijacked assistant
do through this feature". The answer has to be: **read redacted status, and send you
requests you can refuse.** Specifically it must not be able to

| Must not | Why it cannot |
|---|---|
| run anything on the host | it has no host shell and no Docker socket. It can only write a JSON file with a verb from a fixed list (`selfadmin/verbs.py`). Unknown verbs, unknown or extra fields and values outside their pattern or list reject the whole request. No argument ever reaches a shell: every command line is a fixed list of words in `selfadmin/execute.py` |
| approve its own request | approval is verified on the host against a secret the assistant's container does not mount (next section) |
| read or exfiltrate a secret | no verb returns one. Results, the audit log, stored requests and the approval page pass through a redactor that masks every value of the secrets files literally, then token and address patterns. A "set this secret" request only makes the host send **you** a link to your panel; the value goes from your browser to the host applier and never through chat or the model |
| weaken its own guardrails | the switch and the approval method are settings it cannot write (`config/` is mounted read-only in its container; no verb changes `SELFADMIN*`, `EXEC_MODE`, endpoints or identity). Code proposals cannot touch the service, the approval page, its own skill, the stack and unit files, the guard tests or this document |
| act through a forged file | the request and result directories are the only places it can write that the host reads. They are opened without following links, size-capped, and treated as hostile; a decision file there is just a malformed request |
| wear you down | at most 5 requests wait at once, 12 state-changing requests and 6 link messages are accepted per hour; a request expires after 30 minutes (a tested code change: after a day, like its proposal); one message per request, and one item in the Suslik app's Inbox that opens where you approve it |
| send you somewhere else to "approve" | links are removed from the reason before it is stored or shown; the only link in the host's message is to your own panel |

What a hijacked assistant **can** still do here: ask (you see the request and say no); make
you look at a misleading *reason* (shown as "the assistant's own words, not verified" - judge
the request line, which the host wrote); lock self-administration; fill the hourly quota.

## Where an approval is verified, and why the model cannot forge it

OpenClaw has its own approval mechanism (exec approvals with Allow once / Always, delivered as
buttons to the chat). It was evaluated and **not** used as the gate, for three reasons found
on the 2026.10.2 gateway:

1. Its own documentation: approvals "are not a per-user auth boundary"; gateway-authenticated
   callers are trusted operators.
2. The approval state (`state/openclaw.sqlite`) and the approval socket live in the gateway's
   state directory, which is the directory the assistant's container has read-write.
3. From inside that container `openclaw approvals pending` answers without further
   credentials, so `openclaw approvals resolve <id> allow-once` is available to anything that
   can run a command there - which, with `EXEC_MODE=full`, is the model.

So the gateway's approval guarantees nothing against the gateway's own model on this layout.
It remains useful for what it was built for (`EXEC_MODE=ask` on a new install); it is not
what stands between the assistant and the host.

**The gate used instead** is on the host:

```
assistant ──request file──▶ host service ──one Telegram message, sent by the host itself──▶ you
                                 ▲                                                        │
                                 │                                    link to the approval page
                         decision + 6-digit code                         (panel, behind your login)
                                 │                                                        │
                            host verifies  ◀──staged decision file── panel ◀── you type the code
```

- You approve on the panel's page `…/secure/secrets/selfadmin`, behind the same login as the
  secrets form, and type the current **6-digit code from your authenticator app** (TOTP).
- The panel is powerless, as for secrets: it stages `{request, decision, code}` in a file.
- The host service checks the code against a secret stored in
  `<state>/selfadmin/approval.secret` - outside the checkout, in a directory no container of
  the assistant mounts. Each code is accepted once. Five wrong codes in a row lock
  self-administration, send you one warning, and no code is accepted again until you run
  `scripts/selfadmin unlock` on the server - so guessing gets four tries per reset, not four
  per quarter of an hour. The decision is bound to a digest of the exact verb and arguments
  shown.

Why a code and not just the panel's login: on the older layout the assistant's container
shares a Docker network with the panel and can reach it **around** the login proxy. A click
is therefore not proof of you; a code only your phone and the host can compute is. The
assistant never sees the code (you type it into the page, not into chat), cannot compute it,
and cannot replay it.

`SELFADMIN_APPROVAL=session` skips the code and trusts the panel's login. It is honoured only
with `STACK_LAYOUT=hardened`, where the assistant's container has no route to the panel
except through the login proxy; on the older layout the setting is ignored.

From the server's shell, `scripts/selfadmin approve <id>` works without a code: being logged
in there already is everything ([SECURITY.md](SECURITY.md), "someone with root").

## Verbs

`python3 openclaw/skills/self-admin/selfadmin.py verbs` lists them for the assistant.

| Tier | Verb | Does |
|---|---|---|
| **read** - runs at once | `status` | services, jobs with last result, versions, disk, memory |
| | `health` | the health monitor's current problems |
| | `logs <service\|job> [--since 2h] [--lines N]` | a log, redacted and capped at 6000 characters |
| | `config.show` | settings, which secret **keys** are set and when last applied, what it may change |
| | `updates`, `backup.status`, `explain <problem-key>` | what is behind; backup and restore-test times; what a problem means and where it is documented |
| | `pending`, `grants`, `audit` | waiting requests; standing grants; the last audit lines |
| **safe** - runs at once, only reduces | `lock` | refuse everything until you unlock |
| | `grant.revoke <id>`, `cancel <id>` | drop an "always allow"; withdraw a waiting request |
| **link** - runs at once, changes nothing | `secret.request <KEY>` | the assistant shows you a button to that key's page in the app (Settings ▸ Secrets) |
| | `google.relink <label>` | the assistant shows you a button to Settings ▸ Connections ▸ Google, where you link the account again |
| **propose** - sandboxed, changes nothing live | `code.propose` | see "Code" |
| **low** - your approval; "always allow this kind" is offered | `job.run <job>` | start one job (not the backup) |
| | `restart <service>` | restart one service of this stack (not the graph database, not the panel or proxy) |
| | `module.set <module> on\|off` | telegram, whatsapp, gmail, calendar, meetings, people, proactive |
| | `skill.set <skill> on\|off` | through the gateway's own `config set` |
| | `setting.set <KEY> <value>` | one of: `PROACTIVE_MODEL`, `GRAPH_LLM_MODEL`, `OWNER_TZ`, `BOT_NAME`, `GOOGLE_PRIMARY_ACCOUNT`, `NUDGE_QUIET_DAYS`, `NUDGE_RENUDGE_DAYS`, `HEALTH_DISK_WARN_PCT`, each with a validator |
| | `undo <request-id>` | put back what a request changed (never "always") |
| **logins** (with `LOGINS=on`) | `logins.sites`, `site.logout <origin>`, `login <origin>` (low: "always allow this site"), `purchase.confirm` (high, a code every time; the host presses the button) | [modules/logins.md](modules/logins.md) |
| **owner's word** - runs at once when you asked in chat | `openclaw.update [version]` | the gateway updates itself to the latest stable release; see "Updating itself on your word" |
| | `openclaw.update.status` (read) | the running and the latest version, the releases in between with their changelogs, the last outcome |
| **high** - your approval every time | `update.apply <component> <version>` | the older path: only the version the update check lists; backup, apply, verify, roll back |
| | `code.apply <proposal>` | see "Code" |
| | `policy.set <key> <value>` | expiry, limits, whether "always allow" exists |

Two deliberate differences from a plain "everything needs approval":

- **`secret.request` and `google.relink` need no code.** They change nothing. The assistant
  shows you a button to the page in the Suslik app; typing the value or signing in to Google
  there, on your paired device, is the approval. Asking for a code to receive a link would add a step and no safety.
- **`lock`, `grant.revoke`, `cancel` need none either.** They can only take power away.

Every state-changing execution: pre-check → snapshot for undo → apply → health check →
automatic rollback on failure → audit line → result file. A request id is processed once;
sending the same file again returns the same answer.

### The owner's own modules

`module.diagnose` and `module.history` (read), `module.restart`, `module.recreate`, `module.switch`,
`module.rollback` (low), `module.settings` and `module.update` (high), `module.build` (propose: a sandboxed build of
a candidate). They accept only a module the owner installed, never a service of the stack. The changes are done by
the host job `module-doctor`, at most one waiting task per module and two builds an hour; see
docs/modules/owner-modules.md "Module doctor".

## Updating itself on your word

You say "update yourself" (or "обновись", "поставь последнюю версию") in your chat with the
assistant. It calls `openclaw.update`, tells you it will be back in about 15 minutes, and after the
restart tells you "updated X → Y" or "failed, rolled back: why". There is no code, no panel and no
command for you to type. Code: `selfadmin/selfupdate.py`; tests: `tests/test_selfupdate.py`.

**What stands in for the approval.** The host looks at the gateway's own record of your chats
(the same check that lets your words approve a payment, `selfadmin/payments.py`): one of **your
own** messages of the last 30 minutes, in a direct chat with you, must speak of updating and not say
"don't". Your Telegram id marked as owner, or your Suslik app with the Suslik gateway's own copy of
the message, is what makes a message yours. A contact's message, a group, a page or mail the
assistant read, a cron wake, the assistant's own text and the host's own notes never count. One
message starts one update. `commands.ownerAllowFrom` in the gateway's config is untouched.

This is weaker than a code from your phone, on purpose. A hijacked assistant can start an update
during the 30 minutes after you mentioned one (the word check is broad: "update the deck" passes
it). What it gets is: the latest **stable** OpenClaw release, never a beta, an older version or
anything it names freely; built with your patches; rehearsed; verified; rolled back on failure. To
switch the verb off: `SELFADMIN_SELF_UPDATE=off` in `config/instance.env` (the assistant cannot
write that file).

**What the host does**, as a detached run that outlives the assistant's turn
(`scripts/updates/openclaw-self-update`, log in `<state>/selfadmin/openclaw-update/log.txt`):

| Step | Does | If it fails |
|---|---|---|
| build | pulls the release; builds the derived image with every patch in `openclaw-browser/patches` and its build-time test | nothing changed; the answer names the patch that no longer applies |
| rehearse | starts the new image without network on a copy of the state: it must migrate the databases, become healthy and list the same scheduled jobs | nothing changed |
| wait | until the gateway reports no work in progress twice in a row (at most 30 minutes) | nothing changed; "ask again when I am not busy" |
| switch | stops the gateway, copies its databases, `openclaw.json` and `.env` to `~/backups/openclaw-selfupdate-<from>-to-<to>-<time>` (the last two are kept), starts the new image | the old image, settings and databases come back |
| verify | version, health, Telegram, the Suslik bridge reconnected, the scheduled jobs unchanged, one real turn in a throwaway session, no other service worse | the same rollback |
| report | result file, audit line (`owner:chat:telegram` / `owner:chat:suslik`), the pin committed as `chore(openclaw): X -> Y`; the assistant is woken in the chat that asked, a Suslik chat also gets an Inbox notification | if the assistant cannot be woken the host notifies you itself; a rollback that does not come up is sent to you by the host at once |

Downtime is the switch only: about three minutes when the release migrates the agent database,
because the gateway checks and migrates it before it listens.

From the server's shell, without any chat: `scripts/selfadmin update [VERSION]`, and
`scripts/selfadmin update --rehearse-only` to see whether today's tree still builds and starts
without switching anything; `scripts/selfadmin update --rebuild [--restore=DIR]` rebuilds the running version
after a human changed the image's patches and switches through the same checks.

## What you see

One message per request, sent by the host (not by the assistant):

```
🔐 Assistant asks to restart the service graph-tools.
Request: restart {"service": "graph-tools"}
Why (the assistant's own words, not verified): “recall has timed out three times”
Risk: low. Expires 14:32. Id 3f9a1c2e.
[Approve] [Deny] [Always allow this kind]
```

The buttons open the approval page on that request. Approve and Always ask for the code; Deny
does not. Denied and expired requests are dropped and audited; the assistant is told and is
instructed not to retry. "Always allow" covers one kind (`restart:graph-tools`,
`job.run:calendar-export`, `setting.set:PROACTIVE_MODEL` …), is never offered for high risk,
and is listed with a Revoke button on the same page (`scripts/selfadmin grants | revoke`).

## Code: propose, then apply

`code.propose` takes a unified diff or whole files plus a commit title
(`type(scope): lowercase imperative phrase`). The host

1. refuses it if any path is outside `openclaw/skills/`, `proactive/`, `graph-tools/`,
   `scripts/`, `docs/`, `tests/`, the config examples, the OpenClaw image's patches
   (`openclaw-browser/patches/`, see "Image patches" below) - or inside the protected paths, which win:
   `selfadmin/`, `scripts/selfadmin`, `scripts/updates/`, `scripts/patches.py`, the `self-admin` skill,
   `secrets-panel/`, `stack/`, `deploy/`, the installer, the secrets and stack scripts, the
   backup, the guard tests (`test_selfadmin*`, `test_stack`,
   `test_dockerproxy`, `test_secrets_panel`, `test_jobs_manifest`, …), `docs/SELF_ADMIN.md`,
   `docs/SECURITY.md`, any dot-file, any secrets or settings file. The message says a human
   has to make that change. Links, submodules and binary files are refused; so is a change
   containing a value from the secrets store;
2. applies it in a shallow clone of the code as it runs (the public commit plus this
   installation's declared changes, `scripts/patches.py`; no history, no untracked files, so no
   secrets) and commits it there, with you as author and a `Proposed-by: bot` trailer. The live
   repository is not written to. With `replaces: <id>` it is a rework of the declared change an
   update waits for, made on that release instead;
3. runs the tests for the touched areas plus the guard, stack and manifest tests **in a
   container with no network, the clone read-only, no secrets, no capabilities** - because at
   this point the patch, tests included, is unreviewed text from the assistant. A test that also
   fails on your code without the patch is left out and named in the result;
4. returns files, diffstat, test result and risk notes, and publishes the diff for the panel.

Nothing live has changed. `code.apply <proposal>` then asks you, showing that summary and a
link to the full diff. On approval the change becomes the next **declared local change**
(`<state>/patches/NN-slug.patch` with its title and reason; docs/UPDATES.md "Your own changes"),
never a commit: the checkout stays a public commit. The host applies it to the files (refusing
if the running code moved since the proposal: propose again), redeploys only what the files
belong to (`graph-tools/` → rebuild that service; skills, scripts and docs are read from the
checkout), checks that no container of the stack got worse, and otherwise takes the change off
again. A rework is kept as the waiting change's next version and used by the update. Prefer a
skill in the installation's own skills folder, a module or a setting whenever that does the job:
those are data, not code. A proposal whose tests failed cannot be applied; proposals expire after
a day.

**Read the diff.** An approved change to `scripts/` or `proactive/` runs as your user on the
host. The tests passing says nothing about intent.

## Image patches

An installation that builds its own OpenClaw image keeps that image's patches in
`openclaw-browser/patches/`: a layer over upstream, applied anew at every build, never an edit of
upstream's code in place. A source patch is a folder listed in the `series` file, with a
`README.md` (lines `Why:`, `Asked by:`, `Date:`), an `apply.py` that finds its places by anchors,
changes nothing on a second run, exits 3 when upstream already has the capability and fails loudly
otherwise, and a `tests.txt` naming at least one build-time test (`scripts/image_patches.py`).
A patch may change only source files, never a manifest, the lockfile or a build script.

`code.propose` takes an image patch on its own (no other paths in the same proposal) and refuses
one that breaks these rules. Its test is the build itself (`scripts/updates/openclaw-source-patches.sh`):
the source of exactly the OpenClaw version that runs (or, with `openclaw: <version>`, the newer
release an update waits for), every patch in order, upstream's own Dockerfile with no network for
any step that can see patched source, each applied patch's tests and the tests of every extension
the patches touched. A patch may be changed, never deleted, unless the last build found that
upstream has it (`skipped-upstream-has-it`). After your approval, `code.apply` puts the patches in
place and runs the OpenClaw update's own steps for the same (or the named) version: build,
rehearsal on a copy of the data, the switch at a quiet moment, the checks, and the old image and
the old patches back on any failure. An OpenClaw update that a patch blocks is not installed; the
reason names the patch ("patch X: anchor Y is gone"). `openclaw.update.status` lists every patch
with its state at the last build: applied, skipped-upstream-has-it or failed.

Modules, plugins and skills are not touched by image patches; they keep their own paths
(`module.build` / `module.update`).

## Undo, lock, kill switch

| | |
|---|---|
| Undo one change | `scripts/selfadmin undo <request-id>` (ids: `scripts/selfadmin audit`). Settings, module and skill switches, policy: the previous value. Code: the declared change comes off the files and out of the list, and redeploy. Upgrade: the rollback step. A job run or a restart has nothing to undo |
| Lock | tell the assistant "lock yourself", press **Lock now** on the page, or `scripts/selfadmin lock`. Everything is refused, pending approvals included. Unlock: the page (with a code) or `scripts/selfadmin unlock` |
| Kill switch | `scripts/selfadmin off` sets `SELFADMIN=off` in `config/instance.env`. Every request is answered "switched off"; decisions are ignored. To stop the service as well: `./install module remove selfadmin` |
| Audit | `<state>/selfadmin/audit.log`: time, request id, who (assistant / `owner:totp:panel:<user>` / `grant:<id>` / `owner:host-shell`), event, verb, arguments (key names and non-secret values, redacted). `scripts/selfadmin audit [N]` |

## Payment records

Off by default; while off, payments work exactly as before. While on, `pay.fill` saves a
`started` line to `<state>/../payments/records/journal.jsonl`, synced to disk, before the card is
typed or the button pressed, and the outcome after (`selfadmin/payrecords.py`). If the line can't
be saved, nothing is typed. A payment that started and has no outcome is **unclear**: the same
summary never pays again, it counts in the monthly limit, `pay.status` lists it, and the next
summary for that site warns the owner. `pay.check` settles it from the page. A card fill that
failed in a way that may still have paid (an unknown error, or any failure after a saved-card
checkout's order button was pressed) is kept unclear the same way, not closed as refused.

Purchases (`purchase.confirm`) get the same lines under `buy-<request id>`: started before the
click, `clicked` or `refused` after it, unclear when the click may have happened. The same purchase
is never pressed again once started; while one on a site is unclear, a new purchase there always
needs the owner, whose message carries the warning. Purchases never count in the card's monthly
limit (their amount is the assistant's words). Records go on only when no purchase is waiting for
approval either.

Replies say "This payment, order or booking may have gone through…" whenever the host can't tell
that nothing was paid or pressed. This is a partial change of wording: some errors keep their
earlier words or give no reply at all.

```bash
scripts/selfadmin payment-records                 # status: ON/OFF, unclear payments, old open ones
scripts/selfadmin payment-records on              # refused while an old payment is open; it names them
scripts/selfadmin payment-records close PAY-XXXX paid|declined|not-paid   # after checking the shop or bank
scripts/selfadmin payment-records close buy-<id> paid|declined|not-paid   # the same for a purchase (a pressed buy button)
scripts/selfadmin payment-records off             # always works; the rollback. The journal stays, unread
```

## Switching it on

```bash
./install module add selfadmin
scripts/selfadmin enroll              # prints the path of a private file; add it to your authenticator app, delete the file
scripts/selfadmin on                  # refuses to switch on before enrolment
scripts/selfadmin status
```

Details: [modules/selfadmin.md](modules/selfadmin.md).

Settings (`config/instance.env`; none can be changed by the assistant):

| Key | Default | |
|---|---|---|
| `SELFADMIN` | `off` | the switch |
| `SELFADMIN_APPROVAL` | `totp` | `session` only on the new layout |
| `SELFADMIN_NOTIFY` | `telegram` | `outbox`: write messages to `<state>/selfadmin/outbox/` instead of sending (testing) |
| `SELFADMIN_UPDATES` | `off` | `on` allows `update.apply` |
| `SELFADMIN_SELF_UPDATE` | `on` | `off` refuses `openclaw.update` (the gateway updating itself on your word) |
| `SELFADMIN_CODE` | `on` | `off` refuses code proposals |
| `SECRETS_PANEL_URL` | derived from `DOMAIN` | where the panel is reached |
| `SELFADMIN_TEST_IMAGE`, `SELFADMIN_TEST_DEPS` | `mybot/scheduler:latest`; the checkout's `.venv` site-packages, else the service's own copy | what the sandboxed tests run in. The service installs its own copy once, from the hashed locks of the live checkout. When that fails, a proposal is reported as untested and cannot be applied |

## Limits you should know

- **The reason is the assistant's text.** A hijacked assistant writes a plausible one. Decide
  on the request line and, for code, on the diff.
- **Lookalike messages.** On the older layout the assistant's container holds the bot token,
  so a hijacked assistant can send you a message that imitates the host's, with its own link.
  The approval page is only ever at your panel's address, behind your login.
- **Do not type the code anywhere but the approval page, and never give it to the
  assistant.** Someone who gets a fresh code and can reach the panel can approve one waiting
  request with it.
- **The panel shows what the host published.** A compromised panel container could show a
  different request than the one the digest names; it still could not approve without a code
  you typed for it. The code is not bound to the request's content by itself; the digest sent
  with it is.
- **The ops service is trusted code with the installing user's rights** (new layout: with
  what the socket proxy allows, which includes `exec` into the scheduler). Its exposure to the
  assistant is the request parser. It is a few hundred lines written for this project.
- **On the older layout the assistant's container already holds the secrets**
  ([PACKAGING.md §9](PACKAGING.md#9-the-legacy-layout)). Self-administration adds no way to read them, but it does not remove that one.
- **`update.apply` has never run against a real upgrade** and only knows the gateway on the
  older layout (`scripts/updates/openclaw.sh`); it does not run migrations.
- **`openclaw.update`**: its steps were done by hand for 2026.10.9 → 2026.11.4 (2026-11-16) and its
  build and rehearsal ran for real (`--rehearse-only`); the switch, the rollback and waking the
  assistant are covered by `tests/test_selfupdate.py` with a faked host and have not yet run
  against a real release. Older layout only.
- **New layout:** the module's wiring is covered by `tests/test_stack.py`, not by the install
  test. `module.set off` stops jobs, not containers; `code.apply` for `graph-tools/` needs an
  image build the socket proxy may refuse (the change is then reverted).
- Tests: `tests/test_selfadmin.py` (request shapes, the gate, forged approvals, redaction,
  path rules, the page), `tests/test_selfupdate.py` (who may start an update, which version,
  the idle wait, when it rolls back, how the outcome is told).
