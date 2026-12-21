// SPDX-License-Identifier: AGPL-3.0-only
// The installed apps already open the owner's sign-in URL. After Proton signs in,
// the same action opens this page with a short-lived ticket in its fragment.
// The page never sees the account session, a share ID or the new token.
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';

const css = readFileSync(new URL('../assets/proton-vault.css', import.meta.url), 'utf8');

function picker () {
  const ticket = location.hash.slice(1);
  history.replaceState(null, '', location.pathname);
  const el = (id) => document.getElementById(id);
  const form = el('form');
  const list = el('list');
  let ended = false;
  function show (title, text) {
    el('title').textContent = title;
    el('detail').textContent = text;
    form.hidden = true;
    list.replaceChildren();
    el('back').hidden = false;
  }
  function finish (title, text) {
    ended = true;
    show(title, text);
  }
  function expired () {
    finish('Selection expired', 'Return to Proton Pass in Suslik and sign in again to choose a vault.');
  }
  async function send (choice) {
    if (ended) return;
    if (!/^[\w-]{43}$/.test(ticket)) return expired();
    if (choice) show(choice === 'cancel' ? 'Cancelling…' : 'Connecting…', 'Please wait a moment.');
    try {
      const r = await fetch(location.pathname, {
        method: 'POST', credentials: 'omit', redirect: 'error', cache: 'no-store',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ticket, choice })
      });
      if (!r.ok) throw new Error();
      const data = await r.json();
      if (ended) return;
      if (data.state === 'checking') {
        show('Connecting…', 'Checking read-only access to the selected vault.');
        return setTimeout(() => send(), 1500);
      }
      if (data.state === 'connected') return finish('Vault connected', 'Suslik has read-only access to this vault for three months. You can disconnect it in Settings.');
      if (data.state === 'cancelled') return finish('Selection cancelled', 'No vault was connected.');
      if (data.state === 'failed') return finish('Couldn’t connect', data.detail);
      if (data.state !== 'choose') return expired();
      el('title').textContent = 'Choose a vault';
      el('detail').textContent = 'Suslik will have read-only access to one vault for three months. Your other vaults stay private.';
      for (const v of data.vaults) {
        const label = document.createElement('label');
        const item = document.createElement('input');
        item.type = 'radio';
        item.name = 'vault';
        item.value = v.key;
        item.required = true;
        const name = document.createElement('bdi');
        name.textContent = v.name;
        label.append(item, name);
        list.append(label);
      }
      form.hidden = false;
    } catch {
      finish('Connection interrupted', 'Return to Suslik to check the status. If it still says Choose a vault, tap it to reopen this page.');
    }
  }
  form.onchange = () => { el('confirm').disabled = false; };
  form.onsubmit = (e) => {
    e.preventDefault();
    const selected = list.querySelector(':checked');
    if (selected) send(selected.value);
  };
  el('cancel').onclick = () => send('cancel');
  window.addEventListener('pagehide', () => { ended = true; list.replaceChildren(); });
  window.addEventListener('pageshow', (e) => { if (e.persisted) expired(); });
  send();
}

const script = '(' + picker.toString() + ')()';
const hash = (s) => createHash('sha256').update(s).digest('base64');
const html = `<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Proton Pass · Suslik</title><style>${css}</style>
<main><article>
<header><svg viewBox="0 0 40 40" aria-hidden="true"><rect width="40" height="40" rx="13" fill="#6245bb"/>
<g stroke="white" fill="none" stroke-width="2.4" stroke-linecap="round"><circle cx="24" cy="16" r="6.5"/>
<path d="M19 21l-9 9m3-3 3 3m0-6 2 2"/></g></svg><div>Proton Pass <span> / Suslik</span></div></header>
<div role="status"><h1 id="title">Loading vaults…</h1><p id="detail"></p></div>
<form id="form" hidden><fieldset id="list" aria-label="Vaults"></fieldset>
<button id="confirm" disabled>Connect vault</button><button type="button" id="cancel">Cancel</button></form>
<a id="back" hidden href="suslik://settings/connector-proton-pass">Back to Suslik</a>
</article></main><script>${script}</script></html>`;

export function registerProtonVault (app, connectors) {
  app.get('/api/v1/connect/proton/vault', async (_, reply) => reply
    .header('Cache-Control', 'no-store')
    .header('Referrer-Policy', 'no-referrer')
    .header('X-Content-Type-Options', 'nosniff')
    .header('Content-Security-Policy', `default-src 'none'; script-src 'sha256-${hash(script)}'; style-src 'sha256-${hash(css)}'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`)
    .type('text/html; charset=utf-8').send(html));

  app.post('/api/v1/connect/proton/vault', { bodyLimit: 256 }, async (req, reply) => {
    reply.header('Cache-Control', 'no-store');
    const { ticket, choice } = req.body || {};
    const expired = { state: 'expired' };
    if (!connectors?.enabled || typeof ticket !== 'string' || !/^[\w-]{43}$/.test(ticket) ||
        (choice !== undefined && (typeof choice !== 'string' || !/^(?:cancel|[\w-]{16})$/.test(choice)))) return expired;
    if (connectors.limiter.take('vault:' + req.ip, 90, 60000)) return reply.code(429).send(expired);
    try {
      const r = await connectors.client.call('POST', '/v1/connectors/proton-pass/vault', { ticket, choice });
      if (r.state === 'choose') return { state: r.state, vaults: r.vaults.map(({ key, name }) => ({ key, name })) };
      if (r.state === 'failed') return { state: r.state, detail: String(r.detail).slice(0, 300) };
      if (['checking', 'connected', 'cancelled'].includes(r.state)) return { state: r.state };
      return expired;
    } catch { return reply.code(503).send(expired); }
  });
}
