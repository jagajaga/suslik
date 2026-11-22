// SPDX-License-Identifier: AGPL-3.0-only

// Run: node --test tests/scribe-diarize.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { execFile } from "node:child_process";
import { writeFile, mkdtemp } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { formatDiarized } from "../openclaw/bin/scribe-diarize.mjs";

const SCRIPT = join(dirname(fileURLToPath(import.meta.url)), "../openclaw/bin/scribe-diarize.mjs");

const w = (text, speaker_id, type = "word") => ({ text, speaker_id, type });
const TWO_SPEAKERS = {
  text: "Привет, как дела? Нормально. А у тебя? Тоже.",
  words: [
    w("Привет,", "speaker_0"), w(" ", "speaker_0", "spacing"), w("как", "speaker_0"),
    w(" ", "speaker_0", "spacing"), w("дела?", "speaker_0"), w(" ", "speaker_1", "spacing"),
    w("Нормально.", "speaker_1"), w(" ", "speaker_1", "spacing"), w("А", "speaker_1"),
    w(" ", "speaker_1", "spacing"), w("у", "speaker_1"), w(" ", "speaker_1", "spacing"),
    w("тебя?", "speaker_1"), w(" ", "speaker_0", "spacing"), w("Тоже.", "speaker_0"),
  ],
};

test("one speaker -> plain text, no labels", () => {
  const p = { text: " Hello there. ", words: [w("Hello", "speaker_0"), w(" ", "speaker_0", "spacing"), w("there.", "speaker_0")] };
  assert.equal(formatDiarized(p), "Hello there.");
});

test("two speakers -> one labelled line per turn, numbered by first appearance", () => {
  assert.equal(
    formatDiarized(TWO_SPEAKERS),
    "Speaker 1: Привет, как дела?\nSpeaker 2: Нормально. А у тебя?\nSpeaker 1: Тоже.",
  );
});

test("numbering follows first appearance, not the raw speaker id", () => {
  const p = { text: "a b", words: [w("a", "speaker_3"), w(" ", "speaker_3", "spacing"), w("b", "speaker_0")] };
  assert.equal(formatDiarized(p), "Speaker 1: a\nSpeaker 2: b");
});

test("audio events without a speaker attach to the current turn", () => {
  const p = { text: "x (laughs) y", words: [w("x", "speaker_0"), w(" (laughs)", null, "audio_event"), w(" ", "speaker_1", "spacing"), w("y", "speaker_1")] };
  assert.equal(formatDiarized(p), "Speaker 1: x (laughs)\nSpeaker 2: y");
});

test("audio events carrying their own speaker_id never count as a speaker", () => {
  const p = { text: "Я еду быстро. [шум дороги]", words: [w("Я", "speaker_0"), w(" ", "speaker_0", "spacing"), w("еду", "speaker_0"), w(" ", "speaker_0", "spacing"), w("быстро.", "speaker_0"), w(" ", "speaker_1", "spacing"), w("[шум дороги]", "speaker_1", "audio_event")] };
  assert.equal(formatDiarized(p), "Я еду быстро. [шум дороги]");
});

test("a leading audio event is kept on the first turn", () => {
  const p = { text: "[music] a b", words: [w("[music]", "speaker_2", "audio_event"), w(" ", "speaker_0", "spacing"), w("a", "speaker_0"), w(" ", "speaker_1", "spacing"), w("b", "speaker_1")] };
  assert.equal(formatDiarized(p), "Speaker 1: [music] a\nSpeaker 2: b");
});

test("no words array falls back to flat text", () => {
  assert.equal(formatDiarized({ text: "just text" }), "just text");
});

function run(env, file) {
  return new Promise((resolve) => {
    execFile(process.execPath, [SCRIPT, file], { env: { PATH: process.env.PATH, ...env } }, (err, stdout, stderr) =>
      resolve({ code: err ? err.code : 0, stdout, stderr }));
  });
}

test("CLI sends diarize=true + scribe_v2 and prints labelled turns", async () => {
  let seen;
  const server = createServer((req, res) => {
    let body = "";
    req.setEncoding("latin1");
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      seen = { url: req.url, key: req.headers["xi-api-key"], body };
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify(TWO_SPEAKERS));
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const dir = await mkdtemp(join(tmpdir(), "scribe-test-"));
  const file = join(dir, "voice.ogg");
  await writeFile(file, Buffer.alloc(2048, 1));
  try {
    const r = await run({ ELEVENLABS_API_KEY: "k123", SCRIBE_BASE_URL: `http://127.0.0.1:${server.address().port}` }, file);
    assert.equal(r.code, 0, r.stderr);
    assert.equal(r.stdout, "Speaker 1: Привет, как дела?\nSpeaker 2: Нормально. А у тебя?\nSpeaker 1: Тоже.\n");
    assert.equal(seen.url, "/v1/speech-to-text");
    assert.equal(seen.key, "k123");
    assert.match(seen.body, /name="diarize"\r\n\r\ntrue/);
    assert.match(seen.body, /name="model_id"\r\n\r\nscribe_v2/);
    assert.match(seen.body, /name="file"; filename="voice.ogg"/);
  } finally {
    server.close();
  }
});

test("CLI exits non-zero without a key so OpenClaw falls back", async () => {
  const r = await run({}, "/nonexistent.ogg");
  assert.notEqual(r.code, 0);
  assert.match(r.stderr, /ELEVENLABS_API_KEY not set/);
});

test("CLI exits non-zero on HTTP error", async () => {
  const server = createServer((req, res) => { req.resume(); req.on("end", () => { res.statusCode = 401; res.end("bad key"); }); });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const dir = await mkdtemp(join(tmpdir(), "scribe-test-"));
  const file = join(dir, "v.ogg");
  await writeFile(file, Buffer.alloc(2048, 1));
  try {
    const r = await run({ ELEVENLABS_API_KEY: "x", SCRIBE_BASE_URL: `http://127.0.0.1:${server.address().port}` }, file);
    assert.notEqual(r.code, 0);
    assert.match(r.stderr, /HTTP 401/);
  } finally {
    server.close();
  }
});
