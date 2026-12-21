// SPDX-License-Identifier: AGPL-3.0-only
// The Cloud card: pick Hetzner, DigitalOcean or another provider, check a token, pick a region and
// a size, create the server. Everything that touches the network goes through the injected gate api.
import { newNamePrefix, newSetupCode } from './base32.js';
import { RECOMMENDED_GB, defaultSize, doCatalog, hetznerCatalog, parseBody, regionForTimeZone, sizesIn } from './catalog.js';
import { clearResume, loadResume, saveResume } from './resume.js';
import { anchor } from './links.js';
import { menu } from './paths.js';
import { optionButton } from './steps.js';
import { block, button, card, codeBlock, field, message, para, selectField, setOptions } from './ui.js';

const NAME_ALPHABET = 'abcdefghijklmnopqrstuvwxyz0123456789';

// `suslik-` and 4 random [a-z0-9] (contract §7). Bytes >= 252 are skipped so every letter is equally likely.
export function newServerName(fill) {
  const rng = fill ?? ((a) => crypto.getRandomValues(a));
  let tail = '';
  while (tail.length < 4) {
    for (const b of rng(new Uint8Array(8))) {
      if (b < 252 && tail.length < 4) tail += NAME_ALPHABET.charAt(b % 36);
    }
  }
  return 'suslik-' + tail;
}

function providerMessage(body) {
  try {
    const j = parseBody(body);
    const m = j?.error?.message ?? j?.message;
    return typeof m === 'string' ? m : '';
  } catch (e) {
    return '';
  }
}

// What to tell the user for a providerError note.
export function errorCopy(op, status, body) {
  if (status === 401) return 'The provider did not accept this token.';
  if (status === 403 && op === 'create') return 'This token can only read. Create a Read & Write token.';
  if ((status === 412 || status === 422) && op === 'create') {
    return 'This size is not available in this region right now. Pick another region or size.';
  }
  if (status === 429) return 'The provider is rate limiting; wait a minute and try again.';
  const m = providerMessage(body);
  return m === '' ? 'The provider answered ' + status + '.' : 'The provider answered ' + status + ': ' + m;
}

// The bytes the gate accepts in a provider token (tokenByte, setup/gate/Gate/Wire.lean).
const TOKEN_RE = new RegExp('^[A-Za-z0-9_.:-]+$');
export function tokenProblem(token) {
  if (token === '') return 'Paste the token first.';
  if (!TOKEN_RE.test(token)) return 'A provider token has only letters, digits and _ . : - in it. Copy it again from the console.';
  return null;
}

// What to say when the gate refused to send something (an `invalid` or `ignored` note).
export function refusalCopy(what) {
  if (what === 'cloud token') return 'The page could not use this token. Copy it again from the console.';
  if (what === 'answers') return 'Some of the answers above are missing or cannot be used. Check them and try again.';
  if (what === 'region' || what === 'size') return 'Pick a region and a size again.';
  if (what === 'release') return 'This build has no release to install, so it cannot set up a server.';
  return 'The page could not send this (' + what + '). Reload the page and try again.';
}

// Why the token is made the way the steps say: as little as it can do, for as short as it can. Neither provider lets a
// page delete a token (Hetzner's API has no tokens at all; DigitalOcean's lists none, and its OAuth revoke cannot be
// called from a browser), so a Hetzner token is kept to one project, and a DigitalOcean one expires by itself.
export const TOKEN_ADVICE = {
  hetzner: 'A token works only in its own project, so the new project keeps your other servers out of its reach.',
  digitalocean: 'With Expiration 30 days, the token stops working by itself; you can delete it sooner.',
};

