// SPDX-License-Identifier: AGPL-3.0-only
// The "AI and you" step: which AI the assistant uses, its key and monthly limit, the memory import's cap, and the
// owner's name and time zone. The rules are ai.js's (aiModel); this module only draws them.
import { AI_CHAT_MEMORY_TITLE, AI_CHAT_MEMORY_WHY, AI_CHAT_MEMORY_WITHOUT, AI_CHOICE_HINTS, AI_CHOICE_ORDER, AI_CHOICE_TITLES, AI_DEFAULT_CHOICE, AI_KEY_HOW, AI_OPENAI_OPTIONAL_LABEL, AI_WARNING, aiKeyCheckNote, aiKeyChecker, IMPORT_DEFAULT_PERIOD, IMPORT_DEFAULT_SHARE, IMPORT_DEFAULT_USD, IMPORT_SHARES, aiModel, aiVisibleChoices, defaultTimeZone } from './ai.js';
import { choiceList } from './steps.js';
import { anchor } from './links.js';
import { block, button, disclosure, field, message, para, selectField } from './ui.js';

// deps: { onChange(model), heading, initial } (all optional; heading false leaves out the step's own title
// where the card around it already says it; initial: { choice, name, tz } remembered from before a reload).
// Returns { element, parts: { think, you }, form(), model() }: the wizard (main.js) shows `think` (which
// AI, its key) and `you` (name, time zone, memory import) as two steps; form() is what answerEvents takes
// (less cloud/prerelease), model() is aiModel of it.
export function renderAiStep(deps = {}) {
  const init = deps.initial ?? {};
  const form = { choice: AI_CHOICE_ORDER.includes(init.choice) ? init.choice : AI_DEFAULT_CHOICE,
    name: typeof init.name === 'string' ? init.name : '', tz: typeof init.tz === 'string' && init.tz !== '' ? init.tz : defaultTimeZone(), anthropicKey: '', openaiKey: '', monthlyLimit: '',
    importUsd: IMPORT_DEFAULT_USD, importPeriod: IMPORT_DEFAULT_PERIOD, importShare: IMPORT_DEFAULT_SHARE };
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
  const intro = para(deps.cloud
    // In the Cloud path the key rides in the server's cloud-init, which the provider stores.
    ? 'A key goes only to your server provider (inside the new server\'s setup) and to your new server.'
    : 'A key goes only to your new server.', 'note');
  const think = block('ai-think', [choices, subscriptions, keys, intro]);
  const you = block('ai-you', [owner, memoryImport]);
  const element = block('ai-step', [deps.heading === false ? null : title, think, you]);

  function choose(id) {
    form.choice = id;
    drawChoices();
    drawKeys();
    drawImport();
    changed();
  }

  // One question, every way at once: the subscription first, preselected (ai.js AI_CHOICE_ORDER).
  function drawChoices() {
    const offered = aiVisibleChoices(true);
    const order = AI_CHOICE_ORDER.filter((id) => offered.some((c) => c.id === id));
    choices.replaceChildren(choiceList({
      label: 'Your AI',
      options: order.map((id) => ({ id, label: AI_CHOICE_TITLES[id] ?? offered.find((c) => c.id === id).label, hint: AI_CHOICE_HINTS[id], tag: id === 'claude-subscription' ? 'Recommended' : null, testid: 'ai-choice-' + id })),
      value: form.choice,
      onPick: choose,
    }));
    subscriptions.replaceChildren(...(current().warning ? [message(current().warning, 'warn')] : []));
  }

  // Where a key comes from, click by click, with the page it is made on opened in a new tab.
  function keyHow(choice) {
    const how = AI_KEY_HOW[choice];
    if (!how) return null;
    const list = document.createElement('ol');
    list.className = 'click-path';
    for (const step of how.steps) {
      const li = document.createElement('li');
      li.textContent = step;
      list.append(li);
    }
    const visit = anchor('Open ' + how.site, how.url);
    if (visit) visit.className = 'button quiet open-site';
    return block('key-how', [para('Get your key (about 2 minutes):', 'field-caption'), list, visit, para('Then come back to this tab and paste it below.', 'note')]);
  }

  // Why nothing checks the key on this page, and what happens if the provider refuses it.
  function keyChecked(site) {
    const note = para(aiKeyCheckNote(site), 'note');
    note.setAttribute('data-testid', 'ai-key-checked');
    return note;
  }

  // Claude's subscription: memory of the chats themselves needs an OpenAI key. Asked for in the open, with
  // the reason and what happens without it, never folded away as "optional".
  function chatMemory() {
    const title = document.createElement('h3');
    title.textContent = AI_CHAT_MEMORY_TITLE;
    const box = block('chat-memory', [
      title,
      para(AI_CHAT_MEMORY_WHY),
      keyHow('openai-key'),
      ...input({ label: AI_OPENAI_OPTIONAL_LABEL, testid: 'ai-openai-key', secret: true, placeholder: 'sk-…' }, 'openaiKey'),
      para(AI_CHAT_MEMORY_WITHOUT, 'note'),
    ]);
    box.setAttribute('data-testid', 'ai-chat-memory');
    return box;
  }

  function drawKeys() {
    const m = current();
    const items = [];
    items.push(keyHow(form.choice));
    if (form.choice === 'anthropic-key') items.push(...input({ label: 'Anthropic API key', testid: 'ai-anthropic-key', secret: true, placeholder: 'sk-ant-…' }, 'anthropicKey'));
    if (form.choice === 'openai-key') items.push(...input({ label: 'OpenAI API key', testid: 'ai-openai-key', secret: true, placeholder: 'sk-…' }, 'openaiKey'));
    if (aiKeyChecker(form.choice)) items.push(keyChecked(aiKeyChecker(form.choice)));
    if (m.asksOpenaiOptional) {
      items.push(para('Nothing to paste for Claude now. Once your server is up, this page shows you how to sign in with your Claude account.'));
      items.push(chatMemory());
    }
    if (m.asksLimit) {
      items.push(...input({ label: 'Monthly limit in US dollars (optional)', testid: 'ai-monthly-limit', placeholder: '50' }, 'monthlyLimit'));
      const note = para(m.limitNote + ' ', 'note');
      const site = form.choice === 'openai-key' ? 'OpenAI' : 'Anthropic';
      const link = anchor('Set it at ' + site, m.limitLink);
      if (link) note.append(link);
      items.push(note);
    }
    keys.replaceChildren(...items.filter((i) => i !== null));
  }

  // The memory import: what it is, and its cap (dollars a day or a month for a key, a share of the week for a
  // subscription). The note under it follows the amount as it is typed.
  // Optional, so closed: its row says the cap in force, and opens to change it.
  const importBox = disclosure('Memory import', '', [], { testid: 'ai-import-box' });
  const importBody = importBox.element.querySelector('.disclosure-body');
  const importCap = (mi) => (mi.kind === 'share' ? 'Optional. Up to ' + mi.share + '% of your weekly limit' : 'Optional. Up to $' + (mi.usd ?? '') + ' a ' + mi.period);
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
    importBox.setNote(importCap(mi));
    importBody.replaceChildren(importIntro, control, importNote);
    if (memoryImport.firstChild !== importBox.element) memoryImport.replaceChildren(importBox.element);
  }

  // A pasted key is checked as it is typed: what is wrong with it, or that it looks right.
  const KEY_OK = { anthropicKey: 'Looks like an Anthropic key.', openaiKey: 'Looks like an OpenAI key.' };
  function drawErrors(m) {
    for (const [name, el] of Object.entries(errorSlots)) {
      const text = m.errors[name] || '';
      const ok = text === '' && KEY_OK[name] && form[name] !== '' ? KEY_OK[name] : '';
      const shown = text || ok;
      if ((el.textContent || '') === shown && el.dataset.tone === (text ? 'error' : 'ok')) continue;
      el.dataset.tone = text ? 'error' : 'ok';
      el.replaceChildren(...(text ? [message(text, 'error')] : ok ? [message(ok, 'ok')] : []));
    }
    if (m.memoryImport) {
      importBox.setNote(importCap(m.memoryImport));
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
  return { element, parts: { think, you }, form: () => ({ ...form }), model: current };
}
