# Suslik meetings

Record a meeting on the phone → it lands in Obsidian with a summary and a
speaker-separated transcript, and Telegram gets the audio + a PDF.

Suslik's meetings service: the server the Suslik apps upload recordings to and read meetings from (through
the gateway's `/api/v1/meetings/*`, `src/meetings-proxy.js`). It is also the server behind the bot's
module `meetings`. It runs in the Suslik server's compose project (`../deploy/docker-compose.yml`, service `meetings`,
container `suslik-meetings`), deployed with the gateway by `../deploy/deploy.sh`.

Compatibility: this service was called meeting-sync before it joined Suslik. Settings under the old prefix
(`MEETING_SYNC_*`) are still read when the `SUSLIK_MEETINGS_*` one is unset; the people registry tag and the
published APK's file name keep the old name because data outside this repository uses it.

| Path | What |
|---|---|
| `server/` | the FastAPI server (`app/`), its tests (`tests/`), evaluation tools (`tools/`), `Dockerfile`, requirements |

The speaker-recognition models and their licences are listed in the repository's `NOTICE`.

The phone side is the Suslik Android app: its meetings core module (server API, folder watcher,
resumable uploader). Nothing here points at the author's infrastructure: you run your own server and pass
its address and token.

## Tests

```sh
cd meetings/server && python3 -m venv /tmp/ms-venv && /tmp/ms-venv/bin/pip install -r requirements-dev.txt \
  && /tmp/ms-venv/bin/python -m pytest -q
```

The server has its own requirements and its own suite (`server/pytest.ini`), apart from the gateway's
`npm test`. CI runs it in the job `meetings` of the `suslik` workflow (`../../.github/workflows/suslik.yml`).

## Deployment

Deployed with the gateway, one command for both (see the repository's README, "Deploy with docker"):

```sh
cp deploy/meetings.env.example /srv/suslik-meetings/.env && chmod 600 /srv/suslik-meetings/.env   # UPLOAD_TOKEN, API keys, Telegram
# deploy/.env: SUSLIK_MEETINGS_HOME, SUSLIK_MEETINGS_ENV_FILE and the SUSLIK_MEETINGS_*_DIR host folders
deploy/deploy.sh
```

`deploy.sh` checks that every `SUSLIK_MEETINGS_*_DIR` is an existing absolute directory on the docker host, checks
the speaker models against `deploy/meetings-models.sha256`, writes the gateway's copy of `UPLOAD_TOKEN`
(`$SUSLIK_HOME/keys/meetings.token`), then builds and starts both services and waits until each answers
`/healthz` (the meetings one also through the gateway and on the host port).

- The server is published on `127.0.0.1:8792`; put a TLS reverse proxy in front (`deploy/meetings.Caddyfile.snippet`,
  replace `meetings.example.com` with your host). The gateway reaches it as `http://meetings:8000` on the project's
  own network.
- Clients authenticate with `Authorization: Bearer <UPLOAD_TOKEN>`; the token lives only in the server's
  env file and on the client, never in this repository or a build.
- Every host folder the container mounts (vault, timeline, bot exports, voice notes, people registry) is
  named in `deploy/.env` (`SUSLIK_MEETINGS_*_DIR`, see `deploy/.env.example`); `deploy/deploy.sh` refuses to start
  while one is unset or missing. Point the optional ones at empty directories to switch those features off.
- Speaker models: see "Models" under *Who is speaking* below. `deploy.sh` uses the ones in
  `$SUSLIK_MEETINGS_HOME/models`; a missing or different public one is fetched from its URL in
  `deploy/meetings-models.sha256`. Models of your own go in a manifest of the same shape kept outside the repository
  (`SUSLIK_MEETINGS_MODELS_LOCAL`); its line for a file name replaces the public one, so your file is kept. With `SUSLIK_MEETINGS_MODELS=optional` a model
  that cannot be fetched is skipped.

### Host layout

| Path | What |
|---|---|
| `$SUSLIK_MEETINGS_ENV_FILE` | secrets (see `deploy/meetings.env.example`), chmod 600 |
| `$SUSLIK_MEETINGS_HOME/data/` | job queue, dedupe index, voices, discussions |
| `$SUSLIK_MEETINGS_HOME/models/` | speaker models, checked against `deploy/meetings-models.sha256` (and `SUSLIK_MEETINGS_MODELS_LOCAL`) |
| `/etc/caddy/Caddyfile` | `meetings.example.com` → `127.0.0.1:8792` (`deploy/meetings.Caddyfile.snippet`) |
| `$SUSLIK_MEETINGS_VAULT_MEETINGS_DIR` | output; the only part of the vault the container can write |

### Operations

```sh
docker logs -f suslik-meetings                                  # pipeline log
ls "$SUSLIK_MEETINGS_HOME/data/jobs/"                           # one dir per upload; meta.json has status
```

Don't edit job files or restart Meetings to retry a job. Work may be lost, paid for again or sent twice.
Keep the files unchanged and ask for help. This guide has no safe way to retry a failed job by hand.

## How it works

```
Phone (Suslik) ──HTTPS──▶ your server ──▶ ElevenLabs Scribe v2 (speech-to-text + diarization)
 (watches one folder)        (server/)          ──▶ Claude (title, summary, decisions, action items, speaker names)
                                                 ──▶ Obsidian vault: Real Meetings/<YYYY-MM-DD>/<HH-MM Title>.{m4a,md,pdf}
                                                 ──▶ Telegram bot: audio + PDF (summary in the caption)
```

## Who is speaking (`server/app/voices.py`, `server/app/speakers.py`)

Every diarized speaker gets a voiceprint from two speaker-verification models
fused at score level, both CPU/ONNX: **ReDimNet2+** (ReDimNet2-B6 fine-tuned for
codec and channel robustness, 2026) and **NVIDIA TitaNet-Large**. On the
author's own recordings the fusion beat either model alone (1.4% EER on 1.5–3 s
clips vs 2.5% / 4.3%; 0% on 3–10 s clips).

