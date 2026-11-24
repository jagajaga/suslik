// SPDX-License-Identifier: AGPL-3.0-only
// The AI step and the owner fields: what is asked, what is refused. Pure; rendering is elsewhere.
export const AI_WARNING = "Subscription sign-in is not an officially supported way for other apps to use these plans, may stop working without notice and counts against the plan's limits. API keys are the dependable choice.";
export const AI_GRAPH_OFF_LINE = 'Memory graph stays off without an Anthropic or OpenAI API key.';
export const AI_LIMIT_NOTE = "Set the same limit in the provider's console; Suslik warns you before it is reached.";
export const AI_CHOICES = [
  { id: 'anthropic-key', label: 'Anthropic API key', subscription: false },
  { id: 'openai-key', label: 'OpenAI API key', subscription: false },
  { id: 'claude-subscription', label: 'Sign in with Claude (Pro/Max)', subscription: true },
  // Not offered at launch (the gate still accepts the value): aiVisibleChoices leaves it out.
  { id: 'chatgpt-subscription', label: 'Sign in with ChatGPT (Plus/Pro)', subscription: true, offered: false },
];
export const AI_DEFAULT_CHOICE = 'anthropic-key';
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
    graphOffLine: askOpenaiOptional && openaiKey === '' ? AI_GRAPH_OFF_LINE : null,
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
