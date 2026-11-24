// SPDX-License-Identifier: AGPL-3.0-only
// Deletes every Hetzner resource a setup end-to-end run made, and only those, in a project that
// carries the test-project marker. Time and sleeping are injected so the unit tests run instantly.
import {assertTestProject, HcloudError, MARKER_KEY_NAME} from './hcloud.mjs';

export const RUN_LABEL = 'suslik-e2e-run';
const KINDS = ['servers', 'ssh_keys', 'firewalls', 'primary_ips', 'volumes'];
const GRACE_MS = 60_000;

const defaultSleep = (ms) => new Promise((r) => setTimeout(r, ms));

export function selectDoomed(resources, {runId, runStartedAt, now, sweepAgeHours}) {
  const out = {};
  for (const kind of KINDS) {
    out[kind] = (resources[kind] ?? [])
      .filter((r) => !(kind === 'ssh_keys' && r.name === MARKER_KEY_NAME))
      .filter((r) => {
        const created = Date.parse(r.created);
        if (sweepAgeHours !== undefined) return now.getTime() - created > sweepAgeHours * 3_600_000;
        const label = (r.labels ?? {})[RUN_LABEL];
        if (label !== undefined) return label === runId;
        return created >= runStartedAt.getTime() - GRACE_MS;
      })
      .map((r) => r.id);
  }
  return out;
}

async function listResources(client) {
  const out = {};
  for (const kind of KINDS) out[kind] = await client.listAll(`/${kind}`, kind);
  return out;
}

// Locked, conflicting, rate-limited (429) and server-side errors are worth another try.
const retryable = (e) => e instanceof HcloudError && (e.status === 409 || e.status === 423 || e.status === 429 || e.code === 'locked' || e.status >= 500);
const empty = (byKind) => KINDS.every((k) => byKind[k].length === 0);

// Every delete of a pass goes out before any polling, servers first (all at once), then keys,
// firewalls, IPs and volumes once no server of the pass is left. The list and delete pass repeats
// while anything is left (a server created while the first list ran), up to `passes` times. The
// polls for servers to disappear share one budget (`pollTimeoutMs`) across all passes.
export async function cleanup(client, opts) {
  const {sleep = defaultSleep, retries = 10, retryDelayMs = 6000, pollIntervalMs = 5000, pollTimeoutMs = 300_000, passes = 3} = opts;
  await assertTestProject(client);
  const outcome = Object.fromEntries(KINDS.map((k) => [k, new Map()])); // id -> deleted (true) or failed (false)
  let pollRounds = Math.ceil(pollTimeoutMs / pollIntervalMs);

  async function remove(kind, id) {
    for (let attempt = 0; ; attempt++) {
      try {
        await client.del(`/${kind}/${id}`);
        return true;
      } catch (e) {
        if (e instanceof HcloudError && e.status === 404) return true;
        if (!retryable(e) || attempt >= retries) return false;
        await sleep(retryDelayMs);
      }
    }
  }

  // 'gone', 'there' or 'error' (an answer that is neither 404 nor worth another poll)
  async function serverState(id) {
    try {
      await client.get(`/servers/${id}`);
      return 'there';
    } catch (e) {
      if (e instanceof HcloudError && e.status === 404) return 'gone';
      return retryable(e) ? 'there' : 'error';
    }
  }

  async function removeServers(ids) {
    const accepted = await Promise.all(ids.map(async (id) => [id, await remove('servers', id)]));
    const pending = new Set();
    for (const [id, ok] of accepted) (ok ? pending.add(id) : outcome.servers.set(id, false));
    for (;;) {
      for (const id of [...pending]) {
        const state = await serverState(id);
        if (state !== 'there') {
          outcome.servers.set(id, state === 'gone');
          pending.delete(id);
        }
      }
      if (!pending.size || pollRounds <= 0) break;
      pollRounds--;
      await sleep(pollIntervalMs);
    }
    for (const id of pending) outcome.servers.set(id, false);
  }

  let doomed = selectDoomed(await listResources(client), opts);
  let remaining;
  for (let pass = 1; ; pass++) {
    await removeServers(doomed.servers);
    const serverLeft = doomed.servers.some((id) => outcome.servers.get(id) === false);
    for (const kind of KINDS.filter((k) => k !== 'servers')) {
      // Keys, firewalls, IPs and volumes can be attached to a server, so they wait until none is left.
      for (const id of doomed[kind]) outcome[kind].set(id, serverLeft ? false : await remove(kind, id));
    }
    remaining = selectDoomed(await listResources(client), opts);
    if (empty(remaining) || pass >= passes) break;
    doomed = remaining;
  }
  const deleted = {};
  const failed = {};
  for (const kind of KINDS) {
    // a failed delete whose resource is gone by the last list did go
    const entries = [...outcome[kind]].map(([id, ok]) => [id, ok || !remaining[kind].includes(id)]);
    deleted[kind] = entries.filter(([, ok]) => ok).map(([id]) => id);
    failed[kind] = entries.filter(([, ok]) => !ok).map(([id]) => id);
  }
  return {deleted, failed, remaining};
}

// Deletes one release and its tag. `gh(args) -> stdout`.
export async function dropRef({gh, repo, tag}) {
  await gh(['release', 'delete', tag, '--repo', repo, '--cleanup-tag', '--yes']);
}

// Deletes the e2e pre-releases (`v*-e2e.<runId>`): this run's, or in sweep mode every one older than
// the age. `gh(args) -> stdout`. Does nothing without a repository.
export async function dropReleases({gh, repo, runId, sweepAgeHours, now}) {
  if (!repo) return [];
  const list = JSON.parse(await gh(['release', 'list', '--repo', repo, '--limit', '200', '--json', 'tagName,createdAt,isPrerelease']));
  const dropped = [];
  for (const r of list) {
    if (!r.isPrerelease || !/^v.+-e2e\..+$/.test(r.tagName)) continue;
    const doomed = sweepAgeHours !== undefined
      ? now.getTime() - Date.parse(r.createdAt) > sweepAgeHours * 3_600_000
      : r.tagName.endsWith(`-e2e.${runId}`);
    if (!doomed) continue;
    await dropRef({gh, repo, tag: r.tagName});
    dropped.push(r.tagName);
  }
  return dropped;
}
