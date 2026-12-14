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

// A page of one screen keeps its picture's name; a longer one's are <name>-s1, <name>-s2, ... from the top.
export function screenName(name, n, count) {
  return count === 1 ? name : `${name}-s${n}`;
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
