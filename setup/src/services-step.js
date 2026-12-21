// SPDX-License-Identifier: AGPL-3.0-only
// The "Connect your services" step: every service, grouped, one row each (ui.js serviceRow), with its own Connect and
// Skip; Continue waits until each one is connected, left for the app or skipped. The rules are services.js's
// (servicesModel); this module only draws them and asks the gate to check a key.
//
// Contract (main.js wires it; this module never reaches the gate, the network or another step):
//   renderServicesStep(deps) -> { element, model(), values(), setServer(info), dispose() }
//   deps:
//     onChange(model)       optional: after every change (a choice, a keystroke, a check's answer).
//     onContinue(model)     optional: when given, the step draws its own Continue (testid services-continue) and a
//                           hint under it, and calls this when Continue is pressed with every service decided.
//     checkKey(name, value) optional: -> Promise<'ok' | 'bad' | 'unknown'>, for the keys in services.js CHECKED_KEYS
//                           (the gate's api.checkKey: the caller puts the value in the gate, then asks). A value
//                           changed meanwhile drops the old answer. Without it, keys are checked by shape only.
//     anchor(text, url)     optional: links.js anchor (the default); the only way a link is made.
//     wait(fn, ms)          optional: a timer (setTimeout by default) -> a cancel function; the check waits for typing
//                           to stop (CHECK_SETTLE_MS).
//   model()      servicesModel(...) now: services and their states, ready, left, counts, connectInApp, values.
//   values()     what goes to the server: { KEY: value, CONNECT_IN_APP? } (servicesEvents() makes the gate events).
//   setServer(info)  once the new server is known or answers: { host (its name or https URL), connectLinks
//                (status result.connect_links: { google }) }. Any part may come later or again; the Google group
//                then shows the redirect address the owner's client needs, and "Sign in with Google".
//   dispose()    stops pending checks; nothing is called after it.
import { CHECKED_KEYS, GOOGLE_SIGNIN_PARTS, SERVICE_GROUPS, googleRedirectUri, googleSigninLink, serviceChip, serviceWhere, servicesHint, servicesModel, servicesSummary } from './services.js';
import { keySpec, keyTestId, keyValue } from './keys.js';
import { anchor } from './links.js';
import { block, button, codeBlock, disclosure, field, message, para, serviceRow } from './ui.js';

const CHECK_SETTLE_MS = 700;

export const SERVICES_STEP_INTRO = 'Connect the services you want and skip the rest. A key goes only '
  + 'to your new server, never to your cloud provider; a sign-in that needs your phone is finished in the Suslik app, '
  + 'and its Inbox reminds you.';

function defaultWait(fn, ms) {
  const t = setTimeout(fn, ms);
  return () => clearTimeout(t);
}

