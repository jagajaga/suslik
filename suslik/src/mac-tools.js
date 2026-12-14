// SPDX-License-Identifier: AGPL-3.0-only

// feature: local_mcp.relay
// The owner's Mac's local tools for the bot (research: local-mcp.md).
//
// - The Mac app runs MCP servers on his Mac (Firefox, anything from Claude Desktop) and announces their tools on its
//   live socket (`mcp.tools`). Only the owner's devices are listened to.
// - The bot sees them as ONE MCP server (streamable HTTP, `/internal/mcp/mac` on the bot listener: docker network
//   only, its own bearer token), each tool namespaced `mac_<server>__<tool>`. Connect, disconnect and tool changes
//   are announced with `notifications/tools/list_changed`.
// - A call is forwarded to that Mac over the same socket (`mcp.call`), answered with `mcp.result` (text and images),
//   or ends after `callTimeoutMs` (the Mac may be asking him first).
// - Owner only: the suslik-cards plugin's before_tool_call hook claims every call first (`claim`): an owner chat, or a
//   session whose requester is the owner. The relay refuses a call nobody claimed, so the endpoint alone cannot reach
//   the Mac, and a non-owner session never gets a call through.
// - What ran is shown in the chat: each finished call is kept and, when the bot's run ends, attached to its last reply
//   as `localTools` (a message field the Mac draws as a small card; apps that don't know it ignore it).
import crypto from 'node:crypto';
import { EventEmitter } from 'node:events';

export const MAC_TOOLS_SCHEMA = `
CREATE TABLE IF NOT EXISTS mac_tool_runs (
  id TEXT PRIMARY KEY,
  chat_id INTEGER NOT NULL,
  run_id TEXT,
  message_id INTEGER,                      -- the reply it is shown under (NULL until the run ends)
  server TEXT NOT NULL,                    -- the server's name on the Mac ("Firefox")
  tool TEXT NOT NULL,                      -- its own tool name ("navigate_page")
  summary TEXT NOT NULL DEFAULT '',
  ok INTEGER NOT NULL DEFAULT 1,
  ms INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS mac_tool_runs_chat ON mac_tool_runs(chat_id, message_id);
`;

export const OWNER_ID = 1;
/** The bot's name for this MCP server (OpenClaw prefixes tools with `<server>__`). */
export const OPENCLAW_SERVER = 'suslik-mac';
/** OpenClaw adds `suslik-mac__`; Anthropic tool names are ≤ 64 characters. */
export const MAX_NAME = 64 - OPENCLAW_SERVER.length - 2;
const PROTOCOLS = ['2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05'];
const MAX_SUMMARY = 160;
const MAX_TOOLS = 300;
const nowSec = () => Math.floor(Date.now() / 1000);

/** A server id from the Mac as a name part: lowercase letters, digits and single underscores ("Firefox" → "firefox"). */
export function slug (s) {
  const out = String(s || '').toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '').slice(0, 24);
  return out || 'server';
}

/**
 * The bot's name for a Mac tool: `mac_<server>__<tool>`, only [a-z0-9_-], at most MAX_NAME characters (a longer one
 * keeps its start and gets a short hash, so two long names never collide).
 */
export function toolName (server, tool) {
  const t = String(tool || '').replace(/[^A-Za-z0-9_-]+/g, '_');
  const full = `mac_${slug(server)}__${t}`;
  if (full.length <= MAX_NAME) return full;
  const hash = crypto.createHash('sha256').update(`${server}\u0000${tool}`).digest('hex').slice(0, 6);
  return `${full.slice(0, MAX_NAME - 7)}_${hash}`;
}

/** JSON with sorted keys: the same arguments always give the same text (claims are matched by it). */
export function canonical (v) {
  if (Array.isArray(v)) return `[${v.map(canonical).join(',')}]`;
  if (v && typeof v === 'object') return `{${Object.keys(v).sort().filter((k) => v[k] !== undefined).map((k) => `${JSON.stringify(k)}:${canonical(v[k])}`).join(',')}}`;
  return JSON.stringify(v ?? null);
}

