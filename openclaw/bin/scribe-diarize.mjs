#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-only

// Speaker-separated transcription of one audio file via ElevenLabs Scribe v2.
//
// Wired into OpenClaw as a CLI entry in tools.media.audio.models. OpenClaw's
// built-in elevenlabs/openai/deepgram STT providers keep only the flat `text`
// field and drop speaker labels, so this script asks Scribe for diarization
// and renders it itself.
//
// Usage: scribe-diarize.mjs <audio-file>
// Env:   ELEVENLABS_API_KEY (required)
//        SCRIBE_MODEL         (default scribe_v2)
//        SCRIBE_NUM_SPEAKERS  (optional max speakers, 1-32; unset = auto)
//        SCRIBE_BASE_URL      (default https://api.elevenlabs.io; tests point it at a stub)
//        SCRIBE_TIMEOUT_MS    (default 170000)
//
// Output (stdout): plain transcript when one speaker is heard; otherwise one
// "Speaker N: ..." line per speaker turn, numbered by first appearance.
// Any failure exits non-zero so OpenClaw falls through to the next model entry.

import { readFile } from "node:fs/promises";
import { basename } from "node:path";
import { pathToFileURL } from "node:url";

export function formatDiarized(payload) {
  const words = Array.isArray(payload?.words) ? payload.words : [];
  const speakers = new Map();
  const turns = [];
  let pending = "";
  for (const w of words) {
    if (!w || typeof w.text !== "string") continue;
    // Audio events ("[road noise]", "(laughs)") and spacing tokens come with their
    // own speaker_id; only real words decide who is speaking.
    // Attach the rest to the current turn so they never count as a person.
    const sid = w.type === "audio_event" || w.type === "spacing" ? null : w.speaker_id;
    if (sid == null) {
      if (turns.length) turns[turns.length - 1].text += w.text;
      else pending += w.text;
      continue;
    }
    if (!speakers.has(sid)) speakers.set(sid, speakers.size + 1);
    const last = turns[turns.length - 1];
    if (last && last.sid === sid) last.text += w.text;
    else {
      turns.push({ sid, text: pending + w.text });
      pending = "";
    }
  }
  const flat = typeof payload?.text === "string" ? payload.text.trim() : "";
  if (speakers.size <= 1) return flat;
  return turns
    .map((t) => ({ n: speakers.get(t.sid), text: t.text.replace(/\s+/g, " ").trim() }))
    .filter((t) => t.text)
    .map((t) => `Speaker ${t.n}: ${t.text}`)
    .join("\n");
}

async function main(argv) {
  const file = argv[2];
  if (!file) throw new Error("usage: scribe-diarize.mjs <audio-file>");
  const apiKey = process.env.ELEVENLABS_API_KEY || process.env.XI_API_KEY;
  if (!apiKey) throw new Error("ELEVENLABS_API_KEY not set");

  const base = (process.env.SCRIBE_BASE_URL || "https://api.elevenlabs.io").replace(/\/+$/, "");
  const form = new FormData();
  form.set("model_id", process.env.SCRIBE_MODEL || "scribe_v2");
  form.set("diarize", "true");
  form.set("tag_audio_events", "true");
  form.set("timestamps_granularity", "word");
  const n = process.env.SCRIBE_NUM_SPEAKERS;
  if (n) form.set("num_speakers", n);
  form.set("file", new Blob([await readFile(file)]), basename(file));

  const res = await fetch(`${base}/v1/speech-to-text`, {
    method: "POST",
    headers: { "xi-api-key": apiKey },
    body: form,
    signal: AbortSignal.timeout(Number(process.env.SCRIBE_TIMEOUT_MS) || 170000),
  });
  if (!res.ok) {
    throw new Error(`scribe HTTP ${res.status}: ${(await res.text()).slice(0, 300)}`);
  }
  const out = formatDiarized(await res.json());
  if (!out) throw new Error("scribe returned an empty transcript");
  process.stdout.write(out + "\n");
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? "").href) {
  main(process.argv).catch((err) => {
    process.stderr.write(`scribe-diarize: ${err?.message ?? err}\n`);
    process.exit(1);
  });
}
