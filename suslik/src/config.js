// SPDX-License-Identifier: AGPL-3.0-only

// Runtime configuration, all from the environment (deployment settings: deploy/.env.example).
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { parseBotFileRoots } from './files.js';
import { ANDROID_CERT_SHA256 } from './pair-page.js';

/**
 * A secret from the environment, else from a file, else generated into that file (mode 600)
 * on first start. Keeps secrets out of compose files and process listings.
 */
export function fileSecret (value, file, bytes = 32) {
  if (value) return value;
  if (!file) return '';
  try {
    return fs.readFileSync(file, 'utf8').trim();
  } catch {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    const generated = crypto.randomBytes(bytes).toString('hex');
    fs.writeFileSync(file, generated + '\n', { mode: 0o600, flag: 'wx' });
    return generated;
  }
}

/**
 * An API key from the environment or a file; never generated (empty = feature off). A value that is an env
 * line (`NAME=...`, as an older install wrote into the key files, `NAME=` for a key it did not have) is no
 * key: sent, it is refused (401), and with it the feature would call a provider it has no key for.
 */
export function keyFile (value, file) {
  let key = value ? value.trim() : '';
  if (!value && file) {
    try { key = fs.readFileSync(file, 'utf8').trim(); } catch { key = ''; }
  }
  return /^[A-Z][A-Z0-9_]*=/.test(key) ? '' : key;
}

/**
 * SUSLIK_MEETINGS_<name>. Compatibility: deployments from before the meetings service joined this one set
 * MEETING_SYNC_<name>, read when the new name is unset.
 */
function meetingsEnv (env, name) {
  return env[`SUSLIK_MEETINGS_${name}`] || env[`MEETING_SYNC_${name}`];
}

