// SPDX-License-Identifier: AGPL-3.0-only
// The Linux path: the one command, and what to do with the status the new server reports.
import { prereleaseHooks } from './hooks.js';

// vX.Y.Z, or a pre-release tag such as v1.2.3-e2e.42 (contract §6): only [0-9A-Za-z.-] after the dash.
const RELEASE_TAG = new RegExp('^v\\d+\\.\\d+\\.\\d+(-[0-9A-Za-z.]+)?$');
const SETUP_CODE = new RegExp('^[A-Z2-7]{52}$');
const SHA256 = new RegExp('^[0-9a-f]{64}$');
const LINUX_AFTER_SPACE = new RegExp('(?<= )');
const LINUX_AFTER_SLASH = new RegExp('(?<=/)(?!/)');
const LINUX_HASH_HALF = new RegExp('(?<=[0-9a-f]{32})(?=[0-9a-f]{32})');
// Where setup.sh is saved before it runs: the user's current directory, never a shared /tmp.
const LINUX_FILE = 'suslik-setup.sh';

// info: the build info ({ release, prerelease, setupUrl, setupSha256 }); setupCode: 52 base32 characters.
// A release build's command downloads setup.sh, checks it against the SHA-256 the page shows and only
// then runs it: a failed download stops it with curl's error (a pipe into sh ran nothing and said
// nothing), and the check is the command's own, not a step left to the reader.
// opts.publicIp: the machine sits behind a router or NAT; this is the public address its ports 80 and 443 are
// forwarded from (setup.sh --public-ip: nothing to edit on the machine by hand).
export function linuxCommand(info, setupCode, opts = {}) {
  if (!SETUP_CODE.test(setupCode)) throw new Error('bad setup code');
  const ip = opts.publicIp ?? '';
  if (ip !== '' && linuxPublicIpProblem(ip) !== null) throw new Error('bad public address');
  const flags = ip === '' ? '' : ' --public-ip ' + ip;
  if (info.prerelease) {
    const hooks = prereleaseHooks();
    if (hooks === null) throw new Error('this build has no pre-release support');
    return hooks.linuxCommand(info, setupCode) + flags;
  }
  if (!RELEASE_TAG.test(info.release ?? '')) throw new Error('bad release tag');
  const url = 'https://github.com/jagajaga/suslik/releases/download/' + info.release + '/setup.sh';
  const sha = info.setupSha256 ?? null;
  if (sha !== null && !SHA256.test(sha)) throw new Error('bad setup.sh checksum');
  const check = sha === null ? '' : ' && echo \'' + sha + '  ' + LINUX_FILE + '\' | sha256sum -c -';
  return 'curl -fsSLo ' + LINUX_FILE + ' ' + url + check + ' && sudo sh ' + LINUX_FILE + ' ' + setupCode + flags;
}

const LINUX_IPV4 = new RegExp('^(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])(\\.(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])){3}$');

// What is wrong with a typed public address, or null. A private or local one cannot be reached from the internet.
export function linuxPublicIpProblem(text) {
  const t = typeof text === 'string' ? text.trim() : '';
  if (!LINUX_IPV4.test(t)) return 'Type the public IPv4 address, like 203.0.113.7.';
  const [a, b] = t.split('.').map(Number);
  if (a === 10 || a === 127 || a === 0 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168) || (a === 169 && b === 254) || (a === 100 && b >= 64 && b <= 127) || a >= 224) {
    return 'That is a private address. Type the address the internet sees: your router\'s public one.';
  }
  return null;
}

// Said before the command: the page and Let's Encrypt connect to the machine (setup.sh stops on a
// private address and prints the line to add). The guide's section, for the release this page is.
export const LINUX_REACHABLE = 'The machine needs ports 80 and 443 reachable from the internet. '
  + 'On a server with its own public IP address, that is all: copy the command and run it there.';
export const LINUX_NAT_TITLE = 'Behind a router or NAT?';
export const LINUX_NAT_NOTE = 'A home server, or a cloud VM without its own public IP (AWS, Google Cloud): forward ports 80 and 443 '
  + 'from the public address to the machine, and type that address here. The command then carries it; nothing to edit on the machine.';
