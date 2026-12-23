// SPDX-License-Identifier: AGPL-3.0-only
// Only the one-time pairing code crosses the container boundary. The installed
// provider owns the credentials, including refresh. Keep the gateway online.
import { readFileSync } from 'node:fs';
import { runModelsAuthLoginFlow } from '/app/dist/plugin-sdk/provider-auth-login-flow-runtime.js';

const quiet = () => {};
const config = JSON.parse(readFileSync('/home/node/.openclaw/openclaw.json', 'utf8'));
config.plugins ??= {};
config.plugins.allow = [...new Set([...(config.plugins.allow || []), 'openai'])];
config.plugins.entries ??= {};
config.plugins.entries.openai = { ...config.plugins.entries.openai, enabled: true };
try {
  const result = await runModelsAuthLoginFlow({
    provider: 'openai', method: 'device-code', ownerPluginId: 'openai',
    credentialOnly: true, profileId: 'openai:suslik-codex', agent: 'main', config,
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
  process.exit(result.profiles.some(p => p.provider === 'openai' && p.mode === 'oauth') ? 0 : 1);
} catch {
  process.exit(1);
}
