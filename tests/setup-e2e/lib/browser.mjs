// SPDX-License-Identifier: AGPL-3.0-only
// The run's Chromium. A real run drives the browser of a Playwright server in the pinned Playwright
// image (setup-e2e.yml starts it on Docker's bridge network and hands over E2E_BROWSER_WS): on the CI
// box Docker adds and removes host interfaces many times a minute, and a Chromium on the host fails
// requests in flight with net::ERR_NETWORK_CHANGED (run 45667015926, the page's POST /v1/servers).
// In the container Chromium sees only its own eth0. Only the browser is there: the harness, its
// secrets, its routes (the built page is served from here), screenshots and cleanup stay on the host.
// A dry run may launch a local Chromium: its fakes listen on the host's loopback.
import {baseEnv} from './env.mjs';

export const BROWSER_WS = 'E2E_BROWSER_WS';

// ws://127.0.0.1:PORT/ only: the server is published on the host's loopback, nowhere else.
export function browserEndpoint(env) {
  const ws = env[BROWSER_WS];
  if (ws === undefined || ws === '') return null;
  let u;
  try {
    u = new URL(ws);
  } catch {
    throw new Error(`${BROWSER_WS} is not a URL`);
  }
  if (u.protocol !== 'ws:' || !['127.0.0.1', '[::1]', 'localhost'].includes(u.hostname) || !u.port) {
    throw new Error(`${BROWSER_WS} must be ws://127.0.0.1:PORT/ (the container's server, published on the loopback)`);
  }
  return u.href;
}

// `chromium` is Playwright's; `log` gets one line saying where the browser runs.
export async function startBrowser({chromium, env, dry, log}) {
  const ws = browserEndpoint(env);
  if (ws) {
    const browser = await chromium.connect(ws, {timeout: 60_000});
    log(`browser: Chromium ${browser.version()} in the Playwright container (server at ${ws})`);
    return browser;
  }
  if (!dry) throw new Error(`a real run drives Chromium in the Playwright container: ${BROWSER_WS} is not set`);
  // Playwright's own signal handlers would close the browser and exit(130) at once, killing the
  // cleanup half way through: the run's handlers close the browser themselves.
  const browser = await chromium.launch({env: baseEnv(), handleSIGINT: false, handleSIGTERM: false, handleSIGHUP: false});
  log(`browser: Chromium ${browser.version()} on this host (dry run)`);
  return browser;
}
