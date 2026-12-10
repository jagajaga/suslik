// SPDX-License-Identifier: AGPL-3.0-only
// Page entry: starts the gate and walks the user through hero -> the path's steps (steps.js: your AI,
// about you, the server or the command) -> progress -> done or failure. Every module it wires is given what it needs (DI); this file
// owns which card is on screen, the gate's lifetime and the unload warnings.
import { aurora } from '../vendor/coaurora/src/index.js';
import { createGate, lockdownMissed } from './gate-host.js';
import { createApi } from './api.js';
import { renderClaim } from './claim.js';
import { renderAiStep } from './ai-step.js';
import { renderKeysStep } from './keys-step.js';
import { keyEvents } from './keys.js';
import { renderBackupsStep } from './backups-step.js';
import { backupEvents } from './backups.js';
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
import { stepReady, stepHint } from './ai.js';
import { stepCard, stepper, wizardMemory } from './steps.js';
import { block, button, card, codeBlock, field, line, message, para } from './ui.js';
import { watchPaths } from './paths.js';

const MAIN_ADDRESS_SETTLE_MS = 600;


const info = JSON.parse(document.getElementById('build-info').textContent);
const root = document.documentElement;
// Menu paths ("Settings ▸ Secrets") never break inside, on every screen (paths.js).
watchPaths(document.body);
root.dataset.build = info.release === null ? 'dev' : 'release';
root.dataset.lockdownMissed = lockdownMissed.join(' ');
// The landing page's aurora (site/aurora.js, the same options: setup/test/look.test.mjs holds them
// equal), drawn dark and turned light by look.css (html.liquid.light body > canvas). look.css scales the
// canvas up by 1.12 (its faded rim stays outside the viewport): the pixel cap (coaurora's default 4.2e6)
// grows by the same area, so a big screen keeps a dither pixel per pixel.
aurora(document.body, {
  hue: [105, 185],
  thickness: 0.75,
  brightness: 0.95,
  speed: 0.6,
  tilt: -16,
  floor: '#050605',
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
  // Where backups go travels the same way (backups.js: four more keys), with one SETUP_KEYS for all of them.
  // A place the page makes for the person (a Storage Box, a Spaces key: backup-auto.js) starts at Create.
  let automation = null;
  function sendAnswers(ai, keys, cloud, backups, made = null) {
    for (const ev of answerEvents({ ...ai.form(), cloud, prerelease: info.prerelease && cloud, downloadToken })) gate.send(ev);
    const secrets = [...keyEvents(keys.values()).filter((ev) => ev.kind === 'setSecret'),
      ...(backups && backups.model().ready ? backupEvents(backups.state()) : [])];
    for (const ev of secrets) gate.send(ev);
    if (automation) automation.dispose();
    automation = null;
    const auto = backups && backups.model().auto;
    if (auto && made) {
      automation = backupAutomation({ api, provider: made.provider, region: made.region, serverName: made.name, onChange: drawAuto });
      automation.atCreate();
    }
    if (secrets.length || automation) gate.send({ kind: 'setAnswer', key: 'setupKeys', value: 'yes' });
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

  function answersReady(ai, keys, cloud, backups) {
    return ai.model().ready && keys.model().ready && backups !== null && backups.model().ready
      && (!(info.prerelease && cloud) || downloadToken !== '');
  }

  // `onChange` runs on every keystroke: the token is one of the answers Create waits for, so
  // typing it last must unlock Create too.
  function tokenField(onChange) {
    const hooks = info.prerelease ? prereleaseHooks() : null;
    if (hooks === null) return null;
    return hooks.renderToken({ field, emit: (ev) => { downloadToken = ev.value; gate.send(ev); onChange(); } });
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
    showStep(renderHero((path) => choose(path)));
  }

  function backLink() {
    return button('Choose another way', showHero, { kind: 'link', testid: 'path-back' });
  }

  // Steps 1 and 2 of both paths: which AI, then about you (and the optional keys). `answers` are the
  // path's own (ai, keys, the pre-release token field); `onReady` goes to step 3.
  function answerSteps(path, ai, keys, extra, onReady, nextTestid) {
    let shown = null; // { at, next, hint }
    const remember = (at) => {
      const f = ai.form();
      memory.save({ path, step: at, choice: f.choice, name: f.name, tz: f.tz });
    };
    const youReady = () => stepReady(ai.model(), 'you') && keys.model().ready && (extra.ready ? extra.ready() : true);
    // What still holds step 2 back once name and time zone are fine: a "More features" key marked above,
    // or the field the path adds below them (a test build's token), named where it is.
    const youHint = (ok) => {
      if (ok) return null;
      if (!keys.model().ready) return 'Fix the key marked above to go on.';
      return extra.hint ?? 'Check the lines above to go on.';
    };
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
          body: ai.parts.think,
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
        lede: 'So Suslik greets you by name and knows when your morning is. Everything below the time zone is optional: skip it, or change it later in the app.',
        time: 'about 1 minute',
        body: [ai.parts.you, extra.element, keys.element],
        next: { label: 'Continue', onClick: () => { if (youReady()) { shown = null; onReady(); } }, testid: nextTestid },
        back: { label: 'Back', onClick: () => step(1) },
      });
      shown = { at, next: v.next, hint: v.hint };
      refresh();
      showStep(v.element);
    }
    // Where a reload comes back to: the remembered step, but never past a step whose answers
    // (a key, typed again) are not there.
    function start(at) {
      if (at >= 2 && !stepReady(ai.model(), 'think')) at = 1;
      if (at >= 3 && !youReady()) at = 2;
      if (at >= 3) onReady();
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

  function startProgress(mode, provider, server, before, onChangeAnswers, onTryAgain) {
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
    const sayStopped = () => {
      if (box === null) return;
      box.querySelector('h2').textContent = stoppedNow ? 'Setup stopped' : TITLE;
      const count = box.querySelector('.step-count');
      if (count) count.textContent = count.textContent.split(' · ')[0] + ' · ' + (stoppedNow ? 'stopped' : TIME);
    };
    const view = renderProgress(model, {
      api: { ...api, serverShown: shownWhenDrawn, deleteServer: () => { if (automation) automation.deleteMade(); api.deleteServer(); } },
      ui: { card, button },
      links: { safeLink, anchor },
      clearResume,
      sendLinuxAnswers: () => api.sendLinuxAnswers(),
      sendKeys: () => (automation ? automation.sendKeys(() => gate.send({ kind: 'sendKeys' })) : gate.send({ kind: 'sendKeys' })),
      subscribe: (cb) => gate.onOutput(cb),
      onDone: (result) => showDone(result, mode === 'cloud' ? provider : null),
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
    if (wizardPath !== null) {
      box.prepend(stepper(wizardPath, 4, TIME));
      box.classList.add('step');
    }
    sayStopped();
    showStep(...before, box);
  }

  function showDone(result, provider) {
    finished = true;
    if (current) current.dispose();
    current = null;
    progress.dispose();
    done = renderDone(doneModel(result, Date.now(), provider), { card, button, anchor, clearResume });
    if (wizardPath !== null) {
      done.element.prepend(stepper(wizardPath, 5));
      done.element.classList.add('step');
    }
    memory.clear();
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

  function showCloud(remembered) {
    const s = scope();
    const onAnswers = [];
    let ready = false;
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
    const recheck = () => {
      if (steps) steps.refresh();
      const now = answersReady(ai, keys, true, backups);
      if (now === ready) return;
      ready = now;
      for (const cb of onAnswers) cb();
    };
    const ai = renderAiStep({ cloud: true, onChange: () => { recheck(); resend.disabled = !ai.model().ready; }, initial: remembered });
    const keys = renderKeysStep({ onChange: recheck });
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
    // Step 3, made once: it holds the server (and its listeners) from the first look on.
    function serverStep() {
      if (cardEl === null) {
        // The card sends the answers right before a create or a cloud-init, outside its check of
        // the gate's refusals, which judges the create (or cloud-init) alone.
        const cloudApi = { ...s.api, sendAnswers: (made) => sendAnswers(ai, keys, true, backups, made) };
        cardEl = renderCloud({
          api: cloudApi,
          title: 'Where will your server live?',
          resetGate: freshGate,
          // While a server may exist there is no way back that forgets it.
          onServerMaybe: (maybe) => { serverMaybe = maybe; back.hidden = maybe; },
          onDispose: s.own,
          buildInfo: info,
          answersReady: () => answersReady(ai, keys, true, backups),
          answersWhy: () => (backups !== null && !backups.model().ready ? 'Choose where backups go above, or No backups, and fill in its fields; then this unlocks.' : null),
          onAnswersChange: (cb) => onAnswers.push(cb),
          backupStep,
          onRegion: (region) => { if (backups !== null) backups.setServerRegion(region); },
          linuxStep: () => block('other-address', [addressField(s, 'Paste the new server\'s address (its IP address)'), trouble]),
          onLinux: () => choose('linux'),
          onCreated: (srv) => startProgress('cloud', srv.provider, srv, [], changeAnswers,
            () => (cloudControl ? cloudControl.again() : false)),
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
    steps = answerSteps('cloud', ai, keys, { element: token, ready: () => !(info.prerelease) || downloadToken !== '', hint: info.prerelease ? prereleaseHooks()?.tokenHint : undefined }, serverStep, 'step-next');
    // Another provider: the server the user made shows its address here, then the progress.
    s.api.on('serverKnown', (note) => {
      if (note.id === '' && !progress) startProgress('linux', null, note, [cardEl]);
    });
    // A billed server from before a reload: straight to step 3, which offers to resume or delete it.
    const saved = loadResume();
    if (saved !== null && (saved.provider === 'hetzner' || saved.provider === 'digitalocean')) serverStep();
    else steps.start(remembered?.step ?? 1);
    return s;
  }

  function showLinux(remembered) {
    const s = scope();
    s.api.chooseLinux();
    const resend = button('Send the answers', sendAgain, { testid: 'answers-resend' });
    const ready = () => answersReady(ai, keys, false, backups);
    let steps = null;
    const recheck = () => { if (steps) steps.refresh(); resend.disabled = !ready(); };
    const ai = renderAiStep({ heading: false, onChange: recheck, initial: remembered });
    const keys = renderKeysStep({ onChange: recheck });
    const backups = renderBackupsStep({ provider: null, onChange: recheck });
    let code = '';
    let again = null;
    const back = backLink();
    steps = answerSteps('linux', ai, keys, { element: backups.element, ready: () => backups.model().ready,
      why: () => (backups.model().ready ? null : 'Choose where backups go, or No backups, and fill in its fields.') }, reveal, 'linux-continue');
    steps.start(remembered?.step ?? 1);

    function reveal() {
      if (!ready()) return;
      sendAnswers(ai, keys, false, backups);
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
      const linuxCard = renderLinux(model, { card, message, line, anchor, codeBlock, field: () => addressField(s, model.serverLabel), emit: () => {} });
      linuxCard.prepend(stepper('linux', 3, 'about 2 minutes'));
      linuxCard.classList.add('step');
      linuxCard.append(trouble);
      s.api.on('serverKnown', (note) => {
        if (!progress) startProgress('linux', null, note, [linuxCard], changeAnswers);
      });
      steps.remember(3);
      showStep(linuxCard, back);
    }

    // The server refused the answers: the AI step comes back above the progress.
    function changeAnswers() {
      if (again !== null) return;
      again = card('Your AI and you', [ai.parts.think, ai.parts.you, keys.element, resend]);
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
      sendAnswers(ai, keys, false, backups);
      s.api.setLinuxServer(s.address ?? '');
    }
    return s;
  }

  function showMac() {
    show(renderMac(macModel(), { card, message }), backLink());
    return { dispose: () => {} };
  }

  // A reload after Create finds the billed server again: straight to the Cloud card's resume. A reload
  // before it comes back to the step it was on (steps.js wizardMemory: no key, no token).
  const saved = loadResume();
  const remembered = memory.load();
  if (saved !== null && (saved.provider === 'hetzner' || saved.provider === 'digitalocean')) choose('cloud');
  else if (remembered !== null) choose(remembered.path, remembered);
  else showHero();
}

start();