export function renderServicesStep(deps = {}) {
  const link = deps.anchor ?? anchor;
  const wait = deps.wait ?? defaultWait;
  const decisions = {};
  const values = {};
  const checks = {};
  const pending = {}; // name -> cancel
  let server = { host: null, connectLinks: {} };
  let disposed = false;
  const current = () => servicesModel({ decisions, values, checks });

  const rows = {}; // id -> { row, slots: { KEY: errorSlot }, notes: { KEY: slot } }
  const sharedSlots = {}; // KEY -> { error, note }
  const groupParts = []; // redraw functions per group

  // One key's field, as the old "More features" step drew it (keys.js texts). opts.noLink: the group says where to get
  // it (the Google client: a Web application client, which keys.js's Desktop link is not).
  function keyItem(name, slots, opts = {}) {
    const k = keySpec(name);
    const error = block('field-error', []);
    const note = block('field-error', []);
    slots[name] = { error, note };
    const where = [];
    if (k.where) where.push(para(k.where, 'key-where'));
    const keyLink = k.link && !opts.noLink ? link(k.linkText, k.link) : null;
    if (keyLink) where.push(block('key-link', [keyLink]));
    return block('key-item', [
      field({ label: k.label, testid: keyTestId(name), secret: true, onInput: (v) => typed(name, v) }),
      error,
      note,
      k.unlocks ? para(k.unlocks, 'key-unlocks') : null,
      ...where,
    ]);
  }

  function inAppLine(s) {
    if (s.how === 'guide') {
      const a = link('Open its guide', s.guide);
      return block('service-guide', [para('The apps cannot add it yet: it is added on your server, by its guide. '
        + "Connect leaves the guide in your app's Inbox, for after setup.", 'key-where'), a ? block('key-link', [a]) : null]);
    }
    const where = serviceWhere(s.id);
    return para(`Finish it in the Suslik app once your server is up: ${where}. After setup, your Inbox has an item that opens it.`, 'key-where');
  }

  // The Google group's own part: the client typed once for all of it, where Google must send its answer, and the
  // server's "Sign in with Google" once it has one.
  function googleShared(g) {
    const slots = {};
    const steps = para('In Google Cloud, create an OAuth client of type Web application, then paste its ID and secret here. '
      + 'Gmail, Calendar, Contacts and Drive all use it.', 'key-where');
    const cloudLink = link('Open Google Cloud credentials', 'https://console.cloud.google.com/apis/credentials');
    const redirect = block('service-redirect', []);
    redirect.setAttribute('data-testid', 'service-google-redirect');
    const signin = block('service-signin', []);
    signin.setAttribute('data-testid', 'service-google-signin');
    const fields = g.shared.map((name) => keyItem(name, slots, { noLink: true }));
    for (const name of g.shared) sharedSlots[name] = slots[name];
    const el = block('service-shared', [steps, cloudLink ? block('key-link', [cloudLink]) : null, redirect, ...fields, signin]);
    el.setAttribute('data-testid', 'service-shared-' + g.id);
    let drawnRedirect;
    let drawnSignin;
    function draw(m) {
      const inGroup = m.services.filter((s) => s.group === g.id);
      el.hidden = !inGroup.some((s) => s.decision === 'connect' && googleKeyed(s.id));
      const uri = googleRedirectUri(server.host);
      if (uri !== drawnRedirect) {
        drawnRedirect = uri;
        redirect.replaceChildren(...(uri
          ? [para('Add this address to the client\'s Authorised redirect URIs:', 'key-where'), codeBlock(uri, 'service-google-redirect-uri', { breaks: redirectBreaks(uri) })]
          : [para('Your server\'s address shows here once it is up: add it to the client\'s Authorised redirect URIs.', 'key-where')]));
      }
      const parts = inGroup.filter((s) => s.state === 'in-app' && GOOGLE_SIGNIN_PARTS.includes(s.id)).map((s) => s.id);
      const href = googleSigninLink(server.connectLinks?.google, parts);
      if (href !== drawnSignin) {
        drawnSignin = href;
        const a = href ? link('Sign in with Google', href) : null;
        if (a) a.className = 'button';
        signin.replaceChildren(...(a ? [para('Your server is up: sign in with Google now, in a new tab, or later in the app.', 'key-where'), a] : []));
      }
    }
    return { element: el, draw };
  }

  // The address wraps only between the server's name and the path: never inside the name, at one of its dashes.
  function redirectBreaks(uri) {
    const cut = uri.indexOf('/api/');
    return [uri.slice(0, cut), uri.slice(cut)];
  }

  function googleKeyed(id) {
    return SERVICE_GROUPS.some((g) => g.shared.length && g.services.some((s) => s.id === id && s.keys.some((k) => g.shared.includes(k))));
  }

  function rowFor(s, g) {
    const slots = {};
    const own = s.keys.filter((name) => !g.shared.includes(name));
    const r = serviceRow({
      title: s.title,
      blurb: s.blurb,
      testid: 'service-' + s.id,
      onConnect: () => decide(s.id, 'connect'),
      onSkip: () => decide(s.id, 'skip'),
      onUndo: () => decide(s.id, null),
    });
    const body = [];
    if (s.keys.length && own.length === 0) body.push(para('Uses your Google client, above.', 'key-where'));
    for (const name of own) body.push(keyItem(name, slots));
    if (s.how !== 'key') body.push(inAppLine(s));
    r.body.replaceChildren(...body);
    const id = s.id;
    rows[id] = { row: r, slots };
    return r.element;
  }

  const groups = SERVICE_GROUPS.map((g) => {
    const title = document.createElement('h3');
    title.textContent = g.title;
    const shared = g.shared.length ? googleShared(g) : null;
    if (shared) groupParts.push(shared.draw);
    const all = g.id === 'google' ? button('Connect all Google services', () => {
      for (const id of GOOGLE_SIGNIN_PARTS) decisions[id] = 'connect';
      changed();
    }, { testid: 'service-google-all' }) : null;
    if (all) groupParts.push((m) => {
      const selected = GOOGLE_SIGNIN_PARTS.every((id) => m.services.some((s) => s.id === id && s.decision === 'connect'));
      all.hidden = selected;
    });
    const el = block('service-group', [title, para(g.blurb, 'service-group-blurb'), all ? block('actions google-actions', [all]) : null, shared ? shared.element : null, ...g.services.map((s) => rowFor(s, g))]);
    if (deps.optional) {
      title.remove();
      const section = disclosure(g.title, '', [el], { testid: 'service-group-' + g.id });
      groupParts.push((m) => {
        const chosen = m.services.filter((s) => s.group === g.id && s.decision === 'connect');
        section.setNote(chosen.some((s) => s.connecting) ? 'Needs details' : chosen.length ? chosen.length + ' selected' : '');
      });
      return section.element;
    }
    el.setAttribute('data-testid', 'service-group-' + g.id);
    return el;
  });

  const summary = para('', 'services-summary');
  summary.setAttribute('data-testid', 'services-summary');
  summary.setAttribute('aria-live', 'polite');
  const hint = para('', 'step-hint');
  hint.setAttribute('data-testid', 'services-hint');
  hint.setAttribute('aria-live', 'polite');
  const canContinue = (m) => deps.optional ? !m.services.some((s) => s.connecting) : m.ready;
  const next = deps.onContinue
    ? button('Continue', () => { const m = current(); if (canContinue(m) && !disposed) deps.onContinue(m); }, { testid: 'services-continue', disabled: true })
    : null;

  const element = block('services-step', [
    para(deps.optional ? 'Optional. Choose what to connect now. You can add services later in the app.' : SERVICES_STEP_INTRO, 'step-lede'),
    summary,
    ...groups,
    next ? block('actions step-actions', [next]) : null,
    next ? hint : null,
  ]);
  element.setAttribute('data-testid', 'services');

  function slotText(slot, text, tone) {
    if ((slot.textContent || '') === (text || '')) return;
    slot.replaceChildren(...(text ? [message(text, tone)] : []));
  }

  function draw() {
    const m = current();
    for (const s of m.services) {
      const id = s.id;
      const { row, slots } = rows[id];
      row.set({ state: s.state, chip: serviceChip(s), decision: s.decision, expanded: s.decision === 'connect' });
      for (const [name, slot] of Object.entries(slots)) {
        slotText(slot.error, s.errors[name], 'error');
        slotText(slot.note, s.notes[name], 'note');
      }
    }
    // a shared key's message: the first service connecting that has one
    for (const [name, slot] of Object.entries(sharedSlots)) {
      const s = m.services.find((x) => x.decision === 'connect' && (x.errors[name] || x.notes[name]));
      slotText(slot.error, s ? s.errors[name] : null, 'error');
      slotText(slot.note, s ? s.notes[name] : null, 'note');
    }
    for (const g of groupParts) g(m);
    const selected = m.services.filter((s) => s.decision === 'connect');
    summary.textContent = deps.optional ? '' : servicesSummary(m);
    summary.hidden = Boolean(deps.optional);
    if (next) {
      next.disabled = !canContinue(m);
      if (deps.optional) next.textContent = selected.length ? 'Save and continue' : 'Continue without services';
      const pending = selected.filter((s) => s.connecting).map((s) => s.title);
      const why = !deps.optional ? servicesHint(m) : pending.length ? 'Finish or undo your selection for ' + pending.join(', ') + '.' : null;
      hint.textContent = why ?? '';
      hint.hidden = why === null;
    }
    return m;
  }

  function changed() {
    if (disposed) return;
    const m = draw();
    if (deps.onChange) deps.onChange(m);
  }

  function decide(id, decision) {
    if (decision) decisions[id] = decision;
    else delete decisions[id];
    for (const name of CHECKED_KEYS) maybeCheck(name);
    changed();
  }

  function typed(name, text) {
    values[name] = text;
    delete checks[name];
    if (pending[name]) { pending[name](); delete pending[name]; }
    maybeCheck(name);
    changed();
  }

  // A checked key: asked once typing stops, for the value it has then; an answer for an older value is dropped.
  function maybeCheck(name) {
    if (!CHECKED_KEYS.includes(name) || Object.hasOwn(checks, name) || pending[name]) return;
    const value = keyValue(name, values[name]);
    if (value === '' || !current().services.some((s) => s.decision === 'connect' && s.missing.length === 0 && !s.errors[name] && keyUsedBy(s.id, name))) return;
    if (!deps.checkKey) { checks[name] = 'unknown'; return; }
    checks[name] = 'checking';
    pending[name] = wait(() => {
      delete pending[name];
      if (disposed) return;
      let answer;
      try { answer = Promise.resolve(deps.checkKey(name, value)); } catch (e) { answer = Promise.resolve('unknown'); }
      answer.then((res) => res, () => 'unknown').then((res) => {
        if (disposed || keyValue(name, values[name]) !== value || checks[name] !== 'checking') return;
        checks[name] = res === 'ok' || res === 'bad' ? res : 'unknown';
        changed();
      });
    }, CHECK_SETTLE_MS);
  }

  function keyUsedBy(id, name) {
    return SERVICE_GROUPS.some((g) => g.services.some((s) => s.id === id && s.keys.includes(name)));
  }

  draw();

  return {
    element,
    model: current,
    values: () => current().values,
    setServer(info) {
      if (disposed || !info || typeof info !== 'object') return;
      server = {
        host: typeof info.host === 'string' ? info.host : server.host,
        connectLinks: info.connectLinks && typeof info.connectLinks === 'object' ? { ...server.connectLinks, ...info.connectLinks } : server.connectLinks,
      };
      changed();
    },
    dispose() {
      disposed = true;
      for (const cancel of Object.values(pending)) cancel();
    },
  };
}
