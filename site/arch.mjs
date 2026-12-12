// SPDX-License-Identifier: AGPL-3.0-only
// "How it works": the server's architecture, drawn from one description. Wide screens get an SVG (boxes on a grid,
// orthogonal arrows, the three trust zones); narrow ones the same boxes as layers, top to bottom, each naming what
// it talks to. Every box is a service of stack/compose.yml or a store it keeps (docs/ARCHITECTURE.md "Every
// service"); every arrow is a connection the code makes. Colours are look.css's, through classes in style.css.

const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

// Grid of the drawing (SVG units). Columns A–D of the server, rows R1–R6.
const COL = { A: [205, 160], B: [395, 175], C: [595, 165], D: [785, 135], CD: [595, 325], BC: [395, 365] };
const ROW = { 1: [95, 60], 2: [205, 80], 3: [335, 60], 4: [445, 60], 5: [575, 60], 6: [685, 60] };
const at = (col, row) => { const [x, w] = COL[col]; const [y, h] = ROW[row]; return { x, y, w, h }; };

// zone: dev (your devices) | srv (your server) | out (leaves your server). kind: svc | core | store | dev | ext.
// layer: where the narrow version lists it. gate: the approval that guards it.
export const BOXES = [
  { id: 'apps', zone: 'dev', kind: 'dev', name: 'Suslik apps', sub: ['iPhone, Android,', 'Mac'], x: 12, y: 95, w: 120, h: 60, layer: 'dev' },
  { id: 'tg-app', zone: 'dev', kind: 'dev', name: 'Telegram', sub: ['optional, through', "Telegram's servers"], x: 12, y: 205, w: 126, h: 60, layer: 'dev' },
  { id: 'obsidian', zone: 'dev', kind: 'dev', name: 'Obsidian', sub: ['optional sync'], x: 12, y: 445, w: 126, h: 60, layer: 'dev' },

  { id: 'public-edge', kind: 'svc', name: 'public-edge', sub: ['Caddy · TLS for your', "server's HTTPS name"], ...at('A', 1), layer: 'edge' },
  { id: 'suslik-gateway', kind: 'svc', name: 'suslik-gateway', sub: ["the apps' API · Node"], ...at('B', 1), layer: 'edge' },
  { id: 'sqlite', kind: 'store', name: 'SQLite', sub: ['chats · pairing · inbox'], ...at('C', 1), layer: 'edge' },
  { id: 'meeting-sync', kind: 'svc', name: 'meeting-sync', sub: ['meetings server'], ...at('D', 1), layer: 'edge' },

  { id: 'selfadmin', kind: 'svc', name: 'selfadmin', sub: ['fixed verbs, applied', 'by the host'], ...at('A', 2), layer: 'assistant', gate: 'your authenticator code' },
  { id: 'google-actions', kind: 'svc', name: 'google-actions', sub: ['drafts · events', 'Google APIs, keys kept here'], ...at('B', 2), layer: 'assistant', gate: 'send: your tap' },
  { id: 'openclaw-gateway', kind: 'core', name: 'openclaw-gateway', sub: ['OpenClaw agent · Suslik skills', 'tools over MCP · no Docker, no DB passwords'], ...at('CD', 2), layer: 'assistant' },

  { id: 'vault', kind: 'store', name: 'Markdown vault', sub: ['hourly git snapshots'], ...at('A', 3), layer: 'memory' },
  { id: 'graph-tools', kind: 'svc', name: 'graph-tools', sub: ['ask · people · search'], ...at('B', 3), layer: 'memory' },
  { id: 'memgraph', kind: 'store', name: 'Memgraph', sub: ['knowledge graph'], ...at('C', 3), layer: 'memory' },
  { id: 'graphiti-mcp', kind: 'svc', name: 'graphiti-mcp', sub: ['Graphiti · facts'], ...at('D', 3), layer: 'memory' },
  { id: 'sync', kind: 'svc', name: 'couchdb · bridge', sub: ['Obsidian LiveSync'], ...at('A', 4), layer: 'memory' },
  { id: 'rawindex', kind: 'store', name: 'notes index', sub: ['BM25 over the vault'], ...at('B', 4), layer: 'memory' },
  { id: 'embedder', kind: 'svc', name: 'embedder', sub: ['voyage-4-nano, CPU'], ...at('D', 4), layer: 'memory' },

  { id: 'scheduler', kind: 'svc', name: 'scheduler', sub: ['every job in jobs.toml'], ...at('A', 5), layer: 'jobs' },
  { id: 'importers', kind: 'svc', name: 'importers · feeders', sub: ['chats, mail → vault', 'vault → graph episodes'], ...at('B', 5), layer: 'jobs' },
  { id: 'cx-run', kind: 'svc', name: 'connector runs', sub: ['fresh container', 'on cx-sandbox'], ...at('C', 5), layer: 'jobs', gate: 'add-on: your signed OK' },
  { id: 'cx-egress', kind: 'svc', name: 'cx-egress', sub: ['CONNECT proxy', "the run's hosts only"], ...at('D', 5), layer: 'jobs' },
  { id: 'docker-proxy', kind: 'svc', name: 'docker-proxy', sub: ['filtered Docker API'], ...at('A', 6), layer: 'jobs' },
  { id: 'updates', kind: 'svc', name: 'updates', sub: ['checksummed release · new OpenClaw image:', 'rehearse on a copy → switch → verify → roll back'], ...at('BC', 6), layer: 'jobs', gate: 'code changes: your code' },
  { id: 'backup', kind: 'svc', name: 'backup', sub: ['restic · encrypted', 'restore-tested'], ...at('D', 6), layer: 'jobs' },

  { id: 'transcribe', zone: 'out', kind: 'ext', name: 'Transcription', sub: ['ElevenLabs, for meetings'], x: 975, y: 100, w: 210, h: 50, layer: 'out' },
  { id: 'tg-api', zone: 'out', kind: 'ext', name: 'Telegram Bot API', sub: ['if you use Telegram'], x: 975, y: 160, w: 210, h: 46, layer: 'out' },
  { id: 'ai', zone: 'out', kind: 'ext', name: 'AI provider', sub: ['Anthropic or OpenAI:', 'your key or Claude subscription', '', 'gets each message and the', 'context it pulls in, and the', 'text it extracts facts from'], x: 975, y: 215, w: 210, h: 180, layer: 'out' },
  { id: 'accounts', zone: 'out', kind: 'ext', name: 'Your accounts', sub: ['Telegram · Google · Drive', 'Slack · Oura · Garmin …'], x: 975, y: 575, w: 210, h: 60, layer: 'out' },
  { id: 'remote', zone: 'out', kind: 'ext', name: 'Backup storage', sub: ['any rclone remote · ciphertext'], x: 975, y: 690, w: 210, h: 50, layer: 'out' },
  { id: 'releases', zone: 'out', kind: 'ext', name: 'Releases', sub: ['GitHub · checksummed'], x: 975, y: 757, w: 210, h: 46, layer: 'out' },
];

