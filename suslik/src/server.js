// SPDX-License-Identifier: AGPL-3.0-only

// HTTP + WebSocket API for the Suslik app (contract: docs/API.md).
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import Fastify from 'fastify';
import websocket from '@fastify/websocket';
import {
  generateAuthenticationOptions, generateRegistrationOptions,
  verifyAuthenticationResponse, verifyRegistrationResponse,
} from '@simplewebauthn/server';
import { AuthError, OWNER_ID } from './auth.js';
import { PairError } from './pairing.js';
import { pairPage, assetLinks } from './pair-page.js';
import { linkedDiagram, toolFields } from './agent-diagram.js';
import { BridgeError } from './bridge.js';
import { mergeDuplicateReplies } from './reply-dupes.js';
import { FolderError } from './folders.js';
import { TidyError } from './tidy.js';
import { NewThreadError } from './new-thread.js';
import { startAddonChat } from './addon-chat.js';
import { DossierError } from './dossier.js';
import { LINK_CSP, LINK_PERMISSIONS } from './widgets.js';
import { nowSec } from './db.js';
import { FileError, parseRange } from './files.js';
import { cleanDiagnostics, diagnosticsLine } from './diagnostics.js';
import { registerMeetingsProxy } from './meetings-proxy.js';
import { InboxError } from './inbox.js';
import { NotesError } from './notes.js';
import { SkillError } from './skills.js';
import { registerTts } from './tts.js';
import { SecureError, registerSecure } from './secure.js';
import { registerMacUpdates } from './mac-updates.js';
import { registerUpdates } from './updates.js';
import { registerGraphs } from './graphs.js';
import { MemoryImport, registerMemoryImport } from './memory-import.js';
import { Sources, registerSources } from './sources.js';
import { HEADER as ZONE_HEADER, OwnerZone, registerOwnerZone } from './owner-zone.js';
import { registerLive } from './live.js';
import { isApnsToken } from './push.js';
import { registerSecrets } from './secrets.js';
import { ConnectError, registerConnect, registerGoogleCallback, registerGoogleSetupLink } from './connect.js';
import { registerConnectors, registerConnectorCallback, registerBotConnectors } from './connectors.js';
import { Extensions, registerExtensions } from './extensions.js';
import { registerCompression } from './compress.js';
import { Idempotency, registerIdempotency } from './idempotency.js';
import { registerConditionalGet } from './conditional.js';
import { previewChars, previewChats, previewInbox } from './previews.js';
import { trustedProxies } from './trusted-proxies.js';
import { registerMacMcp } from './mac-tools.js';
import { registerAgentsContract } from './agents-contract.js';
import { PersonalAgents, registerPersonalAgents, templates } from './personal-agents.js';

/** The bot's MCP endpoint for the owner's Mac tools (mac-tools.js). */
export const MAC_MCP_PATH = '/internal/mcp/mac';

function bearer (req) {
  const h = req.headers.authorization || '';
  return h.startsWith('Bearer ') ? h.slice(7).trim() : '';
}

/** "AB:CD:.." SHA-256 cert fingerprint -> android:apk-key-hash origin used by Credential Manager. */
export function apkKeyHashOrigin (fingerprint) {
  const hex = fingerprint.replace(/:/g, '');
  return `android:apk-key-hash:${Buffer.from(hex, 'hex').toString('base64url')}`;
}

function escapeHtml (s) {
  return s.replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
}

/** Signed-in devices of userId with what each last reported (and whether it has a push token). */
export function deviceDiagnostics (db, userId, push = null) {
  return db.prepare('SELECT id, name, method, created_at, last_seen_at, diagnostics, diagnostics_at FROM devices WHERE user_id = ? AND revoked_at IS NULL ORDER BY last_seen_at DESC')
    .all(userId).map((d) => ({
      id: d.id, name: d.name, method: d.method, createdAt: d.created_at, lastSeenAt: d.last_seen_at,
      reportedAt: d.diagnostics_at || null, report: d.diagnostics ? JSON.parse(d.diagnostics) : null,
      pushTokenStored: !!push?.hasToken(d.id),
    }));
}

/** Loopback-only admin API used by suslik-admin inside the container (test accounts). */
export function buildInternalServer ({ auth, bridge, pairing = null, setupLinks = null, files = null, db = null, push = null, notifyTest = null, tts = null, inbox = null, notify = null, folders = null }) {
  const app = Fastify({ logger: false });
  // Folders of an account (suslik-admin folders <user>), and a re-sort started by hand (it runs in the background for
  // minutes; poll the GET until building is false). Same queue as the app's own rebuild, so never two at once.
  app.get('/internal/folders/:userId', async (req, reply) => {
    if (!folders) return reply.code(501).send({ error: 'Folders are not enabled on this server' });
    return folders.view(Number(req.params.userId));
  });
  app.post('/internal/folders/:userId/organise', async (req, reply) => {
    const user = auth.user(Number(req.params.userId));
    if (!folders) return reply.code(501).send({ error: 'Folders are not enabled on this server' });
    if (!user) return reply.code(404).send({ error: 'No such account' });
    folders.rebuild(user.id);
    return { queued: true, building: folders.view(user.id).building };
  });
  app.post('/internal/notify-test', async (req, reply) => {
    if (!notifyTest) return reply.code(501).send({ error: 'not available' });
    const r = await notifyTest((req.body || {}).deviceId);
    return r.error ? reply.code(404).send(r) : r;
  });
  // Device diagnostics of every account (docker exec suslik-gateway wget -qO- http://127.0.0.1:<internal>/internal/devices/diagnostics).
  app.get('/internal/devices/diagnostics', async () => ({
    users: db ? auth.users().map((u) => ({ id: u.id, name: u.name, devices: deviceDiagnostics(db, u.id, push) })) : [],
  }));
  app.get('/internal/users', async () => ({ users: auth.users() }));
  // A pairing code for the owner's next device (suslik-admin pair-code).
  app.post('/internal/pair/codes', async (req, reply) => {
    if (!pairing) return reply.code(501).send({ error: 'Pairing is not enabled on this server' });
    // {setup: true}: the setup page's code (pairing.js mint), valid until the first device pairs, for a day at most.
    const { code, expires } = pairing.mint({ setup: req.body?.setup === true });
    return { pair_code: code, pair_expires: expires };
  });
  // A one-time "Sign in with Google" link for the setup page (suslik-admin setup-link; setup-links.js).
  app.post('/internal/setup/link', async (req, reply) => {
    if (!setupLinks) return reply.code(501).send({ error: 'Setup links are not enabled on this server' });
    return setupLinks.mint('google');
  });
  // First-run owner credentials (suslik-admin setup-owner): printed once; 409 when the owner is already set up.
  app.post('/internal/setup/owner', async (req, reply) => {
    try {
      const { username, password, totpUri } = auth.bootstrapOwner();
      return { username, password, totp_uri: totpUri };
    } catch (e) {
      if (e instanceof AuthError) return reply.code(e.status).send({ error: e.message });
      throw e;
    }
  });
  app.post('/internal/test-users', async (req) => auth.createTestUser((req.body || {}).name || 'test'));
  app.delete('/internal/test-users/:id', async (req, reply) => {
    const id = Number(req.params.id);
    const user = auth.user(id);
    if (!user || user.role !== 'test') return reply.code(404).send({ error: 'No such test account' });
    const chats = await bridge.deleteUserChats(id);
    files?.deleteUserFiles(id);
    inbox?.dropUser(id);
    auth.deleteUser(id);
    return { deleted: true, chats };
  });
  // A bot notification for a test account (live check of POST /internal/notify without touching the owner's inbox).
  app.post('/internal/test-users/:id/notify', async (req, reply) => {
    const user = auth.user(Number(req.params.id));
    if (!notify || !user || user.role !== 'test') return reply.code(404).send({ error: 'No such test account' });
    try {
      return await notify(user.id, req.body);
    } catch (e) {
      if (e.status) return reply.code(e.status).send({ error: e.message });
      throw e;
    }
  });
  // Read aloud: a test account may use it for a live check (the grant goes with the account); usage by day.
  app.post('/internal/tts-grants/:id', async (req, reply) => {
    const user = auth.user(Number(req.params.id));
    if (!tts || !user || user.role !== 'test') return reply.code(404).send({ error: 'No such test account' });
    tts.grant(user.id, true);
    return { granted: user.id };
  });
  app.get('/internal/tts/usage', async () => ({ usage: tts ? tts.usage(14) : [], limits: tts ? { perRequest: tts.cfg.maxChars, perDay: tts.cfg.dayChars } : null }));
  // Attaches a file from the bot's media directory to a bot message (repairing a reply whose file was lost).
  app.post('/internal/chats/:id/messages/:mid/attach', async (req, reply) => {
    try {
      return bridge.attachBotFile(req.params.id, req.params.mid, (req.body || {}).media, { telegram: (req.body || {}).telegram !== false });
    } catch (e) {
      return reply.code(e.status || 500).send({ error: e.message });
    }
  });
  // Reads a chat's transcript again (repairing replies whose files were not attached at the time).
  app.post('/internal/chats/:id/resync', async (req, reply) => {
    try {
      return await bridge.resyncChat(req.params.id, (req.body || {}).limit);
    } catch (e) {
      return reply.code(e.status || 500).send({ error: e.message });
    }
  });
  // Bot replies shown twice (reply-dupes.js): lists them, or merges them with `apply` (devices are told).
  app.post('/internal/messages/merge-duplicates', async (req) => mergeDuplicateReplies(bridge, { apply: (req.body || {}).apply === true }));
  // Hides messages in a chat on every device of its owner, as the app's own delete does (cleaning up a bad bot reply).
  app.post('/internal/chats/:id/messages/delete', async (req, reply) => {
    const chat = bridge.store.chatById(Number(req.params.id));
    if (!chat) return reply.code(404).send({ error: 'Chat not found' });
    return bridge.deleteMessages(chat.id, (req.body || {}).messageIds, chat.user_id);
  });
  return app;
}

// A /pair link carries the pairing code in its query: the request log keeps the path and drops the query (contract §5),
// both in the request line and in any message that quotes the URL (a 404 names the route it did not find). So does
// Google's answer to "Link account" (its code), and the setup page's one-time Google link (its token).
const PAIR_QUERY = /(\/oauth\/mcp\/callback|\/pair[^\s?]*|\/api\/v1\/connect\/[a-z]+\/(?:callback|from-setup))\?\S*/g;
const redactPairQuery = (s) => (typeof s === 'string' ? s.replace(PAIR_QUERY, '$1') : s);
function loggerOptions (log) {
  if (!log) return false;
  return {
    ...(log === true ? {} : log),
    serializers: {
      req: (req) => ({ method: req.method, url: redactPairQuery(req.url), host: req.host, remoteAddress: req.ip }),
    },
    hooks: {
      logMethod (args, method) {
        method.apply(this, args.map(redactPairQuery));
      },
    },
  };
}

