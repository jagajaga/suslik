// SPDX-License-Identifier: AGPL-3.0-only
// The AI step and the owner fields: what is asked, what is refused. Pure; rendering is elsewhere.
export const AI_WARNING = "Subscription sign-in is not an officially supported way for other apps to use these plans, may stop working without notice and counts against the plan's limits.";
// Claude's subscription: the import of chats and mail runs on it; graphiti's own extraction (what the assistant
// saves to memory while you chat) takes an API key only (scripts/installer.py graph_defaults), so the step asks for
// an OpenAI key on that path, says plainly what it is for and what happens without it, and lets it be added later.
export const AI_CHAT_MEMORY_TITLE = 'So Suslik remembers what you tell it';
export const AI_CHAT_MEMORY_WHY = 'Your Claude subscription runs the assistant, and reads the chats and mail you connect into its memory. '
  + 'Remembering what you tell it in a chat needs one more thing: an OpenAI API key. It costs little: you pay OpenAI only for what it uses.';
export const AI_CHAT_MEMORY_WITHOUT = 'Without it, Suslik answers you but does not remember your chats with it. You can add the key later in the app: Settings ▸ Secrets.';
export const AI_OPENAI_OPTIONAL_LABEL = 'OpenAI API key (for memory)';
// A key is not checked here: the page talks only to your server provider and your new server (its gate, setup/gate).
// The new server checks it with the AI's provider in its first minutes (scripts/setup_boot.py, before anything is
// built); a refused key comes back here as a question, and the same server tries again with the new one.
export function aiKeyChecker(choice) {
  return AI_KEY_HOW[choice]?.checker ?? null;
}
export function aiKeyCheckNote(site) {
  return `This page cannot check the key itself: it talks only to your server provider and your new server. `
    + `Your new server checks it with ${site} in its first minutes. If ${site} does not accept it, this page asks you for it again, `
    + 'and the same server tries again: you do not start over.';
}
export const AI_LIMIT_NOTE = "Set the same limit in the provider's console; Suslik warns you before it is reached.";
export const AI_CHOICES = [
  { id: 'anthropic-key', label: 'Anthropic API key', subscription: false },
  { id: 'openai-key', label: 'OpenAI API key', subscription: false },
  { id: 'claude-subscription', label: 'Sign in with Claude (Pro/Max)', subscription: true },
  // Not offered at launch (the gate still accepts the value): aiVisibleChoices leaves it out.
  { id: 'chatgpt-subscription', label: 'Sign in with ChatGPT (Plus/Pro)', subscription: true, offered: false },
];
// The setup page asks one question first, "How will Suslik think?", with Claude's subscription
// preselected and marked as the one to take if you have Pro or Max (the owner's call).
export const AI_DEFAULT_CHOICE = 'claude-subscription';
// The order the choices are offered in, and the line under each.
export const AI_CHOICE_ORDER = ['claude-subscription', 'anthropic-key', 'openai-key'];
export const AI_CHOICE_TITLES = {
  'claude-subscription': 'My Claude subscription (Pro or Max)',
  'anthropic-key': 'An Anthropic API key',
  'openai-key': 'An OpenAI API key',
};
export const AI_CHOICE_HINTS = {
  'claude-subscription': 'Best if you already pay for Claude. Nothing to paste now: you sign in at the end.',
  'anthropic-key': 'Pay Anthropic for what you use. You paste a key that starts with sk-ant-.',
  'openai-key': 'Pay OpenAI for what you use. You paste a key that starts with sk-.',
};
// Where each key is made, in the words of that site, and the page that opens there (links.js allows it).
export const AI_KEY_HOW = {
  'anthropic-key': { site: 'Anthropic Console', checker: 'Anthropic', url: 'https://console.anthropic.com/settings/keys',
    steps: ['Sign in, or make an account and add a payment method under Billing.', 'Open Settings ▸ API keys ▸ Create key.', 'Name it Suslik, create it, and copy the key.'] },
  'openai-key': { site: 'OpenAI Platform', checker: 'OpenAI', url: 'https://platform.openai.com/api-keys',
    steps: ['Sign in, or make an account and add a payment method under Billing.', 'Open API keys ▸ Create new secret key.', 'Name it Suslik, create it, and copy the key.'] },
};
export const AI_LIMIT_LINKS = {
  'anthropic-key': 'https://console.anthropic.com/settings/limits',
  'openai-key': 'https://platform.openai.com/settings/organization/limits',
};
const BAD_CHARS_MESSAGE = 'This can\'t contain " $ \\ ` or a line break.';
const BAD_NAME_MESSAGE = 'This can\'t contain " $ \\ ` , = or a line break.';

