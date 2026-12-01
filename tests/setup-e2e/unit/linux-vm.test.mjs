// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test';
import assert from 'node:assert/strict';
import {startFakeHetzner} from '../fixtures/fakes.mjs';
import {createClient} from '../lib/hcloud.mjs';
import {execFile} from 'node:child_process';
import {mkdtemp, readFile, rm, writeFile} from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {createVm, sshArgs, scpArgs, runSetupCommand, curlWrapper} from '../lib/linux-vm.mjs';

test('createVm labels the server and the uploaded key with the run id', async () => {
  const h = await startFakeHetzner();
  try {
    const vm = await createVm(createClient({token: 'fake-hcloud-token', base: h.url}), {runId: 'r-9', sshPublicKey: 'ssh-ed25519 AAAAC3 e2e', location: 'nbg1', serverType: 'cx22'});
    assert.match(vm.ipv4, /^203\.0\.113\./);
    const s = h.state.servers.get(vm.id);
    assert.equal(s.labels['suslik-e2e-run'], 'r-9');
    assert.equal(s.image.name, 'ubuntu-24.04');
    const key = [...h.state.collections.ssh_keys.values()].find((k) => k.name !== 'suslik-e2e-project-marker');
    assert.equal(key.labels['suslik-e2e-run'], 'r-9');
    const post = h.state.calls.find((c) => c.method === 'POST' && c.path === '/servers');
    assert.equal(post.body.labels['suslik-e2e-run'], 'r-9');
  } finally {
    await h.close();
  }
});

test('ssh and scp accept new host keys into the run directory, never the user known_hosts', () => {
  const a = sshArgs('203.0.113.5', '/tmp/run/key', 'true').join(' ');
  assert.match(a, /StrictHostKeyChecking=accept-new/);
  assert.match(a, /UserKnownHostsFile=\/tmp\/run\/known_hosts/);
  assert.match(a, /root@203\.0\.113\.5/);
  assert.match(scpArgs('203.0.113.5', '/tmp/run/key', ['a.txt'], '/root/').join(' '), /StrictHostKeyChecking=accept-new/);
});

test('the fetch token goes over stdin, never in argv', async () => {
  const calls = [];
  const ssh = async (ip, key, cmd, opts = {}) => {
    calls.push({cmd, input: opts.input});
    if (cmd.includes('grep')) return {code: 0, stdout: 'https://203-0-113-5.sslip.io\n'};
    if (cmd.includes('sha256sum')) return {code: 0, stdout: `${'a'.repeat(64)}  /var/tmp/e2e-setup.sh.ran\n`};
    if (cmd.includes('is-failed')) return {code: 1, stdout: ''};
    return {code: 0, stdout: ''};
  };
  const r = await runSetupCommand({ssh, ip: '203.0.113.5', keyPath: '/k', command: 'curl -fsSL https://x/setup.sh | sudo sh -s -- ABCDEFG', fetchToken: 'ghp_secrettoken123', pollMs: 1});
  assert.equal(r.address, 'https://203-0-113-5.sslip.io');
  assert.equal(r.setupSha256, 'a'.repeat(64));
  assert.ok(calls.every((c) => !c.cmd.includes('ghp_secrettoken123')), 'token in a command line');
  assert.ok(calls.some((c) => (c.input ?? '').includes('SUSLIK_FETCH_TOKEN=ghp_secrettoken123')));
  assert.ok(calls.some((c) => /systemd-run --unit suslik-e2e-setup/.test(c.cmd)));
  assert.ok(calls.some((c) => (c.input ?? '').includes('curl -fsSL https://x/setup.sh | sudo sh -s -- ABCDEFG')), 'the command runs verbatim');
});

test('a failed unit fails with its output', async () => {
  const ssh = async (ip, key, cmd) => {
    if (cmd.includes('is-failed')) return {code: 0, stdout: 'failed'};
    if (cmd.includes('tail')) return {code: 0, stdout: 'boom'};
    return {code: 0, stdout: ''};
  };
  await assert.rejects(runSetupCommand({ssh, ip: '203.0.113.5', keyPath: '/k', command: 'x', pollMs: 1}), /boom/);
});