export function loadConfig (env = process.env) {
  const dataDir = env.SUSLIK_DATA_DIR || path.resolve('data');
  return {
    port: Number(env.PORT || 8000),
    host: env.HOST || '0.0.0.0',
    dataDir,
    dbPath: env.SUSLIK_DB || path.join(dataDir, 'suslik.sqlite'),
    appDir: env.SUSLIK_APP_DIR || path.join(dataDir, 'app'),
    /** Directory holding the Firebase service-account key (*-firebase-adminsdk-*.json); empty = no Google push. */
    fcmDir: env.SUSLIK_FCM_DIR || '',
    /** Apple push (iPhone): the APNs .p8 key file, its key id and the team id; any missing = no Apple push. */
    apns: {
      keyFile: env.SUSLIK_APNS_KEY_FILE || '',
      keyId: env.SUSLIK_APNS_KEY_ID || '',
      teamId: env.SUSLIK_APNS_TEAM_ID || '',
      topic: env.SUSLIK_APNS_TOPIC || '',
      sandbox: env.SUSLIK_APNS_SANDBOX === '1' || env.SUSLIK_APNS_SANDBOX === 'true',
    },
    // Created by the first successful pairing; the setup status server reads it as "setup consumed".
    setupPairedFile: env.SUSLIK_SETUP_PAIRED_FILE || '',
    /** The bot's notify listener (internal network only) and its secret (generated into keys/ on first start). */
    botPort: Number(env.SUSLIK_BOT_PORT || 8002),
    /**
     * Address the bot listener binds. Loopback by default; the container image sets 0.0.0.0 (Dockerfile) because
     * OpenClaw reaches it over the docker network. The port is never published and every call needs the secret.
     */
    botHost: env.SUSLIK_BOT_HOST || '127.0.0.1',
    /**
     * Reverse proxies whose X-Forwarded-For is believed (comma list of IPs, CIDRs or host names; names are resolved
     * at start and every minute). Anything else is the client itself. Default: loopback only.
     */
    trustedProxies: (env.SUSLIK_TRUSTED_PROXIES ?? '127.0.0.1,::1').split(',').map((s) => s.trim()).filter(Boolean),
    // The owner's Obsidian vault, mounted read-only; empty = Notes off.
    vaultDir: env.SUSLIK_VAULT_DIR || '',
    /**
     * The assistant's workspace in the note viewer (workspace-docs.js): dir is it mounted read-only here (empty = off),
     * agentDir the same directory as the bot sees it, agentVaultDir the vault as the bot sees it (its note links'
     * paths are written relative to that).
     */
    workspace: {
      dir: env.SUSLIK_WORKSPACE_DIR || '',
      agentDir: env.SUSLIK_AGENT_WORKSPACE_DIR || '/home/node/.openclaw/workspace',
      agentVaultDir: env.SUSLIK_AGENT_VAULT_DIR ?? '/vault',
    },
    /** The assistant's learned skills (OpenClaw workshop), read-only; absent = no skill viewer. */
    skillsDir: env.SUSLIK_SKILLS_DIR || '/oc-agent/workshop-skills',
    botToken: fileSecret(env.SUSLIK_BOT_TOKEN, env.SUSLIK_BOT_TOKEN_FILE || path.join(dataDir, '..', 'keys', 'bot-notify.token')),
    /** The bot's MCP endpoint for the owner's Mac tools (mac-tools.js): its own secret, generated into keys/ on first start. */
    macToolsToken: fileSecret(env.SUSLIK_MAC_TOOLS_TOKEN, env.SUSLIK_MAC_TOOLS_TOKEN_FILE || path.join(dataDir, '..', 'keys', 'mac-tools.token')),
    /** Read-only records a person's dossier draws on (src/dossier.js); absent paths are skipped. */
    sources: {
      telegramBackup: env.SUSLIK_TELEGRAM_BACKUP_DIR || '/tg',
      telegramBusiness: env.SUSLIK_TELEGRAM_BUSINESS_DB || '/tg-business/messages.sqlite',
      assistantMemory: env.SUSLIK_ASSISTANT_MEMORY_DB || '/oc-agent/openclaw-agent.sqlite',
    },
    /** The meetings service behind Suslik's auth (/api/v1/meetings/*); its token stays on the server. */
    meetings: {
      url: meetingsEnv(env, 'URL') || '',
      token: keyFile(meetingsEnv(env, 'TOKEN'), meetingsEnv(env, 'TOKEN_FILE')),
    },
    /**
     * Tidy up (src/tidy.js): the local embedder (voyage-4-nano behind OpenAI's /v1/embeddings, the graph's own) and the
     * cheap model's calls per day (judging candidate groups, digests when combining, the new-chat hint). Empty URL = off.
     */
    tidy: {
      embedderUrl: env.SUSLIK_EMBEDDER_URL || '',
      perDay: Number(env.SUSLIK_TIDY_PER_DAY ?? 120),
    },
    /** New threads (src/new-thread.js): the naming model's digest calls per day. */
    newThread: { perDay: Number(env.SUSLIK_NEW_THREAD_PER_DAY ?? 60) },
    /** graph-tools' JSON graph routes (src/graphs.js) on the bot's compose network; empty = Graphs off. readOnlyCopy: it
     *  serves the experimental instance's read-only copy of the main graph (GRAPH_READ_ONLY_COPY=1): nothing cached. */
    graphTools: { url: env.GRAPH_TOOLS_URL || '', readOnlyCopy: env.GRAPH_READ_ONLY_COPY === '1' },
    /** Circles (src/contours.js): the circles directory (empty = off: the routes answer 404), graph-tools's bearer, and
     *  whether the keyring runs here (a contour can be locked away). */
    circles: { dir: env.SUSLIK_CIRCLES_DIR || '', bearerFile: env.SUSLIK_CIRCLES_BEARER_FILE || '', keyring: env.SUSLIK_KEYRING === 'on' },
    /** Circles phases 2 and 3 (src/circles-proxy.js): desk-core on `desk` (empty = off: the routes answer 404) and the
     *  gateway's bearer for it (stack/compose.yml names the file; scripts/stack-init.py writes it there). */
    desk: { url: env.SUSLIK_DESK_URL || '', bearerFile: env.SUSLIK_DESK_BEARER_FILE || '',
      // the genesis' way to the terminal's login where suslik-connect is off (frontdesk/circles_setup.py); empty: suslik-connect
      setup: { url: env.SUSLIK_CIRCLES_SETUP_URL || '', tokenFile: env.SUSLIK_CIRCLES_SETUP_BEARER_FILE || '' } },
    /** Task profiles for the owner's own agent (src/task-profiles.js; docs/CIRCLES.md §12b): on only with circles. */
    taskProfiles: env.SUSLIK_TASK_PROFILES === 'on',
    /** Characters of meeting context (summaries + transcripts) a chat started from meetings may carry. */
    meetingContextChars: Number(env.SUSLIK_MEETING_CONTEXT_CHARS) || 150_000,
    /** Characters of the context block the bot gets for a message's @-mentions (mentions.js). */
    mentionContextChars: Number(env.SUSLIK_MENTION_CONTEXT_CHARS) || 8_000,
    /** Log OpenClaw stream event timings and sizes (never text), for streaming diagnostics. */
    traceEvents: env.SUSLIK_TRACE_EVENTS === '1',
    /** Public origin of this service, used as the WebAuthn relying party. */
    publicOrigin: env.SUSLIK_PUBLIC_ORIGIN || 'https://suslik.example.com',
    /** Path prefix the reverse proxy strips before requests reach us (for links we render). */
    basePath: (env.SUSLIK_BASE_PATH ?? '/secure/suslik-app').replace(/\/$/, ''),
    /** Admin API for suslik-admin, bound to loopback inside the container only. */
    internalPort: Number(env.SUSLIK_INTERNAL_PORT || 8001),
    /** The apps' updates, read from their GitHub releases (app-releases.js). */
    appReleases: {
      enabled: (env.SUSLIK_APP_RELEASES || 'on') !== 'off',
      androidRepo: env.SUSLIK_ANDROID_RELEASES_REPO ?? 'jagajaga/suslik-android',
      macRepo: env.SUSLIK_MAC_RELEASES_REPO ?? 'jagajaga/suslik-mac',
      /** Sparkle's public EdDSA key the Mac zips must verify with (the official builds' SUPublicEDKey). */
      macPublicKey: env.SUSLIK_MAC_ED_PUBLIC_KEY || '5yTufoyBX2WrT7MyktBhaCcNllGtlIGfEHhwHkOs8+0=',
      /** Only for releases that are not public: a read-only token. Never generated. */
      token: keyFile(env.SUSLIK_RELEASES_TOKEN, env.SUSLIK_RELEASES_TOKEN_FILE || path.join(dataDir, '..', 'keys', 'releases-token')),
      everyMs: Math.max(60, Number(env.SUSLIK_APP_RELEASES_EVERY_S) || 600) * 1000,
      /** experimental: an experimental instance (docs/CHANNELS.md), whose apps are the separate "Suslik Exp" builds: only
       *  `exp-` releases and their own asset names. Anything else: the update channel decides (stable or upstream). */
      channel: env.SUSLIK_APP_CHANNEL === 'experimental' ? 'experimental' : null,
      api: env.SUSLIK_GITHUB_API || 'https://api.github.com',
    },
    /** 32-byte key (hex or base64) that encrypts the TOTP secret at rest. */
    secretKey: fileSecret(env.SUSLIK_SECRET_KEY, env.SUSLIK_SECRET_KEY_FILE),
    /** The owner's first name as the bot and the apps use it. */
    ownerName: env.SUSLIK_OWNER_NAME || 'Owner',
    /** What the installer left off (graph state from SUSLIK_GRAPH_STATE; meetings need a service URL): start-up notices say so. */
    /** Monthly AI spend watch (src/spend.js): off when the limit is 0 or the provider is a subscription. */
    spend: {
      limitUsd: Number(env.SUSLIK_AI_MONTHLY_LIMIT_USD) || 0,
      provider: env.SUSLIK_AI_PROVIDER || '',
      ledgerFiles: (env.SUSLIK_SPEND_LEDGERS || '').split(',').filter(Boolean),
      importLedger: env.SUSLIK_MEMORY_IMPORT_DIR ? path.join(env.SUSLIK_MEMORY_IMPORT_DIR, 'ledger.json') : '',
      everyMs: 15 * 60_000,
    },
    setup: {
      graphState: env.SUSLIK_GRAPH_STATE || 'on',
      /** The setup page's optional keys it was not given (scripts/setup_boot.py SETUP_FEATURES_OFF). */
      featuresOff: String(env.SUSLIK_SETUP_FEATURES_OFF || '').split(',').filter((k) => /^[A-Z][A-Z0-9_]*$/.test(k)),
      /** The services the owner chose to finish in the app on the setup page (scripts/setup_boot.py SETUP_CONNECT_IN_APP). */
      connectInApp: String(env.SUSLIK_SETUP_CONNECT_IN_APP || '').split(',').filter((k) => /^[a-z][a-z0-9-]{0,23}$/.test(k)),
    },
    /** The host's memory-import status (scripts/memory_import.py writes status.json there); empty: none to show. */
    memoryImportDir: env.SUSLIK_MEMORY_IMPORT_DIR || '',
    // The owner's cap for the memory import (Memory ▸ Your cap): owner-cap.json in the feeders' subscription-cap
    // directory, which they read at their next check. Empty = the cap is set on the server only (501).
    memoryImportCapFile: env.SUSLIK_MEMORY_IMPORT_CAP_FILE || '',
    // The AI the import runs on, when its status does not say yet: subscription | api-key.
    memoryImportAi: env.SUSLIK_MEMORY_IMPORT_AI || '',
    // Memory ▸ a source's setup (src/sources.js): the owner's settings and requests, and the host's status.json,
    // in this server's data directory, where the host's `sources` job (scripts/sources.py) reads and writes them.
    sourcesDir: env.SUSLIK_SOURCES_DIR || path.join(dataDir, 'sources'),
    // The owner's current time zone (src/owner-zone.js): his devices' reports and his override, and the host's
    // decision (scripts/owner_zone.py), next to sources/.
    ownerZoneDir: env.SUSLIK_OWNER_ZONE_DIR || path.join(env.SUSLIK_SOURCES_DIR ? path.dirname(env.SUSLIK_SOURCES_DIR) : dataDir, 'owner-zone'),
    /**
     * Live meeting assistant (src/live.js): questions during a call and its meeting record go to the bot (OpenClaw, on
     * the owner's Claude subscription), one session per call. The routine model is for v2's standing watchers.
     */
    live: {
      model: env.SUSLIK_LIVE_MODEL || 'anthropic/claude-sonnet-5-5',
      thinking: env.SUSLIK_LIVE_THINKING || 'low',
      routineModel: env.SUSLIK_LIVE_ROUTINE_MODEL || 'anthropic/claude-haiku-4-5',
      idleEndMinutes: Number(env.SUSLIK_LIVE_IDLE_END_MIN || 45),
      startsPerDay: Number(env.SUSLIK_LIVE_STARTS_PER_DAY || 30),
      asksPerMinute: Number(env.SUSLIK_LIVE_ASKS_PER_MIN || 6),
      asksPerHour: Number(env.SUSLIK_LIVE_ASKS_PER_HOUR || 60),
    },
    botName: env.SUSLIK_BOT_NAME || 'Suslik Assistant',
    /** XKB keyboard layouts the owner types on ("us,ru"): search reads a word typed on the wrong one (keyboard.js). */
    keyboardLayouts: (env.SUSLIK_KEYBOARD_LAYOUTS || '').split(',').map((s) => s.trim()).filter(Boolean),
    /** Times the bot reads in a reply's quote line ("12:06"); an IANA zone, UTC by default. */
    timeZone: env.SUSLIK_TIME_ZONE || 'UTC',
    /** Android app signing certificate SHA-256 (AA:BB:..), for passkeys (assetlinks.json). */
    appCertSha256: (env.SUSLIK_APP_CERT_SHA256 || '').split(',').map((s) => s.trim()).filter(Boolean),
    /** The Android release certificate's SHA-256 (AA:BB:..), for link handling (assetlinks.json); unset = the release key's. */
    androidCertSha256: (env.SUSLIK_ANDROID_CERT_SHA256 || '').trim() || ANDROID_CERT_SHA256,
    appPackage: env.SUSLIK_APP_PACKAGE || 'me.jagajaga.suslik',
    openclaw: {
      url: env.OPENCLAW_URL || 'ws://openclaw-gateway:18789/',
      agentId: env.OPENCLAW_AGENT_ID || 'main',
      /** Identity header and forwarded address for the trusted-proxy auth path. */
      proxyUser: env.OPENCLAW_PROXY_USER || 'suslik-gateway',
      proxyClientIp: env.OPENCLAW_PROXY_CLIENT_IP || '10.99.0.1',
      password: env.OPENCLAW_PASSWORD || '',
      identityFile: env.OPENCLAW_IDENTITY_FILE || path.join(dataDir, 'openclaw-device.json'),
    },
    /** Uploads land here; deployed, this is OpenClaw's media/inbound/suslik so the agent can read them. */
    uploadsDir: env.SUSLIK_UPLOADS_DIR || path.join(dataDir, 'uploads'),
    /** The uploads directory as the agent sees it (paths in prompts). */
    agentUploadsDir: env.SUSLIK_AGENT_UPLOADS_DIR || env.SUSLIK_UPLOADS_DIR || path.join(dataDir, 'uploads'),
    /** OpenClaw's media directory (read-only), resolves media://inbound/... and media://outbound/... */
    mediaDir: env.SUSLIK_MEDIA_DIR || '',
    /** After a run ends its rows are read again at these delays (ms): OpenClaw adds a reply's files to the row after sending it. */
    filesRecheckMs: String(env.SUSLIK_FILES_RECHECK_MS ?? '1000,6000').split(',').map(Number).filter((n) => Number.isFinite(n) && n >= 0),
    /** Suslik's copies of files the bot attached as OpenClaw managed media (fetched once over its HTTP). */
    botMediaDir: env.SUSLIK_BOT_MEDIA_DIR || path.join(dataDir, 'bot-media'),
    /**
     * Directories the bot attaches files from besides its media ("agentDir=localDir,..."; deployed: its workspace,
     * mounted read-only). Such a file is copied into botMediaDir the first time a reply names it.
     */
    botFileRoots: parseBotFileRoots(env.SUSLIK_BOT_FILE_ROOTS),
    botFileMaxBytes: Number(env.SUSLIK_BOT_FILE_MAX_MB || 64) * 2 ** 20,
    // The owner's phone ↔ the host's self-administration (secure.js; the bot's selfadmin/appops.py).
    secureDir: env.SUSLIK_SECURE_DIR || path.join(dataDir, 'secure'),
    // Settings → Secrets (secrets.js): the web panel's internal JSON API (the bot's secrets-panel/app.py, port 8001)
    // and the token the host made for it. Empty URL = the section is off (501).
    // Settings ▸ Connections, and Settings ▸ Secrets without the web panel (connect.js): the stack's connector
    // (scripts/connector.py, service suslik-connect). Empty URL = off (501).
    connect: {
      url: env.SUSLIK_CONNECT_URL || '',
      tokenFile: env.SUSLIK_CONNECT_TOKEN_FILE || '/keys/connect.token',
    },
    secretsPanel: {
      url: env.SECRETS_PANEL_URL || '',
      tokenFile: env.SECRETS_PANEL_TOKEN_FILE || '/keys/secrets-panel.token',
      publicUrl: env.SECRETS_PANEL_PUBLIC_URL || 'https://suslik.example.com/secure/secrets/',
    },
    maxUploadBytes: Number(env.SUSLIK_MAX_UPLOAD_MB || 4096) * 2 ** 20,
    /** Files up to this size also go inline in chat.send (base64 in a 25 MiB frame). */
    inlineMaxBytes: Number(env.SUSLIK_INLINE_MAX_MB || 15) * 2 ** 20,
    /** Owner sign-in through Authelia (empty url = only local accounts). */
    authelia: {
      url: env.AUTHELIA_URL || '',
      host: env.AUTHELIA_HOST || 'suslik.example.com',
      /** Authelia users allowed into Suslik (none unless set); everyone else is refused. They all map to the owner. */
      allowedUsers: (env.AUTHELIA_ALLOWED_USERS ?? '').split(',').map((s) => s.trim()).filter(Boolean),
    },
    /**
     * Owner messages the bot did not take yet (OpenClaw down or restarting) wait in the outbox and are
     * delivered when it is back; after this long they are marked failed for the app's Resend.
     */
    outboxGiveUpMs: Number(env.SUSLIK_OUTBOX_GIVE_UP_MIN ?? 30) * 60_000,
    /** Milliseconds between paced reveals of a bot reply (0 = send text as it arrives). */
    paceMs: Number(env.SUSLIK_PACE_MS ?? 40),
    /** Show Telegram thread sessions of the bot as (read-only) chats. */
    showTelegramSessions: (env.SUSLIK_SHOW_TELEGRAM ?? '1') !== '0',
    /**
     * Copy of every owner chat in a forum topic of his Telegram DM with the bot (telegram-mirror.js).
     * Needs the bot token (key file) and the DM's chat id; the owner can switch it off in the app.
     */
    telegramMirror: {
      enabled: (env.SUSLIK_TELEGRAM_MIRROR ?? '1') !== '0',
      token: keyFile(env.SUSLIK_TELEGRAM_TOKEN, env.SUSLIK_TELEGRAM_TOKEN_FILE),
      chatId: (env.SUSLIK_TELEGRAM_CHAT_ID || '').trim(),
      apiBase: env.SUSLIK_TELEGRAM_API || 'https://api.telegram.org',
      /** OpenClaw's session key of a DM topic (session.dmScope main). */
      topicKey: env.SUSLIK_TELEGRAM_TOPIC_KEY || 'agent:{agent}:main:thread:{chat}:{thread}',
      /** Existing chats: fork their session into the topic's on the next message (two-way). */
      fork: (env.SUSLIK_TELEGRAM_FORK ?? '1') !== '0',
      settleMs: Number(env.SUSLIK_TELEGRAM_SETTLE_MS ?? 2500),
      renameDelayMs: Number(env.SUSLIK_TELEGRAM_RENAME_MS ?? 3000),
      /** A one-way topic the owner wrote in: fork its chat into that session once quiet this long. */
      adoptDelayMs: Number(env.SUSLIK_TELEGRAM_ADOPT_MS ?? 90_000),
    },
    /** Chat names (cheap LLM) and avatars (image model), see src/naming.js, src/avatars.js. */
    ai: {
      /**
       * Claude calls go through the owner's Claude subscription first (src/claude.js): the token of OpenClaw's
       * auth profile anthropic:manual, in its state database (mounted read-only at /oc-state). Empty = API key only.
       */
      claudeTokenDb: env.SUSLIK_CLAUDE_TOKEN_DB ?? '/oc-state/openclaw.sqlite',
      /** Fallback only: used when there is no subscription token or it is refused (401) or rate-limited (429). */
      anthropicKey: keyFile(env.SUSLIK_ANTHROPIC_KEY, env.SUSLIK_ANTHROPIC_KEY_FILE),
      openaiKey: keyFile(env.SUSLIK_OPENAI_KEY, env.SUSLIK_OPENAI_KEY_FILE),
      namingModel: env.SUSLIK_NAMING_MODEL || 'claude-haiku-4-5',
      namingFallbackModel: env.SUSLIK_NAMING_FALLBACK_MODEL || 'gpt-4o-mini',
      namingPerDay: Number(env.SUSLIK_NAMING_PER_DAY ?? 300),
      /** Folders (src/folders.js): the whole-account pass uses a stronger model, filing one chat the naming model. */
      foldersModel: env.SUSLIK_FOLDERS_MODEL || 'claude-sonnet-5',
      foldersPerDay: Number(env.SUSLIK_FOLDERS_PER_DAY ?? 60),
      /** The organiser's open-loop check (cheap model, src/organiser.js): calls a day, inside the memory share. */
      organiserChecksPerDay: Number(env.SUSLIK_ORGANISER_CHECKS_PER_DAY ?? 6),
      imageModel: env.SUSLIK_AVATAR_MODEL || 'gpt-image-1-mini',
      imageQuality: env.SUSLIK_AVATAR_QUALITY || 'low',
      avatarsPerDay: Number(env.SUSLIK_AVATARS_PER_DAY ?? 40),
      avatarsDir: env.SUSLIK_AVATARS_DIR || path.join(dataDir, 'avatars'),
      /** Name and draw existing chats in the background, a few per minute. */
      backfill: (env.SUSLIK_AI_BACKFILL ?? '1') !== '0',
    },
    /** Read aloud (src/tts.js): ElevenLabs, key in a file; empty key = off (the app uses the phone's voice). */
    tts: {
      apiKey: keyFile(env.SUSLIK_ELEVENLABS_KEY, env.SUSLIK_ELEVENLABS_KEY_FILE),
      apiBase: (env.SUSLIK_ELEVENLABS_API || 'https://api.elevenlabs.io').replace(/\/$/, ''),
      /** Low-latency multilingual model (one voice through Russian and English); the fallback if it is refused. */
      model: env.SUSLIK_TTS_MODEL || 'eleven_v4_turbo',
      fallbackModel: env.SUSLIK_TTS_FALLBACK_MODEL || 'eleven_flash_v2_5',
      format: env.SUSLIK_TTS_FORMAT || 'mp3_44100_64',
      /** Characters read per request (longer answers are cut at a sentence) and per day (UTC, all accounts). */
      maxChars: Number(env.SUSLIK_TTS_MAX_CHARS ?? 5000),
      dayChars: Number(env.SUSLIK_TTS_DAY_CHARS ?? 40_000),
      cacheDir: env.SUSLIK_TTS_CACHE_DIR || path.join(dataDir, 'tts-cache'),
      cacheBytes: Number(env.SUSLIK_TTS_CACHE_MB ?? 300) * 2 ** 20,
      timeoutMs: Number(env.SUSLIK_TTS_TIMEOUT_MS ?? 120_000),
    },
    login: {
      /** Failures from one client address before that address is locked out. */
      maxFailures: Number(env.SUSLIK_LOGIN_MAX_FAILURES || 5),
      /** Failures naming one local account before that name is locked (sign-in without a name still works). */
      userMaxFailures: Number(env.SUSLIK_LOGIN_USER_MAX_FAILURES || 10),
      /**
       * Failures from everywhere within one lockout window before password + code sign-in pauses for everyone.
       * Passkeys (nothing to guess) and Authelia sign-in stay open, so the owner is never locked out by it.
       */
      globalMaxFailures: Number(env.SUSLIK_LOGIN_GLOBAL_MAX_FAILURES || 50),
      lockoutMs: Number(env.SUSLIK_LOGIN_LOCKOUT_MS || 15 * 60_000),
      perIpPerMinute: Number(env.SUSLIK_LOGIN_PER_IP_PER_MINUTE || 10),
    },
  };
}
