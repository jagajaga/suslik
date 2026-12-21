// SPDX-License-Identifier: AGPL-3.0-only
// The page's building blocks. Every card on the page is built by card(); styling is by class only.
import { copyText } from './copy.js';

function append(parent, body) {
  const items = Array.isArray(body) ? body : [body];
  for (const item of items) {
    if (item === null || item === undefined || item === false) continue;
    parent.append(typeof item === 'string' ? document.createTextNode(item) : item);
  }
}

// THE card component. `body` is a Node, a string or an array of them; opts.level 1 makes the title an h1.
export function card(title, body, opts) {
  const section = document.createElement('section');
  section.className = 'card';
  const heading = opts?.level === 1 ? document.createElement('h1') : document.createElement('h2');
  heading.textContent = title;
  section.append(heading);
  append(section, body);
  return section;
}

export function block(className, body) {
  const div = document.createElement('div');
  div.className = className;
  append(div, body);
  return div;
}

export function para(text, className) {
  const p = document.createElement('p');
  p.className = className ?? '';
  p.textContent = text;
  return p;
}

export function button(label, onClick, opts) {
  const b = document.createElement('button');
  const kind = opts?.kind;
  b.className = kind === 'link' ? 'button-link' : kind === 'quiet' ? 'button quiet' : kind === 'danger' ? 'button danger' : 'button';
  b.textContent = label;
  if (opts?.testid) b.setAttribute('data-testid', opts.testid);
  if (opts?.disabled) b.disabled = true;
  b.addEventListener('click', () => onClick());
  return b;
}

// A labelled input: type text, password or checkbox. The input carries data-testid.
export function field(spec, doc = document) {
  const type = spec.type ?? (spec.secret ? 'password' : 'text');
  if (type !== 'text' && type !== 'password' && type !== 'checkbox') throw new Error('unsupported input type ' + type);
  const wrap = doc.createElement('label');
  wrap.className = 'field';
  const caption = doc.createElement('span');
  caption.textContent = spec.label;
  const input = doc.createElement('input');
  input.type = type;
  if (spec.testid) input.setAttribute('data-testid', spec.testid);
  if (spec.placeholder) input.placeholder = spec.placeholder;
  if (spec.secret) {
    input.autocomplete = 'off';
    input.spellcheck = false;
  }
  if (type === 'checkbox') input.checked = Boolean(spec.value);
  else input.value = spec.value ?? '';
  if (spec.onInput) {
    input.addEventListener('input', () => spec.onInput(type === 'checkbox' ? input.checked : input.value));
  }
  if (type === 'checkbox') wrap.append(input, caption);
  else wrap.append(caption, input);
  return wrap;
}

// A labelled select. options: [{id, label}]. Replace them later with setOptions(select, options, value).
export function selectField(spec) {
  const wrap = document.createElement('label');
  wrap.className = 'field';
  const caption = document.createElement('span');
  caption.textContent = spec.label;
  const select = document.createElement('select');
  if (spec.testid) select.setAttribute('data-testid', spec.testid);
  setOptions(select, spec.options ?? [], spec.value);
  if (spec.onChange) select.addEventListener('change', () => spec.onChange(select.value));
  wrap.append(caption, select);
  return wrap;
}

export function setOptions(select, options, value) {
  select.replaceChildren();
  for (const o of options) {
    const option = document.createElement('option');
    option.value = o.id;
    option.textContent = o.label;
    select.append(option);
  }
  if (value !== undefined && value !== null) select.value = value;
}

// opts.breaks: the text in pieces (joined, exactly the text): a line wraps between them (<wbr>), and a
// piece with a hyphen never at the hyphen (its <span> is nowrap). A piece wider than the card still wraps.
export function codeBlock(text, testid, opts) {
  const wrap = document.createElement('div');
  wrap.className = 'code-block';
  const pre = document.createElement('pre');
  const code = document.createElement('code');
  const breaks = opts && opts.breaks;
  if (breaks && breaks.join('') === text) {
    breaks.forEach((piece, i) => {
      if (i > 0) code.append(document.createElement('wbr'));
      const span = document.createElement('span');
      span.textContent = piece;
      if (piece.includes('-')) span.className = 'nowrap';
      code.append(span);
    });
    pre.className = 'wraps-at-breaks';
  } else {
    code.textContent = text;
  }
  if (testid) code.setAttribute('data-testid', testid);
  pre.append(code);
  const copy = button('Copy', async () => {
    const ok = await copyText(text);
    copy.textContent = ok ? 'Copied' : 'Select the text and copy it';
  }, { kind: 'quiet' });
  wrap.append(pre, copy);
  return wrap;
}

