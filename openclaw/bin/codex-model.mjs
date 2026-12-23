// SPDX-License-Identifier: AGPL-3.0-only
// Ask the same Codex app-server that will handle turns. An API-key catalog
// or a cache from an earlier login cannot prove subscription availability.
import { spawn } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { createInterface } from 'node:readline';
import { once } from 'node:events';

export async function checkModel (child, profile, model) {
  const reader = createInterface({ input: child.stdout })[Symbol.asyncIterator]();
  let seq = 0;
  async function request (method, params) {
    const id = ++seq;
    child.stdin.write(JSON.stringify({ method, id, params }) + '\n');
    while (true) {
      const { done, value } = await reader.next();
      if (done) throw Error();
      const msg = JSON.parse(value);
      if (msg.id === id && !msg.method) {
        if (msg.error) throw Error();
        return msg.result;
      }
    }
  }
  if (profile?.type !== 'oauth' || !profile.accountId || profile.provider !== 'openai' || !profile.access) return false;
  await request('initialize', { capabilities: { experimentalApi: true },
    clientInfo: { name: 'suslik', version: '1' } });
  child.stdin.write(JSON.stringify({ method: 'initialized' }) + '\n');
  await request('account/login/start', { type: 'chatgptAuthTokens', accessToken: profile.access,
    chatgptAccountId: profile.accountId, chatgptPlanType: profile.chatgptPlanType });
  const account = (await request('account/read', {})).account;
  if (!account?.type?.startsWith('chatgpt')) return false;
  const result = await request('model/list', { includeHidden: false });
  return result.data.some(m => m.id === model && !m.hidden);
}

async function main () {
  const { ensureAuthProfileStoreForLocalUpdateAsync } = await import('/app/dist/plugin-sdk/provider-auth.js');
  const { resolveAgentDir } = await import('/app/dist/plugin-sdk/agent-scope-runtime.js');
  const { readFileSync } = await import('node:fs');
  const config = JSON.parse(readFileSync('/home/node/.openclaw/openclaw.json', 'utf8'));
  const [command, profileId, model] = process.argv.slice(2);
  const store = await ensureAuthProfileStoreForLocalUpdateAsync(resolveAgentDir(config, 'main'));
  const home = mkdtempSync(tmpdir() + '/suslik-model-');
  const env = { ...process.env, CODEX_HOME: home };
  delete env.OPENAI_API_KEY;
  delete env.CODEX_API_KEY;
  const child = spawn(command, ['app-server'], { cwd: home, env, stdio: ['pipe', 'pipe', 'ignore'] });
  const closed = once(child, 'close').catch(() => {});
  const timeout = setTimeout(() => child.kill('SIGKILL'), 25000);
  try {
    return await checkModel(child, store.profiles[profileId], model);
  } finally {
    child.kill();
    await closed;
    clearTimeout(timeout);
    rmSync(home, { force: true, recursive: true, maxRetries: 5 });
  }
}

if (import.meta.main) {
  try {
    process.exitCode = await main() ? 0 : 1;
  } catch {
    process.exitCode = 1;
  }
}
