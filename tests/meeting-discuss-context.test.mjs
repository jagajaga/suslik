// SPDX-License-Identifier: AGPL-3.0-only

// Run: node --test tests/meeting-discuss-context.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { writeFile, mkdtemp } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { FILE_NAME, HIT_MS, MISS_MS, makeHandler, runDiscuss, topicOf } from "../openclaw/hooks/meeting-discuss-context/handler.js";

const KEY = "agent:main:main:thread:5550001:101";
const AGENTS = { name: "AGENTS.md", path: "/ws/AGENTS.md", content: "rules", missing: false };
const event = (sessionKey, files = [AGENTS]) => ({
  type: "agent", action: "bootstrap", sessionKey, context: { workspaceDir: "/ws", sessionKey, bootstrapFiles: [...files] },
});
const quiet = { warn: () => {} };

test("only topics of the owner's chat are discussion candidates", () => {
  assert.equal(topicOf(KEY), "101");
  for (const k of ["agent:main:main", "agent:main:subagent:1f", "agent:main:cron:x", "agent:main:explicit:t",
    "agent:main:telegram:group:-100:topic:5", "agent:main:main:thread:5550001:0", "agent:main:main:thread:1:x", undefined]) {
    assert.equal(topicOf(k), null, String(k));
  }
});

test("a bound topic gets its recordings first in the bootstrap files", async () => {
  const asked = [];
  const h = makeHandler({ load: async (t) => (asked.push(t), { ok: true, text: "# Meeting Sync discussion\n[1] Budget Q4\n" }), log: quiet });
  const e = event(KEY);
  await h(e);
  assert.deepEqual(asked, ["101"]);
  assert.equal(e.context.bootstrapFiles.length, 2);
  assert.deepEqual(e.context.bootstrapFiles[0], { name: FILE_NAME, path: "/ws/MEETING_DISCUSSION.md",
    content: "# Meeting Sync discussion\n[1] Budget Q4", missing: false });
  assert.equal(e.context.bootstrapFiles[1], AGENTS);
});

test("other sessions and other events make no call", async () => {
  const h = makeHandler({ load: async () => assert.fail("no lookup"), log: quiet });
  for (const e of [event("agent:main:main"), event("agent:main:subagent:x"), { ...event(KEY), action: "other" }]) {
    const before = e.context.bootstrapFiles.slice();
    await h(e);
    assert.deepEqual(e.context.bootstrapFiles, before);
  }
});

test("ordinary topics inject nothing; answers are cached, failures are not", async () => {
  let clock = 0, calls = 0, answer = { ok: true, text: "" };
  const h = makeHandler({ load: async () => (calls++, answer), now: () => clock, log: quiet });
  let e = event(KEY);
  await h(e);
  assert.deepEqual(e.context.bootstrapFiles, [AGENTS]);
  await h(event(KEY));
  assert.equal(calls, 1); // cached miss
  clock += MISS_MS + 1;
  answer = { ok: false };
  await h((e = event(KEY)));
  assert.deepEqual(e.context.bootstrapFiles, [AGENTS]);
  answer = { ok: true, text: "ctx" };
  await h((e = event(KEY))); // the failure was not cached: asked again, and now it is a discussion
  assert.equal(calls, 3);
  assert.equal(e.context.bootstrapFiles[0].content, "ctx");
  clock += HIT_MS - 1;
  answer = { ok: false };
  await h((e = event(KEY)));
  assert.equal(calls, 3);
  assert.equal(e.context.bootstrapFiles[0].content, "ctx");
  clock += 2;
  await h((e = event(KEY))); // stale and the server is down: keep the last known context
  assert.equal(e.context.bootstrapFiles[0].content, "ctx");
  const twice = event(KEY, [AGENTS, { name: FILE_NAME, path: "/ws/MEETING_DISCUSSION.md", content: "old" }]);
  await h(twice);
  assert.deepEqual(twice.context.bootstrapFiles.map((f) => f.content), ["ctx", "rules"]);
});

test("runDiscuss runs the skill's context command", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mdc-"));
  const ok = join(dir, "ok.py"), bad = join(dir, "bad.py");
  await writeFile(ok, "import sys\nprint('ctx for', sys.argv[1], sys.argv[2])\n");
  await writeFile(bad, "import sys\nprint('⚠️ down')\nsys.exit(1)\n");
  assert.deepEqual(await runDiscuss("101", ok), { ok: true, text: "ctx for context 101\n" });
  assert.deepEqual(await runDiscuss("101", bad), { ok: false });
});