// A note made of text and links (Nodes from links.js anchor()), e.g. "The install guide has the details."
export function line(parts, tone) {
  const p = message('', tone);
  p.append(...parts);
  return p;
}

// tone: 'error' | 'warn' (a caveat to read before choosing) | 'info' | 'ok' (a check passed) | 'note' (plain text, no box)
export function message(text, tone) {
  const p = document.createElement('p');
  p.className = tone === 'error' ? 'message error' : tone === 'warn' ? 'message warn' : tone === 'note' ? 'note' : tone === 'ok' ? 'message ok' : 'message info';
  if (tone !== 'note') p.setAttribute('role', 'status');
  p.textContent = text;
  return p;
}

// THE collapsible section: a native <details>, closed unless opts.expanded. The summary is the title and
// a one-line note (setNote changes it, e.g. a count); `body` is a Node, a string or an array of them.
export function disclosure(title, note, body, opts) {
  const details = document.createElement('details');
  details.className = 'disclosure';
  if (opts?.expanded) details.setAttribute('open', '');
  if (opts?.testid) details.setAttribute('data-testid', opts.testid);
  const summary = document.createElement('summary');
  const name = document.createElement('span');
  name.className = 'disclosure-title';
  name.textContent = title;
  const small = document.createElement('span');
  small.className = 'disclosure-note';
  small.textContent = note ?? '';
  summary.append(name, small);
  const inner = document.createElement('div');
  inner.className = 'disclosure-body';
  append(inner, body);
  details.append(summary, inner);
  return { element: details, setNote: (text) => { small.textContent = text; } };
}

// THE service row ("Connect your services", services-step.js): the service's name and what it gives, its state as a
// chip, its own Connect and its own Skip, an Undo once decided, and a body (its fields, or where in the app it is
// finished) shown while it is being connected. Every row of the step is made here; test/services.test.mjs fails if
// one is made another way. spec: { title, blurb, testid, onConnect(), onSkip(), onUndo() }.
// set({ state, chip, decision: 'connect' | 'skip' | null, expanded }) redraws it.
export function serviceRow(spec) {
  const row = document.createElement('div');
  row.className = 'service-row';
  if (spec.testid) row.setAttribute('data-testid', spec.testid);
  const name = document.createElement('strong');
  name.textContent = spec.title;
  const chip = document.createElement('span');
  chip.className = 'service-state';
  if (spec.testid) chip.setAttribute('data-testid', spec.testid + '-state');
  const connect = button('Connect', () => spec.onConnect(), { kind: 'quiet', testid: spec.testid ? spec.testid + '-connect' : undefined });
  const skip = button('Skip', () => spec.onSkip(), { kind: 'quiet', testid: spec.testid ? spec.testid + '-skip' : undefined });
  const undo = button('Undo', () => spec.onUndo(), { kind: 'link', testid: spec.testid ? spec.testid + '-undo' : undefined });
  connect.setAttribute('aria-label', 'Connect ' + spec.title);
  skip.setAttribute('aria-label', 'Skip ' + spec.title);
  undo.setAttribute('aria-label', 'Undo the choice for ' + spec.title);
  const body = block('service-body', []);
  row.append(
    block('service-head', [block('service-name', [name, para(spec.blurb ?? '', 'service-blurb')]), chip, block('service-actions', [connect, skip, undo])]),
    body,
  );
  function set(s) {
    row.dataset.state = s.state;
    chip.dataset.state = s.state;
    chip.textContent = s.chip;
    connect.setAttribute('aria-pressed', s.decision === 'connect' ? 'true' : 'false');
    skip.setAttribute('aria-pressed', s.decision === 'skip' ? 'true' : 'false');
    undo.hidden = !s.decision;
    body.hidden = !s.expanded;
  }
  set({ state: 'todo', chip: '', decision: null, expanded: false });
  return { element: row, body, set };
}