// kind: pub (from your devices) | in (inside the server) | out (leaves it). both: data goes both ways.
// pts: the route; label: [text, x, y] where it is written (the narrow version uses the text only).
export const EDGES = [
  { from: 'apps', to: 'public-edge', kind: 'pub', pts: [[132, 125], [205, 125]], label: ['HTTPS', 168, 117], label2: ['WebSocket', 168, 141] },
  { from: 'public-edge', to: 'suslik-gateway', kind: 'in', pts: [[365, 125], [395, 125]] },
  { from: 'suslik-gateway', to: 'sqlite', kind: 'in', pts: [[570, 125], [595, 125]] },
  { from: 'suslik-gateway', to: 'meeting-sync', kind: 'in', pts: [[482, 95], [482, 80], [852, 80], [852, 95]], label: ['recordings', 667, 76] },
  { from: 'suslik-gateway', to: 'openclaw-gateway', kind: 'in', pts: [[482, 155], [482, 178], [700, 178], [700, 205]], label: ['WebSocket · sessions', 590, 174] },
  { from: 'openclaw-gateway', to: 'selfadmin', kind: 'in', pts: [[640, 205], [640, 192], [285, 192], [285, 205]], label: ['requests', 320, 188] },
  { from: 'openclaw-gateway', to: 'google-actions', kind: 'in', pts: [[595, 245], [570, 245]], label: ['MCP', 582, 237] },
  { from: 'openclaw-gateway', to: 'vault', kind: 'in', both: true, pts: [[612, 285], [612, 309], [285, 309], [285, 335]], label: ['notes', 398, 305] },
  { from: 'openclaw-gateway', to: 'graph-tools', kind: 'in', pts: [[650, 285], [650, 322], [482, 322], [482, 335]], label: ['MCP', 566, 318] },
  { from: 'openclaw-gateway', to: 'graphiti-mcp', kind: 'in', pts: [[852, 285], [852, 335]], label: ['MCP', 870, 314] },
  { from: 'graph-tools', to: 'memgraph', kind: 'in', pts: [[570, 365], [595, 365]], label: ['Bolt', 582, 357] },
  { from: 'graphiti-mcp', to: 'memgraph', kind: 'in', pts: [[785, 365], [760, 365]], label: ['Bolt', 772, 357] },
  { from: 'graph-tools', to: 'rawindex', kind: 'in', pts: [[482, 395], [482, 445]] },
  { from: 'graphiti-mcp', to: 'embedder', kind: 'in', pts: [[852, 395], [852, 445]], label: ['embeddings', 880, 424] },
  { from: 'vault', to: 'sync', kind: 'in', both: true, pts: [[285, 395], [285, 445]] },
  { from: 'sync', to: 'obsidian', kind: 'pub', both: true, pts: [[205, 475], [138, 475]], label: ['LiveSync', 171, 467] },
  { from: 'importers', to: 'vault', kind: 'in', pts: [[420, 575], [420, 540], [380, 540], [380, 365], [365, 365]], label: ['Markdown', 418, 531] },
  { from: 'scheduler', to: 'importers', kind: 'in', pts: [[365, 605], [395, 605]] },
  { from: 'scheduler', to: 'docker-proxy', kind: 'in', pts: [[285, 635], [285, 685]], label: ['starts jobs', 320, 664] },
  { from: 'cx-run', to: 'cx-egress', kind: 'in', pts: [[760, 605], [785, 605]] },
  { from: 'meeting-sync', to: 'transcribe', kind: 'out', pts: [[920, 125], [975, 125]] },
  { from: 'openclaw-gateway', to: 'tg-api', kind: 'out', both: true, pts: [[905, 205], [905, 183], [975, 183]] },
  { from: 'openclaw-gateway', to: 'ai', kind: 'out', pts: [[920, 245], [975, 245]] },
  { from: 'graphiti-mcp', to: 'ai', kind: 'out', pts: [[920, 365], [975, 365]] },
  { from: 'importers', to: 'accounts', kind: 'out', pts: [[540, 575], [540, 555], [1080, 555], [1080, 575]], label: ['imports', 700, 551] },
  { from: 'cx-egress', to: 'accounts', kind: 'out', pts: [[920, 605], [975, 605]] },
  { from: 'backup', to: 'remote', kind: 'out', pts: [[920, 715], [975, 715]] },
  { from: 'releases', to: 'updates', kind: 'out', pts: [[975, 782], [700, 782], [700, 745]], label: ['update', 840, 778] },
];