- **Speaker separation**: Scribe runs with `diarization_threshold=0.10` (`SCRIBE_DIARIZATION_THRESHOLD`; its
  default ~0.22 often merged a third person into someone else). It may then split one person in two;
  those fragments are merged back when both confidently match you (or someone you named) or are the
  same voice in different parts of the meeting, but never when they talk to each other, the voice bank
  tells them apart, or one has under ~6 s of speech. Decisions are logged in the job's `voices.json`
  (`merged_speakers`, `kept_separate`); `scribe.json` keeps Scribe's ids plus `speaker_merges`.
  Evaluation: `server/tools/diarization_eval.md`.
- **Re-run one recording** with the current settings: `POST /v1/recordings/{id}/retranscribe` (new
  transcript, speakers, summary, note and PDF in place; Telegram is not sent again; the old transcript
  stays as `scribe.prev.json`).
- **You** are learned from the voice notes you send the Telegram bot (forwarded
  notes from other people are dropped as outliers) and refreshed every 6 h.
- **Everyone else** is remembered too: an unknown voice becomes an anonymous
  person ("unknown voice #7, heard in 3 meetings") and is linked across meetings.
- **Naming**: type a name into a note's `speaker_N` property in Obsidian (or ask
  the bot to). Within ~2 minutes the server learns the voice, relabels every
  meeting with that voice, renames their files and regenerates their PDFs.
  Typing a different name corrects a wrong match; clearing it detaches the voice.
- Confident matches (fused score ≥ 0.62) are added to the voiceprint; weaker
  ones (≥ 0.55, with a 0.08 margin over the runner-up) are labelled but not learned.
- File names list the known participants other than you:
  `15-29 Budget Q4 — Maya, Jordan.md`.

