// SPDX-License-Identifier: AGPL-3.0-only
// What the test project holds, after everything else (setup-e2e.yml's last step):
//   node bin/inventory.mjs
// Lists every server, volume, primary IP, firewall and SSH key of the project (ids, names and labels
// only) and exits 1 unless the project holds nothing but the marker key. Env: E2E_HCLOUD_TOKEN.
// Deletes nothing: a leftover is for a person to look at (and for the sweep).
import {appendFile} from 'node:fs/promises';
import {fileURLToPath} from 'node:url';
import {createClient, assertTestProject, MARKER_KEY_NAME} from '../lib/hcloud.mjs';
import {Secrets} from '../lib/redact.mjs';

export const KINDS = ['servers', 'volumes', 'primary_ips', 'firewalls', 'ssh_keys'];

export async function main({env = process.env, fetch = globalThis.fetch, stdout = console.log, stderr = console.error} = {}) {
  const secrets = new Secrets();
  secrets.add('hcloud-token', env.E2E_HCLOUD_TOKEN);
  const out = (l) => stdout(secrets.redact(l));
  const err = (l) => stderr(secrets.redact(l));
  if (!env.E2E_HCLOUD_TOKEN) {
    err('E2E_HCLOUD_TOKEN is not set');
    return 2;
  }
  const client = createClient({token: env.E2E_HCLOUD_TOKEN, fetch});
  let lines;
  let extra = 0;
  try {
    await assertTestProject(client);
    lines = [];
    for (const kind of KINDS) {
      const items = await client.listAll(`/${kind}`, kind);
      const others = items.filter((r) => !(kind === 'ssh_keys' && r.name === MARKER_KEY_NAME));
      extra += others.length;
      const marker = items.length - others.length;
      lines.push(`${kind}: ${others.length}${marker ? ` (and the marker key)` : ''}`);
      for (const r of others) lines.push(`  ${kind} ${r.id} ${r.name ?? ''} ${JSON.stringify(r.labels ?? {})} created ${r.created ?? '?'}`);
    }
  } catch (e) {
    err(`inventory: ${e.name}: ${e.message}`);
    return 1;
  }
  const verdict = extra === 0 ? 'the test project holds nothing but the marker key' : `the test project holds ${extra} leftover resource(s)`;
  for (const l of [...lines, verdict]) out(l);
  if (env.GITHUB_STEP_SUMMARY) {
    await appendFile(env.GITHUB_STEP_SUMMARY, `\n### test project afterwards\n\n${verdict}.\n\n\`\`\`\n${secrets.redact(lines.join('\n'))}\n\`\`\`\n`).catch(() => {});
  }
  return extra === 0 ? 0 : 1;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) process.exit(await main());
