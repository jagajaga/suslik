# suslik-gateway API

Base URL: `https://suslik.example.com/secure/suslik-app` (the proxy strips the prefix). JSON everywhere.
Signed-in calls send `Authorization: Bearer <device token>`. Errors: `{ "error": "<message>" }`
with a meaningful status (401 not signed in, 404 no such chat, 423 locked, 429 rate limited,
502/503 bot unreachable).

JSON answers of 1 KB and more are compressed per the request's `Accept-Encoding` (`src/compress.js`): `br` when the
client names it (wins a tie), else `gzip` (or `*`); `q=0` refuses a coding; no header → identity. Such answers carry
`Content-Encoding` and `Vary: Accept-Encoding`. OkHttp (Android) asks for gzip and decodes it itself; URLSession (Mac)
asks for `gzip, deflate, br` and decodes all three. Files, APK/zip downloads, audio, HTML/XML, HEAD, ranged answers
and the WebSocket are never compressed.

### Caching and conditional GET

Every `GET /api/v1/*` answer that is a whole JSON `200` carries `ETag: W/"<22 base64url characters>"` (the first 128
bits of the SHA-256 of the JSON, before any compression, so one validator serves `br`, `gzip` and identity) and
`Cache-Control: private, no-cache`: an app may keep the body, but asks again before trusting it (`src/conditional.js`).
A request whose `If-None-Match` names that ETag (weak comparison: with or without `W/`; a list; `*`) gets `304` with no
body, the same `ETag` and `Cache-Control`. Apps store the ETag next to the cached body, send it on the next read and
treat `304` as "still fresh" (keep the body, bump its saved-at). A server without this simply sends full bodies.

- Secret-bearing reads get `Cache-Control: no-store` and no ETag: `/api/v1/secrets*`, `/api/v1/secure*`,
  `/api/v1/connect/:id/login`, `/api/v1/connect/google/setup` (it carries the running sign-in's consent link),
  `/api/v1/meetings/v1/speedtest*` (the speed test link carries its key).
- Meetings (`/api/v1/meetings/*`): the gateway validates the meetings service's JSON reads itself (that service has
  no validators for JSON); `If-None-Match` is still passed on, and a validator or `304` of the meetings service's own
  (its media files) goes through unchanged.
- Never touched: writes, error answers, streams (file, audio and update downloads), ranged answers, HEAD, HTML/XML
  and the WebSockets. The APK and Mac zips keep their strong `ETag: "<sha256>"` for `If-Range`.

### Retrying writes: Idempotency-Key