/** One line about a result for the chat card: the Mac's own summary, else the first line of its text. */
export function summarize (result, given = '') {
  let s = String(given || '').trim();
  if (!s) {
    const content = Array.isArray(result?.content) ? result.content : [];
    const text = content.find((c) => c?.type === 'text' && String(c.text || '').trim());
    if (text) s = String(text.text).trim().split('\n').find((l) => l.trim()) || '';
    else if (content.some((c) => c?.type === 'image')) s = 'Picture';
  }
  s = s.replace(/[\u0000-\u001f\u007f]+/g, ' ').replace(/\s+/g, ' ').trim();
  return s.length > MAX_SUMMARY ? `${s.slice(0, MAX_SUMMARY - 1)}…` : s;
}

const errorResult = (text) => ({ content: [{ type: 'text', text }], isError: true });

/** Only what MCP allows in a tool result: text, image, audio, resource links and embedded resources. */
function cleanContent (content) {
  if (!Array.isArray(content)) return [];
  const out = [];
  for (const c of content) {
    if (!c || typeof c !== 'object') continue;
    if (c.type === 'text') out.push({ type: 'text', text: String(c.text ?? '') });
    else if ((c.type === 'image' || c.type === 'audio') && typeof c.data === 'string' && typeof c.mimeType === 'string') out.push({ type: c.type, data: c.data, mimeType: c.mimeType });
    else if (c.type === 'resource_link' || c.type === 'resource') out.push(c);
  }
  return out;
}

export class MacTools extends EventEmitter {
  /**
   * @param store the gateway's Store (chats, messages); null in some tests
   * @param bridge emits message updates (emitMessage) and knows the chat's running turn (activeRun)
   */
  constructor ({ store = null, bridge = null, log = () => {}, callTimeoutMs = 150_000, graceMs = 60_000, waitOnlineMs = 15_000, claimTtlMs = 60_000, fallbackMs = 90_000 } = {}) {
    super();
    this.store = store;
    this.db = store?.db || null;
    this.bridge = bridge;
    this.log = log;
    this.callTimeoutMs = callTimeoutMs;
    this.graceMs = graceMs;
    this.waitOnlineMs = waitOnlineMs;
    this.claimTtlMs = claimTtlMs;
    this.fallbackMs = fallbackMs;
    /** socket → { deviceId, servers: [{id, name, tools}], at } for the owner's sockets that announced tools. */
    this.macs = new Map();
    /** Tools of a Mac whose socket dropped, kept for `graceMs` (a reconnect is not a change). */
    this.gone = null;
    this.pending = new Map(); // callId → { resolve, socket, timer }
    this.claims = []; // { key, tool, args, chatId, chatTitle, runId, sessionKey, at, used }
    this.timers = new Map();
    this.waiters = new Set();
    if (this.db) this.db.exec(MAC_TOOLS_SCHEMA);
    if (bridge) bridge.macTools = this;
  }

  // ── The Mac's side: its live socket ──────────────────────────────────────────────────────────────────────────

  /** A live socket opened (any account): only the owner's are listened to. */
  attach (socket, device) {
    if (Number(device?.user_id) !== OWNER_ID) return false;
    socket.suslikMacTools = { deviceId: device.id };
    socket.send(JSON.stringify({ type: 'mcp.hello', server: OPENCLAW_SERVER }));
    return true;
  }

  /** A message from a live socket. Returns true when it was one of ours. */
  onSocketMessage (socket, raw) {
    if (!socket.suslikMacTools) return false;
    let m;
    try { m = JSON.parse(String(raw)); } catch { return false; }
    if (!m || typeof m !== 'object') return false;
    if (m.type === 'mcp.tools') { this.announce(socket, m.servers); return true; }
    if (m.type === 'mcp.result') { this.result(socket, m); return true; }
    return false;
  }

