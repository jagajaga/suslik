// SPDX-License-Identifier: AGPL-3.0-only
// The wizard's pieces: one card per step, with a progress bar on top ("Step 2 of 5"), what the step
// is for and how long it takes, its body, and one primary button. A choice is asked as one question
// with the options as a list (choiceList), one of them preselected. What the user has answered so far,
// less every key and token, is kept for the tab (wizardMemory) so a reload comes back to the same step.
import { renderChoices, renderOption } from '../../suslik/assets/choice-list.js';
import { block, button, card, para } from './ui.js';

// The steps of each path, as the bar names them. The first answer (where it runs) is the hero's.
export const WIZARD_STEPS = {
  cloud: ['Your AI', 'About you', 'Your server', 'Install', 'Your apps'],
  linux: ['Your AI', 'About you', 'Backups', 'Command', 'Install', 'Your apps'],
};

// The bar: one segment per step, done, current or to do; the words say the same for a screen reader.
export function stepper(path, at, time) {
  const names = path === 'cloud' ? WIZARD_STEPS.cloud : path === 'linux' ? WIZARD_STEPS.linux : null;
  if (!names) throw new Error('unknown path ' + String(path));
  if (!Number.isInteger(at) || at < 1 || at > names.length) throw new Error('no step ' + String(at));
  const list = document.createElement('ol');
  list.className = 'stepper';
  list.setAttribute('aria-label', 'Step ' + at + ' of ' + names.length + ': ' + names.at(at - 1));
  list.setAttribute('data-testid', 'stepper');
  list.dataset.step = String(at);
  names.forEach((name, i) => {
    const li = document.createElement('li');
    li.dataset.state = i + 1 < at ? 'done' : i + 1 === at ? 'current' : 'todo';
    if (i + 1 === at) li.setAttribute('aria-current', 'step');
    const label = document.createElement('span');
    label.textContent = name;
    li.append(label);
    list.append(li);
  });
  const count = para('Step ' + at + ' of ' + names.length + (time ? ' · ' + time : ''), 'step-count');
  count.setAttribute('aria-hidden', 'true');
  return block('step-head', [count, list]);
}

// THE step card. spec: { path, at, title, lede, time ("about 2 minutes", said next to the step number), body, next: {label, onClick, testid, disabled},
// hint (a line under the button saying what is still missing), back: {label, onClick} }.
// Returns { element, next, hint } so the caller can unlock the button as answers come in.
export function stepCard(spec) {
  const next = spec.next ? button(spec.next.label, spec.next.onClick, { testid: spec.next.testid ?? 'step-next', disabled: spec.next.disabled }) : null;
  const hint = para(spec.hint ?? '', 'step-hint');
  hint.setAttribute('data-testid', 'step-hint');
  hint.setAttribute('aria-live', 'polite');
  hint.hidden = !spec.hint;
  const back = spec.back ? button(spec.back.label ?? 'Back', spec.back.onClick, { kind: 'quiet', testid: 'step-back' }) : null;
  const lede = spec.lede ? para(spec.lede, 'step-lede') : null;
  const element = card(spec.title, [
    lede,
    ...(Array.isArray(spec.body) ? spec.body : [spec.body]),
    next || back ? block('actions step-actions', [next, back]) : null,
    next ? hint : null,
  ]);
  element.classList.add('step');
  element.prepend(stepper(spec.path, spec.at, spec.time));
  element.setAttribute('data-testid', 'step-' + spec.path + '-' + spec.at);
  return { element, next, hint };
}

export function choiceList(spec) { return renderChoices(spec); }
export function optionButton(o, onClick) { return renderOption(o, onClick); }

// What a reload in this tab needs to come back to the same step: the path, the step, the AI choice,
// the name and the time zone. Keys, tokens and the setup code are kept apart, in vault.js.
const MEMORY_KEY = 'suslik-setup-steps';
const MEMORY_FIELDS = { path: ['cloud', 'linux'], choice: ['claude-subscription', 'anthropic-key', 'openai-key'] };
const MEMORY_TEXT_RE = new RegExp('^[^"$\\\\`\\u0000-\\u001f\\u007f]{0,80}$');

export function cleanMemory(raw) {
  if (raw === null || typeof raw !== 'object') return null;
  if (!MEMORY_FIELDS.path.includes(raw.path)) return null;
  const step = Number.isInteger(raw.step) && raw.step >= 1 && raw.step <= 4 ? raw.step : 1;
  const choice = MEMORY_FIELDS.choice.includes(raw.choice) ? raw.choice : null;
  const text = (v) => (typeof v === 'string' && MEMORY_TEXT_RE.test(v) ? v : '');
  return { path: raw.path, step, choice, name: text(raw.name), tz: text(raw.tz) };
}

export function wizardMemory(store) {
  const s = () => store ?? globalThis.sessionStorage;
  return {
    load() {
      try { return cleanMemory(JSON.parse(s().getItem(MEMORY_KEY))); } catch (e) { return null; }
    },
    save(state) {
      const kept = cleanMemory(state);
      try {
        if (kept === null) s().removeItem(MEMORY_KEY);
        else s().setItem(MEMORY_KEY, JSON.stringify(kept));
      } catch (e) { /* storage off: nothing is remembered */ }
    },
    clear() {
      try { s().removeItem(MEMORY_KEY); } catch (e) { /* nothing to clear */ }
    },
  };
}