Any signed-in `POST`, `PUT`, `PATCH` or `DELETE /api/v1/*` (the meetings proxy too) may carry
`Idempotency-Key: <uuid v4>` (any 1–255 visible ASCII characters; otherwise `400 { error: "bad_idempotency_key" }`).
The gateway keeps (account, key) → (method, path, status, the answer's headers and body) for 24 hours in its database
(`idempotency_keys`, swept hourly; `src/idempotency.js`; answers with pairing codes or sign-in links are different, see
below):

- A retry with the same key, method and path (the query does not count) runs nothing and gets the first answer again,
  with `Idempotent-Replayed: true` (compressed per the retry's own `Accept-Encoding`).
- The same key with another method or path: `422 { error: "idempotency_key_reused" }`.
- A retry while the first request is still being answered: `409 { error: "idempotency_in_progress" }` with
  `Retry-After: 1`.
- Answers `5xx` and `429` are not kept (nothing is known to have happened, or it was refused for now): the key is free
  and the retry runs. Other refusals (`4xx`) are kept and replayed like any answer. A key whose request never finished
  is free again after 10 minutes, or when the gateway restarts.
- **Pairing codes:** a successful `POST /api/v1/pair/codes` answer is never kept in the database. A retry from the same
  signed-in device gets it again for the same 24 hours, or until the gateway restarts if that is sooner. From another
  device, after signing in again, or after a restart, a retry runs nothing and gets `409 { error, code: "answer_not_kept" }` with `Idempotent-Replayed: true`.
  Such answers an older version kept get the same 409, from the first start of this version. They stay in the database
  until they expire and are removed as before. To get a
  new code, send a new request with a new key. Never make one automatically.
- **Sign-in links:** when the answer of a `/api/v1/connect/*` write (not `/connect/custom`) has a sign-in's `url`,
  `link` or `qr`, the gateway keeps that answer only in memory, for the same time. This includes the public WhatsApp
  and bot pages. Retries get it as usual until the gateway restarts. After that, a retry with the same key, method and
  path runs nothing and gets `409 { error, code: "answer_not_kept" }` with `Idempotent-Replayed: true`. Old answers on
  these routes that have such a link, or can't be read, get the same 409, from the first start of this version. They
  stay in the database until they expire and are removed as before. Show `error`. Read the sign-in again where there is
  a route for that (a newer one may be shown), or let the owner start a new one, with a new key. A `more/:id/oauth` or
  extension `oauth2` link can't be read again. Never start a sign-in automatically.

Apps put a fresh key on every queued action and send the same key on every retry of that action. Keys are per account:
the same value from another account is its own key. Sign-in and pairing (no account) ignore the header.
Messages keep their own `clientId` (`POST /api/v1/chats/:id/messages`), which also makes a resend safe; a key there
works as well.

## Public

| | |
|---|---|
| `GET /healthz` | `{ ok, openclaw: "ready" \| "<problem>", enrolled }` |
| `GET /` | download page |
| `GET /app/version.json` | `{ versionCode, versionName, sha256, size, publishedAt, url, release }` (404 before the first release). Taken by the server from the app's newest GitHub release (`src/app-releases.js`); nothing is ever uploaded to a server |
| `GET /app/suslik.apk` | the signed APK |
| `GET /app/mac/appcast.xml`, `GET /app/mac/<zip>` | the Mac app's Sparkle feed and zips, from its GitHub releases (EdDSA signature checked against the pinned key) |
| `GET /.well-known/assetlinks.json` | Digital Asset Links: link handling for `me.jagajaga.suslik` with the release certificate (`SUSLIK_ANDROID_CERT_SHA256` overrides it) and passkeys (`SUSLIK_APP_CERT_SHA256`) |
| `GET /pair?code=` | public landing page for the setup QR code: static HTML, no script, CSP `default-src 'none'` plus one hashed style, `no-referrer`, `no-store`. Never checks or spends the code; its query is never logged. Offers Android's `intent://` link, `suslik://pair` for the iPhone and Mac apps, and each app's download (the iPhone's TestFlight link, or an ask-for-an-invite line while it has no public link) |
| `POST /api/v1/auth/login` | `{ username, password, totp, deviceName }` → `{ token, owner: {name}, bot: {name} }` |
| `POST /api/v1/pair` | `{ code, device_name, platform: "android"\|"mac"\|"ios", device_id }` → `{ token, server_url, owner: {name}, bot: {name} }`; `401 { code: "pair_invalid" }`, `429 { code: "pair_rate_limited" }` with `Retry-After` (seconds) |
| `POST /api/v1/auth/passkey/options` | → `{ requestId, options }` (WebAuthn request options) |
| `POST /api/v1/auth/passkey/verify` | `{ requestId, response, deviceName }` → same as login |

The owner signs in with his Authelia account: the gateway checks username, password and the
TOTP code against the running Authelia (first factor, TOTP second factor, session state, then
logs that session out). Only allow-listed Authelia users (`AUTHELIA_ALLOWED_USERS`, nobody
unless set) get in; Authelia's regulation (3 failures → 2 h ban) applies. Other user names
are local accounts (throwaway test accounts, emergency owner login) checked by the gateway:
scrypt password + single-use TOTP. Failures lock only their own scope: 5 from one address lock that
address, 10 naming one local account lock that name, 50 from everywhere within 15 min pause password + code
sign-in (passkeys and Authelia stay open) — each for 15 min, answered with 423 and `retryAfterMs`.
Per-address rate limit for all.

### Pairing an app with a one-time code

`POST /api/v1/pair` (no `Authorization`) trades a code for an ordinary owner device token (device method `pair`).
`code` is 8 symbols of `ABCDEFGHJKMNPQRSTUVWXYZ23456789` (A-Z and 2-9 without I, L, O); case, spaces and `-` are
ignored. `device_id` is a random id the app makes once per install (`[A-Za-z0-9-]{16,64}`). A code is valid 15 minutes,
pairs up to 5 devices and each `device_id` only once. Wrong, expired, used-up and already-used-by-this-device codes and
any malformed body (never `400`) answer `401 { "code": "pair_invalid" }`. After 10 failed attempts from one address
within 10 minutes that address gets `429 { "code": "pair_rate_limited" }` with `Retry-After` (seconds until the oldest
failure is 10 minutes old); other addresses are not affected. Only the code's SHA-256 is stored, and the gateway never
logs the body.

`POST /api/v1/pair/codes` (signed-in owner; `401` not signed in, `403` other accounts) mints a code:
`{ pair_code, pair_expires }` (unix seconds). On the server, `suslik-admin pair-code` prints the same JSON on one line
(loopback `POST /internal/pair/codes`). When `SUSLIK_SETUP_PAIRED_FILE` is set, the first successful pairing creates
that file (setup is then consumed).

## Signed in

| | |
|---|---|
| `GET /api/v1/me` | owner, bot, `account` (the Authelia user this device signed in as), device `{id, name, method}`, user `{id, role}`, server `{id}` (this server's id, made once with its database: with `user.id` it names whose queued work an app holds; an address is not an identity), passkeys, OpenClaw state |
| `POST /api/v1/auth/logout` | revokes this device token |
| `GET /api/v1/devices` / `DELETE /api/v1/devices/:id` | signed-in devices of this account (`current` marks this one) / sign one out |
| `GET /api/v1/passkeys` / `DELETE /api/v1/passkeys/:id` | passkeys of this account / remove one |
| `POST /api/v1/passkeys/register/options` / `.../verify` | add a passkey for this account |
| `GET /api/v1/find?q=&types=&limit=&cursor=` | universal search, see [Find](#find-universal-search) |
| `GET /api/v1/site-icon?host=` | the icon of a website an answer links to (`host`: its name, no scheme, port or path), for source pills: `image/png`, at most 64×64, or 404 (no icon, no such site, or a name that is not a public website's). The server fetches it and keeps it; an app never asks the site itself, and shows a globe of its own until it arrives and on 404. See [Drawings in an answer](#drawings-in-an-answer) |
| `GET /api/v1/mentions?q=&type=&chatId=&limit=` | the composer's @-picker, see [Mentions](#mentions) |
| `GET /api/v1/search?q=| `GET /api/v1/chats` |chatId=| `GET /api/v1/chats` |limit=` | `{ messages: [Message] }` containing q (case-insensitive), newest first |
| `GET /api/v1/chats?preview=` | `{ chats: [Chat], connected }`. With `preview=<characters>` (clamped to 40–2000) each `lastMessage.text` longer than that is cut to it (never in half a character) and carries `textTruncated: true`: the list is a fraction of the size; the whole message comes with the chat's messages. A drawing in it is its title in brackets ([Drawings in an answer](#drawings-in-an-answer)), also flagged |
| `POST /api/v1/chats` | `{ title?, folderId? }` → Chat (creates an OpenClaw session). `folderId`: the folder tab it was started from; the chat goes into that folder and its first message is matched against that folder's recent chats ([Tidy up](#tidy-up-similar-chats)) |
| `PATCH /api/v1/chats/:id` | `{ title?, archived?, pinned?, muted?, markedUnread? }` → Chat. A non-empty `title` is the user's own name (never auto-renamed); `""` goes back to the automatic one. `muted`: replies of this chat send no Google push (the app shows no notification either). `markedUnread`: the list's unread dot, also cleared by `POST …/read`; the app clears it when the chat is opened |
| `POST /api/v1/chats/:id/avatar/regenerate` | `{ retitle? }` → Chat; queues a new picture (`retitle: true` also re-runs naming). 409 for the main chat, 429 when today's picture budget is spent |
| `POST /api/v1/chats/:id/avatar/emoji` | `{ emoji? }` → Chat; emoji avatar only (picture removed), optionally a custom emoji. 409 for the main chat |
| `DELETE /api/v1/chats/:id` | app chats: the OpenClaw session is archived and deleted; Telegram chats are only hidden |
| `GET /api/v1/chats/:id/messages?before=&limit=` | `{ messages: [Message], hasMore }`, oldest first |
| `GET /api/v1/chats/:id/messages?after=&limit=` | `{ messages: [Message], hasMore, after }`: catch-up after the live stream was down — messages with ids above `after`, oldest first, in their stored state (a reply that finished meanwhile comes final; deleted ones are left out); `hasMore` means more follow the last one. `after` is echoed (the newest page above has no `after`) |
| `POST /api/v1/chats/:id/messages` | `{ clientId, text, attachments?, replyTo?, prompt?, mentions? }` → Message (idempotent per clientId). `mentions`: the @-tokens in `text` (see [Mentions](#mentions)). `replyTo: { messageId, quote? }` makes it a reply (see Replies below; 400 when that message is not in this chat). `prompt` is what the bot gets instead of `text` (see Comments on selected text below). Stored first, then handed to the bot; when the bot is unreachable the answer is still 200 with `delivery: "waiting"` (see Delivery below). Posting the same clientId again returns the stored message and, if it is waiting or failed, tries it again now (Resend). A text sent here empties the chat's draft on every device (see [Drafts](#drafts-unsent-messages)); `draftAt` (ms, optional): when the composer was emptied, for a send queued offline |
| `POST /api/v1/chats/:id/read` | `{ messageId }` |
| `POST /api/v1/chats/:id/messages/delete` | `{ messageIds }` → `{ deleted }`: removed from Suslik on every device (OpenClaw keeps its transcript); event `messages.deleted` |
| `POST /api/v1/chats/:id/messages/:mid/favourite` | stars the message (`{ at? }` or `?at=`, below) → `{ message, changed }`; the message JSON then has `favourite: true` (absent when not starred); events `message` and `favourite` to every device |
| `DELETE /api/v1/chats/:id/messages/:mid/favourite?at=` | takes the star off → `{ message, changed }`; events `message` and `favourite` |
| `GET /api/v1/pins` | `{ chatIds }`: the pinned chats, top first (archived ones included; each app shows them in its own list) |
| `PUT /api/v1/pins/:chatId` | `{ pinned, at? }` → `{ chatIds, changed }`. A new pin goes on top; pinning a pinned chat keeps its place. Events `chat` (each chat whose pin or place changed) and `pins` |
| `PUT /api/v1/pins` | `{ chatIds, at? }` → `{ chatIds, changed }`: the pinned chats among `chatIds` take the top places in that order, the other pinned chats follow in theirs. Never pins or unpins. Events as above |
| `GET /api/v1/drafts` | `{ drafts: [Draft…] }`: every chat's unsent draft, newest first, with the ones cleared in the last 30 days (`empty: true`); see [Drafts](#drafts-unsent-messages) |
| `GET /api/v1/drafts/:chatId` | Draft (`empty: true`, `updatedAt: 0` when there never was one) |
| `PUT /api/v1/drafts/:chatId` | `{ text, mentions?, replyTo?, comments?, attachments?, at? }` → `{ draft, changed }`. Nothing left (blank text, no reply, comments or files) clears it. Event `draft` |
| `DELETE /api/v1/drafts/:chatId?at=` | clears it → `{ draft, changed }`. Event `draft` |
| `GET /api/v1/favourites?limit=` | `{ favourites: [{ chatId, chatTitle, favouritedAt, message }] }`, newest star first; deleted chats and messages left out |
| `GET /api/v1/files?limit=&before=&kind=&q=&chatId=` | `{ files: [{ fileId, name, mimeType, size, kind, width, height, duration, missing, index, chatId, chatTitle, messageId, date, from }], next }`: every file in the owner's chats both ways (`from`: owner or bot), newest message first; `kind` photo, video, document, audio (with voice notes) or voice; `q` matches the name; `type` (comma-separated) keeps those types; `before` is the previous page's `next`; hidden messages and deleted chats left out. Each file also has `type`: image, pdf, document, audio, video, archive or other (src/file-types.js; images, video and audio by MIME type, attachment kind or extension first, then pdf, archive, document) |
| `POST /api/v1/chats/merge` | `{ chatIds: [id…] (2–10, own chats), clientKey? }` → Chat (with `sourceChatIds`) + `context: { chats, trimmed, chars }`. "Chat about these": a new chat titled from the sources ("A + B + N more"), whose context (each chat's Owner/Bot turns, oldest first, within 120 000 characters shared fairly; a long chat keeps its newest turns; see src/chat-merge.js) goes to OpenClaw ahead of his first message. Its first bot line lists the sources as `suslik://chat/<id>` links and says when chats were shortened. Same `clientKey` again: the same chat |
| `POST /api/v1/chats/:id/continue` | `{ fromMessageId?, clientKey? }` → `{ chat: Chat (with sourceChatIds [id]), sourceChatId, continueId, automations: [{ id, name, movable }], reused? }`. "Continue in new chat" on a message (see [New threads](#new-threads-continue-in-a-new-chat)). Needs the server (the apps say so when offline); the bot need not be reachable. 404 unknown chat or message, 409 nothing to continue. Same `clientKey` (or `Idempotency-Key`) again: the same chat |
| `POST /api/v1/chats/:id/continue/automations` | `{ chatId, jobIds: [id…] }` → `{ moved: [{ id, name }], chat, automations }`: the owner said yes to moving automations bound to chat `:id` to `chatId`, a chat continued from it. 409 when one is not (any more) bound there or cannot move, 503 bot unreachable |
| `POST /api/v1/discussions` | owner only: `{ recordingIds: [id…] (1–20) }` → Chat + `context: { meetings, trimmed, chars }`. A chat about those recordings, named after them ("A + B", "N meetings"); its session `agent:<id>:suslik:meeting:<topic>` gets the recordings' summaries on every turn (meeting-discuss-context hook), and the gateway's context block (titles, dates, participants, summaries, transcripts within `SUSLIK_MEETING_CONTEXT_CHARS`, default 150 000; see src/meeting-context.js) goes to OpenClaw ahead of the first message. Its first bot line lists the meetings as `suslik://meeting/<id>` links and says when transcripts were trimmed |
| `GET /api/v1/chats/:id/export` | `{ filename, markdown }`: the whole chat as one Markdown document |
| `POST /api/v1/devices/diagnostics` / `GET` | the app's own report (version, Play services, FCM token obtained, last push error, notification permission, foreground service…) / every device of this account with its last report and whether a push token is stored |
| `POST /api/v1/tts` | Read aloud (owner only; test accounts with `suslik-admin tts grant <id>`). `{ chatId, messageId, voice? }`, `messageId` = the answer's last bot message: its bot messages back to the owner's last one, as speech (markdown stripped, links and chips by title, code blocks skipped). `audio/mpeg` streamed as ElevenLabs makes it; headers `X-Tts-Cache: hit\|miss`, `X-Tts-Chars`, `X-Tts-Truncated`, `X-Tts-Voice`; `Range` on cache hits. Errors before any audio as `{ error, code }`: 403 `tts_forbidden`, 404, 409 `tts_streaming`, 422 `tts_empty`, 429 `tts_day_limit`/`tts_busy`, 402 `tts_quota`, 502 `tts_key`/`tts_upstream`, 503 `tts_off` |
| `GET /api/v1/tts/voices` / `POST /api/v1/tts/preview` | `{ available, model, format, defaultVoice, voices: [{id, name, gender, description}], limits: {perRequest, perDay}, usedToday }` / `{ voice }` → the voice's fixed Russian + English sample (cached like any other) |
| `GET /api/v1/settings` / `PATCH /api/v1/settings` | `{ telegramMirror: { available, enabled } }` / `{ telegramMirror: true\|false }` (409 when not available: not configured, or not the owner). The owner's switch for the Telegram copy of his chats (on by default) |
| `GET /api/v1/push` | `{ fcm, apns, registered }`: whether this server sends Google push, Apple push, and whether this device has a token |
| `PUT /api/v1/push/fcm` / `DELETE /api/v1/push/fcm` | `{ token }`: this device's FCM token / forget it (also dropped on logout and device sign-out) |
| `PUT /api/v1/push/apns` / `DELETE /api/v1/push/apns` | `{ token }`: this iPhone's APNs device token (hex) / forget it; 501 while Apple push is not configured, 400 for a token that is not hex |
| `GET /api/v1/background` | `{ items: [Background] }`: the account's background work running now, or finished in the last 24 h, oldest first (helpers included; see "Background work") |
| `GET /api/v1/chats/:id/background` | `{ items: [Background] }`: the chat's newest 20 background tasks of any age, with their helpers, oldest first |
| `POST /api/v1/background/:id/cancel` | Stop a running task and its helpers → `{ item: Background }` (still `running` until OpenClaw confirms; the `background` event then says `cancelled`). 404 unknown or another account's, 503 bot unreachable |
| `GET /api/v1/tidy` | Tidy up: `{ groups: [TidyGroup], recent: [TidyCombine], jobs: [TidyJob], activity, computedAt, computing }` (see [Tidy up](#tidy-up-similar-chats)) |
| `POST /api/v1/tidy/groups/:id/combine` | `{ chatIds, folderId?, confirm?: [token], clientKey?, background? }`. With `background: true` → `{ job: TidyJob, view }` at once (see [Combining in the background](#combining-in-the-background)); without it (older apps) the answer waits for the job: `{ combine: TidyCombine, chat: Chat }`. 409 `{ error, title: "Before combining", confirm: [{token, chatId, groupId, text}] }` or `{ error, blocked: [{chatId, groupId, note}] }`; 503 while the bot is unreachable (its automations are checked first) |
| `POST /api/v1/tidy/combine-all` | `{ groups: [{ id, chatIds }], folderId?, confirm?: [token], clientKey? }` → `{ jobs: [TidyJob], skipped: [{ groupId, error }], view }`: Combine all, one job per group. 409 as above, with every group's confirmations in ONE `confirm` list (and `text`, e.g. "2 chats need your OK before 3 groups are combined:"), or `blocked` when a chat of any group is held back; nothing starts then. A group with a job under way is not asked about again and its job comes back in `jobs` |
| `GET /api/v1/tidy/jobs/:id` | `{ job: TidyJob }` (polling, when the live events are down) |
| `POST /api/v1/tidy/jobs/:id/retry` | a failed job again, from the start → `{ job, view }`; 409 as for combine when something needs confirming now |
| `POST /api/v1/tidy/jobs/:id/dismiss` | a failed (or finished) job's row leaves the sheet → the view; 409 while it runs |
| `POST /api/v1/tidy/groups/:id/dismiss` | "Not these" → the view; remembered |
| `POST /api/v1/tidy/combines/:id/undo` | `{ keepNew?: bool }` → the view; the originals come back, the new chat is removed unless `keepNew` |
| `POST /api/v1/tidy/hints/:chatId/continue` / `.../dismiss` | answer a chat's `continueHint`: → `{ chat }` (the earlier chat, to open) / → Chat |
| `GET /api/v1/events` (WebSocket) | live events, below |

### Time zone (Settings ▸ Time zone)

The owner's current time zone, which his morning jobs follow (decided by the host's `scripts/owner_zone.py`: his
choice, else the device that moved to its zone last while its report is at most 3 days old, else his Google
Calendar's, else the last known, else the server's). Every app request may carry `X-Suslik-Time-Zone: <Area/City>`,
the device's zone; the owner's devices' reports are kept, test accounts' are not.

| | |
|---|---|
| `GET /api/v1/settings/time-zone` | `Zone` |
| `PUT /api/v1/settings/time-zone` | `{ override: "<Area/City>" \| null }` → `Zone`: his choice, at once (`null`: back to automatic). 400 for an unknown zone, UTC or an offset; 403 for a test account |

```
Zone = { zone, source: "manual"|"device"|"calendar"|"last"|"server", device: { id, name } | null, since,
         override: "<Area/City>" | null, automatic: { zone, source, device }, checkedAt }
```

**The bot's read** (bot listener, Bearer: the notify token): `GET /internal/time-zone` → the same `Zone`. Read only:
the bot has no route to set it. The bot's jobs that fire at his local hour (daily reflection, inbox digest) gate on
`zone` and fall back to his calendar's zone when the listener cannot be reached. 501 on a listener built without it.

### Tidy up: similar chats

In a folder, chats about one matter ("These 4 chats are all about the Golvik trip") are offered for combining into one
chat (src/tidy.js). The server precomputes the groups in the background (a local embedding of each chat's title and own
short summary, clustered per folder; each new candidate set is judged once by the naming model); the app shows them
from its cache and never waits. Nothing is combined unless the owner taps Combine; "Not these" is remembered.

`TidyGroup`: `{ id, folderIds (the folders holding two or more of its chats: show it there), chatIds, headline ("These 3
chats are all about the Golvik trip"), about, title (the new chat's name), reason (one line), score, chats: [{ id, title,
updatedAt, when ("2 days ago"), state: "ok"|"ask"|"blocked", note, confirm: [token], checked }] }`. `blocked` chats (a
live call, background work running, an automation bound to the chat that cannot move) are unchecked and cannot be
checked; `ask` chats (a pinned chat, an automation that will move to the new chat) can be combined once the owner
confirms: send their `confirm` tokens. A group with fewer than two usable chats is left out until they are free.

Combine makes one new chat named `title`, whose first message is a compact digest per source chat (summary, decided,
open, files, a `suslik://chat/<id>` link to the original; not the transcripts), in `folderId`, else in the first
folder holding all its sources. The digests also go to the bot ahead of his first message there. The originals are archived (never
deleted; pinned ones unpinned); automations bound to them by `session:<key>` move to the new chat first (OpenClaw
disables jobs bound to an archived session). `TidyCombine`: `{ id, chatId, title, sourceIds, text, undo: { question,
text, removeLabel, keepLabel }, createdAt }`, listed in `recent` for 14 days until undone.

### Combining in the background

Combine and Combine all answer at once: the request is checked (held-back chats, what to confirm: 409 before anything
changes), then each group becomes a job (`tidy_jobs`), its new chat is made and listed right away (in its folders, its
first message the plain digest: the owner's own questions, with links), and the rest runs on the server, one job at a
time: the digests (each kept as it comes), the automations (checked again, moved one by one, each noted), the originals
archived, the combine recorded. A gateway restart goes on where it stopped; nothing is done twice. A job that cannot
finish puts everything back (the originals, their pins, the automations; the new chat is removed unless the owner
already wrote in it) and its group shows why, with Retry. While the bot is unreachable and automations must move, the
job waits up to 10 minutes ("Waiting for the bot to come back…").

`TidyJob`: `{ id, groupId, state: "queued"|"running"|"done"|"failed", step: "queued"|"summarising"|"automations"|
"archiving"|"done", text ("Summarising 3 chats…", "Combined into “Cabin trip”", "Couldn’t combine: …. Nothing was lost:
the chats are as they were."), chatId (the new chat; 0 until it exists or after a failure removed it), title, chatIds,
combineId, combine: TidyCombine|null (once done: Undo), error, retryLabel ("Retry" when failed), createdAt, updatedAt }`.

`TidyGroup.job`: the group's newest job (null when none): while it runs and for 10 minutes after it is done the group
stays listed in its place as it was when Combine was pressed (show `job.text`: "Combining…", then "Combined into
‘…’" with Open and Undo); that combine is left out of `recent` meanwhile. A failed job's group is listed as it is now
(ticks, Combine, Not these) with `job.text` and Retry. `view.jobs`: every job shown. `view.activity`: `{ active,
failed, done, text }` ("Combining 2 groups… · 1 done", "Combined 3 groups", "1 group couldn’t be combined") for a small
indicator while the sheet is closed, null when there is nothing to say.

`Chat.combining`: `{ jobId, state: "summarising"|"finishing", text: "summarising…" }` on a chat a job is still making,
else null: the list shows `text` under its name. Every step change sends `tidy` (the whole view) and, for the new chat,
`chat`; the first message's text changes (event `message`) when the digests are in. Apps poll `GET /api/v1/tidy` (or
`/jobs/:id`) while a job runs and the live connection is down.

`Chat.continueHint`: `{ chatId, title, text, continueLabel, dismissLabel }` or null: the first message of a new chat
clearly matches a recent chat (the folder's when it was started from one). Continue sends what he wrote there to that
chat and archives the new one. Event `tidy` carries the whole view whenever it changes.

### New threads: continue in a new chat

A chat, or one part of it, continues in a new chat (src/new-thread.js). Two ways in: the owner asks the bot in any chat
("make it a new thread", "move the Golvik hotel part to a new chat"; the bot understands the request and calls its
`suslik_new_chat` tool, see [Bot listener](#new-threads-bot-listener)), or "Continue in new chat" on a message in the
apps (`POST /api/v1/chats/:id/continue {fromMessageId}`: that message and what follows it).

The new chat joins every folder the source chat is in, is named by the bot or by the digest model, and starts with one
bot message: "Continued from **[source](suslik://chat/<id>)**", what it is about, Decided, Open, Files (not the
transcript; with a part, only that part). The same digest goes to the bot ahead of the owner's first message there.
The source chat stays as it is and gets a line "→ Continued in [name](suslik://chat/<new id>)". Without the naming model
(or over its daily budget, `SUSLIK_NEW_THREAD_PER_DAY`, default 60) the digest is the owner's own first and last
questions and the chat is named after the part or the source.

Automations (OpenClaw cron jobs) bound to the source chat's session are listed in `automations`, never moved by
themselves: `movable` ones (`sessionTarget: "session:<key>"`) move to the new chat only when the owner says yes
(`POST …/continue/automations`); the others report to the source chat in a way OpenClaw keeps, and stay.

Pins and favourites are the server's, the same on every device. `at` is when the change was made
on the device (ms since 1970; now when absent, never later than the server's clock): per chat and per message the
newest change wins, so an app that queued a change while offline sends it with its time and it never undoes a later
change from another device (`changed: false` then, with the state as it is). `PATCH /api/v1/chats/:id {pinned}` (older
apps) pins the same way, as of now.

`Chat`: `{ id, sessionKey, title, origin: "app"|"telegram", archived, pinned, pinOrder (1 = top of the pinned chats, 0 = not pinned), muted, markedUnread, readOnly, updatedAt, lastReadId, unreadCount, meetingIds, lastMessage, avatar, backgroundRunning }`

`backgroundRunning`: how many background tasks (top-level, see "Background work") the bot is running for the chat
now; the list shows "working in background…" while it is above 0. A `chat` event is sent whenever it changes.

`title` is the user's own name if he set one, else a short topic name chosen by an LLM from the
first messages, else the first line of the first message.

`avatar`: `{ emoji, category, color: "#RRGGBB", fileId: string|null, version }`. Show the picture
(`GET /api/v1/files/:fileId`, 512×512 WebP on `color`, or the JPEG photo for the main chat; crop it to a circle) when
`fileId` is set, else `emoji` on a `color` circle. `version` changes on every avatar change (use
it in the image cache key). `category` is one of mail, fundraising, meetings, legal, travel,
code, finance, health, home, learning, writing, research, shopping, personal, other. A `chat`
event is sent when a name or picture arrives.

`Message`: `{ id, chatId, role: "user"|"assistant", text (markdown), date (unix s), streaming, clientId, attachments: [], delivery?, deliveryError?, card?, widget?, replyTo?, mentions? }`

### Drawings in an answer

`Message.text` is Markdown, always whole, while it streams too. A bot message may hold fenced blocks with the language
`view` (boxes that lay themselves out, text, icons, free drawing) or `svg` (one bare `<svg>`), any number, anywhere between
paragraphs. The apps draw them natively; there is no field of its own for them and no web page in them:

    ```view
    <title>How tea brews</title>
    <col gap="12"> … </col>
    ```

A block is text a model wrote: an app draws the tags it knows, ignores the rest and never shows the code. While a message
streams, its last block may not be closed yet. The gateway neither checks nor changes a block, and no limit of its own cuts
one: a long answer OpenClaw cut for display (8 000 characters) is read whole from its transcript.

Where nothing can be drawn a block is its `<title>` in brackets, `[How tea brews]`, or nothing without one
(`src/answer-text.js`): the Telegram copy, `?preview=` of the chat list and the Inbox, read aloud, search, chat names, the
quote the bot gets of a message he answers, digests, mentions of a chat, a person's page, the organiser and background
tasks. A push carries no text at all. The Markdown export keeps the block.

The bot draws only while `SUSLIK_DRAWINGS=1` (off by default: an app that cannot draw shows the code). Before each turn the
suslik-cards plugin asks `POST /internal/drawings` `{sessionKey, runId}` (bot listener, bot token) → `{ok}`. With `ok: true`
it adds `openclaw/skills/rich-answers/SKILL.md` to that turn's instructions. `ok` is false for a group, a session that is no
chat here (a scheduled job, a live call), and a turn he wrote in Telegram, also in a chat both show: OpenClaw answers that one
there itself (`src/drawings.js`).

An `https` link after the end of a sentence is its source; the apps show it as a pill with the site's icon
(`GET /api/v1/site-icon`, above). The gateway (`src/site-icon.js`) takes the icon the site's page names, else
`/favicon.ico`. The host is text a model wrote, so the fetch is https on its own port only, to a name whose every address
is public, checked by the connection itself and again for each redirect and icon link; no cookies; at most 512 KB of a page,
256 KB of an icon and 8 seconds in all. PNG, JPEG, GIF, WebP and ICO are told by their bytes and drawn again as a PNG, so
nothing of the site's file goes to an app but pixels; SVG icons are not read. An icon is kept for 30 days and a miss for 6
hours, in `site-icons/` of the data directory (32 MB at most, the oldest go first).

### Replies

An owner message can answer an earlier message of the same chat (the bot's, his own, one with a card or files),
Telegram-style: `replyTo: { messageId, quote? }`, where `quote` is the part of that message he selected (trimmed,
at most 1024 characters). It is stored with the message and comes back on it (`Message.replyTo`, also in history and
catch-up pages), so the app draws the quote header after a reload; a target deleted later is still named.

The bot is told what he answers. When the target has a transcript row, chat.send carries it as `replyToId`:
OpenClaw reads that row from the session and gives the agent its sender and text as the "Reply target of current
user message" (the WebChat / Discord reply context). When it has none yet, or a part was quoted, one line goes
before his text, e.g. `> [replying to your message of 12:06 UTC]: <first ~500 characters, on one line>` or
`> [replying to my own message of 12:06 UTC, quoting this part]: "<quote>"` (times in `SUSLIK_TIME_ZONE`, UTC by
default). That line is never shown. In the chat's Telegram topic the "📱" copy is a Telegram reply to the copy of the
target when the mirror posted one.

### Mentions

The owner can @-mention people, meetings (at a moment), chats, files, notes, folders and inbox items in a message.
Research, decisions and the full contract: [MENTIONS.md](MENTIONS.md). In short:

- Picker: `GET /api/v1/mentions?q=&type=&chatId=&limit=` → `{ query: { text, type }, types, items: [MentionItem] }`.
  `q` is the text after `@` (a leading type id or an unambiguous prefix of its group title, `meeting:`, `m:`…, sets the type), `type` the chip
  (`person|meeting|chat|file|note|folder|inbox`), `chatId` the chat being written in (its mentions, meetings and
  their people rank first), `limit` 1–20 (8). Empty `q`: suggestions. `MentionItem` is a [Find](#find-universal-search)
  item plus `label` (what to insert after `@`), `t` (a meeting found through its transcript: insert at that moment)
  and `context` (`chat` | `recent`). A test account can mention its own chats and files only.
- Send: `mentions: [{ ref, label, offset, length, t? }]`, `offset`/`length` in UTF-16 code units over `text`, the range
  being `"@" + label`. Ranges that moved are re-anchored to the nearest `@label`, unplaceable or overlapping ones and
  refs the account may not mention are dropped (the text stays); 400 for a malformed list or ref.
- `Message.mentions`: `[{ type, ref, label, offset, length, deepLink, t? }]` on messages that have any. Draw each range
  as a link to `deepLink`.
- The bot gets, after his text, one block (`[Suslik mentions: …]` … `[End of mentions]`, at most
  `SUSLIK_MENTION_CONTEXT_CHARS`, default 8 000) resolving each mention: ids, link and content (dossier summary and
  facts, meeting summary, key points, decisions, action items and the transcript around `t`, a file's path and the
  start of its text, a note's text, a chat's latest turns, a folder's chats, an inbox item). Looked up once, when the
  message is first handed over; the same on every retry; never shown. In the Telegram copy a mention is bold.

### Comments on selected text

The owner comments on fragments of messages and sends them together as one message. The app shows them as a short
numbered list (`text`, markdown: `1. *«fragment»* → comment`, markup in a fragment backslash-escaped), and sends the bot a
structured request as `prompt`: for each comment the message's time and author, the exact fragment and the comment,
plus his overall note, and asks for an answer to each. `text` is what every device and the "📱" Telegram copy show;
`prompt` is never returned or shown. Pending comments are part of the chat's draft until they are sent, the same on every device (see [Drafts](#drafts-unsent-messages)).

### Drafts (unsent messages)

What the owner has typed but not sent is the server's, the same on every device (src/drafts.js).
`Draft`: `{ chatId, text, mentions, replyTo, comments, attachments, empty, updatedAt, deviceId, device }`:

- `text` and `mentions` exactly as a send's (`[{ ref, label, offset, length, t? }]`, see [Mentions](#mentions); answered
  with `type` and `deepLink` as in a Message): checked against the text, so a range that moved is re-anchored to its
  `@label` and one that is gone is dropped; refs the account may not mention are dropped.
- `replyTo`: `{ messageId, quote? }` or null; a message that is not in this chat is dropped (null).
- `comments`: the pending comments on selected text, `[{ id, messageId, quote, text, start?, end?, messageDate?,
  fromBot?, savedAt? }]` (up to 100; `quote` up to 4000 and `text` up to 10 000 characters); ones on a message not in
  this chat are dropped. They go out with the next send as `prompt` (Comments on selected text, above).
- `attachments`: names (and `size`) of files picked on `device` but not sent: the files stay on that device; other
  devices may show "N files on <device>". Up to 20.
- `updatedAt`: when the change that holds was made on its device (ms); `deviceId`/`device`: the device that made it.

`at` (ms since 1970, the device's clock; now when absent, never later than the server's): per chat the newest change
wins, so a draft queued offline never undoes a newer one from another device (`changed: false` then, with the draft
that holds). Clearing is a change too: a cleared draft is kept as `empty` with its time, so an older draft cannot come
back (forgotten after 30 days). A text message sent through `POST /api/v1/chats/:id/messages` clears the draft as of
`draftAt` (or now): a draft typed later on another device stays; voice notes and files without text leave it; card and
widget answers never touch it. Deleting a chat deletes its draft. Size: text up to 100 000 characters, the whole draft
up to 512 KB (413 beyond).

The apps: save while typing (about 500 ms after the last key) and at once when the composer loses focus or the chat
changes; show another device's draft in a composer only while it is not being edited there (else keep the local one
and save it again as of now, so it wins); queue changes made offline and send them on reconnect with their `at`; on
first run upload the drafts they kept locally where the server has none or an older one.

### Delivery (owner messages)

`delivery` is set on `role: "user"` messages only: `"sent"` (the bot has it), `"waiting"` (stored, but OpenClaw
was down, restarting or busy: show "waiting for the bot"; the gateway delivers it by itself when the bot is back,
oldest first per chat, with the clientId as OpenClaw's idempotency key, so it runs once), or `"failed"` with
`deliveryError: { status, error }` — the same shape and statuses as an HTTP error answer (503 when the bot stayed
unreachable for `SUSLIK_OUTBOX_GIVE_UP_MIN`, default 30 minutes, which also fails the chat's later waiting
messages; 502 when OpenClaw refused it; 409/410 when an attached file is gone). Show it like a failed send:
Resend = POST the same clientId again. A `message` event carries every change; a waiting message never gets a
"⚠️ Not delivered" note, and the reply streams normally once it goes through. The Telegram copy is made only once
the bot has the message. Deleting a waiting message cancels it.

Message ids are per chat, increasing. A streamed bot reply is one Message whose `text` grows
while `streaming` is true.

### Chat organiser (auto-archive)

Suslik keeps the chat list to what still matters to the owner by archiving the rest, reversibly and with a reason
(`src/organiser.js`, `src/archive-rules.js`). Nothing is deleted; a chat comes back by itself when something for him
arrives in it.

`GET /api/v1/organiser` → `{ enabled, approved, level, levels: [{ id, title, detail }], archiving, preview, note, today,
reasons: { chatId: reason }, keepVisible: [chatId], undoRun }`.
- `level`: `gentle` (only what is clearly done; the model judges the rest), `normal` (rules from his own engagement, the
  chat's rhythm and its kind) or `aggressive` (the list keeps only what he used in the last 7 days, what he marked, and
  what waits for him). Settings ▸ Chats ▸ Auto-archive shows `levels` as they come.
- `preview`: `{ count, manual, title ("Archive N chats?"), text, items: [{ chatId, title, reason, kind, code,
  reference, lastOpened }], folders }` or null. `manual` is a "Tidy chats now" preview. `code` is the reason's kind
  (`feed`, `muted`, `oneOff`, `faded`, `quiet`, `unused`, `series`, `model`); `reference` marks a chat he keeps to look
  things up (offered only in a manual Tidy, at Normal).
- `preview.folders`: what approving would do to his folders, or null: `{ before, after, moved, closed, text ("19 folders
  become 8"), detail, rows: [{ id, title, emoji, chats, yours, was, from: [{ title, emoji }] }] }`. `rows` are the
  folders as they would be, in their order: `chats` the number in it, `yours` one he made or named (never merged, renamed
  or deleted), `was` its title now when that changes ("" when not), `from` the folders merged into it. `moved` chats get
  another set of folders, `closed` open folder questions are closed. With no chats to archive `items` is empty, `count`
  0 and `title` "Tidy your folders?".
- `note`: `{ run, at, count, kind, text, detail }`, what Suslik did in the last day, with Undo for the whole run. `kind`:
  `archived` (and the folders tidied with it, when `text` says so), `folders` or `filed` (chats it filed by itself).
- `archiving`: `{ count, done, archived, failed, reason, text }` while an approval is being carried out.
- `undoRun`: the run of his last approval (what Undo after a Tidy puts back).

When the rules change what an existing user's list or folders would look like, that is one preview (chats and folders):
nothing is done, and at Aggressive no daily run archives, before he approves it.

At Aggressive a chat stays when: he opened it or wrote in it in the last 7 days he used Suslik, it was made or (not in a
feed) got a message in them; it is pinned, the main chat, kept, marked unread, has a draft or running work; or something
waits for him there, for at most 14 days: an open Inbox item, an open card he has not answered, a question of the bot's.
Being in a folder, naming a person or being long does not keep it. It comes back on a new message (a feed or a muted
chat only on a question, a card or his own message).

Never archived at Gentle and Normal: pinned, the main chat, a favourite message, an unsent draft, running work, younger than
3 days, Keep visible, marked unread, in a folder he made himself, the newest of a dated series, and every open loop
(the bot's last message waits for his answer, his own promise or last word, an open card or send card, an open Inbox
item, an unread reply to him).

`POST /api/v1/organiser/tidy` → the view with a fresh preview at his level (`preview: null`: nothing to tidy).
Nothing is archived before approve.

`POST /api/v1/organiser/approve { exclude: [chatId], folders?: bool }` → 202 and the view; the chats are archived in the
background (`organiser` events follow). `folders`: send it only when the preview's `folders` was shown: `true` does it
(at once, in the same run as the archiving, so one Undo takes both back), `false` drops it for good. Without it the
folders stay as they are and stay offered. An excluded chat is kept: its reason is never used for it again, and no
unattended run archives it any more.

`POST /api/v1/organiser/undo { run } | { chatId } | { job: true } | { filed }` → the view. `job: true` puts back the
run of his last approval, stopping it if it is still archiving; it never touches another run.

`PUT /api/v1/organiser/level { level }` → the view (400 for an unknown level). A raised level previews first: nothing
is archived at it before he approves that preview.

`GET /api/v1/organiser/dry-run?level=` → `{ level, archive, counts }`: what the level would archive now, as counts by
reason and by what kept the rest; no titles.

`PUT|DELETE /api/v1/organiser/keep/:chatId` → Keep visible on or off.

## Notes and the assistant's workspace documents

Owner only (anyone else 403), read-only. Errors are `{ error, code }` with `code` `bad_path` (400), `file_gone` (404,
"This file is no longer in the assistant's workspace."), `no_workspace` (404, not configured), `too_large` (413).

- `GET /api/v1/notes/note?path=` → a vault note `{ source: "vault", path, title, mtime, markdown, links, backlinks,
  personId, meetingId, date, aliases }` (`suslik://note/<vault path>`). A path the bot got wrong (an absolute agent
  path, `../../../home/node/.openclaw/workspace/x.md`) is resolved as the agent sees it (`SUSLIK_AGENT_VAULT_DIR`,
  `SUSLIK_AGENT_WORKSPACE_DIR`): into the workspace → a workspace document (below), into the vault → that note, else 400.
- `GET /api/v1/notes/workspace?path=<path in the workspace>` (`suslik://workspace/<path>`, each segment
  percent-encoded) → a workspace document: the vault-note fields (empty `backlinks`, null ids) plus `source:
  "workspace"`, `name` (file name), `title` (file name, `.md` dropped), `kind` (`markdown`: the file without
  frontmatter; `text`: the file in one fenced code block; `file`: anything else, `markdown: ""`), `size`, `contentType`.
- `GET /api/v1/notes/workspace/file?path=` → the file's bytes as a download (`Content-Disposition: attachment`,
  sandboxed, `nosniff`), up to `SUSLIK_BOT_FILE_MAX_MB`.
- `GET /api/v1/notes/search?q=&limit=&offset=` → `{ notes: [{ path, title, dir, mtime, personId, meetingId, date,
  snippet }], hasMore }`: notes with every word of `q` (each as a word prefix, diacritics folded), best first (bm25; a
  title hit weighs 5, the body 1). One page of `limit` (1–100, default 30) from `offset` (0–10 000); `hasMore` when more
  follow. `snippet` is about a dozen words around the first word that starts with a query word as written, those words
  marked `«…»`, `…` where cut (the note's start when none matches as written). Only the page gets excerpts, so a common
  word answers in milliseconds.

Only files whose real path (symlinks followed) is inside the workspace (`SUSLIK_WORKSPACE_DIR`, mounted read-only) or the
vault are read; hidden segments (`.env`, `.git`) never are. Text is UTF-8 up to 1 MiB; larger or binary files are `file`.

## Find (universal search)

`GET /api/v1/find?q=&types=&limit=&cursor=` searches everything: people, folders, chats, meetings (by their summary,
title and attendees, and by moments in their transcripts), files, notes, inbox items, messages and the apps' own actions. Owner: everything; a test account:
its own chats, messages and files (and actions). Typo-tolerant (1 typo at 5–8 letters, 2 from 9), other forms
of a word as the index's own words show them ("встреча" finds "встречи": words that differ only in their last two
letters; no ending tables), prefix on the last word (search as you type), wrong keyboard layout ("ghbdtn" finds "привет":
the same keys on another of the install's layouts, `SUSLIK_KEYBOARD_LAYOUTS`, as the OS's XKB data maps them), other scripts through Unicode transliteration ("grisha" finds "Гриша",
"малина" finds "Malina"), substrings (trigrams).

Query syntax (parsed on the server; `query.filters.chips` lists what to show as chips):
`from:greg` / `with:greg` (a person: their meetings, notes and anything naming them), `in:"Harbor Foundation"` (a
folder's chats and messages), `type:meeting|file|note|person|chat|message|inbox|folder|action` (comma-separated; a type is its id or an unambiguous
prefix of its group title, as for mentions: `type:meet`),
`after:2026-10` / `before:2026-11-03` (YYYY, YYYY-MM or YYYY-MM-DD; after = from its start on, before = up to its
start), a bare `2026-10` (that month), `has:file`, `"exact phrase"`, `-word` (exclude).

- `types`: comma-separated group types to search (default all); `limit`: items per group (5 by default, 20 when
  searching one type; max 50); `cursor`: a group's `cursor`, with `types=` that one type, for the next page.

```
{ query: { text, terms: [string], expansions: [{ term, forms: [{ word, why }] }],
           filters: { types, after, before, hasFile, phrases, exclude, people: [{ query, matches: [{ ref, title, personId }] }],
                      folders: [{ query, folderId, title }], chips: [{ kind: person|folder|type|has|after|before|date, value, raw }] } },
  groups: [{ type, title, total, more, cursor, items: [Item] }],   // best group first
  topHit: Item | null,
  tookMs }
Item = { type: person|folder|chat|meeting|file|note|inbox|message|action, kind (= type), ref, title, subtitle, snippet,
         highlights: [[start, end]] (in snippet), titleHighlights: [[start, end]],
         why: [title|prefix|stem|typo|layout|translit|partial|alias], deepLink, at (unix s or null), score,
         + per type: emoji (a chat's, a folder's, a meeting's when its summary chose one), chatId, messageId (message), meetingId and moment? (meeting), personId, fileId/mime/size, path (note) }
Moment = { t (seconds into the recording), snippet, highlights: [[start, end]] (in moment.snippet) }
```

Messages carry their chat's title as `title` and `You`/`Suslik` as `subtitle`. A meeting is found by what it was about:
its `snippet` and `highlights` come from its summary (the meetings service's: description, key points, decisions, action items
with their owners; else the Summary section of its vault note), then `With <attendees>`; a meeting with neither shows
only that line. `subtitle` is its named participants. A match in a transcript is never a result of its own (there is no
`kind: "line"` any more): it rolls up into its meeting, one result, with the best matching moment as `moment` (the
turn the match is in, its text and highlights). `deepLink` stays the meeting itself; to open at the moment, use
`suslik://meeting/<id>?t=<moment.t>`. A meeting whose summary or title matches carries a moment too when its transcript
also matches, and always ranks above meetings found only through their transcript. Deep links: `suslik://chat/<id>[?message=<mid>]`, `suslik://meeting/<id>[?t=<seconds>]`,
`suslik://person/<id>`, `suslik://note/<path>` (each segment percent-encoded), `suslik://workspace/<path>` (a document
in the assistant's workspace, same encoding), `suslik://file/<id>`,
`suslik://inbox/<id>`, `suslik://folder/<id>`, and for actions `suslik://chat/new`, `suslik://folder/new`,
`suslik://inbox`, `suslik://meetings`, `suslik://people`, `suslik://notes`, `suslik://files`, `suslik://settings[/<page>]`
(pages: notifications, appearance, read-aloud, devices, passkeys, secrets, updates, diagnostics). People from the
vault's People notes without a registry id link to their note.

`POST /api/v1/find/opened` `{ ref }` → `{ recorded }`: the item was opened from the results (frecency: things opened
often rank higher). Send the item's `ref`.

Ranking: the word index, titles and trigrams fused by reciprocal rank (k = 60); exact or prefix title ×3; for short
queries people, folders and chats above messages; frecency; messages and transcript moments fade with a 60-day
half-life (people, folders, actions never). Transcript moments are retrieved from a pool of their own (so they never
push meetings' summaries out of the candidates); a meeting gets 0.3 of its best moment's score on top of its own, and
meetings matching only through a moment come after every meeting that matches by summary or title. The index is `find-index.sqlite` in the data directory; chats and messages
update within seconds, files/inbox/folders every 5 min (folders at once), notes every 5 min, meetings and people every
10 min. Files: names, the title of the chat they were sent in (a key: matches without highlights), the text of .txt/.md/.csv/.json and other small text files (first 64 KB), and the text of PDFs (pdftotext in the background, one at a time, the first 300 pages and 200k characters, PDFs up to 60 MB; a new PDF is searchable by content within about 5 minutes, by name at once). File items also carry `messageId` (the newest message it was sent in) and `chatTitle`.

## Graphs

Owner only (another account: 403; not configured: 501). Built by graph-tools (the bot's `graph-tools/graphs_api.py`)
from Memgraph and the people registry, cached here (`src/graphs.js`: network/person/path 10 min, meetings 5 min, pulse
30 min, health 1 min, issues 5 min; a copy up to a day older is served with `stale: true` while a fresh one loads,
an older one is waited for; the section's own views (network, meetings, pulse, health, issues) are kept in
`<data>/graphs-cache.json`, so they survive a restart of the gateway; a change to the people registry through
`/api/v1/meetings/v1/people/…` drops them all and builds the kept ones again at once). graph-tools keeps the section's views built (at
start, then while the apps ask for them) and answers at once with its last build while a fresh one is made behind it;
its `builtAt` is the answer's age. Every answer carries `cachedAt` (ISO: when it was built, never later than now) and
`stale` (older than the view's life above: an app shows it and says it is updating). Errors are `{ error, … }`: 400 bad parameter, 404 unknown person, 409 ambiguous
name (`candidates: [{id, name, hint}]`), 502 graph query failed, 503 graph unreachable.

| Endpoint | Parameters | Answer |
|---|---|---|
| `GET /api/v1/graphs` | | `{ enabled, maxNodes: 80, maxNetworkNodes: 250, circleRename: bool, views: [...], issueKinds: [...] }` |
| `GET /api/v1/graphs/network` | `limit` 10–250 (60) | His circles (`layout: "contexts"`): each circle is a world (a workplace and the chats/meeting series named after it, the chats sharing its people; one-off and unnamed chats folded in or left out, `dropped`), `groups [{id, key, label, placeLabel, nameSource owner\|generated\|place, generatedName?, title, kind group\|meetings\|org, size, shown, members [p_…], leads [p_…], merged? [{title, kind, reason, members}], meetings? [{id, title, date, link?}], last?, evidence, places, top, link?}]`; people ranked for semantic zoom (`rank` 0..1, reveal in descending order; `meta {circle, circles, importance, last, ties, lead?}`); `edges` = strong ties only (shared small group, meeting both attended), pruned per person, `bridge?: true` between circles, `rank`; `bridges`. Circle `label` is his own name for it, else a generated one (cheap model, `src/circle-names.js`, cached; made again when its people change materially), else the place's heading |
| `PUT /api/v1/graphs/circles/:key/name` | body `{ name: string (≤40) \| null }` | His own name for a circle (`key` = group.key); `null`/`""` gives it back to the generated name. Sticks through membership changes and a new anchor place. `{ key, label, nameSource, generatedName, placeLabel }`; 404 for a circle never served |
| `GET /api/v1/graphs/person/:id` | `limit` 5–80 (40); `:id` = `p_…` or a name | One person in the middle (`focus`, `pin [0,0]`), the people they share a small group or a meeting with (strong ties only), strongest first, and the ties among those; `subject`. Nobody but him: the `path` answer with `note` |
| `GET /api/v1/graphs/path` | `to` (required), `from` (default: him), `limit` 5–80 (30) | `from` pinned left, `to` right; the chats/groups/meetings they share (`kind: place`), mutual contacts on strong ties (`flags: ["mutual"]`), else the shortest chain of strong ties (`flags: ["chain"]`); `summary {direct (strong only), places, mutual, mutualTotal, chain, directEvidence, alsoMentioned [{id, name, link, evidence}], alsoMentionedTotal}` |
| `GET /api/v1/graphs/meetings` | `days` 7–730 (60), `limit` 10–80 (60) | The latest meetings (at most 24) and the people/topics named in two or more of them; meeting `link` = `suslik://meeting/<recording id>` when known. Plus `threads` (storylines: `{id, title, topics, people [{id, name, link, count}], meetings [Meeting]}`, newest activity first) and `loose` (meetings in none); Meeting `{id, title, date, time?, link?, recordingId?, people [p_…], topics}` |
| `GET /api/v1/graphs/pulse` | `months` 3–24 (12), `limit` 1–50 (15) | Lists, not a graph: `fading`, `rising`, `lately`, `top`, each `{id, name, link, months: [active days per month], recentPerMonth, beforePerMonth, lately, last, first, sources {telegram, email, meetings}, why?}`; `months` labels; `asOf` = newest data per source |
| `GET /api/v1/graphs/health` | | `totals`, `sources [{id, label, namespaces, episodes, newest, lastWrite, ageDays, dataAgeDays, expectEveryDays, written24h, written7d, status ok\|stale\|manual\|off}]` (off: its module, e.g. a history import, is not turned on; never a warning), `dates`, `registry`, `network`, `history {ended, pastPlans}` (ended: facts whose end has come, kept as history; pastPlans: facts still current that were dated ahead of when they were said and whose day has passed, counted hourly, sorted into history by the AI later), `warnings [{level, source, text, newestAt?, lastImportAt?, exportAt?}]`; `catalog [{…, newestAt, oldestAt}]` (epochs: the text and `note` never hold a date or a clock time, an app shows these in its own zone) |
| `GET /api/v1/graphs/cards` | | How things stand in his life, worked out from his messages (docs/MEMORY.md "Cards"): `subjects [{id, title, now, ended, not_his (counts), cards: [{id, name, also [other names], status now\|ended\|not_his, text, since, until, sure certain\|likely\|unsure, matters (5 most to 1, 0 not weighed), next (the day it is due, or empty), why, quotes: [{text, who, when, link suslik://note/…}]}]}]`, in the order to show them. `since`, `until` and `when` are words to show as they are. No cards: `subjects` is empty |
| `GET /api/v1/graphs/issues` | `kind` = `all` or a comma list of `stale_source, junk_person, duplicate, unnamed_group, stray_namespace, bad_date`; `limit` 1–200 (50) | `{ counts, items: [{id, kind, severity high\|medium\|low, title, detail, subject, actions, score}], truncated }` (`title` and `detail` hold no date: `subject` carries `newestAt`, `lastImportAt`, `exportAt` or `lastAt` as epochs). An action is `{kind, label, available, method?, path?, body?, input?, why?}`: `open`, `rename`, `merge`, `different`, `not_person` (POST `…/people/<p_…>/not-person` with `{what: bot\|channel\|group\|junk}`, what the record looks like: one tap takes it out of his people, the graphs and this list for good), `fix_date`, `remove` and `fine` (a `bad_date` fact: POST `/api/v1/graphs/facts/<uuid>/date\|remove\|fine`; `fix_date` has `input: date` and the fact's current day as `body.date`) and `ask`. A `bad_date` item's `subject` carries `problem` (`ends_before_start` \| `far_future`), `validAt`, `invalidAt` (YYYY-MM-DD) and `place`; `counts.bad_date` is the exact number of such facts, the list holds the first 200. Only a fact that ends before it starts *and* is dated within the last 60 days is one: a fact dated ahead is a plan, and an older contradiction already has an end, so it is history |
| `POST /api/v1/graphs/facts/:uuid/:action` | `action` = `date` (body `{date: "YYYY-MM-DD"}`, 1900 to two years ahead), `remove` or `fine` | `{ok, uuid, action, date?}`. The owner's answer to a fact with a date that looks wrong: `date` gives it the day it happened (an end before that day is cleared), `remove` takes it out of memory (a copy without its embedding is appended to `removed-facts.jsonl` next to the people registry first; no copy, no removal: 503), `fine` keeps it and never lists it again. Every cached graph view is dropped after. 400 bad id, action or date; 404 the fact is gone |

Graph answers (network, person, path, meetings) share one shape:

```
{ view, title, nodes: [Node], edges: [Edge], groups: [{id, label, color, size?, places?, top?}], metrics?, truncated? {total, shown} }
Node { id, kind: you|person|place|meeting|topic, label (≤24 chars), name (full), group (colour slot 0–7, -1 grey),
       weight 0..1, subtitle?, detail?, link? (suslik://person/<p_…> | suslik://meeting/<id>), focus?, pin? [x, y] in -1..1,
       flags? [bridge|mutual|chain|indirect], place? {ns, kind: chat|email|group|meetings|assistant|other, name|null, person?},
       meta? {circle, ties, betweenness, meetings, date, at (epoch), recordingId} }   // a meeting's label is its title, never a date
Edge { source, target (node ids), weight 0..1 (log-scaled to the strongest), kinds? [fact|mention|group|meeting|…],
       detail? (English), evidence? [Evidence], strength? strong|weak }
Evidence { kind: dm|email|group|attended|org (strong) | meeting|fact|mention (weak), strength: strong|weak, count,
           place? {ns, kind, name, person?}, id? (namespace, recording id, fact uuid), title?, date? (newest, YYYY-MM-DD),
           first?, link? (tg://user?id=… | suslik://meeting/…), members? (group size), writers? (people who wrote there,
           when the size is unknown), items? [{id, title, date?, link?}] (the meetings, the facts; at most 8) }
```

What the strengths mean: **strong** = a direct chat or email thread with him, a group of at most 25 members both are in,
a recorded meeting both took part in (speakers and calendar invitees), or the same work domain (circles only);
**weak** = only named together (in a meeting's text, a fact, a chat or group they are not in). Mutual contacts, chains,
person networks and circles use strong ties only. Nodes may also carry `evidence` (why they are here) and
`meta.circles` (every circle they are in). Older apps can ignore all of these: nothing was renamed or removed.

At most 80 nodes and 240 edges. Ids: `p_…` people, `ns:<namespace>` places, `m:<episode uuid>` meetings, `t:<name>` topics.

Issue `actions` say what the app can do: `{kind: open, link}`; `{kind: rename|merge|different, method: POST, path, body}`
(the existing people routes behind `/api/v1/meetings/v1/people/…`; `rename` takes the new name from the owner, `input:
"name"`); `{kind: ask, prompt}` (start a chat with this text for him to send); `{kind, available: false, why}` (not
possible yet: hiding a non-person, naming a group outside the web People panel).

## Memory import

Owner only (another account: 403). `GET /api/v1/memory-import`: how far the server got reading the owner's history
(Telegram, WhatsApp, mail) into the graph, what is left, the time and cost at his cap, and any pause. The host writes
it (`scripts/memory_import.py`, every 15 min and after each feeder pass) to `SUSLIK_MEMORY_IMPORT_DIR/status.json`;
the gateway serves it field by field (`src/memory-import.js`), turning a pause whose `paused_until` has passed back
into `importing`. No file: `{ state: "waiting", sources: [], … }` (nothing to show) with `problem` saying why:
`"not_set_up"` (this server does not import), `"not_counted_yet"` (the host has not written it yet) or `"unreadable"`;
`problem` is null whenever the counts are real.

```json
{"state": "waiting" | "importing" | "paused" | "stalled" | "done" | "off", "ai": "api-key" | "subscription" | null,
 "cap": {"usd": 5, "period": "day" | "month"} | {"share": 0.2} | null,
 "sources": [{"id": "telegram" | "whatsapp" | "gmail", "total": 12000, "done": 3400}],
 "episodes": {"total": 12000, "done": 3400, "left": 8600},
 "estimate": {"seconds": 5184000 | null, "usd": 172.4 | null},
 "spent": {"usd": 1.24, "period": "day" | "month"} | {"share": 0.07} | null,
 "paused_until": 1795629600 | null, "paused_reason": "cap" | "monthly-limit" | "subscription" | null,
 "stalled_since": 1795100000 | null, "last_episode_at": 1795619970 | null, "next_run": 1795629600 | null,
 "continuous": true | false,
 "live": {"sending": [{"source": "telegram", "passes": 3, "episodes": 41, "day": "2026-11-26"}],
          "last_episode_at": 1795619970 | null, "per_hour": {"last_hour": 52, "last_day": 12.5},
          "updated": 1795619990 | null} | null,
 "updated": 1795620000 | null}
```
An episode is one chat's day (or one mail correspondent's thread). A source is listed once the host has counted it
(every 15 min it recounts any source whose feeder sent since, else daily; the counts are never made on a request):
`done` is what is in the graph already, the whole history the feeder's watermarks hold, not only this import's sends,
and `total` = `done` + what is left to send. `total` 0: nothing of it to read in. `estimate.seconds` is null until known (a
subscription measures its own rate first); `estimate.usd` is only for API keys. `paused_until` is the first import run
after the cap's window resets. `off`: the memory graph is off.

`stalled`: work is left, nothing pauses the import, and no source sent an episode for a day (`stalled_since`: the
last one). The apps say "Stalled since <date>" there, never a time left (`estimate.seconds` is null), and Data health
flags it; the health monitor alerts on it too. `last_episode_at`: the last episode any source sent. `next_run`: the
next import run: a waiting feeder's start the moment the cap allows, else the next fixed time; null while
`continuous`. `continuous`: a feeder with history left goes on round after round (each starts right after the last),
so there is no next run to wait for; the apps say "continuous". `live` (rewritten every minute by `memory_import.py live`; null when that job is not
running): what the feeders send right now, per source the passes running, the episodes this pass started and the day
it is on (counts and dates only, never a chat or a name), when the last episode went in, and episodes per hour over the
last hour and averaged over the last day. The apps poll this every few seconds while the Memory page is open.


### The cap (Memory ▸ Your cap)

`GET /api/v1/memory-import/cap` and `PUT /api/v1/memory-import/cap`, owner only (403 otherwise; 501 on a server where the
gateway cannot write it, `SUSLIK_MEMORY_IMPORT_CAP_FILE` unset). The gateway writes `owner-cap.json` next to the feeders'
subscription-cap state (`{"cap": "35%" | "5/day" | "40/month", "at", "by"}`); `scripts/memory_import.py` reads it before
`MEMORY_IMPORT_CAP` at every pass, and `graphiti-feeder/subscription_cap.py` at its next check (at most 10 s old), so a
pass that is running stops at a lowered cap without a restart.

```json
GET → {"mode": "subscription" | "api-key", "cap": {"share": 0.2} | {"usd": 5, "period": "day" | "month"},
       "source": "owner" | "setup" | "default",
       "choices": {"shares": [0.1, 0.2, 0.35, 0.5], "min": 0.01, "max": 0.99} | {"periods": ["day", "month"], "min": 1, "max": 999999},
       "estimate": {"seconds": 5184000 | null, "usd": 172.4 | null, "cap": <the cap it was counted at> | null},
       "episodesLeft": 8600}
PUT {"share": 0.35}                  (a subscription: whole percent, 1–99)        → the same answer
PUT {"usd": 40, "period": "month"}   (an API key: whole dollars, 1–999999)        → the same answer; 400 {error} otherwise
```

The time left scales with the cap: at a new cap, `seconds × old rate / new rate`, a rate being the share, or the dollars
per day (a month's / 30). Show it as he changes the value; it is applied as soon as he saves.

### Memory sources (Memory ▸ a Data health row)

The setup sheet of each data source. Owner only (403 otherwise); 501 until the host's `sources` job
(`scripts/sources.py`, every minute) has written `status.json` into `SUSLIK_SOURCES_DIR` (default `<data>/sources`).
Reads are ordinary cached reads (ETag, `private, no-cache`; see "Caching and conditional GET") and come at once: the host counts and scans every 10 minutes and after a
change, the graph's numbers are graphs.js's cached health, so the apps never show a counting state.

```json
GET /api/v1/memory/sources → {"sources": [Source], "updated": 1795620000 | null, "generatedAt": "…" | null}
GET /api/v1/memory/sources/:id → Source
Source = {
  "id": "telegram" | "whatsapp" | "gmail" | "meetings" | "calendar" | "contacts" | "location" | "notes" | "garmin" | "slack" | "other",
  "label": "Telegram", "kind": "graph" | "direct" | "other",
  "status": "ok" | "stale" | "manual" | "outside" | "off" | "waiting",
            (off: its feeding is switched off here; waiting: feeding is on and nothing is in memory yet, `behind` says
            why; manual: no import on a schedule, never behind: notes, the assistant's chat, Timeline exports, other)
  "how": "<one sentence: how it gets here>", "episodes": 12000, "oldest": "2019-03-01" | "", "newest": "2026-11-25" | "",
  "memory": null | {"on": true | false | null (fed by hand), "since": "2018-01-01" | null, "sinceOffered": true,
             "priority": "high" | "normal" | "low" | null (not offered), "waitsFor": "telegram" | null,
             "schedule": "daily at 13:00", "lastRun": Run | null, "canFeedNow": true, "canRemove": true},
  "backup": null | {"word": "backup" | "sync", "on": true, "schedule": "daily at 12:00" (deprecated: the host's zone),
             "plan": null | {"every": 1800} | {"daily": [epoch, …]},   (its run times, as state.schedule) "lastRun": Run | null,
             "newest": "2026-11-25" | "", "canRunNow": true,
             "phones": [{"phone": "…0101", "backupDate": "2026-11-21", "needsKey": false}],   (WhatsApp)
             "accounts": ["me@example.org"]},                                                (Gmail)
  "scope": [{"id", "label", "value", "rule"?, "items"?: [string], "counts"?: [{"reason", "threads"}]}],   view only
  "behind": null | {"reason": "memory-off" | "backup-off" | "paused" | "backup-failed" | "phone-backup" | "priority" | "not-fed" | "nothing-new" | "waiting",
                    "text": "<one sentence; a backup that did part of its work adds what it left>",
                    "fix": null | {"action": "memory-on" | "backup-on" | "backup-now" | "feed-now", "label"},
                    "until"?: <unix>},   (paused: the memory import's cap holds the feed until then)
  "connection": null | {"id": "telegram" | "whatsapp" | "google" | "meetings", "title"},   (Settings ▸ Connections)
  "upload": null | {"kind": "timeline", "help": "<where the export is on the phone>"},      (send it with /api/v1/uploads)
  "notes": ["<what is not offered here, and why>"],
  "namespaces": [{"ns", "episodes", "examples", "detail"}],                                 (other only)
  "actions": {"backup-now" | "feed-now" | "remove": null | Request},
  "state": State}
Request = {"id", "state": "queued" | "running" | "done" | "failed", "message", "at", "since"?,
           "result"?: {"count", "unit"} | null, "reason"?: "<plain sentence>", "key"?: "<the Idempotency-Key it was asked with>"}
          queued: asked, its job has not begun (at: when asked); running: the job runs (since: when it began);
          done: the job ended well (at: when it ended; result: what a feed put into memory, count 0 = nothing new;
          null when its job does not say); failed: reason says why. Every feed, backup and sync ends its run with a
          log line `RESULT <count> <unit>` (scripts/action_outcome.py), read from its log or its journal: units
          conversation, thread, meeting, trip, item (connectors) for feeds; chat (with new messages), message, day
          (calendar days that changed), contact (added) for backups and syncs. `message` repeats it in words for apps
          released before `result`/`reason`. Every time is unix seconds: the apps show it in the device's time zone.
Run = {"at": 1795616535, "ok": true, "running": false, "message": ""}
State = {"on": true | false | null,           (null: nothing to switch: read live, or added as it is written)
  "feed": "off" | "waiting" | "running" | "current" | "behind" | "failed" | "upload" | "on_save" | "direct",
  "why": "<one plain sentence>" | null,       (never a date or a clock time: those are the fields below)
  "fix": null | {"action", "label"},
  "count": 12000, "unit": "conversation" | "thread" | "meeting" | "day" | "trip" | "note" | "item",
  "newest": epoch | null, "oldest": epoch | null,
  "lastRun": null | {"at": epoch, "ok": true, "reason": "<plain sentence>" | null},
  "runningSince": epoch | null, "nextRun": epoch | null,
  "schedule": null | {"every": 1800} | {"daily": [epoch, …]},   (daily: its run times over the next 24 hours)
  "checkedAt": epoch | null}                  (when the graph was counted: the count is up to this old)
```

The meetings row is `behind` while the meetings service's transcription is out of credits (its `GET /v1/transcription`,
asked at most once a minute): `why` says so and how many recordings wait; each waiting recording's `reason` says it
too in the meetings list.

**`state` is the one place a source's memory state is read** (src/sources.js `stateOf`). Every screen that shows
whether a source goes into memory, how much of it is there, whether it is current, or when it runs next reads `state`
of that source: the source sheet, the Data health row, the Memory page's rows, a connector's or module's memory block
in Connections (joined by `memory.source`), and every badge. The apps format `newest`, `lastRun.at`, `nextRun` and
`schedule.daily` in the device's time zone and locale; `unit` picks their plural words. `count` is what is in memory
(the graph's own count); the memory import's `done`/`total` is how much history has been read in, a different fact.
`feed`: `off` switched off; `waiting` on, nothing in memory yet (`why` says whether a run has happened); `running` a
run is under way since `runningSince` (never while the run waits for the memory cap: that is `behind`, `why` saying it
is paused, scripts/job_view.py); `failed` the last run failed (`lastRun.reason`); `behind` late (`why`, `fix`);
`upload` waiting for an export he sends; `on_save` added as it is written, never behind; `direct` read live, never
stored. A source with history the memory import has still to read in (its `sources[].done` < `total`) is
never `current`: `running` while a feeder sends it (or the import runs round after round), else `behind`, with `why`
saying how much of its history is in memory and why the rest waits (paused, stalled, a source that comes first, or
the next import run, then `nextRun`).

**Deprecated** (kept, unchanged, for apps released before `state`; removed once one release has shipped without a
reader): `status`, `episodes`, `oldest`, `newest`, `memory.schedule`, `backup.schedule` (text in the host's time zone),
`behind.text` as the row's status, and the copies of the same facts in `/api/v1/connect` (`more.connectors[].memory`,
`extensions[].memory.{on,episodes,ready}`) and in `/api/v1/graphs/health` `catalog[].status` for a source this list has.

Settings, written to `settings.json` for the host's jobs (only what the source offers; anything else 400):

When the host supports per-account Gmail backups, `backup.accountChoices` lists each linked
account with `label`, `email` and `enabled`. Each update sets one label. The main backup switch
pauses all accounts without clearing their choices. Excluding an account skips future sync and
backfill. It preserves saved mail, memory and Google access. Older hosts expose only `backup.accounts`.

```json
PUT /api/v1/memory/sources/gmail {"backupAccount":{"label":"work","enabled":false}} → Source
PUT /api/v1/memory/sources/:id {"memory": false} | {"since": "2018-01-01" | null} | {"priority": "low"} | {"backup": false} → Source | {"id"}
```
`{"id"}` alone: the setting was written but the source could not be read back just then; read it again. It is a 200
(not a 5xx, which the gateway does not keep), so a retry with the same Idempotency-Key gets it replayed and writes
nothing again.
`memory: false` pauses feeding (what is in memory stays): every feeder checks it before each pass. `since`: only days
from then on are fed, and the memory import counts its backlog from then (Telegram, WhatsApp). `priority`: a source
feeds only while no source of a higher priority has history left to import and sent some in the last 48 h (Telegram,
WhatsApp, Gmail). `backup: false` pauses the backup or sync job; what was backed up stays.

Actions, done by the host at its next minute; their state shows in `actions`:

```json
POST /api/v1/memory/sources/:id/backup-now            → {"request": {"id", "state": "queued"}, "source": Source}
POST /api/v1/memory/sources/:id/feed-now
POST /api/v1/memory/sources/:id/remove {"episodes": 12000}                (other: {"namespaces": ["ns"], "episodes": 25})
```
`source` is null when the request was written but the source could not be read back (still a 200, kept for retries).
An action asked with `Idempotency-Key` keeps the key in its request and its result (`actions[action].key`, so the app
that asked knows its own run by it). The same key for the same source and action again, even after the gateway's
24 hours or a restart, asks nothing new: the answer is that earlier request as it is now (`{"id", "state"}`), for as
long as its result is kept (a week).
`remove` deletes the source's namespaces from the graph (every node in them: graphiti keeps each namespace's entities
and facts to itself), after its running feeder finishes; it switches feeding off first, at once, and moves the feeder's
watermark aside, so turning feeding back on feeds everything again from the backup, which is kept. `other` removes
only namespaces the graph lists outside the named sources. 409 while one is under way, or for an action whose switch
is off.

## Secrets (Settings → Secrets)

Everything the web panel `https://suslik.example.com/secure/secrets` shows and changes: API keys, Google accounts, Slack
workspaces, the payment card and limits, and the assistant's self-administration requests. Owner only (another
account: 403 `owner_only`; signed out: 401; panel not configured on this server: 501 `not_enabled`). Every answer has
`Cache-Control: no-store`.

How it works: this server (`src/secrets.js`) talks to the panel's internal JSON API (`secrets-panel/app.py`, port
8001 on the auth-gateway network, bearer token made by the host). It never reads `secrets.env`, the panel's staged
values or the host's state, and keeps nothing: a change is passed through once and never logged. The panel only
stages it; the host (`selfadmin/appops.py`) checks the device signature again and applies it. No answer ever
contains a secret value, a card number or a CVC: secrets are `set` + `last4`, the card is brand + last 4 + expiry.

### Reading

| Endpoint | Answer |
|---|---|
| `GET /api/v1/secrets` | `Overview` below |
| `GET /api/v1/secrets/payments` | `Payments` below |
| `GET /api/v1/secrets/selfadmin` | `SelfAdmin` below |
| `GET /api/v1/secrets/selfadmin/:id/diff` | `text/plain`: the full diff of a waiting code change (`pending[].hasDiff`); 404 once decided |
| `GET /api/v1/secrets/selfadmin/:id/shot` | `image/png`: the host's screenshot of a page it is asked to pay on (`purchase.hasShot`); 404 once decided |
| `GET /api/v1/secrets/changes/:id` | `ChangeState` of a change sent before (poll it for the apply) |

```
Overview = {
  generated, panelUrl: "https://suslik.example.com/secure/secrets/",
  thisDevice: { id, name },                       // put id in every payload you sign (`device`)
  secrets: [Secret],                              // every key of the panel, in its order
  google: Google, slack: Slack,
  apply: LastApply | null,                        // the last apply of any change (web or app)
  devices: [{ id, name, enrolled }],              // device keys set up for changes; id = keyId(your public key)
  stepUp: { windowSec: 300, unsigned: ["pay.off", "approval.deny", "selfadmin.lock"], enroll: "totp" },
  only?: ["keys"] }                               // a server without the web panel (Connections): show only these pages
Secret = { key, label,                            // label: what to call it ("" from the web panel: show the key)
           description, required, set, last4: "x9Qa" | null, kind, restartsAssistant,
           format: { hint, pattern },             // pattern "" = anything; check as he types, the host has the last word
           changed: { at, by: "app:Pixel 9" | "web:alice" | "host" } | null }
kind   = secret | google_token | slack_user_token | slack_client_id | slack_client_secret
Google = { configured, scopes: ["calendar","gmail","tasks","contacts","docs","drive.file"],
           connectUrl: "https://suslik.example.com/secure/secrets/?oauth=start&label={label}" | null,
           labelPattern: "^[a-z][a-z0-9_]{0,15}$", labelHint, needs: [] | ["GOOGLE_OAUTH_CLIENT_ID","GOOGLE_OAUTH_CLIENT_SECRET"],
           lastResult: { ok, message, at } | null,
           accounts: [{ label, email, linked, linkedAt, tokenKey, reloginUrl }] }
Slack  = { createAppUrl, steps: [text], notNeeded: text, labelPattern, labelHint,
           workspaces: [{ label, linked, team, user, linkedAt, scopes: <count>, canWrite, lastResult: { ok, message, at } | null,
                          connectUrl | null, keys: { userToken, clientId, clientSecret } }] }
LastApply = { state: "applied"|"failed"|"rejected", at, keys: [KEY], message, source: "app"|"web"|"app+web"|"host" }

Payments = { published, enabled, card: { brand, last4, exp: "MM/YY", hasName, hasAddress, updatedAt } | null,
             limits: { perPayment: "200.00" | null, monthly: "500.00" | null, currency },   // null = no limit
             spent: "12.50", lastChange: { ok, message, at } | null,
             attempts: [{ at, ref: "PAY-ABCD", site, amount, currency, result, why, whyText }] }   // newest first

SelfAdmin = { published: false } | { published: true, enabled, locked, mode: "totp"|"session", enrolled,
              pending: [{ id, sentence, verb, args, reason, tier: "low"|"high", risk, expires, digest, canAlways, error,
                          summary: { title, diffstat, tests, commit, files: {path: note}, risk: [text] } | null,
                          hasDiff, diffUrl, purchase: { site, url, button, amountSeen, amounts, hasShot } | null, shotUrl }],
              grants: [{ id, kind, uses, created }], history: [line] }
```

Google and Slack sign-in stay on the web: open `connectUrl` (with the label filled in), `reloginUrl` or a workspace's
`connectUrl` in the system browser (the Authelia session is there; never in an in-app web view). The host exchanges
the code; reload the overview after he comes back (`accounts[]`, `workspaces[].lastResult`, `google.lastResult`).

### Changing: signed requests

Every change is `POST /api/v1/secrets/changes` with a payload signed on the device:

```
POST /api/v1/secrets/changes
{ "payload": "<the JSON text below, exactly as signed>",
  "key": "<public key: SPKI DER, standard base64>",
  "sig": "<ECDSA P-256 / SHA-256 signature over the payload's UTF-8 bytes: DER, standard base64>" }   // sig may be left out only for the 3 unsigned ops

payload = { "id": "<16–32 lowercase hex, new each time>", "op": "<op>", "args": { … },
            "ts": <ms since 1970, now>, "nonce": "<16–64 of A-Z a-z 0-9 _ ->", "device": <thisDevice.id> }
```

Answer (200; the server waits up to 15 s for the host): `ChangeState`

```
ChangeState = { id, state: "waiting" }                                   // poll GET /api/v1/secrets/changes/:id
            | { id, state: "done", ok, message, at, apply? }             // ok false = the host refused; message says why
apply       = { state: "staged"|"applying"|"applied"|"failed", keys: [KEY], at, message }   // secret ops only
```

`message` is the host's sentence, written for the owner (show it as is). For secret ops, `ok: true` means *staged*:
keep polling `GET /api/v1/secrets/changes/:id` (every 1–2 s, up to ~3 min) until `apply.state` is `applied` or
`failed`. A key with `restartsAssistant: true` restarts the assistant (~1 min, `applying` meanwhile); Slack keys and
`TEST_DUMMY_*` restart nothing.

| op | args | signed | what it does |
|---|---|---|---|
| `device.enroll` | `{ name, code }` (6 digits from his authenticator) | by the new key itself | sets this device's key up (`result.message` "This phone is set up."); the host allows 5 wrong codes in a row, then blocks approvals until `scripts/selfadmin unlock` on the server |
| `device.forget` | `{ device: <id> }` | yes | removes a device key (this one or another) |
| `secret.set` | `{ key, value }` | yes | sets/rotates a key of `secrets[]`, or `SLACK_USER_TOKEN_<LABEL>` / `SLACK_CLIENT_ID_<LABEL>` / `SLACK_CLIENT_SECRET_<LABEL>` of a new workspace (label = `slack.labelPattern`). Also `WHATSAPP_DECRYPTION_KEY_<number>` of each phone after the first in `WHATSAPP_NUMBERS` as the server's settings say now (64 characters, 0-9 and a-f), even before `secrets[]` lists it. Not `GOOGLE_REFRESH_TOKEN_*` (sign in instead). Value ≤ 8192 chars, no control characters |
| `secret.clear` | `{ key }` | yes | removes a key (`GOOGLE_REFRESH_TOKEN_<L>` = unlink that account) |
| `google.unlink` | `{ label }` | yes | revokes the account's token at Google and removes it |
| `slack.unlink` | `{ label }` | yes | unlinks the workspace (the token is dropped) |
| `grant.revoke` | `{ grant: <grants[].id> }` | yes | removes an "always allow" permission |
| `card.save` | `{ card: Card }` | yes | replaces the card |
| `card.delete` | `{}` | yes | deletes the card; payments go off |
| `pay.save` | `{ card?: Card, per_payment?, monthly?, enabled?: bool }` | yes | the panel's whole Change form at once |
| `pay.limits` | `{ per_payment?, monthly? }` | yes | amounts like `"200"` or `"49.90"` |
| `pay.on` | `{}` | yes | needs a card |
| `pay.off` | `{}` | **no** | payments off |
| `approval.approve` | `{ id, digest }` (from `pending[]`) | yes | approve once (refused when locked, expired or the digest differs) |
| `approval.always` | `{ id, digest }` | yes | approve and always allow this kind (only when `canAlways`) |
| `approval.deny` | `{ id, digest }` | **no** | deny |
| `connector.approve` | `{ id: <proposal id>, digest, secretHash? }` and, **beside the signed payload**, `secret?` (see below) | yes | activates a connector proposal ("Connectors"). `digest` is the proposal's as the owner read it; when the proposal changed since, nothing is activated (`stale`). `secret`: the token a token-auth connector asks for (≤ 4096 chars) |
| `connector.on` | `{ id: <connector id>, digest }` | yes | turns an installed connector on again; `digest` is the installed definition's (`Connector.digest`), a different one is 409 `stale` |
| `connector.delete` | `{ id: <connector id>, data: "keep"\|"forget" }` | yes | deletes one of the owner's own connectors; `forget` also removes what it put in memory. For an add-on: it is off at once, and the notes it wrote stay |
| `addon.rollback` | `{ id: <add-on id>, digest }` | yes | puts one of the owner's add-ons back to the version before its last approved update; `digest` is that version's (`Connector.addon.previous.digest`), a different one is 409 `stale`; 409 `no_previous` when there is none. A key sealed for the newer version is dropped when the older one reaches other hosts. The notes it wrote stay |
| `backup.key.export` | `{}` | yes | the backup key (Settings ▸ Backups), once for this signed id: the answer's `key` (see below) |
| `backup.key.confirm` | `{}` and, **beside the signed payload**, `secret`: the groups the owner typed back as JSON text, `{"2": "abcdefgh", "5": "…", "8": "…"}` (1-based group numbers, three of them, or all when the key has fewer) | yes | records that the owner has the key; `ok: false`, `code: "wrong_group"` when a group is wrong |
| `backup.destination` | `{ endpoint, bucket, accessKey, secretHash }` (endpoint: a bare host such as `fsn1.your-objectstorage.com`; bucket: a name, or `""` for the server to make `suslik-backup-<10 random>`; secretHash: the sha256 hex of the secret key) and, **beside the signed payload**, `secret`: the secret key | yes | Change where backups go (Settings ▸ Backups). The server checks the bucket from itself first (makes it when none is named; refuses one that already holds another backup; writes, reads back and deletes a test object) and only then writes the remote, switches the backup module on when it was off, makes the repository with the same backup key and starts a full first run there; backups already made stay where they were. `ok: false` with `code`: `bad_endpoint`, `bad_bucket`, `bad_keys`, `bad_secret` (not the hash's), `refused` (the storage refused the keys), `no_bucket`, `unreachable`, `check_failed`, `other_backup`, `running` (a backup runs now), `not_enabled`; show `message` |
| `backup.copy.on` | `{ id, head }`: a copy that is `ready`, and its `head` as shown | yes | the copy is on; its first copy starts now. `stale` when it changed since (another sign-in, folder or account), `not_ready` when it isn't checked or was refused |
| `backup.copy.pause` | `{ id }` | yes | the copy is paused (no copy until Resume, unsigned). For a copy this replaces the add-on's unsigned pause, which answers 400 `signed_required`: pausing a backup copy lowers protection |
| `selfadmin.lock` | `{}` | **no** | refuse every request until unlocked |
| `selfadmin.unlock` | `{}` | yes | unlock (refused after 5 wrong codes: only the server's shell can) |

`Card = { number, exp: "MM/YY", cvc, name, address: { line1, line2, city, postal, country } }` (each ≤ 120 chars).

A refusal carries `code` when the app can act on it: `ChangeState.code` (`"stale"`, `"unknown"`, `"bad_request"`, `"not_enabled"`, …) of a `done` change with `ok: false`.
The three `connector.*` ops are applied by this server, not by the host (the host is not on the connector's network):
the host, or the web panel on a server that has one, checks the signature and the arguments and says ok; this server
then calls its connector with exactly what was signed. A different digest in the host's answer is refused (`code:
"mismatch"`) and nothing is called.

**A token never goes to the host or the panel.** The body of `POST /api/v1/secrets/changes` for `connector.approve`
with a token is

```
{ "payload": "<signed JSON text; args = { id, digest, secretHash }>",
  "key": "…", "sig": "…",
  "secret": "<the token as pasted, ≤ 4096 chars>" }          // top-level, outside the signed payload
```

where `secretHash` is the lowercase hex SHA-256 of the token's UTF-8 bytes. This server checks
`sha256(secret) == args.secretHash` before it keeps the token (in memory only, for 10 minutes, then the change is `lost`)
and never forwards `secret`; the host and the panel see only the hash. `400 bad_secret`: the token does not match its
hash, only one of the two came, or `args` holds a `secret` (it must not: the token is not part of the payload).
`secret` on any other op is 400. Without a token, send neither field.

**The backup key.** `backup.key.export` and `backup.key.confirm` are applied by this server on the connector as the
`connector.*` ops are (the host sees no argument and no part of the key). A done export with `ok: true` has
`key` (the backup key as text, to show in groups of 8) in the answer to the device that signed it, and only once: a
later `GET /api/v1/secrets/changes/:id` answers the change without `key`, and any other device gets
`state: "waiting"`. The answer is never kept for an `Idempotency-Key` retry (409 `answer_not_kept`): a lost answer
needs a newly signed export. Refusals carry fixed sentences and codes only: `not_text`, `no_key`, `unreadable`,
`replayed`, `not_recorded`, `not_enabled`, `connector_unreachable`, `failed` (export), `wrong_group` (confirm). The
notification says "The backup key was requested" (or "confirmed"), never that it was shown.

What the answer says: within the first 15 s (the wait of `POST`) a change the connector refuses as changed since the
owner read it answers **HTTP 409** `{ code: "stale" }`: re-read the proposal and ask again. Any later poll of
`GET …/changes/:id` answers 200 with `ChangeState` `{ state: "done", ok: false, code }`: `stale` (the same), `mismatch`,
`lost` (this server restarted, or held the change over 10 minutes, before the host's answer arrived: nothing was
applied; sign again), or a connector refusal's own code (`unknown`, `bad_value`, `connector_unreachable`, …) with its
sentence in `message`. A change the host answers late is applied once, when the app next polls.
The host checks: Luhn ("the card number is not valid (check the digits)"), "the expiry must be MM/YY", "the card has
expired, or the expiry year is wrong", "the CVC is 3 or 4 digits", "the name and address must be plain text";
limits "limits are amounts like 200 or 49.90".

Errors are `{ error, code, … }` (show `error`; branch on `code`):

| HTTP | code | meaning / what the app does |
|---|---|---|
| 400 | `bad_request` | malformed body or payload (enroll without a 6-digit code too) |
| 400 | `unknown_op` | `ops: [...]` lists the known ones |
| 400 | `step_up_expired` | `ts` more than 5 minutes off: confirm again (check the device clock) |
| 401 | `step_up_required` | no `sig` on an op that needs one: run the biometric/passcode prompt and sign |
| 401 | `step_up_invalid` | the signature does not match the payload or the key |
| 401 | `device_not_enrolled` | this key is not set up: offer "Set up this device" (`device.enroll`) |
| 403 | `owner_only` / `wrong_device` | another account / `payload.device` is not this session's device |
| 409 | `replayed` | this `nonce` or `id` was used: make a new payload |
| 429 | `rate_limited` | `retryAfterSec` (also `Retry-After`): 10 changes a minute, 60 an hour; 3 set-ups in 15 minutes; after 10 refused signatures in an hour no change is taken for that hour |
| 501 | `not_enabled` | the server has no panel set up: hide the section |
| 502 / 503 | `panel_error` / `panel_unreachable` | try again later |

Every accepted change (and the first refused signature in 10 minutes) puts a high-priority notification with a card
in his inbox (kind `security`, "🔐 OPENAI_API_KEY was set", device name and key id, "Not you? … `scripts/selfadmin
devices forget <id>`"): a tripwire, never with a value.

### Step-up: one device key, a fresh confirmation for every change

1. **Once per device**: make a P-256 key that the OS uses only right after a biometric or passcode check.
   - Android: `KeyPairGenerator.getInstance("EC", "AndroidKeyStore")`, `secp256r1`, `PURPOSE_SIGN`, `DIGEST_SHA256`,
     `setUserAuthenticationRequired(true)`, `setUserAuthenticationParameters(0, AUTH_BIOMETRIC_STRONG | AUTH_DEVICE_CREDENTIAL)`
     (0 = every use), `setInvalidatedByBiometricEnrollment(true)`; sign with `Signature("SHA256withECDSA")` inside
     `BiometricPrompt` (`CryptoObject`). `publicKey.encoded` is the SPKI DER. The existing Settings → Secrets &
     payments key and its enrollment are the same thing (same host device list): reuse them.
   - Mac: `SecKeyCreateRandomKey` with `kSecAttrTokenIDSecureEnclave`, `SecAccessControlCreateWithFlags(…,
     kSecAttrAccessibleWhenUnlockedThisDeviceOnly, [.privateKeyUsage, .userPresence])`; sign with
     `SecKeyCreateSignature(key, .ecdsaSignatureMessageX962SHA256, payload)` (DER already). `SecKeyCopyExternalRepresentation`
     of the public key is the 65-byte X9.63 point: prepend the SPKI header
     `3059301306072a8648ce3d020106082a8648ce3d030107034200` (hex) before base64.
   - Then `device.enroll { name, code }`, signed by that key, with the 6-digit code of his authenticator (the same
     app as the web panel's code). `keyId` = first 16 hex of SHA-256(SPKI DER) = `devices[].id`.
2. **Every change**: build the payload, show what will happen, run the OS prompt, sign, send. The signature covers
   every byte (op, key name, value, card, ids), so neither this server nor the panel can alter or replay it; the host
   accepts each nonce once and only within 5 minutes.

Example (fake values):

```
payload: {"id":"3f9c2a7be1d04c55a8e1","op":"secret.set","args":{"key":"TEST_DUMMY_KEY","value":"not-a-real-value-1234"},"ts":1763553600000,"nonce":"q8Zr1xV0bP3mK7tYw2Lc9A","device":42}
→ 200 {"id":"3f9c2a7be1d04c55a8e1","state":"done","ok":true,"message":"Saved (the assistant is not restarted).","at":1763553601,"apply":{"state":"staged","keys":["TEST_DUMMY_KEY"],"at":1763553601,"message":"waiting for the host to apply it"}}
GET /api/v1/secrets/changes/3f9c2a7be1d04c55a8e1
→ 200 {…,"apply":{"state":"applied","keys":["TEST_DUMMY_KEY"],"at":1763553603,"message":"applied (nothing restarted)"}}
```

The older `GET /api/v1/secure`, `POST /api/v1/secure/ops`, `GET /api/v1/secure/ops/:id` (same signed payloads
without `device`, carried as files) still work for the apps already out; new screens use `/api/v1/secrets`.

## Connections (Settings ▸ Connections)

### Action outcomes

Every action the apps start that ends later (a run asked for now, Restart, the first history import, a connector's
first run after approve, a setup check) says what it is doing in one shape:

```
Outcome = { state: "queued" | "running" | "done" | "failed",
            since: epoch | null,              // when it was asked for (queued) or started
            at: epoch | null,                 // when it ended (done, failed)
            result: { count: int | null, unit: text } | null,   // done: what it did ("12 messages")
            reason: text | null }             // failed: why, in plain words, to show as it is
```

`done` always has a `result`, `failed` always a `reason`, `queued` and `running` a `since`: the gateway passes on
no outcome that breaks this (suslik/test/action-outcomes.test.js, tests/test_action_outcomes.py). Times are epoch
seconds: say them in the phone's zone. A run may print `RESULT <count> <unit>` as a line of its log; that is its
result. Older fields beside an outcome stay for the apps already out.

`result.count` is `0` only when the run is known to have found nothing new: say "nothing new". `null` means the run
finished without saying how much (it printed no `RESULT` line and what is in memory did not grow, or could not be
read): say only "Done" with its time, never "nothing new" and never a count. The same holds for `runs[].lastRun.result`.
Runs that say how much today: a connector the engine runs (`connectors_run.py run <id>`, and a `connectors` tick when
every connector it ran counted), the first history import (`1 backup made`) and Restart (services).

How a run ended, whether scheduled or asked for now, is its `lastRun` (a module's `runs[].lastRun`, a connector's
`more.connectors[].lastRun`):

```
RunEnd = { at: epoch, ok: bool,                  // ok: as before, it ended without an error (apps already out read it)
           state: "done" | "partial" | "skipped" | "failed",
           reason: text | null,                  // partial, skipped, failed: why, in plain words, to show as it is
           result: { count: int, unit: text } | null }   // done, partial: what it did, when it said; else null ("Done")
```

`done`: it did its work (`result` when it said how much). `partial`: it did part of it (`reason` says what went
wrong; `ok` is false when it ended on an error after writing some, as a connector whose fetch failed half-way).
`skipped`: it did nothing this time, on purpose (`reason`: "The backup is paused: resume it first."). `failed`:
`reason`. A run says it did part of its work or skipped itself with a line of its own output, `partial: <why>` or
`skipped: <why>`, beside `RESULT <count> <unit>`; the scheduler keeps the last of each (stack/scheduler/scheduler.py
`said`). A server older than this sends no `state`: read `ok` as before.

> **Alias** (D54), kept while released apps still call it: the apps use this only when `GET /api/v1/connect` has no
> `extensions` (an older server). New work uses "Extensions" below.
>
> **Google is the exception:** its connection here (its accounts, sign-in and module switch) and "Google setup" below
> stay available and in use even when `GET /api/v1/connect` has `extensions`, until apps can show every state of its
> sign-in on the newer routes. A row in `extensions` neither hides nor replaces them, and nobody signs in again.

The sign-ins and switches a server set up from the setup page needs after the fact, without a terminal: Gmail and
Calendar (Google sign-in), the WhatsApp backup (Google sign-in), the Telegram account (QR code), the Telegram bot
(BotFather token), meeting notes and Tailscale (switches). Owner only: another account 403 `owner_only`, signed out
401, a server without the connector (`SUSLIK_CONNECT_URL` unset) 501 `not_enabled` (hide the row). The sign-in
answers (`/api/v1/connect/:id/login`) have `Cache-Control: no-store`; the overview is an ordinary cached read (ETag,
`private, no-cache`; see "Caching and conditional GET").

How it works: this server (`src/connect.js`) asks the stack's connector (`scripts/connector.py`, service
`suslik-connect`, port 8001 on the `suslik` network, bearer token in `keys/connect.token`). The connector is the only
part that writes `secrets.env` and `config/instance.env` and starts containers (through the stack's Docker proxy, as
the scheduler does). It switches a module on as `./install module add` would (the modules it needs too), runs the
module's sign-in and reports its state. Values (a token, a password, a Google code) go through once; neither side
logs or returns them. Keys themselves (API keys, the OAuth client) are set in Settings ▸ Secrets: on a set-up server
`/api/v1/secrets` is served by this server with the connector as its store (Secrets above; payments, Slack and
self-administration are not published there).

```
GET /api/v1/connect →
Connections = { connections: [Connection], busy: { id, message, at } | null }   // busy: a switch is running (one at a time)
Connection = {
  id: "google" | "whatsapp" | "telegram" | "bot" | "meetings" | "tailnet",          // in this order; all six but one this server cannot switch on
  title,                                   // "Gmail and Calendar", "WhatsApp", "Telegram account", "Telegram bot", "Meeting notes", "Tailscale"
  blurb,                                   // one line: what it does
  kind: "signin" | "token" | "toggle",     // google, whatsapp, telegram: signin; bot: token; meetings, tailnet: toggle
  state: "needs_keys" | "off" | "switching" | "ready" | "connected" | "failed",
  detail,                                  // one sentence for the owner, show as is ("Connected: ann@gmail.com", "Needs your Google OAuth client")
  needs: [KEY],                            // keys still missing (set them in Settings ▸ Secrets, then reload); [] when none
  needsKeys: [{ key, label }],             // the same with what to call each one ("WhatsApp backup key"): show `label`, never `key`
  module: { name, on } | null,             // the server module behind it
  accounts: [{ label, email }],            // google: the linked accounts; whatsapp: the backup account; telegram: the signed-in user ("@name"); else []
  login: Login | null,                     // the sign-in running now (or just finished)
  history: { state: "off" | "connecting" | "importing" | "done" | "failed", message, at, outcome: Outcome | null } | null }
                                           // telegram, whatsapp: the history import. Off until he opts in (connecting it);
                                           // the first import then starts at once, and new messages follow daily.
                                           // message: a few words for a row's second line ("Not imported", "Importing",
                                           // done: "Backed up; new messages are backed up every day", failed: why)
                                           // outcome: the first import's, once it started here. Its done means the
                                           // history is backed up on this server ({count: 1, unit: "backup made"});
                                           // memory takes it from there on its own schedule
```

States: `needs_keys` (connect is refused until `needs` are set), `off` (can be connected or switched on),
`switching` (the module is being switched on or off: poll), `ready` (module on, not signed in yet), `connected`,
`failed` (`detail` says why; connecting again is allowed). A connection whose module is off and cannot be switched on
on this server is left out of the list: an image it runs is neither on the server nor in its release (meeting notes on a
release that does not ship their server). Draw the rows the list has, never a fixed six; switching it on is 409
`unavailable` with the reason. One that is on, or switching, is always listed. Telegram is `failed` too when Telegram signed the server
out of the account (the daily backup saw `AUTH_KEY_UNREGISTERED` or the like): `detail` says so and its history is
`failed`, until a new sign-in; the owner also gets one high Inbox item that opens `suslik://settings/connections`.

| Endpoint | Body | Answer |
|---|---|---|
| `GET /api/v1/connect` | | `Connections` |
| `PUT /api/v1/connect/:id/module` | `{ on: true \| false }` | `Connection` (`state: "switching"` while it runs; 200 at once when it already is so). Idempotent. Any id with a module |
| `POST /api/v1/connect/:id/login` | per id, below | `Login` |
| `GET /api/v1/connect/:id/login` | | `Login` (404 `no_login` when none ran) |
| `DELETE /api/v1/connect/:id/login` | | `Login` with `state: "cancelled"` |
| `POST /api/v1/connect/google/code` | `{ state, code }` | `Login`: the redirect's `code` and `state` |
| `POST /api/v1/connect/whatsapp/token` | `{ token }` | `Login`: the `oauth_token` cookie Google set |
| `POST /api/v1/connect/telegram/password` | `{ password }` | `Login`: the account's two-step password |
| `POST /api/v1/connect/whatsapp/phone` | `{ number, email?, business? }` | `{ phones: [Phone] }`: a phone's own Google account (`""` = the first phone's) and whether it is a WhatsApp Business number; used from the next import |

```
Login = { id, state, message, at,                  // message: one sentence, show as is
          url?,                                    // open_url: where to go (https only)
          qr?: { size, rows: ["0101…"] },          // qr: the QR's modules, row by row, "1" dark; no quiet zone (draw 4 modules of white round it)
          link?,                                   // qr, telegram: the same as tg://login?token=… (open it on the device Telegram runs on)
          expires?,                                // qr: unix seconds; a new code replaces it by itself
          hint? }                                  // password: the account's password hint ("" when none)
state = starting | open_url | qr | password | waiting | done | failed | cancelled
```

A sign-in switches its module on first when it is off (`starting`, "Switching on the Telegram backup…", up to a few
minutes the first time). Poll `GET …/login` every 1–2 s while the page is open; `done` and `failed` are final.

- **google** `{ label, redirectUri }`: `label` is a nickname (`^[a-z][a-z0-9_]{0,15}$`, e.g. `personal`);
  `redirectUri` is the app's loopback address `http://127.0.0.1:<port>/` (or `http://[::1]:<port>/`) the app
  listens on (the Google OAuth client is of type Desktop, which allows any loopback port). Answer `open_url` with
  Google's consent page (PKCE; the verifier stays on the server). Open it in the system browser; Google sends the
  browser to `redirectUri?code=…&state=…` (or `?error=…`): answer that request with a short "You can go back to
  Suslik" page, then `POST /api/v1/connect/google/code { state, code }` → `waiting` → `done` (the account is
  linked as `GOOGLE_REFRESH_TOKEN_<LABEL>`, Gmail and Calendar are switched on) or `failed`. Needs
  `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET`. A `state` is good for 10 minutes, once.
- **whatsapp** `{ email, numbers }`: the Google account WhatsApp backs up to, and the owner's WhatsApp number(s),
  digits with the country code (`^\d{7,15}( \d{7,15})*$`). Answer `open_url` with
  `https://accounts.google.com/EmbeddedSetup`. This sign-in has no consent screen Google offers to other apps (the
  backup is readable only the way an Android phone signs in): show the page **in an in-app web view** with a fresh,
  non-persistent cookie store; once Google sets the cookie `oauth_token` on `accounts.google.com`, read it, close
  the view, wipe the store and `POST /api/v1/connect/whatsapp/token { token }` → `waiting` → `done` / `failed`. The
  token is turned into the importer's own token on the server and is never kept as it is. Needs
  `WHATSAPP_DECRYPTION_KEY`.
  **Another phone** `{ number, email? }`: one of the phones in the connection's `phones` (not the first) signs in to
  the Google account it backs up to: `email` (saved as that phone's own account first; omitted = the one it has).
  The same web view and `POST …/whatsapp/token` follow; the token is that account's. `Login.phone` is the phone's
  last four digits. Needs that phone's key (`WHATSAPP_DECRYPTION_KEY_<number>`) or the shared one.

```
// the whatsapp Connection also has: phones: [Phone], in WHATSAPP_NUMBERS's order
Phone = { number, last4, first,                    // first: the main phone (shared key and account)
          email, ownEmail,                         // the Google account it backs up to; ownEmail: its own, not the first's
          signedIn,                                // that account has the importer's token
          business,                                // a WhatsApp Business number
          key, keySet, ownKey }                    // its backup key's name in Settings ▸ Secrets; set (its own or shared)
```
- **telegram** `{}` → `starting` → `qr`: `link` is Telegram's login link (`tg://login?token=…`) and `qr` the same as a
  QR code. On the device Telegram runs on, open `link` (Android: "Open in Telegram"; Telegram asks "Log in to a new
  device?"); from another device, scan `qr` in Telegram ▸ Settings ▸ Devices ▸ Link Desktop Device. A new link and
  code replace them every ~30 s. Then `password` when the account has a cloud password (`POST …/telegram/password`;
  the one thing the app asks) → `done` / `failed`. The app never asks for a phone number or a login code. A wrong
  password and Telegram's flood wait end the sign-in as `failed` with Telegram's reason in `message`; start again.
  The session lives in the backup's data directory.
- **bot** `{ token }`: the token @BotFather gave (`^\d{5,12}:[A-Za-z0-9_-]{30,}$`). Checked with Telegram first
  (`failed`: "Telegram does not know this token"); then `waiting` with `url: "https://t.me/<bot>"` and the message
  to send it any message; the first private message names the owner (`TELEGRAM_OWNER_ID`) → `done`. Saved as
  `TELEGRAM_BOT_TOKEN`; the assistant restarts with it.
- **tailnet** `{}` → `starting` → `open_url` (Tailscale's sign-in page; open in the system browser) → `done` when
  the node is in the tailnet.
- **meetings** has no sign-in: switch it with `PUT …/meetings/module`. Needs `ELEVENLABS_API_KEY` and
  `ANTHROPIC_API_KEY`; its upload token is made on the server.

Errors are `{ error, code, … }`:

| HTTP | code | meaning |
|---|---|---|
| 400 | `bad_request` | malformed body (a wrong label, address, number or token format) |
| 400 | `needs_keys` | `needs: [KEY]`: set those first (Settings ▸ Secrets) |
| 404 | `unknown` / `no_login` | no such connection / no sign-in ran |
| 409 | `busy` | another switch is running: try again when `busy` is null |
| 409 | `wrong_state` | e.g. a code for a sign-in that is not waiting for one, or a `state` that is old or used |
| 409 | `unavailable` | this server cannot switch it on (it is left out of the list): `error` says why |
| 501 | `not_enabled` | no connector on this server: hide Connections |
| 502 / 503 | `connector_error` / `connector_unreachable` | try again later |

Every successful connection, and every module switched, puts a notification in the inbox (kind `security`,
"Telegram account connected", "Tailscale switched on"): never with a value. A finished first history import puts one
more (kind `setup`, "Your Telegram history is backed up").

### More connectors (Settings ▸ Connections ▸ More Connectors, and setup's "Add a connector")

> **Alias** (D54), kept while released apps still call it: the apps use this only when `GET /api/v1/connect` has no
> `extensions` (an older server). New work uses "Extensions" below.

What the server offers beyond the six connections, and the owner's own MCP servers. Same rules as above (owner only,
501 `not_enabled` without the connector, `Cache-Control: no-store`). `GET /api/v1/connect` carries `more` when the
connector has it (absent from an older one: no catalog, no custom servers):

```
More = { connectors: [Connector], custom: [Custom], customAvailable: bool, customWhy }
Connector = {
  id: "slack" | "garmin" | "fireflies" | "flights",      // in this order; more may come: render unknown ids generically
  title, blurb,                    // blurb: one line, what it adds ("Your sleep, HRV, workouts and a daily health report.")
  reads,                           // one line: what it can read or do
  kind: "form" | "keys",           // form: fill `fields` and POST; keys: set `needsKeys` in Settings ▸ Secrets
  state: "off" | "connected" | "waiting" | "failed" | "unavailable",
  detail,                          // one sentence, show as is
  accounts: [{ label, name }],     // slack: one per workspace ("work", "Acme (ann)"); garmin: the account
  multiple,                        // true: another account can be added while connected (Slack)
  fields: [{ name, label, secret, placeholder, pattern, hint }],   // what Connect asks now; pattern "" = anything
  steps: [text],                   // where the values come from, in order
  link: { title, url } | null,     // https page that gives them (Slack: makes the app from Suslik's manifest)
  needsKeys: [{ key, label }] }    // kind keys: keys not set yet
Custom = { id, name, url, host, header, state: "connected" | "failed", detail, tools, at }
                                   // header: its name only; a path that may hold a key is shown as https://host/…
```

| Endpoint | Body | Answer |
|---|---|---|
| `POST /api/v1/connect/more/:id` | `{ values: { <field>: text } }` | `Connector`. `waiting` with new `fields`: post again with those (Garmin's code) |
| `DELETE /api/v1/connect/more/:id?account=<label>` | | `Connector` (a Slack workspace: its label) |
| `POST /api/v1/connect/custom` | `{ name, url, header, value }` | `Custom` (up to about a minute) |
| `DELETE /api/v1/connect/custom/:id` | | `{ ok: true }` |

- **slack** `{ label, token }`: a nickname (`^[a-z][a-z0-9_]{0,15}$`) and the User OAuth Token (`xoxp-…`) of the
  owner's own Slack app (the link makes it from Suslik's manifest: user scopes, MCP on). Checked with Slack's
  `auth.test`, kept for the connectors proxy only, and the workspace is given to the assistant as an MCP server
  (scripts/slack_mcp.py; what it may send is the slack skill's rule). Disconnect revokes the token.
- **garmin** `{ email, password }` → `connected`, or `waiting` with `fields: [code]` when Garmin sends a code → `{ code }`
  → `connected`. Switches module `garmin` on (docs/modules/garmin.md). A refusal is `failed` with Garmin's reason.
- **fireflies**, **flights**: `kind: "keys"`; POST answers 400. Connected once one of their keys is set.
- **custom** `{ name, url, header, value }`: `name` up to 40 characters (the id is made from it); `url` is
  `https://host[:port]/path` of an MCP server speaking streamable HTTP (no `?…`, no user:password; a host that resolves
  to a private, loopback or link-local address is refused); `header` + `value` (optional) are sent with every request,
  e.g. `Authorization` / `Bearer …` (never a header the protocol owns: Host, Cookie, Mcp-Session-Id…). The connector
  first lists the server's tools itself (`422` with what went wrong: refused key, not MCP, no answer), keeps the value
  in a file only the connectors proxy reads, gives the assistant an MCP server `custom-<id>` that names only
  `http://connectors-proxy:8000/x/<id>/mcp`, and lists the tools again from inside the assistant's container through
  that proxy; any failure takes everything back. Up to 12. The assistant can read everything such a server returns, and
  the server sees what the assistant sends it: the apps say so before Add.

Errors as above, plus `400 bad_value` (which field and why), `409 exists` (a custom server of that name), `422
refused` / `not_mcp` / `unreachable` / `private`. Values are passed through once; neither this server nor the connector
logs or returns them. A connector connected or a custom server added puts a `security` notification in the inbox.

### Connectors (propose, approve, run, change)

> The `more` additions and the `/api/v1/connect/more/:id…` routes are **aliases** (D54), kept while released apps still
> call them; the proposals, the signed ops and the assistant's endpoints stay as they are.

Connectors are described by a definition (`connectors/schema.json`) that the connector service runs in a sandbox
(docs/modules/connectors.md). The assistant or the owner proposes one; **only the owner's signed change turns it on**.
Same rules as Connections (owner only, 501 `not_enabled`, `Cache-Control: no-store`). `GET /api/v1/connect` → `more`
gains, all absent from an older server (an app treats absence as "framework unavailable"):

```
Connector (additions) = {
  source: "catalog" | "custom",
  auth: [{ kind: "token" | "oauth2" | "form" | "none", label, field?: { name: "token", label, secret: true, placeholder, pattern, hint }, steps?: [text] }],
  on: bool,                                       // running (a connector that fetches)
  memory: { on, episodes, ready },                // whether its memory import is on, how many episodes, how many wait
  lastRun: { at, ok, message, reason?, job?, state?, result? } | null,   // RunEnd (Action outcomes) with message; job: which of a module's tasks
  started: Outcome | null,                        // the run the server started itself (after approve, on, an update): count in items
  needsSignin: bool,                              // its sign-in ran out: sign in again
  restartable: true,                              // one of the owner's own modules that is on: show Restart (absent: none)
  care: Care,                                     // one of the owner's own modules: its page's health, resources, history, fixes waiting (absent: none)
  summary: Summary,                               // built by the server from the definition, never the author's words
  digest: sha256 hex,                             // of the installed definition + script (+ an add-on's files) (the catalog's too, so a switched-off Oura can be turned on again): connector.on's argument
  addon: Addon }                                  // one of the owner's add-ons (below); absent for anything else
Care = { usage: [{ container, startedAt, pids, pidsLimit, pidsAtStart, memMb, memLimitMb, memMbAtStart, cpuPct, at }],
         history: [{ at, container, event, why, by }],          // newest first, at most 20 (the liveness job, the module doctor)
         pending: [{ id, sentence, tier, expires }] }           // the module doctor's requests waiting for the owner: approve them as every self-admin request (secure view, `module` names the module)
Summary = { fetches: [text], domains: [host], every: text, stores: [text], needs: [{ kind, label }], script: { lines } | null }
More.proposals = [{ id, title, state: "new" | "update", at, kind?: "addon" }]     // waiting for the owner; "update": a new version of an installed one
Addon = { schedule: text,                         // "Every day at 03:00", "Mondays at 08:00", "Every 6 hours", "After the nightly backup"
  scheduleParts: SchedParts,                      // the same, for the apps to say in the reader's own time format
SchedParts = { kind: "daily" | "weekly" | "every" | "after",
  at?: epoch | null,                              // daily, weekly: its next scheduled moment; the apps say its time (and weekday) in their own zone and format
  days?: ["mon" … "sun"], minutes?: int }         // weekly: its days; every: the interval
  reads: [text], writes: [text], reach: [text], gets: [text],   // what it reads, writes where, can reach on the internet, holds (plain sentences)
  recipe: "backup-copy" | null,                   // a reviewed recipe runs it instead of code of its own
  lastRun: { at, ok, did, why, error?, digest? } | null,           // did: what it did ("Saved 1,240 Slack messages from 14 channels."); why: why it failed; error: the server's own error, for the assistant (the apps show why); digest: the version that ran
  lastOk: epoch | null, nextRun: epoch | null,    // nextRun: null when off, or for a recipe (it runs after the backup)
  previous: { digest } | null,                    // the version before its last update: addon.rollback's argument
  folder: "Add-ons/<folder>" | null,              // where its notes are, in the vault
  tests: int | null,                              // how many of its own tests passed before it was approved
  setup?: text }                                  // a recipe's step still to do ("Finish setting up: sign in to Dropbox")
AddonSheet = { when, whenParts: SchedParts, reads, writes, reach, gets: [text], cant: text, params: [text],
  changes: [text],                                // an update: what it may now do that the installed version may not, first on the sheet
  warning?: text,                                 // what this server cannot do of it now ("It cannot look at any photo or video for now: …"), for the assistant; also the last of `reads`
  recipe: text | null,
  proof: { state: "checking" | "passed" | "failed",    // the assistant's own tests and a trial on its samples, run by the server in a sealed sandbox
           tests: { passed, failed, failure }, dryRun: { ok, did, files: [path], count, messages, why, sample, message } } | null,
  code: text | null, tests: text | null, previousCode: text | null,   // addon.py and addon_test.py in full; the installed addon.py for an update
  samples: { "slack.json"?: text, "vault.json"?: text } }             // the invented data the tests and the trial used
```

| Endpoint | Body | Answer |
|---|---|---|
| `POST /api/v1/connect/proposals` | `{ definition: <connector.json as text or object>, transform?: <script text>, files?: { "addon.py", "addon_test.py", "samples/slack.json", "samples/vault.json" } }` | `{ id, digest, title }`: the owner's own proposal, validated like the assistant's. `422 invalid` with `reasons: [text]` when the definition is not accepted; nothing is kept. `files`: an add-on's (320 KB together; the digest covers them) |
| `GET /api/v1/connect/proposals/:id` | | the approval sheet: `{ id, digest, title, summary: Summary, definition, transform, addon?: AddonSheet }`. 404 once approved, rejected or older than 7 days. An add-on with code of its own can be approved only once `addon.proof.state` is `passed` for this digest (`connector.approve` answers 409 `not_proven` before) |
| `DELETE /api/v1/connect/proposals/:id` | | `{ ok: true }` (reject) |
| `POST /api/v1/connect/more/:id/oauth` | | `{ url }`: open it in the browser; the provider sends the browser to `https://<public host>/api/v1/connect/oauth/callback`. 400 `no_callback` when this server has no public https name |
| `PUT /api/v1/connect/more/:id` | `{ on: false }` or `{ memory: bool }` | `Connector`. `{ on: true }` is refused (400 `signed_required`): send the signed `connector.on` ("Changing: signed requests") |
| `POST /api/v1/connect/more/:id/token` | `{ token }` | `Connector`. For a connector whose `auth` has a token: checked against `auth[].field.pattern` (400 `bad_value` with the field's hint), then sealed by the connector service; never answered back or logged |
| `POST /api/v1/connect/:id/restart` | | `{ ok: true, restarted: [service], ...Outcome }` (done, `{count, unit: "service"}`): restarts the containers of the owner's own module (or an extension's service) `:id`, for a row with `restartable`, and answers once each answers its liveness check again (up to a minute); 502 `not_answering` with a plain reason when it does not. The server's liveness job does the same by itself when a module stops answering (docs/modules/owner-modules.md "Liveness"), at most 3 times an hour; then the row is `failed` and says to tap Restart. The server also puts one Inbox item in then (`kind: "health"`, high, action `Restart`, which goes to the assistant in that item's chat), from the connector's `GET /v1/liveness`, checked every 2 minutes. 404 `unknown` when nothing of that name runs, 502 `restart_failed` |
| `GET /api/v1/connect/oauth/callback?state&code` | | **public** (no session). A small HTML page saying "You can close this page and go back to Suslik." (200), or the same page with 400 when the state is unknown, used or expired. `Cache-Control: no-store`, a CSP, rate limited per address (30 a minute; 429 with `Retry-After`) |

Approve, turn on and delete are the signed ops `connector.approve`, `connector.on` and `connector.delete`; there is no
unsigned route for them, and the assistant has none at all.

**The assistant's endpoints** (the bot-only listener, same bearer as `POST /internal/notify`; never reachable from the apps):

| Endpoint | Body | Answer |
|---|---|---|
| `POST /internal/connectors/proposals` | `{ definition, transform?, files?, note?, session? }` | `{ id, state: "waiting" }` (an add-on: `"checking"`) and an Inbox item "Approve the <title> connector?" ("… add-on?") linking `suslik://connector-proposal/<id>` (the note is shown as the assistant's own words, not as the summary); `422 { reasons }` when the definition is not accepted. `session`: the session key of the chat the assistant proposes an add-on from; its check after the first run goes there ("The assistant's check" below) |
| `GET /internal/connectors/proposals/:id` | | `{ id, state: "checking" \| "failed" \| "waiting" \| "approved" \| "rejected" \| "expired", why?, tests?: { passed, failed }, warning?, lastRun? }` (`warning`: the sheet's; `lastRun`: of an approved add-on, once this version ran); `checking`/`failed` (with the first failure in `why`) are an add-on's tests and trial (a proposal expires after 7 days). `approved` is told from `expired` by this server: it remembers each proposal's connector and digest, and a proposal the connector has forgotten is `approved` when that connector is installed with that digest, `rejected` when the owner rejected it here, else `expired`. At most 10 proposals an hour (429 `rate_limited`) |
| `GET /internal/connectors` | | `[{ id, title, on, lastRun, addon?: { folder, lastRun } }]`: never a secret, a summary or what a connector fetched |
| `GET /internal/connections` | | `{ connectors, signedIn: [{ title, usedFor }], offered: [{ title, blurb, on, detail, link }] }`: the list above, the connections of Settings ▸ Connections with the link that opens each in the apps, and the storage services the server itself is signed in to (its backups). Names only: never an account, a place or a key |
| `POST /internal/connections/check` | `{ url }` (https) | `{ signIn: "yes" \| "refused" \| "token" \| "unknown", why }`: whether this MCP server lets Suslik sign in, asked before the owner is. The same check runs before an approval to add one is shown; a `refused` one is denied with a line in the chat instead of a card |

There is no approve, turn-on or delete route on that listener (it answers 404): the secret of a token connector is
given to the app, not to the assistant.

**Add-ons' messages.** An add-on whose outputs include `message` leaves at most 3 a run (12 a day) on the connector
service; every minute this server takes them (`POST /v1/connectors/addon-messages` on the connector, once each) and puts
each in the Inbox as "From your add-on <title>" (`kind: "addon"`, target Settings ▸ Connections). Links whose host is
not one of the add-on's own are replaced by "[link removed]" before they get here. They never go into a chat.

**The assistant's check.** The same answer (`runs`) says how each add-on's last run went and which version ran. For an
add-on the assistant proposed here, this server then sends one message into the chat it was proposed in, as the owner's
messages are sent, starting with "Suslik: the add-on …": once for each version, after its first good run, and at most once
a day while its runs fail (`checkAddons` in src/connectors.js). The assistant checks the notes and answers there. The apps
need nothing for it.

### Add your add-on (a chat that makes one)

"Add your add-on" on the Add-ons screen opens a new chat in which the owner describes what he wants and the bot makes
it (src/addon-chat.js).

| Route | Body | Answer |
|---|---|---|
| `POST /api/v1/addons/chat` | none | `Chat` (as `POST /api/v1/chats` answers) with `chatId` (the same number as `id`). Owner only (403 for anyone else). Each call makes a new chat; send `Idempotency-Key` so a retried tap gets the same one |

The chat is named "New add-on" (his own name replaces it) and starts with one Suslik message, already read:
"Hey! Describe what you want, and I'll make it an add-on: maybe a new connection, maybe a new function." It is in
`GET /api/v1/chats` at once and a `chat` event goes to his devices. Open it by `chatId` and let him write; the apps never
hold the greeting text themselves. With his first message the bot is told, unseen, that the chat came from "Add your
add-on" and that his message is an add-on request: it uses the `addons` skill (a function that runs on its own) or the
`connectors` skill (a new connection), and the result is the usual proposal he approves in the app (above).

### Extensions (every service in one shape)

Every service is an extension: one description (`connectors/catalog/<id>/connector.json`, his own in
`MYBOT_STATE_DIR/connectors/<id>/`) with facets. The apps draw one row and one sheet per **kind**, never per service.
Same rules as Connections: owner only (another account 403 `owner_only`), signed out 401, without the connector 501
`not_enabled`. `GET /api/v1/connect` gains four fields, **absent when the connector service is older** (then use the
old fields above):

```
GET /api/v1/connect → { …the old fields…, extensions: [Extension], accounts: [Account], destinations: [Destination], backup: BackupSummary }
Extension = {
  id, title, blurb, icon: { sf, material } | null,
  reads?: text,                                 // one line: what it can read or do; only when its description has one
  link?: { title, url },                        // a page that helps set it up (https only); only when its description has one
  source: "builtin" | "custom",                 // custom: the owner's own (my-…)
  account: id | null,                           // the Account whose sign-in it uses
  order: int | null, facets: [facet],           // connectors/schema.json $defs.facet; nothing says where a facet runs
  state: "off" | "needs_keys" | "needs_signin" | "connecting" | "connected" | "running" | "late" | "failed" | "unavailable",
  detail, on: bool,                             // connecting: a switch or a sign-in is under way (poll the state)
  needs: [{ key, label }],                      // keys it still needs: "Needs: …" rows that open Secrets
  signin: { ways: [Way], login: Login | null },
  accounts: [{ label, name }],                  // what it is signed in as; DELETE …/accounts/:label removes one
  stores: [{ what, sealed: bool }],             // "What Suslik keeps": never where
  runs: [{ id, role: role | null,
           lastRun: { at, ok, state, reason: text | null, result: { count: int | null, unit } | null } | null,   // RunEnd; result
                                                // when it said what it did (count null: asked for now, did not say)
           running: { since: epoch } | null,    // it runs now, since then
           now: Outcome | null,                 // the last run asked for now (POST …/run/:run), until the server restarts
           next: epoch | null }],
  memory: { source, on, episodes, ready } | null,
  backup: { on, schedule, last: { at, ok } | null, destinations: [id] } | null,
  settings: [{ key, label, type, value }],      // instance.env settings it declares
  actions: ["signin" | "on" | "off" | "<role>-now"],
  summary?: Summary }                           // GET …/ext/:id only (as for proposals)
Way = { kind: authKind, label, steps: [text], fields: [Field],
  keys?: [KEY],                                 // keys only: the names of the keys it declares (never a value)
  client?: "owner" | "rclone",                  // oauth2 only. owner: the guided setup of the owner's own client, then a sign-in per
                                                // account; rclone: the answer comes to this device (Login.catch)
  checks?: [{ name, label }],                   // oauth2 only: its setup checks, in order; draw `label`, POST …/signin/setup/:name
  url?: https-url, cookie?: name }              // embedded-web only: the page its web view opens and the cookie it waits for (a sign-in parameter, not where anything runs)
Field = { name, label, secret, placeholder, pattern, hint }
Login = { kind, state: "open_url" | "input" | "qr" | "done", detail, fields: [Field],
  url?,                                         // open_url: open it
  qr?: { size, rows: ["0101…"] },               // qr: the code's modules, row by row, "1" dark, size × size; no quiet zone (draw 4 white modules round it)
  catch?: ["http://localhost:53682/", "http://127.0.0.1:53682/"], // open_url with client "rclone": listen there (loopback, both
                                                // addresses) while it waits, as for a CopyLogin; send what came as `input`
  link?,                                        // qr: the code's own text (such as chat://login?token=…), to open on the device the service runs on
  input?: { name, label, secret } }             // input, device-link: the one thing it asks (send { values: { name: text } }); a form asks its fields
Account = { id, title, state, accounts: [{ label }], extensions: [id] }      // a shared sign-in (kind account)
Destination = { id, title, blurb, icon, state }                             // where backups go: all "off" until step 2
BackupSummary = { keyExported: bool, offServer: bool,   // keyExported: always false (older apps); see keyConfirmed
  last: { at, ok, result: "ok" | "partial" | "failed" } | null,   // partial: backed up without a fresh graph snapshot (busy)
  verified: { at, snapshotAt } | null,          // the newest snapshot a restore test proved (backup-verified.json)
  problem: null | "not_set_up" | "failed" | "restore_failed" | "not_verified" | "out_of_date" | "unknown",
  vaultKey: { state: "ok" | "lost" | "unknown", lostAt: epoch | null, inBackup: bool | null, exported: bool },
  // the Backups page (scripts/backup_page.py); an older server sends none of these: nothing is offered
  restore: { at: epoch | null, ok } | null,     // the last restore test; null: none recorded (not "none run")
  mirror: { state: null | "ok" | "new" | "refused" | "unchecked", lastOk: epoch | null, lastFailed: bool } | null,  // null: no second copy
  running: { since: epoch | null } | null,      // a backup or its restore test is under way
  canBackUpNow: bool, backUpNowAfter: epoch | null,   // POST /api/v1/connect/backup/now; one start an hour
  canConfirmKey: bool, keyProblem: null | "no_key" | "unreadable" | "not_text",
  keyConfirmed: bool, keyConfirmedAt: epoch | null,   // confirmed for the key in use now; a new key resets it
  destination: null | { kind: "disk" } | { kind: "remote", label? }   // "Where backups go": null nowhere (backups off), disk: this server's own disk;
             // a hand-made rclone remote is described from its section (never a key): S3 -> s3, a Storage Box -> storagebox,
             // others -> remote with a label ("Dropbox", "An SFTP server (host)"), or no label when nothing is known
             | { kind: "s3", provider: "hetzner" | "digitalocean" | "aws" | "other", host, bucket }    // remote: set up by hand
             | { kind: "storagebox", host },                // a Hetzner Storage Box the setup page made (sftp)
  canChangeDestination: bool,                         // the signed change backup.destination is taken (an older server: neither field)
  // the copies, the owner's own add-ons (scripts/copies_page.py); an older server or the old layout sends none of these
  copies?: [Copy], canAddCopy?: bool, copyKinds?: [{ kind: "dropbox" | "drive", title }] }
Copy = { id: "my-copy-<kind>[-n]", kind, title, label,  // label: "Second copy: Dropbox", by its place in the list
  place, account: text | null,                  // place in words ("Dropbox ▸ Suslik backup copy"); account in full (his own)
  madeBy: "assistant" | "app" | "adopted",      // adopted: it was BACKUP_MIRROR (scripts/backup_copies.py adopt)
  state: "needs_signin" | "signing_in" | "checking" | "ready" | "refused" | "on" | "failed" | "paused",
  detail,                                       // one plain sentence for the state; show it whole
  lastRun: { at, ok } | null, lastOk: epoch | null, running: { since } | null, copyNowAfter: epoch | null,
  signin: { login: CopyLogin | null } | null,   // null: nothing to sign in to
  head: text | null,                            // ready: what backup.copy.on signs
  grant: text | null,                           // what rclone gets at the place: say it before the sign-in starts
  actions: ["signin" | "on" | "now" | "pause" | "resume" | "remove"],   // remove: the add-on's connector.delete
  signed: ["on" | "pause"] }
CopyLogin = { kind: "oauth2", state: "open_url", detail, url,   // the provider's consent page
  catch: ["http://localhost:53682/", "http://127.0.0.1:53682/"], // listen there (loopback, both addresses) while it waits
  input: { name: "redirect", label, secret: true } }             // else he pastes the address the browser shows
// problem is what the apps say first; "unknown" (an older connector) is never shown as "no problem".
// vaultKey "lost": the key that opens saved logins is gone or was replaced (scripts/server_proof.py)
```

A sign-in kind is drawn from its `Way`: `keys` (Fireflies, Flight prices) as "Needs: …" rows from `keys` that open
Secrets, never with a "signin" action; `oauth2` with `client: "owner"` as the guided setup whose steps are `steps`
and `checks`; `device-link` as `login.qr` and `login.link`, then `login.input`. `connectors/catalog.json` (the apps'
first paint) is every extension with nothing set and nothing on: `state: "off"`, `on: false`, and `needs` lists every
key it declares (none is set there); `needs_keys` is a live state only (on, but missing a key).

The exact shape, strict (no other field), is `tests/fixtures/extensions/api/extension.schema.json`, with examples of
each sign-in state in `tests/fixtures/extensions/api/logins.json`; the server's tests and this server's tests check
every answer against it, and the apps copy it. The enums are the schema's
(`connectors/schema.json` `$defs`). No answer holds a secret, a key's value or a store path; a setting's own value is shown to the owner, even when it is a path.

| Endpoint | Body | Answer |
|---|---|---|
| `GET /api/v1/connect/ext/:id` | | `Extension` with `summary` (an Account's id too). `Cache-Control: no-store`, like every route here |
| `POST /api/v1/connect/backup/now` | `{}` | 202 `{ started: true, since }`: a backup-only run started (no prune, no restore test: the nightly run does those). 409 `not_set_up` or `running`, 429 `too_soon` with `Retry-After` (one start an hour), 501 `not_enabled` on the old layout. The result shows in `BackupSummary.last` when the run records it; never say it finished |
| (adding a copy) | | a copy is an add-on: `POST /api/v1/connect/proposals` with the `backup-copy` recipe's description (docs: connectors.md "Recipes"), approved on the add-on sheet; pausing is the signed `backup.copy.pause` (not the add-on's unsigned off: it lowers protection), removing the add-on's signed `connector.delete`. The routes below are the copy's setup |
| `POST /api/v1/connect/backup/copies/:id/signin` | `{}` | `Copy` with `signin.login`. Open `url`; before that bind 53682 on 127.0.0.1 and ::1 (when it can't: don't start, say another app holds the port). The request that arrives there (`GET /?state=…&code=…`) is answered with a short "Go back to Suslik" page and sent as `…/signin/input`. 409 `wrong_state` for a copy that is or was on |
| `POST /api/v1/connect/backup/copies/:id/signin/input` | `{ values: { redirect: "<the full address>" } }` | `Copy` (`checking`; poll `GET …/copies/:id` until `ready`, `refused` or `needs_signin` with why). 400 `bad_redirect`, `stale` (another sign-in's), `denied` (he didn't allow it), 409 `wrong_state` |
| `DELETE /api/v1/connect/backup/copies/:id/signin` | | `Copy`: the waiting sign-in stops |
| `GET /api/v1/connect/backup/copies/:id` | | `Copy` |
| `PUT /api/v1/connect/backup/copies/:id` | `{ folder }` (before it is on) or `{ on: true }` (resume a paused one) | `Copy`. `on: true` for one that is not paused is 400 `signed_required` (the signed `backup.copy.on`) |
| `POST /api/v1/connect/backup/copies/:id/now` | `{}` | 202 `{ started, since }`. 409 `off`, `running` (a backup or another copy), 429 `too_soon` with `Retry-After` |
| `PUT /api/v1/connect/ext/:id` | one of `{ on }`, `{ memory: { on } }`, `{ settings: { KEY: text } }`, `{ backup: {…} }` | `Extension`. Unsigned: `on: false`; `on: true` for a catalog extension; memory; settings the extension itself declares (400 `not_its_setting` for any other key, 400 `bad_value` when the value is not of its type). `on: true` for one of his own is 400 `signed_required` (the signed `connector.on`). A switch that goes through MODULES answers at once with `state: "connecting"`; poll. One whose on-state is its sign-in or its keys answers 400. `backup` is 501 `not_enabled` until backups are extensions (step 2) |
| `POST /api/v1/connect/ext/:id/signin` | `{ way: authKind, values?: { name: text }, label? }` | `Extension`, with `signin.login` while it waits (`open_url` for `oauth2`: this server adds the device and its callback; 400 `no_callback` without a public https name). A kind not built yet (`device-link`, `embedded-web`, `oauth2` with the owner's own client) is 501 `not_enabled`; `keys` is 400 (set them in Secrets) |
| `GET /api/v1/connect/ext/:id/signin` | | `{ ways, login }`. `Cache-Control: no-store` |
| `DELETE /api/v1/connect/ext/:id/signin` | | `{ ways, login: null }`: the waiting sign-in is stopped; what is signed in stays |
| `POST /api/v1/connect/ext/:id/signin/input` | `{ values: { name: text } }` | `Extension`: what the sign-in waits for (the emailed code). 409 `wrong_state` when nothing waits |
| `POST /api/v1/connect/ext/:id/signin/setup/:check` | `{}` | an owner client's setup check: `{ ok, ...Outcome }`, the check's own answer (`ok` is `state == "done"`; `reason` says what to fix). 502 when the check gave no answer; 501 `not_enabled` until the Google migration, 400 for a kind without one |
| `DELETE /api/v1/connect/ext/:id/accounts/:label` | | `Extension`. 404 for a label it does not list; his own are deleted with the signed `connector.delete` |
| `POST /api/v1/connect/ext/:id/run/:run` | `{}` | `{ ok: true, ...Outcome }` (queued, since now): the run's job starts now ("Copy now"); the next runs follow its schedule. Follow it in the row's `runs[].now` to done with its result or failed with why. 409 when the extension is off, 400 for its sign-in run |

Values (a token, a password, a code, a setting) pass through once and are never logged or answered back.

A 501 `not_enabled` from `…/ext/:id/signin` (and its `input`, `setup`) means **this sign-in kind is not built yet** on this
server, not that Connections is off: show it on that sign-in block only and keep the page. Only a 501 from
`GET /api/v1/connect` itself means there is no connector.

A service that is shown before it moves has a read-only row: `actions` is empty, and `state` and `detail` say what is
known (`on` alone does not). `connected` means that an account is linked to its connection, not that its sign-in works
or gave access. Only `GET …/ext/:id` answers with the row. Nothing can be changed for that id: a request that the
gateway itself refuses gets its usual 4xx, and any other is 501 `not_enabled`. `off` means that its module is off, so
its own schedule is turned off. It doesn't mean that runs can't start, for example from Memory's `backup-now`, or that
other features can't use its data or a linked account. A run that was already due can still start after any random
delay, and one already running can finish. Its sign-in is with its connection. So is a switch that it shares with
other services, which may not be able to turn off this one alone. Apps must show the whole `detail` beside `state`. It
is shown on the standard layout only.

### Google setup (the guided wizard)

> Stays available and in use even when `GET /api/v1/connect` has `extensions`, like Google's connection above, until
> apps can show every state of its sign-in on the newer routes.

What a new owner does once, in the apps instead of docs/modules/google.md: make his own Google OAuth client, give it
to the server, link accounts, check them. Same rules as Connections (owner only, 501 without the connector,
`Cache-Control: no-store`). The server computes everything the wizard shows from what it keeps, so `GET …/setup`
answers at once; only `…/redirects` and `…/check` ask Google (a few seconds).

```
GET /api/v1/connect/google/setup →
GoogleSetup = {
  path: "personal" | "external" | "",      // how the client was set up ("" before, or set in Settings ▸ Secrets)
  paths: { personal: [step], external: [step] },
                                           // personal: ["personal","apis","link","check"]  one account
                                           // external: ["project","consent","publish","client","apis","link","check"]
                                           // personal and client: make the client and give it to the server
                                           // apis counts as done once an account is linked (only the check can see the APIs)
  done: { <step>: bool }, next: { personal: step, external: step },   // where each way through opens
  finished: bool,                          // client set, an account linked, a passing check newer than the newest link
  via: "server" | "app",                   // who gets Google's answer to "Link account" (below)
  clientType: "web" | "desktop",           // what to choose when creating the client
  redirectUris: [{ uri, required, state: "ok" | "missing" | "unknown" }],
                                           // via server: this server's callback (required) and the terminal flow's
                                           // http://localhost:8765/ (optional); via app: [] (a desktop client has none)
  links: { personal, project, apis, consent, publish, client, clients, permissions },
                                           // Google Cloud pages to open (with ?project=<number> once the client is known)
  client: { set, project, type, path, checkedAt },   // project: the number in the client ID; never the ID or secret
  accounts: [{ label, email, parts: ["gmail"|"calendar"|"contacts"] | null, actions, triage, drive: "full"|"read"|null, linkedAt, expiresAt }],
                                           // parts: what Google granted (null: linked before the server kept it);
                                           // expiresAt > 0: linked while the app was in Testing (Google ends it then)
  testing: bool,                           // some account has expiresAt
  check: { at, ok, accounts: [{ label, email, token: { ok, message },
           apis: { gmail|calendar|contacts: { state: "ok"|"disabled"|"no_scope"|"failed"|"skipped", count, message?, fixUrl? } } }] } | null,
                                           // count: mails in the mailbox, calendars, contacts; fixUrl: the console page that turns a disabled API on
  login: Login | null,                     // the Google sign-in running now (Connections)
  labelPattern }
```

| Endpoint | Body | Answer |
|---|---|---|
| `GET /api/v1/connect/google/setup` | | `GoogleSetup` |
| `POST /api/v1/connect/google/redirects` | `{}` | `GoogleSetup`, after asking Google which `redirectUris` the client has |
| `POST /api/v1/connect/google/check` | `{}` | `GoogleSetup` with a fresh `check` |
| `POST /api/v1/connect/google/login` | `{ label, via: "server", parts?, actions?, triage?, drive? }` | `Login` (`open_url`) |
| `GET /api/v1/connect/google/callback` | public: Google's `?state&code` or `?state&error` | an HTML page "go back to Suslik" (`suslik://settings/google-setup`) |
| `GET /api/v1/connect/google/from-setup` | public: `?t` (a one-time setup link, src/setup-links.js) `&parts` (`gmail,calendar,contacts`, optional) | the setup page's "Sign in with Google": starts "Link account" (account `personal`) with this server's callback and redirects (302) to Google's consent. The link comes from the setup status (`result.connect_links.google`, minted by `suslik-admin setup-link`), works for an hour and is spent once Google's page is ready; a spent, unknown or refused link gets an HTML page that names the app's Google page. The query is never logged |

- **The client** is a signed change (Secrets above), one confirmation for both halves:
  `op: "google.client", args: { clientId, clientSecret, type?: "web"|"desktop", path?: "personal"|"external" }`.
  The connector asks Google's token endpoint whether the ID and the secret belong together before saving
  (`ok: false` with "Google does not know this client ID" / "this secret is not the client's secret"), then which
  redirect addresses the client has. The values pass once; never logged or answered. The apps read both from the
  pasted text or from the JSON file Google offers when the client is made (`{"web"|"installed": {client_id,
  client_secret, redirect_uris}}`).
- **Link account** with `via: "server"`: Google sends the browser to this server's callback, which hands `state` and
  `code` to the connector (the PKCE verifier never leaves it) and shows a page with a button back to the app; the app
  polls `GET …/google/login` as before. A new label with no permission fields requests all services,
  including full Drive, drafts, events and mail management. Any explicit selection overrides that default.
  `drive: true` requests full Drive and omission preserves existing Drive access. `parts` (default all three) and `actions` / `triage` choose the scopes as
  docs/modules/google.md says; Google's page may still let him untick some, and `accounts[].parts` says what was
  granted. `via: "server"` needs `via == "server"` in the setup (else 400 `no_callback`): this server has a public
  https name (`SUSLIK_PUBLIC_ORIGIN`). Otherwise link with the device's loopback address as in Connections.
- **The check** refreshes each account's token and makes one read per linked part: Gmail's profile
  (`messagesTotal`), the calendar list, the contacts (`totalPeople`). A disabled API is `disabled` with `fixUrl`; a
  token Google ended (access removed, the 7-day Testing limit) is `token.ok: false`. Linking an account again asks exactly what is sent, so the
  Google page adds an access (Calendar, Contacts, Gmail read, drafts and events) by linking again with it ticked and
  removes one by linking again without it. An account with full Drive keeps it unless `drive: false`; Drive can also be
  added with the Google Drive row's Allow with Google and removed with its account's Remove
  (`DELETE /api/v1/connect/ext/google-drive/accounts/:label`).

## Uploading a recording

`POST /api/v1/meetings/v1/uploads` (owner only) starts a resumable upload, tus 1.0.0; the chunks go with `PATCH` to the
`Location` it answers (`meetings/server/app/resumable.py`). `Upload-Metadata` holds `key base64(value)` pairs:

| Key | |
|---|---|
| `sha256` | required: the file's SHA-256, 64 hex characters. It is the upload's id, so sending a file again never makes a second meeting |
| `filename` | required, with the file's extension: m4a, mp3, wav, ogg, oga, opus, aac, amr, 3gp, flac, webm, mp4, wma or caf; anything else is `415`. A CAF is kept as .m4a |
| `recorded_at` | ISO-8601 with the device's UTC offset (`2026-12-17T14:30:20+01:00`): when the recording ended, or when it **started** if `channels` is sent. A date in the file name is its local start. With a time in UTC (`…Z`) the zone is worked out from the name's local time |
| `source_sha256` | the original's SHA-256 when the app shrank the file before sending it |
| `title` | optional: what to call the meeting until its summary gives it a title, and if the summary fails ("Zoom call"). One line of text: white space is collapsed, control and invisible characters are dropped, and it is cut to 120 characters. Recording objects carry it as `title` |
| `channels` | optional: `me,them` says that this is a call recording with the owner's microphone on the left channel and the call's sound on the right. The left is then the owner, and only the voices on the right are told apart. The other side's echo in the microphone (a call on speakers) is not taken for the owner. If one channel is silent or the file is not stereo, the speakers are told apart by voice, as in any recording. Without the key nothing is concluded from a file being stereo; any other value is ignored |

An app that sends neither `title` nor `channels` gets what it always got, and an older server ignores both.

A call recorded while Live listened makes one meeting, whichever arrives first: the recording is listed, with
`merged_live` and the Live notes in its detail. They are the same call when the recording covers at least half of what
Live heard, from its first word to its last (`meetings/server/app/merge.py`).

## Naming a voice (progress)

The meetings service is reached at `/api/v1/meetings/<its path>` (owner only). Its recording objects (`GET /api/v1/meetings/v1/recordings`, `…/recordings/<id>`, `…/<id>/detail`) carry an
optional `emoji`: one emoji for what the meeting was about, chosen by the model that writes the summary (meetings
summarised earlier get it later, from a background batch); the apps show 🎙 when it is absent. Its times carry their UTC offset ("2026-10-10T15:30:00-04:00", the wall-clock time where the meeting was): a recording's `meeting_start`, a voice's `last_seen` (`GET …/v1/voices`, `…/voices/<id>`) and a match's recording `date`; one not dated yet comes without one. Show them in the device's zone. Naming is a task there: the apps call
`POST /api/v1/meetings/v1/recordings/<id>/speakers/<n>/name?async=true` (`{name, person_id?}`; also
`/v1/voices/<id>/name`, `…/speakers/<n>/not`, `/v1/voices/<id>/not|merge`, all with `?async=true`), which answers
**202** with a task at once, and follow it at `GET /api/v1/meetings/v1/voices/tasks/<task id>` (404 once the meetings service
has forgotten it: it restarted, or an hour passed) or `GET /api/v1/meetings/v1/voices/tasks` (recent ones, newest first;
what an app reads on start to pick up a naming still running). The task (`meetings/server/app/voice_tasks.py`):

```
{ id: "vt-…", kind: name|not|merge|split, voice, name, status: running|done|failed, error,
  steps: [{ key: saving|learning|searching|relabelling, state: pending|running|done|skipped|failed, done, total }],
  matches: [{ id, label, named, owner, score, state: suggested|merged, meetings, recordings: [{id, title, date}] }],
                     // date: the meeting's start with its UTC offset ("2026-10-10T15:30:00-04:00"), newest first
  result,            // the synchronous answer once done: {speaker, person, name, relabelled} for a speaker
  asked }            // added by the gateway, see below
```

Steps: saving the answer; learning the voiceprint from its N samples; searching every other voice (k of N voices
compared; close ones become `matches` with `state: "suggested"`, never applied; anonymous voices the meetings service merged into
this one on its own come first as `state: "merged"`); relabelling the notes/PDFs of K meetings (k of K). In practice a
naming takes 6–30 s (2026-11: ~300 voices compared, 1–3 meetings relabelled). Nothing is cancellable; to undo a
speaker naming, ask `…/speakers/<n>/not?async=true {person: <result.person>}` (that speaker is not that person).

`asked` is added by the gateway to every task it saw being asked (kept two hours, in memory):
`{ action: name|not|merge, recording, speaker, voice, person, name, at }` — the meeting and speaker named (null for a
voice-wide change, whose voice id is in `voice`), the person picked (`person_id`, `person` or `into` of the request),
the name typed. The task's own `voice` can change as the meetings service merges voices; `asked` does not, so an app that
restarts mid-way still knows which row it was naming. No WebSocket event: the apps poll the task (about once a second
while one is running).

A recording object that failed (`status: "failed"`) or waits to be tried again (`"retry"`) carries `reason`: why,
in plain words from the real failure ("No speech was heard in this recording."), to show as it is; null otherwise.
Its `error` is the raw error, for the server's log: never show it.

## Updates (Settings ▸ Updates)

`GET /api/v1/updates` (owner only: another account 403 `owner_only`; `Cache-Control: no-store`): which release this
server runs, the newest published one, what changed in between, when it last looked, and the newest app builds it
offers. Read only: nothing here updates anything.

```
GET /api/v1/updates → { server: Server | null, serverProblem: null | "not_reported" | "unreachable",
  channel: "stable" | "upstream" | null,        // which releases this server and its apps take (docs/UPDATES.md
                                                // "Channels"); null: an older server, show no channel row
  apps: { android: AppBuild | null, mac: AppBuild | null }, appProblems: { android: Problem, mac: Problem },
  devices: [Device] }                           // every signed-in device of this account; [] from none
// serverProblem: why server is null. not_reported: this server does not report updates (no connector, or an older
// one); unreachable: it does, but did not answer now (say "can't check right now", not "doesn't report updates").
// Problem: null | "check_failed": the last check of that app's GitHub releases failed, so its build may be old (the
// reason is in the server's log). Also in AppBuild.problem when there is a build.
Server = { running: "v1.2.0" | "untagged",      // the release the checkout is at, read live (right just after an update)
  commit: "6e67cf4" | null,                     // its commit: always a public one (local changes are never commits)
  latest: "v1.3.0" | null,                      // the newest published release; null before the first check or release
  newer: bool,                                  // latest is newer than running
  checkedAt: epoch | null,                      // the last daily check (update-check job)
  problem: null | "never_checked" | "check_failed",   // check_failed: it failed, or has not run for three days;
                                                // null when the releases are merely private/unpublished (404) or offline
  changes: [Release],                           // the releases after running up to latest, newest first; [] when up to date
  current: Release | null,                      // what the running release brought
  whatsNew: { since: "v1.2.0" | null,           // the release under the running build (null: none, the last 14 days)
    days: [{ date: "YYYY-MM-DD", items: [text] }] },   // "What's new in this build": the `Changelog:` lines of the
                                                // commits since `since`, newest day and line first; [] for a release
  updateNow: { available: false, detail: text },     // not built yet: show detail
  local: Local | null }                         // this server's own code changes; null: an older server, say nothing
Local = { changes: [{ id: "01-gmail-retry", title: text, reason: text,  // in their order (docs/UPDATES.md "Your own changes")
    state: "applied" | "retired" | "blocked" | "reworked" | "dropped",   // applied: runs; retired: the release has it
                                                // now; blocked: holds the update back; reworked: its reworked version for
                                                // the waiting release is kept, so the update can go ahead (it runs as
                                                // before until then); dropped: left out at the next update
    detail: text | null, date: "YYYY-MM-DD" | null }],     // retired: when; else when it was made
  waiting: { release: "v1.4.0", patch: id, detail: text,          // an update a change holds back
             rework: { state: "asked" | "ready", at: epoch | null } | null } | null,
                                                // rework: he asked for one (at: when; null for one asked before the
                                                // server kept the time). asked: the assistant works on it in its chat
                                                // "Rework: <title>" and he approves what it proposes; ready: the reworked
                                                // version is kept, the update can go ahead (the change reads reworked,
                                                // never blocked, and the update waits for nothing). The server keeps it, so every
                                                // device shows the same; a new release that waits starts with none
  drift: bool }                                 // code changed outside the list (health is red): say so in one line

PUT /api/v1/updates/channel { channel: "stable" | "upstream" }   (owner only)
  → 200 { channel }   the server's channel now; its app builds follow at the next check (minutes)
  400 bad_channel, 403 owner_only, 503 connector_unreachable (no connector, or an older one); 404: an older server
  stable: the tested releases (GitHub full releases); upstream: every build of main (GitHub pre-releases)

POST /api/v1/updates/local/<id> { action: "drop" | "rework" }   (owner only)
  drop   → 200 { ok }   update without this change: it stays until the next update, then it is left out
  rework → 202 { ok, rework }   (rework as in `waiting`, now "asked") a new chat "Rework: <title>" asks the assistant to rework it for the waiting release; its
                        proposal is approved like any other (self-admin), then used at the update
  404 not_found, 409 not_blocked (only the change that holds an update back), 400 bad_action, 403 owner_only
Release = { version: "v1.3.0", date: "YYYY-MM-DD" | null, new: [text], fixed: [text], security: [text] }
AppBuild = { version, build?: int, publishedAt: iso | null, problem: Problem,   // from /app/version.json and /app/mac/builds.json
  releases: [{ version, build: int | null, publishedAt: iso | null, date: "YYYY-MM-DD" | null, notes: [text] }] }   // newest first, up to 10:
                                                // what each published build brought (the installed and the offered one)
```

```
Device = { id, name, platform: "mac" | "android" | "ios" | null,   // from its diagnostics report; null: not reported
  self: bool,                                   // the device asking: its own app shows the warning about itself
  version: "2.1.135" | null, build: int | null, reportedAt: epoch | null,   // what it last reported (devices/diagnostics)
  latest: "2.1.172" | null,                     // the newest published release of its app; null: not tracked (iPhone)
  behind: int,                                  // published releases newer than its version (0: current)
  behindSince: epoch | null,                    // when the oldest of those was published
  state: "current" | "behind" | "stuck" | "unknown",
  update: { checkedAt: epoch | null, problem: text | null, pending: bool | null, available: text | null } | null }
                                                // what the app said about its own update check (its `updates` section)
```

`state` is judged on the device's own last report (src/update-health.js): `stuck` when, at the time it reported, more
than 2 newer releases were out or the oldest newer one had been out for more than 24 hours; `behind` when a newer
release exists but that is not so (it may not have been seen since); `unknown` without a version or for an app whose
releases this server does not track. Show `stuck` as a warning ("34 versions behind", never the word "stuck"), and
`behind` as a plain "update available". A stuck device is also said once in the Inbox (kind `health`, target
`suslik://settings/updates`, one item per device and version); the item is dismissed when the device catches up.
Apps send their own check as the `updates` section of `POST /api/v1/devices/diagnostics`: `{ checkedAt, problem,
pending, available }`, flat (numbers, booleans, strings of up to 200 characters).

A build's notes come with its GitHub release: `notes` (a JSON array of text) in the release's `update.json` (Android)
or `sparkle.json` (Mac), the `Changelog:` lines of the app's commits since its previous tag; up to 40 lines of 300
characters. Notes that are missing or malformed are an empty list and never stop a build being served.
A build has one date: `publishedAt`, when its GitHub release was published (the same as the offered build's own
`publishedAt`), never the day this server downloaded it; `date` is its UTC day, kept for older apps. Show
`publishedAt` in the device's zone; null when not known.

`server` is null when this server has no connector or an older one: say "This server doesn't report updates yet" and
still show the app's own version. A 404 for the route itself means an older server; say the same. The lines are the
change log people read (scripts/changelog.py): plain sentences, never a PR number or an internal name.

## Google push (FCM)

A device that has registered an FCM token and has no open `/api/v1/events` socket gets a
high-priority, data-only push with **no message content**: `data = { kind, chatId, messageId? }`
(all strings), where `kind` is `message` (a finished bot reply), `read` (read on another device)
or `deleted` (chat deleted). The app then fetches what it needs over HTTPS. Tokens Google
reports as unregistered are deleted. The server key lives in `SUSLIK_FCM_DIR` (a service-account
JSON file); without it push is off and apps keep their own background connection.

## Apple push (APNs, iPhone)

The same events reach an iPhone that registered with `PUT /api/v1/push/apns`, straight from the gateway to Apple
(token auth, HTTP/2), with the same rule: **no message content**. iOS wakes an app reliably only for a visible alert,
so:

- `message`: an alert with fixed words, `{ aps: { alert: { title: "Suslik", body: "New reply" }, sound, "thread-id":
  "chat-<chatId>", category: "suslik.reply" }, kind, chatId, messageId }`, collapsed per chat (`apns-collapse-id`).
  The app opens the chat on a tap; the category's Reply and Mark as Read actions use the normal HTTPS API.
- `test`: an alert "Test notification: Apple push works" (`suslik-admin notify-test <device>`).
- `read`, `deleted`, `inbox`: a background push (`content-available: 1`, priority 5) with the same keys as Google's;
  the app clears that chat's delivered notifications.

Apple's 410 and `BadDeviceToken`/`DeviceTokenNotForTopic` drop the token; an expired provider token is renewed once;
429 and 5xx are retried. Configuration: `SUSLIK_APNS_KEY_FILE` (the `.p8`), `SUSLIK_APNS_KEY_ID`,
`SUSLIK_APNS_TEAM_ID`, optional `SUSLIK_APNS_TOPIC` (default `me.jagajaga.suslik.ios`) and `SUSLIK_APNS_SANDBOX=1`
(Xcode builds). Anything missing: Apple push is off (`apns: false`) and the gateway logs why once at start.

## Events (WebSocket, server → app)

`{type:"hello", connected}` · `{type:"chat", chat}` · `{type:"chat.deleted", chatId}` ·
`{type:"message", message}` (new or changed, repeated while streaming) ·
`{type:"typing", chatId, active}` · `{type:"status", connected}` (bot reachability) ·
`{type:"activity", activity}` (thinking steps, below) · `{type:"background", background}` (background work, below) ·
`{type:"pins", chatIds}` (the whole pinned order after any pin, unpin or reorder; the `chat` events of the chats that
changed come first) · `{type:"favourite", chatId, messageId, favourite, favouritedAt, entry?}` (a star given or taken;
`entry` is the `GET /api/v1/favourites` item when given) · `{type:"draft", draft}` (a chat's draft set or cleared, to
every device of the account, the one that typed it included: compare `updatedAt`) · `{type:"tidy", groups, recent, computedAt, computing}`
(the [Tidy up](#tidy-up-similar-chats) view, whenever it changes) · `{type:"drafts", drafts}` (sent once
on every connect, after the other snapshots: the `GET /api/v1/drafts` list). After (re)connecting an app reads `GET /api/v1/chats` (with
`pinOrder`) and `GET /api/v1/favourites`: that is the snapshot the events then keep current.

The server pings every socket every 30 s (WebSocket ping frames) and drops one that has not answered the previous ping;
a device without a socket counts as not live (push). Apps should check the other way too: a connection that died
without a close (the device slept, a router forgot it) just goes quiet, so the app pings and reconnects when a pong
takes too long (Android: OkHttp `pingInterval`; Mac: `GatewayClient.Heartbeat`, 15 s, 10 s to answer, and at once on
wake and when the app comes to the front).

### The owner's Mac's local tools (`mcp.*`, both ways)

The owner's sockets only (user 1; other accounts' `mcp.*` messages are ignored). On connect the server sends
`{type:"mcp.hello", server:"suslik-mac"}`; the Mac answers with its tools and repeats the whole list whenever it
changes: `{type:"mcp.tools", servers:[{id, name, tools:[{name, description, inputSchema, annotations?}]}]}` (empty
list = none, e.g. "Local tools off"). A call: `{type:"mcp.call", callId, server, tool, arguments, chat:{id?, title}|null,
timeoutMs}` → `{type:"mcp.result", callId, content:[MCP content: text | image | audio | resource…], isError,
summary?}` on the same socket; `{type:"mcp.cancel", callId}` when the server gave up (timeout). Frames up to
8 MB. The bot reaches these tools as one MCP server (streamable HTTP, `/internal/mcp/mac` on the bot listener, its own
token `keys/mac-tools.token`), tools named `mac_<server>__<tool>`; every call must first be claimed by the
suslik-cards plugin (`POST /internal/mac-tools/claim`, bot token: owner chats, or a requester that is the owner).
What ran is shown under the run's last reply: a message's `localTools: [{server, tool, summary, ok, ms}]`.

### What his memory knows about the names the bot reads

Bot listener, bot token; called by the suslik-cards plugin (`src/known.js`; docs/MEMORY.md "Known by name"). Both answer
`{ok:false}` for a session that is not a chat of the owner's (a group, another person, a scheduled job) and when
graph-tools is away.

- `POST /internal/memory/known` `{sessionKey, text, skip?: [card id]}` → `{ok:true, cards:[{id, line}]}`: the cards
  `text` names (the first 100,000 characters), one line each, without those in `skip`. graph-tools: `POST /memory/known`.
- `POST /internal/memory/now` `{sessionKey}` → `{ok:true, text, ids:[card id]}`: his life these days, for the start of a
  chat. Kept here for 5 minutes, then renewed behind the answer. graph-tools: `GET /memory/now`.

### Thinking steps (`activity`)

While the bot works on a turn, every change sends the run's whole step list (small; at most 40
steps), so the app just replaces what it shows. A socket that connects mid-turn (or up to five
minutes after it ended) gets the current snapshots right after `hello`. Never stored as messages,
never copied to Telegram, never pushed.

```
activity = { chatId, runId, phase: "working"|"answering"|"done", active, startedAt, endedAt, answerAt,
             thoughtMs, messageId, steps: [Step] }          // times in ms since the epoch
Step     = { id, kind, label, summary?, startedAt, endedAt, status: "running"|"done"|"failed" }
kind     = thinking | memory | note | command | browse | agent | wait | tool
```

`phase` is `answering` once the reply text starts (hide the live element), `working` again if the
bot goes back to tools, `done` at the end; then `messageId` is the run's first reply bubble and
`thoughtMs` the time until the answer began ("Thought for N s"). `label` is a short human line
(≤ 64 chars): the bot's own exec title ("Search memory for Greg Hale"), or a friendly name for the
tool ("Searching memory for “…”", "Reading “Person B”", "Reading example.com"). `summary`
(thinking steps only, ≤ 90 chars) is the first sentence of the model's reasoning summary. Labels
are sanitized in `src/activity.js`: no command text, code, tool output, paths (only a note's name),
URLs (only the host), e-mail addresses, tokens or long ids.

Events only go to devices of the account that owns the chat.

### Background work (`background`)

Long work the bot hands to sub-agents (OpenClaw `sessions_spawn`: "it's running, I'll send the file"): each sub-agent
session spawned by a chat's session, or by another such sub-agent (nested helpers belong to the same chat), is one
`Background` item. Every change sends the item's whole snapshot (and its parents'); a socket gets everything running
or finished in the last 24 h right after `hello`, and `GET /api/v1/background` returns the same, so a reopened app
shows running work at once. Items are stored: a finished one stays in `GET /api/v1/chats/:id/background`.

```
Background = { id, chatId, parentId, runId, title, model, modelLabel, thinking,
               status: "running"|"done"|"failed"|"cancelled", startedAt, endedAt, elapsedMs,
               step: { kind, label, summary?, helper? } | null, stepCount, steps: [Step + helper?],
               helpers: [{ id, title, status }], tokens: { total?, output? } | null,
               result: { summary, files: [{ name, fileId? }] } | null, error, canCancel }   // times in ms
```

- Show the items with `parentId: null` (one card per task). A task's `status`, `step`, `steps`, `stepCount` and
  `endedAt` already include its helpers: it is `running` while any helper runs, `step` is the newest running step of
  the task or a helper (`helper` = that helper's title), and `helpers` lists them.
- `title`: the label the bot gave the spawn, else the first line of its task (≤ 60 chars). `model`: OpenClaw's id
  (`claude-fable-5-2`), `modelLabel`: "Fable 5.2"; `thinking`: the thinking level ("high"). Either may be null.
- `elapsedMs` is up to `endedAt` (up to now while running: count on from `startedAt` locally).
- `done`: `result.summary` (≤ 200 chars, the first sentences of what it reported to the bot) and `files` it wrote or
  attached (`fileId` only when the file can be downloaded here; the bot usually sends the file into the chat itself
  afterwards). `failed`: `error`, one line of why. `cancelled`: stopped (`POST …/cancel`, or by the bot).
- `canCancel`: Stop is possible (`POST /api/v1/background/:id/cancel`).
- Step labels are the same sanitized labels as thinking steps. Never sent: the sub-agent's transcript, its prompt,
  tool output, command text, paths or session keys. Nothing of it becomes a chat message, a Telegram post or a push.

Sub-agent runs are found from OpenClaw's `sessions.changed` rows (`spawnedBy`, `label`, `model`, `thinkingLevel`,
`status`, tokens, `lastRunError`) and their live `session.tool`/`agent`/`chat` events (subscribed per sub-agent);
on every (re)connect the gateway reads `sessions.list {activeOnly}` and settles stored running items with
`sessions.describe`. A sub-agent that yielded to wait for its own helpers stays `running` (OpenClaw's row says
`done` until its next turn) until it answers, or 2 minutes after its helpers ended.

OpenClaw's own status lines for a run (text blocks marked `openclawStatusNotice`, e.g. "Thinking level clamped to
medium for … (requested adaptive; preference retained).") are not messages: they are dropped, live and from the
transcript.

## Live meeting assistant (WebSocket `/api/v1/live`)

The owner's Mac during a call, or his Android phone on the table at an in-person meeting (code:
`src/live.js`). The device transcribes on device and sends **text only**;
the gateway keeps the call's transcript, answers his questions through the bot and,
when the call ends, makes a Meetings entry through the meetings service. **Audio is never accepted**: a binary frame, or a JSON
frame carrying something shaped like sound (a list of numbers anywhere, or base64 text under a field no frame defines), is answered with
`live.error {status: 415}` and the socket is closed (1003); frames over 16 KB close it too (1009). Every frame type
lists its fields; any other field is a 400 error frame (the socket stays).

Owner only: another account gets 403 before the upgrade, 401 without a session, 501 when not set up. Pinged every 30 s.
One open session per owner (a new `live.start` ends and saves the open one); 30 starts a day; segments ≤ 20/s per
socket; questions 6/min and 60/h. An open session nobody has spoken in for 45 min is ended and saved
(`SUSLIK_LIVE_IDLE_END_MIN`).

| App → gateway | Fields | Answer |
|---|---|---|
| `live.start` | `id`, `lang?` (`auto`\|`en`\|`ru`\|BCP 47), `mode?` (`call`, default: me/them \| `room`: in person, one microphone), `app?` (≤ 60), `event?` `{title, start, end, location, attendees [{name, email}]}` | `live.started {id, session}`, then `live.context {session, event, people}` |
| `live.resume` | `id`, `session` | `live.started {id, session}` with `session.answers [{id, state, text?, quotes?, error?}]` (the call's questions as the gateway has them now, in memory: none after a gateway restart); then send every unacknowledged segment again |
| `live.segment` | `session`, `seq` (1…, per session), `speaker` `me`\|`them`\|`room` (`room`: everyone at the table, not told apart), `t0`, `t1` (s from the start), `text` (1–2000), `lang?` | `live.ack {seq, seqs}` (`seqs`: each seq stored since the last ack, `seq` the highest; every 250 ms); a resent seq is a no-op |
| `live.lang` | `session`, `lang` | — |
| `live.ask` | `id`, `session`, `question` (1–1000; optional with `action`), `via?` `typed`\|`voice`, `action?` `questions`\|`catchup`\|`summary`\|`actions` (a quick action, below) | `live.answer {id, state: thinking}`, `{state: delta, text}` (the whole text so far), `{state: done, text, quotes [{t, speaker, text}]}` or `{state: error, error}` |
| `live.end` | `id`, `session`, `discard?`, `count?` (how many segments the app made for this session) | `live.ended {id, state: saving, session}`, then `live.ended {id, state: saved\|discarded\|failed, session}`; with `count` and fewer segments stored: `live.error {id, of: "live.end", status: 409, stored}` and the session stays open |
| `live.join` | `id` | `live.joined {id, session \| null, segments [{seq, speaker, t0, t1, text}] (≤ 500, the last), answers [{id, question, via, action?, state, text?, quotes?, error?, at}]}`; from then on the frames below |

**Companion** (`live.join`): another device of the owner (his phone during a call on his Mac) follows his live
sessions. The open one comes in `live.joined` with what was said and asked so far (questions are kept in memory for the
last 20 sessions, 30 each; a gateway restart forgets them). Then, until the socket closes, it gets every session of his
as it happens: `live.opened {session}` (a new start), `live.context {session, event, people}`, `live.transcript {session,
segments [{seq, speaker, t0, t1, text}]}` (each segment once, when stored), `live.lang {session, lang}`, `live.question
{id, session, question, via, action?}` and the `live.answer` frames of every question (with `session`), and `live.ended {state,
session}` however it ended (the app, a new start, the idle sweep). It may ask on the session (`live.ask`): its own
answer comes to it as usual and to the other joined devices; the device that started the session gets no new frame
types. Frames never come back to the socket they came from. Joining does not keep a session alive.

**Quick actions** (`live.ask` with `action`: the buttons at the top of the live panel on the Mac and the phone): a
predefined ask on the same bot session, model and limits as a typed question, answered in the same streamed
`live.answer` card with quotes, as a few `• ` lines. `question` is the button's label as the app shows it (Cyrillic → the
answer is in Russian, else English; without one the gateway's English label is used); joined devices get it with
`action`. `questions`: 3–5 sharp questions he could ask next, from the call so far and what the bot knows about the
invited people (in the call's language). `catchup`: the last minute, cut on the gateway by the transcript's own clock:
the segments that end after (the latest segment end − 60 s), spelled out to the bot and retold in 2–3 lines; nothing
said yet → `done` at once without the bot. `summary`: a running summary and a `Decisions:` line. `actions`: who owes
what so far.

`session` = `{id, startedAt, state: open|saving|saved|discarded|failed, lang, mode: call|room, app, event, people, lastSeq, stored, meeting: {id,
title, link: suslik://meeting/<id>} | null}`. `people` = the invited people (≤ 8) with what the graph knows about each:
`{name, email?, personId?, brief?}` (`brief`: direct ties with dates, shared places, mutual contacts). The event comes
from the frame, else from the meetings service's `GET /v1/calendar/current` (the bot's hourly calendar export). Errors:
`live.error {id?, of?, seq?, status, error, retryAfterMs?, stored?}` (404 unknown session, 409 ended or segments missing
at the end, 429 limits: a refused segment was not stored, send it again later, 503 bot away).

**Knowledge first** (`src/live-memory.js`): before every question and quick action the gateway looks up what his
records hold and puts it into the bot's turn as a `[From his records …]` block: graph-tools' ask evidence pack (passages
from his chats, mail, meetings and notes; `GET /memory/ask` on graph-tools), the notes index, and a brief of each person
said in the question or the last minute (else the invited): who they are to him (their dossier, if one was written),
past recorded meetings, open items (the last two meetings' action items, the dossier's open threads) and facts, each with
its source. The search is the question, the last minute of the transcript and the people on the call. Every source runs
in parallel inside 2.8 s; answers are cached per call for 2 minutes, and one that comes back late is kept for the next
question (a late search falls back on the call's last pack, marked as earlier). It only reads: no model call, no memory
write, no dossier built. A known person named in the transcript gets their brief looked up at once. When nothing is
found, the block says so and the bot tells him his memory has nothing on it. The log has counts and times, never what
was found, and each answer's time to its first words.

**Answers** come from the bot (OpenClaw, on the owner's Claude subscription; the gateway's own model keys are not used):
one session per call, `agent:main:suslik:live:<id>`, created with `SUSLIK_LIVE_MODEL` (default
`anthropic/claude-sonnet-5-5`) and `SUSLIK_LIVE_THINKING` (`low`), primed at the start with the rules and the context
so the first answer is quick; each question carries the transcript said since the last one. The bot keeps its tools
(memory, graph-tools, notes) for questions about his records. Answers cite moments as `[mm:ss]`; `quotes` are those
segments. Measured 2026-11-20: 1.4 s for a question on a primed session, 3.3 s on a cold one.

**End**: under 20 words said, or `discard: true` → `discarded`, nothing kept. Otherwise the bot writes the record
(JSON: `title, description, key_points, decisions, action_items [{task, owner, due}], speakers, language`) and the
gateway posts `{external_id: "live:<id>", source: "live", started_at, duration_s, language, title?, owner_speaker: "me",
segments [{speaker, start, end, text}], event?, participants?, summary?}` to the meetings service's `POST /v1/transcripts`. Once
the meetings service has it the gateway deletes its copy of the segments and archives the bot session. `failed`
(the meetings service or the bot unreachable): the segments and the bot's record stay; `live.end` again retries, and the
gateway retries by itself after 1, 2, 5, 10, 30 min, then hourly (12 tries). `live.end` is safe to repeat: a saved or
discarded call answers with its state, a save in progress is waited for.

**Questions across a reconnect** (2026-12-04: an answer went to a socket the app had lost, and the panel showed
nothing). A question's frames go to the socket that asked; if that one has closed, to the socket that carries the call
now (its last `live.start` or `live.resume`). The `live.started` reply to a resume lists the call's questions
(`session.answers`): the app shows a finished one from there and marks one the gateway does not know (it restarted) as
lost, with Try Again. Each question is logged by id with how it ended and how long it took, never with its words.

**Surviving restarts** (2026-11-25: a deploy during the owner's call cut it). Sessions and their segments live in the
gateway's SQLite, so a restart loses nothing the gateway acknowledged (`live.ack` comes only after a segment is stored).
A save a restart cut short comes back as `failed` and is retried. The apps keep each segment on disk (transcript only)
until it is acknowledged, ping the socket themselves and treat a silent one as dead, reconnect with backoff, send
`live.resume` and then every unacknowledged segment (≤ 15/s), and end with `count` only once all are acknowledged; after
Stop with the gateway away they keep the transcript and retry until it answers `saved` or `discarded`. A session that
is no longer open when they resume (the idle sweep ended it) gets what it lacked in a new session. The session's
`seen_at` (any frame, or a pong from its socket) feeds `suslik-admin live status`, which `deploy/deploy.sh` checks:
it refuses to restart the gateway while a call is going on (open and heard from in the last 10 min, or being saved);
`--wait[=MIN]` waits for it to end, `--force` deploys anyway.

## Bot notifications (inbox)

The bot's own notifications to the owner, not tied to a chat (a morning digest, "your flight is tomorrow", a
meeting summary ready). OpenClaw's `suslik-notify` skill (the bot's `openclaw/skills/suslik-notify`) posts them to
the bot listener; the app lists them in Inbox, Google push wakes it (content-free, `kind: "inbox"`) and an `inbox`
event (`{ item: { id } }`) tells the open apps.

`POST /internal/notify` (bot listener, Bearer secret; always the owner's) →
`{ id, created, chatId, sessionKey }`:

```
{ title,                          // ≤ 200 chars, required
  body?,                          // markdown, ≤ 20 000 chars (413 above)
  kind?,                          // [a-z][a-z0-9_.-]{0,31}, default "info"
  priority?: "normal"|"high",
  target?,                        // suslik://chat/<id>[?message=<id>] | suslik://meeting/… | person/… | note/… | inbox[/…] | suslik://chats | suslik://settings[/<page>] | https://…
  actions?: [{ id, label }],      // ≤ 3, a tap sends "[action: <label>]" in the notification's chat
  dedupeKey?, expiresAt?,         // the same live dedupeKey within 24 h returns that notification (created: false, no push)
  card?,                          // an interactive card, the same shape and limits as suslik_card (see Interactive cards)
  chat?: { open: true, title?, emoji? } }
```

- Without a `target`, tapping the notification opens a chat whose first (bot) message is the notification
  (`**title**` + body) and that chat continues with the bot. It is made on the first tap (`POST
  /api/v1/inbox/:id/open|reply|action`), then the same chat every time.
- `card`: shown under that first message (`Message.card`), answered like any card: the owner's answer bubble
  ("✓ Archive 2 of 3") and `[Suslik card answer] …` + JSON to the bot, in that chat's OpenClaw session (the main
  agent). The first message the bot gets from the chat — his reply, an action or the card's answer — also carries
  the notification and the card (its id, kind, title and each item/option as `id: label`), so the bot knows what he
  answers.
- `chat.open: true`: the chat is made **now**, before the push: an app chat with its own OpenClaw session (made like
  any new app chat's; with the Telegram mirror on, its forum topic's session, and the notification and its card are
  posted in the topic too), titled `chat.title` (≤ 80 chars, default the notification's title, never auto-renamed),
  with `chat.emoji` (one emoji) as its avatar. It is listed on every device at once (`chat` event), unread, and the
  Inbox item opens it. Not with a `target` (400). The response's `chatId` and `sessionKey` name it, so the job can
  post follow-up cards there (`POST /internal/cards` with `chatId`, or `sessionKey`). Should the bot be unreachable
  right then, the chat is still made and listed but keeps a `draft:` key until his first message gives it its
  session; `chatId` always works.
- Errors: 400 bad field (the message says which, card errors as for `suslik_card`), 413 body too long, 429 more than
  6 a minute or 40 an hour (bundle them), 401 bad secret. A refused notification stores nothing and makes no chat.
  The listener takes up to 256 KB here (64 KB elsewhere).

`chatId`/`sessionKey` are null while the notification has no chat (without `chat.open`, until his tap).

App side (signed in, per account):

| | |
|---|---|
| `GET /api/v1/inbox?limit=&preview=` | `{ items: [Item], unread }`, newest first (dismissed and expired ones left out). With `preview=<characters>` (40–2000) each `body` longer than that is cut and carries `bodyTruncated: true`; `GET /api/v1/inbox/:id` has the whole item |
| `GET /api/v1/inbox/:id` | Item |
| `POST /api/v1/inbox/:id/read` / `.../dismiss` | Item / `{}` |
| `POST /api/v1/inbox/:id/open` | `{ target }` for a notification with one, else `{ chatId }`: its chat (made now if it has none) |
| `POST /api/v1/inbox/:id/reply` | `{ text }` → Message, sent in its chat |
| `POST /api/v1/inbox/:id/action` | `{ actionId }` → Message (`[action: <label>]`) in its chat |

What the assistant needs his permission for (`kind: "approval"`: OpenClaw's own approvals and self-administration, `src/approvals.js`)
has the actions `approve`, `deny` and sometimes `always`. A request that came from an app chat is a card with the same
buttons in that chat, and the item opens it. OpenClaw waits only minutes; `approve` counts for a day: after its time limit
the assistant is told to ask again, and exactly the same request then passes once. One `approve` of a new MCP server
covers the rest of its setup from that chat for half an hour, except what it would run on the server.

`Item = { id, title, body, kind, priority, target, actions, createdAt, expiresAt, read, chatId, hasCard }`

Live check without the owner's inbox: `POST /internal/test-users/:id/notify` on the internal admin listener
(127.0.0.1, `docker exec`) takes the same body for a test account (404 for anyone else).

## Interactive cards

Every card, including a card delivered through the Inbox, and every personal agent result may include
an ordered `media` array of up to 20 photos and videos. For example,

```json
{"media":[
  {"type":"image","url":"https://media.example.com/view.jpg","caption":"View from the entrance"},
  {"type":"video","url":"https://media.example.com/tour.mp4","preview":"https://media.example.com/poster.jpg"}
]}
```

Use direct HTTPS links. The optional preview is a still image, the optional caption is at most 300
characters. Clients display thumbnails in order and open the tapped item in the native viewer.
Media is for viewing only. Opening it never answers the card or approves an action. Do not send
device tokens or session cookies to media hosts. Older clients may ignore this field.

The bot can attach one interactive card to a reply: buttons, a single choice, a checklist, a short form or a
confirmation. It decides that itself, with the `suslik_card` tool of the `suslik-cards` OpenClaw plugin
(`openclaw/extensions/suslik-cards` in this repository), which posts the card to the bot listener
(`POST /internal/cards` with the run's `sessionKey`; a job may name a chat by `chatId` instead). A card may
also come with a bot notification (see Bot notifications). The gateway validates it, keeps it until the run ends and then attaches it to the run's
last reply (`Message.card`). The owner answers once, in the app or in the chat's Telegram topic; the answer becomes
an owner message in the same chat (a short bubble, "✓ Archive 12 of 40", "Yes") and the bot gets it as a
structured message, so the turn goes on. The card is then frozen with the answer on every device and in Telegram.

`Message.card` (bot messages only; absent when there is none):

```
Card   = { id, kind, title, text?, options?, items?, fields?, submit?, cancel?, danger, minSelect?, maxSelect?, lang?,
           state: "open"|"answered"|"done"|"replaced", answer? }
kind   = buttons | choice | checklist | form | confirm
Option = { id, label, description?, style: "default"|"primary"|"danger", url? }   // buttons, choice
Item   = { id, label, detail?, meta?, checked }                                    // checklist: checked = the bot's suggestion
Field  = { id, type: "text"|"number"|"date"|"time"|"datetime"|"toggle", label, placeholder?, value?, min?, max?,
           step?, required, multiline }                                            // form
Answer = { action: "option"|"submit"|"cancel", option?, selected?: [itemId], values?: {fieldId: value}, text?,
           summary, at, via: "app"|"telegram" }
         | { action: "closed"|"cancel", closed: "done"|"replaced", replacedBy?, summary, at, via: "bot" }   // closed
```

- **Send approvals carry their text.** A buttons or choice card with an answer option whose id is `send` / `send:…`,
  or a card the bot marks `sends: true` (a confirm whose submit sends; a buttons or choice card so marked must have
  its sending option's id `send`), approves sending something on the owner's behalf (`sends: true` on the card the
  apps get). Never its labels: what a card does is told by its ids, not guessed from words. Its `text` is required and is the exact
  final text that goes out (an email body, a message), whole: up to 3500 characters instead of 600. Without it the
  card is refused (400, the message tells the bot what to add), so the owner always approves what he sees, never a
  title. Send tools compare what they send with it (`GET /internal/cards/:id` below).
- **Closed cards.** A card whose question no longer stands is closed: `done` when its action happened another way
  (he said "send it" in words and a send tool used the card), `replaced` when a newer card asks it (a new card with
  the same title, case-insensitive, in the same chat replaces the open ones before it by itself). A closed card has
  an answer-shaped `answer` so every app shows it frozen, as answered cards are: `summary` "Done" (or the bot's short
  note, e.g. "Sent") with `action: "closed"` (drawn with ✓), or "Replaced by a newer card" with `action: "cancel"`
  (drawn with ✕). A tap on it is refused (409 "This card is closed", with the card), reaches nobody and sends the
  bot nothing; its Telegram copy loses its buttons. An answered card is never closed.

- `buttons`: 1–8 options in a row (Telegram-style inline keyboard); a tap answers with that option. Yes/no is two
  options. An option with `url` is a link button: it opens the link and is not an answer. The apps show the title and
  the text above the buttons, whole (Markdown, selectable). A draft card (its text is a reply to send, with options
  `send:<draft>` and `edit:<draft>`, telegram-chats' tgreply) lets the owner edit the text in the app: its Edit opens
  the text in an editor instead of answering, and Send there answers `send:<draft>` with `text`, his version
  (≤ 4096 chars). The answer keeps `text` only when it differs from the card's; the summary then reads
  "Send · edited", the bot's JSON line has `text`, and the Telegram copy shows that text once
  answered. Editing is app-only: Edit in Telegram answers `edit:<draft>` as before.
- `choice`: 2–12 options with descriptions as a radio list; `submit` (default "Choose") answers with the picked one.
- `checklist`: 1–90 items with checkboxes, Select all / none, and `submit` (default "Submit") answering with the
  checked ids (`minSelect`/`maxSelect` bound the count; default 0…all). The card is a message in the chat at full height,
  never a scrolling box or a sheet: a long list shows its first ~8 rows and "Show all N", which
  unfolds the rest in place. Answered cards show the title and "✓ answer · date".
- `form`: 1–8 fields, `submit` (default "Send"), optional `cancel`. Values: text → string, number → number,
  date → "YYYY-MM-DD", time → "HH:MM", datetime → "YYYY-MM-DDTHH:MM", toggle → boolean.
- `confirm`: `text` says what will happen; `submit` is the action ("Delete 214"), `cancel` (default "Cancel"),
  `danger: true` paints the action red.

Limits: title ≤ 120 chars, text ≤ 600 (a send approval's ≤ 3500), labels ≤ 64, descriptions/details ≤ 200, meta ≤ 24, ids ≤ 64
(`[A-Za-z0-9._:@-]`).

`summary` is the text of the owner's answer bubble: the option's label; "✓ <submit> <n> of <total>" for a
checklist; "✓ <submit>" for a form or a confirm; "✕ <cancel>" for cancel. The words the gateway adds (the "of", the
Telegram copy's count and All / None, default submit/cancel labels) are English.
`summary` is for people; the bot reads `selected` / `option` / `values` from the answer's JSON line, unchanged.

| | |
|---|---|
| `POST /api/v1/chats/:id/cards/:cardId/answer` | `{ clientId, action, option?, selected?, values?, text? }` (`text`: an option answer to a buttons card with text, the text as the owner edited it) → `{ card, message }`: `card` frozen with the answer, `message` the owner's answer message (also sent as `message` events, like the bot message whose card changed). Idempotent: the same `clientId` again returns the same result; any other answer to an answered card is 409 `{ error, card }` (show the card as it is). 400 for an answer the card does not allow (unknown option or item, a required field missing, a count outside min/max), 404 no such card in this chat |

The bot receives the answer as the next owner message, e.g.

```
[Suslik card answer] ✓ Archive 12 of 40
{"card":"c_k2j4…","kind":"checklist","title":"Archive these emails?","action":"submit","selected":["m1","m7",…]}
```

### Telegram copy

In the chat's Telegram topic the card is a message of its own after the reply copy: buttons and choices as inline
keyboard buttons; a checklist as one toggle button per item ("☑️ …"/"⬜ …", tapping edits the message) plus
All / None and the submit button; a form shows its fields with their current values and "Send these" / cancel
(fields are edited in the app); a confirm as its two buttons. Callback data is `sk:<cardId>:<op>`; OpenClaw hands it
to the `suslik-cards` plugin's interactive handler, which forwards it to `POST /internal/cards/telegram`. Only the
owner's taps count. Answering on either side freezes both copies (the Telegram message gets the answer line and
loses its buttons).

### New threads (bot listener)

The suslik-cards plugin's `suslik_new_chat` tool posts to the bot listener (Bearer: the notify token). The chat is the
one whose OpenClaw session made the tool call (`sessionKey` from the tool's context, not the model), for that chat's
account; any other session is 404.

| Route | |
|---|---|
| `POST /internal/chats/continue` | `{ sessionKey, toolCallId?, part?, title? }` → as `POST /api/v1/chats/:id/continue`. `part`: only that part of the chat; `title`: the bot's name for it. Same `toolCallId` again: the same chat |
| `POST /internal/chats/continue/automations` | `{ sessionKey, chatId, jobIds }` → as `POST /api/v1/chats/:id/continue/automations`, and 409 unless the owner has written in the chat since the new chat was made (the bot asked him first) |

### Reading a card's answer (bot listener)

`GET /internal/cards/:id` (bot listener, Bearer secret) → `{ id, chatId, state, card, answer, createdAt, sends,
approved }`: the card as shown and the owner's answer with its `via`, 404 for an unknown id. `sends`: the card is a
send approval; `approved`: he answered it with its send action (never true for a closed card). Tools that act only on
his tap read the answer here instead of trusting the model's word: the bot's `telegram-chats` skill sends a Telegram
Business reply only when the card showing that exact draft was answered with its Send option; `google-actions send`
sends a Gmail draft only when its body is the text of a send card that is open (he said "send it" in words) or
approved, never a closed one, and closes an open one after sending.

`POST /internal/cards/:id/close` (bot listener, Bearer secret) `{ as: "done"|"replaced", note?, sessionKey? }` →
`{ ok, id, state, closed }`: closes an open card (above). `note` (≤ 64 chars) is the line it shows. With
`sessionKey` (the bot's `suslik_card_close` tool) only a card of that session's chat (404 otherwise); a send tool
closes by id. An answered or already closed card is left as it is (`closed: false`, its `state`).

## Personal agents

An agent is data, never code: a goal, a schedule, the fields it finds, the layouts that show them and the actions on
them. The contract is `agents/v1`, a JSON Schema in `suslik/contracts/agents/v1/agents.schema.json` with golden
fixtures beside it (`fixtures/*.json`, each a Bundle: one agent with its runs, items and rules). The apps vendor both
and test their renderers against the fixtures; `src/agents-contract.js` checks them here (the schema, then the
references a schema cannot see: every key a layout or item names is one of the agent's fields, every status is in its
pipeline, every action is one its permissions allow).

| | |
|---|---|
| `GET /api/v1/agents/schema` | the contract itself (`$defs`: Agent, Schedule, Budget, Layout, Value, ResultItem, Action, Rule, Run, Step, StreamEvent) |
| `GET /api/v1/agents` | Owner only. Returns `{agents: Agent[]}` including drafts. |
| `GET /api/v1/agents/templates` | Prefilled definitions for the draft tool. |
| `POST /api/v1/agents` | Create an inert draft with its own chat. Supply a template id in `template` and overrides, or the complete editable definition. |
| `GET /api/v1/agents/:id` | Bundle with results, rules and the last 100 runs, newest first. |
| `GET /api/v1/agents/:id/items` | Filter by `status`, sort by `firstSeen` or `lastChanged`, page by `offset` and `limit` (maximum 100). |
| `GET /api/v1/agents/:id/stream` | SSE with named events, JSON data, step ids and Last-Event-ID replay. Fetch the bundle after reconnecting. |
| `POST /api/v1/agents/:id/:op` | Owner commands except deletion return a Bundle. Use `start`, `pause`, `resume`, `stop` or `run` with an empty object. Use `edit` with changed fields in any state, `read` with optional item id, `action` with `{item,action,text?}`, or `undo` with `{rule}`. |
| `POST /api/v1/agents/:id/edit` | Send `{goal,expectedGoal}` to edit the task in place, even during a run. Use the previous text as expectedGoal. A stale edit returns 409. The next run uses the new task (1–4000 characters). Schedule, budget limits, title, emoji, notifications, end conditions, sources and compatible result definitions can change in place. Include `resume:true` to resume a paused, stopped or finished agent with the same request. Spending and end limits still apply. |
| `POST /api/v1/agents/:id/delete` | Send `{"confirm":true}` to stop scheduling and remove an agent, its revisions, pending proposals, results and history. The chat remains. Returns `{"ok":true}` and closes the stream with a `deleted` event. |

The list omits superseded versions. On the detail URL, `?revisions=1` returns `{currentId, revisions: Agent[]}`
with earlier versions newest first. Their original IDs still open their read-only results. With
`?includeRevisions=1` the response includes the regular bundle fields, `currentId`, `revisions` and
`workers` from that version's own chat. Worker fields are id, parentId, title, status, stepCount, startedAt,
endedAt and the current step label.

The owner may reconcile earlier duplicates with `POST /api/v1/agents/:id/reconcile` on the approved version
to keep. Supply `{"previousIds":["ag_earlier"]}` explicitly. All entries must come from the same chat and
have no active job. This retires the selected schedules and carries their recorded spending forward.

The personal-agents skill proposes a draft with a Start card in an owner chat. For revisions the draft tool
takes `agent.reviseId` from the creation chat or the agent's own chat. The latter targets itself
by default. A single tap applies a pending update to the original agent, resuming it when indicated.
Current runs keep their task. The chat, results, feedback and recorded spending stay with the agent.
To request a resume without changes, send only the id. A null approval means no new card.
Unstarted drafts can still replace earlier drafts. For independent agents pass `agent.separate=true`.
Scheduled work runs
as an isolated one-shot OpenClaw job under the bot’s current tool policy. Each new job receives active rules.
The cards plugin checks scheduled direct messages and asks for single-use approval in the
agent’s Suslik chat for shell commands, browser interactions and MCP calls. Approval applies to
one waiting call, expires after 90 seconds and can only be given from the owner’s app. Tool visibility still depends on the installation,
connected accounts and host policies. This hook covers supported tool calls and is not a sandbox.
Install the matching plugin before enabling these jobs.

Drafts can set an optional server-side `agent.evidence` with `required` field keys, a separate
`reason` text field key and `inspect: true` to require image checks. The job can call
`suslik_agent_media` with a public HTTPS page and offset, or up to four image URLs per call.
Only the active session can record image checks. Successful retrieval does not prove relevance.
Use `item.diagram` with a secondary link field key, title, note and up to 20 non-overlapping
blocks. Each block has integer x, y, w and h on a 100 × 100 grid, a label and detail.
The owner sees a sandboxed page. Anyone holding its secret link can view it until the diagram
changes or the chat is deleted. Set diagram to null to remove it.
The first inactive date is evaluated in the schedule's zone. Daily spending resets at local midnight.
Reported usage is checked between jobs, so the last job can overshoot a limit. Missing costs pause the agent.
An action opens a preparation card in the agent chat. A separate approval is required for delivery.

- Layouts are a closed set drawn natively: `cards`, `table`, `tracker`, `checklist`, `report`, `map`. Any other type
  is drawn as a plain list of each item's title and fields, so an older app never breaks on a newer agent.
- Field values are typed (`text`, `money`, `number`, `date`, `image`, `link`, `geo`, `status`); timestamps are Unix
  seconds.
- Actions: `look` runs in the app; `teach` goes to the agent's memory and applies from its next run; `act` is never
  done directly: the agent prepares it and the owner approves a Send/Approve card in the Inbox first.

### Updating an existing result

`suslik_agent_report` merges each item's `fields` by stable key within the agent. A price update can
send just the price. Omitted fields, layout and media stay in place. Pass `null` for a declared field
to remove it, `layout: null` for the default layout or `media: []` to clear item media. An image field
and item media are separate. A supplied gallery replaces the previous gallery in full. A change to
the primary source URL starts with fresh fields, layout and media. Use a different key for a different
entity. Each report must restate its match decision and item actions. The stored bundle always uses
the regular typed values.

An optional server setting on the stored agent snapshot, `evidence`, names `required` field keys and
a declared text field in `reason`. The runner checks each submitted result after merging. If a
required value is missing, the result must include a nonblank explanation and cannot claim a match.
The next run receives the missing keys to revisit. This verifies completeness only. The runner
cannot establish the truth of an explanation or certify the contents of a linked image.

## Widgets

The optional `media` array uses the same gallery as interactive cards. It travels with the message
metadata for the native app. The HTML document and the read-only Telegram page stay isolated
from the gallery. The document cannot read the media links or load resources from the network.

A photo or video in the owner's Google Drive is `drive:<account>/<file id>`, as a `media` url or anywhere in the document
(at most 60 files there). Before the widget is made, the gateway takes Google's own JPEG of each file (through the
connector, `POST /v1/media/drive`): in the document it becomes a `data:` image, and in `media` a link of this server,
`GET /widget-media/<token>/<name>`, with a preview. The link needs no session, as the apps' gallery sends none; the token is random,
and it answers 404 once the widget's message or chat is deleted. Full pictures (2048 px) and videos (up to 64 MB, MP4 or QuickTime) are
fetched right after, kept in the data folder up to 1 GB, and fetched again when needed.

**Data files.** `data: { "stories": "Add-ons/<folder>/top.json" }` in the tool's call names up to 5 JSON files (500 KB
together) that an add-on keeps in the owner's vault. Only `.json` files under `Add-ons/` are read, none through a link, and
only for the owner's chats. The gateway puts them in the document as `<script type="application/json" id="suslik-data">`,
an object with the given names, before anything of the bot's; `drive:` addresses in them become pictures as above. Every
30 seconds it compares the files' size and time, and when one changed it makes the document again from the bot's page and
the new data: same message, same widget id (so what the page saved stays), new `size` and `sha256`. Data that is missing,
too large or not JSON changes nothing. Pictures that do not come leave the old document too, and are tried again after ten
minutes. Open apps get the message again as `{type:"message"}` when the chat is read and the widget is among its newest 20
messages; there is no push, and any other chat shows it when it is opened. The newest 20 widgets with data files are kept
fresh, none of a deleted message or chat, and not while the bot is answering in that chat. `media` stays as it was given.

The bot can attach a mini-app to a reply: one self-contained HTML document that the app runs under the bubble (a game,
calculator, chart, form that computes). It decides that itself, with the `suslik_widget` tool of the `suslik-cards`
OpenClaw plugin, which posts it to the bot listener (`POST /internal/widgets`, title ≤ 80 chars, HTML ≤ 500 KB, height
120–1200 dp). The gateway refuses a document with external scripts, styles, frames or media, or an inline script that
does not parse (each error is written for the bot to fix its call), keeps it until the run ends and attaches it to
the run's last reply without a card or widget, or to a message of its own.

`Message.widget` (bot messages only; a message has a card or a widget, not both):

```
Widget = { id, title, height: dp|null, size: bytes, sha256 }
```

| | |
|---|---|
| `GET /api/v1/chats/:id/widgets/:widgetId` | `{ ...Widget, html }`: fetched when the card first comes on screen, not with the message. 404 when the message is deleted |
| `POST /api/v1/chats/:id/widgets/:widgetId/result` | `{ clientId, text }` (≤ 1000 chars): the owner confirmed what the widget wants to say. An owner message with that text; the bot gets it marked as the widget's words, data rather than an instruction: `[Suslik widget result] The owner tapped Send on what the widget "<title>" wrote. …`. Idempotent per `clientId` → `{ message }` |

### Telegram copy

In the chat's Telegram topic the widget is a message of its own after the reply's copy: the title and a link,
`/widget/:id/:token`. The token is random per widget, kept with it and not derived from anything; there is no session,
and a deleted message or chat ends the link. The page is the bot's document with a small theme and a `window.suslik`
that keeps state in memory only, under `Content-Security-Policy: sandbox allow-scripts allow-forms; default-src 'none'; …`,
plus a `Permissions-Policy` that turns off sensors, camera, microphone and location, and `no-store`, `no-referrer` and `nosniff`. The sandbox gives it an opaque origin although the host is suslik.example.com: no
cookies, no storage, no requests. The tool result also gives the bot the link, for chats it writes to elsewhere.
