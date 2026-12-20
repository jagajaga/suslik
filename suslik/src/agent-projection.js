// SPDX-License-Identifier: AGPL-3.0-only

// Keep only bounded numeric data from the private worker. A group is one
// independent frame. Its angle and scale need not match the agent's sketch.
export function projection (model) {
  const valid = n => Number.isFinite(n) && Math.abs(n) < 1000;
  const point = p => Array.isArray(p) && p.length === 2 && p.every(valid);
  const { walls, cameras } = model ?? {};
  if (!Array.isArray(walls) || !walls.length || walls.length > 16 ||
      !Array.isArray(cameras) || cameras.length < 2 || cameras.length > 16 ||
      !cameras.every(c => c && [c.x, c.y, c.dx, c.dy].every(valid) && typeof c.photo === 'string' && /^(?!00)\d\d\.jpg$/.test(c.photo)) ||
      !walls.every(w => w && point(w.a) && point(w.b) && Array.isArray(w.views) && w.views.length <= cameras.length &&
        w.views.every(name => cameras.some(c => c.photo === name)))) return null;
  const number = name => Number(name.slice(0, 2));
  return {
    cameras: cameras.map(({ x, y, dx, dy, photo }) => ({ x, y, dx, dy, index: number(photo) })),
    walls: walls.map(({ a, b, views }) => ({ a, b, views: views.map(number) })),
  };
}

export function plot (group) {
  const { walls, cameras } = group;
  const points = [...walls.flatMap(w => [w.a, w.b]), ...cameras.map(c => [c.x, c.y])];
  const bounds = [0, 1].map(i => {
    const values = points.map(p => p[i]);
    return [Math.min(...values), Math.max(...values)];
  });
  const [width, height] = bounds.map(([lo, hi]) => hi - lo);
  const scale = 460 / Math.max(width, height, 0.001);
  const coord = p => p.map((v, i) => Math.round((v - bounds[i][0]) * scale) + 32).join(' ');
  const lines = walls.map(w => `<path data-views="${w.views.join(' ')}" d="M${coord(w.a)}L${coord(w.b)}"/>`).join('');
  const arrows = cameras.map(c => `<path data-camera="${c.index}" transform="translate(${coord([c.x,c.y])}) rotate(${Math.atan2(c.dy, c.dx) * 180/Math.PI})" d="M16 0L-10 -10L-6 0L-10 10Z"/>`).join('');
  const options = cameras.map(c => `<option value="${c.index}">Photo ${c.index}</option>`).join('');
  return `<figure class="evidence"><label>Camera angle <select><option value="">All photos</option>${options}</select></label>
<svg role="img" aria-label="Possible surfaces and camera directions" viewBox="0 0 ${Math.ceil(width*scale)+64} ${Math.ceil(height*scale)+64}">${lines}${arrows}</svg>
<figcaption>Arrows show camera directions. Lines show possible walls or furniture. Select a photo to highlight its contribution.</figcaption></figure>`;
}