// Where the token is made, click by click in that console's own words, and the page that opens there.
export const CLOUD_TOKEN_HOW = {
  hetzner: { site: 'Hetzner Console', url: 'https://console.hetzner.cloud/projects', steps: [
    'Sign in, or sign up and add a payment card. A new account may wait a few minutes for approval.',
    'Click + New project, name it Suslik, and open it.',
    `In the menu on the left: ${menu('Security', 'API tokens', 'Generate API token')}.`,
    'Name it Suslik, choose Read & Write, and click Generate API token.',
    'Copy the token. Hetzner shows it only once.',
  ] },
  digitalocean: { site: 'DigitalOcean', url: 'https://cloud.digitalocean.com/account/api/tokens', steps: [
    'Sign in, or sign up and add a payment card.',
    `In the menu on the left: ${menu('API', 'Tokens', 'Generate New Token')}.`,
    'Name it Suslik, set Expiration to 30 days, choose Full Access, and click Generate Token.',
    'Copy the token. DigitalOcean shows it only once.',
  ] },
};

// True when the provider definitively refused a create, so no server exists (a lost response,
// a 5xx, status 0 or a 2xx the gate could not read may still have created one).
export function createRejected(status) {
  return status >= 400 && status < 500;
}

// What the gate must be told again after a reload so Resume and Delete reach the right provider.
export function resumeContext(known) {
  return { provider: known.provider, setupCode: known.setupCode, namePrefix: known.namePrefix ?? null };
}

// The card's phases and what moves between them. Unknown events leave the phase alone.
//   provider -> token -> checking -> catalog -> ready -> creating -> known;  provider -> other
//   creating -> lost (the create may have made a server: it is looked up by name) -> known
export function cloudNext(phase, event) {
  switch (event) {
    case 'pickProvider': return phase === 'provider' ? 'token' : phase;
    case 'pickOther': return phase === 'provider' ? 'other' : phase;
    case 'check': return phase === 'token' ? 'checking' : phase;
    case 'tokenOk': return phase === 'checking' ? 'catalog' : phase;
    case 'tokenRejected': return phase === 'checking' ? 'token' : phase;
    case 'catalogReady': return phase === 'catalog' ? 'ready' : phase;
    case 'create': return phase === 'ready' ? 'creating' : phase;
    case 'createFailed': return phase === 'creating' ? 'ready' : phase;
    case 'createLost': return phase === 'creating' || phase === 'checking' ? 'lost' : phase;
    case 'serverKnown': return 'known';
    case 'deleted': return 'provider';
    case 'back': return phase === 'token' || phase === 'other' ? 'provider' : phase;
    default: return phase;
  }
}

const LOOKUP_EVERY_MS = 5000;
const TOKEN_SETTLE_MS = 500;
const HOUR_MS = 3600 * 1000;
const DAY_MS = 24 * HOUR_MS;

// How old a saved record is, said only when it is older than two days (it may be forgotten).
export function recordAge(createdAt, now) {
  const age = now - Date.parse(createdAt ?? '');
  if (Number.isNaN(age) || age < 48 * HOUR_MS) return null;
  const days = Math.floor(age / DAY_MS);
  return 'It was created ' + days + ' days ago.';
}

function providerName(provider) {
  return provider === 'hetzner' ? 'Hetzner' : 'DigitalOcean';
}