const ZONES = [
  { id: 'dev', x: 0, y: 40, w: 150, h: 485, title: 'Your devices' },
  { id: 'srv', x: 185, y: 40, w: 755, h: 775, title: 'Your server · one Docker Compose project' },
  { id: 'out', x: 960, y: 40, w: 240, h: 775, title: 'Leaves your server' },
];

// What a click on a box shows (one shared panel, site/arch.js): what it is, what runs it, what it keeps, what guards
// it. "Talks to" is built from EDGES, so the panel and the arrows cannot disagree.
export const DETAILS = {
  apps: { what: 'The Suslik apps for iPhone (TestFlight beta), Android and Mac.', guard: 'Paired to your server with a QR code.' },
  'tg-app': { what: 'Telegram, if you connect a bot. Optional.', guard: 'The bot answers one Telegram id: yours. Telegram sees these chats.' },
  obsidian: { what: 'Obsidian with the Self-hosted LiveSync plugin, on your phone or laptop.', guard: 'Only with the sync module on.' },
  'public-edge': { what: 'The only service open to the internet.', runs: 'Caddy, profile public.', stores: 'The TLS certificate for your server\'s name.', guard: 'Nothing else listens on a public address.' },
  'suslik-gateway': { what: 'The apps\' server: sign-in, pairing, chats, inbox, notes, meetings, app updates.', runs: 'Node 24 (suslik/).', stores: 'SQLite and uploads.', guard: 'Paired devices only. Its network is shared only with the assistant, graph-tools and meeting-sync.' },
  sqlite: { what: 'The gateway\'s database.', stores: 'Chats, pairing, inbox and cards.' },
  'meeting-sync': { what: 'The meetings server: uploads, transcription with speakers, summaries.', runs: 'suslik/meetings/server, module meetings. Experimental.', stores: 'Recordings; meeting notes go to the vault.' },
  selfadmin: { what: 'Lets the assistant check the install and ask for changes from a fixed list.', runs: 'selfadmin/, a host service. Off by default.', stores: 'An audit log of each request and approval.', guard: 'Every change needs a code from your authenticator app, checked on the host. It can be undone.' },
  'google-actions': { what: 'Mail and calendar actions for the assistant.', runs: 'Module google.', stores: 'Your Google sign-in. The assistant never sees it.', guard: 'Sends only an existing draft, only if sending is on, after you tap Send on its card.' },
  'openclaw-gateway': { what: 'The assistant.', runs: 'The OpenClaw gateway with Suslik\'s skills.', stores: 'Sessions and its agent database.', guard: 'No Google credentials, database passwords or Docker access. Asks before a shell command.' },
  vault: { what: 'Your records as plain Markdown, Obsidian-compatible.', stores: 'Imported chats, mail, meetings and notes.', guard: 'Hourly git snapshots: see and undo any change.' },
  'graph-tools': { what: 'Memory search: ask, people, evidence, graph queries.', runs: 'graph-tools/.', stores: 'The notes index.', guard: 'The assistant reaches it only through its proxy.' },
  memgraph: { what: 'The knowledge graph.', stores: 'People, places, events and facts, with the dates they were true.', guard: 'On the graph network only: no internet.' },
  'graphiti-mcp': { what: 'Saves memories: extracts people and facts from text.', runs: 'Graphiti\'s MCP server, patched for Memgraph.', guard: 'The assistant reaches it only through its proxy.' },
  sync: { what: 'Keeps the vault and Obsidian LiveSync in step.', runs: 'CouchDB and livesync-bridge, module sync. Off by default.', stores: 'Your notes, encrypted with your passphrase.' },
  rawindex: { what: 'Full-text index of every vault note, BM25.', runs: 'graph-tools/rawindex.py.', stores: 'One unit per conversation-day, or per note.' },
  embedder: { what: 'Makes embeddings on the server.', runs: 'voyage-4-nano on the CPU.', guard: 'No internet. Embeddings go nowhere else.' },
  scheduler: { what: 'Runs every periodic job.', runs: 'config/jobs.toml.', guard: 'Reaches Docker only through docker-proxy.' },
  importers: { what: 'Bring your history in, then into the graph.', runs: 'telegram-backup, whatsapp-importer, gmail-importer; the feeders.', stores: 'Markdown in the vault; episodes in the graph.' },
  'cx-run': { what: 'One run of a connector or add-on.', runs: 'A fresh container on cx-sandbox, an internal network.', stores: 'Notes, written for it by Suslik.', guard: 'Your own ones run only after a request signed by your device. You see the code first.' },
  'cx-egress': { what: 'The sandbox\'s only way out.', runs: 'A CONNECT-only proxy.', guard: 'Lets each run reach only the hosts it declares.' },
  'docker-proxy': { what: 'The filter between jobs and Docker.', guard: 'Confines the scheduler to this installation. Refuses any sandbox not exactly as specified.' },
  updates: { what: 'New versions of Suslik and OpenClaw.', runs: 'A nightly timer on servers from the setup page; selfadmin for OpenClaw.', guard: 'Checksummed releases, the way back kept. A new OpenClaw image is rehearsed on a copy and rolled back on failure. Local code changes need your code.' },
  backup: { what: 'Nightly encrypted backup, once you set it up in Settings ▸ Backups.', runs: 'restic, module backup.', stores: 'Vault, graph dump, settings, secrets.', guard: 'A restore test after each run. Keys stay on the server.' },
  transcribe: { what: 'ElevenLabs, for meetings with speakers.', gets: 'The audio of meetings you record.' },
  'tg-api': { what: 'Telegram\'s Bot API.', gets: 'What you and the assistant say there. Not end-to-end encrypted.' },
  ai: { what: 'Anthropic or OpenAI, or your Claude subscription.', gets: 'Your message and what the assistant pulls in to answer; text to extract facts from.' },
  accounts: { what: 'Where your history comes from.', gets: 'Nothing new: importers read what is already there.' },
  remote: { what: 'Any rclone remote.', gets: 'Ciphertext, sizes and timing.' },
  releases: { what: 'GitHub releases of Suslik.', gets: 'Which versions you run.' },
};
const KIND_LABEL = { dev: 'On your device', ext: 'Outside your server', store: 'Data store', svc: 'Service', core: 'Service' };
const KIND_WORD = { pub: 'From your device, encrypted', in: 'Inside the server', out: 'Crosses the server\'s edge' };

