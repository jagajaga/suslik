// SPDX-License-Identifier: AGPL-3.0-only
// Pixels of a screenshot: PNG in and out (8-bit RGB/RGBA, not interlaced: what browsers write),
// the 8x contrast stretch around the background's floor colour, and a banding measure.
import { crc32, deflateSync, inflateSync } from 'node:zlib';

const SIGNATURE = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);

// The page's floor colour (--backdrop, coaurora's floor): #030503.
export const FLOOR = [3, 5, 3];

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

/** Each channel's distance from the floor colour, times `factor`, clamped: banding a few levels
 *  deep in a dark gradient becomes visible steps. */
export function stretch(rgba, factor = 8, floor = FLOOR) {
  const out = new Uint8Array(rgba.length);
  for (let i = 0; i < rgba.length; i += 4) {
    for (let c = 0; c < 3; c++) out[i + c] = Math.max(0, Math.min(255, (rgba[i + c] - floor[c]) * factor));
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
    const s = (c) => Math.max(0, Math.min(255, (rgba[i + c] - FLOOR[c]) * 8));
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
