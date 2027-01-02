// SPDX-License-Identifier: AGPL-3.0-only

// Entry point: wires storage, auth, the OpenClaw connection and the HTTP API.
import path from 'node:path';
import fs from 'node:fs';
import { loadConfig } from './config.js';
import { PersonalAgents } from './personal-agents.js';
import { AgentRunner } from './agent-runner.js';
import { openDb, Store } from './db.js';
import { Auth, OWNER_ID } from './auth.js';
import { Pairing } from './pairing.js';
import { SetupLinks } from './setup-links.js';
import { sendSetupNotices, remindBackups, BACKUP_CHECK_MS } from './setup-notices.js';
import { checkUpdateHealth } from './update-health.js';
import { SpendWatch } from './spend.js';
import { OpenClawClient } from './openclaw.js';
import { LiveSessions } from './live.js';
import { LiveMemory } from './live-memory.js';
import { Bridge } from './bridge.js';
import { setOwnRoots } from './activity.js';
import { Files } from './files.js';
import { AutheliaClient } from './authelia.js';
import { Namer, oneEmoji } from './naming.js';
import { Avatars } from './avatars.js';
import { Folders } from './folders.js';
import { Tidy } from './tidy.js';
import { Organiser } from './organiser.js';
import { NewThread } from './new-thread.js';
import { MemoryGate } from './memory-gate.js';
import { Dossiers } from './dossier.js';
import { TelegramIndex } from './telegram-index.js';
import { Graphs } from './graphs.js';
import { Drawings } from './drawings.js';
import { Known } from './known.js';
import { CircleNames } from './circle-names.js';
import { SecureOps } from './secure.js';
import { PanelClient, Secrets } from './secrets.js';
import { WidgetMedia } from './widget-media.js';
import { Connect, ConnectClient, LocalPanel, googleCallback, oauthCallback, connectorOp } from './connect.js';
import { Connectors } from './connectors.js';
import { Approvals } from './approvals.js';
import { McpCheck } from './mcp-check.js';
import { buildServer, buildInternalServer, buildBotServer, botNotify } from './server.js';
import { OwnerZone } from './owner-zone.js';
import { ApnsSender, FcmSender, PushService, loadApnsKey, loadServiceAccount } from './push.js';
import { Inbox } from './inbox.js';
import { Vault } from './notes.js';
import { Workspace } from './workspace-docs.js';
import { Skills } from './skills.js';
import { TelegramApi, TelegramMirror } from './telegram-mirror.js';
import { Cards, normalizeCard } from './cards.js';
import { Widgets } from './widgets.js';
import { Tts } from './tts.js';
import { RawTranscript } from './transcript-raw.js';
import { SiteIcons } from './site-icon.js';
import { Find } from './find.js';
import { Mentions } from './mentions.js';
import { MacTools } from './mac-tools.js';
import { createAppReleases } from './app-releases.js';

