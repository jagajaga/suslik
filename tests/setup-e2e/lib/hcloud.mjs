// SPDX-License-Identifier: AGPL-3.0-only
// A minimal Hetzner Cloud API client for the setup end-to-end harness. No dependencies; fetch is
// injectable so the unit tests need no network.

export const MARKER_KEY_NAME = 'suslik-e2e-project-marker';
const DEFAULT_BASE = 'https://api.hetzner.cloud/v1';
// No request may hang: a cleanup has to end inside its step (lib/cleanup.mjs CLEANUP_BUDGET_MS).
export const REQUEST_TIMEOUT_MS = 20_000;

export class HcloudError extends Error {
  constructor(status, code, message) {
    super(message);
    this.name = 'HcloudError';
    this.status = status;
    this.code = code;
  }
}

export class NotTestProject extends Error {
  constructor(message) {
    super(message);
    this.name = 'NotTestProject';
  }
}

export function createClient({token, fetch: fetchImpl = globalThis.fetch, base = DEFAULT_BASE, timeoutMs = REQUEST_TIMEOUT_MS}) {
  async function request(method, path, body) {
    const headers = {Authorization: `Bearer ${token}`};
    const init = {method, headers, signal: AbortSignal.timeout(timeoutMs)};
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    const res = await fetchImpl(base + path, init);
    const text = await res.text();
    let json = null;
    if (text) {
      try {
        json = JSON.parse(text);
      } catch {
        json = null;
      }
    }
    if (!res.ok) {
      const err = (json && json.error) || {};
      throw new HcloudError(res.status, err.code ?? 'unknown', err.message ?? `HTTP ${res.status}`);
    }
    return json;
  }

  async function listAll(path, key) {
    const out = [];
    const sep = path.includes('?') ? '&' : '?';
    let page = 1;
    while (page) {
      const json = await request('GET', `${path}${sep}page=${page}`);
      out.push(...(json[key] ?? []));
      page = json.meta?.pagination?.next_page ?? null;
    }
    return out;
  }

  return {
    get: (path) => request('GET', path),
    post: (path, body) => request('POST', path, body ?? {}),
    put: (path, body) => request('PUT', path, body ?? {}),
    del: (path) => request('DELETE', path),
    listAll,
  };
}

// The harness may only act in a project that carries the marker SSH key; anything else is refused.
export async function assertTestProject(client) {
  const json = await client.get(`/ssh_keys?name=${encodeURIComponent(MARKER_KEY_NAME)}`);
  const n = json.ssh_keys?.length ?? 0;
  if (n !== 1) {
    throw new NotTestProject(`refusing to run: expected exactly one "${MARKER_KEY_NAME}" key in the project, found ${n}`);
  }
}
