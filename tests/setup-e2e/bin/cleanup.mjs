// SPDX-License-Identifier: AGPL-3.0-only
// node bin/cleanup.mjs --run-id ID --run-started ISO [--repo OWNER/NAME]
// node bin/cleanup.mjs --sweep --older-than-hours N [--repo OWNER/NAME]     N >= 2 (MIN_SWEEP_HOURS)
// node bin/cleanup.mjs --sweep --any-age [--repo OWNER/NAME]
// Token from E2E_HCLOUD_TOKEN. Exit 0 clean, 1 if anything failed or remains, 2 on bad usage.
// A sweep never takes less than MIN_SWEEP_HOURS, which is above the 90 min a setup-e2e job may
// run, so it cannot delete the servers of a run in progress. --any-age deletes everything in the
// test project whatever its age: only for the cancel drill (the release-day runbook in the maintainers' private repository), never while a
// setup-e2e run is active. Everything printed is redacted of the tokens.
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {fileURLToPath} from 'node:url';
import {createClient} from '../lib/hcloud.mjs';
import {cleanup, dropReleases} from '../lib/cleanup.mjs';
import {ghEnv} from '../lib/env.mjs';
import {Secrets} from '../lib/redact.mjs';

export const MIN_SWEEP_HOURS = 2;
const run = promisify(execFile);
const defaultGh = async (args, env = process.env) => (await run(env.GH || 'gh', args, {env: ghEnv(env)})).stdout;

function parseArgs(argv) {
  const o = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--sweep') o.sweep = true;
    else if (a === '--any-age') o.anyAge = true;
    else if (['--run-id', '--run-started', '--older-than-hours', '--repo'].includes(a) && i + 1 < argv.length) o[a.slice(2)] = argv[++i];
    else throw new Error(`unknown or incomplete argument: ${a}`);
  }
  return o;
}

export async function main(argv, {env = process.env, fetch = globalThis.fetch, now = new Date(), sleep, gh = (a) => defaultGh(a, env), stdout: rawOut = console.log, stderr: rawErr = console.error} = {}) {
  const secrets = new Secrets();
  secrets.add('hcloud-token', env.E2E_HCLOUD_TOKEN);
  secrets.add('gh-token', env.GH_TOKEN);
  const stdout = (l) => rawOut(secrets.redact(l));
  const stderr = (l) => rawErr(secrets.redact(l));
  let o;
  try {
    o = parseArgs(argv);
  } catch (e) {
    stderr(e.message);
    return 2;
  }
  const hours = o['older-than-hours'] === undefined ? undefined : Number(o['older-than-hours']);
  const runStartedAt = o['run-started'] ? new Date(o['run-started']) : undefined;
  let opts;
  if (o.sweep && !o['run-id'] && o.anyAge && hours === undefined) opts = {sweepAgeHours: 0, now};
  else if (o.sweep && !o['run-id'] && !o.anyAge && Number.isFinite(hours) && hours >= MIN_SWEEP_HOURS) opts = {sweepAgeHours: hours, now};
  else if (!o.sweep && !o.anyAge && o['run-id'] && runStartedAt && !Number.isNaN(runStartedAt.getTime())) opts = {runId: o['run-id'], runStartedAt, now};
  else {
    stderr(`usage: --run-id ID --run-started ISO | --sweep --older-than-hours N (N >= ${MIN_SWEEP_HOURS}) | --sweep --any-age  [--repo OWNER/NAME]`);
    return 2;
  }
  if (!env.E2E_HCLOUD_TOKEN) {
    stderr('E2E_HCLOUD_TOKEN is not set');
    return 2;
  }
  if (sleep) opts.sleep = sleep;
  if (o.anyAge) stderr('sweeping the test project regardless of age (--any-age): never while a setup-e2e run is active');

  let bad = false;
  try {
    const res = await cleanup(createClient({token: env.E2E_HCLOUD_TOKEN, fetch}), opts);
    for (const [kind, ids] of Object.entries(res.deleted)) if (ids.length) stdout(`deleted ${kind}: ${ids.join(', ')}`);
    for (const group of ['failed', 'remaining']) {
      for (const [kind, ids] of Object.entries(res[group])) {
        if (ids.length) {
          stderr(`${group} ${kind}: ${ids.map((id) => (group === 'failed' && res.why?.[kind]?.[id] ? `${id} (${res.why[kind][id]})` : id)).join(', ')}`);
          bad = true;
        }
      }
    }
  } catch (e) {
    stderr(`cleanup: ${e.name}: ${e.message}`);
    bad = true;
  }
  try {
    const dropped = await dropReleases({gh, repo: o.repo, runId: opts.runId, sweepAgeHours: opts.sweepAgeHours, now});
    if (dropped.length) stdout(`dropped releases: ${dropped.join(', ')}`);
  } catch (e) {
    stderr(`releases: ${e.message}`);
    bad = true;
  }
  return bad ? 1 : 0;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) process.exit(await main(process.argv.slice(2)));