const config = loadConfig();
// Paths below the bot's own places are named in its steps unless hidden (activity.js hiddenPath).
setOwnRoots([config.workspace.agentDir, config.workspace.agentVaultDir, ...config.botFileRoots.map((r) => r.agent)]);
const log = (msg) => console.log(`${new Date().toISOString()} ${msg}`);
const db = openDb(config.dbPath);
const store = new Store(db);
const auth = new Auth({ db, config });
const oc = new OpenClawClient({ ...config.openclaw, log });
const files = new Files({
  db, uploadsDir: config.uploadsDir, agentUploadsDir: config.agentUploadsDir, mediaDir: config.mediaDir, maxUploadBytes: config.maxUploadBytes, avatarsDir: config.ai.avatarsDir,
  botMediaDir: config.botMediaDir, fetchManaged: (p) => oc.httpGet(p), log,
  botFileRoots: config.botFileRoots, botFileMaxBytes: config.botFileMaxBytes, ownerId: OWNER_ID,
  rawMessage: config.sources.assistantMemory && fs.existsSync(config.sources.assistantMemory) ? ((raw) => (id) => raw.message(id))(new RawTranscript({ file: config.sources.assistantMemory, log })) : null,
});
const bridge = new Bridge({ store, oc, config, files, log });
if (config.telegramMirror.enabled && config.telegramMirror.token && config.telegramMirror.chatId) {
  const api = new TelegramApi({ token: config.telegramMirror.token, apiBase: config.telegramMirror.apiBase });
  bridge.mirror = new TelegramMirror({ store, files, api, oc, config, log });
}
// The owner's Mac's local tools for the bot (mac-tools.js): announced and called over his Mac's live socket.
const macTools = new MacTools({ store, bridge, log });
const cards = new Cards({ store, bridge, ownerTelegramId: config.telegramMirror.chatId, log });
const widgets = new Widgets({ store, bridge, config, log });
const namer = new Namer({ store, bridge, config, log });
const avatars = new Avatars({ store, files, bridge, namer, config, log });
const folders = new Folders({ store, bridge, config, log });
const tidy = new Tidy({ store, bridge, folders, config, log });
const organiser = new Organiser({ store, bridge, folders, config, log });
folders.onFiled = (userId, chatId, folderId, why, score) => organiser.logFiled(userId, chatId, folderId, why, score);
const newThread = new NewThread({ store, bridge, folders, namer, config, log });
const memoryGate = new MemoryGate({ store, config, log });
const authelia = config.authelia.url ? new AutheliaClient({ url: config.authelia.url, host: config.authelia.host }) : null;
const fcmKey = loadServiceAccount(config.fcmDir);
const apnsKey = loadApnsKey(config.apns);
if (apnsKey.problem) log(`apple push: off, ${apnsKey.problem}`);
const push = new PushService({ db, sender: fcmKey ? new FcmSender({ key: fcmKey, log }) : null, apns: apnsKey.key ? new ApnsSender({ key: apnsKey.key, log }) : null, log });
const inbox = new Inbox({ db, checkCard: normalizeCard, checkEmoji: oneEmoji });
const vault = config.vaultDir ? new Vault({ root: config.vaultDir, indexFile: path.join(config.dataDir, 'notes-index.sqlite'), log }) : null;
const workspace = config.workspace.dir
  ? new Workspace({ root: config.workspace.dir, agentDir: config.workspace.agentDir, agentVaultDir: config.workspace.agentVaultDir, vault, maxBytes: config.botFileMaxBytes })
  : null;
const tts = new Tts({ db, store, config, log });
// The meetings service with the server's own token (the dossier reads people, recordings and summaries; nothing is written).
const msGet = async (p) => {
  if (!config.meetings.url) return null;
  const r = await fetch(config.meetings.url.replace(/\/$/, '') + p, { headers: { authorization: `Bearer ${config.meetings.token}` }, signal: AbortSignal.timeout(20_000) });
  if (r.status === 404) return null;
  if (!r.ok) throw new Error(`meetings ${r.status}`);
  return r.json();
};
// Every source held about a person (read-only mounts, see deploy/docker-compose.yml): the Telegram backup, the
// Telegram Business store, the assistant's memory.
const exists = (p) => { try { return !!p && fs.existsSync(p); } catch { return false; } };
const telegramIndex = exists(config.sources.telegramBackup) ? new TelegramIndex({ root: config.sources.telegramBackup, usersFile: path.join(config.sources.telegramBackup, 'users.json'), log }) : null;
// Built now, not on the first dossier after a restart (38 s for the owner's backup: the person page timed out, 2026-11-16).
telegramIndex?.ready().catch(() => {});
const dossiers = new Dossiers({ store, vault, config, msGet, log, telegram: telegramIndex,
  businessDb: exists(config.sources.telegramBusiness) ? config.sources.telegramBusiness : null,
  memoryDb: exists(config.sources.assistantMemory) ? config.sources.assistantMemory : null });
