// SPDX-License-Identifier: AGPL-3.0-only
// Used by setup and the running server’s account page.
function optionInner(o) {
  const parts = [];
  const head = document.createElement('span');
  head.className = 'option-head';
  const label = document.createElement('strong');
  label.textContent = o.label;
  head.append(label);
  if (o.tag) {
    const tag = document.createElement('span');
    tag.className = 'option-tag';
    tag.textContent = o.tag;
    head.append(tag);
  }
  parts.push(head);
  if (o.hint) {
    const hint = document.createElement('span');
    hint.className = 'option-hint';
    hint.textContent = o.hint;
    parts.push(hint);
  }
  if (o.meta) {
    const meta = document.createElement('span');
    meta.className = 'option-meta';
    meta.textContent = o.meta;
    parts.push(meta);
  }
  return parts;
}

// One question, its options as a list of radio buttons, one picked. spec: { label, options:
// [{id, label, hint, tag, testid}], value, onPick(id) }. Arrow keys move the pick, as in a radio group.
export function renderChoices(spec) {
  const group = document.createElement('div');
  group.className = 'option-list';
  group.setAttribute('role', 'radiogroup');
  const legend = document.createElement('p');
  legend.className = 'option-question';
  legend.textContent = spec.label;
  legend.id = 'q-' + Math.random().toString(36).slice(2, 10);
  group.setAttribute('aria-labelledby', legend.id);
  const buttons = spec.options.map((o, i) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'option';
    b.setAttribute('role', 'radio');
    const on = o.id === spec.value;
    b.setAttribute('aria-checked', on ? 'true' : 'false');
    // the e2e drivers read aria-pressed, as on the page's other toggles
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
    b.tabIndex = on || (spec.value == null && i === 0) ? 0 : -1;
    if (o.testid) b.setAttribute('data-testid', o.testid);
    b.append(...optionInner(o));
    b.addEventListener('click', () => spec.onPick(o.id));
    b.addEventListener('keydown', (e) => {
      const step = e.key === 'ArrowDown' || e.key === 'ArrowRight' ? 1 : e.key === 'ArrowUp' || e.key === 'ArrowLeft' ? -1 : 0;
      if (step === 0) return;
      e.preventDefault();
      const to = spec.options.at((i + step + spec.options.length) % spec.options.length);
      const doc = group.isConnected ? group.ownerDocument : null;
      spec.onPick(to.id);
      const again = doc ? doc.querySelector('[data-testid="' + to.testid + '"]') : null;
      if (again) again.focus();
    });
    return b;
  });
  group.append(...buttons);
  const field = document.createElement('div');
  field.className = 'option-field';
  field.append(legend, group);
  return field;
}

// An option that is also the action: picking it goes on at once (the hero's "where should it run").
export function renderOption(o, onClick) {
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'option go';
  if (o.testid) b.setAttribute('data-testid', o.testid);
  b.append(...optionInner(o));
  b.addEventListener('click', () => onClick());
  return b;
}
