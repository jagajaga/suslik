// SPDX-License-Identifier: AGPL-3.0-only
// Pixels of a screenshot: PNG in and out (8-bit RGB/RGBA, not interlaced: what browsers write),
// the 8x contrast stretch around the background's floor colour, and a banding measure.
import { crc32, deflateSync, inflateSync } from 'node:zlib';

const SIGNATURE = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);

// The page's floor colour: the light look's (look.css :root.light --backdrop, and coaurora's dark floor
// turned light by its `light` option), measured on the page: the commonest colour of the bare
// background, 246..249 in each channel.
export const FLOOR = [247, 249, 247];

/** PNG bytes -> { width, height, rgba } (rgba: Uint8Array, 4 bytes per pixel). */
export function decodePng(png) {
  if (!png.subarray(0, 8).equals(SIGNATURE)) throw new Error('not a PNG');
  let at = 8, width = 0, height = 0, channels = 0;
  const idat = [];
  while (at < png.length) {
    const len = png.readUInt32BE(at);
    const type = png.toString('latin1', at + 4, at + 8);
    const data = png.subarray(at + 8, at + 8 + len);
    if (type === 'IHDR') {
      width = data.readUInt32BE(0);
      height = data.readUInt32BE(4);
      const [depth, colour, , , interlace] = data.subarray(8, 13);
      if (depth !== 8 || interlace !== 0 || (colour !== 2 && colour !== 6)) throw new Error(`unsupported PNG (depth ${depth}, colour ${colour}, interlace ${interlace})`);
      channels = colour === 6 ? 4 : 3;
    } else if (type === 'IDAT') idat.push(data);
    else if (type === 'IEND') break;
    at += 12 + len;
  }
  const raw = inflateSync(Buffer.concat(idat));
  const stride = width * channels;
  const out = new Uint8Array(width * height * 4);
  let prev = new Uint8Array(stride);
  for (let y = 0; y < height; y++) {
    const filter = raw[y * (stride + 1)];
    const line = raw.subarray(y * (stride + 1) + 1, (y + 1) * (stride + 1));
    const cur = new Uint8Array(stride);
    for (let i = 0; i < stride; i++) {
      const a = i >= channels ? cur[i - channels] : 0;
      const b = prev[i];
      const c = i >= channels ? prev[i - channels] : 0;
      let v = line[i];
      if (filter === 1) v += a;
      else if (filter === 2) v += b;
      else if (filter === 3) v += (a + b) >> 1;
      else if (filter === 4) {
        const p = a + b - c, pa = Math.abs(p - a), pb = Math.abs(p - b), pc = Math.abs(p - c);
        v += pa <= pb && pa <= pc ? a : pb <= pc ? b : c;
      }
      cur[i] = v & 255;
    }
    for (let x = 0; x < width; x++) {
      const o = (y * width + x) * 4;
      out[o] = cur[x * channels];
      out[o + 1] = cur[x * channels + 1];
      out[o + 2] = cur[x * channels + 2];
      out[o + 3] = channels === 4 ? cur[x * channels + 3] : 255;
    }
    prev = cur;
  }
  return { width, height, rgba: out };
}

function chunk(type, data) {
  const head = Buffer.alloc(8);
  head.writeUInt32BE(data.length, 0);
  head.write(type, 4, 'latin1');
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(Buffer.concat([head.subarray(4), data])) >>> 0, 0);
  return Buffer.concat([head, data, crc]);
}

/** { width, height, rgba } -> PNG bytes (RGBA, filter 0). */
export function encodePng({ width, height, rgba }) {
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr.set([8, 6, 0, 0, 0], 8);
  const raw = Buffer.alloc(height * (width * 4 + 1));
  for (let y = 0; y < height; y++) raw.set(rgba.subarray(y * width * 4, (y + 1) * width * 4), y * (width * 4 + 1) + 1);
  return Buffer.concat([SIGNATURE, chunk('IHDR', ihdr), chunk('IDAT', deflateSync(raw)), chunk('IEND', Buffer.alloc(0))]);
}