- **Asking on Telegram**: for a recurring unknown voice with ≥ 20 s of speech, the server sends
  one voice message stitching 3 clips (from different meetings where possible) with dates,
  titles and quotes, ending `ref: voice-NNNN`. Reply with a name, "me" or "skip"; the bot's
  `meeting-voices` skill (the bot) calls `POST /v1/voices/{id}/name|skip`. At most 3
  questions a day, none 22:00–09:00, one open question at a time, never the same voice twice
  within two weeks; "skip" silences a voice for a month.
  If the owner's Telegram privacy settings refuse voice messages from the bot
  (`VOICE_MESSAGES_FORBIDDEN`), the question goes as an audio file ("Who is this? — voice #N", performer
  "Suslik meetings"; a document if that fails too) with the same caption and `ref:`, and that is remembered
  (`questions.json` `voice_forbidden_at`; voice is tried again after 30 days). A question that cannot be sent
  waits 1 h, 3 h, 6 h, then 24 h before the next try instead of failing every 15 minutes.
- The same API (`/v1/voices`, `/v1/voices/unknown`, `/v1/voices/{id}/sample`,
  `/v1/recordings/{id}/detail`, `/v1/recordings/{id}/audio`) is there for the app. A sample is OGG/Opus, or AAC in
  MP4 with `?format=m4a` (AVPlayer plays no OGG); both are cached files answered with Range.

