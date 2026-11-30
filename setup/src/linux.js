// SPDX-License-Identifier: AGPL-3.0-only
// The Linux path: the one command, and what to do with the status the new server reports.
import { prereleaseHooks } from './hooks.js';

// vX.Y.Z, or a pre-release tag such as v1.2.3-e2e.42 (contract §6): only [0-9A-Za-z.-] after the dash.
const RELEASE_TAG = new RegExp('^v\\d+\\.\\d+\\.\\d+(-[0-9A-Za-z.]+)?$');
const SETUP_CODE = new RegExp('^[A-Z2-7]{52}$');

// info: the build info ({ release, prerelease, setupUrl }); setupCode: 52 base32 characters.
export function linuxCommand(info, setupCode) {
  if (!SETUP_CODE.test(setupCode)) throw new Error('bad setup code');
  if (info.prerelease) {
    const hooks = prereleaseHooks();
    if (hooks === null) throw new Error('this build has no pre-release support');
    return hooks.linuxCommand(info, setupCode);
  }
  if (!RELEASE_TAG.test(info.release ?? '')) throw new Error('bad release tag');
  return 'curl -fsSL https://github.com/jagajaga/suslik/releases/download/' + info.release + '/setup.sh | sudo sh -s -- ' + setupCode;
}

// Said before the command: the page and Let's Encrypt connect to the machine (setup.sh stops on a private address).
export const LINUX_REACHABLE = 'The machine needs a public IP address, with ports 80 and 443 reachable from the internet. '
  + 'Behind a router or a cloud\'s NAT (a home server, an AWS or Google Cloud VM), forward both ports to it and set '
  + 'SUSLIK_PUBLIC_NAME in /etc/suslik/answers.env, as the install guide says.';

// What the Linux card shows: the command, the note and the checksum of setup.sh from the build.
export function linuxCardModel(info, setupCode) {
  return {
    command: linuxCommand(info, setupCode),
    note: info.prerelease ? prereleaseHooks()?.linuxNote ?? null : null,
    sha256: info.setupSha256 ?? null,
    serverLabel: 'Paste the address setup.sh prints',
  };
}

// The pasted address becomes the setLinuxServer event.
export function linuxServerEvent(text) {
  return { kind: 'setLinuxServer', text };
}

// A status from the new server: send the answers once when it asks for them.
export function linuxStatusEvent(status, answersSent) {
  if (!answersSent && status && status.action && status.action.kind === 'answers') return { kind: 'sendLinuxAnswers' };
  return null;
}

export function renderLinux(model, deps) {
  return deps.card('Run it on your own Linux machine', [
    deps.message(LINUX_REACHABLE, 'note'),
    model.note ? deps.message(model.note) : null,
    deps.codeBlock(model.command, 'linux-command'),
    deps.message(model.sha256 ? 'setup.sh SHA-256, to check it before running it:' : 'setup.sh SHA-256: not available in this build', 'note'),
    model.sha256 ? deps.codeBlock(model.sha256, 'linux-checksum') : null,
    deps.field({ label: model.serverLabel, testid: 'linux-server', onInput: (text) => deps.emit(linuxServerEvent(text)) }),
  ]);
}
