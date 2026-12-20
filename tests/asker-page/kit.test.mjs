// SPDX-License-Identifier: AGPL-3.0-only
// The browser tests' own harness (kit.mjs), without a browser: a mutant run's findings list must read as empty when
// nothing caught the mutant, or every mutant loop passes whatever happens.
import assert from "node:assert/strict";
import { test } from "node:test";
import { findings, found } from "./kit.mjs";

test("a mutant run's findings are empty until something is found, and the first one ends the run", () => {
  const bad = findings({ ASKER_PAGE_DIR: "/a/mutant" });
  assert.deepEqual(bad, []);
  assert.equal(bad.length, 0);
  let thrown;
  try {
    bad.push("the line never shown");
  } catch (e) {
    thrown = e;
  }
  assert.deepEqual(found(thrown), ["the line never shown"]);
  assert.throws(() => found(new Error("a real failure")), /a real failure/);
});

test("a plain run's findings collect every one", () => {
  const bad = findings({});
  bad.push("one");
  bad.push("two");
  assert.deepEqual(bad, ["one", "two"]);
});
