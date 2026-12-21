// SPDX-License-Identifier: AGPL-3.0-only
// What a designer would catch on a screen of the asker page, measured in the browser (layout is real here, so these
// are real positions): sideways scroll, anything outside the viewport or clipped by its box, a button whose text
// wraps, a tap target under 44 px, more than one solid button, more than one card with the "now" ring, a class the
// stylesheet does not define, an inline style, a gradient (it would band), text under 4.5:1 contrast, and a card
// whose padding is uneven. One component per kind of thing: a class nobody defined is a one-off, and is refused.
// Returns what it found, [] when nothing.
export async function looks(page) {
  return page.evaluate(() => {
    const bad = [];
    const root = document.querySelector("main");
    const vw = document.documentElement.clientWidth;
    const what = (e) => `<${e.tagName.toLowerCase()}${e.id ? `#${e.id}` : ""}${e.className && typeof e.className ===
      "string" ? `.${e.className.trim().split(/\s+/).join(".")}` : ""}> "${(e.textContent || "").trim().slice(0, 32)}"`;
    if (document.scrollingElement.scrollWidth > vw) bad.push(`scrolls sideways: ${document.scrollingElement.scrollWidth} > ${vw}`);
    // the classes the stylesheet defines
    const defined = new Set();
    const walk = (rule) => {
      if (rule.selectorText) for (const m of rule.selectorText.matchAll(/\.([\w-]+)/g)) defined.add(m[1]);
      if (rule.cssRules) for (const c of rule.cssRules) walk(c);
    };
    for (const sh of document.styleSheets) for (const r of sh.cssRules) walk(r);
    for (const e of document.querySelectorAll("body *")) {
      for (const c of e.classList) if (!defined.has(c)) bad.push(`class .${c} is not in the stylesheet: ${what(e)}`);
      // (an empty attribute is the test browser's own, left by a screenshot; the page's CSP blocks inline style anyway)
      if (e.getAttribute("style")?.trim()) bad.push(`inline style: ${what(e)}`);
    }
    const shown = [...root.querySelectorAll("*")].filter((e) => e.checkVisibility({ visibilityProperty: true }));
    for (const e of [document.body, root, ...shown]) {
      for (const pseudo of [null, "::before", "::after"]) {
        if (/gradient/.test(getComputedStyle(e, pseudo).backgroundImage)) bad.push(`a gradient: ${what(e)} ${pseudo || ""}`);
      }
    }
    for (const e of shown) {
      const cs = getComputedStyle(e);
      if ((cs.overflowX !== "visible" || e.tagName === "BUTTON") && e.tagName !== "TEXTAREA" &&
          e.scrollWidth > e.clientWidth + 1) bad.push(`clipped: ${what(e)} ${e.scrollWidth} > ${e.clientWidth}`);
      const r = e.getBoundingClientRect();
      if (r.width && (r.right > vw + 0.5 || r.left < -0.5)) bad.push(`outside the viewport: ${what(e)}`);
    }
    // buttons: one line, 44 px tall at least; one solid button on a screen
    const buttons = shown.filter((e) => e.tagName === "BUTTON");
    for (const b of buttons) {
      const r = b.getBoundingClientRect();
      const range = document.createRange();
      range.selectNodeContents(b);
      const lines = new Set([...range.getClientRects()].filter((x) => x.width).map((x) => Math.round(x.top))).size;
      if (lines > 1) bad.push(`button wraps: ${what(b)}`);
      if (r.height < 44) bad.push(`tap target ${r.height.toFixed(0)} px: ${what(b)}`);
      const range2 = document.createRange();
      range2.selectNodeContents(b);
      const t = range2.getBoundingClientRect();
      if (t.width && (t.left < r.left - 0.5 || t.right > r.right + 0.5)) bad.push(`button text outside it: ${what(b)}`);
    }
    const solid = buttons.filter((b) => !b.classList.contains("quiet") && !b.classList.contains("link"));
    if (solid.length > 1) bad.push(`${solid.length} solid buttons: ${solid.map((b) => b.textContent.trim()).join(", ")}`);
    const now = shown.filter((e) => e.matches(".card.now"));
    if (now.length > 1) bad.push(`${now.length} cards with the "now" ring`);
    // cards: as much room above what they show as below
    for (const card of shown.filter((e) => e.matches(".card"))) {
      const box = card.getBoundingClientRect();
      const cs = getComputedStyle(card);
      const kids = [...card.querySelectorAll("*")].filter((e) => e.checkVisibility()).map((e) => e.getBoundingClientRect())
        .filter((r) => r.width > 0 && r.height > 0);
      if (!kids.length) continue;
      const above = Math.min(...kids.map((r) => r.top)) - box.top - parseFloat(cs.borderTopWidth);
      const below = box.bottom - parseFloat(cs.borderBottomWidth) - Math.max(...kids.map((r) => r.bottom));
      if (Math.abs(above - below) > 0.5) bad.push(`uneven card: ${above.toFixed(1)} above, ${below.toFixed(1)} below: ${what(card)}`);
    }
    // contrast of every text run against what is painted behind it
    const lum = (c) => {
      const [r, g, b] = c.match(/[\d.]+/g).slice(0, 3).map(Number).map((v) => v / 255)
        .map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
      return 0.2126 * r + 0.7152 * g + 0.0722 * b;
    };
    const bgOf = (e) => {
      for (let n = e; n; n = n.parentElement) {
        const c = getComputedStyle(n).backgroundColor;
        if (c && !/rgba\(.*, 0\)$/.test(c) && c !== "transparent") return c;
      }
      return getComputedStyle(document.documentElement).backgroundColor;
    };
    for (const e of shown) {
      if (![...e.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim())) continue;
      const a = lum(getComputedStyle(e).color), b = lum(bgOf(e));
      const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
      if (ratio < 4.5) bad.push(`contrast ${ratio.toFixed(2)}: ${what(e)}`);
    }
    return [...new Set(bad)];
  });
}
