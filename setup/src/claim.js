// SPDX-License-Identifier: AGPL-3.0-only
// The page's promise about the user's keys, verbatim, with a link to the proof and how to re-check it.
import { anchor } from './links.js';

export const CLAIM_TEXT = 'Your keys can go only to your cloud provider, your new server and, to be checked, the service each key is for: the one part of this page that sends anything is a gate whose rules are proven in Lean.';

// The proof and the commands that re-check it: setup/gate at the commit this page was built from.
export function claimUrl(commit) {
  return 'https://github.com/jagajaga/suslik/tree/' + commit + '/setup/gate';
}

export function renderClaim(commit, doc = document) {
  const p = doc.createElement('p');
  p.className = 'claim';
  p.setAttribute('data-testid', 'claim');
  p.textContent = CLAIM_TEXT + ' ';
  const link = anchor('Read the proof and check it yourself', claimUrl(commit), doc);
  if (link) p.append(link);
  return p;
}
