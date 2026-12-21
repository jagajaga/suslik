// SPDX-License-Identifier: AGPL-3.0-only
// A script or the style lost on the way (a phone that changed network while the page loaded) is asked for again: the
// page's scripts by a reload, for a browser may remember a failed module as long as the page stands, and the style by
// itself. Three times, then no more: the line in index.html says to reload. The count is in history.state, which a
// reload keeps and app.js clears once it runs. A reload keeps the address, and the invite in it.
"use strict";
(() => {
  const PAUSES_MS = [300, 900, 2000];
  const tries = Number.isInteger(history.state?.tries) ? history.state.tries : 0;
  let due = false;                  // one reload for a load: lib.js lost fails app.js, which imports it, as well
  let styles = 0;
  addEventListener("error", ({ target }) => {
    if (target instanceof HTMLLinkElement && styles < PAUSES_MS.length) {
      setTimeout(() => target.replaceWith(target.cloneNode()), PAUSES_MS[styles++]);
    } else if (target instanceof HTMLScriptElement && !due && tries < PAUSES_MS.length) {
      due = true;
      setTimeout(() => {
        history.replaceState({ tries: tries + 1 }, "");
        location.reload();
      }, PAUSES_MS[tries]);
    }
  }, true);
})();
