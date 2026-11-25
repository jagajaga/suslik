// SPDX-License-Identifier: AGPL-3.0-only
import { aiModel, valueOk } from './ai.js';
import { prereleaseHooks } from './hooks.js';

// The page origin is "null" for a page opened from disk; outside a browser there is none.
function pageOrigin() {
  try {
    return location.origin;
  } catch {
    return 'null';
  }
}

// The events that carry the form into the gate (contract §1: the page sends only these).
// form: { choice, name, tz, anthropicKey, openaiKey, monthlyLimit, importUsd, importPeriod, importShare, cloud, prerelease, downloadToken (pre-release builds) }.
// cloud is true only for the cloud path, the one that writes SETUP_PAGE_ORIGIN into cloud-init.
const ANSWERS_ORIGIN_RE = new RegExp('^https://[a-z0-9.-]+(:\\d+)?$');

export function answerEvents(form) {
  const model = aiModel(form.choice, form);
  if (!model.ready) throw new Error('the form is not ready: ' + [...model.missing, ...Object.keys(model.errors)].join(', '));
  const events = [
    { kind: 'setAnswer', key: 'ownerName', value: form.name },
    { kind: 'setAnswer', key: 'ownerTz', value: form.tz },
    { kind: 'setAnswer', key: 'aiProvider', value: form.choice },
  ];
  if (form.choice === 'anthropic-key') events.push({ kind: 'setSecret', key: 'anthropicKey', value: form.anthropicKey });
  // OPENAI_API_KEY: required for openai-key, optional for Claude's subscription, never asked with an Anthropic key.
  if (form.openaiKey && (form.choice === 'openai-key' || model.asksOpenaiOptional)) events.push({ kind: 'setSecret', key: 'openaiKey', value: form.openaiKey });
  if (model.asksLimit && form.monthlyLimit) events.push({ kind: 'setAnswer', key: 'monthlyLimit', value: form.monthlyLimit });
  // MEMORY_IMPORT_CAP: always sent where the import has a cap, so the server keeps what the page showed
  if (model.memoryImport?.cap) events.push({ kind: 'setAnswer', key: 'importCap', value: model.memoryImport.cap });
  if (form.cloud) {
    const origin = form.origin ?? pageOrigin();
    // Only an https origin can be SETUP_PAGE_ORIGIN; a page opened from disk ("null") or served
    // over plain http (a local copy) leaves it out, and the server keeps the release default.
    const sent = origin !== 'null' && !origin.startsWith('http://');
    if (sent && !ANSWERS_ORIGIN_RE.test(origin)) throw new Error('bad page origin');
    if (sent) events.push({ kind: 'setAnswer', key: 'setupPageOrigin', value: origin });
    if (form.prerelease) {
      const hooks = prereleaseHooks();
      if (hooks === null) throw new Error('this build has no pre-release support');
      events.push(...hooks.answerEvents(form));
    }
  }
  for (const e of events) if (typeof e.value !== 'string' || !valueOk(e.value)) throw new Error('a value cannot go into the answers: ' + e.key);
  return events;
}
