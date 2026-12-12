// SPDX-License-Identifier: AGPL-3.0-only
// "How it works": a box or a line of the architecture opens one shared panel with its details (the hidden
// .ax-data block site/arch.mjs writes), and the part and what it connects to stand out. Mouse, touch and keyboard:
// Tab to a part, Enter or Space opens it, Esc closes and gives the focus back. Without this script the drawing
// is still all there; only the panel is missing.
const fig = document.querySelector('.arch');
const panel = fig?.querySelector('.ax-panel');
if (fig && panel) {
  const body = panel.querySelector('.ax-panel-body');
  const title = panel.querySelector('#ax-panel-h');
  const kind = panel.querySelector('.ax-panel-head .ax-p-kind');
  const data = new Map([...fig.querySelectorAll('.ax-data > [data-ax]')].map((n) => [n.dataset.ax, n]));
  let opener = null;

  const mark = (id) => {
    for (const n of fig.querySelectorAll('.ax-on, .ax-near')) n.classList.remove('ax-on', 'ax-near');
    fig.classList.toggle('ax-focus', Boolean(id));
    if (!id) { const svg = fig.querySelector('.arch-svg'); if (svg) svg.style.translate = svg.style.scale = ''; return; }
    const parts = fig.querySelectorAll(`.ax-hit[data-ax="${id}"], .ax-row[data-ax="${id}"]`);
    for (const n of parts) n.classList.add('ax-on');
    const near = (parts[0]?.dataset.near ?? '').split(' ').filter(Boolean);
    for (const other of near) for (const n of fig.querySelectorAll(`.ax-hit[data-ax="${other}"], .ax-row[data-ax="${other}"]`)) n.classList.add('ax-near');
  };

  const open = (el) => {
    const src = data.get(el.dataset.ax);
    if (!src) return;
    opener = el;
    const h = src.querySelector('h3');
    title.innerHTML = h.innerHTML;
    title.className = h.className;
    kind.textContent = src.querySelector('.ax-p-kind').textContent;
    body.replaceChildren(...[...src.children].filter((n) => n !== h && !n.classList.contains('ax-p-kind')).map((n) => n.cloneNode(true)));
    panel.hidden = false;
    mark(el.dataset.ax);
    title.focus({ preventScroll: true });
    place(true);
  };

  const narrow = matchMedia('(max-width: 62rem)');
  // Wide: the panel goes on the side that covers the fewest of the highlighted boxes. Narrow: the sheet covers the
  // lower part of the screen and the nav floats over the top, so the tapped row is scrolled to the middle of what is
  // left between them.
  const place = (scroll) => {
    if (panel.hidden || !opener) return;
    if (narrow.matches) {
      if (!scroll) return;
      const nav = document.querySelector('.nav')?.getBoundingClientRect().bottom ?? 0;
      const sheet = panel.getBoundingClientRect().top;
      // keep in view, between the nav and the sheet, as much as fits of: the row's group title, the row, the rows it
      // connects to
      const r = opener.getBoundingClientRect();
      const t = opener.closest('.ax-layer')?.querySelector('.ax-layer-title')?.getBoundingClientRect();
      const near = [...fig.querySelectorAll('.ax-row.ax-near')].map((n) => n.getBoundingClientRect());
      const span = (rs) => [Math.min(...rs.map((q) => q.top)), Math.max(...rs.map((q) => q.bottom))];
      const room = [nav + 12, sheet - 12];
      const [top, bottom] = [[t, r, ...near], [r, ...near], [t, r], [r]].filter((rs) => rs.every(Boolean)).map(span)
        .find(([a, b]) => b - a <= room[1] - room[0]) ?? [r.top, r.top + room[1] - room[0]];
      const by = top < room[0] ? top - room[0] : bottom > room[1] ? bottom - room[1] : 0;
      if (by) scrollBy({ top: by, behavior: 'smooth' });
      return;
    }
    const svg = fig.querySelector('.arch-svg');
    svg.style.translate = svg.style.scale = '';
    const w = panel.getBoundingClientRect().width, vw = document.documentElement.clientWidth;
    const lit = [...fig.querySelectorAll('.ax-hit.ax-on, .ax-hit.ax-near')].filter((n) => !n.dataset.ax.startsWith('e-'))
      .map((n) => n.getBoundingClientRect());
    const covered = (a, b) => lit.reduce((sum, r) => sum + Math.max(0, Math.min(b, r.right) - Math.max(a, r.left)), 0);
    const left = covered(0, w + 12), right = covered(vw - w - 12, vw);
    const side = left < right ? 'left' : 'right';
    panel.dataset.side = side;
    if (Math.min(left, right) === 0) return;
    // the part's neighbours span the whole width: fit the drawing into the room beside the panel while it is open
    const [a, b] = side === 'left' ? [w + 24, vw - 12] : [12, vw - w - 24];
    const box = svg.getBoundingClientRect(), k = Math.min(1, (b - a) / box.width);
    svg.style.translate = `${a - box.left}px 0`;
    svg.style.scale = String(k);
  };
  addEventListener('resize', () => place(false));

  const close = () => {
    if (panel.hidden) return;
    panel.hidden = true;
    mark(null);
    if (opener?.isConnected) opener.focus({ preventScroll: true });
    opener = null;
  };

  fig.addEventListener('click', (ev) => {
    const el = ev.target.closest('.ax-hit, .ax-row');
    if (el) { open(el); return; }
    if (!panel.contains(ev.target)) close();
  });
  fig.addEventListener('keydown', (ev) => {
    const el = ev.target.closest('.ax-hit');
    if (el && (ev.key === 'Enter' || ev.key === ' ')) { ev.preventDefault(); open(el); }
  });
  panel.querySelector('.ax-close').addEventListener('click', close);
  document.addEventListener('keydown', (ev) => { if (ev.key === 'Escape') close(); });
  // a click anywhere else on the page closes it too
  document.addEventListener('click', (ev) => { if (!fig.contains(ev.target)) close(); });
}
