// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { execFileSync, spawnSync } from 'node:child_process';
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, before, test } from 'node:test';

const setupDir = join(import.meta.dirname, '..');
// The look and the mascot are the server's too (its pairing page): they live in suslik/assets.
const assetsDir = join(setupDir, '../suslik/assets');
const work = mkdtempSync(join(tmpdir(), 'setup-build-'));
after(() => rmSync(work, { recursive: true, force: true }));

const lakeOnPath = spawnSync('lake', ['--version'], { stdio: 'ignore' }).status === 0;
const liveCsp = () => execFileSync('lake', ['exe', 'gate-csp'], { cwd: join(setupDir, 'gate'), encoding: 'utf8' }).trim();

const gateDir = join(work, 'gate');
let csp = '';
before(() => {
  // A minimal valid module, and the connect-src line the gate itself prints.
  mkdirSync(gateDir);
  writeFileSync(gateDir + '/gate.wasm', Buffer.from([0, 0x61, 0x73, 0x6d, 1, 0, 0, 0]));
  const built = join(setupDir, 'gate/.lake/build/connect-src.txt');
  const line = lakeOnPath ? liveCsp() : existsSync(built) ? readFileSync(built, 'utf8').trim() : null;
  assert.ok(line, 'need `lake` on PATH or setup/gate/.lake/build/connect-src.txt');
  writeFileSync(gateDir + '/connect-src.txt', line + '\n');
  csp = line;
});

const run = (script, extra, env = {}) => spawnSync('node', [script, '--gate-dir', gateDir, '--commit', 'a'.repeat(40), ...extra], { encoding: 'utf8', env: { ...process.env, ...env } });
const buildTo = (name, extra = []) => {
  const out = join(work, name);
  const r = run(join(setupDir, 'build.mjs'), ['--out', out, ...extra]);
  assert.equal(r.status, 0, r.stderr);
  return readFileSync(out, 'utf8');
};
const metaCsp = (html) => /<meta http-equiv="Content-Security-Policy" content="([^"]*)">/.exec(html)[1];
const sha = (text) => `'sha256-${createHash('sha256').update(text, 'utf8').digest('base64')}'`;

test('csp connect-src equals gate-csp output', () => {
  const policy = metaCsp(buildTo('a.html'));
  const connect = policy.split('; ').filter((d) => d.startsWith('connect-src'));
  assert.deepEqual(connect, [csp]);
  assert.equal(connect[0], 'connect-src https://api.hetzner.cloud https://api.hetzner.com https://api.digitalocean.com https://api.anthropic.com https://api.openai.com https://api.elevenlabs.io https://api.deepseek.com https://api.fireflies.ai https://ntfy.sh https://*.sslip.io https://*.nip.io');
  assert.equal(readFileSync(gateDir + '/connect-src.txt', 'utf8').trim(), csp);
  if (lakeOnPath) assert.equal(connect[0], liveCsp());
});

test('the policy has exactly the planned directives in order', () => {
  const names = metaCsp(buildTo('a.html')).split('; ').map((d) => d.split(' ')[0]);
  assert.deepEqual(names, ['default-src', 'script-src', 'style-src', 'img-src', 'connect-src', 'base-uri', 'form-action', 'require-trusted-types-for', 'trusted-types']);
  assert.ok(!metaCsp(buildTo('a.html')).includes("'unsafe-eval'"));
  assert.ok(!metaCsp(buildTo('a.html')).includes("'unsafe-inline'"));
});

test('every inline script and style is pinned by hash', () => {
  const html = buildTo('a.html');
  const policy = metaCsp(html);
  const executable = [...html.matchAll(/<script(?![^>]*type="(?:application\/json|application\/octet-stream)")[^>]*>([\s\S]*?)<\/script>/g)];
  const styles = [...html.matchAll(/<style[^>]*>([\s\S]*?)<\/style>/g)];
  assert.equal(executable.length, 1);
  assert.equal(styles.length, 1);
  for (const [, body] of executable) assert.ok(policy.includes(`script-src ${sha(body)} `), 'script hash missing');
  for (const [, body] of styles) assert.ok(policy.includes(`style-src ${sha(body)};`), 'style hash missing');
  assert.ok(!/\sstyle="/.test(html) && !/\son\w+="/.test(html), 'inline style/event attributes are not allowed by the policy');
});

