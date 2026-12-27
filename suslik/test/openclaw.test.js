// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { WebSocketServer } from 'ws';
import { OpenClawClient, deviceAuthPayload } from '../src/openclaw.js';

function fakeGateway ({ pairing = false } = {}) {
  const wss = new WebSocketServer({ port: 0 });
  const seen = { connects: [], headers: [] };
  wss.on('connection', (ws, req) => {
    seen.headers.push(req.headers);
    ws.send(JSON.stringify({ type: 'event', event: 'connect.challenge', payload: { nonce: 'n-' + seen.headers.length, ts: 1793404426633 } }));
    ws.on('message', (buf) => {
      const f = JSON.parse(buf);
      if (f.method === 'connect') {
        const p = f.params;
        seen.connects.push(p);
        const raw = Buffer.from(p.device.publicKey, 'base64url');
        const key = crypto.createPublicKey({ key: Buffer.concat([Buffer.from('302a300506032b6570032100', 'hex'), raw]), format: 'der', type: 'spki' });
        const payload = deviceAuthPayload({ deviceId: p.device.id, clientId: p.client.id, clientMode: p.client.mode, role: p.role, scopes: p.scopes, signedAt: p.device.signedAt, token: p.auth.token, nonce: p.device.nonce, platform: p.client.platform, deviceFamily: p.client.deviceFamily });
        const valid = crypto.verify(null, Buffer.from(payload), key, Buffer.from(p.device.signature, 'base64url'))
          && p.device.id === crypto.createHash('sha256').update(raw).digest('hex');
        if (!valid) return ws.send(JSON.stringify({ type: 'res', id: f.id, ok: false, error: { code: 'INVALID_REQUEST', message: 'device signature invalid' } }));
        if (pairing && seen.connects.length === 1) {
          return ws.send(JSON.stringify({ type: 'res', id: f.id, ok: false, error: { code: 'NOT_PAIRED', message: 'pairing required', details: { code: 'PAIRING_REQUIRED', requestId: 'req-1' } } }));
        }
        ws.send(JSON.stringify({ type: 'res', id: f.id, ok: true, payload: { type: 'hello-ok', auth: { role: 'operator', scopes: p.scopes, deviceToken: 'dev-token-1' } } }));
        ws.send(JSON.stringify({ type: 'event', event: 'tick', seq: 1, payload: {} }));
        return;
      }
      if (f.method === 'echo') ws.send(JSON.stringify({ type: 'res', id: f.id, ok: true, payload: f.params }));
      if (f.method === 'gap') {
        ws.send(JSON.stringify({ type: 'res', id: f.id, ok: true, payload: {} }));
        ws.send(JSON.stringify({ type: 'event', event: 'chat', seq: 5, payload: { x: 1 } }));
      }
    });
  });
  return new Promise((resolve) => wss.on('listening', () => resolve({ wss, seen, url: `ws://127.0.0.1:${wss.address().port}/` })));
}

const once = (em, ev) => new Promise((r) => em.once(ev, r));

test('signs the v3 device payload, stores the device token, reconnects on a sequence gap', async () => {
  const { wss, seen, url } = await fakeGateway();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'oc-'));
  const client = new OpenClawClient({ url, proxyUser: 'suslik-gateway', proxyClientIp: '10.99.0.1', identityFile: path.join(dir, 'id.json') });
  client.backoffMs = 10;
  client.start();
  await once(client, 'ready');
  assert.equal(seen.headers[0]['remote-user'], 'suslik-gateway');
  assert.equal(seen.headers[0]['x-forwarded-for'], '10.99.0.1');
  assert.deepEqual(seen.connects[0].scopes, ['operator.read', 'operator.write', 'operator.admin']);
  assert.equal(seen.connects[0].role, 'operator');
  assert.equal(fs.readFileSync(path.join(dir, 'id.token'), 'utf8'), 'dev-token-1');
  assert.equal((fs.statSync(path.join(dir, 'id.json')).mode & 0o777), 0o600);
  assert.deepEqual(await client.request('echo', { a: 1 }), { a: 1 });

  const reconnected = once(client, 'ready');
  await client.request('gap', {});
  await reconnected;
  assert.equal(seen.connects.length, 2);
  assert.equal(seen.connects[1].auth.token, 'dev-token-1', 'reuses the stored device token');
  client.stop();
  wss.close();
  assert.ok(seen.connects.every((p) => p.caps.includes('tool-events')), 'request live tool events on every connection');
  assert.ok(seen.connects.every((p) => p.caps.includes('approvals')), 'without it OpenClaw sends no approval request');
});

test('reports a pending pairing request with the approve command, then retries', async () => {
  const { wss, url } = await fakeGateway({ pairing: true });
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'oc-'));
  const client = new OpenClawClient({ url, identityFile: path.join(dir, 'id.json') });
  client.backoffMs = 10;
  const ready = once(client, 'ready'); // listen before starting: the retry can be quick
  client.start();
  await ready;
  assert.equal(client.status, 'ready');
  client.stop();
  wss.close();
});
