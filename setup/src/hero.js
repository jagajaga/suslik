// SPDX-License-Identifier: AGPL-3.0-only
// The first card: what Suslik is, and the three ways to get a server.
import { block, button, card, para } from './ui.js';

export const HERO_KEY_NEEDED = 'You need a paid API key from Anthropic or OpenAI, or a Claude Pro or Max subscription that you sign in with here.';

// onChoose('cloud' | 'linux' | 'mac')
export function renderHero(onChoose) {
  return card('Set up Suslik', [
    para('A private assistant on a server of your own. This page prepares it in a few minutes.'),
    keyNeeded(),
    block('choices paths', [
      button('Create a server for me', () => onChoose('cloud'), { testid: 'path-cloud' }),
      button('I have a Linux server', () => onChoose('linux'), { testid: 'path-linux', kind: 'quiet' }),
      button('Use my Mac', () => onChoose('mac'), { testid: 'path-mac', kind: 'quiet' }),
    ]),
  ], { level: 1 });
}

function keyNeeded() {
  const p = para(HERO_KEY_NEEDED);
  p.setAttribute('data-testid', 'hero-key-needed');
  return p;
}
