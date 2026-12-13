// SPDX-License-Identifier: AGPL-3.0-only
// The Claude sign-in box, shown last before Create (cloud) or before the command (Linux) when the AI is a Claude
// subscription: open Claude's page, authorize, paste the code back. The rules are signin.js's; this draws them.
import { cleanSignin, newSignin, signinProblem } from './signin.js';
import { anchor } from './links.js';
import { block, field, message, para } from './ui.js';

// An authorization code lives only minutes: one older than this when the server is made is asked for again.
export const SIGNIN_FRESH_MS = 8 * 60 * 1000;

export const SIGNIN_STEPS = [
  'Click Sign in with Claude. A Claude page opens in a new tab: sign in with the account you pay for, and click Authorize.',
  'Claude shows a code. Copy all of it (it has a # in the middle) and paste it below.',
];
export const SIGNIN_WHY = 'Now, so setup can run to the end without you: your server uses it the moment it starts.';

// deps: { store: { signin(), setSignin(v) } (vault.js), onChange(), now? }. Returns
// { element, ready(), payloadSignin() (the sign-in with its pasted code, or null), refresh() }.
export function renderSigninStep(deps) {
  const now = deps.now ?? Date.now;
  let signin = cleanSignin(deps.store.signin());
  let pastedAt = signin && signin.code && typeof deps.store.signin()?.pastedAt === 'number' ? deps.store.signin().pastedAt : 0;
  const slot = block('field-error', []);
  const linkSlot = block('signin-link', []);
  const title = document.createElement('h3');
  title.textContent = 'Sign in with Claude';
  const list = document.createElement('ol');
  list.className = 'click-path';
  for (const s of SIGNIN_STEPS) {
    const li = document.createElement('li');
    li.textContent = s;
    list.append(li);
  }
  const input = field({ label: 'The code Claude shows', testid: 'signin-early-code', secret: true, value: signin?.code ?? '',
    onInput: (v) => { pasted(v); } });
  const element = block('needs-box signin-early', [title, para(SIGNIN_WHY, 'note'), list, linkSlot, input, slot]);
  element.setAttribute('data-testid', 'signin-early');

  const save = () => deps.store.setSignin(signin ? { ...signin, pastedAt } : null);
  const fresh = () => Boolean(signin && signin.code) && now() - pastedAt < SIGNIN_FRESH_MS;

  async function start() {
    signin = { ...(await newSignin()), code: '' };
    pastedAt = 0;
    save();
    draw();
  }

  function pasted(text) {
    const t = text.trim();
    const problem = t === '' ? null : signinProblem(t, signin);
    signin = signin ? { ...signin, code: problem === null ? t : '' } : null;
    pastedAt = problem === null && t !== '' ? now() : 0;
    save();
    slot.replaceChildren(...(problem ? [message(problem, 'error')] : t !== '' ? [message('Signed in. Your server uses this as soon as it starts.', 'ok')] : []));
    if (deps.onChange) deps.onChange();
  }

  function draw() {
    const link = signin ? anchor('Sign in with Claude', signin.url) : null;
    if (link) {
      link.className = 'button open-site';
      link.setAttribute('data-testid', 'signin-early-open');
    }
    linkSlot.replaceChildren(...(link ? [link] : [message('Preparing the sign-in…', 'info')]));
    // An old code is asked for again: Claude would refuse it by the time the server starts.
    if (signin && signin.code && !fresh()) {
      slot.replaceChildren(message('That code is a few minutes old now. Sign in once more and paste the new code.', 'warn'));
    }
    if (deps.onChange) deps.onChange();
  }

  if (signin === null) start(); else draw();

  return {
    element,
    ready: () => fresh(),
    // What the gate sends to the server (signin.js signinPayload takes it), once the server first answers.
    payloadSignin: () => (fresh() ? signin : null),
    refresh: draw,
    // A new sign-in from scratch (the server could not redeem the code: the fallback asks on the progress card instead).
    reset: () => { deps.store.setSignin(null); return start(); },
  };
}
