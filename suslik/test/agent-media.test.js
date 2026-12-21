// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const sessionKey = 'agent:main:cron:job:run:1';
const job = { agentId: 'ag_one', runId: 'run_one' };
const page = 'https://listings.example/item/1';
const photo = 'https://images.example/one.jpg';

// Load the installed plugin entry, using a local SDK double for the guarded
// network and image workers. No unit test depends on a live listing or host.
async function setup (t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-media-'));
  const sdk = path.join(dir, 'node_modules/openclaw');
  const parser = path.join(sdk, 'node_modules/linkedom');
  fs.mkdirSync(parser, { recursive: true });
  const put = (file, body) => fs.writeFileSync(path.join(sdk, file), body);
  put('package.json', JSON.stringify({ name: 'openclaw', type: 'module', exports: { './plugin-sdk/*': './*.js' } }));
  put('plugin-entry.js', 'export const definePluginEntry = e => e;');
  put('ssrf-runtime.js', `
    export const fetchWithSsrFGuard = async opts => {
      const probe = globalThis.mediaProbe;
      probe.fetches.push(opts);
      if (opts.url.includes('refused')) throw Error('internal diagnostic');
      const response = new Response('123', { headers: { 'content-type': probe.type, ...probe.headers }, status: probe.status });
      return { response, finalUrl: probe.finalUrl, release: () => probe.releases++ };
    };
    export const isBlockedHostnameOrIp = host => host === 'site.local';
  `);
  put('media-runtime.js', `
    export const readResponseWithLimit = async (res, max, options) => {
      const probe = globalThis.mediaProbe;
      probe.bounds.push([max, options.timeoutMs]);
      if (probe.overflow) throw Error('large');
      return Buffer.from('123');
    };
    export const detectMime = async ({ buffer }) => globalThis.mediaProbe.mime;
    export const getImageMetadata = async () => ({width: globalThis.mediaProbe.width, height: 1000});
    export const resizeToJpeg = async opts => {
      globalThis.mediaProbe.resizes.push(opts);
      return Buffer.alloc(globalThis.mediaProbe.output);
    };
  `);
  put('node_modules/linkedom/index.js', 'exports.parseHTML = () => ({document:globalThis.mediaProbe.document});');
  const env = { SUSLIK_NOTIFY_TOKEN_FILE: process.env.SUSLIK_NOTIFY_TOKEN_FILE, SUSLIK_CARDS_URL: process.env.SUSLIK_CARDS_URL };
  const oldFetch = globalThis.fetch;
  t.after(() => {
    fs.rmSync(dir, { recursive: true, force: true });
    globalThis.fetch = oldFetch;
    delete globalThis.mediaProbe;
    for (const [k, v] of Object.entries(env)) {
      if (v == null) delete process.env[k];
      else process.env[k] = v;
    }
  });
  fs.copyFileSync(new URL('../openclaw-plugin/suslik-cards/index.js', import.meta.url), path.join(dir, 'index.js'));
  fs.writeFileSync(path.join(dir, 'package.json'), '{"type":"module"}');
  process.env.SUSLIK_NOTIFY_TOKEN_FILE = path.join(dir, 'token');
  fs.writeFileSync(process.env.SUSLIK_NOTIFY_TOKEN_FILE, 'fixture');
  process.env.SUSLIK_CARDS_URL = 'http://bot.test';
  const probe = globalThis.mediaProbe = {
    requests: [], fetches: [], resizes: [], bounds: [], releases: 0,
    type: 'image/jpeg', mime: 'image/jpeg', width: 1000, output: 100, status: 200, allow: true,
  };
  globalThis.fetch = async (url, opts) => {
    probe.requests.push([url, JSON.parse(opts.body)]);
    if (url.endsWith('/internal/agents/gallery')) return Response.json(probe.gallery ?? { ok: false });
    return Response.json({ ok: probe.allow && !(probe.refuseSecond && probe.requests.length === 2) });
  };
  const plugin = (await import(path.join(dir, 'index.js'))).default;
  let factory;
  const hooks = {};
  plugin.register({
    registerTool (fn, { name }) { if (name === 'suslik_agent_media') factory = fn; },
    registerInteractiveHandler () {}, on (key, fn) { hooks[key] = fn; },
  });
  const run = (input) => factory({ sessionKey }).execute('id', { ...job, ...input });
  return { probe, factory, run, hooks };
}

