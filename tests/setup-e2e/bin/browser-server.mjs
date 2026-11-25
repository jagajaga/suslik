// SPDX-License-Identifier: AGPL-3.0-only
// The Playwright server of setup-e2e.yml, run inside the Playwright container. Its only password is
// its path, so the path must reach no argv (`ps` on the host shows the container's processes), no
// environment (/proc/PID/environ) and no log: it is read here from the file the job mounted
// read-only (a 0600 file under RUNNER_TEMP). Refuses to start without it, so a job that lost the
// secret fails instead of serving an open server. Prints host:port only.
import {readFileSync} from 'node:fs';
import {chromium} from 'playwright';

// the file's location is not a secret; the env var exists for the unit test only
const FILE = process.env.WS_PATH_FILE || '/run/ws-path';
const PORT = 3000;

let wsPath;
try {
  wsPath = readFileSync(FILE, 'utf8').trim();
} catch (e) {
  console.error(`browser-server: cannot read the secret path file ${FILE} (${e.code ?? 'error'}): refusing to start`);
  process.exit(1);
}
if (!/^[A-Za-z0-9_-]{32,}$/.test(wsPath)) {
  console.error(`browser-server: ${FILE} does not hold a path of 32 or more URL-safe characters: refusing to start`);
  process.exit(1);
}
const server = await chromium.launchServer({host: '0.0.0.0', port: PORT, wsPath});
console.log(`Listening on port ${PORT} (secret path)`);
for (const sig of ['SIGINT', 'SIGTERM']) process.on(sig, () => server.close().finally(() => process.exit(0)));