Models: a public install gets both, pinned by checksum and URL in `../deploy/meetings-models.sha256`: NVIDIA
TitaNet-Large (CC-BY-4.0, sherpa-onnx's ONNX export, from its upstream release) and the public base ReDimNet2+ weights
of lab260ru/redimnet2-plus exported to ONNX (release `public-models-v1`; `server/tools/export_public_redimnet2plus.sh`
reproduces that file byte for byte from the upstream commit). The thresholds above were calibrated with a ReDimNet2+
fine-tuned for codec and channel robustness, which is not distributed; with the base weights they still separate
sherpa-onnx's public test speakers (same person ≥ 0.68, different ≤ 0.26 fused, against 0.55), but expect somewhat
weaker recognition on phone-quality or compressed audio. Attributions: `../../NOTICE`.

### Robust recognition across conditions (v2 voice bank)

- **Clip voiceprints.** Every speaker keeps up to 12 window-level voiceprints (≤10 s each) and
  every person is the set of all their clips (stored as float16). A voice matches a person through
  its nearest clips (mean of the top-3 similarities per clip), so "you on the street" meets your
  street clips instead of an average of street, whisper and quiet-room.
- **No duplicate cascade.** When two existing voices both match strongly and are themselves
  near-identical, they are united on the spot instead of blocking each other (the v1 bug that split
  the owner into ~56 anonymous duplicates). Anonymous duplicates are also consolidated every 30 min.
- **Manual control.** Unite (`POST /v1/voices/{id}/merge`), name (merges into an existing person
  of that name/alias), split one sample out (`POST /v1/voices/split` — it is then never merged
  back), all of which relabel, rename and re-render every affected meeting. Old voice ids redirect
  to the person they became, so stale Telegram questions still work.
- **Name suggestions** (`server/app/suggest.py`): the summarizer's per-meeting guesses
  ("Thanks, Jordan") pooled over every meeting of a voice, spelling-insensitive
  (Cyrillic/Latin, owner aliases via `OWNER_ALIASES`), plus "sounds like" similarity to known
  people. Shown in Telegram questions ("💡 Probably Jordan — named Jordan in 2 meetings";
  reply "yes"), in the app (one tap) and in voice details.
- **Migration.** Existing meetings get clip voiceprints in the background, then the bank is
  rebuilt once (user-named people and confirmed samples kept as anchors) and every note relabelled.

### Learning from your answers ("this is X / this is not X")

Like face groups in a photo app, every answer changes how voices are matched later
(evaluation: `server/tools/voice_eval.md`, `server/tools/voice_eval.py`):

- **"This is X"** (naming a speaker, in the app, Obsidian or Telegram) adds that speaker's clips to X as a
  *confirmed* sample. Confirmed samples and the owner's voice notes always stay in the voiceprint, and for
  someone with confirmed samples, what the bank learned on its own counts 0.10 less - so a wrong automatic
  match cannot quietly take over.
- **"Not X"** (`POST /v1/recordings/{id}/speakers/{n}/not {"person"}`, `POST /v1/voices/{id}/samples/{source}/not`,
  `POST /v1/voices/{id}/not {"person"}` for "no" to a suggestion, splitting a sample, or renaming/clearing a
  speaker) keeps that voice as a counter-example of X (up to 20 per person, in `bank.json` `negatives`).
  A voice whose nearest clips are closer to X's counter-examples than to X is never matched or merged
  into X, and X is never suggested for it again. The speaker is matched again (to whoever it sounds like,
  or a new voice).
- **Live progress** (`?async=true` on name, speaker name, not, merge, split): the change answers 202 with a task
  and runs on its own thread (still one change at a time); `GET /v1/voices/tasks/{id}` shows its steps as they
  happen - saving, learning the voiceprint from N samples, searching every other voice for similar ones (k of N;
  close ones listed as matches with similarity % and their meetings, never applied), rewriting notes (k of K) -
  then the usual answer as `result`, or `error`. Tasks are kept in memory for an hour (`server/app/voice_tasks.py`).
- **Cleaning**: after a "not X", X's automatically learned samples that sound more like the
  counter-example than like X's confirmed samples *and* the rest of X's voiceprint (by 0.05) are removed
  (logged) and their meetings relabelled. One mistaken "not me" cannot strip the owner: the owner's
  other meeting samples vouch for each other.
- **Questions**: Telegram and the app's "to name" list ask first about voices the bank is undecided
  about (near the match threshold of you or someone named, or torn between two people), weighted by how
  many meetings an answer would name; the limits stay (3 a day, quiet hours, one open question).
- On production data the bank already identifies every user-confirmed sample correctly (leave-one-out,
  same meeting held out); the changes cut the EER from 0.54% to 0.08% and, when a friend's voice had been
  learned into the owner by mistake, owner false accepts from 9 of 21 voices to 5 before any answer and
  1 after one "not me" (7 before this change).

### Who spoke this line (per-line corrections)

Scribe sometimes folds several people into one speaker ("You" everywhere, really three people). Naming a
whole speaker cannot fix that, so a single line can be given to someone
(`POST /v1/recordings/{id}/lines {"lines": [{"w0","w1"} | {"start","end"}], "speaker": n | "person": id|"me" |
"name" (+"person_id") | "new": true}`, several lines at once; `POST .../lines/undo` takes it back):

- **Identity.** A line is its first and last Scribe word index (`w0`, `w1` in `/detail` turns), stored in
  `voices.json` `line_overrides` with its time range, the speaker it came from, `by` (`user` / `suggestion`)
  and when. A corrected line is always a turn of its own; Scribe's speaker numbers never shift. A person
  not yet speaking in the meeting (or "someone new") becomes a new speaker number of it. Re-voicing keeps
  the corrections; re-transcribing carries them over by time range.
- **Everything follows**: transcript, note (`speaker_N` of the new speaker; a speaker left without lines
  disappears from the properties, so the Obsidian sync never mistakes it for a naming), PDF, file name,
  the app's participants, and the summarizer's transcript on a re-run.
- **Learning.** Each line the user labelled (≥2 s; shorter ones keep the label but teach nothing) is
  embedded on its own (≤10 s windows, ≤30 s per line, one line of audio in memory at a time, cached in
  `lines.emb.json`): a *confirmed* sample `lines:<job>:<n>` of the person it was given to, and a
  counter-example of the person its original speaker is linked to (followed by the usual cleaning). The
  original speaker's voiceprint is recomputed without the lines taken away from it. Undo removes all of
  it; applied suggestions are attributed but not learned from.
- **Suggestions.** The other lines of that original speaker are compared with the labelled lines (and
  with what the user confirmed about the people elsewhere, e.g. the owner's voice notes); a line that
  scores ≥0.50 for one labelled person and beats everyone else by 0.10 is offered
  (`GET /v1/recordings/{id}/lines/suggestions`, also in `/detail`; "not now":
  `POST .../suggestions/{n}/dismiss`). It runs in the background (`pending` while it does). On real meetings
  this was right ~96% of the time indoors and mostly stays quiet outdoors: `server/tools/lines_eval.md`.

### Discuss in Telegram (`server/app/discuss.py`)

The app asks `POST /v1/discussions/open {"recording_ids": [...]}` first: the server opens the recordings' topic in
the bot chat, posts their context there and records topic -> recordings (below), and only then does the app open the
bot chat itself (`tg://resolve?domain=<bot>`, else `https://t.me/<bot>`: no start payload, so no `/start` message)
and say "Opened thread «📎 …» in Telegram". The same set within 10 minutes reuses its topic. If the call fails the
app shows the error with Retry; when the retry fails too it falls back to the old `?start=` link below.
In the topic, the bot loads the discussion itself (the bot's `meeting-discuss-context` hook,
`GET /v1/discussions/threads/{thread_id}`), not because the model decided to.

Older apps open `https://t.me/<bot>?start=<payload>`; Telegram sends the bot `/start <payload>` and the bot's
`meeting-discuss` skill passes it on to `POST /v1/discussions/open {"payload": "<payload>"}` (one-line reply pointing
at the topic) or resolves it with `GET /v1/discussions/{payload}` (titles, times, place, event,
participants, summary, decisions, action items; the transcript on demand from `/v1/recordings/{id}/detail`).
A start parameter is at most 64 characters of `[A-Za-z0-9_-]`:

- one recording: `rec_<job id without hyphens>` (`rec_202610051529260d04c7ba`), built by the app, no server call;
- several: `POST /v1/discussions {"recording_ids": [...]}` (1–25 processed recordings) stores a handle in
  `data/discussions/<id>.json` for `DISCUSSION_TTL_DAYS` (7) and answers `d_<id>`; an expired one answers 410.
- The bot's username comes from `GET /v1/app-config` (`TELEGRAM_BOT_USERNAME`, else Telegram's `getMe` for
  `TELEGRAM_BOT_TOKEN`, asked once); without one the app's buttons are off and say why.
- Fallback when a link cannot be used: `"send": true` makes the server post the bot chat
  "📎 Discussing: … ref: discuss-<id>"; replying to it starts the same discussion (`"dry_run": true` only returns the text).
- OpenClaw (2026.10.2) has no `/start` command of its own, so `/start <payload>` reaches the agent as a message.
- Each discussion gets its own topic (the bot's threaded mode in private chats, Bot API 9.4 `createForumTopic`):
  on `/start` the skill calls `POST /v1/discussions/{payload}/thread`; the server opens a topic named
  "📎 <title>" (or "📎 N recordings: …", ≤ 128 characters), posts the context there ending `ref: discuss-<id>`, and
  stores topic -> recordings in `data/discussion_threads/<thread id>.json` (no expiry). Messages in that topic are
  resolved with `GET /v1/discussions/threads/{thread_id}`. A repeat for the same recordings within 10 minutes returns
  the same topic; `"thread_id": N` only records topic N (the `/start` came inside a topic); `"dry_run": true` returns
  the name and text. If the message cannot be posted the empty topic is deleted again.
  Telegram has no link that opens a topic of a private chat (`t.me/c/…` is for supergroups), so the app opens the
  bot chat and the new topic is the newest one there. If Telegram refuses (no threaded mode), `/open` answers 502 and
  leaves no topic, binding or handle behind.

### Context: calendar, place, people

- **Calendar** (the bot's `data/calendar-events.jsonl`, exported hourly by the bot with attendee
  names): the event a meeting happened during (largest overlap; an event with other people beats a
  solo block). Its title and invitees go into the note (`event`, `invited`), the PDF, the Telegram
  caption and the summarizer's context. Recent meetings are re-checked after each export, because
  the export only lists events that have ended.
- **Invitee names**: calendar display name, else Google Contacts (`data/contacts.json`), else the
  email address. The owner's own addresses are excluded.
- **Place**: Google Timeline visit at mid-meeting, else the event's location.
- **Suggestions** also come from invitees ("invited to 2 of these meetings"), combine with what
  was said ("Лена" + invitee "Lena Novak"), and name the one Telegram contact a guess points
  to (the people roster, `roster.json`), never guessing between several.

### Fireflies.ai meetings (`server/app/fireflies.py`)

With `FIREFLIES_API_KEY` set, the server polls Fireflies every `FIREFLIES_POLL_S` (900) and imports each
finished meeting's audio as an ordinary job (`"source": "fireflies"` in `/v1/recordings`): same transcription,
voices, calendar/place, summary, vault note, Telegram. The meeting is dated by Fireflies' start time; its
title, speaker names and participant emails go into the summarizer's context.

- **Window**: `FIREFLIES_SINCE` (ISO date/datetime) sets how far back to import. Unset, the first run records
  "now" in `data/fireflies.json` and only later meetings are imported. The server reads
  this setting only when it starts. Don't restart Meetings to change it: work may be lost, paid for again or
  sent twice. This guide has no safe way to change it after Meetings has first started.
- **Skipped** (recorded in `data/fireflies.json`): shorter than `FIREFLIES_MIN_MINUTES` (3); or a phone
  recording (or another import) overlaps it by at least half of the shorter one. A meeting waits while it has
  no audio, for `FIREFLIES_GRACE_MIN` (60) after it ends (so the phone copy wins), and while a phone upload
  near that time is not dated yet. A phone recording arriving after the import is processed as usual (both kept).
- **Rate**: at most `FIREFLIES_MAX_PER_POLL` (5) imports per poll, so a backfill trickles into the
  transcription quota. The API key and the presigned audio URLs are never logged.
- CLI in the container: `python -m app.fireflies status`, `python -m app.fireflies import <id> [--force]`.

### Live transcripts from the Suslik Mac app (`server/app/live.py`)

The Mac app's live meeting assistant transcribes a call on device and keeps the transcript only: no audio
exists, and the server accepts none. After the call the Suslik gateway sends `POST /v1/transcripts`
(`application/json` only, at most 5 MB; any field the schema does not name, `audio` included, is a 422):
`{external_id, source: "live", started_at, duration_s, language, title?, owner_speaker, segments [{speaker,
start, end, text}], event?, participants?, summary?}` → `201 {id, status, duplicate}`; the same `external_id`
again answers 200 with the same job.

- The job (`"source": "live"`) gets a Scribe-shaped `scribe.json` (owner's label = speaker 1, named with
  `OWNER_NAME` like "it's me"; the other labels follow), an empty voiceprint `voices.json` (no voice stage),
  and the given summary as `summary.json` (no summarizer call; without one the summarizer runs, told that
  speaker 1 is the owner). The given event is the meeting's calendar event; without one, the usual matching.
- Note (with `meeting_id` and `source: live`) and PDF land in the vault like every meeting, without an audio
  file or embed; Telegram gets the PDF only; `/v1/recordings/{id}/audio` is 404 and the detail's `audio` null;
  re-transcribe/re-voice answer 409.
- `GET /v1/calendar/current?at=<ISO with offset>` (default now): `{event, upcoming}` from
  `data/calendar-upcoming.jsonl` (the bot's hourly export, 24 h back to 7 days ahead): the event in progress
  or starting within 10 minutes (one with other people beats a solo block; all-day, over-8-hour and declined
  events are left out), and the events starting within 2 hours.

### People registry (who is who across Telegram, contacts, calendar and voices)

The owner's people registry lives in the bot (`openclaw/skills/people-registry`, SQLite
`openclaw/people-registry/people.db`, shared with the Telegram bot and its daily "👥 Same person?" digest).
The container mounts its code read-only and its database read-write (`PEOPLE_REGISTRY_DIR`, `PEOPLE_DB`);
`server/app/people.py` imports it at runtime and fails open (no registry → `/v1/people*` answer 503, voices
work as before). Every request opens and closes its own short-lived connection.

- **Voices ↔ people**: whenever a voice gets a name (app, Telegram, Obsidian `speaker_N`, merges) it is
  linked to a registry person (the one person with that full name, else a new one; renaming moves it). A
  merged voice's person also gets the surviving voice, so the registry unites them. Picking a person in the
  app's name sheet (`person_id`) links exactly that person. Named voices are backfilled once at startup.
- **Suggestions** for an unknown voice offer the registry person whose full name matches exactly (never
  between namesakes, never on a first name alone).
- API: `GET /v1/people?q=` (names in any script/order by word prefix, emails, phones; people you have
  recordings with first), `GET /v1/people/{id}` (registry or voice id: other names, contacts, voices,
  recordings, calendar events with their emails), `POST /v1/people/{id}/rename|alias|same|different|split`
  (rename also renames their voices and meetings), `POST /v1/people/{id}/not-person {what: bot|channel|group|junk}`
  (not a person: out of search, suggestions, the graphs and their links for good, re-imports keep it marked;
  `DELETE` undoes it, `GET /v1/people/not-people` lists them), `GET /v1/people/questions?n=`,
  `POST /v1/people/questions/answer {members, verdict: same|different|skip, picks}`.

## The phone side

The Suslik Android app uploads recordings and shows meetings; its meetings core module (server API,
folder watcher, resumable uploader) came from this project. What the server relies on:

- A file uploads only after it has been unchanged for 60 s, so recordings in progress are never sent.
- **Resumable uploads** (tus 1.0.0 core + creation/expiration/termination, `server/app/resumable.py`):
  the file goes up in 1–8 MB chunks; after a failure the client asks the server where its copy ends
  (`HEAD` → `Upload-Offset`), so a cut connection costs at most one chunk, never the whole file.
  The upload's id is the file's SHA-256: a file the server already has completes at once, and two attempts
  for the same file share one partial upload (each chunk is appended only at the offset the server really
  has; the other gets 409 and asks again). The server checks the whole file's SHA-256 before accepting it.
  Partial uploads live in `data/incoming` (at most `INCOMING_MAX_BYTES`, default 8 GiB; untouched for 48 h
  = deleted). The old one-request `POST /v1/recordings` still works for older app versions.
- Before uploading, the client asks the server whether it already has that SHA-256, so nothing is sent twice.

## Server (`server/`)

FastAPI + one worker thread with a disk-backed queue (`/data/jobs/<id>/`).
Each stage checkpoints (`scribe.json`, `summary.json`, `vault.json`,
`telegram.json`), so retries never pay for transcription or summary twice and
never send duplicates to Telegram. Failures retry with backoff (1 m … 6 h);
after the last attempt Telegram gets a failure notice. If Claude is down, the
meeting still lands with the full transcript and a placeholder summary, titled
from the Fireflies call, the live session or the calendar event, with the error
kept in `summary.json` (`_error`). Such a summary is retried later (after 15 m,
1 h, 3 h, 6 h, 12 h); when one succeeds the note, PDF, file names and title are
redone and Telegram gets the new PDF (not the audio again).
`POST /v1/recordings/<id>/summary/retry` retries one meeting at once.

Claude calls use the owner's Claude subscription (the token the bot's
OpenClaw keeps in `openclaw.sqlite`, mounted read-only from
`SUSLIK_MEETINGS_OPENCLAW_STATE_DIR`) and fall back to `ANTHROPIC_API_KEY` only
without a token or when the subscription answers 429 or 401 (`server/app/llm.py`).

The meeting date comes from the recorder's file name (`Voice_261005_152926`,
`20261005_152926`, `2026-10-05 15.29.26`, …); else from the `creation_time` the
recorder embeds in the audio (UTC, written at the *end* of the recording), converted
to local time with the time zone of where the owner was (Google Timeline), because a
phone's file date can be the day the file was copied to a new phone; else the phone's
file date (also the end); else the upload time. The place comes from the Timeline
visit at mid-meeting (unnamed places are named via OpenStreetMap, cached).

Audio over 48 MB is re-encoded (mono AAC, bitrate fitted to the length) for
Telegram's 50 MB bot limit; the vault keeps the original.

## Licence

AGPL-3.0-only, like the rest of this repository (`../../LICENSE`). Third-party models and attributions:
`../../NOTICE`.