test('only scheduled runs may ask and a refused job cannot read any public bytes', async t => {
  const { factory, run, probe } = await setup(t);
  for (const key of [undefined, 'agent:main:suslik:1', 'agent:main:subagent:child']) assert.equal(factory({ sessionKey: key }), null);
  for (const input of [{}, { page, images: [photo] }, { page, offset: -1 }, { images: [] },
    { key: 'id', page }, { key: 'id', images: [photo] }, { key: 'id', offset: 1.5 },
    { key: null }, { key: ' ' }, { key: 'x'.repeat(301) },
    { images: Array(5).fill(photo) }, { page: 'http://site.example' }, { images: ['file:///private'] },
    { images: ['data:image/jpeg;base64,abc'] }, { page: 'https://127.0.0.1/a' },
    { page: 'https://user@site.example/a' }, { page: 'https://site.example:8443' },
    { page: 'https://[::1]/' }, { page: 'https://site.example/' + 'a'.repeat(2000) }]) {
    assert.equal((await run(input)).details.ok, false);
  }
  assert.equal(probe.requests.length, 0);
  probe.allow = false;
  assert.equal((await run({ page })).details.ok, false);
  assert.deepEqual(probe.requests, [['http://bot.test/internal/agents/media', { ...job, sessionKey, urls: [page] }]]);
  assert.equal(probe.fetches.length, 0);
});

test('a saved result uses the same media checks and pages through image blocks by offset', async t => {
  const { run, probe, factory } = await setup(t);
  assert.equal(factory({ sessionKey }).parameters.properties.key.maxLength, 300);
  const key = 'item-1';
  const blocked = 'https://images.example/refused.jpg';
  const urls = [photo, blocked, photo + '?2', photo + '?3'];
  probe.gallery = { ok: true, urls, nextOffset: 4, total: 5 };
  const r = await run({ key });
  const inspected = [photo, photo + '?2', photo + '?3'];
  assert.deepEqual(probe.requests, [
    ['http://bot.test/internal/agents/gallery', { ...job, sessionKey, key, offset: 0 }],
    ['http://bot.test/internal/agents/media', { ...job, sessionKey, urls }],
    ['http://bot.test/internal/agents/media', { ...job, sessionKey, inspected }],
  ]);
  assert.deepEqual(JSON.parse(r.content[0].text), { ok: true, inspected, blocked: [blocked], nextOffset: 4, total: 5 });
  assert.deepEqual(r.content.map(block => block.type), ['text', 'image', 'image', 'image']);
  probe.gallery = { ok: true, urls: [blocked], nextOffset: null, total: 5 };
  const last = await run({ key, offset: r.details.nextOffset });
  assert.equal(probe.requests[3][1].offset, 4);
  assert.deepEqual(JSON.parse(last.content[0].text), { ok: false, inspected: [], blocked: [blocked], nextOffset: null, total: 5 });
  assert.equal(probe.requests.length, 5);
});

test('saved results cannot bypass gallery permissions, URL limits or the run budget', async t => {
  const { run, probe } = await setup(t);
  for (const gallery of [{ ok: false, urls: [photo] }, { ok: true, urls: ['file:///private'] },
    { ok: true, urls: Array(5).fill(photo) }, { ok: true, urls: [], nextOffset: null, total: 0 }]) {
    probe.gallery = gallery;
    assert.equal((await run({ key: 'item-1' })).details.ok, false);
  }
  assert.equal(probe.requests.length, 4);
  probe.gallery = { ok: true, urls: [photo], nextOffset: null, total: 1 };
  probe.allow = false;
  assert.equal((await run({ key: 'item-1' })).details.ok, false);
  assert.equal(probe.requests.length, 6);
  assert.equal(probe.fetches.length, 0);
});

test('each image stays bound to its URL and only successfully reduced images receive credit', async t => {
  const { run, probe } = await setup(t);
  const blocked = 'https://images.example/refused.jpg';
  const images = [photo, blocked, photo];
  const r = await run({ images });
  assert.deepEqual(probe.requests.map(pair => pair[1]), [
    { ...job, sessionKey, urls: images }, { ...job, sessionKey, inspected: [photo] },
  ]);
  assert.equal(probe.fetches.length, 2);
  assert.equal(probe.releases, 1);
  assert.deepEqual(probe.bounds, [[5 * 1024 * 1024, 5000]]);
  for (const request of probe.fetches) {
    assert.equal(request.requireHttps, true);
    assert.equal(request.pinDns, true);
    assert.equal(request.maxRedirects, 3);
    assert.equal(request.capture, false);
    assert.equal(request.timeoutMs, 8000);
    assert.equal(request.init, undefined);
    assert.equal(request.policy, undefined);
  }
  assert.equal(probe.resizes[0].maxSide, 768);
  assert.equal(probe.resizes[0].withoutEnlargement, true);
  assert.deepEqual(r.details.inspected, [photo]);
  assert.deepEqual(r.details.blocked, [blocked]);
  assert.equal(r.details.media.outbound, false);
  assert.equal(r.content[1].mimeType, 'image/jpeg');
  assert.equal(r.content.length, 2);
  assert.doesNotMatch(JSON.stringify(r), /internal diagnostic|fixture/);
});

