// SPDX-License-Identifier: AGPL-3.0-only
// Builds the setup page as one self-contained HTML file with a hash-pinned CSP.
//   node setup/build.mjs [--release vX.Y.Z --setup-sha256 HEX --setup-url URL] [--prerelease]
//                        [--out FILE] [--gate-dir DIR] [--commit SHA]
import { createHash } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, relative, resolve, sep } from 'node:path';
import { check as checkNetwork } from './check-network.mjs';

const here = import.meta.dirname;
const fail = (msg) => { throw new Error(msg); };
const sha256b64 = (text) => createHash('sha256').update(text, 'utf8').digest('base64');

function parseArgs(argv) {
  const flags = new Set(['--prerelease', '--allow-dirty']);
  const values = new Set(['--release', '--setup-sha256', '--setup-url', '--out', '--gate-dir', '--commit']);
  const args = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (flags.has(a)) args[a.slice(2)] = true;
    else if (values.has(a)) { if (i + 1 >= argv.length) fail(`${a} needs a value`); args[a.slice(2)] = argv[++i]; }
    else fail(`unknown argument ${a}`);
  }
  return args;
}

// --- bundling -------------------------------------------------------------------------------

const IMPORT = /^import \{ ([\w$]+(?:, [\w$]+)*) \} from '(\.\.?\/[^']+)';$/;
const EXPORT = /^export (function|const|class|async function) /;
const TOP_NAME = /^(?:async\s+)?(?:function\*?|const|let|var|class)\s+([\w$]+)/;

// True when a declaration line has a comma outside brackets and strings, or ends in one.
function hasTopLevelComma(line) {
  let depth = 0, quote = null;
  for (let i = 0; i < line.length; i++) {
    const c = line[i];
    if (quote) { if (c === '\\') i++; else if (c === quote) quote = null; continue; }
    if (c === '"' || c === "'" || c === '`') quote = c;
    else if ('([{'.includes(c)) depth++;
    else if (')]}'.includes(c)) depth--;
    else if (c === ',' && depth === 0) return true;
  }
  return false;
}

