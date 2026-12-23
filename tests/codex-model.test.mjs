// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { PassThrough } from 'node:stream';
import { mkdtempSync, mkdirSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { checkModel, checkToolHost } from '../openclaw/bin/codex-model.mjs';

const model = 'gpt-6.3-astra';
const profile = { provider: 'openai', type: 'oauth', accountId: 'test', access: 'test' };
function client (type, data) {
  const stdout = new PassThrough();
  return { stdout, stdin: { write (line) {
    const { method, id } = JSON.parse(line);
    if (!id) return;
    const result = method === 'account/read' ? { account: { type } } : { data };
    stdout.write(JSON.stringify({ id, result }) + '\n');
  } } };
}

test('the subscription must advertise the exact visible model', async () => {
  assert(await checkModel(client('chatgpt', [{ id: model }]), profile, model));
  assert(!await checkModel(client('chatgpt', [{ id: 'gpt-6.1-terra' }]), profile, model));
  assert(!await checkModel(client('chatgpt', [{ id: model, hidden: true }]), profile, model));
  assert(!await checkModel(client('apiKey', [{ id: model }]), profile, model));
  assert(!await checkModel(client('chatgpt', [{ id: model }]), { ...profile, type: 'api_key' }, model));
});

test('tool host must run alongside the selected binary, including via the npm launcher', (t) => {
  const root = mkdtempSync(join(tmpdir(), 'suslik-codex-'));
  t.after(() => rmSync(root, { force: true, recursive: true }));
  assert.equal(checkToolHost(join(root, 'missing')), false);
  const pkg = join(root, 'node_modules', '@openai', 'codex-linux-' + process.arch);
  const target = process.arch === 'arm64' ? 'aarch64' : 'x86_64';
  const bin = join(pkg, 'vendor', target + '-unknown-linux-musl', 'bin');
  mkdirSync(bin, { recursive: true });
  writeFileSync(join(pkg, 'package.json'), '{}');
  const native = join(bin, 'codex');
  writeFileSync(native, '');
  writeFileSync(join(root, 'codex.js'), '');
  const shim = join(root, 'codex');
  symlinkSync(join(root, 'codex.js'), shim);
  const helper = join(bin, 'codex-code-mode-host');
  for (const command of [native, shim]) {
    assert.equal(checkToolHost(command), false);
    writeFileSync(helper, '#!/bin/sh\nexit 1\n', { mode: 0o700 });
    assert.equal(checkToolHost(command), false);
    writeFileSync(helper, '#!/bin/sh\ntest "$1" = "--help"\n');
    assert.equal(checkToolHost(command), true);
    rmSync(helper);
  }
});