export function buildServer ({ config, auth, bridge, store, pairing = null, macTools = null, files = null, authelia = null, avatars = null, folders = null, organiser = null, tidy = null, newThread = null, push = null, inbox = null, vault = null, workspace = null, tts = null, dossiers = null, secure = null, secrets = null, connect = null, setupLinks = null, connectors = null, skills = null, find = null, mentions = null, graphs = null, live = null, memoryImport = null, sources = null, ownerZone = null, siteIcons = null, idempotency = null, log = false, requestLog = null, heartbeatMs = 30_000 }) {
  // Behind reverse proxies: the client address is the rightmost hop that is not one of config.trustedProxies.
  const proxies = trustedProxies(config.trustedProxies || ['127.0.0.1', '::1']);
  const app = Fastify({ logger: loggerOptions(log), trustProxy: proxies.trust, bodyLimit: 2 * 1024 * 1024 });
  app.addHook('onClose', async () => proxies.stop());
  // ETag + Cache-Control on GET /api/v1/* JSON answers, 304 on If-None-Match (src/conditional.js); before compression, so
  // the ETag is of the JSON itself, and before any route, so every route has it.
  registerConditionalGet(app);
  // Idempotency-Key on signed-in writes (src/idempotency.js): the answer is kept before compression encodes it.
  const idem = idempotency || (store.db ? new Idempotency({ db: store.db }) : null);
  const claimIdempotencyKey = idem ? registerIdempotency(app, idem) : async () => {};
  // This server's id for /me (db.js server_identity); '' with a store that has no database (tests).
  const serverId = store.db?.prepare('SELECT value FROM server_identity WHERE id = 1').get()?.value || '';
  // JSON answers of 1 KB and more brotli/gzip encoded per Accept-Encoding (src/compress.js); first, so every route has it.
  registerCompression(app);
  // 8 MB: the Mac's local tools answer with screenshots on this socket (mac-tools.js); everything else is small.
  app.register(websocket, { options: { maxPayload: 8 * 1024 * 1024 } });

  const rpID = new URL(config.publicOrigin).hostname;
  const origins = [config.publicOrigin, ...config.appCertSha256.map(apkKeyHashOrigin)];
  const sockets = new Set();

  // userId null = every account (connection state); otherwise only that account's devices.
  const broadcast = (event, userId = null) => {
    const data = JSON.stringify(event);
    for (const s of sockets) {
      if (s.readyState === 1 && (userId == null || s.suslikUser === userId)) s.send(data);
    }
  };
  // Every live socket is pinged; one that has not answered the previous ping is dropped. A device that went away
  // without a close (asleep, off the network, a router that forgot the connection) otherwise keeps a socket here that
  // swallows its events and counts as live, so it gets no push either. The pings also keep the connection's NAT
  // entries warm while nothing else is said (the owner's Mac, sat on such a dead connection for hours).
  const heartbeat = heartbeatMs > 0 && setInterval(() => {
    for (const s of sockets) {
      if (s.readyState !== 1) continue;
      if (s.suslikPinged) { s.terminate(); continue; }
      s.suslikPinged = true;
      s.ping();
    }
  }, heartbeatMs);
  if (heartbeat) heartbeat.unref();
  bridge.on('chat', (chat, userId) => broadcast({ type: 'chat', chat }, userId));
  bridge.on('message', (message, userId) => broadcast({ type: 'message', message }, userId));
  // A widget's new data (widgets.js `tell`): the message again for the apps, news for nothing else.
  bridge.on('widget', (message, userId) => broadcast({ type: 'message', message }, userId));
  bridge.on('typing', (t, userId) => broadcast({ type: 'typing', ...t }, userId));
  // Thinking steps: live sockets only (no push, no Telegram copy, nothing stored).
  bridge.on('activity', (activity, userId) => broadcast({ type: 'activity', activity }, userId));
  // Background work (sub-agents working for a chat): every change of a task's snapshot.
  bridge.on('background', (background, userId) => broadcast({ type: 'background', background }, userId));
  bridge.on('chat.deleted', (d, userId) => broadcast({ type: 'chat.deleted', ...d }, userId));
  bridge.on('messages.deleted', (d, userId) => broadcast({ type: 'messages.deleted', ...d }, userId));
  bridge.on('folders', (view, userId) => broadcast({ type: 'folders', ...view }, userId));
  bridge.on('organiser', (view, userId) => broadcast({ type: 'organiser', ...view }, userId));
  // Tidy up (tidy.js): the groups of similar chats and the combines that can be undone, whenever they change.
  bridge.on('tidy', (view, userId) => broadcast({ type: 'tidy', ...view }, userId));
  // Pins and favourites on every device at once (pins.js): the whole pinned order, one star taken or given.
  bridge.on('pins', (pins, userId) => broadcast({ type: 'pins', ...pins }, userId));
  bridge.on('favourite', (f, userId) => broadcast({ type: 'favourite', ...f }, userId));
  // A chat's unsent draft changed (drafts.js): every device of the account, the one that typed it included.
  bridge.on('draft', (draft, userId) => broadcast({ type: 'draft', draft }, userId));
  const deviceOf = (req) => ({ id: req.device.id, name: req.device.name });
  // Devices without a live socket get a content-free Google push instead (see push.js).
  if (push) {
    push.isLive = (deviceId) => [...sockets].some((s) => s.readyState === 1 && s.suslikDevice === deviceId);
    // A muted chat wakes nobody: the reply is there when the app next comes to the front.
    bridge.on('message', (message, userId) => { if (!store.chatById(message.chatId)?.muted) push.onMessage(message, userId); });
    bridge.on('chat.deleted', (d, userId) => { push.wake(userId, { kind: 'deleted', chatId: d.chatId ?? d.id }); });
  }
  bridge.on('status', (s) => broadcast({ type: 'status', ...s }));

  /** A new bot notification: live sockets get it at once, the rest a content-free push. */
  app.decorate('deliverInbox', async (userId, item) => {
    broadcast({ type: 'inbox', item: { id: item.id } }, userId);
    if (push) await push.wake(userId, { kind: 'inbox', id: item.id });
  });

  /** Admin test: a notification to one device, by its push (Google or Apple) if it has a token and over its live socket if open. */
  app.decorate('notifyTest', async (deviceId) => {
    const d = deviceId
      ? store.db.prepare('SELECT id, user_id, name FROM devices WHERE id = ? AND revoked_at IS NULL').get(Number(deviceId))
      : store.db.prepare('SELECT id, user_id, name FROM devices WHERE user_id = 1 AND revoked_at IS NULL ORDER BY last_seen_at DESC LIMIT 1').get();
    if (!d) return { error: 'no such signed-in device' };
    const out = { deviceId: d.id, device: d.name, paths: [] };
    const provider = push?.providerFor(d.id) || null;
    const key = provider === 'apns' ? 'apns' : 'fcm';
    const name = key === 'apns' ? 'apple push' : 'google push';
    if (provider && push.providerEnabled(provider)) {
      try {
        out[key] = await push.sendTo(d.id, { kind: 'test', sentAt: String(Date.now()) });
        if (out[key] === 'sent') out.paths.push(key);
      } catch (e) {
        out[key] = `error: ${e.message}`;
      }
    } else if (provider) {
      out[key] = `${name} is off on this server`;
    } else {
      out.fcm = push?.enabled ? 'no token registered for this device' : 'push is off on this server';
    }
    const live = [...sockets].filter((s) => s.readyState === 1 && s.suslikDevice === d.id);
    for (const s of live) s.send(JSON.stringify({ type: 'notify.test', at: Date.now() }));
    out.websocket = live.length ? `sent on ${live.length} open socket(s)` : 'no open socket';
    if (live.length) out.paths.push('websocket');
    return out;
  });

  app.setErrorHandler((err, req, reply) => {
    if (err instanceof PairError) {
      if (err.retryAfter) reply.header('Retry-After', err.retryAfter);
      return reply.code(err.status).send({ code: err.code });
    }
    // A body that is not JSON on the pairing route is just a wrong code: nothing tells a guesser more.
    if (req.url.split('?')[0] === '/api/v1/pair' && (err.validation || (err.statusCode >= 400 && err.statusCode < 500))) {
      return reply.code(401).send({ code: 'pair_invalid' });
    }
    if (err instanceof AuthError || err instanceof BridgeError || err instanceof FileError || err instanceof InboxError || err instanceof NotesError || err instanceof FolderError || err instanceof DossierError || err instanceof SecureError || err instanceof SkillError) {
      if (err.retryAfterMs) reply.header('Retry-After', Math.ceil(err.retryAfterMs / 1000));
      const body = { error: err.message };
      if (err instanceof NotesError && err.code) body.code = err.code;
      if (err.offset !== undefined) {
        body.offset = err.offset;
        reply.header('Upload-Offset', err.offset);
      }
      return reply.code(err.status).send(body);
    }
    if (err instanceof TidyError || err instanceof NewThreadError) return reply.code(err.status).send({ error: err.message, ...(err.body || {}) });
    if (err.validation || err.statusCode === 400) {
      return reply.code(400).send({ error: err.message });
    }
    if (err.code && String(err.code).toUpperCase() === err.code && err.message) {
      req.log?.warn?.(err);
      return reply.code(502).send({ error: 'The assistant could not do that right now. Try again in a minute.' });   // its own words are in the log
    }
    req.log?.error?.(err);
    return reply.code(err.statusCode || 500).send({ error: 'Internal error' });
  });

  const zones = ownerZone || new OwnerZone({ dir: config.ownerZoneDir || path.join(config.dataDir || 'data', 'owner-zone'), fallback: config.timeZone || 'UTC' });
  const requireDevice = async (req) => {
    const device = auth.authenticate(bearer(req));
    if (!device) throw new AuthError(401, 'Not signed in');
    req.device = device;
    if (req.headers[ZONE_HEADER]) zones.report(device, String(req.headers[ZONE_HEADER]).trim());   // where he is now
  };

  // --- public ---

  app.get('/healthz', async () => ({ ok: true, openclaw: bridge.oc.status, login: authelia ? 'authelia' : (auth.isEnrolled() ? 'local' : 'not set up') }));

  // Digital Asset Links: the app's release certificate (link handling; SUSLIK_ANDROID_CERT_SHA256 overrides it) and,
  // for passkeys, SUSLIK_APP_CERT_SHA256.
  app.get('/.well-known/assetlinks.json', async () => [
    ...assetLinks(config.androidCertSha256, { experimental: config.appReleases.channel === 'experimental' }),
    ...(config.appCertSha256.length ? [{
      relation: ['delegate_permission/common.get_login_creds'],
      target: { namespace: 'android_app', package_name: config.appPackage, sha256_cert_fingerprints: config.appCertSha256 },
    }] : []),
  ]);

  // Google's answer to "Link account" (connect.js): the browser that approved has no session; the sign-in's state is the proof.
  registerGoogleCallback(app, connect);
  // The setup page's one-time "Sign in with Google" (setup-links.js): the link is the proof, never the setup code.
  registerGoogleSetupLink(app, connect, setupLinks);
  // A connector's OAuth sign-in comes back here, the same way (connectors.js).
  registerConnectorCallback(app, connectors);

  // A phone browser returns here without an app session. Only OpenClaw can
  // validate the single-use state and finish the exchange for its requester.
  app.get('/oauth/mcp/callback', { exposeHeadRoute: false }, async (req, reply) => {
    reply.header('Cache-Control', 'no-store').header('Referrer-Policy', 'no-referrer')
      .header('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'").type('text/plain; charset=utf-8');
    auth.checkRate(req.ip);
    const retry = 'Sign-in did not finish. Ask for a new sign-in button in the same Suslik chat.';
    const { state, code, error, iss } = req.query;
    if (Buffer.byteLength(req.url) > 8192 || typeof state !== 'string' || !state ||
        (code != null) === (error != null) || typeof (code ?? error) !== 'string' || !(code ?? error) ||
        (iss != null && typeof iss !== 'string')) return reply.code(400).send(retry);
    try {
      const url = new URL('/oauth/mcp/callback', bridge.oc.url);
      url.protocol = url.protocol === 'wss:' ? 'https:' : 'http:';
      url.searchParams.set('state', state);
      if (code) url.searchParams.set('code', code);
      if (error) url.searchParams.set('error', error);
      if (iss) url.searchParams.set('iss', iss);
      const response = await fetch(url, {
        headers: { 'X-Forwarded-For': req.ip, 'X-Forwarded-Proto': 'https' },
        redirect: 'error',
        signal: AbortSignal.timeout(30000)
      });
      await response.body?.cancel();
      if (response.status === 200) {
        // A display update cannot undo a successful exchange.
        try { bridge.cards?.finishPandaLink(state, true); } catch { req.log.warn('Could not close the sign-in card'); }
        return 'Connected. Return to Suslik and continue in the same chat.';
      }
      return reply.code(response.status === 404 ? 404 : 400).send(retry);
    } catch {
      return reply.code(502).send(retry);
    }
  });

  // The QR code's landing page: static, never reads or spends the code (a link preview must not).
  app.get('/pair', async (req, reply) => {
    const { html, styleHash } = pairPage({ origin: config.publicOrigin, code: req.query?.code, userAgent: req.headers['user-agent'],
      experimental: config.appReleases.channel === 'experimental', basePath: config.basePath });
    return reply
      .header('Content-Security-Policy', `default-src 'none'; style-src 'sha256-${styleHash}'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`)
      .header('Referrer-Policy', 'no-referrer')
      .header('Cache-Control', 'no-store')
      .header('Vary', 'User-Agent')
      .header('X-Content-Type-Options', 'nosniff')
      .type('text/html; charset=utf-8')
      .send(html);
  });

  app.post('/api/v1/auth/login', async (req) => {
    const b = req.body || {};
    const username = String(b.username || '').trim();
    // The owner signs in with his Authelia account; local accounts (test, emergency) by password.
    const viaAuthelia = authelia && username && config.authelia.allowedUsers.includes(username);
    const { token } = viaAuthelia
      ? await auth.loginWithAuthelia({ username, password: b.password, totp: b.totp, deviceName: b.deviceName, ip: req.ip }, authelia)
      : auth.loginWithPassword({ username, password: b.password, totp: b.totp, deviceName: b.deviceName, ip: req.ip });
    return { token, owner: { name: config.ownerName }, bot: { name: config.botName } };
  });

  // Pairing: the code is the credential. The body is never logged (the logger records no bodies), and anything
  // malformed is a 401 pair_invalid like a wrong code.
  app.post('/api/v1/pair', async (req) => {
    if (!pairing) throw new PairError(401, 'pair_invalid');
    const b = req.body && typeof req.body === 'object' ? req.body : {};
    const { token } = pairing.redeem({ code: b.code, deviceName: b.device_name, platform: b.platform, deviceId: b.device_id, ip: req.ip });
    return { token, server_url: config.publicOrigin, owner: { name: config.ownerName }, bot: { name: config.botName } };
  });

  app.post('/api/v1/auth/passkey/options', async (req) => {
    auth.checkRate(req.ip);
    auth.checkLock({ ip: req.ip, kind: 'passkey' });
    const options = await generateAuthenticationOptions({ rpID, userVerification: 'required', allowCredentials: [] });
    return { requestId: auth.putChallenge('auth', options.challenge), options };
  });

  app.post('/api/v1/auth/passkey/verify', async (req) => {
    const b = req.body || {};
    auth.checkRate(req.ip);
    const attempt = { ip: req.ip, kind: 'passkey' };
    auth.checkLock(attempt);
    const challenge = auth.takeChallenge('auth', String(b.requestId || ''));
    const credId = b.response?.id;
    const pk = credId && store.db.prepare('SELECT * FROM passkeys WHERE id = ?').get(credId);
    if (!pk) {
      auth.recordFailure(attempt);
      throw new AuthError(401, 'Unknown passkey');
    }
    let result;
    try {
      result = await verifyAuthenticationResponse({
        response: b.response, expectedChallenge: challenge, expectedOrigin: origins, expectedRPID: rpID,
        requireUserVerification: true,
        credential: { id: pk.id, publicKey: new Uint8Array(pk.public_key), counter: pk.counter, transports: JSON.parse(pk.transports) },
      });
    } catch (e) {
      auth.recordFailure(attempt);
      throw new AuthError(401, 'Passkey check failed');
    }
    if (!result.verified) {
      auth.recordFailure(attempt);
      throw new AuthError(401, 'Passkey check failed');
    }
    store.db.prepare('UPDATE passkeys SET counter = ? WHERE id = ?').run(result.authenticationInfo.newCounter, pk.id);
    auth.recordSuccess(attempt);
    const { token } = auth.issueToken(b.deviceName, pk.user_id, { account: pk.name, method: 'passkey' });
    return { token, owner: { name: config.ownerName }, bot: { name: config.botName } };
  });

  // --- self-update: public, the APK holds no secrets (taken from the app's GitHub releases: app-releases.js) ---

  const appFile = (name) => path.join(config.appDir, name);

  app.get('/app/version.json', async (req, reply) => {
    if (!fs.existsSync(appFile('version.json'))) return reply.code(404).send({ error: 'No release published yet' });
    reply.header('Cache-Control', 'no-store');
    return JSON.parse(fs.readFileSync(appFile('version.json'), 'utf8'));
  });

  // Ranged, so an interrupted update download resumes. The ETag is the published SHA-256: a client resuming with
  // If-Range: "<sha256>" of an older release gets the whole new file (200) instead of mixing two APKs.
  app.get('/app/suslik.apk', async (req, reply) => {
    const p = appFile('suslik.apk');
    if (!fs.existsSync(p)) return reply.code(404).send({ error: 'No release published yet' });
    const size = fs.statSync(p).size;
    let etag = null;
    try {
      const v = JSON.parse(fs.readFileSync(appFile('version.json'), 'utf8'));
      if (v.size === size && /^[0-9a-f]{64}$/.test(v.sha256)) etag = `"${v.sha256}"`;
    } catch { /* no manifest yet */ }
    reply.header('Content-Type', 'application/vnd.android.package-archive');
    reply.header('Content-Disposition', 'attachment; filename="suslik.apk"');
    reply.header('Cache-Control', 'no-store');
    reply.header('Accept-Ranges', 'bytes');
    if (etag) reply.header('ETag', etag);
    const ifRange = req.headers['if-range'];
    const range = ifRange && ifRange !== etag ? null : parseRange(req.headers.range, size);
    if (range === 'unsatisfiable') {
      reply.header('Content-Range', `bytes */${size}`);
      return reply.code(416).send();
    }
    if (range) {
      reply.code(206);
      reply.header('Content-Range', `bytes ${range.start}-${range.end}/${size}`);
      reply.header('Content-Length', range.end - range.start + 1);
      return reply.send(fs.createReadStream(p, { start: range.start, end: range.end }));
    }
    reply.header('Content-Length', size);
    return reply.send(fs.createReadStream(p));
  });

  // The Telegram copy's link to a widget: no session, the token is the permission, and the CSP sandbox gives the page
  // an opaque origin (no cookies or storage of this site, no network, no way to frame or call anything here).
  app.get('/widget/:id/:token', async (req, reply) => {
    const page = bridge.widgets?.linked(req.params.id, req.params.token) ??
      linkedDiagram(bridge.personalAgents, req.params.id, req.params.token);
    reply.header('cache-control', 'private, no-store').header('referrer-policy', 'no-referrer').header('x-content-type-options', 'nosniff').header('x-robots-tag', 'noindex');
    if (!page) return reply.code(404).type('text/plain; charset=utf-8').send('This widget is gone.');
    return reply.header('content-security-policy', LINK_CSP).header('permissions-policy', LINK_PERMISSIONS).header('x-frame-options', 'DENY').header('cross-origin-resource-policy', 'same-origin')
      .type('text/html; charset=utf-8').send(page.html);
  });

  // A widget's photo or video from the owner's Drive, for the app's gallery (which sends no session): the same kind of
  // link, gone with its message. Never a redirect: the apps don't follow one.
  app.get('/widget-media/:token/:name', async (req, reply) => {
    reply.header('cache-control', 'private, max-age=86400').header('referrer-policy', 'no-referrer').header('x-content-type-options', 'nosniff')
      .header('x-robots-tag', 'noindex').header('content-security-policy', "default-src 'none'; sandbox").header('accept-ranges', 'bytes');
    const f = await bridge.widgets?.media?.file(req.params.token, req.params.name);
    if (!f) return reply.header('cache-control', 'no-store').code(404).type('text/plain; charset=utf-8').send('This file is gone.');
    const range = parseRange(req.headers.range, f.size);
    if (range === 'unsatisfiable') return reply.code(416).header('content-range', `bytes */${f.size}`).send();
    reply.type(f.mime);
    if (!range) return reply.header('content-length', f.size).send(fs.createReadStream(f.path));
    return reply.code(206).header('content-range', `bytes ${range.start}-${range.end}/${f.size}`).header('content-length', range.end - range.start + 1)
      .send(fs.createReadStream(f.path, range));
  });

  app.get('/', async (req, reply) => {
    let v = null;
    try { v = JSON.parse(fs.readFileSync(appFile('version.json'), 'utf8')); } catch { /* none yet */ }
    const apk = `${config.basePath}/app/suslik.apk`;
    reply.type('text/html; charset=utf-8');
    return `<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Suslik</title>
<body style="font-family:system-ui,sans-serif;max-width:32em;margin:3em auto;padding:0 1em;line-height:1.5">
<h1>Suslik</h1><p>Private messenger for ${escapeHtml(config.botName)}.</p>
${v ? `<p><a href="${apk}" style="font-size:1.3em">Download for Android</a> — version ${escapeHtml(String(v.versionName))}</p>` : '<p>No release published yet.</p>'}
<p>Server address for the app: <code>${escapeHtml(config.publicOrigin + config.basePath)}</code></p></body>`;
  });

  // Raw bodies (upload chunks) are streamed by their handlers, never buffered.
  app.addContentTypeParser(['application/zip', 'application/octet-stream', 'application/offset+octet-stream'],
    { bodyLimit: Number.MAX_SAFE_INTEGER }, (req, payload, done) => done(null, payload));
  // The Mac app's Sparkle feed and zips (public), taken from its GitHub releases (app-releases.js).
  registerMacUpdates(app, { config, log: requestLog });

  // --- signed in ---

  /** JSON call to the meetings service with its token (server side only); null when not configured. */
  const meetingsApiCall = config.meetings?.url && config.meetings?.token ? async (method, path, body) => {
    const r = await fetch(config.meetings.url.replace(/\/+$/, '') + path, {
      method, headers: { authorization: `Bearer ${config.meetings.token}`, 'content-type': 'application/json' },
      body: body ? JSON.stringify(body) : undefined,
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new BridgeError(r.status === 404 ? 404 : 502, `Meetings: ${j.detail || r.status}`);
    return j;
  } : null;

  // The bridge binds meeting chats' Telegram topics to their recordings outside a request too (TelegramMirror.upgrade).
  bridge.meetingsApi = meetingsApiCall;

  if (config.meetings?.url && config.meetings?.token) {
    registerMeetingsProxy(app, { url: config.meetings.url, token: config.meetings.token, basePath: config.basePath || '', requireDevice, claimIdempotencyKey, log: requestLog || (() => {}),
      onPeopleChanged: () => graphs?.forget?.() });   // a fix in Memory's data problems shows at once, not after the cache
  }

  app.register(async (api) => {
    api.addHook('preHandler', requireDevice);
    api.addHook('preHandler', claimIdempotencyKey);
    // One line per authenticated request (no query strings, bodies or tokens).
    api.addHook('onResponse', async (req, reply) => {
      if (!requestLog) return;
      const path = (req.url || '').split('?')[0];
      requestLog(`req ${req.method} ${path} device=${req.device?.id ?? '-'} status=${reply.statusCode} ms=${Math.round(reply.elapsedTime)}`);
    });

    // The owner mints a code for another device. Other accounts (test) may not.
    api.post('/api/v1/pair/codes', async (req, reply) => {
      if (!pairing) return reply.code(501).send({ error: 'Pairing is not enabled on this server' });
      if (req.device.user_id !== OWNER_ID) throw new AuthError(403, 'Only the owner can pair devices');
      const { code, expires } = pairing.mint();
      return { pair_code: code, pair_expires: expires };
    });

    api.get('/api/v1/me', async (req) => ({
      owner: { name: config.ownerName }, bot: { name: config.botName },
      // The account this device signed in with (the Authelia user for the owner).
      account: req.device.account || auth.user(req.device.user_id)?.name || '',
      device: { id: req.device.id, name: req.device.name, method: req.device.method },
      openclaw: bridge.oc.status,
      user: { id: req.device.user_id, role: auth.user(req.device.user_id)?.role },
      // This server's id (db.js server_identity): with user.id, who the apps' queued work belongs to.
      server: { id: serverId },
      passkeys: store.db.prepare('SELECT id, name, created_at FROM passkeys WHERE user_id = ?').all(req.device.user_id),
    }));

    // Signed-in devices of this account (current one marked) and revoking them.
    // The app reports its version and push state; readable per account.
    api.post('/api/v1/devices/diagnostics', async (req) => {
      const d = cleanDiagnostics(req.body || {});
      store.db.prepare('UPDATE devices SET diagnostics = ?, diagnostics_at = ? WHERE id = ?').run(JSON.stringify(d), nowSec(), req.device.id);
      requestLog?.(diagnosticsLine(req.device.id, d));
      return {};
    });
    api.get('/api/v1/devices/diagnostics', async (req) => ({ devices: deviceDiagnostics(store.db, req.device.user_id, push) }));

    api.get('/api/v1/devices', async (req) => ({
      devices: store.db.prepare('SELECT id, name, method, created_at, last_seen_at FROM devices WHERE user_id = ? AND revoked_at IS NULL ORDER BY last_seen_at DESC')
        .all(req.device.user_id).map((d) => ({ ...d, current: d.id === req.device.id })),
    }));
    api.delete('/api/v1/devices/:id', async (req, reply) => {
      const d = store.db.prepare('SELECT * FROM devices WHERE id = ? AND user_id = ? AND revoked_at IS NULL').get(Number(req.params.id), req.device.user_id);
      if (!d) return reply.code(404).send({ error: 'Device not found' });
      auth.revokeDevice(d.id);
      push?.unregister(d.id);
      try { zones.forget(d.id); } catch {}          // a removed device no longer says where he is
      return {};
    });
    api.get('/api/v1/passkeys', async (req) => ({
      passkeys: store.db.prepare('SELECT id, name, created_at FROM passkeys WHERE user_id = ? ORDER BY created_at').all(req.device.user_id),
    }));
    api.delete('/api/v1/passkeys/:id', async (req, reply) => {
      const r = store.db.prepare('DELETE FROM passkeys WHERE id = ? AND user_id = ?').run(String(req.params.id), req.device.user_id);
      if (!r.changes) return reply.code(404).send({ error: 'Passkey not found' });
      return {};
    });

    api.post('/api/v1/auth/logout', async (req) => {
      auth.revokeDevice(req.device.id);
      push?.unregister(req.device.id);
      return {};
    });

    api.post('/api/v1/passkeys/register/options', async (req) => {
      const existing = store.db.prepare('SELECT id, transports FROM passkeys WHERE user_id = ?').all(req.device.user_id);
      const options = await generateRegistrationOptions({
        rpName: 'Suslik', rpID, userName: config.ownerName, userDisplayName: config.ownerName,
        userID: new TextEncoder().encode(`suslik-user-${req.device.user_id}`),
        attestationType: 'none',
        excludeCredentials: existing.map((c) => ({ id: c.id, transports: JSON.parse(c.transports) })),
        authenticatorSelection: { residentKey: 'required', userVerification: 'required' },
      });
      return { requestId: auth.putChallenge('register', options.challenge), options };
    });

    api.post('/api/v1/passkeys/register/verify', async (req) => {
      const b = req.body || {};
      const challenge = auth.takeChallenge('register', String(b.requestId || ''));
      let result;
      try {
        result = await verifyRegistrationResponse({
          response: b.response, expectedChallenge: challenge, expectedOrigin: origins, expectedRPID: rpID, requireUserVerification: true,
        });
      } catch (e) {
        req.log?.warn?.(`passkey not accepted: ${e.message}`);   // the library's words for the log
        throw new AuthError(400, 'Passkey was not accepted. Try again, or use another passkey.');
      }
      if (!result.verified) throw new AuthError(400, 'Passkey was not accepted');
      const c = result.registrationInfo.credential;
      store.db.prepare('INSERT OR REPLACE INTO passkeys (id, user_id, public_key, counter, transports, name, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)')
        .run(c.id, req.device.user_id, Buffer.from(c.publicKey), c.counter, JSON.stringify(c.transports || []), String(b.name || req.device.name).slice(0, 80), nowSec());
      return { id: c.id };
    });

    api.get('/api/v1/chats', async (req) => {
      // Timing evidence for push: a device without a live socket fetching is a woken app.
      if (push?.hasToken(req.device.id) && !push.isLive(req.device.id)) push.log(`push: device ${req.device.id} fetched chats without a live socket`);
      return { chats: previewChats(bridge.listChats(req.device.user_id), previewChars(req.query.preview)), connected: bridge.connected };
    });

    api.post('/api/v1/chats', async (req) => {
      const b = req.body || {};
      const chat = await bridge.createChat(b.title, req.device.user_id);
      // Started from a folder's tab: the chat goes into that folder, and its first message is matched in it (tidy.js).
      if (b.folderId != null && folders) {
        try {
          folders.addChat(req.device.user_id, b.folderId, chat.id);
          tidy?.noteFolder(chat.id, b.folderId);
        } catch (e) { if (!(e instanceof FolderError)) throw e; }
      }
      return chat;
    });

    api.patch('/api/v1/chats/:id', async (req) => {
      const b = req.body || {};
      return bridge.updateChat(req.params.id, { title: b.title, archived: b.archived, pinned: b.pinned, muted: b.muted, markedUnread: b.markedUnread }, req.device.user_id);
    });

    api.delete('/api/v1/chats/:id', async (req) => {
      await bridge.deleteChat(req.params.id, req.device.user_id);
      return {};
    });

    api.get('/api/v1/search', async (req) => bridge.search(req.device.user_id, req.query.q, {
      chatId: req.query.chatId ? Number(req.query.chatId) : null, limit: req.query.limit,
    }));

    // The icon of a site an answer links to (site-icon.js): always a PNG of our own making, or 404.
    api.get('/api/v1/site-icon', async (req, reply) => {
      const png = await siteIcons?.get(req.query.host);
      if (!png) return reply.code(404).send({ error: 'No icon for this site' });
      return reply.type('image/png').header('cache-control', 'private, max-age=604800').header('x-content-type-options', 'nosniff').send(png);
    });

    // Universal search (find.js): every source, typo-tolerant, grouped; test accounts get their own chats and files only.
    api.get('/api/v1/find', async (req, reply) => {
      if (!find) return reply.code(501).send({ error: 'Search is not enabled on this server' });
      const q = req.query || {};
      return find.find(req.device.user_id, { q: q.q, types: q.types, limit: q.limit, cursor: q.cursor });
    });
    // @-mentions (mentions.js, docs/MENTIONS.md): the composer's picker.
    api.get('/api/v1/mentions', async (req, reply) => {
      if (!mentions) return reply.code(501).send({ error: 'Mentions are not enabled on this server' });
      const q = req.query || {};
      return mentions.suggest(req.device.user_id, { q: q.q, type: q.type, chatId: q.chatId ? Number(q.chatId) : null, limit: q.limit });
    });
    api.post('/api/v1/find/opened', async (req, reply) => {
      if (!find) return reply.code(501).send({ error: 'Search is not enabled on this server' });
      const ref = String((req.body || {}).ref ?? '');
      if (!ref) return reply.code(400).send({ error: 'ref is required' });
      return find.opened(req.device.user_id, ref);
    });

    // The bot's own notifications (see inbox.js); tap without a target opens a chat seeded with it.
    const needInbox = () => { if (!inbox) throw new InboxError(501, 'The inbox is not enabled on this server'); return inbox; };
    api.get('/api/v1/inbox', async (req) => {
      const list = needInbox().list(req.device.user_id, { limit: req.query.limit });
      return { ...list, items: previewInbox(list.items, previewChars(req.query.preview)) };
    });
    api.get('/api/v1/inbox/:id', async (req) => needInbox().get(req.device.user_id, req.params.id));
    api.post('/api/v1/inbox/:id/read', async (req) => needInbox().markRead(req.device.user_id, req.params.id));
    api.post('/api/v1/inbox/:id/dismiss', async (req) => needInbox().dismiss(req.device.user_id, req.params.id));
    const inboxChat = async (req) => {
      const item = needInbox().get(req.device.user_id, req.params.id);
      const chat = await bridge.inboxChat(item, req.device.user_id, { card: inbox.card(req.device.user_id, item.id) });
      if (item.chatId !== chat.id) inbox.setChat(req.device.user_id, item.id, chat.id);
      inbox.markRead(req.device.user_id, item.id);
      return { item, chat };
    };
    api.post('/api/v1/inbox/:id/open', async (req) => {
      const item = needInbox().get(req.device.user_id, req.params.id);
      if (item.target) { inbox.markRead(req.device.user_id, item.id); return { target: item.target }; }
      const { chat } = await inboxChat(req);
      return { chatId: chat.id };
    });
    api.post('/api/v1/inbox/:id/reply', async (req) => {
      const text = String((req.body || {}).text ?? '').trim();
      if (!text) throw new InboxError(400, 'text is required');
      const { chat } = await inboxChat(req);
      return bridge.sendText(chat.id, { clientId: `inbox-reply-${crypto.randomUUID()}`, text }, req.device.user_id);
    });
    api.post('/api/v1/inbox/:id/action', async (req) => {
      const { item, chat } = await inboxChat(req);
      const action = item.actions.find((a) => a.id === String((req.body || {}).actionId ?? ''));
      if (!action) throw new InboxError(400, 'unknown action');
      if (bridge.cards?.approvals?.is(item.id)) {
        const card = bridge.cards.approvals.cardOf(item.id);
        return bridge.cards.answer(chat.id, card?.id, { clientId: `approval-${item.id}`, action: 'option', option: action.id }, req.device.user_id, { id: req.device.id, name: req.device.name });
      }
      return bridge.sendText(chat.id, { clientId: `inbox-action-${crypto.randomUUID()}`, text: `[action: ${action.label}]` }, req.device.user_id);
    });

    // The assistant's learned skills, read-only (see skills.js): a tap on a skill in a "💾 Learned" notice.
    api.get('/api/v1/skills/:name', async (req) => {
      if (!skills) throw new SkillError(404, 'skills are not set up on this server');
      if (req.device.user_id !== 1) throw new SkillError(403, 'Skills are only available to the owner');
      const at = Number((req.query || {}).at);
      return skills.get(req.params.name, { atMs: Number.isFinite(at) && at > 0 ? at : null });
    });

    // Notes: the owner's Obsidian vault, read-only (see notes.js).
    const needVault = (req) => {
      if (!vault) throw new NotesError(404, 'notes are not set up on this server');
      if (req.device.user_id !== 1) throw new NotesError(403, 'Notes are only available to the owner');
      return vault;
    };
    const needOwner = (req) => {
      if (req.device.user_id !== 1) throw new NotesError(403, 'Notes are only available to the owner');
    };
    /** A plain vault-relative path (no "..", no leading "/", nothing hidden): the vault answers it as always. */
    const cleanVaultPath = (p) => {
      const s = String(p ?? '').replace(/\\/g, '/');
      return !!s && !s.startsWith('/') && s.split('/').every((x) => x && !x.startsWith('.'));
    };
    api.get('/api/v1/notes', async (req) => needVault(req).browse(req.query.dir));
    api.get('/api/v1/notes/search', async (req) => needVault(req).search(req.query.q, { limit: req.query.limit, offset: req.query.offset }));
    // A note link's path is the bot's: a vault path, or one it got wrong (an absolute path, "../../home/node/...")
    // that workspace-docs.js resolves into its workspace (a workspace document) or the vault, else 400.
    api.get('/api/v1/notes/note', async (req) => {
      const p = req.query.path;
      if (!workspace || cleanVaultPath(p)) return needVault(req).note(p);
      needOwner(req);
      const at = workspace.locate(p, 'vault');
      return at.where === 'vault' ? needVault(req).note(at.rel) : workspace.doc(at.rel);
    });
    // The assistant's workspace documents (suslik://workspace/<path>): text in the note viewer, anything else a download.
    const needWorkspace = (req) => {
      needOwner(req);
      if (!workspace) throw new NotesError(404, 'workspace is not set up on this server', 'no_workspace');
      return workspace;
    };
    api.get('/api/v1/notes/workspace', async (req) => {
      const at = needWorkspace(req).locate(req.query.path, 'workspace');
      return at.where === 'vault' ? needVault(req).note(at.rel) : workspace.doc(at.rel);
    });
    api.get('/api/v1/notes/workspace/file', async (req, reply) => {
      const at = needWorkspace(req).locate(req.query.path, 'workspace');
      if (at.where !== 'workspace') throw new NotesError(400, 'bad note path', 'bad_path');
      return workspace.send(at.rel, reply);
    });
    api.get('/api/v1/notes/daily', async (req) => needVault(req).daily(req.query.date));
    api.get('/api/v1/notes/person/:id', async (req) => needVault(req).person(req.params.id, req.query.name));
    api.get('/api/v1/notes/meeting/:id', async (req) => needVault(req).meeting(req.params.id));

    // Settings → Secrets & payments (secure.js): carried to the host, which checks the phone's signature.
    registerSecure(api, secure);
    // Settings → Secrets (secrets.js): the web panel's keys, accounts, card and approvals through its internal API;
    // a change is signed on the device and checked here, by the panel's host, never applied by this server.
    registerSecrets(api, secrets);
    // Settings ▸ Connections (connect.js): sign-ins and module switches through the stack's connector.
    registerConnect(api, connect);
    // Settings ▸ Updates (updates.js): the running and newest release and the change log, read through the connector.
    registerUpdates(api, { connect, appDir: config.appDir, bridge, db: store.db });
    // The connector framework's routes (connectors.js): proposals, sign-in, off, memory, a pasted token.
    registerConnectors(api, connectors);
    // Every service as one extension (extensions.js): /api/v1/connect/ext/…; the routes above stay as aliases.
    registerExtensions(api, connect ? new Extensions({ connect, connectors }) : null);

    // Read aloud with ElevenLabs (tts.js): audio streamed as it is made, cached per text and voice.
    if (tts) registerTts(api, tts);

    // Chats → "Chat about these": a new chat with the selected chats' conversations as context (Bridge.mergeChats).
    api.post('/api/v1/chats/merge', async (req) => {
      const b = req.body || {};
      return bridge.mergeChats(b.chatIds, req.device.user_id, { clientKey: b.clientKey });
    });
    // "Continue in new chat" on a message (src/new-thread.js): a new chat in the same folders that starts with a digest
    // of that message and what follows it; the source gets a "→ Continued in" line. Automations are listed, not moved.
    const needNewThread = () => { if (!newThread) throw new BridgeError(501, 'New threads are not enabled on this server'); return newThread; };
    api.post('/api/v1/chats/:id/continue', async (req) => {
      const b = req.body || {};
      return needNewThread().start(req.device.user_id, req.params.id, {
        fromMessageId: Number(b.fromMessageId) || 0, clientKey: b.clientKey || req.headers['idempotency-key'] || '', via: 'app',
      });
    });
    // The owner said yes to moving automations bound to the source chat (`jobIds`) to the chat continued from it.
    api.post('/api/v1/chats/:id/continue/automations', async (req) => {
      const b = req.body || {};
      return needNewThread().moveAutomations(req.device.user_id, req.params.id, b.chatId, b.jobIds);
    });
    // Add-ons → "Add your add-on": a new chat whose first message asks what to make; his answer goes to the bot as an
    // add-on request (src/addon-chat.js). Add-ons are the owner's, like connections.
    api.post('/api/v1/addons/chat', async (req) => {
      if (req.device.user_id !== 1) throw new BridgeError(403, 'Add-ons are only available to the owner');
      return startAddonChat(bridge, store, req.device.user_id);
    });
    // Meetings → "Discuss": a Suslik chat bound to the recordings (see Bridge.discussMeetings).
    api.post('/api/v1/discussions', async (req) => {
      const b = req.body || {};
      return bridge.discussMeetings(b.recordingIds, req.device.user_id, meetingsApiCall, { clientKey: b.clientKey });
    });

    // Interactive cards (cards.js): the owner's answer; 409 with the card when it was answered already.
    api.post('/api/v1/chats/:id/cards/:cardId/answer', async (req, reply) => {
      if (!bridge.cards) throw new BridgeError(501, 'Cards are not enabled');
      try {
        return await bridge.cards.answer(req.params.id, req.params.cardId, req.body || {}, req.device.user_id, { id: req.device.id, name: req.device.name });
      } catch (e) {
        if (e?.status === 409 && e.card) return reply.code(409).send({ error: e.message, card: e.card });
        throw e;
      }
    });

    // Mini-apps (widgets.js): the document when the card comes on screen; a result the owner confirmed.
    api.get('/api/v1/chats/:id/widgets/:widgetId', async (req) => {
      if (!bridge.widgets) throw new BridgeError(501, 'Widgets are not enabled');
      return bridge.widgets.document(req.params.id, req.params.widgetId, req.device.user_id);
    });
    api.post('/api/v1/chats/:id/widgets/:widgetId/result', async (req) => {
      if (!bridge.widgets) throw new BridgeError(501, 'Widgets are not enabled');
      return bridge.widgets.result(req.params.id, req.params.widgetId, req.body || {}, req.device.user_id);
    });

    // `at` (ms, body or query): when the star was given or taken on the device; the newest change wins.
    const starAt = (req) => (req.body || {}).at ?? (req.query || {}).at;
    api.post('/api/v1/chats/:id/messages/:mid/favourite', async (req) => bridge.setFavourite(req.params.id, req.params.mid, true, req.device.user_id, { at: starAt(req) }));
    api.delete('/api/v1/chats/:id/messages/:mid/favourite', async (req) => bridge.setFavourite(req.params.id, req.params.mid, false, req.device.user_id, { at: starAt(req) }));
    // Pinned chats in order (pins.js): the list, pin or unpin one ({pinned, at}), reorder ({chatIds, at}).
    api.get('/api/v1/pins', async (req) => bridge.pins(req.device.user_id));
    api.put('/api/v1/pins', async (req) => {
      const b = req.body || {};
      if (!Array.isArray(b.chatIds)) throw new BridgeError(400, 'chatIds must be a list');
      return bridge.reorderPins(b.chatIds, req.device.user_id, { at: b.at });
    });
    api.put('/api/v1/pins/:chatId', async (req) => {
      const b = req.body || {};
      if (typeof b.pinned !== 'boolean') throw new BridgeError(400, 'pinned must be true or false');
      return bridge.setPinned(req.params.chatId, b.pinned, req.device.user_id, { at: b.at });
    });
    // Graphs (src/graphs.js): the owner's network, people, meetings, pulse and the graph's health and problems.
    registerGraphs(api, graphs, { graphState: config.setup.graphState });
    // The memory import (src/memory-import.js): what is left to read into the graph, at what cost, and any pause.
    const theImport = memoryImport || new MemoryImport({ dir: config.memoryImportDir, capFile: config.memoryImportCapFile, ai: config.memoryImportAi });
    registerMemoryImport(api, theImport);
    // Memory ▸ a source's setup (src/sources.js): what each source offers, its settings and actions.
    // the meetings service's transcription state, for the meetings row (its own token; nothing is written)
    const msUrl = config.meetings?.url ? config.meetings.url.replace(/\/+$/, '') : '';
    const transcription = msUrl ? async () => {
      const r = await fetch(`${msUrl}/v1/transcription`, { headers: { authorization: `Bearer ${config.meetings.token}` }, signal: AbortSignal.timeout(10_000) });
      if (r.status === 404) return null;   // an older meetings service
      if (!r.ok) throw new Error(`meetings ${r.status}`);
      return r.json();
    } : null;
    const memorySources = sources || new Sources({ dir: config.sourcesDir, graphs, memoryImport: theImport, transcription });
    if (!sources && fs.existsSync(path.join(config.sourcesDir, 'status.json'))) memorySources.warm();
    registerSources(api, memorySources);
    registerOwnerZone(api, zones);
    // Personal agents (src/agents-contract.js): the agents/v1 contract the apps vendor.
    registerAgentsContract(api);
    if (store.db) registerPersonalAgents(api, bridge.personalAgents ?? new PersonalAgents({ db: store.db, bridge, cards: bridge.cards, zone: () => zones.json().zone }));

    // A person's dossier (src/dossier.js): what the owner's records say about them, every fact sourced.
    const needDossiers = () => { if (!dossiers) throw new BridgeError(501, 'Dossiers are not enabled on this server'); return dossiers; };
    api.get('/api/v1/people/:pid/dossier', async (req) => needDossiers().get(req.device.user_id, req.params.pid, { refresh: (req.query || {}).refresh === '1' }));
    api.post('/api/v1/people/:pid/dossier/reject', async (req) => needDossiers().reject(req.device.user_id, req.params.pid, (req.body || {}).text));
    api.post('/api/v1/people/:pid/dossier/exclude', async (req) => {
      const b = req.body || {};
      return needDossiers().exclude(req.device.user_id, req.params.pid, b.kind, b.value, b.restore === true);
    });
    // Folders (src/folders.js): AI-built topic folders, suggestions, and the owner's own changes.
    const needFolders = () => { if (!folders) throw new BridgeError(501, 'Folders are not enabled on this server'); return folders; };
    api.get('/api/v1/folders', async (req) => needFolders().view(req.device.user_id));
    api.post('/api/v1/folders', async (req) => needFolders().create(req.device.user_id, req.body || {}));
    api.post('/api/v1/folders/order', async (req) => needFolders().reorder(req.device.user_id, (req.body || {}).ids));
    api.post('/api/v1/folders/rebuild', async (req) => { needFolders().rebuild(req.device.user_id); return needFolders().view(req.device.user_id); });
    // The chat organiser (src/organiser.js): the first run's preview, the daily note, reasons, Keep visible, Undo.
    const needOrganiser = () => { if (!organiser) throw new BridgeError(501, 'The organiser is not enabled on this server'); return organiser; };
    api.get('/api/v1/organiser', async (req) => needOrganiser().view(req.device.user_id));
    // Answers at once (202 while the chats are archived in the background; the "organiser" event follows the job).
    api.post('/api/v1/organiser/approve', async (req, reply) => {
      const v = await needOrganiser().approve(req.device.user_id, { exclude: (req.body || {}).exclude || [], ...(typeof req.body?.folders === 'boolean' ? { folders: req.body.folders } : {}) });
      if (v.archiving && !v.archiving.failed) reply.code(202);
      return v;
    });
    api.post('/api/v1/organiser/undo', async (req) => {
      const b = req.body || {};
      return b.filed ? needOrganiser().undoFiled(req.device.user_id, b.filed) : needOrganiser().undo(req.device.user_id, { run: b.run, chatId: b.chatId, job: b.job === true });
    });
    // "Tidy chats now": a fresh preview at his level (nothing is archived before approve).
    api.post('/api/v1/organiser/tidy', async (req) => needOrganiser().tidy(req.device.user_id));
    // Settings ▸ Chats ▸ Auto-archive: gentle | normal | aggressive.
    api.put('/api/v1/organiser/level', async (req) => {
      const v = needOrganiser().setLevel(req.device.user_id, String((req.body || {}).level || ''));
      if (!v) throw new BridgeError(400, 'level is one of gentle, normal, aggressive');
      return v;
    });
    // What a level would archive now, as counts only (no titles).
    api.get('/api/v1/organiser/dry-run', async (req) => needOrganiser().dryRun(req.device.user_id, String(req.query?.level || '')));
    api.put('/api/v1/organiser/keep/:chatId', async (req) => needOrganiser().keepVisible(req.device.user_id, req.params.chatId, true));
    api.delete('/api/v1/organiser/keep/:chatId', async (req) => needOrganiser().keepVisible(req.device.user_id, req.params.chatId, false));
    api.get('/api/v1/folders/suggestions', async (req) => ({ suggestions: needFolders().suggestionsJson(req.device.user_id) }));
    // Body {chatId}: decide one chat of an 'add' suggestion (the app reviews them one chat at a time).
    api.post('/api/v1/folders/suggestions/:id/accept', async (req) => needFolders().decide(req.device.user_id, req.params.id, true, { chatId: (req.body || {}).chatId ?? null }));
    api.post('/api/v1/folders/suggestions/:id/dismiss', async (req) => needFolders().decide(req.device.user_id, req.params.id, false, { chatId: (req.body || {}).chatId ?? null }));
    // Find the owner's other chats that belong in this folder; they arrive as pending 'add' suggestions.
    api.post('/api/v1/folders/:id/similar', async (req) => needFolders().similar(req.device.user_id, req.params.id));
    api.patch('/api/v1/folders/:id', async (req) => needFolders().update(req.device.user_id, req.params.id, req.body || {}));
    api.delete('/api/v1/folders/:id', async (req) => needFolders().remove(req.device.user_id, req.params.id));
    api.put('/api/v1/folders/:id/chats/:chatId', async (req) => needFolders().addChat(req.device.user_id, req.params.id, req.params.chatId));
    api.delete('/api/v1/folders/:id/chats/:chatId', async (req) => needFolders().removeChat(req.device.user_id, req.params.id, req.params.chatId));

    // Tidy up (src/tidy.js): precomputed groups of similar chats per folder; the owner combines or turns them down.
    const needTidy = () => { if (!tidy) throw new BridgeError(501, 'Tidy up is not enabled on this server'); return tidy; };
    api.get('/api/v1/tidy', async (req) => needTidy().view(req.device.user_id));
    api.post('/api/v1/tidy/groups/:id/dismiss', async (req) => needTidy().dismiss(req.device.user_id, req.params.id));
    api.post('/api/v1/tidy/groups/:id/combine', async (req) => {
      const b = req.body || {};
      const t = needTidy();
      const r = await t.combine(req.device.user_id, req.params.id, { chatIds: b.chatIds, folderId: b.folderId ?? null, confirm: b.confirm || [], clientKey: b.clientKey || req.headers['idempotency-key'] || '', background: b.background === true });
      return b.background === true ? { ...r, view: await t.view(req.device.user_id) } : r;
    });
    // Combine all: every listed group with its ticks, one background job each (409: one list to confirm for all).
    api.post('/api/v1/tidy/combine-all', async (req) => {
      const b = req.body || {};
      const t = needTidy();
      const r = await t.combineAll(req.device.user_id, { groups: b.groups, folderId: b.folderId ?? null, confirm: b.confirm || [], clientKey: b.clientKey || req.headers['idempotency-key'] || '' });
      return { ...r, view: await t.view(req.device.user_id) };
    });
    api.get('/api/v1/tidy/jobs/:id', async (req) => {
      const t = needTidy();
      const job = t.jobRow(req.params.id);
      if (!job || job.user_id !== req.device.user_id) throw new TidyError(404, 'No such job');
      return { job: t.jobJson(job) };
    });
    api.post('/api/v1/tidy/jobs/:id/retry', async (req) => {
      const t = needTidy();
      return { ...(await t.retry(req.device.user_id, req.params.id)), view: await t.view(req.device.user_id) };
    });
    api.post('/api/v1/tidy/jobs/:id/dismiss', async (req) => needTidy().dismissJob(req.device.user_id, req.params.id));
    api.post('/api/v1/tidy/combines/:id/undo', async (req) => needTidy().undo(req.device.user_id, req.params.id, { keepNew: (req.body || {}).keepNew === true }));
    api.post('/api/v1/tidy/hints/:chatId/continue', async (req) => needTidy().continueHint(req.device.user_id, req.params.chatId, { clientId: (req.body || {}).clientId || '' }));
    api.post('/api/v1/tidy/hints/:chatId/dismiss', async (req) => needTidy().dismissHint(req.device.user_id, req.params.chatId));
    api.get('/api/v1/favourites', async (req) => bridge.favourites(req.device.user_id, { limit: req.query.limit }));
    api.get('/api/v1/files', async (req) => bridge.listFiles(req.device.user_id, { limit: req.query.limit, before: req.query.before, kind: req.query.kind, type: req.query.type, q: req.query.q, chatId: req.query.chatId }));
    api.post('/api/v1/chats/:id/messages/delete', async (req) => bridge.deleteMessages(req.params.id, (req.body || {}).messageIds, req.device.user_id));

    api.get('/api/v1/background', async (req) => ({ items: bridge.background.recent(req.device.user_id) }));
    api.post('/api/v1/background/:id/cancel', async (req) => bridge.cancelBackground(req.params.id, req.device.user_id));
    api.get('/api/v1/chats/:id/background', async (req) => bridge.chatBackground(req.params.id, req.device.user_id));
    api.get('/api/v1/chats/:id/export', async (req) => bridge.exportChat(req.params.id, req.device.user_id));

    api.get('/api/v1/chats/:id/messages', async (req) => (req.query.after !== undefined
      ? bridge.historyAfter(req.params.id, req.query.after, req.query.limit, req.device.user_id)
      : bridge.history(req.params.id, req.query.before, req.query.limit, req.device.user_id)));

    api.post('/api/v1/chats/:id/messages', async (req) => {
      const b = req.body || {};
      return bridge.sendText(req.params.id, { clientId: b.clientId, text: b.text, attachments: b.attachments || [], replyTo: b.replyTo ?? null, prompt: typeof b.prompt === 'string' ? b.prompt : '', mentions: b.mentions ?? null, clearDraft: true, draftAt: b.draftAt, device: deviceOf(req) }, req.device.user_id);
    });

    // feature: chats.sync.drafts
    // Unsent drafts per chat (drafts.js): all of them, one, set one ({text, mentions, replyTo, comments,
    // attachments, at}; empty clears), clear one (?at=). The newest change of a chat wins; event `draft`.
    api.get('/api/v1/drafts', async (req) => bridge.drafts(req.device.user_id));
    api.get('/api/v1/drafts/:chatId', async (req) => bridge.draft(req.params.chatId, req.device.user_id));
    api.put('/api/v1/drafts/:chatId', async (req) => {
      const b = req.body;
      if (!b || typeof b !== 'object' || Array.isArray(b)) throw new BridgeError(400, 'a draft must be an object');
      return bridge.putDraft(req.params.chatId, b, req.device.user_id, { at: b.at, device: deviceOf(req) });
    });
    api.delete('/api/v1/drafts/:chatId', async (req) => bridge.clearDraft(req.params.chatId, req.device.user_id, { at: (req.query || {}).at ?? (req.body || {}).at, device: deviceOf(req) }));

    // Avatars (src/avatars.js): queue a new picture, or use an emoji only.
    const needAvatars = () => { if (!avatars) throw new BridgeError(501, 'Avatars are not enabled on this server'); return avatars; };
    api.post('/api/v1/chats/:id/avatar/regenerate', async (req) => needAvatars().regenerate(req.params.id, req.device.user_id, { retitle: !!(req.body || {}).retitle }));
    api.post('/api/v1/chats/:id/avatar/emoji', async (req) => needAvatars().useEmoji(req.params.id, req.device.user_id, (req.body || {}).emoji));

    api.post('/api/v1/chats/:id/read', async (req) => {
      const messageId = (req.body || {}).messageId;
      bridge.markRead(req.params.id, messageId, req.device.user_id);
      organiser?.recordView(Number(req.params.id)); // his use of the chat (organiser.js): after markRead checked it is his
      // Read on this device: clear the notification on the others.
      push?.wake(req.device.user_id, { kind: 'read', chatId: Number(req.params.id), messageId }, { excludeDeviceId: req.device.id });
      return {};
    });

    // Google push: whether this server sends it, and this device's token.
    // Account settings kept on the server. telegramMirror: copy of every chat in a Telegram topic (owner only).
    const settingsJson = (userId) => ({ telegramMirror: bridge.mirror ? bridge.mirror.settingsJson(userId) : { available: false, enabled: false } });
    api.get('/api/v1/settings', async (req) => settingsJson(req.device.user_id));
    api.patch('/api/v1/settings', async (req, reply) => {
      const b = req.body || {};
      if ('telegramMirror' in b) {
        if (typeof b.telegramMirror !== 'boolean') return reply.code(400).send({ error: 'telegramMirror must be true or false' });
        if (!bridge.mirror?.settingsJson(req.device.user_id).available) return reply.code(409).send({ error: 'The Telegram mirror is not available for this account' });
        bridge.mirror.setOn(req.device.user_id, b.telegramMirror);
      }
      return settingsJson(req.device.user_id);
    });
    api.get('/api/v1/push', async (req) => ({
      fcm: !!push?.providerEnabled('fcm'), apns: !!push?.providerEnabled('apns'), registered: !!push?.hasToken(req.device.id),
    }));
    api.put('/api/v1/push/fcm', async (req, reply) => {
      if (!push?.providerEnabled('fcm')) return reply.code(501).send({ error: 'Push is not enabled on this server' });
      const token = (req.body || {}).token;
      if (typeof token !== 'string' || !token.trim() || token.length > 4096) return reply.code(400).send({ error: 'Bad token' });
      push.register(req.device.id, token, 'fcm');
      push.log(`push: device ${req.device.id} registered a token`);
      return { registered: true };
    });
    // iPhone: its APNs device token (hex). Accepted only while Apple push is configured, as Google's is.
    api.put('/api/v1/push/apns', async (req, reply) => {
      if (!push?.providerEnabled('apns')) return reply.code(501).send({ error: 'Apple push is not enabled on this server' });
      const token = (req.body || {}).token;
      if (!isApnsToken(token)) return reply.code(400).send({ error: 'Bad token' });
      push.register(req.device.id, token.toLowerCase(), 'apns');
      push.log(`push: device ${req.device.id} registered an apple token`);
      return { registered: true };
    });
    const forget = async (req) => {
      push?.unregister(req.device.id);
      return {};
    };
    api.delete('/api/v1/push/fcm', forget);
    api.delete('/api/v1/push/apns', forget);

    // Resumable uploads (tus-like): create, then PATCH chunks at Upload-Offset; HEAD/GET to resume.
    const needFiles = () => {
      if (!files) throw new FileError(501, 'Attachments are not enabled on this server');
      return files;
    };
    api.post('/api/v1/uploads', async (req) => {
      const b = req.body || {};
      return needFiles().createUpload(req.device.user_id, { name: b.name, mimeType: b.mimeType, size: b.size, width: b.width, height: b.height, duration: b.duration });
    });
    api.patch('/api/v1/uploads/:id', async (req, reply) => {
      if (typeof req.body?.pipe !== 'function') throw new FileError(415, 'Send the chunk as application/offset+octet-stream');
      const st = await needFiles().appendChunk(req.params.id, req.device.user_id, req.headers['upload-offset'], req.body);
      reply.header('Upload-Offset', st.offset);
      return st;
    });
    api.get('/api/v1/uploads/:id', async (req, reply) => {
      const st = needFiles().status(needFiles().owned(req.params.id, req.device.user_id));
      reply.header('Upload-Offset', st.offset);
      reply.header('Cache-Control', 'no-store');
      return st;
    });
    api.get('/api/v1/files/:id', async (req, reply) => {
      const f = needFiles();
      return f.send(f.owned(req.params.id, req.device.user_id), req, reply);
    });

    // feature: live.session
    // The live meeting assistant's own socket: transcript text in, answers out (src/live.js). Owner only.
    registerLive(api, { live, heartbeatMs, log: requestLog || (() => {}) });

    api.get('/api/v1/events', { websocket: true }, (socket, req) => {
      socket.suslikUser = req.device.user_id;
      socket.suslikDevice = req.device.id;
      socket.on('pong', () => { socket.suslikPinged = false; });
      sockets.add(socket);
      if (push?.hasToken(req.device.id)) push.log(`push: device ${req.device.id} live socket opened`);
      socket.send(JSON.stringify({ type: 'hello', connected: bridge.connected }));
      // Turns already running (or just finished) when the app connects.
      const chatIds = bridge.store.chats(req.device.user_id).map((c) => c.id);
      for (const activity of bridge.activity?.current(chatIds) || []) socket.send(JSON.stringify({ type: 'activity', activity }));
      // Background work running now or finished in the last day.
      for (const background of bridge.background?.recent(req.device.user_id) || []) socket.send(JSON.stringify({ type: 'background', background }));
      // feature: chats.sync.drafts
      // Every unsent draft, after the other snapshots (and the ones cleared lately): the snapshot the `draft` events then keep current.
      socket.send(JSON.stringify({ type: 'drafts', drafts: bridge.drafts(req.device.user_id).drafts }));
      // feature: local_mcp.relay
      // The owner's Mac also talks on this socket: the tools it runs and their answers (mac-tools.js).
      macTools?.attach(socket, req.device);
      socket.on('close', () => {
        sockets.delete(socket);
        macTools?.detach(socket);
        if (push?.hasToken(req.device.id)) push.log(`push: device ${req.device.id} live socket closed`);
      });
      socket.on('message', (data) => { macTools?.onSocketMessage(socket, data); /* the rest only listens */ });
    });

  });

  app.addHook('onClose', async () => {
    if (heartbeat) clearInterval(heartbeat);
    for (const s of sockets) s.close();
  });

  return app;
}

/**
 * The bot's listener (internal Docker network only; Caddy never proxies it): OpenClaw's suslik-notify skill
 * posts the owner's notifications here with a server-side secret.
 */
/**
 * A notification from the bot (on the internal listener also for a test account, for live checks): stored; with
 * `chat.open` its chat is made now, with the notification and its card as the first message, before the devices
 * hear of it; then pushed. → { id, created, chatId, sessionKey } (chatId/sessionKey: its chat, null until there is one).
 */
export async function botNotify ({ inbox, bridge = null, deliver, log = () => {} }, userId, body) {
  if (body?.chat?.open === true && !bridge) throw new InboxError(501, 'chats are not available here');
  const { item, created, chat: look } = inbox.create(userId, body);
  let delivered = null;
  if (created && look) {
    try {
      await bridge.openInboxChat(item, userId, {
        look,
        card: inbox.card(userId, item.id),
        onChat: (c) => { inbox.setChat(userId, item.id, c.id); delivered = deliver(userId, inbox.get(userId, item.id)); },
      });
    } catch (e) {
      // Still a notification: its chat is made on his tap instead.
      log(`inbox: chat for ${item.id} failed: ${e.message}`);
    }
  }
  if (created) await (delivered || deliver(userId, inbox.get(userId, item.id)));
  const fresh = inbox.get(userId, item.id);
  let chat = fresh.chatId ? bridge?.store.chatById(fresh.chatId) : null;
  if (chat?.deleted) chat = null;
  log(`inbox: ${created ? 'new' : 'duplicate'} ${item.id} kind=${item.kind} priority=${item.priority}${item.target ? ' with target' : ''}${fresh.hasCard ? ' with card' : ''}${chat ? ` chat ${chat.id}` : ''}`);
  return { id: item.id, created, chatId: chat?.id ?? null, sessionKey: chat?.session_key ?? null };
}

export function buildBotServer ({ inbox, token, deliver, connectors = null, bridge = null, cards = null, widgets = null, newThread = null, macTools = null, macToolsToken = '', memoryGate = null, known = null, drawings = null, ownerZone = null, log = () => {} }) {
  const app = Fastify({ logger: false, bodyLimit: 64 * 1024 });
  app.addHook('onRequest', async (req, reply) => {
    const h = req.headers.authorization || '';
    const given = Buffer.from(h.startsWith('Bearer ') ? h.slice(7).trim() : '');
    // The Mac tools' MCP endpoint has a secret of its own (the bot's MCP config holds it, not the bot's skills).
    const secret = req.url.startsWith(MAC_MCP_PATH) ? macToolsToken : token;
    const want = Buffer.from(secret || '');
    if (!secret || given.length !== want.length || !crypto.timingSafeEqual(given, want)) return reply.code(401).send({ error: 'bad token' });
  });
  app.setErrorHandler((err, req, reply) => {
    if (err instanceof ConnectError) return reply.code(err.status).send({ error: err.message, code: err.code, ...err.extra });
    if (err instanceof InboxError || err instanceof BridgeError || err instanceof NewThreadError) return reply.code(err.status).send({ error: err.message });
    if (err.validation || err.statusCode === 400) return reply.code(400).send({ error: err.message });
    if (err.statusCode === 413) return reply.code(413).send({ error: 'Too large' });
    log(`bot notify: ${err.message}`);
    return reply.code(500).send({ error: 'internal error' });
  });
  // The owner's current time zone, read only (the bot's jobs that run at his local hour gate on it): the same answer as
  // the apps' GET /api/v1/settings/time-zone. Setting it is his, in Settings ▸ Time zone; there is no bot route for it.
  app.get('/internal/time-zone', async () => {
    if (!ownerZone) throw new BridgeError(501, 'The time zone is not available here');
    return ownerZone.json();
  });
  // The owner's notifications (the bot is his). Bigger body than the rest: a 20 000-character body and a full card.
  app.post('/internal/notify', { bodyLimit: 256 * 1024 }, async (req) => {
    if (/^approval:/.test(String(req.body?.dedupeKey ?? ''))) throw new InboxError(400, 'this dedupe key is the server\'s own');
    return botNotify({ inbox, bridge, deliver, log }, 1, req.body);
  });
  // The assistant proposes connectors (never approves one: no such route here); the owner gets an Inbox item.
  registerBotConnectors(app, connectors, (body) => botNotify({ inbox, bridge, deliver, log }, 1, body), cards?.approvals?.mcp);
  // suslik-cards plugin: the bot's suslik_card tool, and taps on a card's Telegram copy.
  const agentChat = req => {
    const chat = cards.chatForSession(req.body?.sessionKey);
    if (chat.user_id !== 1 || chat.origin !== 'app') throw new BridgeError(403, 'Owner app chat required');
    return chat;
  };
  app.post('/internal/agents/results', async req => {
    const agents = bridge.personalAgents;
    const scheduled = req.body?.runId != null || req.body?.agentId != null;
    const snapshot = scheduled ? bridge.agentRunner.active(req.body) : null;
    const chat = scheduled ? null : agentChat(req);
    const agent = scheduled ? snapshot.bundle.agent : agents.list().find(a => a.chatId === chat.id);
    if (!agent) throw new BridgeError(404, 'Open the agent’s own chat for results');
    const { items, rules, runs } = (snapshot ?? agents.get(agent.id)).bundle;
    const from = Math.max(0, Number(req.body.offset) || 0);
    const results = { ok: true, agent, summary: runs[0]?.summary, total: items.length,
      items: items.slice(from, from + 10).map(({ id, key, fields, status }) => ({ id, key, fields: toolFields(fields), status })),
      rules: rules.filter(r => r.active) };
    return JSON.parse(JSON.stringify(results, (_, v) => typeof v === 'string' && /\/widget\//i.test(v) ? '[private widget]' : v));
  });
  app.post('/internal/agents/draft', async req => {
    const chat = agentChat(req);
    if (!req.body.agent) return { ok: true, templates };
    const agents = bridge.personalAgents;
    const { agent } = await agents.draft(req.body.agent, chat.id);
    const { pendingEdit, card } = agents.get(agent.id);
    const approval = pendingEdit?.chatId === chat.id && card ? (pendingEdit.resume ? 'update and resume' : 'update')
      : agent.state === 'draft' ? 'start' : null;
    return { ok: true, id: agent.id, state: agent.state, approval };
  });
  app.post('/internal/agents/tool-policy', async (req, reply) => {
    const controller = new AbortController();
    const cancel = () => controller.abort();
    reply.raw.once('close', cancel);
    try { return await bridge.agentRunner.toolPolicy(req.body, controller.signal); }
    finally { reply.raw.off('close', cancel); }
  });
  app.post('/internal/agents/gallery', async req => bridge.agentRunner.gallery(req.body));
  app.post('/internal/agents/media', async req => bridge.agentRunner.media(req.body));
  app.post('/internal/agents/report', async req => bridge.agentRunner.report(req.body));
  app.post('/internal/cards', async (req) => {
    if (!cards) throw new BridgeError(501, 'Cards are not enabled');
    const b = req.body || {};
    return { ok: true, ...cards.create({ sessionKey: b.sessionKey, chatId: b.chatId ?? null, toolCallId: b.toolCallId, card: b.card }) };
  });
  // suslik-cards plugin: the bot's suslik_widget tool (the only big body here: one HTML document).
  app.post('/internal/widgets', { bodyLimit: 700 * 1024 }, async (req) => {
    if (!widgets) throw new BridgeError(501, 'Widgets are not enabled');
    const b = req.body || {};
    return { ok: true, ...await widgets.createWithMedia({ sessionKey: b.sessionKey, toolCallId: b.toolCallId, widget: b.widget }) };
  });
  // suslik-cards plugin: the bot's suslik_new_chat tool ("make it a new thread", src/new-thread.js). The chat is the one
  // whose session made the tool call (OpenClaw's, not the model's, key), for that chat's account.
  const needNewThread = () => { if (!newThread || !bridge) throw new BridgeError(501, 'New threads are not enabled'); return newThread; };
  app.post('/internal/chats/continue', async (req) => {
    const b = req.body || {};
    const chat = needNewThread().chatForSession(b.sessionKey);
    return newThread.start(chat.user_id, chat.id, {
      part: String(b.part || ''), title: String(b.title || ''), clientKey: b.toolCallId ? `bot:${String(b.toolCallId)}` : '', via: 'bot',
    });
  });
  // suslik_new_chat with moveAutomations: only after the owner has answered in the chat (the bot asked him).
  app.post('/internal/chats/continue/automations', async (req) => {
    const b = req.body || {};
    const chat = needNewThread().chatForSession(b.sessionKey);
    return newThread.moveAutomations(chat.user_id, chat.id, b.chatId, b.jobIds, { afterOwner: true });
  });
  // Tools that act on the owner's answer to a card (telegram-chats send) read it here.
  app.get('/internal/cards/:id', async (req, reply) => {
    if (!cards) throw new BridgeError(501, 'Cards are not enabled');
    const c = cards.lookup(req.params.id);
    return c || reply.code(404).send({ error: 'No such card' });
  });
  // A card whose question no longer stands: the bot's suslik_card_close (its own chat's cards only, by sessionKey), or
  // a send tool that sent what an open card showed (google-actions send). Answered cards stay as they are.
  app.post('/internal/cards/:id/close', async (req) => {
    if (!cards) throw new BridgeError(501, 'Cards are not enabled');
    const b = req.body || {};
    const chatId = b.sessionKey != null ? cards.chatForSession(b.sessionKey).id : null;
    return { ok: true, ...cards.close(req.params.id, { as: String(b.as || 'done'), note: b.note, chatId }) };
  });
  // feature: local_mcp.relay
  // The owner's Mac's local tools: the plugin's before_tool_call hook claims each call (owner sessions only), and the
  // bot reaches them as one MCP server (mac-tools.js).
  if (macTools) {
    app.post('/internal/mac-tools/claim', async (req) => macTools.claim(req.body || {}));
    registerMacMcp(app, { macTools, path: MAC_MCP_PATH });
  }
  // The bot's writes to the owner's memory (the graph's add_memory): the plugin's before_tool_call hook claims each one
  // here; a sensitive fact needs his Save on a card first, every fact its source (src/memory-gate.js).
  app.post('/internal/memory/claim', async (req) => {
    if (!memoryGate) return { ok: false, reason: 'Memory writes cannot be checked here, so nothing is saved.' };
    return memoryGate.claim(req.body || {});
  });
  // What the owner's memory knows about the names in a text the bot is about to read: the plugin asks for every tool
  // answer and message, and only his own chats get an answer (src/known.js). Cyrillic takes two bytes a letter.
  app.post('/internal/memory/known', { bodyLimit: 512 * 1024 }, async (req) => (known ? known.look(req.body || {}) : { ok: false }));
  app.post('/internal/memory/now', async (req) => (known ? known.now(req.body || {}) : { ok: false }));
  // Whether the answer about to be written is drawn by an app (src/drawings.js): the plugin then tells the bot how.
  app.post('/internal/drawings', async (req) => (drawings ? drawings.ask(req.body || {}) : { ok: false }));
  app.post('/internal/cards/telegram', async (req) => {
    if (!cards) throw new BridgeError(501, 'Cards are not enabled');
    const b = req.body || {};
    return cards.telegram({ payload: b.payload, senderId: b.senderId, authorized: b.authorized === true });
  });
  return app;
}