const byId = Object.fromEntries(BOXES.map((b) => [b.id, b]));
const edgeId = (e) => `e-${e.from}-${e.to}`;
const hit = (id, label, near) => `class="ax-hit" data-ax="${id}" data-near="${near.join(' ')}" tabindex="0" role="button" aria-haspopup="dialog" aria-label="${esc(label)}"`;
const near = (id) => EDGES.filter((e) => e.from === id || e.to === id).flatMap((e) => [edgeId(e), e.from === id ? e.to : e.from]);

function box(b) {
  const cls = `ax-box ax-${b.kind}`;
  const cx = b.x + b.w / 2;
  let shape;
  if (b.kind === 'store') {
    // a cylinder: the body, then the top's ellipse drawn over it
    const ry = 6;
    shape = `<path class="${cls}" d="M${b.x},${b.y + ry} v${b.h - 2 * ry} a${b.w / 2},${ry} 0 0 0 ${b.w},0 v${-(b.h - 2 * ry)} a${b.w / 2},${ry} 0 0 0 ${-b.w},0 z"/>`
      + `<path class="ax-store-top" d="M${b.x},${b.y + ry} a${b.w / 2},${ry} 0 0 0 ${b.w},0"/>`;
  } else {
    shape = `<rect class="${cls}" x="${b.x}" y="${b.y}" width="${b.w}" height="${b.h}" rx="${b.kind === 'core' ? 14 : 9}"/>`;
  }
  const mono = b.kind === 'svc' || b.kind === 'core';
  const top = b.kind === 'ext' ? b.y + 20 : b.y + (b.kind === 'store' ? 26 : 22) + (b.sub.length > 1 ? 0 : 3);
  const name = `<text class="ax-name${mono ? ' ax-mono' : ''}" x="${cx}" y="${top}">${esc(b.name)}</text>`;
  const sub = b.sub.map((s, i) => (s ? `<text class="ax-sub" x="${cx}" y="${top + 16 + i * 14}">${esc(s)}</text>` : '')).join('');
  let gate = '';
  if (b.gate) {
    const w = b.gate.length * 6.1 + 18, gx = cx - w / 2, gy = b.y + b.h - 4;
    gate = `<rect class="ax-gate" x="${gx.toFixed(1)}" y="${gy}" width="${w.toFixed(1)}" height="18" rx="9"/><text class="ax-gate-text" x="${cx}" y="${gy + 12.5}">${esc(b.gate)}</text>`;
  }
  return `<g ${hit(b.id, `${b.name}: details`, near(b.id))}>${shape}${name}${sub}${gate}</g>`;
}