// The gate's valueOk (setup/gate/Gate/Encode.lean), on code points; U+007F is refused as well.
export function valueOk(text) {
  for (const ch of text) {
    const c = ch.codePointAt(0);
    if (c < 0x20 || c === 0x7f || c === 0x85 || c === 0x2028 || c === 0x2029) return false;
    if (ch === '"' || ch === '$' || ch === '\\' || ch === '`') return false;
  }
  return true;
}

export function ownerNameOk(text) {
  return valueOk(text) && !text.includes(',') && !text.includes('=');
}

export function defaultTimeZone() {
  try {
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    return AI_TZ_RE.test(zone) ? zone : '';
  } catch {
    return '';
  }
}

const AI_TZ_RE = new RegExp('^[A-Za-z0-9_+/-]{1,64}$');
const AI_ANTHROPIC_KEY_RE = new RegExp('^sk-ant-[A-Za-z0-9_-]{20,}$');
const AI_OPENAI_KEY_RE = new RegExp('^sk-[A-Za-z0-9_-]{20,}$');
const AI_LIMIT_RE = new RegExp('^[1-9][0-9]{0,6}$');
const IMPORT_USD_RE = new RegExp('^[1-9][0-9]{0,5}$');

// The memory import (contract §1 MEMORY_IMPORT_CAP): once Telegram, WhatsApp or mail is connected, the server reads
// their whole history into the memory graph with the chosen AI. Its cap: dollars a day or a month for an API key,
// a share of the week for Claude's subscription (scripts/memory_import.py).
export const IMPORT_DEFAULT_USD = '5';
export const IMPORT_DEFAULT_PERIOD = 'day';
export const IMPORT_SHARES = ['10', '20', '35', '50'];
export const IMPORT_DEFAULT_SHARE = '20';
// What one conversation-day costs to read in, by the model the server extracts with (scripts/memory_import.py
// COST_PER_EPISODE): Claude Haiku with an Anthropic key, gpt-4o-mini with an OpenAI key.
export const IMPORT_COST_PER_DAY_OF_CHAT = { 'anthropic-key': 0.05, 'openai-key': 0.01 };
const IMPORT_AI_NAMES = { 'anthropic-key': 'Claude', 'openai-key': 'OpenAI', 'claude-subscription': 'your Claude subscription' };

/** The import's copy and answer for a choice; null where the import has no cap of its own (ChatGPT's). */
export function importModel(choice, fields = {}) {
  const by = IMPORT_AI_NAMES[choice];
  if (!by) return null;
  const intro = `Once you connect Telegram, WhatsApp or mail, your server reads their whole history into your memory with ${by}. `;
  if (choice === 'claude-subscription') {
    const share = IMPORT_SHARES.includes(str(fields.importShare)) ? str(fields.importShare) : IMPORT_DEFAULT_SHARE;
    return {
      kind: 'share', share, cap: share + '%', error: null,
      intro: intro + 'That uses your plan\'s weekly limit, so the import takes at most the share you pick here and goes on when the week resets.',
      note: `The assistant keeps the other ${100 - Number(share)}% of the week. Your apps show what is left and when the import is done.`,
    };
  }
  const period = str(fields.importPeriod) === 'month' ? 'month' : IMPORT_DEFAULT_PERIOD;
  const usd = str(fields.importUsd);
  const error = usd !== '' && !IMPORT_USD_RE.test(usd) ? 'Enter whole US dollars, for example 5.' : null;
  const amount = usd === '' ? IMPORT_DEFAULT_USD : usd;
  const daysInPeriod = period === 'month' ? 30 : 1;
  const dollars = Number(amount);
  const perDay = error ? 0 : dollars / IMPORT_COST_PER_DAY_OF_CHAT[choice] / daysInPeriod;
  const days = perDay >= 10 ? Math.round(perDay / 10) * 10 : Math.max(1, Math.round(perDay));
  const limit = str(fields.monthlyLimit);
  return {
    kind: 'usd', usd: amount, period, cap: error ? null : `${amount}/${period}`, error,
    intro: intro + `That costs tokens, so it stops at the cap you set here and goes on the next ${period}.`,
    note: (error ? '' : `At $${amount} a ${period} that is about ${days.toLocaleString('en-US')} conversation-days a day. `)
      + (AI_LIMIT_RE.test(limit) ? `It never takes more than 80% of your $${limit} monthly limit. ` : '')
      + 'Your apps show what is left, how long it takes and what it costs.',
  };
}

