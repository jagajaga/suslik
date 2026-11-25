// SPDX-License-Identifier: AGPL-3.0-only
// Page entry: starts the gate and walks the user through hero -> path (with the AI step) ->
// progress -> done or failure. Every module it wires is given what it needs (DI); this file
// owns which card is on screen, the gate's lifetime and the unload warnings.
import { aurora } from '../vendor/coaurora/src/index.js';
import { createGate, lockdownMissed } from './gate-host.js';
import { createApi } from './api.js';
import { renderClaim } from './claim.js';
import { renderAiStep } from './ai-step.js';
import { renderKeysStep } from './keys-step.js';
import { keyEvents } from './keys.js';
import { answerEvents } from './answers.js';
import { fromBase64, newSetupCode } from './base32.js';
import { renderCloud } from './cloud.js';
import { doneModel, renderDone } from './done.js';
import { renderHero } from './hero.js';
import { prereleaseHooks } from './hooks.js';
import { anchor, safeLink } from './links.js';
import { linuxCardModel, renderLinux } from './linux.js';
import { macModel, renderMac } from './mac.js';
import { progressModel, renderProgress } from './progress.js';
import { clearResume, loadResume } from './resume.js';
import { block, button, card, codeBlock, field, message } from './ui.js';

const MAIN_ADDRESS_SETTLE_MS = 600;

const info = JSON.parse(document.getElementById('build-info').textContent);
const root = document.documentElement;
root.dataset.build = info.release === null ? 'dev' : 'release';
root.dataset.lockdownMissed = lockdownMissed.join(' ');
// look.css scales the canvas up by 1.12 (its faded rim stays outside the viewport): the pixel cap
// (coaurora's default 4.2e6) grows by the same area, so a big screen keeps a dither pixel per pixel.
aurora(document.body, { reducedMotion: 'auto', resolutionCap: 4.2e6 * 1.12 * 1.12 });
// The promise about the keys sits above the build stamp on every screen.
const footer = document.querySelector('footer.stamp');
footer.prepend(renderClaim(info.commit));
const page = document.querySelector('main.page');

function show(...cards) {
  page.replaceChildren(...cards.filter((c) => c !== null && c !== undefined));
  window.scrollTo(0, 0);
}

const GATE_TROUBLE = {
  lockdown: 'This browser did not let the page shut off its own network access, so it will not handle your keys. Try a current Firefox, Chrome or Safari.',
  module: 'The part of the page that talks to your provider and server stopped. Reload the page; if a server was already created, the page offers to resume or delete it.',
};

function gateError(reason) {
  const box = card('The page cannot continue', [message(reason === 'lockdown' ? GATE_TROUBLE.lockdown : GATE_TROUBLE.module, 'error')]);
  box.setAttribute('data-testid', 'gate-error');
  show(box);
  root.dataset.gate = 'failed';
}

async function start() {
  let gate;
  try {
    gate = await createGate(fromBase64(document.getElementById('gate-wasm').textContent));
  } catch (e) {
    gateError(e && e.reason);
    return;
  }
  root.dataset.gate = 'ready';
  runPage(gate);
}