test('rejects large, mislabeled and inaccessible media and releases the guarded connection', async t => {
  const { run, probe } = await setup(t);
  for (const [key, value] of [['width', 90000], ['overflow', true], ['status', 403], ['type', 'text/html'],
    ['mime', 'image/svg+xml'], ['output', 320000]]) {
    const old = probe[key];
    probe[key] = value;
    const r = await run({ images: [photo] });
    assert.equal(r.content.length, 1);
    assert.deepEqual(r.details.inspected, []);
    assert.deepEqual(r.details.blocked, [photo]);
    probe[key] = old;
  }
  assert.equal(probe.requests.length, 6);
  assert.equal(probe.releases, 6);
});

test('end of run during a fetch suppresses the returned bytes', async t => {
  const { run, probe } = await setup(t);
  probe.refuseSecond = true;
  const r = await run({ images: [photo] });
  assert.equal(probe.requests.length, 2);
  assert.equal(r.content.length, 1);
  assert.equal(r.details.ok, false);
});

test('gallery extraction resolves relative sources, filters unsafe URLs and pages without inspecting', async t => {
  const { run, probe } = await setup(t);
  probe.type = 'text/html; charset=utf-8';
  const el = attrs => ({ getAttribute: key => attrs[key] });
  const src = [el({ src: '/plan.jpg' }), el({ src: '/plan.jpg' }), el({ src: 'file:///local' }),
    el({ src: 'https://site.local/other' }), el({ srcset: 'tiny.jpg 120w, room.jpg 1024w' }),
    el({ 'data-src': '//images.example/one.jpg' })];
  let ld = 'broken';
  probe.document = {
    querySelector: () => null,
    querySelectorAll: selector => selector.startsWith('meta') ? [el({ content: photo })]
      : selector.startsWith('script') ? [{ textContent: ld }] : src,
  };
  const r = await run({ page });
  assert.deepEqual(r.details.candidates, [photo, 'https://listings.example/plan.jpg', 'https://listings.example/item/room.jpg']);
  assert.deepEqual(r.details.inspected, []);
  assert.deepEqual(probe.bounds, [[2 * 1024 * 1024, 5000]]);
  ld = JSON.stringify({ '@graph': [{ image: Array.from({ length: 22 }, (_, i) => ({ contentUrl: '/' + i })) }] });
  assert.equal((await run({ page })).details.nextOffset, 20);
  assert.deepEqual((await run({ page, offset: 20 })).details.candidates, ['https://listings.example/20', 'https://listings.example/21']);
  probe.finalUrl = 'https://cdn.example/listing';
  assert.equal((await run({ page })).details.candidates[0], 'https://cdn.example/0');
  assert.equal(probe.releases, 4);
  assert.equal(probe.requests.length, 4);
  assert.equal(probe.resizes.length, 0);
});

test('personal runs and their workers prepare sends and ask once for shell commands', async t => {
  const { hooks } = await setup(t);
  const check = (toolName, key = sessionKey) => hooks.before_tool_call({ toolName, params: {} }, { sessionKey: key });
  globalThis.fetch = async () => Response.json({ personal: true });
  assert.equal(await check('browser', 'agent:main:chat'), undefined);
  assert.equal(await check('search'), undefined);
  assert.ok((await check('tracker__list_issues')).block);
  assert.equal((await check('message')).block, true);
  assert.equal((await check('conversations_send')).block, true);
  assert.equal((await check('computer')).block, true);
  assert.equal((await check('terminal')).block, true);
  assert.equal((await check('exec')).block, true);
  globalThis.fetch = async () => Response.json({ personal: true, allowed: true });
  assert.deepEqual(await check('exec'), { params: {} });
  globalThis.fetch = async () => Response.json({ personal: true });
  const child = 'agent:main:subagent:1';
  await hooks.subagent_spawned({ childSessionKey: child }, { requesterSessionKey: sessionKey });
  assert.ok((await check('mail__send_message', child)).block);
  assert.equal((await check('message', child)).block, true);
  hooks.subagent_ended({ targetSessionKey: child });
  assert.equal(await check('message', child), undefined);
  globalThis.fetch = async () => Response.json({ personal: false });
  assert.equal(await check('message'), undefined);
  globalThis.fetch = async () => Response.json({});
  assert.equal((await check('exec')).block, true);
});