function parseModule(file) {
  const rel = relative(here, file);
  const out = [], imports = [], exports = new Set(), names = new Map();
  readFileSync(file, 'utf8').split('\n').forEach((line, i) => {
    const where = `${rel}:${i + 1}`;
    if (/^import\b/.test(line)) {
      const m = IMPORT.exec(line);
      if (!m) fail(`${where}: unsupported import (only "import { a, b } from './x.js';" on one line): ${line}`);
      imports.push({ names: m[1].split(', '), from: resolve(dirname(file), m[2]), where });
      return;
    }
    if (line === 'export default aurora;') return;
    if (/^export\b/.test(line)) {
      const m = EXPORT.exec(line);
      if (!m) fail(`${where}: unsupported export (only top-level export function/const/class): ${line}`);
      line = line.slice('export '.length);
      const n = TOP_NAME.exec(line);
      if (n) exports.add(n[1]);
    }
    const n = TOP_NAME.exec(line);
    if (n) names.set(n[1], where);
    if (rel.startsWith(`src${sep}`) && /^(?:const|let|var)\b/.test(line)) {
      if (/^(?:const|let|var)\s*[{[]/.test(line)) fail(`${where}: destructuring top-level declarations are not allowed: ${line}`);
      if (hasTopLevelComma(line)) fail(`${where}: one declarator per top-level declaration: ${line}`);
    }
    out.push(line);
  });
  return { file, rel, text: out.join('\n'), imports, exports, names };
}

// A bundle that does not parse (a redeclared name, say) must fail the build, not the page.
function syntaxCheck(text) {
  const dir = mkdtempSync(join(tmpdir(), 'setup-bundle-'));
  try {
    writeFileSync(join(dir, 'bundle.mjs'), text);
    execFileSync(process.execPath, ['--check', join(dir, 'bundle.mjs')], { stdio: 'pipe' });
  } catch (e) {
    fail(`the bundle does not parse:\n${String(e.stderr ?? e.message).split('\n').slice(0, 6).join('\n')}`);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

// Modules that exist only in prerelease builds. They are never imported by other modules:
// a prerelease build adds them as extra entries, a release build fails if anything imports one.
export const PRERELEASE_ONLY = ['src/prerelease.js'];

// The trusted host: always bundled and evaluated before every other module (vendor included), so
// it captures what it needs and locks the page down first. Only its own imports run before it, and
// they must be these (reviewed, side-effect-free) modules.
export const FIRST = 'src/gate-host.js';
export const BEFORE_FIRST = ['src/wire.js'];

export function bundle(entry, { prerelease = false } = {}) {
  const only = new Set(PRERELEASE_ONLY.map((p) => join(here, p)));
  const mods = new Map(), order = [], stack = [];
  const visit = (file) => {
    if (stack.includes(file)) fail(`import cycle: ${[...stack, file].map((f) => relative(here, f)).join(' -> ')}`);
    if (mods.has(file)) return;
    if (!existsSync(file)) fail(`missing module ${relative(here, file)}`);
    const inSrc = file.startsWith(join(here, 'src') + sep), inVendor = file.startsWith(join(here, 'vendor') + sep);
    const sharedChoices = file === resolve(here, '../suslik/assets/choice-list.js');
    if (!inSrc && !inVendor && !sharedChoices) fail(`${relative(here, file)}: modules may only come from src/ or vendor/`);
    const mod = parseModule(file);
    mods.set(file, mod);
    stack.push(file);
    for (const imp of mod.imports) {
      if (!prerelease && only.has(imp.from)) fail(`${imp.where}: ${relative(here, imp.from)} is prerelease-only and cannot be imported by a release build`);
      visit(imp.from);
    }
    stack.pop();
    order.push(mod);
  };
  const first = join(here, FIRST);
  visit(first);
  const before = order.slice(0, -1).map((m) => m.rel);
  if (before.join() !== BEFORE_FIRST.join()) fail(`${FIRST} may import only ${BEFORE_FIRST.join(', ')}, got ${before.join(', ') || 'nothing'}`);
  visit(entry);
  if (prerelease) for (const f of only) if (existsSync(f)) visit(f);
  for (const mod of order) {
    for (const imp of mod.imports) {
      const dep = mods.get(imp.from);
      for (const n of imp.names) if (!dep.exports.has(n)) fail(`${imp.where}: ${dep.rel} does not export ${n}`);
    }
  }
  const violations = checkNetwork(order.map((m) => m.file), here);
  if (violations.length) fail(`network lint failed:\n${violations.join('\n')}`);
  const seen = new Map();
  for (const mod of order) {
    for (const [name, where] of mod.names) {
      if (seen.has(name)) fail(`duplicate top-level name ${name}: ${seen.get(name)} and ${where}`);
      seen.set(name, where);
    }
  }
  // Each module runs in its own function scope, so its private names are not page globals: a
  // later module reaches only what an earlier one exports, through a frozen record.
  const scope = (m) => `__mod_${m.rel.replace(/[^A-Za-z0-9]/g, '_')}`;
  const wrap = (m) => [
    `// ${m.rel}`,
    `const ${scope(m)} = (() => {`,
    ...m.imports.map((imp) => `const { ${imp.names.join(', ')} } = ${scope(mods.get(imp.from))};`),
    m.text,
    `return __freeze({ __proto__: null, ${[...m.exports].join(', ')} });`,
    '})();',
  ].join('\n');
  const text = ['const __freeze = Object.freeze;', ...order.map(wrap)].join('\n');
  syntaxCheck(text);
  return text;
}

// --- page -----------------------------------------------------------------------------------

// The figure beside the card: a WebP inlined as a data: URI (img-src allows data: only), so the
// page stays one file and showing it makes no request.
// The look and the figure are the server's too (its pairing landing page), so they live with it,
// in the one directory its image is built from.
export const MASCOT = '../suslik/assets/mascot.webp';
export const LOOK = '../suslik/assets/look.css';
function mascotDataUri(path) {
  if (!existsSync(path)) fail(`missing ${relative(here, path)}`);
  const bytes = readFileSync(path);
  if (bytes.length < 12 || bytes.toString('latin1', 0, 4) !== 'RIFF' || bytes.toString('latin1', 8, 12) !== 'WEBP') fail(`${relative(here, path)} is not a WebP image`);
  return `data:image/webp;base64,${bytes.toString('base64')}`;
}

function gitStamp(args) {
  if (args.commit) {
    if (!/^[0-9a-f]{40}$/.test(args.commit)) fail(`--commit must be 40 hex digits, got ${args.commit}`);
    return { sha: args.commit, dirty: false };
  }
  const git = (...a) => execFileSync('git', ['-C', here, ...a], { encoding: 'utf8' });
  const sha = git('rev-parse', 'HEAD').trim();
  const dirty = git('status', '--porcelain').trim() !== '';
  return { sha, dirty };
}

export function build(argv) {
  const args = parseArgs(argv);
  const release = args.release ?? null;
  if (release !== null) {
    if (!/^v\d+\.\d+\.\d+([-+][\w.-]+)?$/.test(release)) fail(`--release must look like v1.2.3, got ${release}`);
    if (!/^[0-9a-f]{64}$/.test(args['setup-sha256'] ?? '')) fail('--release needs --setup-sha256 (64 hex digits)');
    if (!/^https:\/\/\S+$/.test(args['setup-url'] ?? '')) fail('--release needs --setup-url (an https URL)');
  } else if (args['setup-sha256'] || args['setup-url']) fail('--setup-sha256 and --setup-url need --release');
  // The token field and the token in the answers (src/prerelease.js) are for testers of a pre-release
  // only: a full release (vX.Y.Z, no suffix) can never be built with them, nor can a build with no release.
  if (args.prerelease && !/^v\d+\.\d+\.\d+-[\w.-]+$/.test(release ?? '')) {
    fail(`--prerelease needs a pre-release version (--release vX.Y.Z-suffix), got ${release ?? 'none'}`);
  }

  const gateDir = resolve(args['gate-dir'] ?? join(here, 'gate/.lake/build'));
  const wasmPath = join(gateDir, 'gate.wasm'), cspPath = join(gateDir, 'connect-src.txt');
  for (const p of [wasmPath, cspPath]) if (!existsSync(p)) fail(`missing ${p} (build the gate first: setup/gate/wasm/build.sh)`);
  const wasm = readFileSync(wasmPath);
  if (wasm.length < 8 || !wasm.subarray(0, 8).equals(Buffer.from([0, 0x61, 0x73, 0x6d, 1, 0, 0, 0]))) fail(`${wasmPath} is not a WebAssembly module`);
  const connectSrc = readFileSync(cspPath, 'utf8').trim();
  if (!/^connect-src [^;\n"']+$/.test(connectSrc)) fail(`${cspPath} is not a connect-src directive: ${connectSrc}`);

  const script = bundle(join(here, 'src/main.js'), { prerelease: Boolean(args.prerelease) });
  if (/<\/script/i.test(script)) fail('the bundled script contains </script');
  // The look both of Suslik's pages share (suslik/assets/look.css), then this page's own layout.
  const style = readFileSync(join(here, LOOK), 'utf8') + readFileSync(join(here, 'style.css'), 'utf8');
  if (/<\/style/i.test(style)) fail('style.css or look.css contains </style');
  const mascot = mascotDataUri(join(here, MASCOT));

  const csp = [
    "default-src 'none'",
    `script-src 'sha256-${sha256b64(script)}' 'wasm-unsafe-eval'`,
    `style-src 'sha256-${sha256b64(style)}'`,
    'img-src data:',
    connectSrc,
    "base-uri 'none'",
    "form-action 'none'",
    "require-trusted-types-for 'script'",
    "trusted-types 'none'",
  ].join('; ');

  const { sha, dirty } = gitStamp(args);
  // A page people download says the commit it is built from, and nothing else: never "+dirty". A release build comes
  // from a clean tree (or names its commit, as release-draft.yml does); --allow-dirty is for the tests' own test
  // releases (v0.0.0-test, a pre-release form) built in a working tree, never for a release.
  if (release !== null && /dirty/i.test(release)) fail(`--release must not say dirty, got ${release}`);
  if (release !== null && dirty) {
    if (!args['allow-dirty']) fail('a release page is built from a clean commit: commit your changes first, or name the commit with --commit');
    if (!/-/.test(release)) fail(`--allow-dirty is for test builds, never for a release (${release})`);
  }
  const stamp = `Built from <a href="https://github.com/jagajaga/suslik/tree/${sha}">${sha.slice(0, 12)}${dirty ? '+dirty' : ''}</a>`;
  const info = {
    release,
    prerelease: Boolean(args.prerelease),
    setupSha256: args['setup-sha256'] ?? null,
    setupUrl: args['setup-url'] ?? null,
    commit: sha,
    dirty,
  };
  const banner = release === null
    ? '<div class="banner" id="dev-banner">Development build: creating a server and the Linux command are disabled.</div>\n'
    : '';
  const parts = {
    CSP: csp, STYLE: style, SCRIPT: script, STAMP: stamp, BANNER: banner,
    BUILD_INFO: JSON.stringify(info).replaceAll('<', '\\u003c'),
    WASM: wasm.toString('base64'), MASCOT: mascot,
  };
  // One pass, so a replaced value is never scanned for further placeholders.
  const html = readFileSync(join(here, 'index.html'), 'utf8')
    .replace(/\{\{([A-Z_]+)\}\}/g, (_, k) => parts[k] ?? fail(`index.html: unknown placeholder {{${k}}}`));

  if (release !== null && !args['allow-dirty'] && html.includes('+dirty')) fail('the release page says +dirty');
  const out = resolve(args.out ?? join(here, 'dist/suslik-setup.html'));
  mkdirSync(dirname(out), { recursive: true });
  writeFileSync(out, html);
  return out;
}

if (process.argv[1] && resolve(process.argv[1]) === import.meta.filename) {
  try {
    console.log(build(process.argv.slice(2)));
  } catch (e) {
    console.error(`build: ${e.message}`);
    process.exit(1);
  }
}
