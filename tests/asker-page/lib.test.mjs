// SPDX-License-Identifier: AGPL-3.0-only
// The asker page's checks (stack/public/asker/lib.js) against the protocol's shared vectors (frontdesk/vectors), and
// the refusals the page relies on: a forged or moved answer, a chain with revocations cut off, a since-revoked key.
// Run: node --test tests/asker-page/   (no packages needed; WebCrypto is node's own)
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import * as L from "../../stack/public/asker/lib.js";

const V = (name) => JSON.parse(readFileSync(new URL(`../../frontdesk/vectors/${name}.json`, import.meta.url)));
const fromHex = (h) => Uint8Array.from(h.match(/../g) || [], (x) => parseInt(x, 16));

test("dCBOR equals the vectors, and refuses what dCBOR would not write", () => {
  const v = V("dcbor");
  for (const c of v.ok) assert.equal(L.hex(L.dcbor(c.json)), c.cbor_hex, JSON.stringify(c.json));
  for (const c of v.ok) assert.deepEqual(L.dcborDecode(fromHex(c.cbor_hex)), c.json);
  for (const c of v.bad_cbor) assert.throws(() => L.dcborDecode(fromHex(c.cbor_hex)), L.ProtoError, c.why);
  assert.throws(() => L.dcbor(1.5));
  assert.throws(() => L.dcbor(2 ** 53));
});

test("base64url has one spelling", () => {
  assert.equal(L.b64u(L.unb64u("AQID")), "AQID");
  assert.throws(() => L.unb64u("AQJ"));            // stray bits
  assert.throws(() => L.unb64u("AQI="));
});

test("envelopes: the commitment, the Merkle root and the signature, and their tampered copies", async () => {
  for (const c of V("envelope").cases) {
    assert.equal(L.hex(await L.commitment(c.env)), c.C_hex, c.name);
    for (const it of c.leaves) {
      const root = await L.merkleRootFrom(await L.leafHash(it.leaf), it.index, it.path);
      assert.equal(L.hex(root), c.root_hex);
      const pf = { C: c.C_hex, key: c.env.key, op: c.env.op, heads_approvers: c.env.heads.approvers,
                   leaf: it.leaf, index: it.index, path: it.path, sig: c.sig };
      assert.ok(await L.verifyPageForm(pf, c.pub), c.name);
      assert.ok(!(await L.verifyPageForm({ ...pf, index: it.index ^ 1 }, c.pub)));
      assert.ok(!(await L.verifyPageForm({ ...pf, leaf: { ...it.leaf, salt: "-LPehiWUXzYzZzYhykNz4A" } }, c.pub)));
      assert.ok(!(await L.verifyPageForm({ ...pf, op: L.DECIDE_OPS.has(c.env.op) ? "x.change" : "asks.decide" },
                                         c.pub)));
    }
  }
});

test("component signatures verify with WebCrypto", async () => {
  const v = V("component");
  assert.ok(await L.verifyRaw(v.pub, fromHex(v.msg_hex), v.sig));
  assert.ok(!(await L.verifyRaw(v.pub, fromHex(v.msg_hex + "00"), v.sig)));
});

test("the canonical ask, the WebAuthn challenge and the confirmation code", async () => {
  const v = V("asker");
  assert.equal(await L.askSha256(v.ask), v.ask_sha256);
  assert.equal(L.b64u(await L.webauthnChallenge(v.webauthn.gate_nonce, v.webauthn.ts, v.ask_sha256)),
               v.webauthn.challenge_b64u);
  assert.equal(await L.confirmationCode(L.unb64u(v.confirm.cred_pub), v.confirm.asker, v.confirm.nonce),
               v.confirm.code);
  await assert.rejects(L.askSha256({ ...v.ask, text: "café" }));
  await assert.rejects(L.askSha256({ ...v.ask, extra: 1 }));
});

