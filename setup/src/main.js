// SPDX-License-Identifier: AGPL-3.0-only
// Page entry: starts the gate and walks the user through hero -> the path's steps (steps.js: your AI,
// about you, backups on Linux, the server or the command) -> install, with Connect your services beside it -> done. Every module it wires is given what it needs (DI); this file
// owns which card is on screen, the gate's lifetime and the unload warnings.
import { aurora } from '../vendor/coaurora/src/index.js';
import { createGate, lockdownMissed } from './gate-host.js';
import { createApi } from './api.js';
import { renderClaim } from './claim.js';
import { renderAiStep } from './ai-step.js';
import { renderServicesStep } from './services-step.js';
import { GOOGLE_SIGNIN_PARTS, servicesEvents } from './services.js';
import { renderBackupsStep } from './backups-step.js';
import { BACKUP_INTRO, backupEvents } from './backups.js';
import { backupAutomation } from './backup-auto.js';
import { answerEvents } from './answers.js';
import { fromBase64, newSetupCode } from './base32.js';
import { renderCloud } from './cloud.js';
import { doneModel, renderDone } from './done.js';
import { renderHero } from './hero.js';
import { prereleaseHooks } from './hooks.js';
import { anchor, safeLink } from './links.js';
import { linuxCardModel, renderLinux } from './linux.js';
import { macModel, renderMac } from './mac.js';
import { progressInputFromNote, progressModel, renderProgress } from './progress.js';
import { clearResume, loadResume } from './resume.js';
import { keyCheckState, stepReady, stepHint } from './ai.js';
import { stepCard, stepper, wizardMemory } from './steps.js';
import { block, button, card, codeBlock, disclosure, field, line, message, para } from './ui.js';
import { watchPaths } from './paths.js';
import { VAULT_NOTE, tabVault } from './vault.js';
import { renderSigninStep } from './signin-step.js';
import { askToNotify, notify, signinPayload } from './signin.js';
import { RELAY_NOTE, relayAddress, relayTopic } from './relay.js';
import { copyText } from './copy.js';

const MAIN_ADDRESS_SETTLE_MS = 600;


const info = JSON.parse(document.getElementById('build-info').textContent);
const root = document.documentElement;
// Menu paths ("Settings ▸ Secrets") never break inside, on every screen (paths.js).
watchPaths(document.body);
root.dataset.build = info.release === null ? 'dev' : 'release';
root.dataset.lockdownMissed = lockdownMissed.join(' ');
// The landing page's aurora (site/aurora.js, the same options: setup/test/look.test.mjs holds them
// equal). On the light look (<html class="light">) coaurora turns it light itself, before its dither
// (`light`, with `saturate`): a CSS filter on the canvas ran after the dither and brought bands back.
// look.css scales the canvas up by 1.12 (its faded rim stays outside the viewport): the pixel cap
// (coaurora's default 4.2e6) grows by the same area, so a big screen keeps a dither pixel per pixel.
const daylight = document.documentElement.classList.contains('light');
aurora(document.body, {
  hue: [105, 185],
  thickness: 0.75,
  brightness: 0.95,
  speed: 0.6,
  tilt: -16,
  floor: '#050605',
  light: daylight,
  saturate: daylight ? 1.6 : 1,
  reducedMotion: 'auto',
  resolutionCap: 4.2e6 * 1.12 * 1.12,
});
// The promise about the keys sits above the build stamp on every screen.
const footer = document.querySelector('footer.stamp');
footer.prepend(renderClaim(info.commit));
const page = document.querySelector('main.page');

function show(...cards) {
  page.replaceChildren(...cards.filter((c) => c !== null && c !== undefined));
  window.scrollTo(0, 0);
}

// A new step: its title takes the focus, so a screen reader starts reading there.
function showStep(...cards) {
  show(...cards);
  const title = page.querySelector('.card h1, .card h2');
  if (title) {
    title.tabIndex = -1;
    title.focus({ preventScroll: true });
  }
}

