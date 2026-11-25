// SPDX-License-Identifier: AGPL-3.0-only
// The "More features" step: optional keys, grouped and closed by default, so the one-click path
// stays one click. The rules are keys.js's (keysModel); this module only draws them.
import { KEY_GROUPS, KEYS_ADD_LATER, groupCount, keyTestId, keysModel } from './keys.js';
import { anchor } from './links.js';
import { block, disclosure, field, message, para } from './ui.js';

// A paragraph whose `backticked` parts are commands, set as code.
function richPara(text, className) {
  const p = para('', className);
  text.split('`').forEach((part, i) => {
    if (part === '') return;
    if (i % 2 === 1) {
      const code = document.createElement('code');
      code.textContent = part;
      p.append(code);
    } else p.append(document.createTextNode(part));
  });
  return p;
}

export const KEYS_STEP_INTRO = 'Optional. Each key turns on one more thing the assistant can do; skip any of them. '
  + 'The keys go only to your new server, once it asks for them, never to your cloud provider.';

// deps: { onChange(model) } (optional). Returns { element, values(), model() }.
export function renderKeysStep(deps = {}) {
  const values = {};
  const errorSlots = {};
  const current = () => keysModel(values);
  const notes = [];

  const title = document.createElement('h3');
  title.textContent = 'More features';

  function keyItem(k) {
    const name = k.name;
    const slot = block('field-error', []);
    errorSlots[name] = slot;
    const where = [];
    if (k.where) where.push(para(k.where, 'key-where'));
    const link = k.link ? anchor(k.linkText, k.link) : null;
    if (link) where.push(block('key-link', [link]));
    return block('key-item', [
      field({ label: k.label, testid: keyTestId(name), secret: true, onInput: (v) => { values[name] = v; changed(); } }),
      slot,
      para(k.unlocks + (k.skip ? ' ' + k.skip : ''), 'key-unlocks'),
      ...where,
    ]);
  }

  function groupNote(g) {
    const errors = current().errors;
    if (g.keys.some((k) => Object.hasOwn(errors, k.name))) return 'A key here needs a fix';
    const n = groupCount(g, values);
    return n === 0 ? g.blurb : n === 1 ? '1 key added' : `${n} keys added`;
  }

  const groups = KEY_GROUPS.map((g) => {
    const later = g.later.map((text) => richPara(text, 'key-later-line'));
    const d = disclosure(g.title, g.blurb, [
      ...g.keys.map(keyItem),
      later.length ? block('key-later', later) : null,
    ], { testid: 'more-group-' + g.id });
    notes.push(() => d.setNote(groupNote(g)));
    return d.element;
  });

  const element = block('keys-step', [
    title,
    para(KEYS_STEP_INTRO),
    block('key-groups', groups),
    richPara(KEYS_ADD_LATER, 'key-add-later'),
  ]);
  element.setAttribute('data-testid', 'more-features');

  function changed() {
    const m = current();
    for (const [name, el] of Object.entries(errorSlots)) {
      const text = m.errors[name];
      if ((el.textContent || '') === (text || '')) continue;
      el.replaceChildren(...(text ? [message(text, 'error')] : []));
    }
    for (const update of notes) update();
    if (deps.onChange) deps.onChange(m);
  }

  return { element, values: () => ({ ...values }), model: current };
}
