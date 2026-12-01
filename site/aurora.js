// SPDX-License-Identifier: AGPL-3.0-only
// The page's background: coaurora (vendored at setup/vendor/coaurora, pinned in its VERSION), the same aurora
// the setup page draws, in daylight. coaurora adds its curtains onto a dark floor and has no light mode, so
// it draws the dark aurora and site/style.css turns it into a light one (invert, then hue back): the floor
// becomes near-white and each curtain a pale tint of its own hue. Its dithering stays. Without WebGL it falls
// back to its Canvas 2D path; without this script the page keeps look.css's still, dithered aurora.
import { aurora } from './coaurora/index.js';

aurora(document.body, {
  hue: [105, 185],       // after the turn: mint, green and a touch of teal
  thickness: 0.75,
  brightness: 0.95,      // pale: the glass and dark text over it stay readable
  speed: 0.6,
  tilt: -16,
  floor: '#050605',
  reducedMotion: 'auto', // one still frame for reduced motion
  resolutionCap: 4.2e6 * 1.12 * 1.12,
});