  /** The socket closed: its tools stay listed for a while, its calls in flight fail. */
  detach (socket) {
    const mac = this.macs.get(socket);
    if (!mac) return;
    this.macs.delete(socket);
    for (const [id, p] of this.pending) if (p.socket === socket) this.finish(id, errorResult('Your Mac disconnected before the tool finished.'));
    if (mac.servers.length && !this.newestSocket()) {
      clearTimeout(this.gone?.timer);
      const timer = setTimeout(() => { this.gone = null; this.changed('mac offline'); }, this.graceMs);
      timer.unref?.();
      this.gone = { servers: mac.servers, timer };
    } else if (mac.servers.length) {
      this.changed('mac closed');
    }
  }

  announce (socket, servers) {
    const list = [];
    let count = 0;
    for (const s of Array.isArray(servers) ? servers : []) {
      if (!s || typeof s !== 'object' || !s.id) continue;
      const tools = [];
      for (const t of Array.isArray(s.tools) ? s.tools : []) {
        if (!t?.name || count >= MAX_TOOLS) continue;
        count++;
        tools.push({
          name: String(t.name),
          description: String(t.description || '').slice(0, 4000),
          inputSchema: t.inputSchema && typeof t.inputSchema === 'object' ? t.inputSchema : { type: 'object', properties: {} },
          ...(t.annotations && typeof t.annotations === 'object' ? { annotations: t.annotations } : {}),
        });
      }
      list.push({ id: String(s.id), name: String(s.name || s.id).slice(0, 60), tools });
    }
    const before = JSON.stringify(this.list());
    this.macs.set(socket, { deviceId: socket.suslikMacTools.deviceId, servers: list, at: Date.now() });
    clearTimeout(this.gone?.timer);
    this.gone = null;
    for (const w of this.waiters) w();
    this.waiters.clear();
    if (JSON.stringify(this.list()) !== before) this.changed(`mac ${socket.suslikMacTools.deviceId}: ${list.map((s) => `${s.id}(${s.tools.length})`).join(', ') || 'none'}`);
  }

  newestSocket () {
    let best = null;
    for (const [s, m] of this.macs) if (s.readyState === 1 && (!best || m.at > this.macs.get(best).at)) best = s;
    return best;
  }

  changed (why) {
    this.log(`mac tools: ${why}`);
    this.emit('changed');
  }

  get online () { return !!this.newestSocket(); }

  // ── The bot's side ───────────────────────────────────────────────────────────────────────────────────────────

  /**
   * Every tool the bot can call now: the newest Mac's for each server, or the dropped Mac's during its grace. A socket
   * that has left OPEN but not yet closed (`detach`, which starts the grace, runs on 'close') counts as dropped.
   */
  entries () {
    const out = new Map();
    const macs = [...this.macs.entries()].sort((a, b) => a[1].at - b[1].at);
    const sources = macs.filter(([s]) => s.readyState === 1).map(([s, m]) => ({ socket: s, servers: m.servers }));
    const dropped = macs.at(-1)?.[1] || this.gone;
    if (!sources.length && dropped) sources.push({ socket: null, servers: dropped.servers });
    for (const { socket, servers } of sources) {
      for (const server of servers) {
        for (const tool of server.tools) out.set(toolName(server.id, tool.name), { socket, server, tool });
      }
    }
    return out;
  }

  /** MCP tools/list: namespaced, the server's name in front of the description. */
  list () {
    return [...this.entries()].map(([name, { server, tool }]) => ({
      name,
      description: `On the owner's Mac (${server.name}): ${tool.description}`.slice(0, 4000),
      inputSchema: tool.inputSchema,
      ...(tool.annotations ? { annotations: tool.annotations } : {}),
    }));
  }