const str = (v) => (typeof v === 'string' ? v : '');

// choice: one of AI_CHOICES ids. fields: { name, tz, anthropicKey, openaiKey, monthlyLimit }.
// needs: the secrets that must be filled in; errors: a message per field that is filled in wrongly;
// missing: the required fields still empty; ready: nothing wrong and nothing missing.
export function aiModel(choice, fields = {}) {
  const info = AI_CHOICES.find((c) => c.id === choice);
  if (!info) throw new Error('unknown AI choice ' + String(choice));
  const keyChoice = !info.subscription;
  const needs = choice === 'anthropic-key' ? ['anthropicKey'] : choice === 'openai-key' ? ['openaiKey'] : [];
  // The memory graph's model runs on the server: only Claude's subscription has no key of its own, so it may take an optional OpenAI key.
  // (it is for what the assistant saves while chatting: AI_CHAT_MEMORY_WHY)
  const askOpenaiOptional = choice === 'claude-subscription';
  const name = str(fields.name), tz = str(fields.tz);
  const anthropicKey = str(fields.anthropicKey), openaiKey = str(fields.openaiKey), monthlyLimit = str(fields.monthlyLimit);
  const errors = {};
  if (name !== '' && !valueOk(name)) errors.name = BAD_CHARS_MESSAGE;
  else if (name !== '' && !ownerNameOk(name)) errors.name = BAD_NAME_MESSAGE;
  if (tz !== '' && !AI_TZ_RE.test(tz)) errors.tz = 'Use a time zone name like Europe/Berlin.';
  if (anthropicKey !== '' && !AI_ANTHROPIC_KEY_RE.test(anthropicKey)) errors.anthropicKey = "That doesn't look like an Anthropic API key (it starts with sk-ant-).";
  if (openaiKey !== '' && !AI_OPENAI_KEY_RE.test(openaiKey)) errors.openaiKey = "That doesn't look like an OpenAI API key (it starts with sk-).";
  if (keyChoice && monthlyLimit !== '' && !AI_LIMIT_RE.test(monthlyLimit)) errors.monthlyLimit = 'Enter whole US dollars, for example 50.';
  const memoryImport = importModel(choice, fields);
  if (memoryImport?.error) errors.importUsd = memoryImport.error;
  const missing = [];
  if (name.trim() === '') missing.push('name');
  if (tz === '') missing.push('tz');
  for (const k of needs) if (str(fields[k]) === '') missing.push(k);
  return {
    choice,
    label: info.label,
    needs,
    askOpenaiForGraph: false,
    asksOpenaiOptional: askOpenaiOptional,
    memoryImport,
    warning: info.subscription ? AI_WARNING : null,
    asksLimit: keyChoice,
    limitLink: AI_LIMIT_LINKS[choice] ?? null,
    limitNote: keyChoice ? AI_LIMIT_NOTE : null,
    errors,
    missing,
    ready: Object.keys(errors).length === 0 && missing.length === 0,
  };
}

// The choices to list: the two key choices, and Claude's subscription only once opened.
export function aiVisibleChoices(subscriptionsOpen) {
  return AI_CHOICES.filter((c) => c.offered !== false && (subscriptionsOpen || !c.subscription));
}

// The wizard's two answer steps: 'think' (the AI choice, its key and limit) and 'you' (name, time zone,
// the memory import's cap). A step is ready when nothing in it is missing or wrong.
const STEP_FIELDS = {
  think: ['anthropicKey', 'openaiKey', 'monthlyLimit'],
  you: ['name', 'tz', 'importUsd'],
};
export function stepReady(model, step) {
  const fields = STEP_FIELDS[step];
  if (!fields) throw new Error('unknown step ' + String(step));
  return !fields.some((f) => model.errors[f] || model.missing.includes(f));
}

// What is still in the way of a step, in a few words for the line under its button; null when ready.
export function stepHint(model, step) {
  if (stepReady(model, step)) return null;
  const f = STEP_FIELDS[step].find((k) => model.errors[k] || model.missing.includes(k));
  if (model.errors[f]) return 'Fix the line marked above to go on.';
  if (f === 'anthropicKey') return 'Paste your Anthropic key to go on.';
  if (f === 'openaiKey') return 'Paste your OpenAI key to go on.';
  if (f === 'name') return 'Type your name to go on.';
  return 'Type your time zone to go on.';
}
