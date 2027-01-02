# Suslik architecture

The Suslik apps (Android and Mac) are a private messenger between one person (the owner) and
their AI assistant, an OpenClaw agent. They talk only to this gateway; there is no Telegram
network, account or phone number in the apps (the Android app reuses Telegram X's interface,
nothing more). This page is the gateway's design; how the whole system fits together, setup and
CI included: [the repository's ARCHITECTURE.md](../../docs/ARCHITECTURE.md).

```
 Android app (me.jagajaga.suslik)          public host (example: suslik.example.com)
 ┌───────────────────────────┐  HTTPS   ┌──────────────┐   ┌────────────────────┐   ┌──────────────────────┐
 │ Telegram X UI (kept)      │  + WS    │ system Caddy │──▶│ auth-gateway Caddy │──▶│ suslik-gateway       │
 │ TdApi object model        │────────▶ │ TLS, /secure*│   │ /secure/suslik-app │   │ (suslik/, Node 24)   │
 │ SusEngine = pure-Java     │          └──────────────┘   └────────────────────┘   │ SQLite, uploads      │
 │ "TDLib" (no native TDLib) │                                                      └─────────┬────────────┘
 └───────────────────────────┘                                                                │ WS, protocol v4
                                                                                              ▼ trusted proxy
                                                                     ┌─────────────────────────────────────┐
                                                                     │ OpenClaw gateway (the bot)          │
                                                                     │ sessions, chat.send, live events     │
                                                                     └─────────────────────────────────────┘
```

## Public endpoint

**In the stack** (module `suslik`, `stack/compose.yml`): the service `public-edge` (Caddy, profile `public`)
terminates HTTPS for the server's name (`<prefix>-<ip>.sslip.io` from the setup page, or `SUSLIK_PUBLIC_NAME`) and proxies
to `suslik-gateway` on the `public` network, with `SUSLIK_BASE_PATH` empty and `SUSLIK_TRUSTED_PROXIES=public-edge`.
The diagram above and the rest of this section are the other way to run it, `suslik/deploy/` next to an existing
Caddy and Authelia.

`https://<public host>/secure/suslik-app/` (`SUSLIK_PUBLIC_ORIGIN` + `SUSLIK_BASE_PATH`, set in the untracked
`deploy/.env`, template `deploy/.env.example`) — in the reference deployment the system Caddy forwards `/secure*`
to the auth-gateway docker Caddy; a route there (`deploy/Caddyfile.snippet`,
no Authelia: the app has its own sign-in) strips the prefix and proxies to the
`suslik-gateway` container on the `auth-gateway_internal` network. No root, DNS or system
Caddy change was needed.

### Client address and listeners

- **Client address.** `X-Forwarded-For` is believed only from `SUSLIK_TRUSTED_PROXIES` (comma list of IPs, CIDRs
  or host names, names re-resolved every minute; default `127.0.0.1,::1`). The compose file sets
  `127.0.0.1,caddy` (the auth-gateway Caddy on `auth-gateway_internal`). Any other peer is the client itself, so
  a container on a shared docker network cannot choose the address its sign-in limits count against. The
  auth-gateway Caddy does not trust the system Caddy in front of it, so today every client reaches the gateway as
  the docker bridge address and the per-address limits act as one; for real client addresses add
  `servers { trusted_proxies static <bridge gateway>/32 }` to that Caddy and append the same address here.
- **Sign-in limits** (`SUSLIK_LOGIN_*`): 5 failures per address, 10 per named local account, 50 in all per
  15 min for password + code; each locks only its own scope for 15 min. Passkeys never meet the global ceiling
  and the Authelia path has Authelia's own regulation, so spraying from many addresses cannot lock the owner out.
- **Listeners.** API on `HOST:PORT` (default `0.0.0.0:8000`, the one Caddy proxies); the admin listener on
  `127.0.0.1` only; the bot listener on `SUSLIK_BOT_HOST:SUSLIK_BOT_PORT` (default `127.0.0.1:8002`; the image sets
  `0.0.0.0` so OpenClaw reaches it on the docker network — the port is never published nor proxied and every call
  needs the bot secret). Outside docker, keep the loopback default or bind it to the one interface the bot uses.

## Gateway (`suslik/`)

| Module | Role |
|---|---|
| `src/authelia.js` | Owner sign-in against the running Authelia over the internal docker network: `/api/firstfactor`, `/api/secondfactor/totp`, `/api/state`, `/api/logout`, with the client address forwarded so Authelia's ban rules see the real caller. Only the users in `AUTHELIA_ALLOWED_USERS` are allowed (none by default). |
| `src/auth.js` | Accounts: the owner (id 1) and throwaway test accounts. Local login (test/emergency): password (scrypt) + TOTP (RFC 6238, secret AES-GCM-sealed at rest, codes single-use), passkeys (WebAuthn via `@simplewebauthn/server`, rpId = the server's domain, Android origin from the APK signing certificate), per-device bearer tokens (only SHA-256 stored), per-IP rate limit, and lockouts per address, per account name and a global ceiling that passkeys bypass (see "Client address and listeners"). |
| `src/openclaw.js` | Operator client for the OpenClaw Gateway protocol v4: Ed25519 device identity, v3 signed connect, stored device token, reconnect with backoff, resync on event-sequence gaps. Connects as a trusted proxy (`Remote-User` from the auth-gateway network, already trusted by OpenClaw) — no OpenClaw config change. |
| `src/bridge.js` | Chats ⇄ OpenClaw sessions. A new app chat = `sessions.create`; sending = `chat.send` (idempotent per client id); live `chat` delta events become one growing bot message (`streaming: true`), `session.message` rows are mirrored with stable per-chat numeric ids; typing from `session.typing`/run status. Rename/pin/archive are local (archive mirrored to OpenClaw); delete archives + deletes the session. The owner's existing Telegram thread sessions appear as read-only chats. Outbox: every owner message is stored with a row in `outbox` and handed to OpenClaw in order per chat; while OpenClaw is unreachable it stays `waiting` and goes again on reconnect (`ready`), on backoff (2…60 s) while connected, on the app's retry, and from a 30 s health sweep, which also gives up after 30 minutes (`failed`). Same idempotency key every time; the queue is in SQLite, so it survives a gateway restart. |
| Replies (`bridge.js`) | An owner message may answer an earlier one (`replyTo: {messageId, quote?}`, stored as `messages.reply_to` / `reply_quote`, returned as `Message.replyTo`). The bot gets OpenClaw's own reply context: chat.send `replyToId` = the target's transcript row, which OpenClaw resolves from the session (sender + text as "Reply target of current user message"); without a row, or with a selected quote, a one-line `> [replying to your message of 12:06]: …` goes before the text (never shown; `displayText` strips it, and a resync never overwrites an app message's text). The Telegram copy is a Telegram reply (`reply_parameters`) to the copy of the target from `tg_posts`. |
| `src/widget-data.js` | The data files of a widget: JSON an add-on wrote under `Add-ons/` in the vault, checked, read without following a link and put in the page as inert JSON. `src/widgets.js` `refresh` makes the widget again when one changes (docs/API.md "Widgets"). |
| `src/widgets.js` | Mini-apps in chat: the bot's `suslik_widget` tool stores one HTML document per widget, attached to the run's last reply (`Message.widget`, the HTML is fetched on demand). The app runs it in its sandboxed WebView (app docs/ARCHITECTURE.md). Telegram gets a capability link served under a CSP sandbox. Why not OpenClaw's `show_widget`: it needs a client declaring `inline-widgets` and renders only in OpenClaw's own UIs (docs/API.md "Widgets"). |
| `src/answer-text.js` | The drawn blocks of an answer (```` ```view ````, ```` ```svg ````; docs/API.md "Drawings in an answer") as words, `[title]`: the one function for every place that shows an answer as plain text or hands it to something that cannot draw. `test/answer-text.test.js` lists those places and fails for a new file that reads messages and is not in its lists |
| `src/site-icon.js` | The icon of a website an answer links to (`GET /api/v1/site-icon`), fetched here so that no app asks the site: public https addresses only, checked at each connection, redirect and icon link (`mcp-check.js isPublicAddress`), small limits, told by its bytes, drawn again as a small PNG with `sharp`, kept on disk. Its guards: `test/site-icon-guards.js`, each proven by a mutant |
| `src/activity.js` | Thinking steps: OpenClaw's `session.tool` (tool start/result with sanitized args; the bot's exec calls carry a human `title`) and `agent` events (`thinking` = the model's reasoning summary, `lifecycle`) become a short step list per run with friendly, sanitized labels, sent to the app as `activity` events. Live only: not stored, not mirrored to Telegram, not pushed. |
| `src/files.js` | Resumable uploads of any size (`POST /uploads`, `PATCH` chunks at `Upload-Offset`, resume with `GET`), streamed to disk, written straight into OpenClaw's `media/inbound/suslik/` so the agent can open them. Downloads with HTTP Range. The bot's own media (`media://inbound/…`, `media://outbound/…`) is served under the same `/api/v1/files/:id`. Files the bot attaches to a reply are OpenClaw *managed media* since 2026.10.9 (it takes the `MEDIA:` line out of the text and stores a `{type: "attachment"}` block, `openclawDisplayContent` in the transcript): Suslik registers them from that block, fetches each once over OpenClaw's HTTP route `/api/chat/media/outgoing/<session>/<id>/full` (trusted-proxy headers, like the socket) into `data/bot-media/`, and serves its copy. A file the bot names from its workspace (`MEDIA:/home/node/.openclaw/workspace/…`, or the reply's `openclawDelivery.mediaUrls`; OpenClaw makes no attachment for some types, e.g. `.js`) is copied once into `data/bot-media/` from the read-only workspace mount (`SUSLIK_BOT_FILE_ROOTS`): owner only, real path inside the root (no `..` or symlink escapes), no hidden files, at most `SUSLIK_BOT_FILE_MAX_MB`; later edits in the workspace never change a sent file. A `MEDIA:` directive also counts at the end of a sentence (not in code). When OpenClaw cannot attach a file (`attachment_error`, e.g. `unsupported-format` for `.js`), `chat.history` keeps only its name: the path is read from the row as stored in OpenClaw's agent database (`/oc-agent/openclaw-agent.sqlite`, read-only, `src/transcript-raw.js`). `suslik-admin resync <chatId> [limit]` re-reads a chat page by page (`nextOffset`) and updates only messages Suslik already has. Every named file that cannot be attached is logged once as `files: WARN …` (name only). |
| `src/naming.js` | Chat names: once a chat has a real question and a reply (`isRealMessage` drops exec/cron/system rows), Claude Haiku (OpenAI fallback) picks a 2–5 word title, an emoji and a category from the first ~6 real messages. Not for chats the user named (`title_locked`) or the main session. Budget `SUSLIK_NAMING_PER_DAY`; backfills existing chats, newest first. |
| `src/avatars.js` | Chat pictures: when a chat gets a meaningful title (auto or user), gpt-image-1-mini draws one object in a fixed house style (`HOUSE_STYLE`) on black; the object is keyed out, scaled to a fixed size and put on the category colour (`chat-look.js`), stored as a 512 px WebP file (origin `avatar`). Redrawn only when the title changes. The main session shows the owner's fixed Suslik picture (`assets/suslik-main.jpg`, JPEG). Budget `SUSLIK_AVATARS_PER_DAY`. |
| `src/telegram-mirror.js` | Telegram copy of the owner's chats: each app chat gets a forum topic in his DM with the bot (Bot API, created on the first message, renamed with the chat; mapping in `tg_topics`). A new chat's OpenClaw session IS the topic's Telegram session (`agent:<agent>:main:thread:<chat>:<topic>`), so writing in the topic continues it and shows up in the app; an existing chat is forked (`sessions.create {fork}`) into that session on its next message, with one "mirroring started" line instead of a backfill; meeting chats keep their hook-keyed session and are copied one way. The gateway copies the owner's app messages ("📱 …", files as files) and the final replies of runs the app started (Markdown → Telegram HTML, split at 4096, `telegram-format.js`), each message once (`tg_posts`). Turns started in Telegram are delivered by OpenClaw itself and never copied; bots never receive their own messages, so copies are not input. Switch: `SUSLIK_TELEGRAM_MIRROR` and the owner's setting (`/api/v1/settings`). |
| `src/mentions.js` | @-mentions (contract: `docs/MENTIONS.md`): the composer's picker (`GET /api/v1/mentions`: the universal search over mentionable types, ranked by mention frecency in `mention_uses` and the chat's own context; just `@` suggests), the send's tokens checked against the text (`messages.mentions`, UTF-16 ranges) and against the account (people, meetings, notes, folders, inbox only for the owner), and the context block the bot gets after his text (dossier, meeting summary + the moment, file path + text, note, chat turns, folder, inbox; 8 000 chars, looked up once into `messages.mention_context`, stripped by `displayText`). The Telegram copy shows mentions bold. |
| `src/inbox.js` | The bot's notifications (`POST /internal/notify` on the bot listener → `inbox` table, push, `inbox` event; per account, rate limited, dedupe keys). A notification without a target opens a chat seeded with it (`bridge.inboxChat`, on the first tap or at once with `chat.open`, then with its own OpenClaw session via `bridge.openInboxChat`); its optional card (stored as checked, `inbox.card`) goes onto that first message (`Cards.attachToMessage`), and the first message the bot gets from the chat carries the notification and the card (`chats.seed_context`, `cardContext`). |
| `src/cards.js` | Interactive cards: the bot's `suslik_card` tool (OpenClaw plugin `openclaw-plugin/suslik-cards`, installed with `deploy/install-openclaw-plugin.sh`) posts a card to the bot listener during a run; it is attached to the run's last reply (`Message.card`), answered once in the app or by the Telegram copy's buttons (callbacks `sk:<card>:<op>` reach the plugin's interactive handler, which forwards them), and the answer goes to the bot as an owner message with a short visible text and a structured prompt (`messages.prompt`). Both copies freeze. A send approval must show the exact text that goes out; a card whose question no longer stands is closed (done, or replaced by a newer card with the same title, or by the bot's `suslik_card_close`), frozen like an answered one. |
| `src/drawings.js` | Which turns of the bot may draw in the answer (`POST /internal/drawings` on the bot listener): a chat only the apps show, and in a session shared with a Telegram topic only a run an app started. The suslik-cards plugin then adds `openclaw/skills/rich-answers` to that turn's instructions. Switch: `SUSLIK_DRAWINGS`, off by default. |
| `src/known.js` | What the owner's memory knows about the names in what the bot reads, and his life these days (`POST /internal/memory/known`, `/internal/memory/now` on the bot listener → graph-tools `/memory/known`, `/memory/now`; docs/MEMORY.md "Known by name"). Only for the owner's own chats; the suslik-cards plugin adds the lines. |
| `src/meetings-proxy.js` | `/api/v1/meetings/*` → the meetings service with its upload token (never sent to the app), owner only. Streams bodies both ways (audio with Range, tus uploads); tus `Location` is rewritten to an absolute URL through the proxy, which the shared uploader uses as is. Async voice changes (naming a voice or a meeting speaker, not, merge) are noted by `src/voice-tasks.js`: the meeting, speaker and picked person go on the meetings service's task answers as `asked` (docs/API.md, Naming a voice). |
| `src/server.js` | HTTP + WebSocket API (`docs/API.md`): chats, messages, uploads/files, search, devices and passkeys management, self-update (`/app/version.json`, `/app/suslik.apk`, the Mac appcast; filled from the apps' GitHub releases by `src/app-releases.js`), loopback-only admin API for `suslik-admin`. |

### How attachments reach the agent

Files up to 15 MB (images up to 6 MB) also go inline in `chat.send` as base64 attachments:
OpenClaw shows images to the model and saves other files as media it can read
(`[media attached: …]`). Bigger files are not re-sent: the prompt names the file's path in
OpenClaw's own media directory (`/home/node/.openclaw/media/inbound/suslik/…`), where the
upload already is. All files of a message travel in one frame, whose limit OpenClaw advertises
(`policy.maxPayload`, 25 MiB by default, and base64 adds a third): when they do not fit together, images go inline first
and the rest are named by path, so one message is always one turn. Verified end to end: a PNG + PDF (bot named the colour and the PDF's
secret word) and a 17 MB text file read by path.

### New chats, streaming

A new chat is a local draft until its first message: only then is the OpenClaw session
created, and chats without messages are never listed. Connecting and timers do not
remove a chat just because it is empty: a device may still hold unsent work for it. OpenClaw hands a reply's text over in bursts — in this deployment usually
the whole answer at once at the end of generation — so the gateway reveals it to apps a few
words at a time (`SUSLIK_PACE_MS`, default 40 ms; ~20–45 updates for a long answer), while the
stored text is complete immediately and the last update carries the final state.

A run that writes, calls a tool and writes again is committed as one transcript row per reply, and
each row is its own bubble. OpenClaw's final `chat` event (and a stream snapshot after the tool call)
joins all of the run's replies with a blank line; the gateway takes off the start whatever the run's
rows already show (`src/run-text.js`: whitespace aside, `***` where the transcript hides a secret) and
shows only the rest, so the joined text is never a bubble of its own and the run's card lands on its
last reply. A row OpenClaw cut for display (`…(truncated)…`, 8 000 characters) gets the whole text
from the final, and a later resync never shortens it again. One seen first as a cut row (after a restart) is read whole from
OpenClaw's stored transcript (`bridge.js wholeText`), so a drawing is never left in half. Copies stored before this fix are merged
by `suslik-admin merge-duplicates [--apply]` (`src/reply-dupes.js`: card, mini-app, star, files,
Telegram copy and quoting replies move to the kept row; the copy is hidden, `messages.deleted`).

### What the app never sees

Transcript rows are cleaned before they are stored or streamed: OpenClaw's `<file …>` blocks,
`[media attached: …]` / `[Attachment could not be read]` markers, `MEDIA:` directives and the
agent's own "context saved" rows are removed; `media://…`, OpenClaw media paths and managed reply
attachments become real downloadable files with their sizes (a file reaching a stored reply later is
added to it; the Telegram topic gets each file once, `tg_file_posts`) (duplicates collapsed, files that are gone marked so the
app shows "file no longer available"). Older stored history is normalized once at start-up.
The bot's main session is shown as "Main"; untitled Telegram threads are titled by content.
System events OpenClaw records as user turns ("Exec completed …", "System: …") are dropped and
never become titles or previews.

### Accounts and isolation

Sign-in finds the account by its password, so the app has no user-name field. Test accounts
(`suslik-admin test-user create|delete`) see only their own chats and events; deleting one
removes its devices, uploads, chats and their OpenClaw sessions including transcripts.

### Data

`$SUSLIK_HOME/data` on the host (SQLite, OpenClaw device identity, published APK) and
`$SUSLIK_HOME/keys` (TOTP sealing key, CI publish token; generated on first
start, mode 600). Nothing secret lives in the compose file or the repo.

## Apps

The Mac app (`jagajaga/suslik-mac`) is native SwiftUI over the same API (`docs/API.md`); its client is
`SuslikKit`'s `GatewayClient`, with a demo backend for `--demo`. The Android app is below.

### Android (the suslik-android repository)

The Telegram X code base is kept; `org.drinkless.tdlib.Client` is reimplemented in Java
(`tdlib/…/Client.java` delegates to `sus/…/SusProvider`), so the UI keeps speaking TdApi:

- `SusEngine` answers the TdApi requests the kept screens use (auth state, chats, history,
  send, read marks, files) and emits the updates TDLib would (`updateNewMessage`,
  `updateMessageContent` while a reply streams, `updateChatAction` for typing,
  `updateFile` for upload/download progress). Telegram-only features answer "unsupported"
  quietly.
- `GatewayBackend` = REST + one WebSocket; `FakeBackend` = offline demo (server "demo").
- Sign-in: `SusLoginController` replaces the phone login: a pairing link (`https://<server>/pair?code=…`
  or `suslik://pair?…`, from the setup page's QR code or `./install module login suslik`), passkeys, or
  server, password and authenticator code. There is no field to type a pairing code.
- New chat: the compose button creates a session and opens it.
- Media: photos, videos, voice notes (recorded by Telegram X's recorder), audio and any
  document are uploaded resumably and shown with Telegram X's own media viewer; incoming
  files download on demand with progress.
- Self-update: `SusUpdater` checks `/app/version.json` every 6 h, downloads, verifies the
  SHA-256 and opens the system installer. CI publishes each tested build as a GitHub release; the server takes it
  from there (`src/app-releases.js`).
- Native code: TDLib, OpenSSL, WebRTC/tgcalls are gone; FFmpeg/libvpx (cached prebuilt on
  CI), opus/ogg, webp, rlottie, libyuv stay for media. Built only by CI, on the project's self-hosted
  Linux build server.

## CI

All on self-hosted runners; no GitHub-hosted ones while the repositories are private.

- The gateway and the meetings server: the `suslik` workflow of this repository
  (`.github/workflows/suslik.yml`: feature registry, node tests with a fake OpenClaw, image build; the
  meetings server's Python tests), called by `test.yml`, whose **CI verdict** is the one required check.
- suslik-android: engine unit tests, guards, a signed APK, a launch smoke test on an x86_64 emulator,
  then publish for in-app update; on the same Linux build server.
- suslik-mac: tests, bundle and publish (Sparkle) on the project's Mac builder.
