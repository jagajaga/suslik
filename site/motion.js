// SPDX-License-Identifier: AGPL-3.0-only
// The page's motion, all of it optional: without this script, or with reduced motion, every element is simply
// there. Everything animates transform and opacity only; reads (getBoundingClientRect) and writes (style) are
// split into one animation frame each; observers stop watching what has played, and the floating showcase
// pauses off screen.
const root = document.documentElement;

// The lens: Chromium can bend the backdrop through the page's SVG filter (#liquid-lens); elsewhere the glass is
// look.css's blur only. Added here, not in look.css, which the setup page shares and which loads no url().
if (/\b(?:Chrome|HeadlessChrome)\//.test(navigator.userAgent) && CSS.supports('backdrop-filter', 'url(#liquid-lens)')) {
  root.classList.add('refract');
  const lens = document.createElement('style');
  lens.textContent = 'html.liquid.refract .card, html.liquid.refract .glass:not(.frost) { backdrop-filter: url(#liquid-lens) blur(5px) saturate(200%); }';
  document.head.append(lens);
}

if (!matchMedia('(prefers-reduced-motion: reduce)').matches) {
  root.classList.add('motion');

  // Reveal on scroll, staggered among siblings.
  const REVEAL = '.kicker, .band-title, .band-lede, .band-foot, .proof li, .hub, .duo > *, .memory > *, .asks > li, '
    + '.auto > *, .jobs li, .also li, .arch > svg, .arch > ol, .arch > ul, .ideas li, .compare-card, .compare tbody tr, .how li, #start, .page > .card';
  const seen = new IntersectionObserver((entries) => {
    for (const e of entries) if (e.isIntersecting) { e.target.classList.add('in'); seen.unobserve(e.target); }
  }, { rootMargin: '0px 0px -10% 0px' });
  const order = new Map();
  for (const el of document.querySelectorAll(REVEAL)) {
    const n = order.get(el.parentElement) ?? 0;
    order.set(el.parentElement, n + 1);
    el.classList.add('reveal');
    el.style.transitionDelay = `${Math.min(n, 10) * 70}ms`;
    seen.observe(el);
  }

  // The example answers write themselves in, word by word, once their card is in view.
  for (const a of document.querySelectorAll('.ask .a')) {
    const words = a.textContent.split(/(\s+)/);
    a.textContent = '';
    let i = 0;
    for (const w of words) {
      if (/^\s+$/.test(w)) { a.append(w); continue; }
      const s = document.createElement('span');
      s.className = 'w'; s.textContent = w; s.style.transitionDelay = `${450 + i++ * 45}ms`;
      a.append(s);
    }
    a.closest('.ask').classList.add('typing');
  }

  // The sources flow in to their place on the ring, from further out.
  for (const li of document.querySelectorAll('.hub-sources li')) {
    const x = parseFloat(li.style.left) - 50, y = parseFloat(li.style.top) - 50;
    li.style.setProperty('--dx', `${x * 1.6}px`);
    li.style.setProperty('--dy', `${y * 1.6}px`);
  }

  // The pointer: a card lifts and tilts toward it, its highlight follows. Only with a real pointer.
  if (matchMedia('(hover: hover) and (pointer: fine)').matches) {
    let frame = 0, target = null, px = 0, py = 0;
    const paint = () => {
      frame = 0;
      if (!target) return;
      const r = target.getBoundingClientRect();
      const fx = (px - r.left) / r.width, fy = (py - r.top) / r.height;
      target.style.setProperty('--mx', `${(fx * 100).toFixed(1)}%`);
      target.style.setProperty('--my', `${(fy * 100).toFixed(1)}%`);
      if (!target.classList.contains('button')) {
        target.style.transform = `perspective(900px) translateY(-4px) rotateX(${((0.5 - fy) * 4).toFixed(2)}deg) rotateY(${((fx - 0.5) * 5).toFixed(2)}deg)`;
      }
    };
    const TILT = '.ask, .option, .tile, .button';
    document.addEventListener('pointermove', (ev) => {
      const t = ev.target.closest(TILT);
      if (target && target !== t) { target.style.transform = ''; }
      target = t; px = ev.clientX; py = ev.clientY;
      if (t && !frame) frame = requestAnimationFrame(paint);
    }, { passive: true });
    document.addEventListener('pointerleave', () => { if (target) target.style.transform = ''; target = null; });
  }

  // The showcase: the Mac and the phone drift apart a little as the page scrolls, and float while on screen.
  const show = document.querySelector('.showcase');
  if (show) {
    const mac = show.querySelector('.showcase-mac'), phone = show.querySelector('.showcase-phone');
    let on = false, frame = 0;
    new IntersectionObserver(([e]) => { on = e.isIntersecting; show.classList.toggle('live', on); }).observe(show);
    const paint = () => {
      frame = 0;
      const r = show.getBoundingClientRect();
      const p = Math.max(-1, Math.min(1, (r.top + r.height / 2 - innerHeight / 2) / innerHeight));
      mac.style.transform = `translate3d(0, ${(p * 18).toFixed(1)}px, 0)`;
      phone.style.transform = `translate3d(0, ${(p * -42).toFixed(1)}px, 0)`;
    };
    addEventListener('scroll', () => { if (on && !frame) frame = requestAnimationFrame(paint); }, { passive: true });
    paint();
  }
}