function edge(e) {
  const d = 'M' + e.pts.map((p) => p.join(',')).join(' L');
  const marks = ` marker-end="url(#ax-h-${e.kind})"` + (e.both ? ` marker-start="url(#ax-h-${e.kind})"` : '');
  const label = [e.label, e.label2].filter(Boolean).map(([t, x, y]) => `<text class="ax-label ax-label-${e.kind}" x="${x}" y="${y}">${esc(t)}</text>`).join('');
  // a wide, unseen stroke under the line, so a finger or a pointer can hit it
  return `<g ${hit(edgeId(e), `${byId[e.from].name} to ${byId[e.to].name}: details`, [e.from, e.to])}><path class="ax-edge-hit" d="${d}"/>`
    + `<path class="ax-edge ax-edge-${e.kind}" d="${d}"${marks}/>${label}</g>`;
}

const marker = (kind) => `<marker id="ax-h-${kind}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path class="ax-head ax-head-${kind}" d="M0,1 L10,5 L0,9 z"/></marker>`;

/** The SVG for wide screens. */
export function svg() {
  const zones = ZONES.map((z) => `<rect class="ax-zone ax-zone-${z.id}" x="${z.x}" y="${z.y}" width="${z.w}" height="${z.h}" rx="16"/>`
    + `<text class="ax-zone-title ax-zone-title-${z.id}" x="${z.x + 14}" y="${z.y + 22}">${esc(z.title)}</text>`).join('');
  return '<svg class="arch-svg" viewBox="0 0 1200 825" role="group" aria-labelledby="arch-svg-t">'
    + '<title id="arch-svg-t">The architecture of a Suslik server. Each box and line opens its details.</title>'
    + `<defs>${['pub', 'in', 'out'].map(marker).join('')}</defs>`
    + zones + EDGES.map(edge).join('') + BOXES.map(box).join('') + '</svg>';
}

