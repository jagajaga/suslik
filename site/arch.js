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
    if (!id) return;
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
    // a phone's sheet covers the lower part of the screen: keep what was tapped above it
    const top = el.getBoundingClientRect().top, sheet = panel.getBoundingClientRect().top;
    if (matchMedia('(max-width: 62rem)').matches && (top > sheet - 64 || top < 72)) scrollBy({ top: top - Math.min(sheet / 2, 160), behavior: 'smooth' });
  };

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