export const LINUX_GUIDE_TEXT = 'The install guide';
export function linuxGuideUrl(info) {
  const ref = RELEASE_TAG.test(info?.release ?? '') ? info.release : 'main';
  return 'https://github.com/jagajaga/suslik/blob/' + ref + '/docs/INSTALL.md#from-the-setup-page-or-one-command';
}

// Where a long line may wrap (codeBlock's breaks): after a space, after every / of the URL, and in the
// middle of the checksum, so a card never splits "suslik-setup.sh" at its hyphen or "setup.sh" mid-word,
// nor leaves a digit or two on a line of their own. Only the setup code, wider than a phone's card,
// still wraps inside itself there.
export function linuxCommandBreaks(command) {
  return command.split(LINUX_AFTER_SPACE).flatMap((word) => word.split(LINUX_AFTER_SLASH)).flatMap((piece) => piece.split(LINUX_HASH_HALF));
}
export function linuxChecksumBreaks(sha) {
  return [sha.slice(0, 32), sha.slice(32)];
}

// What the Linux card shows: the command, the note and the checksum of setup.sh from the build.
export function linuxCardModel(info, setupCode, opts = {}) {
  return {
    command: linuxCommand(info, setupCode, opts),
    note: info.prerelease ? prereleaseHooks()?.linuxNote ?? null : null,
    sha256: info.setupSha256 ?? null,
    guideUrl: linuxGuideUrl(info),
    serverLabel: 'The address setup.sh prints',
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

// deps: { card, message, line, anchor, codeBlock, field, disclosure, block, para, addressField() (the pasted address,
// main.js), relay (RELAY_NOTE, or null when this page cannot listen for the machine), command(publicIp) -> text }.
export function renderLinux(model, deps) {
  const guide = deps.anchor ? deps.anchor(LINUX_GUIDE_TEXT, model.guideUrl) : null;
  if (guide) guide.setAttribute('data-testid', 'linux-guide');
  const commandSlot = deps.block('linux-command-slot', []);
  const drawCommand = (text) => commandSlot.replaceChildren(deps.codeBlock(text, 'linux-command', { breaks: linuxCommandBreaks(text) }));
  drawCommand(model.command);
  // Behind NAT: the public address goes on the command as a flag (setup.sh --public-ip).
  const natError = deps.block('field-error', []);
  const nat = deps.disclosure(LINUX_NAT_TITLE, 'Add your public address to the command', [
    deps.para(LINUX_NAT_NOTE, 'note'),
    deps.field({ label: 'Public IP address', testid: 'linux-public-ip', placeholder: '203.0.113.7', onInput: (text) => {
      const t = text.trim();
      const problem = t === '' ? null : linuxPublicIpProblem(t);
      natError.replaceChildren(...(problem ? [deps.message(problem, 'error')] : []));
      if (problem === null) drawCommand(deps.command(t));
    } }),
    natError,
  ], { testid: 'linux-nat' });
  const waiting = deps.message(deps.relay ? 'Waiting for the machine to report back…' : 'Paste the address setup.sh prints, below.', 'info');
  waiting.setAttribute('data-testid', 'linux-waiting');
  const paste = deps.disclosure('Or paste its address', 'If this page does not find the machine', [deps.addressField()], { testid: 'linux-paste', expanded: !deps.relay });
  return deps.card('Run it on your own Linux machine', [
    deps.message(LINUX_REACHABLE, 'note'),
    model.note ? deps.message(model.note) : null,
    commandSlot,
    nat.element,
    deps.disclosure('Verify the download', 'SHA-256 and setup guide', [
      deps.message(model.sha256 ? 'It runs setup.sh only if the download has this SHA-256:' : 'setup.sh SHA-256: not available in this build', 'note'),
      model.sha256 ? deps.codeBlock(model.sha256, 'linux-checksum', { breaks: linuxChecksumBreaks(model.sha256) }) : null,
      guide ? deps.line([guide, ' has the details.'], 'note') : null,
    ], { testid: 'linux-verify' }).element,
    waiting,
    deps.relay ? deps.para(deps.relay, 'note') : null,
    paste.element,
  ]);
}