const LAYERS = [
  ['dev', 'Your devices'],
  ['edge', 'Edge'],
  ['assistant', 'Assistant'],
  ['memory', 'Memory'],
  ['jobs', 'Jobs, sandbox, upkeep'],
  ['out', 'Leaves your server'],
];
// What joins one layer to the next, in the narrow version.
const BETWEEN = { dev: 'HTTPS + WebSocket', edge: 'WebSocket', assistant: 'MCP', memory: 'internal networks', jobs: 'outbound only' };

/** The same boxes as layers, for narrow screens: one button each. */
export function stack() {
  const row = (b) => `<li><button type="button" class="ax-row ax-row-${b.kind}" data-ax="${b.id}" data-near="${near(b.id).join(' ')}" aria-haspopup="dialog">`
    + `<strong class="${b.kind === 'svc' || b.kind === 'core' ? 'ax-mono' : ''}">${esc(b.name)}</strong>`
    + `<span>${esc(b.sub.filter(Boolean).join(' · ').replace(/:\s·/g, ':'))}</span>${b.gate ? `<span class="ax-gate-chip">${esc(b.gate)}</span>` : ''}</button></li>`;
  return '<ol class="arch-stack" aria-label="The architecture, layer by layer">'
    + LAYERS.map(([id, title]) => `<li class="ax-layer ax-layer-${id}"><p class="ax-layer-title">${esc(title)}</p><ul>${BOXES.filter((b) => b.layer === id).map(row).join('')}</ul></li>`
      + (BETWEEN[id] ? `<li class="ax-between ax-between-${id === 'jobs' ? 'out' : 'in'}" aria-hidden="true"><span>${esc(BETWEEN[id])}</span></li>` : '')).join('')
    + '</ol>';
}

