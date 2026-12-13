// SPDX-License-Identifier: AGPL-3.0-only
// The "Backups" step: where the nightly backup goes, or no backups. The rules are backups.js's (backupsModel); this
// module only draws them. Every panel is made once and shown or hidden, so what was typed stays while the choice changes.
import { BACKUP_AUTO, BACKUP_DETAILS, BACKUP_HOW, BACKUP_INTRO, BACKUP_KEY_NOTE, BACKUP_LATER, BACKUP_LATER_TEXT, BACKUP_SKIP_WARNING, HETZNER_LOCATIONS, SPACES_REGIONS, backupChoices, backupsModel, defaultChoice, hetznerLocationFor, spacesRegionFor } from './backups.js';
import { anchor } from './links.js';
import { choiceList } from './steps.js';
import { block, disclosure, field, message, para, selectField } from './ui.js';

// deps: { provider: hetzner|digitalocean|null, region, onChange(model), initial (a state() kept for the tab, vault.js) }. Returns
// { element, model(), state(), setServerRegion(region) }.
export function renderBackupsStep(deps = {}) {
  const provider = deps.provider ?? null;
  const kept = deps.initial && typeof deps.initial === 'object' ? deps.initial : {};
  const keptText = (k) => (typeof kept[k] === 'string' ? kept[k] : '');
  const state = {
    choice: backupChoices(provider).includes(kept.choice) ? kept.choice : defaultChoice(provider),
    place: keptText('place') || hetznerLocationFor(deps.region), region: keptText('region') || spacesRegionFor(deps.region),
    endpoint: keptText('endpoint'), bucket: keptText('bucket'), accessKey: keptText('accessKey'), secretKey: keptText('secretKey'),
  };
  let placeTouched = false;
  const current = () => backupsModel(state);
  const errorSlots = {};
  const seen = new Set();          // fields the person has left once: their errors show from then on

  const title = document.createElement('h3');
  title.textContent = 'Backups';

  const choices = backupChoices(provider);
  const label = {
    storagebox: { label: BACKUP_AUTO.storagebox.label, hint: BACKUP_AUTO.storagebox.hint },
    spaces: { label: BACKUP_AUTO.spaces.label, hint: BACKUP_AUTO.spaces.hint },
    hetzner: { label: 'Hetzner Object Storage', hint: 'A private bucket at Hetzner. You make its keys in the Hetzner Console.' },
    digitalocean: { label: 'DigitalOcean Spaces', hint: 'A private Space at DigitalOcean. You make its keys in DigitalOcean.' },
    s3: { label: 'Another S3-compatible storage', hint: 'Amazon S3, Backblaze B2, Cloudflare R2, Wasabi or any other.' },
    later: { label: 'Later, in the app', hint: 'Nothing to fill in now. Until backups are on, the app reminds you in its inbox.' },
    none: { label: 'No backups', hint: 'Not recommended: losing the server loses everything on it.' },
  };
  let list = null;
  const listSlot = block('backup-choice', []);
  function drawList() {
    list = choiceList({
      label: 'Where should backups go?',
      value: state.choice,
      options: choices.map((id) => ({
        id, testid: 'backup-choice-' + id, label: label[id].label, hint: label[id].hint,
        tag: id === defaultChoice(provider) ? 'Recommended' : null,
      })),
      onPick: (id) => { state.choice = id; drawList(); showPanel(); changed(); },
    });
    listSlot.replaceChildren(list);
  }

  function slotFor(name) {
    const slot = block('field-error', []);
    errorSlots[name] = slot;
    return slot;
  }

  function input(name, spec) {
    const f = field({ ...spec, value: state[name], onInput: (v) => { state[name] = v; changed(); } });
    f.querySelector('input').addEventListener('blur', () => { seen.add(name); changed(); });
    return [f, slotFor(name)];
  }

  // A few words and the price in sight; the rest under one closed "How it works" (or how to get the keys).
  function details(title, lines, testid) {
    return disclosure(title, '', lines.map((l) => para(l, 'key-unlocks')), { testid }).element;
  }
  function howList(how, id) {
    const ol = document.createElement('ol');
    ol.className = 'click-path';
    for (const step of how.steps) {
      const li = document.createElement('li');
      li.textContent = step;
      ol.append(li);
    }
    const visit = how.url ? anchor(how.linkText, how.url) : null;
    if (visit) visit.className = 'button quiet open-site';
    const inside = [ol, ...[...(how.cost ? [how.cost] : []), BACKUP_KEY_NOTE, ...BACKUP_DETAILS].map((l) => para(l, 'key-unlocks'))];
    return [para(how.summary), visit,
      disclosure(how.url ? 'How to get the keys' : 'How it works', '', inside, { testid: 'backup-how-' + id }).element];
  }

  // The key fields are shared by the three bucket choices: one set, moved into the panel on show.
  const keyFields = block('backup-keys', [
    ...input('accessKey', { label: 'Access key', testid: 'backup-access-key', secret: true }),
    ...input('secretKey', { label: 'Secret key', testid: 'backup-secret-key', secret: true }),
  ]);
  const bucketOwn = input('bucket', { label: 'Bucket name', testid: 'backup-bucket' });
  const bucketMine = disclosure('Use a bucket I already have', 'Leave it closed and your server makes a new private bucket',
    bucketOwn, { testid: 'backup-bucket-own' });

  const autoPanel = (a, id) => block('backup-panel', [para(a.summary), details('How it works', [...a.how, ...BACKUP_DETAILS], 'backup-how-' + id),
    para(BACKUP_LATER, 'key-add-later')]);
  const panels = {
    storagebox: autoPanel(BACKUP_AUTO.storagebox, 'storagebox'),
    spaces: autoPanel(BACKUP_AUTO.spaces, 'spaces'),
    hetzner: block('backup-panel', [
      ...howList(BACKUP_HOW.hetzner, 'hetzner'),
      selectField({ label: 'Where the bucket is', testid: 'backup-location', options: HETZNER_LOCATIONS, value: state.place,
        onChange: (v) => { state.place = v; placeTouched = true; changed(); } }),
    ]),
    digitalocean: block('backup-panel', [
      ...howList(BACKUP_HOW.digitalocean, 'digitalocean'),
      selectField({ label: 'Where the Space is', testid: 'backup-region', options: SPACES_REGIONS, value: state.region,
        onChange: (v) => { state.region = v; placeTouched = true; changed(); } }),
    ]),
    s3: block('backup-panel', [
      ...howList(BACKUP_HOW.s3, 's3'),
      ...input('endpoint', { label: 'S3 address', testid: 'backup-endpoint', placeholder: 's3.eu-central-1.amazonaws.com' }),
    ]),
    later: block('backup-panel', [para(BACKUP_LATER_TEXT, 'note')]),
    none: block('backup-panel', [message(BACKUP_SKIP_WARNING, 'warn')]),
  };
  const keysNote = para(BACKUP_LATER, 'key-add-later');
  for (const [id, p] of Object.entries(panels)) p.setAttribute('data-testid', 'backup-panel-' + id);
  const panelSlot = block('backup-panels', []);

  function showPanel() {
    const c = state.choice;
    if (c === null) { panelSlot.replaceChildren(); return; }
    const p = panels[c];
    if (c !== 'none' && c !== 'later' && c !== 'storagebox' && c !== 'spaces') {
      bucketOwn[0].querySelector('input').placeholder = c === 's3' ? 'my-backups' : 'leave empty and your server makes one';
      if (c === 's3') p.append(bucketOwn[0], bucketOwn[1], keyFields, keysNote);
      else p.append(keyFields, bucketMine.element, keysNote);
      if (c !== 's3' && !bucketMine.element.contains(bucketOwn[0])) bucketMine.element.querySelector('.disclosure-body').append(...bucketOwn);
    }
    panelSlot.replaceChildren(p);
  }

  // deps.heading false: the step's own card says it (the Linux path's Backups step)
  const element = block('backups-step', deps.heading === false ? [listSlot, panelSlot] : [title, para(BACKUP_INTRO), listSlot, panelSlot]);
  element.setAttribute('data-testid', 'backups');

  function changed() {
    const m = current();
    for (const [name, el] of Object.entries(errorSlots)) {
      const text = seen.has(name) ? m.errors[name] : undefined;
      if ((el.textContent || '') === (text || '')) continue;
      el.replaceChildren(...(text ? [message(text, 'error')] : []));
    }
    if (deps.onChange) deps.onChange(m);
  }

  drawList();
  showPanel();

  return {
    element,
    model: current,
    state: () => ({ ...state }),
    // The server's region changed (the Cloud card): the bucket follows it unless the person chose one.
    setServerRegion(region) {
      if (placeTouched) return;
      state.place = hetznerLocationFor(region);
      state.region = spacesRegionFor(region);
      for (const [sel, v] of [['backup-location', state.place], ['backup-region', state.region]]) {
        const el = element.querySelector(`select[data-testid="${sel}"]`) ?? panels.hetzner.querySelector(`select[data-testid="${sel}"]`)
          ?? panels.digitalocean.querySelector(`select[data-testid="${sel}"]`);
        if (el) el.value = v;
      }
      changed();
    },
    // Show every error now (a Continue or Create pressed while something is missing).
    showErrors() {
      for (const name of Object.keys(errorSlots)) seen.add(name);
      changed();
    },
  };
}