// Universal search over everything above (find.js), in its own index file.
const find = new Find({ store, files, vault, msGet: config.meetings.url ? msGet : null, bridge, indexFile: path.join(config.dataDir, 'find-index.sqlite'), keyboardLayouts: config.keyboardLayouts, log });
// @-mentions: the picker runs the search above; the bot gets each mention looked up (people, meetings, files, notes…).
const mentions = new Mentions({ store, find, files, vault, msGet: config.meetings.url ? msGet : null, dossiers, contextChars: config.mentionContextChars, log });
bridge.mentions = mentions;
const skills = exists(config.skillsDir) ? new Skills({ root: config.skillsDir }) : null;
// The Graphs section: views built by graph-tools from the knowledge graph, cached here (graphs.js).
const graphs = new Graphs({ url: config.graphTools.url, log, circles: new CircleNames({ db, namer, log }), file: path.join(config.dataDir, 'graphs-cache.json') });
// The organiser keeps chats with the people who matter to him (his circles) and with what is coming up with them.
organiser.people = async () => (graphs.enabled ? ((await graphs.get('network', { limit: 250 }))?.nodes || []).filter((n) => n.kind === 'person').map((n) => ({ id: n.id, name: n.name || n.label, rank: Number(n.rank) || 0 })) : []);
organiser.events = async (pid) => (config.meetings.url ? ((await msGet(`/v1/people/${encodeURIComponent(pid)}`))?.events || []) : []);
const secure = new SecureOps({ dir: config.secureDir });
// Settings → Secrets through the web panel (secrets.js); its tripwire notifications use `notify` below.
// Settings ▸ Connections through the stack's connector (connect.js); without the web panel, Settings → Secrets uses it too.
const connectClient = new ConnectClient({ url: config.connect.url, tokenFile: config.connect.tokenFile });
if (connectClient.enabled) widgets.media = new WidgetMedia({ widgets, client: connectClient, dir: path.join(config.dataDir, 'widget-media'), log });
// Widgets that show an add-on's data files: new data, same widget (widgets.js refresh).
setInterval(() => widgets.refresh().catch((e) => log(`widgets: refresh failed: ${e.message}`)), 30_000).unref();
// where Google sends "Link account"'s answer ('' when this server has no public https name Google takes)
const googleCallbackUrl = googleCallback(config.publicOrigin, config.basePath);
const connect = new Connect({ client: connectClient, log, notify: (userId, body) => notify(userId, body), callback: googleCallbackUrl });
// A module the liveness job gave up on: one Inbox item with Restart (connect.js checkLiveness)
if (connectClient.enabled) setInterval(() => connect.checkLiveness().catch((e) => log(`connect: liveness check failed: ${e.message}`)), 2 * 60_000).unref();
// Telegram signed the server out: one Inbox item that opens Settings ▸ Connections (connect.js checkSignins)
if (connectClient.enabled) setInterval(() => connect.checkSignins().catch((e) => log(`connect: sign-in check failed: ${e.message}`)), 10 * 60_000).unref();
// The apps' updates: read from their GitHub releases at start and every 10 minutes, served from /app/ (app-releases.js).
const appReleases = createAppReleases({ config, log, channel: async () => (connectClient.enabled
  ? (await connectClient.call('GET', '/v1/updates/channel'))?.channel : 'stable') });
