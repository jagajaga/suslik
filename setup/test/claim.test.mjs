// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { CLAIM_TEXT, claimUrl, renderClaim } from '../src/claim.js';

test('the claim is the exact sentence and links the proof at the build commit', () => {
  assert.equal(CLAIM_TEXT, 'Your browser lets this page connect only to the Hetzner and DigitalOcean APIs and to addresses of the form <ip>.sslip.io or <ip>.nip.io, which is how your new server is reached. Which key may go to which of those is decided by a gate whose rules are proven in Lean; the rest of the page is built and checked so that it cannot send anything itself.');
  const sha = 'a'.repeat(40);
  assert.equal(claimUrl(sha), `https://github.com/jagajaga/suslik/tree/${sha}/setup/gate`);
  const el = (tag) => ({ tag, attrs: {}, kids: [], setAttribute(k, v) { this.attrs[k] = v; }, append(...k) { this.kids.push(...k); } });
  const p = renderClaim(sha, { createElement: el });
  assert.equal(p.textContent, CLAIM_TEXT + ' ');
  assert.equal(p.attrs['data-testid'], 'claim');
  assert.equal(p.kids[0].href, claimUrl(sha));
  assert.equal(p.kids[0].textContent, 'Read the proof and check it yourself');
});
