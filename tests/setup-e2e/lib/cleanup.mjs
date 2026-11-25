// SPDX-License-Identifier: AGPL-3.0-only
// Deletes every Hetzner resource a setup end-to-end run made, and only those, in a project that
// carries the test-project marker. Time and sleeping are injected so the unit tests run instantly.
import {assertTestProject, HcloudError, MARKER_KEY_NAME} from './hcloud.mjs';

export const RUN_LABEL = 'suslik-e2e-run';
const KINDS = ['servers', 'ssh_keys', 'firewalls', 'primary_ips', 'volumes'];
const GRACE_MS = 60_000;

const defaultSleep = (ms) => new Promise((r) => setTimeout(r, ms));

// The whole of a cleanup (retries, polls and passes) fits this budget, so that it ends inside the
// 10 min the workflows give their cleanup and sweep steps: past it nothing new is tried, what is
// left is reported failed and the next sweep takes it. One request still in flight and the final
// listing (one request per kind, each at most REQUEST_TIMEOUT_MS) come on top; the budget test in
// tests/test_workflows.py adds them up against the step timeouts.
export const CLEANUP_BUDGET_MS = 360_000;
// How long a resource whose delete failed may take to go by itself (a server's own primary IPs).
export const SETTLE_MS = 150_000;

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
// polls for servers to disappear share one budget (`pollTimeoutMs`) across all passes, and all of
// it shares `budgetMs` (CLEANUP_BUDGET_MS): no retry, poll or pass starts that would end past it.
export async function cleanup(client, opts) {
  const {sleep = defaultSleep, clock = Date.now, budgetMs = CLEANUP_BUDGET_MS, retries = 10, retryDelayMs = 6000, pollIntervalMs = 5000, pollTimeoutMs = 300_000, passes = 3,
    settleMs = SETTLE_MS} = opts;
  const deadline = clock() + budgetMs;
  const fits = (ms) => clock() + ms <= deadline;
  await assertTestProject(client);
  const outcome = Object.fromEntries(KINDS.map((k) => [k, new Map()])); // id -> deleted (true) or failed (false)
  const reasons = Object.fromEntries(KINDS.map((k) => [k, new Map()])); // id -> why its last delete failed (no value, ids only)
  let pollRounds = Math.ceil(pollTimeoutMs / pollIntervalMs);

  async function remove(kind, id) {
    for (let attempt = 0; ; attempt++) {
      if (!fits(0)) return false;
      try {
        await client.del(`/${kind}/${id}`);
        return true;
      } catch (e) {
        if (e instanceof HcloudError && e.status === 404) return true;
        reasons[kind].set(id, e instanceof HcloudError ? `HTTP ${e.status} ${e.code}` : (e?.name ?? 'error'));
        if (!retryable(e) || attempt >= retries || !fits(retryDelayMs)) return false;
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
      if (!pending.size || pollRounds <= 0 || !fits(pollIntervalMs)) break;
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
    if (empty(remaining) || pass >= passes || !fits(0)) break;
    doomed = remaining;
  }
  // Hetzner deletes a server's own primary IPs (auto_delete) a little after the server, and refuses
  // to delete them itself meanwhile (2026-11-25: four IPs "failed", gone a minute later). What failed
  // is given that time to go before it counts as left over.
  const failedIds = () => KINDS.flatMap((k) => [...outcome[k]].filter(([, ok]) => !ok).map(([id]) => `${k}/${id}`));
  const stillThere = () => failedIds().filter((key) => {
    const [kind, id] = key.split('/');
    return remaining[kind].includes(Number(id));
  });
  for (let rounds = Math.ceil(settleMs / pollIntervalMs); stillThere().length && rounds > 0 && fits(pollIntervalMs); rounds--) {
    await sleep(pollIntervalMs);
    remaining = selectDoomed(await listResources(client), opts);
  }
  const deleted = {};
  const failed = {};
  for (const kind of KINDS) {
    // a failed delete whose resource is gone by the last list did go
    const entries = [...outcome[kind]].map(([id, ok]) => [id, ok || !remaining[kind].includes(id)]);
    deleted[kind] = entries.filter(([, ok]) => ok).map(([id]) => id);
    failed[kind] = entries.filter(([, ok]) => !ok).map(([id]) => id);
  }
  const why = Object.fromEntries(KINDS.map((k) => [k, Object.fromEntries(failed[k].map((id) => [id, reasons[k].get(id) ?? 'its server stayed']))]));
  return {deleted, failed, remaining, why};
}

// Deletes one release and its tag. `gh(args) -> stdout`. A release that does not exist (a run that
// stopped before `gh release create`, or one already swept) is nothing to delete, not a failure.
export async function dropRef({gh, repo, tag}) {
  try {
    await gh(['release', 'delete', tag, '--repo', repo, '--cleanup-tag', '--yes']);
  } catch (e) {
    if (/\brelease not found\b/i.test(`${e?.stderr ?? ''}\n${e?.message ?? ''}`)) return;
    throw e;
  }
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