appReleases.start();
const connectors = new Connectors({ client: connectClient, bridge, cards, callback: oauthCallback(config.publicOrigin, config.basePath), dataDir: config.dataDir, log, notify: (userId, body) => notify(userId, body) });
// The owner's add-ons' messages (scripts/addons.py outbox): each an Inbox item of its own, never a chat the assistant reads.
if (connectClient.enabled) setInterval(() => connectors.deliverAddonMessages().catch((e) => log(`connectors: add-on messages: ${e.message}`)), 60_000).unref();
const localPanel = !config.secretsPanel.url && connectClient.enabled;
const secrets = new Secrets({
  panel: localPanel
    ? new LocalPanel({ client: connectClient, auth, dataDir: config.dataDir, log, callback: googleCallbackUrl })
    : new PanelClient({ url: config.secretsPanel.url, tokenFile: config.secretsPanel.tokenFile }),
  applyConnector: (op, args) => connectorOp(connectClient, op, args),
  panelUrl: localPanel ? '' : config.secretsPanel.publicUrl, log, notify: (userId, body) => notify(userId, body),
  forget: localPanel ? () => 'remove its device key in Settings → Secrets' : null,
});
// Live meeting assistant (src/live.js): the bot answers during a call; the transcript becomes a meeting in the meetings service.
const msCall = config.meetings.url && config.meetings.token ? async (method, p, body) => {
  const r = await fetch(config.meetings.url.replace(/\/+$/, '') + p, {
    method, headers: { authorization: `Bearer ${config.meetings.token}`, 'content-type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined, signal: AbortSignal.timeout(60_000),
  });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(`meetings ${r.status}: ${JSON.stringify(j.detail ?? '').slice(0, 200)}`), { status: r.status });
  return j;
} : null;
// The first pairing consumes setup: leave a marker file the setup status server looks for (it must exist once, never fail a request).
const markPaired = () => {
  if (!config.setupPairedFile) return;
  try { fs.writeFileSync(config.setupPairedFile, '', { flag: 'a' }); } catch (e) { log(`pairing: cannot write ${config.setupPairedFile}: ${e.code || e.message}`); }
};
const pairing = new Pairing({ db, auth, onPaired: markPaired });
// The setup page's one-time "Sign in with Google" (setup-links.js; scripts/setup_boot.py asks for one with suslik-admin setup-link).
const setupLinks = new SetupLinks({ db });
// What his records hold for each live question (src/live-memory.js): read-only search and lookup, no model.
const liveMemory = new LiveMemory({ graphs, vault, meetingsApi: msCall, dossiers, userId: 1, log });
const live = new LiveSessions({ db, oc, agentId: config.openclaw.agentId, config: config.live, ownerName: config.ownerName, graphs, meetingsApi: msCall, memory: liveMemory, log });
// The owner's current time zone (src/owner-zone.js): the apps report and set it, the bot reads it.
const ownerZone = new OwnerZone({ dir: config.ownerZoneDir, fallback: config.timeZone || 'UTC' });
bridge.personalAgents = new PersonalAgents({ db, bridge, cards, zone: () => ownerZone.json().zone });
// The icons of the sites his answers name (source pills): fetched here, never by an app.
const siteIcons = new SiteIcons({ dir: path.join(config.dataDir, 'site-icons'), log });
const app = buildServer({ config, auth, bridge, store, pairing, macTools, files, authelia, avatars, folders, organiser, tidy, newThread, push, inbox, vault, workspace, tts, dossiers, secure, secrets, connect, setupLinks, connectors, skills, find, mentions, graphs, live, ownerZone, siteIcons, log: { level: 'warn' }, requestLog: log });
const deliverInbox = (userId, item) => { find.soon('inbox'); return app.deliverInbox(userId, item); };
const notify = (userId, body) => botNotify({ inbox, bridge, deliver: deliverInbox, log }, userId, body);
const mcpCheck = new McpCheck();
cards.approvals = new Approvals({ secrets, inbox, cards, store, bridge, notify, deliver: deliverInbox, mcp: mcpCheck, log });
cards.approvals.listen(oc);
if (secrets.enabled) {
  let failed = '';
  const poll = async () => {
    await cards.approvals.poll().then(() => { failed = ''; }, (e) => { if (e.message !== failed) log(`approvals: ${failed = e.message}`); });
    setTimeout(poll, 5_000).unref();
  };
  setTimeout(poll, 5_000).unref();
}
const internal = buildInternalServer({ auth, bridge, pairing, setupLinks, files, db, push, tts, inbox, notify, folders, notifyTest: (id) => app.notifyTest(id) });

