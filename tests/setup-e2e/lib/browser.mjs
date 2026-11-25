// SPDX-License-Identifier: AGPL-3.0-only
// The run's Chromium. A real run drives the browser of a Playwright server in the pinned Playwright
// image (setup-e2e.yml starts it on Docker's bridge network and hands over E2E_BROWSER_WS and the file with its secret path): on the CI
// box Docker adds and removes host interfaces many times a minute, and a Chromium on the host fails
// requests in flight with net::ERR_NETWORK_CHANGED (run 45667015926, the page's POST /v1/servers).
// In the container Chromium sees only its own eth0. Only the browser is there: the harness, its
// secrets, its routes (the built page is served from here), screenshots and cleanup stay on the host.
// A dry run may launch a local Chromium: its fakes listen on the host's loopback.
import {readFileSync} from 'node:fs';
import {baseEnv} from './env.mjs';

export const BROWSER_WS = 'E2E_BROWSER_WS';
// The server's path is its only password (bin/browser-server.mjs: any process that connects to it
// controls the browser, and the box is shared). It lives in a 0600 file under RUNNER_TEMP, never in
// an argv, an environment variable or a log line: E2E_BROWSER_WS_FILE names the file.
export const BROWSER_WS_FILE = 'E2E_BROWSER_WS_FILE';

// The secret path from the file: 128+ bits of [A-Za-z0-9_-], one line.
export function readWsPath(file, readFile = readFileSync) {
  let raw;
  try {
    raw = readFile(file, 'utf8');
  } catch (e) {
    throw new Error(`${BROWSER_WS_FILE}: cannot read the server's path file (${e.code ?? 'error'}): ${file}`);
  }
  const p = String(raw).trim();
  if (!/^[A-Za-z0-9_-]{32,}$/.test(p)) throw new Error(`${BROWSER_WS_FILE}: ${file} does not hold a path of 32 or more URL-safe characters`);
  return p;
}

// ws://127.0.0.1:PORT/ only: the server is published on the host's loopback, nowhere else.
// Returns {url, shown}: `url` carries the secret path and goes to chromium.connect only; `shown`
// is host:port, the only form that may be printed. null when no server is configured.
export function browserEndpoint(env, readFile) {
  const ws = env[BROWSER_WS];
  if (ws === undefined || ws === '') return null;
  let u;
  try {
    u = new URL(ws);
  } catch {
    throw new Error(`${BROWSER_WS} is not a URL`);
  }
  if (u.protocol !== 'ws:' || !['127.0.0.1', '[::1]', 'localhost'].includes(u.hostname) || !u.port || u.pathname !== '/') {
    throw new Error(`${BROWSER_WS} must be ws://127.0.0.1:PORT/ (the container's server, published on the loopback; the secret path is in ${BROWSER_WS_FILE})`);
  }
  const file = env[BROWSER_WS_FILE];
  if (file === undefined || file === '') throw new Error(`${BROWSER_WS_FILE} is not set: the server's secret path file`);
  const path = readWsPath(file, readFile);
  return {url: `ws://${u.host}/${path}`, shown: `ws://${u.host}/`};
}

// `chromium` is Playwright's; `log` gets one line saying where the browser runs.
export async function startBrowser({chromium, env, dry, log}) {
  const ep = browserEndpoint(env);
  if (ep) {
    const browser = await chromium.connect(ep.url, {timeout: 60_000});
    log(`browser: Chromium ${browser.version()} in the Playwright container (server at ${ep.shown})`);
    return browser;
  }
  if (!dry) throw new Error(`a real run drives Chromium in the Playwright container: ${BROWSER_WS} is not set`);
  // Playwright's own signal handlers would close the browser and exit(130) at once, killing the
  // cleanup half way through: the run's handlers close the browser themselves.
  const browser = await chromium.launch({env: baseEnv(), handleSIGINT: false, handleSIGTERM: false, handleSIGHUP: false});
  log(`browser: Chromium ${browser.version()} on this host (dry run)`);
  return browser;
}