function runPage(gate) {
  const api = createApi(gate);
  let failed = false;
  let current = null; // the path on screen: { dispose }
  let progress = null; // { dispose, mode }
  let done = null;
  let finished = false;

  gate.onOutput((note) => {
    if (note.kind !== 'gateFailed' || failed) return;
    failed = true;
    if (progress) progress.dispose();
    if (done) done.dispose();
    gateError('module');
  });

  // Linux and Other: no server of ours is billed, but leaving loses the setup code and the result.
  window.addEventListener('beforeunload', (e) => {
    if (progress && progress.mode === 'linux' && !finished && !failed) e.preventDefault();
  });

  // The subscriptions of one path, dropped when the user picks another.
  function scope() {
    const offs = [];
    return {
      api: { ...api, on: (kind, cb) => { const off = api.on(kind, cb); offs.push(off); return off; } },
      own: (off) => { offs.push(off); },
      dispose: () => { for (const off of offs) off(); offs.length = 0; },
    };
  }

  // A fresh gate for a fresh path: nothing typed for another path carries over.
  function freshGate() {
    gate.reset();
    if (info.release !== null) {
      api.setRelease({ version: info.release, sha256: info.setupSha256, url: info.setupUrl, prerelease: info.prerelease });
    }
  }

  let downloadToken = '';
  // The "More features" keys go in as secrets with SETUP_KEYS; the gate sends them to the server
  // only, when it asks (progress.js), never in the cloud-init.
  function sendAnswers(ai, keys, cloud) {
    for (const ev of answerEvents({ ...ai.form(), cloud, prerelease: info.prerelease && cloud, downloadToken })) gate.send(ev);
    for (const ev of keyEvents(keys.values())) gate.send(ev);
  }

  function answersReady(ai, keys, cloud) {
    return ai.model().ready && keys.model().ready && (!(info.prerelease && cloud) || downloadToken !== '');
  }

  // `onChange` runs on every keystroke: the token is one of the answers Create waits for, so
  // typing it last must unlock Create too.
  function tokenField(onChange) {
    const hooks = info.prerelease ? prereleaseHooks() : null;
    if (hooks === null) return null;
    return hooks.renderToken({ field, emit: (ev) => { downloadToken = ev.value; gate.send(ev); onChange(); } });
  }

  function choose(path) {
    if (current) current.dispose();
    freshGate();
    if (path === 'cloud') current = showCloud();
    else if (path === 'linux') current = showLinux();
    else current = showMac();
  }

  function showHero() {
    if (current) current.dispose();
    current = null;
    show(renderHero(choose));
  }

  function backLink() {
    return button('Choose another way', showHero, { kind: 'link', testid: 'path-back' });
  }

  // Tell the gate the address is on screen only once it is: status requests wait for this. The
  // progress card is put on the page right after it draws, so look again until it is there
  // (timers, unlike animation frames, also run in a background tab).
  function shownWhenDrawn(ip) {
    let tries = 0;
    const look = () => {
      const el = page.querySelector('[data-testid="server-address"]');
      if (el && el.isConnected && el.textContent === ip) api.serverShown(ip);
      else if (!failed && ++tries < 600) setTimeout(look, 100);
    };
    setTimeout(look, 0);
  }

  function startProgress(mode, provider, server, before, onChangeAnswers) {
    if (progress || failed) return;
    const now = Date.now();
    let model = progressModel(null, { type: 'start', mode, provider }, now);
    if (server) model = progressModel(model, { type: 'server', id: server.id, name: server.name, host: server.host }, now);
    const view = renderProgress(model, {
      api: { ...api, serverShown: shownWhenDrawn },
      ui: { card, button },
      links: { safeLink, anchor },
      clearResume,
      sendLinuxAnswers: () => api.sendLinuxAnswers(),
      sendKeys: () => gate.send({ kind: 'sendKeys' }),
      subscribe: (cb) => gate.onOutput(cb),
      onDone: (result) => showDone(result, mode === 'cloud' ? provider : null),
      onChangeAnswers,
      mode,
      provider,
    });
    progress = { dispose: view.dispose, mode };
    show(...before, card('Setting up your server', view.element));
  }

  function showDone(result, provider) {
    finished = true;
    if (current) current.dispose();
    current = null;
    progress.dispose();
    done = renderDone(doneModel(result, Date.now(), provider), { card, button, anchor, clearResume });
    show(done.element);
  }

  // The pasted address goes to the gate once typing stops, so a half-typed address is never polled.
  function addressField(s, label) {
    let timer = null;
    return field({
      label,
      testid: 'linux-server',
      onInput: (text) => {
        if (timer !== null) clearTimeout(timer);
        timer = setTimeout(() => { timer = null; s.address = text; s.api.setLinuxServer(text); }, MAIN_ADDRESS_SETTLE_MS);
      },
    });
  }

  function addressTrouble(s, slot) {
    s.api.on('invalid', (note) => {
      if (note.what === 'address') slot.replaceChildren(message('That is not a public address like https://k7m2qx-203-0-113-7.sslip.io.', 'error'));
    });
    s.api.on('serverKnown', () => slot.replaceChildren());
  }

  function showCloud() {
    const s = scope();
    const onAnswers = [];
    let ready = false;
    const recheck = () => {
      const now = answersReady(ai, keys, true);
      if (now === ready) return;
      ready = now;
      for (const cb of onAnswers) cb();
    };
    const ai = renderAiStep({ cloud: true, onChange: recheck });
    const keys = renderKeysStep({ onChange: recheck });
    const aiPart = block('ai-part', [ai.element, keys.element, tokenField(recheck)]);
    const back = backLink();
    const trouble = block('address-trouble', []);
    addressTrouble(s, trouble);
    let cardEl = null;
    // The card sends the answers right before a create or a cloud-init, outside its check of
    // the gate's refusals, which judges the create (or cloud-init) alone.
    const cloudApi = { ...s.api, sendAnswers: () => sendAnswers(ai, keys, true) };
    cardEl = renderCloud({
      api: cloudApi,
      resetGate: freshGate,
      // While a server may exist there is no way back that forgets it.
      onServerMaybe: (maybe) => { back.hidden = maybe; },
      onDispose: s.own,
      buildInfo: info,
      answersReady: () => answersReady(ai, keys, true),
      onAnswersChange: (cb) => onAnswers.push(cb),
      aiStep: () => aiPart,
      linuxStep: () => block('other-address', [addressField(s, 'Paste the new server\'s address (its IP address)'), trouble]),
      onLinux: () => choose('linux'),
      onCreated: (srv) => startProgress('cloud', srv.provider, srv, []),
      isDone: () => finished,
    });
    // Another provider: the server the user made shows its address here, then the progress.
    s.api.on('serverKnown', (note) => {
      if (note.id === '' && !progress) startProgress('linux', null, note, [cardEl]);
    });
    show(cardEl, back);
    return s;
  }

  function showLinux() {
    const s = scope();
    s.api.chooseLinux();
    const next = button('Show the command', reveal, { testid: 'linux-continue', disabled: true });
    const resend = button('Send the answers', sendAgain, { testid: 'answers-resend' });
    const ready = () => answersReady(ai, keys, false);
    const recheck = () => { next.disabled = !ready(); resend.disabled = !ready(); };
    const ai = renderAiStep({ heading: false, onChange: recheck });
    const keys = renderKeysStep({ onChange: recheck });
    let code = '';
    let again = null;
    next.disabled = !ready();
    const back = backLink();
    show(card('AI and you', [ai.element, keys.element, next]), back);

    function reveal() {
      if (!ready()) return;
      sendAnswers(ai, keys, false);
      code = newSetupCode();
      s.api.setSecret('setupCode', code);
      let model;
      try {
        model = linuxCardModel(info, code);
      } catch (e) {
        show(card('Run it on your own Linux machine', [message('This development build has no Linux command.', 'error')]), back);
        return;
      }
      const trouble = block('address-trouble', []);
      addressTrouble(s, trouble);
      const linuxCard = renderLinux(model, { card, message, codeBlock, field: () => addressField(s, model.serverLabel), emit: () => {} });
      linuxCard.append(trouble);
      s.api.on('serverKnown', (note) => {
        if (!progress) startProgress('linux', null, note, [linuxCard], changeAnswers);
      });
      show(linuxCard, back);
    }

    // The server refused the answers: the AI step comes back above the progress.
    function changeAnswers() {
      if (again !== null) return;
      again = card('AI and you', [ai.element, keys.element, resend]);
      page.prepend(again);
      window.scrollTo(0, 0);
    }

    // The gate has no way to take an answer back: a fresh one gets the setup code the server
    // already has, the new answers and the address again, and the progress sends them.
    function sendAgain() {
      if (!ready() || again === null) return;
      again.remove();
      again = null;
      freshGate();
      s.api.chooseLinux();
      s.api.setSecret('setupCode', code);
      sendAnswers(ai, keys, false);
      s.api.setLinuxServer(s.address ?? '');
    }
    return s;
  }

  function showMac() {
    show(renderMac(macModel(), { card, message }), backLink());
    return { dispose: () => {} };
  }

  // A reload after Create finds the billed server again: straight to the Cloud card's resume.
  const saved = loadResume();
  if (saved !== null && (saved.provider === 'hetzner' || saved.provider === 'digitalocean')) choose('cloud');
  else showHero();
}

start();
