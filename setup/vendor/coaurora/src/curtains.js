// The curtains coalgebra in JS — the same math the shader runs, for the CPU
// fallback (cpu.js). Pure: (Coord, time) -> Colour.

export const hash = (n) => {
  const v = Math.sin(n * 127.1 + 311.7) * 43758.5453;
  return v - Math.floor(v);
};

// HSL -> RGB, all channels in [0,1].
export const hslRGB = (h, s, l) => {
  const ch = (n) => {
    const k = (n + h * 12) % 12;
    return l - s * Math.min(l, 1 - l) * Math.max(-1, Math.min(k - 3, 9 - k, 1));
  };
  return [ch(0), ch(8), ch(4)];
};

// light : Colour -> Colour, for a light page: the CSS filter invert(1) hue-rotate(180deg) saturate(s), each
// step clamped to [0, 1] as CSS clamps it. The floor turns near-white and each curtain a pale tint of its own
// hue. The same steps as the compose shader's light() (shaders.js), which runs them before the dither.
const LUMA = [0.213, 0.715, 0.072];                     // the luminance weights of CSS hue-rotate and saturate
const clamp01 = (v) => Math.min(1, Math.max(0, v));
const luma = (c) => LUMA[0] * c[0] + LUMA[1] * c[1] + LUMA[2] * c[2];
export const lighten = (c, s) => {
  const inv = c.map((v) => 1 - clamp01(v));             // invert(1)
  const l = luma(inv), turned = inv.map((v) => clamp01(2 * l - v));   // hue-rotate(180deg) is 2 luma - c
  const m = luma(turned);
  return turned.map((v) => clamp01(m + s * (v - m)));   // saturate(s): away from the grey of the same luma
};

// curtains : Store Coord _ -> Colour   (evaluated at one position `uv`)
export function curtainAt(uv, T, opts, hueC, hueA) {
  const N = opts.curtains;
  const col = [opts._floor[0], opts._floor[1], opts._floor[2]];
  for (let i = 0; i < N; i++) {
    const fi = i / (N - 1), d = hash(i + 0.3);
    const bx = -0.05 + 1.10 * fi + 0.05 * (hash(i * 1.7) - 0.5);
    const am = (0.028 + 0.03 * hash(i * 2.3)) * (0.6 + 0.4 * Math.sin(T * 0.5 + fi * 3));
    const fr = (0.35 + 0.5 * hash(i * 0.7)) * 6.2831853, ph = T * 0.6 + hash(i * 3.1) * 6.2831853;
    const r = (0.0112 + 0.0308 * d) * opts.thickness;
    const cx = bx + am * Math.sin(uv[1] * fr + ph) + am * 0.22 * Math.sin(uv[1] * fr * 1.7 - T * 0.7 + fi * 3.1);
    const gauss = Math.exp(-(uv[0] - cx) * (uv[0] - cx) / (2 * r * r));
    const fold = 0.5 + 0.5 * Math.sin(uv[1] * 7 - T * 1.3 + fi * 4);
    const a = (0.11 + 0.17 * d) * (0.3 + 0.7 * fold * fold) * gauss * opts.brightness;
    const rgb = hslRGB((hueC + hueA * Math.sin(T * 0.35 + fi * 2 + uv[1] * 2.5)) / 360, 0.9, 0.6);
    col[0] += rgb[0] * a; col[1] += rgb[1] * a; col[2] += rgb[2] * a;
  }
  return col;
}