bridge.normalizeStored();
find.start();
// Owner messages that were waiting for the bot when the gateway stopped: delivered once OpenClaw is ready.
bridge.startOutbox().catch((e) => log(`outbox: ${e.message}`));
if (vault) {
  // Index in the background (the first run reads every note once), then pick up edits every few minutes.
  vault.reindex().catch((e) => log(`notes: index failed: ${e.message}`));
  setInterval(() => vault.reindex().catch((e) => log(`notes: index failed: ${e.message}`)), 5 * 60_000).unref();
}
oc.start();
if (config.ai.backfill) {
  namer.startBackfill();
  avatars.startBackfill();
  folders.start();
  organiser.start();
  tidy.start();
}
await app.listen({ port: config.port, host: config.host });
await internal.listen({ port: config.internalPort, host: '127.0.0.1' });
bridge.agentRunner = new AgentRunner(bridge.personalAgents, oc, notify, log);
bridge.on('background', (work, userId) => bridge.agentRunner.workerChanged(work.chatId, userId));
const agentTimer = setInterval(() => bridge.agentRunner.tick().catch(e => log(e.message)), 15000);
agentTimer.unref();

const bot = buildBotServer({ inbox, token: config.botToken, deliver: deliverInbox, connectors, bridge, cards, widgets, newThread, macTools, macToolsToken: config.macToolsToken, memoryGate, known: new Known({ store, graphs, log }), drawings: new Drawings({ store, bridge, enabled: config.drawings }), ownerZone, log });
// SUSLIK_BOT_HOST: loopback unless set; the container image sets 0.0.0.0 so OpenClaw reaches it on the docker network
// (the port is never published nor behind Caddy, and every call needs the bot secret).
await bot.listen({ port: config.botPort, host: config.botHost });
log(`suslik-gateway listening on ${config.port}; owner sign-in: ${authelia ? `Authelia (${config.authelia.allowedUsers.join(', ')})` : 'local'}; google push: ${fcmKey ? `on (${fcmKey.project_id})` : 'off'}; apple push: ${apnsKey.key ? `on (${apnsKey.key.topic}${apnsKey.key.sandbox ? ', sandbox' : ''})` : 'off'}; telegram mirror: ${bridge.mirror ? 'on' : 'off'}; read aloud: ${tts.enabled ? `ElevenLabs ${config.tts.model}` : 'off'}`);

// Say once what the first run left off (never again after a restart or a dismissal).
await sendSetupNotices({ inbox, notify, setup: config.setup, log });
// Backups off, or a backup key nobody confirmed saving: reminded in the Inbox until done (setup-notices.js remindBackups),
// from the connector's backup summary.
if (connectClient.enabled) {
  const backupReminders = () => remindBackups({ inbox, notify, log, readBackup: async () => (await connectClient.call('GET', '/v1/state'))?.backup });
  setTimeout(backupReminders, 60_000).unref();
  setInterval(backupReminders, BACKUP_CHECK_MS).unref();
}

// Warn in the Inbox at 80 % and 100 % of the owner's monthly AI limit (off without a limit).
new SpendWatch({ db, config, notify, log }).start();

// A signed-in app that stopped updating: once in the Inbox per device and version (update-health.js), checked every
// 15 minutes against what each app last reported and the releases app-releases.js has seen.
const updateHealth = () => checkUpdateHealth({ db, inbox, notify, appDir: config.appDir, log });
setTimeout(updateHealth, 60_000).unref();
setInterval(updateHealth, 15 * 60_000).unref();

for (const sig of ['SIGTERM', 'SIGINT']) {
  process.on(sig, async () => {
    oc.stop();
    await internal.close();
    clearInterval(agentTimer);
    await app.close();
    db.close();
    process.exit(0);
  });
}
