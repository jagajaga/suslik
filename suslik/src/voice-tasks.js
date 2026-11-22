// SPDX-License-Identifier: AGPL-3.0-only

// Where a voice change was asked from, added to the meetings service's voice tasks as `asked`.
//
// Naming a voice (`POST …/speakers/<n>/name?async=true`, `…/voices/<id>/name?async=true`, not / merge) answers 202 with a
// task that the apps follow at GET /v1/voices/tasks[/<id>] (meetings/server/app/voice_tasks.py: steps saving → learning →
// searching k of N voices → relabelling k of K meetings, matches, result). The task says which voice it is about, but not
// which meeting and speaker the owner named, nor which person he picked: the voice can be merged into that person on the
// way, so an app that restarts mid-way (or another device) could not tell which row is being updated. The proxy sees
// both the request and the 202, so it keeps `{recording, speaker, voice, person, name, action, at}` per task id here and
// adds it to every task answer that passes through. In memory, like the meetings service's tasks (those last an hour; a
// naming takes seconds).

const KEEP = 200;
const KEEP_MS = 2 * 60 * 60 * 1000;
const MAX_BODY = 64 * 1024;

const SPEAKER = /^\/v1\/recordings\/([^/?#]+)\/speakers\/(\d+)\/(name|not)$/;
const VOICE = /^\/v1\/voices\/([^/?#]+)\/(name|not|merge)$/;
const TASKS = /^\/v1\/voices\/tasks(?:\/[^/?#]+)?$/;

const dec = (s) => { try { return decodeURIComponent(s); } catch { return s; } };
const str = (v) => (typeof v === 'string' && v.trim() ? v.trim().slice(0, 200) : null);

/** The voice change a proxied request asks for with ?async=true, or null. `rest` is the path after /api/v1/meetings. */
export function voiceChange (method, rest) {
  if (method !== 'POST') return null;
  const [p, q = ''] = rest.split('?');
  if (!new URLSearchParams(q).getAll('async').some((v) => v === 'true' || v === '1')) return null;
  let m = SPEAKER.exec(p);
  if (m) return { recording: dec(m[1]), speaker: Number(m[2]), voice: null, action: m[3] };
  m = VOICE.exec(p);
  if (m && dec(m[1]) !== 'tasks') return { recording: null, speaker: null, voice: dec(m[1]), action: m[2] };
  return null;
}

/** True for the task answers `asked` is added to. */
export function isTaskRead (method, rest) {
  return method === 'GET' && TASKS.test(rest.split('?')[0]);
}

export class VoiceTaskNotes {
  constructor ({ now = () => Date.now() } = {}) {
    this.now = now;
    this.byId = new Map();
  }

  /** The 202 of a change: remember what was asked (the JSON body the app sent) under the task's id. */
  remember (change, requestBody, task) {
    const id = task && typeof task.id === 'string' ? task.id : null;
    if (!id) return null;
    let b = {};
    try { b = requestBody?.length && requestBody.length <= MAX_BODY ? JSON.parse(requestBody.toString('utf8')) : {}; } catch { b = {}; }
    if (!b || typeof b !== 'object') b = {};
    const asked = {
      action: change.action,
      recording: change.recording,
      speaker: change.speaker,
      voice: change.voice,
      // the person picked: name → person_id, not → person, merge → into
      person: str(b.person_id) || str(b.person) || str(b.into),
      name: str(b.name),
      at: Math.round(this.now() / 1000),
    };
    this.byId.set(id, { asked, t: this.now() });
    this.prune();
    return asked;
  }

  asked (id) { return this.byId.get(id)?.asked ?? null; }

  /** A task answer (one task, or {tasks: [...]}) with `asked` on every task this gateway saw being asked. */
  annotate (body) {
    const add = (t) => {
      if (!t || typeof t !== 'object' || typeof t.id !== 'string') return t;
      const a = this.asked(t.id);
      return a && !t.asked ? { ...t, asked: a } : t;
    };
    if (body && Array.isArray(body.tasks)) return { ...body, tasks: body.tasks.map(add) };
    return add(body);
  }

  prune () {
    const cut = this.now() - KEEP_MS;
    for (const [id, v] of this.byId) if (v.t < cut) this.byId.delete(id);
    while (this.byId.size > KEEP) this.byId.delete(this.byId.keys().next().value);
  }
}

export const VOICE_TASK_MAX_BODY = MAX_BODY;
