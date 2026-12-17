// SPDX-License-Identifier: AGPL-3.0-only
// The page's background: coaurora (vendored at setup/vendor/coaurora, pinned in its VERSION), the same aurora
// the setup page draws, in daylight. For the light look (<html class="light">) coaurora's `light` inverts the
// picture, turns its hue back and saturates it, before its dither: the floor becomes near-white and each curtain
// a pale tint of its own hue, and the dither is the last thing done to the colour (a CSS filter on the canvas,
// after it, brought bands back). Without WebGL it falls back to its Canvas 2D path; without this script the page
// keeps look.css's still, dithered aurora.
import { aurora } from './coaurora/index.js';

const daylight = document.documentElement.classList.contains('light');
aurora(document.body, {
  hue: [105, 185],       // after the turn: mint, green and a touch of teal
  thickness: 0.75,
  brightness: 0.95,      // pale: the glass and dark text over it stay readable
  speed: 0.6,
  tilt: -16,
  floor: '#050605',      // before the turn: near-white after it
  light: daylight,
  saturate: daylight ? 1.6 : 1,   // with light: done in coaurora's shader, before the dither
  reducedMotion: 'auto', // one still frame for reduced motion
  resolutionCap: 4.2e6 * 1.12 * 1.12,
});
