// SPDX-License-Identifier: AGPL-3.0-only
// meeting-discuss-context: before every turn in a Telegram thread of the owner's chat, load the Meeting Sync
// recordings bound to that thread (if any) into the agent's context, so the answer never depends on the model
// remembering to look them up. See HOOK.md.
import { execFile } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const DISCUSS = join(dirname(fileURLToPath(import.meta.url)), "../../skills/meeting-discuss/discuss.py");
// The owner's direct chat is the "main" session; a topic in it is "<main>:thread:<chat id>:<topic id>".
const THREAD_KEY = /^agent:[^:]+:main:thread:[0-9-]+:([1-9][0-9]{0,9})$/;
// A Suslik app chat opened by "Discuss" in Meetings: suslik-gateway binds it to a discussion topic id in
// meeting-sync and creates its session as "agent:<id>:suslik:meeting:<topic>".
const SUSLIK_KEY = /^agent:[^:]+:suslik:meeting:([1-9][0-9]{0,9})$/;
export const FILE_NAME = "MEETING_DISCUSSION.md";
export const HIT_MS = 5 * 60_000; // a discussion topic: reload its context at most every 5 minutes
export const MISS_MS = 60_000; // an ordinary topic: ask again after a minute (it may have just been bound)
const TIMEOUT_MS = 8_000;

export function topicOf(sessionKey) {
  const key = typeof sessionKey === "string" ? sessionKey : "";
  const m = THREAD_KEY.exec(key) ?? SUSLIK_KEY.exec(key);
  return m ? m[1] : null;
}

/** `discuss.py context <topic>`: {ok: true, text} ("" = not a discussion) or {ok: false} (server unreachable…). */
export function runDiscuss(topic, script = DISCUSS) {
  return new Promise((resolve) => {
    execFile("python3", [script, "context", topic], { timeout: TIMEOUT_MS, maxBuffer: 1 << 20 }, (err, stdout) => {
      resolve(err ? { ok: false } : { ok: true, text: String(stdout) });
    });
  });
}

export function makeHandler({ load = runDiscuss, now = Date.now, cache = new Map(), log = console } = {}) {
  return async function handler(event) {
    if (event?.type !== "agent" || event.action !== "bootstrap") return;
    const ctx = event.context;
    const topic = topicOf(ctx?.sessionKey ?? event.sessionKey);
    if (!topic || !Array.isArray(ctx.bootstrapFiles)) return;
    let hit = cache.get(topic);
    if (!hit || now() - hit.at > (hit.text ? HIT_MS : MISS_MS)) {
      const got = await load(topic);
      if (!got.ok) {
        // Not cached: the next turn asks again; AGENTS.md's rule (discuss.py thread) is the fallback.
        log.warn(`[meeting-discuss-context] topic ${topic}: could not load its discussion`);
        if (!hit?.text) return;
      } else {
        hit = { text: got.text.trim(), at: now() };
        cache.set(topic, hit);
      }
    }
    if (!hit.text) return;
    const file = { name: FILE_NAME, path: join(ctx.workspaceDir ?? ".", FILE_NAME), content: hit.text, missing: false };
    // First, so the bootstrap budget can never cut it.
    ctx.bootstrapFiles = [file, ...ctx.bootstrapFiles.filter((f) => f?.name !== FILE_NAME)];
  };
}

export default makeHandler();