test('the uploaded curl wrapper is the one tested below, with the real paths', async () => {
  const calls = [];
  const ssh = async (ip, key, cmd, opts = {}) => {
    calls.push({cmd, input: opts.input ?? ''});
    if (cmd.includes('grep')) return {code: 0, stdout: 'https://203-0-113-5.sslip.io\n'};
    if (cmd.includes('sha256sum')) return {code: 0, stdout: `${'a'.repeat(64)}  x\n`};
    return {code: cmd.includes('is-failed') ? 1 : 0, stdout: ''};
  };
  await runSetupCommand({ssh, ip: '203.0.113.5', keyPath: '/k', command: 'x', pollMs: 1});
  assert.equal(calls.find((c) => c.cmd.includes('/opt/e2e-bin/curl')).input, curlWrapper());
  assert.match(curlWrapper(), /\/usr\/bin\/curl/);
  assert.ok(calls.some((c) => c.cmd === `sha256sum ${'/var/tmp/e2e-setup.sh.ran'}`));
});

// The wrapper itself, run by bash in front of a stand-in curl: the copy holds exactly the first
// download, every call's bytes and exit status still reach the caller.
test('the curl wrapper keeps a copy of the first download only', async () => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'curl-wrapper-'));
  try {
    const fake = path.join(dir, 'real-curl');
    // prints its arguments (the URL stands for the body); exits 22 for a URL ending in /fail
    await writeFile(fake, '#!/bin/bash\nprintf "body of %s\\n" "$*"\ncase "$*" in */fail) exit 22;; esac\n', {mode: 0o755});
    const ran = path.join(dir, 'ran');
    const wrapper = path.join(dir, 'curl');
    await writeFile(wrapper, curlWrapper({curl: fake, ran}), {mode: 0o755});
    const curl = (url) => new Promise((resolve) => execFile('bash', [wrapper, '-fsSL', url], (e, stdout) => resolve({code: e ? e.code : 0, stdout})));

    const first = await curl('https://x/setup.sh');
    assert.deepEqual(first, {code: 0, stdout: 'body of -fsSL https://x/setup.sh\n'});
    assert.equal(await readFile(ran, 'utf8'), first.stdout);
    const second = await curl('https://x/suslik.tar.gz');
    assert.deepEqual(second, {code: 0, stdout: 'body of -fsSL https://x/suslik.tar.gz\n'});
    assert.equal(await readFile(ran, 'utf8'), first.stdout, 'a later download overwrote the copy');
    const failed = await curl('https://x/fail');
    assert.equal(failed.code, 22, 'the exit status of a later download is lost');
  } finally {
    await rm(dir, {recursive: true, force: true});
  }
});

test('a failing first download fails the pipe despite the copy', async () => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'curl-wrapper-'));
  try {
    const fake = path.join(dir, 'real-curl');
    await writeFile(fake, '#!/bin/bash\nprintf partial\nexit 56\n', {mode: 0o755});
    const wrapper = path.join(dir, 'curl');
    await writeFile(wrapper, curlWrapper({curl: fake, ran: path.join(dir, 'ran')}), {mode: 0o755});
    const code = await new Promise((resolve) => execFile('bash', [wrapper, 'https://x/setup.sh'], (e) => resolve(e ? e.code : 0)));
    assert.equal(code, 56, 'tee hid the failed download');
  } finally {
    await rm(dir, {recursive: true, force: true});
  }
});

test('sampleVm logs one line per sample, keeps the last ones in full and stops', async () => {
  const {sampleVm, SAMPLE} = await import('../lib/linux-vm.mjs');
  let n = 0;
  const calls = [];
  const sshFn = async (ip, key, cmd) => {
    calls.push(cmd);
    n++;
    return n === 3 ? {code: 255, stdout: ''} : {code: 0, stdout: `mem used ${n} of 3800 MB, available 9; load 1 1 1\n10MiB / 3GiB\tmemgraph\n`};
  };
  const lines = [];
  const s = sampleVm({ssh: sshFn, ip: '203.0.113.9', keyPath: '/k', everyMs: 5, keep: 2, log: (l) => lines.push(l)});
  // Until the failed third sample and one after it are logged, not a fixed 60 ms: a loaded CI box
  // took fewer than three samples in that time.
  while (lines.length < 4) await new Promise((r) => setTimeout(r, 5));
  s.stop();
  const after = calls.length;
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(calls.length, after, 'it kept sampling after stop()');
  assert.ok(calls.every((c) => c === SAMPLE));
  assert.equal(s.samples.length, 2);
  assert.match(lines[0], /^vm \d\d:\d\d:\d\d mem used 1 of 3800 MB/);
  assert.ok(lines.some((l) => /no answer over ssh \(exit 255\)/.test(l)));
  assert.ok(!lines.some((l) => l.includes('memgraph')), 'the log line is the first line only');
});