test("the approvers chain replays from the committed forms to the vector's fingerprint, head and keys", async () => {
  const v = V("chain");
  const recs = v.records.map((r) => L.dcborDecode(fromHex(r.cbor_hex)));
  const mine = v.records.filter((r, i) => recs[i].chain === "approvers");
  const approvers = mine.map((r) => L.b64u(fromHex(r.committed_hex)));
  const chain = await L.replayApprovers(fromHex(v.genesis_committed_hex), approvers);
  assert.equal(chain.fingerprint, v.fingerprint);
  assert.equal(chain.head, v.heads.approvers);
  assert.equal(chain.head, mine.at(-1).hash);
  const valid = Object.entries(chain.approvers).filter(([, a]) => a.revokedAt === null).map(([k]) => k).sort();
  assert.deepEqual(valid, [...v.valid_keys].sort());
  // a record out of place, or tampered, fails the whole chain
  const bad = L.unb64u(approvers[0]);
  bad[bad.length - 3] ^= 1;
  await assert.rejects(L.replayApprovers(fromHex(v.genesis_committed_hex), [L.b64u(bad)]));
  await assert.rejects(L.replayApprovers(fromHex(v.genesis_committed_hex), [...approvers, ...approvers]));
  // the files themselves (with the owner's time and counter) are not what the page takes, nor a re-encoding
  await assert.rejects(L.replayApprovers(fromHex(v.genesis_hex), approvers), /committed form/);
  await assert.rejects(L.replayApprovers(fromHex(v.genesis_committed_hex), mine.map((r) => L.b64u(fromHex(r.cbor_hex)))),
                       /committed form/);
});

test("the invite fragment", () => {
  const f = "a".repeat(64);
  assert.deepEqual(L.parseInvite(`#i=as_dana&t=AAAAAAAAAAAAAAAAAAAAAA&f=${f}`),
                   { asker: "as_dana", token: "AAAAAAAAAAAAAAAAAAAAAA", fingerprint: f, name: null });
  assert.equal(L.parseInvite(`#i=as_dana&t=AAAA&f=${f}`), null);
  assert.equal(L.parseInvite(`#i=as_dana&t=AAAAAAAAAAAAAAAAAAAAAA&f=XYZ`), null);
  assert.equal(L.parseInvite(""), null);
});

test("a name that opens a sentence starts with a capital, and nowhere else", async () => {
  const { WORDS, fill } = await import("../../stack/public/asker/words.js");
  const owner = WORDS.en.owner_fallback;
  assert.equal(fill(WORDS.en.intro, { owner }), "Ask the person who invited you");
  assert.equal(fill(WORDS.en.record_note, { owner }),
               "The person who invited you keeps a locked record of questions and answers.");
  assert.equal(fill(WORDS.en.intro, { owner: "Alex" }), "Ask Alex");
  assert.equal(fill(WORDS.en.record_note, { owner: "alex" }), "Alex keeps a locked record of questions and answers.");
  assert.equal(fill(WORDS.ru.record_note, { owner: WORDS.ru.owner_fallback }),
               "Адресат хранит закрытый архив вопросов и ответов.");
  assert.equal(fill("{owner} waits.", { owner: "the owner" }), "The owner waits.");
  assert.equal(fill("{missing} stays", {}), "{missing} stays");
});

test("a line as an element's children: the owner's name in its own run, the rest plain text", async () => {
  const { WORDS, fill, fillParts } = await import("../../stack/public/asker/words.js");
  const run = (s) => ({ run: s });
  assert.deepEqual(fillParts(WORDS.en.intro_note, { owner: "alex" }, { owner: run }),
                   ["Answers use only what ", { run: "alex" }, " chose to share with you."]);
  assert.deepEqual(fillParts(WORDS.en.record_note, { owner: "alex" }, { owner: run }),
                   [{ run: "Alex" }, " keeps a locked record of questions and answers."]);
  assert.deepEqual(fillParts("{owner}", { owner: "\u05d0\u05dc\u05db\u05e1" }, { owner: run }),
                   [{ run: "\u05d0\u05dc\u05db\u05e1" }]);
  assert.deepEqual(fillParts("{n} of {max}, {missing}", { n: 3, max: 1000 }, { owner: run }),
                   ["3", " of ", "1000", ", {missing}"]);
  for (const lang of Object.keys(WORDS))
    for (const [key, text] of Object.entries(WORDS[lang])) {
      const parts = fillParts(text, { owner: "Alex", n: 2, max: 1000 }, { owner: run });
      assert.equal(parts.map((p) => (typeof p === "string" ? p : p.run)).join(""),
                   fill(text, { owner: "Alex", n: 2, max: 1000 }), `${lang}.${key}`);
    }
});