  /**
   * The plugin's before_tool_call hook, for one of our tools: may this session use the owner's Mac? Owner chats and
   * sessions whose requester is the owner may; anything else may not. A claim lets exactly one call through.
   */
  claim ({ sessionKey = '', toolName: name = '', params = {}, requester = null, runId = null } = {}) {
    const key = String(sessionKey || '');
    const chat = key && this.store ? (this.store.chatByKey(key) || this.db.prepare('SELECT * FROM chats WHERE lower(session_key) = lower(?)').get(key)) : null;
    let owner = false;
    let chatId = null;
    let chatTitle = '';
    if (chat && !chat.deleted) {
      owner = Number(chat.user_id) === OWNER_ID;
      chatId = chat.id;
      chatTitle = chat.title || '';
    } else if (!chat) {
      owner = requester?.senderIsOwner === true;
      chatTitle = requester?.channel ? String(requester.channel).replace(/^./, (c) => c.toUpperCase()) : '';
    }
    if (!owner) {
      this.log(`mac tools: refused ${String(name).slice(0, 80)} for ${chat ? `chat ${chat.id} (user ${chat.user_id})` : 'a session that is not the owner\'s'}`);
      return { ok: false, reason: "The owner's Mac tools are only for the owner's own chats." };
    }
    const tool = String(name).replace(new RegExp(`^${OPENCLAW_SERVER}__`), '');
    this.prune();
    this.claims.push({ tool, args: canonical(params || {}), chatId, chatTitle, runId: runId || (chatId != null ? this.bridge?.activeRun?.(chatId) : null) || null, sessionKey: key, at: Date.now(), used: false });
    return { ok: true };
  }

  prune () {
    const cutoff = Date.now() - this.claimTtlMs;
    this.claims = this.claims.filter((c) => !c.used && c.at >= cutoff);
  }

  /** The claim for this call: same tool and arguments; else the only open claim for the tool (arguments rewritten). */
  takeClaim (name, args) {
    this.prune();
    const a = canonical(args || {});
    let c = this.claims.find((x) => x.tool === name && x.args === a);
    if (!c) {
      const same = this.claims.filter((x) => x.tool === name);
      if (same.length === 1) c = same[0];
    }
    if (c) c.used = true;
    return c || null;
  }

  /** MCP tools/call. Always resolves to a CallToolResult (errors as isError results the bot can read). */
  async call (name, args = {}) {
    const claim = this.takeClaim(name, args);
    if (!claim) {
      this.log(`mac tools: refused ${String(name).slice(0, 80)}: no claim`);
      return errorResult("The owner's Mac tools are only for the owner's own chats.");
    }
    let entry = this.entries().get(name);
    if (entry && !entry.socket) {
      // His Mac dropped a moment ago: wait a little for it to come back.
      await this.waitOnline(this.waitOnlineMs);
      entry = this.entries().get(name);
    }
    if (!entry) {
      return errorResult(this.gone || this.online ? `No tool ${name} on the owner's Mac now.` : 'Your Mac is offline (Suslik is not running there or not connected), so its local tools cannot be used now.');
    }
    if (!entry.socket || entry.socket.readyState !== 1) return errorResult('Your Mac is offline (Suslik is not running there or not connected), so its local tools cannot be used now.');
    const callId = `mc_${crypto.randomBytes(8).toString('hex')}`;
    const started = Date.now();
    const result = await new Promise((resolve) => {
      const timer = setTimeout(() => {
        try { entry.socket.send(JSON.stringify({ type: 'mcp.cancel', callId })); } catch {}
        this.finish(callId, errorResult(`The tool on the owner's Mac did not answer within ${Math.round(this.callTimeoutMs / 1000)} s (Firefox or the server there may be starting or stuck).`), { timedOut: true });
      }, this.callTimeoutMs);
      timer.unref?.();
      this.pending.set(callId, { resolve, socket: entry.socket, timer });
      entry.socket.send(JSON.stringify({
        type: 'mcp.call', callId, server: entry.server.id, tool: entry.tool.name, arguments: args || {},
        chat: claim.chatId != null ? { id: claim.chatId, title: claim.chatTitle } : (claim.chatTitle ? { title: claim.chatTitle } : null),
        timeoutMs: this.callTimeoutMs,
      }));
    });
    const ms = Date.now() - started;
    this.log(`mac tools: ${entry.server.id}/${entry.tool.name} ${result.isError ? 'error' : 'ok'} in ${ms} ms${claim.chatId != null ? ` (chat ${claim.chatId})` : ''}`);
    if (claim.chatId != null) this.record(claim, entry.server, entry.tool.name, result, ms);
    const { summary: _s, ...out } = result;
    return out;
  }

