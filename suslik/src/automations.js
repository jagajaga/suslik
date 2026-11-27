// SPDX-License-Identifier: AGPL-3.0-only

// OpenClaw automations (cron jobs) as they relate to one chat: which ones report to it, and listing them.
// Used wherever a chat's conversation moves to another chat (tidy.js combining chats, new-thread.js continuing part
// of a chat in a new one): an automation bound to the old chat's session may only move with the owner's yes.

const clip = (s, n) => {
  const t = String(s || '').replace(/\s+/g, ' ').trim();
  return (t.length > n ? t.slice(0, n - 1) + '…' : t).toWellFormed();
};

/** The Telegram topic of a mirrored chat's session (agent:main:main:thread:<chat>:<topic>), else ''. */
export function topicOf (sessionKey) {
  const m = /:thread:[^:]+:(\d+)$/.exec(String(sessionKey || ''));
  return m ? m[1] : '';
}

/**
 * Enabled OpenClaw automations bound to a chat with this session key: [{id, name, movable}]. A job targeting the session
 * ("session:<key>") can be moved to another session; one bound to the conversation that created it (its sessionKey) or
 * delivering to the chat's Telegram topic cannot (OpenClaw keeps that binding).
 */
export function boundJobs (jobs, sessionKey) {
  if (!sessionKey || sessionKey.startsWith('draft:')) return [];
  const topic = topicOf(sessionKey);
  const out = [];
  for (const j of jobs || []) {
    if (!j || j.enabled === false) continue;
    const name = clip(j.displayName || j.name || 'automation', 60);
    if (j.sessionTarget === `session:${sessionKey}`) { out.push({ id: j.id, name, movable: true }); continue; }
    const d = j.delivery || {};
    const toTopic = topic && (String(d.threadId ?? '') === topic || new RegExp(`:topic:${topic}$`).test(String(d.to || '')));
    if (j.sessionKey === sessionKey || toTopic) out.push({ id: j.id, name, movable: false });
  }
  return out;
}

/** Every enabled OpenClaw automation (cron.list, all pages). Throws when the bot is not reachable. */
export async function listCronJobs (oc) {
  const jobs = [];
  for (let offset = 0; offset < 5000;) {
    const r = await oc.request('cron.list', { includeDisabled: false, limit: 200, offset });
    const page = Array.isArray(r) ? r : (r?.jobs || []);
    jobs.push(...page);
    if (page.length < 200 || r?.hasMore === false) break;
    offset += page.length;
  }
  return jobs;
}
