// SPDX-License-Identifier: AGPL-3.0-only
// The "AI and you" step: which AI the assistant uses, its key and monthly limit, the memory import's cap, and the
// owner's name and time zone. The rules are ai.js's (aiModel); this module only draws them.
import { AI_DEFAULT_CHOICE, AI_OPENAI_OPTIONAL_LABEL, AI_OPENAI_OPTIONAL_NOTE, AI_WARNING, IMPORT_DEFAULT_PERIOD, IMPORT_DEFAULT_SHARE, IMPORT_DEFAULT_USD, IMPORT_SHARES, aiModel, aiVisibleChoices, defaultTimeZone } from './ai.js';
import { anchor } from './links.js';
import { block, button, field, message, para, selectField } from './ui.js';

// deps: { onChange(model), heading } (both optional; heading false leaves out the step's own title
// where the card around it already says it). Returns { element, form(), model() }: form() is what
// answerEvents takes (less cloud/prerelease), model() is aiModel of it.
export function renderAiStep(deps = {}) {
  const form = { choice: AI_DEFAULT_CHOICE, name: '', tz: defaultTimeZone(), anthropicKey: '', openaiKey: '', monthlyLimit: '',
    importUsd: IMPORT_DEFAULT_USD, importPeriod: IMPORT_DEFAULT_PERIOD, importShare: IMPORT_DEFAULT_SHARE };
  let subscriptionsOpen = false;
  const current = () => aiModel(form.choice, form);

  const errorSlots = {};
  const slot = (name) => {
    errorSlots[name] = block('field-error', []);
    return errorSlots[name];
  };
  const input = (spec, name) => [
    field({ ...spec, value: form[name], onInput: (v) => { form[name] = v; changed(); } }),
    slot(name),
  ];

  const title = document.createElement('h3');
  title.textContent = 'AI and you';
  const choices = block('choices', []);
  const subscriptions = block('ai-subscriptions', []);
  const keys = block('ai-keys', []);
  const memoryImport = block('ai-import', []);
  const owner = block('ai-owner', [
    ...input({ label: 'Your name', testid: 'owner-name' }, 'name'),
    ...input({ label: 'Your time zone', testid: 'owner-tz', placeholder: 'Europe/Berlin' }, 'tz'),
  ]);
  const element = block('ai-step', [
    deps.heading === false ? null : title,
    para('The assistant thinks with an AI model of your choice. ' + (deps.cloud
      // In the Cloud path the key rides in the server's cloud-init, which the provider stores.
      ? 'Your key goes only to your provider (inside the new server\'s setup) and to your new server.'
      : 'Your key goes only to your new server.')),
    choices,
    subscriptions,
    keys,
    owner,
    memoryImport,
  ]);

  function choose(id) {
    form.choice = id;
    drawChoices();
    drawKeys();
    drawImport();
    changed();
  }

  function choiceButton(c) {
    const b = button(c.label, () => choose(c.id), { testid: 'ai-choice-' + c.id, kind: 'quiet' });
    b.setAttribute('aria-pressed', c.id === form.choice ? 'true' : 'false');
    return b;
  }

  function drawChoices() {
    const visible = aiVisibleChoices(subscriptionsOpen);
    choices.replaceChildren(...visible.filter((c) => !c.subscription).map(choiceButton));
    if (!subscriptionsOpen) {
      subscriptions.replaceChildren(button('Use a subscription instead', () => { subscriptionsOpen = true; drawChoices(); }, { kind: 'link', testid: 'ai-subscriptions' }));
      return;
    }
    subscriptions.replaceChildren(
      message(AI_WARNING, 'warn'),
      block('choices', visible.filter((c) => c.subscription).map(choiceButton)),
    );
  }

  function drawKeys() {
    const m = current();
    const items = [];
    if (form.choice === 'anthropic-key') items.push(...input({ label: 'Anthropic API key', testid: 'ai-anthropic-key', secret: true }, 'anthropicKey'));
    if (form.choice === 'openai-key') items.push(...input({ label: 'OpenAI API key', testid: 'ai-openai-key', secret: true }, 'openaiKey'));
    if (m.asksOpenaiOptional) {
      items.push(para('You sign in to Claude once the server is up; this page shows you how.'));
      items.push(...input({ label: AI_OPENAI_OPTIONAL_LABEL, testid: 'ai-openai-key', secret: true }, 'openaiKey'));
      items.push(para(AI_OPENAI_OPTIONAL_NOTE, 'note'));
    }
    if (m.asksLimit) {
      items.push(...input({ label: 'Monthly limit in US dollars (optional)', testid: 'ai-monthly-limit', placeholder: '50' }, 'monthlyLimit'));
      const note = para(m.limitNote + ' ');
      const site = form.choice === 'openai-key' ? 'OpenAI' : 'Anthropic';
      const link = anchor('Set it at ' + site, m.limitLink);
      if (link) note.append(link);
      items.push(note);
    }
    keys.replaceChildren(...items);
  }

  // The memory import: what it is, and its cap (dollars a day or a month for a key, a share of the week for a
  // subscription). The note under it follows the amount as it is typed.
  const importHead = document.createElement('h3');
  importHead.textContent = 'Memory import';
  const importIntro = para('');
  const importNote = para('', 'note');
  importNote.setAttribute('data-testid', 'ai-import-note');
  function drawImport() {
    const mi = current().memoryImport;
    if (!mi) { memoryImport.replaceChildren(); return; }
    importIntro.textContent = mi.intro;
    importNote.textContent = mi.note;
    let control;
    if (mi.kind === 'share') {
      const shareButton = (v) => {
        const b = button(v + '%', () => { form.importShare = v; drawImport(); changed(); }, { testid: 'ai-import-share-' + v, kind: 'quiet' });
        b.setAttribute('aria-pressed', v === form.importShare ? 'true' : 'false');
        return b;
      };
      const label = para('Share of your weekly limit', 'field-caption');
      control = block('ai-import-share', [label, block('choices compact', IMPORT_SHARES.map(shareButton))]);
    } else {
      const [amount, amountError] = input({ label: 'Import cap in US dollars', testid: 'ai-import-usd', placeholder: IMPORT_DEFAULT_USD }, 'importUsd');
      control = block('ai-import-cap', [
        amount,
        selectField({ label: 'Per', testid: 'ai-import-period', value: form.importPeriod,
          options: [{ id: 'day', label: 'day' }, { id: 'month', label: 'month' }],
          onChange: (v) => { form.importPeriod = v; changed(); } }),
        amountError,
      ]);
    }
    memoryImport.replaceChildren(importHead, importIntro, control, importNote);
  }

  function drawErrors(m) {
    for (const [name, el] of Object.entries(errorSlots)) {
      const text = m.errors[name];
      if ((el.textContent || '') === (text || '')) continue;
      el.replaceChildren(...(text ? [message(text, 'error')] : []));
    }
    if (m.memoryImport) {
      importNote.textContent = m.memoryImport.note;
      if (m.memoryImport.intro !== importIntro.textContent) importIntro.textContent = m.memoryImport.intro;
    }
  }

  function changed() {
    const m = current();
    drawErrors(m);
    if (deps.onChange) deps.onChange(m);
  }

  drawChoices();
  drawKeys();
  drawImport();
  drawErrors(current());
  return { element, form: () => ({ ...form }), model: current };
}