  waitOnline (ms) {
    if (this.online) return Promise.resolve();
    return new Promise((resolve) => {
      const done = () => { clearTimeout(t); this.waiters.delete(done); resolve(); };
      const t = setTimeout(done, ms);
      t.unref?.();
      this.waiters.add(done);
    });
  }

  result (socket, m) {
    const p = this.pending.get(String(m.callId || ''));
    if (!p || p.socket !== socket) return;
    const out = { content: cleanContent(m.content), isError: m.isError === true, summary: summarize({ content: m.content }, m.summary) };
    if (m.structuredContent && typeof m.structuredContent === 'object') out.structuredContent = m.structuredContent;
    if (!out.content.length) out.content = [{ type: 'text', text: out.isError ? 'The tool failed without saying why.' : 'Done.' }];
    this.finish(m.callId, out);
  }

  finish (callId, result) {
    const p = this.pending.get(callId);
    if (!p) return;
    this.pending.delete(callId);
    clearTimeout(p.timer);
    p.resolve(result);
  }

  // ── What ran, in the chat ────────────────────────────────────────────────────────────────────────────────────

  record (claim, server, tool, result, ms) {
    if (!this.db) return;
    const id = `mr_${crypto.randomBytes(6).toString('hex')}`;
    const summary = result.summary || summarize(result);
    this.db.prepare('INSERT INTO mac_tool_runs (id, chat_id, run_id, server, tool, summary, ok, ms, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)')
      .run(id, claim.chatId, claim.runId, server.name, tool, summary, result.isError ? 0 : 1, ms, nowSec());
    if (!this.timers.has(claim.chatId)) {
      // No run seen (or it never ends): attached on its own after a while.
      const t = setTimeout(() => { this.timers.delete(claim.chatId); this.attachPending(claim.chatId, null, { force: true }); }, claim.runId ? this.fallbackMs : 3000);
      t.unref?.();
      this.timers.set(claim.chatId, t);
    }
  }

  /** A run ended: its calls go under its last reply (a short message of their own when it wrote none). */
  attachPending (chatId, runId, { force = false } = {}) {
    if (!this.db) return;
    const rows = this.db.prepare('SELECT * FROM mac_tool_runs WHERE chat_id = ? AND message_id IS NULL ORDER BY created_at, rowid').all(chatId)
      .filter((r) => force || !r.run_id || r.run_id === runId);
    if (!rows.length) return;
    clearTimeout(this.timers.get(chatId));
    this.timers.delete(chatId);
    const byRun = new Map();
    for (const r of rows) {
      const k = r.run_id || runId || '';
      if (!byRun.has(k)) byRun.set(k, []);
      byRun.get(k).push(r);
    }
    for (const [run, list] of byRun) {
      let target = run ? this.db.prepare(`SELECT * FROM messages WHERE chat_id = ? AND role = 'assistant' AND run_id = ? AND hidden = 0 AND streaming = 0
        ORDER BY id DESC LIMIT 1`).get(chatId, run) : null;
      if (!target && force) {
        target = this.db.prepare("SELECT * FROM messages WHERE chat_id = ? AND role = 'assistant' AND hidden = 0 AND streaming = 0 ORDER BY id DESC LIMIT 1").get(chatId);
      }
      if (!target) target = this.store.addMessage(chatId, { role: 'assistant', text: 'Used your Mac.', runId: run || null });
      const set = this.db.prepare('UPDATE mac_tool_runs SET message_id = ? WHERE id = ?');
      for (const r of list) set.run(target.id, r.id);
      this.refresh(chatId, target.id);
    }
  }

  /** messages.local_tools follows the runs shown under it; the message is announced again. */
  refresh (chatId, messageId) {
    const runs = this.db.prepare('SELECT * FROM mac_tool_runs WHERE chat_id = ? AND message_id = ? ORDER BY created_at, rowid').all(chatId, messageId)
      .map((r) => ({ server: r.server, tool: r.tool, summary: r.summary, ok: !!r.ok, ms: r.ms }));
    const msg = this.store.updateMessage(chatId, messageId, { local_tools: JSON.stringify(runs) });
    if (msg) this.bridge?.emitMessage?.(msg);
  }
}

