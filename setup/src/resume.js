// SPDX-License-Identifier: AGPL-3.0-only
// What a reload, or the page opened again after the tab was closed, needs to find the billed
// server again (localStorage). No token and no AI key, ever. Cleared once the result is saved
// ("I saved them") or the server is deleted.
const RESUME_KEY = 'suslik-setup';
const RESUME_FIELDS = ['provider', 'serverId', 'serverName', 'setupCode', 'namePrefix', 'createdAt'];

function resumeStore(store) {
  return store ?? globalThis.localStorage;
}

export function saveResume(record, store) {
  const kept = {};
  for (const name of RESUME_FIELDS) kept[name] = record[name] ?? null;
  resumeStore(store).setItem(RESUME_KEY, JSON.stringify(kept));
}

export function loadResume(store) {
  let parsed = null;
  try {
    parsed = JSON.parse(resumeStore(store).getItem(RESUME_KEY));
  } catch (e) {
    return null;
  }
  if (parsed === null || typeof parsed !== 'object') return null;
  if (typeof parsed.serverName !== 'string' || typeof parsed.provider !== 'string') return null;
  const kept = {};
  for (const name of RESUME_FIELDS) kept[name] = parsed[name] ?? null;
  return kept;
}

export function clearResume(store) {
  resumeStore(store).removeItem(RESUME_KEY);
}