test('no external URL loads anything', () => {
  const html = buildTo('a.html');
  assert.ok(!/<link\b/i.test(html));
  assert.ok(!/<script\b[^>]*\bsrc=/i.test(html));
  for (const m of html.matchAll(/<(\w+)\b[^>]*\b(?:src|href|action|poster|data)\s*=\s*"([^"]*)"/gi)) {
    // The one image is inline: a data: URI, which img-src data: allows and which makes no request.
    if (m[1].toLowerCase() === 'img' && m[2].startsWith('data:image/webp;base64,')) continue;
    assert.equal(m[1].toLowerCase(), 'a', `${m[1]} points at ${m[2].slice(0, 80)}`);
  }
  assert.ok(!/url\(\s*['"]?(?!data:)/.test(html) && !/@import/.test(html));
});

test('the page stamps the commit and links to it', () => {
  const html = buildTo('a.html');
  assert.ok(html.includes(`Built from <a href="https://github.com/jagajaga/suslik/tree/${'a'.repeat(40)}">${'a'.repeat(12)}</a>`));
});

test('the git stamp is the real HEAD and marks a dirty tree', () => {
  const out = join(work, 'real.html');
  const r = spawnSync('node', [join(setupDir, 'build.mjs'), '--gate-dir', gateDir, '--out', out], { encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
  const head = execFileSync('git', ['-C', setupDir, 'rev-parse', 'HEAD'], { encoding: 'utf8' }).trim();
  const dirty = execFileSync('git', ['-C', setupDir, 'status', '--porcelain'], { encoding: 'utf8' }).trim() !== '';
  assert.ok(readFileSync(out, 'utf8').includes(`>${head.slice(0, 12)}${dirty ? '+dirty' : ''}</a>`));
});

test('two builds are byte-identical', () => {
  assert.equal(buildTo('one.html'), buildTo('two.html'));
});

test('a dev build shows the banner and a release build does not', () => {
  assert.ok(buildTo('dev.html').includes('id="dev-banner"'));
  const rel = buildTo('rel.html', ['--release', 'v1.2.3-rc.1', '--setup-sha256', 'b'.repeat(64), '--setup-url', 'https://example.com/setup.sh', '--prerelease']);
  assert.ok(!rel.includes('id="dev-banner"'));
  const info = JSON.parse(/<script type="application\/json" id="build-info">([^<]*)<\/script>/.exec(rel)[1]);
  assert.deepEqual([info.release, info.prerelease, info.setupSha256], ['v1.2.3-rc.1', true, 'b'.repeat(64)]);
});

test('the wasm is embedded as base64 in a data block', () => {
  const html = buildTo('a.html');
  const b64 = /<script type="application\/octet-stream" id="gate-wasm">([^<]*)<\/script>/.exec(html)[1];
  assert.equal(b64, Buffer.from([0, 0x61, 0x73, 0x6d, 1, 0, 0, 0]).toString('base64'));
});

test('the gate host runs before every module but its own import, even though main.js does not import it', () => {
  const html = buildTo('first.html');
  const script = /<script type="module">([\s\S]*?)<\/script>/.exec(html)[1];
  const modules = [...script.matchAll(/^\/\/ ((?:src|vendor)\/\S+\.js)$/gm)].map((m) => m[1]);
  assert.deepEqual(modules.slice(0, 2), ['src/wire.js', 'src/gate-host.js']);
  assert.ok(modules.some((m) => m.startsWith('vendor/')));
});

test('every module runs in its own scope', () => {
  const html = buildTo('scope.html');
  const script = /<script type="module">([\s\S]*?)<\/script>/.exec(html)[1];
  const modules = [...script.matchAll(/^\/\/ ((?:src|vendor)\/\S+\.js)$/gm)].map((m) => m[1]);
  for (const m of modules) assert.ok(script.includes(`// ${m}\nconst __mod_${m.replace(/[^A-Za-z0-9]/g, '_')} = (() => {`), m);
});

test('the gate host may import only wire.js', () => {
  const root = sourceCopy('hostimport');
  writeFileSync(join(root, 'src/other.js'), 'export const k = 1;\n');
  const host = join(root, 'src/gate-host.js');
  writeFileSync(host, readFileSync(host, 'utf8').replace(/^(import .*)$/m, "$1\nimport { k } from './other.js';"));
  const r = run(join(root, 'build.mjs'), ['--out', join(work, 'hostimport.html')]);
  assert.equal(r.status, 1);
  assert.match(r.stderr, /src\/gate-host\.js may import only src\/wire\.js/);
});

test('a build without the gate host fails', () => {
  const root = sourceCopy('nohost');
  rmSync(join(root, 'src/gate-host.js'));
  const r = run(join(root, 'build.mjs'), ['--out', join(work, 'nohost.html')]);
  assert.equal(r.status, 1);
  assert.match(r.stderr, /missing module src\/gate-host\.js/);
});

test('a missing gate artefact fails clearly, naming the file', () => {
  const empty = join(work, 'empty');
  mkdirSync(empty);
  const r = spawnSync('node', [join(setupDir, 'build.mjs'), '--gate-dir', empty, '--out', join(work, 'x.html')], { encoding: 'utf8' });
  assert.equal(r.status, 1);
  assert.ok(r.stderr.includes(join(empty, 'gate.wasm')), r.stderr);
});

test('the mascot is the WebP in suslik/assets/, inlined whole, decorative', () => {
  const html = buildTo('a.html');
  const img = [...html.matchAll(/<img\b[^>]*>/g)].map((m) => m[0]);
  assert.equal(img.length, 1);
  const src = /\ssrc="data:image\/webp;base64,([A-Za-z0-9+/=]+)"/.exec(img[0]);
  assert.ok(src, 'the image is a data:image/webp URI');
  assert.ok(Buffer.from(src[1], 'base64').equals(readFileSync(join(assetsDir, 'mascot.webp'))));
  assert.match(img[0], /\salt=""/);
  assert.match(img[0], /\saria-hidden="true"/);
  // Small enough to inline: the page is one file every visitor downloads whole.
  assert.ok(readFileSync(join(assetsDir, 'mascot.webp')).length < 60 * 1024);
  assert.match(metaCsp(html), /; img-src data:;/);
});

// THE look (look.test.mjs): the page's one style is suslik/assets/look.css, then its own layout.
test("the page's style is the shared look, then style.css", () => {
  const style = /<style>([\s\S]*?)<\/style>/.exec(buildTo('a.html'))[1];
  assert.equal(style, readFileSync(join(assetsDir, 'look.css'), 'utf8') + readFileSync(join(setupDir, 'style.css'), 'utf8'));
});

test('a mascot that is not a WebP fails the build', () => {
  const root = sourceCopy('notwebp');
  writeFileSync(join(root, '../suslik/assets/mascot.webp'), Buffer.from('\x89PNG\r\n\x1a\n0000', 'latin1'));
  const r = run(join(root, 'build.mjs'), ['--out', join(work, 'notwebp.html')]);
  assert.equal(r.status, 1);
  assert.match(r.stderr, /assets\/mascot\.webp is not a WebP image/);
});

// A private copy of the sources, for mutating: <name>/setup, and the assets it shares in <name>/suslik/assets.
function sourceCopy(name) {
  const root = join(work, name, 'setup');
  mkdirSync(root, { recursive: true });
  for (const f of ['build.mjs', 'check-network.mjs', 'index.html', 'style.css', 'src', 'vendor']) cpSync(join(setupDir, f), join(root, f), { recursive: true });
  cpSync(assetsDir, join(work, name, 'suslik/assets'), { recursive: true });
  return root;
}

test('a duplicate top-level name fails the build', () => {
  const root = sourceCopy('dup');
  writeFileSync(join(root, 'src/other.js'), 'export const hash = 1;\n');
  writeFileSync(join(root, 'src/main.js'), readFileSync(join(root, 'src/main.js'), 'utf8').replace(/^(import .*)$/m, "$1\nimport { hash } from './other.js';"));
  const r = run(join(root, 'build.mjs'), ['--out', join(work, 'dup.html')]);
  assert.equal(r.status, 1);
  assert.match(r.stderr, /duplicate top-level name hash: .*curtains\.js:\d+ and .*other\.js:1/);
});

test('an unsupported import form fails the build, naming file and line', () => {
  const root = sourceCopy('imp');
  writeFileSync(join(root, 'src/other.js'), "import * as x from './main.js';\n");
  writeFileSync(join(root, 'src/main.js'), readFileSync(join(root, 'src/main.js'), 'utf8').replace(/^(import .*)$/m, "$1\nimport { y } from './other.js';"));
  const r = run(join(root, 'build.mjs'), ['--out', join(work, 'imp.html')]);
  assert.equal(r.status, 1);
  assert.match(r.stderr, /src\/other\.js:1: unsupported import/);
});

test('an unsupported export form fails the build, naming file and line', () => {
  const root = sourceCopy('exp');
  writeFileSync(join(root, 'src/other.js'), 'const a = 1;\nexport { a };\n');
  writeFileSync(join(root, 'src/main.js'), readFileSync(join(root, 'src/main.js'), 'utf8').replace(/^(import .*)$/m, "$1\nimport { a } from './other.js';"));
  const r = run(join(root, 'build.mjs'), ['--out', join(work, 'exp.html')]);
  assert.equal(r.status, 1);
  assert.match(r.stderr, /src\/other\.js:2: unsupported export/);
});

test('coaurora is built with dither on', () => {
  const main = readFileSync(join(setupDir, 'src/main.js'), 'utf8');
  const call = /aurora\(([^;]*)\);/.exec(main);
  assert.ok(call, 'main.js calls aurora(...)');
  assert.ok(!/dither\s*:\s*false/.test(call[1]));
  assert.match(readFileSync(join(setupDir, 'vendor/coaurora/src/index.js'), 'utf8'), /dither: true,/);
});

test('vendored coaurora matches the pinned commit', () => {
  const dir = join(setupDir, 'vendor/coaurora');
  const [head, ...files] = readFileSync(join(dir, 'VERSION'), 'utf8').trim().split('\n');
  assert.equal(head, '0.2.0 00ef89a76960b290e6731b3c0d5f379880467495');
  assert.equal(files.length, 7);
  for (const line of files) {
    const [hash, path] = line.split(/\s+/);
    assert.equal(createHash('sha256').update(readFileSync(join(dir, path))).digest('hex'), hash, path);
  }
});

// Replace main.js's first import line with itself plus a new import and write the new module.
function withModule(name, file, source) {
  const root = sourceCopy(name);
  mkdirSync(join(root, file, '..'), { recursive: true });
  writeFileSync(join(root, file), source);
  const main = join(root, 'src/main.js');
  writeFileSync(main, readFileSync(main, 'utf8').replace(/^(import .*)$/m, `$1\nimport { k } from '${file.startsWith('src/') ? './' + file.slice(4) : '../' + file}';`));
  return root;
}
const buildIn = (root, name) => run(join(root, 'build.mjs'), ['--out', join(work, name)]);

test('an import that resolves outside src/ and vendor/ fails the build', () => {
  const root = withModule('out', 'outside/evil.js', 'export const k = 1;\n');
  const r = buildIn(root, 'out.html');
  assert.equal(r.status, 1);
  assert.match(r.stderr, /outside\/evil\.js: modules may only come from src\/ or vendor\//);
});

test('the build fails on a network-lint violation in any bundled module', () => {
  const root = withModule('lint', 'src/extra.js', "export const k = 1;\nfetch('https://e.sslip.io');\n");
  const r = buildIn(root, 'lint.html');
  assert.equal(r.status, 1);
  assert.match(r.stderr, /extra\.js:2: fetch/);
});

test('a multi-declarator top-level declaration fails the build', () => {
  const root = withModule('multi', 'src/other.js', 'export const k = 1, dup = 2;\n');
  const r = buildIn(root, 'multi.html');
  assert.equal(r.status, 1);
  assert.match(r.stderr, /other\.js:1: one declarator per top-level declaration/);
});

test('a destructuring top-level declaration fails the build', () => {
  const root = withModule('destr', 'src/other.js', 'export const k = 1;\nconst { dup } = { dup: 1 };\n');
  const r = buildIn(root, 'destr.html');
  assert.equal(r.status, 1);
  assert.match(r.stderr, /other\.js:2: destructuring top-level declarations/);
});

test('a bundle that does not parse fails the build', () => {
  const root = withModule('syn', 'src/other.js', 'export const k = (;\n');
  const r = buildIn(root, 'syn.html');
  assert.equal(r.status, 1);
  assert.match(r.stderr, /the bundle does not parse/);
});

test('--commit must be 40 hex digits', () => {
  const r = spawnSync('node', [join(setupDir, 'build.mjs'), '--gate-dir', gateDir, '--commit', 'abc', '--out', join(work, 'c.html')], { encoding: 'utf8' });
  assert.equal(r.status, 1);
  assert.match(r.stderr, /--commit must be 40 hex digits/);
});

test('a prerelease-only module is bundled only with --prerelease', () => {
  const root = sourceCopy('pre');
  writeFileSync(join(root, 'src/prerelease.js'), 'export const prereleaseMarker = 1;\n');
  const out = (name, extra) => {
    const r = run(join(root, 'build.mjs'), ['--out', join(work, name), ...extra]);
    assert.equal(r.status, 0, r.stderr);
    return readFileSync(join(work, name), 'utf8');
  };
  assert.ok(!out('pre-rel.html', []).includes('prereleaseMarker'));
  assert.ok(out('pre-pre.html', ['--release', 'v1.2.3-rc.1', '--setup-sha256', 'b'.repeat(64), '--setup-url', 'https://example.com/setup.sh', '--prerelease']).includes('prereleaseMarker'));
});

test('a release build fails when a module imports a prerelease-only module', () => {
  const root = withModule('preimp', 'src/prerelease.js', 'export const k = 1;\n');
  const r = buildIn(root, 'preimp.html');
  assert.equal(r.status, 1);
  assert.match(r.stderr, /src\/prerelease\.js is prerelease-only and cannot be imported/);
});