// ── MCP over streamable HTTP for the bot ─────────────────────────────────────────────────────────────────────────

const rpcError = (id, code, message) => ({ jsonrpc: '2.0', id: id ?? null, error: { code, message } });

/** One JSON-RPC message → its answer (null for notifications and responses). */
export async function handleRpc (macTools, msg, { version = '1.0.0' } = {}) {
  if (!msg || typeof msg !== 'object' || msg.jsonrpc !== '2.0') return rpcError(msg?.id, -32600, 'Invalid request');
  const isRequest = msg.id !== undefined && msg.id !== null && typeof msg.method === 'string';
  if (!isRequest) return null; // notifications (initialized, cancelled) and responses
  const ok = (result) => ({ jsonrpc: '2.0', id: msg.id, result });
  switch (msg.method) {
    case 'initialize': {
      const asked = msg.params?.protocolVersion;
      return ok({
        protocolVersion: PROTOCOLS.includes(asked) ? asked : PROTOCOLS[1],
        capabilities: { tools: { listChanged: true } },
        serverInfo: { name: OPENCLAW_SERVER, title: "The owner's Mac", version },
        instructions: "Tools running on the owner's Mac through the Suslik app (for example Firefox in his own profile). They exist only while his Mac is online.",
      });
    }
    case 'ping': return ok({});
    case 'tools/list': return ok({ tools: macTools.list() });
    case 'tools/call': {
      const name = String(msg.params?.name || '');
      const args = msg.params?.arguments && typeof msg.params.arguments === 'object' ? msg.params.arguments : {};
      return ok(await macTools.call(name, args));
    }
    case 'resources/list': return ok({ resources: [] });
    case 'prompts/list': return ok({ prompts: [] });
    default: return rpcError(msg.id, -32601, `Method not found: ${msg.method}`);
  }
}

/**
 * The relay's routes on the bot listener. Its own bearer token (keys/mac-tools.token), checked by the listener's
 * auth hook. Sessions are not tracked: any session id is accepted, so a gateway restart costs the bot nothing.
 */
export function registerMacMcp (app, { macTools, path = '/internal/mcp/mac', keepAliveMs = 25_000 }) {
  const streams = new Set();
  const notify = () => {
    const data = `event: message\ndata: ${JSON.stringify({ jsonrpc: '2.0', method: 'notifications/tools/list_changed' })}\n\n`;
    for (const res of streams) { try { res.write(data); } catch {} }
  };
  macTools.on('changed', notify);
  const ping = setInterval(() => { for (const res of streams) { try { res.write(': keep-alive\n\n'); } catch {} } }, keepAliveMs);
  ping.unref?.();
  app.addHook('onClose', async () => { clearInterval(ping); macTools.off('changed', notify); for (const res of streams) { try { res.end(); } catch {} } });

  app.post(path, { bodyLimit: 4 * 1024 * 1024 }, async (req, reply) => {
    const body = req.body;
    const batch = Array.isArray(body);
    const msgs = batch ? body : [body];
    const answers = (await Promise.all(msgs.map((m) => handleRpc(macTools, m)))).filter(Boolean);
    const sid = req.headers['mcp-session-id'] || (msgs.some((m) => m?.method === 'initialize') ? crypto.randomUUID() : null);
    if (sid) reply.header('mcp-session-id', sid);
    if (!answers.length) return reply.code(202).send();
    return reply.type('application/json').send(batch ? answers : answers[0]);
  });

  // Server → bot notifications (tools/list_changed) on a long-lived SSE stream.
  app.get(path, async (req, reply) => {
    if (!String(req.headers.accept || '').includes('text/event-stream')) return reply.code(405).send({ error: 'GET opens the event stream (Accept: text/event-stream)' });
    reply.hijack();
    const res = reply.raw;
    res.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-store', connection: 'keep-alive' });
    res.write(': open\n\n');
    streams.add(res);
    req.raw.on('close', () => streams.delete(res));
  });

  app.delete(path, async (req, reply) => reply.code(200).send({ ok: true }));
  return { notify, streams };
}