export function renderCloud(deps) {
  const api = deps.api;
  const saved = deps.loadResume ?? loadResume;
  const store = deps.saveResume ?? saveResume;
  const forget = deps.clearResume ?? clearResume;
  const makeName = deps.newName ?? newServerName;
  const makeCode = deps.newCode ?? newSetupCode;
  const makePrefix = deps.newPrefix ?? newNamePrefix;
  // A fresh gate (main.js: reset plus the release). Every send below starts from one, so the
  // gate's provider is the one on screen and nothing typed earlier rides along.
  const resetGate = deps.resetGate ?? (() => {});
  const later = deps.later ?? ((f, ms) => { const id = setTimeout(f, ms); return () => clearTimeout(id); });
  const holds = deps.onServerMaybe ?? (() => {});
  const released = deps.buildInfo?.release !== null && deps.buildInfo?.release !== undefined;

  const found = saved();
  // A saved record of a billed server: offer Resume and Delete, never a fresh Create.
  let known = found !== null && (found.provider === 'hetzner' || found.provider === 'digitalocean') ? found : null;
  let provider = known === null ? null : known.provider;
  let phase = known === null ? 'provider' : 'token';
  let token = '';
  let checkedToken = '';
  let error = '';
  let notice = '';
  let lostWhy = '';
  let catalog = null;
  let parts = [null, null];
  let region = '';
  let size = '';
  let chosenSize = '';
  let cloudInit = '';
  let server = known;
  let reviewDelete = false;
  let deleteTarget = null;
  // A replacement may start only after the provider confirms the deletion.
  let replacing = false;
  let confirmingStartOver = false;
  let stopLookup = null;
  const answersReady = () => (deps.answersReady ? deps.answersReady() === true : false);

  const body = document.createElement('div');
  body.className = 'cloud-body';
  const title = deps.title ?? 'Create a server for me';
  const root = card(title, body);
  const heading = root.children[0]; // Keep the heading before main.js prepends the step bar.

  function go(event) {
    if (event !== 'deleted') notice = '';
    phase = cloudNext(phase, event);
    draw();
  }

  function fail(text) {
    error = text;
    draw();
  }

  // The gate answers a send it refuses with an `invalid` or `ignored` note, at once: `attempt`
  // runs the sends and returns the first refusal, or null.
  let refusal = null;
  let listening = false;
  function attempt(send) {
    refusal = null;
    listening = true;
    try { send(); } finally { listening = false; }
    return refusal;
  }
  api.on('invalid', (note) => { if (listening && refusal === null) refusal = note.what; });
  api.on('ignored', (note) => { if (listening && refusal === null) refusal = note.why; });

  function freshCloud() {
    resetGate();
    api.chooseCloud(provider);
    if (server !== null && server.setupCode) api.setSecret('setupCode', server.setupCode);
    // The server's name is <prefix>-<dashed-ip>.sslip.io: the gate polls the name the
    // cloud-init gave the server.
    if (server !== null && server.namePrefix) api.setAnswer('namePrefix', server.namePrefix);
  }

  function sendToken(next, forDeletion = false) {
    reviewDelete = false;
    const t = token.trim();
    const bad = tokenProblem(t);
    if (bad !== null) {
      fail(bad);
      return;
    }
    error = '';
    freshCloud();
    const refused = attempt(() => {
      api.setSecret('cloudToken', t);
      next();
    });
    if (refused !== null) {
      fail(refusalCopy(refused));
      return;
    }
    reviewDelete = forDeletion;
    checkedToken = t;
    phase = cloudNext(phase, 'check');
    draw();
  }

  function providerChoice() {
    const pick = (p) => () => {
      provider = p;
      resetGate();
      api.chooseCloud(p);
      go('pickProvider');
    };
    return [
      para('Pick a company to rent the server from. You pay them directly; this page talks to them from your browser, and nothing goes through us.', 'step-lede'),
      block('option-list', [
        optionButton({ label: 'Hetzner', tag: 'Recommended', hint: 'Servers in Europe, the US and Singapore.', testid: 'provider-hetzner' }, pick('hetzner')),
        optionButton({ label: 'DigitalOcean', hint: 'Servers in many countries. Pay by card or PayPal.', testid: 'provider-digitalocean' }, pick('digitalocean')),
        optionButton({ label: 'Another provider', hint: 'Any company with Ubuntu 24.04 servers. You make the server; this page gives you what to paste.', testid: 'provider-other' }, () => {
          provider = null;
          resetGate();
          api.chooseLinux();
          go('pickOther');
        }),
      ]),
    ];
  }

  function tokenField() {
    return field({
      label: providerName(provider) + ' API token',
      testid: 'cloud-token',
      secret: true,
      value: token,
      onInput: (v) => { token = v; autoCheck(); },
    });
  }

  // A pasted token is checked by itself once typing stops: no button to find. A resume waits for its own buttons.
  let autoTimer = null;
  function autoCheck() {
    if (autoTimer !== null) autoTimer();
    autoTimer = null;
    const t = token.trim();
    if (known !== null || phase !== 'token' || t.length < 20 || tokenProblem(t) !== null || t === checkedToken) return;
    autoTimer = later(() => { autoTimer = null; if (phase === 'token' && token.trim() === t) sendToken(() => api.checkToken()); }, TOKEN_SETTLE_MS);
  }

  function terminalLink() {
    return button('Prefer a terminal? Use the Linux path instead.', () => deps.onLinux(), { kind: 'link' });
  }

  // The click path at the provider, as a numbered list, and a button that opens its console in a new tab.
  function tokenHow() {
    const how = CLOUD_TOKEN_HOW[provider];
    const list = document.createElement('ol');
    list.className = 'click-path';
    for (const step of how.steps) {
      const li = document.createElement('li');
      li.textContent = step;
      list.append(li);
    }
    const visit = anchor('Open ' + how.site, how.url);
    if (visit) visit.className = 'button quiet open-site';
    return block('key-how', [para('Make a token at ' + providerName(provider) + ':', 'field-caption'), list, visit, para('Then come back to this tab and paste it below. ' + TOKEN_ADVICE[provider], 'note')]);
  }

  function tokenStep() {
    return [
      para('Suslik uses this token to set up your server and any backup storage you choose at ' + providerName(provider) + '.', 'step-lede'),
      tokenHow(),
      tokenField(),
      block('actions', [
        button('Check token', () => sendToken(() => api.checkToken()), { testid: 'cloud-check' }),
        button('Back', () => go('back'), { kind: 'quiet' }),
      ]),
      terminalLink(),
    ];
  }

  function startOverChoice() {
    return confirmingStartOver
      ? block('choices', [
        para('Only do this if the provider\'s console shows no server of that name; otherwise it keeps billing you.'),
        button('Yes, no server exists: start over', startOver, { testid: 'cloud-start-over-confirm', kind: 'quiet' }),
      ])
      : button('No server was created: start over', () => { confirmingStartOver = true; draw(); }, { testid: 'cloud-start-over', kind: 'link' });
  }

  function ageLine(createdAt) {
    const age = recordAge(createdAt, (deps.now ?? Date.now)());
    return age === null ? null : para(age);
  }

  function resumeStep() {
    return [
      // No id: the create was never confirmed, so the server may not exist.
      message(known.serverId === null || known.serverId === undefined
        ? 'A server named ' + known.serverName + ' may have been created for this setup and be billed to you.'
        : 'A server named ' + known.serverName + ' was created for this setup and may still be billed to you.', 'info'),
      ageLine(known.createdAt),
      para('Enter the token again to carry on with it, or to delete it.'),
      tokenField(),
      block('choices', [
        button('Resume', () => sendToken(() => api.resume(known.serverId ?? '', known.serverName)), { testid: 'cloud-resume' }),
        button('Delete…', () => sendToken(() => api.resume(known.serverId ?? '', known.serverName), true), { testid: 'cloud-delete', kind: 'quiet' }),
      ]),
      startOverChoice(),
    ];
  }

  // The lookup only opens a review. Only this button can delete the server the provider found.
  function reviewStep(target) {
    return [
      message('Deleting ' + target.name + ' at ' + providerName(provider) + ' permanently erases its disk. Backup storage may still be billed separately.', 'warn'),
      block('actions', [
        button('Keep and resume', () => {
          if (phase !== 'known' || deleteTarget !== target) return;
          deleteTarget = null;
          draw();
          deps.onCreated(target);
        }, { testid: 'cloud-resume' }),
        button('Delete ' + target.name, () => {
          if (phase !== 'known' || deleteTarget !== target) return;
          phase = 'deleting';
          draw();
          api.deleteServer();
        }, { testid: 'cloud-delete-confirm', kind: 'danger' }),
      ]),
    ];
  }

  // The create may have made a server: the gate looks for it by name on every tick, and the
  // card ticks until the provider describes it or the user says none exists.
  function lostStep() {
    const why = lostWhy === ''
      ? 'A server named ' + server.serverName + ' may still exist and be billed to you. The page keeps looking for it by name…'
      : 'The provider did not confirm creating ' + server.serverName + ' (' + lostWhy + '), so it may exist and be billed to you. The page is looking for it by name…';
    return [
      message(why, 'info'),
      para('If ' + providerName(provider) + '\'s console shows no server named ' + server.serverName + ', nothing was created.'),
      startOverChoice(),
    ];
  }

  function lookup() {
    if (stopLookup !== null) return;
    stopLookup = later(() => {
      stopLookup = null;
      if (phase !== 'lost') return;
      api.tick();
      lookup();
    }, LOOKUP_EVERY_MS);
  }

  function stopLooking() {
    if (stopLookup !== null) stopLookup();
    stopLookup = null;
  }

  // `status` is the create's answer (0: none); null when a lookup by name found nothing yet.
  function lost(status) {
    lostWhy = status === null ? '' : status === 0 ? 'no answer' : 'it answered ' + status;
    phase = cloudNext(phase, 'createLost');
    lookup();
  }

  // A resumed tab may have the server's ID and token but no plan or answers to rebuild it.
  function canReplace() {
    return phase === 'known' && server !== null && !replacing && deleteTarget === null
      && released && checkedToken !== '' && catalog !== null && region !== '' && size !== '' && answersReady();
  }

  function again() {
    if (!canReplace()) return false;
    replacing = true;
    error = '';
    api.deleteServer();
    return true;
  }

  function startOver() {
    stopLooking();
    forget();
    holds(false);
    server = null;
    known = null;
    confirmingStartOver = false;
    reviewDelete = false;
    error = '';
    go('deleted');
  }

  function billingText() {
    const plan = sizesIn(catalog.sizes, region).find((s) => s.id === size);
    if (!plan) return 'No server sizes available here. Choose another region.';
    const place = catalog.regions.find((r) => r.id === region).label;
    const cost = (value) => (plan.currency === 'EUR' ? '€' : '$') + value.toFixed(2);
    const price = plan.priceMonthly;
    const serverCost = cost(price);
    const summary = providerName(provider) + ' · ' + place + ' · ' + plan.memGb + ' GB. ';
    const choice = deps.backupChoice?.();
    // The automatic backup estimates match the offers in backups.js (BACKUP_AUTO).
    if (choice === 'storagebox') return summary + 'About ' + cost(price + 3.20) + '/month (' + serverCost + ' server + €3.20 Storage Box).';
    if (choice === 'spaces') return summary + 'From ' + cost(price + 5) + '/month (' + serverCost + ' server + $5 Spaces).';
    return summary + serverCost + '/month for the server.' + (choice === 'none' ? ' No backups.' : ' Storage billed separately.');
  }

  function readyStep() {
    const here = sizesIn(catalog.sizes, region);
    const regionSelect = selectField({
      label: 'Region',
      testid: 'cloud-region',
      options: catalog.regions,
      value: region,
      onChange: (v) => {
        region = v;
        if (deps.onRegion) deps.onRegion(region);
        const options = sizesIn(catalog.sizes, region);
        // A better-priced equivalent may replace the selected plan in another region.
        const chosen = catalog.sizes.find((s) => s.id === chosenSize);
        const sameSize = chosen && options.find((s) => s.memGb === chosen.memGb && s.vcpus >= chosen.vcpus);
        size = options.some((s) => s.id === chosenSize) ? chosenSize : sameSize?.id ?? defaultSize(catalog.sizes, region) ?? '';
        const select = body.querySelector('select[data-testid="cloud-size"]');
        setOptions(select, options, size);
        answersChanged();
      },
    });
    const sizeSelect = selectField({
      label: 'Size',
      testid: 'cloud-size',
      options: here,
      value: size,
      onChange: (v) => { chosenSize = v; size = v; answersChanged(); },
    });
    const backup = deps.backupStep ? deps.backupStep(provider, region) : null;
    gated.billing = message(billingText(), 'info');
    gated.billing.setAttribute('data-testid', 'cloud-billing');
    return [
      message('Token accepted. Check the region, size and monthly price.', 'ok'),
      regionSelect,
      sizeSelect,
      para('We recommend ' + RECOMMENDED_GB + ' GB for the assistant, memory and backups. The minimum is 2 GB, or 4 GB with the memory graph.', 'note'),
      backup,
      deps.aiStep ? deps.aiStep() : null,
      gated.billing,
      para('Create starts billing. Your provider charges for each item until you delete it.', 'note'),
      gated.create = button('Create', create, { testid: 'cloud-create', disabled: !released || !answersReady() || size === '' }),
      released ? null : para('This development build cannot create servers.'),
      gated.hint = answersHint(),
    ];
  }

  function create() {
    if (size === '' || region === '' || !answersReady() || phase !== 'ready') return;
    // One name and one setup code per server that may exist: a record still held is reused.
    const record = server ?? { provider, serverId: null, serverName: makeName(), setupCode: makeCode(), namePrefix: makePrefix(), createdAt: new Date().toISOString() };
    store(record);
    server = record;
    holds(true);
    error = '';
    freshCloud();
    api.setSecret('cloudToken', checkedToken);
    phase = cloudNext(phase, 'create');
    // Only the create's own refusal means nothing was sent: an answer the gate refuses does not
    // always block the create, so the answers go first, outside the attempt.
    if (api.sendAnswers) api.sendAnswers({ provider, region, name: record.serverName });
    const refused = attempt(() => api.create({ region, size, name: record.serverName }));
    if (refused === 'create already sent') {
      lost(0);
      draw();
      return;
    }
    if (refused !== null) {
      // Nothing was sent: no server exists.
      forget();
      server = null;
      holds(false);
      phase = cloudNext(phase, 'createFailed');
      fail(refusalCopy(refused));
      return;
    }
    draw();
  }

  function otherStep() {
    const parts2 = [
      para('Create an Ubuntu 24.04 server at any provider. We recommend ' + RECOMMENDED_GB + ' GB of memory. The minimum is 2 GB, or 4 GB with the memory graph. In its create-server form, paste this as cloud-init (also called user data):'),
    ];
    if (cloudInit === '') {
      if (deps.backupStep) parts2.push(deps.backupStep(null, ''));
      if (deps.aiStep) parts2.push(deps.aiStep());
      parts2.push(gated.show = button('Show the cloud-init', () => {
        if (!answersReady()) return;
        error = '';
        resetGate();
        api.chooseLinux();
        api.setSecret('setupCode', makeCode());
        if (api.sendAnswers) api.sendAnswers();
        // The server made from this cloud-init is <prefix>-<ip>: the IP address typed below
        // is polled under this prefix.
        api.setAnswer('namePrefix', makePrefix());
        const refused = attempt(() => api.renderCloudInit());
        if (refused !== null) fail(refusalCopy(refused));
      }, { testid: 'cloud-init-show', disabled: !answersReady() }));
      parts2.push(gated.hint = answersHint());
    } else {
      parts2.push(codeBlock(cloudInit, 'cloud-init'));
      parts2.push(para('It holds your keys, so keep it to the provider\'s form. Then paste the new server\'s address below.'));
      if (deps.linuxStep) parts2.push(deps.linuxStep());
    }
    parts2.push(button('Back', () => go('back'), { kind: 'quiet' }));
    return parts2;
  }

  // The controls that wait for the answers. Answer changes update them in place: redrawing the
  // card would move the answers' own inputs and take the focus from the one being typed in.
  let gated = {};
  const ANSWERS_HINT = 'Fill in the questions first; this unlocks when they are answered.';
  const hintText = () => (deps.answersWhy ? deps.answersWhy() : null) ?? ANSWERS_HINT;
  function answersHint() {
    const hint = para(hintText());
    hint.setAttribute('data-testid', 'cloud-answers-hint');
    hint.hidden = answersReady();
    return hint;
  }
  function answersChanged() {
    const ok = answersReady();
    if (gated.create) gated.create.disabled = !released || !ok || size === '';
    if (gated.billing) {
      const text = billingText();
      if (text !== gated.billing.textContent) gated.billing.textContent = text;
    }
    if (gated.show) gated.show.disabled = !ok;
    if (gated.hint) {
      gated.hint.hidden = ok;
      gated.hint.textContent = hintText();
    }
  }

  function draw() {
    gated = {};
    heading.textContent = deleteTarget !== null ? 'Delete this server?' : known !== null ? 'Resume your setup' : title;
    let items = [];
    if (phase === 'provider') items = providerChoice();
    else if (phase === 'token') items = known === null ? tokenStep() : resumeStep();
    else if (phase === 'checking') items = [message('Checking the token…', 'info')];
    else if (phase === 'catalog') items = [message('Loading regions and sizes…', 'info')];
    else if (phase === 'ready') items = readyStep();
    else if (phase === 'creating') items = [message('Creating ' + server.serverName + '…', 'info')];
    else if (phase === 'lost') items = lostStep();
    else if (phase === 'deleting') items = [message('Deleting ' + server.serverName + '…', 'info')];
    else if (phase === 'known' && deleteTarget !== null) items = reviewStep(deleteTarget);
    else if (phase === 'known') items = [message('Server ' + server.serverName + ' is ready to set up.', 'info')];
    else if (phase === 'other') items = otherStep();
    if (error !== '') items.unshift(message(error, 'error'));
    if (notice !== '') {
      if (phase === 'provider') items.unshift(anchor('Check storage at ' + providerName(provider),
        provider === 'hetzner' ? CLOUD_TOKEN_HOW.hetzner.url : 'https://cloud.digitalocean.com/spaces'));
      items.unshift(message(notice, 'info'));
    }
    body.replaceChildren(...items.filter((i) => i !== null));
  }

  api.on('tokenOk', () => {
    // Kept for this tab only (vault.js), so a reload after Create resumes without asking for it again.
    if (deps.vault) { deps.vault.set('cloudProvider', provider); deps.vault.set('cloudToken', checkedToken); }
    go('tokenOk');
    if (phase === 'catalog') api.loadCatalog();
  });
  api.on('tokenRejected', () => {
    phase = cloudNext(phase, 'tokenRejected');
    fail(errorCopy('check', 401, ''));
  });
  api.on('catalog', (note) => {
    parts = note.part === 1 ? [note.body, parts[1]] : [parts[0], note.body];
    if (parts[0] === null || parts[1] === null) return;
    try {
      catalog = provider === 'hetzner' ? hetznerCatalog(parts[0], parts[1]) : doCatalog(parts[0], parts[1]);
    } catch (e) {
      phase = 'token';
      fail('The provider sent a catalog this page could not read.');
      return;
    }
    region = regionForTimeZone(catalog.regions, deps.timeZone ? deps.timeZone() : '');
    if (deps.onRegion) deps.onRegion(region);
    chosenSize = '';
    size = defaultSize(catalog.sizes, region) ?? '';
    parts = [null, null];
    go('catalogReady');
  });
  api.on('serverKnown', (note) => {
    if (phase === 'other' || server === null) return; // another provider's server, typed in: main.js shows its progress
    stopLooking();
    error = '';
    server = { ...server, serverId: String(note.id), serverName: note.name ?? server.serverName };
    store(server);
    const target = { provider, id: String(note.id), name: server.serverName, host: note.host };
    if (reviewDelete || deleteTarget !== null) deleteTarget = target;
    reviewDelete = false;
    go('serverKnown');
    if (deleteTarget === null) deps.onCreated(target);
  });
  api.on('deleted', () => {
    stopLooking();
    const recreate = replacing;
    notice = 'Server deleted. Backup storage may still be billed separately.';
    deleteTarget = null;
    replacing = false;
    forget();
    holds(false);
    server = null;
    known = null;
    reviewDelete = false;
    if (!recreate) {
      go('deleted');
      return;
    }
    // Try again: the same choices, a new server (a new name, setup code and name prefix).
    phase = 'ready';
    draw();
    if (deps.onRecreate) deps.onRecreate();
    later(() => create(), 0);
  });
  api.on('providerError', (note) => {
    if (note.op === 'create') {
      if (createRejected(note.status)) {
        forget();
        server = null;
        holds(false);
        phase = cloudNext(phase, 'createFailed');
        fail(errorCopy(note.op, note.status, note.body));
      } else {
        lost(note.status);
        draw();
      }
      return;
    }
    if (note.op === 'findServer' && note.status === 401 && phase === 'lost') {
      // The token stopped working (revoked, say): stop looking, and ask for one to resume with.
      stopLooking();
      known = server;
      token = '';
      phase = 'token';
      fail(errorCopy(note.op, note.status, note.body) + ' Paste a new one to keep looking for ' + server.serverName + '.');
      return;
    }
    if (note.op === 'findServer' && note.status !== 401 && (phase === 'lost' || phase === 'checking')) {
      // Nothing by that name yet, or the lookup failed: keep looking.
      if (phase === 'checking') lost(null);
      else lookup();
      fail(note.status === 200
        ? 'No server named ' + server.serverName + ' was found at ' + providerName(provider) + ' yet.'
        : errorCopy(note.op, note.status, note.body));
      return;
    }
    if (note.op === 'linuxAnswers') return; // the progress view's
    if (note.op === 'delete') {
      replacing = false;
      if (phase === 'deleting') phase = 'known';
    }
    reviewDelete = false;
    if (phase === 'checking' || phase === 'catalog') phase = 'token';
    fail(errorCopy(note.op, note.status, note.body));
  });
  api.on('cloudInit', (note) => {
    cloudInit = note.text;
    draw();
  });

  const onUnload = (e) => {
    const holdsServer = server !== null && !(deps.isDone?.() ?? false);
    if (holdsServer) e.preventDefault();
  };
  window.addEventListener('beforeunload', onUnload);
  if (deps.onDispose) {
    deps.onDispose(() => {
      stopLooking();
      window.removeEventListener('beforeunload', onUnload);
    });
  }

  if (known !== null) {
    const ctx = resumeContext(known);
    api.chooseCloud(ctx.provider);
    if (ctx.setupCode) api.setSecret('setupCode', ctx.setupCode);
    if (ctx.namePrefix) api.setAnswer('namePrefix', ctx.namePrefix);
    holds(true);
    // The token this tab kept (vault.js): resume at once, with nothing to type.
    const kept = deps.vault && deps.vault.get('cloudProvider') === known.provider ? deps.vault.get('cloudToken') : '';
    if (kept !== '' && tokenProblem(kept) === null) {
      token = kept;
      notice = 'Reconnecting to ' + known.serverName + '…';
      later(() => { if (phase === 'token' && known !== null) sendToken(() => api.resume(known.serverId ?? '', known.serverName)); }, 0);
    }
  }
  if (deps.onAnswersChange) deps.onAnswersChange(answersChanged);
  if (deps.onControl) deps.onControl({ again, canReplace });
  draw();
  return root;
}
