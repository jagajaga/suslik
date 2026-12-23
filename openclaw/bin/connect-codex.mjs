// SPDX-License-Identifier: AGPL-3.0-only
// Only the one-time pairing code crosses the container boundary. The installed
// provider owns the credentials, including refresh. Keep the gateway online.
import { readFileSync } from 'node:fs';
const quiet = () => {};
const profileId = 'openai:suslik-codex';

// OpenClaw promotes the new profile even for credentialOnly. Pairing is
// independent of the owner's explicit account switch in ai_switch.py.
export async function pair(config, agentDir, login, storeApi) {
  let snapshot;
  const beforePersistentEffect = async () => {
    if (snapshot) return;
    const store = await storeApi.ensureAuthProfileStoreForLocalUpdateAsync(agentDir);
    snapshot = { prior: store.order?.openai?.slice() };
  };
  try {
    return await login({
      beforePersistentEffect, onModelAccessRequested: quiet,
      provider: 'openai', method: 'device-code', ownerPluginId: 'openai',
      credentialOnly: true, profileId, agent: 'main', config,
      runtime: { log: quiet, warn: quiet, error: quiet, exit () { throw Error(); } },
      prompter: {
        note: quiet, intro: quiet, outro: quiet, progress: () => ({ update: quiet, stop: quiet }),
        deviceCode: async ({ code }) => {
          if (!/^[A-Z0-9-]{6,24}$/.test(code)) throw Error();
          process.stdout.write(JSON.stringify({ code }) + '\n');
        },
      },
      isRemote: true, openUrl: quiet, signal: AbortSignal.timeout(900000),
    });
  } finally {
    if (snapshot) {
      const { prior } = snapshot;
      const configured = config.auth?.order?.openai;
      const base = prior?.length ? prior : configured?.length ? configured :
        Object.keys(config.auth?.profiles ?? {}).filter(id => config.auth.profiles[id].provider === 'openai');
      const promoted = [...new Set([profileId, ...base])];
      const saved = await storeApi.updateAuthProfileStoreWithLock({
        agentDir, saveOptions: { preserveOrderProfileIds: prior ?? [] },
        updater (store) {
          const order = store.order?.openai;
          // Only undo the SDK's own promotion. Preserve concurrent selections.
          if (order?.length !== promoted.length || !order.every((id, i) => id === promoted[i])) return false;
          if (prior) store.order.openai = prior;
          else delete store.order.openai;
          return true;
        },
      });
      if (!saved) throw Error('Could not restore account order');
    }
  }
}

if (import.meta.main) {
  try {
    const { runModelsAuthLoginFlow } = await import('/app/dist/plugin-sdk/provider-auth-login-flow-runtime.js');
    const { resolveAgentDir } = await import('/app/dist/plugin-sdk/agent-scope-runtime.js');
    const storeApi = await import('/app/dist/plugin-sdk/provider-auth.js');
    const config = JSON.parse(readFileSync('/home/node/.openclaw/openclaw.json', 'utf8'));
    config.plugins ??= {};
    config.plugins.allow = [...new Set([...(config.plugins.allow || []), 'openai'])];
    config.plugins.entries ??= {};
    config.plugins.entries.openai = { ...config.plugins.entries.openai, enabled: true };
    const result = await pair(config, resolveAgentDir(config, 'main'), runModelsAuthLoginFlow, storeApi);
    process.exit(result.profiles.some(p => p.provider === 'openai' && p.mode === 'oauth') ? 0 : 1);
  } catch {
    process.exit(1);
  }
}
