// SPDX-License-Identifier: AGPL-3.0-only
// The first card: what Suslik is, what you need before you start (so nobody is stuck halfway), and
// one question, where it should run. Picking a way starts its steps.
import { block, card, para } from './ui.js';
import { optionButton } from './steps.js';

export const HERO_KEY_NEEDED = 'An AI for it to think with: a Claude Pro or Max subscription, or a paid API key from Anthropic or OpenAI.';

// What to have at hand, in the order it is asked for.
export const HERO_NEEDS = [
  { text: HERO_KEY_NEEDED, testid: 'hero-key-needed' },
  { text: 'For a server in the cloud: an account at Hetzner or DigitalOcean with a payment card. The server costs them a few euros a month.' },
  { text: 'A few minutes of questions, then about 10 minutes of installing, while you connect your services. Keep this tab open.' },
];

export const HERO_PATHS = [
  { id: 'cloud', label: 'In the cloud, set up for you', tag: 'Recommended', hint: 'This page makes a small server for you at Hetzner or DigitalOcean.', meta: 'A few euros a month to the provider', testid: 'path-cloud' },
  { id: 'linux', label: 'On my own Linux server', hint: 'You have a Linux machine with a public IP address. You run one command on it.', meta: 'No extra cost', testid: 'path-linux' },
  { id: 'mac', label: 'On my Mac', hint: 'A Mac with macOS 26 that stays on. The Mac app sets it up.', meta: 'No extra cost', testid: 'path-mac' },
];

function needs() {
  const list = document.createElement('ul');
  list.className = 'needs';
  for (const n of HERO_NEEDS) {
    const li = document.createElement('li');
    li.textContent = n.text;
    if (n.testid) li.setAttribute('data-testid', n.testid);
    list.append(li);
  }
  return block('needs-box', [para('You\'ll need', 'needs-title'), list]);
}

// onChoose('cloud' | 'linux' | 'mac')
export function renderHero(onChoose) {
  const question = document.createElement('h2');
  question.textContent = 'Where should Suslik run?';
  return card('Set up Suslik', [
    para('A private assistant on a server of your own. Five short steps in the cloud, six on your own Linux machine; this page tells you what to do at each one.'),
    needs(),
    question,
    block('option-list paths', HERO_PATHS.map((p) => optionButton(p, () => onChoose(p.id)))),
  ], { level: 1 });
}
