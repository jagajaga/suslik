// SPDX-License-Identifier: AGPL-3.0-only
// Guards of the Mac tools relay (src/mac-tools.js). Each guard takes the module under test, so
// mac-tools-mutants.test.js can run it against a copy with one rule broken and see it fail.
import assert from 'node:assert/strict';
import { WebSocketServer, WebSocket } from 'ws';

const FIREFOX = {
  id: 'firefox', name: 'Firefox',
  tools: [
    { name: 'navigate_page', description: 'Navigate to a URL', inputSchema: { type: 'object', properties: {} } },
    { name: 'list_pages', description: 'List tabs', inputSchema: { type: 'object', properties: {} } },
  ],
};

export const guards = {
  // The gateway's socket leaves OPEN (CLOSING) as soon as the Mac's close frame arrives, but `detach`, which starts
  // the grace, runs only on the later 'close'. Polled on every turn of the event loop from the close on, the tools
  // must never vanish in that gap, and list_changed must come once, a full grace after the socket closed.
  // The grace is measured from the last turn that still saw the socket attached: Node counts a timer from the loop's
  // clock, which is read after that turn, so a process that stalls around the close (a busy CI server: "285 ms after
  // the close", 17 Dec 2026) makes the measured time longer than the grace, never shorter. The guard stalls there
  // itself, so a measurement that starts too late fails every time, not now and then.
  async 'a closing Mac keeps its tools listed, and list_changed comes only after the grace' ({ MacTools }) {
    const graceMs = 300;
    const macTools = new MacTools({ graceMs });
    // Wired as the gateway's live socket is (server.js, /api/v1/events): attach, messages, detach on 'close'.
    const wss = new WebSocketServer({ port: 0, host: '127.0.0.1' });
    let socket = null;
    wss.on('connection', (s) => {
      socket = s;
      macTools.attach(s, { id: 7, user_id: 1 });
      s.on('message', (d) => macTools.onSocketMessage(s, d));
      s.on('close', () => {
        macTools.detach(s);
        for (const until = performance.now() + 20; performance.now() < until;);
      });
    });
    await new Promise((resolve) => wss.once('listening', resolve));
    const mac = new WebSocket(`ws://127.0.0.1:${wss.address().port}`);
    try {
      await new Promise((resolve, reject) => { mac.once('open', resolve); mac.once('error', reject); });
      mac.send(JSON.stringify({ type: 'mcp.tools', servers: [FIREFOX] }));
      const announceBy = performance.now() + 10_000;
      while (macTools.list().length !== 2 && performance.now() < announceBy) await new Promise((resolve) => setTimeout(resolve, 5));
      assert.equal(macTools.list().length, 2, 'the Mac announced its tools');

      let changes = 0;
      let changedAt = null;
      macTools.on('changed', () => { changes++; changedAt ??= performance.now(); });
      let sawClosing = false;
      let attachedAt = performance.now();
      const gaps = [];
      const deadline = performance.now() + 10_000;
      mac.close();
      while (!changes && performance.now() < deadline) {
        await new Promise((resolve) => setImmediate(resolve));
        const turnAt = performance.now();
        const attached = macTools.macs.has(socket);
        if (attached && socket.readyState !== WebSocket.OPEN) sawClosing = true;
        if (attached) attachedAt = turnAt;
        const listed = macTools.list().length;
        if (!changes && listed !== 2) gaps.push(`${listed} tools listed at readyState ${socket.readyState}, ${attached ? 'before' : 'after'} detach`);
      }
      assert.ok(sawClosing, 'the poll saw the socket closing before it was detached (the gap this guard is about)');
      assert.deepEqual(gaps, [], 'the tools stay listed until the grace ends');
      assert.equal(changes, 1, 'one list_changed, when the grace ends');
      assert.ok(changedAt - attachedAt >= graceMs - 1, `list_changed only after the grace (${Math.round(changedAt - attachedAt)} ms after the close)`);
      assert.equal(macTools.list().length, 0, 'gone after the grace');
    } finally {
      mac.terminate();
      await new Promise((resolve) => wss.close(resolve));
    }
  },
};
