// SPDX-License-Identifier: AGPL-3.0-only

// Optional, item-scoped diagram. The agent supplies data only. Applications
// that already display links can open it with the same sandbox as a widget.
import { plot } from './agent-projection.js';
import { readFileSync } from 'node:fs';
import { randomBytes, timingSafeEqual } from 'node:crypto';
import { isDeepStrictEqual } from 'node:util';
import { BridgeError } from './bridge.js';

const invalid = () => { throw new BridgeError(400, 'Check diagram field, title, note and blocks on a 100 by 100 grid'); };
const label = (v, max) => {
  if (typeof v !== 'string' || !v.trim() || v.length > max || /\/widget\//i.test(v)) invalid();
  return v.trim();
};

export function toolFields (fields) {
  return Object.fromEntries(Object.entries(fields).filter(([, f]) => f.type !== 'link' || !/\/widget\//i.test(f.url)));
}

export function attachDiagram (snapshot, itemId, fields, input, config, groups) {
  const prior = snapshot.diagrams?.[itemId];
  if (prior && fields[prior.field]?.url !== prior.url) delete snapshot.diagrams[itemId];
  if (input === undefined) return;
  if (input === null) {
    if (prior && fields[prior.field]?.url === prior.url) delete fields[prior.field];
    if (prior) delete snapshot.diagrams[itemId];
    return;
  }
  const { field, blocks } = input;
  const agent = snapshot.bundle.agent;
  if (!agent.fields.some(f => f.key === field && f.type === 'link') ||
      agent.actions?.some(a => a.payload?.open === field) || !Array.isArray(blocks) || !blocks.length || blocks.length > 20) invalid();
  const data = { title: label(input.title, 80), note: label(input.note, 500), blocks: blocks.map(b => {
    if (!b || ![b.x, b.y, b.w, b.h].every(Number.isInteger) || b.x < 0 || b.y < 0 ||
        b.w < 10 || b.h < 10 || b.x + b.w > 100 || b.y + b.h > 100) invalid();
    return { x: b.x, y: b.y, w: b.w, h: b.h, label: label(b.label, 48), detail: label(b.detail, 420) };
  }) };
  if (groups?.length) data.groups = groups;
  for (const [i, a] of data.blocks.entries()) {
    if (data.blocks.slice(0, i).some(b => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h)) invalid();
  }
  if (prior && prior.field !== field && fields[prior.field]?.url === prior.url) delete fields[prior.field];
  const token = prior && prior.field === field && isDeepStrictEqual(prior.data, data) && prior === snapshot.diagrams[itemId]
    ? prior.token : randomBytes(24).toString('base64url');
  const url = config.publicOrigin + (config.basePath || '') + '/widget/' + agent.id + '/' + token;
  snapshot.diagrams ??= {};
  snapshot.diagrams[itemId] = { field, token, url, data };
  fields[field] = { type: 'link', url, label: data.title };
}

const escape = s => s.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');

export function linkedDiagram (agents, id, token) {
  if (!agents || !/^ag_[a-f0-9-]{36}$/.test(id) || !/^[\w-]{32}$/.test(token)) return null;
  let snapshot;
  try { snapshot = agents.get(id); } catch (e) { if (e.status === 404) return null; throw e; }
  const { agent, items } = snapshot.bundle;
  const chat = agents.bridge.store?.chatById(agent.chatId);
  if (!chat || chat.deleted || chat.user_id !== 1) return null;
  const found = Object.entries(snapshot.diagrams || {}).find(([, d]) => timingSafeEqual(Buffer.from(token), Buffer.from(d.token)));
  if (!found) return null;
  const [itemId, { field, url, data }] = found;
  if (items.find(i => i.id === itemId)?.fields[field]?.url !== url) return null;
  return { html: render(data) };
}

const page = readFileSync(new URL('../assets/agent-diagram.html', import.meta.url), 'utf8');

function render ({ title, note, blocks, groups }) {
  // Coordinates use one scale on both axes. Discard only the unused outer
  // margins, keeping gaps, setbacks and the proportions of older drawings.
  const left = Math.min(...blocks.map(b => b.x));
  const top = Math.min(...blocks.map(b => b.y));
  const width = Math.max(...blocks.map(b => b.x + b.w)) - left;
  const height = Math.max(...blocks.map(b => b.y + b.h)) - top;
  const parts = {
    width, height,
    evidence: groups?.length ? '<aside><h2>Photo geometry</h2><p>MapAnything · Top view at relative scale. Each group has its own orientation.</p>' + groups.map(plot).join('') + '</aside>' : '',
    title: escape(title), note: escape(note),
    buttons: blocks.map((b,i)=>`<button aria-label="${i+1}" aria-pressed="false" style="left:${100 * (b.x-left)/width}%;top:${100 * (b.y-top)/height}%;width:${100*b.w/width}%;height:${100*b.h/height}%"><b>${i+1}</b><span>${escape(b.label)}</span></button>`).join(''),
    details: blocks.map((b,i)=>`<article tabindex="0"><strong>${i+1} · ${escape(b.label)}</strong>${escape(b.detail)}</article>`).join(''),
  };
  return page.replace(/{{(\w+)}}/g, (_, key) => parts[key]);
}