const memory = wizardMemory();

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
  const vault = tabVault();
  let failed = false;
  let current = null; // the path on screen: { dispose }
  let progress = null; // { dispose, mode }
  let done = null;
  let finished = false;
  let wizardPath = null; // 'cloud' | 'linux' while a path's steps are on screen

  gate.onOutput((note) => {
    if (note.kind !== 'gateFailed' || failed) return;
    failed = true;
    if (progress) progress.dispose();
    if (done) done.dispose();
    gateError('module');
  });

  // Linux and Other: no server of ours is billed, but leaving loses the result.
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
  // The optional keys (Connect your services, after Create) go in as secrets and leave only for the server, when it
  // asks (progress.js: a first round at the install's start, a late one at its end); never in the cloud-init.
  // Where backups go travels the same way (backups.js), with one SETUP_KEYS for all of them.
  // A place the page makes for the person (a Storage Box, a Spaces key: backup-auto.js) starts at Create.
  let automation = null;
  function sendAnswers(ai, cloud, backups, made = null) {
    for (const ev of answerEvents({ ...ai.form(), cloud, prerelease: info.prerelease && cloud, downloadToken })) gate.send(ev);
    const secrets = backups && backups.model().ready ? backupEvents(backups.state()) : [];
    for (const ev of secrets) gate.send(ev);
    if (automation) automation.dispose();
    automation = null;
    const auto = backups && backups.model().auto;
    if (auto && made) {
      automation = backupAutomation({ api, provider: made.provider, region: made.region, serverName: made.name, onChange: drawAuto });
      automation.atCreate();
    }
    // Always: the services step after Create may add keys, and the server asks for them either way.
    gate.send({ kind: 'setAnswer', key: 'setupKeys', value: 'yes' });
  }

  // What the page is making for backups, under the progress (backup-auto.js AUTO_TEXT).
  const autoLine = para('', 'note');
  autoLine.setAttribute('data-testid', 'backup-auto');
  autoLine.hidden = true;
  function drawAuto() {
    const t = automation ? automation.text() : null;
    autoLine.textContent = t ?? '';
    autoLine.hidden = t === null;
  }
  gate.onOutput((note) => {
    if (note.kind !== 'status' || !automation) return;
    const input = progressInputFromNote(note);
    if (input && input.body) automation.onStatus(input.body);
  });

  function answersReady(ai, cloud, backups, signin) {
    return ai.model().ready && backups !== null && backups.model().ready
      && (!(info.prerelease && cloud) || downloadToken !== '')
      && (ai.form().choice !== 'claude-subscription' || (signin !== null && signin.ready()));
  }

  // `onChange` runs on every keystroke: the token is one of the answers Create waits for, so
  // typing it last must unlock Create too.
  function tokenField(onChange) {
    const hooks = info.prerelease ? prereleaseHooks() : null;
    if (hooks === null) return null;
    return hooks.renderToken({ field, emit: (ev) => { downloadToken = ev.value; gate.send(ev); onChange(); } });
  }

  // A key checked with its own provider, from this browser (the gate's checkKey: each key only to its provider).
  // -> 'ok' | 'bad' | 'unknown'. One check per key at a time; a newer value waits for the older answer.
  const keyWaits = new Map();
  api.on('keyChecked', (note) => {
    const w = keyWaits.get(note.key);
    if (!w) return;
    keyWaits.delete(note.key);
    w.resolve(keyCheckState(note.key, note.status));
    if (w.next) w.next();
  });
  function checkKey(key, value) {
    return new Promise((resolve) => {
      const go = () => {
        const timer = setTimeout(() => { if (keyWaits.get(key)?.resolve === done) { keyWaits.delete(key); resolve('unknown'); } }, 20000);
        const done = (state) => { clearTimeout(timer); resolve(state); };
        keyWaits.set(key, { resolve: done, next: null });
        api.setSecret(key, value);
        api.checkKey(key);
      };
      const busy = keyWaits.get(key);
      if (busy) { busy.next = go; } else go();
    });
  }

  // The AI step, with the keys this tab kept (vault.js) and kept again as they are typed.
  function aiStep(opts, remembered, onChange) {
    let ai = null;
    ai = renderAiStep({ ...opts, checkKey, initial: { ...(remembered ?? {}), anthropicKey: vault.get('anthropicKey'), openaiKey: vault.get('openaiKey') },
      onChange: (m) => {
        if (ai !== null) { const f = ai.form(); vault.set('anthropicKey', f.anthropicKey); vault.set('openaiKey', f.openaiKey); }
        onChange(m);
      } });
    return ai;
  }

  // The Claude sign-in box, when the AI is a Claude subscription (shown last before Create or the command).
  // Its changes are passed on only once it is made: a kept sign-in draws at once, before the caller holds the box.
  function signinBox(onChange) {
    let made = false;
    const box = renderSigninStep({ store: { signin: () => vault.signin(), setSignin: (v) => vault.setSignin(v) }, onChange: () => { if (made) onChange(); } });
    made = true;
    return box;
  }

  // What the server gets at its first answer: the pasted code and this page's verifier (signin.js), or nothing.
  function earlySignin(ai, signin) {
    return () => {
      if (ai.form().choice !== 'claude-subscription' || signin === null) return;
      const ready = signin.payloadSignin();
      if (ready === null) return;
      api.sendSigninCode(signinPayload(ready.code, ready));
    };
  }

  function choose(path, remembered) {
    if (current) current.dispose();
    freshGate();
    wizardPath = path === 'mac' ? null : path;
    if (path === 'cloud') current = showCloud(remembered ?? null);
    else if (path === 'linux') current = showLinux(remembered ?? null);
    else current = showMac();
  }

  function showHero() {
    if (current) current.dispose();
    current = null;
    wizardPath = null;
    memory.clear();
    vault.clear();
    showStep(renderHero((path) => choose(path)));
  }

  function backLink() {
    return button('Choose another way', showHero, { kind: 'link', testid: 'path-back' });
  }

  // Steps 1 and 2 of both paths: which AI, then about you. `extra` is the path's own field under step 2 (a test
  // build's token); `onReady` goes to step 3.
  function answerSteps(path, ai, extra, onReady, nextTestid) {
    let shown = null; // { at, next, hint }
    const remember = (at) => {
      const f = ai.form();
      memory.save({ path, step: at, choice: f.choice, name: f.name, tz: f.tz });
    };
    const youReady = () => stepReady(ai.model(), 'you') && (extra.ready ? extra.ready() : true);
    const youHint = (ok) => (ok ? null : extra.hint ?? 'Check the lines above to go on.');
    function refresh() {
      if (shown === null) return;
      const m = ai.model();
      const ok = shown.at === 1 ? stepReady(m, 'think') : youReady();
      shown.next.disabled = !ok;
      const why = shown.at === 1 ? stepHint(m, 'think')
        : stepHint(m, 'you') ?? (ok ? null : (extra.why ? extra.why() : null)) ?? youHint(ok);
      shown.hint.textContent = why ?? '';
      shown.hint.hidden = ok || why === null;
      remember(shown.at);
    }
    function step(at) {
      if (at === 1) {
        const v = stepCard({
          path, at: 1,
          title: 'How will Suslik think?',
          lede: 'Suslik answers you with an AI model. Use a Claude plan you already pay for, or pay as you go with an API key.',
          time: 'about 2 minutes',
          body: [ai.parts.think, para(VAULT_NOTE, 'note vault-note')],
          next: { label: 'Continue', onClick: () => { if (stepReady(ai.model(), 'think')) step(2); }, testid: 'step-next' },
          back: { label: 'Back', onClick: showHero },
        });
        shown = { at, next: v.next, hint: v.hint };
        refresh();
        showStep(v.element);
        return;
      }
      const v = stepCard({
        path, at: 2,
        title: 'A little about you',
        lede: 'So Suslik greets you by name and knows when your morning is.',
        time: 'about 1 minute',
        body: [ai.parts.you, extra.element],
        next: { label: 'Continue', onClick: () => { if (youReady()) { shown = null; onReady(); } }, testid: nextTestid },
        back: { label: 'Back', onClick: () => step(1) },
      });
      shown = { at, next: v.next, hint: v.hint };
      refresh();
      showStep(v.element);
    }
    // Where a reload comes back to: the remembered step, but never past a step whose answers are not there.
    function start(at) {
      if (at >= 2 && !stepReady(ai.model(), 'think')) at = 1;
      if (at >= 3 && !youReady()) at = 2;
      if (at >= 3) onReady(at);
      else step(at);
    }
    return { refresh, step, start, remember };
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

  // The services step beside the install.
  function servicesCard(services) {
    const box = card('Connect your services', [para('While your server installs: each one turns on one more thing Suslik can do.', 'step-lede'), services.element]);
    box.setAttribute('data-testid', 'services-card');
    return box;
  }

  // The install, with Connect your services under it. `services`: { element, ready(), values() } or null.
  function startProgress(mode, provider, server, before, onChangeAnswers, onTryAgain, hooks = {}) {
    if (progress || failed) return;
    const now = Date.now();
    let model = progressModel(null, { type: 'start', mode, provider }, now);
    if (server) model = progressModel(model, { type: 'server', id: server.id, name: server.name, host: server.host }, now);
    // While setup is stopped (a failure, a deleted server) the card says so instead of promising minutes.
    const TITLE = 'Setting up your server';
    // A pre-release pins no images: its server builds them all (about 30 minutes on 4 GB).
    const TIME = info.prerelease ? 'about 30 minutes for a test build, keep this tab open' : 'about 10 minutes, keep this tab open';
    let box = null;
    let stoppedNow = false;
    let signinNotified = false;
    const services = hooks.services ?? null;
    const sayStopped = () => {
      if (box === null) return;
      box.querySelector('h2').textContent = stoppedNow ? 'Setup stopped' : TITLE;
      const count = box.querySelector('.step-count');
      if (count) count.textContent = count.textContent.split(' · ')[0] + ' · ' + (stoppedNow ? 'stopped' : TIME);
    };
    // The feature keys set so far, into the gate as secrets (each only ever to the server).
    const keySecrets = () => {
      if (!services) return;
      for (const ev of servicesEvents(services.values())) gate.send(ev);
    };
    const view = renderProgress(model, {
      api: { ...api, serverShown: (ip) => { shownWhenDrawn(ip); const name = serverNameFor(ip); if (services && name) services.setServer({ host: name }); }, deleteServer: () => { if (automation) automation.deleteMade(); api.deleteServer(); } },
      ui: { card, button },
      links: { safeLink, anchor },
      clearResume,
      sendLinuxAnswers: () => api.sendLinuxAnswers(),
      sendKeys: () => {
        if (services && services.ready()) keySecrets();
        return automation ? automation.sendKeys(() => gate.send({ kind: 'sendKeys' })) : gate.send({ kind: 'sendKeys' });
      },
      sendKeysLate: () => { keySecrets(); gate.send({ kind: 'sendKeysLate' }); },
      servicesReady: () => (services ? services.ready() : true),
      earlySignin: hooks.earlySignin,
      onAction: (action) => {
        // The server asks for a sign-in after all (the early code could not be used): say it where the person may be.
        if (action && action.kind === 'sign-in' && !signinNotified) {
          signinNotified = true;
          notify('Suslik needs you for a minute', 'Sign in with Claude to let setup finish.');
        }
        if (action && action.kind === 'keys' && action.late && services && !services.ready()) {
          notify('Suslik is installed', 'Connect or skip your services to finish setup.');
        }
      },
      subscribe: (cb) => gate.onOutput(cb),
      onDone: (result) => showDone(result, mode === 'cloud' ? provider : null, services ? services.googleParts() : [],
        services ? services.notSent(result && result.late_keys === 'missed') : []),
      onChangeAnswers,
      // a cloud server that never came up: delete it and create a new one (cloud.js again)
      onTryAgain,
      // after "Delete server": the same path from its first step, with a fresh gate
      onStartAgain: () => {
        const path = wizardPath ?? 'cloud';
        if (progress) progress.dispose();
        progress = null;
        choose(path);
      },
      onStopped: (stopped) => { stoppedNow = stopped; sayStopped(); },
      mode,
      provider,
    });
    progress = { dispose: view.dispose, mode, answersChanged: view.answersChanged };
    for (const c of before) c.querySelector('.step-head')?.remove();
    drawAuto();
    box = card(TITLE, [view.element, autoLine]);
    const stepAt = wizardPath === 'linux' ? 5 : 4;
    if (wizardPath !== null) {
      box.prepend(stepper(wizardPath, stepAt, TIME));
      box.classList.add('step');
    }
    sayStopped();
    showStep(...before, box, services ? servicesCard(services) : null);
  }

  function showDone(result, provider, googleParts = [], servicesLeft = []) {
    finished = true;
    if (current) current.dispose();
    current = null;
    progress.dispose();
    notify('Your Suslik is ready', 'Scan the code on the setup page with your phone.');
    done = renderDone(doneModel(result, Date.now(), provider, googleParts, servicesLeft), { card, button, anchor, disclosure, copy: copyText });
    if (wizardPath !== null) {
      done.element.prepend(stepper(wizardPath, wizardPath === 'linux' ? 6 : 5));
      done.element.classList.add('step');
    }
    memory.clear();
    // The keys are not needed any more; the cloud token stays for this tab, so a reload can find the server again.
    const keptToken = vault.get('cloudToken');
    const keptProvider = vault.get('cloudProvider');
    vault.clear();
    if (keptToken) { vault.set('cloudProvider', keptProvider); vault.set('cloudToken', keptToken); }
    showStep(done.element);
  }

  // The pasted address goes to the gate once typing stops, so a half-typed address is never polled.
  function addressField(s, label) {
    let timer = null;
    return field({
      label,
      testid: 'linux-server',
      onInput: (text) => {
        if (timer !== null) clearTimeout(timer);
        timer = setTimeout(() => { timer = null; s.address = text; vault.set('linuxAddress', text.trim()); s.api.setLinuxServer(text); }, MAIN_ADDRESS_SETTLE_MS);
      },
    });
  }

  function addressTrouble(s, slot) {
    s.api.on('invalid', (note) => {
      if (note.what === 'address') slot.replaceChildren(message('That is not a public address like https://k7m2qx-203-0-113-7.sslip.io.', 'error'));
    });
    s.api.on('serverKnown', () => slot.replaceChildren());
  }

  // Connect your services (services-step.js), beside the install: every service its own Connect or Skip, no skip-all.
  // Keys are kept for the tab as they are typed, checked through the gate where their service allows it, and go to the
  // server only in its late keys round, once every row is decided (progress.js sendKeysLate).
  function servicesStep() {
    let step = null;
    step = renderServicesStep({
      checkKey,
      anchor,
      onChange: () => { if (step) for (const [k, v] of Object.entries(step.values())) vault.setKey(k, v); },
    });
    return {
      element: step.element,
      ready: () => step.model().ready,
      values: () => step.values(),
      googleParts: () => step.model().connectInApp.filter((id) => GOOGLE_SIGNIN_PARTS.includes(id)),
      // what did not reach the server: everything not skipped when its late round timed out (missed), else the rows
      // never decided (an older server that asks no late round)
      notSent: (missed) => step.model().services.filter((x) => (missed ? x.state !== 'skipped' : x.state === 'todo')).map((x) => x.id),
      setServer: (info) => step.setServer(info),
      dispose: () => step.dispose(),
    };
  }

  // The new server's name, for the services step (Google's redirect address): the address a Linux machine reported or
  // was pasted, or <prefix>-<dashed ip>.sslip.io for a server this page made. null when the page cannot know it.
  function serverNameFor(ip) {
    if (wizardPath === 'linux') return vault.get('linuxAddress') || null;
    const prefix = loadResume()?.namePrefix ?? '';
    if (prefix === '' || typeof ip !== 'string' || ip === '') return null;
    return prefix + '-' + ip.split('.').join('-') + '.sslip.io';
  }

  function showCloud(remembered) {
    const s = scope();
    const onAnswers = [];
    let steps = null;
    // Where backups go is asked on the server step, once the provider is known (its own storage first).
    let backups = null;
    let backupsFor;
    const backupStep = (provider, region) => {
      if (backups === null || backupsFor !== provider) {
        backups = renderBackupsStep({ provider, region, onChange: recheck });
        backupsFor = provider;
        recheck();
      }
      return backups.element;
    };
    let signin = null;
    let ai = null;
    // Claude's sign-in, last before Create: one holder the server card keeps, filled only for a subscription, so a
    // choice changed after the card was drawn shows (or hides) it there.
    const signinHolder = block('signin-slot', []);
    const fillSignin = () => {
      if (ai.form().choice !== 'claude-subscription') { signinHolder.replaceChildren(); return; }
      if (signin === null) signin = signinBox(recheck);
      if (signinHolder.firstChild !== signin.element) signinHolder.replaceChildren(signin.element);
    };
    const recheck = () => {
      if (steps) steps.refresh();
      if (ai === null) return;
      fillSignin();
      // A retry can replace the controls after a code expires. Recheck the
      // current buttons even when the previous form was also ready.
      for (const cb of onAnswers) cb();
    };
    ai = aiStep({ cloud: true }, remembered, () => { recheck(); resend.disabled = !ai.model().ready; });
    const signinSlot = () => { fillSignin(); return signinHolder; };
    const token = tokenField(recheck);
    // The server refused a key (or other answers): the AI step comes back above the progress, and the
    // new answers go to the same server, through the same gate (no new server, nothing deleted).
    const resend = button('Send the answers', sendAgain, { testid: 'answers-resend' });
    let again = null;
    function changeAnswers() {
      if (again !== null) return;
      resend.disabled = !ai.model().ready;
      again = card('Your AI and you', [para('Your server stays as it is: what you send here goes to it, and it tries again.', 'note'), ai.parts.think, ai.parts.you, resend]);
      again.setAttribute('data-testid', 'answers-again');
      page.prepend(again);
      window.scrollTo(0, 0);
    }
    function sendAgain() {
      if (!ai.model().ready || again === null) return;
      again.remove();
      again = null;
      for (const ev of answerEvents({ ...ai.form(), cloud: false })) gate.send(ev);
      if (progress && progress.answersChanged) progress.answersChanged();
    }
    // Under step 3: back a step, not to the start, so the answers stay.
    const back = button('Back to About you', () => steps.step(2), { kind: 'link', testid: 'path-back' });
    const trouble = block('address-trouble', []);
    addressTrouble(s, trouble);
    let cardEl = null;
    let serverMaybe = false;
    let cloudControl = null;
    const services = servicesStep();
    const progressHooks = () => ({ services, earlySignin: earlySignin(ai, signin) });
    // Step 3, made once: it holds the server (and its listeners) from the first look on.
    function serverStep() {
      if (cardEl === null) {
        // The card sends the answers right before a create or a cloud-init, outside its check of
        // the gate's refusals, which judges the create (or cloud-init) alone.
        const cloudApi = { ...s.api, sendAnswers: (made) => { askToNotify(); sendAnswers(ai, true, backups, made); } };
        cardEl = renderCloud({
          api: cloudApi,
          title: 'Where will your server live?',
          resetGate: freshGate,
          vault,
          timeZone: () => ai.form().tz,
          // While a server may exist there is no way back that forgets it.
          onServerMaybe: (maybe) => { serverMaybe = maybe; back.hidden = maybe; },
          onDispose: s.own,
          buildInfo: info,
          answersReady: () => answersReady(ai, true, backups, signin),
          answersWhy: () => (!ai.model().ready ? 'Go back to About you and check your name, time zone and AI settings.'
            : backups !== null && !backups.model().ready ? 'Choose where backups go above, or No backups, and fill in its fields; then this unlocks.'
            : ai.form().choice === 'claude-subscription' && !(signin && signin.ready()) ? 'Sign in with Claude above; then this unlocks.' : null),
          onAnswersChange: (cb) => onAnswers.push(cb),
          backupChoice: () => backups?.state().choice,
          backupStep,
          aiStep: signinSlot,
          onRegion: (region) => { if (backups !== null) backups.setServerRegion(region); },
          linuxStep: () => block('other-address', [addressField(s, 'Paste the new server\'s address (its IP address)'), trouble]),
          onLinux: () => choose('linux'),
          onCreated: (srv) => startProgress('cloud', srv.provider, srv, [], changeAnswers,
            () => (cloudControl ? cloudControl.again() : false), progressHooks()),
          onControl: (c) => { cloudControl = c; },
          // Try again: the old server is deleted; the card creates the new one, whose progress starts afresh
          onRecreate: () => {
            if (progress) progress.dispose();
            progress = null;
            back.hidden = serverMaybe;
            showStep(cardEl, back);
          },
          isDone: () => finished,
        });
        cardEl.prepend(stepper('cloud', 3, 'about 5 minutes'));
        cardEl.classList.add('step');
        cardEl.setAttribute('data-testid', 'step-cloud-3');
      }
      back.hidden = serverMaybe;
      steps.remember(3);
      showStep(cardEl, back);
    }
    steps = answerSteps('cloud', ai, { element: token, ready: () => !(info.prerelease) || downloadToken !== '', hint: info.prerelease ? prereleaseHooks()?.tokenHint : undefined }, serverStep, 'step-next');
    // Another provider: the server the user made shows its address here, then the progress.
    s.api.on('serverKnown', (note) => {
      if (note.id === '' && !progress) startProgress('linux', null, note, [cardEl], undefined, undefined, progressHooks());
    });
    // A billed server from before a reload: straight to step 3, which resumes it (with the token this tab kept).
    const saved = loadResume();
    if (saved !== null && (saved.provider === 'hetzner' || saved.provider === 'digitalocean')) serverStep();
    else steps.start(remembered?.step ?? 1);
    return s;
  }

  function showLinux(remembered) {
    const s = scope();
    s.api.chooseLinux();
    const resend = button('Send the answers', sendAgain, { testid: 'answers-resend' });
    let signin = null;
    let signinNext = null;
    let backups = null;
    const ready = () => answersReady(ai, false, backups, signin);
    let steps = null;
    const recheck = () => { if (steps) steps.refresh(); resend.disabled = !ready(); if (signinNext) signinNext.disabled = !ready(); };
    const ai = aiStep({ heading: false }, remembered, recheck);
    backups = renderBackupsStep({ provider: null, heading: false, initial: vault.backups(), onChange: () => { if (backups) vault.setBackups(backups.state()); recheck(); } });
    const services = servicesStep();
    let code = vault.get('setupCode');
    let again = null;
    const back = backLink();
    steps = answerSteps('linux', ai, { element: null }, (at) => (at === 4 ? commandStep() : backupsStep()), 'linux-continue');
    steps.start(remembered?.step ?? 1);

    // Step 3: where backups go, on a card of its own; "Later, in the app" is picked, so Continue is enough.
    function backupsStep() {
      const v = stepCard({
        path: 'linux', at: 3,
        title: 'Backups',
        lede: BACKUP_INTRO,
        time: 'about 1 minute',
        body: backups.element,
        next: { label: 'Continue', onClick: () => { if (backups.model().ready) commandStep(); else backups.showErrors(); }, testid: 'linux-backups-continue' },
        back: { label: 'Back', onClick: () => steps.step(2) },
      });
      steps.remember(3);
      showStep(v.element);
    }

    // Step 4: the Claude sign-in first, for a subscription; then the command.
    function commandStep() {
      steps.remember(4);
      if (ai.form().choice === 'claude-subscription' && !(signin && signin.ready())) {
        if (signin === null) signin = signinBox(recheck);
        const v = stepCard({
          path: 'linux', at: 4,
          title: 'Sign in with Claude',
          lede: 'Before the command: so setup on your machine runs to the end without you.',
          time: 'about 1 minute',
          body: signin.element,
          next: { label: 'Show the command', onClick: () => { if (signin.ready()) reveal(); }, testid: 'linux-signin-next' },
          back: { label: 'Back', onClick: backupsStep },
        });
        signinNext = v.next;
        signinNext.disabled = !ready();
        showStep(v.element);
        return;
      }
      reveal();
    }

    let polling = null;
    function reveal() {
      if (!ready()) return;
      askToNotify();
      sendAnswers(ai, false, backups);
      if (!code) { code = newSetupCode(); vault.set('setupCode', code); }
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
      const relay = typeof s.api.pollRelay === 'function';
      const linuxCard = renderLinux(model, {
        card, message, line, anchor, codeBlock, field, disclosure, block, para,
        addressField: () => block('linux-address', [addressField(s, model.serverLabel), trouble]),
        relay: relay ? RELAY_NOTE : null,
        command: (ip) => linuxCardModel(info, code, { publicIp: ip }).command,
      });
      linuxCard.prepend(stepper('linux', 4, 'about 2 minutes'));
      linuxCard.classList.add('step');
      s.api.on('serverKnown', (note) => {
        if (polling) polling();
        polling = null;
        if (!progress) startProgress('linux', null, note, [linuxCard], changeAnswers, undefined, { services, earlySignin: earlySignin(ai, signin) });
      });
      if (relay) polling = listenForMachine(s, code);
      showStep(linuxCard, back);
      // A reload after the command ran: the address this tab kept.
      const kept = vault.get('linuxAddress');
      if (kept) s.api.setLinuxServer(kept);
    }

    // The machine reports its address through the relay (relay.js); a checked one goes in as if pasted.
    function listenForMachine(sc, setupCode) {
      let stopped = false;
      let timer = null;
      let topic = null;
      const off = sc.api.on('relay', async (note) => {
        if (stopped || note.status !== 200) return;
        const address = await relayAddress(note.body, setupCode);
        if (address && !stopped) { vault.set('linuxAddress', address); sc.api.setLinuxServer(address); }
      });
      const poll = async () => {
        if (stopped) return;
        topic ??= await relayTopic(setupCode);
        sc.api.pollRelay(topic);
        timer = setTimeout(poll, 4000);
      };
      poll();
      return () => { stopped = true; if (timer !== null) clearTimeout(timer); off(); };
    }

    // The server refused the answers: the AI step comes back above the progress.
    function changeAnswers() {
      if (again !== null) return;
      again = card('Your AI and you', [ai.parts.think, ai.parts.you, resend]);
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
      sendAnswers(ai, false, backups);
      s.api.setLinuxServer(s.address ?? vault.get('linuxAddress'));
    }
    return s;
  }

  function showMac() {
    show(renderMac(macModel(), { card, message }), backLink());
    return { dispose: () => {} };
  }

  // A reload after Create finds the billed server again: straight to the Cloud card's resume. A reload
  // before it comes back to the step it was on (steps.js wizardMemory, and the keys in vault.js).
  const saved = loadResume();
  const remembered = memory.load();
  if (saved !== null && (saved.provider === 'hetzner' || saved.provider === 'digitalocean')) {
    choose('cloud', remembered?.path === 'cloud' ? remembered : null);
  }
  else if (remembered !== null) choose(remembered.path, remembered);
  else showHero();
}

start();