/** Each channel's distance from the floor colour, either way, times `factor`, clamped: banding a few
 *  levels off a pale (or a dark) floor becomes visible steps. */
export function stretch(rgba, factor = 8, floor = FLOOR) {
  const out = new Uint8Array(rgba.length);
  for (let i = 0; i < rgba.length; i += 4) {
    for (let c = 0; c < 3; c++) out[i + c] = Math.min(255, Math.abs(rgba[i + c] - floor[c]) * factor);
    out[i + 3] = 255;
  }
  return out;
}

// The lengths of runs of identical luminance, after the 8x stretch, along the rows (or the
// columns) of `region` ({x, y, width, height} in pixels), sorted.
function flatRuns(rgba, width, height, region, along) {
  const { x, y, width: w, height: h } = region;
  if (x < 0 || y < 0 || w < 2 || h < 2 || x + w > width || y + h > height) throw new Error(`region ${JSON.stringify(region)} is outside ${width}x${height}`);
  const luma = (col, row) => {
    const i = (row * width + col) * 4;
    const s = (c) => Math.min(255, Math.abs(rgba[i + c] - FLOOR[c]) * 8);
    return Math.round(0.2126 * s(0) + 0.7152 * s(1) + 0.0722 * s(2));
  };
  const [lines, length] = along === 'columns' ? [w, h] : [h, w];
  const at = along === 'columns' ? (line, k) => luma(x + line, y + k) : (line, k) => luma(x + k, y + line);
  const runs = [];
  for (let line = 0; line < lines; line++) {
    let last = -1, run = 0;
    for (let k = 0; k < length; k++) {
      const v = at(line, k);
      if (v === last) run++;
      else {
        if (run > 0) runs.push(run);
        last = v;
        run = 1;
      }
    }
    runs.push(run);
  }
  return runs.sort((a, b) => a - b);
}

/** After the 8x stretch, the median length of runs of identical luminance along the rows of
 *  `region` (along: 'rows', or 'columns'). A dithered gradient changes every pixel or two; a
 *  banded one sits on one level for long runs. */
export function medianFlatRun(rgba, width, height, region, along = 'rows') {
  const runs = flatRuns(rgba, width, height, region, along);
  return runs[runs.length >> 1];
}

/** The mean of the same runs: a few long bands move it where the median stays at 1 or 2. */
export function meanFlatRun(rgba, width, height, region, along = 'rows') {
  const runs = flatRuns(rgba, width, height, region, along);
  return runs.reduce((a, b) => a + b, 0) / runs.length;
}

/** How stepped the slow gradients of one channel (0 red, 1 green, 2 blue) are, down the columns. The dither is
 *  averaged away first (7x7 box), so steps it cannot hide, made before it or after it, are what is left: over each
 *  48 px with a rise of 2 to 9 levels, the rises of its six 8 px parts are compared (their second differences, RMS).
 *  A straight or evenly bent gradient gives nearly nothing, a staircase about its step. The mean, in levels. */
export function stairs(rgba, width, height, channel) {
  const R = 3, PART = 8, PARTS = 6, w = width + 1;
  const sum = new Float64Array(w * (height + 1));
  for (let y = 0; y < height; y++) for (let x = 0; x < width; x++) {
    sum[(y + 1) * w + x + 1] = rgba[(y * width + x) * 4 + channel] + sum[y * w + x + 1] + sum[(y + 1) * w + x] - sum[y * w + x];
  }
  const n = (2 * R + 1) ** 2;
  const at = (x, y) => (sum[(y + R + 1) * w + x + R + 1] - sum[(y - R) * w + x + R + 1] - sum[(y + R + 1) * w + x - R] + sum[(y - R) * w + x - R]) / n;
  let total = 0, count = 0;
  for (let x = R; x < width - R; x++) for (let y = R; y + PART * PARTS < height - R; y++) {
    const m = Array.from({ length: PARTS + 1 }, (_, i) => at(x, y + i * PART));
    const rise = Math.abs(m[PARTS] - m[0]);
    if (rise <= 2 || rise >= 9) continue;
    let e = 0;
    for (let i = 0; i + 3 <= PARTS; i++) e += (m[i + 3] - 3 * m[i + 2] + 3 * m[i + 1] - m[i]) ** 2;
    total += Math.sqrt(e / (PARTS - 2));
    count++;
  }
  if (count < width * height / 100) throw new Error(`only ${count} px of slow gradient in ${width}x${height}: is a frame drawn?`);
  return total / count;
}