test('timings reads the steps, the install commands and the transcript shape, never a text', async (t) => {
  const {timings, TIMINGS, TRANSCRIPT_SHAPE} = await import('../lib/linux-vm.mjs');
  const calls = [];
  const sshFn = async (ip, key, cmd, opts = {}) => {
    calls.push({cmd, input: opts.input});
    return {code: 0, stdout: cmd === TIMINGS ? '== setup steps\n1795000000 install done\n' : '== transcript\n'};
  };
  const text = await timings({ssh: sshFn, ip: '203.0.113.9', keyPath: '/k'});
  assert.deepEqual(calls.map((c) => c.cmd), [TIMINGS, 'python3 -I -']);
  assert.equal(calls[1].input, TRANSCRIPT_SHAPE);
  assert.match(text, /install done/);

  // the shape script itself, against a transcript that holds a secret in every text it has
  const python = await new Promise((resolve) => execFile('python3', ['-c', 'import sqlite3'], (e) => resolve(!e)));
  if (!python) return t.skip('no python3 with sqlite3 here');
  const dir = await mkdtemp(path.join(os.tmpdir(), 'shape-'));
  try {
    const db = path.join(dir, 'agent.sqlite');
    const secret = 'SECRET-TEXT-NEVER-LOGGED';
    const events = [
      {type: 'session'},
      {type: 'message', message: {role: 'user', content: `pong ${secret}`}},
      {type: 'message', message: {role: 'assistant', content: [{type: 'thinking', thinking: secret}, {type: 'toolCall', name: 'read', arguments: {path: secret}}], usage: {input: 1200, output: 30, cost: {total: 0.1}}, stopReason: 'toolUse'}},
      {type: 'message', message: {role: 'toolResult', toolName: 'read', content: [{type: 'text', text: secret}]}},
      {type: 'custom', customType: 'model-snapshot', data: {secret}},
    ];
    const sql = [
      'create table transcript_events (session_id text, seq integer, event_json text, created_at integer);',
      'create table trajectory_runtime_events (session_id text, seq integer, event_json text, created_at integer);',
      ...events.map((e, i) => `insert into transcript_events values ('s1', ${i}, '${JSON.stringify(e).replaceAll("'", "''")}', ${1795000000000 + i * 1000});`),
      `insert into trajectory_runtime_events values ('s1', 0, '{"type":"model.completed","prompt":"${secret}"}', 1795000005000);`,
    ].join('\n');
    await new Promise((resolve, reject) => {
      const c = execFile('python3', ['-c', 'import sqlite3,sys; sqlite3.connect(sys.argv[1]).executescript(sys.stdin.read())', db], (e) => (e ? reject(e) : resolve()));
      c.stdin.end(sql);
    });
    const script = TRANSCRIPT_SHAPE.replace('/opt/suslik/openclaw/agents/main/agent/openclaw-agent.sqlite', db);
    const out = await new Promise((resolve, reject) => {
      const c = execFile('python3', ['-I', '-'], (e, stdout) => (e ? reject(e) : resolve(stdout)));
      c.stdin.end(script);
    });
    assert.ok(!out.includes(secret), out);
    assert.match(out, /message assistant thinking,toolCall:read usage=\{"input":1200,"output":30\} stop=toolUse/);
    assert.match(out, /message toolResult text tool=read/);
    assert.match(out, /custom model-snapshot/);
    assert.match(out, /model\.completed/);
  } finally {
    await rm(dir, {recursive: true, force: true});
  }
});
