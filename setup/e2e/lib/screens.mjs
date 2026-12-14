// SPDX-License-Identifier: AGPL-3.0-only
// The pictures of a page as a person scrolling sees it: one per screen, at the screen's own height, the live
// background (coaurora's canvas, fixed) drawn for that screen. visual.spec.mjs's shoot() takes them.
//
// Never a viewport grown to the page's height: the background is then drawn for a screen no person has, and its GPU
// cost grows with the height. Software GL took about 30 CPU seconds a frame at 768x5185 (services-open), and the
// picture waited behind two of them, past the test's 2 minutes on a loaded CI box (14 Dec 2026).

// Where the next picture's screen starts, after one at `top`: a screen further down, the last one at the bottom (it
// overlaps the one before it when the page is not a whole number of screens long); null at the bottom. `bottom` is
// the page's furthest scroll position as it is now (a page can grow or shrink while it is pictured).
export function nextScreenTop(top, screenHeight, bottom) {
  if (!(screenHeight > 0)) throw new Error(`a screen height of ${screenHeight}`);
  return top >= bottom ? null : Math.min(top + screenHeight, bottom);
}

// A page of one screen keeps its picture's name; a longer one's are <name>-s01, <name>-s02, ... from the top (two
// digits, so they sort in order: -s10 after -s09, not before -s2).
export function screenName(name, n, count) {
  return count === 1 ? name : `${name}-s${String(n).padStart(2, '0')}`;
}

// What is wrong with taking a picture now: a viewport taller than the screen the test set, with the live background
// on the page. null when nothing is.
export function tallViewportProblem(viewportHeight, screenHeight, liveBackground) {
  if (liveBackground && viewportHeight > screenHeight) {
    return `the viewport is ${viewportHeight} px tall, the screen ${screenHeight}: the live background would be drawn ` +
      'for a screen no person has (take a picture per screen instead)';
  }
  return null;
}

// The labelled controls of a picture that are not painted: a box whose middle (4 px in from its edge) holds no ink,
// its luminance all within `spread` levels (the 1st to the 99th percentile). A button with its label has dark ink on a
// light fill or the reverse (over 200 levels apart; the faint ink of a disabled one, over 100); a button the capture
// took before it painted is its blurred backdrop alone (8 levels: the Gmail Connect on services-open at 1920, 14 Dec).
// `img` is decodePng's ({ width, height, rgba }); `boxes` [{ name, x, y, width, height }] in the picture's pixels.
export function unpaintedControls(img, boxes, spread = 40) {
  const out = [];
  for (const b of boxes) {
    const x0 = Math.max(0, Math.ceil(b.x + 4)), x1 = Math.min(img.width, Math.floor(b.x + b.width - 4));
    const y0 = Math.max(0, Math.ceil(b.y + 4)), y1 = Math.min(img.height, Math.floor(b.y + b.height - 4));
    if (x1 - x0 < 4 || y1 - y0 < 4) continue;
    const lum = [];
    for (let y = y0; y < y1; y++) {
      for (let x = x0; x < x1; x++) {
        const i = (y * img.width + x) * 4;
        lum.push(0.2126 * img.rgba[i] + 0.7152 * img.rgba[i + 1] + 0.0722 * img.rgba[i + 2]);
      }
    }
    lum.sort((a, c) => a - c);
    const lo = lum[Math.floor(lum.length * 0.01)], hi = lum[Math.ceil(lum.length * 0.99) - 1];
    if (hi - lo < spread) out.push(`${b.name}: no ink in its box (${Math.round(hi - lo)} levels)`);
  }
  return out;
}