test('only decoded public images pass a guarded redirect destination to the gateway', async t => {
  const { run, probe } = await setup(t);
  const target = 'https://cdn.example/assets/40bd001563085fc35165329ea1ff5c5ecbdbbeef/raw';
  const inspect = async () => run({ images: [photo] });
  probe.finalUrl = target;
  probe.headers = { 'cache-control': 'public, max-age=7200' };
  const result = await run({ images: [photo, target, photo + '?refused'] });
  assert.deepEqual(probe.requests.at(-1)[1], { ...job, sessionKey, inspected: [photo, target], destinations: [target, null] });
  assert.deepEqual(result.details.inspected, [photo, target]);
  assert.equal(probe.fetches[0].requireHttps, true);
  assert.equal(probe.fetches[0].pinDns, true);
  assert.equal(probe.fetches[0].maxRedirects, 3);
  assert.ok(!JSON.stringify(await inspect()).includes(target));
  for (const finalUrl of ['http://cdn.example/a', 'https://site.local/a', 'https://127.0.0.1/a',
    'https://user@cdn.example/a', target + '#section']) {
    probe.finalUrl = finalUrl;
    assert.equal((await inspect()).details.ok, false);
    assert.deepEqual(probe.requests.at(-1)[1].urls, [photo]);
  }
  for (const finalUrl of [target + '?signature=x', target + '/token/abc', target + '/widget/redacted',
    target + '/%61', target + ';s=xx', target.replace('40bd', '40bc')]) {
    probe.finalUrl = finalUrl;
    assert.equal((await inspect()).details.ok, true);
    assert.ok(!JSON.stringify(probe.requests.at(-1)[1]).includes(finalUrl));
  }
  probe.finalUrl = target;
  for (const headers of [{}, { 'cache-control': 'public, no-store' }, { 'cache-control': 'private' },
    { 'cache-control': 'public', 'set-cookie': 'example' }]) {
    probe.headers = headers;
    await inspect();
    assert.deepEqual(probe.requests.at(-1)[1], { ...job, sessionKey, inspected: [photo] });
  }
  probe.headers = { 'cache-control': 'public' };
  probe.output = 320000;
  await inspect();
  assert.deepEqual(probe.requests.at(-1)[1], { ...job, sessionKey, urls: [photo] });
});

test('geometry uses only saved, authorized pages and never counts as visual inspection', async t => {
  const { createServer } = await import('node:net');
  const { run, probe } = await setup(t);
  const old = process.env.SUSLIK_PLAN_SOCKET;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'plan-'));
  const sock = path.join(dir, 'plan.sock');
  let calls = 0;
  const server = createServer(connection => {
    calls++;
    let data = Buffer.alloc(0);
    connection.on('data', chunk => {
      data = Buffer.concat([data, chunk]);
      if (calls === 2) {
        if (data.length < 316) return;
        assert.deepEqual([data[0], data[1], data[106], data[211]], [3, 1, 3, 5]);
        connection.end('{"status":"partial","registered":3}');
        return;
      }
      if (data.length < 1 + 5 * 105) return;
      assert.equal(data[0], 5);
      assert.equal(data.length, 526);
      for (let i = 0; i < 5; i++) {
        assert.equal(data[i * 105 + 1], i + 1);
        assert.equal(data.readUInt32BE(i * 105 + 2), 100);
      }
      connection.end('{"status":"partial","registered":3}');
    });
  });
  t.after(() => {
    server.close();
    if (old === undefined) delete process.env.SUSLIK_PLAN_SOCKET;
    else process.env.SUSLIK_PLAN_SOCKET = old;
    fs.rmSync(dir, { force: true, recursive: true });
  });
  process.env.SUSLIK_PLAN_SOCKET = sock;
  const input = { key: 'saved', reconstruct: true };
  assert.equal((await run(input)).details.ok, false);
  await new Promise(resolve => server.listen(sock, resolve));
  for (const bad of [{ images: [photo] }, { page }, { key: 'saved', offset: 1 }]) {
    assert.equal((await run({ ...bad, reconstruct: true })).details.ok, false);
  }
  assert.equal(probe.fetches.length, 0);
  const urls = Array.from({ length: 5 }, (_, i) => photo + i);
  Object.defineProperty(probe, 'gallery', { get () {
    const { offset } = probe.requests.at(-1)[1];
    return { ok: true, urls: urls.slice(offset, offset + 4), nextOffset: offset ? null : 4, total: 5 };
  } });
  probe.allow = false;
  assert.equal((await run(input)).details.ok, false);
  assert.equal(probe.fetches.length, 0);
  probe.allow = true;
  const r = await run(input);
  assert.equal(r.details.geometry.registered, 3);
  assert.equal(calls, 1);
  for (const views of [[1, 3], [0, 1, 3], [1, 3, 3], [1, 2, 6], [1, 2, 3.5], '1,2,3']) {
    assert.equal((await run({ ...input, views })).details.ok, false);
  }
  assert.equal(probe.fetches.length, 5);
  assert.equal((await run({ ...input, views: [5, 1, 3] })).details.geometry.registered, 3);
  assert.deepEqual(probe.fetches.slice(5).map(f => f.url), [urls[0], urls[2], urls[4]]);
  assert.ok(probe.requests.every(([, body]) => !body.inspected));
});
