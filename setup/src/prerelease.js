// SPDX-License-Identifier: AGPL-3.0-only
// Everything that exists only in pre-release builds (contract §6): the token field, the token in
// the answers and the Linux command that reads it. Bundled only with --prerelease (see build.mjs).
import { valueOk } from './ai.js';
import { registerPrerelease } from './hooks.js';
import { registerSecretKey } from './wire.js';

const PRERELEASE_URL_RE = new RegExp('^https://[^\\s"\'$`;|&<>()]+$');

function prereleaseLinuxCommand(info, setupCode) {
  if (!PRERELEASE_URL_RE.test(info.setupUrl ?? '')) throw new Error('bad setup url');
  return 'curl -fsSL -H "Authorization: Bearer $SUSLIK_FETCH_TOKEN" -H "Accept: application/octet-stream" ' + info.setupUrl
    + ' | sudo SUSLIK_FETCH_TOKEN="$SUSLIK_FETCH_TOKEN" sh -s -- ' + setupCode;
}

function prereleaseAnswerEvents(form) {
  if (typeof form.downloadToken !== 'string' || form.downloadToken === '' || !valueOk(form.downloadToken)) throw new Error('a pre-release build needs a usable download token');
  return [{ kind: 'setSecret', key: 'fetchToken', value: form.downloadToken }];
}

export function renderPrereleaseToken(deps) {
  return deps.field({ label: 'GitHub token (testing only)', testid: 'prerelease-fetch-token', secret: true, onInput: (value) => deps.emit({ kind: 'setSecret', key: 'fetchToken', value }) });
}

registerSecretKey('fetchToken', 5);
registerPrerelease({
  linuxCommand: prereleaseLinuxCommand,
  linuxNote: 'Set SUSLIK_FETCH_TOKEN in this shell first.',
  answerEvents: prereleaseAnswerEvents,
  renderToken: renderPrereleaseToken,
  // what step 2's line under Continue says while the token is missing: the field, by its name and place
  tokenHint: 'This is a test build: paste a GitHub token in the last field of this step, "GitHub token (testing only)", to go on.',
});
