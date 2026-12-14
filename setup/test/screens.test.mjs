// SPDX-License-Identifier: AGPL-3.0-only
// The setup page's pictures are taken one per screen at the screen's own height (e2e/lib/screens.mjs).
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { nextScreenTop, screenName, tallViewportProblem } from '../e2e/lib/screens.mjs';

test('a page is pictured screen by screen, from the top to the bottom', () => {
  const tops = (bottom, screen) => {
    const out = [0];
    for (let t = nextScreenTop(0, screen, bottom); t !== null; t = nextScreenTop(t, screen, bottom)) out.push(t);
    return out;
  };
  assert.deepEqual(tops(0, 900), [0]);                                        // one screen
  assert.deepEqual(tops(1800, 900), [0, 900, 1800]);
  assert.deepEqual(tops(4161, 1024), [0, 1024, 2048, 3072, 4096, 4161]);      // the last at the bottom
  for (const [bottom, screen] of [[4161, 1024], [1, 900], [7024, 780]]) {
    const t = tops(bottom, screen);
    // every pixel of the page is in a picture (no step longer than a screen), and the last one is at the bottom
    assert.equal(t.at(-1), bottom);
    for (let i = 1; i < t.length; i++) assert.ok(t[i] - t[i - 1] > 0 && t[i] - t[i - 1] <= screen);
  }
  assert.throws(() => nextScreenTop(0, 0, 900));
});

test('a one-screen page keeps its name, a longer one numbers its screens', () => {
  assert.equal(screenName('cloud-768', 1, 1), 'cloud-768');
  assert.equal(screenName('cloud-768', 2, 3), 'cloud-768-s2');
});

test('a viewport taller than the screen is refused while the live background is on the page', () => {
  assert.equal(tallViewportProblem(1024, 1024, true), null);
  assert.equal(tallViewportProblem(5185, 1024, false), null);       // no live background: nothing drawn for it
  assert.match(tallViewportProblem(5185, 1024, true), /5185 px tall, the screen 1024/);
});

// shoot() itself: it pictures screen by screen, checks the viewport before every picture, and never grows it.
test('the visual suite pictures screens and never grows the viewport', () => {
  const spec = readFileSync(new URL('../e2e/visual.spec.mjs', import.meta.url), 'utf8');
  const shoot = spec.slice(spec.indexOf('async function shoot('), spec.indexOf('\n}\n', spec.indexOf('async function shoot(')));
  assert.ok(shoot.length > 100, 'shoot() is in the visual suite');
  assert.match(shoot, /nextScreenTop\(/);
  assert.match(shoot, /tallViewportProblem\(/);
  assert.doesNotMatch(shoot, /setViewportSize|fullPage/);
});
