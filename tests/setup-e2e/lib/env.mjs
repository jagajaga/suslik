// SPDX-License-Identifier: AGPL-3.0-only
// The environment a child process gets: only what it needs to run, never the run's E2E_ keys.
// `gh` additionally gets its own token and config.

const BASE = ['PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'TZ', 'USER'];
const GH = ['GH_TOKEN', 'GITHUB_TOKEN', 'GH_HOST', 'GH_CONFIG_DIR', 'XDG_CONFIG_HOME'];

const pick = (env, keys) => Object.fromEntries(keys.filter((k) => env[k] !== undefined).map((k) => [k, env[k]]));

export const baseEnv = (env = process.env, extra = {}) => ({...pick(env, BASE), ...extra});
export const ghEnv = (env = process.env) => pick(env, [...BASE, ...GH]);