/** The details of every box and line, for the panel to show; hidden, read by site/arch.js. */
export function details() {
  const dl = (rows) => '<dl>' + rows.filter(([, v]) => v).map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('') + '</dl>';
  const proto = (e) => [e.label?.[0], e.label2?.[0]].filter(Boolean).join(' + ');
  const talks = (id) => EDGES.filter((e) => e.from === id || e.to === id)
    .map((e) => { const o = byId[e.from === id ? e.to : e.from]; return `${esc(o.name)}${proto(e) ? ` <span>(${esc(proto(e))})</span>` : ''}`; }).join(', ');
  const boxes = BOXES.map((b) => {
    const d = DETAILS[b.id];
    const kind = KIND_LABEL[b.kind];
    return `<div data-ax="${b.id}"><p class="ax-p-kind">${kind}</p><h3 class="${b.kind === 'svc' || b.kind === 'core' ? 'ax-mono' : ''}">${esc(b.name)}</h3>`
      + dl([['What', esc(d.what)], ['Runs', d.runs && esc(d.runs)], ['Keeps', d.stores && esc(d.stores)], ['Receives', d.gets && esc(d.gets)],
        ['Talks to', talks(b.id)], ['Guard', d.guard && esc(d.guard)]]) + '</div>';
  });
  const edges = EDGES.map((e) => `<div data-ax="${edgeId(e)}"><p class="ax-p-kind">${KIND_WORD[e.kind]}</p>`
    + `<h3><span class="ax-mono">${esc(byId[e.from].name)}</span> ${e.both ? '↔' : '→'} <span class="ax-mono">${esc(byId[e.to].name)}</span></h3>`
    + dl([['Carries', esc(proto(e) || 'internal traffic')], ['From', esc(DETAILS[e.from].what)], ['To', esc(DETAILS[e.to].what)]]) + '</div>');
  return `<div class="ax-data" hidden>${boxes.join('')}${edges.join('')}</div>`;
}

/** The one panel every box and line opens: a side card on wide screens, a bottom sheet on phones. */
export const PANEL = '<aside class="card glass frost ax-panel" role="dialog" aria-labelledby="ax-panel-h" hidden>'
  + '<div class="ax-panel-head"><div><p class="ax-p-kind"></p><h3 id="ax-panel-h" tabindex="-1">Details</h3></div><button type="button" class="ax-close" aria-label="Close">×</button></div>'
  + '<div class="ax-panel-body"></div></aside>';

/** The legend, under either version. */
export const LEGEND = '<ul class="arch-legend" aria-label="Key">'
  + '<li><span class="ax-key ax-key-pub"></span>from your devices, encrypted</li>'
  + '<li><span class="ax-key ax-key-in"></span>inside the server</li>'
  + '<li><span class="ax-key ax-key-out"></span>leaves the server</li>'
  + '<li><span class="ax-key ax-key-gate"></span>needs your approval</li>'
  + '<li><span class="ax-key ax-key-store"></span>data store</li>'
  + '<li class="ax-hint">Tap or click any part for details</li></ul>';
