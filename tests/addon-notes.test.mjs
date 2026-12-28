// SPDX-License-Identifier: AGPL-3.0-only

// The addon-notes hook: what the owner's add-ons keep is in the context of every turn, and gone with the add-on.
// Run: node --test tests/addon-notes.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { FILE_NAME, makeHandler } from "../openclaw/hooks/addon-notes/handler.js";

const AGENTS = { name: "AGENTS.md", path: "/ws/AGENTS.md", content: "rules", missing: false };
const run = async (handler, sessionKey, change = {}) => {
  const event = { type: "agent", action: "bootstrap", sessionKey, context: { workspaceDir: "/ws", sessionKey, bootstrapFiles: [AGENTS] }, ...change };
  await handler(event);
  return event.context.bootstrapFiles;
};

test("every chat of the owner's gets the text first, as the file says it now", async () => {
  const file = join(await mkdtemp(join(tmpdir(), "addon-notes-")), "addon-notes.md");
  const handler = makeHandler({ file });
  assert.deepEqual(await run(handler, "agent:main:main"), [AGENTS]); // no add-on is on
  await writeFile(file, "# What his add-ons keep\n- Photos\n");
  for (const key of ["agent:main:main", "agent:main:main:thread:5550001:101", "agent:main:0b1c"]) {
    assert.deepEqual(await run(handler, key), [{ name: FILE_NAME, path: "/ws/ADDON_NOTES.md", content: "# What his add-ons keep\n- Photos", missing: false }, AGENTS]);
  }
  await rm(file);
  assert.deepEqual(await run(handler, "agent:main:main"), [AGENTS]);
});

test("a group, a channel and other events get nothing", async () => {
  const file = join(await mkdtemp(join(tmpdir(), "addon-notes-")), "addon-notes.md");
  await writeFile(file, "text");
  const handler = makeHandler({ file });
  for (const key of ["agent:main:telegram:group:-100:topic:5", "agent:main:slack:channel:c1"]) assert.deepEqual(await run(handler, key), [AGENTS]);
  assert.deepEqual(await run(handler, "agent:main:main", { action: "other" }), [AGENTS]);
});

test("the hook is on in the config Suslik renders, and reads the file the connector service writes", async () => {
  const at = (p) => readFile(new URL(`../${p}`, import.meta.url), "utf8");
  assert.equal(JSON.parse(await at("openclaw/openclaw.template.json")).hooks.internal.entries["addon-notes"].enabled, true);
  assert.match(await at("openclaw/hooks/addon-notes/HOOK.md"), /^name: addon-notes$/m);
  assert.match(await at("scripts/addons.py"), /^NOTES_FILE = "addon-notes\.md"/m);
  assert.match(await at("openclaw/hooks/addon-notes/handler.js"), /"\.\.\/\.\.\/addon-notes\.md"/);
});