const lumaOf = (rgba, width, height) => {
  const l = new Float32Array(width * height);
  for (let i = 0; i < l.length; i++) l[i] = 0.2126 * rgba[i * 4] + 0.7152 * rgba[i * 4 + 1] + 0.0722 * rgba[i * 4 + 2];
  return l;
};

/** The hardest edge in a picture of the background: across and down, the luminance step over two pixels
 *  divided by the mean step over the 8 pixels on its steeper side. (Over the 16 pixels across it, as this
 *  was, the change cancels at a curtain's dip or crest: a smooth valley of the light canvas, 2 to 3 levels
 *  a pixel on both sides, read as an edge, 4.0 to 4.3 at 360 px. A step is as sharp to either.) Each step is taken on a 7 px mean across its
 *  direction (down a column for a step across), which takes the dither and the grain out and leaves a
 *  step along it as sharp as it is. A soft gradient, however steep (a narrow curtain at 360 px), changes
 *  about as fast close up as around it: at most 2.1 (measured on the page at 360 to 1920 px, on screen
 *  and full-page). A layer that ends puts its whole step in a pixel or two: 6.4 to 26 (the live canvas's
 *  edge in a full-page capture before look.css faded it). Only steps of 2 levels or more across two
 *  pixels count: nothing smaller shows, even at 8x. Returns { sharpness, at: [x, y] }. */
export function edgeSharpness(rgba, width, height) {
  const l = lumaOf(rgba, width, height);
  const A = 7, h = A >> 1, K = 8, NEAR = 2, FLOOR = 0.25;
  const down = new Float32Array(width * height), along = new Float32Array(width * height);
  for (let y = h; y < height - h; y++) {
    for (let x = h; x < width - h; x++) {
      let a = 0, b = 0;
      for (let k = -h; k <= h; k++) { a += l[(y + k) * width + x]; b += l[y * width + x + k]; }
      down[y * width + x] = a / A;
      along[y * width + x] = b / A;
    }
  }
  let sharpness = 0, at = null;
  for (let y = K + h + 1; y < height - K - h - 1; y++) {
    for (let x = K + h + 1; x < width - K - h - 1; x++) {
      for (const [s, dx, dy] of [[down, 1, 0], [along, 0, 1]]) {
        const near = Math.abs(s[(y + dy) * width + x + dx] - s[(y - dy) * width + x - dx]) / 2;
        if (near < NEAR) continue;
        const here = s[y * width + x];
        const around = Math.max(Math.abs(s[(y + K * dy) * width + x + K * dx] - here), Math.abs(here - s[(y - K * dy) * width + x - K * dx])) / K;
        const r = near / Math.max(around, FLOOR);
        if (r > sharpness) { sharpness = r; at = [x, y]; }
      }
    }
  }
  return { sharpness, at };
}

/** 16x16 blocks of one flat colour: background the dither never reached, so nothing is drawn there
 *  (the dithered aurora and the grain change every pixel or two). Returns how many. */
export function bareBlocks(rgba, width, height, size = 16) {
  let n = 0;
  for (let by = 0; by + size <= height; by += size) {
    for (let bx = 0; bx + size <= width; bx += size) {
      const o = (by * width + bx) * 4;
      let flat = true;
      for (let y = by; y < by + size && flat; y++) {
        for (let x = bx; x < bx + size; x++) {
          const i = (y * width + x) * 4;
          if (rgba[i] !== rgba[o] || rgba[i + 1] !== rgba[o + 1] || rgba[i + 2] !== rgba[o + 2]) { flat = false; break; }
        }
      }
      if (flat) n++;
    }
  }
  return n;
}
